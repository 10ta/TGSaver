"""每个人自己的偏好设置，发 /setting 弹出一排按钮，点一下切换，立即生效。

存在 users.settings（JSON）里，只存改过的项；没改过的跟随默认值。
推文形态的默认值来自 .env 的 TWEET_MODE，所以老配置照样有效。

    keep_spoiler  剧透        默认去掉。打开后原样保留媒体遮罩和文字剧透
    cap_text      文案        ┐ 说明组装的四个部分，默认全开（= 原来的样子）。
    cap_source    来源        │ 推文：正文 / 原帖链接 · #ID / 引用块里的昵称 / via 署名
    cap_name      昵称        │ TG 组装：各条文字 / 1-4 · #用户名 / 来源名 / via 署名
    cap_via       品牌 via    ┘ （cap_name 取代了旧的 tw_name，旧设置自动迁移）
    tg_source     TG 来源名   默认隐藏。TG 组装时来源名和 #用户名的总闸，
                              打开后再分别受「昵称」「来源」控制
    pack_delete   组装后删除  默认不删。/pack 之后删掉你转发来的原消息
    ui_style      说明样式    rich（默认，按钮卡片）/ merged（合一）/ classic（经典）轮换。
                              按钮卡片：单媒体 / 预览 / 纯文字把原帖和 via 做成按钮，
                              相册后面跟一条富文本卡片；合一：相册连同文字和按钮
                              整条做成一条富文本消息（媒体是拼图块）；经典：老样子。
                              旧的 rich_ui 开关自动迁移。
    card_layout   卡片版式    卡片和合一里文字的排法：compact 紧凑（默认，条目间只留
                              间距）/ quote 引用（每条一个引用块）
                              fw：bot 是去向频道的发帖管理员时由 bot 发同样的一份，
                              否则 user 账号转发经典（隐藏来源会丢按钮、卡片藏不住来源）
    tweet_mode    推文形态    auto / preview / media 轮换
    tr_mode       转写方式    both（默认，平台字幕 + Whisper）/ subs 只要平台字幕 /
                              whisper 只要 Whisper，轮换。只有机主、且装了转写功能时显示
    fw 默认去向   只能清除；设置去向仍然用 `fw 去向`
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, fields, replace

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.filters import Command

import acl
import db
import tweet
from config import CFG

log = logging.getLogger("prefs")

TWEET_MODES = ("auto", "preview", "media")
UI_STYLES = ("rich", "merged", "classic")
CARD_LAYOUTS = tweet.CARD_LAYOUTS
TR_MODES = ("both", "subs", "whisper")       # 和 transcribe.MODES 一致


@dataclass(frozen=True)
class Prefs:
    keep_spoiler: bool = False
    cap_text: bool = True
    cap_source: bool = True
    cap_name: bool = True
    cap_via: bool = True
    tg_source: bool = False
    pack_delete: bool = False
    ui_style: str = "rich"
    card_layout: str = "compact"
    tweet_mode: str = "auto"
    tr_mode: str = "both"

    def ui(self) -> str:
        """推文说明样式，传给 tweet.plan / plan_batch。"""
        return self.ui_style

    def tweet_show(self) -> tweet.Show:
        """推文说明里放哪几部分。"""
        return tweet.Show(text=self.cap_text, source=self.cap_source,
                          name=self.cap_name, via=self.cap_via)

    def tg_show(self) -> tweet.Show:
        """TG 组装说明里放哪几部分。来源名和 #用户名还要 TG 来源名打开。"""
        return tweet.Show(text=self.cap_text,
                          source=self.cap_source and self.tg_source,
                          name=self.cap_name and self.tg_source,
                          via=self.cap_via)


CAP_KEYS = ("cap_text", "cap_source", "cap_name", "cap_via")
BOOL_KEYS = ("keep_spoiler", *CAP_KEYS, "tg_source", "pack_delete")
# 改过名的旧键 → 新键。库里存的、聊天里旧按钮上的都按新键处理
RENAMED = {"tw_name": "cap_name"}


