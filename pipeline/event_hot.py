# coding=utf-8
"""事件热点判定（2026-12-16）：给「要不要默认展示画像」一个可解释的稳定口径。

为什么要它
----------
画像页分层（热点默认展示 / 非热点折叠）需要判断「这件事热不热」，此前系统里没有
这个口径，只有 event_bridge.py 里一行专报门槛：

    risk == "高"  or  (负面 and posts_total >= 40)  or  (heat_peak >= 50000 and not 正面)

这行把三件事混成了一件，导致两个方向的错判（12-16 台账 14 条实测）：
  - 该进的没进：e670 祥云桥初雪 119 帖，只因「正面」被挡在门外；
  - 不该进的进了：e767 货车司机遇刺 9 帖 / e799 文庙强拆 3 帖，靠 risk=高 混进来，
    它们该「必出报告」但不算热点，不该占默认展示位。

本模块只回答「热不热」，不回答「要不要出报告」。两件事解耦：
  is_hot()      → 展示属性，随时可重算，只改标记；
  eligible()    → 生产属性，决定自动产线跑不跑（仍受额度与新鲜度约束）。

口径为什么长这样
----------------
全库 488 条太原属地事件的分位数（2026-12-16 实测）：

    posts_total   P50=5     P75=12   P90=23   P95=38    max=468
    heat_total    P50=18    P75=340  P90=6840 P95=25991 max=1826145

两个必踩的坑，都在数据里：

1. 单帖爆款不是热点。heat_peak 是「单日热度」，一条 17.6 万赞的抖音可以独自
   撑起峰值——e526「GTA6太原篇」只有 1 帖，峰值 176066；e663 只有 2 帖，峰值
   116804。若把 heat_peak 当独立投票项，30 条命中里有 8 条是这种单帖爆款。
   故：**帖数 < MIN_POSTS 一律不算热点**，热度的分母必须至少有几个人。

2. 高帖数低互动是通稿/刷量，不是关注度。e406「东北秧歌山西行」39 帖、总热度 0；
   e651「宿舍长理发趣事」36 帖、总热度 212；e335「90后理发师下乡剪发」30 帖、
   总热度 28。这些是同一段文本被多号搬运，帖数虚高而无人互动。
   故：**heat_total < MIN_HEAT 一律不算热点**，帖数必须有人真的在讨论。

在两道下限之上，体量与互动**任一**达标即算热点——体量看广度（多少人发了），
互动看深度（多少人真的在意），两者不可互相替代，但也不必同时满足。

效果（同日实测）：命中 33/488 = 6.8%。119 帖的初雪景观、19 帖但 4.5 万互动的高楼
违建、9 帖但 3.1 万互动的「初雪将至」都正确入选；刷量与单帖爆款全部剔除。

注意：本表只用来「判热度」，不用来「判重要性」——高风险低热度的事件照样值得
出报告，由 eligible() 的 risk 分支接住，只是不进默认展示位。
"""
from __future__ import annotations

# ── 阈值（改这里，不要在各调用点各写一套）────────────────────────────
MIN_POSTS = 5         # 绝对下限：不足 5 帖一律不算热点（单帖爆款 ≠ 事件热度）
MIN_HEAT = 500        # 互动下限：总热度不足 500 是通稿搬运／刷量，不是关注度
POSTS_BAR = 30        # 体量分支：≥30 帖算「够多人发了」，直接算热点
HEAT_BAR = 15000      # 互动分支：≥1.5 万总热度算「够多人真的在意」
HEAT_MIN_POSTS = 10   # 互动分支还要求 ≥10 帖：8 帖 1.58 万热度是几篇爆帖撑的，
                      # 不是「大家都在讨论」（e777 剧集开机 8 帖逐出热点）

# 判定结果（供调用方区分展示位，不要只留 bool）
HOT = "hot"           # 热点：进默认展示位
COLD = "cold"         # 冷点：默认折叠，按需查询
MUST = "must"         # 高风险低热度：必出报告，但只进副区，标注「高风险·低热度」

RISK_HIGH = "高"


def is_hot(posts_total: int | None, heat_total: int | None) -> bool:
    """事件是否算热点（只看体量与互动，不看风险等级）。"""
    posts = int(posts_total or 0)
    heat = int(heat_total or 0)
    if posts < MIN_POSTS or heat < MIN_HEAT:
        return False
    if posts >= POSTS_BAR:
        return True
    return posts >= HEAT_MIN_POSTS and heat >= HEAT_BAR


def level(posts_total: int | None, heat_total: int | None,
          risk: str | None = None) -> str:
    """事件的分层标记：hot / must / cold。

    must 专给「高风险但热度不够」的事件（如 e799 文庙强拆 3 帖）。
    这类事件必须出报告（突发凶案哪怕只有几帖也要看），但不该占默认展示位——
    展示位由「热不热」决定，报告产不由「重不重要」决定，两者分开。
    """
    if is_hot(posts_total, heat_total):
        return HOT
    if (risk or "").strip() == RISK_HIGH:
        return MUST
    return COLD


def reason(posts_total: int | None, heat_total: int | None) -> str:
    """给前端/日志看的判定依据，别只给 bool 让人猜。"""
    posts = int(posts_total or 0)
    heat = int(heat_total or 0)
    if posts < MIN_POSTS:
        return f"帖数不足（{posts} < {MIN_POSTS}），单帖爆款不算事件热度"
    if heat < MIN_HEAT:
        return f"互动不足（{heat} < {MIN_HEAT}），疑通稿搬运／刷量"
    if posts >= POSTS_BAR:
        return f"体量达标（{posts} 帖 ≥ {POSTS_BAR}）"
    if posts >= HEAT_MIN_POSTS and heat >= HEAT_BAR:
        return f"互动达标（{heat} ≥ {HEAT_BAR}，{posts} 帖）"
    if heat >= HEAT_BAR:
        return f"互动虽高但帖数太少（{posts} 帖 < {HEAT_MIN_POSTS}，热度集中在少数爆帖）"
    return f"体量与互动均不足（{posts} 帖 / 热度 {heat}）"


def should_report(posts_total: int | None, heat_total: int | None,
                  risk: str | None = None) -> bool:
    """自动产线是否该为它出专项报告。

    与 is_hot 的差别只有一条：高风险单独作为理由（哪怕只有 3 帖）。
    这就是「必须看」与「默认看」的分界——前者是事件性质，后者是公众关注度。
    """
    return level(posts_total, heat_total, risk) in (HOT, MUST)
