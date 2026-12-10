"""e-hentai 图库：链接、页面解析、标题与标签、封面和简介排版、分组、图片处理、下载回退、
队列流程（图库频道封面帖 + 评论区 + 本人私聊、断点续发、秒回、fw）。

页面用照真实结构手写的小样本，网络和 Telegram 全部用替身，不联网。
"""
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.fernet import Fernet  # noqa: E402

os.environ.setdefault("API_ID", "1")
os.environ.setdefault("API_HASH", "h")
os.environ.setdefault("BOT_TOKEN", "t")
os.environ.setdefault("OWNER_ID", "42")
os.environ.setdefault("RELAY_CHANNEL_ID", "-1001111111111")
os.environ.setdefault("SECRET_KEY", Fernet.generate_key().decode())

import pytest  # noqa: E402
from aiogram.exceptions import TelegramBadRequest  # noqa: E402

import ehentai as eh  # noqa: E402
import taskqueue  # noqa: E402
from config import CFG  # noqa: E402
from taskqueue import Job, Runner  # noqa: E402

G = "https://e-hentai.org/g/4390749/0edc39230f/"
CHANNEL = -1002222222222
GROUP = -1003333333333


@pytest.fixture(autouse=True)
def _cfg(tmp_path, monkeypatch):
    keep = {k: getattr(CFG, k) for k in ("eh_cookie", "eh_channel", "eh_max_pages",
                                         "eh_interval", "tmp_dir")}
    object.__setattr__(CFG, "eh_channel", CHANNEL)
    object.__setattr__(CFG, "eh_interval", 0)
    object.__setattr__(CFG, "eh_cookie", "")
    object.__setattr__(CFG, "tmp_dir", tmp_path)
    monkeypatch.setattr(eh, "GROUP", GROUP)
    yield
    for k, v in keep.items():
        object.__setattr__(CFG, k, v)


def wd() -> Path:
    return eh.work_dir(5)


# ================================================================ 链接

def test_find_links_normalizes_and_dedupes():
    text = (f"看这个 e-hentai.org/g/4390749/0edc39230f?p=2 和 {G} "
            "还有 https://exhentai.org/g/123/abcdef0123/ 以及 https://x.com/a/status/1")
    assert eh.find_links(text) == [G, "https://exhentai.org/g/123/abcdef0123/"]


def test_strip_links_leaves_other_links():
    rest = eh.strip_links(f"{G}?p=1 https://t.me/chan/5")
    assert "e-hentai" not in rest and "t.me/chan/5" in rest


def test_token_must_be_ten_hex():
    assert eh.find_links("https://e-hentai.org/g/1/0edc39230fff/") == []
    assert eh.find_links("https://e-hentai.org/g/1/xyz/") == []


def test_parse_ref():
    r = eh.parse("https://EXHENTAI.org/g/123/ABCDEF0123/")
    assert (r.site, r.gid, r.token, r.ex) == ("exhentai", 123, "abcdef0123", True)


def test_unavailable():
    assert eh.unavailable(eh.parse(G)) is None
    assert "EH_COOKIE" in eh.unavailable(eh.parse("https://exhentai.org/g/1/abcdef0123/"))
    object.__setattr__(CFG, "eh_channel", 0)
    assert "EH_CHANNEL" in eh.unavailable()


# ================================================================ 页面解析

def gallery_html(n_pages=3, page_links=None, thumb_pages=1, comment=True):
    links = page_links if page_links is not None else range(1, n_pages + 1)
    thumbs = "".join(
        f'<a href="https://e-hentai.org/s/ab{i:08x}/4390749-{i}"><div title="Page {i}: {i:02d}.jpg" '
        f'style="width:200px"></div></a>' for i in links)
    ptt = "".join(f'<td><a href="{G}?p={p}">{p + 1}</a></td>' for p in range(1, thumb_pages))
    c0 = ('<div class="c6" id="comment_0">第一行<br />第二行 &amp; 更多</div>' if comment else "")
    return f"""<html><div id="gd1"><div style="width:250px; background:transparent url(https://ehgt.org/w/c.webp) 0 0 no-repeat"></div></div>
<div id="gd2"><h1 id="gn">(C105) [Circle (Artist A)] Some Title (Original) [Chinese] [DL]</h1>
<h1 id="gj">(C105) [サークル (作者A)] 作品名 (オリジナル) [中国翻訳] [DL版]</h1></div>
<div id="gd3"><div id="gdc"><div class="cs ct2" onclick="x">Doujinshi</div></div>
<div id="gdn"><a href="https://e-hentai.org/uploader/up">uploader1</a>&nbsp; <a><img /></a></div>
<div id="gdd"><table><tr><td class="gdt1">Posted:</td><td class="gdt2">2026-12-06 03:01</td></tr>
<tr><td class="gdt1">Language:</td><td class="gdt2">Chinese &nbsp;<span class="halp" title="t">TR</span></td></tr>
<tr><td class="gdt1">File Size:</td><td class="gdt2">98.30 MiB</td></tr>
<tr><td class="gdt1">Length:</td><td class="gdt2">{n_pages} pages</td></tr>
<tr><td class="gdt1">Favorited:</td><td class="gdt2" id="favcount">4,341 times</td></tr></table></div>
<div id="gdr"><table><tr><td id="grt3"><span id="rating_count">213</span></td></tr>
<tr><td id="rating_label" colspan="3">Average: 4.87</td></tr></table></div></div>
<div id="taglist"><table><tr><td class="tc">language:</td><td><div id="td_language:chinese" class="gt"><a id="ta_language:chinese" href="#">chinese</a></div><div class="gt"><a id="ta_language:translated" href="#">translated</a></div></td></tr>
<tr><td class="tc">artist:</td><td><div class="gt"><a id="ta_artist:artist_a" href="#">artist a</a></div></td></tr>
<tr><td class="tc">female:</td><td><div class="gt"><a id="ta_female:big_breasts" href="#">big breasts</a></div><div class="gtl"><a id="ta_female:sole_female" href="#">sole female</a></div></td></tr>
</table></div>
<table class="ptt"><tr><td class="ptds"><a href="{G}">1</a></td>{ptt}</tr></table>
<div id="gdt">{thumbs}</div>
<div id="cdiv">{c0}<div class="c6" id="comment_99">用户评论不要</div></div></html>"""


