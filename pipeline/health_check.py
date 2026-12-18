# coding=utf-8
"""系统健康检查：分析积压 + 锁残留 + vLLM 探活 + 采集日志新鲜度 + xhs 会话
+ 批次失败/邮件失败/推送停摆（run_log 尾部，2026-08-28 待做事项 #4）
+ TrendRadar 停摆（output/news/*.db 新鲜度，2026-09-15）
+ 采集零产出（库内最新 published_at 长期不前移，2026-09-15 巡检收口）
+ 词库真源漂移（消费文件 vs config/word_sources.yaml，2026-09-15 #4）。

替代「每天人工读 RESUME 巡检」的关键项自动核验；发现异常时（--send）走 notify.py
发告警邮件，正常静默/极简输出（计划任务友好）。

告警去重（2026-08-28 用户确认）：同一异常指纹（告警文本）按类别选窗口（_dedup_window_for：
常规 3h / xhs 会话登录 12h / 采集零产出 12h / 风控熔断对齐 trip 展示窗口 12h，
见 #45 与 2026-10-22 告警降噪）内不重复发信（状态存 DB state 表 health_last_alerts）；
恢复正常时发一次「已恢复」（仅当恢复前真正发出过告警邮件，2026-10-22 加门槛）。

用法:
  python pipeline/health_check.py            # 打印健康摘要
  python pipeline/health_check.py --send     # 异常时发告警邮件（带去重）
  python pipeline/health_check.py --quiet    # 正常静默，仅异常时打印（计划任务用）
  python pipeline/health_check.py --reset-dedup   # 清空去重状态（调试用）

计划任务：ai-sentiment-health 每 30 分钟 --quiet --send（运维笔记 #40）。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

from db import get_conn  # noqa: E402
import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)
import tab_sweeper  # noqa: E402  (CDP 残留标签清扫，2026-10-22 流量复盘)

# 告警阈值
BACKLOG_ALERT = 1000        # 未分析积压超过该值告警（正常每日新增 < 500）
# 定向命中率告警（2026-10-27）：本地定向词采集内正文命中属地词的比例，近 24h 实测
# 78~96%。跌破 60% 说明不是「当天跑了通用词」，而是词表/平台搜索相关性出了问题
# （例：微博按「太原 X」返回全国内容），此时属地帖会整体变少、报告看起来像舆情变冷。
CHANNEL_HIT_MIN = 0.60
CHANNEL_HIT_MIN_SAMPLE = 30   # 本地定向词帖数不足此值时不告警（样本噪音）
CRAWL_STALE_HOURS = 24.0    # 三平台采集日志均超该小时未更新 → 疑似采集断供
LOCK_STALE_HOURS = 8.0      # 与 crawl_common 一致：锁 mtime 超 8h 视为崩溃残留
RUNLOG_STALE_HOURS = 12.0   # run_log 末条超该小时未更新 → 疑似流水线停摆
XHS_SESSION_LIFE_H = 23.0   # xhs 会话寿命（实测 ~24-25h，按保守 23h 预警，留 1h 余量）
XHS_EXPIRE_MARGIN_H = 2.0   # 到期前该小时数内触发"即将到期"提醒，给人工扫码缓冲
ALERT_DEDUP_HOURS = 3.0     # 同一异常指纹 3h 内不重复发信（2026-08-28 用户确认）
XHS_ALERT_DEDUP_HOURS = 12.0  # xhs 会话类告警专用长窗口（2026-08-31）：会话需人工扫码，
                               # 短窗口下指纹每 3h 变一次导致垃圾邮件；12h 内同指纹只发一次
RUNLOG_TAIL_ROWS = 30       # 批次失败检测扫 run_log 尾部行数
BACKUP_STALE_HOURS = 168.0  # 最新备份超 7 天未更新 → 告警（2026-12-10）
BACKUP_RATIO_WARN = 3.0     # 备份合计体积 / 库体积 超过该倍率 → 提示清理（2026-12-10）
# 推送停摆阈值（2026-09-02 修订 14→26h）：正常节奏 20:30 晚报 → 次日 18:00 批次简报，
# 批次实测可跑到 ~19:09（09-01），自然推送间隔最大 ≈22.6h；14h 阈值每天上午必误报。
PUSH_STALE_HOURS = 26.0
# TrendRadar 热榜停摆阈值（2026-09-15 新增）：cron 每 2h 一轮（奇数点），
# 最近 output/news/*.db 的 mtime 超该小时未更新即视为容器停摆。4h 容忍短时关机/休眠。
TR_STALE_HOURS = 4.0
# 采集零产出阈值（2026-09-15 巡检收口新增）：库内最新帖子发布时间超该小时仍不前移# → 「批次在跑、日志在刷、却采不到新内容」。此前 health_check 只看批次是否运行/
# 日志是否新鲜，三平台被出口 IP 级风控（461）后每天照常跑、日志照常新鲜，却连续
# 15 天 0 新增，所有旧检项全程沉默（09-01 起 wb/xhs/dy 属地采集实质停摆）。
FRESH_POST_STALE_HOURS = 48.0
# 官媒直采停摆阈值（2026-12-03 新增）：计划任务每 2h 一轮，超该小时没有 site_collect
# 成功记录即告警。动机：ai-sentiment-site 从未注册成功，11-06 起四周无官媒稿入库，
# 报告「央媒看太原」恒为 0 条且无任何检项覆盖——和 TrendRadar 停摆 12 天同一类盲区。
SITE_STALE_HOURS = 26.0
# 每周复盘停摆阈值（2026-12-03 新增）：任务每周一 09:00 跑，超该小时没有新的
# 每周复盘产物/台账即告警。动机：weekly_review.py 落盘路径依赖 CWD，在计划任务
# 会话里指向 system32 → PermissionError，wscript 仍返回 0，静默停摆 11 周。
# 9 天 = 一周 + 2 天缓冲（允许一次重跑/延迟）。
WEEKLY_STALE_HOURS = 24.0 * 9
# 日报终版停摆阈值（2026-12-03 新增）：任务每日 07:00 生成「昨日完整自然日」终版。
# 动机：快报只是快照，终版才是留档口径；若渲染链路挂了而没人发现，就又回到
# 「只有快照、没有权威版」的老问题。26h = 一天 + 一次重跑缓冲。
FINAL_STALE_HOURS = 26.0
# 手机出口流量阈值（2026-12-08）：出口靠热点，正常日 200~860 MB、周约 2~3 GB。
# 单日 1.2 GB / 7 天 6 GB 才算异常（不是日常波动），超了先查哪一阶段最贵。
TRAFFIC_DAY_WARN_MB = 1200.0
TRAFFIC_7D_WARN_MB = 6144.0
# 事件治理台待审积压（2026-12-09 新增）：超过该对数提示一次，催人把队列判完。
GOV_BACKLOG_ALERT = 10
GOV_QUEUE_JSON = Path(__file__).resolve().parent.parent / "data" / "gov_queue.json"
# 按日缺口检测回溯天数（2026-12-03）：关机导致整晚没跑时，「最近一次」类检项抓不到
MISSED_DAYS_LOOKBACK = 7
# 零产出告警的去重窗口（2026-09-16）：这类异常是「长期状态」而非瞬时事件，
# 3h 窗口一天最多 8 封太吵；12h = 最多早晚各一封，恢复时仍有即时恢复通知。
FRESH_POST_ALERT_DEDUP_HOURS = 12.0
# 临时目录残留阈值（2026-12-03 新增）：本机 Python 进程删除静默失效（unlink/os.remove
# 不报错但文件仍在，PowerShell 的 Remove-Item 正常），.tmp 里的 pyc/临时脚本/截图
# 会永久堆积。删不掉就只能告警让人或 PowerShell 清，故设体积与数量双阈值。
TMP_RESIDUE_MB = 800.0
TMP_RESIDUE_FILES = 5000
# 分析断供阈值（2026-10-27 新增）：近 N 小时新增 analyses 为 0 且队列里有货 → 告警。
# 动机：10-24~10-26 分析链 100% 404（llm.py 写死模型名 + _record_failure 崩溃），
# analyses 三天为 0、analyze_failures 也是 0，而旧检项全部沉默——
# ① vLLM 检查只看端口（服务活着，模型名失配它看不出来）；
# ② 积压检查用绝对值 1000（三天只涨 ~450，永远够不着阈值）。
# 结果是晚报连发三天「无负面 ✅」。改按「产出连续性」判定，不再依赖积压绝对值。
ANALYSIS_STALL_HOURS = 6.0
ANALYSIS_STALL_MIN_QUEUE = 30   # 队列小于该值时不告警（避免零星待分析帖误报）

# 评论抽样（P2-2）：批次每小时跑一次，24h 内一条没判就是停摆。覆盖率不设阈值告警——
# 新帖评论持续增长会让覆盖率自然回落，绝对值报警只会天天响；看「有没有在动」。
COMMENT_STALL_HOURS = 24.0


def _dedup_window_for(alert: str) -> float:
    """按告警类别选去重窗口（小时）。xhs 会话/登录类 → 12h，风控熔断 → 与
    recent_trips 展示窗口对齐（risk.yaml observe.breaker_alert_hours，默认 12h），
    其他 → 3h。

    熔断窗口对齐的原因（2026-10-22 告警降噪）：trip 事件在近 12h 内每轮体检都会
    重新上报，而去重窗口只有 3h → 指纹 3h 过期后被剪掉 → 同一 trip 每 3h 重发一封，
    一晚 4~5 封垃圾邮件（用户实测）。窗口对齐到 12h 后，同一 trip 只发一封；
    trip 身份（_fingerprint 保留 TRIP-时刻）保证新熔断不受长窗口吞掉。

    传参是稳定指纹（_fingerprint 产物）或原始文案均可：两者都以
    "xhs 会话"/"xhs 登录"/"风控熔断" 开头。
    """
    if alert.startswith("xhs 会话") or alert.startswith("xhs 登录"):
        return XHS_ALERT_DEDUP_HOURS
    if alert.startswith("采集零产出") or alert.startswith("平台零产出"):
        return FRESH_POST_ALERT_DEDUP_HOURS
    if alert.startswith("风控熔断"):
        try:
            import risk_control as rc
            return float(rc.section("observe").get("breaker_alert_hours", 12))
        except Exception:  # noqa: BLE001 - 配置不可读时退回默认展示窗口
            return 12.0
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
    # 2026-10-22 告警降噪：风控熔断告警保留「trip 身份」（紧凑时刻 TRIP-yyyymmddThhmm，
    # 精确到分钟：同一次熔断片间重试会让 last_trip_at 秒级漂移，保留秒会导致指纹不稳；
    # 批次间隔为小时级，分钟粒度足以区分不同批次的新熔断）。
    # 若按通用规则抹成 {TS}，同平台同阶段不同批次的两次熔断指纹完全相同 → 互相吞告警；
    # 紧凑格式不含 "-"/":"/"空格"，不会被后面的通用 {TS} 规则二次匹配。
    if alert.startswith("风控熔断"):
        alert = re.sub(
            r"于 (\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):\d{2}",
            lambda m: (f"于 TRIP-{m.group(1)}{m.group(2)}{m.group(3)}"
                       f"T{m.group(4)}{m.group(5)}"),
            alert)
    t = re.sub(r"最近扫码 \d+(?:\.\d+)?h 前", "最近扫码 {AGE}h 前", alert)
    t = re.sub(r"约 \d+(?:\.\d+)?h 后失效", "约 {LEFT}h 后失效", t)
    t = re.sub(r"分析积压 \d+ 帖", "分析积压 {N} 帖", t)
    t = re.sub(r"(\d+(?:\.\d+)?)h 前写入", "{AGE}h 前写入", t)
    t = re.sub(r"run_log 末条 \d+h 未更新", "run_log 末条 {AGE}h 未更新", t)
    t = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "{TS}", t)
    t = re.sub(r"最后推送 \d{2}-\d{2} \d{2}:\d{2}", "最后推送 {TS}", t)
    t = re.sub(r"放弃 \d+ 片", "放弃 {N} 片", t)   # B.1 熔断告警的动态片数
    # 2026-09-16 修复：零产出告警的帖龄（"117.5h 前"）与近 24h 新增数此前无规则覆盖，
    # 指纹每 30 分钟变一次 → 去重失效 → 每半小时一封重复告警邮件（用户实测）。
    t = re.sub(r"\d+(?:\.\d+)?h 前", "{AGE}h 前", t)          # 兜底：任意 "Nh 前" 帖龄
    t = re.sub(r"近 \d+h 新增 \d+ 帖", "近 {W}h 新增 {N} 帖", t)
    return t


def _breaker_msgs() -> list[str]:
    """风控熔断事件（B.1，2026-09-02）：logs/risk_breaker.json 里近 N 小时的 trip。

    熔断 = 该平台本批剩余词/剩余评论片被主动放弃（冷却期内也不再硬打），
    属于「采集面有缺口」的人工可知事件——批次简报里有，但夜里批次自己发完邮件就走了，
    30 分钟一轮的健康检查把它兜出来，避免第二天才发现「昨晚只采了 1/3 的词」。
    """
    try:
        import risk_control as rc
        trips = rc.breaker().recent_trips()
    except Exception as exc:  # noqa: BLE001 - 告警自身绝不打断健康检查
        print(f"[health] 熔断状态读取失败（忽略）: {exc}")
        return []
    out = []
    for t in trips:
        pf = (t.get("platform") or "").split(":")[0]
        if not platform_switch.is_enabled(pf):
            continue  # 停采平台的熔断属历史事件/预期，不再提示人工补齐
        out.append(
            f"风控熔断：{t.get('platform')}/{t.get('phase')} 于 {t.get('at')} 因标记 "
            f"`{t.get('marker')}`（{t.get('severity')}）放弃 {t.get('skipped_chunks', 0)} 片"
            f"——该平台本批剩余词/评论未采（冷却后自动恢复），"
            f"如需补齐待冷却结束手动跑 crawl_full --platforms {t.get('platform')}")
    return out


def _egress_msgs() -> list[str]:
    """出口 IP 守卫告警（2026-12-08）：某条出口因失败率超阈值被自动封禁。

    与「风控熔断」不是一回事：熔断看的是日志里的 461/216 标记与连续失败，
    这里是按出口（config/egress.yaml 的 slot）算失败率，封的是那条线而不是那个平台；
    同一平台还有别的 slot 时会自动换线继续跑，全封才跳过本轮。
    """
    try:
        import ip_guard
        rows = ip_guard.status()
    except Exception as exc:  # noqa: BLE001
        print(f"[health] 出口守卫状态读取失败（忽略）: {exc}")
        return []
    if not rows:
        return []
    out = []
    for r in rows:
        if not r.get("blocked"):
            continue
        out.append(
            f"出口封禁：{r['id']}（{r.get('note') or '未标注'}，平台 "
            f"{'/'.join(r.get('platforms') or [])}）近 {r.get('n', 0)} 次采集中失败 "
            f"{r.get('fails', 0)} 次（{r.get('rate', 0):.0%}），已封到 {r.get('blocked_until')}"
            f"——该线暂停使用；若这是唯一出口，对应平台本周轮采集会缺数据，"
            f"查 config/egress.yaml 与 logs/ip_guard.json，确认后 python pipeline\\ip_guard.py "
            f"--unblock {r['id']}")
    return out


def _gov_backlog_msgs() -> list[str]:
    """事件治理台待审配对积压（2026-12-09）：data/gov_queue.json 是 scan 的产物，
    只有人点开治理台才会减少。自动档只并高可信配对，模型判「不同」的配对根本不进
    自动档，真有同一件事的只能靠人扫队列发现——积压过阈值说明治理台没人看。

    阈值 10 对（用户 2026-12-09 定，原提案 5 对太早）。
    """
    try:
        if not GOV_QUEUE_JSON.exists():
            return []
        data = json.loads(GOV_QUEUE_JSON.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[health] 待审队列读取失败（忽略）: {exc}")
        return []
    pairs = data if isinstance(data, list) else (data.get("pairs") or [])
    n = len(pairs)
    if n < GOV_BACKLOG_ALERT:
        return []
    # 挑几条最像的写进告警，方便一眼判断要不要现在就去点
    head = []
    for p in sorted(pairs, key=lambda x: -(x.get("score") or 0))[:3]:
        head.append(f"{p.get('a_name') or p.get('a')}↔{p.get('b_name') or p.get('b')}")
    return [
        f"事件治理台待审积压 {n} 对（阈值 {GOV_BACKLOG_ALERT}）："
        f"自动档不会碰这批，可能的同一件事会一直挂在队列里；"
        f"待审前几对 {'、'.join(head)} —— 开 http://127.0.0.1:8787 逐对判「并进/不同」，"
        f"队列缓存 data/gov_queue.json（手工重扫：python scripts\\event_review.py scan --days 45 --json data\\gov_queue.json）"
    ]


def _db_stats() -> dict:
    conn = get_conn()
    out = {}
    for name in ("posts", "comments", "analyses", "warnings"):
        out[name] = conn.execute(f"SELECT COUNT(*) c FROM {name}").fetchone()["c"]
    out["backlog"] = conn.execute(
        "SELECT COUNT(*) c FROM posts p LEFT JOIN analyses a ON a.post_id=p.id "
        "WHERE a.post_id IS NULL AND length(coalesce(p.content,''))>0 "
        "  AND COALESCE(p.is_local, 1) = 1").fetchone()["c"]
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
    st = {"exists": True, "age_h": round(age_h, 1), "content": content,
          "stale": age_h > LOCK_STALE_HOURS}
    # 运维笔记 #52：探测锁主人 pid 存活（False=已死=死锁，批次不会被其阻塞——
    # crawl_common 取锁时会自动覆盖；True/None=按旧口径）
    try:
        import crawl_common
        st["owner_alive"] = crawl_common.lock_owner_alive(content)
    except Exception:
        st["owner_alive"] = None
    return st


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
    # 2026-12-14 接入四平台：加进来后「未登录不误报」是天然的——未登录时 crawl() 在
    # 预检阶段就返回（不启动 MediaCrawler），因此没有 {pf}_crawl.log → 下面是 None →
    # _platform_zero_yield 里 age is None 会跳过。一旦登录跑过、有了日志，就自动纳入
    # 「批次跑过但零入库」监控，无需额外开关。
    for pf in ("wb", "xhs", "dy", "bili", "zhihu", "ks", "tieba"):
        if not platform_switch.is_enabled(pf):
            continue  # 停采平台（config/platforms.yaml）：日志不再更新属预期，不参与断供判定
        p = ROOT / "logs" / f"{pf}_crawl.log"
        if not p.exists():
            out[pf] = None
            continue
        out[pf] = round((datetime.now() - datetime.fromtimestamp(p.stat().st_mtime))
                        .total_seconds() / 3600, 1)
    return out


def _trendradar_state() -> dict:
    """TrendRadar（Docker 容器）新鲜度：output/news/*.db 最新 mtime 距今小时数。

    背景（2026-09-15 P0）：TrendRadar 跑在 Docker 里，而 Docker Desktop 未设自启
    （settings-store.json 的 AutoStart=false），机器重启后容器不再拉起 → 09-03 起
    静默停摆 12 天，07:00 晨报 + 21:00 热榜晚报全程未推；因本项目自身邮件仍在正常
    发送，长期无人发现。此前 health_check 无任何 TrendRadar 检项，正是这个盲区。

    判定口径：取 output/news 下最新 DB 的 mtime（容器每轮结束都会写库，
    见 entrypoint 的 supercronic 调度）。返回 age_h=None 表示目录为空/不存在。
    """
    d = ROOT / "vendor" / "TrendRadar" / "output" / "news"
    dbs = sorted(d.glob("*.db"), key=lambda p: p.stat().st_mtime) if d.exists() else []
    if not dbs:
        return {"latest": None, "age_h": None, "count": 0}
    latest = dbs[-1]
    age = (datetime.now() - datetime.fromtimestamp(latest.stat().st_mtime)).total_seconds() / 3600
    return {"latest": latest.name, "age_h": round(age, 1), "count": len(dbs)}


def _site_collect_state() -> dict:
    """官媒直采新鲜度（2026-12-03）。

    历史事故：计划任务 ai-sentiment-site 从未注册成功，7 家官网直采 2026-11-06 起
    停摆 27 天，而报告第四节照常输出「本期央媒涉晋稿 **0** 条，无涉太原稿件」——
    把「没去看」写成「没有」。旧 12 项体检里 TrendRadar 有检项、社媒三平台有检项，
    唯独这一路官媒没有任何覆盖，所以停了四周没任何人知道。
    """
    conn = get_conn()
    try:
        row = conn.execute("SELECT ts, detail FROM run_log WHERE kind = 'site_collect'"
                           " ORDER BY ts DESC LIMIT 1").fetchone()
        last = row["ts"] if row else None
        failed = bool(row) and "全部源抓取失败" in (row["detail"] or "")
        row_ok = conn.execute("SELECT ts FROM run_log WHERE kind = 'site_collect'"
                              " AND COALESCE(detail,'') NOT LIKE '%全部源抓取失败%'"
                              " ORDER BY ts DESC LIMIT 1").fetchone()
        last_ok = row_ok["ts"] if row_ok else None
        row2 = conn.execute("SELECT MAX(published_at) m FROM posts"
                            " WHERE platform = 'site'").fetchone()
        newest = row2["m"] if row2 else None
    finally:
        conn.close()

    def _age(ts) -> float | None:
        if not ts:
            return None
        try:
            t = datetime.fromisoformat(str(ts).replace("T", " "))
        except ValueError:
            return None
        return round((datetime.now() - t).total_seconds() / 3600, 1)

    return {"last_run": last, "last_ok": last_ok, "failed": failed,
            "age_h": _age(last_ok), "newest": newest, "post_age_h": _age(newest)}


def _weekly_state() -> dict:
    """每周复盘产物新鲜度（2026-12-03）。

    历史事故：weekly_review.py 用 os.path.abspath("reports") 按进程 CWD 解析，
    计划任务由 wscript 拉起、没有 Start In，CWD = C:\\WINDOWS\\system32 →
    PermissionError，脚本在落盘那行崩掉；wscript 不管成败都返回 0，任务历史
    一直 0x0，于是「每周复盘」自 2026-09-15 起静默停摆 11 周。
    旧 12 项体检盯采集/分析/推送/事件，唯独没有任何一项盯「周产物」。
    """
    conn = get_conn()
    try:
        row = conn.execute("SELECT ts, detail FROM run_log WHERE kind = 'weekly'"
                           " ORDER BY ts DESC LIMIT 1").fetchone()
        last = row["ts"] if row else None
        detail = (row["detail"] or "") if row else ""
    finally:
        conn.close()
    # 双信号：run_log（新写法才有）+ 产物文件 mtime（历史产物可回看）
    rep_dir = ROOT / "reports"
    newest_file, newest_mtime = None, None
    try:
        files = sorted(rep_dir.glob("*-每周复盘.md"), key=lambda p: p.stat().st_mtime)
        if files:
            newest_file = files[-1].name
            newest_mtime = files[-1].stat().st_mtime
    except OSError:
        pass

    def _age(ts) -> float | None:
        if not ts:
            return None
        try:
            t = datetime.fromisoformat(str(ts).replace("T", " "))
        except ValueError:
            return None
        return round((datetime.now() - t).total_seconds() / 3600, 1)

    age_log = _age(last)
    age_file = (round((datetime.now().timestamp() - newest_mtime) / 3600, 1)
                if newest_mtime else None)
    ages = [a for a in (age_log, age_file) if a is not None]
    return {"last_run": last, "detail": detail, "file": newest_file,
            "age_h": min(ages) if ages else None,
            "age_log_h": age_log, "age_file_h": age_file}


def _job_reconcile_msgs() -> list[str]:
    """任务对账（2026-12-04 档一）：超过 deadline 仍未完成的必需任务。

    以前只检查「进程活没活 / 日志新不新」，抓不到「任务跑了但撞锁丢了」「失败后
    没人补」这类静默缺件（12-03 19:00 评论批就是这么没的）。证据在 job_runs 表。
    """
    try:
        import jobctl
    except Exception as exc:  # noqa: BLE001
        return [f"任务编排对账不可用（{exc}）：档一闸门可能未生效，查 pipeline/jobctl.py"]
    try:
        jobs = jobctl.load_jobs()
        conn = get_conn()
        jobctl.init_db(conn)
        day = datetime.now().strftime("%Y-%m-%d")
        now = jobctl._now_hm()
        out = []
        for name, cfg in jobs.items():
            if not cfg.get("required"):
                continue
            dl = cfg.get("deadline")
            if not dl or now <= jobctl._parse_hm(dl):
                continue
            last = jobctl.latest_run(conn, name, day)
            if last and last["status"] == "done":
                continue
            st = (last or {}).get("status", "未运行")
            why = (last or {}).get("reason") or ""
            out.append(
                f"任务未按时完成：{name} 应在 {dl} 前完成，现在状态 {st}"
                f"{'（' + why + '）' if why else ''}"
                f"——查 logs 里对应批次日志；风控类（461/216/blocked）不要重试，"
                f"等冷却后随下一批补，其余失败可手动重跑一遍")
        return out
    except Exception as exc:  # noqa: BLE001
        return [f"任务对账失败（{exc}）"]


def _missed_days_state(lookback: int = MISSED_DAYS_LOOKBACK) -> dict:
    """按日缺口检测（2026-12-03）：查出最近 N 个完整自然日里，哪几天晚间流水线没跑。

    动机（11-30 实测）：那晚 20:23 机器关机，20:30 的 ai-sentiment-evening 根本没触发
    → 没有 events 归组、没有晚报、没有推送，run_log 从 20:00 直接跳到次日 08:51。
    而 `_push_stall_msgs` 只看「最近一次推送距今多久」，关机期间体检自己也不跑，
    12-01 开机时早已过阈值窗口 → 整晚漏跑从此无声无息，事件台账留下永久空洞
    （金屋大厦火灾 11-30 的 5 条帖至今未归组即为实例）。

    判据：该日 run_log 有 kind='report'（晚间报告落盘）或 reports/ 下有对应产物文件。
    只看完整日（昨天及更早），今天尚未到点的不算。
    """
    today = datetime.now().date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(lookback, 0, -1)]
    have: set[str] = set()
    try:
        conn = get_conn()
        try:
            for r in conn.execute(
                    "SELECT DISTINCT substr(ts,1,10) d FROM run_log"
                    " WHERE kind IN ('report','report_final')"
                    " AND substr(ts,1,10) >= ?", (days[0],)):
                if r["d"]:
                    have.add(str(r["d"]))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 —— 台账不可用不误报缺口
        return {"checked": 0, "missing": [], "unknown": True}
    for d in days:
        for pat in (f"{d}-舆情快报.md", f"{d}-舆情晚报.md", f"{d}-舆情日报.md"):
            if (ROOT / "reports" / pat).exists():
                have.add(d)
                break
    missing = [d for d in days if d not in have]
    return {"checked": len(days), "missing": missing, "unknown": False}


def _traffic_state(days: int = 7) -> dict:
    """流量（2026-12-10 改口径）：**手机流量**读 phone_quota.json，**总流量**读
    traffic_stages.jsonl，两者分开报。

    为什么改（12-10 实测翻车）：原实现把 traffic_stages.jsonl 的 total_mb 之和当成
    「手机出口流量」，但那是 traffic_meter.snapshot() 对**所有在线网卡**的收发差分
    （traffic_meter.py:39）。12-08 出口全靠手机热点时这个近似成立；12-09 改 netbind
    本地代理分流后，dy/wb 走办公网、只有 xhs 走 127.0.0.1:7891，等式就不成立了。
    12-10 早上据此报了「手机流量 2150 MB 超阈值 1200」的假警：真实手机网卡只用了
    963 MB（phone_quota.json），2150 MB 是办公宽带 —— 那点流量不花钱。

    手机口径：phone_quota.json 的 days[日期]（字节），由 traffic_meter.phone_usage()
    按手机网卡（USB/RNDIS/手机 描述）累计，网卡不在时不计增量。
    总口径：traffic_stages.jsonl 的 total_mb 之和，作为「采集本身花了多少」参考。
    """
    import json as _json

    today = datetime.now().date().isoformat()
    cut = (datetime.now().date() - timedelta(days=days - 1)).isoformat()

    # ① 手机流量（真金白银的那部分）
    phone_mb: dict[str, float] = {}
    phone_ok = False
    try:
        st = _json.loads((ROOT / "logs" / "phone_quota.json").read_text(encoding="utf-8"))
        for d, b in (st.get("days") or {}).items():
            d = str(d)
            if d < cut:
                continue
            phone_mb[d] = round(float(b) / 1048576, 1)
        phone_ok = True
    except (OSError, ValueError, TypeError):
        phone_ok = False

    # ② 总流量（所有网卡，含办公宽带）
    p = ROOT / "logs" / "traffic_stages.jsonl"
    total_mb: dict[str, float] = {}
    null_rows = 0
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = _json.loads(line)
                except ValueError:
                    continue
                d = str(r.get("ts") or "")[:10]
                if not d or d < cut:
                    continue
                mb = r.get("total_mb")
                if mb is None:
                    null_rows += 1
                    continue
                try:
                    total_mb[d] = total_mb.get(d, 0.0) + float(mb)
                except (TypeError, ValueError):
                    null_rows += 1
    except OSError:
        pass

    if not phone_ok and not total_mb:
        return {"available": False}
    pw = sum(phone_mb.values())
    tw = sum(total_mb.values())
    n_days = len([d for d in phone_mb if phone_mb[d] > 0]) or 1
    return {"available": True,
            "phone_ok": phone_ok,
            "today_mb": round(phone_mb.get(today, 0.0), 1),
            "week_mb": round(pw, 1),
            "today_total_mb": round(total_mb.get(today, 0.0), 1),
            "week_total_mb": round(tw, 1),
            "week_days": len(phone_mb), "avg_mb": round(pw / n_days, 1),
            "null_rows": null_rows, "days": days}


def _code_error_state(max_lines: int = 4000) -> list[dict]:
    """采集侧「代码错」而非风控（2026-12-08）。

    抖音详情通道 12-04 起一直在抛 `NameError: name 'config' is not defined`，
    但它既不是 461 也不是 blocked，risk_control 的风控标记扫不到，health 也不看，
    结果「评论静默少一半」藏了半个月。这里对每份 *_crawl_detail.log 只看最后一轮，
    出现 Traceback/NameError/AttributeError/KeyError 就报出来。
    """
    pat = re.compile(r"(Traceback \(most recent call last\)|NameError|"
                     r"AttributeError|KeyError|TypeError)")
    out: list[dict] = []
    for p in sorted((ROOT / "logs").glob("*_crawl_detail.log")):
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
        except OSError:
            continue
        # 从后往前找最后一条轮次头，只判最后一轮，历史错修过就别一直响
        start, stamp = 0, ""
        for i in range(len(lines) - 1, -1, -1):
            m = re.search(r"=====\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+detail", lines[i])
            if m:
                start, stamp = i, m.group(1)
                break
        seg = lines[start:]
        for ln in seg:
            if pat.search(ln):
                out.append({"platform": p.stem.split("_")[0], "log": p.name,
                            "at": stamp, "err": ln.strip()[:160]})
                break
    return out


def _site_local_blind_state(runs: int = 3) -> list[dict]:
    """官媒「属地判定失灵」探测（2026-12-08）。

    太原广电网 154 帖只判出 44 条属地（27%），因为它是太原台自家频道、
    标题写「全市铃停公交增至111条」不带「太原」二字 —— 采到了、入榜了，
    但属地标记全 0，报告里等于白采。判据：某源最近 N 轮都「窗口内 ≥5 条、
    属地为 0」，几乎只能是判定口径出事，不是当天真没本地新闻。
    """
    p = ROOT / "logs" / "site_collect.log"
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-4000:]
    except OSError:
        return []
    hist: dict[str, list[tuple[int, int]]] = {}
    for ln in lines:
        m = re.search(r"\[(\w+)\] 抓到 \d+ 条 / 窗口内 (\d+) 条 / 新增 \d+ 条（属地 (\d+)）", ln)
        if not m:
            continue
        hist.setdefault(m.group(1), []).append((int(m.group(2)), int(m.group(3))))
    # 央媒省级频道整页混全省稿，属地 0 是常态（「央媒看太原」本来就稀），不在此列
    try:
        import yaml as _yaml
        _tiers = {s["source_id"]: (s.get("tier") or "")
                  for s in (_yaml.safe_load((ROOT / "config" / "sites.yaml")
                                            .read_text(encoding="utf-8")).get("sources") or [])}
    except Exception:  # noqa: BLE001
        _tiers = {}
    out = []
    for sid, rows in hist.items():
        if _tiers.get(sid) == "央媒":
            continue
        tail = rows[-runs:]
        if len(tail) < runs:
            continue
        if all(kept >= 5 and loc == 0 for kept, loc in tail):
            out.append({"source": sid, "runs": runs,
                        "kept": sum(k for k, _ in tail)})
    return out


def _final_report_state() -> dict:
    """日报终版产物新鲜度（2026-12-03 窗口四层改造）。

    终版每天 07:00 由 ai-sentiment-final-report 生成「昨日完整自然日」。
    双信号：run_log kind='report_final' + reports/*-舆情日报.md 的 mtime 取较新者。
    """
    conn = get_conn()
    try:
        row = conn.execute("SELECT ts, detail FROM run_log WHERE kind = 'report_final'"
                           " ORDER BY ts DESC LIMIT 1").fetchone()
        last = row["ts"] if row else None
        detail = (row["detail"] or "") if row else ""
    finally:
        conn.close()
    newest_file, newest_mtime = None, None
    try:
        # 按文件名里的日期排序，不按 mtime：补跑历史日会刷新旧文件的时间戳，
        # 用 mtime 取最新会把「12-04 补出来的日报」当成「今天的日报很新鲜」，
        # 真正的 12-08 断档反而被掩盖（2026-12-08 实测踩到）。
        files = sorted((ROOT / "reports").glob("*-舆情日报.md"), key=lambda p: p.name)
        if files:
            newest_file = files[-1].name
            newest_mtime = files[-1].stat().st_mtime
    except OSError:
        pass

    def _age(ts) -> float | None:
        if not ts:
            return None
        try:
            t = datetime.fromisoformat(str(ts).replace("T", " "))
        except ValueError:
            return None
        return round((datetime.now() - t).total_seconds() / 3600, 1)

    age_log = _age(last)
    age_file = (round((datetime.now().timestamp() - newest_mtime) / 3600, 1)
                if newest_mtime else None)
    # 判定口径（2026-12-08 改）：按「文件名日期 + 次日 07:30 应产出」算逾期时长。
    # 用 min(日志年龄, 文件 mtime) 会把两种情况读成健康：
    #   ① 补跑历史日 → 旧文件 mtime 变新、run_log 也变新，12-08 实测「12-04 日报」
    #      被当成「今天刚出」，真正的 12-08 断档被掩盖；
    #   ② 07:00 那条任务挂了 → 文件 mtime 停在昨天 07:03，要到 24h 才逼近 26h 阈值。
    age_due = None
    if newest_file:
        try:
            _due = datetime.strptime(newest_file[:10], "%Y-%m-%d") + timedelta(days=1)
            _due = _due.replace(hour=7, minute=30)
            age_due = round(max(0.0, (datetime.now() - _due).total_seconds() / 3600), 1)
        except ValueError:
            age_due = None
    age_used = age_due if age_due is not None else age_log
    return {"last_run": last, "detail": detail, "file": newest_file,
            "age_h": age_used,
            "age_log_h": age_log, "age_file_h": age_file, "age_due_h": age_due}


def _fresh_posts_state() -> dict:
    """库内新帖新鲜度：最新 published_at 距今小时数 + 近 24h 新增帖数。

    识别「采集在跑但零产出」（2026-09-15 巡检收口）：三平台被出口 IP 级风控（461）
    后，批次、日志、邮件全部正常，只有 published_at 长期不前移——旧检项全部沉默。
    """
    conn = get_conn()
    try:
        row = conn.execute("SELECT MAX(published_at) m FROM posts").fetchone()
        newest = row["m"] if row else None
        since = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        recent = conn.execute(
            "SELECT COUNT(*) c FROM posts WHERE published_at >= ?", (since,)).fetchone()["c"]
    finally:
        conn.close()
    age_h = None
    if newest:
        try:
            age_h = round((datetime.now() - datetime.fromisoformat(newest))
                          .total_seconds() / 3600, 1)
        except ValueError:
            age_h = None
    return {"newest": newest, "age_h": age_h, "recent_24h": recent}


VOL_BASE_DAYS = 14      # 基线取样天数（不含昨日）
VOL_ALERT_RATIO = 0.5   # 低于基线该比例即告警
VOL_MIN_ABS = 10        # 昨日最少条数：低于此值不按比例判（小平台噪声）
VOL_BIG_PLATFORM = 50   # 近 7 日日均高于此值的平台才按比例判


def _volume_baseline_state(days: int = VOL_BASE_DAYS) -> dict:
    """入库量基线对比（2026-12-11）。

    补的缺口：现有 _platform_zero_yield 只能抓「完全没产出」，抓不到「产出只剩三成」。
    小红书 cookie 失效时采集是静默减产的，日志、批次、任务状态全绿，只有量在掉。

    口径用「昨天」这个完整自然日，不用今天——今天跑没跑完是未知的，拿它比必然误报。
    基线按平台分别算，且优先取同星期几（周末/节假日天然低，用全均值会每周一误报）。
    小平台（日均 < VOL_BIG_PLATFORM）不按比例判，避免 30 条跌到 12 条就报警。
    """
    conn = get_conn()
    try:
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        rows = conn.execute(
            "SELECT platform, substr(collected_at,1,10) d, count(*) n FROM posts "
            "WHERE collected_at >= ? GROUP BY 1,2", (since,)).fetchall()
    finally:
        conn.close()

    by_plat: dict[str, dict[str, int]] = {}
    for r in rows:
        by_plat.setdefault(r["platform"], {})[r["d"]] = r["n"]

    yday = (datetime.now() - timedelta(days=1)).date()
    ykey = yday.isoformat()
    wd = yday.weekday()
    out = {"date": ykey, "platforms": {}, "alerts": []}
    for plat, daily in sorted(by_plat.items()):
        cur = daily.get(ykey, 0)
        # 同星期几的历史样本优先，凑不够 3 个再退回全量中位数
        same_wd = [n for d, n in daily.items()
                   if d != ykey and datetime.fromisoformat(d).weekday() == wd]
        base_pool = same_wd if len(same_wd) >= 3 else [n for d, n in daily.items() if d != ykey]
        if not base_pool:
            continue
        base_pool = sorted(base_pool)
        base = base_pool[len(base_pool) // 2]          # 中位数，抗大事件拉偏
        rec = {"yesterday": cur, "baseline": base, "ratio": round(cur / base, 2) if base else None}
        out["platforms"][plat] = rec
        if base < VOL_BIG_PLATFORM:
            continue
        if cur == 0:
            continue        # 零产出由 _platform_zero_yield 负责，这里不重复报
        if cur < base * VOL_ALERT_RATIO and cur >= VOL_MIN_ABS:
            out["alerts"].append(
                f"{plat} 入库量异常下滑：昨日 {cur} 条，同星期基线 {base} 条"
                f"（{rec['ratio'] * 100:.0f}%）。"
                f"采集还在跑但产出腰斩，多半是 cookie/登录态失效或出口 IP 被限频；"
                f"查 logs/ 下该平台最近一轮 batch 日志，再核 cookie 有效期。")
    return out


def _analysis_stall_state() -> dict:
    """分析产出连续性：近 N 小时新增 analyses 条数 / 队列积压 / 最近一次分析时间。

    动机（2026-10-27）：10-24~10-26 分析链 100% 404（llm.py 写死模型名 + analyze 的
    _record_failure 崩在 SQL 上），analyses 三天为 0、analyze_failures 也是 0，
    而旧检项全部沉默：vLLM 只看端口（服务活着，模型名失配看不出来）、积压只看绝对值
    1000（三天只涨 ~450 够不着）→ 晚报连发三天「无负面 ✅」。

    关键坑：analyzed_at 存的是 ISO 带 T（2026-10-27T09:52:30），直接跟
    'YYYY-MM-DD HH:MM:SS' 做字符串比较时 'T'(0x54) > ' '(0x20)，同一天的记录会被
    全部判成「晚于窗口」（周报预警质量长期为 0 就是栽在同一个坑），必须先 replace。
    """
    conn = get_conn()
    try:
        since = (datetime.now() - timedelta(hours=ANALYSIS_STALL_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
        recent = conn.execute(
            "SELECT COUNT(*) c FROM analyses WHERE replace(analyzed_at,'T',' ') >= ?",
            (since,)).fetchone()["c"]
        last = conn.execute("SELECT MAX(analyzed_at) m FROM analyses").fetchone()["m"]
        queue = conn.execute(
            "SELECT COUNT(*) c FROM posts p LEFT JOIN analyses a ON a.post_id = p.id"
            " WHERE a.post_id IS NULL AND COALESCE(p.is_local, 1) = 1").fetchone()["c"]
        try:
            fails = conn.execute(
                "SELECT COUNT(*) c FROM analyze_failures"
                " WHERE replace(last_attempt_at,'T',' ') >= ?", (since,)).fetchone()["c"]
        except Exception:  # noqa: BLE001 —— 台账表缺失不阻断体检
            fails = 0
    finally:
        conn.close()
    age_h = None
    if last:
        try:
            age_h = round((datetime.now() - datetime.fromisoformat(last))
                          .total_seconds() / 3600, 1)
        except ValueError:
            age_h = None
    return {"recent": recent, "last": last, "age_h": age_h, "queue": queue, "fails": fails}


def _comment_sample_state() -> dict:
    """评论抽样覆盖度与停滞（P2-2，2026-10-27）。

    动机：评论情绪一直是「已判 X/全量」地挂着一句免责，覆盖长期 3%，报告里的
    评论区情绪等于没有。抽成独立批次后要能看出两件事：
      ① 覆盖率是否在涨（回填在跑）；
      ② 是否停摆（批次挂了但没人知道——与分析断供同类的静默故障）。
    判据用「最近一次评论判定时间」的年龄，不看覆盖率绝对值（覆盖率随新帖评论
    增长会自然回落，短时间看不出来）。
    """
    st = {"judged": 0, "total": 0, "cover": 0.0, "last": None, "age_h": None,
          "recent_24h": 0}
    conn = get_conn()
    try:
        try:
            st["total"] = conn.execute(
                """SELECT COUNT(*) c FROM comments c JOIN posts p ON p.id = c.post_id
                    WHERE COALESCE(p.is_local,1) = 1
                      AND length(coalesce(c.content,'')) >= 4""").fetchone()["c"]
            st["judged"] = conn.execute(
                """SELECT COUNT(*) c FROM comments c JOIN posts p ON p.id = c.post_id
                     JOIN comment_sentiments cs ON cs.comment_id = c.id
                    WHERE COALESCE(p.is_local,1) = 1""").fetchone()["c"]
            row = conn.execute(
                "SELECT MAX(analyzed_at) m FROM comment_sentiments").fetchone()
            st["last"] = row["m"] if row else None
            st["recent_24h"] = conn.execute(
                "SELECT COUNT(*) c FROM comment_sentiments"
                " WHERE replace(analyzed_at,'T',' ') >= ?",
                ((datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"),)
            ).fetchone()["c"]
        except sqlite3.OperationalError:   # 旧库无 comment_sentiments 表
            return st
    except Exception:  # noqa: BLE001 —— 体检不能因单检项崩掉
        return st
    finally:
        conn.close()
    st["cover"] = (st["judged"] / st["total"]) if st["total"] else 0.0
    if st["last"]:
        try:
            # 2026-11-17：comment_sentiments.analyzed_at 出现带时区的值（...T12:00:00+08:00），
            # 与 naive datetime.now() 相减会抛 TypeError 把整份体检崩掉（RC=1，所有检项全哑）。
            dt = datetime.fromisoformat(str(st["last"]).replace("Z", "+00:00"))
            now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
            st["age_h"] = round((now - dt).total_seconds() / 3600, 1)
        except ValueError:
            pass
    return st


def _events_state() -> dict:
    """事件归组产物状态：data/events.json 的分片成败与新鲜度。

    动机（2026-10-27）：10-26 晚 events.py 4/4 分片失败后，产物是
    「文件很新但 events=[]」——health_check 完全没看这个文件，报告退化成
    单帖排行榜也无人知。归组失败通常是 LLM 断供的连带症状，与分析断供
    同源，但断供告警恢复后不会自动补跑归组，所以要单独盯。
    """
    p = Path(__file__).resolve().parent.parent / "data" / "events.json"
    st = {"exists": False, "age_h": None, "chunks": 0, "failed": 0, "events": 0}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 缺失/损坏都算不可用，age 保持 None
        return st
    st["exists"] = True
    st["chunks"] = int(data.get("chunks") or 0)
    st["failed"] = int(data.get("failed_chunks") or 0)
    st["events"] = len(data.get("events") or [])
    try:
        gen = datetime.fromisoformat(data["generated_at"])
        st["age_h"] = round((datetime.now() - gen).total_seconds() / 3600, 1)
    except (KeyError, ValueError):
        pass
    return st


def _channel_hit_state() -> dict:
    """采集质量：近 24h「定向命中率」= 本地定向词采集内、正文命中属地词的比例。

    动机（2026-10-27）：属地率曾被当成采集质量指标，但它把四类性质不同的输入
    混在一个分母里（本地定向词 78~96% / 媒体账号词 24~69% / 需伴随地标词 0~7% /
    通用主题词 1~64%），于是同一个系统在 10-20~26 之间报出 5.7%~75.7%（13 倍）。
    拆桶后只用本地定向词桶算比率，才看得出「是词表/平台出了问题」还是
    「只是当天跑了通用词」。样本太小（<CHANNEL_HIT_MIN_SAMPLE）不告警。
    """
    from crawl_common import channel_stats, CHANNEL_LOCAL, CHANNEL_GENERIC
    st = {"local_hit_rate": None, "local_posts": 0, "generic_posts": 0,
          "local": {"local": 0}, "window_h": 24}
    conn = get_conn()
    try:
        since = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            "SELECT keyword, COALESCE(is_local,0) AS is_local FROM posts"
            " WHERE published_at >= ? AND is_local IS NOT NULL", (since,)).fetchall()
    finally:
        conn.close()
    st.update(channel_stats(rows))
    st["window_h"] = 24
    st["generic_posts"] = st[CHANNEL_GENERIC]["posts"]
    st["local_posts"] = st[CHANNEL_LOCAL]["posts"]
    return st


def _word_sources_drift() -> list[str]:
    """词库真源漂移（#4 收敛，2026-09-15）：消费文件与 config/word_sources.yaml 不一致。

    收敛后词库只有一处真源（5 个 txt 词库 + themes/topics + TrendRadar 过滤词全部派生）。
    消费文件被手改、或改了真源忘记 apply，都会让两侧静默分裂——正是 #4 要根治的问题，
    故纳入健康检查。脚本不可用时静默跳过（不因工具缺失刷告警）。
    """
    script = ROOT / "scripts" / "sync_word_sources.py"
    if not script.exists():
        return []
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_sync_word_sources", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        generated = mod.render_all(mod.load_sources())
        drift = [rel for rel, text in generated.items()
                 if not (ROOT / rel).exists()
                 or (ROOT / rel).read_text(encoding="utf-8") != text]
    except Exception as exc:  # noqa: BLE001
        return [f"词库真源检查失败（{exc}）：确认 scripts/sync_word_sources.py 与真源 yaml 可用"]
    return [f"词库真源漂移：{rel} 与 config/word_sources.yaml 派生结果不一致"
            f"（改词请改真源后跑 python scripts\\sync_word_sources.py apply）"
            for rel in drift]


def _xhs_keepalive_state() -> dict:
    """读 logs/xhs_alert.txt 的登录态状态（xhs_keepalive.py 维护）。

    2026-12-03：本机 Python 进程删除静默失效（unlink/os.remove 不报错但文件仍在，
    PowerShell 的 Remove-Item 正常），恢复后「删除告警文件」一直是空操作——失效时写的
    「需扫码」会留在原处，扫码恢复了也照样被读到。故保活脚本改成**覆盖写状态词**：
    `ok <时间> <说明>` / `alert <时间> <说明>`。这里按首词判读，兼容旧的无首词文案。
    """
    p = ROOT / "logs" / "xhs_alert.txt"
    out = {"state": None, "ts": None, "msg": "", "age_h": None}
    if not p.exists():
        return out
    try:
        txt = p.read_text(encoding="utf-8", errors="replace").strip()
        out["age_h"] = round((datetime.now()
                              - datetime.fromtimestamp(p.stat().st_mtime)).total_seconds() / 3600, 1)
    except Exception:  # noqa: BLE001 —— 告警自身绝不打断体检
        return out
    first = txt.split(" ", 1)[0] if txt else ""
    if first in ("ok", "alert", "captcha"):
        rest = txt[len(first):].strip()
        # captcha（2026-12-04：461 验证页）= 账号级风控，比「未登录」更该告警，
        # 统一按 alert 输出，msg 里保留「需人工过滑块」的原话。
        out.update(state=("alert" if first == "captcha" else first),
                   ts=rest[:19] or None, msg=rest[19:].strip()[:120])
        return out
    # 旧格式（无状态词）：含「需扫码」按告警处理，否则忽略
    out.update(state=("alert" if "需扫码" in txt else None), ts=None, msg=txt[:120])
    return out


def _tmp_residue_state() -> dict:
    """.tmp 残留体积/数量（2026-12-03）：本机 Python 删不掉，只能靠告警清。"""
    out = {"mb": 0.0, "files": 0}
    d = ROOT / ".tmp"
    if not d.exists():
        return out
    total = 0
    n = 0
    try:
        for f in d.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
                    n += 1
            except OSError:
                continue
    except OSError:
        pass
    out.update(mb=round(total / 1048576, 1), files=n)
    return out


def _xhs_login_expired() -> bool:
    if not platform_switch.is_enabled("xhs"):
        return False  # 已停采（config/platforms.yaml）：不再要求登录态
    p = ROOT / "logs" / "xhs_crawl.log"
    if not p.exists():
        return False
    # 只看近 48h 内新增的日志段（文件跨多次运行追加）
    tail = p.read_text(encoding="utf-8", errors="replace")[-200_000:]
    if not (("登录已过期" in tail) or ("DataFetchError: 登录已过期" in tail)):
        return False
    # 日志里「登录已过期」会留在尾部很久（200K 窗口），扫码恢复后仍被判过期 → 误报。
    # 保活任务在恢复后写入 ok 状态：若 ok 比采集日志更新，说明会话在最近一次失败之后
    # 已被验证有效，本轮不必再报（新失败会先把日志刷新，mtime 反过来）。
    kas = _xhs_keepalive_state()
    if kas.get("state") == "ok":
        try:
            if (ROOT / "logs" / "xhs_alert.txt").stat().st_mtime >= p.stat().st_mtime:
                return False
        except OSError:
            pass
    return True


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
    if not platform_switch.is_enabled("xhs"):
        return None  # 已停采（config/platforms.yaml）：过期属预期，不再催人工扫码
    if age is None:
        return None
    if age > XHS_SESSION_LIFE_H:
        return f"xhs 会话已过期（最近扫码 {age:.0f}h 前，寿命 ~{XHS_SESSION_LIFE_H:.0f}h）：需人工扫码重登"
    if age > XHS_SESSION_LIFE_H - XHS_EXPIRE_MARGIN_H:
        left = XHS_SESSION_LIFE_H - age
        return (f"xhs 会话即将到期（约 {left:.1f}h 后失效，最近扫码 {age:.1f}h 前）："
                f"请提前人工扫码续期，否则下一批次将空跑")
    return None


# ---------------- 平台零产出（2026-11-09）：逐平台「批次在跑、0 帖入库」 ----------------
# 动机：xhs 自 10-23 起 17 天 0 帖入库，健康检查全程沉默。四个既有检项各有盲区：
#   ① _xhs_login_expired 只认日志里的「登录已过期」字样，实际报错是 "xhs search page error"；
#   ② _xhs_session_expiring 在 CDP 存活时被主动抑制（profile 目录 mtime 不再更新）；
#   ③ 采集日志新鲜度只看文件 mtime —— 跑失败照样算「新鲜」；
#   ④ 采集零产出（_fresh_posts_state）是全局判据，任一平台有帖就不报，单平台死掉被别的平台盖住。
# 判据：近 48h 该平台日志有更新（= 批次确实跑过）∧ 该平台 0 帖入库 → 告警。
PLATFORM_ZERO_YIELD_HOURS = 48.0
ZERO_YIELD_RAN_MAX_H = 26.0     # 日志更新在此范围内才算「批次跑过」（日更批次留 2h 余量）


def _breaker_marker(pf: str) -> str | None:
    """该平台最近一次熔断标记（blocked / 461 / datafetcherror…）；未熔断返回 None。"""
    try:
        d = json.loads((ROOT / "logs" / "risk_breaker.json").read_text(encoding="utf-8"))
        for key, v in d.items():
            if str(key).startswith(f"{pf}:") and v.get("tripped"):
                return str(v.get("last_marker") or "熔断")
    except Exception:  # noqa: BLE001 —— 告警自身绝不打断健康检查
        pass
    return None


def _platform_zero_yield(fresh: dict) -> dict:
    """{platform: {"posts": 0, "marker": str|None}}：批次跑过但窗口内零入库的平台。

    已停采平台（config/platforms.yaml disabled）跳过——停采就该是 0，不是异常。
    今日隔天轮空的平台（platforms_alternate）同样跳过——它今天本来就不采，
    零产出是排班结果；不排除的话轮空那天必报「跑了没产出」的假告警。
    日志未更新（age=None 或 > ZERO_YIELD_RAN_MAX_H）也跳过：那是「批次没跑」，
    属另一类问题，不在这里误报成「跑了没产出」。
    """
    out: dict = {}
    try:  # 轮空集合一次算出；取不到就退化为空集（宁可多报，不要漏报）
        _alt_off = platform_switch.alternate_off()
    except Exception:  # noqa: BLE001
        _alt_off = set()
    cutoff = (datetime.now() - timedelta(hours=PLATFORM_ZERO_YIELD_HOURS)).strftime(
        "%Y-%m-%d %H:%M:%S")
    try:
        conn = get_conn()
        try:
            for pf, age in (fresh or {}).items():
                if not platform_switch.is_enabled(pf):
                    continue
                if pf.lower() in _alt_off:
                    continue
                if age is None or age > ZERO_YIELD_RAN_MAX_H:
                    continue
                row = conn.execute(
                    """SELECT COUNT(*) c FROM posts
                        WHERE platform=? AND replace(substr(collected_at,1,19),'T',' ') >= ?""",
                    (pf, cutoff)).fetchone()
                if int(row["c"] or 0) == 0:
                    out[pf] = {"posts": 0, "marker": _breaker_marker(pf)}
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return {}
    return out


def _runlog_recent_issues(recent: list[tuple[str, str, str]]) -> list[str]:
    """扫 run_log 尾部近 RUNLOG_TAIL_ROWS 条 (ts, kind, detail)：批次失败。

    批次失败：detail 含 "failures=wb|xhs|dy"（非 "-"）→ 指明平台，建议查对应
    logs/{pf}_crawl.log 尾部；461 等风控由 xhs 专项检查覆盖。
    推送停摆不在此检测（旧实现扫尾部行，被 analyze 心跳稀释致误报，见 _push_stall_msgs）。
    """
    msgs: list[str] = []
    for ts, kind, detail in recent:
        m = re.search(r"failures=([a-z,]+)", detail)
        if m and m.group(1) != "-":
            pfs = m.group(1).replace(",", "/")
            msgs.append(f"采集批次失败（{ts}，平台 {pfs}）：查对应 logs/<平台>_crawl.log 尾部；"
                        f"461/captcha 类风控见 xhs 专项检查")
    return msgs


def _push_stall_msgs(now: datetime) -> list[str]:
    """推送停摆（2026-09-02 修订）：直接 SQL 查 run_log 最后一次 push/brief 记录。

    修复旧实现两层误报：① 尾部 30 行被 30min analyze 心跳（48 行/天）稀释，
    push 行滚出窗口 → 谎报"无记录"；② 14h 阈值小于 晚报→次日批次 的自然间隔
    （最大 ≈22.6h），每天上午必报警。现按 PUSH_STALE_HOURS=26h + 全历史 MAX(ts) 判定。
    """
    try:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT MAX(ts) AS t FROM run_log WHERE kind IN ('push','brief')").fetchone()
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return []
    last = None
    if row and row["t"]:
        try:
            last = datetime.fromisoformat(row["t"])
        except ValueError:
            pass
    if last is not None and (now - last).total_seconds() / 3600 <= PUSH_STALE_HOURS:
        return []
    last_str = last.strftime("%m-%d %H:%M") if last else "无记录"
    return [f"近 {PUSH_STALE_HOURS:g}h 无 push/brief 记录（18:00 批次/20:30 晚报，"
            f"最后推送 {last_str}）：邮件链路疑似故障，查 SMTP/网络与批次调度"]


def _load_alert_state(conn) -> dict:
    """去重状态（DB state 表）：{'alerts': {指纹: 首次发现ts}, 'last_recovery': ts|None,
    'last_sent': ts|None（最近一次真正发出告警邮件的时刻，2026-10-22 降噪新增）}"""
    import json
    rows = conn.execute(
        "SELECT key, value FROM state WHERE key IN "
        "('health_last_alerts','health_last_recovery','health_last_sent')").fetchall()
    data = {r["key"]: r["value"] for r in rows}
    out = {"alerts": {}, "last_recovery": None, "last_sent": None}
    try:
        v = json.loads(data.get("health_last_alerts") or "{}")
        if isinstance(v, dict):
            out["alerts"] = v
    except (ValueError, TypeError):
        out["alerts"] = {}
    out["last_recovery"] = data.get("health_last_recovery")
    out["last_sent"] = data.get("health_last_sent")
    return out


def _save_alert_state(conn, alerts: dict | None, last_recovery,
                      last_sent: str | None = None) -> None:
    """写去重状态。alerts 传 None 表示清除告警指纹（恢复后不留指纹，
    便于下次异常复发时立即重新发信，不被 3h 窗口吞掉）。
    last_sent 传 None 表示不动/清除该键（恢复时清除，告警首轮写入新值）。"""
    import json
    conn.execute("DELETE FROM state WHERE key IN "
                 "('health_last_alerts','health_last_recovery','health_last_sent')")
    if alerts is not None:
        conn.execute("INSERT INTO state(key,value) VALUES(?,?)",
                     ("health_last_alerts", json.dumps(alerts, ensure_ascii=False)))
    if last_recovery:
        conn.execute("INSERT INTO state(key,value) VALUES(?,?)",
                     ("health_last_recovery", last_recovery))
    if last_sent:
        conn.execute("INSERT INTO state(key,value) VALUES(?,?)",
                     ("health_last_sent", last_sent))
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
        # 恢复通知（2026-10-22 降噪加门槛）：仅当「上次恢复之后真正发出过告警邮件」
        # 才发恢复——此前指纹随窗口自然过期也会触发恢复，造成每天一封无意义恢复邮件。
        # 指纹清空（传 None）：下次异常复发立即重新入窗、可再发信。
        lr = _parse_ts(st.get("last_recovery"))
        ls = _parse_ts(st.get("last_sent"))
        if (ls is not None
                and (lr is None or (now - lr).total_seconds() / 3600 >= ALERT_DEDUP_HOURS)):
            _save_alert_state(conn, None, now_ts)  # last_sent 不回写 → 一并清除
            return ["__RECOVERY__"]
        _save_alert_state(conn, None, st.get("last_recovery"))
        return []

    if alerts:
        # 本轮有异常（含部分在各自窗口内）：只发「新指纹」，窗口内指纹保持原首次时间戳
        fresh_alerts = [a for a in alerts if a not in st["alerts"]]
        for a in fresh_alerts:
            st["alerts"][a] = now_ts
        if fresh_alerts:
            st["last_sent"] = now_ts  # 本轮确有邮件要发，恢复通知门槛解锁
        _save_alert_state(conn, st["alerts"], st.get("last_recovery"),
                          last_sent=st.get("last_sent"))
        return fresh_alerts

    # 本轮无异常且此前也无指纹：清状态
    _save_alert_state(conn, None, st.get("last_recovery"))
    return []


def _backup_status() -> dict:
    """最新备份能不能打开 + 备份总量是否倒挂（2026-12-10 新增）。

    背景：data/ 下 12 份备份共 2.41 GB，是库本体 433 MB 的 5.6 倍，看着很安全；但 26 项
    健康检查从来没有一项看过备份。而 RESUME.md 记录的唯一一次恢复演练，`VACUUM INTO`
    出的 400 MB 副本打开后 page_count=0——**备份本身是坏的**，却一直没人发现。
    这里只做两件便宜的事：打开最新那份读 page_count / quick_check；算体积倍率。
    打不开不算故障（可能是权限），但 page_count=0 一定要喊出来。
    """
    import sqlite3 as _s
    import time as _t

    cands: list[Path] = []
    d = ROOT / "data"
    if d.exists():
        cands += [p for p in d.glob("*.bak*") if p.is_file()]
    bd = ROOT / "backups"
    if bd.exists():
        cands += [p for p in bd.rglob("*") if p.is_file()]
    # 只认「备份库」：名字里带 .bak，或本身就是 .db/.sqlite；排除伴生文件与明显非库文件
    # （backups/ 里还混着 reports.json、ps1 副本之类，不能拿它们当"最新备份"去打开）
    _non_db = (".json", ".txt", ".md", ".ps1", ".csv", ".js", ".html", ".log", ".vbs", ".cmd")
    cands = [p for p in cands
             if not p.name.endswith(("-wal", "-shm"))
             and not p.name.lower().endswith(_non_db)
             and (".bak" in p.name.lower()
                  or p.name.lower().endswith((".db", ".sqlite", ".sqlite3")))
             and p.stat().st_size >= 10 * 1024 * 1024]
    if not cands:
        return {"latest": None}

    latest = max(cands, key=lambda p: p.stat().st_mtime)
    age_h = max(0.0, (_t.time() - latest.stat().st_mtime) / 3600.0)
    bad = None
    try:
        # 先按常规只读打开；失败再试 immutable=1。
        # 2026-12-10 实测：backups/ 里那份 VACUUM 之前的老拷贝带一个 1 KB 的 -journal
        # （热拷贝，没干净关闭），mode=ro 会报「attempt to write a readonly database」，
        # 看着像「备份坏了」，其实只要允许忽略 journal 就能读（107928 页、26 张表都在）。
        # 不加这个回退，新检项会对着好备份天天误报。
        last_exc = None
        for _uri in (f"file:{latest.as_posix()}?mode=ro",
                     f"file:{latest.as_posix()}?mode=ro&immutable=1"):
            try:
                con = _s.connect(_uri, uri=True)
                try:
                    pc = con.execute("PRAGMA page_count").fetchone()[0]
                    if not pc:
                        bad = "page_count=0（空库，备份不可用）"
                    else:
                        qc = con.execute("PRAGMA quick_check(1)").fetchone()
                        if qc and qc[0] != "ok":
                            bad = f"quick_check: {str(qc[0])[:60]}"
                    last_exc = None
                finally:
                    con.close()
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if last_exc is not None:
            bad = f"{type(last_exc).__name__}: {last_exc}"[:80]
    except Exception as exc:  # noqa: BLE001
        bad = f"{type(exc).__name__}: {exc}"[:80]

    total = sum(p.stat().st_size for p in cands)
    db = ROOT / "data" / "sentiment.db"
    db_size = db.stat().st_size if db.exists() else 0
    return {
        "latest": latest.name,
        "age_h": age_h,
        "bad": bad,
        "total_gb": total / 1024 ** 3,
        "db_gb": db_size / 1024 ** 3,
        "ratio": (total / db_size) if db_size else 0.0,
        "count": len(cands),
    }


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
    zy = _platform_zero_yield(fresh)   # 平台零产出（2026-11-09）：单平台死透的盲区
    cdp = _cdp_state()  # 方案 B：CDP 连真实 Chrome（运维笔记 #48）
    tr = _trendradar_state()  # TrendRadar 停摆（2026-09-15，Docker 自启缺失的盲区）
    fp = _fresh_posts_state()  # 采集零产出（2026-09-15 巡检收口）
    vol = _volume_baseline_state()  # 入库量腰斩（2026-12-11：零产出之外的另一半盲区）
    asg = _analysis_stall_state()  # 分析断供（2026-10-27：404 三天无人知）
    evs = _events_state()          # 事件归组产物（2026-10-27：分片全失败无人知）
    chh = _channel_hit_state()     # 采集质量：定向命中率（2026-10-27 口径拆分）
    cms = _comment_sample_state()  # 评论抽样（2026-10-27 P2-2：覆盖长期 3% 且停摆无人知）
    site = _site_collect_state()   # 官媒直采（2026-12-03：任务从未注册，停摆 27 天无人知）
    wkr = _weekly_state()          # 每周复盘产物（2026-12-03：落盘路径依赖 CWD，停摆 11 周）
    tpr = _tmp_residue_state()     # .tmp 残留（2026-12-03：本机 Python 删不掉，只涨不减）
    frs = _final_report_state()    # 日报终版（2026-12-03 窗口四层改造第二层）
    mds = _missed_days_state()     # 按日缺口（2026-12-03：11-30 关机，整晚没跑无人知）
    trf = _traffic_state()         # 手机出口流量（2026-12-08：靠热点跑，超套餐无人知）
    cerr = _code_error_state()     # 采集侧代码错（2026-12-08：NameError 藏半个月）
    sblind = _site_local_blind_state()  # 官媒属地判定失灵（2026-12-08：广电网 27%）

    if mds.get("missing"):
        # 只对最近 2 天告警（2026-12-03）：更早的缺口已成历史、数据也补不回来
        # （如 11-30 20:23 关机，当晚 20:23~24:00 的帖子没采到），
        # 反复发邮件没有意义，留在报告行里可见即可。
        _cut = (datetime.now().date() - timedelta(days=2)).isoformat()
        _recent = [d for d in mds["missing"] if d >= _cut]
        if _recent:
            alerts.append(
                f"晚间流水线缺跑 {len(_recent)} 天（近 {mds['checked']} 天）："
                f"{'、'.join(_recent)}——这些天没有 events 归组 / 报告 / 推送记录，"
                f"事件台账（events/event_posts/event_days）与当日报告会永久留空洞；"
                f"先查这些天的开机/关机时间（Get-WinEvent System 6005/6006），"
                f"再补跑 events.py --window-start '<日> 00:00:00' --window-end '<次日> 00:00:00'")

    if frs["age_h"] is None:
        alerts.append("日报终版从未产出（reports/*-舆情日报.md 不存在、run_log 无 report_final）："
                      "昨日完整自然日没有权威版本，查计划任务 ai-sentiment-final-report 与 "
                      "logs/daily_final_*.log")
    elif frs["age_h"] > FINAL_STALE_HOURS:
        alerts.append(f"日报终版停摆（最近 {frs['age_h']}h 前，阈值 {FINAL_STALE_HOURS:g}h）："
                      f"昨日完整自然日的权威版本已断更，快报只有快照口径；"
                      f"查计划任务 ai-sentiment-final-report 与 logs/daily_final_*.log")

    if tpr["mb"] >= TMP_RESIDUE_MB or tpr["files"] >= TMP_RESIDUE_FILES:
        alerts.append(
            f"临时目录残留 {tpr['files']} 个 / {tpr['mb']:.0f} MB"
            f"（阈值 {TMP_RESIDUE_FILES} 个或 {TMP_RESIDUE_MB:.0f} MB）：本机 Python 进程删除"
            f"静默失效（unlink/os.remove 不报错但文件仍在），.tmp 只会涨不会自己清；"
            f"用 PowerShell 清（Remove-Item 正常）："
            f"Remove-Item .tmp\\* -Recurse -Force -ErrorAction SilentlyContinue")

    if vol.get("alerts"):
        alerts.extend(vol["alerts"])

    # 流量超额（2026-12-08 建，2026-12-10 改口径）：只对**手机网卡**计量的流量告警。
    # total（traffic_stages，所有网卡含办公宽带）只报数不告警 —— 它不花钱。
    if trf.get("available") and trf.get("phone_ok"):
        if trf["today_mb"] >= TRAFFIC_DAY_WARN_MB:
            alerts.append(
                f"手机流量偏高：今日手机网卡已用 {trf['today_mb']:.0f} MB"
                f"（单日阈值 {TRAFFIC_DAY_WARN_MB:.0f} MB；今日采集总流量 "
                f"{trf.get('today_total_mb', 0):.0f} MB，其余走办公宽带不花钱）"
                f"——查 logs/egress_chunks.jsonl 里哪些片走了 phone 出口"
                f"（python pipeline\\traffic_meter.py --report），必要时把该平台"
                f"的 slots 改回办公网（config/egress.yaml）")
        if trf["week_mb"] >= TRAFFIC_7D_WARN_MB:
            alerts.append(
                f"手机流量 7 天累计 {trf['week_mb'] / 1024:.1f} GB"
                f"（阈值 {TRAFFIC_7D_WARN_MB / 1024:.1f} GB，日均 {trf['avg_mb']:.0f} MB）"
                f"——先确认套餐余量，再考虑压 phone 出口的平台范围（config/egress.yaml）"
                f"或恢复快代理（config/proxy.yaml）")

    # 官媒属地判定失灵（2026-12-08）：采到了却全判非属地，报告里等于白采
    if sblind:
        _sb = "；".join(f"{d['source']}（连续 {d['runs']} 轮共 {d['kept']} 条窗口内、属地 0）"
                        for d in sblind[:3])
        alerts.append(
            f"官媒属地判定可能失灵：{_sb}——这些源采到了稿子但一条都没标属地，"
            f"查 config/sites.yaml 该源的 local_policy（整站本地媒体用 always，"
            f"综合站才用 text），改完跑 site_collect.py --sources <id> --dry-run 复核")

    # 备份可用性（2026-12-10，评估报告缺点 13）：备份总量是库的 5.6 倍，却从没验证过。
    try:
        bk = _backup_status()
        if bk.get("latest"):
            if bk.get("bad"):
                alerts.append(
                    f"最新备份不可用：{bk['latest']}（{bk['bad']}）——出问题时没有可回滚的版本，"
                    f"立刻用 sqlite3 \".backup\" 或 VACUUM INTO 重做一份并确认 page_count>0")
            if bk.get("age_h", 0) > BACKUP_STALE_HOURS:
                alerts.append(
                    f"备份偏旧：最新一份是 {bk['age_h'] / 24:.0f} 天前的（阈值 "
                    f"{BACKUP_STALE_HOURS / 24:.0f} 天，共 {bk.get('count', 0)} 份）")
            if bk.get("ratio", 0) >= BACKUP_RATIO_WARN:
                alerts.append(
                    f"备份体积倒挂：{bk.get('count', 0)} 份合计 {bk['total_gb']:.2f} GB ≈ "
                    f"库 {bk['db_gb']:.2f} GB 的 {bk['ratio']:.1f} 倍，建议只留最近 7 天 + 每月 1 份")
    except Exception as exc:  # noqa: BLE001
        print(f"[health] 备份检查不可用: {type(exc).__name__}: {exc}")

    # 采集侧代码错（2026-12-08）：不是风控、也不是零产出，是脚本自己抛异常
    if cerr:
        _ce = "；".join(f"{c['platform']} {c['at'][5:16] if c['at'] else '?'} {c['err'][:80]}"
                        for c in cerr[:3])
        alerts.append(
            f"采集脚本报错 {len(cerr)} 处（最后一轮出现 Traceback/NameError，"
            f"不是风控、不会自己好）：{_ce}——查对应 logs/*_crawl_detail.log 的 traceback，"
            f"修完用单帖手工跑一轮验证")

    # 任务对账（2026-12-04 档一）：必需任务过 deadline 还没 done 就告警
    for msg in _job_reconcile_msgs():
        alerts.append(msg)
    if s["backlog"] > BACKLOG_ALERT:
        alerts.append(f"分析积压 {s['backlog']} 帖（阈值 {BACKLOG_ALERT}），覆盖不足，报告情感口径失真")
    if not vllm:
        alerts.append("本地 vLLM 未就绪（localhost:8000 不可达），分析/聚类/研判将全部降级")
    # 分析断供（2026-10-27）：端口通、队列有货、近 N 小时却一条没产出——这是模型 id
    # 失配 / analyze 报错这类「服务活着但不出活」的静默故障，旧检项全抓不到。
    if vllm and asg["recent"] == 0 and asg["queue"] >= ANALYSIS_STALL_MIN_QUEUE:
        alerts.append(
            f"分析断供：近 {ANALYSIS_STALL_HOURS:g}h 新增分析 0 条，待分析属地帖 {asg['queue']} 条"
            f"（最近一次分析 {asg['last'] or '无'}，失败台账 {asg['fails']} 条——台账也是 0 说明"
            f"失败连记录都没写进库）；查 logs/analyze*.log 的「LLM 调用失败」与 "
            f"curl 127.0.0.1:8000/v1/models 的实际 id")
    # 采集质量（2026-10-27）：定向命中率跌破阈值 = 属地帖整体变少，报告会像「舆情变冷」。
    # 只在本地定向词样本够大时判，避免夜间 3 帖里 1 帖掉下来就报警。
    _hr = chh.get("local_hit_rate")
    if (_hr is not None and chh["local_posts"] >= CHANNEL_HIT_MIN_SAMPLE
            and _hr < CHANNEL_HIT_MIN):
        alerts.append(
            f"定向命中率 {_hr:.0%}（阈值 {CHANNEL_HIT_MIN:.0%}）：近 {chh['window_h']}h "
            f"本地定向词采集 {chh['local_posts']} 帖，仅 {chh['local']['local']} 帖正文命中属地词"
            f"——搜索相关性下降或词表被改坏，属地帖会整体变少（并非舆情变冷）；"
            f"查 config/word_libs/属地兜底词库.txt 与各平台搜索返回")
    if cdp["enabled"] and not cdp["alive"]:
        alerts.append(f"CDP 真实 Chrome 未运行（端口 {cdp['port']} 未监听）：采集将回落标准 Playwright "
                      f"（cookie/qrcode）模式，xhs 会话寿命可能缩短；请执行 "
                      f"scripts\\ensure_chrome_cdp.ps1 或查计划任务 ai-sentiment-chrome-cdp")
    if lock.get("exists"):
        if lock.get("owner_alive") is False:
            alerts.append(f"爬取锁死锁（{lock['age_h']}h 前写入，主人进程已退出）："
                          f"不阻塞下一批次（取锁 pid 探测将自动覆盖，#52），"
                          f"但上一批次中途异常终止，查 logs/ 对应批次日志尾部确认死因")
        elif lock.get("stale"):
            alerts.append(f"爬取锁残留（{lock['age_h']}h 前写入，>{LOCK_STALE_HOURS}h 且无心跳，"
                          f"主人存活探测不确定）：将阻塞下一批次，确认无进程后删除 logs/.crawl.lock")
    # 2026-08-28 P0-3：锁带心跳续期（正常在跑）→ 属预期，仅摘要展示、不落告警、不去重
    if all(v is None or v > CRAWL_STALE_HOURS for v in fresh.values()):
        alerts.append(f"全平台采集日志均超 {CRAWL_STALE_HOURS:g}h 未更新，疑似采集断供")
    # run_log 尾部（近 30 条）：批次失败/邮件发送失败（2026-08-28 待做事项 #4）
    for msg in _runlog_recent_issues(s["recent"]):
        alerts.append(msg)
    # 推送停摆（2026-09-02 修订）：SQL 直查全历史最后 push/brief，不受尾部心跳稀释
    for msg in _push_stall_msgs(datetime.now()):
        alerts.append(msg)
    # TrendRadar 停摆（2026-09-15）：此前完全无监控，停摆 12 天未被发现。Docker Desktop
    # 未设自启时机器重启即静默丢失 07:00/21:00 两次热榜推送，故列为告警级。
    if tr["age_h"] is None:
        alerts.append("TrendRadar 无任何 output/news/*.db 产物：容器从未成功跑过一轮，"
                      "07:00 晨报 + 21:00 热榜晚报均不会推送；查 Docker Desktop 是否安装/运行")
    elif tr["age_h"] > TR_STALE_HOURS:
        alerts.append(f"TrendRadar 疑似停摆（最近热榜 DB {tr['latest']} 已 {tr['age_h']}h 未更新，"
                      f"阈值 {TR_STALE_HOURS:g}h）：07:00 晨报 + 21:00 热榜晚报将静默丢失；"
                      f"先确认 Docker Desktop 在运行，再 cd vendor/TrendRadar/docker && "
                      f"docker compose up -d trendradar（或跑 scripts\\ensure_docker_trendradar.ps1）")
    # 官媒直采停摆（2026-12-03）：任务从未注册 → 四周无官媒稿入库，报告第四节仍写
    # 「央媒涉晋稿 0 条」，读者无从分辨「没采」与「没有」。此处补上唯一的覆盖。
    if site.get("failed"):
        alerts.append(
            "官媒直采全源失败：最近一次运行 7 家信源全部抓到 0 条（任务在跑、run_log 照写，"
            "只写「新增 0 条」）——报告与页面会显示 0 条官媒稿，读起来像「官媒没报道」；"
            "查 logs/site_collect_task.log 尾部，多为站点改版或网络出口问题")
    elif site["age_h"] is None:
        alerts.append(
            "官媒网站直采从未运行（run_log 无 site_collect 记录）：报告「官媒/央媒看太原」"
            "口径恒为 0 条，且会被读成「央媒未报道太原」；先确认计划任务 ai-sentiment-site "
            "已注册且为 Ready，再手工跑一次 pipeline/site_collect.py --hours 72")
    elif site["age_h"] > SITE_STALE_HOURS:
        alerts.append(
            f"官媒直采停摆：最近一次成功采集 {str(site['last_ok'])[:16].replace('T', ' ')}"
            f"（{site['age_h']}h 前，阈值 {SITE_STALE_HOURS:g}h），7 家官网稿件未入库，"
            f"报告官媒/央媒口径失效；查计划任务 ai-sentiment-site 状态与 "
            f"logs/site_collect_task.log")
    # 每周复盘停摆（2026-12-03）：任务在跑、历史一直 0x0，产物却 11 周没更新。
    if wkr["age_h"] is None:
        alerts.append(
            "每周复盘从未产出（run_log 无 weekly、reports 无 *-每周复盘.md）："
            "词库增删建议/噪音率/漏抓率全部缺位；跑 pipeline/weekly_review.py --no-push 试一次")
    elif wkr["age_h"] > WEEKLY_STALE_HOURS:
        alerts.append(
            f"每周复盘停摆：最近一次 {wkr['last_run'] or wkr['file']}（{wkr['age_h'] / 24:.1f} 天前，"
            f"阈值 {WEEKLY_STALE_HOURS / 24:.0f} 天），词库增删建议与预警质量指标断更；"
            f"查计划任务 ai-sentiment-weekly 与 logs/weekly_*.log 尾部（历史上栽在落盘路径）")
    # 风控熔断（B.1，2026-09-02）：近 observe.breaker_alert_hours 小时内的 trip 事件
    for msg in _breaker_msgs():
        alerts.append(msg)
    # 出口封禁（2026-12-08）：按出口算失败率、自动熔断，封的是线不是平台
    for msg in _egress_msgs():
        alerts.append(msg)
    # 事件治理台待审积压（2026-12-09）：10 对起提示一次
    for msg in _gov_backlog_msgs():
        alerts.append(msg)
    # 采集零产出（2026-09-15 巡检收口）：批次在跑、日志新鲜，但 published_at 长期不前移。
    # 与上面的「风控熔断」互补：熔断告警只在 trip 后 12h 内出现且被 3h 去重压制，
    # 长期零产出不会触发；本条按「最新帖龄」判定，持续暴露。
    if fp["age_h"] is not None and fp["age_h"] > FRESH_POST_STALE_HOURS:
        alerts.append(f"采集零产出：库内最新帖子发布于 {fp['newest']}（{fp['age_h']}h 前，"
                      f"阈值 {FRESH_POST_STALE_HOURS:g}h），近 24h 新增 {fp['recent_24h']} 帖 —— "
                      f"批次在跑但采不到新内容，通常是出口 IP 被平台风控（461/216）；"
                      f"查 logs/*_crawl.log 与 logs/risk_cooldown.json")
    # 平台零产出（2026-11-09）：上面的「采集零产出」是全局判据，wb 有帖就整条沉默，
    # 单平台死透（xhs 10-23 起 17 天 0 帖）被完全盖住。这里按平台逐个判。
    for _pf, _z in zy.items():
        _mk = f"，风控标记 {_z['marker']} 熔断中" if _z.get("marker") else ""
        alerts.append(
            f"平台零产出：{_pf} 近 {PLATFORM_ZERO_YIELD_HOURS:g}h 批次有运行、0 帖入库{_mk}——"
            f"该平台在 config/platforms.yaml 未停采，但报告里它永远显示「0 新增」；"
            f"查 logs/{_pf}_crawl.log 尾部的报错与登录态；长期无产出请从 platforms.yaml 停采，"
            f"别让它占着「0 新增」的位置")
    # 词库真源漂移（#4，2026-09-15）
    for msg in _word_sources_drift():
        alerts.append(msg)
    # 事件归组产物（2026-10-27）：分片全失败 = 多帖事件静默丢失，报告退化成单帖排行榜。
    # 与分析断供同源（归组也要 LLM），但断供恢复后不会自动补跑归组，需单独盯。
    if evs["exists"] and evs["chunks"] and evs["failed"] >= evs["chunks"]:
        alerts.append(f"事件归组分片全失败（{evs['failed']}/{evs['chunks']}，产物 10-26 曾发生）："
                      f"多帖事件无法归并，报告/页面退化为单帖排行榜；"
                      f"模型恢复后手工补跑 pipeline/events.py --limit 300 --window-start 当日00:00")
    elif evs["exists"] and evs["chunks"] and evs["failed"] and not evs["events"]:
        alerts.append(f"事件归组部分失败且无产出（{evs['failed']}/{evs['chunks']} 分片失败、"
                      f"events=0）：同上，建议补跑 events.py")
    # 评论抽样停摆（2026-10-27 P2-2）：批次挂了 → 报告「评论区情绪」静默退回旧样本，
    # 看起来一切正常（有数但不更新），是典型的静默故障。
    if cms["judged"] and cms["recent_24h"] == 0:
        alerts.append(
            f"评论抽样停摆：近 24h 未判任何评论（累计已判 {cms['judged']}/{cms['total']} 条，"
            f"最近一次 {str(cms['last'])[:16].replace('T', ' ') if cms['last'] else '无'}）；"
            f"报告的「评论区情绪」会一直显示旧样本；查计划任务 ai-sentiment-comment "
            f"与 logs/comment_analyze.log")
    if _xhs_login_expired():
        alerts.append("xhs 登录已过期（会话寿命 ~24-25h）：**双击桌面「小红书扫码登录」**"
                      "（或 小红书扫码登录.cmd）会弹出扫码页，扫完自动写回 cookie + 清冷却 + 校验")
    # 保活任务判活结果（2026-12-03）：xhs_alert.txt 首词 alert = 每 3h 的保活任务
    # 亲眼看到未登录。它比「爬取日志里翻关键字」更权威（日志是历史残留）。
    kas = _xhs_keepalive_state() if platform_switch.is_enabled("xhs") else {"state": None}
    if kas.get("state") == "alert":
        _kts = str(kas.get("ts") or "")[:16]
        alerts.append(f"xhs 会话未登录（保活任务 {_kts} 判活失败，{kas.get('age_h')}h 前写入）："
                      f"**双击桌面「小红书扫码登录」**扫码续期；恢复后保活会自动写回 ok 状态")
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
        zy = {}
        cdp = {"enabled": False, "alive": False, "port": 9222}
        tr = {"latest": None, "age_h": None, "count": 0}
        fp = {"newest": None, "age_h": None, "recent_24h": 0}
        asg = {"recent": 0, "last": None, "age_h": None, "queue": 0, "fails": 0}
        evs = {"exists": False, "age_h": None, "chunks": 0, "failed": 0, "events": 0}
        chh = {"local_hit_rate": None, "local_posts": 0, "generic_posts": 0,
               "local": {"local": 0}, "window_h": 24}
        cms = {"judged": 0, "total": 0, "cover": 0.0, "last": None,
               "age_h": None, "recent_24h": 0}
        wkr = {"last_run": None, "detail": "", "file": None, "age_h": None,
               "age_log_h": None, "age_file_h": None}
        site = {"last_run": None, "last_ok": None, "failed": False, "age_h": None,
                "newest": None, "post_age_h": None}

    # CDP 残留标签兜底清扫（2026-10-22）：抖音首页标签后台自动播视频，实测 4MB/s；
    # 批次分片已各自清扫，这里兜住手动跑/异常中断留下的残页。
    tabs = {"pages": 0, "closed": 0}
    try:
        # 只跳过「确实有活进程在跑」的批次。2026-10-22 实测坑：批次崩溃后锁文件会留到下一批
        # 才被覆盖，这段时间 owner_alive=False，旧逻辑仍按「正在跑」跳过清扫 → 残留标签一挂
        # 就是几小时（用户看到的小红书窗口一直弹着）。死锁/残留锁一律照常清扫。
        lock_live = (lock.get("exists") and lock.get("owner_alive") is not False
                     and not lock.get("stale"))
        if lock_live:
            tabs["pages"] = len(tab_sweeper.list_pages())
            tabs["skipped"] = True
        else:
            tabs["pages"] = len(tab_sweeper.list_pages())
            tabs["closed"] = tab_sweeper.close_stray()
        # 停采平台的残页无条件关（2026-10-22）：这批平台不会再被采集用到，
        # 留着只会随 Chrome 重启反复还原，表现成「已停采却还弹窗」。
        _off = platform_switch.disabled()
        if _off:
            tabs["closed_disabled"] = tab_sweeper.close_for_platforms(_off)
    except Exception:
        pass
    # 告警去重（2026-08-28 用户确认）：--send 时同指纹窗口内不重发；恢复时发一次。
    # 2026-08-31 优化：去重改走稳定指纹（_fingerprint 抹平动态数值），
    # 且 xhs 会话/登录类告警用 12h 长窗口，避免"每 3h 一封"垃圾邮件。
    # --send=False 返回 send_alerts=None（调试/打印按原始告警处理）。
    info = {"db": s, "lock": lock, "vllm": vllm, "crawl_logs": fresh, "cdp": cdp,
            "trendradar": tr, "fresh_posts": fp, "analysis": asg, "events": evs,
            "channels": chh, "comment_sample": cms, "tabs": tabs, "zero_yield": zy,
            "site": site, "weekly": wkr, "tmp_residue": tpr, "xhs_keepalive": kas,
            "final_report": frs, "missed_days": mds, "traffic": trf}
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
    _trf = info.get("traffic") or {}
    cdp = info.get("cdp", {})
    tr = info.get("trendradar", {})
    fp = info.get("fresh_posts", {})
    asg = info.get("analysis", {})
    evs = info.get("events", {})
    chh = info.get("channels", {})
    cms = info.get("comment_sample", {})
    site = info.get("site", {})
    # 符号一律 ASCII/GBK 可编码：health_check 由计划任务在 GBK 控制台跑，
    # gbk_guard 的 errors="replace" 会把 ✅/❌/⚠ 变成 "?"（日志与告警邮件里全是乱码）。
    cdp_txt = ("CDP 真实 Chrome [在线]" if cdp.get("enabled") and cdp.get("alive")
               else ("CDP Chrome [离线] 未运行（端口 " + str(cdp.get("port")) + "）" if cdp.get("enabled")
                     else "CDP 关闭（标准 Playwright）"))
    lock_txt = ('无' if not lock['exists'] else
                f"存在 {lock['age_h']}h（{lock['content']}）"
                + (' [主人进程已退出→死锁，下批次自动覆盖]' if lock.get('owner_alive') is False else ''))
    if tr.get("age_h") is None:
        tr_txt = "[无产物]"
    else:
        tr_txt = (f"{tr['latest']}（{tr['age_h']}h 前"
                  + ("，[停摆]" if tr["age_h"] > TR_STALE_HOURS else "，[在线]") + "）")
    # 官媒直采（2026-12-03）：从未运行 / 全源失败 / 停摆 三态分开说，
    # 否则「0 条」既可能是没采、也可能是站点全挂，读报告的人分辨不出来。
    if not site.get("last_run"):
        site_txt = "[从未运行]（run_log 无 site_collect 记录）"
    else:
        _st_ok = str(site.get("last_ok") or "")[:16].replace("T", " ")
        _st_age = site.get("age_h")
        site_txt = (f"最近成功 {_st_ok or '无'}（{_st_age if _st_age is not None else '?'}h 前"
                    + ("，[全源失败]" if site.get("failed") else
                       ("，[停摆]" if (_st_age or 0) > SITE_STALE_HOURS else "，[在线]"))
                    + "）")
    # 日报终版（2026-12-03）：快报是快照，终版才是留档口径，断更必须告警。
    _fr = info.get("final_report", {})
    if _fr.get("age_h") is None:
        fin_txt = "[从未产出]（reports/*-舆情日报.md 不存在、run_log 无 report_final）"
    else:
        fin_txt = (f"{_fr.get('file') or _fr.get('last_run') or ''}（{_fr['age_h']}h 前"
                   + ("，[停摆]" if _fr["age_h"] > FINAL_STALE_HOURS else "，[在线]") + "）")
    # 每周复盘（2026-12-03）：产物与台账取较新者；>9 天判停摆。
    wkr = info.get("weekly", {})
    if wkr.get("age_h") is None:
        wk_txt = "[从未产出]"
    else:
        _wk_when = (str(wkr.get("last_run") or "")[:16].replace("T", " ")
                    or (wkr.get("file") or ""))
        wk_txt = (f"{_wk_when}（{wkr['age_h'] / 24:.1f} 天前"
                  + ("，[停摆]" if wkr["age_h"] > WEEKLY_STALE_HOURS else "，[在线]") + "）")
    # 临时目录残留（2026-12-03）：删不掉，只能看体积；主要为让「只涨不跌」可见
    _t = info.get("tmp_residue") or {}
    _t_over = (_t.get("mb", 0) >= TMP_RESIDUE_MB or _t.get("files", 0) >= TMP_RESIDUE_FILES)
    # 按日缺口（2026-12-03）：关机漏跑这类「整晚没有记录」的情况
    _md = info.get("missed_days") or {}
    if _md.get("unknown"):
        mis_txt = "[无法判定]（run_log 不可读）"
    elif _md.get("missing"):
        mis_txt = f"缺 {len(_md['missing'])} 天：{'、'.join(_md['missing'])}，[缺跑]"
    else:
        mis_txt = f"近 {_md.get('checked', 0)} 天无缺口，[正常]"
    tmp_txt = (f"- 临时目录: .tmp {_t.get('files', 0)} 个 / {_t.get('mb', 0):.1f} MB"
               + ("，[超阈值]" if _t_over else "（本机 Python 删不掉，到阈值才告警）"))
    _k = info.get("xhs_keepalive") or {}
    if _k.get("state") is None:
        kas_txt = "[无状态] logs/xhs_alert.txt 缺失或旧格式（计划任务 ai-sentiment-xhs-keepalive 未跑过）"
    else:
        kas_txt = (f"状态={_k['state']} {str(_k.get('ts') or '')[:16]}"
                   + ("，[需扫码]" if _k["state"] == "alert" else "，[正常]"))
    # 风控熔断近况（B.1）：有 trip 就展示，即便已在去重窗口内不再重复发信
    try:
        import risk_control as _rc
        _trips = _rc.breaker().recent_trips()
        _win_h = int(_rc.section("observe").get("breaker_alert_hours", 12))
        trip_txt = ("、".join(f"{t['platform']}/{t['phase']} {t['at'][11:16]} "
                              f"`{t['marker']}` 弃{t['skipped_chunks']}片" for t in _trips)
                    if _trips else "无")
    except Exception:  # noqa: BLE001
        _win_h, trip_txt = 12, "不可读"
    L = ["# ai-sentiment 健康检查", "",
         f"生成 {datetime.now():%Y-%m-%d %H:%M:%S}",
         f"- DB: posts {s['posts']} / comments {s['comments']} / analyses {s['analyses']} "
         f"/ warnings {s['warnings']} / **积压 {s['backlog']}**",
         f"- vLLM: {'[就绪]' if info['vllm'] else '[不可达]'}",
         f"- 锁: {lock_txt}",
         f"- CDP: {cdp_txt}",
         f"- TrendRadar: {tr_txt}",
         f"- 官媒直采: {site_txt}",
         f"- 每周复盘: {wk_txt}",
         f"- 日报终版: {fin_txt}",
         f"- 晚间缺口: {mis_txt}",
         "- 手机流量: " + ("[无记录]" if not (_trf.get("available") and _trf.get("phone_ok")) else
                          f"今日 {_trf['today_mb']:.0f} MB，近 {_trf['days']} 天 "
                          f"{_trf['week_mb'] / 1024:.2f} GB（日均 {_trf['avg_mb']:.0f} MB）"
                          + ("，[超阈值]" if (_trf["today_mb"] >= TRAFFIC_DAY_WARN_MB
                                              or _trf["week_mb"] >= TRAFFIC_7D_WARN_MB)
                             else "，[正常]")),
         "- 采集总流量: " + ("[无记录]" if not _trf.get("available") else
                          f"今日 {_trf.get('today_total_mb', 0):.0f} MB，近 {_trf['days']} 天 "
                          f"{_trf.get('week_total_mb', 0) / 1024:.2f} GB"
                          "（所有网卡合计，办公宽带不计费）"),
         tmp_txt,
         f"- xhs 保活: {kas_txt}",
         f"- 新帖新鲜度: " + ("[无数据]" if fp.get("age_h") is None else
                              f"最新 {str(fp.get('newest'))[:16]}（{fp['age_h']}h 前"
                              + ("，[零产出]" if fp["age_h"] > FRESH_POST_STALE_HOURS
                                 else "，[在线]") + f"），近 24h 新增 {fp.get('recent_24h', 0)} 帖"),
         f"- 分析产出: 近 {ANALYSIS_STALL_HOURS:g}h 新增 {asg.get('recent', 0)} 条"
         f"（最近 {(str(asg.get('last'))[:16].replace('T', ' ') if asg.get('last') else '无')}"
         f"，待分析属地帖 {asg.get('queue', 0)} 条"
         + ("，[断供]" if (info["vllm"] and asg.get("recent") == 0
                           and asg.get("queue", 0) >= ANALYSIS_STALL_MIN_QUEUE) else "")
         + f"，失败台账 {asg.get('fails', 0)} 条）",
         f"- 事件归组: " + ("[无产物]" if not evs.get("exists") else
              (f"分片 {evs['chunks'] - evs['failed']}/{evs['chunks']} 成功"
               + ("，[全失败]" if evs["failed"] >= evs["chunks"] else "")
               + f"，事件 {evs['events']} 个"
               + (f"，产物 {evs['age_h']}h 前" if evs.get("age_h") is not None else ""))),
         (f"- 采集质量: 近 {chh.get('window_h', 24)}h 定向命中率 "
          + (f"{chh['local_hit_rate']:.0%}" if chh.get("local_hit_rate") is not None else "[无样本]")
          + (f"（本地定向词 {chh.get('local_posts', 0)} 帖"
             f"→属地 {chh.get('local', {}).get('local', 0)}）" if chh.get("local_posts") else "")
          + (f"，[低于阈值 {CHANNEL_HIT_MIN:.0%}]"
             if (chh.get("local_hit_rate") is not None
                 and chh.get("local_posts", 0) >= CHANNEL_HIT_MIN_SAMPLE
                 and chh["local_hit_rate"] < CHANNEL_HIT_MIN) else "")
          + f"；通用词 {chh.get('generic_posts', 0)} 帖（不计入比率）"),
         (f"- 评论抽样: 已判 {cms.get('judged', 0)}/{cms.get('total', 0)} 条"
          f"（覆盖 {cms.get('cover', 0):.1%}）"
          + f"，近 24h {cms.get('recent_24h', 0)} 条"
          + (f"，最近 {str(cms['last'])[:16].replace('T', ' ') if cms.get('last') else '无'}"
             if cms.get("judged") else "，[未开始]")
          + ("，[停摆]" if (cms.get("judged") and cms.get("recent_24h") == 0) else "")),
         f"- 采集日志新鲜度(h): " + " | ".join(
             f"{k}={'-' if v is None else v}h"
             + ("(0帖/48h)" if k in (info.get("zero_yield") or {}) else "")
             for k, v in info["crawl_logs"].items())
         + (f"\n- 平台零产出: " + "、".join(
             f"{k}（{('标记 ' + v['marker']) if v.get('marker') else '无熔断标记'}）"
             for k, v in (info.get("zero_yield") or {}).items())
            + " —— 批次在跑但 0 帖入库，报告里恒为「0 新增」"
            if info.get("zero_yield") else "")
         + (f"\n- 平台开关: 停采 {'、'.join(sorted(platform_switch.disabled()))}"
            f"（config/platforms.yaml，删掉该行即恢复）" if platform_switch.disabled() else ""),
         f"- CDP 标签: 清理 {info.get('tabs', {}).get('closed', 0)} 个残留平台标签"
         f"（原 {info.get('tabs', {}).get('pages', 0)} 个页面；残留标签会在后台自动播视频烧流量）"
         + (f"，其中停采平台 {info.get('tabs', {}).get('closed_disabled', 0)} 个"
            if info.get("tabs", {}).get("closed_disabled") else ""),
         f"- 风控熔断(近 {_win_h}h): {trip_txt}",
         f"- run_log 末条: {s['last_run'][1]} {s['last_run'][0]}", ""]
    if alerts:
        L += ["## [告警]", ""] + [f"- {a}" for a in alerts]
    else:
        L += ["## [正常] 全部检查通过"]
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
        conn.execute("DELETE FROM state WHERE key IN "
                     "('health_last_alerts','health_last_recovery','health_last_sent')")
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
                      f"去重窗口：常规 {ALERT_DEDUP_HOURS:g}h / xhs 会话 "
                      f"{XHS_ALERT_DEDUP_HOURS:g}h / 熔断对齐 trip 展示窗口）")
            else:
                print(f"[health] 异常均在去重窗口内（常规 {ALERT_DEDUP_HOURS:g}h / "
                      f"xhs 会话 {XHS_ALERT_DEDUP_HOURS:g}h），本轮不发信")
        return 1
    # 无异常分支（2026-12-03 修）：原代码 `return 1` 写在 print(md) 之前，
    # 健康时反而静默退出 1 —— 计划任务看到的是失败，日志里一个字都没有。
    if not args.quiet:
        print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
