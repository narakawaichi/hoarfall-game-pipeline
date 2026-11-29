#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""game-pipeline-mcp：游戏补档自动化流水线的 MCP 服务端（stdio，零框架依赖）。

启动：
    python server.py --config config.json

协议：换行分隔的 JSON-RPC 2.0，实现 initialize / tools/list / tools/call / ping。
stdout 只走协议，日志全部进 stderr。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from gpstate import StateStore  # noqa: E402
from tools import TOOL_DEFS, HANDLERS, ToolContext, ToolError, call_tool  # noqa: E402

SERVER_NAME = "game-pipeline-mcp"
SERVER_VERSION = "1.1.0"
SUPPORTED_PROTOCOLS = ["2024-11-05", "2025-03-26", "2025-06-18"]

INSTRUCTIONS = (
    "游戏补档流水线。链路：collect_requests（收求档）→ dedupe_against_site（查重）→ "
    "search_sources（找资源和封面）→ screen_images（NudeNet 过滤并上传图）→ "
    "build_package（下载/解压/删引流/打包）→ upload_baidu + upload_quark → share_links → "
    "create_article（Gutenberg 发文，draft/publish）。任意时刻用 pipeline_status 查进度。"
    "已发布文章可用 mark_existing_articles 补 AI 标识（幂等，建议先 dry_run）。"
    "所有工具按编号幂等：重复调用会跳过已完成阶段，force=true 才重跑。"
)


