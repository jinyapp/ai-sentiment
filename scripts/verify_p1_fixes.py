# coding=utf-8
"""
P1 修复自检（2026-12-03）：
  ① warnings.created_at 被幂等重建冲掉 —— 应用层增量判据收敛 + 重建保时间
  ② 抖音 detail 刷新空转 —— 互动数由 CDP 截包回写

设计原则：默认零净副作用。
  - 预警部分：只读统计 + 一次「置空标记→重建→比对时间→标记回写」的可自愈实验（数据本身不变）。
    实验帖重建前后 created_at 完全一致才算通过；不一致会打印明细供人工判断。
  - 抖音部分：默认只读台账（run_log / stats_refreshed_at），--live 才真抓 3 帖并写库。

用法（Windows，需先设 TEMP）：
  $env:TEMP="E:\\workspace\\ai-sentiment\\.tmp"; $env:TMP=$env:TEMP
  .venv\\Scripts\\python.exe scripts\\verify_p1_fixes.py            # 只读 + 自愈实验
  .venv\\Scripts\\python.exe scripts\\verify_p1_fixes.py --live     # 额外真抓 3 帖抖音计数

退出码：0 全通过；1 有 FAIL（WARN 不影响）。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pipeline.db import get_conn, now_iso  # noqa: E402
from pipeline.application_layer import MODEL_RISK_MIN, ApplicationLayer  # noqa: E402

RESULTS: list[tuple[str, str, str]] = []   # (level, name, detail)


def rec(level: str, name: str, detail: str) -> None:
    RESULTS.append((level, name, detail))
    print(f"[{level}] {name}：{detail}")


def _t(s: str) -> str:
    """时间串归一：'2026-12-03T10:00:00' -> '2026-12-03 10:00:00'"""
    return (s or "").replace("T", " ")[:19]


def check_schema(conn) -> None:
    """app_layer_at 允许为空：只允许「本批新入库、还没到处理时间」的帖为空；
    老帖为空说明迁移漏填或标记没回写。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
    if "app_layer_at" not in cols:
        rec("FAIL", "A1 处理标记列", "posts 缺 app_layer_at，迁移未执行")
        return
    row = conn.execute("SELECT value FROM state WHERE key='app_layer.last_run'").fetchone()
    since = row["value"] if row else "9999"
    total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    nulls = conn.execute("SELECT COUNT(*) FROM posts WHERE app_layer_at IS NULL").fetchone()[0]
    stale = conn.execute("SELECT COUNT(*) FROM posts WHERE app_layer_at IS NULL"
                         " AND collected_at < ?", (since,)).fetchone()[0]
    lvl = "PASS" if stale == 0 else "FAIL"
    rec(lvl, "A1 处理标记列", f"posts {total} 条，标记为空 {nulls} 条"
                              f"（其中 {stale} 条是上次运行前的老帖＝迁移/回写漏了；"
                              f"其余为本批新帖，等下次处理）")


def pending_count(conn, since: str | None) -> int:
    """与 process_all 完全同口径的「此刻跑一批会处理多少帖」。"""
    if not since:
        return conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    return conn.execute(
        "SELECT COUNT(*) FROM posts p LEFT JOIN analyses a ON a.post_id=p.id"
        " WHERE (p.collected_at >= ? OR p.app_layer_at IS NULL"
        " OR (p.id IN (SELECT post_id FROM analyses WHERE sentiment='neg' AND risk >= ?)"
        "   AND p.id NOT IN (SELECT post_id FROM warnings)"
        "   AND COALESCE(p.is_local, 1) = 1"
        "   AND (p.app_layer_at IS NULL OR"
        "        COALESCE(replace(a.analyzed_at,'T',' '), '') >"
        "        COALESCE(replace(p.app_layer_at,'T',' '), ''))))",
        (since, MODEL_RISK_MIN)).fetchone()[0]


