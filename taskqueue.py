"""双通道任务调度。

  快通道  可直接 forward 的消息。服务端引用，毫秒级，并发 4，永不积压。
  慢通道  受保护内容，需要搬字节。并发 2，其中落盘路径再受磁盘信号量限制。
  e-hentai 图库链接直接进慢通道：抓图、发进图库频道的评论区、打包上传，见 _run_eh。
  转写    tr 的 Whisper 那一步。只有 1 个 worker（转写名额 = 1），一次只转一个；
          单独成队，长时间的转写不占慢通道的 worker。tr 的第一步（取信息、
          平台字幕，几秒钟）走慢通道。

任务先统一进快通道做一次轻量探测（定位消息 + 判断是否受保护）。
不受保护的当场完成；受保护的改写 lane 后移交慢通道。这样一条大文件
永远不会堵住后面的纯文字请求。
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from telethon.errors import FloodWaitError

import acl
import assemble
import db
import ehentai
import fetcher
import forward
import prefs
import sender
import stallguard
import streamer
import rich
import transcribe
import tweet
from config import CFG
from parser import MsgRef, ParseError, batch_links, parse_link
from session_pool import POOL, NoSession

log = logging.getLogger("queue")

# 这些错误是确定性的，重试没有意义
FATAL = (fetcher.FetchError, ParseError, NoSession, streamer.TransferError,
         tweet.TweetError, forward.ForwardError, transcribe.TranscribeError,
         ehentai.EhError)

EH_ALBUM_GAP = 1.5      # 图库评论区里两组图之间歇一下，连发几十个相册容易被限流
TR_CONCURRENCY = 1      # 转写名额：同一时刻只转一个，CPU 和内存都扛不住两个

# 投递阶段的确定性错误：bot 不在频道里、被踢、频道不存在等。
# 这类错误重试 3 次只会把已经搬完的大文件重传 3 遍，必须当场判死。
DELIVER_FATAL = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)

# 同一个任务最多被 Telegram 限流这么多次，再多就判失败，免得无限循环
FLOOD_MAX = 5


def _explain_deliver(err: Exception, relay_chat: int) -> str:
    """把 Telegram 的英文报错翻成能直接照做的说明。

    判断顺序要点：具体原因必须排在泛化原因前面。
    "Forbidden: bot was kicked" 同时含有 forbidden 和 kicked，
    先匹配 forbidden 就会给出误导性的「权限不足」。
    """
    msg = str(err).lower()
    if "chat not found" in msg:
        return (f"bot 找不到中转频道 {relay_chat}。\n"
                f"常见原因：换过 BOT_TOKEN 但新 bot 没被加进该频道，"
                f"或 RELAY_CHANNEL_ID 填错了。\n"
                f"请把 bot 加为该频道管理员（Post Messages + Delete Messages）。")
    if "message to copy not found" in msg or "message not found" in msg:
        return "中转频道里的源消息已被删除，无法复制。"
    if "kicked" in msg or "not a member" in msg:
        return f"bot 已被移出中转频道 {relay_chat}，请重新加入并设为管理员。"
    if "not enough rights" in msg or "forbidden" in msg:
        return f"bot 在中转频道 {relay_chat} 里权限不足，请给它管理员权限。"
    return f"投递失败：{err}"


@dataclass
class Job:
    task_id: int
    owner_id: int
    link: str
    request_chat_id: int
    request_msg_id: int
    status_msg_id: Optional[int] = None
    attempts: int = 0
    # 探测阶段的成果，在进程内从快通道传给慢通道
    entity: Any = None
    msg: Any = None
    # 已搬进中转频道的结果。有值就说明字节已经过去了，
    # 后续失败只需重投递，绝不重传。
    relay_chat_id: Optional[int] = None
    relay_ids: Optional[list[int]] = None
    relay_is_album: bool = False
    extra: Optional[dict] = None   # 推文等非 Telegram 来源的呈现方式
    forward_to: Optional[str] = None   # fw 的去向；有值时结果不发给本人
    tweet: Any = None              # 进程内缓存的推文数据，快通道转慢通道时复用
    lane: str = "fast"          # 当前所在通道，killall 重新排队时要用
    # 发起人的 /setting，每次运行时重读一遍（改了设置，重试时也跟着变）
    prefs: Any = field(default_factory=lambda: prefs.defaults())
    last_edit: float = field(default=0.0)
    last_text: str = ""
    floods: int = 0                # 这个任务被限流过几次（只在进程内计）
    # 当前是哪一次运行在登记 _active。任务会在通道间交接（快→慢、慢→转写），
    # 接手的 worker 可能在交出方收尾之前就开跑了，收尾时只能撤自己那一次的登记
    run_token: Any = field(default=None, repr=False, compare=False)
    # 状态消息的更新排队依次发，见 _say
    say_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    @property
    def relayed(self) -> bool:
        return bool(self.relay_ids)


class Runner:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self.fast: asyncio.Queue[Job] = asyncio.Queue()
        self.slow: asyncio.Queue[Job] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._active: dict[int, Job] = {}      # task_id -> Job，正在跑的
        self._started = time.time()
        # fw 去向 -> (bot 能发帖时的 chat id 或 None, 查询时间)，见 _bot_post_target
        self._bot_post: dict[str, tuple[Optional[int], float]] = {}

    # ------------------------------------------------------------ 生命周期

    def _spawn(self) -> None:
        for i in range(CFG.fast_concurrency):
            self._tasks.append(asyncio.create_task(self._worker(self.fast, "fast", i)))
        for i in range(CFG.slow_concurrency):
            self._tasks.append(asyncio.create_task(self._worker(self.slow, "slow", i)))
        for i in range(TR_CONCURRENCY):
            self._tasks.append(asyncio.create_task(self._worker(self._trq(), "tr", i)))

    async def start(self) -> None:
        self._spawn()
        await self._restore()

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _restore(self) -> None:
        """进程重启后捡回上次没跑完的任务。"""
        rows = await db.pending_tasks()
        for r in rows:
            job = Job(
                task_id=r["id"], owner_id=r["owner_id"], link=r["link"],
                request_chat_id=r["request_chat_id"],
                request_msg_id=r["request_msg_id"],
                status_msg_id=r["status_msg_id"], attempts=r["attempts"],
                relay_chat_id=r["relay_chat_id"],
                relay_ids=json.loads(r["relay_ids"]) if r["relay_ids"] else None,
                relay_is_album=bool(r["relay_is_album"]),
                extra=json.loads(r["extra"]) if r["extra"] else None,
                forward_to=r["forward_to"],
            )
            job.lane = r["lane"] or "fast"
            self._queue(job.lane).put_nowait(job)
        # 图库任务的临时目录跨重启保留，好接着发；已经结束或被终止的任务留下的删掉
        n = ehentai.sweep_work({r["id"] for r in rows})
        if n:
            log.info("清理已结束的图库任务留下的临时目录 %d 个", n)
        if rows:
            n_relayed = sum(1 for r in rows if r["state"] == "relayed")
            log.info("恢复 %d 个未完成任务（其中 %d 个已搬运完，只需重投递）",
                     len(rows), n_relayed)

    # ------------------------------------------------------------ 后台任务

    # 测试里会用 Runner.__new__ 跳过 __init__，所以这几个容器按需创建

    def _trq(self) -> asyncio.Queue:
        """转写队列（tr 的 Whisper 那一步）。"""
        if "_tr_q" not in self.__dict__:
            self._tr_q: asyncio.Queue[Job] = asyncio.Queue()
        return self._tr_q

    def _queue(self, lane: str) -> asyncio.Queue:
        return {"slow": self.slow, "tr": self._trq()}.get(lane, self.fast)

    def _waiting(self) -> dict[int, tuple[asyncio.Task, Job, str]]:
        """等待重试 / 限流结束的任务：task_id -> (定时器, 任务, 通道)。"""
        if "_wait" not in self.__dict__:
            self._wait = {}
        return self._wait

    def _keep(self, coro) -> asyncio.Task:
        """后台跑一个协程并保留引用：没人引用的 Task 可能被回收，异常也没人看。"""
        bg = self.__dict__.setdefault("_bg", set())
        t = asyncio.create_task(coro)
        bg.add(t)
        t.add_done_callback(bg.discard)
        return t

    def _requeue_later(self, job: Job, lane: str, delay: float) -> None:
        """delay 秒后把任务放回原通道。

        不在 worker 里 sleep：以前限流或重试时 worker 自己睡着，快通道只有
        4 个 worker，几次长限流就能把它整个停住，后面的秒转请求全部积压。
        """
        waiting = self._waiting()

        async def later() -> None:
            try:
                await asyncio.sleep(delay)
            finally:
                waiting.pop(job.task_id, None)
            await self._queue(lane).put(job)

        waiting[job.task_id] = (self._keep(later()), job, lane)

    # ------------------------------------------------------------ 终止全部

    async def killall(self, owner_id: Optional[int] = None) -> dict[str, int]:
        """终止进行中的任务并清空队列。

        owner_id 为 None 表示全部，否则只终止该用户的。

        这里必须小心：worker 是通用的，没法只取消"某个人的"那一个。
        做法是把 worker 全部停掉（会中断正在进行的下载上传），然后把
        不在终止范围内的任务原样放回队列继续跑。早先的版本只在数据库
        侧按 scope 过滤，队列和 worker 却是一刀切 —— 普通用户一条
        /killall 会打断所有人的任务，而别人的任务在库里仍标着 running，
        直到进程重启才会被 recover_stuck 捡回来。
        """
        def mine(j: Job) -> bool:
            return owner_id is None or j.owner_id == owner_id

        # 1. 抽干队列，把别人的挑出来留着
        queued = 0
        spared: list[Job] = []
        for q in (self.fast, self.slow, self._trq()):
            while not q.empty():
                try:
                    j = q.get_nowait()
                except asyncio.QueueEmpty:
                    break
                q.task_done()
                if mine(j):
                    queued += 1
                else:
                    spared.append(j)
        # 等待重试 / 限流结束的：取消定时器，免得它们到点又回到队列里
        waiting = self._waiting()
        for tid, (timer, j, _lane) in list(waiting.items()):
            if mine(j):
                timer.cancel()
                waiting.pop(tid, None)
                queued += 1

        # 2. 停掉所有 worker，中断进行中的传输
        active = list(self._active.values())
        killed = [j for j in active if mine(j)]
        survivors = [j for j in active if not mine(j)]
        await self.stop()
        self._active.clear()

        # 3. 落库 + 清理临时文件
        n, tmps = await db.cancel_all(owner_id)
        freed = streamer.cleanup_orphans(tmps)

        for job in killed:
            await self._say(job, "⛔ 已被 /killall 终止")

        # 4. 重新拉起 worker，把幸免的任务放回原来的通道
        self._spawn()
        for job in survivors + spared:
            await db.update_task(job.task_id, state="pending")
            await self._queue(job.lane).put(job)

        if survivors or spared:
            log.info("killall：%d 个他人任务已放回队列继续", 
                     len(survivors) + len(spared))
        log.warning("killall：终止 %d 个进行中、%d 个排队中，清理临时文件 %d 个",
                    len(killed), queued, freed)
        return {"running": len(killed), "queued": queued,
                "marked": n, "files": freed,
                "spared": len(survivors) + len(spared)}

    # ------------------------------------------------------------ 提交

    async def submit(self, owner_id: int, link: str, chat_id: int,
                     msg_id: int, forward_to: Optional[str] = None,
                     extra: Optional[dict] = None) -> int:
        task_id = await db.add_task(owner_id, link, chat_id, msg_id,
                                    forward_to=forward_to)
        job = Job(task_id, owner_id, link, chat_id, msg_id,
                  forward_to=forward_to, extra=extra)

        # 转写：参数跟着任务落库，第一步（取信息、平台字幕）走慢通道
        if (extra or {}).get("kind") == "tr":
            job.lane = "slow"
            await db.update_task(task_id, lane="slow", extra=json.dumps(extra))
            job.status_msg_id = await self._say(job, "已收到，正在处理…")
            await db.update_task(task_id, status_msg_id=job.status_msg_id)
            await self.slow.put(job)
            return task_id

        # e-hentai 图库：要下几十张图再打包上传，直接进慢通道
        if (extra or {}).get("kind") == "eh":
            job.lane = "slow"
            await db.update_task(task_id, lane="slow", extra=json.dumps(extra))
            depth = self.slow.qsize()
            job.status_msg_id = await self._say(
                job, "已收到图库链接" + (f"，前面还有 {depth} 个任务" if depth else "，正在读取…"))
            await db.update_task(task_id, status_msg_id=job.status_msg_id)
            await self.slow.put(job)
            return task_id

        # 推文走 URL 直发时通常不到一秒就完成，先发一条「已排队」再删掉
        # 反而让结果出现得更慢。只有回退到中转时才显示进度。
        if not tweet.is_tweet(link):
            depth = self.fast.qsize() + self.slow.qsize()
            job.status_msg_id = await self._say(
                job, "已排队" + (f"（前面 {depth} 个）" if depth else "，正在处理…")
            )
            await db.update_task(task_id, status_msg_id=job.status_msg_id)

        # 组装（多个链接、或抓取挑了多条）：可能含受保护内容要搬字节，直接进慢通道
        if not tweet.is_tweet(link) and len(batch_links(link)) > 1:
            job.lane = "slow"
            await db.update_task(task_id, lane="slow")
            await self.slow.put(job)
        else:
            await self.fast.put(job)
        return task_id

    def stats(self) -> dict[str, Any]:
        return {
            "fast": self.fast.qsize(),
            "slow": self.slow.qsize(),
            "tr": self._trq().qsize(),
            "active": len(self._active),
            "waiting": len(self._waiting()),
            "uptime": int(time.time() - self._started),
        }

    # ------------------------------------------------------------ worker

    async def _worker(self, q: asyncio.Queue, lane: str, idx: int) -> None:
        while True:
            try:
                job = await q.get()
            except asyncio.CancelledError:
                return
            token = object()
            job.run_token = token
            self._active[job.task_id] = job
            try:
                await self._run(job, lane)
            except asyncio.CancelledError:
                log.info("task=%s 被取消", job.task_id)
                raise
            except Exception:  # noqa: BLE001
                log.exception("worker 未捕获异常 task=%s", job.task_id)
            finally:
                # 交给了别的通道、那边已经重新登记的，不能撤掉 —— 以前这里
                # 一律撤，交接后的任务从 _active 里消失，/killall 以为没有任务在跑
                if job.run_token is token:
                    self._active.pop(job.task_id, None)
                q.task_done()

    async def _run(self, job: Job, lane: str) -> None:
        job.lane = lane
        await db.update_task(job.task_id, state="running", lane=lane)
        try:
            job.prefs = await prefs.get(job.owner_id)
            # 已经搬完了（上次投递失败或进程重启），直接重投递，不重传。
            if job.relayed:
                log.info("task=%s 已搬运，跳过传输直接投递", job.task_id)
                await self._deliver(job)
                return
            # 看门狗：超过 STALL_TIMEOUT 秒没有任何进展就中断，交给下面的重试
            await stallguard.guard(self._dispatch(job, lane), CFG.stall_timeout,
                                   label=f"task={job.task_id}")
        except stallguard.Stalled as e:
            # 卡住的往往是一条坏连接，重试前换一条新的
            await POOL.retire(acl.session_user(job.owner_id))
            await self._retry_or_fail(job, lane, e)
        except FloodWaitError as e:
            await self._flood(job, lane, e.seconds)
        except TelegramRetryAfter as e:
            await self._flood(job, lane, int(e.retry_after))
        except DELIVER_FATAL as e:
            # 投递侧的确定性错误。字节可能已经搬完了，不重试，
            # 但保留 relay_ids —— 用户修好配置后重发链接即可秒完成。
            await self._fail(job, _explain_deliver(e, job.relay_chat_id or 0))
        except FATAL as e:
            await self._fail(job, str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("task=%s 失败", job.task_id)
            await self._retry_or_fail(job, lane, e)

    async def _dispatch(self, job: Job, lane: str) -> None:
        if (job.extra or {}).get("kind") == "tr":
            await self._run_tr(job, lane)
        elif (job.extra or {}).get("kind") == "eh":
            await self._run_eh(job)
        elif not tweet.is_tweet(job.link) and len(batch_links(job.link)) > 1:
            await self._run_grab_batch(job)
        elif tweet.is_tweet(job.link):
            await self._run_tweet(job, lane)
        elif lane == "fast":
            await self._run_fast(job)
        else:
            await self._run_slow(job)

    # ------------------------------------------------------------ 快通道

    async def _run_fast(self, job: Job) -> None:
        ref = parse_link(job.link)
        client = await POOL.acquire(acl.session_user(job.owner_id))
        async with POOL.using(acl.session_user(job.owner_id)):
            entity, msg, protected = await fetcher.probe(client, ref)

            if protected:
                job.entity, job.msg = entity, msg
                await db.update_task(job.task_id, lane="slow", state="pending")
                size = fetcher.media_size(msg)
                hint = f"（{streamer.human_size(size)}）" if size else ""
                await self._say(job, f"该内容禁止转存，转为搬运模式{hint}…")
                await self.slow.put(job)
                return

            relay_ch = await acl.relay_channel_for(job.owner_id)
            res = await fetcher.relay(
                client, ref, relay_ch, entity=entity, msg=msg,
                keep_spoiler=job.prefs.keep_spoiler,
            )
        await self._finish(job, res)

    # ------------------------------------------------------------ 慢通道

    async def _run_slow(self, job: Job) -> None:
        ref = parse_link(job.link)
        client = await POOL.acquire(acl.session_user(job.owner_id))

        entity, msg = job.entity, job.msg
        if msg is None:
            async with POOL.using(acl.session_user(job.owner_id)):
                entity, msg, _ = await fetcher.probe(client, ref)

        size = fetcher.media_size(msg)
        need_disk = CFG.stream_max_size > 0 and size > CFG.stream_max_size

        async def register_tmp(path: Optional[str]) -> None:
            await db.update_task(job.task_id, tmp_path=path)

        async def body() -> None:
            relay_ch = await acl.relay_channel_for(job.owner_id)
            async with POOL.using(acl.session_user(job.owner_id)):
                res = await fetcher.relay(
                    client, ref, relay_ch,
                    on_progress=lambda *a: self._progress(job, *a),
                    task_id=job.task_id, register_tmp=register_tmp,
                    entity=entity, msg=msg,
                    keep_spoiler=job.prefs.keep_spoiler,
                )
            await self._finish(job, res)

        # 落盘名额在 streamer 里拿（所有落盘路径共用），这里只给个提示
        if need_disk and streamer.disk_busy():
            await self._say(job, "等待磁盘空闲…")
        await body()

    # ------------------------------------------------------------ 转写（tr）

    @staticmethod
    def _tr_base(job: Job):
        """这个任务的临时文件前缀。a<任务号>_ 开头，启动时和 /killall 会清掉。"""
        return CFG.tmp_dir / f"a{job.task_id}_tr"

    async def _run_tr(self, job: Job, lane: str) -> None:
        if lane == "tr":
            await self._tr_whisper(job)
        else:
            await self._tr_subs(job)

    async def _tr_subs(self, job: Job) -> None:
        """第一步（慢通道，几秒）：取视频信息、核对时长；有平台字幕先发。

        需要 Whisper 的，做完这步移交转写队列。平台字幕发过就记进库里，
        重启后续跑不会再发一遍。
        """
        x = job.extra
        if x.get("file"):
            await self._tr_take_file(job)
            return
        why = transcribe.unavailable(need_whisper=x["mode"] != "subs")
        if why:
            raise transcribe.TranscribeError(why)
        CFG.tmp_dir.mkdir(parents=True, exist_ok=True)
        base = self._tr_base(job)
        log.info("task=%s tr 开始：%s · %s · %s · 方式 %s", job.task_id, x["url"], x["lang"],
                 "整段" if x["start"] is None
                 else f"{transcribe.fmt_clock(x['start'])}-{transcribe.fmt_clock(x['end'])}",
                 x["mode"])
        try:
            await self._say(job, "正在获取视频信息…")
            info, info_path = await transcribe.fetch_info(x["url"], base)
            transcribe.check_live(info)
            lo, hi = transcribe.check_length(info.get("duration"), x["start"], x["end"],
                                             CFG.transcribe_max_minutes)
            x.update(title=info.get("title") or info.get("id") or "video",
                     site=(info.get("extractor_key") or "video").lower(),
                     duration=info.get("duration"), lo=lo, hi=hi)
            log.info("task=%s 《%s》时长 %s，要处理 %s", job.task_id, x["title"],
                     transcribe.fmt_clock(x["duration"] or 0), transcribe.fmt_clock(hi - lo))
            if x["mode"] != "whisper" and not x.get("subs_done"):
                pick = transcribe.pick_subs(info, x["lang"])
                log.info("task=%s 平台字幕：%s", job.task_id,
                         f"{pick[0]}（{'自动' if pick[1] else '人工'}）" if pick else "没有可用的")
                if pick:
                    await self._say(job, "正在取平台字幕…")
                    await self._tr_platform(job, info_path, *pick)
                x["subs_done"] = True
            await db.update_task(job.task_id, extra=json.dumps(x))
        finally:
            transcribe.cleanup(base)

        lang = x["lang"]
        if x["mode"] == "subs":
            if not x.get("subs_found"):
                raise transcribe.TranscribeError(
                    f"这个视频没有 {lang} 平台字幕（原声不是 {lang} 时，平台机器翻译的那条不算）。"
                    f"/setting 里把「转写方式」改成「两者」或「只要 Whisper」就会用 Whisper 转。")
            await self._tr_done(job)
            return

        await self._tr_handoff(job)

    async def _tr_take_file(self, job: Job) -> None:
        """发来的音频文件，第一步：复制一份到中转频道，再移交转写队列。

        复制的那份是给 user 账号下载用的：bot 自己只能下 20 MB 以内的文件，
        而且频道里的消息 id 对谁都一样，重启后照样找得到。
        """
        x, f = job.extra, job.extra["file"]
        why = transcribe.unavailable(need_ytdlp=False)
        if why:
            raise transcribe.TranscribeError(why)
        log.info("task=%s tr 文件：%s · %s · %s · %s", job.task_id, x["title"],
                 streamer.human_size(f.get("size") or 0), x["lang"],
                 "整段" if x["start"] is None
                 else f"{transcribe.fmt_clock(x['start'])}-{transcribe.fmt_clock(x['end'])}")
        if not f.get("relay_msg"):
            relay = await acl.relay_channel_for(job.owner_id)
            try:
                r = await self.bot.copy_message(relay, f["chat"], f["msg"])
            except TelegramBadRequest as e:
                raise transcribe.TranscribeError(
                    f"没法复制这个文件（原消息可能已删除，或来自禁止转发的地方）：{e.message}")
            f.update(relay=relay, relay_msg=r.message_id)
            await db.update_task(job.task_id, extra=json.dumps(x, ensure_ascii=False))
        await self._tr_handoff(job)

    async def _tr_handoff(self, job: Job) -> None:
        """移交转写队列（一次只转一个）。"""
        x = job.extra
        lang = x["lang"]
        job.lane = "tr"
        log.info("task=%s 移交转写队列", job.task_id)
        await db.update_task(job.task_id, lane="tr", state="pending")
        ahead = self._trq().qsize() + sum(
            1 for j in self._active.values() if j.lane == "tr" and j is not job)
        if x.get("subs_found"):
            head = "平台字幕已发出，"
        elif x["mode"] == "both":
            head = f"没有可用的 {lang} 平台字幕，"
        else:
            head = ""
        await self._say(job, f"{head}Whisper 转写排队中"
                        + (f"（前面 {ahead} 个）…" if ahead else "…"))
        await self._trq().put(job)

    async def _tr_platform(self, job: Job, info_path, track: str, auto: bool) -> None:
        """下载一条平台字幕，转成 srt 发出去。带时间段时只留那一段。"""
        x = job.extra
        f = await transcribe.fetch_subs(info_path, track, auto,
                                        info_path.with_name(self._tr_base(job).name + ".subs"))
        ranged = x["start"] is not None
        cues = transcribe.clip(transcribe.cues_from_file(f, auto),
                               x["lo"] if ranged else None, x["hi"] if ranged else None)
        if not cues:
            return
        kind = "自动字幕" if auto else "人工字幕"
        name = f"{transcribe.file_stem(x['title'], x['start'], x['hi'])}.{x['site']}.srt"
        await self._tr_send(job, name, transcribe.to_srt(cues),
                            f"📝 {x['site'].capitalize()} {kind} · {track}" + self._tr_where(x))
        x["subs_found"] = True

    @staticmethod
    def _tr_where(x: dict) -> str:
        span = (f" · {transcribe.fmt_clock(x['lo'])}–{transcribe.fmt_clock(x['hi'])}"
                if x.get("start") is not None else "")
        return f"{span}\n{html.escape(x.get('title') or '')}"

    TR_CHECKPOINT = 15      # 转写断点最多隔这么多秒存一次

    async def _tr_whisper(self, job: Job) -> None:
        """第二步（转写队列，一次一个）：只下音频，子进程里 Whisper 转写，发 srt。

        断点续转：转出来的句子边转边存进 tasks.extra（最多隔 TR_CHECKPOINT 秒一次，
        被取消时再存一次）。重启服务、重试时重新下音频，从最后一句的开头接着转 ——
        那一句可能只转了一半，重转一遍接缝最干净。
        """
        x = job.extra
        is_file = bool(x.get("file"))
        why = transcribe.unavailable(need_ytdlp=not is_file)
        if why:
            raise transcribe.TranscribeError(why)
        model = CFG.whisper_model
        CFG.tmp_dir.mkdir(parents=True, exist_ok=True)
        if is_file:
            need = int(x["file"].get("size") or 0) * CFG.disk_headroom
        else:
            # 音频是整段下载（见 transcribe.py 开头），按 160 kbps 的上限估体积
            need = int((x.get("duration") or x["hi"]) * transcribe.AUDIO_BPS_EST
                       * CFG.disk_headroom)
        free = shutil.disk_usage(CFG.tmp_dir).free
        if free < need:
            raise transcribe.TranscribeError(
                f"磁盘空间不足：音频约需 {streamer.human_size(need)}，"
                f"{CFG.tmp_dir} 只剩 {streamer.human_size(free)}。")

        lo, hi = x.get("lo", 0), x.get("hi", 0)     # 发来的文件下载后才知道
        done = [tuple(c) for c in x.get("cues") or []]
        start = lo
        secs = float(x.get("secs") or 0)
        t0: Optional[float] = None
        saving: list[asyncio.Task] = []
        last_save = time.monotonic()

        def snapshot() -> str:
            spent = secs + (time.monotonic() - t0 if t0 else 0)
            return json.dumps({**x, "cues": [list(c) for c in done], "secs": round(spent, 1)},
                              ensure_ascii=False)

        base = self._tr_base(job)
        phase = f"转写中（Whisper {model}）"

        def on_cue(c) -> None:
            nonlocal last_save
            done.append(c)
            self._tr_progress(job, phase, (c[1] - lo) / max(1, hi - lo))
            if time.monotonic() - last_save >= self.TR_CHECKPOINT:
                last_save = time.monotonic()
                saving.append(self._keep(db.update_task(job.task_id, extra=snapshot())))

        def dl_progress(d, t) -> None:
            stallguard.touch()
            self._tr_progress(job, "正在下载音频", d / t if t else 0,
                              f"{streamer.human_size(d)}/{streamer.human_size(t)}" if t else "")

        try:
            await self._say(job, "正在下载音频…")
            if is_file:
                audio = await self._tr_fetch_file(job, base.with_name(base.name + ".audio.part"),
                                                  dl_progress)
                lo, hi = transcribe.check_length(
                    await transcribe.probe_duration(audio), x["start"], x["end"],
                    CFG.transcribe_max_minutes, what_all="音频")
                x.update(lo=lo, hi=hi)
            else:
                audio = await transcribe.fetch_audio(
                    x["url"], base.with_name(base.name + ".audio"), dl_progress)
            await db.update_task(job.task_id, tmp_path=str(audio))
            start = done.pop()[0] if done else lo
            log.info("task=%s 音频 %s（%s），Whisper %s 从 %s 转到 %s%s", job.task_id,
                     audio.suffix, streamer.human_size(audio.stat().st_size), model,
                     transcribe.fmt_clock(start), transcribe.fmt_clock(hi),
                     f"（断点续转，已有 {len(done)} 句）" if done else "")
            job.last_edit = 0.0
            if start > lo:
                self._tr_progress(job, f"{phase}，从 {transcribe.fmt_clock(start)} 接着转",
                                  (start - lo) / max(1, hi - lo))
            else:
                await self._say(job, phase + "…")
            t0 = time.monotonic()
            await transcribe.run_whisper(audio, x["lang"], start, hi, on_cue,
                                         multi=bool(x.get("multi")))
        finally:
            transcribe.cleanup(base)
            if saving:
                await asyncio.gather(*saving, return_exceptions=True)
            x.update(json.loads(snapshot()))
            secs = x["secs"]
            await db.update_task(job.task_id, tmp_path=None, extra=json.dumps(x, ensure_ascii=False))

        cues = [tuple(c) for c in x["cues"]]
        if not cues:
            raise transcribe.TranscribeError("Whisper 没有识别出任何语音（这一段像是没有人声）。")
        log.info("task=%s Whisper %s 转写 %ss 音频用时 %.0fs", job.task_id, model, hi - lo, secs)
        multi = bool(x.get("multi"))
        name = (f"{transcribe.file_stem(x['title'], x['start'], hi)}.whisper-{model}"
                + (".multi" if multi else "") + ".srt")
        await self._tr_send(
            job, name, transcribe.to_srt(cues),
            f"🎧 Whisper {model} · {x['lang']} · 音频 {transcribe.fmt_clock(hi - lo)}"
            f" · 用时 {transcribe.fmt_clock(secs)}"
            + (f"\n🌐 多语：{transcribe.foreign_summary(cues)}" if multi else "")
            + self._tr_where(x))
        # 发出去了，断点用不着了，别让几百句字幕一直躺在库里
        x.pop("cues", None)
        await db.update_task(job.task_id, extra=json.dumps(x, ensure_ascii=False))
        await self._tr_done(job)
        f = x.get("file") or {}
        if f.get("relay_msg"):
            # 中转频道里那份音频只是给 user 账号下载用的，转完就删
            try:
                await self.bot.delete_message(f["relay"], f["relay_msg"])
            except Exception as e:  # noqa: BLE001
                log.info("task=%s 中转频道里的音频没删掉: %s", job.task_id, e)

    async def _tr_fetch_file(self, job: Job, path, on_progress) -> Any:
        """用 user 账号从中转频道下载发来的音频（没有 bot 的 20 MB 限制）。"""
        f = job.extra["file"]
        suid = acl.session_user(job.owner_id)
        client = await POOL.acquire(suid)
        async with POOL.using(suid):
            msg = await client.get_messages(f["relay"], ids=f["relay_msg"])
            if not msg or not msg.media:
                raise transcribe.TranscribeError("中转频道里的那份音频不见了，请重新发送文件。")
            await client.download_media(msg, file=str(path), progress_callback=on_progress)
        return path

    def _tr_progress(self, job: Job, phase: str, frac: float, detail: str = "") -> None:
        """转写的进度条，节流同 _progress。"""
        now = time.monotonic()
        if now - job.last_edit < CFG.progress_interval and frac < 1:
            return
        job.last_edit = now
        pct = max(0.0, min(1.0, frac)) * 100
        self._keep(self._say(
            job, f"{phase}\n{rich.bar(pct)} {pct:.0f}%" + (f" · {detail}" if detail else "")))

    async def _tr_send(self, job: Job, name: str, text: str, caption: str) -> None:
        """字幕文件先由 bot 发进中转频道，再照常复制给本人；带 fw 时从那儿转一份。

        不记 relay_ids：那是「只差投递」的标记，记了重启后会走错路。
        """
        from aiogram.types import BufferedInputFile
        relay = await acl.relay_channel_for(job.owner_id)
        m = await self.bot.send_document(
            relay, BufferedInputFile(text.encode("utf-8"), filename=name), caption=caption)
        await sender.deliver(self.bot, relay, [m.message_id],
                             job.request_chat_id, job.request_msg_id, False)
        if not job.forward_to:
            return
        try:
            suid = acl.session_user(job.owner_id)
            client = await POOL.acquire(suid)
            async with POOL.using(suid):
                await forward.send(client, job.forward_to, relay, [m.message_id])
        except Exception as e:  # noqa: BLE001
            log.warning("task=%s 字幕转发失败: %s", job.task_id, e)
            try:
                await self.bot.send_message(job.request_chat_id, f"⚠️ {name} 转发失败：{e}")
            except Exception:  # noqa: BLE001
                pass

    async def _tr_done(self, job: Job) -> None:
        await db.update_task(job.task_id, state="done", error=None)
        await db.bump_usage(job.owner_id, 0)
        await self._drop_status(job)

    # ------------------------------------------------------------ e-hentai 图库

    async def _eh_save(self, job: Job) -> None:
        await db.update_task(job.task_id, extra=json.dumps(job.extra, ensure_ascii=False))

    async def _run_eh(self, job: Job) -> None:
        """图库链接 → 图库频道：bot 发封面帖，user 账号在评论区发简介、相册、zip；
        本人收到复制过来的封面（带「浏览」按钮）和 zip。

        每一步做完都记进 tasks.extra：重试、重启时已经发出去的不再发，
        相册从没发的那组接着发；图片在临时目录里，下过的不重下。
        同一个图库以前发过（kv 里有记录）就直接复制，不再下载。
        """
        x = job.extra
        ref = ehentai.parse(x["url"])
        why = ehentai.unavailable(ref)
        if why:
            raise ehentai.EhError(why)
        if ehentai.GROUP is None:
            raise ehentai.EhError("图库频道的评论群还没确认：看启动日志里 EH_CHANNEL 的检查结果。")
        channel, group = CFG.eh_channel, ehentai.GROUP

        if "g" not in x and await self._eh_from_cache(job, ref):
            log.info("task=%s eh %s：以前发过，直接复制", job.task_id, ref.gid)
        if "g" in x:
            g = ehentai.Gallery.from_dict(x["g"])
        else:
            await self._say(job, "📖 正在读取图库信息…")
            async with ehentai.session() as http:
                g = await ehentai.fetch_gallery(http, ref)
            x["g"] = g.to_dict()
            await self._eh_save(job)

        work = ehentai.work_dir(job.task_id)
        files: list = []
        if not x.get("zip"):
            files = await self._eh_download(job, g, work)
            if "plan" not in x:
                kinds = await asyncio.to_thread(ehentai.page_kinds, work, files)
                x["plan"] = ehentai.plan_chunks(kinds)
                x["orig"] = all(f.orig for f in files)
                await self._eh_save(job)

        if not x.get("post"):
            from aiogram.types import FSInputFile
            cover = await asyncio.to_thread(ehentai.make_cover, work, files[0])
            # 不能带按钮：Telegram 不给带 inline 按钮的频道帖开评论区。
            # 评分、收藏写进说明；复制给本人时换成不带它们的说明，加上按钮
            m = await self.bot.send_photo(
                channel, FSInputFile(cover), caption=ehentai.caption_html(g, stats=True),
                parse_mode="HTML")
            x["post"] = m.message_id
            await self._eh_save(job)

        if not x.get("zip"):
            suid = acl.session_user(job.owner_id)
            client = await POOL.acquire(suid)
            async with POOL.using(suid):
                peer, top = await ehentai.thread_of(client, channel, x["post"])
                if not x.get("intro"):
                    m = await client.send_message(peer, ehentai.intro_html(g), parse_mode="html",
                                                  reply_to=top, link_preview=False)
                    x["intro"] = m.id
                    await self._eh_save(job)
            # 封面先给本人：评论区里的图边发边能看
            if not x.get("card"):
                x["card"] = await self._eh_card(job.request_chat_id, g, x, job.request_msg_id)
                await self._eh_save(job)
            await self._eh_albums(job, g, work, files, client, suid, peer, top)
            x["zip"] = await self._eh_zip(job, g, work, files, client, suid, peer, top)
            await self._eh_save(job)
            await db.kv_set(ehentai.cache_key(g.gid), ehentai.cache_value(g, x))

        if not x.get("card"):
            x["card"] = await self._eh_card(job.request_chat_id, g, x, job.request_msg_id)
            await self._eh_save(job)
        if not x.get("zip_sent"):
            from aiogram.types import ReplyParameters
            for mid in x["zip"]:
                await self.bot.copy_message(
                    job.request_chat_id, group, mid,
                    reply_parameters=ReplyParameters(message_id=x["card"],
                                                     allow_sending_without_reply=True))
            x["zip_sent"] = True
            await self._eh_save(job)
        ehentai.drop_work(job.task_id)

        ok = True
        if job.forward_to and not x.get("fw_done"):
            ok = await self._eh_forward(job, g)
            x["fw_done"] = True
            await self._eh_save(job)

        total = sum(f.size for f in files)
        await db.update_task(job.task_id, state="done", error=None, bytes_moved=total)
        await db.bump_usage(job.owner_id, total)
        if ok:
            await self._drop_status(job)

    async def _eh_from_cache(self, job: Job, ref: "ehentai.Ref") -> bool:
        """以前发过的图库：把封面和 zip 从图库频道 / 评论群复制给本人。

        频道里的帖子被删了（复制失败）就忘掉记录，返回 False 照常从头做。
        以前是缩小图、现在填了 EH_COOKIE 的也从头做（这次能拿原图）。
        """
        raw = await db.kv_get(ehentai.cache_key(ref.gid))
        if not raw:
            return False
        c = json.loads(raw)
        if CFG.eh_cookie and not c.get("orig"):
            return False
        g = ehentai.Gallery.from_dict(c["g"])
        from aiogram.types import ReplyParameters
        card = None
        try:
            card = await self._eh_card(job.request_chat_id, g, c, job.request_msg_id)
            for mid in c["zip"]:
                await self.bot.copy_message(
                    job.request_chat_id, ehentai.GROUP, mid,
                    reply_parameters=ReplyParameters(message_id=card,
                                                     allow_sending_without_reply=True))
        except TelegramBadRequest as e:
            log.info("task=%s eh %s：以前的帖子不在了（%s），重新做", job.task_id, ref.gid, e)
            if card is not None:
                try:
                    await self.bot.delete_message(job.request_chat_id, card)
                except Exception:  # noqa: BLE001
                    pass
            await db.kv_set(ehentai.cache_key(ref.gid), None)
            return False
        job.extra.update(g=c["g"], post=c["post"], intro=c["intro"], zip=c["zip"],
                         orig=c.get("orig"), card=card, zip_sent=True)
        await self._eh_save(job)
        return True

    async def _eh_download(self, job: Job, g: "ehentai.Gallery", work) -> list:
        ehentai.check_disk(g, work)
        want = "原图" if CFG.eh_cookie else "图片"
        log.info("task=%s eh %s：%d 页 · %s · %s", job.task_id, g.gid, g.length,
                 g.file_size, "原图" if CFG.eh_cookie else "未配置 EH_COOKIE，只有缩小图")

        def prog(done: int, total: int, nbytes: int) -> None:
            self._tr_progress(job, f"⬇️ 下载{want} {done}/{total}", done / total,
                              streamer.human_size(nbytes))

        async with ehentai.session() as http:
            return await ehentai.download_all(http, g, work, prog)

    async def _eh_card(self, chat: int, g: "ehentai.Gallery", rec: dict,
                       reply_to: Optional[int]) -> int:
        """把图库频道里的封面帖复制给本人：说明里的评分收藏换成按钮，
        多一个直达评论区的「浏览」按钮。"""
        from aiogram.types import ReplyParameters
        browse = ehentai.browse_url(CFG.eh_channel, rec["post"], rec["intro"])
        m = await self.bot.copy_message(
            chat, CFG.eh_channel, rec["post"], caption=ehentai.caption_html(g),
            parse_mode="HTML", reply_markup=ehentai.keyboard(g, browse),
            reply_parameters=(ReplyParameters(message_id=reply_to,
                                              allow_sending_without_reply=True)
                              if reply_to else None))
        return m.message_id

    async def _eh_albums(self, job: Job, g: "ehentai.Gallery", work, files: list,
                         client, suid: int, peer, top: int) -> None:
        """按 plan 一组一组发进评论区，每发完一组记一次，断了从下一组接着发。"""
        x = job.extra
        plan = x["plan"]
        total = len(files)
        for i in range(x.get("sent", 0), len(plan)):
            kind, first, last = plan[i]
            self._tr_progress(job, f"🖼 发布图片 {last}/{total}", last / total)
            paths = await asyncio.to_thread(ehentai.chunk_files, work, files, kind, first, last)
            cap = ehentai.chunk_caption(kind, first, last, total)
            async with POOL.using(suid):
                if len(paths) == 1:
                    await client.send_file(peer, str(paths[0]), caption=cap, reply_to=top,
                                           force_document=kind == "file")
                else:
                    await client.send_file(peer, [str(p) for p in paths],
                                           caption=[cap] + [""] * (len(paths) - 1),
                                           reply_to=top, force_document=kind == "file")
            stallguard.touch()
            x["sent"] = i + 1
            await self._eh_save(job)
            await asyncio.sleep(EH_ALBUM_GAP)

    async def _eh_zip(self, job: Job, g: "ehentai.Gallery", work, files: list,
                      client, suid: int, peer, top: int) -> list[int]:
        """打包（超过 MAX_UPLOAD_SIZE 分卷），由 user 账号发进评论区，返回评论群里的消息 id。

        user 账号没有 bot 的 50 MB 上传上限；之后照常由 bot 复制给本人。
        """
        from telethon.tl.types import DocumentAttributeFilename
        vols = ehentai.total_volumes(files)
        ids: list[int] = []
        for i, vol in enumerate(vols, 1):
            path = CFG.tmp_dir / f"a{job.task_id}_eh{i}.zip.part"
            tag = f"（第 {i}/{len(vols)} 卷）" if len(vols) > 1 else ""
            async with streamer.disk_slot(sum(f.size for f in vol)):
                await db.update_task(job.task_id, tmp_path=str(path))
                try:
                    await self._say(job, f"🗜 正在打包 {len(vol)} 张图{tag}…")
                    await asyncio.to_thread(ehentai.write_zip, work, vol, path)
                    start = time.monotonic()

                    def up(done: int, total: int, i=i) -> None:
                        stallguard.touch()
                        self._progress(job, "⬆️ 上传压缩包", done, total,
                                       time.monotonic() - start, i, len(vols))

                    async with POOL.using(suid):
                        msg = await client.send_file(
                            peer, str(path), force_document=True, reply_to=top,
                            caption=ehentai.zip_caption(g, vol, i, len(vols)),
                            parse_mode="html", mime_type="application/zip",
                            attributes=[DocumentAttributeFilename(
                                ehentai.volume_name(g, i, len(vols)))],
                            part_size_kb=512, progress_callback=up)
                    ids.append(msg.id)
                finally:
                    path.unlink(missing_ok=True)
                    await db.update_task(job.task_id, tmp_path=None)
        return ids

    async def _eh_forward(self, job: Job, g: "ehentai.Gallery") -> bool:
        """fw：去向的读者进不了图库频道，所以只给封面和 zip，不带「浏览」按钮。

        bot 能在去向频道发帖就由 bot 复制（带评分、收藏按钮）；否则由 user 账号
        引用同一张封面图另发一条（评分、收藏写进说明），zip 隐藏来源转过去。
        内容已经送到本人手里，失败只提示。
        """
        x = job.extra
        try:
            target = await self._bot_post_target(job.forward_to)
            if target is not None:
                await self.bot.copy_message(target, CFG.eh_channel, x["post"],
                                            caption=ehentai.caption_html(g), parse_mode="HTML",
                                            reply_markup=ehentai.keyboard(g))
                for mid in x["zip"]:
                    await self.bot.copy_message(target, ehentai.GROUP, mid)
            else:
                suid = acl.session_user(job.owner_id)
                client = await POOL.acquire(suid)
                async with POOL.using(suid):
                    entity = await forward.resolve(client, job.forward_to)
                    src = await client.get_messages(CFG.eh_channel, ids=x["post"])
                    if src is None or not src.media:
                        raise forward.ForwardError("图库频道里的封面帖不见了")
                    await client.send_file(entity, src.media, parse_mode="html",
                                           caption=ehentai.caption_html(g, stats=True))
                    await forward.send(client, job.forward_to, ehentai.GROUP, x["zip"])
        except Exception as e:  # noqa: BLE001
            log.warning("task=%s 图库转发失败: %s", job.task_id, e)
            await self._say(job, f"⚠️ 转发失败：{e}")
            return False
        return True

    # ------------------------------------------------------------ 收尾

    async def _run_tweet(self, job: Job, lane: str) -> None:
        """推文。

        auto 模式：先问 Telegram 预览里有没有媒体，齐全就发预览，
                   缺了（长视频、敏感内容、超时等）就改发原始媒体。
        快通道：预览或 URL 直发，由 Telegram 服务器去拉，本机零流量。
        慢通道：URL 直发被拒（太大 / 拉不到）时回退到这里，
                 由本机下载、user 账号上传到中转频道，不受大小限制。
        """
        links = tweet.find_links(job.link)
        if len(links) > 1:
            await self._run_tweet_batch(job, lane, links)
            return

        ref = tweet.parse(job.link)
        tw = job.tweet or await tweet.fetch(ref)
        job.tweet = tw
        if job.extra is None or job.extra.get("kind") != "tweet":
            job.extra = tweet.plan(tw, mode=job.prefs.tweet_mode,
                                   show=job.prefs.tweet_show(),
                                   ui=job.prefs.ui(), layout=job.prefs.card_layout)

        if lane == "fast" and job.extra["mode"] == "preview" \
                and job.prefs.tweet_mode == "auto" and not job.extra.get("checked"):
            await self._check_preview(job, tw)
        await self._send_tweet_media(job, lane)

    async def _forward(self, job: Job, from_peer: int, ids: list[int]) -> None:
        """用 user 账号把中转频道里的消息转到去向，隐藏来源。

        内容已经送到用户手里了，所以转发失败只报错，不让整个任务失败。
        """
        try:
            suid = acl.session_user(job.owner_id)
            client = await POOL.acquire(suid)
            async with POOL.using(suid):
                await forward.send(client, job.forward_to, from_peer, ids)
        except Exception as e:  # noqa: BLE001
            log.warning("task=%s 转发失败: %s", job.task_id, e)
            await self._say(job, f"⚠️ 转发失败：{e}")
            return
        await self._drop_status(job)

    @staticmethod
    def _no_fw(job: Job) -> str:
        return (f"分组没能保住，为免 {job.forward_to} 里出现零散消息，这次没有转发。"
                f"你收到的这份可以检查后手动转发。")

    async def _forward_from_relay(self, job: Job) -> None:
        if job.relay_chat_id and job.relay_ids:
            await self._forward(job, job.relay_chat_id, job.relay_ids)
        else:
            await self._say(job, "⚠️ 转发失败：中转频道里没有可转发的消息。")

    BOT_POST_TTL = 600      # 「bot 能不能在去向发帖」的结果缓存多久（秒）

    async def _bot_post_target(self, target: str) -> Optional[int]:
        """bot 能直接在这个 fw 去向发帖时返回它的 chat id，否则 None。

        只认频道：频道帖子的作者显示频道本身，看不出 bot（频道关掉「消息署名」）。
        群里 bot 发的消息会直接显示成 bot，所以群一律不走这条路。
        结果缓存一会儿，免得每次 fw 都查两次接口；查不到当作不能发。
        """
        now = time.monotonic()
        hit = self._bot_post.get(target)
        if hit and now - hit[1] < self.BOT_POST_TTL:
            return hit[0]
        chat_id = None
        try:
            chat = await self.bot.get_chat(
                int(target) if target.lstrip("-").isdigit() else target)
            if chat.type == "channel":
                mem = await self.bot.get_chat_member(chat.id, self.bot.id)
                if mem.status == "creator" or (
                        mem.status == "administrator"
                        and getattr(mem, "can_post_messages", False)):
                    chat_id = chat.id
        except Exception as e:  # noqa: BLE001
            log.debug("bot 查不到 fw 去向 %s，交给 user 账号: %s", target, e)
        self._bot_post[target] = (chat_id, now)
        return chat_id

    async def _bot_forward_tweet(self, job: Job, relayed: bool) -> bool:
        """按钮卡片样式下，bot 能在去向频道发帖就直接发一份和本人一样的。

        user 账号的隐藏来源转发会丢掉 inline 按钮，富文本卡片又隐藏不了来源，
        所以要新样式只能由 bot 自己发。返回 False 表示这条路不适用（经典样式、
        bot 不是去向频道的发帖管理员、或直发在送达任何东西之前就被拒），
        调用方照旧走 user 账号转发经典样式。
        relayed：慢通道，媒体已在中转频道，从那儿复制；否则按 URL 再发一次。
        """
        if not job.extra or job.extra.get("kind") != "tweet" or not job.extra.get("ui"):
            return False
        target = await self._bot_post_target(job.forward_to)
        if target is None:
            return False
        try:
            if relayed:
                await sender.deliver_tweet(self.bot, job.relay_chat_id,
                                           job.relay_ids or [], job.extra, target, None)
            else:
                await sender.send_tweet_direct(self.bot, job.tweet, job.extra,
                                               target, None)
        except sender.UrlRejected as e:
            log.info("task=%s bot 直发去向被拒，改由 user 账号转发: %s", job.task_id, e)
            return False
        except Exception as e:  # noqa: BLE001
            log.warning("task=%s bot 发到去向失败: %s", job.task_id, e)
            await self._say(job, f"⚠️ 转发失败：{e}")
            return True
        log.info("task=%s 已由 bot 直接发到 %s（按钮卡片样式）",
                 job.task_id, job.forward_to)
        await self._drop_status(job)
        return True

    async def _forward_tweet(self, job: Job) -> None:
        """带 fw 时，由 user 账号把消息生成在中转频道里，再从那儿转出去。

        bot 发的东西转不了（那会露出 bot），所以这条路不经过 bot。
        按钮卡片样式且 bot 能在去向频道发帖时不走这里，见 _bot_forward_tweet。
        媒体优先把 URL 交给 Telegram 自己拉，本机零流量；拉不动才下载上传。
        """
        tw, extra = job.tweet, job.extra
        suid = acl.session_user(job.owner_id)
        relay_ch = await acl.relay_channel_for(job.owner_id)

        async def register_tmp(path: Optional[str]) -> None:
            await db.update_task(job.task_id, tmp_path=path)

        try:
            client = await POOL.acquire(suid)
            async with POOL.using(suid):
                if extra["mode"] in ("text", "preview"):
                    ids = await streamer.send_text_message(
                        client, relay_ch, extra["html"],
                        extra["preview_url"] if extra["mode"] == "preview" else None)
                else:
                    cap = extra["html"] if extra.get("caption") else None
                    try:
                        ids = await streamer.send_external_media(
                            client, tw.media, relay_ch, cap)
                    except Exception as e:  # noqa: BLE001
                        log.info("task=%s Telegram 拉不动，改为本机中转: %s",
                                 job.task_id, e)
                        ids, _, split = await streamer.relay_web_media(
                            client, tw.media, relay_ch, caption_html=cap,
                            task_id=job.task_id, register_tmp=register_tmp)
                        if split:
                            log.info("task=%s 转发副本没能成组，不转发", job.task_id)
                            await self._say(job, "⚠️ " + self._no_fw(job))
                            return
                    if extra["mode"] == "media_long":
                        ids += await streamer.send_text_message(
                            client, relay_ch, extra["html"])
        except Exception as e:  # noqa: BLE001
            log.warning("task=%s 转发前的副本制作失败: %s", job.task_id, e)
            await self._say(job, f"⚠️ 转发失败：{e}")
            return

        await self._forward(job, relay_ch, sorted(ids))

    async def _send_tweet_media(self, job: Job, lane: str) -> None:
        """推文的发送环节。单条和合并共用。"""
        tw = job.tweet
        if lane == "fast":
            if job.extra["mode"] in ("media", "media_long"):
                # 大小未知的先 HEAD 一下，超限的直接走中转，
                # 不去触发一次可预见的「URL 直发被拒」
                await tweet.fill_sizes(tw)
            reason = tweet.needs_relay(tw, job.extra)
            if reason is None:
                try:
                    await sender.send_tweet_direct(
                        self.bot, tw, job.extra,
                        job.request_chat_id, job.request_msg_id)
                except sender.UrlRejected as e:
                    reason = "Telegram 拒绝直接拉取"
                    log.info("task=%s URL 直发被拒，回退中转: %s", job.task_id, e)
                else:
                    await db.update_task(job.task_id, state="done", error=None,
                                         extra=json.dumps(job.extra))
                    await db.bump_usage(job.owner_id, 0)
                    if job.forward_to:
                        if not await self._bot_forward_tweet(job, relayed=False):
                            await self._forward_tweet(job)
                    else:
                        await self._drop_status(job)
                    if skip := _skip_note(job.extra):
                        await self._say(job, "⚠️ " + skip)
                    return

            job.lane = "slow"
            await db.update_task(job.task_id, lane="slow", state="pending",
                                 extra=json.dumps(job.extra))
            await self._say(job, f"{reason}，改为服务器中转…")
            await self.slow.put(job)
            return

        # ---------- 慢通道：服务器中转 ----------
        if not tw.media or job.extra["mode"] == "preview":
            await self._deliver(job)
            return

        n = len(tw.media)
        await self._say(job, f"正在中转 {n} 个媒体…" if n > 1 else "正在中转媒体…")

        async def register_tmp(path: Optional[str]) -> None:
            await db.update_task(job.task_id, tmp_path=path)

        suid = acl.session_user(job.owner_id)
        client = await POOL.acquire(suid)
        relay_ch = await acl.relay_channel_for(job.owner_id)
        async with POOL.using(suid):
            ids, nbytes, note = await streamer.relay_web_media(
                client, tw.media, relay_ch,
                caption_html=job.extra["html"] if job.extra.get("caption") else None,
                on_progress=lambda *a: self._progress(job, *a),
                task_id=job.task_id, register_tmp=register_tmp,
            )
        if note:
            job.extra["split"] = True      # 相册被拆开了，投递也逐条，且不 fw
        res = fetcher.Relayed(ids, len(ids) > 1 and not note, "B", nbytes, note,
                              split=bool(note))
        await self._finish(job, res)

    async def _run_tweet_batch(self, job: Job, lane: str,
                               links: list[str]) -> None:
        """一次发来的多条推文，尽量拼成一条消息。

        逐条按原有逻辑取数据，只在组装层合并。取不到的跳过并在末尾说明。
        媒体超过一个相册（10 个）就切一刀，剩下的重新入队：还是多条继续合并，
        只剩一条就走单条的 auto 流程。
        """
        if job.tweet is None:
            await self._say(job, f"正在获取 {len(links)} 条帖子…")
            pairs, failed = [], []
            for link in links:
                try:
                    pairs.append((link, await tweet.fetch(tweet.parse(link))))
                except tweet.TweetError as e:
                    failed.append([link, str(e)])
                    log.info("task=%s 跳过 %s：%s", job.task_id, link, e)
                except Exception as e:  # noqa: BLE001
                    failed.append([link, f"{type(e).__name__}: {e}"])
                    log.warning("task=%s 跳过 %s：%s", job.task_id, link, e)

            if not pairs:
                raise tweet.TweetError(
                    f"{len(failed)} 条帖子全部取不到：\n" + _fail_lines(failed))

            take, rest = tweet.split_batch(pairs)
            rest_done = bool((job.extra or {}).get("rest_done"))
            if rest and not rest_done:
                # 剩下的另起一个任务：多条继续合并，单条走 auto。
                # 提交过就记进库里：推文数据不落库，重启后会从头取一遍、再切一次，
                # 不记的话剩下那部分会被重复提交，用户收到两份
                await self.submit(job.owner_id, " ".join(l for l, _ in rest),
                                  job.request_chat_id, job.request_msg_id,
                                  forward_to=job.forward_to)
                rest_done = True
                job.extra = {**(job.extra or {}), "rest_done": True}
                await db.update_task(job.task_id, extra=json.dumps(job.extra))

            job.extra, media = tweet.plan_batch([t for _, t in take],
                                                show=job.prefs.tweet_show(),
                                                ui=job.prefs.ui(),
                                                layout=job.prefs.card_layout)
            if rest_done:
                job.extra = {**job.extra, "rest_done": True}
            if failed:
                # 只告诉本人，不进内容：内容可能被 fw 到频道
                job.extra = {**job.extra, "failed": failed,
                             "sent": len(take) + len(rest)}
            job.tweet = tweet.Tweet(
                id=take[0][1].id, name="", screen_name="", text="", media=media)

        await self._send_tweet_media(job, lane)

    async def _run_grab_batch(self, job: Job) -> None:
        """组装：逐条照常搬进中转频道，再在服务端组成相册。

        来源可以是抓取挑出来的多条，也可以是一条消息里贴的多个 t.me 链接。

        每搬完一条就把它在中转频道里的 id 记进库里。中途失败重试时，
        已经搬好的直接跳过 —— 受保护的大文件不会被重新下载上传。
        """
        # 同一个对话里按消息 id 从旧到新排；不同对话保持写的先后
        links = batch_links(job.link)
        first = {}
        for l in links:
            r = parse_link(l)
            first.setdefault(r.direct_peer or r.channel_id or r.username, len(first))
        links.sort(key=lambda l: (first[(r := parse_link(l)).direct_peer or r.channel_id or r.username],
                                  r.comment_id or r.msg_id))
        extra = job.extra if (job.extra or {}).get("kind") == "grab_batch" else {}
        done: dict[str, list[int]] = dict(extra.get("done", {}))
        moved = int(extra.get("bytes", 0))
        job.extra = {"kind": "grab_batch", "done": done, "bytes": moved}

        suid = acl.session_user(job.owner_id)
        client = await POOL.acquire(suid)
        relay_ch = await acl.relay_channel_for(job.owner_id)

        async def register_tmp(path: Optional[str]) -> None:
            await db.update_task(job.task_id, tmp_path=path)

        skipped = 0
        for i, link in enumerate(links, 1):
            if link in done:
                skipped += 0 if done[link] else 1
                continue
            await self._say(job, f"正在搬运 {i}/{len(links)}…")
            stallguard.touch()                # 新的一条开始了，算一次进展
            try:
                async with POOL.using(suid):
                    res = await fetcher.relay(
                        client, parse_link(link), relay_ch,
                        on_progress=lambda *a: self._progress(job, *a),
                        task_id=job.task_id, register_tmp=register_tmp,
                        keep_spoiler=job.prefs.keep_spoiler)
            except fetcher.FetchError as e:
                log.info("task=%s 跳过 %s：%s", job.task_id, link, e)
                done[link] = []
                skipped += 1
            else:
                done[link] = list(res.message_ids)
                moved += res.bytes_moved
            job.extra = {"kind": "grab_batch", "done": done, "bytes": moved}
            await db.update_task(job.task_id, extra=json.dumps(job.extra))

        if not any(done.get(link) for link in links):
            raise fetcher.FetchError(f"{len(links)} 条全部取不到。")

        await self._say(job, "正在组装…")
        async with POOL.using(suid):
            units = await self._grab_units(client, links, done)
            final, note = await assemble.compose(
                client, relay_ch, units, show=job.prefs.tg_show())
        split = note == assemble.SPLIT_NOTE
        if skipped:
            note = f"{note} 其中 {skipped} 条取不到。".strip()

        await self._finish(job, fetcher.Relayed(
            final, len(final) > 1, "B", moved, note, split=split))

    @staticmethod
    async def _grab_units(client: Any, links: list[str],
                          done: dict) -> list:
        """每条结果配上来源名称和用户名，汇总说明文字要用。

        查不到来源（比如重启后实体缓存没了）就用 id 当名称、不带标签，
        不影响组装本身。
        """
        from telethon import utils as tl_utils
        meta: dict[str, tuple[str, str, str]] = {}
        units = []
        for link in links:
            ids = done.get(link) or []
            if not ids:
                continue
            ref = parse_link(link)
            raw = (ref.direct_peer or (str(ref.peer_id) if ref.is_private else None)
                   or ref.username or "")
            if raw not in meta:
                try:
                    ent = await fetcher.resolve_entity(client, ref)
                    key = str(tl_utils.get_peer_id(ent))
                    name = tl_utils.get_display_name(ent) or raw
                    uname = getattr(ent, "username", None)
                    if not uname and getattr(ent, "usernames", None):
                        uname = ent.usernames[0].username
                except Exception as e:  # noqa: BLE001
                    log.debug("查来源 %s 失败: %s", raw, e)
                    key, name, uname = raw, raw, None
                meta[raw] = (key, name, tweet.to_hashtag(uname) if uname else "")
            key, name, tag = meta[raw]
            units.append(assemble.Unit(key=key, name=name, tag=tag, ids=list(ids)))
        return units

    async def _check_preview(self, job: Job, tw: Any) -> None:
        """auto 模式：发送前确认预览里带齐了媒体，不齐就改成发原始媒体。

        检查本身失败（session 失效、网络问题）时维持预览——至少文字能送到。
        """
        why = tweet.prejudge_preview(tw)
        verdict = "missing" if why else None

        if verdict is None:
            try:
                client = await POOL.acquire(acl.session_user(job.owner_id))
                verdict = await tweet.probe_preview(
                    client, tw,
                    on_pending=lambda: self._say(job, "等待预览生成…"))
                if verdict == "missing":
                    why = "预览缺少媒体"
            except Exception as e:  # noqa: BLE001
                log.warning("task=%s 预览检查失败，按预览发送: %s", job.task_id, e)
                verdict = "ok"

        job.extra["checked"] = True
        if verdict == "missing":
            log.info("task=%s %s，改发原始媒体", job.task_id, why)
            job.extra = {**tweet.plan(tw, mode="media", show=job.prefs.tweet_show(),
                                     ui=job.prefs.ui(), layout=job.prefs.card_layout),
                         "checked": True}
            await self._say(job, f"{why}，改为发送原始媒体…")

    async def _finish(self, job: Job, res: fetcher.Relayed) -> None:
        """搬运完成。先把结果落库，再投递。

        两步分开的意义：投递失败时 relay_ids 已经存下来了，重试不会
        把几百 MB 重新下载上传一遍。
        """
        relay_ch = await acl.relay_channel_for(job.owner_id)
        job.relay_chat_id = relay_ch
        job.relay_ids = res.message_ids
        job.relay_is_album = res.is_album
        if res.split:
            # 记进 extra 跟着任务落库：重启后重投递时也知道不该 fw
            job.extra = {**(job.extra or {}), "split": True}

        await db.update_task(
            job.task_id, state="relayed", tmp_path=None,
            bytes_moved=res.bytes_moved, error=None,
            relay_chat_id=relay_ch,
            relay_ids=json.dumps(res.message_ids),
            relay_is_album=1 if res.is_album else 0,
            extra=json.dumps(job.extra) if job.extra else None,
        )
        await self._deliver(job, note=res.note)

    async def _deliver(self, job: Job, note: str = "") -> None:
        """把结果送给用户。可独立重跑。

        带 fw 时，这一步照常执行 —— 你该收到的一份不会少 ——
        之后再额外转发一份到去向。
        """
        if job.extra and job.extra.get("kind") == "tweet":
            await sender.deliver_tweet(
                self.bot, job.relay_chat_id, job.relay_ids, job.extra,
                job.request_chat_id, job.request_msg_id,
            )
        else:
            await sender.deliver(
                self.bot, job.relay_chat_id, job.relay_ids,
                job.request_chat_id, job.request_msg_id, job.relay_is_album,
            )
        row = await db.get_task(job.task_id)
        moved = row["bytes_moved"] if row else 0
        await db.update_task(job.task_id, state="done", error=None)
        await db.bump_usage(job.owner_id, moved)

        if job.forward_to:
            if (job.extra or {}).get("split"):
                note = " ".join(x for x in (note, self._no_fw(job)) if x)
            elif not await self._bot_forward_tweet(job, relayed=True):
                await self._forward_from_relay(job)

        if skip := _skip_note(job.extra):
            note = "\n\n".join(x for x in (note, skip) if x)
        if note:
            await self._say(job, "⚠️ " + note)
        elif not job.forward_to:
            await self._drop_status(job)

    async def _fail(self, job: Job, reason: str) -> None:
        log.warning("task=%s 失败：%s", job.task_id, reason[:300])
        if (job.extra or {}).get("kind") == "eh":
            ehentai.drop_work(job.task_id)      # 不会再重试了，下好的图不留
        await db.update_task(job.task_id, state="failed", error=reason[:500])
        await self._say(job, f"❌ {reason}")

    async def _retry_or_fail(self, job: Job, lane: str, err: Exception) -> None:
        job.attempts += 1
        await db.update_task(job.task_id, attempts=job.attempts)
        if job.attempts >= CFG.max_retries:
            await self._fail(job, f"重试 {job.attempts} 次仍失败：{err}")
            return
        delay = min(2 ** job.attempts, 30)
        why = f"⚠️ {err}。" if isinstance(err, stallguard.Stalled) else "出错，"
        await self._say(job, f"{why}{delay}s 后第 {job.attempts + 1} 次重试…")
        await db.update_task(job.task_id, state="pending")
        self._requeue_later(job, lane, delay)

    async def _flood(self, job: Job, lane: str, seconds: int) -> None:
        """Telegram 明确告诉了等多久，就精确等多久，不做盲目退避。"""
        job.floods += 1
        log.warning("FloodWait %ss task=%s（第 %d 次）", seconds, job.task_id, job.floods)
        if job.floods > FLOOD_MAX:
            await self._fail(job, f"连续 {FLOOD_MAX} 次触发 Telegram 限流"
                                  f"（最后一次要求等待 {seconds}s），已放弃，稍后重发链接即可。")
            return
        await self._say(job, f"触发 Telegram 限流，等待 {seconds}s 后继续…")
        await db.update_task(job.task_id, state="pending")
        self._requeue_later(job, lane, seconds + 1)

    # ------------------------------------------------------------ 状态消息

    async def _say(self, job: Job, text: str) -> Optional[int]:
        """创建或原地更新状态消息。内容没变就不发请求。

        同一个任务的更新排队依次发出：进度条是在后台发的，不排队的话可能比随后的
        「❌ 失败」晚到，把它盖掉。排队期间来了更新的内容，这一条就不发了，由新的发。
        被限流就等完再发，不然最后一句（失败原因）会丢。
        """
        if text == job.last_text:
            return job.status_msg_id
        job.last_text = text
        async with job.say_lock:
            for _ in range(3):
                if job.last_text != text:
                    break
                try:
                    if job.status_msg_id is None:
                        from aiogram.types import ReplyParameters
                        m = await self.bot.send_message(
                            job.request_chat_id, text,
                            reply_parameters=ReplyParameters(
                                message_id=job.request_msg_id),
                        )
                        job.status_msg_id = m.message_id
                    else:
                        await self.bot.edit_message_text(
                            text, chat_id=job.request_chat_id,
                            message_id=job.status_msg_id)
                    break
                except TelegramBadRequest:
                    break         # 消息被用户删了，或内容未变，忽略
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                except Exception as e:  # noqa: BLE001
                    log.debug("状态消息更新失败: %s", e)
                    break
        return job.status_msg_id

    async def _drop_status(self, job: Job) -> None:
        if job.status_msg_id is None:
            return
        try:
            await self.bot.delete_message(job.request_chat_id, job.status_msg_id)
        except Exception:  # noqa: BLE001
            pass
        job.status_msg_id = None

    def _progress(self, job: Job, phase: str, done: int, total: int,
                  elapsed: float, idx: int = 1, n: int = 1) -> None:
        """由传输层同步调用，这里节流后异步发出去。"""
        now = time.monotonic()
        if now - job.last_edit < CFG.progress_interval and done < total:
            return
        job.last_edit = now
        pct = (done / total * 100) if total else 0
        speed = done / elapsed if elapsed > 0 else 0
        eta = (total - done) / speed if speed > 0 else 0
        head = f"[{idx}/{n}] " if n > 1 else ""
        text = (f"{head}{phase}\n{rich.bar(pct)} {pct:.0f}% · "
                f"{streamer.human_size(done)}/{streamer.human_size(total)} · "
                f"{streamer.human_size(int(speed))}/s · 剩余 {_dur(eta)}")
        self._keep(self._say(job, text))


def _fail_lines(failed: list) -> str:
    return "\n".join(f"• {link}\n  {why}" for link, why in failed)


def _skip_note(extra: Optional[dict]) -> str:
    """合并推文里有几条没取到时，发给本人的说明（带链接和原因）。

    这段话不进发出去的内容，fw 到频道的那份只有取到的那几条。
    """
    failed = (extra or {}).get("failed")
    if not failed:
        return ""
    return (f"其中 {len(failed)} 条没取到，已发出其余 {extra.get('sent', '')} 条：\n"
            + _fail_lines(failed))


def _dur(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
