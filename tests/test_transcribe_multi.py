"""多语字幕（tr multi）：解析、srt 输出、子进程协议、逐句语言识别、队列。"""
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from test_transcribe import (YT, FakeProc, Msg, botmod, fake_spawn, runner,  # noqa: F401
                             _restore_cfg, _fake_audio, tr_job)
import transcribe as tr
from config import CFG


# ================================================================ 解析

@pytest.mark.parametrize("text, want", [
    (f"{YT} tr multi", ("fr", None, None, True)),
    (f"{YT} tr en MULTI 1:00-2:00", ("en", 60, 120, True)),
    (f"{YT} tr", ("fr", None, None, False)),
])
def test_parse_multi(text, want):
    r = tr.parse_request(text)
    assert (r.lang, r.start, r.end, r.multi) == want


def test_parse_file_multi():
    r = tr.parse_file_request("tr multi es")
    assert r.multi and r.lang == "es"
    x = tr.file_extra(r, 9, 55, {"name": "a.mp3", "size": 1, "duration": 9})
    assert x["multi"] is True and x["mode"] == "whisper"


def test_extra_multi_upgrades_subs_mode():
    assert tr.TrRequest(YT, multi=True).to_extra("subs")["mode"] == "both"
    assert tr.TrRequest(YT, multi=True).to_extra("whisper")["mode"] == "whisper"
    x = tr.TrRequest(YT).to_extra("subs")
    assert x["mode"] == "subs" and x["multi"] is False


# ================================================================ srt

def test_srt_multi():
    cues = [(0.0, 2.0, "Bonjour"),
            (2.0, 4.0, "", "en", "Hello there"),
            (4.0, 6.0, "Hola amigos", "es", "Hola amigos")]
    out = tr.to_srt(cues)
    assert out == (
        "1\n00:00:00,000 --> 00:00:02,000\nBonjour\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\n{\\an8}[EN] Hello there\n\n"
        "3\n00:00:04,000 --> 00:00:06,000\n{\\an8}[ES] Hola amigos\n\n"
        "4\n00:00:04,000 --> 00:00:06,000\nHola amigos\n")


def test_foreign_summary_and_shift():
    cues = [(0, 1, "a"), (1, 2, "", "en", "x"), (2, 3, "", "en", "y"), (3, 4, "", "es", "z")]
    assert tr.foreign_summary(cues) == "外语 3 句（en×2, es×1）"
    assert tr.foreign_summary(cues[:1]) == "外语 0 句"
    assert tr.shift([(1, 2, "t", "en", "o")], 10) == [(11, 12, "t", "en", "o")]


# ================================================================ 子进程协议

async def test_run_whisper_multi(monkeypatch, tmp_path):
    seen = []

    def make(cmd):
        seen.append(cmd)
        return FakeProc(['S [0.0, 1.0, "Salut"]',
                         'S [1.0, 2.5, "", "en", "Hi"]',
                         'S [1, 2, "bad", "en"]'])   # 4 个元素：当普通句
    fake_spawn(monkeypatch, make)
    got = []
    cues = await tr.run_whisper(tmp_path / "a", "fr", 100, 200, got.append, multi=True)
    assert "--multi" in seen[0]
    assert cues == got == [(100.0, 101.0, "Salut"), (101.0, 102.5, "", "en", "Hi"),
                           (101.0, 102.0, "bad")]


async def test_run_whisper_single_has_no_flag(monkeypatch, tmp_path):
    seen = []
    fake_spawn(monkeypatch, lambda cmd: seen.append(cmd) or FakeProc([]))
    await tr.run_whisper(tmp_path / "a", "fr", 0, 10, lambda c: None)
    assert "--multi" not in seen[0]


# ================================================================ 逐句语言识别

class FakeModel:
    """detect_language 按片段长度查表；transcribe 回 '<语言或translate>:<秒数>'。"""

    def __init__(self, langs):
        self.langs, self.calls = langs, []

    def detect_language(self, audio):
        lid, p = self.langs[round(len(audio) / 16000, 1)]
        self.calls.append(("lid", lid))
        return lid, p, []

    def transcribe(self, clip, condition_on_previous_text=True, language=None, task="transcribe"):
        tag = "translate" if task == "translate" else language
        self.calls.append(("tr", tag))
        n = round(len(clip) / 16000, 1)
        return iter([SimpleNamespace(text=f" {tag}:{n} ")]), None


