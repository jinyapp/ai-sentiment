# coding=utf-8
"""系统健康检查：分析积压 + 锁残留 + vLLM 探活 + 采集日志新鲜度 + xhs 会话
+ 批次失败/邮件失败/推送停摆（run_log 尾部，2026-08-28 待做事项 #4）。

替代「每天人工读 RESUME 巡检」的关键项自动核验；发现异常时（--send）走 notify.py
发告警邮件，正常静默/极简输出（计划任务友好）。

告警去重（2026-08-28 用户确认）：同一异常指纹（告警文本）ALERT_DEDUP_HOURS=3h（稳定指纹 _fingerprint，xhs 会话/登录 12h，见 #45）
内不重复发信（状态存 DB state 表 health_last_alerts）；恢复正常时发一次
「已恢复」，恢复后 3h 内异常复发也重新发信（窗口以恢复时刻起算）。

用法:
  python pipeline/health_check.py            # 打印健康摘要
  python pipeline/health_check.py --send     # 异常时发告警邮件（带去重）
  python pipeline/health_check.py --quiet    # 正常静默，仅异常时打印（计划任务用）
  python pipeline/health_check.py --reset-dedup   # 清空去重状态（调试用）

计划任务：ai-sentiment-health 每 30 分钟 --quiet --send（运维笔记 #40）。
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

from db import get_conn  # noqa: E402

# 告警阈值
BACKLOG_ALERT = 1000        # 未分析积压超过该值告警（正常每日新增 < 500）
CRAWL_STALE_HOURS = 24.0    # 三平台采集日志均超该小时未更新 → 疑似采集断供
LOCK_STALE_HOURS = 8.0      # 与 crawl_common 一致：锁 mtime 超 8h 视为崩溃残留
RUNLOG_STALE_HOURS = 12.0   # run_log 末条超该小时未更新 → 疑似流水线停摆
XHS_SESSION_LIFE_H = 23.0   # xhs 会话寿命（实测 ~24-25h，按保守 23h 预警，留 1h 余量）
XHS_EXPIRE_MARGIN_H = 2.0   # 到期前该小时数内触发"即将到期"提醒，给人工扫码缓冲
ALERT_DEDUP_HOURS = 3.0     # 同一异常指纹 3h 内不重复发信（2026-08-28 用户确认）
XHS_ALERT_DEDUP_HOURS = 12.0  # xhs 会话类告警专用长窗口（2026-08-31）：会话需人工扫码，
                               # 短窗口下指纹每 3h 变一次导致垃圾邮件；12h 内同指纹只发一次
RUNLOG_TAIL_ROWS = 30       # 批次失败/推送停摆检测扫 run_log 尾部行数
PUSH_STALE_HOURS = 14.0     # run_log 近 14h 内应有一次 push/brief 邮件推送（覆盖 15:00 批次 + 20:30 晚报两个推送窗口）


def _dedup_window_for(alert: str) -> float:
    """按告警类别选去重窗口（小时）。xhs 会话/登录类 → 12h，其他 → 3h。

    传参是稳定指纹（_fingerprint 产物）或原始文案均可：两者都以
    "xhs 会话"/"xhs 登录" 开头。
    """
    if alert.startswith("xhs 会话") or alert.startswith("xhs 登录"):
        return XHS_ALERT_DEDUP_HOURS
    return ALERT_DEDUP_HOURS


def _fingerprint(alert: str) -> str:
    """把动态数值抹平为占位符，返回稳定指纹用于去重（2026-08-31）。

    告警文案本身保留动态数值（给人看，便于判断严重程度），但去重状态表里
    只存指纹。动态数值（age 小时数、backlog 帖子数、时间戳）不再参与指纹
    比较，避免"同一异常每 30 分钟数值变化一次 → 指纹变化 → 去重失效"。
    规则：
    - "最近扫码 26h 前" / "约 1.2h 后失效" → 占位符 {AGE}/{LEFT}
    - "分析积压 1234 帖" → {N}
    - "爬取锁残留（8.5h 前写入" → {AGE}h
    - ISO 时间戳 / "08-31 15:00" → {TS}
    - "run_log 末条 15h 未更新" → {AGE}h
    """
    t = re.sub(r"最近扫码 \d+(?:\.\d+)?h 前", "最近扫码 {AGE}h 前", alert)
    t = re.sub(r"约 \d+(?:\.\d+)?h 后失效", "约 {LEFT}h 后失效", t)
    t = re.sub(r"分析积压 \d+ 帖", "分析积压 {N} 帖", t)
    t = re.sub(r"(\d+(?:\.\d+)?)h 前写入", "{AGE}h 前写入", t)
    t = re.sub(r"run_log 末条 \d+h 未更新", "run_log 末条 {AGE}h 未更新", t)
    t = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "{TS}", t)
    t = re.sub(r"最后推送 \d{2}-\d{2} \d{2}:\d{2}", "最后推送 {TS}", t)
    return t


def _db_stats() -> dict:
    conn = get_conn()
    out = {}
    for name in ("posts", "comments", "analyses", "warnings"):
        out[name] = conn.execute(f"SELECT COUNT(*) c FROM {name}").fetchone()["c"]
    out["backlog"] = conn.execute(
        "SELECT COUNT(*) c FROM posts p LEFT JOIN analyses a ON a.post_id=p.id "
        "WHERE a.post_id IS NULL AND length(coalesce(p.content,''))>0").fetchone()["c"]
    row = conn.execute("SELECT detail, ts FROM run_log ORDER BY id DESC LIMIT 1").fetchone()
    out["last_run"] = (row["detail"], row["ts"]) if row else ("", "")
    out["recent"] = [
        (r["ts"], r["kind"], r["detail"])
        for r in conn.execute(
            "SELECT ts, kind, detail FROM run_log ORDER BY id DESC LIMIT ?",
            (RUNLOG_TAIL_ROWS,)).fetchall()]
    conn.close()
    return out


def _lock_state() -> dict:
    lock = ROOT / "logs" / ".crawl.lock"
    if not lock.exists():
        return {"exists": False}
    age_h = (datetime.now() - datetime.fromtimestamp(lock.stat().st_mtime)).total_seconds() / 3600
    content = lock.read_text(encoding="utf-8", errors="replace").strip()
    return {"exists": True, "age_h": round(age_h, 1), "content": content,
            "stale": age_h > LOCK_STALE_HOURS}


def _vllm_ok() -> bool:
    try:
        import requests
        r = requests.get("http://localhost:8000/v1/models", timeout=5)
        return r.status_code == 200
    except Exception:
        return False


# ---- CDP 连真实 Chrome（2026-08-31 方案 B，运维笔记 #48）----
CDP_YAML = ROOT / "config" / "cdp.yaml"


def _cdp_config() -> dict:
    """读取 config/cdp.yaml → {'enabled': bool, 'debug_port': int}。"""
    try:
        import yaml
        cfg = yaml.safe_load(CDP_YAML.read_text(encoding="utf-8")) or {}
    except Exception:
        return {"enabled": False, "debug_port": 9222}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "debug_port": int(cfg.get("debug_port", 9222) or 9222),
    }


def _cdp_alive(port: int) -> bool:
    """CDP Chrome 调试端口是否在监听（socket 快速探测）。"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _cdp_state() -> dict:
    """CDP 状态：{'enabled': bool, 'alive': bool, 'port': int}。"""
    cfg = _cdp_config()
    return {
        "enabled": cfg["enabled"],
        "alive": _cdp_alive(cfg["debug_port"]) if cfg["enabled"] else False,
        "port": cfg["debug_port"],
    }


