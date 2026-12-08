"""转写发来的音视频文件（mp3、语音、视频……）：识别、解析、bot 入口、队列流程。

队列部分复用 test_transcribe 的 runner 夹具和假 bot；Whisper、下载都用替身。
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_transcribe import Msg, botmod, runner, _restore_cfg  # noqa: F401
import taskqueue
import transcribe as tr
from config import CFG
from taskqueue import Job


def audio_msg(kind="audio", caption=None, **obj):
    base = {"file_name": "Leçon 3.mp3", "file_size": 3_000_000, "duration": 300, "file_id": "F",
            "mime_type": "audio/mpeg"}
    base.update(obj)
    m = SimpleNamespace(audio=None, voice=None, video=None, video_note=None, document=None,
                        caption=caption, message_id=55, chat=SimpleNamespace(id=9))
    setattr(m, kind, SimpleNamespace(**base))
    return m


# ================================================================ 识别与解析

def test_media_info_kinds():
    assert tr.media_info(audio_msg()) == {"name": "Leçon 3.mp3", "size": 3_000_000,
                                          "duration": 300}
    v = tr.media_info(audio_msg("voice", file_name=None))
    assert v["name"] == "voice" and v["duration"] == 300
    assert tr.media_info(audio_msg("document", mime_type="application/octet-stream",
                                   file_name="x.m4a"))["name"] == "x.m4a"
    assert tr.media_info(audio_msg("document", mime_type="video/mp4", file_name="v"))
    assert tr.media_info(audio_msg("document", mime_type="application/pdf",
                                   file_name="cours.pdf")) is None
    assert tr.media_info(SimpleNamespace(photo=[1])) is None


@pytest.mark.parametrize("text, want", [
    ("tr", ("fr", None, None)),
    ("TR en", ("en", None, None)),
    ("tr 2:00-5:00 de", ("de", 120, 300)),
])
def test_parse_file_request(text, want):
    r = tr.parse_file_request(text)
    assert (r.lang, r.start, r.end) == want


@pytest.mark.parametrize("text", ["", "ma leçon", "le tr de ce matin", f"tr {'youtu.be/abcdefgh'}"])
def test_parse_file_request_not_a_command(text):
    assert tr.parse_file_request(text) is None


def test_parse_file_request_error():
    with pytest.raises(tr.TrParseError, match="blah"):
        tr.parse_file_request("tr blah")


def test_file_extra():
    x = tr.file_extra(tr.TrRequest("", "en", 1, 2), 9, 55,
                      {"name": "Leçon 3.mp3", "size": 10, "duration": None})
    assert x["kind"] == "tr" and x["mode"] == "whisper" and x["title"] == "Leçon 3"
    assert x["file"] == {"chat": 9, "msg": 55, "size": 10, "duration": None}
    assert (x["lang"], x["start"], x["end"]) == ("en", 1, 2)


async def test_probe_duration(monkeypatch):
    async def run(cmd, **kw):
        assert "--probe" in cmd
        return 0, ["D 123.4"]
    monkeypatch.setattr(tr, "run", run)
    assert await tr.probe_duration(Path("a")) == 123.4

    async def bad(cmd, **kw):
        return 1, ["E IndexError: list index out of range"]
    monkeypatch.setattr(tr, "run", bad)
    with pytest.raises(tr.TranscribeError, match="读不出"):
        await tr.probe_duration(Path("a"))


def test_whisper_job_probe(tmp_path):
    from test_transcribe import _tone_file
    f = tmp_path / "a.webm"
    _tone_file(f, seconds=12)
    import whisper_job
    assert whisper_job.probe(str(f)) == pytest.approx(12, abs=0.2)


# ================================================================ bot 入口

def _installed(monkeypatch):
    object.__setattr__(CFG, "transcribe", True)
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda m: object())


class MediaMsg(Msg):
    def __init__(self, uid, caption=None, reply_to=None, text=""):
        super().__init__(uid, text)
        src = audio_msg(caption=caption)
        self.audio, self.voice, self.video = src.audio, None, None
        self.video_note = self.document = None
        self.caption = caption
        self.reply_to_message = reply_to


async def _allow(botmod, monkeypatch):
    async def allowed(m):
        return True
    monkeypatch.setattr(botmod, "_allowed", allowed)


async def test_caption_tr_submits(botmod, monkeypatch):
    _installed(monkeypatch)
    await _allow(botmod, monkeypatch)
    m = MediaMsg(42, caption="tr en")
    await botmod.on_media(m)
    (a, k), = botmod.submitted
    assert a[:2] == (42, "file:Leçon 3.mp3")
    assert k["extra"]["file"]["msg"] == 77 and k["extra"]["lang"] == "en"
    assert not botmod.pack.take(42), "不进收集箱"


async def test_caption_without_tr_goes_to_pack(botmod, monkeypatch):
    _installed(monkeypatch)
    await _allow(botmod, monkeypatch)
    m = MediaMsg(42, caption="ma leçon")
    m.media_group_id, m.has_media_spoiler, m.caption_entities = None, False, []
    m.forward_origin = m.photo = m.animation = m.sticker = None
    await botmod.on_media(m)
    assert not botmod.submitted and len(botmod.pack.take(42)) == 1


async def test_reply_tr_submits_the_replied_file(botmod, monkeypatch):
    _installed(monkeypatch)
    await _allow(botmod, monkeypatch)
    src = audio_msg("voice", file_name=None)
    m = Msg(42, "tr")
    m.reply_to_message = src
    await botmod.on_text(m)
    (a, k), = botmod.submitted
    assert k["extra"]["file"] == {"chat": 9, "msg": 55, "size": 3_000_000, "duration": 300}


async def test_file_owner_only_and_too_long(botmod, monkeypatch):
    _installed(monkeypatch)
    m = MediaMsg(7, caption="tr")
    await botmod.do_transcribe_file(m, m, tr.TrRequest(""), None, None)
    assert m.replies == [tr.OWNER_ONLY]
    object.__setattr__(CFG, "transcribe_max_minutes", 2)
    m = MediaMsg(42, caption="tr")
    await botmod.do_transcribe_file(m, m, tr.TrRequest(""), None, None)
    assert "音频有 5:00" in m.replies[0] and not botmod.submitted


async def test_file_needs_no_ytdlp(botmod, monkeypatch):
    object.__setattr__(CFG, "transcribe", True)
    monkeypatch.setattr(tr.importlib.util, "find_spec",
                        lambda m: None if m == "yt_dlp" else object())
    m = MediaMsg(42, caption="tr")
    await botmod.do_transcribe_file(m, m, tr.TrRequest(""), None, None)
    assert botmod.submitted


# ================================================================ 队列流程

def file_job(**kw):
    x = tr.file_extra(tr.TrRequest("", "fr", *kw.pop("rng", (None, None))), 9, 55,
                      {"name": "Leçon 3.mp3", "size": 1000, "duration": 300})
    x["file"].update(kw)
    return Job(5, 42, "file:Leçon 3.mp3", 9, 77, extra=x, lane="slow")


async def test_step1_copies_to_relay_and_queues(runner):
    copies = []

    async def copy_message(chat_id, from_chat_id, message_id, **kw):
        copies.append((chat_id, from_chat_id, message_id))
        return SimpleNamespace(message_id=321)
    runner.bot.copy_message = copy_message
    job = file_job()
    await runner._run_tr(job, "slow")
    assert copies == [(-100999, 9, 55)]
    assert job.lane == "tr" and runner._trq().qsize() == 1
    saved = json.loads(runner.db[5]["extra"])["file"]
    assert saved["relay"] == -100999 and saved["relay_msg"] == 321
    assert any("Whisper 转写排队中" in t for t in runner.said)


async def test_step1_after_restart_does_not_copy_again(runner):
    async def copy_message(*a, **k):
        raise AssertionError("不该再复制")
    runner.bot.copy_message = copy_message
    await runner._run_tr(file_job(relay=-100999, relay_msg=321), "slow")
    assert runner._trq().qsize() == 1


async def test_step2_file(runner, monkeypatch, tmp_path):
    job = file_job(relay=-100999, relay_msg=321, rng=(60, 120))
    job.lane = "tr"
    deleted = []

    async def fetch(j, path, on_progress):
        on_progress(5, 10)
        path.write_bytes(b"x")
        return path

    async def probe(audio):
        assert audio.is_file()
        return 300.0

    async def run_whisper(audio, lang, lo, hi, on_cue, **kw):
        assert (lang, lo, hi) == ("fr", 60, 120)
        on_cue((60.0, 62.0, "Bonjour"))
        return []

    async def delete_message(chat, mid):
        deleted.append((chat, mid))

    monkeypatch.setattr(runner, "_tr_fetch_file", fetch, raising=False)
    monkeypatch.setattr(tr, "probe_duration", probe)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    runner.bot.delete_message = delete_message
    await runner._run_tr(job, "tr")
    (_, name, body, cap), = runner.bot.docs
    assert name == "Leçon 3.1-00_2-00.whisper-base.srt"
    assert body == "1\n00:01:00,000 --> 00:01:02,000\nBonjour\n"
    assert "音频 1:00" in cap and "Leçon 3" in cap
    assert runner.db[5]["state"] == "done"
    assert deleted == [(-100999, 321)], "中转频道里的音频转完就删"
    assert not list(tmp_path.iterdir())


async def test_step2_file_too_long_after_probe(runner, monkeypatch, tmp_path):
    job = file_job(relay=-100999, relay_msg=321)
    job.lane = "tr"
    object.__setattr__(CFG, "transcribe_max_minutes", 1)

    async def fetch(j, path, on_progress):
        path.write_bytes(b"x")
        return path

    async def probe(audio):
        return 300.0
    monkeypatch.setattr(runner, "_tr_fetch_file", fetch, raising=False)
    monkeypatch.setattr(tr, "probe_duration", probe)
    with pytest.raises(tr.TranscribeError, match="音频有 5:00"):
        await runner._run_tr(job, "tr")
    assert not list(tmp_path.iterdir())


async def test_step2_file_disk_check_uses_file_size(runner, monkeypatch):
    job = file_job(relay=-100999, relay_msg=321)
    job.extra["file"]["size"] = 10**9
    job.lane = "tr"
    monkeypatch.setattr(taskqueue.shutil, "disk_usage", lambda p: SimpleNamespace(free=1000))
    with pytest.raises(tr.TranscribeError, match="磁盘空间不足"):
        await runner._run_tr(job, "tr")


async def test_fetch_file_uses_user_account(runner, monkeypatch, tmp_path):
    calls = []

    class Client:
        async def get_messages(self, peer, ids):
            calls.append(("get", peer, ids))
            return SimpleNamespace(media=object())

        async def download_media(self, msg, file, progress_callback):
            progress_callback(1, 1)
            Path(file).write_bytes(b"x")
            calls.append(("dl", file))

    class Pool:
        async def acquire(self, uid):
            return Client()

        def using(self, uid):
            class Ctx:
                async def __aenter__(self):
                    return None

                async def __aexit__(self, *a):
                    return False
            return Ctx()

    monkeypatch.setattr(taskqueue, "POOL", Pool())
    job = file_job(relay=-100999, relay_msg=321)
    p = tmp_path / "a5_tr.audio.part"
    got = await runner._tr_fetch_file(job, p, lambda d, t: None)
    assert got == p and p.is_file()
    assert calls[0] == ("get", -100999, 321)
