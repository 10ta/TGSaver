"""bot 侧投递：把中转频道里的消息 copy 给用户。

copyMessage / copyMessages 是服务端引用操作，不算 bot 上传，
所以完全不受 Bot API 那个 50MB 上传上限的约束。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAnimation,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichBlockAnimation,
    InputRichBlockBlockQuotation,
    InputRichBlockButtons,
    InputRichBlockCollage,
    InputRichBlockDetails,
    InputRichBlockDivider,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockVideo,
    InputRichMessage,
    LinkPreviewOptions,
    ReplyParameters,
    RichMessageButton,
    RichTextBold,
)

from streamer import WebMedia

log = logging.getLogger("send")


class DeliverError(RuntimeError):
    pass


async def deliver(
    bot: Bot,
    relay_channel: int,
    relay_ids: list[int],
    to_chat: int,
    reply_to: int | None,
    is_album: bool,
    remove_caption: bool = False,
) -> int:
    """把中转频道里的若干条消息复制给用户，返回复制成功的条数。

    remove_caption：卡片样式下相册不带说明（中转副本上的经典说明留给 fw 用）。
    """
    if not relay_ids:
        raise DeliverError("中转频道里没有拿到消息")

    # 相册用 copyMessages（复数）才能保住分组。
    # 注意该接口不支持 reply_parameters，这是 Bot API 的限制。
    if is_album and len(relay_ids) > 1:
        try:
            res = await bot.copy_messages(
                chat_id=to_chat,
                from_chat_id=relay_channel,
                message_ids=relay_ids,
                remove_caption=remove_caption or None,
            )
            return len(res)
        except TelegramRetryAfter:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("相册整组复制失败，退化为逐条: %s", e)

    n = 0
    for i, mid in enumerate(relay_ids):
        await bot.copy_message(
            chat_id=to_chat,
            from_chat_id=relay_channel,
            message_id=mid,
            reply_parameters=reply_params(reply_to if i == 0 else None),
            **({"caption": ""} if remove_caption else {}),
        )
        n += 1
    return n


class UrlRejected(RuntimeError):
    """Telegram 服务器拒绝按 URL 拉取媒体（太大、拉不到等）。

    只在「还没有任何东西发给用户」的阶段抛出，调用方可以放心回退到
    服务器中转，不会出现用户收到两份的情况。
    """


def reply_params(reply_to):
    """回复那条消息；它已经被删了就不带回复照发，不能因此发不出去。"""
    return (ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
            if reply_to else None)


_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def _send_text(bot: Bot, to_chat: int, html_text: str, reply_to=None,
                     markup=None) -> None:
    # 关掉链接预览：正文里的外链、以及「原文链接」本身都会生成预览卡片，
    # 把消息撑得很长
    await bot.send_message(to_chat, html_text, parse_mode="HTML",
                           reply_parameters=reply_params(reply_to),
                           link_preview_options=_NO_PREVIEW,
                           **({"reply_markup": markup} if markup else {}))


# ------------------------------------------------------------ 按钮与卡片
# 叠加字段的含义见 tweet.rich_overlay。没有 ui 字段就是经典样式。

def keyboard(extra: dict):
    """按钮样式（C）的 inline 键盘，没有按钮返回 None。"""
    rows = extra.get("buttons") or []
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=b["text"], url=b["url"], style=b.get("style"))
        for b in row] for row in rows])


def _body(extra: dict) -> str:
    """文字 / 预览形态要发的正文。"""
    return extra["ui_html"] if extra.get("ui") == "buttons" else extra["html"]


async def send_card(bot: Bot, to_chat: int, extra: dict, reply_to=None) -> int:
    """卡片（D）。媒体已经送达，所以这里不往外抛：

    富文本发不出去（客户端 / 接口不认、HTML 被拒）就改发经典文字，
    再失败只记日志。限流等一次再试。返回发出的条数。
    """
    card = extra.get("card")
    if not card:
        return 0
    for attempt in (1, 2):
        try:
            await bot.send_rich_message(to_chat, InputRichMessage(html=card),
                                        reply_parameters=reply_params(reply_to))
            return 1
        except TelegramRetryAfter as e:
            if attempt == 2:
                break
            await asyncio.sleep(e.retry_after)
        except Exception as e:  # noqa: BLE001
            log.warning("卡片发送失败，改发经典文字: %s", e)
            break
    fb = extra.get("fallback_html")
    if not fb:
        return 0
    try:
        await _send_text(bot, to_chat, fb, reply_to)
        return 1
    except Exception as e:  # noqa: BLE001
        log.warning("卡片的回退文字也没发出去: %s", e)
        return 0


CARD_UIS = ("card", "merged")      # 相册不带说明、文字走卡片的两种样式


def _media_block(m):
    """推文媒体 → 富文本媒体块。m.url 是网址（Telegram 自己拉）或 bot 的 file_id。"""
    if m.kind == "photo":
        return InputRichBlockPhoto(photo=InputMediaPhoto(media=m.url))
    dims = {"width": m.width or None, "height": m.height or None,
            "duration": int(m.duration) or None}
    if m.kind == "gif":
        return InputRichBlockAnimation(animation=InputMediaAnimation(media=m.url, **dims))
    return InputRichBlockVideo(video=InputMediaVideo(media=m.url, supports_streaming=True,
                                                     **dims))


def _para_blocks(text: str) -> list:
    return [InputRichBlockParagraph(text=x) for x in text.split("\n") if x.strip()]


def merged_message(extra: dict, media: list) -> InputRichMessage:
    """合一：媒体拼图在上，文字和按钮在下，整条一条富文本（blocks 写法）。

    #ID 用普通文字：接口没写清 hashtag 字段要不要带 #，写错整条会被拒。
    """
    spec = extra["merged"]
    mb = [_media_block(m) for m in media]
    blocks: list = [InputRichBlockCollage(blocks=mb) if len(mb) > 1 else mb[0]]
    quote = spec.get("layout") == "quote"
    for it in spec["items"]:
        item: list = []
        if it["head"]:
            parts: list = []
            for j, x in enumerate(it["head"]):
                if j:
                    parts.append(" · ")
                parts.append(x if x[:1] == "#" else RichTextBold(text=x))
            item.append(InputRichBlockParagraph(text=parts))
        item += _para_blocks(it["short"])
        if it["more"]:
            item.append(InputRichBlockDetails(
                summary=f"展开全文（还有 {len(it['more'])} 字）",
                blocks=_para_blocks(it["more"])))
        # 版式见 tweet.card_html：紧凑直接排，引用每条包一个引用块；条目之间不画线
        if quote:
            blocks.append(InputRichBlockBlockQuotation(blocks=item))
        else:
            blocks += item
    if len(blocks) > 1 and spec.get("buttons"):
        blocks.append(InputRichBlockDivider())      # 文字和按钮之间一条线
    for row in spec.get("buttons") or []:
        blocks.append(InputRichBlockButtons(buttons=[
            RichMessageButton(text=b["text"], url=b["url"], style=b.get("style"))
            for b in row]))
    if spec.get("footer"):
        blocks.append(InputRichBlockFooter(text=spec["footer"]))
    return InputRichMessage(blocks=blocks)


async def _send_merged(bot: Bot, to_chat: int, extra: dict, media: list,
                       reply_to=None) -> bool:
    """发合一。不成（客户端 / 接口不认、URL 被拒……）返回 False，由调用方照「卡片」发，
    这时用户还什么都没收到，不会重复。"""
    try:
        await bot.send_rich_message(to_chat, merged_message(extra, media),
                                    reply_parameters=reply_params(reply_to))
        return True
    except TelegramRetryAfter:
        raise
    except Exception as e:  # noqa: BLE001
        log.info("合一发送失败，改为相册 + 卡片: %s", e)
        return False


async def _relay_media(bot: Bot, relay: int, ids: list[int]) -> list[WebMedia]:
    """中转频道里的媒体换成 bot 能用的 file_id；拿不全返回空列表。

    那些消息是 user 账号发的，copy 又只返回消息 id。转发会返回整条消息，
    里面有 file_id，所以在中转频道里原地转发一次，拿到就删掉副本。
    """
    media, copies = [], []
    try:
        for mid in ids:
            m = await bot.forward_message(relay, relay, mid, disable_notification=True)
            copies.append(m.message_id)
            if m.photo:
                media.append(WebMedia("photo", m.photo[-1].file_id))
                continue
            f = m.animation or m.video      # 都不是（比如文件）就抛错，走退路
            media.append(WebMedia("gif" if m.animation else "video", f.file_id,
                                  f.width, f.height, f.duration))
    except Exception as e:  # noqa: BLE001
        log.info("取中转媒体的 file_id 失败，合一改为相册 + 卡片: %s", e)
        media = []
    if copies:
        try:
            await bot.delete_messages(relay, copies)
        except Exception as e:  # noqa: BLE001
            log.warning("中转频道里的转发副本没删掉 %s: %s", copies, e)
    return media


async def _send_preview(bot: Bot, to_chat: int, extra: dict, reply_to=None) -> None:
    """一条文字消息 + fxtwitter 链接预览，大图显示在正文上方。

    预览地址不必出现在正文里：「原帖链接」指向 x.com，
    预览单独用 fxtwitter，两者互不影响。
    """
    await bot.send_message(
        to_chat, _body(extra), parse_mode="HTML",
        reply_parameters=reply_params(reply_to),
        **({"reply_markup": keyboard(extra)} if keyboard(extra) else {}),
        # is_disabled 必须显式给 False：不给的话 aiogram 会去取 bot 全局默认值，
        # 哪天全局默认改成禁用预览，这里就会悄悄失效
        link_preview_options=LinkPreviewOptions(
            is_disabled=False, url=extra["preview_url"],
            prefer_large_media=True, show_above_text=True),
    )


async def _send_textual(bot: Bot, to_chat: int, extra: dict, reply_to=None) -> int:
    """纯文字和预览两种形态：只有一条文字消息，快慢通道发法一样。"""
    if extra["mode"] == "preview":
        await _send_preview(bot, to_chat, extra, reply_to)
        return 1
    if extra.get("ui") in CARD_UIS:
        return await send_card(bot, to_chat, extra, reply_to)
    await _send_text(bot, to_chat, _body(extra), reply_to, keyboard(extra))
    return 1


async def send_tweet_direct(bot: Bot, tw, extra: dict, to_chat: int,
                            reply_to: int | None) -> int:
    """快速路径：把媒体 URL 直接交给 Telegram，由它的服务器去拉。

    和 Telegram 渲染 fxtwitter 链接预览是同一个机制——媒体不经过本机，
    毫秒级完成。Bot API 对 URL 有大小限制（照片 5MB、其他 20MB），
    超了会报 BadRequest，这里转成 UrlRejected 让调用方回退。
    """
    mode, ui = extra["mode"], extra.get("ui")
    if mode in ("text", "preview"):
        return await _send_textual(bot, to_chat, extra, reply_to)

    if ui == "merged" and tw.media and await _send_merged(bot, to_chat, extra, tw.media,
                                                          reply_to):
        return 1

    markup = None
    if ui in CARD_UIS:
        cap = None
    elif ui == "buttons":
        cap = extra["ui_html"] if extra.get("ui_caption") else None
        markup = keyboard(extra) if cap else None
    else:
        cap = extra["html"] if extra.get("caption") else None
    kw = {"caption": cap, "parse_mode": "HTML"} if cap else {}
    if markup:
        kw["reply_markup"] = markup
    rp = reply_params(reply_to)
    media = tw.media

    try:
        if len(media) == 1:
            m = media[0]
            if m.kind == "photo":
                await bot.send_photo(to_chat, m.url, reply_parameters=rp, **kw)
            elif m.kind == "gif":
                await bot.send_animation(
                    to_chat, m.url, width=m.width or None, height=m.height or None,
                    duration=int(m.duration) or None, reply_parameters=rp, **kw)
            else:
                await bot.send_video(
                    to_chat, m.url, width=m.width or None, height=m.height or None,
                    duration=int(m.duration) or None, supports_streaming=True,
                    reply_parameters=rp, **kw)
        else:
            group = []
            for i, m in enumerate(media):
                ikw = {k: v for k, v in kw.items() if k != "reply_markup"} if i == 0 else {}
                if m.kind == "photo":
                    group.append(InputMediaPhoto(media=m.url, **ikw))
                else:
                    group.append(InputMediaVideo(
                        media=m.url, width=m.width or None, height=m.height or None,
                        duration=int(m.duration) or None, supports_streaming=True,
                        **ikw))
            await bot.send_media_group(to_chat, group, reply_parameters=rp)
    except TelegramBadRequest as e:
        raise UrlRejected(str(e)) from e

    # 媒体已经送达，这之后的失败不能再回退，否则用户会收到两份
    if ui in CARD_UIS:
        return len(media) + await send_card(bot, to_chat, extra)
    if ui == "buttons":
        if not extra.get("ui_caption"):
            await _send_text(bot, to_chat, extra["ui_html"], markup=keyboard(extra))
            return len(media) + 1
        return len(media)
    if mode == "media_long":
        await _send_text(bot, to_chat, extra["html"])
        return len(media) + 1
    return len(media)


async def deliver_tweet(
    bot: Bot,
    relay_channel: int | None,
    relay_ids: list[int] | None,
    extra: dict,
    to_chat: int,
    reply_to: int | None,
) -> int:
    """慢速路径的投递：媒体已经由本机搬进中转频道，从那里复制过来。

    说明文字在中转时就挂在第一项上了，copy 会原样带过来。
    """
    mode, ui = extra.get("mode"), extra.get("ui")
    if mode in ("text", "preview"):
        return await _send_textual(bot, to_chat, extra, reply_to)

    if not relay_ids:
        raise DeliverError("中转频道里没有拿到媒体")

    album = len(relay_ids) > 1 and not extra.get("split")
    if ui == "merged" and not extra.get("split"):
        # 带 fw 时同一份要发两次，file_id 存进 extra，不重复转发
        if "files" not in extra:
            extra["files"] = [asdict(m) for m in
                              await _relay_media(bot, relay_channel, relay_ids)]
        media = [WebMedia(**f) for f in extra["files"]]
        if media and await _send_merged(bot, to_chat, extra, media, reply_to):
            return 1
    if ui in CARD_UIS:
        # 中转副本上挂的是经典说明（fw 转发用），复制给用户时去掉，文字走卡片
        n = await deliver(bot, relay_channel, relay_ids, to_chat, reply_to,
                          is_album=album, remove_caption=True)
        return n + await send_card(bot, to_chat, extra)
    if ui == "buttons" and len(relay_ids) == 1:
        on_media = bool(extra.get("ui_caption"))
        await bot.copy_message(
            chat_id=to_chat, from_chat_id=relay_channel, message_id=relay_ids[0],
            caption=extra["ui_html"] if on_media else "", parse_mode="HTML",
            reply_markup=keyboard(extra) if on_media else None,
            reply_parameters=reply_params(reply_to))
        if on_media:
            return 1
        await _send_text(bot, to_chat, extra["ui_html"], markup=keyboard(extra))
        return 2

    n = await deliver(bot, relay_channel, relay_ids, to_chat, reply_to,
                      is_album=album)
    if mode == "media_long":
        await _send_text(bot, to_chat, extra["html"])
        n += 1
    return n
