# -*- coding: utf-8 -*-
"""标题归一化、镜像索引、模糊匹配、文章页链接/图片提取。"""
from __future__ import annotations

import difflib
import html
import json
import re
import time
from urllib.parse import urljoin

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BRACKET_RE = re.compile(r"[【\[（(][^】\]）)]*[】\]）)]")
NON_WORD_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
BAIDU_RE = re.compile(r"(?:https?://)?pan\.baidu\.com/s/[0-9A-Za-z_\-]+(?:\?pwd=[0-9A-Za-z]{4})?")
QUARK_RE = re.compile(r"(?:https?://)?pan\.quark\.cn/s/[0-9A-Za-z]+")
IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)


def normalize_title(value: str) -> str:
    text = html.unescape(value or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = BRACKET_RE.sub(" ", text)
    text = text.lower()
    return NON_WORD_RE.sub("", text)


def _bigrams(text: str) -> set[str]:
    if not text:
        return set()
    grams = {text[i : i + 2] for i in range(len(text) - 1)}
    grams.update(re.findall(r"[a-z0-9]{3,}", text))
    return grams


def similarity(query: str, title: str, threshold: float = 0.82) -> float:
    q = normalize_title(query)
    t = normalize_title(title)
    if not q or not t:
        return 0.0
    if len(q) >= 3 and q in t:
        return min(1.0, 0.82 + 0.18 * (len(q) / max(len(t), 1)))
    if len(t) >= 3 and t in q:
        return min(1.0, 0.80 + 0.18 * (len(t) / max(len(q), 1)))
    gq, gt = _bigrams(q), _bigrams(t)
    if gq and gt:
        jaccard = len(gq & gt) / len(gq | gt)
        if jaccard < 0.25:
            return 0.0
    return difflib.SequenceMatcher(None, q, t).ratio()


# ---- 镜像站索引 ----
def _match_bracket(text: str, start: int) -> int:
    """从 start（一个 [ ）起做括号配对扫描，跳过字符串与转义，返回匹配的 ] 下标。"""
    depth = 0
    quote = ""
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("\"", "'", "`"):
            quote = ch
            continue
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
            if depth == 0:
                return i
    return -1


def parse_index_js(text: str) -> list[dict]:
    start = text.find("var allArticles")
    if start < 0:
        start = text.find("allArticles")
    lb = text.find("[", start)
    if lb < 0:
        raise ValueError("search-data.js 里找不到 allArticles 数组")
    rb = _match_bracket(text, lb)
    if rb <= lb:
        raise ValueError("search-data.js 里 allArticles 数组没有闭合")
    payload = text[lb : rb + 1]
    data = json.loads(payload)
    if not isinstance(data, list):
        raise ValueError("allArticles 不是数组")
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": html.unescape(str(item.get("title") or "")),
                "file": str(item.get("file") or ""),
                "thumb": str(item.get("thumb") or ""),
                "date": str(item.get("date") or ""),
            }
        )
    return out


def load_mirror_index(cfg, state, force: bool = False) -> tuple[list[dict], dict]:
    """取镜像站 search-data.js，磁盘缓存；网络失败时退回旧缓存。"""
    ttl = float(cfg.get("dedupe.cache_ttl_hours", 6)) * 3600
    meta: dict = {"cached": False, "stale": False}
    if not force:
        cached = state.read_cache("mirror-index.json", max_age_seconds=ttl)
        if isinstance(cached, dict) and cached.get("items"):
            meta.update({"cached": True, "count": len(cached["items"]), "fetched_at": cached.get("fetched_at")})
            return cached["items"], meta
    url = str(cfg.get("source.index_url") or "")
    headers = {"User-Agent": UA}
    referer = str(cfg.get("source.referer") or "")
    if referer:
        headers["Referer"] = referer
    try:
        r = requests.get(url, headers=headers, timeout=120)
        r.raise_for_status()
        r.encoding = r.apparent_encoding or "utf-8"
        items = parse_index_js(r.text)
        state.write_cache("mirror-index.json", {"fetched_at": time.time(), "items": items})
        meta.update({"cached": False, "count": len(items), "fetched_at": time.time()})
        return items, meta
    except Exception as exc:  # noqa: BLE001 - 网络失败退回旧索引
        cached = state.read_cache("mirror-index.json")
        if isinstance(cached, dict) and cached.get("items"):
            meta.update(
                {
                    "cached": True,
                    "stale": True,
                    "count": len(cached["items"]),
                    "error": str(exc),
                    "fetched_at": cached.get("fetched_at"),
                }
            )
            return cached["items"], meta
        raise RuntimeError(f"镜像索引不可用：{url}：{exc}") from exc


def search_index(items: list[dict], query: str, limit: int = 10, min_score: float = 0.45) -> list[dict]:
    q = normalize_title(query)
    if not q:
        return []
    qgrams = {q[i : i + 2] for i in range(len(q) - 1)}
    scored = []
    for item in items:
        title = item.get("_norm")
        if title is None:
            title = normalize_title(item.get("title", ""))
        if not title:
            continue
        if len(q) >= 3 and q in title:
            score = min(1.0, 0.82 + 0.18 * (len(q) / max(len(title), 1)))
        else:
            tgrams = {title[i : i + 2] for i in range(len(title) - 1)}
            if not qgrams or not tgrams:
                continue
            jaccard = len(qgrams & tgrams) / len(qgrams | tgrams)
            if jaccard < 0.25:
                continue
            score = difflib.SequenceMatcher(None, q, title).ratio()
        if score >= min_score:
            scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    for score, item in scored[:limit]:
        out.append({**item, "score": round(score, 4)})
    return out


# ---- 文章页 ----
def absolutize(base: str, url: str) -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base, url)


def extract_links(raw_html: str) -> dict[str, list[str]]:
    text = raw_html.replace("&amp;", "&")
    baidu = []
    for m in BAIDU_RE.finditer(text):
        link = m.group(0)
        if not link.startswith("http"):
            link = "https://" + link
        if link not in baidu:
            baidu.append(link)
    quark = []
    for m in QUARK_RE.finditer(text):
        link = m.group(0)
        if not link.startswith("http"):
            link = "https://" + link
        if link not in quark:
            quark.append(link)
    return {"baidu": baidu, "quark": quark}


def extract_images(raw_html: str, base: str, limit: int = 30) -> list[str]:
    out: list[str] = []
    for m in IMG_RE.finditer(raw_html):
        src = html.unescape(m.group(1)).strip()
        if not src or src.startswith("data:"):
            continue
        full = absolutize(base, src)
        if full not in out:
            out.append(full)
        if len(out) >= limit:
            break
    return out


def extract_title(raw_html: str) -> str:
    m = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", raw_html, re.I)
    if m:
        return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
    m = re.search(r"<title[^>]*>([\s\S]*?)</title>", raw_html, re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
