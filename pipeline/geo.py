# coding=utf-8
"""
区域归因（2026-10-28）：把属地帖/事件归到太原 10 区县，供区域热力图使用。

口径：
- 窗口 = 以 day 结尾的滚动 7 天（与事件台账追踪窗口一致；单日每区负面常常
  只有 0~2 条，按天看地图会很空）；
- 归因两级：区县词直接命中（含属地兜底词库的谐音变体）> 地标折算
  （config/word_libs/地标归区.txt，可编辑）；
- **不据关键词猜**：两级都未命中的帖子归「未定位」，比例在页面显式标注——
  约 6 成帖发帖人不提地名，这是客观事实，不硬归。

CLI:
    python pipeline/geo.py --day 2026-10-27 --show
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 标准区县名（与 web/data/geo.json 的 properties.name 一致）
DISTRICTS = ["小店区", "迎泽区", "杏花岭区", "尖草坪区", "万柏林区",
             "晋源区", "清徐县", "阳曲县", "娄烦县", "古交市"]

# 区县别名（与属地兜底词库「行政区划」档的谐音/错字变体一致）
_ALIAS: dict[str, list[str]] = {
    "小店区": ["小店", "小典"],
    "迎泽区": ["迎泽", "迎责"],
    "杏花岭区": ["杏花岭", "杏华岭"],
    "万柏林区": ["万柏林", "万伯林"],
    "尖草坪区": ["尖草坪", "尖草平"],
    "晋源区": ["晋源"],
    "清徐县": ["清徐"],
    "阳曲县": ["阳曲"],
    "娄烦县": ["娄烦"],
    "古交市": ["古交"],
}

LM_FILE = Path(__file__).resolve().parent.parent / "config" / "word_libs" / "地标归区.txt"
_lm: list[tuple[str, str]] | None = None


def _load_landmarks() -> list[tuple[str, str]]:
    """地标 → 区县表。格式「地标=区县」，跨区地标（汾河等）不入表。"""
    global _lm
    if _lm is None:
        pairs: list[tuple[str, str]] = []
        if LM_FILE.exists():
            for ln in LM_FILE.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, _, v = ln.partition("=")
                k, v = k.strip(), v.strip()
                if k and v in DISTRICTS:
                    pairs.append((k, v))
        # 长词优先（晋祠路 先于 晋祠），避免短词抢命中
        pairs.sort(key=lambda p: -len(p[0]))
        _lm = pairs
    return _lm


def district_of(text: str) -> str | None:
    """正文 → 区县名；归不了返回 None（归「未定位」，不猜）。"""
    t = str(text or "").lower()
    for d in DISTRICTS:
        if d[:-1] in t or d in t:        # 「小店」与「小店区」都算
            return d
        for v in _ALIAS.get(d, []):
            if v in t:
                return d
    for lm, d in _load_landmarks():
        if lm in t:
            return d
    return None


def build(conn: sqlite3.Connection, day: str, days: int = 7, drill: bool = False) -> dict:
    """滚动 days 天窗口的区域归因。districts 覆盖全部 10 区县（0 值也在）。

    drill=True 时每个区县附带 refs（代表帖至多 8 条，按热度）——供页面热力图
    点击下钻「看原帖」。refs 只进 drill.js，不进 reports.js（见 report._build_drill）。
    """
    end_excl = (datetime.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
    start = (datetime.fromisoformat(day) - timedelta(days=days - 1)).strftime("%Y-%m-%d 00:00:00")

    from crawl_common import is_shudi_text

    dist: dict[str, dict] = {d: {"posts": 0, "neg": 0, "pos": 0, "heat": 0,
                                 "singles": 0, "events": []} for d in DISTRICTS}
    total_local = attributed = 0
    post2dist: dict[str, str] = {}
    event_ids: set[int] = set()

    # ---- 帖子归区 ----
    rows = conn.execute(
        """SELECT p.id, p.content, p.liked_count, p.comment_count, p.share_count,
                  p.platform, p.url, p.published_at, a.sentiment
             FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
            WHERE p.published_at >= ? AND p.published_at < ?
              AND p.content IS NOT NULL AND p.content != ''""",
        (start, end_excl)).fetchall()
    for r in rows:
        if not is_shudi_text(r["content"]):
            continue
        total_local += 1
        d = district_of(r["content"])
        if not d:
            continue
        attributed += 1
        post2dist[r["id"]] = d
        cell = dist[d]
        cell["posts"] += 1
        heat = (r["liked_count"] or 0) + (r["comment_count"] or 0) + (r["share_count"] or 0)
        cell["heat"] += heat
        s = (r["sentiment"] or "").lower()
        if drill:
            _body = re.sub(r"\s+", " ", str(r["content"] or "")).strip()
            cell.setdefault("refs", []).append({
                # i = 帖 id：report._build_drill 去重字典需要（id → 帖对象）
                "i": r["id"],
                "p": r["platform"], "t": str(r["published_at"] or ""), "u": r["url"] or "",
                "s": s[:3] if s in ("neg", "negative", "pos", "positive", "neu", "neutral") else "",
                "h": heat,
                # 与 report._ref 同口径：150 字 + 截断省略号（2026-11-13 二改，原 90 字）
                "c": _body[:150] + ("…" if len(_body) > 150 else ""),
            })
        if s in ("neg", "negative"):
            cell["neg"] += 1
        elif s in ("pos", "positive"):
            cell["pos"] += 1

    # ---- 事件归区（成员帖多数票：一个事件可出现在多个区，按成员帖所在区计数）----
    ev_rows = conn.execute(
        """SELECT ep.event_id, ep.post_id, p.content
             FROM event_posts ep JOIN posts p ON p.id = ep.post_id
             JOIN events e ON e.id = ep.event_id
            WHERE p.published_at >= ? AND p.published_at < ?
              AND COALESCE(e.scope,-1) <> 0""",   # 非属地事件不归区（2026-12-17，事件822剧情帖混入）
        (start, end_excl)).fetchall()
    ev_posts: dict[int, list[str]] = {}
    for r in ev_rows:
        d = post2dist.get(r["post_id"]) or district_of(r["content"])
        if d:
            ev_posts.setdefault(r["event_id"], []).append(d)
    ev_meta = {r["id"]: dict(r) for r in conn.execute(
        f"""SELECT id, name, sentiment, risk, heat_total, first_day, last_day
              FROM events WHERE id IN ({','.join('?' * len(ev_posts))})""",
        sorted(ev_posts))} if ev_posts else {}
    # 事件成员帖 id 集合（供「单帖负面」统计排除）
    in_event_ids: set = set()
    if ev_posts:
        for r in conn.execute(
                f"SELECT DISTINCT post_id FROM event_posts WHERE event_id IN ({','.join('?' * len(ev_posts))})",
                sorted(ev_posts)):
            in_event_ids.add(r["post_id"])
    for eid, dlist in ev_posts.items():
        m = ev_meta.get(eid)
        if not m:
            continue
        by_d: dict[str, int] = {}
        for d in dlist:
            by_d[d] = by_d.get(d, 0) + 1
        main_d = max(by_d, key=by_d.get)
        dist[main_d]["events"].append({
            "eid": eid, "name": m["name"], "sentiment": m["sentiment"] or "",
            "risk": m["risk"] or "", "posts": len(dlist), "day_index": None,
            "first_day": m["first_day"], "last_day": m["last_day"],
            "heat": m["heat_total"] or 0,
        })
        event_ids.add(eid)

    # ---- 单帖负面（不在任何事件里的负面帖）----
    seen_neg = set()
    for r in rows:
        if post2dist.get(r["id"]) is None:
            continue
        s = (r["sentiment"] or "").lower()
        if s not in ("neg", "negative") or r["id"] in in_event_ids or r["id"] in seen_neg:
            continue
        seen_neg.add(r["id"])
        dist[post2dist[r["id"]]]["singles"] += 1

    for d in DISTRICTS:
        dist[d]["events"].sort(key=lambda e: -e["heat"])
        if drill:
            # 全量保留（≤1000 保险丝；实测单区 7 天峰值 ~640 条，实际等于全量）：
            # 页面弹层有分页/检索，用户要求全部可看（2026-11-13）
            refs = dist[d].pop("refs") if "refs" in dist[d] else []
            refs.sort(key=lambda x: -x.get("h", 0))
            dist[d]["refs"] = refs[:1000]

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "day": day,
        "window": {"start": start[:10], "end": day, "days": days},
        "total_local": total_local,
        "attributed": attributed,
        "unattributed": total_local - attributed,
        "districts": dist,
    }


def summarize_md(geo: dict, topn: int = 5) -> list[str]:
    """md 小节：按负面数排 topN 区县表。"""
    ds = sorted(geo["districts"].items(), key=lambda kv: (-kv[1]["neg"], -kv[1]["posts"]))
    lines = [f"区域归因（近 {geo['window']['days']} 天）：属地帖 {geo['total_local']} 条，"
             f"可归因 {geo['attributed']} 条（**{100 * geo['attributed'] / max(geo['total_local'], 1):.0f}%**，"
             f"其余未定位——发帖人未提地名，不据关键词硬归）。页面端有区域热力图。", ""]
    lines += ["| 区县 | 帖数 | 负面 | 热点事件 |", "|---|---|---|---|"]
    shown = 0
    for d, c in ds:
        if not c["posts"] or shown >= topn:
            continue
        shown += 1
        evs = "、".join(f"{e['name'][:14]}" for e in c["events"][:2]) or "-"
        lines.append(f"| {d} | {c['posts']} | {c['neg']} | {evs} |")
    if not shown:
        lines.append("| （近 7 天无可归因帖子） | - | - | - |")
    lines.append("")
    return lines


# ---------------- CLI ----------------

def main() -> int:
    import argparse
    from db import get_conn
    ap = argparse.ArgumentParser(description="区域归因（太原 10 区县）")
    ap.add_argument("--day", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    geo = build(conn, args.day, args.days)
    conn.close()
    if args.show:
        print(f"窗口 {geo['window']['start']} ~ {geo['window']['end']} · "
              f"属地帖 {geo['total_local']} · 归因 {geo['attributed']}")
        for d, c in sorted(geo["districts"].items(), key=lambda kv: (-kv[1]["neg"], -kv[1]["posts"])):
            evs = "、".join(e["name"][:14] for e in c["events"][:2]) or "-"
            print(f"  {d}：帖 {c['posts']:3} · 负 {c['neg']:2} · 单帖负 {c['singles']} · {evs}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
