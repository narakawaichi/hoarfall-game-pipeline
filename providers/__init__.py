# -*- coding: utf-8 -*-
"""适配器注册表：新增网盘/站点只改这里。"""
from __future__ import annotations

from .base import CloudDrive, ProviderError, Site  # noqa: F401
from .baidu import BaiduCloud
from .quark import QuarkCloud
from .wordpress import WordPressSite

CLOUD_DRIVES = {
    "baidu": BaiduCloud,
    "quark": QuarkCloud,
}

SITES = {
    "wordpress": WordPressSite,
}


def make_cloud(name: str, cfg, state) -> CloudDrive:
    cls = CLOUD_DRIVES.get(name)
    if not cls:
        raise ProviderError(f"未知网盘适配器：{name}，可选 {sorted(CLOUD_DRIVES)}")
    return cls(cfg, state)


def make_site(name: str, cfg, state) -> Site:
    cls = SITES.get(name)
    if not cls:
        raise ProviderError(f"未知站点适配器：{name}，可选 {sorted(SITES)}")
    return cls(cfg, state)
