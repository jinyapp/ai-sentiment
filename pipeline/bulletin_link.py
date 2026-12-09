# -*- coding: utf-8 -*-
"""公告台账 → 事件台账的合流（2026-12-09）。

两套台账并行时，同一场天气会各记一份：公告通道按「日期过程链」切出 11 条，热点
通道按热度+名称相似切出 9 条，79 帖同时挂在两边。不解决对齐，报告里同一场暴雪会
出现两张卡，累计帖数也会被读者当真。

本模块只做三件事，都不改动任何事件判定：
  1. 给每条公告事件生成 ev_key（与 events 同一套规则，见 evkeys.py）；
  2. 按「成员帖重叠」把公告事件链到热点台账的事件上，记进 bulletin_events.event_id
     与 event_link 表（一对多都留着，不丢信息）；
  3. 只有在「一条公告事件 ↔ 一个热点事件」且该事件 ev_key 为空时，才把键回写给
     events —— 一对多的情况（如 #244 混了两场大风）坚决不写，否则等于替它认了个
     错的身份。

不做的事：不搬帖、不删事件、不合并成员。合流是「对齐口径」，不是「合并记录」。
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from datetime import datetime

try:
    from evkeys import build as ev_build
    from evkeys import norm_place
except ImportError:                       # 作为包导入时
    from .evkeys import build as ev_build
    from .evkeys import norm_place

LINK_DDL = """
CREATE TABLE IF NOT EXISTS bulletin_event_link(
    bulletin_id INTEGER NOT NULL,
    event_id    INTEGER NOT NULL,
    overlap     INTEGER DEFAULT 0,
    created_at  TEXT,
    PRIMARY KEY (bulletin_id, event_id)
);
"""

# 最少重叠帖数。2026-12-09 实测：正常配对是 4~15 帖，#27（10-31~11-01）只和 #104
# 重叠 2 帖就写了键，证据太薄。这里用绝对帖数而不是比例——两个台账对同一帖的计数
# 口径不同（公告侧一帖算一条，热点侧可能已归到别的批），比例阈值会随分母漂。
MIN_OVERLAP = 3


def _org(conn: sqlite3.Connection, bid: int) -> str:
    """这条公告事件里出现最多的发布台（气象台/气象局）。"""
    rows = conn.execute(
        """SELECT p.content FROM bulletin_posts b JOIN posts p ON p.id=b.post_id
            WHERE b.bulletin_id=?""", (bid,)).fetchall()
    orgs = Counter()
    for r in rows:
        for m in re.finditer(r"([\u4e00-\u9fa5]{2,10}?(?:气象台|气象局))", r[0] or ""):
            orgs[m.group(1)] += 1
    return orgs.most_common(1)[0][0] if orgs else ""


_WX = ("大风|沙尘|大雾|霾|暴雨|暴雪|寒潮|高温|霜冻|雷电|道路结冰|冰雹|强对流")
_RE_NAME_TYPES = re.compile(rf"((?:{_WX})(?:·(?:{_WX}))*)(?:蓝色|黄色|橙色|红色)预警")


def _primary_type(conn: sqlite3.Connection, bid: int, start: str, types: str,
                  name: str = "") -> str:
    """主灾种：优先取事件名里排第一的那个（event_name 按全程出现次数排序），
    名字里取不到再看开始那天帖子里最多的类型。

    不能把整条过程的所有灾种都塞进键——11-04 那条横跨 5 天、并了 6 种灾种，键会变成
    「大雾+大风+寒潮+暴雪+道路结冰+高温」，跟任何一条实际预警都对不上；也不能只看
    开始那天：10-26 那条开局是霜冻、第二天才转大风，只看开始日会把「太原大风蓝色
    预警」的键写成大雾，两边对不上。
    """
    m = _RE_NAME_TYPES.search(name or "")
    if m:
        first = m.group(1).split("·")[0].strip()
        if first:
            return first
    rows = conn.execute(
        """SELECT p.content FROM bulletin_posts b JOIN posts p ON p.id=b.post_id
            WHERE b.bulletin_id=? AND substr(p.published_at,1,10)=?""", (bid, start)).fetchall()
    cnt = Counter()
    for r in rows:
        for mm in re.finditer(r"(大风|沙尘|大雾|霾|暴雨|暴雪|寒潮|高温|霜冻|雷电|"
                              r"道路结冰|冰雹|强对流)预警", r[0] or ""):
            cnt[mm.group(1)] += 1
    if cnt:
        return cnt.most_common(1)[0][0]
    return (types.split(",")[0] if types else "")


def _local_issuer(org: str) -> str:
    """发布台必须是山西/太原的台站。实测 #21「12月2日大雾黄色预警」被解析成
    「彭水自治县气象台」（重庆），来源是一条外地通稿混进了属地池——这种既不能
    建键，也不该继续算作太原本地过程。"""
    if not org:
        return ""
    if any(x in org for x in ("山西", "太原", "小店", "迎泽", "杏花岭", "尖草坪",
                              "万柏林", "晋源", "清徐", "阳曲", "娄烦", "古交")):
        return org
    return ""


def build_keys(conn: sqlite3.Connection) -> int:
    """给全部公告事件写 ev_key / ev_place。缺发布台或缺本地台站的不建键。"""
    n = 0
    for r in conn.execute(
            "SELECT id, name, start_day, types, areas FROM bulletin_events").fetchall():
        bid, nm, start, types, areas = r[0], r[1] or "", r[2], r[3] or "", r[4] or ""
        ptype = _primary_type(conn, bid, start, types, nm)
        issuer = _local_issuer(_org(conn, bid))
        k = ev_build({"ev_type": "weather",
                      "key_parts": {"issuer": issuer, "types": ptype, "date": start},
                      "place": areas},
                     start)
        conn.execute("UPDATE bulletin_events SET ev_key=?, ev_place=? WHERE id=?",
                     (k["ev_key"], k["ev_place"], bid))
        n += 1
    conn.commit()
    return n


def link(conn: sqlite3.Connection) -> dict:
    """按成员帖重叠对齐到 events。返回统计，便于验收。"""
    conn.executescript(LINK_DDL)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    overlap: dict[int, list[tuple[int, int]]] = {}
    for r in conn.execute(
            """SELECT b.bulletin_id, ep.event_id, COUNT(*) c
                 FROM bulletin_posts b JOIN event_posts ep ON ep.post_id=b.post_id
                GROUP BY b.bulletin_id, ep.event_id""").fetchall():
        overlap.setdefault(int(r[0]), []).append((int(r[1]), int(r[2])))

    conn.execute("DELETE FROM bulletin_event_link")
    one_to_one: list[tuple[int, int]] = []
    multi = 0
    for bid, hits in overlap.items():
        for eid, c in hits:
            conn.execute(
                "INSERT OR IGNORE INTO bulletin_event_link(bulletin_id,event_id,overlap,"
                "created_at) VALUES (?,?,?,?)", (bid, eid, c, now))
        # 一条公告事件可能横跨两个热点事件（#244 就是两场天气并成一条），这时
        # event_id 取重叠最多的那条，只做展示线索，不作为身份依据。
        best = max(hits, key=lambda x: x[1])
        conn.execute("UPDATE bulletin_events SET event_id=? WHERE id=?", (best[0], bid))
        if len({e for e, _ in hits}) == 1:
            one_to_one.append((bid, best[0]))
        else:
            multi += 1
    conn.commit()

    # 「一对一」要双向看：公告事件只能挂一个热点事件，热点事件也只能被一条公告
    # 事件认领。只看前者会漏掉 #244 —— 它同时被 #18（11-15~19）和 #19（11-20~23）
    # 认领，是两场天气并成一条，给谁写键都等于替它认了个错身份。
    owners: dict[int, set[int]] = {}
    for bid, hits in overlap.items():
        if len({e for e, _ in hits}) == 1:
            owners.setdefault(hits[0][0], set()).add(bid)
    cnt = {(b, e): c for b, hits in overlap.items() for e, c in hits}
    one_to_one = [(b, e) for e, bs in owners.items() if len(bs) == 1 for b in bs
                  if cnt.get((b, e), 0) >= MIN_OVERLAP]
    multi_b = sum(1 for hits in overlap.values() if len({e for e, _ in hits}) > 1)
    multi_e = sum(1 for bs in owners.values() if len(bs) > 1)
    multi = multi_b + multi_e
    # 「名字是预警」这条不能省：12-06 那条公告按帖子重叠对到了 #560「太原初雪清雪
    # 除冰与交通保障」（524 帖的综合话题），把天气身份写给它会污染那条事件的语义。
    wrote = 0
    for bid, eid in one_to_one:
        row = conn.execute(
            "SELECT ev_key, ev_place FROM bulletin_events WHERE id=?", (bid,)).fetchone()
        if not row or not row[0]:
            continue
        nm = conn.execute("SELECT name FROM events WHERE id=?", (eid,)).fetchone()
        if not nm or "预警" not in (nm[0] or ""):
            continue
        cur = conn.execute(
            """UPDATE events SET ev_key=?, ev_type=COALESCE(ev_type,'weather'),
                      ev_place=COALESCE(ev_place, ?)
                WHERE id=? AND (ev_key IS NULL OR ev_key='')""",
            (row[0], row[1], eid))
        wrote += cur.rowcount
    conn.commit()

    # 门槛提高后，上一轮写进去的键可能已经失去依据（#104 就是重叠 2 帖写的）。
    # 只撤「键值确实等于某条公告事件、且本轮没有通过门槛的配对」的那些，避免误伤
    # 以后由别的通道写的键。
    qualified = {(b, e) for b, e in one_to_one}
    revoked = 0
    for bid, eid in [(b, e) for b in overlap for e, c in overlap[b]]:
        if (bid, eid) in qualified:
            continue
        row = conn.execute("SELECT ev_key FROM bulletin_events WHERE id=?", (bid,)).fetchone()
        if not row or not row[0]:
            continue
        cur = conn.execute("UPDATE events SET ev_key=NULL WHERE id=? AND ev_key=?",
                           (eid, row[0]))
        revoked += cur.rowcount
    conn.commit()
    return {"with_overlap": len(overlap), "pairs": sum(len(v) for v in overlap.values()),
            "one_to_one": len(one_to_one), "multi": multi,
            "events_keyed": wrote, "revoked": revoked}


def main() -> int:
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    import db
    try:
        import bulletin as _bul
    except ImportError:
        from . import bulletin as _bul
    conn = db.get_conn()
    _bul.ensure_schema(conn)          # 补 ev_key / ev_place / event_id 三列（幂等）
    n = build_keys(conn)
    st = link(conn)
    print(f"[bulletin_link] 公告事件 {n} 条已生成身份键")
    print(f"[bulletin_link] 与热点台账有重叠 {st['with_overlap']} 条，配对数 {st['pairs']}，"
          f"一对多 {st['multi']}，回写事件键 {st['events_keyed']} 个，"
          f"撤回 {st.get('revoked', 0)} 个")
    for r in conn.execute(
            """SELECT b.id,b.name,b.ev_key,b.event_id,e.name,e.ev_key
                 FROM bulletin_events b LEFT JOIN events e ON e.id=b.event_id
                ORDER BY b.start_day DESC""").fetchall():
        print(f"  #{r[0]} {r[1][:22]} → {r[2] or '无键'} | 事件 {r[3] or '-'}"
              f" {str(r[4] or '')[:18]}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())