def _crawl_log_freshness() -> dict:
    out = {}
    for pf in ("wb", "xhs", "dy"):
        p = ROOT / "logs" / f"{pf}_crawl.log"
        if not p.exists():
            out[pf] = None
            continue
        out[pf] = round((datetime.now() - datetime.fromtimestamp(p.stat().st_mtime))
                        .total_seconds() / 3600, 1)
    return out


def _xhs_login_expired() -> bool:
    p = ROOT / "logs" / "xhs_crawl.log"
    if not p.exists():
        return False
    # 只看近 48h 内新增的日志段（文件跨多次运行追加）
    tail = p.read_text(encoding="utf-8", errors="replace")[-200_000:]
    return ("登录已过期" in tail) or ("DataFetchError: 登录已过期" in tail)


def _xhs_profile_age_h() -> float | None:
    """xhs 登录态目录（Playwright user_data_dir）的 mtime 距现在的时长。

    扫码登录成功后浏览器会把 cookie 落盘到该目录并更新 mtime，故以 mtime
    近似「最近一次有效扫码时间」。返回 None = 目录不存在（未登录）。
    """
    d = ROOT / "vendor" / "MediaCrawler" / "browser_data" / "xhs_user_data_dir"
    if not d.exists():
        return None
    return (datetime.now() - datetime.fromtimestamp(d.stat().st_mtime)).total_seconds() / 3600