def defaults() -> Prefs:
    mode = tweet.TWEET_MODE if tweet.TWEET_MODE in TWEET_MODES else "auto"
    return Prefs(tweet_mode=mode)


def _decode(raw) -> Prefs:
    base = defaults()
    if not raw:
        return base
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("设置数据损坏，按默认值处理")
        return base
    names = {f.name: f.type for f in fields(Prefs)}
    data = dict(data or {}) if isinstance(data, dict) else {}
    for old, new in RENAMED.items():
        if old in data:
            data.setdefault(new, data.pop(old))
    if "rich_ui" in data:                   # 旧的开关 → 三选一
        old = data.pop("rich_ui")
        if old is False:
            data.setdefault("ui_style", "classic")
    clean = {}
    for k, v in data.items():
        if k not in names:
            continue                        # 已废弃的项，忽略
        if k == "tweet_mode":
            if v in TWEET_MODES:
                clean[k] = v
        elif k == "ui_style":
            if v in UI_STYLES:
                clean[k] = v
        elif k == "card_layout":
            if v in CARD_LAYOUTS:
                clean[k] = v
        elif k == "tr_mode":
            if v in TR_MODES:
                clean[k] = v
        elif isinstance(v, bool):
            clean[k] = v
    return replace(base, **clean)


async def get(user_id: int) -> Prefs:
    row = await db.get_user(user_id)
    return _decode(row["settings"] if row else None)


async def update(user_id: int, **changes) -> Prefs:
    """改几项并保存。只存和默认值不同的项，默认值以后改了也能跟上。"""
    cur = replace(await get(user_id), **changes)
    base = defaults()
    diff = {k: v for k, v in asdict(cur).items() if getattr(base, k) != v}
    await db.upsert_user(user_id, settings=json.dumps(diff) if diff else None)
    return cur


# ------------------------------------------------------------------ 界面

_MODE_TEXT = {"auto": "自动", "preview": "预览", "media": "原始媒体"}
_UI_TEXT = {"rich": "按钮卡片", "merged": "合一", "classic": "经典"}
_LAYOUT_TEXT = {"compact": "紧凑", "quote": "引用"}
_TR_TEXT = {"both": "两者", "subs": "只要平台字幕", "whisper": "只要 Whisper"}

SETTING_TEXT = (
    "<b>⚙️ 设置</b>　点按钮切换，立即生效\n\n"
    "<b>剧透</b>　保留或去掉原消息的剧透遮罩和文字剧透，零流量\n"
    "<b>说明组装</b>　推文和 TG 组装的说明里放哪几部分，默认全开\n"
    "　文案＝正文　来源＝原帖链接 · #ID　昵称＝引用块里的名字　via＝末尾署名\n"
    "<b>TG 来源名</b>　组装 Telegram 消息时写不写来源名和 #用户名（总闸，"
    "打开后再看昵称、来源两个开关）\n"
    "<b>组装后删除</b>　/pack 之后删掉你转发来的原消息\n"
    "<b>说明样式</b>　按钮卡片：原帖和 via 做成按钮，相册后面跟一张文字卡片；"
    "合一：相册、文字、按钮整条做成一条富文本（旧客户端整条看不到）；"
    "经典：全部写在说明里。fw 去向要新样式需把 bot 设为该频道的发帖管理员\n"
    "<b>卡片版式</b>　卡片和合一里文字的排法：紧凑（条目间只留间距）或引用（每条一个引用块）\n"
    "<b>推文形态</b>　自动：预览有媒体就发预览，没有就发原始媒体"
)
TR_SETTING = ("\n<b>转写方式</b>　tr 回什么：两者＝先回平台字幕、再回 Whisper；"
              "只要平台字幕（没有就告诉你）；只要 Whisper")


def show_tr(user_id: int) -> bool:
    """「转写方式」只给机主看，而且要装了转写功能。"""
    return acl.is_owner(user_id) and CFG.transcribe


