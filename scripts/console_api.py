"""控制台的数据接口（2026-12-09）：流量与出口、采集运行、词表看板。

为什么单独成模块：gov_server.py 只管事件治理的读写，这三块是只读聚合，逻辑不重叠；
放在一起会让那 380 行变成一个什么都干的文件。

数据来源（都是现成文件/库，不新增写路径）：
  流量   logs/phone_quota.json（月用量·按天）、logs/traffic_stages.jsonl（阶段总量）、
         logs/egress_chunks.jsonl（分片台账）、logs/netbind_stats.json（域名）、
         logs/netbind.pid（代理存活）、config/egress.yaml + logs/ip_guard.json（槽位状态）
  采集   sentiment.db 的 job_runs（批次成败）、posts（平台产量）、comment_crawl_log（评论止损原因）
  词表   config/word_sources.yaml（真源）+ posts.keyword 近 30 天命中数
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "logs"
DB = ROOT / "data" / "sentiment.db"
STAGE_LOG = LOGS / "traffic_stages.jsonl"
PHONE_STATE = LOGS / "phone_quota.json"
NET_STATS = LOGS / "netbind_stats.json"
NET_PID = LOGS / "netbind.pid"


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _db():
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


# ───────────────────────── 流量与出口 ─────────────────────────

def _proxy_state() -> dict:
    """代理是否在跑：直接连端口（不用 os.kill(pid,0)——Windows 上那是 TerminateProcess）。"""
    import socket

    try:
        pid = int((NET_PID.read_text(encoding="ascii").strip() or "0") or 0) or None
    except (OSError, ValueError):
        pid = None
    port = 7891
    try:
        import yaml

        cfg = yaml.safe_load((ROOT / "config" / "network.yaml").read_text(encoding="utf-8")) or {}
        port = int(cfg.get("port") or 7891)
    except Exception:  # noqa: BLE001
        pass
    alive = False
    try:
        with socket.create_connection(("127.0.0.1", port), 0.8):
            alive = True
    except OSError:
        alive = False
    return {"pid": pid, "alive": alive, "port": port,
            "url": f"http://127.0.0.1:{port}"}


def _stages_today() -> list[dict]:
    """今日各阶段流量（traffic_stages.jsonl 一行一次打点）。"""
    today = _today()
    agg: dict[str, dict] = {}
    if not STAGE_LOG.exists():
        return []
    for line in STAGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        if today not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not str(r.get("ts") or "").startswith(today):
            continue
        key = str(r.get("stage") or "未命名")
        a = agg.setdefault(key, {"stage": key, "runs": 0, "mb": 0.0, "minutes": 0.0})
        a["runs"] += 1
        a["mb"] += float(r.get("total_mb") or 0)
        a["minutes"] += float(r.get("sec") or 0) / 60
    rows = sorted(agg.values(), key=lambda x: -x["mb"])
    for r in rows:
        r["mb"] = round(r["mb"], 1)
        r["minutes"] = round(r["minutes"], 1)
    return rows


def _chunks(since_days: int = 7) -> list[dict]:
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import traffic_meter as tm

        return tm.egress_rows(days=since_days, limit=2000)
    except Exception:  # noqa: BLE001
        return []


def _chunk_agg(rows: list[dict]) -> list[dict]:
    """按 平台 × 出口 汇总：次数、手机 MB、失败数（rc≠0 或有风控标记）、起止时间。"""
    agg: dict[tuple, dict] = {}
    for r in rows:
        k = (str(r.get("platform") or ""), str(r.get("egress") or ""))
        a = agg.setdefault(k, {"platform": k[0], "egress": k[1], "runs": 0,
                               "phone_mb": 0.0, "fail": 0, "markers": {},
                               "first_ts": "", "last_ts": ""})
        a["runs"] += 1
        ts = str(r.get("ts") or "")
        if ts:
            if not a["first_ts"] or ts < a["first_ts"]:
                a["first_ts"] = ts
            if ts > a["last_ts"]:
                a["last_ts"] = ts
        a["phone_mb"] += float(r.get("phone_mb") or 0)
        if (r.get("rc") not in (0, None)) or r.get("marker"):
            a["fail"] += 1
        mk = str(r.get("marker") or "")
        if mk:
            a["markers"][mk] = a["markers"].get(mk, 0) + 1
    out = sorted(agg.values(), key=lambda x: (-x["phone_mb"], -x["runs"]))
    for r in out:
        r["phone_mb"] = round(r["phone_mb"], 1)
    return out


def traffic_payload() -> dict:
    quota = {"month": time.strftime("%Y-%m"), "used_gb": 0.0, "quota_gb": 0.0,
             "exceeded": False, "days": {}}
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import traffic_meter as tm

        quota = tm.phone_usage(save=False)
    except Exception:  # noqa: BLE001
        raw = _read_json(PHONE_STATE, {}) or {}
        used = float(raw.get("used") or 0) / (1024 ** 3)
        quota.update(used_gb=used, days=raw.get("days") or {})

    slots: list[dict] = []
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import ip_guard

        slots = ip_guard.status()
    except Exception:  # noqa: BLE001
        slots = []

    rows = _chunks(7)
    return {
        "quota": quota,
        "proxy": _proxy_state(),
        "domains": _read_json(NET_STATS, {}) or {},
        "stages_today": _stages_today(),
        "chunks_7d": _chunk_agg(rows),
        "chunk_recent": rows[:40],
        "slots": slots,
        "policy": _policy(),
    }


def _policy() -> list[str]:
    """把当前出口策略读成几句人话（页面顶部展示，避免「为什么这条走手机」无处可查）。"""
    out = []
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import ip_guard

        cfg = ip_guard.load_cfg()
        for s in cfg["slots"]:
            kind = ip_guard.slot_kind("", s["id"], cfg)
            who = "/".join(s["platforms"]) or "-"
            stage = (" 仅 " + "/".join(s["stages"])) if s["stages"] else ""
            fb = (f"，主出口被封满 {s['fallback_after_min']} 分钟后启用"
                  if s["fallback_after_min"] else "")
            out.append(f"{s['id']}（{kind}）→ {who}{stage}{fb}")
    except Exception:  # noqa: BLE001
        pass
    return out


# ───────────────────────── 任务编排状态 ─────────────────────────

_TASK_DIR = Path(r"C:\Windows\System32\Tasks")
_TASK_SCHED_CACHE: dict[str, tuple[float, dict]] = {}
_TASK_SCHED_TTL = 300


def _dur_cn(iso: str) -> str:
    """ISO8601 时长（PT2H / PT30M / P1D）→「2 小时」这类中文。"""
    import re
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", iso or "")
    if not m:
        return iso or ""
    d, h, mi, se = (int(x or 0) for x in m.groups())
    parts = [f"{n} {u}" for n, u in ((d, "天"), (h, "小时"), (mi, "分钟"), (se, "秒")) if n]
    return " ".join(parts) or iso


def _task_schedule(task: str) -> dict:
    """从任务计划 XML（C:\\Windows\\System32\\Tasks\\<任务名>）读真实触发器，格式化成中文。

    不用 schtasks / PowerShell 子进程（沙箱安全策略拦子进程）；直接只读解析任务 XML，5 分钟缓存。
    读不到返回 {}，前端降级只显示计划任务名，不把整张卡拖崩。
    """
    if not task:
        return {}
    now = time.time()
    hit = _TASK_SCHED_CACHE.get(task)
    if hit and now - hit[0] < _TASK_SCHED_TTL:
        return hit[1]
    info: dict = {}
    path = _TASK_DIR / task.replace("\\", os.sep)
    try:
        import xml.etree.ElementTree as ET
        from datetime import datetime as _dt

        ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
        root = ET.parse(path).getroot()

        def txt(node, tag: str) -> str:
            el = node.find(tag) if node is not None else None
            return (el.text or "").strip() if el is not None else ""

        trigs: list[str] = []
        tparent = root.find(ns + "Triggers")
        for tr in list(tparent) if tparent is not None else []:
            tag = tr.tag.split("}")[-1]
            if txt(tr, ns + "Enabled").lower() == "false":
                continue
            start = txt(tr, ns + "StartBoundary")
            hhmm = ""
            if start:
                try:
                    d = _dt.fromisoformat(start.replace("Z", "+00:00"))
                    if d.tzinfo is not None:
                        d = d.astimezone()
                    hhmm = d.strftime("%H:%M")
                except ValueError:
                    hhmm = start
            rep = tr.find(ns + "Repetition")
            rep_t = ""
            if rep is not None:
                iv = txt(rep, ns + "Interval")
                du = txt(rep, ns + "Duration")
                if iv:
                    rep_t = "每 " + _dur_cn(iv) + (
                        "（持续 " + _dur_cn(du) + "）" if du and du != "P1D" else "")
            if tag == "CalendarTrigger":
                day = tr.find(ns + "ScheduleByDay")
                week = tr.find(ns + "ScheduleByWeek")
                if day is not None:
                    n = txt(day, ns + "DaysInterval")
                    base = (f"每 {n} 天" if n and n != "1" else "每天") + f" {hhmm}"
                elif week is not None:
                    n = txt(week, ns + "WeeksInterval")
                    base = (f"每 {n} 周" if n and n != "1" else "每周") + f" {hhmm}"
                else:
                    base = f"{hhmm or '?'} 起"
                if rep_t:
                    base += f" 起，{rep_t}"
                trigs.append(base)
            elif tag == "TimeTrigger":
                b = f"{hhmm or '?'} 起"
                if rep_t:
                    b += f"，{rep_t}"
                trigs.append(b)
            elif tag == "LogonTrigger":
                trigs.append("登录时")
            else:
                trigs.append(tag)
        if trigs:
            info["trigger"] = "；".join(trigs)
    except Exception:  # noqa: BLE001
        info = {}
    _TASK_SCHED_CACHE[task] = (now, info)
    return info


def _risk_advice(pf: str, marker: str, kind: str) -> str:
    """把平台冷却/熔断翻译成可执行的操作建议（2026-12-16）。

    登录统一入口：桌面「多平台扫码登录.cmd」= scripts/login_hub.py。
    按实测 marker（xhs 登录已过期 / zhihu 461 / wb 216|blocked / dy timeout|461）给具体做法。
    """
    m = str(marker or "")
    login = (f"双击桌面「多平台扫码登录.cmd」（或运行 .venv\\Scripts\\python.exe "
             f"scripts\\login_hub.py --platform {pf}）扫码登录")
    if kind == "breaker_expired":
        return ("上轮运行内熔断的标记（冷却已过期、不阻断）：下一批采集开始会自动复位并重试，"
                "若仍报风控才会重新写冷却；已重新登录的话无需再操作。")
    if any(k in m for k in ("登录", "过期", "cookie", "login", "session")):
        if pf == "xhs" and kind == "cooldown":
            return ("浏览器里扫码 ≠ 采集恢复：需完成收尾（导出 cookie 到 config/xhs_cookies.txt → "
                    "服务端校验通过 → 自动清冷却）。双击桌面「多平台扫码登录.cmd」选 xhs，或对已登录的"
                    "浏览器补收尾：.venv\\Scripts\\python.exe scripts\\xhs_login.py --no-open --force；"
                    "未收尾前冷却文件不会变，页面会继续显示旧状态。")
        return (f"登录态已过期：双击桌面「多平台扫码登录.cmd」选 {pf}（或运行 .venv\\Scripts\\python.exe "
                f"scripts\\login_hub.py --platform {pf}）扫码；登录后需收尾清除冷却，未清除前仍会被跳过。")
    if pf == "zhihu" and "461" in m:
        return (f"知乎 461 验证/风控（冷却期内会被跳过）：先{login}；仍报 461 需人工过验证页（滑块），"
                f"等冷却到期后再试。")
    if pf == "wb" and ("216" in m or "blocked" in m.lower()):
        return "微博账号级风控（216）：到期前重试只会继续被封，不要手动刷；等冷却自动到期（通常次日 00:00 后）。"
    if pf == "dy":
        return "抖音风控冷却：到期自动恢复，无需操作；持续反复时用桌面「多平台扫码登录.cmd」重登抖音。"
    if kind == "breaker":
        return "上轮运行内熔断（与冷却同时存在，以冷却到期为准）；到期后下批自动重试，熔断标记会在下批开始时自动复位。"
    return "平台冷却中：到期自动恢复；反复出现时检查登录态（桌面「多平台扫码登录.cmd」）。"


def jobs_payload() -> dict:
    """任务编排只读视图（2026-12-16）：config/jobs.yaml 的静态定义 + 今日实际状态。

    复用 pipeline/jobctl 的口径（load_jobs/latest_run/cooldown），不重造状态机；
    只读取，不触发任何任务。前端「采集运行」页顶部折叠卡消费本接口。
    """
    import sys as _sys
    pipeline = str(ROOT / "pipeline")
    if pipeline not in _sys.path:
        _sys.path.insert(0, pipeline)
        _sys.path.insert(0, str(ROOT))
    import jobctl  # noqa: PLC0415

    day = _today()
    out: dict = {"day": day, "jobs": [], "cooldowns": [], "breakers": [],
                 "alerts": [],
                 "refreshed_at": datetime.now().strftime("%H:%M:%S"),
                 "auto_refresh_sec": 30,
                 "status_note": "本表只读 logs/risk_cooldown.json（跨轮阻断）与 logs/risk_breaker.json"
                                "（上轮运行内熔断标记，下批开始自动复位）。在浏览器里扫码登录不会自动清冷却："
                                "必须完成收尾（导出 cookie + 服务端校验通过）才会消失；页面展开期间每 30 秒自动刷新。",
                 "login_hint": "扫码登录入口：桌面「多平台扫码登录.cmd」（等价 scripts\\login_hub.py --platform <平台>）",
                 "note": "窗口/时段/deadline 来自 config/jobs.yaml；实际状态来自 job_runs（当日），"
                         "历史批次由 run_log 回补。‘未运行’可能只是还没到点。"
                         "级别：必需 = 当天未完成会告警；可选 = 未完成不告警、也不影响其他任务"
                         "（意思是「非必需」，不是「每隔几小时跑」，频率看计划任务）。"
                         "触发列实时读 Windows 计划任务 XML（5 分钟缓存）；闸门来自 config/jobs.yaml。"}
    try:
        jobs = jobctl.load_jobs()
    except Exception as exc:  # noqa: BLE001
        out["alerts"].append(f"任务定义读取失败：{type(exc).__name__}: {exc}")
        return out
    try:
        conn = _db()
    except sqlite3.Error as exc:
        out["alerts"].append(f"数据库打不开：{exc}")
        return out
    try:
        jobctl.init_db(conn)
        now_hm = jobctl._now_hm()
        for name, cfg in jobs.items():
            lr = jobctl.latest_run(conn, name, day, cfg)
            w = cfg.get("window") or []
            task = cfg.get("task") or ""
            sch = _task_schedule(task) if task else {}
            evidence = ""
            ev = cfg.get("evidence_file") or ""
            if ev:
                try:
                    from datetime import datetime as _dt
                    mt = _dt.fromtimestamp((ROOT / ev).stat().st_mtime)
                    if mt.strftime("%Y-%m-%d") == day:
                        evidence = f"今日已运行 {mt.strftime('%H:%M')}（产物文件时间）"
                except OSError:
                    pass
            out["jobs"].append({
                "name": name,
                "label": cfg.get("label") or name,
                "desc": cfg.get("desc") or "",
                "task": task,
                "trigger": sch.get("trigger") or (f"计划任务 {task}" if task else ""),
                "gate": cfg.get("gate") or "",
                "evidence": evidence,
                "window": w,
                "deadline": cfg.get("deadline"),
                "required": bool(cfg.get("required")),
                "after": cfg.get("after") or [],
                "platforms": cfg.get("platforms") or [],
                "status": (lr or {}).get("status") or "未运行",
                "attempt": (lr or {}).get("attempt"),
                "reason": (lr or {}).get("reason"),
                "rc": (lr or {}).get("rc"),
                "started_at": (lr or {}).get("started_at"),
                "ended_at": (lr or {}).get("ended_at"),
                # 时段判定：帮助区分「未运行但还没到点」和「未运行且已过点」
                "in_window": bool(w) and jobctl._parse_hm(w[0]) <= now_hm <= jobctl._parse_hm(w[-1]),
            })
        disabled: set[str] = set()
        try:
            import yaml as _yaml

            pcfg = _yaml.safe_load((ROOT / "config" / "platforms.yaml").read_text(
                encoding="utf-8")) or {}
            disabled = {str(x) for x in (pcfg.get("disabled") or [])}
        except Exception:  # noqa: BLE001
            pass
        out["disabled_platforms"] = sorted(disabled)

        def _pf_advice(pf: str, m: str, kind: str) -> str:
            if pf in disabled:
                return (f"已在 config/platforms.yaml 停采：此条仅为历史风控标记，不参与采集、"
                        f"不会自动重试，也不影响其他平台；恢复采集（从 disabled 删掉 {pf}）"
                        f"后再按登录/冷却流程处理。")
            return _risk_advice(pf, m, kind)

        cool = jobctl.cooldown_platforms()
        raw_cool = _read_json(LOGS / "risk_cooldown.json", {})
        if not isinstance(raw_cool, dict):
            raw_cool = {}
        now_ts = time.time()
        for pf, (until, marker) in cool.items():
            rc = raw_cool.get(pf) or {}
            out["cooldowns"].append({"platform": pf, "until": until.strftime("%m-%d %H:%M"),
                                     "set_at": rc.get("set_at") or "",
                                     "marker": marker, "blocking": True,
                                     "disabled": pf in disabled,
                                     "advice": _pf_advice(pf, marker, "cooldown")})
        active_pf = {c["platform"] for c in out["cooldowns"]}
        for pf, m in jobctl.tripped_platforms().items():
            blocking = pf in active_pf
            raw = raw_cool.get(pf) or {}
            expired_at = ""
            if not blocking and raw.get("until"):
                try:
                    if float(raw["until"]) <= now_ts:
                        expired_at = datetime.fromtimestamp(float(raw["until"])).strftime("%m-%d %H:%M")
                except (TypeError, ValueError, OSError):
                    pass
            out["breakers"].append({
                "platform": pf, "marker": m, "blocking": blocking,
                "expired_at": expired_at,
                "disabled": pf in disabled,
                "advice": _pf_advice(pf, m, "breaker" if blocking else "breaker_expired")})
    except Exception as exc:  # noqa: BLE001
        out["alerts"].append(f"任务状态读取失败：{type(exc).__name__}: {exc}")
    finally:
        conn.close()
    return out


# ───────────────────────── 采集运行 ─────────────────────────

def crawl_payload(day: str | None = None) -> dict:
    server_today = _today()
    requested_day = day or server_today
    # 客户端浏览器时钟可能快于服务器（或误选未来日期）。未来日期没有任何运行记录，
    # 直接查询会显示成全 0，容易被误判为任务停摆；回退到服务器今天并明确提示。
    day = requested_day if requested_day <= server_today else server_today
    out = {"day": day, "server_today": server_today, "requested_day": requested_day,
           "jobs": [], "posts": [], "comments": [], "alerts": []}
    if requested_day > server_today:
        out["alerts"].append(
            f"查询日期 {requested_day} 晚于服务器今天 {server_today}，已自动改为查询 {server_today}")
    try:
        conn = _db()
    except sqlite3.Error as exc:
        out["alerts"].append(f"数据库打不开：{exc}")
        return out
    try:
        out["jobs"] = [dict(r) for r in conn.execute(
            "SELECT job, day, attempt, status, reason, rc, started_at, ended_at "
            "FROM job_runs WHERE day=? ORDER BY started_at", (day,))]
        # 平台产量：当日 vs 前一日
        cur = {r["platform"]: r["n"] for r in conn.execute(
            "SELECT platform, COUNT(*) n FROM posts WHERE date(collected_at)=? GROUP BY platform",
            (day,))}
        prev = {r["platform"]: r["n"] for r in conn.execute(
            "SELECT platform, COUNT(*) n FROM posts WHERE date(collected_at)=date(?, '-1 day') "
            "GROUP BY platform", (day,))}
        for p in sorted(set(cur) | set(prev)):
            out["posts"].append({"platform": p, "n": cur.get(p, 0),
                                 "prev": prev.get(p, 0)})
        # 评论：comment_crawl_log.day 是「被抓的那一天」，抓取动作常发生在次日凌晨，
        # 所以按 crawled_at 过滤，等于「这一天干活抓的评论」。
        out["comments"] = [dict(r) for r in conn.execute(
            "SELECT platform, COUNT(*) posts, SUM(expected) expected, SUM(fetched) fetched, "
            "SUM(CASE WHEN stop_reason='breaker' THEN 1 ELSE 0 END) breaker, "
            "MIN(crawled_at) first_ts, MAX(crawled_at) last_ts "
            "FROM comment_crawl_log WHERE date(crawled_at)=? GROUP BY platform ORDER BY posts DESC",
            (day,))]
        out["comment_reasons"] = [dict(r) for r in conn.execute(
            "SELECT platform, IFNULL(stop_reason,'') reason, COUNT(*) n, "
            "MIN(crawled_at) first_ts, MAX(crawled_at) last_ts "
            "FROM comment_crawl_log WHERE date(crawled_at)=? GROUP BY platform, reason "
            "ORDER BY n DESC", (day,))]
        # KPI 以实际入库评论为准：全量批的评论补齐/热帖刷新并非都写 comment_crawl_log，
        # 只看日志表会把“确实采到了评论”误显示成 0。
        out["comment_totals"] = [dict(r) for r in conn.execute(
            "SELECT platform, COUNT(*) fetched, MIN(collected_at) first_ts, MAX(collected_at) last_ts "
            "FROM comments WHERE date(collected_at)=? GROUP BY platform ORDER BY fetched DESC", (day,))]
    finally:
        conn.close()

    rows = [r for r in _chunks(2) if str(r.get("ts") or "").startswith(day)]
    out["egress"] = _chunk_agg(rows)
    # 失败与风控（今日分片台账里 rc≠0 或带 marker 的）
    bad = [r for r in rows if (r.get("rc") not in (0, None)) or r.get("marker")]
    out["failures"] = bad[:30]
    mks: dict[str, int] = {}
    for r in bad:
        k = f"{r.get('platform')} · {r.get('marker') or ('rc=' + str(r.get('rc')))}"
        mks[k] = mks.get(k, 0) + 1
    out["alerts"] += [f"{k} × {v}" for k, v in sorted(mks.items(), key=lambda kv: -kv[1])]
    # 静默失败提示：job 说 done，当日产量却是 0。hot_only 平台（如 tt 只取热榜）
    # 本来就不做关键词搜索，产量 0 属正常，不能报成失败。
    hot_only: set[str] = set()
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import platform_switch as ps

        for p in ("wb", "xhs", "dy", "tt"):
            try:
                if ps.is_hot_only(p):
                    hot_only.add(p)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        hot_only = {"tt"}
    out["hot_only"] = sorted(hot_only)
    done0 = [p["platform"] for p in out["posts"]
             if p["n"] == 0 and p["prev"] > 0 and p["platform"] not in hot_only]
    if done0:
        out["alerts"].append("产量归零（可能静默失败）：" + "、".join(done0))
    return out


# ───────────────────────── 词表看板 ─────────────────────────

def _word_sources() -> dict:
    try:
        import yaml

        return yaml.safe_load((ROOT / "config" / "word_sources.yaml").read_text(
            encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return {}


def _kw_hits(days: int = 30) -> dict[str, int]:
    """近 N 天各搜索词实际产出帖数（posts.keyword 是采集时的搜索词）。"""
    try:
        conn = _db()
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute(
            "SELECT IFNULL(keyword,'') k, COUNT(*) n FROM posts "
            "WHERE collected_at >= date('now', ?) GROUP BY k", (f"-{days} day",)).fetchall()
        return {(r["k"] or "").strip().lower(): r["n"] for r in rows}
    finally:
        conn.close()


def words_payload() -> dict:
    """词表看板：只读结构 + 命中统计 + 「疑似零产出」建议清单。

    只对**搜索词库**（属地兜底词库，抓取层真正拿去搜的词）算命中；scene/neg/hot/
    category 是分类判定词，本来就不当搜索词用，0 命中不说明任何问题。
    """
    src = _word_sources()
    hits = _kw_hits(30)
    libs, suggestions, ranked, search_words = [], [], [], []
    for key, lib in (src.get("wordlibs") or {}).items():
        rows = lib.get("rows") or []
        is_search = key == "shudi" or "属地" in str(lib.get("file") or "")
        words = []
        for r in rows:
            if isinstance(r, list) and len(r) >= 3:
                w = str(r[2]).strip()
                if w:
                    words.append({"word": w, "kind": str(r[1]), "type": str(r[3]),
                                  "std": str(r[4]) if len(r) > 4 else "",
                                  "level": str(r[6]) if len(r) > 6 else "",
                                  "note": str(r[7]) if len(r) > 7 else ""})
        zero = []
        if is_search:
            for w in words:
                n = hits.get(w["word"].lower(), 0)
                ranked.append({**w, "lib": key, "hits": n})
                if n == 0:
                    zero.append({**w, "lib": key, "hits": 0})
            search_words = words
        libs.append({"key": key, "file": lib.get("file") or "",
                     "rows": len(rows), "words": len(words), "search": is_search,
                     # 非搜索词库不算命中（它们用于分类判定，不是拿来搜的）
                     "hit": (len(words) - len(zero)) if is_search else None,
                     "zero": len(zero) if is_search else None})
        suggestions.extend(zero)

    # 产帖量的口径：posts.keyword 是采集时的搜索词，每个词每天都会被搜一遍，
    # 所以「命中」= 这条词确实带回了帖；真正要看的是**带回多少**。取后 25% 作观察项，
    # 而不是拍一个绝对阈值（不同城市/季节产出量差别很大）。
    ranked.sort(key=lambda w: w["hits"])
    weak_n = max(1, len(ranked) // 4)
    weak = [w for w in ranked[:weak_n] if w["hits"] > 0]
    themes = (src.get("themes") or {})
    topics = (src.get("topics") or {})
    trend = (src.get("trendradar") or {})

    def _items(node) -> int:
        if isinstance(node, dict):
            it = node.get("items")
            if isinstance(it, (list, dict)):
                return len(it)
        return 0

    vocab = src.get("topic_vocab") or {}
    mtimes = {}
    for f in ("word_sources.yaml", "themes.yaml", "topics.yaml"):
        p = ROOT / "config" / f
        try:
            mtimes[f] = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
        except OSError:
            mtimes[f] = ""
    return {
        "meta": src.get("meta") or {},
        "mtimes": mtimes,
        "libs": libs,
        "sections": {
            "themes": _items(themes),
            "topics": _items(topics),
            "topic_vocab": sum(len(v) if isinstance(v, (list, dict)) else 0
                               for v in vocab.values()) if isinstance(vocab, dict) else 0,
            "trendradar": len((trend.get("groups") or {})) if isinstance(trend, dict) else 0,
        },
        "suggestions": suggestions[:400],
        "suggestion_total": len(suggestions),
        "ranked": ranked,
        "weak": weak,
        "weak_total": len(weak),
        "hit_window_days": 30,
        "hint": "口径：posts.keyword 近 30 天产出帖数（每个属地词每天都会被搜到，"
                "所以「0 条」才是真问题，条数少多为「这段时间确实没新闻」或平台召回差）。"
                "判断后改 config/word_sources.yaml，再跑 scripts/sync_word_sources.py apply。",
    }

# ───────────────────────── 内容打标看板（热点话题/场景/类别） ─────────────────────────

_TAG_TYPES = (("hot_topic", "热点话题"), ("scene", "场景"), ("category", "类别"))


def _tag_window(conn, start: str, end: str) -> dict:
    """一个 published_at 窗口内的打标统计（start/end 为 'YYYY-MM-DD[ HH:MM:SS]'）。

    统一口径：
    - published_at 全表兼容 ISO 带 T（replace(x,'T',' ')）；
    - 分母用窗口内**属地帖**（is_local=1），与「太原舆情」口径一致；
    - 帖数按 distinct post_id，避免一条帖多标签被重复计数。
    """
    wd = "replace(p.published_at,'T',' ')"
    lo, hi = f"'{start}'", f"'{end}'"
    # 属地帖分母（按自然日传 'YYYY-MM-DD'，end 用次日 00:00 开区间）
    base_where = f"{wd} >= {lo} AND {wd} < {hi}"
    total = conn.execute(
        f"SELECT COUNT(*) c FROM posts p WHERE {base_where}").fetchone()["c"]
    local = conn.execute(
        f"SELECT COUNT(*) c FROM posts p WHERE {base_where} AND p.is_local=1").fetchone()["c"]
    types = {}
    for key, label in _TAG_TYPES:
        # 打标帖数（属地口径）与标签种类数、命中次数
        r = conn.execute(
            f"SELECT COUNT(DISTINCT t.post_id) posts, COUNT(*) hits, "
            f"COUNT(DISTINCT t.tag_value) kinds "
            f"FROM post_tags t JOIN posts p ON p.id=t.post_id "
            f"WHERE t.tag_type=? AND {base_where}", (key,)).fetchone()
        top = conn.execute(
            f"SELECT t.tag_value v, MAX(t.tag_category) cat, "
            f"COUNT(DISTINCT t.post_id) n "
            f"FROM post_tags t JOIN posts p ON p.id=t.post_id "
            f"WHERE t.tag_type=? AND {base_where} "
            f"GROUP BY t.tag_value ORDER BY n DESC, t.tag_value LIMIT 15", (key,)).fetchall()
        types[key] = {
            "label": label,
            "posts": r["posts"], "hits": r["hits"], "kinds": r["kinds"],
            "coverage": round(r["posts"] / local, 4) if local else 0,
            "top": [{"value": x["v"], "cat": x["cat"] or "", "n": x["n"]} for x in top],
        }
    return {"total": total, "local": local, "types": types}


def tags_payload(day: str | None = None, days: int = 7) -> dict:
    """内容打标看板：热点话题/场景/类别三类打标的分布、覆盖与趋势。

    - 当日快照 by day（默认今天），含每个标签 Top15 + 与前一日环比；
    - 近 days 天每日趋势（按天×tag_type 的打标帖数）；
    - 覆盖率分母 = 窗口内属地帖（is_local=1）。
    day 传 'YYYY-MM-DD'；无效/缺数据不抛错，前端显示空态。
    """
    try:
        conn = _db()
    except sqlite3.Error:
        return {"error": "数据库不可用"}
    try:
        day = day or _today()
        nxt = time.strftime("%Y-%m-%d", time.localtime(
            time.mktime(time.strptime(day, "%Y-%m-%d")) + 86400))
        prev = time.strftime("%Y-%m-%d", time.localtime(
            time.mktime(time.strptime(day, "%Y-%m-%d")) - 86400))
        cur = _tag_window(conn, day, nxt)
        pre = _tag_window(conn, prev, day)
        # 环比：直接查前一日每个 Top 标签的真实帖数（不能用 pre 的 Top15 映射——
        # 标签掉出前一日 Top15 会被误记成 0，如「城中村」真实 5 帖）。
        wd = "replace(p.published_at,'T',' ')"
        for key, _ in _TAG_TYPES:
            for x in cur["types"][key]["top"]:
                pr = conn.execute(
                    f"SELECT COUNT(DISTINCT t.post_id) n FROM post_tags t "
                    f"JOIN posts p ON p.id=t.post_id "
                    f"WHERE t.tag_type=? AND t.tag_value=? "
                    f"AND {wd} >= ? AND {wd} < ?",
                    (key, x["value"], prev, day)).fetchone()
                x["prev"] = pr["n"]
                x["delta"] = x["n"] - x["prev"]
        # 近 N 天趋势
        trend = conn.execute(
            "SELECT substr(replace(p.published_at,'T',' '),1,10) d, t.tag_type k, "
            "COUNT(DISTINCT t.post_id) n FROM post_tags t "
            "JOIN posts p ON p.id=t.post_id "
            "WHERE replace(p.published_at,'T',' ') >= date('now', ?) "
            "GROUP BY d, k ORDER BY d", (f"-{max(1, min(days, 90))} day",)).fetchall()
        td = {}
        for r in trend:
            td.setdefault(r["d"], {})[r["k"]] = r["n"]
        series = [{"day": d, **{k: td[d].get(k, 0) for k, _ in _TAG_TYPES}}
                  for d in sorted(td)]
        return {
            "day": day, "local": cur["local"], "total": cur["total"],
            "types": cur["types"], "prev_day": prev,
            "prev_local": pre["local"], "trend": series,
            "hint": "口径：按帖子的发布时间统计；打标帖数去重（一帖多标签只算 1 帖）；"
                    "覆盖率分母为该窗口内的属地帖。环比对比前一日同名标签的打标帖数。",
        }
    finally:
        conn.close()


# ───────────────────────── 公告台账（气象预警） ─────────────────────────

def bulletin_payload(eid: int | None = None) -> dict:
    """公告通道的只读视图。

    数据来自 bulletin_events / bulletin_posts（pipeline/bulletin.py 建的独立表），
    还没有并入 events 台账，所以这里同时标出「这条帖是否已被热点台账收走」，
    方便判断合流时双挂多少。
    """
    conn = _db()
    try:
        evs = [dict(r) for r in conn.execute(
            """SELECT id, name, ev_type, start_day, end_day, types, level,
                      posts_total, heat_total, platforms, areas, status,
                      ev_key, ev_place, event_id
                 FROM bulletin_events ORDER BY start_day DESC""")]
        for e in evs:
            e["in_ledger"] = conn.execute(
                """SELECT COUNT(*) FROM bulletin_posts b
                     JOIN event_posts p ON p.post_id = b.post_id
                    WHERE b.bulletin_id = ?""", (e["id"],)).fetchone()[0]
        out = {
            "items": evs,
            "total_posts": sum(e["posts_total"] for e in evs),
            "days": len({e["start_day"] for e in evs}),
            "note": "规则识别 + 过程建键，不经过模型，不看热度。"
                    "属地只收太原市及所辖县区；省级不含太原、外地、无地名一律不收。",
        }
        if eid:
            ev = conn.execute("SELECT * FROM bulletin_events WHERE id=?", (eid,)).fetchone()
            if not ev:
                return {"error": "not found"}
            out["detail"] = dict(ev)
            out["members"] = [dict(r) for r in conn.execute(
                """SELECT b.post_id, b.day, p.platform, p.published_at, p.keyword,
                          substr(COALESCE(p.content,''), 1, 180) content,
                          (SELECT GROUP_CONCAT(ep.event_id) FROM event_posts ep
                            WHERE ep.post_id = b.post_id) ledger_ids
                     FROM bulletin_posts b JOIN posts p ON p.id = b.post_id
                    WHERE b.bulletin_id = ? ORDER BY p.published_at""", (eid,))]
        return out
    finally:
        conn.close()
