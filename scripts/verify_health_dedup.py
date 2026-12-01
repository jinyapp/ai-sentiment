# coding=utf-8
"""2026-08-31 A+B 告警去重优化自检脚本（不改真实库，用内存 SQLite）。

验证点：
  1) _fingerprint：动态数值（age/backlog/时间戳）抹平后，同一异常在不同时刻
     得到同一个稳定指纹（去重不失效的关键）。
  2) _dedup_window_for：xhs 会话/登录类 → 12h，其他 → 3h。
  3) _dedup 全流程：首发 → 窗口内去重 → 超窗复发 → 恢复通知。

用法（仓库根目录）：
  python scripts/verify_health_dedup.py
全部通过输出 "ALL PASS"；任一步失败输出断言信息并 exit 1。
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))

import health_check as hc  # noqa: E402


def make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def check_fingerprint_stability() -> None:
    # xhs 会话过期：age 逐小时变化，指纹必须稳定
    a1 = "xhs 会话已过期（最近扫码 26h 前，寿命 ~23h）：需人工扫码重登"
    a2 = "xhs 会话已过期（最近扫码 27h 前，寿命 ~23h）：需人工扫码重登"
    a3 = "xhs 会话已过期（最近扫码 28h 前，寿命 ~23h）：需人工扫码重登"
    assert hc._fingerprint(a1) == hc._fingerprint(a2) == hc._fingerprint(a3), \
        "xhs 过期告警指纹不稳定"
    # xhs 即将到期：left/age 带小数，指纹必须稳定
    b1 = "xhs 会话即将到期（约 1.2h 后失效，最近扫码 21.8h 前）：请提前人工扫码续期，否则下一批次将空跑"
    b2 = "xhs 会话即将到期（约 0.8h 后失效，最近扫码 22.2h 前）：请提前人工扫码续期，否则下一批次将空跑"
    assert hc._fingerprint(b1) == hc._fingerprint(b2), "xhs 即将到期指纹不稳定"
    # 批次失败：时间戳不同，指纹必须稳定
    c1 = "采集批次失败（2026-08-31 03:00:01，平台 xhs）：查对应 logs/xhs_crawl.log 尾部；461/captcha 类风控见 xhs 专项检查"
    c2 = "采集批次失败（2026-08-31 06:00:02，平台 xhs）：查对应 logs/xhs_crawl.log 尾部；461/captcha 类风控见 xhs 专项检查"
    assert hc._fingerprint(c1) == hc._fingerprint(c2), "批次失败指纹不稳定"
    # backlog / run_log 停摆 / 推送停摆：数值变化指纹必须稳定
    assert hc._fingerprint("分析积压 1234 帖（阈值 1000），覆盖不足，报告情感口径失真") == \
           hc._fingerprint("分析积压 1400 帖（阈值 1000），覆盖不足，报告情感口径失真")
    assert hc._fingerprint("run_log 末条 15h 未更新，流水线可能停摆") == \
           hc._fingerprint("run_log 末条 18h 未更新，流水线可能停摆")
    assert hc._fingerprint("近 14h 无邮件推送记录（15:00 批次/20:30 晚报应各推一次，最后推送 08-31 15:00）：邮件链路疑似故障，查 SMTP/网络") == \
           hc._fingerprint("近 14h 无邮件推送记录（15:00 批次/20:30 晚报应各推一次，最后推送 08-31 20:30）：邮件链路疑似故障，查 SMTP/网络")
    # 不同类别不得互相吞（稳定指纹仍要能区分不同异常）
    assert hc._fingerprint(a1) != hc._fingerprint(c1), "不同异常被误并成一个指纹"
    print("[PASS] _fingerprint 稳定性")


def check_window() -> None:
    assert hc._dedup_window_for("xhs 会话已过期（最近扫码 {AGE}h 前，寿命 ~23h）：需人工扫码重登") == 12.0
    assert hc._dedup_window_for("xhs 登录已过期（需人工扫码重登，会话寿命 ~24-25h）") == 12.0
    assert hc._dedup_window_for("分析积压 {N} 帖（阈值 1000），覆盖不足，报告情感口径失真") == 3.0
    # 风控熔断：窗口对齐 trip 展示窗口（risk.yaml observe.breaker_alert_hours，默认 12h）
    assert hc._dedup_window_for(
        "风控熔断：dy/detail 于 TRIP-20261022T011258 因标记 `blocked`（soft）"
        "放弃 {N} 片——该平台本批剩余词/评论未采（冷却后自动恢复），"
        f"如需补齐待冷却结束手动跑 crawl_full --platforms dy") == 12.0, \
        "风控熔断窗口应与 breaker_alert_hours 对齐"
    print("[PASS] _dedup_window_for")


def check_breaker_fingerprint() -> None:
    """2026-10-22 降噪：同一 trip 指纹稳定（片数/文案数值变化不影响），
    不同批次的两次熔断（trip 时刻不同）指纹必须不同（新事件不被长窗口吞掉）。"""
    trip1_a = ("风控熔断：dy/detail 于 2026-10-22 01:12:58 因标记 `blocked`（soft）放弃 0 片"
               "——该平台本批剩余词/评论未采（冷却后自动恢复），"
               "如需补齐待冷却结束手动跑 crawl_full --platforms dy")
    trip1_b = trip1_a.replace("放弃 0 片", "放弃 3 片").replace("01:12:58", "01:12:59")
    assert hc._fingerprint(trip1_a) == hc._fingerprint(trip1_b), "同一 trip 指纹应稳定（重试更新时刻）"
    trip2 = ("风控熔断：dy/detail 于 2026-10-23 02:30:11 因标记 `blocked`（soft）放弃 0 片"
             "——该平台本批剩余词/评论未采（冷却后自动恢复），"
             "如需补齐待冷却结束手动跑 crawl_full --platforms dy")
    assert hc._fingerprint(trip1_a) != hc._fingerprint(trip2), "不同批次的熔断指纹必须区分"
    # trip 时刻以紧凑 TRIP- 形式（精确到分钟）保留在指纹里
    assert "TRIP-20261022T0112" in hc._fingerprint(trip1_a), "指纹应保留 trip 身份"
    print("[PASS] _fingerprint 熔断 trip 身份")


def check_breaker_dedup_flow() -> None:
    """同一 trip 12h 内只发一封（旧实现 3h 一封，一晚 4~5 封）；新 trip 即时发送。"""
    now = datetime(2026, 10, 22, 1, 30, 0)
    fp1 = hc._fingerprint("风控熔断：dy/detail 于 2026-10-22 01:12:58 因标记 `blocked`（soft）"
                          "放弃 0 片——该平台本批剩余词/评论未采（冷却后自动恢复），"
                          "如需补齐待冷却结束手动跑 crawl_full --platforms dy")
    conn = make_conn()
    st = hc._load_alert_state(conn)
    got = hc._dedup(True, st, [fp1], now, conn)
    assert got == [fp1], f"trip 首发应发送，实际 {got}"
    st = hc._load_alert_state(conn)
    # 3h 后：旧实现此处重发（指纹 3h 过期），现在窗口 12h 应去重
    got = hc._dedup(True, st, [fp1], now + timedelta(hours=3), conn)
    assert got == [], f"3h 后同一 trip 应去重（窗口 12h），实际 {got}"
    st = hc._load_alert_state(conn)
    # 6h 后：依然去重
    got = hc._dedup(True, st, [fp1], now + timedelta(hours=6), conn)
    assert got == [], f"6h 后同一 trip 应去重，实际 {got}"
    st = hc._load_alert_state(conn)
    # 8h 后：新批次又熔断一次（新 trip 时刻 → 新指纹）→ 应即时发送
    fp2 = hc._fingerprint("风控熔断：dy/detail 于 2026-10-22 09:40:00 因标记 `blocked`（soft）"
                          "放弃 2 片——该平台本批剩余词/评论未采（冷却后自动恢复），"
                          "如需补齐待冷却结束手动跑 crawl_full --platforms dy")
    got = hc._dedup(True, st, [fp1, fp2], now + timedelta(hours=8), conn)
    assert got == [fp2], f"新 trip 应即时发送，实际 {got}"
    st = hc._load_alert_state(conn)
    # 13h 后：全部 trip 展示窗口过期，告警消失 → 恢复通知（此前发过告警，门槛已解锁）
    got = hc._dedup(True, st, [], now + timedelta(hours=13), conn)
    assert got == ["__RECOVERY__"], f"trip 过期后应发恢复，实际 {got}"
    st = hc._load_alert_state(conn)
    # 恢复后 trip 复发但本轮 --send 前被外部吞掉（模拟：直接清空再恢复）→ 无告警邮件发出
    # 就不应再发恢复：先制造一次「有指纹但从未发信」的状态
    got = hc._dedup(True, st, [], now + timedelta(hours=14), conn)
    assert got == [], "无告警期间不应重复恢复"
    print("[PASS] _dedup 熔断全流程（单封/新 trip 即时/过期恢复）")


def check_recovery_gate() -> None:
    """2026-10-22 门槛：没真正发过告警邮件（指纹被吞/未发），恢复不发。"""
    now = datetime(2026, 10, 22, 9, 0, 0)
    fp = hc._fingerprint("xhs 会话已过期（最近扫码 26h 前，寿命 ~23h）：需人工扫码重登")
    conn = make_conn()
    st = hc._load_alert_state(conn)
    # 模拟历史脏状态：有指纹但 last_sent 缺失（旧版状态）
    hc._save_alert_state(conn, {fp: (now - timedelta(hours=1)).isoformat()}, None)
    st = hc._load_alert_state(conn)
    got = hc._dedup(True, st, [], now, conn)
    assert got == [], f"从未发过告警邮件不应发恢复，实际 {got}"
    st = hc._load_alert_state(conn)
    assert st["alerts"] == {}, "恢复路径应清空指纹"
    print("[PASS] 恢复通知门槛（无发信历史不发恢复）")


def check_dedup_flow() -> None:
    now = datetime(2026, 8, 31, 9, 0, 0)
    fp = hc._fingerprint("xhs 会话已过期（最近扫码 26h 前，寿命 ~23h）：需人工扫码重登")

    conn = make_conn()
    st = hc._load_alert_state(conn)
    # 第 1 次：首发，应发送
    got = hc._dedup(True, st, [fp], now, conn)
    assert got == [fp], f"首发应发送，实际 {got}"
    st = hc._load_alert_state(conn)
    # 1 小时后（age 变 27h，但指纹稳定）：窗口内，应去重不发送
    got = hc._dedup(True, st, [fp], now + timedelta(hours=1), conn)
    assert got == [], f"1h 内应去重，实际 {got}"
    st = hc._load_alert_state(conn)
    # 3 小时后：仍在 12h 窗口内，应去重不发送（旧实现这里会重发）
    got = hc._dedup(True, st, [fp], now + timedelta(hours=3), conn)
    assert got == [], f"3h 内应去重（xhs 窗口 12h），实际 {got}"
    st = hc._load_alert_state(conn)
    # 13 小时后：超过 xhs 12h 窗口，应复发
    got = hc._dedup(True, st, [fp], now + timedelta(hours=13), conn)
    assert got == [fp], f"13h 后应复发，实际 {got}"
    st = hc._load_alert_state(conn)
    # 恢复：异常消失 → 发恢复通知
    got = hc._dedup(True, st, [], now + timedelta(hours=13, minutes=1), conn)
    assert got == ["__RECOVERY__"], f"恢复应发通知，实际 {got}"
    print("[PASS] _dedup 全流程（首发/去重/超窗复发/恢复）")


if __name__ == "__main__":
    check_fingerprint_stability()
    check_breaker_fingerprint()
    check_window()
    check_dedup_flow()
    check_breaker_dedup_flow()
    check_recovery_gate()
    print("ALL PASS")
