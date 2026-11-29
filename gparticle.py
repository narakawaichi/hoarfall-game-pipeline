# -*- coding: utf-8 -*-
"""文章生成：Gutenberg 区块 + 下载链接加密 + 源站简介抓取。

正文结构对齐可重用区块 11380「百度加夸克双端下载最新」；
如站点上的区块内容含 {{QUARK1}} 这类占位符，可直接套用区块并将链接填进去。
"""
from __future__ import annotations

import base64
import html
import re
from typing import Iterable

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_TAG_MAP: list[tuple[tuple[str, ...], list[str]]] = [
    (("SLG",), ["SLG"]),
    (("RPG",), ["RPG"]),
    (("ADV",), ["ADV"]),
    (("ACT",), ["ACT"]),
    (("3D",), ["3D"]),
    (("动态",), ["动态"]),
    (("官中", "官方中文", "steam官中"), ["官中"]),
    (("汉化", "AI汉化", "机翻"), ["汉化"]),
    (("日式", "日系"), ["日式"]),
    (("欧美",), ["欧美"]),
    (("亚洲",), ["亚洲"]),
    (("NTR",), ["NTR"]),
    (("后宫",), ["后宫"]),
    (("养成",), ["养成"]),
    (("沙盒",), ["沙盒"]),
    (("像素",), ["像素"]),
    (("巨乳", "爆乳"), ["巨乳"]),
    (("触摸", "互动"), ["互动"]),
    (("作弊",), ["作弊"]),
    (("存档",), ["存档"]),
    (("更新",), ["更新"]),
    (("精品",), []),
    (("爆款",), []),
]

# 与 batch.py 中内联的提示区一致，对应 wp_block 11380 的结构。
PROMO_BLOCK = '''<div style="margin:24px 0;padding:18px 20px;border-radius:12px;background:linear-gradient(135deg,#fff5e1 0%,#ffe6f0 100%);border:2px dashed #ff9f43;box-shadow:0 4px 14px rgba(255,159,67,.15);font-size:15px;line-height:1.9;color:#3d3d3d;">
  <p style="margin:0 0 10px;font-weight:700;font-size:16px;color:#e8590c;">(๑•̀ㅂ•́)و✧ 好消息！本站已支持PC用户登录账号免扫码转存啦～</p>
  <p style="margin:0 0 10px;"><strong><span style="color:#e8590c;font-weight:700;">※ 温馨提示：</span>如果是分卷文件，记得两个都要下喵！下载完成后把里面的文件丢到同一个目录下再解压就行啦 (｡･ω･｡)</strong></p>
  <p style="margin:0;"><strong><span style="color:#e8590c;font-weight:700;">※ 手机党福利：</span>本站已兼容 PC 压缩包文件在手机上正常解压，详情教程请看 → <a href="https://www.hoarfall.com/2427.html" target="_blank" rel="noopener" style="color:#1971c2;font-weight:700;text-decoration:underline;">戳我戳我 (≧∇≦)ﾉ</a></strong></p>
</div>'''

DROP_LABELS = {
    "ACG游戏姬", "Light", "Dark", "Auto", "Telegram频道", "首页", "备用网址", "游戏", "AZ", "PC",
    "全年龄", "全年龄AZ", "全年龄PC", "初元API", "解压说明", "工具", "免责声明", "发布页",
    "主题颜色切换", "POST", "文章导读", "查看评论列表", "取消回复", "访客", "未填写邮箱",
    "[填写昵称邮箱后可以评论]", "输入信息", "表情", "颜文字", "仅作者可见", "发表评论",
    "插入代码", "×", "插入", "小黄油,galgame,cos福利… 免费下载！",
}

DOWNLOAD_MARKERS = ("百度网盘：", "移动云盘：", "UC网盘：", "夸克网盘：", "阿里云盘：", "百度网盘", "夸克网盘")


def enc(url: str, prefix: str) -> str:
    """下载链接加密跳转；prefix 只从配置读（gpconfig 的 wordpress.link_encrypt_prefix）。"""
    if not prefix:
        raise ValueError("缺少加密前缀：config.json 的 wordpress.link_encrypt_prefix")
    raw = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")
    return prefix.rstrip("/") + "/" + raw


