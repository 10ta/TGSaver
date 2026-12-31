"""启动失败时进程要能退出（收尾关库），网络闪断时启动要重试。

线上：重启服务那一刻网络断了一下，get_me 报 TelegramNetworkError，
异常抛出来以后进程却不退出 —— aiosqlite 的线程不是守护线程，库没关，
解释器一直等它。systemd 以为服务还活着，不重启，bot 就一直不响应。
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

import pytest  # noqa: E402
from aiogram.exceptions import TelegramNetworkError  # noqa: E402

import bot as botmod  # noqa: E402


def net_error():
    return TelegramNetworkError(method=SimpleNamespace(), message="ClientConnectorError")


class FakeBot:
    def __init__(self, fails):
        self.fails, self.calls = fails, 0
        self.session = SimpleNamespace(close=self._close)
        self.closed = False

    async def _close(self):
        self.closed = True

    async def get_me(self):
        self.calls += 1
        if self.calls <= self.fails:
            raise net_error()
        return SimpleNamespace(id=1, username="b")


@pytest.fixture
def env(monkeypatch):
    closed = []

    async def nop(*a, **k):
        return None

    async def db_close():
        closed.append("db")

    monkeypatch.setattr(botmod.db, "init", nop)
    monkeypatch.setattr(botmod.db, "close", db_close)
    monkeypatch.setattr(botmod.tweet, "close", nop)
    monkeypatch.setattr(botmod.POOL, "stop", nop)
    monkeypatch.setattr(botmod.streamer, "clear_tmp_dir", lambda: 0)
    monkeypatch.setattr(botmod, "RUNNER", None)
    sleeps = []

    async def fast_sleep(s):
        sleeps.append(s)
    monkeypatch.setattr(botmod.asyncio, "sleep", fast_sleep)
    return SimpleNamespace(closed=closed, sleeps=sleeps)


def use_bot(monkeypatch, fake):
    monkeypatch.setattr(botmod, "Bot", lambda *a, **k: fake)


async def test_startup_failure_still_closes_db(env, monkeypatch):
    fake = FakeBot(fails=99)
    use_bot(monkeypatch, fake)
    with pytest.raises(TelegramNetworkError):
        await botmod.main()
    assert env.closed == ["db"] and fake.closed, "不关库，进程就卡住不退出"
    assert fake.calls == botmod.STARTUP_TRIES
    assert env.sleeps == [2, 4, 8, 16, 30, 30]


async def test_sys_exit_in_startup_still_closes_db(env, monkeypatch):
    fake = FakeBot(fails=0)
    use_bot(monkeypatch, fake)

    async def bad_relay(bot):
        sys.exit(1)
    monkeypatch.setattr(botmod, "_check_relay", bad_relay)
    with pytest.raises(SystemExit):
        await botmod.main()
    assert env.closed == ["db"] and fake.closed


async def test_get_me_retries_network_blip(env):
    fake = FakeBot(fails=2)
    me = await botmod._get_me(fake)
    assert me.username == "b" and fake.calls == 3 and env.sleeps == [2, 4]


async def test_shutdown_keeps_going_when_a_step_fails(env, monkeypatch):
    async def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(botmod.POOL, "stop", boom)
    fake = FakeBot(fails=0)
    await botmod._shutdown(fake)
    assert env.closed == ["db"] and fake.closed


async def test_polling_failure_exits_instead_of_hanging(env, monkeypatch):
    """aiogram 开始轮询前会再调一次 getMe，那一下断网轮询任务就没了：
    进程要带着错误退出让 systemd 重启，不能一直等退出信号。"""
    async def nop(*a, **k):
        return None

    class Dp:
        message = SimpleNamespace(outer_middleware=lambda f: None)

        def include_router(self, r):
            pass

        async def start_polling(self, *a, **k):
            raise net_error()

    for name in ("_check_relay", "_check_eh"):
        monkeypatch.setattr(botmod, name, nop)
    monkeypatch.setattr(botmod.menu, "setup", nop)
    monkeypatch.setattr(botmod.POOL, "start", nop)
    monkeypatch.setattr(botmod, "Dispatcher", Dp)
    monkeypatch.setattr(botmod, "Runner", lambda bot: SimpleNamespace(start=nop, stop=nop))
    use_bot(monkeypatch, FakeBot(fails=0))
    with pytest.raises(TelegramNetworkError):
        await asyncio.wait_for(botmod.main(), 2)
    assert env.closed == ["db"]
