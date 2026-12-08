"""转写（tr）：指令解析、时长与时间段、选字幕轨、字幕格式转换、子进程调用、队列流程。

yt-dlp 和 Whisper 都用假子进程替身，不联网、不需要装转写依赖。
只有最后一组（whisper_job 的分段解码）用到 PyAV，没装就跳过。
"""
import asyncio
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

import parser as tg_parser  # noqa: E402
import prefs  # noqa: E402
import taskqueue  # noqa: E402
import transcribe as tr  # noqa: E402
from config import CFG  # noqa: E402
from taskqueue import Job, Runner  # noqa: E402

YT = "https://youtu.be/dQw4w9WgXcQ"


@pytest.fixture(autouse=True)
def _restore_cfg():
    keep = {k: getattr(CFG, k) for k in ("transcribe", "whisper_model", "tmp_dir",
                                         "ytdlp_proxy", "transcribe_max_minutes")}
    yield
    for k, v in keep.items():
        object.__setattr__(CFG, k, v)


# ================================================================ 指令解析

@pytest.mark.parametrize("text, want", [
    (f"{YT} tr", (YT, "fr", None, None)),
    (f"{YT} TR", (YT, "fr", None, None)),
    (f"{YT} tr 12:30-18:00", (YT, "fr", 750, 1080)),
    (f"{YT} tr en", (YT, "en", None, None)),
    (f"{YT} tr EN 1:02:03-1:10:00", (YT, "en", 3723, 4200)),
    (f"{YT} tr 0:05-0:40 de", (YT, "de", 5, 40)),
    (f"tr {YT}", (YT, "fr", None, None)),
    (f"{YT} tr 12:30–18:00", (YT, "fr", 750, 1080)),          # 全角破折号
    (f"{YT} tr tr", (YT, "tr", None, None)),                   # 第二个 tr 是土耳其语
    ("youtu.be/dQw4w9WgXcQ tr", (YT, "fr", None, None)),        # 不带 https://
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30 tr",
     ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30", "fr", None, None)),
    ("https://youtube.com/shorts/abcdefghijk tr", ("https://youtube.com/shorts/abcdefghijk", "fr", None, None)),
    ("https://m.youtube.com/watch?v=abcdefghijk tr", ("https://m.youtube.com/watch?v=abcdefghijk", "fr", None, None)),
    ("https://www.twitch.tv/videos/123456789 tr", ("https://www.twitch.tv/videos/123456789", "fr", None, None)),
])
def test_parse_ok(text, want):
    r = tr.parse_request(text)
    assert (r.url, r.lang, r.start, r.end) == want


@pytest.mark.parametrize("text", [
    YT,                              # 不带 tr 的 YouTube 链接：保持原来的行为
    "tr",
    "我觉得 tr 这个词挺好",            # 普通句子里的 tr，没有链接
    "t.me/chan/123",
    "",
])
def test_not_a_tr_command(text):
    assert tr.parse_request(text) is None


@pytest.mark.parametrize("text, needle", [
    (f"{YT} tr blah", "blah"),
    (f"{YT} tr 12:30", "12:30"),                       # 只写一个时间点
    (f"{YT} tr 18:00-12:30", "结束要晚于开始"),
    (f"{YT} tr 12:75-13:00", "小于 60"),
    (f"{YT} tr fr en", "一种语言"),
    (f"{YT} tr 1:00-2:00 3:00-4:00", "一个时间段"),
    (f"{YT} tr xx", "xx"),                             # 两个字母但不是语言代码
    (f"{YT} https://youtu.be/abcdefghijk tr", "一个视频"),
    ("https://vimeo.com/12345 tr", "暂不支持"),
    ("https://t.me/chan/123 tr", "暂不支持"),
])
def test_parse_errors(text, needle):
    with pytest.raises(tr.TrParseError) as e:
        tr.parse_request(text)
    assert needle in str(e.value)


@pytest.mark.parametrize("text, fw, want", [
    (f"{YT} tr fw @mychan", "@mychan", (None, None)),
    (f"{YT} tr 12:30-18:00 fw", None, (750, 1080)),
    (f"{YT} fw @mychan tr en", "@mychan", (None, None)),
    (f"{YT} tr nosp fw", None, None),                 # nosp 对 tr 没意义，要提示
])
def test_parse_together_with_fw(text, fw, want):
    """fw 先剥（bot.on_text 的顺序），剩下的交给 tr。"""
    has_fw, spec, rest = tg_parser.parse_forward(text)
    assert has_fw and spec == fw
    if want is None:
        with pytest.raises(tr.TrParseError):
            tr.parse_request(rest)
        return
    r = tr.parse_request(rest)
    assert (r.start, r.end) == want


def test_to_extra_roundtrip():
    r = tr.parse_request(f"{YT} tr 1:00-2:00 en")
    x = r.to_extra("subs")
    assert x == {"kind": "tr", "url": YT, "lang": "en", "start": 60, "end": 120, "mode": "subs",
                 "multi": False}
    assert json.loads(json.dumps(x)) == x
    assert r.to_extra("garbage")["mode"] == "both"


def test_clock():
    assert tr.parse_clock("12:30") == 750
    assert tr.parse_clock("1:02:03") == 3723
    assert tr.fmt_clock(750) == "12:30"
    assert tr.fmt_clock(3723) == "1:02:03"
    assert tr.fmt_clock(5) == "0:05"


# ================================================================ 时长与直播

