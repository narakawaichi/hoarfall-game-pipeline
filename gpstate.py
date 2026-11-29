# -*- coding: utf-8 -*-
"""批次状态：幂等执行的核心。所有工具先读状态，已完成且文件仍在就跳过。

state/state.json 结构：
{
  "batches": {
    "360": {
      "num": "360", "folder": "黑市360", "name": "黑市", "plat": "PC",
      "stages": {
        "packaged": {"at": "...", "dest": "...", "volumes": ["360.7z.001", "..."]},
        "uploaded_baidu": {...}, "uploaded_quark": {...},
        "shared": {...}, "article": {...}
      },
      "updated_at": "..."
    }
  },
  "meta": {}
}
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class StateStore:
    def __init__(self, state_dir: str):
        self.dir = state_dir
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "state.json")
        self.log_dir = os.path.join(self.dir, "logs")
        os.makedirs(self.log_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"batches": {}, "meta": {}}
        self._load()

    # ---- 读写 ----
    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("batches", {})
                data.setdefault("meta", {})
                self._data = data
        except (OSError, json.JSONDecodeError):
            # 状态文件坏了不能拖垮流水线：备份后从空状态继续。
            broken = self.path + ".broken"
            try:
                os.replace(self.path, broken)
            except OSError:
                pass

    def save(self) -> None:
        with self._lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)

    # ---- 批次 ----
    def batch(self, num: str, create: bool = False) -> dict:
        num = str(num)
        with self._lock:
            if num not in self._data["batches"]:
                if not create:
                    return {}
                self._data["batches"][num] = {
                    "num": num,
                    "stages": {},
                    "created_at": now(),
                    "updated_at": now(),
                }
            return self._data["batches"][num]

    def update(self, num: str, **fields: Any) -> dict:
        b = self.batch(num, create=True)
        b.update(fields)
        b["updated_at"] = now()
        self.save()
        return b

    def stage(self, num: str, name: str, payload: dict | None = None) -> dict:
        b = self.batch(num, create=True)
        entry = {"at": now()}
        if payload:
            entry.update(payload)
        b.setdefault("stages", {})[name] = entry
        b["updated_at"] = now()
        self.save()
        return entry

    def get_stage(self, num: str, name: str) -> dict:
        return (self.batch(num).get("stages") or {}).get(name) or {}

    def clear_stage(self, num: str, name: str) -> None:
        b = self.batch(num)
        if b and name in (b.get("stages") or {}):
            del b["stages"][name]
            b["updated_at"] = now()
            self.save()

    def delete_batch(self, num: str) -> bool:
        with self._lock:
            if str(num) in self._data["batches"]:
                del self._data["batches"][str(num)]
                self.save()
                return True
            return False

    def batches(self) -> dict[str, dict]:
        return dict(sorted(self._data["batches"].items(), key=lambda kv: _num_key(kv[0])))

    # ---- 缓存（索引、标题） ----
    def cache_file(self, name: str) -> str:
        cache_dir = os.path.join(self.dir, "cache")
        os.makedirs(cache_dir, exist_ok=True)
        return os.path.join(cache_dir, name)

    def read_cache(self, name: str, max_age_seconds: float | None = None) -> Any:
        path = self.cache_file(name)
        if not os.path.exists(path):
            return None
        if max_age_seconds is not None:
            import time
            if time.time() - os.path.getmtime(path) > max_age_seconds:
                return None
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None

    def write_cache(self, name: str, value: Any) -> str:
        path = self.cache_file(name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return path

    # ---- 日志 ----
    def log(self, num: str, message: str) -> None:
        line = f"[{now()}] {message}"
        try:
            with open(os.path.join(self.log_dir, f"{num}.log"), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        print(line, file=sys.stderr, flush=True)

    def log_tail(self, num: str, lines: int = 40) -> list[str]:
        path = os.path.join(self.log_dir, f"{num}.log")
        if not os.path.exists(path):
            return []
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read().splitlines()[-lines:]
        except OSError:
            return []


def _num_key(value: str) -> tuple:
    s = str(value)
    return (0, int(s)) if s.isdigit() else (1, s)
