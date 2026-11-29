# -*- coding: utf-8 -*-
"""MCP 工具实现。

十一个工具对应完整链路：
collect_requests → dedupe_against_site → search_sources → screen_images
→ build_package → upload_baidu / upload_quark → share_links → create_article
pipeline_status 随时查进度；mark_existing_articles 给已发布文章补 AI 标识（可选）。

幂等：每一步先看 state.json 里同编号的阶段记录，文件仍在就跳过；force=true 强制重跑。
"""
from __future__ import annotations

import difflib
import html as htmllib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

from gpmatch import (
    extract_images,
    extract_links,
    extract_title,
    load_mirror_index,
    normalize_title,
    search_index,
    similarity,
)
from gparticle import ai_front, article_title, build_article, fetch_intro, tags_of
from gpimages import ImageScreener
from pipeline_core import PipelineEngine, PipelineError, split_volumes
import providers
from providers.base import CloudDrive, ProviderError


class ToolError(RuntimeError):
    pass


AI_TOOL_NAME = "game-pipeline-mcp"
AI_TOOL_VERSION = "1.1.0"


class ToolContext:
    def __init__(self, cfg, state, emit: Callable[[float, str], None] | None = None):
        self.cfg = cfg
        self.state = state
        self._emit = emit or (lambda pct, msg: None)
        self._site = None
        self._baidu = None
        self._quark = None
        # MCP 客户端发 notifications/cancelled 时由 server 层塞进来（threading.Event）。
        self._cancel = None

    def emit(self, pct: float, message: str) -> None:
        try:
            self._emit(max(0.0, min(100.0, float(pct))), message)
        except Exception:  # noqa: BLE001 - 进度通知失败不影响业务
            pass

    def cancelled(self) -> bool:
        try:
            return bool(self._cancel is not None and self._cancel.is_set())
        except Exception:  # noqa: BLE001
            return False

    @property
    def site(self):
        if self._site is None:
            self._site = providers.make_site("wordpress", self.cfg, self.state)
        return self._site

    @property
    def baidu(self):
        if self._baidu is None:
            self._baidu = providers.make_cloud("baidu", self.cfg, self.state)
            self._baidu.cancel = self.cancelled
        return self._baidu

    @property
    def quark(self):
        if self._quark is None:
            self._quark = providers.make_cloud("quark", self.cfg, self.state)
            self._quark.cancel = self.cancelled
        return self._quark


# ---------------------------------------------------------------- 通用工具

