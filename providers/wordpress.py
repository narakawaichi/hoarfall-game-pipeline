# -*- coding: utf-8 -*-
"""WordPress 站点适配器。

两种模式：
1. bridge（推荐）：站内安装 wordpress/game-pipeline-bridge.php，
   暴露评论（含 wp_commentmeta 标记）、媒体库、发文、可重用区块接口。
   评论标记、titles_moshi 这类 meta 只有走 PHP 才能可靠读写。
2. rest：只用标准 WP REST API + 应用密码。
   文章、媒体能建，但评论标记读不到（marked=null），meta 需要站点已 register_meta。

凭证：
- bridge 密钥：环境变量 GAME_PIPELINE_KEY（名字由 config 的 wordpress.key_env 决定）
- 应用密码：环境变量 WP_APP_PASSWORD（名字由 wordpress.app_password_env 决定）+ rest_user
"""
from __future__ import annotations

import base64
import html
import mimetypes
import os
from typing import Any

import requests

from .base import ProviderError, Site

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class WordPressSite(Site):
    name = "wordpress"

    def __init__(self, cfg, state):
        self.cfg = cfg
        self.state = state
        self.base = str(cfg.require("wordpress.base_url")).rstrip("/")
        self.mode = str(cfg.get("wordpress.mode", "bridge")).lower()
        self.bridge = self.base + str(cfg.get("wordpress.bridge_path", "/wp-json/game-pipeline/v1")).rstrip("/")
        self.rest = self.base + "/wp-json/wp/v2"
        self.key = os.environ.get(str(cfg.get("wordpress.key_env") or "GAME_PIPELINE_KEY"), "")
        self.rest_user = str(cfg.get("wordpress.rest_user") or "")
        self.app_password = os.environ.get(
            str(cfg.get("wordpress.app_password_env") or "WP_APP_PASSWORD"), ""
        )
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA, "Accept": "application/json"})
        self.mark_key = str(cfg.get("wordpress.comment_mark_key", "zibll_child_comment_mark"))

    # ---- 基础 ----
    def _bridge_request(self, method: str, endpoint: str, **kwargs) -> Any:
        if not self.key:
            raise ProviderError(
                "缺少 bridge 密钥：设置环境变量 "
                + str(self.cfg.get("wordpress.key_env") or "GAME_PIPELINE_KEY")
            )
        headers = kwargs.pop("headers", {}) or {}
        headers["X-Pipeline-Key"] = self.key
        try:
            r = self.session.request(
                method, f"{self.bridge}/{endpoint.lstrip('/')}", headers=headers, timeout=180, **kwargs
            )
        except requests.RequestException as exc:
            raise ProviderError(f"WordPress bridge 连接失败：{self.bridge}：{exc}") from exc
        if r.status_code == 404:
            raise ProviderError(
                f"WordPress bridge 未安装或路径不对（404）：{self.bridge}；"
                "把 wordpress/game-pipeline-bridge.php 放进 mu-plugins 后重试"
            )
        if r.status_code >= 400:
            raise ProviderError(f"WordPress bridge HTTP {r.status_code}：{r.text[:300]}")
        try:
            data = r.json()
        except ValueError as exc:
            raise ProviderError(f"WordPress bridge 返回非 JSON：{r.text[:200]}") from exc
        if isinstance(data, dict) and data.get("ok") is False:
            raise ProviderError(str(data.get("message") or data.get("error") or "bridge 调用失败"))
        if isinstance(data, dict) and "data" in data:
            return data["data"]
        return data

    def _rest(self, method: str, endpoint: str, **kwargs) -> Any:
        kwargs.setdefault("timeout", 120)
        r = self.session.request(method, f"{self.rest}/{endpoint.lstrip('/')}", **kwargs)
        if r.status_code >= 400:
            raise ProviderError(f"WordPress REST HTTP {r.status_code}：{r.text[:300]}")
        return r

    def _auth(self) -> tuple[str, str]:
        if not self.rest_user or not self.app_password:
            raise ProviderError(
                "REST 模式需要 wordpress.rest_user 和 "
                + str(self.cfg.get("wordpress.app_password_env") or "WP_APP_PASSWORD")
                + " 环境变量（应用密码）"
            )
        return (self.rest_user, self.app_password)

    # ---- 评论 ----
    def list_pending_comments(
        self,
        post_id: int = 0,
        limit: int = 200,
        since: str | None = None,
        include_marked: bool = False,
    ) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        if self.mode in ("bridge", "auto"):
            try:
                data = self._bridge_request(
                    "GET",
                    "comments",
                    params={
                        "post": int(post_id or 0),
                        "limit": limit,
                        "since": since or "",
                        "include_marked": "1" if include_marked else "0",
                        "mark_key": self.mark_key,
                    },
                )
                comments = data.get("comments") if isinstance(data, dict) else data
                return [self._norm_comment(c) for c in (comments or [])]
            except ProviderError:
                if self.mode == "bridge":
                    raise
                # auto：bridge 不可用时退回 REST
        return self._comments_rest(post_id, limit, since, include_marked)

    def _comments_rest(
        self, post_id: int, limit: int, since: str | None, include_marked: bool
    ) -> list[dict]:
        out: list[dict] = []
        page = 1
        while len(out) < limit:
            params = {
                "per_page": min(100, limit - len(out)),
                "page": page,
                "orderby": "date",
                "order": "desc",
                "status": "approve",
            }
            if post_id:
                params["post"] = int(post_id)
            if since:
                params["after"] = since
            r = self._rest("GET", "comments", params=params)
            batch = r.json()
            if not batch:
                break
            for c in batch:
                marked = None
                meta = c.get("meta") or {}
                if self.mark_key in meta:
                    marked = bool(meta.get(self.mark_key))
                if marked and not include_marked:
                    continue
                item = self._norm_comment(c)
                item["marked"] = marked
                out.append(item)
                if len(out) >= limit:
                    break
            total_pages = int(r.headers.get("X-WP-TotalPages") or 1)
            if page >= total_pages:
                break
            page += 1
        return out

    @staticmethod
    def _norm_comment(c: dict) -> dict:
        content = c.get("content")
        if isinstance(content, dict):
            content = content.get("rendered") or ""
        author = c.get("author_name") or c.get("author") or ""
        return {
            "id": int(c.get("id") or c.get("comment_ID") or 0),
            "post": int(c.get("post") or c.get("comment_post_ID") or 0),
            "post_title": html.unescape(str(c.get("post_title") or "")),
            "author": html.unescape(str(author)),
            "date": c.get("date") or c.get("date_gmt") or "",
            "content": str(content or ""),
            "marked": bool(c.get("marked")) if c.get("marked") is not None else None,
            "link": str(c.get("link") or ""),
        }

    # ---- 文章标题 ----
    def list_posts(self, search: str | None = None, max_pages: int = 50) -> list[dict]:
        out: list[dict] = []
        page = 1
        while page <= max(1, max_pages):
            params = {
                "per_page": 100,
                "page": page,
                "_fields": "id,title,link,status,date",
                "status": "publish",
            }
            if search:
                params["search"] = search
            r = self._rest("GET", "posts", params=params)
            batch = r.json()
            if not batch:
                break
            for item in batch:
                title = item.get("title") or {}
                if isinstance(title, dict):
                    title = title.get("rendered") or ""
                out.append(
                    {
                        "id": int(item.get("id") or 0),
                        "title": html.unescape(str(title)),
                        "link": str(item.get("link") or ""),
                        "status": item.get("status") or "",
                        "date": item.get("date") or "",
                    }
                )
            total_pages = int(r.headers.get("X-WP-TotalPages") or 1)
            if page >= total_pages:
                break
            page += 1
            if search:
                break
        return out

    # ---- 媒体 ----
    def upload_media(
        self,
        url: str | None = None,
        data: bytes | None = None,
        filename: str = "image.jpg",
        post_id: int = 0,
    ) -> dict:
        if not url and not data:
            raise ProviderError("upload_media 需要 url 或 data 之一")
        if self.mode in ("bridge", "auto"):
            payload: dict[str, Any] = {"filename": filename, "post_id": int(post_id or 0)}
            if url:
                payload["url"] = url
            if data is not None:
                payload["file_base64"] = base64.b64encode(data).decode("ascii")
            try:
                result = self._bridge_request("POST", "media-sideload", json=payload)
                return {
                    "id": int(result.get("id") or 0),
                    "url": str(result.get("url") or ""),
                    "mime": result.get("mime") or "",
                }
            except ProviderError:
                if self.mode == "bridge":
                    raise
        # REST 上传
        if data is None:
            try:
                rr = self.session.get(url, timeout=120, headers={"User-Agent": UA})
                rr.raise_for_status()
                data = rr.content
            except requests.RequestException as exc:
                raise ProviderError(f"下载待上传图片失败：{url}：{exc}") from exc
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": mime,
        }
        r = self.session.post(
            f"{self.rest}/media",
            data=data,
            headers=headers,
            auth=self._auth(),
            timeout=300,
        )
        if r.status_code >= 400:
            raise ProviderError(f"WordPress 媒体上传失败 HTTP {r.status_code}：{r.text[:300]}")
        j = r.json()
        return {"id": int(j.get("id") or 0), "url": str(j.get("source_url") or ""), "mime": mime}

    # ---- 发文 ----
    def create_post(self, payload: dict) -> dict:
        if self.mode in ("bridge", "auto"):
            try:
                result = self._bridge_request("POST", "create-post", json=payload)
                return {
                    "id": int(result.get("id") or 0),
                    "link": str(result.get("link") or ""),
                    "status": result.get("status") or payload.get("status"),
                }
            except ProviderError:
                if self.mode == "bridge":
                    raise
        body: dict[str, Any] = {
            "title": payload.get("title") or "",
            "content": payload.get("content") or "",
            "status": payload.get("status") or "draft",
            "author": int(payload.get("author") or 1),
        }
        if payload.get("categories"):
            body["categories"] = [int(x) for x in payload["categories"]]
        if payload.get("topics"):
            taxonomy = str(self.cfg.get("wordpress.topic_taxonomy", "topics"))
            body[taxonomy] = [int(x) for x in payload["topics"]]
        if payload.get("tags"):
            body["tags"] = self._resolve_tags(payload["tags"])
        if payload.get("meta"):
            body["meta"] = payload["meta"]
        if payload.get("featured_media"):
            body["featured_media"] = int(payload["featured_media"])
        r = self.session.post(f"{self.rest}/posts", json=body, auth=self._auth(), timeout=120)
        if r.status_code >= 400:
            raise ProviderError(f"WordPress 发文失败 HTTP {r.status_code}：{r.text[:400]}")
        j = r.json()
        return {
            "id": int(j.get("id") or 0),
            "link": str(j.get("link") or ""),
            "status": j.get("status") or body["status"],
        }

    def _resolve_tags(self, tags: list) -> list[int]:
        """REST 的 tags 只收 ID：名称先查再建。"""
        auth = self._auth()
        ids: list[int] = []
        for tag in tags:
            if isinstance(tag, int) or (isinstance(tag, str) and tag.isdigit()):
                ids.append(int(tag))
                continue
            name = str(tag).strip()
            if not name:
                continue
            found = None
            try:
                r = self.session.get(
                    f"{self.rest}/tags",
                    params={"search": name, "per_page": 100},
                    auth=auth,
                    timeout=60,
                )
                if r.status_code < 400:
                    for item in r.json():
                        if item.get("name") == name:
                            found = int(item["id"])
                            break
            except (requests.RequestException, ValueError):
                found = None
            if found is None:
                try:
                    cr = self.session.post(f"{self.rest}/tags", json={"name": name}, auth=auth, timeout=60)
                    if cr.status_code < 400:
                        found = int(cr.json().get("id") or 0) or None
                except (requests.RequestException, ValueError):
                    found = None
            if found:
                ids.append(found)
        return ids

    # ---- 可重用区块 ----
    def mark_ai_posts(
        self,
        post_ids: list[int],
        note: str = "",
        tag: str = "",
        badge: str = "",
        dry_run: bool = False,
    ) -> dict:
        """给已发布文章补 AI 标识（顶部标签 + 正文声明 + meta + 标签）。"""
        if self.mode not in ("bridge", "auto"):
            raise ProviderError("补标已发布文章需要 bridge 模式：站点要安装 game-pipeline-bridge.php")
        payload = {
            "post_ids": [int(x) for x in post_ids],
            "note": note,
            "tag": tag,
            "badge": badge,
            "dry_run": bool(dry_run),
        }
        data = self._bridge_request("POST", "mark-ai", json=payload)
        if not isinstance(data, dict):
            raise ProviderError("bridge mark-ai 返回格式异常")
        return data

    def get_block(self, block_id: int) -> str:
        if not block_id:
            return ""
        if self.mode in ("bridge", "auto"):
            try:
                data = self._bridge_request("GET", "block", params={"id": int(block_id)})
                if isinstance(data, dict):
                    return str(data.get("content") or "")
                return str(data or "")
            except ProviderError:
                if self.mode == "bridge":
                    return ""
        try:
            r = self.session.get(
                f"{self.rest}/blocks/{int(block_id)}",
                params={"_fields": "id,content"},
                auth=self._auth() if self.rest_user and self.app_password else None,
                timeout=60,
            )
            if r.status_code >= 400:
                return ""
            content = (r.json() or {}).get("content") or {}
            if isinstance(content, dict):
                return str(content.get("rendered") or content.get("raw") or "")
            return str(content or "")
        except requests.RequestException:
            return ""

    def health(self) -> dict:
        info: dict[str, Any] = {"mode": self.mode, "base": self.base}
        if self.mode in ("bridge", "auto"):
            try:
                info["bridge"] = self._bridge_request("GET", "health")
            except ProviderError as exc:
                info["bridge_error"] = str(exc)
        try:
            r = self.session.get(f"{self.base}/wp-json/", timeout=30)
            j = r.json()
            info["site"] = j.get("name")
            info["description"] = j.get("description")
        except (requests.RequestException, ValueError):
            info["site"] = None
        return info
