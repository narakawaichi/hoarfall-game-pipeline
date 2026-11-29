# -*- coding: utf-8 -*-
"""图片处理：下载 → NudeNet 露点检测 → 过滤 → 上传媒体库。

NudeNet 的 320n.onnx 随包离线提供（nudenet>=3.4），不需要联网下载模型。
OpenCV/NudeNet 对中文路径不稳，所以所有中间文件都落在 ASCII 目录、ASCII 文件名。
"""
from __future__ import annotations

import io
import os
import re
import tempfile
import time

import requests

from providers.base import ProviderError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _ascii_dir(preferred: str = "", work_root: str = "") -> str:
    # 顺序：显式配置 → work_root/ascii_tmp（通常在 D 盘）→ 系统临时目录兜底。
    candidates = [preferred, os.path.join(work_root, "ascii_tmp") if work_root else "", tempfile.gettempdir()]
    for path in candidates:
        if not path:
            continue
        try:
            os.makedirs(path, exist_ok=True)
            if all(ord(ch) < 128 for ch in os.path.abspath(path)):
                return os.path.abspath(path)
        except OSError:
            continue
    raise ProviderError(
        "找不到可写的 ASCII 临时目录，请在 config.json 设置 paths.ascii_tmp（或让 paths.work_root 指向纯 ASCII 路径）"
    )


def _ext_of(url: str, content_type: str) -> str:
    m = re.search(r"\.(webp|png|jpe?g|gif|bmp)(?:[?#]|$)", url, re.I)
    if m:
        return "." + m.group(1).lower().replace("jpeg", "jpg")
    ct = (content_type or "").split(";")[0].strip().lower()
    return {
        "image/webp": ".webp",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
    }.get(ct, ".jpg")


class ImageScreener:
    BANNED_DEFAULT = [
        "FEMALE_GENITALIA_EXPOSED",
        "MALE_GENITALIA_EXPOSED",
        "FEMALE_BREAST_EXPOSED",
        "BUTTOCKS_EXPOSED",
        "ANUS_EXPOSED",
    ]

    def __init__(self, cfg):
        self.cfg = cfg
        self.threshold = float(cfg.get("images.threshold", 0.35))
        self.max_per_post = int(cfg.get("images.max_per_post", 5))
        self.blocked = set(cfg.get("images.blocked_classes") or self.BANNED_DEFAULT)
        self.timeout = int(cfg.get("images.download_timeout", 40))
        self.min_bytes = int(cfg.get("images.min_bytes", 2048))
        self.tmp_dir = _ascii_dir(cfg.path("paths.ascii_tmp", ""), cfg.path("paths.work_root", ""))
        self._detector = None

    # ---- 检测器 ----
    def detector(self):
        if self._detector is not None:
            return self._detector
        try:
            from nudenet import NudeDetector
        except ImportError as exc:
            raise ProviderError("缺少 nudenet：pip install nudenet onnxruntime") from exc
        model = self.cfg.path("images.nudenet_model") if self.cfg.get("images.nudenet_model") else None
        try:
            self._detector = NudeDetector(model_path=model) if model else NudeDetector()
        except Exception as exc:  # noqa: BLE001 - 模型加载失败要能说清原因
            raise ProviderError(f"NudeNet 模型加载失败：{exc}") from exc
        return self._detector

    # ---- 下载 ----
    def download(self, url: str, index: int, referer: str = "") -> dict:
        headers = {"User-Agent": UA}
        if referer:
            headers["Referer"] = referer
        try:
            r = requests.get(url, headers=headers, timeout=self.timeout, stream=True)
            r.raise_for_status()
            content = r.content
        except requests.RequestException as exc:
            raise ProviderError(f"图片下载失败：{url}：{exc}") from exc
        if len(content) < self.min_bytes:
            raise ProviderError(f"图片过小（{len(content)} 字节），疑似占位图：{url}")
        ext = _ext_of(url, r.headers.get("Content-Type", ""))
        path = os.path.join(self.tmp_dir, f"gp_{int(time.time())}_{index}{ext}")
        with open(path, "wb") as fh:
            fh.write(content)
        width = height = 0
        try:
            from PIL import Image

            with Image.open(io.BytesIO(content)) as im:
                width, height = im.size
                if width < 120 or height < 120:
                    raise ProviderError(f"图片尺寸异常 {width}x{height}：{url}")
        except ImportError:
            pass
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 - 不是图片就丢掉
            raise ProviderError(f"无法解码图片：{url}：{exc}") from exc
        return {"url": url, "local": path, "bytes": len(content), "width": width, "height": height}

    # ---- 检测 ----
    def check(self, local_path: str) -> list[dict]:
        detections = self.detector().detect(local_path)
        hits = []
        for det in detections or []:
            label = det.get("class") or det.get("label") or ""
            score = float(det.get("score") or 0)
            if label in self.blocked and score >= self.threshold:
                hits.append({"class": label, "score": round(score, 4), "box": det.get("box")})
        return hits

    # ---- 主流程 ----
    def screen(
        self,
        images: list[str],
        cover: str = "",
        upload: bool = False,
        site=None,
        post_id: int = 0,
        referer: str = "",
        max_images: int | None = None,
        keep_local: bool = False,
    ) -> dict:
        limit = int(max_images or self.max_per_post)
        ordered: list[str] = []
        if cover:
            ordered.append(cover)
        for url in images:
            if url and url not in ordered:
                ordered.append(url)

        kept: list[dict] = []
        removed: list[dict] = []
        errors: list[dict] = []
        local_to_clean: list[str] = []

        for idx, url in enumerate(ordered):
            if len(kept) >= limit:
                break
            try:
                item = self.download(url, idx, referer)
            except ProviderError as exc:
                errors.append({"url": url, "error": str(exc)})
                continue
            local_to_clean.append(item["local"])
            try:
                hits = self.check(item["local"])
            except ProviderError:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append({"url": url, "error": f"检测失败：{exc}"})
                try:
                    os.remove(item["local"])
                except OSError:
                    pass
                continue
            if hits:
                removed.append({"url": url, **item, "hits": hits})
                try:
                    os.remove(item["local"])
                except OSError:
                    pass
                continue
            entry = {k: v for k, v in item.items() if k != "local"}
            if keep_local:
                entry["local"] = item["local"]
            if upload and site is not None:
                try:
                    with open(item["local"], "rb") as fh:
                        data = fh.read()
                    name = os.path.basename(item["local"])
                    media = site.upload_media(data=data, filename=name, post_id=post_id)
                    entry["attachment_id"] = media.get("id")
                    entry["att_url"] = media.get("url")
                except (ProviderError, OSError) as exc:
                    errors.append({"url": url, "error": f"媒体库上传失败：{exc}"})
                    entry["upload_error"] = str(exc)
                    kept.append(entry)
                    continue
            kept.append(entry)

        if not keep_local:
            for path in local_to_clean:
                try:
                    os.remove(path)
                except OSError:
                    pass

        return {
            "kept": kept,
            "removed": removed,
            "errors": errors,
            "threshold": self.threshold,
            "blocked_classes": sorted(self.blocked),
            "cover_first": bool(cover),
        }