def _comment_text(raw: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw or "", flags=re.I)
    text = re.sub(r"</p>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return htmllib.unescape(text).strip()


GENERIC_NAMES = {"游戏", "资源", "这个", "那个", "什么", "有没有", "大佬", "求", "求助", "有吗", "谢谢"}
NAME_BAD_WORDS = (
    "吗", "呢", "怎么", "为什么", "哪里", "哪儿", "请问", "兄弟", "解压", "下载", "文件",
    "密码", "链接", "教程", "求助", "大佬", "能玩", "白屏", "黑屏", "闪退", "卡住",
    "打不开", "提示", "错误", "没有中文", "谢谢", "感谢", "求求",
)
NAME_BAD_PREFIX = ("我", "你", "他", "她", "它", "这", "那", "请问", "兄弟", "有人", "各位")
PREFIX_RE = re.compile(
    r"^(?:大佬们?|各位大佬|请问|问一下|想问|我想|想要|求|跪求|求个|求一个|求一款|找|找一个|找一款|"
    r"有没有|谁有|有人有|求资源|求档|求一份|求个资源|给我|来一个)[\s:：,，]*",
    re.I,
)
TAIL_RES = [
    re.compile(r"(?:这个|这款|那款|那个)?(?:游戏|资源|作品)?(?:在哪里|在哪|哪儿)(?:能|可以)?(?:找|下载|下|有)?(?:到)?(?:啊|呀|吗)?[\s?？!！。]*$"),
    re.compile(r"(?:这个|这款|那款)?(?:游戏|资源)?(?:有吗|有没有|有木有|有人有吗|谁有|求分享|分享一下|发一下|来一份)[\s?？!！。]*$"),
    re.compile(r"(?:谢谢|感谢|多谢|3q|thx|好人一生平安|好人|大佬|求求了|拜托|跪谢)[\s?？!！。~～]*$"),
    re.compile(r"[吧啊呀呢哦喔哈]+$"),
]


def extract_game_names(raw_text: str, cfg) -> list[dict]:
    """从留言正文里抽候选游戏名，带置信度；抽不准时保留原文由人判断。"""
    min_len = int(cfg.get("requests.min_length", 2))
    max_len = int(cfg.get("requests.max_length", 60))
    text = _comment_text(raw_text)
    found: list[dict] = []

    def add(name: str, confidence: float, quoted: bool = False) -> None:
        name = re.sub(r"\s+", " ", name).strip(" \t\r\n-—:：~～·.。、,，!！?？\"'“”")
        if not name or name in GENERIC_NAMES:
            return
        if not (min_len <= len(name) <= max_len):
            return
        if re.fullmatch(r"[\d\s.,:：-]+", name):
            return
        if "http" in name.lower() or "@" in name:
            return
        lowered = name.lower()
        if any(word in lowered for word in NAME_BAD_WORDS):
            return
        if name.startswith(NAME_BAD_PREFIX):
            return
        if name.endswith(("吗", "呢", "吧", "啊", "呀", "么", "的")):
            return
        norm = normalize_title(name)
        if len(norm) < 2:
            return
        for item in found:
            if normalize_title(item["name"]) == norm:
                item["confidence"] = max(item["confidence"], confidence)
                return
        found.append({"name": name, "confidence": round(confidence, 2), "quoted": quoted})

    # 1) 书名号/引号里的标题最可靠
    for m in re.finditer(r"[《「『【\"“]([^》」』】\"”]{2,60})[》」』】\"”]", text):
        add(m.group(1), 0.95, quoted=True)

    # 2) 按标点/换行切段，去掉求档话术
    for segment in re.split(r"[\n。！？!?；;，,、|]+", text):
        s = segment.strip()
        if not s:
            continue
        explicit = bool(PREFIX_RE.match(s))
        for _ in range(3):
            new = PREFIX_RE.sub("", s)
            if new == s:
                break
            s = new.strip()
        for pattern in TAIL_RES:
            for _ in range(3):
                new = pattern.sub("", s).strip()
                if new == s:
                    break
                s = new
            if not s:
                break
        s = s.strip(" \t\r\n-—:：~～·.。、,，!！?？\"'“”")
        if s:
            add(s, 0.8 if explicit else 0.55)

    return found


def is_request_text(text: str, cfg, extra_keywords: list[str] | None = None) -> bool:
    lowered = text.lower()
    excludes = [str(x).lower() for x in (cfg.get("requests.exclude_keywords") or [])]
    if any(word in lowered for word in excludes if word):
        return False
    keywords = [str(x).lower() for x in (cfg.get("requests.keywords") or [])]
    keywords += [str(x).lower() for x in (extra_keywords or [])]
    return any(word in lowered for word in keywords if word)


def _batch(ctx: ToolContext, num: str) -> dict:
    return ctx.state.batch(str(num), create=True)


def _dest_of(ctx: ToolContext, num: str, override: str = "") -> str:
    if override:
        if not os.path.isdir(override):
            raise ToolError(f"指定的成品目录不存在：{override}")
        return override
    stage = ctx.state.get_stage(str(num), "packaged")
    dest = stage.get("dest") or ctx.state.batch(str(num)).get("dest")
    if dest and os.path.isdir(dest):
        return dest
    batch = ctx.state.batch(str(num))
    name = batch.get("name") or ""
    folder = batch.get("folder") or ""
    if not name and folder:
        name = folder.replace(str(num), "")
    base = ctx.cfg.path("paths.download_dir")
    if name:
        candidate = os.path.join(base, name + str(num))
        if os.path.isdir(candidate):
            return candidate
    if os.path.isdir(base):
        hits = [d for d in os.listdir(base) if d.endswith(str(num)) and os.path.isdir(os.path.join(base, d))]
        if len(hits) == 1:
            return os.path.join(base, hits[0])
    raise ToolError(f"找不到编号 {num} 的成品目录；先跑 build_package，或传 dest_dir")


def _volumes_of(dest: str) -> list[str]:
    if not os.path.isdir(dest):
        raise ToolError(f"成品目录不存在：{dest}")
    vols = sorted(f for f in os.listdir(dest) if ".7z." in f and os.path.isfile(os.path.join(dest, f)))
    if len(vols) < 2:
        raise ToolError(f"{dest} 里的分卷不足 2 个（当前 {len(vols)} 个）；先跑 build_package")
    return vols


def _volume_groups(vols: list[str]) -> dict[str, list[str]]:
    ordered = sorted(vols)
    return {"Z01": ordered[:1], "Z02": ordered[1:]}


def _packaged_ok(ctx: ToolContext, num: str) -> bool:
    stage = ctx.state.get_stage(str(num), "packaged")
    dest = stage.get("dest")
    vols = stage.get("volumes") or []
    if not dest or not vols or not os.path.isdir(dest):
        return False
    return all(os.path.exists(os.path.join(dest, v)) for v in vols)


def _check_cancel(ctx: ToolContext, what: str = "") -> None:
    """在耗时的逐文件/逐层循环里检查取消通知。"""
    if ctx.cancelled():
        raise ToolError("已被用户取消" + (f"（{what}）" if what else ""))


def _batch_identity(ctx: ToolContext, num: str) -> dict:
    b = ctx.state.batch(str(num))
    return {"num": str(num), "folder": b.get("folder", ""), "name": b.get("name", ""), "plat": b.get("plat", "")}


def _resolve_folder(ctx: ToolContext, num: str) -> str:
    root = str(ctx.cfg.get("baidu.upload_root", "/游戏补档")).rstrip("/") or "/"
    lister = getattr(ctx.baidu, "list_all", None)
    dirs = [it for it in (lister(root) if lister else ctx.baidu.list_dir(root)) if it["is_dir"]]
    hits = [d["name"] for d in dirs if d["name"].endswith(str(num))]
    if not hits:
        raise ToolError(
            f"百度 {root} 下没有以 {num} 结尾的文件夹；现有：{', '.join(d['name'] for d in dirs[:15])}"
        )
    if len(hits) > 1:
        raise ToolError(f"编号 {num} 匹配到多个文件夹：{hits}；请显式传 folder")
    return hits[0]


# ---------------------------------------------------------------- 工具 1

def collect_requests(ctx: ToolContext, args: dict) -> dict:
    cfg = ctx.cfg
    post_raw = args.get("post_id")
    post_id = int(post_raw) if post_raw is not None else int(cfg.get("wordpress.request_board_post_id") or 0)
    limit = int(args.get("limit") or cfg.get("requests.max_scan", 500))
    limit = max(1, min(limit, 1000))
    since = args.get("since") or None
    include_marked = bool(args.get("include_marked", False))
    extra_keywords = [str(x) for x in (args.get("extra_keywords") or [])]

    ctx.emit(5, "拉取站点评论")
    comments = ctx.site.list_pending_comments(
        post_id=post_id, limit=limit, since=since, include_marked=include_marked
    )
    ctx.emit(45, f"拿到 {len(comments)} 条评论，开始筛求档与提取游戏名")
    requests: list[dict] = []
    skipped: list[dict] = []
    for comment in comments:
        text = _comment_text(comment.get("content") or "")
        if not text:
            continue
        if comment.get("marked") is True and not include_marked:
            skipped.append({"comment_id": comment.get("id"), "reason": "已标记"})
            continue
        if not is_request_text(text, cfg, extra_keywords):
            skipped.append({"comment_id": comment.get("id"), "reason": "不像求档"})
            continue
        names = extract_game_names(text, cfg)
        requests.append(
            {
                "comment_id": comment.get("id"),
                "post_id": comment.get("post"),
                "post_title": comment.get("post_title"),
                "author": comment.get("author"),
                "date": comment.get("date"),
                "raw": text,
                "game_names": names,
                "confidence": max([n["confidence"] for n in names], default=0.3),
            }
        )
    requests.sort(key=lambda item: item.get("date") or "", reverse=True)
    ctx.emit(90, "汇总求档清单")
    payload = {
        "post_id": post_id,
        "scanned": len(comments),
        "unmarked_request_count": len(requests),
        "skipped_count": len(skipped),
        "requests": requests,
        "skipped": skipped[:50],
        "notes": [
            "未标记的含义：wp_commentmeta 里没有 zibll_child_comment_mark 或值为空。",
            "REST 模式读不到 commentmeta，marked 会是 null，此时所有评论都按候选返回。",
            "游戏名是启发式提取，下游 dedupe/search 前建议人工扫一眼 game_names。",
        ],
    }
    ctx.state.write_cache("last-requests.json", {"at": time.time(), "items": requests})
    ctx.emit(100, "完成")
    return payload


# ---------------------------------------------------------------- 工具 2

def _site_titles(ctx: ToolContext) -> tuple[list[dict], dict]:
    ttl = float(ctx.cfg.get("dedupe.cache_ttl_hours", 6)) * 3600
    cached = ctx.state.read_cache("site-titles.json", max_age_seconds=ttl)
    if isinstance(cached, dict) and cached.get("items"):
        return cached["items"], {"cached": True, "count": len(cached["items"])}
    pages = int(ctx.cfg.get("dedupe.max_site_pages", 50))
    items = ctx.site.list_posts(max_pages=pages)
    out = [{"id": p["id"], "title": p["title"], "link": p["link"], "source": "site"} for p in items]
    ctx.state.write_cache("site-titles.json", {"fetched_at": time.time(), "items": out})
    return out, {"cached": False, "count": len(out)}


def _build_corpus(ctx: ToolContext, use_mirror: bool) -> tuple[list[dict], dict]:
    corpus: list[dict] = []
    meta: dict[str, Any] = {}
    try:
        titles, site_meta = _site_titles(ctx)
        corpus.extend(titles)
        meta["site"] = site_meta
    except (ProviderError, ToolError) as exc:
        meta["site"] = {"error": str(exc)}
    if use_mirror:
        try:
            items, index_meta = load_mirror_index(ctx.cfg, ctx.state)
            page_base = str(ctx.cfg.get("source.page_base") or "")
            for item in items:
                corpus.append(
                    {
                        "title": item["title"],
                        "file": item["file"],
                        "thumb": item["thumb"],
                        "link": (page_base + item["file"]) if item["file"] else "",
                        "source": "mirror",
                    }
                )
            meta["mirror"] = index_meta
        except Exception as exc:  # noqa: BLE001 - 索引挂掉不影响站内查重
            meta["mirror"] = {"error": str(exc)}
    for entry in corpus:
        entry["_norm"] = normalize_title(entry.get("title", ""))
    return corpus, meta


def _best_matches(game: str, corpus: list[dict], threshold: float, top_n: int = 3) -> list[dict]:
    query = normalize_title(game)
    if len(query) < 2:
        return []
    qgrams = {query[i : i + 2] for i in range(len(query) - 1)}
    fuzzy: list[tuple[float, dict]] = []
    direct: list[tuple[float, dict]] = []
    for entry in corpus:
        title = entry.get("_norm") or ""
        if not title:
            continue
        if len(query) >= 4 and query in title:
            direct.append((min(1.0, 0.85 + 0.15 * len(query) / max(len(title), 1)), entry))
            continue
        tgrams = {title[i : i + 2] for i in range(len(title) - 1)}
        if not qgrams or not tgrams:
            continue
        jaccard = len(qgrams & tgrams) / len(qgrams | tgrams)
        if jaccard >= 0.25:
            fuzzy.append((jaccard, entry))
    fuzzy.sort(key=lambda pair: pair[0], reverse=True)
    best: list[tuple[float, dict]] = list(direct)
    for _, entry in fuzzy[:150]:
        ratio = difflib.SequenceMatcher(None, query, entry["_norm"]).ratio()
        if ratio >= threshold * 0.8:
            best.append((ratio, entry))
    best.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    seen = set()
    for score, entry in best:
        key = (entry.get("source"), entry.get("id") or entry.get("link") or entry.get("title"))
        if key in seen:
            continue
        seen.add(key)
        if score >= threshold:
            out.append(
                {
                    "title": entry.get("title"),
                    "score": round(score, 4),
                    "source": entry.get("source"),
                    "post_id": entry.get("id"),
                    "link": entry.get("link"),
                }
            )
        if len(out) >= top_n:
            break
    return out


def dedupe_against_site(ctx: ToolContext, args: dict) -> dict:
    threshold = float(args.get("threshold") or ctx.cfg.get("dedupe.threshold", 0.82))
    use_mirror = bool(args.get("use_mirror_index", ctx.cfg.get("dedupe.use_mirror_index", True)))
    items = args.get("items")
    if not items:
        games = args.get("games")
        if games:
            items = [{"game": g} for g in games]
    if not items and args.get("use_last_scan", True):
        cached = ctx.state.read_cache("last-requests.json") or {}
        items = []
        for req in cached.get("items") or []:
            for name in req.get("game_names") or []:
                items.append(
                    {
                        "game": name.get("name"),
                        "comment_id": req.get("comment_id"),
                        "raw": req.get("raw"),
                    }
                )
        if not items:
            raise ToolError("没有传 items/games，也没有可用的 collect_requests 缓存；先跑 collect_requests")
    if not isinstance(items, list):
        raise ToolError("items 必须是数组")
    normalized = []
    for item in items:
        if isinstance(item, str):
            normalized.append({"game": item})
        elif isinstance(item, dict) and item.get("game"):
            normalized.append(item)
    if not normalized:
        raise ToolError("items 里没有可用的 game 字段")

    ctx.emit(10, "构建站内标题库")
    corpus, corpus_meta = _build_corpus(ctx, use_mirror)
    if not corpus:
        raise ToolError("标题库为空：站点和镜像索引都取不到")
    ctx.emit(45, f"标题库 {len(corpus)} 条，开始比对 {len(normalized)} 个候选")

    kept: list[dict] = []
    duplicates: list[dict] = []
    for idx, item in enumerate(normalized):
        game = str(item["game"]).strip()
        matches = _best_matches(game, corpus, threshold)
        entry = {
            "game": game,
            "comment_id": item.get("comment_id"),
            "raw": item.get("raw"),
            "matches": matches,
        }
        if matches:
            duplicates.append(entry)
        else:
            kept.append(entry)
        ctx.emit(45 + 50 * (idx + 1) / len(normalized), f"查重 {idx + 1}/{len(normalized)}")
    ctx.emit(100, "完成")
    return {
        "threshold": threshold,
        "corpus": corpus_meta,
        "checked": len(normalized),
        "kept_count": len(kept),
        "duplicate_count": len(duplicates),
        "kept": kept,
        "duplicates": duplicates,
        "notes": [
            "重复判定按标题归一化后的包含关系 + 编辑距离，阈值可调。",
            "镜像索引命中只说明源站收录过，仍可能没在本站发过；以 site 来源的命中为准。",
        ],
    }


# ---------------------------------------------------------------- 工具 3

def _fetch_page(url: str, referer: str = "", timeout: int = 40) -> str:
    import requests

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"}
    if referer:
        headers["Referer"] = referer
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or "utf-8"
    return r.text


def search_sources(ctx: ToolContext, args: dict) -> dict:
    query = str(args.get("game") or args.get("query") or "").strip()
    if not query:
        raise ToolError("缺少 game / query")
    limit = max(1, min(int(args.get("limit", 5)), 20))
    fetch_pages = max(0, min(int(args.get("fetch_pages", 3)), limit))
    num = str(args.get("num") or "")
    ctx.emit(10, "读取镜像站索引")
    items, index_meta = load_mirror_index(ctx.cfg, ctx.state, force=bool(args.get("refresh_index")))
    ctx.emit(40, f"索引 {len(items)} 条，匹配标题")
    matches = search_index(items, query, limit=max(limit * 3, 10), min_score=float(args.get("min_score", 0.45)))
    page_base = str(ctx.cfg.get("source.page_base") or "")
    thumb_base = str(ctx.cfg.get("source.index_thumb_base") or page_base)
    referer = str(ctx.cfg.get("source.referer") or "")

    candidates: list[dict] = []
    for match in matches[:limit]:
        url = match["file"]
        if url and not url.startswith("http"):
            url = page_base + url.lstrip("/")
        candidate = {
            "title": match["title"],
            "score": match["score"],
            "page_url": url,
            "cover": (match.get("thumb") or ""),
            "date": match.get("date"),
            "images": [],
            "baidu_links": [],
            "quark_links": [],
        }
        if candidate["cover"] and not candidate["cover"].startswith("http"):
            candidate["cover"] = thumb_base + candidate["cover"].lstrip("/")
        candidates.append(candidate)

    errors: list[dict] = []
    for idx, candidate in enumerate(candidates[:fetch_pages]):
        if not candidate["page_url"]:
            continue
        try:
            ctx.emit(45 + 40 * (idx + 1) / max(fetch_pages, 1), f"抓取候选页 {idx + 1}/{fetch_pages}")
            raw = _fetch_page(candidate["page_url"], referer)
            candidate["page_title"] = extract_title(raw)
            images = extract_images(raw, candidate["page_url"])
            if candidate["cover"]:
                images = [u for u in images if u != candidate["cover"]]
            candidate["images"] = images
            links = extract_links(raw)
            candidate["baidu_links"] = links["baidu"]
            candidate["quark_links"] = links["quark"]
        except Exception as exc:  # noqa: BLE001 - 单页失败不影响其它候选
            errors.append({"url": candidate["page_url"], "error": str(exc)})

    # 索引没有命中时，退化为源站站内搜索
    fallback_used = False
    if not candidates:
        fallback = str(ctx.cfg.get("source.fallback_search") or "")
        if fallback:
            from urllib.parse import quote

            url = fallback.replace("{q}", quote(query))
            try:
                ctx.emit(60, "索引无结果，尝试源站搜索")
                raw = _fetch_page(url, referer)
                seen = set()
                for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+\.html)[\"'][^>]*>([\s\S]{1,200}?)</a>", raw, re.I):
                    href, text = m.group(1), htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
                    if not text or href in seen:
                        continue
                    seen.add(href)
                    from urllib.parse import urljoin

                    candidates.append(
                        {
                            "title": text,
                            "score": round(similarity(query, text), 4),
                            "page_url": urljoin(url, href),
                            "cover": "",
                            "images": [],
                            "baidu_links": [],
                            "quark_links": [],
                            "source": "site-search",
                        }
                    )
                    if len(candidates) >= limit:
                        break
                for idx, candidate in enumerate(candidates):
                    if not candidate.get("page_url") or candidate.get("source") != "site-search":
                        continue
                    try:
                        raw2 = _fetch_page(candidate["page_url"], referer)
                        candidate["page_title"] = extract_title(raw2)
                        candidate["images"] = extract_images(raw2, candidate["page_url"])
                        links = extract_links(raw2)
                        candidate["baidu_links"] = links["baidu"]
                        candidate["quark_links"] = links["quark"]
                    except Exception as exc:  # noqa: BLE001
                        errors.append({"url": candidate["page_url"], "error": str(exc)})
                fallback_used = True
            except Exception as exc:  # noqa: BLE001
                errors.append({"url": url, "error": str(exc)})

    for candidate in candidates:
        candidate.setdefault("source", "mirror")
    best = candidates[0] if candidates else None
    if num:
        ctx.state.update(num, game=query)
        ctx.state.stage(num, "source", {"query": query, "best": best, "candidates": candidates[:limit]})
    ctx.emit(100, "完成")
    return {
        "query": query,
        "index": index_meta,
        "fallback_used": fallback_used,
        "count": len(candidates),
        "best": best,
        "candidates": candidates,
        "errors": errors,
        "notes": [
            "cover 来自镜像站 search-data.js 的 thumb，默认排第一张。",
            "baidu_links 直接从文章页提取；有 pwd 参数的会保留。",
            "镜像页没有链接时，可用源站页 acgyxjvip3.com 对照，或人工贴链接。",
        ],
    }