def test_parse_gallery_fields():
    g, n = eh.parse_gallery(gallery_html(), eh.parse(G))
    assert g.title.startswith("(C105) [Circle")
    assert g.title_jpn.endswith("[DL版]")
    assert (g.category, g.uploader, g.posted, g.language) == \
        ("Doujinshi", "uploader1", "2026-12-06 03:01", "Chinese")
    assert (g.file_size, g.size_bytes) == ("98.30 MiB", int(98.30 * 1024 ** 2))
    assert (g.length, g.favcount, g.rating, g.rating_count) == (3, 4341, 4.87, 213)
    assert g.tags == {"language": ["chinese", "translated"], "artist": ["artist a"],
                      "female": ["big breasts", "sole female"]}
    assert g.comment == "第一行\n第二行 & 更多"
    assert g.cover == "https://ehgt.org/w/c.webp"
    assert g.pages[0] == "https://e-hentai.org/s/ab00000001/4390749-1"
    assert g.names == ["01.jpg", "02.jpg", "03.jpg"]
    assert n == 1


def test_parse_gallery_thumb_page_count():
    _, n = eh.parse_gallery(gallery_html(thumb_pages=4), eh.parse(G))
    assert n == 4


@pytest.mark.parametrize("text, want", [
    ("<p>Key missing, or incorrect key provided.</p>", "token"),
    ("This gallery has been removed or is unavailable.", "删除"),
    ("Your IP address has been temporarily banned for excessive pageloads. 59 minutes", "封"),
])
def test_error_pages(text, want):
    with pytest.raises(eh.EhError, match=want):
        eh.parse_gallery(text, eh.parse(G))


def test_exhentai_blank_page_means_no_access():
    with pytest.raises(eh.EhError, match="EH_COOKIE"):
        eh.parse_gallery("", eh.parse("https://exhentai.org/g/1/abcdef0123/"))


S_PAGE = ('<div id="i3"><a><img id="img" src="https://n1.hath.network:8686/h/x/keystamp=1;xres=1280/01.webp" '
          'onerror="this.onerror=null; nl(\'48764-499136\')" /></a></div>'
          '<div id="i6"><a href="https://e-hentai.org/fullimg/4390749/1/06rtop/01.jpg">'
          'Download original 2894 x 2039 2.80 MiB source</a></div>')


def test_parse_image_page():
    info = eh.parse_image_page(S_PAGE)
    assert info["img"].endswith("/01.webp")
    assert info["orig"] == "https://e-hentai.org/fullimg/4390749/1/06rtop/01.jpg"
    assert info["nl"] == "48764-499136"
    plain = eh.parse_image_page('<img id="img" src="https://n/a.jpg" />')
    assert plain["orig"] is None and plain["nl"] is None


# ================================================================ 标题与标签

@pytest.mark.parametrize("title, want", [
    ("[雲吞めお] 夜ふかしドライブイン (COMIC 快楽天 2026年11月号) [中国翻訳] [DL版]", "夜ふかしドライブイン"),
    ("(C105) [サークル (作者)] タイトル (原作) [中国翻訳]", "タイトル"),
    ("[はるっ茶] 【WEB再録】Redemption Song【寂獄】", "Redemption Song"),
    ("Plain Title", "Plain Title"),
    ("[Only Brackets]", "[Only Brackets]"),
])
def test_core_title(title, want):
    assert eh.core_title(title) == want


@pytest.mark.parametrize("title, want", [
    ("(C105) [サークル (作者)] タイトル", {"group": ["サークル"], "artist": ["作者"]}),
    ("[魅黒 翼] シロコ", {"artist": ["魅黒 翼"]}),
    ("No credits", {}),
])
def test_title_credits(title, want):
    assert eh.title_credits(title) == want


def make_gallery(**kw):
    g, _ = eh.parse_gallery(gallery_html(), eh.parse(G))
    for k, v in kw.items():
        setattr(g, k, v)
    return g


def visible(s: str) -> int:
    """Telegram 算长度的办法：去掉标签，按 UTF-16 码元数。"""
    import html
    import re
    return len(html.unescape(re.sub(r"<[^>]+>", "", s)).encode("utf-16-le")) // 2


# ================================================================ 封面说明

def test_caption_layout():
    g = make_gallery()
    out = eh.caption_html(g)
    assert out.startswith(f'<b><a href="{G}">(C105) [サークル (作者A)]')
    assert "<i>(C105) [Circle (Artist A)]" in out
    assert "📕 #作品名" in out
    assert "✍️ 作者 #artist_a" in out
    assert "<blockquote expandable>♀️ 女性 #big_breasts #sole_female" in out
    assert "🌐 语言 #chinese #translated</blockquote>" in out
    assert out.endswith("📂 #Doujinshi · 3P · 98.30 MiB · 2026-12-06")
    assert "⭐" not in out, "有按钮时评分不写进说明"
    assert eh.caption_html(g, stats=True).endswith("\n⭐ 4.87 · ❤️ 4341")


def test_caption_falls_back_to_title_credits():
    g = make_gallery(tags={"language": ["japanese"]})
    out = eh.caption_html(g)
    assert "✍️ 作者 #作者A" in out and "👥 社团 #サークル" in out


