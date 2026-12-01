"""说明样式「按钮卡片」：单媒体 / 预览 / 纯文字挂按钮（C），相册后跟富文本卡片（D）。"""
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

import sender  # noqa: E402
import tweet  # noqa: E402
from streamer import WebMedia  # noqa: E402
from tweet import Tweet  # noqa: E402


@pytest.fixture(autouse=True)
def sig(monkeypatch):
    monkeypatch.setattr(tweet, "SIGN_TEXT", "@欧派TV")
    monkeypatch.setattr(tweet, "SIGN_URL", "https://t.me/optv")


def _tw(text="正文", n=0, name="花无尘", sn="HuaWu", tid="1"):
    return Tweet(tid, name, sn, text, [WebMedia("photo", f"https://p/{i}") for i in range(n)])


class Bot:
    def __init__(self, rich_fails=False):
        self.calls = []
        self.rich_fails = rich_fails

    def _rec(self, name, *a, **kw):
        self.calls.append((name, a, kw))
        return SimpleNamespace(message_id=len(self.calls))

    async def send_message(self, *a, **kw):
        return self._rec("text", *a, **kw)

    async def send_photo(self, *a, **kw):
        return self._rec("photo", *a, **kw)

    async def send_media_group(self, *a, **kw):
        self._rec("group", *a, **kw)
        return [SimpleNamespace(message_id=i) for i in range(len(a[1]))]

    async def send_rich_message(self, *a, **kw):
        if self.rich_fails:
            raise RuntimeError("RICH_MESSAGE_INVALID")
        return self._rec("rich", *a, **kw)

    async def copy_message(self, **kw):
        return self._rec("copy", **kw)

    async def copy_messages(self, **kw):
        self._rec("copies", **kw)
        return kw["message_ids"]

    def names(self):
        return [c[0] for c in self.calls]


# ================================================================ 规划

def test_classic_untouched():
    t = _tw(n=1)
    assert tweet.plan(t, mode="media", ui="rich")["html"] == tweet.plan(t, mode="media")["html"], \
        "经典 html 原样保留，fw 和回退都靠它"
    assert "ui" not in tweet.plan(t, mode="media")


def test_single_media_buttons():
    p = tweet.plan(_tw(n=1), mode="media", ui="rich")
    assert p["ui"] == "buttons" and p["ui_caption"]
    assert p["ui_html"] == "<blockquote><b>花无尘</b> : 正文</blockquote>\n#HuaWu"
    assert p["buttons"] == [[{"text": "原帖链接", "url": "https://x.com/HuaWu/status/1",
                              "style": "primary"}],
                            [{"text": "via @欧派TV", "url": "https://t.me/optv", "style": None}]]


def test_via_without_url_stays_text(monkeypatch):
    monkeypatch.setattr(tweet, "SIGN_URL", "")
    p = tweet.plan(_tw(n=1), mode="media", ui="rich")
    assert p["ui_html"].endswith("\n\nvia @欧派TV") and len(p["buttons"]) == 1
    p = tweet.plan(_tw(n=2), mode="media", ui="rich")
    assert "<footer>via @欧派TV</footer>" in p["card"] and "t.me" not in p["card"]


def test_toggles_drop_buttons():
    p = tweet.plan(_tw(n=1), mode="media", ui="rich",
                   show=tweet.Show(source=False, via=False))
    assert p["buttons"] == [] and "#HuaWu" not in p["ui_html"]


def test_preview_and_text_use_buttons():
    for t, mode in ((_tw(n=3), "preview"), (_tw(), "media")):
        p = tweet.plan(t, mode=mode, ui="rich")
        assert p["ui"] == "buttons" and not p["ui_caption"] and p["buttons"]


