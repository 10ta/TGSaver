"""lowmem：aiogram 模型按需构建。每个用例都在干净的子进程里跑（要赶在 aiogram 导入之前）。"""
import re
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(code: str, env_extra: dict | None = None) -> str:
    import os
    env = {k: v for k, v in os.environ.items() if k != "AIOGRAM_EAGER"}
    env.update(env_extra or {})
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT,
                       capture_output=True, text=True, env=env, timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]
    return r.stdout


def test_every_model_builds_on_demand():
    """升级 aiogram / pydantic 后最该跑的一条：所有模型都能按需建出来。"""
    out = _run("""
        import sys, pydantic
        sys.path.insert(0, ".")
        import lowmem
        assert lowmem.install()
        import aiogram.types as T, aiogram.methods as M
        n = 0
        for mod in (T, M):
            for name in dir(mod):
                c = getattr(mod, name)
                if isinstance(c, type) and issubclass(c, pydantic.BaseModel) \\
                        and c.__module__.startswith(("aiogram.types", "aiogram.methods")):
                    c.model_rebuild(raise_errors=True)
                    assert c.__pydantic_complete__, name
                    n += 1
        print("built", n)
    """)
    assert int(re.search(r"built (\d+)", out).group(1)) > 500


def test_parse_and_build_after_lazy_install():
    _run("""
        import sys
        sys.path.insert(0, ".")
        import lowmem
        assert lowmem.install()
        from aiogram.types import (Update, InlineKeyboardMarkup, InlineKeyboardButton,
                                   InputRichMessage, InputMediaPhoto)
        from aiogram.methods import SendMessage, SendMediaGroup, SendRichMessage
        msg = {"message_id": 5, "date": 0, "chat": {"id": -100, "type": "channel", "title": "c"},
               "photo": [{"file_id": "a", "file_unique_id": "b", "width": 1, "height": 1}],
               "caption": "x", "caption_entities": [{"type": "bold", "offset": 0, "length": 1}],
               "reply_markup": {"inline_keyboard": [[{"text": "t", "url": "https://t.me/x",
                                                      "style": "primary"}]]}}
        u = Update.model_validate({"update_id": 1, "channel_post": msg})
        assert u.channel_post.reply_markup.inline_keyboard[0][0].style == "primary"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="a", url="https://t.me/x")]])
        SendMessage(chat_id=1, text="x", reply_markup=kb).model_dump()
        SendMediaGroup(chat_id=1, media=[InputMediaPhoto(media="https://p/1")]).model_dump()
        SendRichMessage(chat_id=1, rich_message=InputRichMessage(html="<p>x</p>")).model_dump()
    """)


def _rss(code_prefix: str, env=None) -> float:
    out = _run(code_prefix + """
        import gc; gc.collect()
        print("rss", [int(l.split()[1]) for l in open("/proc/self/status") if l.startswith("VmRSS")][0])
    """, env)
    return int(re.search(r"rss (\d+)", out).group(1)) / 1024


def test_saves_memory():
    lazy = _rss("""
        import sys; sys.path.insert(0, ".")
        import lowmem; assert lowmem.install()
        import aiogram
    """)
    eager = _rss("""
        import sys; sys.path.insert(0, ".")
        import lowmem; assert not lowmem.install()
        import aiogram
    """, {"AIOGRAM_EAGER": "1"})
    assert eager - lazy > 50, (eager, lazy)


def test_too_late_is_harmless():
    _run("""
        import sys; sys.path.insert(0, ".")
        import aiogram, lowmem
        assert not lowmem.install()
    """)


def test_bot_installs_before_aiogram():
    src = (ROOT / "bot.py").read_text()
    assert src.index("lowmem.install()") < src.index("from aiogram")
