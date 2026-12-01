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
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (GBK 控制台守卫)
from db import get_conn  # noqa: E402
import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)

ROOT = Path(__file__).resolve().parent.parent
MC_DIR = ROOT / "vendor" / "MediaCrawler"
PROFILES = MC_DIR / "browser_data"
RAW = ROOT / "data" / "social_raw"
LOGS = ROOT / "logs"
REPORTS = ROOT / "reports"
LOCK_CRAWL = LOGS / ".crawl.lock"
LOCK_ANALYZE = LOGS / ".analyze.lock"
COOLDOWN = LOGS / "risk_cooldown.json"

PF_DIR = {"wb": "weibo", "xhs": "xhs", "dy": "douyin"}  # tt 走 CDP Chrome，无自有 user_data_dir，不入停滞检查
PF_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音", "tt": "今日头条",
           "site": "官媒网站"}
JSONL_STALE_H = 36.0    # jsonl 距现在超过 36h = 该平台停滞
PROFILE_MAX_H = 24.0    # 登录态超过 24h = 会话到期（xhs 实测 ~24-25h）
LOCK_STALE_H = 8.0      # 与 crawl_common 一致


def _cdp_on() -> bool:
    """CDP 模式且真实 Chrome 在线（运维笔记 #48）。

    与 health_check 同一口径：CDP 下登录态存在真实 Chrome 的 profile 里，
    MediaCrawler 自有 `*_user_data_dir` 不再更新 → 按 mtime 判「会话到期」必然误报。
    （本项目此检查有 4 处独立小实现，改端口/判活时一并记得。）
    """
    try:
        import socket
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        if not cfg.get("enabled"):
            return False
        port = int(cfg.get("debug_port") or 9222)
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return True
    except Exception:  # noqa: BLE001 - 判不了就当不在 CDP，退回 mtime 口径
        return False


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
    # 运维笔记 #52：锁存在但主人进程已死 → 不算在跑（crawl 入口取锁时会自动覆盖）
    try:
        from crawl_common import lock_owner_alive
        owner_alive = lock_owner_alive(txt)
    except Exception:
        owner_alive = None
    return {"age_h": round(age, 1), "content": txt,
            "running": age < LOCK_STALE_H and owner_alive is not False,
            "owner_alive": owner_alive}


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
            "disabled": not platform_switch.is_enabled(pf),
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
            "WHERE a.post_id IS NULL AND COALESCE(p.is_local, 1) = 1").fetchone()["c"]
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
            # 符号一律 ASCII/GBK 可编码：计划任务与控制台在 GBK 码页下，
            # gbk_guard 的 errors="replace" 会把 emoji 变成 "?"（运维笔记 #23 同源教训）
            print(f"  {k}锁: {'[在跑]' if l['running'] else '[残留!]'}（{l['age_h']}h）{l['content']}")
    print()
    print("## 各平台采集新鲜度（profile=登录态 / jsonl=最近落盘）")
    cdp_on = _cdp_on()
    for pf, s in out["platforms"].items():
        if s.get("disabled"):
            print(f"- {s['name']} [已停采]（config/platforms.yaml，不再采集，历史数据保留）")
            continue
        st = "[正常]" if not s["stalled"] else "[停滞!]"
        if cdp_on:
            sess = "登录态在 CDP Chrome（profile mtime 判据不适用）"
        else:
            sess = "会话OK" if s["session_ok"] else "[会话到期/过期]"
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
    if cooldown:
        for pf, v in cooldown.items():
            if not isinstance(v, dict):
                print(f"- {pf}: {v}")
                continue
            try:
                left_h = (float(v.get("until", 0)) - time.time()) / 3600
            except (TypeError, ValueError):
                left_h = float("nan")
            state = (f"剩余 {left_h:.1f}h（至 {datetime.fromtimestamp(float(v['until'])):%m-%d %H:%M}）"
                     if left_h > 0 else "已到期（下次运行自动放行）")
            print(f"- {pf}: 标记 `{v.get('marker', '?')}` 置于 {v.get('set_at', '?')}，{state}")
    else:
        print("- 无（未命中或已过期）")
    print()
    print("## 风控熔断（B.1，近 24h）")
    try:
        import risk_control as rc
        trips = rc.breaker().recent_trips(hours=24)
        if trips:
            for t in trips:
                print(f"- {t.get('platform')}/{t.get('phase')} @ {t.get('at')}："
                      f"标记 `{t.get('marker')}`（{t.get('severity')}）"
                      f"→ 放弃 {t.get('skipped_chunks', 0)} 片（该片之后剩余词/评论未采）")
        else:
            print("- 近 24h 无熔断事件")
        live = [f"{v.get('platform')}/{v.get('phase')}={v['consec']}连击"
                for v in rc.breaker().all_status().values() if v.get("consec")]
        if live:
            print("- 当前连击计数：" + "、".join(live)
                  + "（达 risk.yaml breaker.trip_after_chunks 即熔断）")
    except Exception as exc:  # noqa: BLE001
        print(f"- 状态不可读（logs/risk_breaker.json）: {exc}")
    print()
    print("## 最近简报")
    print("\n".join(f"- {b}" for b in out["latest_briefs"]) or "- 无")
    print()
    print("## 最近运行记录（run_log 尾 10）")
    for r in out["run_log"]:
        print(f"- #{r['id']} [{r['kind']}] {r['ts']}  {r['detail']}")


if __name__ == "__main__":
    main()