def test_length_limit_without_range():
    assert tr.check_length(1700, None, None, 30) == (0, 1700)
    with pytest.raises(tr.TranscribeError, match="超过上限 30 分钟"):
        tr.check_length(31 * 60, None, None, 30)


def test_length_limit_applies_to_the_range():
    # 两小时的视频，只要 12:30-18:00：可以
    assert tr.check_length(7200, 750, 1080, 30) == (750, 1080)
    with pytest.raises(tr.TranscribeError, match="这一段"):
        tr.check_length(7200, 0, 40 * 60, 30)


def test_length_range_clipped_and_out_of_bounds():
    assert tr.check_length(900, 750, 1080, 30) == (750, 900)
    with pytest.raises(tr.TranscribeError, match="超出"):
        tr.check_length(600, 750, 1080, 30)


def test_length_unknown_and_unlimited():
    with pytest.raises(tr.TranscribeError, match="时长"):
        tr.check_length(None, None, None, 30)
    assert tr.check_length(5 * 3600, None, None, 0) == (0, 5 * 3600)


@pytest.mark.parametrize("info", [
    {"is_live": True}, {"live_status": "is_live"}, {"live_status": "is_upcoming"},
    {"live_status": "post_live"},
])
def test_live_rejected(info):
    with pytest.raises(tr.TranscribeError, match="直播"):
        tr.check_live(info)


def test_finished_stream_ok():
    tr.check_live({"live_status": "was_live"})
    tr.check_live({"live_status": "not_live"})


# ================================================================ 选字幕轨

def test_pick_manual_first():
    info = {"subtitles": {"fr-FR": [], "en": []}, "automatic_captions": {"fr-orig": []}}
    assert tr.pick_subs(info, "fr") == ("fr-FR", False)


def test_pick_auto_original():
    info = {"automatic_captions": {"fr-orig": [], "fr": [], "en": []}}
    assert tr.pick_subs(info, "fr") == ("fr-orig", True)


def test_pick_skips_machine_translation():
    """原声是英语时，那条 fr 自动字幕是翻译出来的，不算。"""
    info = {"automatic_captions": {"en-orig": [], "en": [], "fr": []}, "language": "en"}
    assert tr.pick_subs(info, "fr") is None


def test_pick_auto_without_orig_marker():
    info = {"automatic_captions": {"fr": []}, "language": "fr"}
    assert tr.pick_subs(info, "fr") == ("fr", True)
    info = {"automatic_captions": {"fr": []}, "language": "de"}
    assert tr.pick_subs(info, "fr") is None


def test_pick_ignores_live_chat_and_nothing():
    assert tr.pick_subs({"subtitles": {"live_chat": []}}, "fr") is None
    assert tr.pick_subs({}, "fr") is None


# ================================================================ 字幕格式

def test_srt_format():
    out = tr.to_srt([(0, 1.5, "Bonjour"), (1.5, 1.5, "  "), (3661.0049, 3662, "à tous\nici")])
    assert out == ("1\n00:00:00,000 --> 00:00:01,500\nBonjour\n\n"
                   "2\n01:01:01,005 --> 01:01:02,000\nà tous\nici\n")


def test_srt_zero_length_gets_a_tick():
    assert "00:00:02,000 --> 00:00:02,010" in tr.to_srt([(2, 2, "x")])


def test_shift_and_clip():
    cues = [(0, 2, "a"), (2, 4, "b"), (4, 6, "c")]
    assert tr.shift(cues, 750) == [(750, 752, "a"), (752, 754, "b"), (754, 756, "c")]
    assert tr.clip(cues, 3, 4.5) == [(2, 4, "b"), (4, 6, "c")]
    assert tr.clip(cues, None, None) == cues


JSON3 = {"events": [
    {"tStartMs": 0, "dDurationMs": 200000},                                 # 窗口定义，没有 segs
    {"tStartMs": 1000, "dDurationMs": 4000, "wWinId": 1,
     "segs": [{"utf8": "bonjour"}, {"utf8": " à", "tOffsetMs": 400}, {"utf8": " tous"}]},
    {"tStartMs": 3000, "dDurationMs": 10, "aAppend": 1, "segs": [{"utf8": "\n"}]},
    {"tStartMs": 3010, "dDurationMs": 4000, "wWinId": 1,
     "segs": [{"utf8": "on"}, {"utf8": " commence"}]},
]}


def test_json3_to_cues():
    cues = tr.cues_from_json3(JSON3)
    assert cues == [(1.0, 3.01, "bonjour à tous"), (3.01, 7.01, "on commence")]


ROLLING_VTT = """WEBVTT
Kind: captions
Language: fr

00:00:01.000 --> 00:00:03.000 align:start position:0%
bonjour<00:00:01.500><c> à</c><00:00:02.000><c> tous</c>

00:00:03.000 --> 00:00:03.010 align:start position:0%
bonjour à tous

00:00:03.010 --> 00:00:05.000 align:start position:0%
bonjour à tous
on<00:00:03.500><c> commence</c>

00:00:05.000 --> 00:00:07.000 align:start position:0%
on commence
c'est parti &amp; voilà
"""


def test_rolling_vtt_dedup():
    cues = tr.cues_from_text(ROLLING_VTT, rolling=True)
    assert [c[2] for c in cues] == ["bonjour à tous", "on commence", "c'est parti & voilà"]
    assert cues[0][:2] == (1.0, 3.0)


