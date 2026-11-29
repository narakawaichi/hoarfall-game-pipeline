# -*- coding: utf-8 -*-
"""下载 → 逐层解压 → 删引流 → 重组 → 7z 分卷 → 出成品。

移植自 E:\\AI\\game-pipeline\\pipeline.py（保持同样的目录结构与命令），差异：
1. 修掉 restructure 的 shutil.move 目标已存在问题（原版在 369 上炸过）；
2. 下载、解压、压缩都带幂等跳过与明确错误；
3. 输出结构化结果，供 MCP 工具和状态文件使用；
4. 分卷后强制校验至少 2 卷。

若 config 里 paths.pipeline_script 指向原版 pipeline.py，tools.build_package
也可以走 subprocess 调用原版（pipeline_mode=auto/subprocess）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from typing import Callable

from providers.base import ProviderError


class PipelineError(RuntimeError):
    pass


MAGIC = {b"Rar!\x1a\x07": "rar", b"PK\x03\x04": "zip", b"7z\xbc\xaf\x27\x1c": "7z"}
VOL_RE = re.compile(r"^(.*)\.(z\d{2}|r\d{2}|\d{3})$", re.I)
BOX_RE = re.compile(r"^(?:PC|AZ|PE|PCZ|ANDROID)[A-Z]?\d{5,}$", re.I)


def _run(args: list[str], timeout: int) -> tuple[int, str]:
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _same_file(a: str, b: str) -> bool:
    """同名同尺寸时再比内容，避免把内容不同的文件当重复删掉。"""
    import hashlib

    def digest(path: str) -> str:
        h = hashlib.md5()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    try:
        return digest(a) == digest(b)
    except OSError:
        return False


class PipelineEngine:
    def __init__(
        self,
        cfg,
        cloud,
        state,
        logger: Callable[[str], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ):
        self.cfg = cfg
        self.cloud = cloud
        self.state = state
        self.log = logger or (lambda msg: None)
        # 取消检查：MCP 客户端发 notifications/cancelled 后，逐文件 / 逐层循环里尽快退出。
        self.cancel = cancel or (lambda: False)
        self.bz = cfg.path("paths.bandizip")
        if not self.bz or not os.path.exists(self.bz):
            raise PipelineError(f"Bandizip 不存在：{self.bz or '(未配置 paths.bandizip)'}")
        self.work = cfg.path("paths.work_root")
        if not self.work:
            raise PipelineError("config.json 缺少 paths.work_root")
        self.dl_base = os.path.join(self.work, "dl")
        self.ex_base = os.path.join(self.work, "extract")
        self.pack_base = os.path.join(self.work, "pack")
        self.out_base = os.path.join(self.work, "out")
        self.dest_base = cfg.path("paths.download_dir")
        self.upload_root = str(cfg.get("baidu.upload_root", "/游戏补档")).rstrip("/") or "/"
        self.pack_cfg = cfg.get("pack") or {}
        self.vol_mb = int(self.pack_cfg.get("volume_mb", 2048))
        max_vol_mb = int(self.pack_cfg.get("max_volume_mb") or 0)
        if max_vol_mb > 0:
            self.vol_mb = min(self.vol_mb, max_vol_mb)
        self.level = int(self.pack_cfg.get("level", 5))
        self.min_volumes = int(self.pack_cfg.get("min_volumes", 2))
        self.bz_timeout = int(self.pack_cfg.get("timeout", 14400))

    # ---- 定位 ----
    def resolve_folder(self, num: str) -> str:
        dirs = [it for it in self.cloud.list_dir(self.upload_root) if it["is_dir"]]
        exact = [d["name"] for d in dirs if d["name"].endswith(str(num))]
        if not exact:
            raise PipelineError(
                f"百度 {self.upload_root} 下没有以 {num} 结尾的文件夹；"
                f"现有：{', '.join(d['name'] for d in dirs[:15])}"
            )
        if len(exact) > 1:
            raise PipelineError(f"编号 {num} 匹配到多个文件夹：{exact}；请显式传 folder")
        return exact[0]

    def _remote_folder(self, folder: str) -> str:
        return self.upload_root + "/" + folder.strip("/")

    # ---- 1 下载 ----
    def download_all(self, folder: str) -> str:
        dl = os.path.join(self.dl_base, folder)
        os.makedirs(dl, exist_ok=True)
        remote = self._remote_folder(folder)
        files = self.cloud.walk(remote)
        if not files:
            raise PipelineError(f"百度目录为空：{remote}")
        total = sum(f["size"] for f in files)
        self.log(f"待下载 {len(files)} 个文件，共 {total / 1024 ** 3:.2f} GB")
        started = time.time()
        for f in files:
            if self.cancel():
                raise PipelineError(f"已被用户取消（下载 {f['name']} 前）")
            dest = os.path.join(dl, f["name"])
            result = self.cloud.download_file(f["path"], dest, size=f["size"])
            if result.get("skipped"):
                self.log(f"  跳过已存在 {f['name']}")
            else:
                self.log(f"  下载 {f['name']} {result['size'] / 1024 ** 2:.0f} MB")
        self.log(f"下载完成，用时 {time.time() - started:.0f}s")
        return dl

    # ---- 2 逐层解压 ----
    @staticmethod
    def kind_of(path: str) -> str:
        try:
            with open(path, "rb") as fh:
                head = fh.read(8)
            for magic, kind in MAGIC.items():
                if head.startswith(magic):
                    return kind
        except OSError:
            pass
        return "unknown"

    @classmethod
    def find_next_archive(cls, directory: str) -> str | None:
        try:
            entries = [os.path.join(directory, e) for e in os.listdir(directory)]
        except OSError:
            return None
        if len(entries) == 1:
            entry = entries[0]
            if os.path.isfile(entry) and cls.kind_of(entry) != "unknown":
                return entry
            if os.path.isdir(entry):
                inner = [os.path.join(entry, x) for x in os.listdir(entry)]
                if len(inner) == 1 and os.path.isfile(inner[0]) and cls.kind_of(inner[0]) != "unknown":
                    return inner[0]
        return None

    def unwrap(self, archive: str, workdir: str) -> str:
        os.makedirs(workdir, exist_ok=True)
        cur = archive
        last = workdir
        for depth in range(8):
            if self.cancel():
                raise PipelineError(f"已被用户取消（解压第 {depth + 1} 层前）")
            out = os.path.join(workdir, "L%d" % depth)
            os.makedirs(out, exist_ok=True)
            rc, msg = _run([self.bz, "x", "-y", "-o:" + out, cur], self.bz_timeout)
            produced = os.listdir(out)
            if rc != 0 and not produced:
                self.log(f"  解压失败 L{depth} {os.path.basename(cur)}：{msg[-200:]}")
                raise PipelineError(f"解压失败：{os.path.basename(cur)}（Bandizip 退出码 {rc}）")
            last = out
            nxt = self.find_next_archive(out)
            if not nxt:
                return out
            self.log(f"  第 {depth + 1} 层 → {os.path.basename(nxt)}")
            cur = nxt
        return last

    def extract_all(self, folder: str, dl: str) -> list[dict]:
        ex = os.path.join(self.ex_base, folder)
        if os.path.isdir(ex):
            shutil.rmtree(ex, ignore_errors=True)
        os.makedirs(ex, exist_ok=True)
        top = [f for f in os.listdir(dl) if os.path.isfile(os.path.join(dl, f))]
        mains: list[str] = []
        for name in top:
            m = VOL_RE.match(name)
            if m:
                base = m.group(1)
                if any(
                    x.lower().startswith(base.lower()) and not VOL_RE.match(x)
                    for x in top
                ):
                    continue
            mains.append(name)
        if not mains:
            raise PipelineError(f"下载目录没有可解压的主压缩包：{dl}")
        self.log(f"主压缩包：{mains}")
        parts: list[dict] = []
        for idx, name in enumerate(sorted(mains)):
            final = self.unwrap(os.path.join(dl, name), os.path.join(ex, "part%d" % idx))
            parts.append({"src": name, "dir": final})
            self.log(f"解包完成 {name} → {final}")
        return parts

    # ---- 3 删引流 ----
    def is_leak(self, name: str) -> bool:
        rules = self.cfg.get("leak_rules") or {}
        lowered = name.lower()
        for keyword in rules.get("name_keywords") or []:
            if str(keyword).lower() in lowered:
                return True
        for ext in rules.get("extensions") or []:
            if lowered.endswith(str(ext).lower()):
                return True
        return False

    def clean_leaks(self, dirs: list[str]) -> list[str]:
        removed: list[str] = []
        for base in dirs:
            for root, dnames, fnames in os.walk(base, topdown=True):
                for dname in list(dnames):
                    if self.is_leak(dname):
                        path = os.path.join(root, dname)
                        shutil.rmtree(path, ignore_errors=True)
                        removed.append(os.path.relpath(path, base) + "/")
                        dnames.remove(dname)
                for fname in fnames:
                    if self.is_leak(fname):
                        path = os.path.join(root, fname)
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                        removed.append(os.path.relpath(path, base))
        self.log(f"删除引流项 {len(removed)} 个")
        for item in removed[:30]:
            self.log("  - " + item)
        left: list[str] = []
        for base in dirs:
            for root, dnames, fnames in os.walk(base):
                for dname in dnames:
                    if self.is_leak(dname):
                        left.append(os.path.join(root, dname))
                for fname in fnames:
                    if self.is_leak(fname):
                        left.append(os.path.join(root, fname))
        if left:
            raise PipelineError(f"引流文件删除后仍有残留：{left[:5]}")
        has_file = any(
            files for base in dirs for _, _, files in os.walk(base)
        )
        if not has_file:
            raise PipelineError("删除引流项后所有解压目录都为空，检查 leak_rules 是否误杀")
        return removed

    # ---- 4 重组 ----
    def _merge_move(self, src: str, dst: str) -> None:
        os.makedirs(dst, exist_ok=True)
        for entry in os.listdir(src):
            s = os.path.join(src, entry)
            d = os.path.join(dst, entry)
            if not os.path.exists(d):
                shutil.move(s, d)
            elif os.path.isdir(s) and os.path.isdir(d):
                self._merge_move(s, d)
            elif os.path.isfile(s) and os.path.isfile(d):
                # 同名文件：内容一致才算重复；不一致的保留两份，不静默覆盖。
                if os.path.getsize(s) == os.path.getsize(d) and _same_file(s, d):
                    os.remove(s)
                    self.log(f"  重复文件跳过 {entry}")
                else:
                    n = 1
                    while os.path.exists(f"{d}.dup{n}"):
                        n += 1
                    shutil.move(s, f"{d}.dup{n}")
                    self.log(f"  同名文件内容不同，保留为 {entry}.dup{n}")
            else:
                n = 1
                alt = f"{d}.alt{n}"
                while os.path.exists(alt):
                    n += 1
                    alt = f"{d}.alt{n}"
                shutil.move(s, alt)

    def restructure(self, num: str, plat: str, parts: list[dict]) -> str:
        out = os.path.join(self.pack_base, str(num))
        if os.path.isdir(out):
            shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out)
        for part in parts:
            src = part["dir"]
            for _ in range(3):
                subs = os.listdir(src)
                if len(subs) == 1 and os.path.isdir(os.path.join(src, subs[0])) and BOX_RE.match(subs[0]):
                    self.log(f"  去掉源站外壳 {subs[0]}")
                    src = os.path.join(src, subs[0])
                else:
                    break
            upper = part["src"].upper()
            target = "PC" + str(num)
            if upper.startswith("AZ") or "安卓" in part["src"] or "ANDROID" in upper:
                target = "PE" + str(num)
            self._merge_move(src, os.path.join(out, target))

        pe = os.path.join(out, "PE" + str(num))
        pc = os.path.join(out, "PC" + str(num))
        if plat.upper().replace(" ", "") == "PC" and os.path.isdir(pe):
            self._merge_move(pe, pc)
            os.rmdir(pe)
        if not os.path.isdir(pc) and os.path.isdir(pe):
            os.rename(pe, pc)
        if not os.path.isdir(pc) or not os.listdir(pc):
            raise PipelineError("重组后 PC 目录为空，检查解压结果与 plat 参数")

        for url_file in self.cfg.get("download_url_files") or []:
            if not os.path.exists(url_file):
                raise PipelineError(f"download_url_files 里的文件不存在：{url_file}")
            shutil.copyfile(url_file, os.path.join(out, os.path.basename(url_file)))
        return out

    # ---- 5 压缩 ----
    def pack(self, num: str, src_dir: str) -> tuple[list[str], int]:
        os.makedirs(self.out_base, exist_ok=True)

        def clean() -> None:
            for name in os.listdir(self.out_base):
                if name.startswith(str(num) + "."):
                    os.remove(os.path.join(self.out_base, name))

        def do(volume_mb: int) -> tuple[list[str], int, float]:
            clean()
            started = time.time()
            rc, msg = _run(
                [
                    self.bz,
                    "c",
                    "-fmt:7z",
                    "-v:%dMB" % volume_mb,
                    "-l:%d" % self.level,
                    "-y",
                    os.path.join(self.out_base, str(num) + ".7z"),
                    src_dir,
                ],
                self.bz_timeout,
            )
            files = sorted(
                f for f in os.listdir(self.out_base) if f.startswith(str(num) + ".")
            )
            if rc != 0 or not files:
                raise PipelineError(f"7z 压缩失败（退出码 {rc}）：{msg[-300:]}")
            total = sum(os.path.getsize(os.path.join(self.out_base, f)) for f in files)
            return files, total, time.time() - started

        files, total, elapsed = do(self.vol_mb)
        if len(files) < self.min_volumes:
            half = max(64, int(total / 1024 / 1024 / 2) + 2)
            self.log(f"不足 {self.min_volumes} 卷，按 {half}MB 均分重压")
            files, total, elapsed = do(half)
        if len(files) < self.min_volumes:
            raise PipelineError(f"压缩后仍只有 {len(files)} 卷，无法满足分卷要求")
        self.log(f"打包完成：{len(files)} 卷，{total / 1024 ** 2:.1f} MB，{elapsed:.0f}s")
        return files, total

    # ---- 6 出成品 ----
    def copy_to_dest(self, name: str, num: str, files: list[str]) -> str:
        dest = os.path.join(self.dest_base, "%s%s" % (name, num))
        os.makedirs(dest, exist_ok=True)
        for fname in files:
            shutil.copyfile(os.path.join(self.out_base, fname), os.path.join(dest, fname))
        src_tree = os.path.join(self.pack_base, str(num))
        dst_tree = os.path.join(dest, str(num))
        if os.path.isdir(dst_tree):
            shutil.rmtree(dst_tree, ignore_errors=True)
        shutil.copytree(src_tree, dst_tree)
        return dest

    # ---- 全流程 ----
    def run(
        self,
        num: str,
        folder: str,
        plat: str,
        name: str = "",
        clean_raw: bool = False,
    ) -> dict:
        num = str(num)
        started = time.time()
        name = name or folder.replace(num, "")
        self.log(f"=== [{num}] {folder} plat={plat} name={name}")
        dl = self.download_all(folder)
        parts = self.extract_all(folder, dl)
        removed = self.clean_leaks([p["dir"] for p in parts])
        src_dir = self.restructure(num, plat, parts)
        files, total = self.pack(num, src_dir)
        dest = self.copy_to_dest(name, num, files)
        if clean_raw:
            shutil.rmtree(dl, ignore_errors=True)
            shutil.rmtree(os.path.join(self.ex_base, folder), ignore_errors=True)
            self.log("已清理原始下载与解压中间产物")
        groups = split_volumes(files)
        return {
            "num": num,
            "folder": folder,
            "name": name,
            "plat": plat,
            "dest": dest,
            "volumes": files,
            "volume_bytes": total,
            "groups": groups,
            "leaks_removed": removed,
            "elapsed_seconds": round(time.time() - started, 1),
        }


def split_volumes(files: list[str]) -> dict[str, list[str]]:
    """Z01 只放 .001，Z02 放 .002 及之后。"""
    ordered = sorted(files)
    if not ordered:
        raise PipelineError("没有分卷文件")
    return {"Z01": ordered[:1], "Z02": ordered[1:]}