def test_caption_escapes_and_caps_head_tags():
    chars = [f"char {i}" for i in range(12)]
    g = make_gallery(title_jpn="A <b> & B", tags={"character": chars})
    out = eh.caption_html(g)
    assert "A &lt;b&gt; &amp; B" in out
    assert "#char_7 +4" in out and "#char_8" not in out


def test_caption_fits_1024_dropping_least_important_first():
    tags = {ns: [f"{ns} tag number {i}" for i in range(30)]
            for ns in ("female", "male", "other", "mixed", "artist", "parody")}
    out = eh.caption_html(make_gallery(tags=tags))
    assert visible(out) <= eh.CAPTION_MAX
    assert "✍️ 作者" in out, "单独成行的作者最后才删"
    assert out.endswith("2026-12-06"), "分类、页数那一行一直在"
    huge = eh.caption_html(make_gallery(title_jpn="长📕" * 1500, tags=tags))
    assert visible(huge) <= eh.CAPTION_MAX and "…" in huge


def test_keyboard_browse_button_and_callbacks():
    g = make_gallery()
    rows = eh.keyboard_rows(g)
    assert rows[0][0] == {"text": "⭐ 评分 4.87", "cb": "eh:r:4.87:213"}
    assert rows[0][1] == {"text": "❤️ 收藏 4341", "cb": "eh:f:4341"}
    assert rows[1] == [{"text": "原始链接", "url": G}], "没有浏览地址就不放浏览按钮"
    link = eh.browse_url(CHANNEL, 12, 345)
    assert link == "https://t.me/c/2222222222/12?comment=345"
    rows = eh.keyboard_rows(g, link)
    assert rows[1][0] == {"text": "📖 浏览 3 页", "url": link, "style": "primary"}
    assert all(len(b["cb"].encode()) <= 64 for b in rows[0])
    assert eh.callback_text("eh:r:4.87:213") == "⭐ 平均 4.87 分（213 人评分）"
    assert eh.callback_text("eh:r:—:") == "还没有人评分"
    assert eh.callback_text("eh:f:4341") == "❤️ 被收藏 4341 次"
    assert eh.callback_text("eh:f:0") == "还没有人收藏"
    kb = eh.keyboard(g, link)
    assert kb.inline_keyboard[1][0].style == "primary"


# ================================================================ 评论区

def test_intro_has_everything():
    chars = [f"char {i}" for i in range(12)]
    g = make_gallery(tags={**make_gallery().tags, "character": chars, "weird": ["x y"]})
    out = eh.intro_html(g)
    assert out.startswith("<b>📖 (C105) [サークル (作者A)]")
    assert "artist a 的作品《作品名》，Doujinshi，共 3 页，Chinese，发布于 2026-12-06。" in out
    assert "#char_11" in out and "+" not in out.split("🧚")[1].split("\n")[0], "简介里标签不省略"
    assert "🏷 weird #x_y" in out
    assert '⭐ 4.87（213 人） · ❤️ 4341 · 98.30 MiB · 👤 uploader1' in out
    assert f'<a href="{G}">原始链接</a>' in out
    assert out.endswith("<blockquote expandable>📝 上传者说明\n第一行\n第二行 &amp; 更多</blockquote>")


def test_intro_stays_under_limit():
    tags = {ns: [f"{ns} tag number {i}" for i in range(80)]
            for ns in ("female", "male", "other", "mixed", "temp", "reclass")}
    out = eh.intro_html(make_gallery(tags=tags, comment="说" * 3000))
    assert visible(out) <= eh.TEXT_MAX
    assert "上传者说明" in out or "female" not in out


def test_plan_chunks():
    kinds = ["photo"] * 12 + ["file"] * 2 + ["anim", "anim"] + ["photo"]
    assert eh.plan_chunks(kinds) == [["photo", 1, 10], ["photo", 11, 12], ["file", 13, 14],
                                     ["anim", 15, 15], ["anim", 16, 16], ["photo", 17, 17]]
    assert eh.plan_chunks([]) == []


def test_chunk_caption():
    assert eh.chunk_caption("photo", 1, 10, 40) == "📄 1–10 / 40"
    assert eh.chunk_caption("anim", 7, 7, 40) == "📄 7 / 40 · 动图"
    assert eh.chunk_caption("file", 3, 4, 9).endswith("长图，按文件发")


# ================================================================ 图片

def _img(path: Path, size, mode="RGB", fmt=None, frames=1):
    Image = pytest.importorskip("PIL.Image")
    ims = [Image.new(mode, size, (200, 30 + 60 * i, 30, 128)[:len(mode)])
           for i in range(frames)]                  # 每帧不一样，不然 Pillow 会并成一帧
    path.parent.mkdir(parents=True, exist_ok=True)
    if frames > 1:
        ims[0].save(path, fmt, save_all=True, append_images=ims[1:])
    else:
        ims[0].save(path, fmt)
    return eh.PageFile(int(path.stem), path.name, True, path.stat().st_size)


def test_page_kind(tmp_path):
    d = tmp_path / "w"
    assert eh.page_kind(d / _img(d / "001.jpg", (800, 1200)).file) == "photo"
    assert eh.page_kind(d / _img(d / "002.png", (400, 4000)).file) == "file", "长条漫"
    assert eh.page_kind(d / _img(d / "003.gif", (50, 50), "RGB", "GIF", frames=3).file) == "anim"
    (d / "004.avif").write_bytes(b"not an image")
    assert eh.page_kind(d / "004.avif") == "file"


def test_photo_file_keeps_ok_jpeg_converts_the_rest(tmp_path):
    d = tmp_path / "w"
    ok = _img(d / "001.jpg", (800, 1200))
    assert eh.photo_file(d, ok) == d / "001.jpg"
    webp = _img(d / "002.webp", (3000, 4000), fmt="WEBP")
    out = eh.photo_file(d, webp)
    assert out == d / "photo" / "002.jpg"
    from PIL import Image
    with Image.open(out) as im:
        assert im.format == "JPEG" and max(im.size) == eh.PHOTO_SIDE
    big = _img(d / "003.png", (100, 100), "RGBA")
    big.size = eh.PHOTO_MAX + 1                 # 当它超过照片大小上限
    assert eh.photo_file(d, big) == d / "photo" / "003.jpg"


