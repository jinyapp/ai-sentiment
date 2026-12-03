"""修复 warnings.created_at 被幂等重建冲掉的存量数据（2026-12-03）。

背景（事故链）：
  应用层每批对「无 tag 帖 / 有 kw 预警但无 model 预警的帖」做幂等重建——
  DELETE 该帖全部预警再 INSERT，created_at 取本批的 now。而这两个判据集合
  长期不收敛（77k 零命中帖 + 1100 条 kw 帖），于是每批把所有预警的
  created_at 刷成当天：12-03 一天 3,371 条 = 全库，周报「本期预警质量」
  按 created_at 按周聚合，指标因此完全失真。代码侧已在
  pipeline/application_layer.py 修好（app_layer_at 标记 + 保留首次判定时刻 +
  回补条件收窄），本脚本只负责把已被刷坏的存量时间尽量还原回去。

还原口径（近似，实测可解释）：
  预警只有在「帖已入库 ∧ 应用层跑过」之后才可能出现，取
  R = 该帖采集时间之后第一次 app_layer 运行时刻；
  若 R 明显早于现在的 created_at（>1 小时），说明现在这个值是重建刷的，
  改成 R。取不到 R（采集后还没跑过应用层）则保持原值。
  model 源预警的真实首判可能晚于 R（要等 analyze 出结果），因此这是
  **下限近似**：按日/按周的分布能还原，单条延迟会偏小。

用法：
  python scripts/fix_warnings_created_at.py            # 只统计 + 落备份 CSV，不改库
  python scripts/fix_warnings_created_at.py --apply    # 实际改写（先落备份）
"""
from __future__ import annotations

import argparse
import bisect
import csv
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

from db import get_conn, log_run  # noqa: E402

BACKUP_DIR = ROOT / "data" / "backups"


def _norm(ts: str | None) -> str | None:
    if not ts:
        return None
    return str(ts).replace("T", " ")[:19]


def _parse(ts: str | None) -> datetime | None:
    n = _norm(ts)
    if not n:
        return None
    try:
        return datetime.strptime(n, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="还原被重建刷掉的 warnings.created_at")
    ap.add_argument("--apply", action="store_true", help="实际写库（默认只统计）")
    ap.add_argument("--min-delta-hours", type=float, default=1.0,
                    help="只有还原值比现值早这么多小时才改（默认 1.0h）")
    args = ap.parse_args()

    conn = get_conn()
    runs = sorted(t for t in (_parse(r["ts"]) for r in conn.execute(
        "SELECT ts FROM run_log WHERE kind='app_layer' ORDER BY ts")) if t)
    print(f"[ca-fix] app_layer 运行记录 {len(runs)} 条：{runs[0]} → {runs[-1]}" if runs
          else "[ca-fix] 没有 app_layer 运行记录，无法还原")
    if not runs:
        conn.close()
        return 1
    run_str = [d.strftime("%Y-%m-%d %H:%M:%S") for d in runs]

    rows = conn.execute("""
        SELECT w.id, w.post_id, w.created_at, p.collected_at, COALESCE(w.source,'kw') AS src
        FROM warnings w JOIN posts p ON p.id = w.post_id
    """).fetchall()

    plan = []           # (warning_id, old, new, delta_hours)
    skip_no_run = 0
    for r in rows:
        collected = _parse(r["collected_at"])
        old = _parse(r["created_at"])
        if collected is None or old is None:
            continue
        # 采集时刻之后第一次应用层运行
        i = bisect.bisect_left(run_str, collected.strftime("%Y-%m-%d %H:%M:%S"))
        if i >= len(run_str):
            skip_no_run += 1
            continue
        cand = runs[i]
        delta_h = (old - cand).total_seconds() / 3600.0
        if delta_h > args.min_delta_hours:
            plan.append((r["id"], r["created_at"], cand.strftime("%Y-%m-%dT%H:%M:%S"), delta_h))
    conn.close()

    print(f"[ca-fix] 预警总数 {len(rows)}，待还原 {len(plan)}，"
          f"采集后无运行记录跳过 {skip_no_run}")

    def _dist(items, idx):
        out: dict[str, int] = {}
        for it in items:
            d = str(it[idx])[:10]
            out[d] = out.get(d, 0) + 1
        return sorted(out.items(), reverse=True)[:6]

    print("[ca-fix] 还原前后按日 Top6：")
    print("   before:", _dist(plan, 1))
    print("   after :", _dist(plan, 2))
    if plan:
        avg = sum(p[3] for p in plan) / len(plan)
        print(f"   平均前移 {avg:.1f} 小时")

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = BACKUP_DIR / f"warnings_created_at_{stamp}.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "old_created_at", "new_created_at", "delta_hours"])
        w.writerows(plan)
    print(f"[ca-fix] 备份已写入 {csv_path.relative_to(ROOT)}（含全部待改行，可用于回滚）")

    if not args.apply:
        print("[ca-fix] 未加 --apply，仅统计；确认后重跑并加 --apply")
        return 0

    conn = get_conn()
    conn.executemany("UPDATE warnings SET created_at = ? WHERE id = ?",
                     [(p[2], p[0]) for p in plan])
    conn.commit()
    log_run(conn, "warnings_ca_fix", f"repaired={len(plan)} backup={csv_path.name}")
    conn.close()
    print(f"[ca-fix] 已改写 {len(plan)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