def test_manual_vtt_and_srt_keep_repeats():
    srt = "1\n00:00:01,000 --> 00:00:02,000\nNon.\n\n2\n00:00:02,000 --> 00:00:03,000\nNon.\n"
    assert [c[2] for c in tr.cues_from_text(srt)] == ["Non.", "Non."]


def test_cues_from_file(tmp_path):
    f = tmp_path / "a.fr-orig.json3"
    f.write_text(json.dumps(JSON3))
    assert len(tr.cues_from_file(f, auto=True)) == 2
    g = tmp_path / "a.fr.vtt"
    g.write_text(ROLLING_VTT)
    assert len(tr.cues_from_file(g, auto=True)) == 3


def test_file_stem():
    assert tr.file_stem('Le "Journal": 20/11 ?', None, None) == "Le Journal 20 11"
    assert tr.file_stem("x" * 200, None, None) == "x" * 80
    assert tr.file_stem("", None, None) == "video"
    assert tr.file_stem("Cours", 750, 1080) == "Cours.12-30_18-00"


# ================================================================ 没装 / 报错说人话

def test_unavailable(monkeypatch):
    object.__setattr__(CFG, "transcribe", False)
    assert tr.unavailable() == tr.NOT_INSTALLED
    object.__setattr__(CFG, "transcribe", True)
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda m: None)
    assert tr.unavailable() == tr.NOT_INSTALLED
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda m: object())
    assert tr.unavailable() is None
    assert "./init.sh" in tr.NOT_INSTALLED


def test_explain_blocked_mentions_proxy():
    tail = ["ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies"]
    object.__setattr__(CFG, "ytdlp_proxy", "")
    assert "YTDLP_PROXY" in tr.explain_ytdlp(tail)
    object.__setattr__(CFG, "ytdlp_proxy", "socks5://127.0.0.1:7050")
    assert "127.0.0.1:7050" in tr.explain_ytdlp(tail)


def test_explain_generic_error_is_escaped():
    msg = tr.explain_ytdlp(["noise", "ERROR: [youtube] abc: Video <unavailable>"])
    assert "Video &lt;unavailable&gt;" in msg


def test_explain_whisper():
    assert "内存" in tr.explain_whisper(-9, [])
    assert "boom" in tr.explain_whisper(1, ["P 1.0", "E RuntimeError: boom"])


# ================================================================ 子进程（假替身）

class FakeProc:
    """假子进程：按行吐出 lines，可选地在开始时执行 on_start（写结果文件之类）。"""

    def __init__(self, lines=(), code=0, block=False):
        self._lines = [l.encode() + b"\n" for l in lines]
        self.code, self.block = code, block
        self.returncode = None
        self.pid = None
        self.killed = False
        self.stdout = self

    async def readline(self):
        if self._lines:
            return self._lines.pop(0)
        if self.block:
            await asyncio.Event().wait()     # 永远卡住，等着被取消
        return b""

    async def wait(self):
        self.returncode = self.code
        return self.code

    def kill(self):
        self.killed = True
        self.returncode = -9


def fake_spawn(monkeypatch, make):
    calls = []

    async def spawn(*cmd, env):
        calls.append(list(cmd))
        return make(list(cmd))

    monkeypatch.setattr(tr, "_spawn", spawn)
    return calls


async def test_run_collects_tail_and_code(monkeypatch):
    fake_spawn(monkeypatch, lambda cmd: FakeProc(["a", "b"], code=3))
    seen = []
    code, tail = await tr.run(["x"], on_line=seen.append)
    assert code == 3 and tail == ["a", "b"] and seen == ["a", "b"]


async def test_run_kills_child_on_cancel(monkeypatch):
    """/killall 取消 worker 时，子进程必须被杀掉，不能留着继续占 CPU。"""
    procs = []
    fake_spawn(monkeypatch, lambda cmd: procs.append(FakeProc(block=True)) or procs[-1])
    t = asyncio.create_task(tr.run(["whisper"]))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert procs[0].killed


async def test_run_heartbeat_touches_watchdog(monkeypatch):
    touched = []
    monkeypatch.setattr(tr.stallguard, "touch", lambda: touched.append(1))
    fake_spawn(monkeypatch, lambda cmd: FakeProc(block=True))
    t = asyncio.create_task(tr.run(["whisper"], heartbeat=0.01))
    await asyncio.sleep(0.05)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert touched, "子进程活着就要定期报进展，免得被看门狗判成卡死"


async def test_run_hard_timeout(monkeypatch):
    p = FakeProc(block=True)
    fake_spawn(monkeypatch, lambda cmd: p)
    with pytest.raises(tr.TranscribeError, match="超过"):
        await tr.run(["x"], timeout=0.05)
    assert p.killed


async def test_ytdlp_uses_proxy(monkeypatch, tmp_path):
    object.__setattr__(CFG, "ytdlp_proxy", "socks5://127.0.0.1:7050")
    base = tmp_path / "a1_tr"

    def make(cmd):
        Path(f"{base}.info.json").write_text(json.dumps({"title": "T", "duration": 60}))
        return FakeProc(["[youtube] ok"])

    calls = fake_spawn(monkeypatch, make)
    info, path = await tr.fetch_info(YT, base)
    assert info["title"] == "T" and path.name == "a1_tr.info.json"
    cmd = calls[0]
    assert cmd[cmd.index("--proxy") + 1] == "socks5://127.0.0.1:7050"
    assert cmd[-2:] == ["--", YT] and "--skip-download" in cmd


