# -*- coding: utf-8 -*-
"""百度网盘适配器。

接口形状沿用已验证的 _baidu_api3.py + baidu_upload.py：
列目录 → filemetas 取 dlink → 流式下载；
上传 precreate（4MB 分片 md5 列表）→ superfile2 分片 → create（a=commit，表单 body）；
分享 /share/set（schannel=4、pwd=0000、period=0、eflag=0）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any

import requests

from .base import CloudDrive, ProviderError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PAN = "https://pan.baidu.com"
APP_ID = "250528"


class BaiduCloud(CloudDrive):
    name = "baidu"

    def __init__(self, cfg, state):
        self.cfg = cfg
        self.state = state
        self.timeout = int(cfg.get("baidu.timeout", 600))
        self.retries = max(1, int(cfg.get("baidu.retries", 3)))
        self.chunk_size = max(1, int(cfg.get("baidu.chunk_mb", 4))) * 1024 * 1024
        self.upload_root = str(cfg.get("baidu.upload_root", "/游戏补档")).rstrip("/") or "/"
        self.share_pwd = str(cfg.get("baidu.share_pwd", "0000"))
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": PAN + "/disk/main",
            }
        )
        cookies_file = cfg.cred(str(cfg.get("baidu.cookies_file", "baidu_cookies.json")))
        if not os.path.exists(cookies_file):
            raise ProviderError(f"百度登录态不存在：{cookies_file}（按 creds/README.md 重新导出）")
        try:
            with open(cookies_file, encoding="utf-8-sig") as fh:
                cookies = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise ProviderError(f"百度登录态无法解析：{cookies_file}：{exc}") from exc
        if not isinstance(cookies, dict) or not cookies:
            raise ProviderError(f"百度登录态为空：{cookies_file}")
        for key, value in cookies.items():
            self.session.cookies.set(key, value, domain=".baidu.com")
        self._token: str | None = None

    # ---- 鉴权与基础请求 ----
    def token(self) -> str:
        if self._token:
            return self._token
        r = self.session.get(
            PAN + "/api/gettemplatevariable",
            params={
                "fields": json.dumps(["bdstoken"]),
                "clienttype": "0",
                "app_id": APP_ID,
                "web": "1",
            },
            timeout=30,
        )
        self._check_http(r)
        data = r.json()
        result = data.get("result") or {}
        token = result.get("bdstoken") if isinstance(result, dict) else ""
        if not token:
            raise ProviderError(
                "百度 bdstoken 获取失败：登录态可能已失效，请重新扫码导出 creds/baidu_cookies.json"
            )
        self._token = str(token)
        return self._token

    def _params(self, extra: dict | None = None) -> dict:
        base = {
            "channel": "chunlei",
            "web": "1",
            "app_id": APP_ID,
            "bdstoken": self.token(),
            "clienttype": "0",
        }
        if extra:
            base.update(extra)
        return base

    @staticmethod
    def _check_http(r: requests.Response) -> None:
        if r.status_code == 403:
            raise ProviderError("百度返回 403：登录态或请求被风控，重新导出 cookie 再试")
        if r.status_code >= 500:
            raise ProviderError(f"百度服务端错误 HTTP {r.status_code}")
        if r.status_code >= 400:
            raise ProviderError(f"百度请求失败 HTTP {r.status_code}：{r.text[:200]}")

    @staticmethod
    def _errno(data: dict) -> int:
        try:
            return int(data.get("errno", 0))
        except (TypeError, ValueError):
            return -999

    def _fail(self, what: str, data: dict) -> ProviderError:
        errno = self._errno(data)
        hint = ""
        if errno in (-6, 2) and what != "precreate":
            hint = "（登录态可能失效）"
        return ProviderError(f"百度{what}失败 errno={errno} {data.get('show_msg') or data.get('error_msg') or ''}{hint}")

    # ---- 目录 ----
    def list_dir(self, path: str, page: int = 1, page_size: int = 200) -> list[dict]:
        r = self.session.get(
            PAN + "/api/list",
            params=self._params(
                {
                    "order": "name",
                    "desc": "0",
                    "showempty": "0",
                    "page": str(page),
                    "num": str(page_size),
                    "dir": path,
                    "t": str(int(time.time() * 1000)),
                }
            ),
            timeout=30,
        )
        self._check_http(r)
        data = r.json()
        if self._errno(data) != 0:
            raise self._fail("列目录", data)
        out = []
        for it in data.get("list") or []:
            name = it.get("server_filename") or ""
            out.append(
                {
                    "name": name,
                    "size": int(it.get("size") or 0),
                    "is_dir": bool(it.get("isdir")),
                    "id": str(it.get("fs_id") or ""),
                    "path": path.rstrip("/") + "/" + name,
                    "mtime": it.get("server_mtime"),
                }
            )
        return out

    def iter_dir(self, path: str, page_size: int = 200):
        page = 1
        while True:
            batch = self.list_dir(path, page=page, page_size=page_size)
            if not batch:
                return
            for item in batch:
                yield item
            if len(batch) < page_size:
                return
            page += 1

    def list_all(self, path: str) -> list[dict]:
        return list(self.iter_dir(path))

    def walk(self, path: str) -> list[dict]:
        out: list[dict] = []
        for it in self.iter_dir(path):
            if it["is_dir"]:
                out.extend(self.walk(it["path"]))
            else:
                out.append(it)
        return out

    def ensure_dir(self, path: str) -> str:
        path = "/" + path.strip("/")
        if path == "/":
            return "0"
        parent, name = os.path.split(path)
        parent = parent or "/"
        # 父目录不存在时先递归建，避免 list_dir 直接抛错。
        try:
            entries = list(self.iter_dir(parent))
        except ProviderError:
            if parent == "/":
                raise
            self.ensure_dir(parent)
            entries = list(self.iter_dir(parent))
        for it in entries:
            if it["is_dir"] and it["name"] == name:
                return it["id"]
        r = self.session.post(
            PAN + "/api/create",
            params=self._params({"a": "commit", "isdir": "1"}),
            data={"path": path, "isdir": "1", "block_list": "[]", "size": "0"},
            timeout=30,
        )
        self._check_http(r)
        data = r.json()
        errno = self._errno(data)
        if errno not in (0, 31061):
            raise self._fail("建目录", data)
        for it in self.list_dir(parent):
            if it["is_dir"] and it["name"] == name:
                return it["id"]
        raise ProviderError(f"百度建目录后找不到：{path}")

    def get_fid(self, path: str) -> str:
        parent, name = os.path.split("/" + path.strip("/"))
        parent = parent or "/"
        for it in self.iter_dir(parent):
            if it["name"] == name:
                return it["id"]
        raise ProviderError(f"百度目录不存在：{path}")

    # ---- 下载 ----
    def get_dlink(self, remote_path: str) -> str:
        r = self.session.get(
            PAN + "/api/filemetas",
            params=self._params(
                {"target": json.dumps([remote_path], ensure_ascii=False), "dlink": "1"}
            ),
            timeout=30,
        )
        self._check_http(r)
        data = r.json()
        if self._errno(data) != 0:
            raise self._fail("取下载地址", data)
        info = (data.get("info") or [{}])[0]
        dlink = info.get("dlink")
        if not dlink:
            raise ProviderError(f"百度没有返回 dlink：{remote_path}")
        return dlink

    def download_file(self, remote_path: str, local_path: str, size: int | None = None) -> dict:
        """流式下载；本地已存在同尺寸文件时直接复用（幂等）。"""
        if size is None:
            size = None
            for it in self.walk(os.path.dirname(remote_path) or "/"):
                if it["path"] == remote_path:
                    size = it["size"]
                    break
            if size is None:
                raise ProviderError(f"百度文件不存在：{remote_path}")
        if os.path.exists(local_path) and os.path.getsize(local_path) == size:
            return {"path": local_path, "size": size, "skipped": True}

        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        tmp = local_path + ".part"
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            # dlink 有时效，重试时必须重新取，不能缓存到循环外。
            dlink = self.get_dlink(remote_path)
            try:
                with self.session.get(
                    dlink,
                    stream=True,
                    timeout=self.timeout,
                    headers={"User-Agent": "pan.baidu.com", "Referer": PAN + "/"},
                ) as r, open(tmp, "wb") as out:
                    if r.status_code != 200:
                        raise ProviderError(f"下载 HTTP {r.status_code}")
                    for chunk in r.iter_content(1024 * 1024):
                        if chunk:
                            out.write(chunk)
                got = os.path.getsize(tmp)
                if got != size:
                    raise ProviderError(f"下载尺寸不符：期望 {size}，实际 {got}")
                os.replace(tmp, local_path)
                return {"path": local_path, "size": size, "skipped": False, "attempt": attempt}
            except Exception as exc:  # noqa: BLE001 - 网络异常统一重试
                last_error = exc
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                time.sleep(min(10, 2 * attempt))
        raise ProviderError(f"百度下载失败（重试 {self.retries} 次）：{remote_path}：{last_error}")

    # ---- 上传 ----
    def _cancelled(self) -> bool:
        """由工具层注入 cancel 回调（MCP 取消通知）。"""
        checker = getattr(self, "cancel", None)
        try:
            return bool(checker and checker())
        except Exception:  # noqa: BLE001
            return False

    def _block_list(self, local_path: str) -> tuple[list[str], int]:
        size = os.path.getsize(local_path)
        blocks: list[str] = []
        with open(local_path, "rb") as fh:
            read = 0
            while read < size:
                chunk = fh.read(min(self.chunk_size, size - read))
                if not chunk:
                    break
                blocks.append(hashlib.md5(chunk).hexdigest())
                read += len(chunk)
        return blocks, size

    def upload_file(self, local_path: str, remote_path: str) -> dict:
        blocks, size = self._block_list(local_path)
        base = self._params()
        r = self.session.post(
            PAN + "/api/precreate",
            params=base,
            data={
                "path": remote_path,
                "size": str(size),
                "isdir": "0",
                "autoinit": "1",
                "block_list": json.dumps(blocks),
            },
            timeout=120,
        )
        self._check_http(r)
        data = r.json()
        if self._errno(data) != 0:
            raise self._fail("precreate", data)
        if int(data.get("return_type") or 0) == 2:
            return {"ok": True, "path": remote_path, "size": size, "rapid": True}
        uploadid = data.get("uploadid")
        if not uploadid:
            raise ProviderError(f"百度 precreate 未返回 uploadid：{remote_path}")

        with open(local_path, "rb") as fh:
            seq = 0
            while True:
                if self._cancelled():
                    raise ProviderError(f"已被用户取消（上传第 {seq} 片前）：{os.path.basename(local_path)}")
                chunk = fh.read(self.chunk_size)
                if not chunk:
                    break
                part_error: Exception | None = None
                for attempt in range(1, self.retries + 1):
                    try:
                        pr = self.session.post(
                            "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2",
                            params={
                                "method": "upload",
                                "type": "tmpfile",
                                "path": remote_path,
                                "uploadid": uploadid,
                                "partseq": str(seq),
                                "app_id": APP_ID,
                                "channel": "chunlei",
                                "clienttype": "0",
                                "web": "1",
                            },
                            files={"file": ("blob", chunk, "application/octet-stream")},
                            timeout=self.timeout,
                        )
                        if pr.status_code >= 400:
                            raise ProviderError(f"分片 HTTP {pr.status_code}")
                        pj = pr.json()
                        code = pj.get("error_code", 0)
                        try:
                            code = int(code) if code not in (None, "") else 0
                        except (TypeError, ValueError):
                            code = 0
                        if code != 0:
                            raise ProviderError(f"分片 {seq} error_code={code}")
                        part_error = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        part_error = exc
                        time.sleep(min(8, attempt * 2))
                if part_error is not None:
                    raise ProviderError(
                        f"百度分片上传失败（第 {seq} 片，重试 {self.retries} 次）：{part_error}"
                    )
                seq += 1

        r = self.session.post(
            PAN + "/api/create",
            params=self._params({"a": "commit"}),
            data={
                "path": remote_path,
                "size": str(size),
                "isdir": "0",
                "rtype": "3",
                "uploadid": str(uploadid),
                "block_list": json.dumps(blocks),
            },
            timeout=120,
        )
        self._check_http(r)
        data = r.json()
        if self._errno(data) != 0:
            raise self._fail("create", data)
        return {"ok": True, "path": remote_path, "size": size, "fs_id": str(data.get("fsid") or "")}

    # ---- 分享 ----
    def share_dir(self, path: str) -> str:
        fid = self.get_fid(path)
        last: dict = {}
        for attempt in range(1, self.retries + 1):
            r = self.session.post(
                PAN + "/share/set",
                params=self._params(),
                data={
                    "fid_list": json.dumps([fid]),
                    "schannel": "4",
                    "pwd": self.share_pwd,
                    "period": "0",
                    "eflag": "0",
                },
                timeout=60,
            )
            self._check_http(r)
            last = r.json()
            if self._errno(last) == 0 and last.get("link"):
                return str(last["link"])
            time.sleep(2 * attempt)
        raise self._fail("分享", last)
