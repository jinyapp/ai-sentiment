# -*- coding: utf-8 -*-
"""手工画像执行器（2026-12-16）：消费 data/profile_queue.json，出报告后刷新页面。

必须由「能创建子进程的上下文」运行（计划任务 / 终端），不要在治理台服务进程里跑
——服务若由沙箱/会话侧启动，其子进程会被 Job 限制成 rc=5 零输出（原因见
scripts/profile_queue.py 顶部说明）。

用法：
    python scripts/profile_worker.py                 # 处理队列里所有 queued
    python scripts/profile_worker.py --loop 30       # 常驻，每 30 秒看一次队列
    python scripts/profile_worker.py --eid 817       # 直接处理某条（不必先入队）
    python scripts/profile_worker.py --show          # 只看队列状态

并发：--loop 与一次性调用共用 logs/.profile_worker.lock，同一时刻只跑一个。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline"), str(ROOT / "scripts")]

import profile_queue as pq  # noqa: E402

_VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
PY = str(_VENV_PY) if _VENV_PY.exists() else sys.executable
PROFILE_DIR = ROOT / "event-profile"
ENGINE = PROFILE_DIR / "event_profile_v4.py"
RUNLOG = ROOT / "logs" / "profile_run.log"

PAGES = ("scripts/build_report_meta.py",
         "event-profile/build_view.py",
         "event-profile/build_tracks.py",
         "event-profile/build_lifecycle.py")


def _log(s: str) -> None:
    RUNLOG.parent.mkdir(parents=True, exist_ok=True)
    with open(RUNLOG, "a", encoding="utf-8", errors="replace") as f:
        f.write(s.rstrip() + "\n")
    print(s)


def run_one(eid: int) -> tuple[bool, str]:
    """出一份画像并刷新页面。返回 (成功, 消息)。"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    _log(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} eid={eid} 开始")
    try:
        r = subprocess.run([PY, str(ENGINE), "--eid", str(eid)], cwd=str(PROFILE_DIR),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=900,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        _log(f"eid={eid} 超时")
        return False, "生成超时（15 分钟）"
    except OSError as exc:
        _log(f"eid={eid} 启动失败 {exc}")
        return False, f"启动失败：{exc}"
    _log((r.stdout or "")[-4000:])
    if r.stderr:
        _log("[stderr] " + r.stderr[-2000:])
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip()[-200:]
        return False, f"生成失败（rc={r.returncode}）：{tail or '无输出'}"

    warn = []
    for script in PAGES:
        try:
            p = subprocess.run([PY, str(ROOT / script)], cwd=str(ROOT),
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env, timeout=600,
                               stdin=subprocess.DEVNULL)
            if p.returncode != 0:
                warn.append(f"{script}(rc={p.returncode})")
            else:
                _log(f"  [ok] {script}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            warn.append(f"{script}({type(exc).__name__})")
    return True, ("画像已生成" + (f"；页面重建有告警：{', '.join(warn)}" if warn else ""))


def process_pending() -> int:
    items = pq.pending()
    if not items:
        return 0
    done = 0
    for it in items:
        eid = int(it["eid"])
        pq.mark(eid, "running", "生成中…")
        ok, msg = run_one(eid)
        pq.mark(eid, "done" if ok else "failed", msg)
        done += 1
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--eid", type=int, default=0, help="直接处理某个 eid")
    ap.add_argument("--loop", type=int, default=0, help="常驻，每 N 秒看一次队列")
    ap.add_argument("--show", action="store_true", help="只看队列状态")
    a = ap.parse_args()

    if a.show:
        d = pq.load()
        print(f"队列 {len(d['items'])} 条（pending {len(pq.pending())}）")
        for it in d["items"][-20:]:
            print(f"  eid={it['eid']:<6} {it['state']:<8} {it.get('at','')}  {it.get('msg','')[:50]}")
        return 0

    if not pq.acquire_lock():
        print("[worker] 已有 worker 在跑，退出")
        return 0
    try:
        if a.eid:
            pq.mark(a.eid, "running", "生成中…")
            ok, msg = run_one(a.eid)
            pq.mark(a.eid, "done" if ok else "failed", msg)
            print(("[ok] " if ok else "[fail] ") + msg)
            return 0 if ok else 1

        if a.loop:
            print(f"[worker] 常驻模式，每 {a.loop}s 巡检一次；Ctrl+C 退出")
            while True:
                pq.heartbeat()
                n = process_pending()
                if n:
                    print(f"[worker] 本轮处理 {n} 条")
                time.sleep(a.loop)

        n = process_pending()
        print(f"[worker] 处理 {n} 条")
        return 0
    finally:
        pq.release_lock()


if __name__ == "__main__":
    raise SystemExit(main())