async def test_ytdlp_failure_explained(monkeypatch, tmp_path):
    fake_spawn(monkeypatch, lambda cmd: FakeProc(
        ["ERROR: [youtube] x: Sign in to confirm you're not a bot"], code=1))
    with pytest.raises(tr.TranscribeError, match="YTDLP_PROXY"):
        await tr.fetch_info(YT, tmp_path / "a1_tr")


async def test_fetch_subs_finds_file(monkeypatch, tmp_path):
    base = tmp_path / "a1_tr.subs"

    def make(cmd):
        assert "--write-auto-subs" in cmd and cmd[cmd.index("--sub-langs") + 1] == "fr-orig"
        Path(f"{base}.fr-orig.json3").write_text("{}")
        return FakeProc()

    fake_spawn(monkeypatch, make)
    f = await tr.fetch_subs(tmp_path / "x.info.json", "fr-orig", True, base)
    assert f.name == "a1_tr.subs.fr-orig.json3"


async def test_fetch_audio_progress(monkeypatch, tmp_path):
    base = tmp_path / "a1_tr.audio"

    def make(cmd):
        assert cmd[cmd.index("-f") + 1] == tr.AUDIO_FORMAT
        assert "--download-sections" not in cmd, "不靠 ffmpeg 截段（ffmpeg 不走 socks5）"
        Path(f"{base}.webm").write_bytes(b"x" * 10)
        return FakeProc(["[download] Destination: x", "P 50 100 NA", "P 100 NA 100"])

    fake_spawn(monkeypatch, make)
    prog = []
    f = await tr.fetch_audio(YT, base, lambda d, t: prog.append((d, t)))
    assert f.name == "a1_tr.audio.webm"
    assert prog == [(50, 100), (100, 100)]


async def test_run_whisper_adds_offset(monkeypatch, tmp_path):
    object.__setattr__(CFG, "whisper_model", "base")

    def make(cmd):
        assert cmd[cmd.index("--start") + 1] == "750.000"
        assert cmd[cmd.index("--end") + 1] == "1080.000"
        assert cmd[cmd.index("--model") + 1] == "base"
        return FakeProc(["D 330.0", 'S [0.0, 2.5, "Bonjour"]', "garbage",
                         'S [3.0, 4.0, "à tous"]'])

    fake_spawn(monkeypatch, make)
    seen = []
    cues = await tr.run_whisper(tmp_path / "a.webm", "fr", 750, 1080, seen.append)
    assert cues == seen == [(750.0, 752.5, "Bonjour"), (753.0, 754.0, "à tous")]
    srt = tr.to_srt(cues)
    assert srt.startswith("1\n00:12:30,000 --> 00:12:32,500\nBonjour"), "时间轴和原视频对得上"


async def test_run_whisper_failure_keeps_what_was_streamed(monkeypatch, tmp_path):
    fake_spawn(monkeypatch, lambda cmd: FakeProc(
        ['S [0, 1, "a"]', "E MemoryError: x"], code=1))
    seen = []
    with pytest.raises(tr.TranscribeError, match="MemoryError"):
        await tr.run_whisper(tmp_path / "a", "fr", 10, 20, seen.append)
    assert seen == [(10.0, 11.0, "a")], "出错前转出来的仍然交给了调用方，可以存断点"


def test_cleanup(tmp_path):
    for n in ("a7_tr.info.json", "a7_tr.audio.webm", "a7_tr.subs.fr.json3", "a70_tr.audio.webm"):
        (tmp_path / n).write_text("x")
    assert tr.cleanup(tmp_path / "a7_tr") == 3
    assert [p.name for p in tmp_path.iterdir()] == ["a70_tr.audio.webm"], "别的任务的不动"


def test_tmp_files_cleared_on_startup(tmp_path):
    import streamer
    object.__setattr__(CFG, "tmp_dir", tmp_path)
    (tmp_path / "a12_tr.audio.webm").write_text("x")
    (tmp_path / "someone_else.txt").write_text("x")
    assert streamer.clear_tmp_dir() == 1


# ================================================================ 队列流程

class FakeBot:
    def __init__(self):
        self.docs, self.copies, self.msgs = [], [], []

    async def send_document(self, chat, doc, caption=None, **kw):
        self.docs.append((chat, doc.filename, doc.data.decode(), caption))
        return SimpleNamespace(message_id=100 + len(self.docs))

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        self.copies.append((chat_id, from_chat_id, message_id))

    async def send_message(self, chat, text, **kw):
        self.msgs.append(text)
        return SimpleNamespace(message_id=1)

    async def delete_message(self, *a, **k):
        pass


@pytest.fixture
def runner(monkeypatch, tmp_path):
    object.__setattr__(CFG, "transcribe", True)
    object.__setattr__(CFG, "tmp_dir", tmp_path)
    object.__setattr__(CFG, "whisper_model", "base")
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda m: object())
    r = Runner.__new__(Runner)
    r.bot = FakeBot()
    r.fast, r.slow = asyncio.Queue(), asyncio.Queue()
    r._tasks, r._active, r._started = [], {}, 0
    r.said, r.db = [], {}

    async def update_task(tid, **kw):
        r.db.setdefault(tid, {}).update(kw)

    async def nop(*a, **k):
        return None

    async def say(job, text):
        r.said.append(text)

    async def relay(uid):
        return -100999

    monkeypatch.setattr(taskqueue.db, "update_task", update_task)
    monkeypatch.setattr(taskqueue.db, "bump_usage", nop)
    monkeypatch.setattr(taskqueue.acl, "relay_channel_for", relay)
    monkeypatch.setattr(r, "_say", say, raising=False)
    return r


