# -*- coding: utf-8 -*-
"""公告通道：把气象预警这类结构化通稿单独识别、单独建账。

为什么单独做一条通道（2026-12-09）：
现有归组按热度取前 300 帖送模型，气象预警是官方通稿，互动量天然低，永远排不进
候选池。实测全库太原本地预警帖 472 条，只有 79 条（16.7%）进了事件台账——不是
判错，是压根没进过归组。放宽热度门槛会把模型注意力摊薄，代价更大，所以分流：
热点通道不动，公告通道用规则识别、不看热度。

口径（2026-12-09 与用户确认）：
- 只做气象预警；停水停电实测全库仅 1 条候选，不为其设计身份键
- 属地三档：local（含太原及所辖县区）/ prov（山西省级但不含太原，丢弃）/
  other（外地，丢弃）；unknown 不入账
- 建键：属地 + 日期过程链（相邻不超过 2 天、整条跨度不超过 4 天）+ 灾种集合
- 等级取该过程内最高；一条帖也建事件，不设热度门槛

本阶段只写 bulletin_* 两张独立表，不碰 events / event_posts，可随时丢弃重来。

用法：
    python pipeline/bulletin.py --build --days 30          # 近 30 天重建
    python pipeline/bulletin.py --build --since 2026-11-01 # 指定起点重建
    python pipeline/bulletin.py --show --days 30           # 只看结果不写库
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "sentiment.db"

EV_TYPE = "气象预警"
TYPES = ("雷暴大风", "大风", "寒潮", "大雾", "沙尘", "暴雪", "道路结冰", "霾",
         "高温", "雷电", "冰雹", "霜冻", "干旱", "森林火险", "强对流", "暴雨")
LEVELS = ("蓝色", "黄色", "橙色", "红色")
RANK = {"蓝色": 1, "黄色": 2, "橙色": 3, "红色": 4, "": 0}

TY_CITY = ("太原市", "太原")
TY_DIST = ("小店区", "小店", "迎泽区", "迎泽", "杏花岭", "尖草坪", "万柏林",
           "晋源区", "晋源", "清徐", "阳曲", "娄烦", "古交")
OTHER_SX = ("大同", "朔州", "忻州", "吕梁", "晋中", "阳泉", "长治", "晋城",
            "临汾", "运城")

RE_SIGNAL = re.compile(r"(?P<t>" + "|".join(TYPES) + r")(?P<l>" + "|".join(LEVELS) + r")?预警")
RE_DATE = re.compile(r"(?P<y>\d{4})\s*年\s*(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*日")
RE_ORG = re.compile(r"([\u4e00-\u9fa5]{2,10}?(?:气象台|气象局))")
# 属地判定用的宽窗口：贪婪多取几个字，避免「山西省气象台」被截成「省气象台」后看不出省份
RE_ORG_CTX = re.compile(r"([\u4e00-\u9fa5]{2,12}(?:气象台|气象局))")
NEUTRAL_ORG = ("中央气象台", "国家气象中心", "中央气象局")
RE_AREA = re.compile(r"预警区域[:：]?\s*([^\n。；;]{2,100})")

GAP_DAYS = 2      # 相邻两次预警间隔不超过 2 天算同一次过程
SPAN_DAYS = 4     # 单条过程跨度上限；不设上限时实测会滚成 16 天 / 182 帖的巨物


# ---------------------------------------------------------------- 解析

def tier_of(text: str, org_ctx: str = "") -> str:
    """属地三档。不看 posts.is_local：官方通稿常写「全市」「所有乡、镇（街道）」，
    正文没有地名字面，会被物化列判成非属地。

    发布台优先做否决：外地台站（如「彭水自治县气象台」）的原文转发，正文里的
    乡镇名常与山西地市撞名（彭水有「大同乡」「太原乡」），只按正文判会误判成本地。
    中央台站不表态，交回正文判断。
    """
    if org_ctx and not any(n in org_ctx for n in NEUTRAL_ORG) \
            and not ("山西" in org_ctx or "太原" in org_ctx
                     or any(t in org_ctx for t in OTHER_SX)
                     or any(t in org_ctx for t in TY_DIST)):
        return "other"
    if any(t in text for t in TY_CITY) or any(t in text for t in TY_DIST):
        return "local"
    if any(t in text for t in OTHER_SX):
        return "other"
    if "山西" in text:
        return "prov"
    return "unknown"


def parse_signal(content: str, published_at: str) -> dict | None:
    """从一条帖的正文里解析预警要素；不是预警原文则返回 None。"""
    text = (content or "").replace("\u3000", " ")
    m = RE_SIGNAL.search(text)
    if not m:
        return None
    pub_day = (published_at or "")[:10]
    dm = RE_DATE.search(text)
    if dm:
        day = f"{int(dm.group('y')):04d}-{int(dm.group('m')):02d}-{int(dm.group('d')):02d}"
        from_text = True
    else:
        day, from_text = pub_day, False
    # 正文里的日期可能是预报目标（「预计 23 日」），超前太多就用发布日兜底
    try:
        if from_text and (date.fromisoformat(day) - date.fromisoformat(pub_day)).days > 7:
            day, from_text = pub_day, False
    except (ValueError, TypeError):
        day, from_text = pub_day, False
    area = RE_AREA.search(text)
    org = RE_ORG.search(text)
    org_name = org.group(1) if org else ""
    ctx = RE_ORG_CTX.search(text)
    return {
        "type": m.group("t"),
        "level": m.group("l") or "",
        "day": day,
        "from_text": from_text,
        "org": org_name,
        "area": area.group(1).strip()[:80] if area else "",
        "tier": tier_of(text, ctx.group(1) if ctx else ""),
    }


# ---------------------------------------------------------------- 建键

def build_events(parsed: list[dict], gap_days: int = GAP_DAYS,
                 span_days: int = SPAN_DAYS) -> list[dict]:
    """按日期过程链聚成事件。parsed 需已按 day 升序。"""
    events: list[dict] = []
    cur: dict | None = None
    for p in parsed:
        if cur is None:
            cur = _new_cluster(p)
            continue
        gap = (date.fromisoformat(p["day"]) - date.fromisoformat(cur["days"][-1])).days
        span = (date.fromisoformat(p["day"]) - date.fromisoformat(cur["start"])).days
        if gap <= gap_days and span <= span_days:
            cur["days"].append(p["day"])
            cur["posts"].append(p)
            cur["types"][p["type"]] += 1
            if RANK[p["level"]] > RANK[cur["level"]]:
                cur["level"] = p["level"]
            if p["area"]:
                cur["areas"].add(p["area"][:40])
        else:
            events.append(cur)
            cur = _new_cluster(p)
    if cur:
        events.append(cur)
    return events


def _new_cluster(p: dict) -> dict:
    return {"start": p["day"], "days": [p["day"]], "posts": [p],
            "types": Counter({p["type"]: 1}), "level": p["level"],
            "areas": {p["area"][:40]} if p["area"] else set()}


def event_name(ev: dict) -> str:
    d0 = date.fromisoformat(ev["days"][0])
    d1 = date.fromisoformat(ev["days"][-1])
    span = f"{d0.month}月{d0.day}日" if d0 == d1 else f"{d0.month}月{d0.day}日至{d1.month}月{d1.day}日"
    types = "·".join(t for t, _ in ev["types"].most_common(3))
    return f"{span}{types}{ev['level']}预警"


def event_key(ev: dict) -> str:
    types = "-".join(sorted(ev["types"]))
    return f"{EV_TYPE}|{ev['days'][0]}|{ev['days'][-1]}|{types}|{ev['level']}"


# ---------------------------------------------------------------- 落库

DDL = """
CREATE TABLE IF NOT EXISTS bulletin_events(
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT UNIQUE,
    name        TEXT,
    ev_type     TEXT,
    start_day   TEXT,
    end_day     TEXT,
    types       TEXT,
    level       TEXT,
    tier        TEXT,
    posts_total INTEGER DEFAULT 0,
    heat_total  INTEGER DEFAULT 0,
    platforms   TEXT,
    areas       TEXT,
    status      TEXT DEFAULT 'open',
    ev_key      TEXT,
    ev_place    TEXT,
    event_id    INTEGER,
    created_at  TEXT,
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS bulletin_posts(
    bulletin_id INTEGER NOT NULL,
    post_id     TEXT NOT NULL,
    day         TEXT,
    PRIMARY KEY (bulletin_id, post_id)
);
CREATE INDEX IF NOT EXISTS ix_bulletin_start ON bulletin_events(start_day);
CREATE INDEX IF NOT EXISTS ix_bulletin_post ON bulletin_posts(post_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    # 2026-12-09 合流：身份键 + 对齐到热点台账的事件 id。老库用 ALTER 补，不动已有数据。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bulletin_events)")}
    for col, ddl in (("ev_key", "TEXT"), ("ev_place", "TEXT"), ("event_id", "INTEGER")):
        if col not in cols:
            conn.execute(f"ALTER TABLE bulletin_events ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_bulletin_evkey ON bulletin_events(ev_key)")
    conn.commit()


def load_posts(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT p.id, p.platform, p.published_at, p.content, p.comment_count,
                  p.liked_count, p.keyword
             FROM posts p
            WHERE p.published_at >= ? AND p.content LIKE '%预警%'
            ORDER BY p.published_at""", (since,)).fetchall()


def write_events(conn: sqlite3.Connection, events: list[dict], since: str) -> int:
    """since 之后的公告事件整体替换（幂等），更早的不动。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 正文里的预警日期可能早于重建起点（例如 12 月采集到 10 月旧预警），
    # 仅按 start_day 删除会留下同 key 旧行，随后 INSERT 触发 UNIQUE 冲突。
    keys = [event_key(ev) for ev in events]
    old = [r[0] for r in conn.execute(
        "SELECT id FROM bulletin_events WHERE start_day >= ?", (since,)).fetchall()]
    old += [r[0] for r in conn.execute(
        "SELECT id FROM bulletin_events WHERE key IN (%s)" % ",".join("?" * len(keys)),
        keys).fetchall()] if keys else []
    for bid in set(old):
        conn.execute("DELETE FROM bulletin_posts WHERE bulletin_id=?", (bid,))
    conn.execute("DELETE FROM bulletin_events WHERE start_day >= ?", (since,))
    if keys:
        conn.execute("DELETE FROM bulletin_events WHERE key IN (%s)" % ",".join("?" * len(keys)), keys)
    for ev in events:
        k = event_key(ev)
        heat = sum((p.get("comments") or 0) + (p.get("likes") or 0) for p in ev["posts"])
        cur = conn.execute(
            """INSERT INTO bulletin_events(key, name, ev_type, start_day, end_day, types,
                   level, tier, posts_total, heat_total, platforms, areas,
                   status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (k, event_name(ev), EV_TYPE, ev["days"][0], ev["days"][-1],
             ",".join(sorted(ev["types"])), ev["level"], "local",
             len(ev["posts"]), heat,
             "·".join(sorted({p["platform"] for p in ev["posts"]})),
             "；".join(sorted(ev["areas"])[:5])[:200], "open", now, now))
        bid = int(cur.lastrowid)
        conn.executemany(
            "INSERT OR IGNORE INTO bulletin_posts(bulletin_id, post_id, day) VALUES (?,?,?)",
            [(bid, p["pid"], p["day"]) for p in ev["posts"]])
    conn.commit()
    return len(events)


def collect(conn: sqlite3.Connection, since: str) -> tuple[list[dict], Counter]:
    rows = load_posts(conn, since)
    parsed, stats = [], Counter()
    for r in rows:
        p = parse_signal(r["content"], r["published_at"])
        if not p:
            stats["unparsed"] += 1
            continue
        stats[f"tier_{p['tier']}"] += 1
        if p["tier"] != "local":
            continue
        p.update(pid=r["id"], platform=r["platform"], comments=r["comment_count"] or 0,
                 likes=r["liked_count"] or 0)
        parsed.append(p)
    parsed.sort(key=lambda x: (x["day"], x["type"]))
    stats["local"] = len(parsed)
    return build_events(parsed), stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true", help="重建并写库")
    ap.add_argument("--show", action="store_true", help="只看结果，不写库")
    ap.add_argument("--days", type=int, default=30, help="近 N 天（与 --since 二选一）")
    ap.add_argument("--since", default=None, help="重建起点 YYYY-MM-DD")
    args = ap.parse_args()
    since = args.since or (date.today() - timedelta(days=args.days)).isoformat()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        ensure_schema(conn)
        events, stats = collect(conn, since)
        print(f"[bulletin] 起点 {since}：解析预警 {stats['local']} 条本地"
              f"（unparsed {stats['unparsed']}，prov {stats['tier_prov']}，"
              f"other {stats['tier_other']}，unknown {stats['tier_unknown']}）")
        print(f"[bulletin] 建出事件 {len(events)} 条")
        for ev in events:
            print(f"    {ev['days'][0]}~{ev['days'][-1]}  {event_name(ev):26} "
                  f"{len(ev['posts']):3}帖  {sorted({p['platform'] for p in ev['posts']})}")
        if args.build:
            n = write_events(conn, events, since)
            print(f"[bulletin] 已写库 {n} 条（bulletin_events / bulletin_posts）")
        else:
            print("[bulletin] 未写库（加 --build 才落库）")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())