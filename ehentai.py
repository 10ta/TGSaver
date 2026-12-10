"""e-hentai / exhentai 图库：链接 → 图库频道里的一条封面帖 + 评论区里的全部图片 + zip。

  抓取  图库页（标题、分类、标签、评分、收藏数、上传者说明、每一页的地址）
        → 每页的看图页 → 图片。全部解析 HTML，e-hentai 和 exhentai 结构一样。
  原图  看图页默认显示 1280px 的缩小图（新版是 webp）。页面上有「Download original」
        链接时那才是原图，要登录（EH_COOKIE）才能下，还会消耗账号的图片配额；
        没有这个链接的页，显示的那张本来就是原图。原图下不了（没登录、配额、GP 不够）
        就单页退回缩小图，zip 的说明里注明有几张不是原图、为什么。
  发布  图片不出 Telegram：EH_CHANNEL 是一个挂了评论群的私有频道。
        bot 发封面帖（第一页 + 标题标签 + 按钮），user 账号在它的评论区里发
        ① 简介（全部标签、上传者说明）② 每 10 页一个相册 ③ zip。
        本人私聊里只收到复制过去的封面（多一个「浏览」按钮，直达评论区）和 zip。
        评论区的照片只为浏览（Telegram 会压到 2560px），原图都在 zip 里。
  临时  图片下到 TMP_DIR/a<任务号>_eh/，发完、打包完就删；重启时没做完的任务接着用。
  节流  读 e-hentai 网页（图库页、看图页）全局间隔 EH_INTERVAL 秒，翻太快会被临时封 IP；
        图片从 H@H 节点下，不算网页，EH_CONCURRENCY 张并行。
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import itertools
import json
import logging
import os
import re
import shutil
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

import streamer
from config import CFG
from stallguard import touch
from tweet import to_hashtag

log = logging.getLogger("eh")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
      "Gecko/20100101 Firefox/133.0")
OWNER_ONLY = "e-hentai 图库仅机主可用。"
COMMENT_MAX = 3000       # 上传者说明最多带这么多字
CAPTION_MAX = 1024       # 封面说明的上限（bot 发的图片说明）
TEXT_MAX = 4000          # 简介正文上限（Telegram 4096，留点余量）
TAGS_PER_NS = 30         # 封面引用块里每个命名空间最多列这么多个标签
TAGS_HEAD = 8            # 封面上单独成行的（作者、角色……）最多这么多个，多的写「+N」，全部在简介里
RETRIES = 3              # 单张图换节点重试的次数
ALBUM = 10               # Telegram 一个相册最多 10 张
PHOTO_MAX = 10 * 1024 ** 2   # 照片的大小上限，超了先缩
PHOTO_SIDE = 2560        # Telegram 照片的最长边；本地要转格式、要缩时就缩到这么大
COVER_SIDE = 1280        # 封面图的最长边
LONG_RATIO = 3.0         # 长宽比超过这个（长条漫）当照片会糊成一条，按文件发

# 图库频道挂的评论群（bot API 形式的 id）。启动检查时由 bot.py 从 EH_CHANNEL 查出来
GROUP: Optional[int] = None


class EhError(RuntimeError):
    """确定性的失败（图库不存在、没登录、配额用完、被封……），重试没有意义。"""


class _BadImage(RuntimeError):
    """这一下没拿到图片（返回的是网页、跳到登录页、509 等）。"""


# ------------------------------------------------------------------ 链接

GALLERY_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(e-hentai|exhentai)\.org/g/(\d+)/([0-9a-f]{10})(?![0-9a-f])\S*",
    re.IGNORECASE)


@dataclass(frozen=True)
class Ref:
    site: str          # e-hentai | exhentai
    gid: int
    token: str

    @property
    def url(self) -> str:
        return f"https://{self.site}.org/g/{self.gid}/{self.token}/"

    @property
    def ex(self) -> bool:
        return self.site == "exhentai"


def _ref(m: re.Match) -> Ref:
    return Ref(m.group(1).lower(), int(m.group(2)), m.group(3).lower())


def find_links(text: str) -> list[str]:
    """消息里的图库链接，规整成标准形式、去重、按出现顺序。"""
    out: list[str] = []
    for m in GALLERY_RE.finditer(text or ""):
        u = _ref(m).url
        if u not in out:
            out.append(u)
    return out


def strip_links(text: str) -> str:
    return GALLERY_RE.sub(" ", text or "")


def parse(link: str) -> Ref:
    m = GALLERY_RE.search(link or "")
    if not m:
        raise EhError(f"认不出图库链接：{link}")
    return _ref(m)


def unavailable(ref: Optional[Ref] = None) -> Optional[str]:
    """功能用不了的原因（给用户看），能用返回 None。"""
    if not CFG.eh_channel:
        return ("e-hentai 图库功能还没配置图库频道：在 .env 里填 EH_CHANNEL"
                "（挂了评论群的私有频道），见 README「e-hentai 图库」。")
    if ref is not None and ref.ex and not CFG.eh_cookie:
        return "exhentai 要登录：在 .env 里填 EH_COOKIE，见 README「e-hentai 图库」。"
    return None


# ------------------------------------------------------------------ 数据

@dataclass
class Gallery:
    site: str
    gid: int
    token: str
    title: str = ""
    title_jpn: str = ""
    category: str = ""
    uploader: str = ""
    posted: str = ""
    language: str = ""
    file_size: str = ""
    length: int = 0
    favcount: Optional[int] = None
    rating: Optional[float] = None
    rating_count: Optional[int] = None
    tags: dict = field(default_factory=dict)      # 命名空间 -> [标签]，保持页面顺序
    comment: str = ""
    cover: str = ""
    pages: list = field(default_factory=list)     # 每页看图页的地址，按页序
    names: list = field(default_factory=list)     # 每页的原文件名（对得上 pages）

    @property
    def ref(self) -> Ref:
        return Ref(self.site, self.gid, self.token)

    @property
    def url(self) -> str:
        return self.ref.url

    @property
    def display_title(self) -> str:
        return self.title_jpn or self.title

    @property
    def size_bytes(self) -> int:
        return parse_size(self.file_size)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Gallery":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class PageFile:
    idx: int            # 第几页，从 1 开始
    file: str           # 图库目录下的文件名，如 001.jpg
    orig: bool          # 是不是原图
    size: int
    note: str = ""      # 不是原图时的原因


_UNITS = {"B": 1, "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4,
          "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3}


def parse_size(s: str) -> int:
    m = re.match(r"\s*([\d.,]+)\s*([KMGT]?i?B)", s or "", re.IGNORECASE)
    if not m:
        return 0
    return int(float(m.group(1).replace(",", "")) * _UNITS.get(m.group(2).upper(), 1))


# ------------------------------------------------------------------ 解析

def _text(s: str) -> str:
    """去标签、反转义、把 &nbsp; 和多余空白收拢。"""
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    return "\n".join(re.sub(r"[ \t]+", " ", x).strip() for x in s.split("\n")).strip()


def _num(s: str) -> Optional[int]:
    s = (s or "").strip().lower()
    if s in ("never", ""):
        return 0 if s == "never" else None
    if s == "once":
        return 1
    m = re.search(r"[\d,]+", s)
    return int(m.group().replace(",", "")) if m else None


_ERRORS = (
    ("temporarily banned", "e-hentai 暂时封了本机 IP（翻页太快）：{msg}"),
    ("Key missing, or incorrect key provided", "图库链接不对（token 错了）。"),
    ("This gallery has been removed", "这个图库已被删除或不可用。"),
    ("unavailable due to a copyright claim", "这个图库因版权投诉不可用。"),
    ("This gallery is pining for the fjords", "这个图库已被删除。"),
)


def check_page(text: str, ref: Ref, what: str = "图库") -> None:
    """不是正常页面时抛出能看懂的原因。"""
    for needle, msg in _ERRORS:
        if needle in text:
            raise EhError(msg.format(msg=_text(text)[:200]))
    if not text.strip():
        if ref.ex:
            raise EhError("exhentai 返回了空白页：EH_COOKIE 无效，或这个账号还没有 exhentai 权限。")
        raise EhError(f"e-hentai 返回了空白{what}页。")


def parse_gallery(text: str, ref: Ref) -> tuple[Gallery, int]:
    """图库页 → (信息和这一页上的页面地址, 缩略图一共几页)。"""
    check_page(text, ref)
    m = re.search(r'<h1 id="gn">(.*?)</h1>', text, re.S)
    if not m:
        raise EhError("读不懂图库页（可能被要求登录，或页面改版了）。")
    g = Gallery(ref.site, ref.gid, ref.token, title=_text(m.group(1)))
    m = re.search(r'<h1 id="gj">(.*?)</h1>', text, re.S)
    g.title_jpn = _text(m.group(1)) if m else ""
    m = re.search(r'<div id="gdc">(.*?)</div></div>', text, re.S)
    g.category = _text(m.group(1)) if m else ""
    m = re.search(r'<div id="gdn">(.*?)</div>', text, re.S)
    g.uploader = _text(m.group(1)) if m else ""
    rows = {_text(k).rstrip(":"): v for k, v in re.findall(
        r'<td class="gdt1">(.*?)</td><td class="gdt2"[^>]*>(.*?)</td>', text, re.S)}
    g.posted = _text(rows.get("Posted", ""))
    g.language = _text(rows.get("Language", "")).replace(" TR", "").strip()
    g.file_size = _text(rows.get("File Size", ""))
    g.length = _num(_text(rows.get("Length", ""))) or 0
    g.favcount = _num(_text(rows.get("Favorited", "")))
    m = re.search(r'<span id="rating_count">([\d,]+)</span>', text)
    g.rating_count = _num(m.group(1)) if m else None
    m = re.search(r'id="rating_label"[^>]*>Average:\s*([\d.]+)', text)
    g.rating = float(m.group(1)) if m else None
    m = re.search(r'<div id="taglist">(.*?)</table>', text, re.S)
    if m:
        for ns, cell in re.findall(r'<td class="tc">([^<]*?):?</td><td>(.*?)</td></tr>',
                                   m.group(1), re.S):
            ns = _text(ns).rstrip(":") or "misc"
            vals = [_text(x) for x in re.findall(r'<a id="ta_[^"]*"[^>]*>(.*?)</a>', cell, re.S)]
            if vals:
                g.tags.setdefault(ns, []).extend(vals)
    m = re.search(r'<div class="c6" id="comment_0">(.*?)</div>', text, re.S)
    g.comment = _text(m.group(1))[:COMMENT_MAX] if m else ""
    m = re.search(r'<div id="gd1"><div style="[^"]*url\(([^)]+)\)', text)
    g.cover = html.unescape(m.group(1)) if m else ""
    g.pages, g.names = parse_thumbs(text)
    nav = re.search(r'<table class="ptt".*?</table>', text, re.S)
    pmax = max((int(x) for x in re.findall(r'[?&]p=(\d+)', nav.group())), default=0) if nav else 0
    return g, pmax + 1


_PAGE_LINK = re.compile(r'href="(https?://(?:e-hentai|exhentai)\.org/s/[0-9a-f]+/\d+-(\d+))"')


def parse_thumbs(text: str) -> tuple[list[str], list[str]]:
    """缩略图区里的看图页地址和文件名，按页序。"""
    names = {int(n): html.unescape(x) for n, x in re.findall(r'title="Page (\d+): ([^"]*)"', text)}
    seen, pages, out_names = set(), [], []
    for url, n in _PAGE_LINK.findall(text):
        if url in seen:
            continue
        seen.add(url)
        pages.append(url)
        out_names.append(names.get(int(n), ""))
    return pages, out_names


def parse_image_page(text: str) -> dict:
    """看图页 → {img 显示的图, orig 原图链接或 None, nl 换节点用的键或 None}。"""
    m = re.search(r'<img id="img" src="([^"]+)"', text)
    if not m:
        raise EhError("读不懂看图页（可能被要求登录，或页面改版了）。")
    o = re.search(r'href="([^"]+/fullimg/[^"]+)"', text)
    nl = re.search(r"nl\('([^']+)'\)", text)
    return {"img": html.unescape(m.group(1)),
            "orig": html.unescape(o.group(1)) if o else None,
            "nl": nl.group(1) if nl else None}


# ------------------------------------------------------------------ 标题与标签

_TAIL = re.compile(r"\s*(?:\([^()]*\)|（[^（）]*）|\[[^\[\]]*\]|【[^【】]*】|\{[^{}]*\})\s*$")
_HEAD = re.compile(r"^\s*(?:\([^()]*\)|（[^（）]*）|\[[^\[\]]*\]|【[^【】]*】)\s*")


def core_title(title: str) -> str:
    """去掉标题里的方括号、圆括号部分，只留作品名。

    (C105) [社团 (作者)] 作品名 (原作) [中国翻訳] [DL版] → 作品名
    """
    s = title or ""
    for _ in range(2):            # 开头最多两段：(展会) [社团 (作者)]
        n = _HEAD.sub("", s, count=1)
        if not n.strip():
            break
        s = n
    while True:
        n = _TAIL.sub("", s)
        if n == s or not n.strip():
            break
        s = n
    return s.strip() or (title or "").strip()


_BY = re.compile(r"^\s*(?:\([^()]*\)\s*)?\[([^\[\]]+)\]")


def title_credits(title: str) -> dict:
    """标题开头 [社团 (作者)] / [作者] 里的署名，标签里没写作者时用。"""
    m = _BY.match(title or "")
    if not m:
        return {}
    inner = m.group(1).strip()
    mm = re.match(r"^(.+?)\s*[(（]([^()（）]+)[)）]\s*$", inner)
    if mm:
        return {"group": [mm.group(1).strip()], "artist": [mm.group(2).strip()]}
    return {"artist": [inner]}


def credits(g: "Gallery") -> dict:
    """作者 / 社团：优先用标签，标签里都没有就从标题里认。"""
    if g.tags.get("artist") or g.tags.get("group"):
        return {k: g.tags[k] for k in ("artist", "group") if g.tags.get(k)}
    return title_credits(g.display_title) or title_credits(g.title)


# (命名空间, 显示名, 图标)。HEAD 的单独成行，BODY 的收进可展开的引用块
HEAD_NS = (("artist", "作者", "✍️"), ("group", "社团", "👥"), ("parody", "原作", "🎬"),
           ("character", "角色", "🧚"), ("cosplayer", "Coser", "📸"))
BODY_NS = (("female", "女性", "♀️"), ("male", "男性", "♂️"), ("mixed", "混合", "⚧"),
           ("other", "其他", "🏷"), ("language", "语言", "🌐"), ("location", "地点", "📍"),
           ("reclass", "重分类", "🗂"), ("temp", "临时", "⏳"), ("misc", "杂项", "🏷"))
_KNOWN = {ns for ns, _, _ in HEAD_NS + BODY_NS}


def _tags(vals: list[str], limit: int = TAGS_PER_NS) -> str:
    out: list[str] = []
    for v in vals:
        t = to_hashtag(v)
        if t and t not in out:
            out.append(t)
    more = len(out) - limit
    return " ".join(out[:limit]) + (f" +{more}" if more > 0 else "")


def tag_lines(g: Gallery) -> tuple[list[str], list[str]]:
    """(单独成行的, 收进引用块的)。命名空间不认识的也收进引用块，用原名。"""
    head, body = [], []
    tags = {**g.tags, **credits(g)}
    for ns, label, icon in HEAD_NS:
        if tags.get(ns):
            head.append(f"{icon} {label} {_tags(tags[ns], TAGS_HEAD)}")
    for ns, label, icon in BODY_NS:
        if g.tags.get(ns):
            body.append(f"{icon} {label} {_tags(g.tags[ns])}")
    for ns, vals in g.tags.items():
        if ns not in _KNOWN and vals:
            body.append(f"🏷 {html.escape(ns)} {_tags(vals)}")
    return head, body


def fmt_rating(g: Gallery) -> str:
    return f"{g.rating:g}" if g.rating is not None else "—"


def fmt_fav(g: Gallery) -> str:
    return f"{g.favcount}" if g.favcount is not None else "—"


def meta_line(g: Gallery) -> str:
    parts = [to_hashtag(g.category) or g.category, f"{g.length}P" if g.length else "",
             g.file_size, g.posted[:10]]
    return "📂 " + " · ".join(html.escape(p) for p in parts if p)


def _esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[:max(0, n - 1)] + "…"


def tg_len(s: str) -> int:
    """HTML 显示出来有多长，按 Telegram 的算法（UTF-16 码元，emoji 算 2）。"""
    text = html.unescape(re.sub(r"<[^>]+>", "", s))
    return len(text.encode("utf-16-le")) // 2


def caption_html(g: Gallery, *, stats: bool = False, limit: int = CAPTION_MAX) -> str:
    """封面帖的说明：标题（链到原图库）、作品名、作者 / 社团 / 原作 / 角色，
    其余标签收进可展开的引用块，最后一行分类、页数、大小、日期。

    stats=True 时把评分和收藏数写进正文 —— 给挂不了按钮的场合
    （fw 到 bot 发不了帖的地方，由 user 账号发）。
    超过 limit 时依次去掉：引用块里的标签行、英文标题、单独成行的标签、作品名，
    最后才截断标题。完整标签都在评论区的简介里。
    """
    title = g.display_title
    head, body = tag_lines(g)
    core = to_hashtag(core_title(title))
    core_line = [f"📕 {core}"] if core and len(core) <= 64 else []
    eng = (f"<i>{_esc(g.title)}</i>" if g.title_jpn and g.title and g.title != g.title_jpn
           else "")
    tail = [meta_line(g)]
    if stats:
        tail.append(f"⭐ {fmt_rating(g)} · ❤️ {fmt_fav(g)}")

    def build(t: str, eng: str, mid: list[str], body: list[str]) -> str:
        top = f'<b><a href="{html.escape(g.url)}">{_esc(t)}</a></b>' + (f"\n{eng}" if eng else "")
        parts = [top]
        if mid:
            parts.append("\n".join(mid))
        if body:
            parts.append("<blockquote expandable>" + "\n".join(body) + "</blockquote>")
        parts.append("\n".join(tail))
        return "\n\n".join(parts)


    mid = core_line + head
    out = build(title, eng, mid, body)
    while tg_len(out) > limit and body:
        body = body[:-1]
        out = build(title, eng, mid, body)
    if tg_len(out) > limit and eng:
        eng = ""
        out = build(title, eng, mid, body)
    while tg_len(out) > limit and mid:
        mid = mid[:-1]
        out = build(title, eng, mid, body)
    n = len(title)
    while tg_len(out) > limit and n > 10:
        n = min(n - 1, n - (tg_len(out) - limit))
        out = build(_cut(title, max(10, n)), eng, mid, body)
    return out


def keyboard_rows(g: Gallery, browse: Optional[str] = None) -> list[list[dict]]:
    """按钮：评分、收藏数点了弹详情；「浏览」直达评论区（只给能进图库频道的人）。"""
    rc = g.rating_count if g.rating_count is not None else ""
    rows = [[{"text": f"⭐ 评分 {fmt_rating(g)}", "cb": f"eh:r:{fmt_rating(g)}:{rc}"},
             {"text": f"❤️ 收藏 {fmt_fav(g)}", "cb": f"eh:f:{fmt_fav(g)}"}]]
    links = []
    if browse:
        links.append({"text": f"📖 浏览 {g.length} 页", "url": browse, "style": "primary"})
    links.append({"text": "原始链接", "url": g.url})
    rows.append(links)
    return rows


def keyboard(g: Gallery, browse: Optional[str] = None):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=b["text"], url=b["url"], style=b.get("style"))
        if "url" in b else InlineKeyboardButton(text=b["text"], callback_data=b["cb"])
        for b in row] for row in keyboard_rows(g, browse)])


def browse_url(channel: int, post: int, comment: int) -> str:
    """打开频道帖子 post 的评论区，定位到评论 comment（简介那条）。

    t.me/c/ 是私有频道的内部链接，只有频道成员点得开。
    """
    internal = str(channel).removeprefix("-100").lstrip("-")
    return f"https://t.me/c/{internal}/{post}?comment={comment}"


def callback_text(data: str) -> str:
    """评分 / 收藏按钮点下去弹出的那句话。"""
    parts = (data or "").split(":")
    if len(parts) >= 3 and parts[1] == "r":
        if parts[2] in ("", "—"):
            return "还没有人评分"
        cnt = parts[3] if len(parts) > 3 and parts[3] else ""
        return f"⭐ 平均 {parts[2]} 分" + (f"（{cnt} 人评分）" if cnt else "")
    if len(parts) >= 3 and parts[1] == "f":
        return "还没有人收藏" if parts[2] in ("0", "—") else f"❤️ 被收藏 {parts[2]} 次"
    return ""


# ------------------------------------------------------------------ 评论区

def summary(g: Gallery) -> str:
    """简介里的那句话：作者、作品、分类、页数、语言、发布时间。"""
    c = credits(g)
    who = "、".join((c.get("artist") or c.get("group") or [])[:3])
    bits = [f"{who} 的作品" if who else "", f"《{core_title(g.display_title)}》"]
    extra = [g.category, f"共 {g.length} 页" if g.length else "", g.language,
             f"发布于 {g.posted[:10]}" if g.posted else ""]
    return "".join(bits) + "，" + "，".join(x for x in extra if x) + "。"


def intro_html(g: Gallery) -> str:
    """评论区第一条：标题、一句话简介、全部标签、评分收藏、上传者说明（可展开）。

    超过 TEXT_MAX 时先截上传者说明，再从最后一行标签删起。
    """
    top = [f"<b>📖 {_esc(g.display_title)}</b>"]
    if g.title_jpn and g.title and g.title != g.title_jpn:
        top.append(f"<i>{_esc(g.title)}</i>")
    top += ["", _esc(summary(g))]
    tags = {**g.tags, **credits(g)}
    lines = [f"{icon} {label} {_tags(tags[ns], 10 ** 6)}"
             for ns, label, icon in HEAD_NS + BODY_NS if tags.get(ns)]
    lines += [f"🏷 {_esc(ns)} {_tags(vals, 10 ** 6)}"
              for ns, vals in g.tags.items() if ns not in _KNOWN and vals]
    rc = f"（{g.rating_count} 人）" if g.rating_count else ""
    stats = [f"⭐ {fmt_rating(g)}{rc}", f"❤️ {fmt_fav(g)}", _esc(g.file_size),
             f"👤 {_esc(g.uploader)}" if g.uploader else "",
             f"🕒 {_esc(g.posted)}" if g.posted else "",
             f'<a href="{html.escape(g.url)}">原始链接</a>']
    foot = " · ".join(x for x in stats if x)

    def build(lines: list[str], comment: str) -> str:
        parts = ["\n".join(top)]
        if lines:
            parts.append("\n".join(lines))
        parts.append(foot)
        if comment:
            parts.append(f"<blockquote expandable>📝 上传者说明\n{_esc(comment)}</blockquote>")
        return "\n\n".join(parts)


    comment = g.comment
    out = build(lines, comment)
    if tg_len(out) > TEXT_MAX and comment:
        comment = _cut(comment, max(0, len(comment) - (tg_len(out) - TEXT_MAX)))
        out = build(lines, comment if len(comment) > 20 else "")
    while tg_len(out) > TEXT_MAX and lines:
        lines = lines[:-1]
        out = build(lines, comment)
    return out


def chunk_caption(kind: str, first: int, last: int, total: int) -> str:
    """每组图第一张的说明，方便在评论区里定位。"""
    pages = f"{first}–{last}" if last > first else f"{first}"
    note = {"file": " · 长图，按文件发", "anim": " · 动图"}.get(kind, "")
    return f"📄 {pages} / {total}{note}"


def plan_chunks(kinds: list[str]) -> list[list]:
    """按页序把图分组：[[种类, 第一页, 最后一页], …]。

    照片、文件各自 10 张一组（Telegram 相册里不能混放两种）；动图一张一条。
    """
    out: list[list] = []
    for i, k in enumerate(kinds, 1):
        last = out[-1] if out else None
        if (last and last[0] == k and k != "anim"
                and last[2] == i - 1 and last[2] - last[1] + 1 < ALBUM):
            last[2] = i
        else:
            out.append([k, i, i])
    return out


async def thread_of(client, channel: int, post: int, tries: int = 6):
    """频道帖子 post 在评论群里的那一条：返回 (评论群的 peer, 那条的 id)。

    往这条回复就是在帖子下面评论。刚发的帖子要过一会儿才会被自动转进评论群，
    所以查不到时等一下再试。
    """
    from telethon.tl.functions.messages import GetDiscussionMessageRequest
    from telethon import utils
    peer = await client.get_input_entity(channel)
    delay = 1.0
    for attempt in range(tries):
        try:
            r = await client(GetDiscussionMessageRequest(peer=peer, msg_id=post))
            m = min(r.messages, key=lambda x: x.id)
            chat = next(c for c in r.chats if c.id == m.peer_id.channel_id)
            return utils.get_input_peer(chat), m.id
        except Exception as e:  # noqa: BLE001
            if attempt == tries - 1:
                raise EhError(f"找不到封面帖的评论区：{type(e).__name__}: {e}。"
                              "确认 EH_CHANNEL 挂了评论群，你的账号也在群里。") from e
            await asyncio.sleep(delay)
            delay = min(delay * 2, 8)


# ------------------------------------------------------------------ 网络

def _cookies() -> dict:
    out = {"nw": "1"}             # 跳过「内容警告」那一页
    for part in (CFG.eh_cookie or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def session():
    """带 cookie 的会话。exhentai 回的 igneous 等 cookie 会自动记进 jar。"""
    import aiohttp
    from yarl import URL
    jar = aiohttp.CookieJar()
    ck = _cookies()
    for host in ("e-hentai.org", "exhentai.org"):
        jar.update_cookies(ck, response_url=URL(f"https://{host}/"))
    return aiohttp.ClientSession(
        cookie_jar=jar, headers={"User-Agent": UA},
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=60))


_last_page = 0.0
_page_lock: Optional[asyncio.Lock] = None


async def _pace() -> None:
    """读网页的全局节流：两次之间至少隔 EH_INTERVAL 秒。"""
    global _last_page, _page_lock
    if _page_lock is None:
        _page_lock = asyncio.Lock()
    async with _page_lock:
        wait = _last_page + CFG.eh_interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_page = time.monotonic()


async def get_text(http, url: str) -> str:
    await _pace()
    async with http.get(url) as r:
        if r.status == 404:
            raise EhError("图库不存在（404）。")
        if r.status >= 400:
            raise RuntimeError(f"e-hentai 返回 HTTP {r.status}")
        text = await r.text(errors="replace")
    touch()
    return text


async def fetch_gallery(http, ref: Ref) -> Gallery:
    """读图库页和全部缩略图分页，拿到每一页的看图页地址。"""
    text = await get_text(http, ref.url)
    g, npages = parse_gallery(text, ref)
    if CFG.eh_max_pages and g.length > CFG.eh_max_pages:
        raise EhError(f"这个图库有 {g.length} 页，超过上限 EH_MAX_PAGES={CFG.eh_max_pages}。")
    for p in range(1, npages):
        if g.length and len(g.pages) >= g.length:
            break
        more, names = parse_thumbs(await get_text(http, f"{ref.url}?p={p}"))
        for u, nm in zip(more, names):
            if u not in g.pages:
                g.pages.append(u)
                g.names.append(nm)
    if not g.pages:
        raise EhError("图库里没有找到任何图片页。")
    if g.length and len(g.pages) != g.length:
        log.warning("图库 %s 标称 %d 页，实际找到 %d 页", ref.gid, g.length, len(g.pages))
    g.length = len(g.pages)
    return g


_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
        "image/webp": ".webp", "image/avif": ".avif"}


def _jar_cookies(http) -> list[tuple[str, str, str]]:
    """会话里的 cookie，(名, 值, 域)。没有域的不要：免得登录 cookie 发给 H@H 节点。"""
    return [(m.key, m.value, m["domain"]) for m in http.cookie_jar if m["domain"]]


@contextlib.contextmanager
def _http_get(url: str, cookies: list[tuple[str, str, str]]):
    """同步 GET（requests，流式）。cookie 按域名带，跟随跳转。"""
    import requests
    with requests.Session() as s:
        s.headers["User-Agent"] = UA
        for name, value, domain in cookies:
            s.cookies.set(name, value, domain=domain, path="/")
        with s.get(url, stream=True, timeout=(20, 60)) as r:
            yield r


def _download_sync(url: str, dest: Path, cookies, stop: threading.Event) -> tuple[int, str]:
    with _http_get(url, cookies) as r:
        final = str(r.url)
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if "bounce_login" in final:
            raise _BadImage("没有登录（EH_COOKIE 无效或已过期）")
        if r.status_code >= 400:
            raise _BadImage(f"HTTP {r.status_code}")
        if not ctype.startswith("image/"):
            head = b"".join(itertools.islice(r.iter_content(4096), 4))
            snippet = _text(head.decode(errors="replace"))[:120]
            raise _BadImage(snippet or f"返回的不是图片（{ctype or '未知类型'}）")
        if re.search(r"/509s?\.gif$", final):
            raise _BadImage("图片配额用完了（509）")
        n = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(256 * 1024):
                if stop.is_set():
                    raise RuntimeError("已取消")
                f.write(chunk)
                n += len(chunk)
                touch()
    if n == 0:
        raise _BadImage("下载到的是空文件")
    ext = _EXT.get(ctype) or (os.path.splitext(final.split("?")[0])[1].lower()[:5] or ".jpg")
    return n, ext


async def _download(http, url: str, dest: Path) -> tuple[int, str]:
    """下一张图到 dest（.part），返回 (字节数, 扩展名)。拿到的不是图片就抛 _BadImage。

    图片不用 aiohttp 下：不少 H@H 节点发完不正常关 TLS，asyncio 的 SSL 会把最后
    几 KB 连同连接一起丢掉（ClientPayloadError / SSLEOFError），curl、requests
    同一个地址都能拿全。所以放到线程里用 requests 下；cookie 从会话里取。
    取消时（/killall）线程在下一块数据处停下。
    """
    stop = threading.Event()
    try:
        return await asyncio.to_thread(_download_sync, url, dest, _jar_cookies(http), stop)
    finally:
        stop.set()


def work_dir(task_id: int) -> Path:
    """任务的临时目录。名字以 a<任务号>_ 开头，和别的临时文件同一套规矩。"""
    return CFG.tmp_dir / f"a{task_id}_eh"


def drop_work(task_id: int) -> None:
    shutil.rmtree(work_dir(task_id), ignore_errors=True)


_WORK_RE = re.compile(r"^a(\d+)_eh$")


def sweep_work(keep: set[int]) -> int:
    """删掉不属于 keep 里任务的临时目录（启动时：任务已经结束或被终止了）。"""
    d = CFG.tmp_dir
    n = 0
    if d.is_dir():
        for f in d.iterdir():
            m = _WORK_RE.match(f.name)
            if m and f.is_dir() and int(m.group(1)) not in keep:
                shutil.rmtree(f, ignore_errors=True)
                n += 1
    return n


def cache_key(gid: int) -> str:
    return f"eh:{gid}"


def cache_value(g: Gallery, x: dict) -> str:
    """kv 里记一个图库发到了哪：封面帖、简介、zip 的消息 id，是不是全是原图。"""
    d = g.to_dict()
    d["pages"], d["names"] = [], []           # 每页地址用不着了，别占地方
    return json.dumps({"g": d, "post": x["post"], "intro": x["intro"], "zip": x["zip"],
                       "orig": bool(x.get("orig"))}, ensure_ascii=False)


def _load_manifest(d: Path) -> dict:
    try:
        return json.loads((d / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_manifest(d: Path, man: dict) -> None:
    tmp = d / "manifest.json.part"
    tmp.write_text(json.dumps(man, ensure_ascii=False))
    tmp.replace(d / "manifest.json")


def check_disk(g: Gallery, d: Path) -> None:
    """放得下图片和 zip（各约一个图库大小）× DISK_HEADROOM 才开始下，已经下过的不算。"""
    have = sum(f.stat().st_size for f in d.iterdir() if f.is_file()) if d.is_dir() else 0
    need = int((max(0, g.size_bytes - have) + g.size_bytes) * CFG.disk_headroom)
    probe = d
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < need:
        raise EhError(f"磁盘空间不足：图库约 {streamer.human_size(g.size_bytes)}，连同 zip "
                      f"需要 {streamer.human_size(need)}，{probe} 只剩 {streamer.human_size(free)}。")


async def download_page(http, g: Gallery, idx: int, d: Path, man: dict,
                        want_orig: bool) -> PageFile:
    old = man.get(str(idx))
    if old and (d / old["file"]).is_file() and (old["orig"] or not want_orig):
        return PageFile(idx, old["file"], old["orig"], old["size"], old.get("note", ""))
    page_url = g.pages[idx - 1]
    info = parse_image_page(await get_text(http, page_url))
    width = max(3, len(str(len(g.pages))))
    stem = f"{idx:0{width}d}"
    part = d / f"{stem}.part"
    note = ""
    res = None
    if info["orig"] and want_orig:
        for attempt in range(2):
            try:
                n, ext = await _download(http, info["orig"], part)
                res = PageFile(idx, stem + ext, True, n)
                break
            except _BadImage as e:
                note = f"原图下载失败：{e}"
                break
            except Exception as e:  # noqa: BLE001 —— 断线、超时：再试一次，还不行用缩小图
                note = f"原图下载失败：{e}"
        if res is None:
            log.info("图库 %s 第 %d 页%s，改用缩小图", g.gid, idx, note)
    elif info["orig"]:
        note = "未配置 EH_COOKIE"
    for attempt in range(RETRIES):
        if res is not None:
            break
        if re.search(r"/509s?\.gif$", info["img"]):
            raise EhError("e-hentai 的图片配额用完了（509），过一阵再试，或在 .env 填 EH_COOKIE 用账号的配额。")
        try:
            n, ext = await _download(http, info["img"], part)
            res = PageFile(idx, stem + ext, info["orig"] is None, n, note)
        except EhError:
            raise
        except Exception as e:  # noqa: BLE001 —— 节点坏了、超时、返回的不是图，都换节点再试
            if attempt == RETRIES - 1 or not info["nl"]:
                raise RuntimeError(f"第 {idx} 页下载失败：{e}") from e
            log.info("图库 %s 第 %d 页节点失败（%s），换一个节点", g.gid, idx, e)
            sep = "&" if "?" in page_url else "?"
            info = parse_image_page(await get_text(http, f"{page_url}{sep}nl={info['nl']}"))
    assert res is not None
    for f in d.glob(f"{stem}.*"):          # 换了扩展名（原图 jpg ↔ 缩小图 webp）时删旧的
        if f.name not in (res.file, part.name):
            f.unlink(missing_ok=True)
    part.replace(d / res.file)
    man[str(idx)] = asdict(res)
    _save_manifest(d, man)
    return res


async def download_all(http, g: Gallery, d: Path,
                       on_progress: Optional[Callable[[int, int, int], None]] = None
                       ) -> list[PageFile]:
    """按页序把全部图片下进 d。on_progress(已完成页数, 总页数, 已有字节)。

    d 里已经下好的（manifest.json 记着）直接用：任务重试、重启后不重下。
    """
    d.mkdir(parents=True, exist_ok=True)
    man = _load_manifest(d)
    want_orig = bool(CFG.eh_cookie)
    sem = asyncio.Semaphore(CFG.eh_concurrency)
    total = len(g.pages)
    done, nbytes = 0, 0

    async def one(idx: int) -> PageFile:
        nonlocal done, nbytes
        async with sem:
            pf = await download_page(http, g, idx, d, man, want_orig)
        done += 1
        nbytes += pf.size
        if on_progress:
            on_progress(done, total, nbytes)
        return pf

    tasks = [asyncio.ensure_future(one(i)) for i in range(1, total + 1)]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


# ------------------------------------------------------------------ 图片

def _pil():
    try:
        from PIL import Image
    except ImportError as e:
        raise EhError("缺少 Pillow：venv/bin/pip install -r requirements.txt") from e
    Image.MAX_IMAGE_PIXELS = 300_000_000      # 长条漫动辄上亿像素，别当成解压炸弹
    return Image


def page_kind(path: Path) -> str:
    """photo：当照片发；file：长条漫或读不了的格式，按文件发；anim：动图。

    只读文件头，不解码像素。
    """
    Image = _pil()
    try:
        with Image.open(path) as im:
            w, h = im.size
            if getattr(im, "is_animated", False):
                return "anim"
    except Exception:  # noqa: BLE001 —— avif 等 Pillow 不认识的，原样当文件发
        return "file"
    if min(w, h) <= 0 or max(w, h) > LONG_RATIO * min(w, h):
        return "file"
    return "photo"


def page_kinds(d: Path, files: list[PageFile]) -> list[str]:
    return [page_kind(d / f.file) for f in files]


def _to_jpeg(src: Path, dst: Path, side: int, crop_ratio: Optional[float] = None) -> Path:
    """缩到最长边 side（只缩不放）、去透明、存成 JPEG。

    crop_ratio：高比宽大过这个就只留上面一截（长条漫当封面时）。
    """
    Image = _pil()
    with Image.open(src) as im:
        if im.format == "JPEG":
            im.draft("RGB", (side * 2, side * 2))      # 大 JPEG 先按 1/2、1/4 解码，省内存
        im.seek(0)
        if crop_ratio and im.height > im.width * crop_ratio:
            im = im.crop((0, 0, im.width, int(im.width * crop_ratio)))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        im.thumbnail((side, side))
        im.save(dst, "JPEG", quality=90, optimize=True)
    touch()
    return dst


def photo_file(d: Path, f: PageFile) -> Path:
    """这一页当照片发用哪个文件：jpg / png 且大小、尺寸都在照片限制内就用原文件，
    否则（webp、太大、太高）转一份 JPEG 放进 d/photo/。"""
    src = d / f.file
    if src.suffix.lower() in (".jpg", ".jpeg", ".png") and f.size <= PHOTO_MAX:
        Image = _pil()
        try:
            with Image.open(src) as im:
                w, h = im.size
            if w + h <= 10000:
                return src
        except Exception:  # noqa: BLE001
            pass
    out = d / "photo"
    out.mkdir(exist_ok=True)
    return _to_jpeg(src, out / f"{Path(f.file).stem}.jpg", PHOTO_SIDE)


def chunk_files(d: Path, files: list[PageFile], kind: str, first: int, last: int) -> list[Path]:
    """一组要发的文件：照片组用 photo_file，文件组、动图用原文件。"""
    sel = files[first - 1:last]
    if kind == "photo":
        return [photo_file(d, f) for f in sel]
    return [d / f.file for f in sel]


def make_cover(d: Path, f: PageFile) -> Path:
    """封面：第一页缩到 COVER_SIDE 的 JPEG；长条漫只取上面一截。"""
    return _to_jpeg(d / f.file, d / "cover.jpg", COVER_SIDE, crop_ratio=1.6)


# ------------------------------------------------------------------ zip

def safe_name(title: str, limit: int = 120) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title or "gallery")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:limit].rstrip(" .") or "gallery"


def plan_volumes(files: list[PageFile], limit: int) -> list[list[PageFile]]:
    """按大小切成几卷，每卷不超过 limit（单张比 limit 还大时自成一卷）。"""
    vols: list[list[PageFile]] = [[]]
    size = 0
    for f in files:
        if vols[-1] and size + f.size > limit:
            vols.append([])
            size = 0
        vols[-1].append(f)
        size += f.size
    return vols


def zip_overhead(n: int) -> int:
    return 200 * n + 1024


def write_zip(d: Path, files: list[PageFile], dest: Path) -> int:
    """不压缩（图片本来就压过了），只打包 d 里的原文件。返回 zip 大小。"""
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
        for f in files:
            z.write(d / f.file, arcname=f.file)
            touch()
    return dest.stat().st_size


def zip_caption(g: Gallery, files: list[PageFile], vol: int, nvol: int) -> str:
    esc = lambda x: html.escape(x, quote=False)     # noqa: E731
    size = sum(f.size for f in files)
    resized = [f for f in files if not f.orig]
    what = "张原图" if not resized else "张图片"
    lines = [f"📦 <b>{esc(g.display_title)}</b>",
             f"🖼 {len(files)} {what} · {streamer.human_size(size)}"
             + (f" · 第 {vol}/{nvol} 卷" if nvol > 1 else "")]
    if resized:
        why = sorted({f.note for f in resized if f.note})
        lines.append(f"⚠️ 其中 {len(resized)} 张是 1280px 缩小图"
                     + (f"（{esc('；'.join(why)[:200])}）" if why else ""))
    out = "\n".join(lines)
    return out if len(out) <= 1000 else out[:997] + "…"


def volume_name(g: Gallery, vol: int, nvol: int) -> str:
    base = safe_name(g.display_title)
    return f"{base}.part{vol}.zip" if nvol > 1 else f"{base}.zip"


def total_volumes(files: list[PageFile]) -> list[list[PageFile]]:
    limit = CFG.max_upload_size - zip_overhead(len(files)) - 1024 * 1024
    return plan_volumes(files, max(limit, 1))