def test_chunk_files_and_cover(tmp_path):
    d = tmp_path / "w"
    files = [_img(d / "001.png", (300, 2000)), _img(d / "002.webp", (600, 800), fmt="WEBP")]
    assert eh.chunk_files(d, files, "file", 1, 1) == [d / "001.png"]
    assert eh.chunk_files(d, files, "photo", 2, 2) == [d / "photo" / "002.jpg"]
    cover = eh.make_cover(d, files[0])
    from PIL import Image
    with Image.open(cover) as im:
        w, h = im.size
    assert cover == d / "cover.jpg" and h <= eh.COVER_SIDE and abs(h / w - 1.6) < 0.02, \
        "长条漫当封面只取上面一截"


# ================================================================ 下载

class Resp:
    """网页（aiohttp 的样子）和图片（requests 的样子）两用。exc：图片读到一半断掉。"""

    def __init__(self, url, status=200, ctype="text/html", body=b"", exc=None):
        self.url, self.status = url, status
        self.headers = {"Content-Type": ctype}
        self._body = body if isinstance(body, bytes) else body.encode()
        self.content = SimpleNamespace(iter_chunked=self._chunks)
        self.exc = exc

    async def _chunks(self, n):
        yield self._body

    @property
    def status_code(self):
        return self.status

    def iter_content(self, n):
        yield self._body[: len(self._body) // 2] if self.exc else self._body
        if self.exc:
            raise self.exc

    async def text(self, errors="strict"):
        return self._body.decode()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeHTTP:
    """routes: 请求地址 -> Resp 或 [Resp, …]（依次返回）。图片走的同步请求也从这里取。"""
    current = None
    cookie_jar = ()

    def __init__(self, routes):
        self.routes, self.hits = routes, []
        FakeHTTP.current = self

    def get(self, url, **kw):
        self.hits.append(url)
        r = self.routes[url]
        return r.pop(0) if isinstance(r, list) else r


@pytest.fixture(autouse=True)
def _images_via_fake_http(monkeypatch):
    @contextlib.contextmanager
    def get(url, cookies):
        yield FakeHTTP.current.get(url)
    monkeypatch.setattr(eh, "_http_get", get)


def one_page_gallery():
    g = make_gallery()
    g.pages, g.names, g.length = [g.pages[0]], ["01.jpg"], 1
    return g


ORIG = "https://e-hentai.org/fullimg/4390749/1/06rtop/01.jpg"
SMALL = "https://n1.hath.network:8686/h/x/keystamp=1;xres=1280/01.webp"


async def test_original_when_cookie_set():
    object.__setattr__(CFG, "eh_cookie", "ipb_member_id=1; ipb_pass_hash=x")
    g = one_page_gallery()
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                     ORIG: Resp("https://h.hath.network/om/01.jpg", ctype="image/jpeg", body=b"J" * 10)})
    [pf] = await eh.download_all(http, g, wd())
    assert (pf.file, pf.orig, pf.size) == ("001.jpg", True, 10)
    assert (wd() / "001.jpg").read_bytes() == b"J" * 10
    assert SMALL not in http.hits


async def test_falls_back_to_resized_when_original_needs_login():
    object.__setattr__(CFG, "eh_cookie", "ipb_member_id=1; ipb_pass_hash=bad")
    g = one_page_gallery()
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                     ORIG: Resp("https://e-hentai.org/bounce_login.php?b=d", body=""),
                     SMALL: Resp(SMALL, ctype="image/webp", body=b"W" * 5)})
    [pf] = await eh.download_all(http, g, wd())
    assert (pf.file, pf.orig) == ("001.webp", False)
    assert "没有登录" in pf.note
    assert "缩小图" in eh.zip_caption(g, [pf], 1, 1)


async def test_without_cookie_no_original_attempt_and_reuse_manifest():
    g = one_page_gallery()
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                     SMALL: Resp(SMALL, ctype="image/webp", body=b"W" * 5)})
    [pf] = await eh.download_all(http, g, wd())
    assert ORIG not in http.hits and pf.note == "未配置 EH_COOKIE"
    http2 = FakeHTTP({})
    [again] = await eh.download_all(http2, g, wd())
    assert http2.hits == [] and again == pf, "下过的直接复用"
    # 后来填了 cookie：缩小图不算数，重新去拿原图，旧的 webp 删掉
    object.__setattr__(CFG, "eh_cookie", "ipb_member_id=1; ipb_pass_hash=x")
    http3 = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                      ORIG: Resp("https://h/01.jpg", ctype="image/jpeg", body=b"J")})
    [pf3] = await eh.download_all(http3, g, wd())
    assert pf3.orig and not (wd() / "001.webp").exists()


async def test_original_retried_once_after_dropped_connection():
    """H@H 节点断线（线上是 SSLEOFError）：原图再要一次，拿到了就不退回缩小图。"""
    object.__setattr__(CFG, "eh_cookie", "ipb_member_id=1; ipb_pass_hash=x")
    g = one_page_gallery()
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                     ORIG: [Resp("https://h/01.jpg", ctype="image/jpeg", body=b"JJJJ",
                                 exc=ConnectionError("EOF occurred in violation of protocol")),
                            Resp("https://h/01.jpg", ctype="image/jpeg", body=b"J" * 10)]})
    [pf] = await eh.download_all(http, g, wd())
    assert (pf.file, pf.orig, pf.size, pf.note) == ("001.jpg", True, 10, "")
    assert http.hits.count(ORIG) == 2 and SMALL not in http.hits


