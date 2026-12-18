# -*- coding: utf-8 -*-
"""热度快速上升自动识别：今天哪些事件的声量比自己的基线突然抬升。

与 resurgence.py 的分工
----------------------
resurgence 抓「静默几天后又回来」的回流；
hot_rise 抓「一直在，但今天突然比平时高一大截」以及「新事件一上来就是一大波」。
两者都只报负面/高风险事件，避免把初雪、美景、热梗这类正面高峰当风险推给读者。

判据（全部可解释、可回测，不用模型）
----------------------------------
1. 既有事件升温：近 7 天里该事件至少 3 天有帖，形成中位数基线；
   当日新帖 ≥ max(RISE_MIN_POSTS, 基线中位数 × RISE_MULT)。
2. 新事件骤起：首日就是当天，当日新帖 ≥ BURST_MIN_POSTS。
3. 两道通用闸门：
   - worth：负面/偏负/争议/维权，或风险=高（正面高热一律不报）；
   - 当日必须有采集（collected_days），否则「涨」可能是补采假象；
   - digest（多起/多地综述）不报——它不是一件具体的事。

阈值用 `--backtest` 在历史 event_days 快照上跑出来，不要凭感觉调。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date, timedelta
from statistics import median

BASE_DAYS = 7           # 基线窗口（自然日，不含当日）
MIN_BASE_POINTS = 3     # 基线至少要有几天真实有帖，才算「有自己的节奏」
RISE_MIN_POSTS = 5      # 当日新帖绝对下限（防 1→3 这种小基数倍数虚高）
RISE_MULT = 2.0         # 当日新帖 / 基线中位数的倍数门槛
BURST_MIN_POSTS = 10    # 新事件首日骤起的帖数下限
NEG_WORDS = ("负面", "偏负", "不满", "质疑", "担忧", "争议", "维权", "吐槽",
             "愤怒", "焦虑", "投诉", "抱怨", "求证", "警示")
HIGH_RISK = "高"


def _worth(ev) -> bool:
    """负面/争议/维权，或高风险，才值得作为「热度快速上升」上报。"""
    s = str(ev["sentiment"] or "")
    if any(w in s for w in NEG_WORDS):
        return True
    return str(ev["risk"] or "").strip() == HIGH_RISK


def _risk(ev) -> str:
    """归一到 高/中/低，避免 0.75 这种分数混进文案。"""
    try:
        from event_lifecycle import norm_risk
    except ImportError:
        from .event_lifecycle import norm_risk
    return norm_risk(ev["risk"])


def _collected(conn: sqlite3.Connection) -> set[str]:
    """全平台有采集入库的日期集合（与 resurgence 同口径）。"""
    try:
        from resurgence import collected_days
    except ImportError:
        from .resurgence import collected_days
    return collected_days(conn)


def _history(conn: sqlite3.Connection, eid: int, day: str) -> list[dict]:
    rows = conn.execute(
        """SELECT day, COALESCE(new_posts,0) n, COALESCE(day_heat,0) h
             FROM event_days WHERE event_id=? AND day<=? ORDER BY day""",
        (eid, day)).fetchall()
    return [{"day": r[0], "n": int(r[1]), "h": int(r[2])} for r in rows]


def detect(conn: sqlite3.Connection, day: str, *, base_days: int = BASE_DAYS,
           min_base: int = MIN_BASE_POINTS, rise_min: int = RISE_MIN_POSTS,
           rise_mult: float = RISE_MULT, burst_min: int = BURST_MIN_POSTS,
           require_negative: bool = True) -> list[dict]:
    """返回 day 当日触发「热度快速上升」的事件，按当日新帖数降序。

    一条事件当天最多一条结果：既有升温与首日骤起互斥（后者只在 first_day==day 时走）。
    """
    day = day[:10]
    have = _collected(conn)
    if day not in have:
        return []                      # 当日全平台零入库，不判断「上升」
    since = (date.fromisoformat(day) - timedelta(days=base_days)).isoformat()
    evs = conn.execute(
        """SELECT id, name, name_latest, sentiment, risk, first_day, status, digest
             FROM events""").fetchall()
    out: list[dict] = []
    for ev in evs:
        eid = int(ev["id"])
        if int(ev["digest"] or 0):
            continue                    # 综述类不是一件具体的事
        if require_negative and not _worth(ev):
            continue
        hist = _history(conn, eid, day)
        today = next((r for r in hist if r["day"] == day), None)
        if not today or today["n"] <= 0:
            continue
        prior = [r for r in hist if since <= r["day"] < day and r["n"] > 0]
        # 名称必须与日报「负面/热点事件卡」同源（都取 events.name = 台账首次定名）。
        # 2026-12-16 修：原取 name_latest（本期模型新表述），导致本节写「吕梁服刑人员**狱内**身亡」、
        # 下方事件卡写「吕梁服刑人员身亡」——同一件事两个名字，前端按名字下钻全部落空。
        # name_latest 仍保留在事件详情块里作对照，不在这里抢标题位。
        name = str(ev["name"] or ev["name_latest"])
        hit = None
        if len(prior) >= min_base:
            base_n = median(r["n"] for r in prior)
            need = max(rise_min, base_n * rise_mult)
            if today["n"] >= need:
                base_h = median(r["h"] for r in prior)
                hit = {
                    "event_id": eid, "name": name, "day": day, "kind": "升温",
                    "new_posts": today["n"], "base_posts": round(base_n, 1),
                    "base_days": len(prior), "mult": round(today["n"] / base_n, 1) if base_n else None,
                    "day_heat": today["h"], "base_heat": round(base_h, 1),
                    "risk": _risk(ev), "sentiment": str(ev["sentiment"] or ""),
                    "first_day": str(ev["first_day"] or ""), "status": str(ev["status"] or ""),
                }
        elif str(ev["first_day"] or "")[:10] == day and today["n"] >= burst_min:
            hit = {
                "event_id": eid, "name": name, "day": day, "kind": "骤起",
                "new_posts": today["n"], "base_posts": None, "base_days": 0, "mult": None,
                "day_heat": today["h"], "base_heat": None,
                "risk": _risk(ev), "sentiment": str(ev["sentiment"] or ""),
                "first_day": str(ev["first_day"] or ""), "status": str(ev["status"] or ""),
            }
        if hit:
            out.append(hit)
    out.sort(key=lambda x: -x["new_posts"])
    return out


def line(h: dict) -> str:
    """一行文案，进日报报头就是这个形态。"""
    if h["kind"] == "升温" and h["base_posts"] is not None:
        mult = f"约 {h['mult']} 倍" if h["mult"] else "由零起量"
        return (f"**{h['name']}** 今日 **{h['new_posts']} 帖**，"
                f"是近 7 日基线（中位 {h['base_posts']:g} 帖）的 {mult}，"
                f"事件标记 {h['sentiment']}／{h['risk']}风险")
    return (f"**{h['name']}** 首日即 **{h['new_posts']} 帖**，热度 {h['day_heat']}，"
            f"事件标记 {h['sentiment']}／{h['risk']}风险")


# ---------------- CLI ----------------

def _backtest(argv: list[str]) -> None:
    from db import get_conn
    conn = get_conn()
    conn.row_factory = sqlite3.Row
    since = argv[0] if argv else "2026-09-01"
    until = argv[1] if len(argv) > 1 else "2026-12-31"
    print(f"热度快速上升回测（{since} ~ {until}，负面/高风险，已排除无采集日）\n")
    days = [r[0] for r in conn.execute(
        "SELECT DISTINCT day FROM event_days WHERE day>=? AND day<=? ORDER BY day",
        (since, until))]
    total = 0
    for d in days:
        hits = detect(conn, d)
        if not hits:
            continue
        total += len(hits)
        print(f"{d}  {len(hits)} 条")
        for h in hits:
            print("  - " + line(h))
    print(f"\n合计 {total} 条 / {len(days)} 个有数据的日子")

    print("\n阈值敏感性（rise_min × rise_mult，命中条数）")
    print("  min\\mult " + "  ".join(f"{m:>5.1f}" for m in (1.5, 2.0, 2.5, 3.0)))
    for mn in (3, 5, 8):
        row = []
        for mult in (1.5, 2.0, 2.5, 3.0):
            n = sum(len(detect(conn, d, rise_min=mn, rise_mult=mult)) for d in days)
            row.append(f"{n:>5}")
        print(f"  {mn:>7}  " + "  ".join(row))


def _day(argv: list[str]) -> None:
    from db import get_conn
    day = argv[0] if argv else date.today().isoformat()
    conn = get_conn()
    conn.row_factory = sqlite3.Row
    hits = detect(conn, day)
    print(f"{day} 热度快速上升 {len(hits)} 条")
    for h in hits:
        print("  - " + line(h))
    print(json.dumps(hits, ensure_ascii=False))


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if args and args[0] == "--backtest":
        _backtest(args[1:])
    else:
        _day(args)