# ---------------------------------------------------------------- 工具 4

def screen_images(ctx: ToolContext, args: dict) -> dict:
    num = str(args.get("num") or "")
    images = args.get("images") or []
    cover = str(args.get("cover") or "")
    if not images and num:
        stage = ctx.state.get_stage(num, "source")
        best = (stage or {}).get("best") or {}
        images = best.get("images") or []
        cover = cover or best.get("cover") or ""
    if not images and not cover:
        raise ToolError("缺少 images/cover，也没有编号对应的 search_sources 结果")
    upload = bool(args.get("upload", False))
    post_id = int(args.get("post_id") or 0)
    referer = str(ctx.cfg.get("source.referer") or "")
    ctx.emit(5, "初始化 NudeNet")
    screener = ImageScreener(ctx.cfg)
    if args.get("threshold") is not None:
        screener.threshold = float(args["threshold"])
    if args.get("max") is not None:
        screener.max_per_post = int(args["max"])
    ctx.emit(10, f"开始检测 {len(images) + (1 if cover else 0)} 张图")
    result = screener.screen(
        images=[str(u) for u in images],
        cover=cover,
        upload=upload,
        site=ctx.site if upload else None,
        post_id=post_id,
        referer=referer,
        max_images=screener.max_per_post,
        keep_local=bool(args.get("keep_local")),
    )
    if num:
        ctx.state.stage(num, "images", result)
    ctx.emit(100, "完成")
    result["notes"] = [
        f"阈值 {screener.threshold}，命中 {len(result['removed'])} 张已剔除。",
        "上传到媒体库时走 media_handle_sideload（bridge）或 /wp/v2/media（REST）。",
        "OpenCV/NudeNet 对中文路径不稳，中间文件已强制放在 ASCII 目录。",
    ]
    return result


