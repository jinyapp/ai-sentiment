"""任务编排闸门（2026-12-04 档一）。

解决的问题（都不是假设，是实测）：
  · 12-03 18:00 增量批跑到 19:56，19:00 的评论批撞 .crawl.lock 直接丢弃，当天没落账；
  · 03:10 评论批整个落在 00:00 全量批的 6.5 小时窗口内，同样撞锁；
  · 撞了锁只写一行日志，没人统计，等于静默丢任务。

做法：把依赖/时限/等锁/风控/幂等收敛到一个 CLI，由各 run_*.ps1 在开头 check、
结尾 finish。任务定义见 config/jobs.yaml。

用法：
  python jobctl.py --job comment_tiers_18 --check        # 0=可跑 10..=跳过
  python jobctl.py --job comment_tiers_18 --finish --rc 0 [--log logs/xxx.log]
  python jobctl.py --status                              # 今日对账表
  python jobctl.py --reconcile --json                    # health 对账用
  python jobctl.py --list

退出码（--check）：
   0 可跑（已记 started）
  10 依赖未完成
  11 不在允许时段 / 已过 deadline
  12 今日已完成（幂等）
  13 平台风控冷却中
  14 等锁超时
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
JOBS_FILE = ROOT / "config" / "jobs.yaml"
BREAKER_FILE = ROOT / "logs" / "risk_breaker.json"
COOLDOWN_FILE = ROOT / "logs" / "risk_cooldown.json"
# 锁心跳静默阈值：crawl_common 心跳线程每 60s 刷一次 mtime，静默 10 分钟=持锁进程已死/卡死
LOCK_SILENT_SEC = 600

# 风控标记：出现这些就说明是被平台拦了，不是自己写错了，重试只会加重处罚
RISK_MARKERS = ("461", "216", "CAPTCHA", "captcha", "blocked", "验证码",
                "IPBlockError", "账号异常", "请登录")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import get_conn  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS job_runs (
  job        TEXT NOT NULL,
  day        TEXT NOT NULL,          -- 业务日 YYYY-MM-DD
  attempt    INTEGER NOT NULL DEFAULT 1,
  status     TEXT NOT NULL,          -- started | done | failed | failed_risk | skipped
  reason     TEXT,
  rc         INTEGER,
  started_at TEXT,
  ended_at   TEXT,
  PRIMARY KEY (job, day, attempt)
);
CREATE INDEX IF NOT EXISTS idx_job_runs_day ON job_runs(day, job);
"""


# ---------------- 配置 ----------------

def load_jobs() -> dict:
    raw = yaml.safe_load(JOBS_FILE.read_text(encoding="utf-8")) or {}
    defaults = raw.get("defaults") or {}
    out = {}
    for name, cfg in (raw.get("jobs") or {}).items():
        merged = dict(defaults)
        merged.update(cfg or {})
        merged.setdefault("retry", 1)
        merged.setdefault("required", False)
        merged.setdefault("platforms", [])
        out[name] = merged
    return out


def _parse_hm(s: str) -> time.struct_time:
    h, m = str(s).split(":")
    return time.strptime(f"{int(h):02d}:{int(m):02d}", "%H:%M")


def _now_hm() -> time.struct_time:
    return time.strptime(datetime.now().strftime("%H:%M"), "%H:%M")


# ---------------- 状态读写 ----------------

def init_db(conn) -> None:
    conn.executescript(DDL)
    conn.commit()


def latest_run(conn, job: str, day: str, cfg: dict | None = None) -> dict | None:
    row = conn.execute(
        "select job, day, attempt, status, reason, rc, started_at, ended_at "
        "from job_runs where job=? and day=? order by attempt desc limit 1",
        (job, day),
    ).fetchone()
    if row:
        keys = ("job", "day", "attempt", "status", "reason", "rc", "started_at", "ended_at")
        return dict(zip(keys, row))
    # job_runs 是 2026-12-04 才建的，历史批次不在表里：回查 run_log，避免上线首日
    # 把「昨天跑过的任务」全报成未运行
    if cfg and cfg.get("runlog"):
        return _backfill_from_runlog(conn, job, day, cfg)
    return None


def _backfill_from_runlog(conn, job: str, day: str, cfg: dict) -> dict | None:
    rk = cfg.get("runlog") or {}
    kind = rk.get("kind")
    if not kind:
        return None
    sql = "select ts, detail from run_log where kind=? and substr(ts,1,10)=? "
    args: list = [kind, day]
    if rk.get("match"):
        sql += "and detail like ? "
        args.append(f"%{rk['match']}%")
    if rk.get("not_match"):
        sql += "and detail not like ? "
        args.append(f"%{rk['not_match']}%")
    sql += "order by ts desc limit 1"
    r = conn.execute(sql, args).fetchone()
    if not r:
        return None
    return {"job": job, "day": day, "attempt": 0, "status": "done",
            "reason": f"backfilled:run_log {r[0][11:16]}", "rc": None,
            "started_at": None, "ended_at": r[0]}