def _xhs_session_expiring() -> str | None:
    """xhs 会话是否「已过期 / 即将到期」。返回告警文案，安全则返回 None。

    以 profile 目录 mtime 近似最近扫码时间，叠加经验会话寿命 23h 判定：
    - age > 23h            → 已过期（需立即重扫）
    - 23h - 2h < age <= 23h → 2h 内到期（需人工扫码缓冲）
    """
    age = _xhs_profile_age_h()
    if age is None:
        return None
    if age > XHS_SESSION_LIFE_H:
        return f"xhs 会话已过期（最近扫码 {age:.0f}h 前，寿命 ~{XHS_SESSION_LIFE_H:.0f}h）：需人工扫码重登"
    if age > XHS_SESSION_LIFE_H - XHS_EXPIRE_MARGIN_H:
        left = XHS_SESSION_LIFE_H - age
        return (f"xhs 会话即将到期（约 {left:.1f}h 后失效，最近扫码 {age:.1f}h 前）："
                f"请提前人工扫码续期，否则下一批次将空跑")
    return None


def _runlog_recent_issues(recent: list[tuple[str, str, str]]) -> list[str]:
    """扫 run_log 尾部近 RUNLOG_TAIL_ROWS 条 (ts, kind, detail)：批次失败 / 推送停摆。

    批次失败：detail 含 "failures=wb|xhs|dy"（非 "-"）→ 指明平台，建议查对应
    logs/{pf}_crawl.log 尾部；461 等风控由 xhs 专项检查覆盖。
    推送停摆：近 PUSH_STALE_HOURS 内 run_log 无任何 kind=push/brief 记录
    （15:00 批次简报 + 20:30 晚报每天至少各推一次）→ 邮件链路疑似故障。
    """
    msgs: list[str] = []
    now = datetime.now()
    for ts, kind, detail in recent:
        m = re.search(r"failures=([a-z,]+)", detail)
        if m and m.group(1) != "-":
            pfs = m.group(1).replace(",", "/")
            msgs.append(f"采集批次失败（{ts}，平台 {pfs}）：查对应 logs/<平台>_crawl.log 尾部；"
                        f"461/captcha 类风控见 xhs 专项检查")
    if recent:
        push_kinds = {"push", "brief"}
        last_push_ts = None
        for ts, kind, _detail in recent:
            if kind in push_kinds:
                try:
                    t = datetime.fromisoformat(ts)
                    if last_push_ts is None or t > last_push_ts:
                        last_push_ts = t
                except ValueError:
                    pass
        if last_push_ts is None or (now - last_push_ts).total_seconds() / 3600 > PUSH_STALE_HOURS:
            last_str = last_push_ts.strftime("%m-%d %H:%M") if last_push_ts else "无记录"
            msgs.append(f"近 {PUSH_STALE_HOURS:g}h 无邮件推送记录（15:00 批次/20:30 晚报应各推一次，"
                        f"最后推送 {last_str}）：邮件链路疑似故障，查 SMTP/网络")
    return msgs