def tr_job(mode="both", start=None, end=None):
    x = tr.TrRequest(YT, "fr", start, end).to_extra(mode)
    return Job(5, 42, YT, 9, 77, extra=x, lane="slow")


INFO = {"title": "Journal en français facile", "duration": 600, "extractor_key": "Youtube",
        "automatic_captions": {"fr-orig": [{"ext": "json3"}]}}


def fake_ytdlp(monkeypatch, info=INFO, with_subs=True):
    async def fetch_info(url, base):
        p = Path(f"{base}.info.json")
        p.write_text(json.dumps(info))
        return info, p

    async def fetch_subs(info_path, track, auto, base):
        f = Path(f"{base}.{track}.json3")
        f.write_text(json.dumps(JSON3))
        return f

    monkeypatch.setattr(tr, "fetch_info", fetch_info)
    monkeypatch.setattr(tr, "fetch_subs", fetch_subs)


async def test_step1_sends_platform_subs_then_queues_whisper(runner, monkeypatch, tmp_path):
    fake_ytdlp(monkeypatch)
    job = tr_job()
    await runner._run_tr(job, "slow")
    (chat, name, body, cap), = runner.bot.docs
    assert chat == -100999 and name == "Journal en français facile.youtube.srt"
    assert body.startswith("1\n00:00:01,000 --> 00:00:03,010\nbonjour à tous")
    assert "自动字幕" in cap and "fr-orig" in cap
    assert runner.bot.copies == [(9, -100999, 101)], "照常复制给本人"
    assert job.lane == "tr" and runner._trq().qsize() == 1
    assert job.extra["subs_done"] and job.extra["subs_found"]
    assert (job.extra["lo"], job.extra["hi"]) == (0, 600)
    assert json.loads(runner.db[5]["extra"])["subs_done"], "发过就落库，重启不重发"
    assert runner.db[5]["lane"] == "tr"
    assert "平台字幕已发出" in runner.said[-1]
    assert not list(tmp_path.iterdir()), "临时文件清干净"


async def test_step1_range_keeps_only_that_part(runner, monkeypatch):
    fake_ytdlp(monkeypatch)
    job = tr_job(start=4, end=8)
    await runner._run_tr(job, "slow")
    (_, name, body, cap), = runner.bot.docs
    assert name == "Journal en français facile.0-04_0-08.youtube.srt"
    assert "bonjour" not in body and "on commence" in body
    assert "0:04–0:08" in cap


async def test_step1_no_subs_goes_straight_to_whisper(runner, monkeypatch):
    fake_ytdlp(monkeypatch, info={**INFO, "automatic_captions": {"en-orig": [], "fr": []}})
    job = tr_job()
    await runner._run_tr(job, "slow")
    assert not runner.bot.docs and job.lane == "tr"
    assert "没有可用的 fr 平台字幕" in runner.said[-1]


async def test_subs_only_mode(runner, monkeypatch):
    fake_ytdlp(monkeypatch)
    job = tr_job("subs")
    await runner._run_tr(job, "slow")
    assert len(runner.bot.docs) == 1 and runner._trq().empty()
    assert runner.db[5]["state"] == "done"

    fake_ytdlp(monkeypatch, info={**INFO, "automatic_captions": {}})
    job = tr_job("subs")
    with pytest.raises(tr.TranscribeError, match="/setting"):
        await runner._run_tr(job, "slow")


async def test_whisper_only_mode_skips_platform(runner, monkeypatch):
    fake_ytdlp(monkeypatch)
    job = tr_job("whisper")
    await runner._run_tr(job, "slow")
    assert not runner.bot.docs and job.lane == "tr"


async def test_restart_does_not_resend_platform_subs(runner, monkeypatch):
    fake_ytdlp(monkeypatch)
    job = tr_job()
    job.extra["subs_done"] = True
    await runner._run_tr(job, "slow")
    assert not runner.bot.docs and job.lane == "tr"


async def test_step1_rejects_long_video(runner, monkeypatch):
    fake_ytdlp(monkeypatch, info={**INFO, "duration": 3 * 3600})
    with pytest.raises(tr.TranscribeError, match="超过上限"):
        await runner._run_tr(tr_job(), "slow")
    assert not runner.bot.docs


async def test_step1_not_installed(runner):
    object.__setattr__(CFG, "transcribe", False)
    with pytest.raises(tr.TranscribeError, match="init.sh"):
        await runner._run_tr(tr_job(), "slow")