def tags_of(title: str, tag_map: list | None = None) -> list[str]:
    mapping = tag_map or DEFAULT_TAG_MAP
    tags: list[str] = []
    lowered = title.lower()
    for keys, adds in mapping:
        if any(str(k).lower() in lowered for k in keys):
            for tag in adds:
                if tag not in tags:
                    tags.append(tag)
    return tags[:8]


def _strip_html(text: str) -> str:
    text = re.sub(r"<script[\s\S]*?</script>", "", text, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|figure|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "\n", text)
    return html.unescape(text)


def html_to_lines(raw_html: str, max_lines: int = 120) -> list[str]:
    """从源站/镜像文章页提取简介段落，截断到下载区之前。"""
    start = raw_html.find('class="article-content"')
    if start < 0:
        for marker in ('class="entry-content"', "<main", "<article"):
            start = raw_html.find(marker)
            if start >= 0:
                break
    seg = raw_html[start : start + 300000] if start >= 0 else raw_html
    seg = re.sub(r"<(script|style|nav|footer|aside|header)[\s\S]*?</\1>", "", seg, flags=re.I)
    seg = re.sub(r"<h1[\s\S]*?</h1>", "", seg, flags=re.I)
    seg = re.sub(r'<p class="meta"[\s\S]*?</p>', "", seg, flags=re.I)
    lines: list[str] = []
    for line in _strip_html(seg).split("\n"):
        line = line.strip()
        if not line or line in DROP_LABELS:
            continue
        if re.match(r"^\d{4}年\d{1,2}月\d{1,2}日$", line) or re.match(r"^\d+$", line):
            continue
        if len(line) > 400:
            line = line[:400]
        lines.append(line)
        if len(lines) >= max_lines:
            break
    for cut in DOWNLOAD_MARKERS:
        for idx, line in enumerate(lines):
            if line.startswith(cut):
                return lines[:idx]
    return lines


def fetch_intro(url: str, referer: str = "", max_lines: int = 120, timeout: int = 40) -> list[str]:
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or r.encoding
    return html_to_lines(r.text, max_lines=max_lines)


def _p(text: str) -> str:
    safe = html.escape(text, quote=False)
    return '<!-- wp:paragraph -->\n<p>%s</p>\n<!-- /wp:paragraph -->' % safe


def _download_block(label: str, color: str, plat: str, link1: str, link2: str) -> list[str]:
    return [
        '<!-- wp:paragraph -->\n<p><strong><mark style="background-color:rgba(0, 0, 0, 0)" class="has-inline-color has-%s-color">%s</mark>%s下载</strong></p>\n<!-- /wp:paragraph -->'
        % (color, label, plat),
        '<!-- wp:paragraph -->\n<p><strong>分卷一</strong>：–&gt; <strong><a href="%s">点击下载</a></strong> &lt;–<br><strong>分卷二</strong>：–&gt; <strong><a href="%s">点击下载</a></strong> &lt;–</p>\n<!-- /wp:paragraph -->'
        % (link1, link2),
    ]