def log(message: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
    sys.stderr.flush()


class McpServer:
    def __init__(self, config_path: str | None = None):
        self.config_path = config_path or os.environ.get("GAME_PIPELINE_CONFIG") or os.path.join(HERE, "config.json")
        self._ctx: ToolContext | None = None
        self._ctx_error: str | None = None
        self._ctx_lock = threading.Lock()
        self._tool_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._last_progress = 0.0
        # requestId -> Event：notifications/cancelled 用它把长任务叫停。
        self._cancels: dict[Any, threading.Event] = {}
        self._cancels_lock = threading.Lock()

    # ---- 输出 ----
    def send(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    # ---- 配置与上下文 ----
    def context(self) -> ToolContext:
        if self._ctx is not None:
            return self._ctx
        with self._ctx_lock:
            if self._ctx is not None:
                return self._ctx
            try:
                from gpconfig import load

                cfg = load(self.config_path)
            except Exception as exc:  # noqa: BLE001 - 配置错误要变成工具错误
                self._ctx_error = str(exc)
                raise ToolError(f"配置加载失败：{exc}") from exc
            state = StateStore(cfg.state_dir())
            self._ctx = ToolContext(cfg, state)
            self._ctx_error = None
            return self._ctx

    # ---- 工具调用 ----
    def handle_tool_call(self, msg_id: Any, params: dict) -> None:
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        token = (params.get("_meta") or {}).get("progressToken")
        cancel = threading.Event()
        # 先登记再起线程，避免客户端在这之前就发取消通知而丢掉。
        with self._cancels_lock:
            self._cancels[msg_id] = cancel

        def emit(pct: float, message: str) -> None:
            if not token or cancel.is_set():
                return
            now = time.time()
            if pct < 100 and now - self._last_progress < 0.4:
                return
            self._last_progress = now
            self.notify(
                "notifications/progress",
                {
                    "progressToken": token,
                    "progress": round(float(pct), 1),
                    "total": 100,
                    "message": message,
                },
            )

        def run() -> None:
            try:
                ctx = self.context()
                ctx._emit = emit
                ctx._cancel = cancel
                with self._tool_lock:
                    result = call_tool(ctx, name, args if isinstance(args, dict) else {})
                text = json.dumps(result, ensure_ascii=False, default=str)
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {"content": [{"type": "text", "text": text}], "isError": False},
                    }
                )
            except ToolError as exc:
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {"content": [{"type": "text", "text": f"失败：{exc}"}], "isError": True},
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 服务端不能因单次调用退出
                log("工具异常：" + traceback.format_exc())
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [{"type": "text", "text": f"失败：{type(exc).__name__}: {exc}"}],
                            "isError": True,
                        },
                    }
                )
            finally:
                with self._cancels_lock:
                    self._cancels.pop(msg_id, None)

        threading.Thread(target=run, name=f"tool-{name}", daemon=True).start()

    # ---- 取消 ----
    @staticmethod
    def _cancel_keys(request_id: Any) -> list[Any]:
        """客户端可能把 requestId 传成字符串或数字，两种都试。"""
        keys: list[Any] = [request_id]
        if isinstance(request_id, str) and request_id.lstrip("-").isdigit():
            keys.append(int(request_id))
        elif isinstance(request_id, int):
            keys.append(str(request_id))
        return keys

    def cancel(self, request_id: Any) -> bool:
        with self._cancels_lock:
            event = None
            for key in self._cancel_keys(request_id):
                event = self._cancels.get(key)
                if event is not None:
                    break
        if event is None:
            return False
        event.set()
        log(f"收到取消通知 requestId={request_id!r}")
        return True

    # ---- 分发 ----
    def dispatch(self, message: dict) -> None:
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params") or {}
        is_notification = msg_id is None

        if method == "initialize":
            requested = params.get("protocolVersion")
            protocol = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[-1]
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": protocol,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                            "title": "游戏补档流水线",
                        },
                        "instructions": INSTRUCTIONS,
                    },
                }
            )
            return
        if method in ("notifications/initialized", "initialized"):
            return
        if method == "ping":
            self.send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return
        if method == "tools/list":
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "tools": [
                            {
                                "name": tool["name"],
                                "description": tool["description"],
                                "inputSchema": tool["inputSchema"],
                            }
                            for tool in TOOL_DEFS
                        ]
                    },
                }
            )
            return
        if method == "tools/call":
            if is_notification:
                return
            self.handle_tool_call(msg_id, params)
            return
        if method in ("resources/list", "resources/templates/list"):
            self.send({"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}})
            return
        if method == "prompts/list":
            self.send({"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}})
            return
        if method == "logging/setLevel":
            self.send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return
        if method == "notifications/cancelled":
            params = params if isinstance(params, dict) else {}
            rid = params.get("requestId")
            if rid is not None:
                self.cancel(rid)
            return
        if method == "notifications/roots/list_changed":
            return
        if is_notification:
            return
        self.send(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )

    # ---- 主循环 ----
    def serve(self) -> int:
        log(f"启动，配置 {self.config_path}")
        try:
            ctx = self.context()
            log(f"配置正常：{ctx.cfg.summary()['wordpress']}")
        except ToolError as exc:
            log(str(exc))
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )
                continue
            if isinstance(message, list):
                for item in message:
                    if isinstance(item, dict):
                        self.dispatch(item)
                continue
            if not isinstance(message, dict):
                continue
            try:
                self.dispatch(message)
            except Exception as exc:  # noqa: BLE001
                log("分发异常：" + traceback.format_exc())
                if message.get("id") is not None:
                    self.send(
                        {
                            "jsonrpc": "2.0",
                            "id": message.get("id"),
                            "error": {"code": -32603, "message": str(exc)},
                        }
                    )
        log("stdin 关闭，退出")
        return 0


def run_check(config_path: str | None, online: bool) -> int:
    import shutil

    from gpconfig import load

    report: dict[str, Any] = {"ok": True, "problems": [], "warnings": []}
    try:
        cfg = load(config_path)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "problems": [str(exc)]}, ensure_ascii=False, indent=2))
        return 2
    report["config"] = cfg.summary()

    def check_path(key: str, label: str) -> None:
        value = cfg.path(key)
        ok = bool(value and os.path.exists(value))
        report.setdefault("paths", {})[label] = {"path": value, "exists": ok}
        if not ok:
            report["problems"].append(f"{key} 不存在：{value or '(未配置)'}")

    for key, label in [
        ("paths.work_root", "work_root"),
        ("paths.download_dir", "download_dir"),
        ("paths.bandizip", "bandizip"),
        ("paths.creds_dir", "creds_dir"),
        ("paths.quark_cli", "quark_cli"),
    ]:
        check_path(key, label)

    mode = str(cfg.get("paths.pipeline_mode", "auto")).lower()
    if mode != "internal":
        script = cfg.path("paths.pipeline_script")
        exists = bool(script and os.path.exists(script))
        report.setdefault("paths", {})["pipeline_script"] = {"path": script, "exists": exists}
        if not exists:
            if mode == "subprocess":
                report["problems"].append(f"pipeline_mode=subprocess 但脚本不存在：{script}")
            else:
                report["warnings"].append("pipeline_script 不存在，auto 模式会改用内置引擎")

    node = cfg.path("paths.node", "")
    node_ok = bool(node and (shutil.which(node) or os.path.exists(node)))
    report["node"] = {"path": node, "exists": node_ok}
    if not node_ok:
        report["warnings"].append(f"node 不存在：{node}（夸克上传会失败）")

    cookies = cfg.cred(str(cfg.get("baidu.cookies_file", "baidu_cookies.json")))
    report["baidu_cookies"] = {"path": cookies, "exists": os.path.exists(cookies)}
    if not os.path.exists(cookies):
        report["problems"].append(f"百度登录态不存在：{cookies}")

    for url_file in cfg.get("download_url_files") or []:
        if not os.path.exists(url_file):
            report["warnings"].append(f"download_url_files 文件不存在：{url_file}")

    try:
        import nudenet  # noqa: F401

        report["nudenet"] = "ok"
    except ImportError:
        report["nudenet"] = "missing (pip install nudenet onnxruntime)"
        report["warnings"].append("nudenet 未安装，screen_images 不可用")

    key_env = str(cfg.get("wordpress.key_env") or "GAME_PIPELINE_KEY")
    report["secrets"] = {
        key_env: bool(os.environ.get(key_env)),
        str(cfg.get("wordpress.app_password_env") or "WP_APP_PASSWORD"): bool(
            os.environ.get(str(cfg.get("wordpress.app_password_env") or "WP_APP_PASSWORD"))
        ),
    }
    if not cfg.get("wordpress.base_url"):
        report["warnings"].append("wordpress.base_url 未填，收评论/发文/查重不可用")
    if not cfg.get("source.index_url"):
        report["warnings"].append("source.index_url 未填，search_sources 不可用")
    if cfg.get("wordpress.mode") == "bridge" and not os.environ.get(key_env):
        report["problems"].append(f"bridge 模式缺少环境变量 {key_env}")

    if online:
        try:
            state = StateStore(cfg.state_dir())
            ctx = ToolContext(cfg, state)
            report["wordpress_online"] = ctx.site.health()
            report["baidu_token"] = bool(ctx.baidu.token())
        except Exception as exc:  # noqa: BLE001
            report["online_error"] = str(exc)
            report["problems"].append(f"在线检查失败：{exc}")

    if report["problems"]:
        report["ok"] = False
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="游戏补档流水线 MCP 服务端")
    parser.add_argument("--config", default=os.environ.get("GAME_PIPELINE_CONFIG"), help="config.json 路径")
    parser.add_argument("--check", action="store_true", help="只做配置自检，不启动服务")
    parser.add_argument("--online", action="store_true", help="自检时额外访问站点/百度")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    if args.check:
        return run_check(args.config, args.online)
    return McpServer(args.config).serve()


if __name__ == "__main__":
    raise SystemExit(main())
