# -*- coding: utf-8 -*-
"""外部系统适配器接口。

换网盘 = 实现 CloudDrive；换站点 = 实现 Site。
工具层只依赖这里的抽象，不依赖具体厂商。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class ProviderError(RuntimeError):
    """外部系统返回可读错误（凭证失效、接口变更、文件不存在等）。"""


class CloudDrive(ABC):
    name = "cloud"

    @abstractmethod
    def ensure_dir(self, path: str) -> str:
        """确保目录存在，返回目录标识（fs_id / fid）。"""

    @abstractmethod
    def upload_file(self, local_path: str, remote_path: str) -> dict:
        """上传单文件，返回 {ok, path, size, rapid?}。"""

    @abstractmethod
    def list_dir(self, path: str) -> list[dict]:
        """列目录，元素至少含 name, size, is_dir, id, path。"""

    @abstractmethod
    def share_dir(self, path: str) -> str:
        """对目录建分享，返回分享链接。"""

    def download_file(self, remote_path: str, local_path: str, size: int | None = None) -> dict:
        raise ProviderError(f"{self.name} 不支持下载：{remote_path}")


class Site(ABC):
    name = "site"

    @abstractmethod
    def list_pending_comments(
        self,
        post_id: int = 0,
        limit: int = 200,
        since: str | None = None,
        include_marked: bool = False,
    ) -> list[dict]:
        """返回评论列表，元素含 id/post/post_title/author/date/content/marked。"""

    @abstractmethod
    def list_posts(self, search: str | None = None, max_pages: int = 50) -> list[dict]:
        """返回文章列表，元素含 id/title/link/status。"""

    @abstractmethod
    def upload_media(
        self,
        url: str | None = None,
        data: bytes | None = None,
        filename: str = "image.jpg",
        post_id: int = 0,
    ) -> dict:
        """上传图片到媒体库，返回 {id, url}。"""

    @abstractmethod
    def create_post(self, payload: dict) -> dict:
        """创建文章，payload 见 tools.create_article。返回 {id, link, status}。"""

    def get_block(self, block_id: int) -> str:
        return ""

    def health(self) -> dict:
        return {"ok": True}
