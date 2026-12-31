"""状态消息：同一个任务的更新按顺序发，失败原因不会被进度条盖掉、不会因限流丢掉。

线上见过：四个图库任务都失败了，状态却还停在「⬇️ 下载原图 1/51」，看着像还在跑，
/killall 说只有一个进行中，对不上。进度条是在后台发的，和随后的「❌ 失败」同时在路上，
谁后到谁留下；限流时 _say 等完就放弃，最后一句干脆没发。
"""
import asyncio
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

from aiogram.exceptions import TelegramRetryAfter  # noqa: E402

import sender  # noqa: E402
from taskqueue import Job, Runner  # noqa: E402


class Bot:
    """edit 有延迟（slow 里的文字慢）；flood 次数内的编辑先回限流。"""

    def __init__(self, slow=(), flood=0):
        self.shown, self.slow, self.flood, self.edits = None, set(slow), flood, 0

    async def send_message(self, chat, text, **kw):
        self.shown = text
        return SimpleNamespace(message_id=7)

    async def edit_message_text(self, text, chat_id, message_id):
        self.edits += 1
        if self.flood:
            self.flood -= 1
            raise TelegramRetryAfter(method=None, message="Too Many Requests", retry_after=0)
        await asyncio.sleep(0.05 if text in self.slow else 0)
        self.shown = text


def runner(bot):
    r = Runner.__new__(Runner)
    r.bot, r._tasks = bot, []
    return r


def job():
    return Job(1, 42, "l", 42, 9, status_msg_id=7)


async def test_final_text_not_overtaken_by_progress_in_flight():
    bot = Bot(slow={"⬇️ 1/51"})
    r, j = runner(bot), job()
    progress = asyncio.ensure_future(r._say(j, "⬇️ 1/51"))     # 后台发的进度条
    await asyncio.sleep(0)
    await r._say(j, "❌ 失败")
    await progress
    assert bot.shown == "❌ 失败"


async def test_queued_stale_progress_is_skipped():
    bot = Bot(slow={"a"})
    r, j = runner(bot), job()
    first = asyncio.ensure_future(r._say(j, "a"))
    await asyncio.sleep(0)
    stale = asyncio.ensure_future(r._say(j, "b"))               # 排队时就过时了
    await asyncio.sleep(0)
    await r._say(j, "c")
    await asyncio.gather(first, stale)
    assert bot.shown == "c" and bot.edits == 2, "b 不用再发"


async def test_rate_limited_final_text_is_sent_after_waiting():
    bot = Bot(flood=1)
    r, j = runner(bot), job()
    await r._say(j, "❌ 失败")
    assert bot.shown == "❌ 失败" and bot.edits == 2


async def test_reply_survives_deleted_request():
    """搬大文件时用户可能已经删了发链接的那条消息：照样送达、照样有状态消息，不能因此判失败。"""
    seen = []

    class B:
        async def copy_message(self, **kw):
            seen.append(kw["reply_parameters"])

        async def send_message(self, *a, **kw):
            seen.append(kw["reply_parameters"])
            return SimpleNamespace(message_id=1)

    r = Runner.__new__(Runner)
    r.bot = B()
    await sender.deliver(r.bot, -100, [5], 42, 9, is_album=False)
    await r._say(Job(1, 42, "l", 42, 9), "处理中")
    assert [(p.message_id, p.allow_sending_without_reply) for p in seen] == [(9, True)] * 2