def _load_alert_state(conn) -> dict:
    """去重状态（DB state 表）：{'alerts': {指纹: 首次发现ts}, 'last_recovery': ts|None}"""
    import json
    rows = conn.execute(
        "SELECT key, value FROM state WHERE key IN ('health_last_alerts','health_last_recovery')").fetchall()
    data = {r["key"]: r["value"] for r in rows}
    out = {"alerts": {}, "last_recovery": None}
    try:
        v = json.loads(data.get("health_last_alerts") or "{}")
        if isinstance(v, dict):
            out["alerts"] = v
    except (ValueError, TypeError):
        out["alerts"] = {}
    out["last_recovery"] = data.get("health_last_recovery")
    return out


def _save_alert_state(conn, alerts: dict, last_recovery) -> None:
    """写去重状态。alerts 传 None 表示清除告警指纹（恢复后不留指纹，
    便于下次异常复发时立即重新发信，不被 3h 窗口吞掉）。"""
    import json
    conn.execute("DELETE FROM state WHERE key IN ('health_last_alerts','health_last_recovery')")
    if alerts is not None:
        conn.execute("INSERT INTO state(key,value) VALUES(?,?)",
                     ("health_last_alerts", json.dumps(alerts, ensure_ascii=False)))
    if last_recovery:
        conn.execute("INSERT INTO state(key,value) VALUES(?,?)",
                     ("health_last_recovery", last_recovery))
    conn.commit()


def _parse_ts(ts) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _dedup(send: bool, st: dict, alerts: list, now: datetime,
           conn=None) -> list[str] | None:
    """去重/恢复核心（无副作用的纯逻辑 + 状态读写）。

    参数 alerts 应为「稳定指纹」（见 _fingerprint）：同一异常即使动态数值
    变化也保持同一指纹，去重才不会失效。去重窗口按告警类别取
    （_dedup_window_for）：xhs 会话/登录类 12h，其他 3h。
    恢复通知走全局 ALERT_DEDUP_HOURS 窗口（__RECOVERY__ 标记）。

    返回 send_alerts 列表（指纹）；None 表示 send=False 调用方未要求。
    """
    if not send:
        return None
    now_ts = now.isoformat(timespec="seconds")
    # 按各自类别窗口剪除过期的历史指纹（窗口内指纹保持原首次时间戳）
    st["alerts"] = {k: v for k, v in st["alerts"].items()
                    if _parse_ts(v) and (now - _parse_ts(v)).total_seconds() / 3600
                    < _dedup_window_for(k)}
    was_alerting = bool(st["alerts"])

    if not alerts and was_alerting:
        # 恢复通知：上轮有指纹、本轮零告警，且距上次恢复 >=3h 或从未发过恢复。
        # 指纹清空（传 None）：下次异常复发立即重新入窗、可再发信。
        lr = _parse_ts(st.get("last_recovery"))
        if lr is None or (now - lr).total_seconds() / 3600 >= ALERT_DEDUP_HOURS:
            _save_alert_state(conn, None, now_ts)
            return ["__RECOVERY__"]
        _save_alert_state(conn, None, st.get("last_recovery"))
        return []

    if alerts:
        # 本轮有异常（含部分在各自窗口内）：只发「新指纹」，窗口内指纹保持原首次时间戳
        fresh_alerts = [a for a in alerts if a not in st["alerts"]]
        for a in fresh_alerts:
            st["alerts"][a] = now_ts
        _save_alert_state(conn, st["alerts"], st.get("last_recovery"))
        return fresh_alerts

    # 本轮无异常且此前也无指纹：清状态
    _save_alert_state(conn, None, st.get("last_recovery"))
    return []