async def test_step2_whisper(runner, monkeypatch, tmp_path):
    job = tr_job(start=750, end=1080)
    job.extra.update(title="Cours", site="youtube", duration=3600, lo=750, hi=1080,
                     subs_done=True)
    job.lane = "tr"

    async def fetch_audio(url, base, on_progress):
        on_progress(5, 10)
        f = Path(f"{base}.webm")
        f.write_bytes(b"x")
        return f

    async def run_whisper(audio, lang, lo, hi, on_cue, **kw):
        assert (lang, lo, hi) == ("fr", 750, 1080)
        assert audio.is_file()
        on_cue((750.0, 752.0, "Bonjour"))
        return [(750.0, 752.0, "Bonjour")]

    monkeypatch.setattr(tr, "fetch_audio", fetch_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    await runner._run_tr(job, "tr")
    (_, name, body, cap), = runner.bot.docs
    assert name == "Cours.12-30_18-00.whisper-base.srt"
    assert body == "1\n00:12:30,000 --> 00:12:32,000\nBonjour\n"
    assert "Whisper base" in cap and "音频 5:30" in cap
    assert runner.db[5]["state"] == "done" and runner.db[5]["tmp_path"] is None
    assert "cues" not in json.loads(runner.db[5]["extra"]), "发完就清掉断点"
    assert not list(tmp_path.iterdir()), "音频转完即删"


def _resumable_job():
    job = tr_job()
    job.extra.update(title="T", site="youtube", duration=600, lo=0, hi=600, subs_done=True)
    job.lane = "tr"
    return job


async def _fake_audio(url, base, on_progress):
    f = Path(f"{base}.webm")
    f.write_bytes(b"x")
    return f


async def test_step2_checkpoint_saved_when_interrupted(runner, monkeypatch, tmp_path):
    """重启服务（取消）时，已经转出来的句子要存进库里。"""
    job = _resumable_job()

    async def run_whisper(audio, lang, lo, hi, on_cue, **kw):
        on_cue((0.0, 2.0, "un"))
        on_cue((2.0, 4.0, "deux"))
        await asyncio.Event().wait()

    monkeypatch.setattr(tr, "fetch_audio", _fake_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    t = asyncio.create_task(runner._run_tr(job, "tr"))
    await asyncio.sleep(0.02)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    saved = json.loads(runner.db[5]["extra"])
    assert saved["cues"] == [[0.0, 2.0, "un"], [2.0, 4.0, "deux"]]
    assert not list(tmp_path.iterdir())


async def test_step2_checkpoint_saved_periodically(runner, monkeypatch):
    """进程被直接杀掉（来不及收尾）时，靠定期存的断点。"""
    job = _resumable_job()
    monkeypatch.setattr(Runner, "TR_CHECKPOINT", 0)
    seen_mid = []

    async def run_whisper(audio, lang, lo, hi, on_cue, **kw):
        on_cue((0.0, 2.0, "un"))
        await asyncio.sleep(0.01)
        seen_mid.append(json.loads(runner.db[5]["extra"])["cues"])
        return []

    monkeypatch.setattr(tr, "fetch_audio", _fake_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    await runner._run_tr(job, "tr")
    assert seen_mid == [[[0.0, 2.0, "un"]]]


async def test_step2_resumes_from_checkpoint(runner, monkeypatch):
    """重启后从最后一句的开头接着转，前面的不重转；进度条也从断点开始。"""
    job = _resumable_job()
    job.extra.update(cues=[[0.0, 2.0, "un"], [2.0, 4.0, "deux"], [4.0, 5.0, "tr"]], secs=30)
    calls = []

    async def run_whisper(audio, lang, lo, hi, on_cue, **kw):
        calls.append((lo, hi))
        for c in [(4.0, 6.0, "trois"), (6.0, 600.0, "fin")]:
            on_cue(c)
        return []

    monkeypatch.setattr(tr, "fetch_audio", _fake_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    await runner._run_tr(job, "tr")
    assert calls == [(4.0, 600)], "从被打断的那一句（4.0）开始，不是从 0"
    await asyncio.sleep(0)
    assert any("从 0:04 接着转" in t and " 1%" in t for t in runner.said), "进度从断点算起"
    (_, _, body, cap), = runner.bot.docs
    assert [l for l in body.splitlines() if l and not l[0].isdigit()] == \
        ["un", "deux", "trois", "fin"], "半截的那句被重转的替换掉，不重复"
    assert "用时 0:30" in cap, "用时累计上次的"


async def test_step2_disk_check(runner, monkeypatch):
    job = tr_job()
    job.extra.update(title="T", site="youtube", duration=3600, lo=0, hi=600)
    monkeypatch.setattr(taskqueue.shutil, "disk_usage",
                        lambda p: SimpleNamespace(free=1000))
    with pytest.raises(tr.TranscribeError, match="磁盘空间不足"):
        await runner._run_tr(job, "tr")


async def test_step2_cleans_up_when_killed(runner, monkeypatch, tmp_path):
    """/killall 取消时，已下载的音频也要删掉。"""
    job = tr_job()
    job.extra.update(title="T", site="youtube", duration=60, lo=0, hi=60)

    async def fetch_audio(url, base, on_progress):
        f = Path(f"{base}.webm")
        f.write_bytes(b"x")
        return f

    async def run_whisper(*a, **kw):
        await asyncio.Event().wait()

    monkeypatch.setattr(tr, "fetch_audio", fetch_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    t = asyncio.create_task(runner._run_tr(job, "tr"))
    await asyncio.sleep(0.02)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert not list(tmp_path.iterdir())


async def test_send_with_fw(runner, monkeypatch):
    sent = []

    async def fsend(client, target, from_peer, ids):
        sent.append((target, from_peer, ids))

    class Pool:
        async def acquire(self, uid):
            return object()

        def using(self, uid):
            class C:
                async def __aenter__(s):
                    return None

                async def __aexit__(s, *a):
                    return False
            return C()

    monkeypatch.setattr(taskqueue, "POOL", Pool())
    monkeypatch.setattr(taskqueue.forward, "send", fsend)
    job = tr_job()
    job.forward_to = "@mychan"
    await runner._tr_send(job, "a.srt", "1\n", "cap")
    assert runner.bot.copies == [(9, -100999, 101)], "本人那份不能少"
    assert sent == [("@mychan", -100999, [101])]


async def test_submit_goes_to_slow_lane(runner, monkeypatch):
    async def add_task(*a, **k):
        return 5
    monkeypatch.setattr(taskqueue.db, "add_task", add_task)
    x = tr.TrRequest(YT).to_extra("both")
    await runner.submit(42, YT, 9, 77, extra=x)
    job = runner.slow.get_nowait()
    assert job.extra == x and job.lane == "slow"
    assert runner.db[5]["lane"] == "slow" and json.loads(runner.db[5]["extra"]) == x


async def test_restore_puts_tr_jobs_back_in_tr_queue(runner, monkeypatch):
    x = {**tr.TrRequest(YT).to_extra("both"), "lo": 0, "hi": 60}
    row = dict(id=5, owner_id=42, link=YT, request_chat_id=9, request_msg_id=77,
               status_msg_id=None, attempts=0, relay_chat_id=None, relay_ids=None,
               relay_is_album=0, extra=json.dumps(x), forward_to=None, lane="tr",
               state="pending")

    async def pending():
        return [row]
    monkeypatch.setattr(taskqueue.db, "pending_tasks", pending)
    await runner._restore()
    assert runner._trq().qsize() == 1 and runner.fast.empty() and runner.slow.empty()
    assert runner.stats()["tr"] == 1


async def test_killall_drains_tr_queue(runner, monkeypatch):
    async def cancel_all(owner):
        return 1, []
    monkeypatch.setattr(taskqueue.db, "cancel_all", cancel_all)
    monkeypatch.setattr(runner, "_spawn", lambda: None, raising=False)
    await runner._trq().put(tr_job())
    res = await runner.killall(None)
    assert res["queued"] == 1 and runner._trq().empty()


async def test_dispatch_routes_tr(runner, monkeypatch):
    seen = []

    async def run_tr(job, lane):
        seen.append(lane)
    monkeypatch.setattr(runner, "_run_tr", run_tr, raising=False)
    await runner._dispatch(tr_job(), "slow")
    assert seen == ["slow"]


# ================================================================ bot 入口

class Msg:
    def __init__(self, uid, text=""):
        self.from_user = SimpleNamespace(id=uid)
        self.chat = SimpleNamespace(id=uid)
        self.message_id = 77
        self.text = text
        self.replies = []

    async def reply(self, text, **kw):
        self.replies.append(text)


@pytest.fixture
def botmod(monkeypatch):
    import bot as botmod
    submitted = []

    class R:
        async def submit(self, *a, **k):
            submitted.append((a, k))
    monkeypatch.setattr(botmod, "RUNNER", R())

    async def get(uid):
        return prefs.Prefs()
    monkeypatch.setattr(botmod.prefs, "get", get)
    botmod.submitted = submitted
    return botmod


async def test_bot_owner_only(botmod):
    m = Msg(7)
    await botmod.do_transcribe(m, tr.TrRequest(YT), None, None)
    assert m.replies == [tr.OWNER_ONLY] and not botmod.submitted


async def test_bot_not_installed(botmod):
    object.__setattr__(CFG, "transcribe", False)
    m = Msg(42)
    await botmod.do_transcribe(m, tr.TrRequest(YT), None, None)
    assert m.replies == [tr.NOT_INSTALLED] and not botmod.submitted


async def test_bot_submits(botmod, monkeypatch):
    object.__setattr__(CFG, "transcribe", True)
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda m: object())
    m = Msg(42)
    await botmod.do_transcribe(m, tr.TrRequest(YT, "en", 1, 2), "@c", None)
    (a, k), = botmod.submitted
    assert a[:2] == (42, YT) and k["forward_to"] == "@c"
    assert k["extra"]["lang"] == "en" and k["extra"]["mode"] == "both"


async def test_bot_on_text_routes_tr_errors(botmod, monkeypatch):
    async def allowed(m):
        return True
    monkeypatch.setattr(botmod, "_allowed", allowed)
    m = Msg(42, f"{YT} tr blah")
    await botmod.on_text(m)
    assert "blah" in m.replies[0] and not botmod.submitted


def test_help_shows_tr_only_to_owner_when_installed():
    import bot as botmod
    object.__setattr__(CFG, "transcribe", True)
    assert "tr（机主）" in botmod.help_text(42)
    assert "tr（机主）" not in botmod.help_text(7)
    object.__setattr__(CFG, "transcribe", False)
    assert "tr（机主）" not in botmod.help_text(42)


# ================================================================ /setting

def test_tr_mode_setting():
    p = prefs.Prefs()
    assert p.tr_mode == "both"
    assert prefs.toggle(p, "tr_mode") == {"tr_mode": "subs"}
    assert prefs.toggle(prefs.Prefs(tr_mode="whisper"), "tr_mode") == {"tr_mode": "both"}
    assert prefs._decode('{"tr_mode": "nope"}').tr_mode == "both"
    assert prefs._decode('{"tr_mode": "whisper"}').tr_mode == "whisper"
    assert prefs.TR_MODES == tr.MODES


def test_tr_button_only_when_shown():
    texts = lambda kb: [b.text for row in kb.inline_keyboard for b in row]  # noqa: E731
    assert not any("转写" in t for t in texts(prefs.keyboard(prefs.Prefs(), None)))
    assert "转写方式：两者" in texts(prefs.keyboard(prefs.Prefs(), None, tr=True))


def test_show_tr():
    object.__setattr__(CFG, "transcribe", True)
    assert prefs.show_tr(42) and not prefs.show_tr(7)
    object.__setattr__(CFG, "transcribe", False)
    assert not prefs.show_tr(42)


# ================================================================ 部署

ROOT = Path(__file__).resolve().parent.parent


def test_optional_deps_kept_separate():
    core = (ROOT / "requirements.txt").read_text()
    extra = (ROOT / "requirements-transcribe.txt").read_text()
    assert "yt-dlp" not in core and "whisper" not in core
    assert "yt-dlp[default]" in extra and "deno" in extra and "faster-whisper" in extra


def test_gitignore_covers_models_and_caches():
    lines = (ROOT / ".gitignore").read_text().splitlines()
    assert "models/" in lines and ".cache/" in lines


def test_scripts_wire_transcribe():
    init = (ROOT / "init.sh").read_text()
    assert "requirements-transcribe.txt" in init and "TRANSCRIBE" in init
    assert "whisper_job.py --download" in init
    assert "ffmpeg" not in init.replace("不需要 ffmpeg", "")
    upd = (ROOT / "update.sh").read_text()
    assert 'pip install -q -U "yt-dlp[default]"' in upd
    assert upd.index("tr_setup\n\nstep \"部署") > 0, "升级 yt-dlp 在调 init.sh 之前"
    assert "models" in (ROOT / "uninstall.sh").read_text()


def test_env_example_has_transcribe_keys():
    text = (ROOT / ".env.example").read_text()
    for k in ("TRANSCRIBE=", "WHISPER_MODEL", "WHISPER_THREADS", "WHISPER_DIR",
              "TRANSCRIBE_MAX_MINUTES=30", "YTDLP_PROXY="):
        assert k in text
    assert "\nTRANSCRIBE=\n" in text, "模板里留空，init.sh 才会问"


# ================================================================ whisper_job：分段解码（要 PyAV）

def _tone_file(path, seconds=40):
    """每秒音高不同（第 k 秒 200+10k Hz），用来核对切点。"""
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    out = av.open(str(path), "w", format="webm")
    s = out.add_stream("libopus", rate=48000)
    s.layout = "mono"
    sr = 48000
    t = np.arange(sr * seconds) / sr
    f = 200 + 10 * np.floor(t)
    x = (0.3 * np.sin(2 * np.pi * np.cumsum(f) / sr) * 32767).astype(np.int16)
    for i in range(0, len(x), 960):
        fr = av.AudioFrame.from_ndarray(x[i:i + 960].reshape(1, -1), format="s16", layout="mono")
        fr.sample_rate = sr
        for p in s.encode(fr):
            out.mux(p)
    for p in s.encode(None):
        out.mux(p)
    out.close()


def _freq(seg):
    import numpy as np
    sp = np.abs(np.fft.rfft(seg))
    return np.argmax(sp) * 16000 / len(seg)


def test_decode_section_is_sample_accurate(tmp_path):
    f = tmp_path / "a.webm"
    _tone_file(f)
    import whisper_job
    a = whisper_job.decode_section(str(f), 20, 30)
    assert a.size == 10 * 16000
    assert abs(_freq(a[:8000]) - 400) < 5, "从第 20 秒开始，不早不晚"
    assert abs(_freq(a[-8000:]) - 490) < 5
    assert whisper_job.decode_section(str(f)).size == 40 * 16000
    assert whisper_job.decode_section(str(f), 35, 80).size == pytest.approx(5 * 16000, abs=200)


# ================================================================ 交接后的登记（/killall 看得到）

async def test_handoff_keeps_job_active(monkeypatch):
    """慢通道把任务交给转写队列后，转写 worker 的登记不能被慢通道的收尾撤掉。

    线上：转写中发 /killall 回「当前没有进行中或排队中的任务」。接手的 worker
    在交出方收尾之前就开跑了，交出方 finally 里一律撤登记，把它撤没了。
    """
    r = Runner.__new__(Runner)
    r.fast, r.slow = asyncio.Queue(), asyncio.Queue()
    r._tasks, r._active, r._started = [], {}, 0
    gate = asyncio.Event()

    async def run(job, lane):
        if lane == "slow":
            job.lane = "tr"
            await r._trq().put(job)
            # 和真实路径一样：交出去之后，交出方还要经过几次调度才收尾
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return
        await gate.wait()

    monkeypatch.setattr(r, "_run", run, raising=False)
    r._spawn()
    try:
        await r.slow.put(tr_job())
        for _ in range(20):
            await asyncio.sleep(0)
        assert r.stats()["active"] == 1, "转写进行中，/killall 必须看得到它"
        gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        assert r.stats()["active"] == 0, "跑完了才撤登记"
    finally:
        await r.stop()


async def test_guard_waits_for_inner_cleanup():
    """被取消时等里面收尾：/killall 回复时子进程已经停了，停服务时断点赶在关库之前存好。"""
    import stallguard
    cleaned = []

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.02)       # 收尾要花点时间（杀进程、存库）
            cleaned.append(1)

    t = asyncio.create_task(stallguard.guard(work(), 300))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert cleaned == [1]