def test_album_uses_card():
    p = tweet.plan(_tw(n=2), mode="media", ui="rich")
    assert p["ui"] == "card"
    c = p["card"]
    assert c.startswith("<p><b>花无尘</b> · #HuaWu</p><p>正文</p>")
    assert ('<tg-button type="url" style="primary" url="https://x.com/HuaWu/status/1">'
            "原帖链接</tg-button>") in c
    assert '<tg-button type="url" style="link" url="https://t.me/optv">via @欧派TV</tg-button>' in c
    assert "原帖链接" in p["fallback_html"]


def test_batch_card_labels_and_skip():
    a, b = _tw("甲", 1, "A", "a", "1"), _tw("乙", 3, "B", "b", "2")
    extra, media = tweet.plan_batch([a, b], skipped=1, ui="rich")
    c = extra["card"]
    assert len(media) == 4 and extra["ui"] == "card"
    assert "<p><b>1</b> · <b>A</b> · #a</p><p>甲</p><hr/><p><b>2-4</b> · <b>B</b> · #b</p>" in c
    assert ">原帖 1</tg-button>" in c and ">原帖 2-4</tg-button>" in c
    assert "其中 1 条未能取到" in c


def test_batch_text_only_card():
    extra, media = tweet.plan_batch([_tw("甲", 0, "A", "a", "1"), _tw("乙", 0, "B", "b", "2")],
                                    ui="rich")
    assert extra["mode"] == "text" and extra["ui"] == "card" and not media
    assert ">原帖 · a</tg-button>" in extra["card"]


def test_long_text_folds():
    long = "第一段" * 30 + "\n" + "后面" * 400
    c = tweet.plan(_tw(long, 2), mode="media", ui="rich")["card"]
    assert "<details><summary>展开全文（还有" in c
    head = c.split("<details>")[0]
    assert "后面后面" not in head and head.count("<p>") == 2   # 标题 + 第一段…


def test_card_escapes():
    c = tweet.plan(_tw("1 < 2 & <b>", 2, name="<i>x"), mode="media", ui="rich")["card"]
    assert "&lt;i&gt;x" in c and "1 &lt; 2 &amp; &lt;b&gt;" in c


def test_all_off_no_card(monkeypatch):
    p = tweet.plan(_tw(n=2), mode="media", ui="rich", show=tweet.Show(False, False, False, False))
    assert p["card"] == ""


# ================================================================ 快速路径

@pytest.mark.asyncio
async def test_direct_single_photo_buttons():
    bot = Bot()
    t = _tw(n=1)
    await sender.send_tweet_direct(bot, t, tweet.plan(t, mode="media", ui="rich"), 9, 5)
    (name, a, kw), = bot.calls
    assert name == "photo" and kw["caption"].endswith("#HuaWu")
    btn = kw["reply_markup"].inline_keyboard[0][0]
    assert btn.text == "原帖链接" and btn.style == "primary" and btn.url.startswith("https://x.com/")


@pytest.mark.asyncio
async def test_direct_album_then_card():
    bot = Bot()
    t = _tw(n=2)
    n = await sender.send_tweet_direct(bot, t, tweet.plan(t, mode="media", ui="rich"), 9, 5)
    assert bot.names() == ["group", "rich"] and n == 3
    assert all(g.caption is None for g in bot.calls[0][1][1]), "相册不带说明"
    assert "<tg-button" in bot.calls[1][1][1].html


@pytest.mark.asyncio
async def test_card_failure_falls_back_to_classic_text():
    bot = Bot(rich_fails=True)
    t = _tw(n=2)
    n = await sender.send_tweet_direct(bot, t, tweet.plan(t, mode="media", ui="rich"), 9, 5)
    assert bot.names() == ["group", "text"] and n == 3
    assert "原帖链接" in bot.calls[1][1][1]


@pytest.mark.asyncio
async def test_direct_preview_buttons():
    bot = Bot()
    t = _tw(n=3)
    await sender.send_tweet_direct(bot, t, tweet.plan(t, mode="preview", ui="rich"), 9, 5)
    (name, a, kw), = bot.calls
    assert name == "text" and "reply_markup" in kw and "原帖链接" not in a[1]


