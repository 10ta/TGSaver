"""富文本消息（Bot API 10.x Rich Messages）：/help 折叠、/status 表格。

内容还是原来那份纯文本（bot 默认 HTML 解析模式下的写法），这里只做转换，
不用维护两份。富文本发不出去（旧接口、HTML 被拒）一律退回纯文本，
调用方不用管失败。推文卡片在 tweet.card_html，不在这里。
"""
from __future__ import annotations

import logging
import re

from aiogram.types import InputRichMessage, Message, ReplyParameters

log = logging.getLogger("rich")

_HEAD = re.compile(r"^<b>([^<]+)</b>$")          # 整行只有粗体 = 小节标题
_ROW = re.compile(r"^<b>([^<]+)</b>[\s　]+(.+)$")  # 「<b>凭据</b>　正常」


def _paras(lines: list[str]) -> str:
    """一行一个段落：富文本 HTML 没有 <br>。行里已有的 <b> <code> 原样保留。"""
    return "".join(f"<p>{x}</p>" for x in lines if x.strip())


def fold_sections(text: str) -> str:
    """把「整行粗体」开头的每一节变成折叠块，第一节默认展开。

    第一个标题之前的内容（开场白）原样放在最上面。
    """
    intro: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line in text.split("\n"):
        m = _HEAD.match(line.strip())
        if m:
            sections.append((m.group(1), []))
        elif sections:
            sections[-1][1].append(line)
        else:
            intro.append(line)
    out = _paras(intro)
    for i, (title, body) in enumerate(sections):
        out += (f"<details{' open' if i == 0 else ''}><summary>{title}</summary>"
                f"{_paras(body)}</details>")
    return out


def table(title: str, lines: list[str]) -> str:
    """「<b>名</b>　值」一行一格的两列表格；空行分组，别的行原样成段。"""
    out = f"<h3>{title}</h3>"
    rows: list[str] = []

    def flush():
        nonlocal out, rows
        if rows:
            out += "<table>" + "".join(rows) + "</table>"
            rows = []

    for line in lines:
        m = _ROW.match(line.strip())
        if m:
            rows.append(f"<tr><td><b>{m.group(1)}</b></td><td>{m.group(2)}</td></tr>")
        else:
            flush()
            out += _paras([line])
    flush()
    return out


async def reply(m: Message, rich_html: str, fallback: str) -> None:
    """回一条富文本，失败就回原来的纯文本。"""
    try:
        await m.bot.send_rich_message(
            m.chat.id, InputRichMessage(html=rich_html),
            reply_parameters=ReplyParameters(message_id=m.message_id,
                                             allow_sending_without_reply=True))
        return
    except Exception as e:  # noqa: BLE001
        log.info("富文本发送失败，改发纯文本: %s", e)
    await m.reply(fallback)


def bar(pct: float, width: int = 10) -> str:
    """进度条字符画：▰▰▰▱▱▱▱▱▱▱"""
    n = max(0, min(width, round(pct / 100 * width)))
    return "▰" * n + "▱" * (width - n)
