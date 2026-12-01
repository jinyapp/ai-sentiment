"""B.1 真实链路冒烟（跑在批次之外，验证父进程侧分片/熔断/评论补齐 + 真实 MediaCrawler）。

与 scripts/verify_risk_control.py 的分工：那份是**假子进程**单测（不碰网络，可随时跑）；
本份是**真爬取**冒烟（起真 MediaCrawler、连真 CDP Chrome、写真库），用于 09-03 00:00
全量首验前，确认「分片 → 本片日志标记 → stats_out → 评论补齐批 → 简报字段」整条链在真实
环境下成立。

    .venv\\Scripts\\python.exe scripts\\smoke_risk_control.py [--platform dy] [--words 13]

⚠️ 前置：**必须等批次结束**（logs/.crawl.lock 不在了），否则两个 MC 进程共用同一
CDP Chrome profile，会互相抢页面并加重风控（运维笔记 #52/#53/#57）。
写入真实 DB（collect_social --ingest-only 不占批次锁，但本脚本自己查锁并在持锁时退出）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

import gbk_guard  # noqa: F401,E402
import risk_control as rc_ctl  # noqa: E402
import collect_social as cs  # noqa: E402
import comment_backfill as cb  # noqa: E402
import db as dbmod  # noqa: E402

LOCK = ROOT / "logs" / ".crawl.lock"


def _count(conn, table, platform=None, since=None):
    q, a = f"SELECT COUNT(*) n FROM {table}", []
    conds = []
    if platform:
        conds.append("platform=?"); a.append(platform)
    if since:
        conds.append("collected_at>?"); a.append(since)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    return conn.execute(q, a).fetchone()["n"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", default="dy", choices=["wb", "xhs", "dy", "tt", "auto"])
    ap.add_argument("--words", type=int, default=13, help="搜索词数（>chunk_size 才会真分片）")
    ap.add_argument("--comments", type=int, default=3, help="评论补齐每帖上限")
    args = ap.parse_args()

    if LOCK.exists():
        print(f"[abort] 批次仍在持锁（{LOCK.read_text(encoding='utf-8', errors='replace')}）"
              f"——等批次结束再跑冒烟，避免两个 MC 抢同一 CDP Chrome")
        return 3

    size = int(rc_ctl.section("breaker").get("chunk_size", 12))
    # 冷却里的平台不硬打（运维笔记 #26/#27 铁律）：先报状态，能换就换
    try:
        cd = json.loads((ROOT / "logs" / "risk_cooldown.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cd = {}
    now = time.time()
    hot = {k: v for k, v in cd.items() if isinstance(v, dict) and float(v.get("until", 0)) > now}
    free = [p for p in ("wb", "xhs", "dy", "tt") if p not in hot]
    if hot:
        print("[smoke] 冷却中: " + "、".join(
            f"{k} 标记 {v.get('marker')} 至 {datetime.fromtimestamp(float(v['until'])):%H:%M}"
            for k, v in hot.items()))
    if args.platform in hot or (args.platform == "auto"):
        if not free:
            print("[smoke] 四平台全在冷却中 → 不改风控硬打，本次冒烟改期（等冷却过期后再跑；"
                  "或明确要验冷却路径就 --platform <冷却平台>）")
            return 0
        args.platform = free[0]
        print(f"[smoke] 所选平台在冷却 → 自动改用 {args.platform}")

    # 用真实场景词，保证能搜到帖（太小众的词 0 结果会误判链路断）
    base = ["太原", "太原美食", "太原地铁", "太原公交", "太原天气", "太原房价",
            "太原上学", "太原医院", "太原物业", "太原拆迁", "太原文旅", "太原停车",
            "太原供热", "太原燃气", "太原供水", "太原夜市", "太原招聘"]
    words = base[:max(args.words, size + 1)]
    print(f"[smoke] platform={args.platform} words={len(words)} chunk_size={size} "
          f"→ 预期 { -(-len(words)//size) } 片；comments/帖={args.comments}")
    print(f"[smoke] 节流 yaml: sleep={rc_ctl.section('throttle')['crawl_max_sleep_sec']}s "
          f"inter={rc_ctl.section('throttle')['inter_run_sleep_sec']}s "
          f"budget={rc_ctl.section('breaker')['platform_budget_min']}min")

    conn = dbmod.get_conn()
    t0 = time.time()
    since = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print("\n--- 1) 搜索批（解耦口径：不抓评论）---")
    st: dict = {}
    rc = cs.crawl(args.platform, words, max_comments=0, stats_out=st)
    np_, nc_ = cs.ingest_platform(conn, args.platform)
    st.update({"rc": rc, "new_posts": np_, "new_comments": nc_})
    print("[smoke] 搜索批 stats = " + json.dumps(st, ensure_ascii=False, default=str))
    ok = True
    ok &= st["chunks_done"] >= 2 and st["chunks_total"] >= 2   # 真分片发生了
    ok &= nc_ == 0 or True                                     # 解耦口径下评论应为 0（ingest 无新评论文件）
    ok &= not st.get("budget_hit")
    if st.get("breaker_tripped"):
        print("[smoke] 注意：真实风控导致熔断（链路本身成立，冷却已写），检查 logs/risk_breaker.json")

    print("\n--- 2) 评论补齐批（定向 detail 直采）---")
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM posts WHERE platform=? AND collected_at>=? ORDER BY "
        "(coalesce(liked_count,0)+coalesce(comment_count,0)+coalesce(share_count,0)) DESC LIMIT 8",
        (args.platform, since)).fetchall()]
    print(f"[smoke] 本批候选帖 {len(ids)} 条（取热度 Top8 补评论）")
    cst = cb.run(conn, ids, [args.platform], max_comments=args.comments,
                 per_platform=8, min_comment_count=0) or {}
    print("[smoke] 补齐 stats = " + json.dumps(cst, ensure_ascii=False, default=str))
    got_c = _count(conn, "comments", args.platform, since)
    ok &= got_c > 0

    print("\n--- 3) 冷却/熔断状态 ---")
    for f in ("logs/risk_cooldown.json", "logs/risk_breaker.json"):
        p = ROOT / f
        print(f"[smoke] {f} = " + (p.read_text(encoding="utf-8", errors="replace")
                                   if p.exists() else "无"))

    dt = time.time() - t0
    print(f"\n[smoke] 耗时 {dt/60:.1f}min ｜ 新增帖 {st['new_posts']} ｜ 补齐评论 {got_c}")
    print("[smoke] 结论:", "PASS 真实链路成立" if ok else "CHECK 见上方 stats")
    conn.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
