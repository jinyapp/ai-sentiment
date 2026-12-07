"""二次发酵告警：事件静默若干天后重新被打起来，要在日报头提醒。

治理背景（2026-12-07）
--------------------
事件连续 COOL_DAYS(3) 天无新帖就从 active 降到 cooling/closed，从重点事件里消失。
但降级是单向静默的：第四天它又被人炒起来，系统只是把帖子累加回同一个事件，
没有任何提示，读者以为这事已经过去了。全量回测发现 118 条在册事件里 17 条真发生过
回流（最长停 6 天），其中大部分是天气、美景、榜单这类周期性话题——这类不能报，
否则每天一条「大风预警又要来了」，读者会学会忽略告警。

因此判据不是「有没有回流」，而是三件事同时成立：
  1. 静默是真的：中间 ≥ gap_days 天零新帖，且那些天全平台采集是通的（否则是断档假象）；
  2. 回流量够格：回流当日新帖 ≥ min_posts，且达到原峰值的 ratio 以上（或绝对值够大）；
  3. 值得报：事件是负面或高风险，纯生活/正面话题即使回流几十帖也不推。

阈值由 `--backtest` 在历史数据上跑出来，不要凭感觉定。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

GAP_DAYS = 3          # 静默天数下限：连续 3 个自然日零新帖才算「停了」
MIN_POSTS = 3         # 回流当日新帖数下限（回测：负面事件回流多在 1-5 帖，5 会全漏）
RATIO = 0.10          # 回流当日帖数 / 事件峰值帖数
BIG_POSTS = 20        # 或者绝对量够大也认，不看比例
NEG_SENTI = ("负面",)
HIGH_RISK = ("高", "较高")


def collected_days(conn: sqlite3.Connection) -> set[str]:
    """全平台有采集入库的日期集合，用来把「真静默」和「没采到」分开。"""
    rows = conn.execute(
        "select distinct substr(replace(collected_at,'T',' '),1,10) from posts "
        "where collected_at is not null").fetchall()
    return {r[0] for r in rows if r[0]}


def _event_days(conn: sqlite3.Connection, eid: int) -> list[tuple[str, int]]:
    rows = conn.execute(
        "select day, coalesce(new_posts,0) from event_days "
        "where event_id=? and coalesce(new_posts,0)>0 order by day", (eid,)).fetchall()
    return [(r[0], r[1]) for r in rows]


def episodes(conn: sqlite3.Connection, eid: int, have: set[str] | None = None,
             gap_days: int = GAP_DAYS) -> list[dict]:
    """返回该事件所有「静默后回流」片段，未过滤阈值。"""
    days = _event_days(conn, eid)
    if len(days) < 2:
        return []
    have = have if have is not None else collected_days(conn)
    peak = max(n for _, n in days)
    out = []
    for i in range(1, len(days)):
        d0, d1 = date.fromisoformat(days[i - 1][0]), date.fromisoformat(days[i][0])
        gap = (d1 - d0).days
        if gap < gap_days + 1:            # 中间至少隔 gap_days 个整天
            continue
        span = [(d0 + timedelta(days=k)).isoformat() for k in range(1, gap)]
        blind = [d for d in span if d not in have]
        after = days[i:]
        out.append({
            "event_id": eid,
            "quiet_days": gap - 1,
            "last_active": days[i - 1][0],
            "resume_day": days[i][0],
            "resume_posts": days[i][1],
            "peak_posts": peak,
            "ratio": days[i][1] / peak if peak else 0.0,
            "after_days": len(after),
            "after_posts": sum(n for _, n in after),
            "blind_days": len(blind),
            "blind": blind[:5],
        })
    return out


def _worth(ev: sqlite3.Row | dict) -> bool:
    senti = (ev["sentiment"] or "").strip()
    risk = (ev["risk"] or "").strip()
    return senti in NEG_SENTI or risk in HIGH_RISK


def detect(conn: sqlite3.Connection, since: str, until: str, *,
           gap_days: int = GAP_DAYS, min_posts: int = MIN_POSTS,
           ratio: float = RATIO, big_posts: int = BIG_POSTS,
           require_negative: bool = True) -> list[dict]:
    """回流日落在 [since, until] 内、且过阈值的告警。回流只在当日触发一次，天然去重。"""
    have = collected_days(conn)
    evs = conn.execute(
        "select id,name,name_latest,sentiment,risk,status,summary,owner,posts_total,"
        "heat_peak,first_day,last_day from events").fetchall()
    hits = []
    for ev in evs:
        for ep in episodes(conn, ev["id"], have, gap_days):
            if not (since <= ep["resume_day"] <= until):
                continue
            if ep["blind_days"]:
                continue                      # 静默期有断档，无法证明是真静默
            if ep["resume_posts"] < min_posts:
                continue
            if ep["ratio"] < ratio and ep["resume_posts"] < big_posts:
                continue
            if require_negative and not _worth(ev):
                continue
            ep["name"] = ev["name_latest"] or ev["name"]
            ep["sentiment"] = ev["sentiment"]
            ep["risk"] = ev["risk"]
            ep["status"] = ev["status"]
            hits.append(ep)
    hits.sort(key=lambda x: (-x["resume_posts"], x["resume_day"]))
    return hits


def line(ep: dict) -> str:
    """一行告警文案，进了日报头就这个形态。"""
    pct = f"，为峰值的 {ep['ratio'] * 100:.0f}%" if ep["peak_posts"] else ""
    tail = (f"，此后累计 {ep['after_posts']} 帖" if ep["after_days"] > 1 else "")
    return (f"**{ep['name']}** 停 {ep['quiet_days']} 天（{ep['last_active'][5:]} 之后无新帖）"
            f"后于 {ep['resume_day'][5:]} 回流 **{ep['resume_posts']} 帖**{pct}{tail}；"
            f"事件标记 {ep['sentiment']}／{ep['risk']}风险")


# ---------------- CLI ----------------

def _backtest(argv: list[str]) -> None:
    from db import get_conn
    conn = get_conn()
    conn.row_factory = sqlite3.Row
    since = "2026-09-01"
    rows = conn.execute(
        "select id,name,name_latest,sentiment,risk,status from events").fetchall()
    have = collected_days(conn)
    all_ep = []
    for ev in rows:
        for ep in episodes(conn, ev["id"], have):
            if ep["resume_day"] < since or ep["blind_days"]:
                continue
            ep.update(name=ev["name_latest"] or ev["name"], sentiment=ev["sentiment"],
                      risk=ev["risk"], status=ev["status"])
            all_ep.append(ep)
    all_ep.sort(key=lambda x: x["resume_day"])
    print(f"全量回流事件 {len(all_ep)} 条（{since} 起，已排除静默期采集盲区）\n")

    print("【不过滤】事件 / 静默 / 回流日 / 帖数 / 占峰值 / 之后帖 / 情感风险")
    for e in all_ep:
        print(f"  {e['resume_day']}  {e['name'][:22]:<24} 停{e['quiet_days']}天  "
              f"{e['resume_posts']:>3}帖  {e['ratio']*100:>3.0f}%  "
              f"之后{e['after_posts']:>3}帖  {e['sentiment']}/{e['risk']}")

    print("\n【按当前阈值过滤后】")
    keep = detect(conn, since, "2026-12-31")
    for e in keep:
        print("  " + line(e))
    print(f"\n命中 {len(keep)} 条 / 全量 {len(all_ep)} 条")

    # 阈值敏感性：不同 min_posts / ratio 下各能抓到几条
    print("\n阈值敏感性（负面/高风险前提下）")
    print("  min_posts  ratio   命中  回流日列表")
    for mp in (3, 5, 8, 10):
        for rt in (0.10, 0.15, 0.25, 0.35):
            hs = detect(conn, since, "2026-12-31", min_posts=mp, ratio=rt)
            print(f"  {mp:>9}  {rt:>5.2f}  {len(hs):>4}  {[h['resume_day'] for h in hs]}")


def _day(argv: list[str]) -> None:
    from db import get_conn
    day = argv[0] if argv else date.today().isoformat()
    conn = get_conn()
    conn.row_factory = sqlite3.Row
    hits = detect(conn, day, day)
    print(f"{day} 二次发酵告警 {len(hits)} 条")
    for h in hits:
        print("  - " + line(h))


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if args and args[0] == "--backtest":
        _backtest(args[1:])
    else:
        _day(args)