def keyboard(p: Prefs, last_forward: str | None, tr: bool = False) -> InlineKeyboardMarkup:
    """开关按钮。开着的用 success（绿），清除类用 danger（红），其余默认色。

    ✅/⬜ 留着：不认按钮颜色的旧客户端靠它看状态。
    """
    def b(text: str, key: str, style: str | None = None) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=f"pf:{key}", style=style)

    def on(text: str, key: str) -> InlineKeyboardButton:
        v = getattr(p, key)
        return b(f"{'✅' if v else '⬜'} {text}", key, "success" if v else None)

    rows = [
        [b(f"剧透：{'保留' if p.keep_spoiler else '去掉'}", "keep_spoiler")],
        [on("文案", "cap_text"), on("来源", "cap_source")],
        [on("昵称", "cap_name"), on("via", "cap_via")],
        [on("TG 来源名", "tg_source"), on("组装后删除", "pack_delete")],
        [b(f"说明样式：{_UI_TEXT[p.ui_style]}", "ui_style"),
         b(f"卡片版式：{_LAYOUT_TEXT[p.card_layout]}", "card_layout")],
        [b(f"推文形态：{_MODE_TEXT[p.tweet_mode]}", "tweet_mode")],
    ]
    if tr:
        rows.append([b(f"转写方式：{_TR_TEXT[p.tr_mode]}", "tr_mode")])
    if last_forward:
        rows.append([b(f"清除 fw 默认去向（{last_forward}）", "fw_clear", "danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def toggle(p: Prefs, key: str) -> dict:
    """按下某个按钮后要改的项。认不出的键返回空。"""
    if key == "tweet_mode":
        i = TWEET_MODES.index(p.tweet_mode)
        return {"tweet_mode": TWEET_MODES[(i + 1) % len(TWEET_MODES)]}
    if key == "tr_mode":
        i = TR_MODES.index(p.tr_mode)
        return {"tr_mode": TR_MODES[(i + 1) % len(TR_MODES)]}
    if key == "card_layout":
        i = CARD_LAYOUTS.index(p.card_layout)
        return {"card_layout": CARD_LAYOUTS[(i + 1) % len(CARD_LAYOUTS)]}
    if key in ("ui_style", "rich_ui"):      # rich_ui：聊天里旧面板上的按钮
        i = UI_STYLES.index(p.ui_style)
        return {"ui_style": UI_STYLES[(i + 1) % len(UI_STYLES)]}
    key = RENAMED.get(key, key)
    if key in BOOL_KEYS:
        return {key: not getattr(p, key)}
    return {}


router = Router(name="prefs")


async def _ok(user_id: int) -> bool:
    return await acl.check(user_id) is acl.Access.OK


@router.message(Command("setting"))
@router.message(Command("settings"))
async def cmd_setting(m: Message) -> None:
    if m.from_user is None or not await _ok(m.from_user.id):
        return
    uid = m.from_user.id
    row = await db.get_user(uid)
    tr = show_tr(uid)
    await m.reply(SETTING_TEXT + (TR_SETTING if tr else ""), reply_markup=keyboard(
        await get(uid), row["last_forward"] if row else None, tr))


@router.callback_query(F.data.startswith("pf:"))
async def on_press(q: CallbackQuery) -> None:
    uid = q.from_user.id
    if not await _ok(uid):
        await q.answer("无权使用。", show_alert=True)
        return
    key = q.data.split(":", 1)[1]
    if key == "fw_clear":
        await db.upsert_user(uid, last_forward=None)
        toast = "已清除 fw 默认去向"
        p = await get(uid)
    else:
        changes = toggle(await get(uid), key)
        if not changes:
            await q.answer()
            return
        p = await update(uid, **changes)
        toast = "已保存"
    row = await db.get_user(uid)
    try:
        await q.message.edit_reply_markup(
            reply_markup=keyboard(p, row["last_forward"] if row else None,
                                  show_tr(uid)))
    except Exception as e:  # noqa: BLE001
        log.debug("刷新设置按钮失败: %s", e)
    await q.answer(toast)