# ---------------------------------------------------------------- 工具 5

def _external_pipeline(ctx: ToolContext, num: str, folder: str, plat: str, name: str, clean_raw: bool) -> dict:
    script = ctx.cfg.path("paths.pipeline_script")
    if not script or not os.path.exists(script):
        raise ToolError(f"外部 pipeline.py 不存在：{script}")
    python = sys.executable
    cmd = [python, script, "local", "--num", str(num), "--folder", folder, "--plat", plat]
    if name:
        cmd += ["--name", name]
    if clean_raw:
        cmd += ["--clean-raw"]
    log_path = os.path.join(ctx.state.dir, "logs", f"{num}.pipeline.log")
    started = time.time()
    ctx.state.log(num, "调用外部 pipeline.py：" + " ".join(cmd[:5]))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=int(ctx.cfg.get("pack.timeout", 28800)),
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"外部 pipeline.py 超时：{num}") from exc
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write(output)
    tail = output.strip().splitlines()[-30:]
    for line in tail:
        ctx.state.log(num, "  " + line)
    if proc.returncode != 0:
        raise ToolError(
            f"外部 pipeline.py 退出码 {proc.returncode}：{tail[-5:] if tail else ''}；完整日志 {log_path}"
        )
    parsed = {}
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    dest = parsed.get("dest") or os.path.join(
        ctx.cfg.path("paths.download_dir"), (name or folder.replace(str(num), "")) + str(num)
    )
    if not os.path.isdir(dest):
        raise ToolError(f"外部 pipeline.py 跑完但成品目录不存在：{dest}；日志 {log_path}")
    volumes = sorted(f for f in os.listdir(dest) if ".7z." in f)
    if len(volumes) < 2:
        raise ToolError(f"外部 pipeline.py 只产出 {len(volumes)} 卷：{dest}")
    return {
        "dest": dest,
        "volumes": volumes,
        "volume_bytes": sum(os.path.getsize(os.path.join(dest, v)) for v in volumes),
        "leaks_removed": parsed.get("leaks_removed"),
        "elapsed_seconds": round(time.time() - started, 1),
        "engine": "external-pipeline.py",
        "log": log_path,
    }


def build_package(ctx: ToolContext, args: dict) -> dict:
    num = str(args.get("num") or "").strip()
    if not num:
        raise ToolError("缺少 num（本站编号）")
    force = bool(args.get("force"))
    clean_raw = bool(args.get("clean_raw", False))
    name = str(args.get("name") or "")
    plat = str(args.get("plat") or "PC").upper().replace(" ", "")
    if plat not in ("PC", "PC+PE"):
        raise ToolError("plat 只能是 PC 或 PC+PE")
    folder = str(args.get("folder") or "").strip()

    if not force and _packaged_ok(ctx, num):
        stage = ctx.state.get_stage(num, "packaged")
        return {
            "num": num,
            "skipped": True,
            "reason": "已完成打包，成品与分卷都在；force=true 可重跑",
            "dest": stage.get("dest"),
            "volumes": stage.get("volumes"),
            "groups": stage.get("groups"),
        }

    ctx.emit(3, "解析百度源目录")
    if not folder:
        folder = _resolve_folder(ctx, num)
    ctx.state.update(num, folder=folder, name=name or folder.replace(num, ""), plat=plat)

    mode = str(ctx.cfg.get("paths.pipeline_mode", "auto")).lower()
    script = ctx.cfg.path("paths.pipeline_script")
    use_external = mode == "subprocess" or (mode == "auto" and script and os.path.exists(script))

    ctx.emit(8, f"开始打包（{'外部 pipeline.py' if use_external else '内置引擎'}）")
    _check_cancel(ctx, f"打包 {num}")
    if use_external:
        result = _external_pipeline(ctx, num, folder, plat, name, clean_raw)
    else:
        engine = PipelineEngine(
            ctx.cfg, ctx.baidu, ctx.state, lambda m: ctx.state.log(num, m), cancel=ctx.cancelled
        )
        info = engine.run(num, folder, plat, name=name, clean_raw=clean_raw)
        result = {
            "dest": info["dest"],
            "volumes": info["volumes"],
            "volume_bytes": info["volume_bytes"],
            "leaks_removed": len(info["leaks_removed"]),
            "elapsed_seconds": info["elapsed_seconds"],
            "engine": "internal",
        }
    _check_cancel(ctx, f"打包 {num} 收尾")
    groups = split_volumes(result["volumes"])
    ctx.state.stage(
        num,
        "packaged",
        {
            "dest": result["dest"],
            "volumes": result["volumes"],
            "volume_bytes": result["volume_bytes"],
            "groups": groups,
            "engine": result["engine"],
            "leaks_removed": result["leaks_removed"],
        },
    )
    ctx.emit(100, "打包完成")
    return {
        "num": num,
        "folder": folder,
        "plat": plat,
        "skipped": False,
        **result,
        "groups": groups,
        "log_tail": ctx.state.log_tail(num, 20),
    }


