"""实时状态快照：现在在跑什么 / 各平台采集新鲜度 / 最近运行记录 / 风控冷却 / 积压 / vLLM。

用法:
  python pipeline/status.py             # 人类可读快照
  python pipeline/status.py --json      # JSON 输出（供实时面板/脚本消费）

判断口径：
- 运行中：logs/.crawl.lock（爬取锁，带心跳）与 logs/.analyze.lock（分析锁）存在且新鲜。
- 平台新鲜度：profile（登录态目录 mtime ≈ 最近扫码）与 jsonl（最近一次落盘）的时长。
  jsonl 距现在 >36h 视为该平台已停滞（❌）；profile >24h 视为会话即将/已过期。
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (GBK 控制台守卫)
from db import get_conn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MC_DIR = ROOT / "vendor" / "MediaCrawler"
PROFILES = MC_DIR / "browser_data"
RAW = ROOT / "data" / "social_raw"
LOGS = ROOT / "logs"
REPORTS = ROOT / "reports"
LOCK_CRAWL = LOGS / ".crawl.lock"
LOCK_ANALYZE = LOGS / ".analyze.lock"
COOLDOWN = LOGS / "risk_cooldown.json"

PF_DIR = {"wb": "weibo", "xhs": "xhs", "dy": "douyin"}
PF_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音"}
JSONL_STALE_H = 36.0    # jsonl 距现在超过 36h = 该平台停滞
PROFILE_MAX_H = 24.0    # 登录态超过 24h = 会话到期（xhs 实测 ~24-25h）
LOCK_STALE_H = 8.0      # 与 crawl_common 一致


def _age_h(ts: datetime) -> float:
    return max(0.0, (datetime.now() - ts).total_seconds() / 3600.0)


def _lock_info(path: Path) -> dict | None:
    if not path.exists():
        return None
    age = _age_h(datetime.fromtimestamp(path.stat().st_mtime))
    txt = ""
    try:
        txt = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    return {"age_h": round(age, 1), "content": txt, "running": age < LOCK_STALE_H}


def _vllm_status() -> str:
    try:
        r = subprocess.run(
            [sys.executable, "-c",
             "import requests,sys; sys.exit(0 if requests.get('http://localhost:8000/v1/models',timeout=3).status_code==200 else 1)"],
            capture_output=True, timeout=10)
        return "ok" if r.returncode == 0 else "down"
    except Exception:
        return "unknown"


def main() -> None:
    as_json = "--json" in sys.argv
    now = datetime.now()
    out: dict = {"now": now.strftime("%Y-%m-%d %H:%M:%S"), "platforms": {}}

    # 1) 运行中（锁文件，带心跳；新鲜 = 正在跑）
    locks = {
        "crawl": _lock_info(LOCK_CRAWL),
        "analyze": _lock_info(LOCK_ANALYZE),
    }
    out["running"] = any(l and l["running"] for l in locks.values())

    # 2) 各平台：登录态 profile + jsonl 落盘新鲜度
    for pf, d in PF_DIR.items():
        prof = PROFILES / f"{pf}_user_data_dir"
        prof_age = _age_h(datetime.fromtimestamp(prof.stat().st_mtime)) if prof.exists() else None
        jdir = RAW / d / "jsonl"
        latest = max(jdir.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, default=None) if jdir.exists() else None
        jsonl_age = _age_h(datetime.fromtimestamp(latest.stat().st_mtime)) if latest else None
        out["platforms"][pf] = {
            "name": PF_NAME[pf],
            "profile_age_h": round(prof_age, 1) if prof_age is not None else None,
            "jsonl_age_h": round(jsonl_age, 1) if jsonl_age is not None else None,
            "latest_jsonl": latest.name if latest else None,
            "stalled": jsonl_age is not None and jsonl_age > JSONL_STALE_H,
            "session_ok": prof_age is not None and prof_age < PROFILE_MAX_H,
        }

    # 3) 风控冷却
    cooldown: dict = {}
    if COOLDOWN.exists():
        try:
            cooldown = json.loads(COOLDOWN.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cooldown = {}
    out["cooldown"] = cooldown

    # 4) 最近 run_log + 积压
    conn = get_conn()
    try:
        out["run_log"] = [dict(r) for r in conn.execute(
            "SELECT id,kind,ts,detail FROM run_log ORDER BY id DESC LIMIT 10")]
    except Exception as exc:
        out["run_log"] = [{"error": str(exc)}]
    try:
        out["backlog"] = conn.execute(
            "SELECT COUNT(*) c FROM posts p LEFT JOIN analyses a ON a.post_id=p.id "
            "WHERE a.post_id IS NULL").fetchone()["c"]
    except Exception:
        out["backlog"] = None

    # 5) 近 5 天入库趋势（按 published_at 口径，各平台每日帖数/评论数）
    try:
        rows = conn.execute(
            "SELECT p.platform, substr(p.published_at,1,10) d, "
            "COUNT(DISTINCT p.id) np, COUNT(c.id) nc "
            "FROM posts p LEFT JOIN comments c ON c.post_id=p.id "
            "WHERE p.published_at >= date('now','localtime','-5 days') "
            "GROUP BY p.platform, d ORDER BY d").fetchall()
        trend: dict[str, list] = {pf: [] for pf in PF_DIR}
        for r in rows:
            pf = r["platform"]
            if pf in trend:
                trend[pf].append({"d": r["d"][5:], "posts": r["np"], "comments": r["nc"]})
        out["trend"] = trend
    except Exception:
        out["trend"] = {}

    # 5) 最近简报
    briefs = sorted(REPORTS.glob("*.md"), key=lambda f: f.stat().st_mtime,
                    reverse=True)[:3] if REPORTS.exists() else []
    out["latest_briefs"] = [b.name for b in briefs]

    # 6) vLLM
    out["vllm"] = _vllm_status()

    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    # ---- 人类可读 ----
    print(f"# 实时状态 · {out['now']}")
    print(f"vLLM: {out['vllm']} ｜ 积压待分析: {out['backlog']} ｜ "
          f"爬取运行中: {'是' if out['running'] else '否'}")
    for k, l in locks.items():
        if l:
            print(f"  {k}锁: {'⏳ 在跑' if l['running'] else '⚠️ 残留'}（{l['age_h']}h）{l['content']}")
    print()
    print("## 各平台采集新鲜度（profile=登录态 / jsonl=最近落盘）")
    for pf, s in out["platforms"].items():
        st = "✅ 正常" if not s["stalled"] else "❌ 停滞"
        sess = "会话OK" if s["session_ok"] else "⚠️ 会话到期/过期"
        print(f"- {s['name']} [{st}] profile {s['profile_age_h']}h（{sess}）| "
              f"jsonl {s['jsonl_age_h']}h（{s['latest_jsonl']}）")
    print()
    print("## 近5天入库趋势（帖数/评论数）")
    for pf, s in out["platforms"].items():
        tl = out.get("trend", {}).get(pf, [])
        seg = "  ".join(f"{t['d']}:{t['posts']}/{t['comments']}" for t in tl) or "-"
        print(f"- {s['name']}: {seg}")
    print()
    print("## 风控冷却")
    print(json.dumps(cooldown, ensure_ascii=False) if cooldown else "- 无（未命中或已过期）")
    print()
    print("## 最近简报")
    print("\n".join(f"- {b}" for b in out["latest_briefs"]) or "- 无")
    print()
    print("## 最近运行记录（run_log 尾 10）")
    for r in out["run_log"]:
        print(f"- #{r['id']} [{r['kind']}] {r['ts']}  {r['detail']}")


if __name__ == "__main__":
    main()
