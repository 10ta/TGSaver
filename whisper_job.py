#!/usr/bin/env python3
"""Whisper 转写子进程。由 transcribe.run_whisper 启动，不 import 项目里的任何模块。

单独一个进程的理由：
  - 转写会占满分到的 CPU 几分钟到几十分钟，放在 bot 进程里会卡住事件循环；
  - 跑完进程退出，模型占的几百 MB 内存立即还给系统；
  - /killall 直接杀掉进程即可，不用在推理中途想办法打断。

    whisper_job.py --audio a.webm --model small --dir models \\
                   --threads 1 --lang fr --start 750 --end 1080
    whisper_job.py --download --model small --dir models      # init.sh 预下载模型
    whisper_job.py --probe --audio a.mp3 --dir models         # 只报时长（D <秒>）

stdout 协议（一行一条）：
    D <秒>                     解码出来的音频长度
    S [开始, 结束, "文字"]      转出一句就吐一句（JSON），时间相对于 --start
    S [开始, 结束, "译文", "en", "原文"]
                               --multi 时的外语句：原文放顶部；目标语言是 en 时
                               下方是 Whisper 的英语译文，否则译文为空串
    E <说明>                   出错原因（随后以非 0 退出）
结果不落文件：父进程边收边存断点，被打断（重启服务）后从最后一句接着转。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

SR = 16000
MIN_LID = 1.5          # 短于这么多秒的句子不做语言识别（太短判不准），当目标语言
LID_THRESHOLD = 0.7    # 识别出的外语概率要到这么高才算外语句


def say(tag: str, text: str) -> None:
    print(f"{tag} {text}", flush=True)


def decode_section(path: str, start: float = 0.0, end: float | None = None):
    """只解码 [start, end) 这一段，重采样成 16 kHz 单声道 float32。

    faster-whisper 自带的 decode_audio 会把整个文件解码进内存（3 小时 ≈ 700 MB），
    这里先 seek 到起点附近再解码，到终点就停，内存只和这一段的长度有关。
    """
    import av
    import numpy as np

    buf = bytearray()
    first: float | None = None        # 第一块保留下来的音频的起始时间
    with av.open(path, mode="r") as c:
        st = c.streams.audio[0]
        if start > 0:
            c.seek(int(start / st.time_base), stream=st, backward=True, any_frame=False)
        rs = av.AudioResampler(format="s16", layout="mono", rate=SR)
        done = False
        for packet in c.demux(st):
            try:
                frames = packet.decode()
            except (av.error.InvalidDataError, av.error.FFmpegError):
                continue
            for fr in frames:
                t = fr.time
                if t is not None:
                    if end is not None and t >= end:
                        done = True
                        break
                    if t + fr.samples / fr.sample_rate <= start:
                        continue
                    if first is None:
                        first = t
                elif first is None:
                    first = start
                for out in rs.resample(fr):
                    buf += out.to_ndarray().tobytes()
            if done:
                break
        for out in rs.resample(None):
            buf += out.to_ndarray().tobytes()

    audio = np.frombuffer(bytes(buf), dtype=np.int16).astype(np.float32) / 32768.0
    # seek 落在起点之前的关键帧上，开头多出来的那一截切掉；结尾按长度截齐
    lead = int(round(max(0.0, start - (first if first is not None else start)) * SR))
    audio = audio[lead:]
    if end is not None:
        audio = audio[: int(round((end - start) * SR))]
    return audio


def probe(path: str) -> float:
    """文件里第一条音轨有多长（秒）。容器里没写时长的，逐包读到最后。"""
    import av

    with av.open(path, mode="r") as c:
        st = c.streams.audio[0]
        if st.duration and st.time_base:
            return float(st.duration * st.time_base)
        if c.duration:
            return c.duration / 1_000_000
        last = 0.0
        for packet in c.demux(st):
            if packet.pts is not None and packet.time_base:
                last = max(last, float((packet.pts + (packet.duration or 0)) * packet.time_base))
        return last


def _text(model, clip, **kw) -> str:
    segs, _ = model.transcribe(clip, condition_on_previous_text=False, **kw)
    return " ".join(x.text.strip() for x in segs).strip()


def label_segments(model, audio, segments, lang: str, emit) -> None:
    """多语模式：逐句判断语言，外语句改用原文（顶部）+ 译文（下方）。

    第一遍锁定了目标语言，Whisper 遇到外语会硬转成目标语言（乱翻），所以：
    每句（够长的）取它那段音频，用同一个模型做语言识别；确定是外语的，
    按那种语言重新转出原文；目标语言是英语时再用 translate 出英语译文，
    其他目标语言 Whisper 翻不了，译文留空。
    emit(段落列表) 收到 [开始, 结束, 文字] 或 [开始, 结束, 译文, 外语, 原文]。
    """
    for s in segments:
        row = [round(s.start, 3), round(s.end, 3), s.text.strip()]
        if s.end - s.start >= MIN_LID:
            clip = audio[int(s.start * SR): int(s.end * SR)]
            lid, prob, _ = model.detect_language(audio=clip)
            if lid != lang and prob >= LID_THRESHOLD:
                orig = _text(model, clip, language=lid)
                if orig:
                    tr = _text(model, clip, task="translate") if lang == "en" else ""
                    row = row[:2] + [tr, lid, orig]
        emit(row)


def load_model(name: str, root: str, threads: int):
    from faster_whisper import WhisperModel

    kw = dict(device="cpu", compute_type="int8", cpu_threads=threads, download_root=root)
    try:
        # 先只用本地文件：模型 init.sh 已经预下载好了，每次都去 HuggingFace 核对版本只是白等
        return WhisperModel(name, local_files_only=True, **kw)
    except Exception:  # noqa: BLE001
        return WhisperModel(name, **kw)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio")
    ap.add_argument("--model", default="small")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--lang", default="fr")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--multi", action="store_true")
    a = ap.parse_args()

    if a.probe:
        say("D", f"{probe(a.audio):.1f}")
        return 0

    # 让同机的代理、网站等服务优先：CPU 紧张时先让给它们
    try:
        os.nice(10)
    except OSError:
        pass

    if a.download:
        load_model(a.model, a.dir, a.threads)
        say("OK", f"模型 {a.model} 已就绪（{a.dir}）")
        return 0

    audio = decode_section(a.audio, a.start, a.end)
    if audio.size == 0:
        say("E", "这一段解码出来没有声音（时间段超出了音频长度？）")
        return 2
    say("D", f"{audio.size / SR:.1f}")
    model = load_model(a.model, a.dir, a.threads)
    segments, _info = model.transcribe(audio, language=a.lang, vad_filter=True)
    emit = lambda row: say("S", json.dumps(row, ensure_ascii=False))  # noqa: E731
    if a.multi:
        label_segments(model, audio, segments, a.lang, emit)
    else:
        for s in segments:
            emit([round(s.start, 3), round(s.end, 3), s.text.strip()])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        say("E", f"{type(e).__name__}: {e}")
        sys.exit(1)