def run(send: bool = False, alerts_override=None) -> tuple[dict, list[str], list[str]]:
    """返回 (info, raw_alerts, send_alerts)。

    send=False（调试/打印）：send_alerts 为 None，按原始告警处理。
    send=True（--send）：send_alerts 为「本轮需发送」的告警列表；为空表示
    本轮不发信（正常 / 全部在 3h 去重窗口内 / 恢复窗口内）。
    恢复通知经 send_alerts=["__RECOVERY__"] 标记（见 main）。
    """
    alerts: list[str] = []
    s = _db_stats()
    lock = _lock_state()
    lock["stale"] = lock.get("stale", False)
    vllm = _vllm_ok()
    fresh = _crawl_log_freshness()
    cdp = _cdp_state()  # 方案 B：CDP 连真实 Chrome（运维笔记 #48）

    if s["backlog"] > BACKLOG_ALERT:
        alerts.append(f"分析积压 {s['backlog']} 帖（阈值 {BACKLOG_ALERT}），覆盖不足，报告情感口径失真")
    if not vllm:
        alerts.append("本地 vLLM 未就绪（localhost:8000 不可达），分析/聚类/研判将全部降级")
    if cdp["enabled"] and not cdp["alive"]:
        alerts.append(f"CDP 真实 Chrome 未运行（端口 {cdp['port']} 未监听）：采集将回落标准 Playwright "
                      f"（cookie/qrcode）模式，xhs 会话寿命可能缩短；请执行 "
                      f"scripts\\ensure_chrome_cdp.ps1 或查计划任务 ai-sentiment-chrome-cdp")
    if lock.get("stale"):
        alerts.append(f"爬取锁残留（{lock['age_h']}h 前写入，>{LOCK_STALE_HOURS}h 且无心跳）："
                      f"将阻塞下一批次，确认无进程后删除 logs/.crawl.lock")
    # 2026-08-28 P0-3：锁带心跳续期（正常在跑）→ 属预期，仅摘要展示、不落告警、不去重
    if all(v is None or v > CRAWL_STALE_HOURS for v in fresh.values()):
        alerts.append(f"三平台采集日志均超 {CRAWL_STALE_HOURS:g}h 未更新，疑似采集断供")
    # run_log 尾部（近 30 条）：批次失败 / 邮件发送失败 / 推送停摆（2026-08-28 待做事项 #4）
    for msg in _runlog_recent_issues(s["recent"]):
        alerts.append(msg)
    if _xhs_login_expired():
        alerts.append("xhs 登录已过期（需人工扫码重登，会话寿命 ~24-25h）")
    # 2026-08-31 方案 B：CDP 模式下登录态在真实 Chrome 里，旧 profile 目录（xhs_user_data_dir）
    # 不再更新 → 按 mtime 判会话过期的告警会误报，故 CDP 存活时抑制该检项
    # （真实会话是否失效由 CDP 存活 + 爬取日志的 登录已过期 兜底）。
    if not (cdp["enabled"] and cdp["alive"]):
        xhs_exp = _xhs_session_expiring()
        if xhs_exp:
            alerts.append(xhs_exp)
    if s["last_run"][1]:
        try:
            last_ts = datetime.fromisoformat(s["last_run"][1])
            age = (datetime.now() - last_ts).total_seconds() / 3600
            if age > RUNLOG_STALE_HOURS:
                alerts.append(f"run_log 末条 {age:.0f}h 未更新，流水线可能停摆")
        except ValueError:
            pass

    # alerts_override 注入（测试/调试用）：跳过真实检项
    if alerts_override is not None:
        alerts = list(alerts_override)
        s = {"posts": 0, "comments": 0, "analyses": 0, "warnings": 0,
             "backlog": 0, "last_run": ("override", ""), "recent": []}
        lock = {"exists": False, "stale": False}
        vllm = True
        fresh = {"wb": 0, "xhs": 0, "dy": 0}
        cdp = {"enabled": False, "alive": False, "port": 9222}

    # 告警去重（2026-08-28 用户确认）：--send 时同指纹窗口内不重发；恢复时发一次。
    # 2026-08-31 优化：去重改走稳定指纹（_fingerprint 抹平动态数值），
    # 且 xhs 会话/登录类告警用 12h 长窗口，避免"每 3h 一封"垃圾邮件。
    # --send=False 返回 send_alerts=None（调试/打印按原始告警处理）。
    info = {"db": s, "lock": lock, "vllm": vllm, "crawl_logs": fresh, "cdp": cdp}
    if not send:
        return info, alerts, None

    conn = get_conn()
    try:
        st = _load_alert_state(conn)
        now = datetime.now()
        fingerprints = [_fingerprint(a) for a in alerts]
        send_alerts = _dedup(send, st, fingerprints, now, conn)
        return info, alerts, send_alerts
    finally:
        conn.close()





