# -*- coding: utf-8 -*-
"""配置加载：默认值 + config.json + ${ENV} 展开 + 相对路径归一化。"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "paths": {
        "work_root": "",
        "download_dir": "",
        "bandizip": "",
        "creds_dir": "",
        "state_dir": "state",
        "ascii_tmp": "",
        "pipeline_script": "",
        "pipeline_mode": "auto",
        "node": "node",
        "quark_cli": "",
    },
    "baidu": {
        "cookies_file": "baidu_cookies.json",
        "upload_root": "/游戏补档",
        "share_pwd": "0000",
        "chunk_mb": 4,
        "timeout": 600,
        "retries": 3,
    },
    "quark": {"parent_fid": "", "session_id": "", "session_input": ""},
    "wordpress": {
        "base_url": "",
        "mode": "bridge",
        "bridge_path": "/wp-json/game-pipeline/v1",
        "key_env": "GAME_PIPELINE_KEY",
        "rest_user": "",
        "app_password_env": "WP_APP_PASSWORD",
        "request_board_post_id": 0,
        "comment_mark_key": "zibll_child_comment_mark",
        "pc_category_id": 5,
        "pe_category_id": 9,
        # 专题是独立分类法 topics 的 term，不能塞进 categories（WP 会静默丢掉）。
        "topic_id": 93,
        "topic_taxonomy": "topics",
        "author_id": 1,
        "default_status": "draft",
        "template_block_id": 11380,
        "link_encrypt_prefix": "https://enc.hoarfall.cn/netdisk/",
        "titles_meta": {},
    },
    "source": {
        "index_url": "",
        "page_base": "",
        "fallback_search": "",
        "referer": "",
        "index_thumb_base": "",
    },
    "requests": {
        "keywords": [],
        "exclude_keywords": [],
        "min_length": 2,
        "max_length": 60,
        "max_scan": 500,
    },
    "images": {
        "nudenet_model": "",
        "threshold": 0.35,
        "max_per_post": 5,
        "blocked_classes": [
            "FEMALE_GENITALIA_EXPOSED",
            "MALE_GENITALIA_EXPOSED",
            "FEMALE_BREAST_EXPOSED",
            "BUTTOCKS_EXPOSED",
            "ANUS_EXPOSED",
        ],
        "download_timeout": 40,
        "min_bytes": 2048,
    },
    "dedupe": {
        "max_site_pages": 50,
        "cache_ttl_hours": 6,
        "threshold": 0.82,
        "use_mirror_index": True,
    },
    "leak_rules": {"name_keywords": [], "extensions": [".url", ".website", ".lnk"]},
    "download_url_files": [],
    "pack": {
        "format": "7z",
        "level": 5,
        "volume_mb": 2048,
        "max_volume_mb": 4096,
        "min_volumes": 2,
    },
    "article": {
        "tag_map": None,
        "intro_max_lines": 120,
        "image_alt_mode": "game",
        "ai_marker": {
            "enabled": True,
            "add_tag": True,
            "tag": "AI生成",
            "badge": "AI 自动化整理发布",
            "note": "本文由 AI 自动化流程整理并上传，如遇链接失效或内容问题，欢迎在留言板反馈。",
        },
    },
}

ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(RuntimeError):
    pass


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            return os.environ.get(m.group(1), m.group(0))
        return ENV_RE.sub(repl, os.path.expanduser(value))
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _merge(base: dict, incoming: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in incoming.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Config:
    def __init__(self, path: str):
        self.file = Path(path).resolve()
        self.root = self.file.parent
        if not self.file.exists():
            raise ConfigError(
                f"找不到配置文件 {self.file}；先复制 config.example.json 为 config.json 再改。"
            )
        try:
            raw = json.loads(self.file.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"config.json 不是合法 JSON：{exc}") from exc
        self.raw = _merge(DEFAULTS, _expand(raw))
        self._validate()

    # ---- 取值 ----
    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def require(self, dotted: str) -> Any:
        value = self.get(dotted)
        if value in (None, "", [], {}):
            raise ConfigError(f"config.json 缺少必填项：{dotted}")
        return value

    def path(self, dotted: str, default: str = "") -> str:
        value = self.get(dotted, default)
        if not value:
            return ""
        p = Path(str(value))
        if not p.is_absolute():
            p = self.root / p
        return str(p.resolve())

    def cred(self, name: str) -> str:
        """在 creds_dir 下解析凭证文件。"""
        base = self.path("paths.creds_dir")
        if not base:
            raise ConfigError("config.json 缺少 paths.creds_dir（凭证目录）")
        p = Path(name)
        return str((p if p.is_absolute() else Path(base) / p).resolve())

    def as_dict(self) -> dict:
        return copy.deepcopy(self.raw)

    # ---- 校验 ----
    def _validate(self) -> None:
        problems: list[str] = []
        if not self.get("paths.work_root"):
            problems.append("paths.work_root 未填")
        if not self.get("paths.download_dir"):
            problems.append("paths.download_dir 未填")
        if not self.get("paths.bandizip"):
            problems.append("paths.bandizip 未填")
        if not self.get("paths.creds_dir"):
            problems.append("paths.creds_dir 未填")
        mode = str(self.get("wordpress.mode", "bridge")).lower()
        if mode not in ("bridge", "rest", "auto"):
            problems.append("wordpress.mode 只能是 bridge / rest / auto")
        if problems:
            raise ConfigError("config.json 配置不完整：\n  - " + "\n  - ".join(problems))

    def summary(self) -> dict:
        """给 pipeline_status / 自检用的脱敏摘要。"""
        def mask(value: Any) -> Any:
            if isinstance(value, str) and value and ("cookie" in value.lower() or "password" in value.lower()):
                return "***"
            return value

        return {
            "config": str(self.file),
            "work_root": self.path("paths.work_root"),
            "download_dir": self.path("paths.download_dir"),
            "state_dir": self.state_dir(),
            "wordpress": {
                "base_url": self.get("wordpress.base_url"),
                "mode": self.get("wordpress.mode"),
            },
            "source": self.get("source.index_url"),
            "secrets_present": {
                "bridge_key": bool(os.environ.get(str(self.get("wordpress.key_env") or ""), "")),
                "wp_app_password": bool(os.environ.get(str(self.get("wordpress.app_password_env") or ""), "")),
                "baidu_cookies": os.path.exists(self.cred(str(self.get("baidu.cookies_file")))),
            },
        }

    def state_dir(self) -> str:
        raw = self.path("paths.state_dir", "state")
        os.makedirs(raw, exist_ok=True)
        return raw


def load(path: str | None = None) -> Config:
    if path:
        return Config(path)
    env = os.environ.get("GAME_PIPELINE_CONFIG")
    if env:
        return Config(env)
    here = Path(__file__).resolve().parent
    candidate = here / "config.json"
    if candidate.exists():
        return Config(str(candidate))
    example = here / "config.example.json"
    hint = f"；先复制 {example.name} 为 config.json" if example.exists() else ""
    raise ConfigError(f"{candidate} 不存在{hint}")


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    try:
        cfg = load(argv[0] if argv else None)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(cfg.summary(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
