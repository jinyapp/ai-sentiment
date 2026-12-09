"""事件别名表与人工改判覆盖（2026-12-09）。

两件事：

1. **别名**。同一件事在不同稿件里有多个叫法——「金屋大厦」「豪生国际公寓」「茂业
   天地」指的是同一栋楼，「小店区讨薪」「农民工实名讨薪」是同一封举报信。名称相似
   度算不出来（共同的只有「太原」两个字），机构实体也抽不到，只能人工登记一次，
   之后让匹配层先按别名归一。

2. **人工改判覆盖**。`events.py` 每跑一次都会按模型结果改写事件名、情感、风险、摘要、
   责任主体，人工改完第二天就丢。这里把人工值存进 `event_override`，`_recompute`
   落库之后再把覆盖值盖回去，重跑不影响人工判断。

用法（CLI 在 scripts/event_review.py）：
    from event_alias import resolve, add, list_all, apply_overrides
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime

_PUNCT = re.compile(r"[^\u4e00-\u9fa5A-Za-z0-9]+")
# 事件名前后缀里的噪声词，归一化时去掉，让「太原金屋大厦火灾及后续」也能命中
# 「金屋大厦」这条别名。
_NOISE = ("太原市", "太原", "山西省", "山西")


def norm(name: str) -> str:
    """别名键的规范形式：去标点空格、去掉开头的省市前缀。"""
    s = _PUNCT.sub("", str(name or ""))
    for w in _NOISE:
        if s.startswith(w) and len(s) > len(w) + 1:
            s = s[len(w):]
            break
    return s


def add(conn: sqlite3.Connection, alias: str, event_id: int, note: str = "") -> str:
    """登记一条别名。已存在则改挂到新的事件 id。"""
    key = norm(alias)
    if not key:
        raise ValueError("别名为空")
    if not conn.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
        raise ValueError(f"事件 {event_id} 不存在")
    conn.execute(
        """INSERT INTO event_alias(alias, event_id, note, created_at) VALUES (?,?,?,?)
           ON CONFLICT(alias) DO UPDATE SET event_id=excluded.event_id,
             note=excluded.note, created_at=excluded.created_at""",
        (key, int(event_id), note or "", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    return key


def remove(conn: sqlite3.Connection, alias: str) -> int:
    cur = conn.execute("DELETE FROM event_alias WHERE alias=?", (norm(alias),))
    conn.commit()
    return cur.rowcount


def list_all(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT a.alias, a.event_id, a.note, a.created_at, e.name AS event_name
             FROM event_alias a LEFT JOIN events e ON e.id = a.event_id
            ORDER BY a.event_id, a.alias""")]


def resolve(conn: sqlite3.Connection, name: str) -> int | None:
    """事件名 → 已登记的事件 id。

    先精确命中，再退一步做包含匹配（取最长的那条别名），这样「太原金屋大厦火灾
    及后续」「金屋大厦火灾细节曝光」都能落到同一条事件上。
    """
    key = norm(name)
    if not key:
        return None
    row = conn.execute("SELECT event_id FROM event_alias WHERE alias=?", (key,)).fetchone()
    if row:
        return int(row[0])
    best: tuple[int, int] | None = None      # (别名长度, event_id)
    for r in conn.execute("SELECT alias, event_id FROM event_alias"):
        a = str(r[0])
        if len(a) >= 3 and a in key:
            if best is None or len(a) > best[0]:
                best = (len(a), int(r[1]))
    return best[1] if best else None


# ---------------------------------------------------------------- 人工改判覆盖

OVERRIDE_FIELDS = ("name", "sentiment", "risk", "summary", "suggestion", "owner", "place")


def set_override(conn: sqlite3.Connection, event_id: int, field: str,
                 value: str, note: str = "") -> None:
    if field not in OVERRIDE_FIELDS:
        raise ValueError(f"不支持的字段：{field}")
    # 记下第一次覆盖时的原值，撤销时能还原：risk/owner 这类字段 _recompute 不会重算，
    # 只删覆盖记录的话会把人工值永久留在库里。
    if not conn.execute("SELECT 1 FROM event_override WHERE event_id=? AND field=?",
                        (int(event_id), field)).fetchone():
        row = conn.execute(f"SELECT {field} FROM events WHERE id=?",
                           (int(event_id),)).fetchone()
        orig = "" if row is None or row[0] is None else str(row[0])
    else:
        orig = None
    conn.execute(
        """INSERT INTO event_override(event_id, field, value, note, decided_at, orig)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(event_id, field) DO UPDATE SET value=excluded.value,
             note=excluded.note, decided_at=excluded.decided_at""",
        (int(event_id), field, str(value or ""), note or "",
         datetime.now().strftime("%Y-%m-%d %H:%M:%S"), orig))
    conn.commit()
    apply_overrides(conn, event_id)


def clear_override(conn: sqlite3.Connection, event_id: int, field: str | None = None) -> int:
    """撤销人工改判，并把登记时记下的原值写回去。"""
    sql = "SELECT field, orig FROM event_override WHERE event_id=?"
    args: tuple = (int(event_id),)
    if field:
        sql += " AND field=?"
        args = (int(event_id), field)
    rows = conn.execute(sql, args).fetchall()
    for r in rows:
        if r["orig"] is not None:
            conn.execute(f"UPDATE events SET {r['field']}=? WHERE id=?",
                         (r["orig"], int(event_id)))
    if field:
        cur = conn.execute("DELETE FROM event_override WHERE event_id=? AND field=?",
                           (int(event_id), field))
    else:
        cur = conn.execute("DELETE FROM event_override WHERE event_id=?", (int(event_id),))
    conn.commit()
    return cur.rowcount


def apply_overrides(conn: sqlite3.Connection, event_id: int) -> None:
    """把人工覆盖值盖回 events。_recompute 写完之后调用。"""
    rows = conn.execute("SELECT field, value FROM event_override WHERE event_id=?",
                        (int(event_id),)).fetchall()
    if not rows:
        return
    sets = ", ".join(f"{r['field']}=?" for r in rows)
    conn.execute(f"UPDATE events SET {sets} WHERE id=?",
                 (*[r["value"] for r in rows], int(event_id)))
    conn.commit()


# ---------------------------------------------------------------- 配对判定留痕

def decide_pair(conn: sqlite3.Connection, a: int, b: int, verdict: str,
                note: str = "") -> None:
    if verdict not in ("same", "different", "later"):
        raise ValueError("verdict 只能是 same / different / later")
    lo, hi = sorted((int(a), int(b)))
    conn.execute(
        """INSERT INTO event_pair_decision(a_id, b_id, verdict, note, decided_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT(a_id, b_id) DO UPDATE SET verdict=excluded.verdict,
             note=excluded.note, decided_at=excluded.decided_at""",
        (lo, hi, verdict, note or "", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()


def decided_pairs(conn: sqlite3.Connection) -> dict[tuple[int, int], str]:
    return {(int(r[0]), int(r[1])): str(r[2])
            for r in conn.execute("SELECT a_id, b_id, verdict FROM event_pair_decision")}