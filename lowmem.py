"""省内存：aiogram 的 pydantic 模型改成第一次用到时才构建。

aiogram 有 600 多个模型（Bot API 每加一版就多一批）。模型配置里本来就开着
defer_build，但 aiogram/types/__init__.py 在导入时对每个类型统一调一次
model_rebuild(_types_namespace=…)，全部当场建好，光这一步常驻约 120 MB，
其中大头是 pydantic-core 在 Rust 侧给每个模型生成的校验器 / 序列化器。
bot 实际只用得到收消息、发消息那一小撮。

做法：导入 aiogram 的那一刻把这次统一构建拦下来，只记下它要用的类型名字表；
再把名字表补进每个 aiogram.types / aiogram.methods 子模块的全局变量里
（它们互相引用的类型只在 TYPE_CHECKING 下导入），这样某个模型第一次被用到、
pydantic 按需构建时也能解析出这些名字。实测导入后 aiogram 约 30 MB，收发常用
模型建好后约 40 MB。

必须在任何模块导入 aiogram 之前调用 install()。环境变量或 .env 里设 AIOGRAM_EAGER=1
可以关掉，回到 aiogram 原来的全部预先构建。
tests/test_lowmem.py 会在干净的进程里装上它，再把所有模型强制建一遍，
确认每一个都能按需建出来——升级 aiogram / pydantic 后跑一下就知道还行不行。
"""
from __future__ import annotations

import importlib
import logging
import os
import sys

log = logging.getLogger("lowmem")

_PKGS = ("aiogram.types", "aiogram.methods")


def install() -> bool:
    """装上按需构建并导入 aiogram。返回是否生效。"""
    # .env 平时由 config 加载，但那在导入 aiogram 之后；这里先读一次，
    # 好让 .env 里的 AIOGRAM_EAGER 生效（不覆盖已有的环境变量）
    from dotenv import load_dotenv
    load_dotenv()
    if os.getenv("AIOGRAM_EAGER") == "1":
        return False
    if "aiogram" in sys.modules:
        log.warning("aiogram 已经导入过了，按需构建没装上（lowmem 要最先导入）")
        return False

    import pydantic

    original = pydantic.BaseModel.__dict__["model_rebuild"]
    rebuild = original.__func__
    names: dict = {}

    def deferred(cls, *args, **kwargs):
        ns = kwargs.get("_types_namespace")
        if ns is not None and cls.__module__.startswith(_PKGS):
            names.update(ns)          # 记下名字表，不构建
            return None
        return rebuild(cls, *args, **kwargs)

    pydantic.BaseModel.model_rebuild = classmethod(deferred)
    try:
        importlib.import_module("aiogram")
        importlib.import_module("aiogram.methods")
    finally:
        pydantic.BaseModel.model_rebuild = original

    if not names:
        # aiogram 改了导入方式，没走到上面的统一构建；什么都没拦，一切照旧
        log.warning("没拦到 aiogram 的统一构建，按需构建未生效")
        return False
    for mod_name, mod in list(sys.modules.items()):
        if mod_name.startswith(_PKGS) and mod is not None:
            g = mod.__dict__
            for k, v in names.items():
                g.setdefault(k, v)
    log.info("aiogram 模型改为按需构建（%d 个类型）", len(names))
    return True