def _render(info: dict, alerts: list[str]) -> str:
    s = info["db"]
    lock = info["lock"]
    cdp = info.get("cdp", {})
    cdp_txt = ("CDP 真实 Chrome ✅ 在线" if cdp.get("enabled") and cdp.get("alive")
               else ("CDP Chrome ❌ 未运行（端口 " + str(cdp.get("port")) + "）" if cdp.get("enabled")
                     else "CDP 关闭（标准 Playwright）"))
    L = ["# ai-sentiment 健康检查", "",
         f"生成 {datetime.now():%Y-%m-%d %H:%M:%S}",
         f"- DB: posts {s['posts']} / comments {s['comments']} / analyses {s['analyses']} "
         f"/ warnings {s['warnings']} / **积压 {s['backlog']}**",
         f"- vLLM: {'✅ 就绪' if info['vllm'] else '❌ 不可达'}",
         f"- 锁: {('存在 ' + str(lock['age_h']) + 'h（' + lock['content'] + '）') if lock['exists'] else '无'}",
         f"- CDP: {cdp_txt}",
         f"- 采集日志新鲜度(h): " + " | ".join(f"{k}={v or '-'}h" for k, v in info["crawl_logs"].items()),
         f"- run_log 末条: {s['last_run'][1]} {s['last_run'][0]}", ""]
    if alerts:
        L += ["## ⚠️ 告警", ""] + [f"- {a}" for a in alerts]
    else:
        L += ["## ✅ 全部正常"]
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true", help="发现异常时发告警邮件（3h 去重）")
    ap.add_argument("--quiet", action="store_true", help="正常时静默，仅异常时输出")
    ap.add_argument("--reset-dedup", action="store_true",
                    help="清空告警去重状态（调试用，不触发检查）")
    args = ap.parse_args()

    if args.reset_dedup:
        conn = get_conn()
        conn.execute("DELETE FROM state WHERE key IN ('health_last_alerts','health_last_recovery')")
        conn.commit()
        conn.close()
        print("[health] 去重状态已清空")
        return 0

    info, alerts, send_alerts = run(send=args.send)
    md = _render(info, alerts)
    if args.send and send_alerts == ["__RECOVERY__"]:
        import notify
        body = ("# ai-sentiment 健康检查恢复通知\n\n"
                f"生成 {datetime.now():%Y-%m-%d %H:%M:%S}\n\n"
                "此前触发的健康告警已恢复正常，本轮检查无异常。\n\n"
                + _render(info, alerts))
        notify.send_report("[恢复] ai-sentiment 健康检查恢复正常", body)
        print("[health] 恢复通知邮件已发送")
        return 0
    if alerts:
        print(md)
        if args.send:
            if send_alerts:
                import notify
                notify.send_report(f"[告警] ai-sentiment 健康检查 {len(send_alerts)} 项新异常", md)
                print(f"[health] 告警邮件已发送（{len(send_alerts)} 项新异常，"
                      f"去重窗口：常规 {ALERT_DEDUP_HOURS:g}h / xhs 会话 {XHS_ALERT_DEDUP_HOURS:g}h）")
            else:
                print(f"[health] 异常均在去重窗口内（常规 {ALERT_DEDUP_HOURS:g}h / "
                      f"xhs 会话 {XHS_ALERT_DEDUP_HOURS:g}h），本轮不发信")
        return 1
    if not args.quiet:
        print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