def check_convergence(conn) -> None:
    row = conn.execute("SELECT value FROM state WHERE key='app_layer.last_run'").fetchone()
    since = row["value"] if row else None
    if not since:
        rec("WARN", "A2 增量收敛", "state 无 app_layer.last_run，只能按全表口径判断")
    n = pending_count(conn, since)
    # 允许「本批新帖」残留：它们本来就该被下一批处理，不是每批重复重算
    fresh = conn.execute("SELECT COUNT(*) FROM posts WHERE app_layer_at IS NULL").fetchone()[0]
    ok = n <= fresh + 5
    lvl = "PASS" if ok else "FAIL"
    rec(lvl, "A2 增量收敛", f"since={_t(since) if since else '—'}，此刻待处理 {n} 帖"
                             f"（其中新增未处理 {fresh} 条；旧判据约 7.8 万/批）")


def check_rebuild_keeps_time(conn) -> None:
    """端到端：挑一条多预警帖，清标记后重建一次，比对 created_at 集合是否原样。"""
    since_day = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT p.id, p.collected_at, COUNT(w.id) c FROM posts p JOIN warnings w ON w.post_id=p.id"
        " WHERE p.collected_at >= ? GROUP BY p.id ORDER BY c DESC LIMIT 1", (since_day,)).fetchone()
    if not row:
        rec("WARN", "A3 重建保时间", "近 7 天找不到带预警的帖，无法做实验")
        return
    pid, collected = row["id"], row["collected_at"]
    before = [r["created_at"] for r in conn.execute(
        "SELECT created_at FROM warnings WHERE post_id=?", (pid,))]
    n_before = len(before)

    fresh_before = conn.execute("SELECT COUNT(*) FROM posts WHERE app_layer_at IS NULL").fetchone()[0]
    conn.execute("UPDATE posts SET app_layer_at=NULL WHERE id=?", (pid,))
    conn.commit()
    # since 取「现在」：collected_at 谁都不满足，只有「标记为空」这一支会命中
    # （= 实验帖 + 本批尚未处理的新帖），避免连带重算历史批次
    al = ApplicationLayer()
    stats = al.process_all(conn, since=now_iso() + "~")
    after = [r["created_at"] for r in conn.execute(
        "SELECT created_at FROM warnings WHERE post_id=?", (pid,))]

    same = sorted(before) == sorted(after)
    expect = fresh_before + 1
    detail = (f"帖 {pid}（{n_before} 条预警）重建处理 {stats['posts']} 帖（预期≈{expect}），"
              f"created_at 前后{'完全一致' if same else '发生变化'}，重建后 {len(after)} 条")
    if same and stats["posts"] <= expect + 5:
        rec("PASS", "A3 重建保时间", detail)
    elif same:
        rec("WARN", "A3 重建保时间", detail + "（连带处理帖数偏多，判据可能被别的分支命中）")
    else:
        diff = [(b, a) for b, a in zip(sorted(before), sorted(after)) if b != a][:3]
        rec("FAIL", "A3 重建保时间", detail + f"；样例 旧→新 {diff}")


def check_time_sanity(conn) -> None:
    """时间不得早于采集时刻（重建保时间后，预警时间应该就落在首判那次运行里）。"""
    total = conn.execute("SELECT COUNT(*) FROM warnings").fetchone()[0]
    bad = conn.execute(
        "SELECT COUNT(*) FROM warnings w JOIN posts p ON p.id=w.post_id"
        " WHERE replace(w.created_at,'T',' ') < replace(p.collected_at,'T',' ')").fetchone()[0]
    lvl = "PASS" if bad == 0 else ("WARN" if bad < total * 0.001 else "FAIL")
    rec(lvl, "A4 时间下限", f"全库 {total} 条预警，早于采集时刻的 {bad} 条"
                             f"（模型路首判可能晚于采集，但不该更早）")


def check_distribution(conn) -> None:
    rows = [(r[0], r[1]) for r in conn.execute(
        "SELECT substr(replace(created_at,'T',' '),1,10) d, COUNT(*) c FROM warnings"
        " GROUP BY d ORDER BY d DESC LIMIT 10")]
    total = conn.execute("SELECT COUNT(*) FROM warnings").fetchone()[0]
    top = max((c for _, c in rows), default=0)
    span = " ".join(f"{d[5:]}:{c}" for d, c in rows)
    lvl = "PASS" if top <= total * 0.5 else "FAIL"
    rec(lvl, "A5 按日分布", f"总量 {total}，近 10 日 {span}；单日最高 {top} "
                             f"({top / total:.0%}，事故时 12-03 一天占 67%)")


