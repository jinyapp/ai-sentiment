# coding=utf-8
"""事件级「剧情伪事件」闸（2026-12-17）：不让影视短剧冒充真实属地事件。

为什么需要它（与 fiction_filter.py 的分工）
-------------------------------------------
`fiction_filter.py` 在**单帖入池前**拦带强标记的短剧帖（账号名带「剧」、话题带
「#追凶/#影视解说」）。但边界测试发现：把标记去掉、改写成普通爆料口吻
（「昨晚咱小区那场火太蹊跷了，丈夫一口咬定电路老化…」）识别器就放行；而
归组 LLM 又会给这些帖起个带「太原」的事件名，属地闸 event_scope() 第①档
看名字带地名直接判属地放行，剧情帖根本没机会被成员帖判定拦下。

本模块补的是**事件级**这道缺口：归组完成后，看整个事件「像不像在演戏」，
而不是只看单帖。与单帖闸互补，两者都要有。

判据（2026-12-17 全库 716 事件 dry-run，只命中 822/201，零误杀）
---------------------------------------------------------------
两条独立信号，命中任一即判剧情伪事件（返回 NONLOCAL→scope=0）：

  A. 剧情叙事钩子 ≥ 2 个：事件名/最新名/summary/keywords 里出现
     「疑点重重/妻子被/干尸/各怀鬼胎/出差回家/真相竟…」等叙事钩子词 ≥2 个。
     822 命中 3 个（网传「豪宅火灾疑点重重」「妻子被烧成干尸」）。
     真实社会新闻的标题是陈述句，不会密集堆这类钩子——全库除 822 外无一命中。

  B. 成员帖短剧占比 ≥ 50% 且事件本身**不是**在正当报道影视题材：
     201 两条成员帖全是 #影视解说 的剧情帖 → 拦。
     保护伞：事件名/summary 含「短剧/微短剧/影视/脱口秀/电视剧/综艺/演出/
     代言/漫剧/《书名号》/开播/定档/主演/演员/导演」等题材词 → 放行，
     这样 e447「太原夫妻拍短剧爆火」、e535「AI漫剧」、e746「微短剧狄仁杰」
     等正当影视报道不会被误杀（它们的成员帖短剧占比高达 62%）。

设计原则
--------
- 纯函数、零副作用、不查库，方便单测和三处复用。
- 只判「剧情伪事件」，**不碰属地判定本身**：返回的 NONLOCAL 交给调用方
  覆盖 scope；调用方务必只在事件被 event_scope 判为属地（本该放行）时
  才用它复核，避免干扰正常的「外地事件」判定。
- 宁可漏放、不可错杀：判据保守，保护伞优先。

用法：
    from fiction_event_gate import is_fiction_event
    bad, why = is_fiction_event(meta_text, posts)
    if bad:
        ...  # scope=0 / 从归组结果剔除
"""
from __future__ import annotations

import re

from fiction_filter import is_fiction_drama, _HOOKS

try:
    from event_place import NONLOCAL
except ImportError:  # 以包方式导入时
    from .event_place import NONLOCAL

# 正当影视题材词：事件本身在报道短剧/影视产业，不是剧情冒充现实 → 放行
_SHOW_TOPIC = re.compile(
    r"短剧|微短剧|影视|脱口秀|电视剧|综艺|影片|电影|演出|代言|星推官|"
    r"漫剧|《[^》]+》|开播|定档|杀青|剧组|主演|演员|导演|番剧|动画"
)


def is_fiction_event(meta: str = "", posts: list[dict] | None = None) -> tuple[bool, str]:
    """判一个事件是不是「影视短剧冒充真实属地事件」。

    meta  : 事件名 + 最新名 + summary + keywords 的拼接文本。
    posts : [{"content": str, "nickname": str}, ...]，事件成员帖。

    返回 (是否剧情伪事件, 判据说明)。判据说明会打印出来供人工复核。
    """
    meta = str(meta or "")
    posts = posts or []
    n = len(posts)
    if n == 0:
        return False, ""

    has_show = bool(_SHOW_TOPIC.search(meta))

    # 判据 A：元数据里的剧情叙事钩子 ≥ 2（且事件不是正当影视题材）
    mhook = [h for h in _HOOKS if h in meta]
    if len(mhook) >= 2 and not has_show:
        return True, f"剧情叙事钩子{len(mhook)}个:{'/'.join(mhook[:4])}"

    # 判据 B：成员帖短剧占比 ≥ 50%（且事件不是正当影视题材）
    nf = sum(1 for p in posts
             if is_fiction_drama(p.get("content") or "", p.get("nickname") or ""))
    if nf / n >= 0.5 and not has_show:
        return True, f"短剧帖{nf}/{n}且非影视题材"

    return False, ""


def verdict(meta: str = "", posts: list[dict] | None = None) -> int | None:
    """is_fiction_event 的 scope 版：判剧情伪事件返回 NONLOCAL(0)，否则 None。

    供属地判定链路在「事件名带属地词、本该放行」时复核；返回 None 表示
    「不是剧情伪事件，沿用原属地判定」，调用方不要把它当成判不出。
    """
    bad, _ = is_fiction_event(meta, posts)
    return NONLOCAL if bad else None