async def test_original_keeps_failing_falls_back_instead_of_failing_task():
    object.__setattr__(CFG, "eh_cookie", "ipb_member_id=1; ipb_pass_hash=x")
    g = one_page_gallery()
    cut = ConnectionError("EOF occurred in violation of protocol")
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                     ORIG: [Resp("https://h/01.jpg", ctype="image/jpeg", body=b"JJ", exc=cut),
                            Resp("https://h/01.jpg", ctype="image/jpeg", body=b"JJ", exc=cut)],
                     SMALL: Resp(SMALL, ctype="image/webp", body=b"W" * 5)})
    [pf] = await eh.download_all(http, g, wd())
    assert (pf.file, pf.orig) == ("001.webp", False) and "EOF" in pf.note


def test_cookies_only_go_with_their_domain():
    from http.cookies import SimpleCookie
    m = SimpleCookie()
    m["igneous"], m["stray"] = "abc", "x"
    m["igneous"]["domain"] = "exhentai.org"
    http = SimpleNamespace(cookie_jar=[m["igneous"], m["stray"]])
    assert eh._jar_cookies(http) == [("igneous", "abc", "exhentai.org")], \
        "没有域名的 cookie 不带，免得发给 H@H 节点"


async def test_download_sync_stops_when_cancelled(monkeypatch):
    """/killall 取消时，线程里的下载在下一块数据处停下，不会接着把图下完。"""
    import threading

    class Slow:
        url, status_code, headers = "https://h/01.jpg", 200, {"Content-Type": "image/jpeg"}

        def iter_content(self, n):
            for _ in range(1000):
                yield b"x"

    @contextlib.contextmanager
    def get(url, cookies):
        yield Slow()
    monkeypatch.setattr(eh, "_http_get", get)
    stop = threading.Event()
    stop.set()
    with pytest.raises(RuntimeError, match="已取消"):
        eh._download_sync("https://h/01.jpg", wd().parent / "x.part", [], stop)


async def test_page_without_original_link_is_original():
    g = one_page_gallery()
    page = '<img id="img" src="https://n/01.jpg" />'
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=page),
                     "https://n/01.jpg": Resp("https://n/01.jpg", ctype="image/jpeg", body=b"J")})
    [pf] = await eh.download_all(http, g, wd())
    assert pf.orig and pf.note == ""


async def test_broken_node_retries_with_nl():
    g = one_page_gallery()
    page2 = S_PAGE.replace("n1.hath", "n2.hath")
    small2 = SMALL.replace("n1.hath", "n2.hath")
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=S_PAGE),
                     SMALL: Resp(SMALL, status=502),
                     f"{g.pages[0]}?nl=48764-499136": Resp(g.pages[0], body=page2),
                     small2: Resp(small2, ctype="image/webp", body=b"W")})
    [pf] = await eh.download_all(http, g, wd())
    assert pf.size == 1 and http.hits[-1] == small2


async def test_quota_exhausted_is_fatal():
    g = one_page_gallery()
    page = '<img id="img" src="https://ehgt.org/g/509.gif" />'
    http = FakeHTTP({g.pages[0]: Resp(g.pages[0], body=page)})
    with pytest.raises(eh.EhError, match="509"):
        await eh.download_all(http, g, wd())


async def test_fetch_gallery_walks_thumb_pages_and_caps(monkeypatch):
    p0 = gallery_html(n_pages=5, page_links=range(1, 3), thumb_pages=3)
    p1 = gallery_html(n_pages=5, page_links=range(3, 5))
    p2 = gallery_html(n_pages=5, page_links=range(5, 6))
    http = FakeHTTP({G: Resp(G, body=p0), f"{G}?p=1": Resp(G, body=p1),
                     f"{G}?p=2": Resp(G, body=p2)})
    g = await eh.fetch_gallery(http, eh.parse(G))
    assert [u.rsplit("-", 1)[1] for u in g.pages] == ["1", "2", "3", "4", "5"]
    object.__setattr__(CFG, "eh_max_pages", 4)
    with pytest.raises(eh.EhError, match="EH_MAX_PAGES"):
        await eh.fetch_gallery(FakeHTTP({G: Resp(G, body=p0)}), eh.parse(G))


def test_check_disk(monkeypatch):
    g = make_gallery()
    monkeypatch.setattr(eh.shutil, "disk_usage", lambda p: SimpleNamespace(free=10))
    with pytest.raises(eh.EhError, match="磁盘空间不足"):
        eh.check_disk(g, wd())


def test_work_dirs_dropped_and_swept(tmp_path):
    for tid in (5, 6, 7):
        (eh.work_dir(tid) / "photo").mkdir(parents=True)
    (tmp_path / "a8_eh1.zip.part").write_bytes(b"x")
    eh.drop_work(5)
    assert not eh.work_dir(5).exists()
    assert eh.sweep_work({6}) == 1, "只删不在进行中的任务留下的目录"
    assert eh.work_dir(6).exists() and not eh.work_dir(7).exists()
    assert (tmp_path / "a8_eh1.zip.part").exists(), "文件归 clear_tmp_dir 管"


# ================================================================ zip

def test_volumes_and_zip(tmp_path):
    files = [eh.PageFile(i, f"{i:03d}.jpg", True, 40) for i in range(1, 6)]
    assert [len(v) for v in eh.plan_volumes(files, 100)] == [2, 2, 1]
    g = make_gallery()
    d = wd()
    d.mkdir(parents=True)
    for f in files:
        (d / f.file).write_bytes(b"x" * 40)
    import zipfile
    out = tmp_path / "a.zip"
    eh.write_zip(d, files, out)
    assert zipfile.ZipFile(out).namelist() == [f.file for f in files]
    assert eh.volume_name(g, 2, 3).endswith(".part2.zip")
    assert "/" not in eh.safe_name("a/b:c")


# ================================================================ 队列流程