def check_weekly_metric(conn) -> None:
    """周报读的就是这张表，按周看条数是否回到可解释量级。"""
    end = datetime.now()
    start = end - timedelta(days=7)
    n_kw = conn.execute(
        "SELECT COUNT(*) FROM warnings WHERE COALESCE(source,'kw') <> 'model'"
        " AND replace(created_at,'T',' ') BETWEEN ? AND ?",
        (start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"))).fetchone()[0]
    n_model = conn.execute(
        "SELECT COUNT(*) FROM warnings WHERE source='model'"
        " AND replace(created_at,'T',' ') BETWEEN ? AND ?",
        (start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"))).fetchone()[0]
    lvl = "PASS" if n_kw < 3000 else "FAIL"
    rec(lvl, "A6 周报口径", f"近 7 日预警 词表路 {n_kw} 条 / 模型路 {n_model} 条"
                             f"（修复前单日即可达 3371 条）")


def check_dy_ledger(conn) -> None:
    rows = conn.execute(
        "SELECT ts, detail FROM run_log WHERE kind='dy_stats' ORDER BY id DESC LIMIT 3").fetchall()
    if not rows:
        rec("WARN", "B1 刷新台账", "run_log 无 dy_stats 记录（步骤 4.5 还没跑过）")
    else:
        rec("PASS", "B1 刷新台账", "；".join(f"{_t(r['ts'])} {r['detail']}" for r in rows))

    day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    fresh = conn.execute("SELECT COUNT(*) FROM posts WHERE platform='dy'"
                         " AND replace(stats_refreshed_at,'T',' ') >= ?", (day,)).fetchone()[0]
    allf = conn.execute("SELECT COUNT(*) FROM posts WHERE platform='dy'"
                        " AND stats_refreshed_at IS NOT NULL").fetchone()[0]
    rec("PASS" if fresh else "WARN", "B2 计数新鲜度",
        f"近 24h 刷新过互动数的抖音帖 {fresh} 条（累计 {allf} 条）；"
        f"为 0 说明步骤 4.5 未生效")


def check_dy_live() -> None:
    mc_py = os.path.join(ROOT, "vendor", "MediaCrawler", ".venv", "Scripts", "python.exe")
    if not os.path.exists(mc_py):
        rec("FAIL", "B3 实抓验证", f"找不到 MediaCrawler 解释器：{mc_py}")
        return
    cmd = [mc_py, os.path.join(ROOT, "pipeline", "dy_stats_refresh.py"), "--top", "3", "--sleep", "3"]
    print("  … 实抓中（约 30s，会写库）")
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=600, cwd=ROOT, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    out = (p.stdout or "").strip().splitlines()
    tail = out[-3:] if out else [p.stderr[-300:]]
    ok = p.returncode == 0 and any("ok=" in x and "ok=0" not in x for x in out)
    rec("PASS" if ok else "FAIL", "B3 实抓验证", " | ".join(tail)[:400])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="真抓 3 帖抖音计数（写库）")
    args = ap.parse_args()

    conn = get_conn()
    print(f"# P1 修复自检 · {now_iso()}\n")
    print("— ① 预警时间戳 —")
    check_schema(conn)
    check_convergence(conn)
    check_rebuild_keeps_time(conn)
    check_time_sanity(conn)
    check_distribution(conn)
    check_weekly_metric(conn)
    print("\n— ② 抖音计数刷新 —")
    check_dy_ledger(conn)
    if args.live:
        check_dy_live()
    conn.close()

    fail = [r for r in RESULTS if r[0] == "FAIL"]
    warn = [r for r in RESULTS if r[0] == "WARN"]
    print(f"\n结论：{len(RESULTS)} 项，PASS {len(RESULTS) - len(fail) - len(warn)} / "
          f"WARN {len(warn)} / FAIL {len(fail)}")
    for _, name, detail in fail:
        print(f"  FAIL · {name}：{detail}")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
