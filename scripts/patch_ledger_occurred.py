"""把 events.occurred_* 回灌进 web/data/reports.json 的事件台账（2026-12-11）。

为什么单独一个脚本：`scripts/patch_ledger.py` 走 pipeline.db.get_conn()，会开读写连接并
刷新全库 status；日报库在生产机上常被 gov_server 挂着写锁，回灌这种纯展示字段没必要
去抢锁。这里只读（immutable）取 occurred_*，改 JSON 里的 ledger 条目，不动数据库。

用法：
  python scripts/patch_ledger_occurred.py              # dry-run
  python scripts/patch_ledger_occurred.py --apply      # 备份后写 reports.json / reports.js
"""
import argparse
import json
import shutil
import sqlite3
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "sentiment.db"
WEB = ROOT / "web" / "data"


def load_occurred() -> dict[int, tuple[str, str]]:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?immutable=1", uri=True)
    try:
        return {int(r[0]): (r[1] or "", r[2] or "unknown")
                for r in conn.execute(
                    "SELECT id, occurred_at, occurred_precision FROM events "
                    "WHERE COALESCE(occurred_at,'') <> ''")}
    finally:
        conn.close()


def patch_day(day: str, ledger: list[dict], occ: dict[int, tuple[str, str]]) -> int:
    n = 0
    for v in ledger:
        eid = v.get("eid")
        if eid not in occ:
            continue
        ts, prec = occ[eid]
        if v.get("occurred_at") == ts and v.get("occurred_precision") == prec:
            continue
        v["occurred_at"] = ts
        v["occurred_precision"] = prec
        # 事发视角第几天：只用于展示，与 day_index（采集视角）并存
        try:
            d0 = date.fromisoformat(ts[:10])
            d1 = date.fromisoformat(day[:10])
            v["elapsed_days"] = (d1 - d0).days + 1 if (d1 - d0).days >= 0 else None
        except ValueError:
            v["elapsed_days"] = None
        n += 1
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    occ = load_occurred()
    path = WEB / "reports.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    total, touched = 0, []
    for day, payload in (data.get("days") or {}).items():
        n = patch_day(day, payload.get("ledger") or [], occ)
        if n:
            total += n
            touched.append(f"{day}({n})")
    print(f"待回灌 {total} 条台账记录，涉及 {len(touched)} 天：{', '.join(touched[:12])}")
    if not args.apply:
        print("[dry-run] 加 --apply 写回")
        return

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, path.with_suffix(f".json.bak-occ-{stamp}"))
    js = WEB / "reports.js"
    if js.exists():
        shutil.copy2(js, js.with_suffix(f".js.bak-occ-{stamp}"))
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if js.exists():
        js.write_text("window.__REPORTS__=" + json.dumps(data, ensure_ascii=False) + ";",
                      encoding="utf-8")
    print(f"已写回（备份后缀 .bak-occ-{stamp}）")


if __name__ == "__main__":
    main()