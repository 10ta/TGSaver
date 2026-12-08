"""视频链接 → 字幕文件（tr）。

    https://youtu.be/XXXX tr                 整段，法语
    https://youtu.be/XXXX tr 12:30-18:00     只要这一段
    https://youtu.be/XXXX tr en              指定语言（默认 fr）

两步产出：
  ① 平台字幕  yt-dlp 只取字幕（几秒），人工字幕优先，其次平台的自动字幕
  ② Whisper   只下音频，在子进程（whisper_job.py）里用 faster-whisper 转写

只取字幕和音频，不保存视频。前半部分是纯函数（解析、选轨、字幕格式转换），
后半部分调 yt-dlp 和 whisper_job.py 两个子进程；测试用假子进程替身，不联网。

为什么不用 ffmpeg：yt-dlp 的时间段下载（--download-sections）和字幕转换
（--convert-subs）都靠 ffmpeg，而 ffmpeg 不支持 socks5 代理 —— 机房 IP 被
YouTube 拦、必须走代理时，音频那一步会直连失败（YouTube 的音频地址还绑定了
取地址时的出口 IP）。所以这里整段下载低码率音频（约 25 MB/小时），由子进程
只解码需要的那一段；字幕取 json3 / vtt 原文，在这里转成 srt。
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import json
import logging
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import stallguard
from config import CFG

log = logging.getLogger("tr")

ROOT = Path(__file__).resolve().parent
WORKER = ROOT / "whisper_job.py"

DEFAULT_LANG = "fr"
MODES = ("both", "subs", "whisper")      # /setting 里的「转写方式」

# 音频：低码率就够（Whisper 内部只用 16 kHz 单声道）。YouTube 一般挑到 opus 50~70 kbps
AUDIO_FORMAT = "bestaudio[abr<=80]/bestaudio/worst"
AUDIO_BPS_EST = 20_000                    # 估算体积用的上限：160 kbps
NOT_INSTALLED = "转写功能未安装，跑一次 ./init.sh（会问你要不要装）。"
OWNER_ONLY = "转写是重活，仅机主可用。"

# Whisper 认的语言代码（faster-whisper 的 _LANGUAGE_CODES）。tr 本身也是一个：土耳其语
WHISPER_LANGS = frozenset("""
af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu
ha haw he hi hr ht hu hy id is it ja jw ka kk km kn ko la lb ln lo lt lv mg mi mk ml
mn mr ms mt my ne nl nn no oc pa pl ps pt ro ru sa sd si sk sl sn so sq sr su sv sw ta
te tg th tk tl tr tt uk ur uz vi yi yo yue zh""".split())


class TrParseError(ValueError):
    """tr 的写法看不懂。消息直接回给用户。"""


class TranscribeError(RuntimeError):
    """确定性的失败（链接不支持、直播中、太长、被拦、功能没装……），不重试。"""


# ------------------------------------------------------------------ 解析

_TR_TOKEN = re.compile(r"^tr$", re.IGNORECASE)
_URLISH = re.compile(
    r"^(?:https?://\S+|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}/\S*)$", re.IGNORECASE)
_SUPPORTED = (
    re.compile(r"^(?:https?://)?(?:(?:www|m|music)\.)?youtube\.com/"
               r"(?:watch\?\S*v=[\w-]{6,}|shorts/[\w-]{6,}|live/[\w-]{6,})", re.I),
    re.compile(r"^(?:https?://)?youtu\.be/[\w-]{6,}", re.I),
    re.compile(r"^(?:https?://)?(?:www\.|m\.)?twitch\.tv/videos/\d+", re.I),
)
_CLOCK = r"\d{1,2}(?::\d{1,2}){1,2}"
_RANGE = re.compile(rf"^({_CLOCK})\s*[-–~～]\s*({_CLOCK})$")
_LANG = re.compile(r"^[a-z]{2,3}$")


@dataclass(frozen=True)
class TrRequest:
    url: str
    lang: str = DEFAULT_LANG
    start: Optional[int] = None          # 秒；None 表示整段
    end: Optional[int] = None
    multi: bool = False                  # 模式 1：外语句原文放顶部（tr multi）

    def to_extra(self, mode: str) -> dict:
        """随任务落库的参数（tasks.extra），重启后照样知道要做什么。"""
        mode = mode if mode in MODES else "both"
        if self.multi and mode == "subs":
            mode = "both"                # 写了 multi 就是要 Whisper
        return {"kind": "tr", "url": self.url, "lang": self.lang,
                "start": self.start, "end": self.end, "mode": mode,
                "multi": self.multi}


def looks_like_url(tok: str) -> bool:
    return bool(_URLISH.match(tok.strip("<>()[]")))


def supported(url: str) -> bool:
    return any(rx.match(url) for rx in _SUPPORTED)


def _normalize(url: str) -> str:
    url = url.strip("<>()[]").rstrip(".,;!?。，")
    return url if url.lower().startswith(("http://", "https://")) else "https://" + url


def parse_clock(s: str) -> int:
    """12:30 → 750；1:02:03 → 3723。分、秒两位以内且小于 60。"""
    parts = [int(x) for x in s.split(":")]
    if any(p >= 60 for p in parts[1:]):
        raise TrParseError(f"时间 <code>{html.escape(s)}</code> 写错了：分和秒要小于 60。")
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def fmt_clock(sec: float) -> str:
    """750 → 12:30；3723 → 1:02:03。"""
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


TR_USAGE = (
    "<code>链接 tr</code>  整段，法语\n"
    "<code>链接 tr 12:30-18:00</code>  只要这一段\n"
    "<code>链接 tr en</code>  指定语言（默认 fr）\n"
    "<code>链接 tr multi</code>  多语：外语句的原文显示在顶部")


def parse_request(text: str) -> Optional[TrRequest]:
    """认出 tr 指令。不是 tr 指令返回 None；写法有问题抛 TrParseError。

    只有「消息里有链接 + 单独的 tr」才算。普通句子里的 tr 没有链接，不打扰。
    fw 要在这之前剥掉（bot.on_text 里 parse_forward 排第一）。
    除了链接和第一个 tr，其余每个词都必须是时间段或语言，有一个看不懂就整条提示。
    """
    toks = (text or "").split()
    i = next((k for k, t in enumerate(toks) if _TR_TOKEN.match(t)), None)
    if i is None:
        return None
    urls = [t for t in toks if looks_like_url(t)]
    if not urls:
        return None
    if len(urls) > 1:
        raise TrParseError("tr 一次只转一个视频，请一条消息只放一个链接。")
    url = _normalize(urls[0])
    if not supported(url):
        raise TrParseError("tr 暂不支持这个网站，目前只认 YouTube（youtube.com / youtu.be）"
                           "和 Twitch 回放（twitch.tv/videos/…）。")

    return TrRequest(url, *_parse_opts([t for k, t in enumerate(toks)
                                        if k != i and t != urls[0]]))


def _parse_opts(toks: list[str]) -> tuple[str, Optional[int], Optional[int], bool]:
    """tr 后面的可选项：一个时间段、一种语言、multi。看不懂的词抛 TrParseError。"""
    lang = start = end = None
    multi = False
    for tok in toks:
        if tok.lower() == "multi":
            multi = True
            continue
        rng = _RANGE.match(tok)
        if rng:
            if start is not None:
                raise TrParseError("tr 只能写一个时间段。")
            start, end = parse_clock(rng.group(1)), parse_clock(rng.group(2))
            if end <= start:
                raise TrParseError(f"时间段 <code>{html.escape(tok)}</code> 的结束要晚于开始。")
            continue
        low = tok.lower()
        if _LANG.match(low) and low in WHISPER_LANGS:
            if lang is not None:
                raise TrParseError("tr 只能指定一种语言。")
            lang = low
            continue
        raise TrParseError(f"tr 后面的 <code>{html.escape(tok)}</code> 看不懂。\n\n"
                           + TR_USAGE + "\n\n时间写成 分:秒 或 时:分:秒，语言用两个字母的代码。")
    return lang or DEFAULT_LANG, start, end, multi


# ------------------------------------------------------------------ 发来的音频文件

# 不看 mime 也认的扩展名（有的客户端把 mp3 当成 application/octet-stream 发）
AUDIO_EXTS = frozenset("""mp3 m4a m4b aac ogg oga opus wav flac wma webm weba mka amr 3gp
mp4 m4v mkv mov avi""".split())


def media_info(m: Any) -> Optional[dict]:
    """消息里能转写的音视频：音乐、语音、视频、圆形视频、音视频类的文件。

    返回 {"name", "size", "duration"}（duration 可能是 None）；别的返回 None。
    """
    for kind in ("audio", "voice", "video", "video_note", "document"):
        obj = getattr(m, kind, None)
        if not obj:
            continue
        name = getattr(obj, "file_name", None) or ""
        if kind == "document":
            mime = (getattr(obj, "mime_type", None) or "").lower()
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if not (mime.startswith(("audio/", "video/")) or ext in AUDIO_EXTS):
                return None
        if not name:
            name = getattr(obj, "title", None) or kind
        return {"name": name, "size": getattr(obj, "file_size", None) or 0,
                "duration": getattr(obj, "duration", None) or None}
    return None


def parse_file_request(text: str) -> Optional[TrRequest]:
    """音频文件的说明（或回复音频的那条消息）是不是 tr 指令。

    第一个词必须是 tr，后面只能跟时间段、语言：`tr`、`tr en`、`tr 2:00-5:00`。
    不以 tr 开头的普通说明返回 None（照旧进 /pack 收集箱）。
    """
    toks = (text or "").split()
    if not toks or not _TR_TOKEN.match(toks[0]):
        return None
    if any(looks_like_url(t) for t in toks):
        return None
    return TrRequest("", *_parse_opts(toks[1:]))


def file_extra(req: TrRequest, chat_id: int, msg_id: int, info: dict) -> dict:
    """发来的文件 → 落库的任务参数。没有平台字幕可言，只走 Whisper。"""
    name = info["name"]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return {"kind": "tr", "url": "", "lang": req.lang, "start": req.start, "end": req.end,
            "mode": "whisper", "multi": req.multi, "title": stem or "audio", "site": "audio",
            "file": {"chat": chat_id, "msg": msg_id, "size": int(info.get("size") or 0),
                     "duration": info.get("duration")}}


def check_length(duration: Optional[float], start: Optional[int],
                 end: Optional[int], max_minutes: int,
                 what_all: str = "视频") -> tuple[int, int]:
    """核对时长，返回实际要处理的 (开始, 结束) 秒。不行就抛 TranscribeError。

    上限管的是「要转写多长」：不带时间段时是整个视频，带时间段时是那一段。
    """
    if not duration:
        raise TranscribeError("拿不到视频时长（可能是直播或还在处理中的回放），暂不处理。")
    duration = int(duration)
    if start is not None:
        if start >= duration:
            raise TranscribeError(f"{what_all}只有 {fmt_clock(duration)}，"
                                  f"时间段从 {fmt_clock(start)} 开始超出了。")
        lo, hi = start, min(end or duration, duration)
    else:
        lo, hi = 0, duration
    if max_minutes > 0 and hi - lo > max_minutes * 60:
        what = "这一段" if start is not None else what_all
        raise TranscribeError(
            f"{what}有 {fmt_clock(hi - lo)}，超过上限 {max_minutes} 分钟。"
            f"加个时间段只转其中一部分，例如 <code>tr 12:30-18:00</code>"
            f"（上限在 .env 的 TRANSCRIBE_MAX_MINUTES）。")
    return lo, hi


def check_live(info: dict) -> None:
    status = info.get("live_status")
    if info.get("is_live") or status in ("is_live", "is_upcoming", "post_live"):
        raise TranscribeError("这是正在进行（或还没开始、刚结束还在处理）的直播，"
                              "等回放生成后再发。")


# ------------------------------------------------------------------ 选字幕轨

def pick_subs(info: dict, lang: str) -> Optional[tuple[str, bool]]:
    """挑字幕轨，返回 (轨道名, 是否自动字幕)；没有合适的返回 None。

    人工字幕优先（fr、fr-FR、fr-CA 都算）。自动字幕只要原声那条：
    YouTube 会把原声的识别结果机器翻译成各种语言，原声不是法语时，
    那条「fr」是翻译出来的，拿来做听写对照没有意义。
    """
    def ok(k: str) -> bool:
        return k == lang or k.startswith(lang + "-")

    for k in sorted(info.get("subtitles") or {}):
        if ok(k) and k != "live_chat":
            return k, False
    auto = info.get("automatic_captions") or {}
    if f"{lang}-orig" in auto:
        return f"{lang}-orig", True
    if any(k.endswith("-orig") for k in auto):
        return None                     # 原声是别的语言，剩下的都是翻译
    orig_lang = (info.get("language") or "").lower()
    if lang in auto and (not orig_lang or orig_lang == lang or orig_lang.startswith(lang + "-")):
        return lang, True
    return None


# ------------------------------------------------------------------ 字幕格式

# (开始秒, 结束秒, 文字)；多语模式的外语句多两项：
# (开始秒, 结束秒, 下方译文（可能为空）, 外语代码, 上方原文)
Cue = tuple


def srt_time(t: float) -> str:
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


TOP = "{\\an8}"          # 大多数播放器（VLC、mpv、PotPlayer）认这个标记：显示在顶部


def to_srt(cues: list[Cue]) -> str:
    """转成 srt。外语句（5 元组）出两条同时间的：顶部 {\\an8}[EN] 原文，下方译文（有才出）。"""
    out, n = [], 0

    def add(st: float, en: float, text: str) -> None:
        nonlocal n
        n += 1
        en = max(en, st + 0.01)
        out.append(f"{n}\n{srt_time(st)} --> {srt_time(en)}\n{text}\n")

    for c in cues:
        st, en, text = c[0], c[1], (c[2] or "").strip()
        if len(c) >= 5:
            orig = (c[4] or "").strip()
            if orig:
                add(st, en, f"{TOP}[{str(c[3]).upper()}] {orig}")
        if text:
            add(st, en, text)
    return "\n".join(out)


def foreign_summary(cues: list[Cue]) -> str:
    """多语模式的说明：外语 3 句（en×2, es×1）；一句外语都没有时是「外语 0 句」。"""
    counts: dict[str, int] = {}
    for c in cues:
        if len(c) >= 5:
            counts[c[3]] = counts.get(c[3], 0) + 1
    if not counts:
        return "外语 0 句"
    parts = ", ".join(f"{k}×{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
    return f"外语 {sum(counts.values())} 句（{parts}）"


def shift(cues: list[Cue], offset: float) -> list[Cue]:
    """加回起始偏移：只转了一段时，时间轴要和原视频对得上。"""
    return [(c[0] + offset, c[1] + offset, *c[2:]) for c in cues]


def clip(cues: list[Cue], start: Optional[float], end: Optional[float]) -> list[Cue]:
    """只留和 [start, end) 有重叠的条目，时间不动（仍是原视频时间轴）。"""
    if start is None:
        return list(cues)
    return [c for c in cues if c[1] > start and (end is None or c[0] < end)]


def _trim_overlap(cues: list[list]) -> list[Cue]:
    """上一条一直显示到下一条出现之后的，结束时间截到下一条开始。"""
    for a, b in zip(cues, cues[1:]):
        if b[0] > a[0] and a[1] > b[0]:
            a[1] = b[0]
    return [(a, b, c) for a, b, c in cues]


def cues_from_json3(data: dict) -> list[Cue]:
    """YouTube 的 json3 字幕。自动字幕用它最干净：没有 vtt 那种逐词滚动的重复行。"""
    out: list[list] = []
    for ev in data.get("events") or []:
        segs = ev.get("segs")
        if not segs:
            continue
        raw = "".join(s.get("utf8", "") for s in segs)
        text = "\n".join(x.strip() for x in raw.split("\n") if x.strip())
        if not text:
            continue
        st = ev.get("tStartMs", 0) / 1000
        out.append([st, st + ev.get("dDurationMs", 0) / 1000, text])
    out.sort(key=lambda c: c[0])
    return _trim_overlap(out)


_TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})")
_TAG = re.compile(r"<[^>]+>")


def _ts(s: str) -> float:
    m = _TS.search(s)
    if not m:
        raise ValueError(s)
    h, mi, se, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(ms) / 1000


def cues_from_text(text: str, rolling: bool = False) -> list[Cue]:
    """vtt 或 srt。

    rolling：YouTube 自动字幕的 vtt 是两行滚动显示，每条都带着上一条的末行，
    直接转会每句出现两遍。打开后丢掉和上一条重复的行，只剩新出现的文字。
    """
    out: list[list] = []
    prev: list[str] = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        lines = block.split("\n")
        k = next((j for j, l in enumerate(lines) if "-->" in l), None)
        if k is None:
            continue
        a, _, b = lines[k].partition("-->")
        try:
            st, en = _ts(a), _ts(b)
        except ValueError:
            continue
        body = [html.unescape(_TAG.sub("", l)).strip() for l in lines[k + 1:]]
        body = [l for l in body if l]
        if rolling:
            new = [l for l in body if l not in prev]
            if body:
                prev = body
            body = new
        if body:
            out.append([st, en, "\n".join(body)])
    return _trim_overlap(out)


def cues_from_file(path: Path, auto: bool) -> list[Cue]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".json3":
        return cues_from_json3(json.loads(raw))
    return cues_from_text(raw, rolling=auto)


# ------------------------------------------------------------------ 文件名与说明

_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def file_stem(title: str, start: Optional[int], end: Optional[int]) -> str:
    """标题做文件名：去掉不能用的字符，太长截断；带时间段时附在后面。"""
    stem = _BAD_NAME.sub(" ", title or "").strip(" .") or "video"
    stem = re.sub(r"\s+", " ", stem)[:80].rstrip(" .")
    if start is not None:
        stem += f".{fmt_clock(start).replace(':', '-')}_{fmt_clock(end or 0).replace(':', '-')}"
    return stem


def unavailable(need_whisper: bool = True, need_ytdlp: bool = True) -> Optional[str]:
    """功能没装好时返回给用户的话；装好了返回 None。"""
    if not CFG.transcribe:
        return NOT_INSTALLED
    mods = (["yt_dlp"] if need_ytdlp else []) + (["faster_whisper"] if need_whisper else [])
    if any(importlib.util.find_spec(m) is None for m in mods):
        return NOT_INSTALLED
    return None


# ------------------------------------------------------------------ 子进程

TAIL = 40          # 出错时保留最后多少行输出用来解释原因


async def _spawn(*cmd: str, env: dict) -> Any:
    """起子进程。单独成一个进程组，取消时连它派生的 deno 一起杀掉。测试里替换掉。"""
    return await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env, start_new_session=True)


def _kill(proc: Any) -> None:
    if getattr(proc, "returncode", None) is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _env() -> dict:
    env = dict(os.environ)
    # venv 里的 deno（pip 装的）要在 PATH 上，yt-dlp 才找得到它来解 YouTube 的 JS 挑战
    bindir = str(Path(sys.executable).parent)
    env["PATH"] = bindir + os.pathsep + env.get("PATH", "/usr/bin:/bin")
    env.setdefault("PYTHONUNBUFFERED", "1")
    # 服务是 ProtectSystem=strict，/tmp 只读；子进程（及它们派生的 deno）要临时文件就放这里
    env["TMPDIR"] = str(CFG.tmp_dir)
    return env


async def run(cmd: list[str], on_line: Optional[Callable[[str], None]] = None,
              timeout: Optional[float] = None, heartbeat: float = 0) -> tuple[int, list[str]]:
    """跑子进程，逐行回调输出。返回 (退出码, 最后 TAIL 行)。

    被取消（/killall、看门狗）或超时都会杀掉整个进程组。
    heartbeat > 0：子进程活着就每隔这么多秒报一次进展。Whisper 加载模型、
    做 VAD 时可能几分钟不出一行，但它确实在干活，不该被看门狗判成卡死。
    """
    proc = await _spawn(*cmd, env=_env())
    tail: list[str] = []
    deadline = time.monotonic() + timeout if timeout else None
    try:
        while True:
            wait = heartbeat or None
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TranscribeError(f"子进程运行超过 {int(timeout)}s，已中断。")
                wait = min(wait, left) if wait else left
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=wait)
            except asyncio.TimeoutError:
                if heartbeat:
                    stallguard.touch()
                continue
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            stallguard.touch()                # 有输出就算有进展
            tail = (tail + [line])[-TAIL:]
            if on_line is not None:
                on_line(line)
        return await proc.wait(), tail
    finally:
        _kill(proc)


def ytdlp_base() -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
           "--newline", "--no-color", "--socket-timeout", "30"]
    if CFG.ytdlp_proxy:
        cmd += ["--proxy", CFG.ytdlp_proxy]
    return cmd


_BLOCKED = ("sign in to confirm", "not a bot", "http error 429", "too many requests",
            "http error 403")


def explain_ytdlp(tail: list[str]) -> str:
    """把 yt-dlp 的报错翻成能照做的话。"""
    text = "\n".join(tail).lower()
    if any(k in text for k in _BLOCKED):
        where = (f"当前走的代理是 <code>{html.escape(CFG.ytdlp_proxy)}</code>，换个出口试试"
                 if CFG.ytdlp_proxy else "这台机器是直连")
        return (f"YouTube 拦截了这次请求（要求登录确认不是机器人 / 限流）。{where}。"
                f"在 .env 里设置 YTDLP_PROXY（如 socks5://127.0.0.1:7050）后重启服务。")
    if "javascript runtime" in text:
        return ("yt-dlp 没能用上 JavaScript 运行时（deno），解不开 YouTube 的校验。"
                "跑一次 ./update.sh（会升级 yt-dlp）或 ./init.sh（会补装 deno）。")
    errs = [l for l in tail if l.startswith("ERROR:")]
    msg = (errs[-1] if errs else (tail[-1] if tail else "没有输出")).removeprefix("ERROR:").strip()
    return f"yt-dlp 失败：{html.escape(msg[:300])}"


def _ok_or_raise(code: int, tail: list[str]) -> None:
    if code != 0:
        raise TranscribeError(explain_ytdlp(tail))


async def fetch_info(url: str, base: Path) -> tuple[dict, Path]:
    """取视频信息（标题、时长、直播状态、有哪些字幕轨），写成 base.info.json。"""
    code, tail = await run(ytdlp_base() + [
        "--skip-download", "--write-info-json", "--no-write-playlist-metafiles",
        "-o", str(base), "--", url])
    path = Path(f"{base}.info.json")
    if code != 0 or not path.is_file():
        raise TranscribeError(explain_ytdlp(tail))
    return json.loads(path.read_text(encoding="utf-8")), path


async def fetch_subs(info_path: Path, track: str, auto: bool, base: Path) -> Path:
    """按已取到的信息下载一条字幕轨（不重新解析网页），返回字幕文件。"""
    code, tail = await run(ytdlp_base() + [
        "--load-info-json", str(info_path), "--skip-download",
        "--write-auto-subs" if auto else "--write-subs",
        "--sub-langs", track, "--sub-format", "json3/vtt/srt/best", "-o", str(base)])
    _ok_or_raise(code, tail)
    found = sorted(p for p in base.parent.glob(base.name + ".*")
                   if p.suffix in (".json3", ".vtt", ".srt"))
    if not found:
        raise TranscribeError("字幕下载完却没有找到文件：" + explain_ytdlp(tail))
    return found[0]


_PROG = re.compile(r"^P (\S+) (\S+) (\S+)")


async def fetch_audio(url: str, base: Path,
                      on_progress: Callable[[int, int], None]) -> Path:
    """只下音频。返回下载好的文件。"""
    def line(l: str) -> None:
        m = _PROG.match(l)
        if not m:
            return
        stallguard.touch()
        done, total, est = (int(x) if x.isdigit() else 0 for x in m.groups())
        on_progress(done, total or est)

    code, tail = await run(ytdlp_base() + [
        "-f", AUDIO_FORMAT, "--no-part", "--no-mtime",
        "--progress-template",
        "download:P %(progress.downloaded_bytes)s %(progress.total_bytes)s "
        "%(progress.total_bytes_estimate)s",
        "-o", f"{base}.%(ext)s", "--", url], on_line=line)
    _ok_or_raise(code, tail)
    found = [p for p in base.parent.glob(base.name + ".*") if p.is_file()]
    if not found:
        raise TranscribeError("音频下载完却没有找到文件：" + explain_ytdlp(tail))
    return max(found, key=lambda p: p.stat().st_size)


async def run_whisper(audio: Path, lang: str, start: float, end: float,
                      on_cue: Callable[[Cue], None], multi: bool = False) -> list[Cue]:
    """在子进程里转写 [start, end) 这一段，返回已加回偏移的字幕条目。

    转出一句就回调一句 on_cue（已加回偏移）：调用方据此显示进度、存断点。
    子进程中途失败或被杀时，已经回调过的那些仍然有效，可以从断点接着转。
    multi：多语模式，外语句是 5 元组（见 Cue）。
    """
    span = max(1.0, end - start)
    got: list[Cue] = []

    def line(l: str) -> None:
        if not l.startswith("S "):
            return
        try:
            v = json.loads(l[2:])
            s, e, text = v[:3]
            extra = (str(v[3]), str(v[4])) if len(v) >= 5 else ()
            cue = (start + float(s), start + float(e), str(text), *extra)
        except (ValueError, TypeError, IndexError):
            return
        got.append(cue)
        on_cue(cue)

    cmd = [sys.executable, str(WORKER), "--audio", str(audio),
           "--model", CFG.whisper_model, "--dir", str(CFG.whisper_dir),
           "--threads", str(CFG.whisper_threads), "--lang", lang,
           "--start", f"{start:.3f}", "--end", f"{end:.3f}"] + (["--multi"] if multi else [])
    # 硬超时：正常情况下进度一直在走；这只防子进程彻底卡死。多语每句多跑语言识别，放宽一倍
    code, tail = await run(cmd, on_line=line, heartbeat=30,
                           timeout=(600 + 6 * span) * (2 if multi else 1))
    if code != 0:
        raise TranscribeError(explain_whisper(code, tail))
    return got


async def probe_duration(audio: Path) -> float:
    """发来的文件有多长（秒）。在子进程里用 PyAV 读，bot 进程不加载 av。"""
    code, tail = await run([sys.executable, str(WORKER), "--probe", "--audio", str(audio),
                            "--dir", str(CFG.whisper_dir)], timeout=300)
    for l in tail:
        if code == 0 and l.startswith("D "):
            try:
                return float(l[2:])
            except ValueError:
                break
    errs = [l[2:] for l in tail if l.startswith("E ")]
    raise TranscribeError("读不出这个文件里的音频（不是音视频文件，或者文件损坏）"
                          + (f"：{html.escape(errs[-1][:200])}" if errs else "。"))


def explain_whisper(code: int, tail: list[str]) -> str:
    if code in (-9, 137):
        return (f"Whisper 进程被系统杀掉了（多半是内存不够）。"
                f"把 .env 里的 WHISPER_MODEL 换小一档（现在是 {CFG.whisper_model}），"
                f"或者缩短时间段。")
    errs = [l[2:] for l in tail if l.startswith("E ")]
    if errs:
        return "Whisper 转写失败：" + html.escape(errs[-1][:300])
    last = next((l for l in reversed(tail) if l.strip()), "没有输出")
    return f"Whisper 转写失败（退出码 {code}）：{html.escape(last[:300])}"


def cleanup(base: Path) -> int:
    """删掉这个任务留下的所有临时文件（信息、字幕、音频、转写结果）。"""
    n = 0
    for p in base.parent.glob(base.name + "*"):
        try:
            if p.is_file():
                p.unlink()
                n += 1
        except OSError:
            pass
    return n
