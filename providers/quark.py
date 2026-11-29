# -*- coding: utf-8 -*-
"""夸克网盘适配器：调用本机官方 CLI 的 create-folder / upload / share。

CLI 路径、node 路径、父目录 fid 全部来自 config.json。
CLI 输出是 NDJSON，逐行取 JSON，再从 data 里找 fid / share_url。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from .base import CloudDrive, ProviderError


class QuarkCloud(CloudDrive):
    name = "quark"

    def __init__(self, cfg, state):
        self.cfg = cfg
        self.state = state
        self.node = cfg.path("paths.node", "node") or "node"
        self.cli = cfg.path("paths.quark_cli")
        self.parent_fid = str(cfg.get("quark.parent_fid") or "")
        self.session_id = str(cfg.get("quark.session_id") or "")
        self.session_input = str(cfg.get("quark.session_input") or "")
        if not self.cli:
            raise ProviderError("config.json 缺少 paths.quark_cli")
        if not os.path.exists(self.cli):
            raise ProviderError(f"夸克 CLI 不存在：{self.cli}")
        if not shutil.which(self.node) and not os.path.exists(self.node):
            raise ProviderError(f"node 不存在：{self.node}")
        if not self.parent_fid:
            raise ProviderError("config.json 缺少 quark.parent_fid（夸克上传的父目录 fid）")
        if not self.session_id:
            # 本机 CLI 只把它当埋点，缺省时给一个稳定值即可。
            self.session_id = "1795000000-a1b2c3"

    # ---- 子进程 ----
    def _run(self, args: list[str], timeout: int = 1800) -> tuple[str, str]:
        cmd = [self.node, self.cli, *args, "--session-id", self.session_id]
        if self.session_input:
            cmd += ["--session-input", self.session_input]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(f"夸克 CLI 超时（{timeout}s）：{' '.join(args[:2])}") from exc
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        if proc.returncode != 0:
            tail = out.strip().splitlines()[-3:]
            raise ProviderError(
                f"夸克 CLI 退出码 {proc.returncode}：{' '.join(args[:2])}：{' | '.join(tail)}"
            )
        return out, proc.stderr or ""

    @staticmethod
    def _json_objects(text: str) -> list[dict]:
        objs = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                objs.append(obj)
        return objs

    @staticmethod
    def _walk_find(obj: Any, key: str) -> Any:
        """在嵌套 JSON 里找第一个非空 key。"""
        if isinstance(obj, dict):
            if obj.get(key):
                return obj[key]
            for value in obj.values():
                found = QuarkCloud._walk_find(value, key)
                if found:
                    return found
        elif isinstance(obj, list):
            for item in obj:
                found = QuarkCloud._walk_find(item, key)
                if found:
                    return found
        return None

    def _data_of(self, text: str, key: str, action: str) -> Any:
        objs = self._json_objects(text)
        for obj in reversed(objs):
            found = self._walk_find(obj, key)
            if found:
                return found
        # 上传成功的判定走 stdout 文案，这里只负责结构化取数。
        raise ProviderError(f"夸克 {action} 未返回 {key}：{text.strip()[-300:]}")

    # ---- 接口 ----
    def ensure_dir(self, path: str) -> str:
        """path 是目录名（与 batch.py 一致，建在 parent_fid 下）。"""
        name = os.path.basename(path.rstrip("/"))
        out, _ = self._run(
            [
                "create-folder",
                "--dir-path",
                name,
                "--parent-fid",
                self.parent_fid,
            ],
            timeout=120,
        )
        try:
            return str(self._data_of(out, "fid", "create-folder"))
        except ProviderError:
            # 目录已存在时 create-folder 可能不返回 fid：退化为搜索同名目录。
            fid = self._find_dir_fid(name)
            if fid:
                return fid
            raise ProviderError(f"夸克建目录失败：{name}；{out.strip()[-300:]}")

    def _find_dir_fid(self, name: str) -> str:
        try:
            out, _ = self._run(
                ["search", "--keyword", name, "--search-type", "dir", "--stdout-only"],
                timeout=180,
            )
        except ProviderError:
            return ""
        for obj in reversed(self._json_objects(out)):
            for key in ("file_list", "list"):
                items = self._walk_find(obj, key)
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        fname = item.get("file_name") or item.get("name") or item.get("title")
                        fid = item.get("fid") or item.get("file_id")
                        if fname == name and fid:
                            return str(fid)
        return ""

    def upload_file(self, local_path: str, remote_path: str) -> dict:
        parent, name = os.path.split(remote_path.replace("\\", "/"))
        # remote_path 形如 <dir_name>/<file>；目录 fif 由工具层通过 ensure_dir 拿到后传入。
        raise ProviderError("夸克上传请使用 upload_to_fid(local, fid)")

    def upload_to_fid(self, local_path: str, fid: str) -> dict:
        if not os.path.exists(local_path):
            raise ProviderError(f"本地文件不存在：{local_path}")
        out, _ = self._run(
            ["upload", "--parent-fid", str(fid), os.path.abspath(local_path)],
            timeout=3600,
        )
        ok = "上传成功" in out or '"successCount":1' in out or '"success_count":1' in out
        if not ok:
            raise ProviderError(f"夸克上传失败：{os.path.basename(local_path)}：{out.strip()[-300:]}")
        return {"ok": True, "path": local_path, "fid": str(fid), "size": os.path.getsize(local_path)}

    def list_dir(self, path: str) -> list[dict]:
        """夸克侧不提供稳定列目录；工具层用状态里的 fid 幂等。"""
        raise ProviderError("夸克适配器不实现 list_dir；请用状态里的 fid")

    def share_dir(self, path: str) -> str:
        """path 传目录 fid。"""
        fid = str(path)
        out, _ = self._run(
            ["share", fid, "--url-type", "1", "--expired-type", "1"], timeout=180
        )
        for obj in reversed(self._json_objects(out)):
            url = self._walk_find(obj, "share_url")
            if url:
                return str(url)
        raise ProviderError(f"夸克分享失败：{fid}：{out.strip()[-300:]}")