def bad_request(msg="message to copy not found"):
    return TelegramBadRequest(method=SimpleNamespace(), message=msg)


class FakeBot:
    """记下 bot 做的每件事；copy_message 可以按 (来源, 消息 id) 设成失败。"""

    def __init__(self):
        self.log, self.n, self.broken = [], 1000, set()

    def _id(self):
        self.n += 1
        return SimpleNamespace(message_id=self.n)

    async def send_photo(self, chat, photo, **kw):
        self.log.append(("photo", chat, kw))
        return self._id()

    async def send_message(self, chat, text, **kw):
        self.log.append(("text", chat, text))
        return self._id()

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        if (from_chat_id, message_id) in self.broken:
            raise bad_request()
        self.log.append(("copy", chat_id, from_chat_id, message_id, kw))
        return self._id()

    async def delete_message(self, chat, mid):
        self.log.append(("delete", chat, mid))

    def copies(self):
        return [e for e in self.log if e[0] == "copy"]


class FakeClient:
    """user 账号：send_message / send_file 发进评论群，记下来；fail_at 让第 n 次 send_file 失败。"""

    def __init__(self):
        self.sent, self.n, self.fail_at, self.files = [], 2000, None, 0

    async def send_message(self, peer, text, **kw):
        self.n += 1
        self.sent.append(("text", peer, kw["reply_to"], text))
        return SimpleNamespace(id=self.n)

    async def send_file(self, peer, file, **kw):
        self.files += 1
        if self.fail_at == self.files:
            raise RuntimeError("网络断了")
        self.n += 1
        self.sent.append(("file", peer, kw.get("reply_to"), file, kw.get("caption"),
                          kw.get("force_document")))
        return SimpleNamespace(id=self.n)

    async def get_messages(self, peer, ids):
        return SimpleNamespace(media=f"media-of-{ids}")

    def albums(self):
        return [e for e in self.sent if e[0] == "file"]


class Pool:
    def __init__(self, client):
        self.client = client

    async def acquire(self, uid):
        return self.client

    def using(self, uid):
        class C:
            async def __aenter__(s):
                return s

            async def __aexit__(s, *a):
                return False
        return C()


@pytest.fixture
def runner(monkeypatch, tmp_path):
    r = Runner.__new__(Runner)
    r.bot = FakeBot()
    r.fast, r.slow = asyncio.Queue(), asyncio.Queue()
    r._tasks, r._active, r._started, r._bot_post = [], {}, 0, {}
    r.said, r.db, r.kv, r.calls = [], {}, {}, []
    r.client = FakeClient()

    async def update_task(tid, **kw):
        r.db.setdefault(tid, {}).update(kw)

    async def nop(*a, **k):
        return None

    async def say(job, text):
        r.said.append(text)

    async def kv_get(k):
        return r.kv.get(k)

    async def kv_set(k, v):
        if v is None:
            r.kv.pop(k, None)
        else:
            r.kv[k] = v

    monkeypatch.setattr(taskqueue.db, "update_task", update_task)
    monkeypatch.setattr(taskqueue.db, "bump_usage", nop)
    monkeypatch.setattr(taskqueue.db, "kv_get", kv_get)
    monkeypatch.setattr(taskqueue.db, "kv_set", kv_set)
    monkeypatch.setattr(taskqueue, "POOL", Pool(r.client))
    monkeypatch.setattr(taskqueue, "EH_ALBUM_GAP", 0)
    monkeypatch.setattr(r, "_say", say, raising=False)
    return r


async def test_submit_goes_to_slow_lane(runner, monkeypatch):
    async def add_task(*a, **k):
        return 5
    monkeypatch.setattr(taskqueue.db, "add_task", add_task)
    x = {"kind": "eh", "url": G}
    await runner.submit(42, G, 9, 77, extra=x)
    job = runner.slow.get_nowait()
    assert job.extra == x and job.lane == "slow" and runner.fast.empty()
    assert json.loads(runner.db[5]["extra"]) == x


def patch_pipeline(monkeypatch, runner, n_pages=3, kinds=None):
    """抓取、下载、图片处理、打包上传换成替身；Telegram 那几步走真代码 + 假 bot / 假账号。"""
    g = make_gallery()
    g.length = n_pages
    files = [eh.PageFile(i, f"{i:03d}.jpg", True, 100) for i in range(1, n_pages + 1)]
    calls = runner.calls

    async def fetch(http, ref):
        calls.append("fetch")
        return g

    async def download(http, gal, d, prog=None):
        calls.append("download")
        d.mkdir(parents=True, exist_ok=True)
        prog(n_pages, n_pages, 100 * n_pages)
        return files

    async def thread_of(client, channel, post):
        calls.append(("thread", channel, post))
        return "GROUP-PEER", 7000 + post

    async def zipup(job, gal, d, fs, client, suid, peer, top):
        calls.append(("zip", peer, top, len(fs)))
        return [501]

    monkeypatch.setattr(taskqueue.ehentai, "fetch_gallery", fetch)
    monkeypatch.setattr(taskqueue.ehentai, "download_all", download)
    monkeypatch.setattr(taskqueue.ehentai, "check_disk", lambda g, d: None)
    monkeypatch.setattr(taskqueue.ehentai, "thread_of", thread_of)
    monkeypatch.setattr(taskqueue.ehentai, "page_kinds",
                        lambda d, fs: list(kinds or ["photo"] * len(fs)))
    monkeypatch.setattr(taskqueue.ehentai, "make_cover", lambda d, f: d / "cover.jpg")
    monkeypatch.setattr(taskqueue.ehentai, "chunk_files",
                        lambda d, fs, kind, a, b: [d / f.file for f in fs[a - 1:b]])
    monkeypatch.setattr(runner, "_eh_zip", zipup, raising=False)
    return g


