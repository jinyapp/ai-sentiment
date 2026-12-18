# coding=utf-8
"""属地判定的影子模式（2026-12-11）。

目的：为「采集端属地三档过滤」上线前做零风险对照。规则照算、结果只落
`scope_shadow` 表，不改 posts.is_local、不改任何统计口径、不影响日报/月报/大屏。

核心指标只有一个：**被判「无属地/弱属地」的帖子，后来有多少真的进了属地事件**
（出现在 event_posts 里）。这个比例就是这条规则会误伤的召回率；超过 5% 就得放宽。

分档（复用 crawl_common 的词库，不另造一套）：
  strong     城市名/行政区划            → 属地（必留）
  exclusive  专属地标（晋祠/柳巷…）      → 属地（必留）
  media      官媒署名（剥署名后判定）    → 属地（必留）
  paired     需伴随档地标 + 锚点         → 属地（必留）
  weak       只命中需伴随档地标/省级词   → 弱属地（隔离不删，不计负面率分母）
  none       一个属地词都没命中          → 无属地（隔离不删，计入话题热度）

用法：
  python scripts/scope_shadow.py --days 14                 # 只算，打印对照
  python scripts/scope_shadow.py --days 14 --apply         # 落 scope_shadow 表
  python scripts/scope_shadow.py --days 14 --apply --write-report
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

from pipeline.crawl_common import _shudi_tiers, _strip_signature  # noqa: E402

TIER_ORDER = ("strong", "exclusive", "media", "paired", "weak", "none")
TIER_LABEL = {
    "strong": "强档（城市/区划）",
    "exclusive": "专属地标",
    "media": "官媒署名",
    "paired": "地标+锚点",
    "weak": "弱属地",
    "none": "无属地",
}
# 前四档视为「按现行口径就该留」，后两档是影子模式会拦掉的
KEEP = {"strong", "exclusive", "media", "paired"}
DROP = {"weak", "none"}
# 事件 place 只在命中这些前缀时才算「属地事件」（否则是外地/全国事件）
LOCAL_PLACE_PREFIX = ("小店", "迎泽", "杏花岭", "万柏林", "尖草坪", "晋源",
                      "古交", "清徐", "阳曲", "娄烦")

SCHEMA = """
CREATE TABLE IF NOT EXISTS scope_shadow (
  post_id     TEXT PRIMARY KEY,
  tier        TEXT NOT NULL,
  reason      TEXT,
  window_days INTEGER,
  computed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scope_shadow_tier ON scope_shadow(tier);
"""


def classify(text: str, tiers: dict) -> tuple[str, str]:
    if not text:
        return "none", "空正文"
    t = text.lower()
    if any(w in t for w in tiers["strong"]):
        return "strong", "城市/区划"
    if any(w in t for w in tiers["exclusive"]):
        return "exclusive", "专属地标"
    body = _strip_signature(t, tiers["media"])
    if any(w in body for w in tiers["media"]):
        return "media", "官媒署名（剥署名后）"
    if any(w in body for w in tiers["paired"]):
        if any(a in body for a in tiers["pair_anchors"]):
            return "paired", "地标+锚点"
        return "weak", "地标无锚点"
    if "山西" in t:
        return "weak", "省级词"
    return "none", "无属地词"


def run(days: int, apply: bool, write_report: bool) -> int:
    db_path = ROOT / "data" / "sentiment.db"
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    # 只读打开，绝不和 gov_server 抢写锁
    uri = f"file:{db_path.as_posix()}?immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row

    tiers = _shudi_tiers()
    rows = conn.execute(
        "SELECT id, platform, content, is_local, collected_at FROM posts "
        "WHERE collected_at >= ?", (since + " 00:00:00",)).fetchall()

    tagged = []
    for r in rows:
        tier, reason = classify(r["content"] or "", tiers)
        tagged.append((r["id"], r["platform"], tier, reason, r["is_local"]))

    total = len(tagged)
    dist: dict[str, int] = {k: 0 for k in TIER_ORDER}
    for _, _, tier, _, _ in tagged:
        dist[tier] += 1

    # 现行 is_local=1 但在影子口径下会被拦掉的（=上线后直接少掉的部分）
    conflict = [t for t in tagged if t[4] == 1 and t[2] in DROP]

    # 关键指标：被拦掉的帖里，有多少成了「属地事件」成员
    # 注意：进 event_posts 不等于进属地事件——事件库里 503 个事件 place 为 NULL
    # （华为生态大会、吕梁镇长这类全国/外地事件），必须按 place 白名单再筛一层，
    # 否则 16.5% 这个数会全是华为大会灌上来的假阳性。
    drop_tier = {t[0]: t[2] for t in tagged if t[2] in DROP}
    drop_ids = list(drop_tier)
    hit_by_tier = {"weak": 0, "none": 0}
    hit_in_event = []
    for i in range(0, len(drop_ids), 900):
        chunk = drop_ids[i:i + 900]
        ph = ",".join("?" * len(chunk))
        hit_in_event += [x[0] for x in conn.execute(
            "SELECT DISTINCT ep.post_id FROM event_posts ep JOIN events e ON e.id=ep.event_id "
            f"WHERE ep.post_id IN ({ph}) AND (" +
            " OR ".join("e.place LIKE ?" for _ in LOCAL_PLACE_PREFIX) + ")",
            chunk + [p + "%" for p in LOCAL_PLACE_PREFIX])]
    for pid in hit_in_event:
        hit_by_tier[drop_tier[pid]] += 1

    # 漏判集中在哪个事件：用来分清「规则真漏」和「事件 place 本身标错」
    ev_break: dict[tuple[int, str], int] = {}
    for i in range(0, len(hit_in_event), 900):
        chunk = hit_in_event[i:i + 900]
        ph = ",".join("?" * len(chunk))
        for eid, nm, pl, n in conn.execute(
                "SELECT e.id, e.name, e.place, COUNT(*) FROM event_posts ep "
                "JOIN events e ON e.id=ep.event_id WHERE ep.post_id IN (" + ph + ") "
                "GROUP BY e.id ORDER BY 4 DESC", chunk):
            ev_break[(eid, f"{nm}｜{pl}")] = ev_break.get((eid, f"{nm}｜{pl}"), 0) + n

    pct = (len(hit_in_event) / len(drop_ids) * 100) if drop_ids else 0.0
    print(f"窗口：collected_at >= {since}   帖子 {total} 条")
    print("分档：" + "  ".join(f"{TIER_LABEL[k]}={dist[k]}" for k in TIER_ORDER))
    print(f"现行 is_local=1 但会被拦掉：{len(conflict)} 条"
          f"（占属地帖 {len(conflict) / max(1, sum(1 for t in tagged if t[4] == 1)) * 100:.2f}%）")
    print(f"被拦帖进入「属地事件」：{len(hit_in_event)} 条 / {len(drop_ids)} → {pct:.2f}%"
          f"  （阈值 5%，超过即需放宽；按档：弱属地 {hit_by_tier['weak']}、无属地 {hit_by_tier['none']}）")
    if ev_break:
        print("漏判集中度（前 6 个事件，占漏判的主体即说明是事件归属问题而非规则问题）：")
        for (eid, label), n in sorted(ev_break.items(), key=lambda x: -x[1])[:6]:
            print(f"  事件 {eid} {label}：{n} 条")

    if conflict:
        print("\n最该复核的 10 条（现行判属地、影子判拦）：")
        for pid, plat, tier, reason, _ in conflict[:10]:
            head = conn.execute("SELECT content FROM posts WHERE id=?", (pid,)).fetchone()
            txt = (head["content"] or "")[:60].replace("\n", " ") if head else ""
            print(f"  {pid} [{plat}] {tier}/{reason} | {txt}")
    if hit_in_event:
        print("\n被拦但真进了事件的 10 条（漏判样本）：")
        for pid in hit_in_event[:10]:
            row = conn.execute("SELECT content FROM posts WHERE id=?", (pid,)).fetchone()
            ev = conn.execute("SELECT event_id FROM event_posts WHERE post_id=? LIMIT 3", (pid,)).fetchall()
            ids = ",".join(str(e[0]) for e in ev)
            txt = (row["content"] or "")[:60].replace("\n", " ") if row else ""
            print(f"  {pid} → 事件 {ids} | {txt}")

    if apply:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        w = sqlite3.connect(str(db_path), timeout=30)
        w.executescript(SCHEMA)
        w.executemany(
            "INSERT INTO scope_shadow(post_id,tier,reason,window_days,computed_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(post_id) DO UPDATE SET "
            "tier=excluded.tier, reason=excluded.reason, "
            "window_days=excluded.window_days, computed_at=excluded.computed_at",
            [(pid, tier, reason, days, now) for pid, _, tier, reason, _ in tagged])
        w.commit()
        w.close()
        print(f"\n已写入 scope_shadow {len(tagged)} 条（不影响任何线上口径）")

    if write_report:
        out = ROOT / "reports" / f"属地影子对照-{datetime.now():%Y%m%d}.md"
        lines = [
            f"# 属地三档 · 影子对照（窗口 {days} 天，截至 {datetime.now():%Y-%m-%d %H:%M}）",
            "",
            f"- 纳入帖子：**{total}** 条（collected_at ≥ {since}）",
            "- 分档：" + "，".join(f"{TIER_LABEL[k]} {dist[k]}" for k in TIER_ORDER),
            f"- 现行判属地但影子会拦：**{len(conflict)}** 条",
            f"- 被拦帖进入属地事件：**{len(hit_in_event)}** 条，占比 **{pct:.2f}%**（阈值 5%）",
            "",
            f"结论：{'规则可上线（误伤在阈值内）' if pct <= 5 else '规则需放宽，先看漏判样本'}",
        ]
        out.write_text("\n".join(lines), encoding="utf-8")
        print(f"对照报告：{out}")

    conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--write-report", action="store_true")
    a = ap.parse_args()
    return run(a.days, a.apply, a.write_report)


if __name__ == "__main__":
    raise SystemExit(main())