def build_article(
    game: str,
    num: str,
    plat: str,
    image_urls: Iterable[str],
    quark_links: Iterable[str],
    baidu_links: Iterable[str],
    intro_lines: Iterable[str],
    enc_prefix: str = "",
    template_block: str = "",
) -> str:
    quark = [enc(u, enc_prefix) for u in list(quark_links)[:2]]
    baidu = [enc(u, enc_prefix) for u in list(baidu_links)[:2]]
    images = [u for u in image_urls if u][:5]
    intro = [line for line in intro_lines if line]

    if template_block and "{{QUARK1}}" in template_block:
        block = template_block
        block = block.replace("{{TITLE}}", html.escape(game, quote=False))
        block = block.replace("{{PLAT}}", plat)
        block = block.replace("{{QUARK1}}", quark[0] if len(quark) > 0 else "#")
        block = block.replace("{{QUARK2}}", quark[1] if len(quark) > 1 else "#")
        block = block.replace("{{BAIDU1}}", baidu[0] if len(baidu) > 0 else "#")
        block = block.replace("{{BAIDU2}}", baidu[1] if len(baidu) > 1 else "#")
        block = block.replace(
            "{{IMAGES}}",
            "\n".join(
                '<!-- wp:image {"sizeSlug":"large","linkDestination":"none"} -->\n'
                '<figure class="wp-block-image size-large"><img src="%s" alt="%s"/></figure>\n'
                "<!-- /wp:image -->" % (u, html.escape(game, quote=False))
                for u in images
            ),
        )
        block = block.replace("{{INTRO}}", "\n\n".join(_p(x) for x in intro))
        return block

    blocks: list[str] = ['<!-- wp:heading {"level":3} -->\n<h3 class="wp-block-heading">下载地址</h3>\n<!-- /wp:heading -->']
    if len(quark) >= 2:
        blocks.extend(_download_block("夸克", "vivid-cyan-blue", plat, quark[0], quark[1]))
    if len(baidu) >= 2:
        blocks.extend(_download_block("百度", "vivid-green-cyan", plat, baidu[0], baidu[1]))
    blocks.append(PROMO_BLOCK)
    blocks.append('<!-- wp:heading {"level":3} -->\n<h3 class="wp-block-heading">游戏图片</h3>\n<!-- /wp:heading -->')
    for url in images:
        blocks.append(
            '<!-- wp:image {"sizeSlug":"large","linkDestination":"none"} -->\n'
            '<figure class="wp-block-image size-large"><img src="%s" alt="%s"/></figure>\n'
            "<!-- /wp:image -->" % (url, html.escape(game, quote=False))
        )
    blocks.append('<!-- wp:heading {"level":3} -->\n<h3 class="wp-block-heading">游戏介绍</h3>\n<!-- /wp:heading -->')
    for line in intro:
        blocks.append(_p(line))
    return "\n\n".join(blocks)


def _wp_esc_html(text: str) -> str:
    """对齐 WordPress esc_html（ENT_QUOTES）：单双引号也要转义。"""
    return html.escape(text, quote=False).replace('"', "&quot;").replace("'", "&#039;")


def ai_badge_block(text: str = "") -> str:
    """文首 AI 胶囊标签；HTML 必须与 PHP gp_bridge_ai_badge_html 逐字节一致。"""
    text = (text or "").strip() or "AI 自动化整理发布"
    return (
        '<!-- wp:paragraph {"className":"gp-ai-badge"} -->\n'
        '<p class="gp-ai-badge" style="display:inline-block;margin:0 0 16px;padding:3px 10px;'
        'border-radius:999px;background:#f1f3f5;color:#666;font-size:12px;'
        'border:1px solid #e2e5e8;">' + _wp_esc_html(text) + '</p>\n'
        '<!-- /wp:paragraph -->'
    )


def ai_note_block(note: str = "") -> str:
    """文首 AI 声明：可见、可被主题样式覆盖，不依赖主题改动。"""
    text = (note or "").strip() or "本文由 AI 自动化流程整理并上传。"
    return (
        '<!-- wp:paragraph {"className":"gp-ai-note"} -->\n'
        '<p class="gp-ai-note" style="color:#8a8a8a;font-size:13px;line-height:1.7;'
        'border-top:1px dashed #ddd;padding-top:10px;margin-top:24px;">'
        "<strong>AI 声明：</strong>%s</p>\n"
        "<!-- /wp:paragraph -->" % _wp_esc_html(text)
    )


def ai_front(note: str = "", badge: str = "") -> str:
    """文首 AI 标识：badge + 空行 + note，顺序与 bridge mark-ai 一致。"""
    return ai_badge_block(badge) + "\n\n" + ai_note_block(note)


def article_title(num: str, game: str, plat: str, prefix: str | None = None) -> str:
    if prefix is None:
        prefix = "【PC+安卓直装】" if plat.upper().replace(" ", "") == "PC+PE" else "【PC】"
    return "%s%s %s" % (prefix, num, game)