def new_job(**kw):
    return Job(5, 42, G, 9, 77, extra={"kind": "eh", "url": G}, lane="slow", **kw)


async def test_run_eh_full_flow(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner)
    wd().mkdir(parents=True)
    await runner._run_eh(new_job())
    bot, client = runner.bot, runner.client

    # ① bot 在图库频道发封面帖：不带按钮（带了 Telegram 不开评论区），评分收藏写进说明
    photo = bot.log[0]
    assert photo[:2] == ("photo", CHANNEL)
    assert photo[2]["caption"] == eh.caption_html(make_gallery(length=3), stats=True)
    assert "reply_markup" not in photo[2]
    post = 1001
    # ② user 账号在评论区发简介，回复的是封面帖在评论群里的那条
    assert runner.calls[2] == ("thread", CHANNEL, post)
    kind, peer, top, text = client.sent[0]
    assert (kind, peer, top) == ("text", "GROUP-PEER", 7000 + post) and "上传者说明" in text
    intro = 2001
    # ③ 本人先收到复制过来的封面，多一个直达评论区的浏览按钮，回复原消息
    card = bot.copies()[0]
    assert card[1:4] == (9, CHANNEL, post)
    assert card[4]["caption"] == eh.caption_html(make_gallery(length=3)), "评分收藏换成按钮"
    assert card[4]["reply_parameters"].message_id == 77
    browse = card[4]["reply_markup"].inline_keyboard[1][0]
    assert browse.url == f"https://t.me/c/2222222222/{post}?comment={intro}"
    # ④ 图片按页序进评论区，一组一个相册，第一张带页码
    [album] = client.albums()
    assert album[2] == 7000 + post and len(album[3]) == 3
    assert album[4] == ["📄 1–3 / 3", "", ""] and album[5] is False
    # ⑤ zip 从评论群复制给本人，回复那张封面
    assert runner.calls[-1] == ("zip", "GROUP-PEER", 7000 + post, 3)
    z = bot.copies()[1]
    assert z[1:4] == (9, GROUP, 501) and z[4]["reply_parameters"].message_id == 1002
    assert len(bot.copies()) == 2, "私聊里只有封面和 zip"
    # 收尾：记下这个图库发到了哪，临时目录删掉
    rec = json.loads(runner.kv["eh:4390749"])
    assert (rec["post"], rec["intro"], rec["zip"], rec["orig"]) == (post, intro, [501], True)
    assert rec["g"]["pages"] == []
    assert runner.db[5]["state"] == "done" and runner.db[5]["bytes_moved"] == 300
    assert not wd().exists()


async def test_run_eh_resumes_from_next_album(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner, n_pages=25)
    runner.client.fail_at = 2                 # 第二组发到一半断了
    job = new_job()
    with pytest.raises(RuntimeError):
        await runner._run_eh(job)
    saved = json.loads(runner.db[5]["extra"])
    assert saved["sent"] == 1 and saved["plan"] == [["photo", 1, 10], ["photo", 11, 20],
                                                    ["photo", 21, 25]]
    runner.client.fail_at = None
    runner.calls.clear()
    await runner._run_eh(Job(5, 42, G, 9, 77, extra=saved, lane="slow"))
    caps = [a[4][0] for a in runner.client.albums()]
    assert caps == ["📄 1–10 / 25", "📄 11–20 / 25", "📄 21–25 / 25"], "接着发，不重发"
    assert "fetch" not in runner.calls, "图库信息已经记着"
    assert sum(1 for e in runner.bot.log if e[0] == "photo") == 1, "封面帖不重发"
    assert sum(1 for e in runner.client.sent if e[0] == "text") == 1, "简介不重发"
    assert len(runner.bot.copies()) == 2, "本人的封面不重发，zip 发一次"


async def test_run_eh_rerun_after_done_sends_nothing(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner)
    await runner._run_eh(new_job())
    saved = json.loads(runner.db[5]["extra"])
    n_bot, n_client = len(runner.bot.log), len(runner.client.sent)
    runner.calls.clear()
    await runner._run_eh(Job(5, 42, G, 9, 77, extra=saved, lane="slow"))
    assert runner.calls == [] and len(runner.bot.log) == n_bot
    assert len(runner.client.sent) == n_client


async def test_run_eh_mixed_kinds(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner, n_pages=4, kinds=["photo", "file", "file", "anim"])
    await runner._run_eh(new_job())
    albums = runner.client.albums()
    assert [(a[4], a[5]) for a in albums] == [
        ("📄 1 / 4", False), (["📄 2–3 / 4 · 长图，按文件发", ""], True), ("📄 4 / 4 · 动图", False)]
    assert not isinstance(albums[0][3], list), "只有一张就不发成相册"


async def test_same_gallery_again_is_instant(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner)
    await runner._run_eh(new_job())
    runner.calls.clear()
    runner.bot.log.clear()
    sent = len(runner.client.sent)
    job = Job(6, 42, G, 10, 88, extra={"kind": "eh", "url": G}, lane="slow")
    await runner._run_eh(job)
    assert runner.calls == [] and len(runner.client.sent) == sent, "不下载、不发评论"
    card, z = runner.bot.copies()
    assert card[1:4] == (10, CHANNEL, 1001) and card[4]["reply_parameters"].message_id == 88
    assert z[1:4] == (10, GROUP, 501)
    assert runner.db[6]["state"] == "done"