@pytest.mark.asyncio
async def test_direct_batch_text_card():
    bot = Bot()
    extra, _ = tweet.plan_batch([_tw("甲", 0, "A", "a", "1"), _tw("乙", 0, "B", "b", "2")],
                                ui="rich")
    await sender.send_tweet_direct(bot, None, extra, 9, 5)
    assert bot.names() == ["rich"]


# ================================================================ 慢速路径（中转后复制）

@pytest.mark.asyncio
async def test_relay_album_removes_caption_then_card():
    bot = Bot()
    extra = tweet.plan(_tw(n=2), mode="media", ui="rich")
    n = await sender.deliver_tweet(bot, -100, [7, 8], extra, 9, 5)
    assert bot.names() == ["copies", "rich"] and n == 3
    assert bot.calls[0][2]["remove_caption"] is True


@pytest.mark.asyncio
async def test_relay_single_overrides_caption_and_adds_buttons():
    bot = Bot()
    extra = tweet.plan(_tw(n=1), mode="media", ui="rich")
    await sender.deliver_tweet(bot, -100, [7], extra, 9, 5)
    (name, _, kw), = bot.calls
    assert name == "copy" and kw["caption"] == extra["ui_html"]
    assert kw["reply_markup"].inline_keyboard[0][0].text == "原帖链接"


@pytest.mark.asyncio
async def test_relay_single_long_text_goes_below():
    bot = Bot()
    extra = tweet.plan(_tw("字" * 2000, 1), mode="media", ui="rich")
    assert not extra["ui_caption"]
    await sender.deliver_tweet(bot, -100, [7], extra, 9, 5)
    assert bot.names() == ["copy", "text"]
    assert bot.calls[0][2]["caption"] == "" and bot.calls[0][2]["reply_markup"] is None
    assert "reply_markup" in bot.calls[1][2]


@pytest.mark.asyncio
async def test_classic_relay_unchanged():
    bot = Bot()
    extra = tweet.plan(_tw(n=2), mode="media")
    await sender.deliver_tweet(bot, -100, [7, 8], extra, 9, 5)
    assert bot.names() == ["copies"] and bot.calls[0][2]["remove_caption"] is None


# ================================================================ /help /status 进度条

import rich  # noqa: E402


def test_help_folds_every_section():
    import bot
    h = rich.fold_sections(bot.HELP)
    assert h.startswith("<p><b>TgSaver</b> — ")
    assert h.count("<details") == bot.HELP.count("\n<b>") and h.count("<details open>") == 1
    assert "<details open><summary>① 保存消息</summary><p>直接发消息链接：</p>" in h
    assert "<summary>命令</summary>" in h and "<code>t.me/频道名/123</code>" in h
    assert "<p></p>" not in h


def test_status_table():
    t = rich.table("状态", ["<b>凭据</b>　正常", "<b>中转</b>　<code>-100</code>", "",
                            "<b>任务</b>　完成 3"])
    assert t == ("<h3>状态</h3><table><tr><td><b>凭据</b></td><td>正常</td></tr>"
                 "<tr><td><b>中转</b></td><td><code>-100</code></td></tr></table>"
                 "<table><tr><td><b>任务</b></td><td>完成 3</td></tr></table>")


class _Msg:
    def __init__(self, fails):
        self.chat = SimpleNamespace(id=9)
        self.message_id = 5
        self.bot = Bot(rich_fails=fails)
        self.replies = []

    async def reply(self, text):
        self.replies.append(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_reply_falls_back(fails):
    m = _Msg(fails)
    await rich.reply(m, "<p>x</p>", "纯文本")
    assert (m.replies == ["纯文本"]) is fails
    assert (m.bot.names() == ["rich"]) is not fails


def test_bar():
    assert rich.bar(0) == "▱" * 10 and rich.bar(100) == "▰" * 10
    assert rich.bar(38) == "▰▰▰▰▱▱▱▱▱▱"
