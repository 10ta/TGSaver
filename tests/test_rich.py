"""说明样式「按钮卡片」：单媒体 / 预览 / 纯文字挂按钮（C），相册后跟富文本卡片（D）。"""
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


def test_batch_card_labels():
    a, b = _tw("甲", 1, "A", "a", "1"), _tw("乙", 3, "B", "b", "2")
    extra, media = tweet.plan_batch([a, b], ui="rich")
    c = extra["card"]
    assert len(media) == 4 and extra["ui"] == "card"
    assert "<p><b>1</b> · <b>A</b> · #a</p><p>甲</p><p><b>2-4</b> · <b>B</b> · #b</p>" in c
    assert c.count("<hr/>") == 1 and "</p><hr/><tg-button-row>" in c, \
        "条目之间不画线，文字和按钮之间一条"
    assert ">原帖 1</tg-button>" in c and ">原帖 2-4</tg-button>" in c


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


# ================================================================ fw：bot 直接发到去向频道

import taskqueue  # noqa: E402


class FwBot(Bot):
    id = 777

    def __init__(self, chat_type="channel", status="administrator", can_post=True,
                 missing=False, **kw):
        super().__init__(**kw)
        self.chat = (chat_type, status, can_post, missing)
        self.lookups = 0

    async def get_chat(self, target):
        self.lookups += 1
        if self.chat[3]:
            raise RuntimeError("chat not found")
        return SimpleNamespace(id=-100555, type=self.chat[0])

    async def get_chat_member(self, chat_id, user_id):
        assert user_id == 777
        return SimpleNamespace(status=self.chat[1], can_post_messages=self.chat[2])


def _runner(bot):
    r = taskqueue.Runner(bot)
    r.said = []

    async def say(job, text):
        r.said.append(text)

    async def drop(job):
        r.said.append("drop")
    r._say, r._drop_status = say, drop
    return r


def _job(extra, tw=None, relay=None):
    return SimpleNamespace(task_id=1, forward_to="@mych", extra=extra, tweet=tw,
                           relay_chat_id=-100 if relay else None, relay_ids=relay)


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,ok", [
    ({}, True),
    ({"status": "creator", "can_post": None}, True),
    ({"chat_type": "supergroup"}, False),
    ({"can_post": False}, False),
    ({"status": "member"}, False),
    ({"missing": True}, False),
])
async def test_bot_post_target(kw, ok):
    bot = FwBot(**kw)
    r = _runner(bot)
    assert (await r._bot_post_target("@mych") == -100555) is ok
    await r._bot_post_target("@mych")
    assert bot.lookups == 1, "结果要缓存"


@pytest.mark.asyncio
async def test_bot_fw_sends_same_card_to_channel():
    bot = FwBot()
    r = _runner(bot)
    t = _tw(n=2)
    assert await r._bot_forward_tweet(_job(tweet.plan(t, mode="media", ui="rich"), t),
                                      relayed=False)
    assert bot.names() == ["group", "rich"]
    assert bot.calls[0][1][0] == -100555 and bot.calls[1][1][0] == -100555
    assert r.said == ["drop"]


@pytest.mark.asyncio
async def test_bot_fw_relayed_copies_from_relay():
    bot = FwBot()
    r = _runner(bot)
    extra = tweet.plan(_tw(n=1), mode="media", ui="rich")
    assert await r._bot_forward_tweet(_job(extra, relay=[7]), relayed=True)
    (name, _, kw), = bot.calls
    assert name == "copy" and kw["chat_id"] == -100555 and kw["reply_markup"]


@pytest.mark.asyncio
async def test_bot_fw_not_used_for_classic_or_without_admin():
    t = _tw(n=2)
    bot = FwBot()
    assert not await _runner(bot)._bot_forward_tweet(_job(tweet.plan(t, mode="media"), t),
                                                     relayed=False)
    bot = FwBot(status="member")
    assert not await _runner(bot)._bot_forward_tweet(
        _job(tweet.plan(t, mode="media", ui="rich"), t), relayed=False)
    assert bot.calls == [], "不能发时什么都不发，交给 user 账号"