async def test_cache_ignored_when_post_gone_or_now_original(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner)
    await runner._run_eh(new_job())
    # zip 被人删了：本人那份封面撤回，忘掉记录，从头做
    runner.bot.broken.add((GROUP, 501))
    runner.calls.clear()

    async def zipup(*a):
        return [502]
    monkeypatch.setattr(runner, "_eh_zip", zipup, raising=False)
    await runner._run_eh(Job(6, 42, G, 10, 88, extra={"kind": "eh", "url": G}, lane="slow"))
    assert ("delete", 10, 1004) in runner.bot.log
    assert runner.calls[:2] == ["fetch", "download"]
    assert json.loads(runner.kv["eh:4390749"])["zip"] == [502], "记录换成新的"
    # 以前是缩小图，现在填了 cookie：重新做（这次能拿原图）
    rec = json.loads(runner.kv["eh:4390749"])
    rec["orig"] = False
    runner.kv["eh:4390749"] = json.dumps(rec)
    object.__setattr__(CFG, "eh_cookie", "ipb_member_id=1; ipb_pass_hash=x")
    runner.calls.clear()
    await runner._run_eh(Job(7, 42, G, 10, 89, extra={"kind": "eh", "url": G}, lane="slow"))
    assert runner.calls[:2] == ["fetch", "download"]


async def test_run_eh_fw_via_bot_when_it_can_post(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner)

    async def target(t):
        return -100777
    monkeypatch.setattr(runner, "_bot_post_target", target, raising=False)
    await runner._run_eh(new_job(forward_to="@chan"))
    fw = [c for c in runner.bot.copies() if c[1] == -100777]
    assert [c[2:4] for c in fw] == [(CHANNEL, 1001), (GROUP, 501)]
    assert "⭐" not in fw[0][4]["caption"]
    assert [b.text for b in fw[0][4]["reply_markup"].inline_keyboard[1]] == ["原始链接"], \
        "去向的读者进不了图库频道，不给浏览按钮"


async def test_run_eh_fw_via_user_account_otherwise(runner, monkeypatch):
    patch_pipeline(monkeypatch, runner)
    out = []

    async def target(t):
        return None

    async def resolve(client, t):
        return f"entity:{t}"

    async def fsend(client, target, peer, ids):
        out.append(("fw", target, peer, ids))

    monkeypatch.setattr(runner, "_bot_post_target", target, raising=False)
    monkeypatch.setattr(taskqueue.forward, "resolve", resolve)
    monkeypatch.setattr(taskqueue.forward, "send", fsend)
    await runner._run_eh(new_job(forward_to="@grp"))
    cover = runner.client.sent[-1]
    assert cover[1] == "entity:@grp" and cover[3] == "media-of-1001"
    assert cover[4].endswith("⭐ 4.87 · ❤️ 4341"), "没有按钮，评分收藏写进说明"
    assert out == [("fw", "@grp", GROUP, [501])]


async def test_run_eh_refuses_when_not_configured(runner, monkeypatch):
    object.__setattr__(CFG, "eh_channel", 0)
    with pytest.raises(eh.EhError, match="EH_CHANNEL"):
        await runner._run_eh(new_job())
    object.__setattr__(CFG, "eh_channel", CHANNEL)
    monkeypatch.setattr(eh, "GROUP", None)
    with pytest.raises(eh.EhError, match="评论群"):
        await runner._run_eh(new_job())
    assert issubclass(eh.EhError, taskqueue.FATAL)


async def test_fail_drops_work_dir(runner):
    (wd() / "photo").mkdir(parents=True)
    await runner._fail(new_job(), "坏了")
    assert not wd().exists()


# ================================================================ 启动检查

class CheckBot:
    def __init__(self, linked=GROUP, ctype="channel", ch_admin=True, gr_admin=True):
        self.linked, self.ctype, self.ch_admin, self.gr_admin = linked, ctype, ch_admin, gr_admin

    async def get_chat(self, cid):
        if cid == CHANNEL:
            return SimpleNamespace(id=CHANNEL, type=self.ctype, title="图库", linked_chat_id=self.linked)
        return SimpleNamespace(id=cid, type="supergroup", title="评论", linked_chat_id=CHANNEL)

    async def get_chat_member(self, cid, uid):
        ok = self.ch_admin if cid == CHANNEL else self.gr_admin
        return SimpleNamespace(status="administrator" if ok else "member", can_post_messages=ok)


async def test_check_eh_says_bot_not_in_group(monkeypatch, caplog):
    import bot as botmod
    from aiogram.exceptions import TelegramForbiddenError

    class NotInGroup(CheckBot):
        async def get_chat_member(self, cid, uid):
            if cid != CHANNEL:
                raise TelegramForbiddenError(method=SimpleNamespace(),
                                             message="bot is not a member of the supergroup chat")
            return await super().get_chat_member(cid, uid)
    with pytest.raises(SystemExit):
        await botmod._check_eh(NotInGroup(), 1)
    assert "把 bot 加进评论群" in caplog.text


@pytest.mark.parametrize("kw", [dict(linked=None), dict(ctype="supergroup"),
                                dict(ch_admin=False), dict(gr_admin=False)])
async def test_check_eh_exits_on_misconfig(monkeypatch, kw):
    import bot as botmod
    monkeypatch.setattr(eh, "GROUP", None)
    with pytest.raises(SystemExit):
        await botmod._check_eh(CheckBot(**kw), 1)
    assert eh.GROUP is None


async def test_check_eh_finds_group(monkeypatch):
    import bot as botmod
    monkeypatch.setattr(eh, "GROUP", None)
    await botmod._check_eh(CheckBot(), 1)
    assert eh.GROUP == GROUP
    object.__setattr__(CFG, "eh_channel", CFG.relay_channel_id)
    with pytest.raises(SystemExit):
        await botmod._check_eh(CheckBot(), 1)


async def test_bot_ignores_messages_in_eh_group():
    """评论群里的自动转发、相册、带图库链接的简介都不能交给处理函数。"""
    import bot as botmod
    seen = []

    async def handler(event, data):
        seen.append(event.chat.id)

    for cid in (GROUP, CHANNEL, 42):
        await botmod._skip_eh_group(handler, SimpleNamespace(chat=SimpleNamespace(id=cid)), {})
    assert seen == [42]