# ---------------------------------------------------------------- 工具 6/7

def _upload_groups(ctx: ToolContext, num: str, dest: str) -> dict[str, list[str]]:
    vols = _volumes_of(dest)
    groups = _volume_groups(vols)
    if not groups["Z02"]:
        raise ToolError("分卷只有一个，无法拆 Z01/Z02")
    return groups


def upload_baidu(ctx: ToolContext, args: dict) -> dict:
    num = str(args.get("num") or "")
    if not num:
        raise ToolError("缺少 num")
    force = bool(args.get("force"))
    dest = _dest_of(ctx, num, str(args.get("dest_dir") or ""))
    stage = ctx.state.get_stage(num, "uploaded_baidu")
    if stage.get("dirs") and not force:
        return {"num": num, "skipped": True, "reason": "百度已上传；force=true 可重传", **stage}
    groups = _upload_groups(ctx, num, dest)
    cloud = ctx.baidu
    root = str(ctx.cfg.get("baidu.upload_root", "/游戏补档")).rstrip("/")
    dirs: list[dict] = []
    total = sum(len(files) for files in groups.values())
    done = 0
    for label, files in groups.items():
        _check_cancel(ctx, f"百度上传 {num}-{label}")
        dir_name = f"{num}-{label}"
        remote_dir = f"{root}/{dir_name}"
        ctx.emit(5 + 80 * done / max(total, 1), f"上传 {dir_name}")
        fid = cloud.ensure_dir(remote_dir)
        existing = {}
        try:
            existing = {it["name"]: it["size"] for it in cloud.list_dir(remote_dir) if not it["is_dir"]}
        except ProviderError:
            existing = {}
        uploaded = []
        for fname in files:
            _check_cancel(ctx, f"百度上传 {fname}")
            local = os.path.join(dest, fname)
            size = os.path.getsize(local)
            if not force and existing.get(fname) == size:
                uploaded.append({"name": fname, "size": size, "skipped": True})
                done += 1
                continue
            info = cloud.upload_file(local, f"{remote_dir}/{fname}")
            uploaded.append({"name": fname, "size": size, "skipped": False, "rapid": info.get("rapid", False)})
            done += 1
            ctx.state.log(num, f"百度上传 {fname} {size / 1024 ** 2:.0f}MB")
        dirs.append({"name": dir_name, "path": remote_dir, "fid": fid, "files": uploaded})
    payload = {"num": num, "dest": dest, "dirs": dirs}
    ctx.state.stage(num, "uploaded_baidu", payload)
    ctx.emit(100, "百度上传完成")
    return payload


def upload_quark(ctx: ToolContext, args: dict) -> dict:
    num = str(args.get("num") or "")
    if not num:
        raise ToolError("缺少 num")
    force = bool(args.get("force"))
    dest = _dest_of(ctx, num, str(args.get("dest_dir") or ""))
    stage = ctx.state.get_stage(num, "uploaded_quark")
    if stage.get("dirs") and not force:
        return {"num": num, "skipped": True, "reason": "夸克已上传；force=true 可重传", **stage}
    groups = _upload_groups(ctx, num, dest)
    cloud = ctx.quark
    # 逐文件进度：夸克不提供稳定列目录，只能靠 state 记「已传过哪些文件」。
    progress: dict[str, dict] = {} if force else dict(ctx.state.batch(num).get("quark_progress") or {})
    dirs: list[dict] = []
    total = sum(len(files) for files in groups.values())
    done = 0
    for label, files in groups.items():
        _check_cancel(ctx, f"夸克上传 {num}-{label}")
        dir_name = f"{num}-{label}"
        ctx.emit(5 + 80 * done / max(total, 1), f"上传夸克 {dir_name}")
        saved = progress.get(dir_name) or {}
        fid = str(saved.get("fid") or "") or cloud.ensure_dir(dir_name)
        done_files = set(saved.get("files") or [])
        uploaded = []
        for fname in files:
            _check_cancel(ctx, f"夸克上传 {fname}")
            local = os.path.join(dest, fname)
            size = os.path.getsize(local)
            if fname in done_files:
                uploaded.append({"name": fname, "size": size, "fid": fid, "skipped": True})
                done += 1
                continue
            info = cloud.upload_to_fid(local, fid)
            uploaded.append({"name": fname, "size": size, "fid": info.get("fid"), "skipped": False})
            done += 1
            done_files.add(fname)
            progress[dir_name] = {"fid": fid, "files": sorted(done_files)}
            ctx.state.update(num, quark_progress=progress)
            ctx.state.log(num, f"夸克上传 {fname} {size / 1024 ** 2:.0f}MB")
        dirs.append({"name": dir_name, "fid": fid, "files": uploaded})
    payload = {"num": num, "dest": dest, "dirs": dirs}
    ctx.state.update(num, quark_progress={})
    ctx.state.stage(num, "uploaded_quark", payload)
    ctx.emit(100, "夸克上传完成")
    return payload


# ---------------------------------------------------------------- 工具 8

def share_links(ctx: ToolContext, args: dict) -> dict:
    num = str(args.get("num") or "")
    if not num:
        raise ToolError("缺少 num")
    force = bool(args.get("force"))
    stage = ctx.state.get_stage(num, "shared")
    if stage.get("baidu") and stage.get("quark") and not force:
        return {"num": num, "skipped": True, "reason": "已生成双盘分享；force=true 可重建", **stage}

    result: dict[str, Any] = {"num": num, "baidu": [], "quark": []}
    if not force and stage.get("baidu"):
        result["baidu"] = list(stage["baidu"])
    if not force and stage.get("quark"):
        result["quark"] = list(stage["quark"])
    baidu_stage = ctx.state.get_stage(num, "uploaded_baidu")
    if not result["baidu"] and baidu_stage.get("dirs"):
        for entry in baidu_stage["dirs"]:
            ctx.emit(10, f"百度分享 {entry['name']}")
            link = ctx.baidu.share_dir(entry["path"])
            result["baidu"].append(link)
            ctx.state.log(num, f"百度分享 {entry['name']} → {link}")
    elif not result["baidu"]:
        result["baidu_error"] = "百度还没上传，先调 upload_baidu"

    quark_stage = ctx.state.get_stage(num, "uploaded_quark")
    if not result["quark"] and quark_stage.get("dirs"):
        for entry in quark_stage["dirs"]:
            ctx.emit(55, f"夸克分享 {entry['name']}")
            link = ctx.quark.share_dir(str(entry["fid"]))
            result["quark"].append(link)
            ctx.state.log(num, f"夸克分享 {entry['name']} → {link}")
    elif not result["quark"]:
        result["quark_error"] = "夸克还没上传，先调 upload_quark"

    if not result["baidu"] and not result["quark"]:
        raise ToolError("百度、夸克都还没有上传记录；先调 upload_baidu / upload_quark")
    ctx.state.stage(num, "shared", result)
    ctx.emit(100, "分享完成")
    result["notes"] = [
        "百度：schannel=4、pwd=0000（等于无提取码）、period=0、eflag=0。",
        "夸克：--url-type 1 --expired-type 1（永久无码）。",
        "顺序固定为 Z01、Z02；文章里分卷一/分卷二按此顺序。",
    ]
    return result