def seg(s, e, text):
    return SimpleNamespace(start=s, end=e, text=f" {text} ")


def _label(model, lang, segs):
    import whisper_job
    rows = []
    whisper_job.label_segments(model, np.zeros(16000 * 20, np.float32), segs, lang, rows.append)
    return rows


def test_label_segments_fr_target():
    m = FakeModel({2.0: ("fr", 0.99), 3.0: ("en", 0.95), 4.0: ("en", 0.5)})
    rows = _label(m, "fr", [seg(0, 1, "court"), seg(1, 3, "fr ok"),
                            seg(3, 6, "anglais forcé"), seg(6, 10, "incertain")])
    assert rows == [[0, 1, "court"], [1, 3, "fr ok"],
                    [3, 6, "", "en", "en:3.0"],        # 译文为空：Whisper 只能翻成英语
                    [6, 10, "incertain"]]              # 概率不够，当目标语言
    assert ("lid", "fr") in m.calls and m.calls.count(("tr", "translate")) == 0
    assert sum(1 for c in m.calls if c[0] == "lid") == 3, "短于 1.5s 的不做识别"


def test_label_segments_en_target_translates():
    m = FakeModel({2.0: ("es", 0.9)})
    rows = _label(m, "en", [seg(0, 2, "forced")])
    assert rows == [[0, 2, "translate:2.0", "es", "es:2.0"]]


def test_label_segments_empty_original_kept_as_target():
    class Silent(FakeModel):
        def transcribe(self, clip, **kw):
            return iter([]), None
    rows = _label(Silent({2.0: ("de", 0.9)}), "fr", [seg(0, 2, "texte")])
    assert rows == [[0, 2, "texte"]]


# ================================================================ 队列

async def test_step2_multi(runner, monkeypatch):
    job = tr_job()
    job.extra.update(title="T", site="youtube", duration=600, lo=0, hi=600,
                     subs_done=True, multi=True)
    job.lane = "tr"
    flags = []

    async def run_whisper(audio, lang, lo, hi, on_cue, multi=False):
        flags.append(multi)
        on_cue((0.0, 2.0, "Bonjour"))
        on_cue((2.0, 4.0, "", "en", "Hello"))
        return []

    monkeypatch.setattr(tr, "fetch_audio", _fake_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    await runner._run_tr(job, "tr")
    assert flags == [True]
    (_, name, body, cap), = runner.bot.docs
    assert name == "T.whisper-base.multi.srt"
    assert "{\\an8}[EN] Hello" in body and "多语：外语 1 句（en×1）" in cap


async def test_step2_resume_with_foreign_checkpoint(runner, monkeypatch):
    """断点里有 5 元组（存成 list）也能续转、能输出。"""
    job = tr_job()
    job.extra.update(title="T", site="youtube", duration=600, lo=0, hi=600, subs_done=True,
                     multi=True, cues=[[0.0, 2.0, "", "en", "Hi"], [2.0, 3.0, "x"]])
    job.lane = "tr"

    async def run_whisper(audio, lang, lo, hi, on_cue, multi=False):
        assert lo == 2.0
        on_cue((2.0, 600.0, "fin"))
        return []

    monkeypatch.setattr(tr, "fetch_audio", _fake_audio)
    monkeypatch.setattr(tr, "run_whisper", run_whisper)
    await runner._run_tr(job, "tr")
    (_, _, body, _), = runner.bot.docs
    assert "{\\an8}[EN] Hi" in body and "fin" in body and "\nx\n" not in body


async def test_bot_multi_with_subs_mode_needs_whisper(botmod, monkeypatch):
    import prefs
    object.__setattr__(CFG, "transcribe", True)
    monkeypatch.setattr(tr.importlib.util, "find_spec",
                        lambda m: None if m == "faster_whisper" else object())

    async def get(uid):
        return prefs.Prefs(tr_mode="subs")
    monkeypatch.setattr(botmod.prefs, "get", get)
    m = Msg(42)
    await botmod.do_transcribe(m, tr.TrRequest(YT, multi=True), None, None)
    assert m.replies == [tr.NOT_INSTALLED] and not botmod.submitted


def test_help_mentions_multi():
    import bot as botmod
    object.__setattr__(CFG, "transcribe", True)
    assert "tr multi" in botmod.help_text(42) and "{\\an8}" in botmod.help_text(42)