@pytest.mark.asyncio
async def test_bot_fw_url_rejected_falls_back(monkeypatch):
    async def reject(*a, **kw):
        raise sender.UrlRejected("nope")
    monkeypatch.setattr(sender, "send_tweet_direct", reject)
    r = _runner(FwBot())
    t = _tw(n=2)
    assert not await r._bot_forward_tweet(_job(tweet.plan(t, mode="media", ui="rich"), t),
                                          relayed=False)
    assert r.said == []


@pytest.mark.asyncio
async def test_bot_fw_other_error_reported(monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("CHAT_WRITE_FORBIDDEN")
    monkeypatch.setattr(sender, "send_tweet_direct", boom)
    r = _runner(FwBot())
    t = _tw(n=2)
    assert await r._bot_forward_tweet(_job(tweet.plan(t, mode="media", ui="rich"), t),
                                      relayed=False)
    assert r.said == ["⚠️ 转发失败：CHAT_WRITE_FORBIDDEN"]


# ================================================================ 合一：整条一条富文本

import prefs  # noqa: E402
from aiogram.types import (InputRichBlockAnimation, InputRichBlockButtons,  # noqa: E402
                           InputRichBlockCollage, InputRichBlockDetails,
                           InputRichBlockDivider, InputRichBlockFooter, InputRichBlockPhoto,
                           InputRichBlockVideo, RichTextBold)


def _mix(text="正文"):
    return Tweet("1", "花无尘", "HuaWu", text,
                 [WebMedia("photo", "https://p/1"), WebMedia("video", "https://v/2", 640, 360, 12),
                  WebMedia("gif", "https://g/3")])


def test_merged_plan_keeps_card_and_fallback():
    p = tweet.plan(_mix(), mode="media", ui="merged")
    assert p["ui"] == "merged" and p["card"] and "原帖链接" in p["fallback_html"]
    assert p["merged"]["items"] == [{"head": ["花无尘", "#HuaWu"], "short": "正文",
                                     "more": "", "label": False}]
    assert p["merged"]["buttons"][-1][0]["style"] == "link"
    assert json_roundtrip(p) == p, "要能落库"


def json_roundtrip(x):
    import json
    return json.loads(json.dumps(x))


def test_merged_only_where_card_would_be():
    assert tweet.plan(_tw(n=1), mode="media", ui="merged")["ui"] == "buttons"
    assert tweet.plan(_mix(), mode="preview", ui="merged")["ui"] == "buttons"
    extra, _ = tweet.plan_batch([_tw("甲", 0, "A", "a", "1"), _tw("乙", 0, "B", "b", "2")],
                                ui="merged")
    assert extra["ui"] == "card", "没有媒体就没什么可合的"
    extra, _ = tweet.plan_batch([_tw("甲", 1, "A", "a", "1"), _tw("乙", 2, "B", "b", "2")],
                                ui="merged")
    assert extra["ui"] == "merged"


def test_merged_message_blocks(monkeypatch):
    monkeypatch.setattr(tweet, "SIGN_URL", "")
    t = _mix("第一行\n" + "字" * 400)
    m = sender.merged_message(tweet.plan(t, mode="media", ui="merged"), t.media)
    b = m.blocks
    assert isinstance(b[0], InputRichBlockCollage)
    assert [type(x) for x in b[0].blocks] == [InputRichBlockPhoto, InputRichBlockVideo,
                                              InputRichBlockAnimation]
    assert b[0].blocks[1].video.media == "https://v/2" and b[0].blocks[1].video.width == 640
    assert b[1].text == [RichTextBold(text="花无尘"), " · ", "#HuaWu"]
    assert b[2].text == "第一行"
    assert isinstance(b[4], InputRichBlockDetails) and "展开全文" in b[4].summary
    assert isinstance(b[5], InputRichBlockDivider)
    assert isinstance(b[6], InputRichBlockButtons) and b[6].buttons[0].style == "primary"
    assert isinstance(b[-1], InputRichBlockFooter) and b[-1].text == "via @欧派TV"


def test_merged_single_media_no_collage_and_dividers():
    a, c = _tw("甲", 1, "A", "a", "1"), _tw("乙", 1, "B", "b", "2")
    extra, media = tweet.plan_batch([a, c], ui="merged")
    b = sender.merged_message(extra, media).blocks
    assert isinstance(b[0], InputRichBlockCollage) and len(b[0].blocks) == 2
    divs = [i for i, x in enumerate(b) if isinstance(x, InputRichBlockDivider)]
    first_btn = next(i for i, x in enumerate(b) if isinstance(x, InputRichBlockButtons))
    assert divs == [first_btn - 1], "只有文字和按钮之间一条"
    one = sender.merged_message(extra, media[:1]).blocks
    assert isinstance(one[0], InputRichBlockPhoto)


@pytest.mark.asyncio
async def test_direct_merged_is_one_message():
    bot = Bot()
    t = _mix()
    n = await sender.send_tweet_direct(bot, t, tweet.plan(t, mode="media", ui="merged"), 9, 5)
    assert bot.names() == ["rich"] and n == 1
    assert isinstance(bot.calls[0][1][1].blocks[0], InputRichBlockCollage)


@pytest.mark.asyncio
async def test_direct_merged_failure_falls_back_to_album_and_card():
    class Half(Bot):
        async def send_rich_message(self, *a, **kw):
            if a[1].blocks:
                raise RuntimeError("RICH_MEDIA_INVALID")
            return await super().send_rich_message(*a, **kw)
    bot = Half()
    t = _tw(n=2)
    n = await sender.send_tweet_direct(bot, t, tweet.plan(t, mode="media", ui="merged"), 9, 5)
    assert bot.names() == ["group", "rich"] and n == 3
    assert bot.calls[1][1][1].html, "退回的是 HTML 卡片"


class RelayBot(Bot):
    """中转频道里：7 是图片，8 是视频，9 是动图，10 是文件。"""

    async def forward_message(self, *a, **kw):
        self._rec("forward", *a, **kw)
        mid, f = a[2], SimpleNamespace(file_id=f"F{a[2]}", width=640, height=360, duration=3)
        return SimpleNamespace(message_id=mid + 100,
                               photo=[SimpleNamespace(file_id="small"), f] if mid == 7 else None,
                               video=f if mid == 8 else None,
                               animation=f if mid == 9 else None)

    async def delete_messages(self, *a, **kw):
        self._rec("delete", *a, **kw)


@pytest.mark.asyncio
async def test_relay_merged_is_one_message():
    """媒体走了中转也还是一条：用 file_id 发，转发的副本删掉；fw 再发一次不重复转发。"""
    bot = RelayBot()
    extra = tweet.plan(_mix(), mode="media", ui="merged")
    assert await sender.deliver_tweet(bot, -100, [7, 8, 9], extra, 9, 5) == 1
    assert bot.names() == ["forward"] * 3 + ["delete", "rich"]
    assert bot.calls[3][1] == (-100, [107, 108, 109])
    b = bot.calls[4][1][1].blocks[0].blocks
    assert [type(x) for x in b] == [InputRichBlockPhoto, InputRichBlockVideo,
                                    InputRichBlockAnimation]
    assert [b[0].photo.media, b[1].video.media, b[2].animation.media] == ["F7", "F8", "F9"]
    json.dumps(extra)       # 会跟着任务落库
    await sender.deliver_tweet(bot, -100, [7, 8, 9], extra, 77, None)
    assert bot.names()[5:] == ["rich"]


@pytest.mark.asyncio
async def test_relay_merged_falls_back_to_album_and_card():
    extra = tweet.plan(_tw(n=2), mode="media", ui="merged")
    bot = RelayBot()
    await sender.deliver_tweet(bot, -100, [7, 10], dict(extra), 9, 5)
    assert bot.names() == ["forward", "forward", "delete", "copies", "rich"]
    assert bot.calls[2][1] == (-100, [107, 110]), "失败了副本也要删"
    bot = Bot()             # 不能转发
    await sender.deliver_tweet(bot, -100, [7, 8], dict(extra), 9, 5)
    assert bot.names() == ["copies", "rich"] and bot.calls[1][1][1].html
    bot = RelayBot()        # 相册被拆开过：照旧逐条
    await sender.deliver_tweet(bot, -100, [7, 8], {**extra, "split": True}, 9, 5)
    assert "forward" not in bot.names()


def test_ui_style_cycle_and_migration():
    p = prefs.Prefs()
    assert p.ui_style == "rich"
    assert prefs.toggle(p, "ui_style") == {"ui_style": "merged"}
    assert prefs.toggle(prefs.Prefs(ui_style="merged"), "ui_style") == {"ui_style": "classic"}
    assert prefs.toggle(prefs.Prefs(ui_style="classic"), "ui_style") == {"ui_style": "rich"}
    assert prefs.toggle(p, "rich_ui") == {"ui_style": "merged"}, "旧面板上的按钮照样能用"
    assert prefs._decode('{"rich_ui": false}').ui_style == "classic"
    assert prefs._decode('{"rich_ui": true}').ui_style == "rich"
    assert prefs._decode('{"ui_style": "bogus"}').ui_style == "rich"
    kb = prefs.keyboard(prefs.Prefs(ui_style="merged"), None)
    assert kb.inline_keyboard[4][0].text == "说明样式：合一"


# ================================================================ 卡片版式：紧凑 / 引用

def test_card_quote_layout_html():
    a, b = _tw("甲", 1, "A", "a", "1"), _tw("乙", 1, "B", "b", "2")
    extra, _ = tweet.plan_batch([a, b], ui="rich", layout="quote")
    c = extra["card"]
    assert c.startswith("<blockquote><p><b>1</b> · <b>A</b> · #a</p><p>甲</p></blockquote>"
                        "<blockquote><p><b>2</b>")
    assert c.count("<hr/>") == 1


def test_card_no_divider_without_buttons():
    c = tweet.plan(_tw(n=2), mode="media", ui="rich",
                   show=tweet.Show(source=False, via=False))["card"]
    assert c and "<hr/>" not in c


def test_merged_quote_layout_blocks():
    from aiogram.types import InputRichBlockBlockQuotation
    a, b = _tw("甲", 1, "A", "a", "1"), _tw("乙" * 400, 1, "B", "b", "2")
    extra, media = tweet.plan_batch([a, b], ui="merged", layout="quote")
    assert extra["merged"]["layout"] == "quote"
    blocks = sender.merged_message(extra, media).blocks
    quotes = [x for x in blocks if isinstance(x, InputRichBlockBlockQuotation)]
    assert len(quotes) == 2
    assert isinstance(quotes[1].blocks[-1], InputRichBlockDetails), "长文折叠在引用块里面"
    assert not any(isinstance(x, InputRichBlockDivider) for q in quotes for x in q.blocks)


def test_card_layout_setting():
    p = prefs.Prefs()
    assert p.card_layout == "compact"
    assert prefs.toggle(p, "card_layout") == {"card_layout": "quote"}
    assert prefs.toggle(prefs.Prefs(card_layout="quote"), "card_layout") == {"card_layout": "compact"}
    assert prefs._decode('{"card_layout": "quote"}').card_layout == "quote"
    assert prefs._decode('{"card_layout": "x"}').card_layout == "compact"
    kb = prefs.keyboard(prefs.Prefs(card_layout="quote"), None)
    assert kb.inline_keyboard[4][1].text == "卡片版式：引用"