# ---------------------------------------------------------------- 工具 9

def create_article(ctx: ToolContext, args: dict) -> dict:
    num = str(args.get("num") or "")
    if not num:
        raise ToolError("缺少 num")
    force = bool(args.get("force"))
    dry_run = bool(args.get("dry_run", False))
    stage = ctx.state.get_stage(num, "article")
    if stage.get("post_id") and not force and not dry_run:
        return {"num": num, "skipped": True, "reason": "文章已创建；force=true 可再发一篇", **stage}

    batch = ctx.state.batch(num)
    game = str(args.get("game") or batch.get("game") or "").strip()
    plat = str(args.get("plat") or batch.get("plat") or "PC").upper().replace(" ", "")
    if not game:
        raise ToolError("缺少 game；先用 search_sources 确认游戏名，或在参数里传 game")

    shared = ctx.state.get_stage(num, "shared")
    baidu_links = args.get("baidu_links") or shared.get("baidu") or []
    quark_links = args.get("quark_links") or shared.get("quark") or []
    if (len(baidu_links) < 2 or len(quark_links) < 2) and args.get("auto_share") and not dry_run:
        links = share_links(ctx, {"num": num, "force": force})
        baidu_links = links.get("baidu") or baidu_links
        quark_links = links.get("quark") or quark_links
    missing = []
    if len(baidu_links) < 2:
        missing.append("百度分享链接（2 条）")
    if len(quark_links) < 2:
        missing.append("夸克分享链接（2 条）")
    if missing:
        raise ToolError("缺少：" + "、".join(missing) + "；先跑 share_links 或直接传 baidu_links/quark_links")

    source_stage = ctx.state.get_stage(num, "source")
    source_url = str(args.get("source_url") or (source_stage.get("best") or {}).get("page_url") or "")
    if not source_url and args.get("auto_source", True):
        lookup: dict[str, Any] = {"game": game, "limit": 3}
        if not dry_run:
            lookup["num"] = num  # num 为空时 search_sources 不写 state
        found = search_sources(ctx, lookup)
        source_url = (found.get("best") or {}).get("page_url") or ""
        if not dry_run:
            source_stage = ctx.state.get_stage(num, "source")
        else:
            source_stage = {"best": found.get("best") or {}}

    image_urls = [str(u) for u in (args.get("image_urls") or [])]
    image_ids: list[int] = []
    if not image_urls:
        images_stage = ctx.state.get_stage(num, "images")
        kept = images_stage.get("kept") or []
        image_urls = [k.get("att_url") for k in kept if k.get("att_url")]
        image_ids = [int(k["attachment_id"]) for k in kept if k.get("attachment_id")]
    if not image_urls and args.get("auto_images", True) and source_url:
        screened = screen_images(
            ctx,
            {
                "num": "" if dry_run else num,  # 不写 images 阶段
                "images": (source_stage.get("best") or {}).get("images") or [],
                "cover": (source_stage.get("best") or {}).get("cover") or "",
                "upload": not dry_run,  # 不传媒体库
            },
        )
        kept = screened.get("kept", [])
        if dry_run:
            image_urls = [k.get("att_url") or k.get("url") for k in kept if k.get("att_url") or k.get("url")]
        else:
            image_urls = [k.get("att_url") for k in kept if k.get("att_url")]
            image_ids = [int(k["attachment_id"]) for k in kept if k.get("attachment_id")]

    intro_lines = args.get("intro_lines")
    if intro_lines is None:
        intro_lines = []
        if source_url:
            try:
                ctx.emit(20, "抓取源站简介")
                intro_lines = fetch_intro(
                    source_url,
                    referer=str(ctx.cfg.get("source.referer") or ""),
                    max_lines=int(ctx.cfg.get("article.intro_max_lines", 120)),
                )
            except Exception as exc:  # noqa: BLE001 - 简介抓不到不阻塞发文
                ctx.state.log(num, f"简介抓取失败：{exc}")

    template_block = ""
    block_id = int(ctx.cfg.get("wordpress.template_block_id", 11380) or 0)
    if block_id and args.get("use_block_template", True):
        try:
            template_block = ctx.site.get_block(block_id)
        except Exception as exc:  # noqa: BLE001
            ctx.state.log(num, f"读取可重用区块 {block_id} 失败：{exc}")

    title = str(args.get("title") or article_title(num, game, plat))
    content = build_article(
        game=game,
        num=num,
        plat="PC+PE" if plat == "PC+PE" else "PC",
        image_urls=image_urls,
        quark_links=quark_links,
        baidu_links=baidu_links,
        intro_lines=intro_lines,
        enc_prefix=str(ctx.cfg.get("wordpress.link_encrypt_prefix") or ""),
        template_block=template_block,
    )

    ai_cfg = ctx.cfg.get("article.ai_marker")
    if ai_cfg is False:
        ai_cfg = {"enabled": False}
    elif not isinstance(ai_cfg, dict):
        ai_cfg = {}
    ai_enabled = bool(args.get("ai_marker", ai_cfg.get("enabled", True)))
    ai_note = str(args.get("ai_note") or ai_cfg.get("note") or "")
    ai_badge = str(args.get("ai_badge") or ai_cfg.get("badge") or "")
    if ai_enabled:
        content = ai_front(ai_note, ai_badge) + "\n\n" + content

    status = str(args.get("status") or ctx.cfg.get("wordpress.default_status", "draft")).lower()
    if status not in ("draft", "publish", "pending", "private"):
        raise ToolError("status 只能是 draft / publish / pending / private")
    categories = args.get("categories")
    if not categories:
        main_cat = int(ctx.cfg.get("wordpress.pe_category_id" if plat == "PC+PE" else "wordpress.pc_category_id", 5))
        categories = [main_cat]
    topics = args.get("topics")
    if topics is None:
        # 兼容旧配置键名 topic_category_id
        topic_id = int(ctx.cfg.get("wordpress.topic_id") or ctx.cfg.get("wordpress.topic_category_id") or 0)
        topics = [topic_id] if topic_id > 0 else []
    clean_topics: list[int] = []
    for item in topics or []:
        try:
            value = int(item)
        except (TypeError, ValueError):
            raise ToolError(f"topics 含非整数：{item!r}")
        if value > 0 and value not in clean_topics:
            clean_topics.append(value)
    topics = clean_topics
    tags = args.get("tags")
    if tags is None:
        tags = tags_of(title, ctx.cfg.get("article.tag_map"))
    tags = list(tags or [])
    if ai_enabled and ai_cfg.get("add_tag", True):
        ai_tag = str(ai_cfg.get("tag") or "AI生成").strip()
        if ai_tag and ai_tag not in tags:
            tags.append(ai_tag)
    meta = dict(ctx.cfg.get("wordpress.titles_meta") or {})
    meta.update(args.get("meta") or {})
    if ai_enabled:
        meta.update(
            {
                "gp_ai_generated": "1",
                "gp_ai_tool": "%s/%s" % (AI_TOOL_NAME, AI_TOOL_VERSION),
                "gp_ai_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            }
        )

    payload = {
        "title": title,
        "content": content,
        "status": status,
        "author": int(args.get("author") or ctx.cfg.get("wordpress.author_id", 1)),
        "categories": [int(x) for x in categories],
        "tags": tags,
        "meta": meta,
    }
    if topics:
        payload["topics"] = topics
    if image_ids:
        payload["featured_media"] = image_ids[0]

    if dry_run:
        return {
            "num": num,
            "dry_run": True,
            "title": title,
            "status": status,
            "categories": payload["categories"],
            "topics": payload.get("topics", []),
            "tags": tags,
            "meta": meta,
            "images": image_urls,
            "intro_lines": len(intro_lines),
            "source_url": source_url,
            "ai_generated": ai_enabled,
            "ai_note": ai_note if ai_enabled else "",
            "html": content,
        }

    ctx.emit(80, "创建文章")
    created = ctx.site.create_post(payload)
    record = {
        "title": title,
        "post_id": created.get("id"),
        "link": created.get("link"),
        "status": created.get("status") or status,
        "game": game,
        "plat": plat,
        "images": image_urls,
        "baidu": baidu_links,
        "quark": quark_links,
        "source_url": source_url,
        "categories": payload["categories"],
        "topics": payload.get("topics", []),
        "tags": tags,
        "meta": meta,
        "ai_generated": ai_enabled,
        "ai_note": ai_note if ai_enabled else "",
    }
    ctx.state.stage(num, "article", record)
    ctx.emit(100, "文章完成")
    record["num"] = num
    return record


# ---------------------------------------------------------------- 工具 10

def pipeline_status(ctx: ToolContext, args: dict) -> dict:
    only = str(args.get("num") or "").strip()
    include_logs = bool(args.get("include_logs", True))
    batches = ctx.state.batches()
    if only:
        if only not in batches:
            return {"num": only, "exists": False, "hint": "没有这个编号的记录；先跑 build_package"}
        batches = {only: batches[only]}

    def next_step(stages: dict, dest_ok: bool) -> str:
        if not stages.get("packaged") or not dest_ok:
            return "build_package"
        if not stages.get("uploaded_baidu"):
            return "upload_baidu"
        if not stages.get("uploaded_quark"):
            return "upload_quark"
        if not stages.get("shared"):
            return "share_links"
        if not stages.get("article"):
            return "create_article"
        return "done"

    rows = []
    for num, batch in batches.items():
        stages = batch.get("stages") or {}
        dest = (stages.get("packaged") or {}).get("dest") or batch.get("dest") or ""
        dest_ok = bool(dest and os.path.isdir(dest))
        volumes = (stages.get("packaged") or {}).get("volumes") or []
        existing_vols = [v for v in volumes if dest and os.path.exists(os.path.join(dest, v))]
        row = {
            "num": num,
            "folder": batch.get("folder"),
            "name": batch.get("name"),
            "plat": batch.get("plat"),
            "game": batch.get("game"),
            "stages": sorted(stages.keys()),
            "dest": dest,
            "dest_exists": dest_ok,
            "volumes": len(existing_vols),
            "volume_bytes": (stages.get("packaged") or {}).get("volume_bytes"),
            "baidu_links": (stages.get("shared") or {}).get("baidu") or [],
            "quark_links": (stages.get("shared") or {}).get("quark") or [],
            "article": {k: (stages.get("article") or {}).get(k) for k in ("title", "post_id", "link", "status", "ai_generated")},
            "updated_at": batch.get("updated_at"),
            "next_step": next_step(stages, dest_ok),
        }
        if include_logs:
            row["log_tail"] = ctx.state.log_tail(num, 8)
        rows.append(row)
    rows.sort(key=lambda r: (0, int(r["num"])) if str(r["num"]).isdigit() else (1, str(r["num"])))
    return {
        "count": len(rows),
        "config": ctx.cfg.summary(),
        "batches": rows,
        "legend": {
            "build_package": "下载+解压+清洗+打包",
            "upload_baidu": "上传百度",
            "upload_quark": "上传夸克",
            "share_links": "双盘无码分享",
            "create_article": "生成并发布文章",
            "done": "全流程完成",
        },
    }


# ---------------------------------------------------------------- 工具 11

def mark_existing_articles(ctx: ToolContext, args: dict) -> dict:
    """给已发布文章补 AI 标识；会改正文，务必先 dry_run。"""
    raw_ids = args.get("post_ids") or []
    if not isinstance(raw_ids, list):
        raw_ids = [raw_ids]
    ids: list[int] = []
    for item in raw_ids:
        try:
            value = int(item)
        except (TypeError, ValueError):
            raise ToolError(f"post_ids 含非整数：{item!r}")
        if value > 0 and value not in ids:
            ids.append(value)
    if not ids:
        raise ToolError("缺少 post_ids（要补 AI 标识的文章 ID）")
    if len(ids) > 200:
        raise ToolError("一次最多 200 篇")
    ai_cfg = ctx.cfg.get("article.ai_marker")
    if ai_cfg is False:
        ai_cfg = {"enabled": False}
    elif not isinstance(ai_cfg, dict):
        ai_cfg = {}
    note_arg = args.get("note")
    tag_arg = args.get("tag")
    # 注意：note 必须与 Python 侧默认文案一致，否则 PHP 会判成「没标过」而反复重写正文。
    data = ctx.site.mark_ai_posts(
        post_ids=ids,
        note=str(note_arg if note_arg is not None else (ai_cfg.get("note") or "")),
        tag=str(tag_arg if tag_arg is not None else (ai_cfg.get("tag") or "AI生成")),
        badge=str(ai_cfg.get("badge") or "AI 自动化整理发布"),
        dry_run=bool(args.get("dry_run", False)),
    )
    return {
        "count": data.get("count", len(data.get("results") or [])),
        "dry_run": data.get("dry_run", False),
        "results": data.get("results", []),
    }


# ---------------------------------------------------------------- 工具注册

def _schema(properties: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": True,
    }


TOOL_DEFS: list[dict] = [
    {
        "name": "collect_requests",
        "description": "从 WordPress 留言板拉取未标记的求档留言，过滤闲聊并提取候选游戏名。",
        "inputSchema": _schema(
            {
                "post_id": {"type": "integer", "description": "留言板文章 ID；0=全站最近评论"},
                "limit": {"type": "integer", "description": "最多扫描多少条评论（默认 config.requests.max_scan）"},
                "since": {"type": "string", "description": "只取该时间之后的评论，ISO8601"},
                "include_marked": {"type": "boolean", "description": "连已标记评论一起返回"},
                "extra_keywords": {"type": "array", "items": {"type": "string"}, "description": "追加的求档关键词"},
            }
        ),
    },
    {
        "name": "dedupe_against_site",
        "description": "把候选游戏名与站内文章标题、镜像站索引查重，只留未收录的。",
        "inputSchema": _schema(
            {
                "items": {"type": "array", "items": {"type": "object"}, "description": "[{game, comment_id?}]"},
                "games": {"type": "array", "items": {"type": "string"}, "description": "简写：直接传游戏名数组"},
                "use_last_scan": {"type": "boolean", "description": "不传 items 时用最近一次 collect_requests 的结果"},
                "threshold": {"type": "number", "description": "相似度阈值，默认 0.82"},
                "use_mirror_index": {"type": "boolean", "description": "是否把镜像站索引算进语料"},
            }
        ),
    },
    {
        "name": "search_sources",
        "description": "在镜像站 search-data 索引里找文章、封面、正文图、百度/夸克链接。",
        "inputSchema": _schema(
            {
                "game": {"type": "string", "description": "游戏名/标题关键词"},
                "num": {"type": "string", "description": "本站编号；传入则把结果写进批次状态"},
                "limit": {"type": "integer", "description": "候选数，默认 5"},
                "fetch_pages": {"type": "integer", "description": "抓取前几个候选页，默认 3"},
                "refresh_index": {"type": "boolean", "description": "忽略缓存重新下载索引"},
            },
            ["game"],
        ),
    },
    {
        "name": "screen_images",
        "description": "下载图片并用本地 NudeNet 剔除露点图，封面排第一，最多 5 张，可上传媒体库。",
        "inputSchema": _schema(
            {
                "num": {"type": "string", "description": "本站编号；不传 images 时用该编号的 search_sources 结果"},
                "images": {"type": "array", "items": {"type": "string"}},
                "cover": {"type": "string", "description": "封面图 URL，排第一"},
                "upload": {"type": "boolean", "description": "通过 WordPress 媒体库上传"},
                "post_id": {"type": "integer", "description": "媒体挂到哪篇文章（可空）"},
                "threshold": {"type": "number", "description": "NudeNet 阈值，默认 0.35"},
                "max": {"type": "integer", "description": "最多保留几张，默认 5"},
                "keep_local": {"type": "boolean", "description": "保留下载到 ASCII 临时目录的文件"},
            }
        ),
    },
    {
        "name": "build_package",
        "description": "下载 → 逐层解压 → 删引流 → 重组 → Bandizip 7z 分卷 → 出成品（幂等）。",
        "inputSchema": _schema(
            {
                "num": {"type": "string", "description": "本站编号"},
                "folder": {"type": "string", "description": "百度 /游戏补档 下的文件夹名；不传则按编号自动找"},
                "plat": {"type": "string", "enum": ["PC", "PC+PE"], "description": "平台"},
                "name": {"type": "string", "description": "成品目录名，默认 folder 去掉编号"},
                "clean_raw": {"type": "boolean", "description": "完成后删除原始下载与解压中间件"},
                "force": {"type": "boolean", "description": "忽略已完成状态强制重跑"},
            },
            ["num"],
        ),
    },
    {
        "name": "upload_baidu",
        "description": "把分卷按 Z01/Z02 上传到百度 /游戏补档，返回目录 fs_id。",
        "inputSchema": _schema(
            {
                "num": {"type": "string"},
                "dest_dir": {"type": "string", "description": "成品目录；默认从状态或下载目录推断"},
                "force": {"type": "boolean"},
            },
            ["num"],
        ),
    },
    {
        "name": "upload_quark",
        "description": "把分卷按 Z01/Z02 上传到夸克（调用本机 quark-drive.cjs），返回目录 fid。",
        "inputSchema": _schema(
            {
                "num": {"type": "string"},
                "dest_dir": {"type": "string"},
                "force": {"type": "boolean"},
            },
            ["num"],
        ),
    },
    {
        "name": "share_links",
        "description": "给 Z01/Z02 生成百度（无码）+ 夸克（永久无码）分享链接。",
        "inputSchema": _schema(
            {
                "num": {"type": "string"},
                "force": {"type": "boolean"},
            },
            ["num"],
        ),
    },
    {
        "name": "create_article",
        "description": "生成 Gutenberg 文章（区块 11380 结构）并创建到 WordPress，支持 draft/publish。",
        "inputSchema": _schema(
            {
                "num": {"type": "string"},
                "game": {"type": "string", "description": "游戏名；默认取批次状态"},
                "plat": {"type": "string", "enum": ["PC", "PC+PE"]},
                "source_url": {"type": "string", "description": "源站文章页，用于抓简介"},
                "image_urls": {"type": "array", "items": {"type": "string"}, "description": "已上传到媒体库的图片 URL"},
                "baidu_links": {"type": "array", "items": {"type": "string"}},
                "quark_links": {"type": "array", "items": {"type": "string"}},
                "intro_lines": {"type": "array", "items": {"type": "string"}},
                "title": {"type": "string"},
                "status": {"type": "string", "enum": ["draft", "publish", "pending", "private"]},
                "categories": {"type": "array", "items": {"type": "integer"}},
                "topics": {"type": "array", "items": {"type": "integer"}, "description": "专题 topics 分类法的 term ID；默认 [wordpress.topic_id]"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "meta": {"type": "object", "description": "覆盖默认 titles_moshi / text / text_bg_color"},
                "author": {"type": "integer"},
                "dry_run": {"type": "boolean", "description": "只返回标题/HTML/分类标签/专题：不写站点、不传媒体库、不写 state（仍需联网抓镜像与图片做检测）"},
                "ai_marker": {"type": "boolean", "description": "是否写入 AI 标识（默认取 config.article.ai_marker.enabled）"},
                "ai_note": {"type": "string", "description": "覆盖文首 AI 声明文案"},
                "ai_badge": {"type": "string", "description": "覆盖文首 AI 胶囊文案（默认 AI 自动化整理发布）"},
                "auto_images": {"type": "boolean", "description": "没有图片时自动搜图+检测+上传"},
                "auto_share": {"type": "boolean", "description": "缺链接时自动调 share_links"},
                "force": {"type": "boolean"},
            },
            ["num"],
        ),
    },
    {
        "name": "pipeline_status",
        "description": "查询批次状态：已完成阶段、成品分卷、链接、文章与下一步。",
        "inputSchema": _schema(
            {
                "num": {"type": "string", "description": "只看某个编号；不传则列全部"},
                "include_logs": {"type": "boolean", "description": "附带每个编号的日志尾部"},
            }
        ),
    },
    {
        "name": "mark_existing_articles",
        "description": "给已发布文章补 AI 标识（顶部标签 + 文首声明 + AI生成 标签 + post meta），幂等；需要 bridge 模式。会改正文，建议先 dry_run。",
        "inputSchema": _schema(
            {
                "post_ids": {"type": "array", "items": {"type": "integer"}, "description": "要补标的文章 ID"},
                "note": {"type": "string", "description": "覆盖文首 AI 声明文案"},
                "tag": {"type": "string", "description": "标签名，默认 AI生成"},
                "dry_run": {"type": "boolean", "description": "只预览会改哪些，不写站点"},
            },
            ["post_ids"],
        ),
    },
]

HANDLERS: dict[str, Callable[[ToolContext, dict], dict]] = {
    "collect_requests": collect_requests,
    "dedupe_against_site": dedupe_against_site,
    "search_sources": search_sources,
    "screen_images": screen_images,
    "build_package": build_package,
    "upload_baidu": upload_baidu,
    "upload_quark": upload_quark,
    "share_links": share_links,
    "create_article": create_article,
    "pipeline_status": pipeline_status,
    "mark_existing_articles": mark_existing_articles,
}


def call_tool(ctx: ToolContext, name: str, args: dict) -> dict:
    handler = HANDLERS.get(name)
    if not handler:
        raise ToolError(f"未知工具：{name}")
    try:
        return handler(ctx, args or {})
    except (ToolError, PipelineError, ProviderError):
        raise
    except Exception as exc:  # noqa: BLE001 - 统一包成可读错误交给 MCP
        raise ToolError(f"{name} 执行失败：{type(exc).__name__}: {exc}") from exc