def record(conn, job: str, day: str, status: str, reason: str = "",
           rc: int | None = None, attempt: int | None = None) -> int:
    last = latest_run(conn, job, day)
    if attempt is None:
        attempt = (last["attempt"] if last else 0) + (0 if last and last["status"] == "started" else 1)
        attempt = max(1, attempt)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "insert into job_runs(job, day, attempt, status, reason, rc, started_at, ended_at) "
        "values(?,?,?,?,?,?,?,?) "
        "on conflict(job, day, attempt) do update set "
        "status=excluded.status, reason=excluded.reason, rc=excluded.rc, ended_at=excluded.ended_at",
        (job, day, attempt, status, reason, rc, now, None if status == "started" else now),
    )
    conn.commit()
    return attempt


# ---------------- 风控 ----------------

def cooldown_platforms() -> dict:
    """返回 {platform: (until_dt, marker)}，只含仍在冷却期的。"""
    if not COOLDOWN_FILE.exists():
        return {}
    try:
        data = json.loads(COOLDOWN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    now = time.time()
    out = {}
    for pf, v in (data or {}).items():
        until = float((v or {}).get("until") or 0)
        if until > now:
            out[pf] = (datetime.fromtimestamp(until), (v or {}).get("marker"))
    return out


def tripped_platforms() -> dict:
    if not BREAKER_FILE.exists():
        return {}
    try:
        data = json.loads(BREAKER_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {k.split(":")[0]: v.get("last_marker")
            for k, v in (data or {}).items() if (v or {}).get("tripped")}


def risk_block(cfg: dict) -> str:
    """返回阻断原因；空串=不阻断。"""
    if not cfg.get("risk_skip"):
        return ""
    plats = cfg.get("platforms") or []
    if not plats:
        return ""
    cool = cooldown_platforms()
    hit = {p: cool[p] for p in plats if p in cool}
    if not hit:
        return ""
    # 全部平台都在冷却才算阻断；只挂一个平台仍可跑其余（crawl 内部按平台降级）
    if len(hit) < len(plats):
        return ""
    detail = ", ".join(f"{p}至 {u:%m-%d %H:%M}({m})" for p, (u, m) in hit.items())
    return f"平台冷却中：{detail}"


def is_risk_failure(log_path: str | None, rc: int) -> bool:
    """退出码非 0 且日志里出现风控标记 → 风控失败，不该重试。"""
    if rc == 0:
        return False
    if not log_path:
        return False
    p = Path(log_path)
    if not p.is_absolute():
        p = ROOT / log_path
    if not p.exists():
        return False
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")[-200_000:]
    except OSError:
        return False
    return any(m in text for m in RISK_MARKERS)


# ---------------- 锁 ----------------

def lock_path(cfg: dict) -> Path | None:
    lk = cfg.get("lock")
    return (ROOT / lk) if lk else None


def lock_alive(p: Path) -> bool:
    """锁是否仍被占用。

    口径一（旧）：mtime 超 8 小时视为残留。
    口径二（2026-12-10 新增，心跳静默）：持锁方 crawl_common 的心跳线程每 60s
    刷新一次 mtime，静默超过 10 分钟只会是进程已退出或卡死。此前只看 8 小时，
    2026-12-10 出现 pid=78488 已死、锁 mtime 还很新，等待方在 jobctl 里白等 300s 后放弃；
    crawl_common 自己认得出（它查 pid 存活），jobctl 没查，就成了等待侧的死角。
    """
    if not p.exists():
        return False
    age = time.time() - p.stat().st_mtime
    return age < LOCK_SILENT_SEC


def wait_lock(cfg: dict, max_sec: int) -> bool:
    p = lock_path(cfg)
    if not p:
        return True
    if not lock_alive(p):
        return True
    deadline = time.time() + max_sec
    waited = 0
    while time.time() < deadline:
        time.sleep(15)
        waited += 15
        if waited % 300 == 0:
            print(f"[jobctl] 等锁 {waited}s：{p.name} 仍被占用，继续等", flush=True)
        if not lock_alive(p):
            print(f"[jobctl] 锁已释放（等了 {waited}s），继续", flush=True)
            return True
    return False


# ---------------- 子命令 ----------------

def cmd_check(args) -> int:
    jobs = load_jobs()
    if args.job not in jobs:
        print(f"[jobctl] 未定义的任务: {args.job}（见 config/jobs.yaml）")
        return 2
    cfg = jobs[args.job]
    day = args.day or datetime.now().strftime("%Y-%m-%d")
    if args.wait_after == 0:
        args.wait_after = int(cfg.get("wait_after_sec") or 0)
    if args.wait_lock is None:
        args.wait_lock = int(cfg.get("wait_lock_sec") or 0)
    conn = get_conn()
    init_db(conn)

    last = latest_run(conn, args.job, day, cfg)
    _backfilled = bool(last and str(last.get("reason") or "").startswith("backfilled"))
    if last and last["status"] == "done" and not args.force and not _backfilled:
        print(f"[jobctl] {args.job} 今日已完成（attempt={last['attempt']}），跳过")
        return 12
    if _backfilled:
        # 回填只用于对账（避免上线首日假告警），不代表本次该跳过：
        # 今天 19:00 的正式批次仍要跑，只把它当成「历史痕迹」
        print(f"[jobctl] {args.job} 今日有历史记录（{last['reason']}），不阻断本次开跑")
    # 已经在跑（例如手动补跑与计划任务撞上）：4 小时内不重复开
    if last and last["status"] == "started" and not args.force:
        try:
            started = datetime.strptime(last["started_at"], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            started = None
        if started and (datetime.now() - started) < timedelta(hours=4):
            print(f"[jobctl] {args.job} 正在运行（自 {last['started_at']} 起），跳过")
            return 12

    now = _now_hm()
    if args.force_window:
        pass
    else:
        win = cfg.get("window")
        if win:
            start, end = _parse_hm(win[0]), _parse_hm(win[1])
            if not (start <= now <= end):
                print(f"[jobctl] {args.job} 不在允许时段 {win[0]}~{win[1]}，当前 "
                      f"{datetime.now():%H:%M}，跳过")
                record(conn, args.job, day, "skipped", f"out_of_window {win[0]}-{win[1]}")
                return 11
        dl = cfg.get("deadline")
        if dl and now > _parse_hm(dl):
            print(f"[jobctl] {args.job} 已过 deadline {dl}，跳过")
            record(conn, args.job, day, "skipped", f"past_deadline {dl}")
            return 11

    # 依赖：当天必须 completed；--wait-after 时轮询等待
    for dep in cfg.get("after") or []:
        d = latest_run(conn, dep, day, jobs.get(dep))
        if d and d["status"] == "done":
            continue
        if args.wait_after > 0:
            waited = 0
            while waited < args.wait_after:
                time.sleep(30)
                waited += 30
                d = latest_run(conn, dep, day, jobs.get(dep))
                if d and d["status"] == "done":
                    print(f"[jobctl] 依赖 {dep} 已完成（等了 {waited}s）")
                    break
                print(f"[jobctl] 等依赖 {dep}：{waited}s", flush=True)
            else:
                print(f"[jobctl] 依赖 {dep} 未在 {args.wait_after}s 内完成，跳过")
                record(conn, args.job, day, "skipped", f"dep_pending:{dep}")
                return 10
            continue
        print(f"[jobctl] 依赖 {dep} 尚未完成（{d['status'] if d else '未运行'}），跳过")
        record(conn, args.job, day, "skipped", f"dep_pending:{dep}")
        return 10

    why = risk_block(cfg)
    if why:
        print(f"[jobctl] {args.job} 跳过：{why}")
        record(conn, args.job, day, "skipped", f"risk:{why}")
        return 13

    if not wait_lock(cfg, args.wait_lock):
        print(f"[jobctl] {args.job} 等锁超时（{args.wait_lock}s），本次放弃")
        record(conn, args.job, day, "skipped", "lock_timeout")
        return 14

    attempt = record(conn, args.job, day, "started")
    print(f"[jobctl] {args.job} 开跑 day={day} attempt={attempt}")
    return 0


def cmd_finish(args) -> int:
    jobs = load_jobs()
    day = args.day or datetime.now().strftime("%Y-%m-%d")
    conn = get_conn()
    init_db(conn)
    rc = args.rc
    if rc == 0:
        status, reason = "done", ""
    elif is_risk_failure(args.log, rc):
        status, reason = "failed_risk", "平台风控拦截，不重试"
    else:
        status, reason = "failed", ""
    attempt = record(conn, args.job, day, status, reason, rc)
    print(f"[jobctl] {args.job} 收尾 status={status} rc={rc} attempt={attempt} {reason}")
    return 0 if status == "done" else rc


def cmd_classify(args) -> int:
    """给 wrapper 判断这次失败该不该重试：0=可重试，3=风控拦截不要重试。"""
    if is_risk_failure(args.log, args.rc):
        print("[jobctl] 判定：平台风控拦截，不重试（重试会加重处罚）")
        return 3
    print("[jobctl] 判定：非风控失败，可重试")
    return 0


def cmd_status(args) -> int:
    jobs = load_jobs()
    day = args.day or datetime.now().strftime("%Y-%m-%d")
    conn = get_conn()
    init_db(conn)
    rows = []
    now = _now_hm()
    for name, cfg in jobs.items():
        last = latest_run(conn, name, day, cfg)
        st = last["status"] if last else "未运行"
        note = (last or {}).get("reason") or ""
        dl = cfg.get("deadline") or "-"
        overdue = ""
        if cfg.get("required") and st not in ("done",):
            if dl != "-" and now > _parse_hm(dl):
                overdue = "【超期未完成】"
        level = "必需" if cfg.get("required") else ""
        rows.append((name, st, note, dl, level, overdue))
    cool = cooldown_platforms()
    cool_txt = ", ".join(f"{p}→{u:%m-%d %H:%M}({m})" for p, (u, m) in cool.items()) or "无"
    print(f"=== 任务对账 {day} ===")
    print(f"{'任务':<18}{'状态':<14}{'deadline':<10}{'级别':<6}说明")
    for name, st, note, dl, lv, overdue in rows:
        print(f"{name:<18}{st:<14}{dl:<10}{lv:<6}{overdue}{note}")
    print(f"\n平台冷却：{cool_txt}")
    return 0


def cmd_reconcile(args) -> int:
    """health 用：返回超过 deadline 仍未完成的 required 任务。"""
    jobs = load_jobs()
    day = args.day or datetime.now().strftime("%Y-%m-%d")
    conn = get_conn()
    init_db(conn)
    now = _now_hm()
    bad = []
    for name, cfg in jobs.items():
        if not cfg.get("required"):
            continue
        dl = cfg.get("deadline")
        if not dl or now <= _parse_hm(dl):
            continue
        last = latest_run(conn, name, day, cfg)
        if last and last["status"] == "done":
            continue
        bad.append({
            "job": name,
            "status": (last or {}).get("status", "未运行"),
            "reason": (last or {}).get("reason", ""),
            "deadline": dl,
        })
    if args.json:
        print(json.dumps({"day": day, "missing": bad}, ensure_ascii=False))
    else:
        if not bad:
            print(f"[jobctl] {day} 必需任务全部完成")
        for b in bad:
            print(f"[jobctl] {day} 缺任务 {b['job']}（{b['status']} {b['reason']}，deadline {b['deadline']}）")
    return 1 if bad else 0


def cmd_list(args) -> int:
    jobs = load_jobs()
    for name, cfg in jobs.items():
        dep = ",".join(cfg.get("after") or []) or "-"
        win = "-".join(cfg.get("window") or ["-", "-"])
        print(f"{name:<18} window={win:<12} deadline={cfg.get('deadline','-'):<6} "
              f"after={dep:<20} retry={cfg.get('retry')} required={cfg.get('required')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="任务编排闸门")
    ap.add_argument("--job")
    ap.add_argument("--day", help="业务日 YYYY-MM-DD，默认今天")
    ap.add_argument("--check", action="store_true", help="判断能否开跑（0=可跑）")
    ap.add_argument("--finish", action="store_true", help="记录结果")
    ap.add_argument("--rc", type=int, default=0)
    ap.add_argument("--log", help="本次运行的日志文件，用于风控识别")
    ap.add_argument("--status", action="store_true", help="今日对账表")
    ap.add_argument("--reconcile", action="store_true", help="超期未完成清单（health 用）")
    ap.add_argument("--classify", action="store_true", help="判定失败是否可重试（0=可，3=风控）")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--wait-lock", type=int, default=None, help="等锁秒数上限")
    ap.add_argument("--wait-after", type=int, default=0, help="等依赖完成的秒数上限")
    ap.add_argument("--force", action="store_true", help="忽略今日已完成")
    ap.add_argument("--force-window", action="store_true", help="忽略时段限制")
    args = ap.parse_args()

    if args.list:
        return cmd_list(args)
    if args.status:
        return cmd_status(args)
    if args.reconcile:
        return cmd_reconcile(args)
    if args.classify:
        return cmd_classify(args)
    if not args.job:
        ap.error("必须指定 --job，或使用 --status/--reconcile/--list")

    jobs = load_jobs()
    if args.check:
        return cmd_check(args)
    if args.finish:
        return cmd_finish(args)
    ap.error("必须指定 --check 或 --finish")
    return 2


if __name__ == "__main__":
    sys.exit(main())
