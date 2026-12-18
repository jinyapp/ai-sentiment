"""涉事主体归一：实体 + 角色 两键（2026-12-11）

为什么不是「去后缀再聚类」：

模型给的 owner 是自由文本，同一栋楼实测 42 种写法（「豪生国际公寓」「太原市迎泽区柳巷
街道豪生国际公寓」「豪生国际公寓物业」「豪生国际公寓产权单位及物业公司」…）。但这些写法
指的不是同一个主体——场所、管理方（物业）、产权方是三份不同的责任，派单对象也不同。

如果简单把「物业 / 产权单位 / 及」当后缀剥掉，「豪生国际公寓物业」就会并进「豪生国际
公寓」：月报里「负面最多的涉事主体」从物业公司变成那栋楼，处置工单派给一栋楼等于没派。

所以这里做两件事：
1. `entity`：同一实体的不同写法归成一个名字（去地域前缀、合简称）；
2. `role`：场所 / 管理方 / 产权方 / 属地政府 / 行业部门 / 企业 / 其他。

一条 owner 文本可以同时挂两个角色（「产权单位及物业公司」），归一返回的是**列表**：
同一帖同时涉及两方时，两个主体各记一次——涉帖数合计会大于帖子数，这是对的。

别名优先走库里的 owner_alias 表（人工确认过的），规则只兜底未登记的写法。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from typing import Iterable

# 角色判定（有序，先中先得）。判定词只是"线索"，最终以 owner_alias 的人工确认为准。
_ROLE_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("管理方", ("物业", "管理方", "管理公司", "物业服务", "运营方")),
    ("产权方", ("产权", "开发商", "置业", "房地产", "建设单位")),
    ("属地政府", ("街道", "社区", "镇政府", "乡政府", "区政府", "市政府")),
    ("行业部门", ("局", "委", "厅", "院", "支队", "大队", "中心", "监管")),
]

# 角色词本身要从实体名里摘掉，否则实体名会变成「豪生国际公寓物业」
_ROLE_WORDS = ("产权单位及物业公司", "产权单位及物业", "物业及产权单位", "产权方及物业",
               "产权单位及物业方", "物业及产权方", "产权单位及物业公司", "物业公司",
               "物业服务", "产权单位", "管理公司", "管理方", "产权方", "物业", "产权")
_GLUE = ("及", "和", "、", "/", "与")

# 地域前缀：区县 + 街道/社区。「柳巷街道豪生国际公寓」→「豪生国际公寓」
_PREFIX_WORDS = ("山西省", "山西", "太原市", "太原", "迎泽区", "小店区", "杏花岭区",
                 "万柏林区", "尖草坪区", "晋源区", "古交市", "清徐县", "阳曲县", "娄烦县")
_AREA_SUFFIX = ("街道", "社区", "镇", "乡")

# 单位后缀：与实体区分无关，只在规则兜底时剥（库里的别名不受影响）
_ORG_SUFFIX = ("股份有限公司", "有限责任公司", "有限公司", "分公司", "公司", "集团")

# 已知同实体写法（兜底用；库里 owner_alias 优先）
_ENTITY_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("豪生国际公寓", "豪生国际", "豪生公寓", "迎泽豪生"), "豪生国际公寓"),
    (("安华信物业",), "太原市安华信物业酒店管理有限公司"),
    (("昌通房地产",), "太原市昌通房地产开发有限公司"),
    (("金屋大厦",), "金屋大厦"),
]

# 明显不是"涉事主体"的写法：场所统称、群体代称，进榜只会占位
_PLACEHOLDER = re.compile(r"^(某|涉事|相关|不明|未知|网友|网民|业主|家长|市民|群众|顾客|患者|消费者|路人)")


def _strip_area(s: str) -> str:
    changed = True
    while changed:
        changed = False
        for p in _PREFIX_WORDS:
            if s.startswith(p) and len(s) > len(p) + 2:
                s, changed = s[len(p):], True
                break
    # 「柳巷街道豪生国际公寓」：区划词后面紧跟单位名时把「柳巷街道」整段去掉
    m = re.match(r"^([\u4e00-\u9fa5]{2,6}?)(街道|社区|镇|乡)(?=[\u4e00-\u9fa5]{2,})", s)
    if m:
        s = s[m.end():]
    return s


def _strip_role_words(s: str) -> str:
    changed = True
    while changed:
        changed = False
        for w in _ROLE_WORDS:
            if s.endswith(w) and len(s) > len(w) + 1:
                s, changed = s[: -len(w)], True
                break
        for g in _GLUE:
            if s.endswith(g):
                s, changed = s[: -len(g)], True
                break
    return s


def _entity_hint(s: str) -> str | None:
    for keys, ent in _ENTITY_HINTS:
        if any(k in s for k in keys):
            return ent
    return None


def _roles_of(s: str) -> list[str]:
    out = [role for role, kws in _ROLE_RULES if any(k in s for k in kws)]
    # 「产权单位及物业公司」两个都命中 → 两个角色都算（派单是给两家的）
    return out or ["其他"]


def normalize_owner(raw: str, alias: dict[str, tuple[str, str]] | None = None
                    ) -> list[tuple[str, str]]:
    """一条 owner 文本 → [(entity, role), ...]。空/占位返回 []。"""
    s = re.sub(r"\s+", "", raw or "")
    if not s or _PLACEHOLDER.match(s):
        return []
    if alias and raw in alias:
        ent, role = alias[raw]
        # 复合写法（「产权单位及物业公司」）在表里存成 "产权方+管理方"：
        # 两家责任不同，派单也要分别派，不能替它选一个。
        return [(ent, r) for r in str(role).split("+") if r]

    ent = _strip_role_words(_strip_area(s))
    ent = _entity_hint(ent) or _entity_hint(s) or ent
    for suf in _ORG_SUFFIX:
        if ent.endswith(suf) and len(ent) > len(suf) + 2:
            ent = ent[: -len(suf)]
            break
    roles = _roles_of(s)
    return [(ent, r) for r in roles]


def load_aliases(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """读 owner_alias（人工确认表）。表不存在时返回空字典，调用方照常走规则。"""
    try:
        return {str(r[0]): (str(r[1]), str(r[2] or "其他"))
                for r in conn.execute("SELECT alias, entity, role FROM owner_alias")}
    except sqlite3.Error:
        return {}


def save_alias(conn: sqlite3.Connection, alias: str, entity: str, role: str,
               note: str = "") -> None:
    conn.execute(
        """INSERT INTO owner_alias(alias, entity, role, note, created_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT(alias) DO UPDATE SET entity=excluded.entity, role=excluded.role,
                                            note=excluded.note""",
        (alias, entity, role, note, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))


def role_label(role: str) -> str:
    return {"场所": "场所", "管理方": "管理方", "产权方": "产权方",
            "属地政府": "属地政府", "行业部门": "行业部门", "企业": "企业",
            "其他": ""}.get(role, role)


def display(entity: str, role: str) -> str:
    """榜单里的展示名：「豪生国际公寓（管理方）」。角色为「其他」时不加括号。"""
    lab = role_label(role)
    return f"{entity}（{lab}）" if lab else entity


def aggregate(pairs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], int]:
    cnt: dict[tuple[str, str], int] = {}
    for p in pairs:
        cnt[p] = cnt.get(p, 0) + 1
    return cnt