"""舆情报告生成与推送（20:30 快报 / 次日 07:00 终版）。

用法:
  python pipeline/report.py                  # 生成当日《舆情快报》（滚动 24.5h）并推送
  python pipeline/report.py --no-send        # 只生成不推送
  python pipeline/report.py --date 2026-08-24
  python pipeline/report.py --window day     # 生成昨日《舆情日报（终版）》（完整自然日）

统计口径（2026-12-03 窗口四层改造）:
  - 快报（`--window rolling`，默认）：窗口 [前一日 20:00, 当日 20:30]，是「截至 20:30
    已知」的快照。报头强制标注数据成熟度：已入库量 / 分析覆盖 / 按近 3 期同口径回填
    倍率估算的最终量，杜绝把快照读成全天定论。
  - 终版（`--window day`）：窗口 [当日 00:00, 当日 24:00]，次日 00:00 全量批回填后渲染，
    是留档与汇报的权威口径；报头标数据覆盖率（分析/评论）。


分析闸（2026-10-27 新增）: 窗口内属地帖的分析覆盖率低于 ANALYSIS_MIN_COVER 时，
报告进入「分析链异常」模式——第二节不再输出「无负面 ✅」，风险列显示「未判」，
概览与研判段给出红色提示。动机：10-24~10-26 分析链 404 断供三天，晚报仍输出
「窗口内无太原属地负面事件 ✅」，把「不知道」显示成「没问题」。

报告结构: 概览 / 情感分布 / 负面预警（只收 负面∧属地事件；负面但事件主体非太原本地
          → 降级为「关注事件」子节，2026-08-31 文燕帖事故修复）/
          热点事件 TOP5（事件与独立帖按总热度混排）/ 网友观点与风险研判（LLM）
          2026-09 B 改造：概览含「同城热搜对照」表；帖/事件命中同城热搜话题
          （hot_topics 表，weibo_city_hot 落库）→ 综合热度 +热榜加权（Top10 +100/其余 +50）
事件维度数据源: data/events.json（events.py 同窗口产物）；文件缺失/过旧/为空时
          负面预警与热点事件自动降级为逐帖展示（旧口径），晚报绝不阻断。
属地判定: is_shudi_text（正文证据，媒体署名/话题标签已降档）+
          analyses.is_local_issue（LLM 判定事件主体发生地；NULL=未判定按属地保留，
          回填: analyze.py --backfill-local）。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from db import get_conn, log_run, hot_crawl_seen  # noqa: E402
from crawl_common import (is_shudi_text, classify_hot_topic,  # noqa: E402  (属地判定与批次简报共用一套口径)
                          channel_stats, CHANNEL_LOCAL, CHANNEL_MEDIA,
                          CHANNEL_PAIRED, CHANNEL_GENERIC)
import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)
import owner_norm       # noqa: E402  (主体「实体+角色」归一，2026-12-11 与月报共用)
try:
    from event_lifecycle import dedup_heat as _dedup_heat, uniq_count as _uniq_count  # noqa: E402
except ImportError:     # 以包方式导入时
    from .event_lifecycle import dedup_heat as _dedup_heat, uniq_count as _uniq_count  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "reports"
PLATFORM_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音", "tt": "今日头条",
                 "site": "官媒网站", "bili": "B站", "zhihu": "知乎",
                 "ks": "快手", "tieba": "贴吧"}
EMOJI = {"pos": "🟢", "neg": "🔴", "neu": "⚪"}
EVENTS_FILE = ROOT / "data" / "events.json"
EVENTS_FRESH_HOURS = 8.0  # events.json 生成时间距今超过该小时数视为不可用
# events.json 的 window_start 与报告窗口起点的允许偏差（秒，2026-12-01）。
# run_daily 在 20:30 前起跑，$ws 固定「前一日 20:00」；report 侧 w_start 同为
# day_start-4h，正常应为 0 差。留 90 分钟容差只为兜住手工补跑/时钟漂移，
# 再大就可能把跨期产物当可用（2026-10-27 事故①），故不给更大值。
EVENTS_WINDOW_TOL_S = 90 * 60

# 负面预警逐帖清单的最低展示热度：热度 0/1（近零互动）视为噪音，不进报告。
# 多帖归组的“事件”不受此阈值限制——多帖共指同一事件本身即是信号（如暴雨预警 8 帖）。
WARN_MIN_HEAT = 30   # 单帖负面入榜门槛（2026-12-08 由 2 提到 30）：2 分的门槛等于不设，
# 近 14 天负面榜 76% 是 1 帖、热度 2~13 的抖音单条，把「今日 8 个负面事件」撑成假警报。
# 风险=高 或 命中同城热搜的单帖不受此限（宁可多列，不能漏掉真事）。
WARN_MAX_UNGROUPED = 3   # 未归组负面单帖最多展示条数（原 10，同样为了不让单帖占满榜单）

# 报告层的「同一件事」合并，两条事件日期相隔超过这个天数就不并（2026-12-09）。
# 气象通稿模板化，摘要字符二元组很容易过 0.30；不设日期闸门会把 10-26 和 11-04
# 两场大风并成一张卡。7 天取的是「同一轮报道周期」，跨周的同名事件是复发不是并发。
STORY_GAP_DAYS = 7

# 官媒直采（platform='site'）停摆判定阈值（2026-12-03）。计划任务每 2 小时一轮，
# 超过该小时数既没有成功运行、也没有新稿入库，即判「没在采」。
# 起因：任务 ai-sentiment-site 自 2026-11-06 起从未注册成功，报告连续四周把
# 「没采集」渲染成「央媒涉晋稿 0 条 / 无涉太原稿件」——读者会读成「央媒没报道」。
SITE_STALE_HOURS = 26.0

# 分析闸（2026-10-27）：窗口内属地帖的分析覆盖率下限。低于此值说明分析链没跑通
# （vLLM 未就绪 / 模型 id 失配 / analyze 失败），此时「负面事件 0 条」是缺数据而不是
# 没有风险，报告必须显式降级，不得输出「无负面 ✅」。
ANALYSIS_MIN_COVER = 0.80

# 报道加权：事件每多一篇帖子/报道，综合热度 +REPORT_WEIGHT。
# 综合热度 = 互动（点赞+评论+转发）+ (事件帖数-1)×REPORT_WEIGHT；
# 互动多与报道多都计入热度；单帖（帖数=1）不加权。可调，默认 50。
REPORT_WEIGHT = 50

# 事件详情块附高赞评论原文（2026-10-23）：评论此前只在幕后给 LLM 当分析输入，
# 报告里只剩概览一行计数；现在每个事件详情块附 EVENT_CMS_LIMIT 条高赞评论原文，
# 让评论区声音在报告里可见。EVENT_CM_MIN_LEN：过短评论（纯表情/附和类）不展示。
EVENT_CMS_LIMIT = 3
EVENT_CM_MIN_LEN = 4
# 页面载荷（_ev_json）比 markdown 给更多评论：md 详情块只排 3 条保版面，
# 页面事件卡可以折叠展开，给 10 条供「展开更多评论」。0 则退回与 md 同量。
EVENT_CMS_WEB_LIMIT = 10
# 纯表情评论过滤：剥掉 [xx] 表情标签后没有实质文字（<2 字符）的不展示，
# 如「[赞][赞][赞]」「[捂脸]」这类。
_EMOJI_TAG_RE = re.compile(r"\[[^\[\]]{1,8}\]")

# 热榜加权（2026-09 B 改造）：帖/事件命中「太原同城热搜」（hot_topics 表，
# weibo_city_hot 快照落库）时给综合热度加档。平台热度值（千级量纲）与互动数
# （个位~百级）不混算，只按榜位加档：Top10 +HOT_BONUS_TOP10，其余 +HOT_BONUS_REST。
HOT_BONUS_TOP10 = 100
HOT_BONUS_REST = 50
# 单帖事件下限（2026-11-06）：多帖归组要求 ≥2 帖，单条高热孤帖此前被整条丢弃
# （2026-11-05「太原学校招聘薪酬为0」只有 1 帖，事件区看不到）。互动热度 ≥ 1 万
# 的孤帖按「单帖」进事件/热点区，避免单源突发热点静默消失。
SINGLE_HOT_MIN = 10000
HOT_CITY = "太原"
CONTENT_MATCH_MIN_LEN = 4  # 话题词≥4字才允许按正文 #话题# 命中（防短词误伤）


def _norm_kw(s) -> str:
    """话题词归一：剥 #/＃ 与空白（posts.keyword 与 hot_topics.keyword 同形态对齐）。"""
    return str(s or "").strip().strip("#＃").strip()


def load_hot_signals(conn, ws: str, we: str) -> dict[str, dict]:
    """取统计窗口内的同城热搜榜信号：{话题词: {keyword,topic,rank,heat,snaps}}。

    同一话题多次快照取「最优榜位 MIN(rank) + 最高热度 MAX(heat)」——
    反映该话题在窗口内到过的最热程度。表缺失/无数据返回 {}（热榜维度优雅降级）。

    2026-11-06：排除 source='抖音热榜'（douyin_city_hot 落库的全国榜过滤话题）。
    抖音话题只参与热榜转采（hot_crawl），不参与晚报热榜加权/事件并入——
    全国榜词量纲与微博同城榜不同，且微博/抖音双源同事件会重复加权。
    """
    try:
        rows = conn.execute(
            """SELECT keyword, MAX(topic) AS topic, MIN(rank_no) AS rank,
                      MAX(heat) AS heat, COUNT(*) AS snaps
                 FROM hot_topics
                WHERE city = ? AND fetched_at >= ? AND fetched_at <= ?
                  AND (source IS NULL OR source != '抖音热榜')
                GROUP BY keyword""",
            (HOT_CITY, ws, we)).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[str, dict] = {}
    for r in rows:
        kw = _norm_kw(r["keyword"])
        if kw:
            out[kw] = {"keyword": kw, "topic": r["topic"] or f"#{kw}#",
                       "rank": r["rank"] or 999, "heat": r["heat"] or 0,
                       "snaps": r["snaps"]}
    return out


def load_hot_board_latest(conn, ws: str, we: str) -> tuple[str, list[dict]]:
    """统计窗口内「最新一次」同城热搜榜单快照（微博·太原），按榜位升序。

    对照表以最新快照为准 → 榜位天然唯一；跨快照聚合（MIN rank/MAX heat）仅用于
    load_hot_signals 的热榜加权口径，两口径互补（2026-09-02 修订：修复多快照
    合并展示时同一榜位出现多行的问题）。

    2026-11-06：排除 source='抖音热榜'——本对照表口径是「微博·太原」，
    抖音全国榜过滤话题不进此表（它们经 hot_crawl 转采，见 load_hot_signals 注释）。
    """
    try:
        t = conn.execute(
            "SELECT MAX(fetched_at) AS t FROM hot_topics"
            " WHERE city = ? AND fetched_at >= ? AND fetched_at <= ?"
            " AND (source IS NULL OR source != '抖音热榜')",
            (HOT_CITY, ws, we)).fetchone()["t"]
        if not t:
            return "", []
        rows = conn.execute(
            """SELECT keyword, topic, rank_no, heat, source FROM hot_topics
               WHERE city = ? AND fetched_at = ?
                 AND (source IS NULL OR source != '抖音热榜')
               ORDER BY rank_no""",
            (HOT_CITY, t)).fetchall()
    except sqlite3.OperationalError:
        return "", []
    return t, [dict(r) for r in rows]


# ---- 数据源健康告警（2026-11-06）----
# 微博同城热搜（wb-city）是热榜转采集的唯一话题源；它连续失败时热榜通道静默断供
# （2026-11-05 事件复盘：断供 28h 无任何告警，晚间突发热点无人接住）。
# 状态文件由 weibo_city_hot.refresh 在每次抓取成败时维护，晚报头部显式告知读者。
WB_CITY_STATUS = Path(__file__).resolve().parent.parent / "data" / "hot" / "wb_city_status.json"
WB_CITY_FAIL_ALERT = 3   # 连续失败 ≥3 次（2h 一班 ≈ 6h 断供）→ 晚报告警


def _wb_city_alert() -> list[str]:
    """读 wb_city_status.json，连续失败达阈值 → 返回告警文案行（否则空）。"""
    try:
        st = json.loads(WB_CITY_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    n = int(st.get("fail_streak") or 0)
    if n < WB_CITY_FAIL_ALERT:
        return []
    return [f"🔴 **数据源告警**：微博同城热搜已连续 **{n}** 次抓取失败"
            f"（上次成功 {st.get('last_ok') or '未知'}），热榜转采集通道断供，"
            f"本期热搜榜单为旧榜兜底、可能遗漏近期热点；请检查专用 Chrome 的微博登录态"]


# ---- 采集健康告警（2026-12-07）----
# 动机：出口失效整整两个月（10-19 起 115 次「未检测到手机网卡」，33/97 个增量批次
# 走办公固定 IP）在日报里一个字都看不到；抖音/微博详情两路熔断后正文缺失率升到
# 36%/20%，读者只看到「帖量正常」，不知道为什么事件卡越来越空。
# 这三类问题都发生在采集侧，报告里必须显式告知，否则数据质量退化是无声的。
EGRESS_LOG = Path(__file__).resolve().parent.parent / "logs" / "egress.log"
BREAKER_JSON = Path(__file__).resolve().parent.parent / "logs" / "risk_breaker.json"
_PHASE_CN = {"search": "搜索", "detail": "详情/正文"}
_PLAT_CN = {"wb": "微博", "dy": "抖音", "tt": "头条", "xhs": "小红书", "site": "官媒站",
            "bili": "B站", "zhihu": "知乎", "ks": "快手", "tieba": "贴吧"}


def _egress_fail_count(ws: str, we: str) -> tuple[int, str]:
    """窗口内「未检测到手机网卡」次数与最近一次时间。"""
    try:
        text = EGRESS_LOG.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0, ""
    n, last = 0, ""
    for line in text.splitlines():
        if "未检测到手机网卡" not in line or not line.startswith("["):
            continue
        ts = line[1:20]
        if ws[:16] <= ts <= we[:16]:
            n += 1
            last = ts
    return n, last


def _breaker_alerts(ws: str, we: str) -> list[str]:
    """窗口内发生的熔断（含档位与命中标记），只报有实质影响的两类 phase。"""
    try:
        st = json.loads(BREAKER_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for key, v in st.items():
        ts = str(v.get("last_trip_at") or "")
        if not (ws[:16] <= ts <= we[:16]):
            continue
        plat, _, phase = key.partition(":")
        if phase not in _PHASE_CN:
            continue
        # 2026-12-08：取 trip_log 里这一条熔断的标记。原来读 last_marker，熔断恢复后
        # 会被清成 None，报告就写成「命中 未知」（12-07 那条其实是 timeout）。
        _mk = ""
        for _t in (v.get("trip_log") or []):
            if str(_t.get("ts") or "")[:16] == ts[:16]:
                _mk = str(_t.get("marker") or "")
        _mk = _mk or str(v.get("last_marker") or "")
        out.append(f"{_PLAT_CN.get(plat, plat)}{_PHASE_CN[phase]}采集熔断"
                   f"（{ts[5:16]} 命中 {_mk or '未知'}，"
                   f"该轮后续分片被跳过，正文可能缺失）")
    return out


def _crawl_health_alerts(conn, ws: str, we: str) -> list[str]:
    """采集侧健康：出口、熔断、平台零产出。返回要写进报告头的告警行。"""
    alerts: list[str] = []
    n_eg, last_eg = _egress_fail_count(ws, we)
    if n_eg:
        alerts.append(f"采集出口异常 **{n_eg}** 次（最近 {last_eg[5:16]}）："
                      f"手机网卡未就绪，批次回落到办公固定 IP，账号被风控的概率明显上升")
    alerts += _breaker_alerts(ws, we)
    try:
        # 零产出按「当日 00:00 到此刻」看，不用批次窗口：头条批常在本期窗口收盘后才跑完
        # （12-04 头条 18:17 才入库，用窗口判会误报成零产出）。collected_at 带 'T'，
        # 直接和 'YYYY-MM-DD HH:MM:SS' 比大小会失真，先替换成空格。
        day_lo = f"{ws[:10]} 00:00:00"
        day_hi = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            """SELECT platform, count(*) n FROM posts
                WHERE replace(collected_at,'T',' ') BETWEEN ? AND ? GROUP BY platform""",
            (day_lo, day_hi)).fetchall()
        got = {r["platform"]: int(r["n"] or 0) for r in rows}
    except sqlite3.OperationalError:
        got = {}
    # 全天全平台都没数据 = 任务整体没跑（已在「漏日」告警里覆盖），这里只报「别的平台有、
    # 单个平台空白」这种单通道掉线，避免重复告警。
    # 2026-12-10 修两处：① 平台元组原写死 ("wb","dy","tt")，xhs/site 停摆看不见；
    # ② 原判据 sum(got.values()) > 0 在「全通道同时零产出」时恰好把自己挡住——
    #    最严重的故障反而一条告警都不出。改为先判全零。
    _pfs = _alert_platforms(conn)
    total = sum(got.values())
    if total == 0:
        alerts.append("当日全平台零新增帖（采集可能整体停摆，请立即核查）")
    else:
        dead = [f"{_PLAT_CN.get(p, p)}" for p in _pfs if got.get(p, 0) == 0]
        if dead:
            alerts.append("、".join(dead) + " 当日零新增帖（该通道采集可能未跑或被风控拦截）")
    return alerts


def _alert_platforms(conn=None) -> list[str]:
    """纳入「单通道掉线」告警检查的平台：已知平台减去 config/platforms.yaml 里停采的。

    停采的平台不该再报「零新增」——它本来就该是 0（见 platforms.yaml 顶部说明）。

    2026-12-14 接入 B站/知乎/快手/贴吧：这四个平台需扫码登录，未登录时采集会主动跳过
    （collect_social.crawl 的采前判活）。若把它们无条件纳入告警，用户还没扫码的那几天
    日报会天天报「B站/知乎/快手/贴吧 零新增」，是纯噪音、且无法据以行动。
    故新平台按「曾经产出过数据」才纳入 —— 即只发现「本来在跑、突然掉了」这种真掉线，
    没登录过（库里 0 帖）的平台不报。
    """
    base = ["wb", "dy", "tt", "xhs"]
    newer = ["bili", "zhihu", "ks", "tieba"]
    known = list(base)
    # 新平台仅在「历史上确实有帖」时纳入掉线检查（避免未登录期的假告警）
    try:
        if conn is not None:
            for p in newer:
                row = conn.execute(
                    "SELECT 1 FROM posts WHERE platform=? LIMIT 1", (p,)).fetchone()
                if row:
                    known.append(p)
    except sqlite3.OperationalError:
        pass
    try:
        import platform_switch as _ps
        dis = _ps.disabled()
        return [p for p in known if p not in dis]
    except Exception:  # noqa: BLE001
        return base


def _resurgence_alerts(conn, day: str) -> list[str]:
    """二次发酵：静默 ≥3 天又被炒起来的负面/高风险事件。无命中就不出行，不做空告警。"""
    try:
        from resurgence import detect as _resurge, line as _resurge_line
        hits = _resurge(conn, day, day)
    except Exception as exc:  # noqa: BLE001
        print(f"[report] 二次发酵检测不可用: {type(exc).__name__}: {exc}")
        return []
    return [_resurge_line(h) for h in hits]


def _hot_rise_alerts(conn, day: str) -> tuple[list[str], list[dict]]:
    """热度快速上升：当日声量显著高于自身基线 / 新事件首日骤起，仅负面高风险。

    返回 (文案行, 结构化命中)。检测不可用时降级为空，绝不阻断出报。
    """
    try:
        from hot_rise import detect as _rise_detect, line as _rise_line
        hits = _rise_detect(conn, day)
    except Exception as exc:  # noqa: BLE001
        print(f"[report] 热度快速上升检测不可用: {type(exc).__name__}: {exc}")
        return [], []
    return ([_rise_line(h) for h in hits], hits)


def _post_hot(p, signals: dict) -> dict | None:
    """单帖的热榜命中：采集搜索词就是话题词（T3 直采），或正文带 #话题# 原样标签。"""
    best = None
    kwn = _norm_kw(p["keyword"])
    if kwn and kwn in signals:
        best = signals[kwn]
    content = p["content"] or ""
    for kw, sig in signals.items():
        if best is not None and sig["rank"] >= best["rank"]:
            continue
        if len(kw) >= CONTENT_MATCH_MIN_LEN and f"#{kw}#" in content:
            best = sig
    return best


def _hot_bonus(sig: dict | None) -> int:
    if not sig:
        return 0
    return HOT_BONUS_TOP10 if sig["rank"] <= 10 else HOT_BONUS_REST


def apply_hot(events: list[dict], signals: dict) -> None:
    """给事件挂热榜信号（成员帖取最优榜位），预算 hot_bonus；signals 为空时全置 None。

    2026-10-22：level='out'（域外流量池话题）不参与加权——本地事件不该因
    「河南交通广播」类榜单话题而虚增热度。分档由 classify_hot_topic 预先写入 signal。
    """
    for ev in events:
        best = None
        for p in ev.get("posts", []):
            s = _post_hot(p, signals)
            if not s or s.get("level") == "out":
                continue
            if best is None or s["rank"] < best["rank"]:
                best = s
        ev["hot"] = best
        ev["hot_bonus"] = _hot_bonus(best)


def _heat(p) -> int:
    return (p["liked_count"] or 0) + (p["comment_count"] or 0) + (p["share_count"] or 0)


def _cc(p) -> int:
    """平台侧标称评论数（Row/dict 兼容；缺列按 0）。

    不能用 p.get("comment_count")：报告里的帖子是 sqlite3.Row，没有 .get()。
    """
    try:
        return int(p["comment_count"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _ev_heat(e) -> int:
    """事件综合热度 = 互动热度（e['heat'] 已含）+ 报道加权（(帖数-1)×REPORT_WEIGHT）
    + 热榜加权（hot_bonus，apply_hot 预置；未挂信号按 0 计）。

    报道加权的帖数用去重后的 uniq_count（2026-12-11）：同文搬运不增加报道面，
    否则「一篇通报被转 30 次」会被算成 30 家媒体报道。无该字段时退回 post_count。
    """
    n = e["post_count"]
    try:
        n = e.get("uniq_count") or n
    except AttributeError:
        pass
    return (e["heat"] + max(0, n - 1) * REPORT_WEIGHT
            + e.get("hot_bonus", 0))


def _cm_cell(e) -> str:
    """概览表「评论·负面」列（2026-11-16）：事件累计评论数 + 已判负面占比。
    取 _CM_ANALYSIS（event_comment_stats），无聚合数据显式 '-'。数据缺失时不
    伪装成「无评论」——total 为 0 与未分析是两回事，但表列空间有限，统一 '-'，
    细看走事件块内的「💬 评论区聚合」行。"""
    _ca = _CM_ANALYSIS.get(str(e.get("eid") or ""))
    if not _ca or not _ca.get("total"):
        return "-"
    _ns = _ca.get("neg_share")
    _ns_txt = f"·{round(_ns * 100)}%" if _ns is not None else ""
    return f"{_ca['total']}{_ns_txt}"


def _ts_disp(ts) -> str:
    """发布时间列显示：'08-25 14:23'；只有日期时 '08-25'；缺失 '-'。"""
    if not ts:
        return "-"
    s = str(ts)
    if len(s) >= 16:  # YYYY-MM-DD HH:MM[:SS]
        return f"{s[5:10]} {s[11:16]}"
    if len(s) == 10:  # YYYY-MM-DD
        return s[5:10]
    return s[:16]


def _esc(s) -> str:
    """表格单元格：去掉换行与竖线，防止破坏 Markdown 表格。"""
    return (s or "").replace("\r", " ").replace("\n", " ").replace("|", "∣")


def _same_outlet(media: str, source: str) -> bool:
    """媒体名与信源名是否同一家（用于判断「转XX」）。

    2026-11-06：央媒地方频道的稿件「来源」常写自己的别名——中新网山西写
    「中国新闻网」、人民网山西写「人民网－山西频道」。按字面比较会把这些
    自家稿标成「转载」，读起来像首发在别处。去掉间隔号/破折号/括号后再比。
    """
    _n = lambda x: re.sub(r"[·・\-\s（）()《》—－]", "", x or "")  # noqa: E731
    a, b = _n(media), _n(source)
    return bool(a and b and (a in b or b in a))


def _link(p) -> str:
    return f"[打开]({p['url']})" if p["url"] else "-"


def _event_comments(conn, ev: dict, limit: int = EVENT_CMS_LIMIT) -> list[dict]:
    """事件成员帖的高赞评论原文（跨成员帖聚合，按点赞降序，内容去重）。

    过滤：内容长度 < EVENT_CM_MIN_LEN 的短评（纯表情/"哈哈"类附和）不展示；
    同文重复（多平台搬运同评论）只留第一条。表缺失/无评论返回 []——
    评论维度优雅降级，绝不阻断报告。
    """
    ids = [p["id"] for p in ev.get("posts", [])]
    if not ids:
        return []
    rows: list = []
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        qm = ",".join("?" * len(chunk))
        try:
            rows += conn.execute(
                f"""SELECT c.platform pf, c.content ct, c.liked_count lk, cs.sentiment st
                      FROM comments c
                 LEFT JOIN comment_sentiments cs ON cs.comment_id = c.id
                     WHERE c.post_id IN ({qm})
                       AND length(coalesce(c.content, '')) >= ?
                     ORDER BY c.liked_count DESC LIMIT ?""",
                chunk + [EVENT_CM_MIN_LEN, limit * 4]).fetchall()
        except sqlite3.OperationalError:
            return []
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        txt = re.sub(r"\s+", " ", r["ct"] or "").strip()
        if not txt or txt in seen:
            continue
        bare = _EMOJI_TAG_RE.sub("", txt).strip()
        if len(bare) < 2:  # 剥掉表情标签后没有实质文字 → 纯表情评论，不展示
            continue
        seen.add(txt)
        st = str(r["st"] or "").lower()
        out.append({"platform": r["pf"], "content": txt,
                    "liked_count": r["lk"] or 0,
                    "sentiment": st if st in ("pos", "neg", "neu") else None})
        if len(out) >= limit:
            break
    return out


def _comment_sample(conn, ids: list[str]) -> dict:
    """窗口内属地帖的评论抽样统计（P2-2）。

    三种样本来源分开算，绝不合并：
      ride = analyze.py 搭车判的 top8 高赞评论（2026-10-23 起，历史样本）
      hot  = comment_analyze.py 抽的高赞档
      rand = comment_analyze.py 抽的随机档（尾部情绪）
    为什么必须分开：高赞位被「支持」「点赞」这类零成本附和占满（点赞机制的选择效应），
    合并平均会把偏倚抹平，得到一个「看起来平稳」的假结论——而这个偏差方向正好是
    往「没事」错，是最危险的一侧。分开报 + 差异超过阈值时显式提示，才是可用的口径。
    """
    out = {"total": 0, "judged": 0, "cover": 0.0,
           "by_kind": {}, "asks": [], "hot_neg": None, "rand_neg": None, "gap_pp": None}
    if not ids:
        return out
    dist: dict[str, dict[str, int]] = {}
    ask: dict[str, int] = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        qm = ",".join("?" * len(chunk))
        out["total"] += conn.execute(
            f"SELECT COUNT(*) c FROM comments WHERE post_id IN ({qm})", chunk).fetchone()["c"]
        for row in conn.execute(
                f"""SELECT COALESCE(cs.sample_kind,'ride') k, cs.sentiment s, COUNT(*) c
                      FROM comments c JOIN comment_sentiments cs ON cs.comment_id = c.id
                     WHERE c.post_id IN ({qm}) GROUP BY k, s""", chunk):
            # 2026-12-10 修：这里是按 400 帖分片累加的，写 `=` 会让后一片覆盖前一片，
            # 最终 by_kind 只剩最后一片的数字。12-09 有 504 个属地帖（两片），
            # 「已判情感 37 条 / 覆盖 1%」就是这么来的（真实 3923 条 / 81.4%）：
            # 后一片 104 帖只有 18 条判定，把前一片 400 帖的 3905 条盖掉了。
            _d = dist.setdefault(row["k"], {})
            _d[row["s"]] = _d.get(row["s"], 0) + row["c"]
        for row in conn.execute(
                f"""SELECT cs.points p, COUNT(*) c
                      FROM comments c JOIN comment_sentiments cs ON cs.comment_id = c.id
                     WHERE c.post_id IN ({qm}) AND cs.sentiment = 'neg'
                       AND length(coalesce(cs.points,'')) >= 3
                     GROUP BY cs.points ORDER BY c DESC LIMIT 30""", chunk):
            ask[row["p"]] = ask.get(row["p"], 0) + row["c"]
    out["by_kind"] = dist
    out["judged"] = sum(sum(v.values()) for v in dist.values())
    out["cover"] = (out["judged"] / out["total"]) if out["total"] else 0.0
    out["asks"] = sorted(ask.items(), key=lambda kv: (-kv[1], kv[0]))[:5]

    def neg_rate(kind: str) -> float | None:
        d = dist.get(kind) or {}
        n = sum(d.values())
        return (d.get("neg", 0) / n) if n >= 5 else None   # 样本 <5 不给率（噪声）

    out["hot_neg"] = neg_rate("hot")
    out["rand_neg"] = neg_rate("rand")
    if out["hot_neg"] is not None and out["rand_neg"] is not None:
        out["gap_pp"] = round((out["rand_neg"] - out["hot_neg"]) * 100)
    return out


_ALIAS_CACHE: dict = {"conn": None, "alias": {}}


def _owner_aliases(conn) -> dict:
    """owner_alias 只读一次（日报一天要算上百个事件，逐次查表没必要）。"""
    if _ALIAS_CACHE["conn"] is not conn:
        _ALIAS_CACHE["conn"] = conn
        _ALIAS_CACHE["alias"] = owner_norm.load_aliases(conn)
    return _ALIAS_CACHE["alias"]


def _owner_label(conn, raw: str | None) -> str | None:
    """原始 owner 文本 → 日报里显示的主体名（实体·角色，无角色则只写实体）。

    日报和月报必须同一套口径（2026-12-11）：不归一的话，同一件事日报报「豪生国际公寓」、
    月报报「豪生国际公寓（管理方）」，对外两套数字，客户第一句就问哪个是真的。
    日报这里给「实体·角色」，比月报的括号写法短，表格放得下。
    """
    s = str(raw or "").strip()
    if not s:
        return None
    pairs = owner_norm.normalize_owner(s, _owner_aliases(conn))
    if not pairs:
        return s[:30]
    ent, role = pairs[0]
    return f"{ent}·{owner_norm.role_label(role)}" if owner_norm.role_label(role) else ent[:30]


def _owner_vote(conn, post_ids, llm_owner=None) -> str | None:
    """责任主体（2026-10-27 P2-3）：成员帖 analyses.owner 多数票（实证），
    LLM 归组给的事件级 owner 兜底。报告实时算而非读 events.owner 快照——
    新帖入组后票数即时生效，不存在「产物过期主体过旧」的问题。

    2026-12-11：出参统一过 owner_norm，同一实体的 42 种写法在日报里也只剩一行。"""
    ids = [str(p) for p in (post_ids or [])][:300]
    if not ids:
        return _owner_label(conn, llm_owner) or (str(llm_owner or "").strip()[:30] or None)
    qm = ",".join("?" * len(ids))
    try:
        rows = conn.execute(
            f"""SELECT a.owner o, count(*) n FROM analyses a
                 WHERE a.post_id IN ({qm})
                   AND a.owner IS NOT NULL AND TRIM(a.owner) != ''
                 GROUP BY a.owner ORDER BY n DESC, o LIMIT 1""", ids).fetchall()
    except sqlite3.OperationalError:      # owner 列未迁移（老库）→ 静默降级
        return str(llm_owner or "").strip()[:30] or None
    if rows:
        return _owner_label(conn, rows[0]["o"]) or (str(rows[0]["o"]).strip()[:30])
    return _owner_label(conn, llm_owner) or (str(llm_owner or "").strip()[:30] or None)


def _load_events(conn, day: str, now: datetime, posts_by_id: dict,
                 ws: str | None = None,
                 ev_posts_by_id: dict | None = None) -> tuple[bool, list[dict]]:
    """读 data/events.json（events.py 同窗口产物）做新鲜度与口径校验。

    返回 (ok, events)：
    - ok=False：文件缺失 / 解析失败 / 生成时间距今超过 EVENTS_FRESH_HOURS
      / 窗口起点与报告窗口不一致 → 调用方按逐帖降级展示，晚报绝不阻断；
    - events：成员帖限定本窗口内且 ≥2 帖才保留，数值字段（热度/平台/时间）
      全部用 DB 实测重算，按总热度降序。

    事件级属地继承（2026-11-09）：events.py 的归组候选不筛属地（LLM 看内容归组），
    产物成员可能含「正文无属地词」的帖（如转载/外地网友评本地事件）。旧实现用
    posts_by_id（仅属地）过滤成员 → 这类帖被静默剔除、事件帖数虚低（11-06 实测
    跟岗教师事件 47 帖只显示 41 帖口径）。现改为：**事件含 ≥1 属地成员 → 全成员
    保留（继承事件属地）；全非属地成员的事件 → 整条丢弃**（2026-10-22 防「中国
    闪身步」类全国热帖混入的口径不变）。posts_by_id 仍传属地集，用于验收与统计；
    ev_posts_by_id 传全窗口帖集（含非属地），作成员来源。
    """
    try:
        data = json.loads(EVENTS_FILE.read_text(encoding="utf-8"))
        gen = datetime.fromisoformat(data["generated_at"])
        if (now - gen).total_seconds() > EVENTS_FRESH_HOURS * 3600:
            return False, []
        # 窗口一致性（2026-10-27 立规；2026-12-01 P0 放宽为容差）：
        # 事故①：手工按「10-26 00:00」重跑 events.py 覆盖产物后生成 10-27 晚报，
        # 成员帖全在报告窗口外 → 多帖归组静默归零。故起点必须基本一致。
        # 事故②（宠物狗事件核查发现）：report 窗口终点从 20:00 改到 20:30 后，
        # run_daily 产出的 window_start 与 report 计算值只差半小时以内，旧的全等比较
        # （[:19] 精确到秒）会把可用产物判死、退回实时归组。改为：起点相差 ≤ 容差
        # 视为一致（成员帖仍会被 ev_posts_by_id 过滤，不会串期）。
        fws = str(data.get("window_start") or "")
        if ws and fws:
            try:
                _d = abs((datetime.fromisoformat(fws[:19])
                          - datetime.fromisoformat(ws[:19])).total_seconds())
            except ValueError:
                _d = 1e9
            if _d > EVENTS_WINDOW_TOL_S:
                print(f"[report] events.json 窗口 {fws[:16]} 与报告窗口 {ws[:16]} 不一致"
                      f"（差 {_d/60:.0f} 分），视为不可用（改用实时归组）")
                return False, []
        # 分片全失败 = 产物无效（2026-10-27）：10-26 事件归组 4/4 分片失败后产物
        # 「文件很新但 events=[]」，旧校验只看过期时间，报告照常把它当
        # 「今天没有多帖事件」展示。全失败时按不可用处理 → 走实时归组/逐帖降级，
        # 并在 events_source 里显式标注，避免静默假 0。
        chunks = int(data.get("chunks") or 0)
        failed = int(data.get("failed_chunks") or 0)
        if chunks and failed >= chunks:
            print(f"[report] events.json 分片全失败（{failed}/{chunks}），视为不可用")
            return False, []
    except Exception:
        return False, []
    evp = ev_posts_by_id if ev_posts_by_id is not None else posts_by_id
    out = []
    for ev in data.get("events", []):
        members_all = [evp[i] for i in ev.get("post_ids", []) if i in evp]
        # 事件级属地验收：至少 1 条属地成员（事件发生地已确认）→ 非属地成员随事件保留；
        # 全非属地 → 放弃该事件（外地事件不进太原晚报，2026-10-22 口径）
        members_loc = [m for m in members_all if m["id"] in posts_by_id]
        members = members_all if members_loc else members_loc
        if not members:
            continue
        out.append({
            "name": str(ev.get("name") or "未命名事件")[:30],
            "eid": ev.get("eid"),   # 保留产物自带 eid，供下游 scope 兜底闸使用（2026-12-17）
            "sentiment": str(ev.get("sentiment") or ""),
            "risk": str(ev.get("risk") or ""),
            "summary": str(ev.get("summary") or ""),
            "suggestion": str(ev.get("suggestion") or ""),
            "owner": ev.get("owner"),
            "owner": _owner_vote(conn, [m["id"] for m in members], ev.get("owner")),
            "heat": _dedup_heat(members),
            "post_count": len(members),
            "uniq_count": _uniq_count(members),
            "inherited_n": len(members_all) - len(members_loc),
            "platforms": "·".join(sorted({PLATFORM_NAME.get(m["platform"], m["platform"])
                                          for m in members})),
            "first_ts": min(str(m["published_at"] or "") for m in members),
            "posts": members,
        })
    # 单帖事件的去留（2026-10-27）：普通归组要求 ≥2 帖（单帖不成事件）；但已在事件台账
    # 登记的持续事件，本期只来了 1 帖也照样是「这件事今天有动静」，不能因为帖少就整条
    # 消失——那正是「热点莫名断档」的成因之一。故先标注台账再判：有 eid 的保留。
    try:
        from event_lifecycle import annotate as _lc_annotate
        _lc_annotate(conn, day, out)
        _apply_stable_name(out)
    except Exception as exc:  # noqa: BLE001 —— 台账不可用则退回旧规则
        print(f"[report] 事件台账标注不可用（按 ≥2 帖过滤）: {type(exc).__name__}: {exc}")
    # 属地兜底闸（2026-12-17，事件 822「太原小区火灾疑云」）：上面的属地验收只看
    # 「≥1 条属地成员帖」，剧情帖靠 2 条看房帖的 is_local=1 混了进来；annotate 又用
    # as_of()（默认已滤 scope=0），查不到该事件就不标 eid，于是整条仍留在晚报纸面。
    # 这里直接按产物自带 / 标注后的 eid 查库里 scope，命中 0 即剔——三条来路
    # （events.json、实时归组、单帖补入）统一覆盖，不依赖成员帖属地占比。
    try:
        _kept = []
        _nonlocal = []
        for _e in out:
            _eid = _e.get("eid")
            if _eid and conn.execute(
                    "SELECT 1 FROM events WHERE id=? AND COALESCE(scope,-1)=0",
                    (_eid,)).fetchone():
                _nonlocal.append(_e.get("name") or "")
            else:
                _kept.append(_e)
        if _nonlocal:
            out = _kept
            print(f"[report] 属地兜底闸：剔除 {len(_nonlocal)} 个非属地事件 → "
                  f"{'、'.join(n[:14] for n in _nonlocal[:5])}")
    except sqlite3.Error:
        pass    # scope 列缺失（老库）时不影响出报
    out = [e for e in out if e["post_count"] >= 2 or e.get("eid")
           or e["heat"] >= SINGLE_HOT_MIN]
    out.sort(key=lambda x: x["heat"], reverse=True)
    return True, out


def _life_cell(e: dict) -> str:
    """「持续」列：新增 / 第N天 / -（无台账记录，如单帖、热搜话题）。"""
    if not e.get("eid"):
        return "-"
    if e.get("is_new"):
        return "新增"
    d = int(e.get("day_index") or 1)
    if d <= 1:
        return "新增"
    return f"第{d}天"


def _apply_stable_name(evs: list[dict]) -> None:
    """有台账的事件改用「首次定名」，本期模型的新表述存进 name_latest（就地修改）。

    动机：同一事件每天由模型重新起名，报告里就变成「晋祠银杏秋景热」/「晋祠及太原秋季
    旅游热度上升」两行观感 —— 读者以为是两件事。事件身份以台账为准，名字必须跟着身份走；
    本期表述仍有价值（可能更准），放到详情块里作对照，不抢标题位。
    """
    for e in evs:
        stable = str(e.get("stable_name") or "").strip()
        cur = str(e.get("name") or "").strip()
        if not stable or not cur or stable == cur:
            continue
        e["name_latest"] = cur
        e["name"] = stable


def _hot_label(ev: dict) -> str:
    """热榜命中标注（无信号返回 ''）。"""
    h = ev.get("hot")
    if not h:
        return ""
    heat = f"·热度 {h['heat']}" if h.get("heat") else ""
    return f"｜🔥同城热搜 #{h['rank']}{heat}"


def _event_block(i: int, ev: dict, cms: list[dict] | None = None) -> list[str]:
    """事件详情块：名称 + 情感/风险 + 摘要 + 源帖表 + 高赞评论 + 建议。"""
    parts = []
    bonus = max(0, ev["post_count"] - 1) * REPORT_WEIGHT
    hb = ev.get("hot_bonus", 0)
    if bonus:
        parts.append(f"报道加权 {bonus}")
    if hb:
        parts.append(f"热榜加权 {hb}")
    hot_lbl = _hot_label(ev)
    # 生命周期标注（2026-10-27）：多帖事件跨天可辨认，读者能看出「这件事第几天了」，
    # 而不是把第 3 天的发酵误读成今天新冒出来的事。
    life_txt = ""
    if ev.get("eid"):
        life_txt = (f" · 首现 {ev['first_day']}（第{int(ev.get('day_index') or 1)}天，"
                    f"累计 {int(ev.get('cum_posts') or ev['post_count'])} 帖）")
    if parts:
        head = (f"#### 事件 {i} · {ev['name']}（{ev['post_count']} 帖 · "
                f"互动热度 {ev['heat']} + " + " + ".join(parts)
                + f" = 综合 {_ev_heat(ev)}{(' ' + hot_lbl) if hot_lbl else ''} · "
                f"首发 {_ts_disp(ev['first_ts'])}{life_txt}）")
    else:
        head = (f"#### 事件 {i} · {ev['name']}（{ev['post_count']} 帖 · "
                f"综合热度 {_ev_heat(ev)}{(' ' + hot_lbl) if hot_lbl else ''} · "
                f"首发 {_ts_disp(ev['first_ts'])}{life_txt}）")
    L = [head, ""]
    L.append(f"> 情感 {ev['sentiment'] or '-'} ｜ 风险 {ev['risk'] or '-'}"
             + (f" ｜ 责任主体：**{_esc(ev['owner'])}**" if ev.get("owner") else ""))
    if ev.get("name_latest"):
        L += ["", f"> 本期表述：{ev['name_latest']}（标题沿用首次定名，便于跨期对照）"]
    _tl = _topic_line(ev.get("eid"))
    if _tl:
        L += ["", _tl]
    _pl = _profile_line(ev.get("eid"))
    if _pl:
        L += ["", _pl]
    if ev.get("summary"):
        L += ["", f"> {ev['summary']}"]
    # 事件级评论聚合分析（2026-11-16）：event_comments.py 产出（digest + 负面占比
    # + 风险信号），放进事件块头部——这是「按事件看评论」的核心结论，排在源帖表前。
    # 取数走 _CM_ANALYSIS 兜底：md 渲染用的是归组产物的原始事件对象，不经过
    # _ev_json 包装（那条路只给页面 JSON 挂 cm_analysis），只读 ev["cm_analysis"]
    # 会让 markdown 永远拿不到（2026-11-15 期实测踩过）。
    _ca = ev.get("cm_analysis") or _CM_ANALYSIS.get(str(ev.get("eid") or "")) or None
    if _ca and (_ca.get("digest") or (_ca.get("viewpoints") or [])):
        _ns = _ca.get("neg_share")
        _ns_txt = (f"负面约 {round(_ns * 100)}%" if _ns is not None else "负面样本不足")
        _sig = f"，舆论风险信号 {_ca['risk_signal']}" if _ca.get("risk_signal") else ""
        # 「事件累计」必须写清（2026-11-16）：total 是事件**全部成员帖**的评论，
        # 跨期累计。柳巷那种「本期只有 2 帖、事件累计 304 帖」的延续型事件，
        # 不加这个定语读者会以为是本期 2 帖有 2144 条评论。
        L += ["", f"> 💬 **评论区聚合**（事件累计评论 {_ca.get('total', 0)} 条 · 已判样本 "
                  f"{_ca.get('judged', 0)}，{_ns_txt}{_sig}）：{_ca['digest']}"]
        for _vp in (_ca.get("viewpoints") or [])[:4]:
            _share = f"（约 {_vp['share']}%）" if _vp.get("share") else ""
            L.append(f">   - [{_vp.get('tone') or '-'}] {_vp['point']}{_share}")
        for _dm in (_ca.get("demands") or [])[:3]:
            # demands 已归一成 {text, target}（2026-11-17）；老数据由 _load_cm_analysis 兜底
            _tgt = _dm.get("target") if isinstance(_dm, dict) else ""
            _txt = _dm.get("text") if isinstance(_dm, dict) else str(_dm)
            _tgt_part = f"（{_tgt}）" if _tgt else ""
            L.append(f">   - 诉求{_tgt_part}：{_txt}")
        for _ld in (_ca.get("leads") or [])[:3]:
            # 线索铁律：评论区信息未经核实，只作「待核实线索」呈现，不进事件事实链
            _kind = f"[{_ld['kind']}] " if _ld.get("kind") else ""
            _quote = f"（原文：{_ld['quote']}）" if _ld.get("quote") else ""
            L.append(f">   - ⚠ 待核实线索 {_kind}({_ld.get('cred') or '低'}可信){_ld['lead']}{_quote}")
    L += ["", "| 源帖 | 发布时间 | 🔥热度 | 链接 |",
          "|---|---|---|---|"]
    for p in sorted(ev["posts"], key=_heat, reverse=True):
        L.append(f"| {PLATFORM_NAME.get(p['platform'], p['platform'])} "
                 f"| {_ts_disp(p['published_at'])} | {_heat(p)} | {_link(p)} |")
    if cms:
        # 采样口径（2026-11-09 P2-4）：单帖评论上限普通帖 10 / 重点帖 50，报告只展示前 N 条，
        # 所以必须写清「已采 M / 平台侧 N」——否则读者会把「采到的几条」当成「全部评论」。
        ev_cc = sum(_cc(p) for p in ev["posts"])
        L += ["", f"> **热门评论**"
                  + (f"（已采 {len(cms)} 条，按赞降序；平台侧标称 {ev_cc} 条）"
                     if ev_cc > len(cms) else "")]
        for c in cms:
            mark = EMOJI.get(c.get("sentiment"), "")  # 评论情感标注（未判不标）
            L.append(f"> - {mark}「{_esc(c['content'])[:60]}」"
                     f"（{PLATFORM_NAME.get(c['platform'], c['platform'])}，赞 {c['liked_count']}）")
    else:
        ev_cc = sum(_cc(p) for p in ev["posts"])
        if ev_cc > 0:
            # 有评论但一条都没采到：显式说明是「没补采」，不是「没人讨论」
            L += ["", f"> 评论待补采：平台侧标称 **{ev_cc}** 条，本期未抓到样本"
                      f"（评论补齐在采集批/晚报前补采各自的时间点进行）"]
    if ev.get("suggestion"):
        L += ["", f"> 建议: {ev['suggestion']}"]
    L.append("")
    return L


_SENT_CN = {"pos": "正面", "neg": "负面", "neu": "中性"}


# 事件评论聚合分析缓存（2026-11-16）：event_comments.py 在出报前跑批落
# event_comment_stats 表，报告生成时按 eid 读取挂进事件 JSON。模块级缓存
# 每次 build_report 时刷新（_ev_json 是纯函数拿不到 conn，走这里）。
_CM_ANALYSIS: dict[str, dict] = {}

# 跨期主题线缓存（2026-12-07）：{eid: {label, others:[…]}}。与 _CM_ANALYSIS 同理，
# 事件详情块是纯函数拿不到 conn，出报前统一加载一次。库里没 topics 表时留空。
_TOPIC_LINKS: dict[int, dict] = {}
# 专项报告链接缓存（生命周期打通）：{eid: {tag, md, verdicts}}。
# 由 event_bridge.py 写入 data/event_bridge.json，出报前加载，事件详情块据此挂一行入口。
_PROFILE_LINKS: dict[int, dict] = {}


def _load_profile_links() -> None:
    _PROFILE_LINKS.clear()
    path = ROOT / "data" / "event_bridge.json"
    if not path.exists():
        return
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    for k, v in (state.items() if isinstance(state, dict) else []):
        try:
            eid = int(k)
        except (ValueError, TypeError):
            continue
        _PROFILE_LINKS[eid] = {
            "tag": v.get("tag") or f"e{eid}",
            "md": v.get("report_md") or f"event-profile/reports/e{eid}-v4.md",
            "verdicts": v.get("verdicts") or [],
        }


def _profile_line(eid) -> str:
    """事件详情块里的「专项报告」入口行。没有就不出行。"""
    try:
        info = _PROFILE_LINKS.get(int(eid))
    except (TypeError, ValueError):
        return ""
    if not info:
        return ""
    n = len(info["verdicts"])
    suffix = f"，{n} 条判定" if n else ""
    return (f"> 📑 本事件有专项报告（`{info['tag']}`{suffix}）——四轨时间线、判定与建议见 "
            f"`{info['md']}`")


def _load_topic_links(conn, day: str) -> None:
    _TOPIC_LINKS.clear()
    try:
        import topics as _topics
    except ImportError:
        try:
            from . import topics as _topics
        except ImportError:
            return
    try:
        data = _topics.links(conn)
    except sqlite3.OperationalError:
        return
    # 只保留「在 as-of 日之前已出现」的同线事件：回溯出旧日报时不能剧透后面才发生的事
    for eid, info in data.items():
        prev = [o for o in info.get("others") or [] if str(o.get("first_day") or "") <= day]
        if prev:
            _TOPIC_LINKS[eid] = {"label": info.get("label", ""), "others": prev}


def _topic_line(eid) -> str:
    """事件详情块里的一行「同主题」。没有同线事件就返回空串（不出行）。"""
    try:
        info = _TOPIC_LINKS.get(int(eid))
    except (TypeError, ValueError):
        return ""
    if not info:
        return ""
    parts = [f"#{o['id']} {_esc(o['name'])}（{o['first_day']}）" for o in info["others"][:4]]
    more = len(info["others"]) - len(parts)
    tail = f" 等 {len(info['others'])} 件" if more > 0 else ""
    return (f"> 🔗 同主题「{_esc(info['label'])}」另有 {len(info['others'])} 件"
            f"（只关联、不合并，热度各自计算）：" + "；".join(parts) + tail)


def _load_cm_analysis(conn, day: str) -> None:
    """读 event_comment_stats（事件级评论聚合分析）进 _CM_ANALYSIS。

    表不存在/为空 → 空缓存，页面事件弹层不渲染评论区聚合块（优雅降级）。
    取每事件最新一天的记录：评论会随时间变多，最新一次聚合最接近当前舆论场。
    """
    _CM_ANALYSIS.clear()
    try:
        rows = conn.execute(
            """SELECT event_id, total_comments, judged, neg_share, digest,
                      viewpoints, demands, risk_signal, leads, day, updated_at
                 FROM event_comment_stats
                WHERE day <= ?
                ORDER BY day DESC, updated_at DESC""", (day,)).fetchall()
    except sqlite3.OperationalError:
        return
    for r in rows:
        eid = str(r["event_id"])
        if eid in _CM_ANALYSIS:      # 已有更新的记录，跳过
            continue
        try:
            vps = json.loads(r["viewpoints"] or "[]")
            dms = json.loads(r["demands"] or "[]")
        except json.JSONDecodeError:
            vps, dms = [], []
        # demands 归一成 {text, target}（2026-11-17 升级：诉求带主体指向）。
        # 老记录是纯字符串列表 → target 置空，前端/markdown 双兼容。
        dms = [{"text": (x.get("text") or "").strip() if isinstance(x, dict) else str(x).strip(),
                "target": (x.get("target") or "").strip() if isinstance(x, dict) else ""}
               for x in dms if (x.get("text") if isinstance(x, dict) else str(x or "").strip())]
        # leads（评论区事实线索，2026-11-17）：一律「未经核实」口径展示，解析失败丢弃
        try:
            lds = json.loads(r["leads"] or "[]")
        except json.JSONDecodeError:
            lds = []
        lds = [{"lead": str(x.get("lead") or "").strip()[:50],
                "kind": str(x.get("kind") or "").strip()[:6],
                "quote": str(x.get("quote") or "").strip()[:40],
                "cred": str(x.get("cred") or "").strip()[:2]}
               for x in lds if isinstance(x, dict) and str(x.get("lead") or "").strip()][:4]
        _CM_ANALYSIS[eid] = {
            "total": int(r["total_comments"] or 0),
            "judged": int(r["judged"] or 0),
            "neg_share": None if r["neg_share"] is None else round(float(r["neg_share"]), 3),
            "digest": str(r["digest"] or ""),
            "viewpoints": vps[:6],
            "demands": dms[:5],
            "leads": lds,
            "risk_signal": str(r["risk_signal"] or ""),
            "day": str(r["day"] or ""),
        }


def _norm_ev_name(name) -> str:
    """事件名规范化（2026-12-08）：去句末标点、压空白、超长截断。

    LLM 归组时经常直接把摘要句当事件名（"太原业主装修踩坑，吐槽多家装修公司
    报价陷阱及设计不合理。"），表格里一格放不下，同一事件隔天重述后名字还会变。
    这里只做「去掉句末标点 + 30 字截断」，不改语义；摘要仍完整保留在 summary。
    """
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    s = s.rstrip("。．.！!？?；;，,、…")
    if len(s) > 30:
        s = s[:29].rstrip("，,、;；") + "…"
    return s


# 机构/单位实体（2026-12-08）：用来判「两条事件是不是同一件事」。只收
# 「公司/集团/局/学校/医院/小区」这类有专名的单位，且整词 ≥5 字——「公司」两字
# 太泛，命中它会把全城所有讨薪都并成一条。
_ENT_RE = re.compile(
    r"[\u4e00-\u9fa5A-Za-z0-9]{2,14}?"
    r"(?:公司|集团|事务所|工程队|项目部|合作社)")


def _pv(p, key, default=""):
    """按下标/键取成员帖字段：成员帖可能是 sqlite3.Row、dict 或对象。"""
    try:
        v = p[key]
        return default if v is None else v
    except (KeyError, IndexError, TypeError):
        pass
    try:
        return p.get(key) or default
    except AttributeError:
        return default


def _ent_set(text) -> set[str]:
    out = set()
    for m in _ENT_RE.finditer(str(text or "")):
        t = m.group(0)
        if len(t) >= 5:
            out.add(t)
    return out


def _bigrams(text) -> set[str]:
    """字符二元组（去标点），用于判两段文字是不是在讲同一件事。"""
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(text or ""))
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _merge_same_story(evs: list[dict]) -> list[dict]:
    """把「同一件事被拆成多条」的事件并回一条（2026-12-08）。

    12-07 实测：一条 5 帖归组「小店区农民工讨薪」，另有两条单帖「实名举报北京
    升运建筑公司拖欠农民工工资」，三条讲的是同一封举报信，页面上并排三张卡，
    读者会以为是三件事、舆情在扩散。

    判同一件事的三个条件（满足其一即并）：
    ① 共享同一机构实体（整词 ≥5 字，如「北京升运建筑公司」）；
    ② 事件名有 ≥10 字连续公共片段（两家记者各起各的标题）；
    ③ 成员帖正文前 40 字完全一致（同文转发/刷屏）。
    合并后帖数按「正文去重后的条数」计，重复条数单独记 `_dup_posts`。
    """
    if len(evs) < 2:
        return evs
    n = len(evs)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    ents, names, heads, grams = [], [], [], []
    for e in evs:
        posts = e.get("posts") or []
        blob = " ".join([str(e.get("name") or ""), str(e.get("summary") or "")]
                        + [str(_pv(p, "content"))[:300] for p in posts[:8]])
        ents.append(_ent_set(blob))
        names.append(re.sub(r"\s+", "", str(e.get("name") or "")))
        heads.append(re.sub(r"\s+", "", " ".join(str(_pv(p, "content"))[:60]
                                                 for p in posts[:1])))
        grams.append(_bigrams(str(e.get("name") or "") + str(e.get("summary") or "")))
    # 规模护栏（2026-12-08）：两边都是大事件（>30 帖）时不并。12-07 实测
    # 「暴雪预警(19 帖)」与「初雪清雪(361 帖)」首帖相同，被误并成一条，
    # 结果热榜第一的负面事件从负面榜上整条消失。
    def _small_ok(a, b):
        ca, cb = int(a.get("post_count") or 1), int(b.get("post_count") or 1)
        return ca == 1 or cb == 1 or (ca <= 30 and cb <= 30)

    # 同一件事的否决条件（2026-12-09）：这套合并原来是纯文本证据，不看日期也不看
    # 类型。气象通稿是模板化的，10-26 与 11-04 两场大风的摘要字符二元组 Jaccard
    # 很容易超过 0.30，于是两张不同场次的预警卡会在报告里并成一张。
    def _day(e):
        return str(e.get("last_day") or e.get("first_day") or "")[:10]

    def _not_same(a, b) -> bool:
        ka, kb = str(a.get("ev_key") or ""), str(b.get("ev_key") or "")
        if ka and kb and ka != kb:
            return True                      # 键不同 = 确定两件事
        ta, tb = str(a.get("ev_type") or ""), str(b.get("ev_type") or "")
        if ta and tb and ta != tb:
            return True                      # 类型不同不放行
        try:
            da, db = _day(a), _day(b)
            if da and db and abs((date.fromisoformat(da)
                                 - date.fromisoformat(db)).days) > STORY_GAP_DAYS:
                return True                  # 隔了一周还同名的，是复发不是同一件事
        except ValueError:
            pass
        return False

    for i in range(n):
        for j in range(i + 1, n):
            _ok = _small_ok(evs[i], evs[j]) and not _not_same(evs[i], evs[j])
            if not _ok:
                continue
            if ents[i] & ents[j]:
                union(i, j)
                continue
            a, b = names[i], names[j]
            if len(a) >= 10 and len(b) >= 10:
                win = {a[k:k + 10] for k in range(len(a) - 9)}
                if any(b[k:k + 10] in win for k in range(len(b) - 9)):
                    union(i, j)
                    continue
            if heads[i][:40] and heads[i][:40] == heads[j][:40]:
                union(i, j)
                continue
            # 摘要几乎一样（两家各写一遍同一件事）：字符二元组 Jaccard ≥ 0.30
            inter = len(grams[i] & grams[j])
            if inter and inter / max(len(grams[i] | grams[j]), 1) >= 0.30:
                union(i, j)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out: list[dict] = []
    for idxs in groups.values():
        if len(idxs) == 1:
            out.append(evs[idxs[0]])
            continue
        base = dict(max((evs[i] for i in idxs), key=_ev_heat))
        posts, seen, dup = [], set(), 0
        for i in idxs:
            for p in (evs[i].get("posts") or []):
                k = re.sub(r"\s+", "", str(_pv(p, "content")))[:50]
                if k and k in seen:
                    dup += 1
                    continue
                seen.add(k)
                posts.append(p)
        base["posts"] = posts
        base["sentiment"] = _worse_sent(*[evs[i].get("sentiment") for i in idxs])
        base["post_count"] = max(1, len(posts))
        base["heat"] = sum(int(evs[i].get("heat") or 0) for i in idxs)
        _plats: list[str] = []
        for i in idxs:
            for x in str(evs[i].get("platforms") or "").split("·"):
                if x and x not in _plats:
                    _plats.append(x)
        base["platforms"] = "·".join(_plats) or base.get("platforms")
        base["_merged_from"] = len(idxs)
        base["_dup_posts"] = dup
        out.append(base)
    out.sort(key=_ev_heat, reverse=True)
    return out


def _split_zero_heat(evs: list[dict]) -> tuple[list[dict], list[dict]]:
    """按「有没有人真的互动」分两档（2026-12-08）。

    `heat` 是互动热度（赞+评+转），不含「帖数加权」和「热榜加权」——所以在没有
    赞评的举报帖上它是 0。这类内容严重性可能很高（欠薪、举报），但传播为 0，
    不该和「已经在扩散的事件」抢同一张榜单。返回 (已扩散, 零互动线索)。
    """
    main, zero = [], []
    for e in evs:
        # 只降「单帖且 0 互动」：多帖事件哪怕互动为 0，也说明同一内容被反复发出，
        # 属真事件（12-07 小店区讨薪 8 条同文），不能因为没人点赞就藏起来。
        if int(e.get("heat") or 0) <= 0 and e.get("source") == "单帖":
            zero.append(e)
        else:
            main.append(e)
    return main, zero


def _pc_cell(e) -> str:
    """帖数单元格（2026-12-08）：合并掉的同文刷屏单列，不然 8 条一模一样会被读成 1 帖。"""
    n = int(e.get("post_count") or 1)
    dup = int(e.get("_dup_posts") or 0)
    return f"{n + dup}（同文 {dup}）" if dup else str(n)


def _zero_lead_lines(zero_evs: list[dict]) -> list[str]:
    """「低互动负面线索」小节（2026-12-08）。0 赞 0 评的负面内容单列，不排风险序。"""
    if not zero_evs:
        return []
    out = ["### 低互动负面线索（0 赞 0 评 · 仅留痕，不作风险排序）", "",
           f"下面 {len(zero_evs)} 条就是上文「未进主榜」里的 0 互动那部分：内容涉及负面诉求，"
           "但平台互动为 0，尚未形成传播，故不占主榜。**互动为 0 不代表事情不严重**——"
           "举报、投诉类内容往往在扩散前就是这个状态；此处单列是为了让"
           "「已扩散」和「还没扩散」分开看。", "",
           "| 时间 | 平台 | 线索 | 风险 | 链接 |", "|---|---|---|---|---|"]
    for e in zero_evs[:15]:
        _p = (e.get("posts") or [{}])[0]
        _u = _pv(_p, "url")
        _t = str(_pv(_p, "published_at") or e.get("first_ts") or "")[5:16]
        _plat = PLATFORM_NAME.get(_pv(_p, "platform"), "") or _pv(_p, "platform") or "-"
        out.append(
            f"| {_t} | {_plat} "
            f"| {_esc(_norm_ev_name(e.get('name'))[:40])} | {e.get('risk') or '-'} "
            + (f"| [打开]({_u}) |" if _u else "| - |"))
    if len(zero_evs) > 15:
        out.append(f"| … | | 另有 {len(zero_evs) - 15} 条同类线索未列 | | |")
    out.append("")
    return out


def _ev_spans(e: dict) -> int:
    """事件跨了几个自然日（2026-12-08）。

    「只有一天」是用户读报告最常问的问题：原页面只有「第N天」，单日事件
    同样显示第1天，和「今天刚起、后面还会涨」分不开。这里按 first_day 与
    last_active 的日期差 +1 算跨度，缺字段或倒挂则退回 day_index。
    """
    fd = str(e.get("first_day") or "")[:10]
    la = str(e.get("last_active") or "")[:10]
    try:
        if fd and la:
            d = (date.fromisoformat(la) - date.fromisoformat(fd)).days + 1
            return max(1, d)
    except ValueError:
        pass
    return max(1, int(e.get("day_index") or 1))


def _ev_json(e: dict) -> dict:
    """事件对象 → 页面用的精简 JSON（去重、截断，避免把整库正文塞进前端）。"""
    h = e.get("hot")
    _span = _ev_spans(e) if e.get("eid") else 0
    return {
        "name": _norm_ev_name(e.get("name")),
        "source": e.get("source", ""),
        "sentiment": e.get("sentiment", ""),
        "risk": e.get("risk", ""),
        "post_count": int(e.get("post_count") or 1),
        "dup_posts": int(e.get("_dup_posts") or 0),
        "platforms": e.get("platforms", ""),
        "heat": int(e.get("heat") or 0),
        "score": _ev_heat(e),
        "hot": ({"rank": h.get("rank"), "heat": h.get("heat"),
                 "topic": h.get("topic", "")} if h else None),
        "summary": re.sub(r"\s+", " ", str(e.get("summary") or ""))[:300],
        "suggestion": re.sub(r"\s+", " ", str(e.get("suggestion") or ""))[:300],
        "owner": str(e.get("owner") or ""),
        "first_ts": str(e.get("first_ts") or ""),        # 生命周期（2026-10-27）：页面据此显示「新增 / 第N天」，与 markdown 同口径
        "life": _life_cell(e),
        "eid": e.get("eid"),
        # 关键节点时间线（2026-12-04）：页面事件弹层里展开，与台账节同源
        "tl": e.get("tl") or {},
        # 事件级评论聚合分析（2026-11-16）：event_comments.py 产出，页面事件弹层渲染；
        # 无记录（未跑批/单帖冷事件）为 None，前端不渲染该块
        "cm_analysis": _CM_ANALYSIS.get(str(e.get("eid") or "")) or None,
        # 跨期主题线（2026-12-07）：同主题其它事件，已按 as-of 日截断（_load_topic_links）
        "topic": _TOPIC_LINKS.get(int(e["eid"])) if e.get("eid") else None,
        # 专项报告（生命周期打通）：有则页面事件弹层可挂「查看专项报告」入口
        "profile": _PROFILE_LINKS.get(int(e["eid"])) if e.get("eid") else None,
        "first_day": e.get("first_day") or "",
        "day_index": int(e.get("day_index") or 1),
        "cum_posts": int(e.get("cum_posts") or e.get("post_count") or 1),
        # 生命周期跨度（2026-12-08）：days_span=1 即「仅 1 天」事件，页面打标区分
        "days_span": _span,
        "single_day": bool(_span == 1),
        "last_active": str(e.get("last_active") or "")[:10],
        # 增速（P0 2026-10-28）：今日新增帖（台账口径）+ 昨日新增帖（None = 台账无昨日记录，
        # 页面不显示对比，绝不当成 0 帖硬算「+100%」）
        "new_posts": int(e.get("new_posts") or 0) if e.get("eid") else None,
        "prev_posts": (None if e.get("prev_posts") is None else int(e.get("prev_posts"))),
        "comments": [{
            "platform": PLATFORM_NAME.get(c["platform"], c["platform"]),
            "content": c["content"][:80],
            "liked_count": c["liked_count"],
            "sentiment": c.get("sentiment"),
        } for c in (e.get("_cms") or [])],
        "posts": [{
            "platform": PLATFORM_NAME.get(p["platform"], p["platform"]),
            "published_at": str(p["published_at"] or ""),
            "heat": _heat(p),
            "url": p["url"] or "",
            "content": re.sub(r"\s+", " ", (p["content"] or ""))[:180],
        } for p in sorted(e.get("posts") or [], key=_heat, reverse=True)[:8]],
    }


def _ref(p: dict, heat: int, snippet: int = 150) -> dict:
    """帖子 → 下钻弹层用的精简引用（字段压缩省体积：drill.js 近 20 期全量常驻）。

    2026-11-13 二改：摘要 90 → 150 字。90 字常常断在定语中间，弹层里看不出
    帖子说的是什么事，用户被迫跳外链才能判断相关性；150 字能覆盖微博正文主体，
    单期体积增加约 20KB（20 期约 0.4MB，可接受）。截断补省略号，前端据此说明「未完」。
    """
    s = str(p["sentiment"] or "").lower()
    body = re.sub(r"\s+", " ", str(p["content"] or "")).strip()
    return {
        "p": PLATFORM_NAME.get(p["platform"], p["platform"]),
        "t": str(p["published_at"] or ""),
        "u": p["url"] or "",
        "s": s[:3] if s in ("neg", "negative", "pos", "positive", "neu", "neutral") else "",
        "h": int(heat or 0),
        "c": body[:snippet] + ("…" if len(body) > snippet else ""),
    }


def _build_drill(conn, day: str, wc: dict | None, geo: dict | None, in_scope: list,
                 neg_extra: list[str] | None = None) -> dict:
    """页面下钻数据（2026-11-13）：词→帖 / 区县→帖 / 热搜话题→帖 / 属地帖Top / 热评Top。

    2026-11-13 二次重构——**去重字典 + 全量引用**：
      posts  = {帖id: 精简帖对象}（去重，words/geo/topics/sent 只存 id 数组）
      words  = {词: [id,…]}  全量（原每词只留 4 条，用户要求全部可看）
      geo    = {区县: [id,…]} 7 天窗口全量（原每区 8 条）
      sent   = {neg/neu/pos: [id,…]} 全量（原每桶 8 条）
      top    = 当日属地帖 id 按热度（≤200）
    全量化后单期可达 2MB+，故 export_web 改**按期分片**（web/data/drill/<day>.js，
    页面点击时才注入），drill.js 只留最新期镜像供首屏即点。

    超过保留期的日期前端加载分片失败 → 显式提示「明细未归档」，不装死。
    """
    ws = f"{day} 00:00:00"
    try:
        from word_cloud import tokenize
    except Exception:
        tokenize = None

    # ---- 当日属地帖一次查询，词/话题/Top/情感共用 ----
    local: list[dict] = []
    for r in conn.execute(
            """SELECT p.id, p.content, p.platform, p.url, p.published_at,
                      p.liked_count, p.comment_count, p.share_count, a.sentiment
                 FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
                WHERE p.published_at >= ? AND p.content IS NOT NULL AND p.content != ''
                  -- 入库层去重（2026-12-08）：同作者 24h 内同文重复发的，标记 is_repost=1，
                  -- 只留档不参与归组/榜单，否则 8 条一模一样会被读成 8 个来源
                  AND COALESCE(p.is_repost, 0) = 0""",
            (ws,)):
        if is_shudi_text(r["content"]):
            local.append(dict(r))
    for r in local:
        r["_heat"] = (r["liked_count"] or 0) + (r["comment_count"] or 0) + (r["share_count"] or 0)

    # ---- 帖字典（去重）：当日帖 + geo 7 天帖统一入典 ----
    posts: dict[str, dict] = {}
    heat_of: dict[str, int] = {}

    def put(r: dict) -> str:
        k = str(r["id"])
        if k not in posts:
            posts[k] = _ref(r, r.get("_heat", (r["liked_count"] or 0) + (r["comment_count"] or 0)
                                      + (r["share_count"] or 0)))
            heat_of[k] = int(posts[k].get("h") or 0)
        return k

    drill: dict = {"day": day, "posts": posts}

    # ---- 词 → 命中帖（全量倒排，与词云同一次分词）----
    words_set: set[str] = set()
    if wc and wc.get("words"):
        for bucket in wc["words"].values():
            words_set.update(it["w"] for it in bucket)
    if words_set and tokenize is not None:
        inverted: dict[str, list[str]] = {}
        for r in local:
            toks = set(tokenize(r["content"]))
            for w in toks & words_set:
                inverted.setdefault(w, []).append(put(r))
        drill["words"] = {w: sorted(v, key=lambda k: -heat_of[k])
                          for w, v in inverted.items()}
    else:
        drill["words"] = {}

    # ---- 区县 → 帖（geo.build(drill=True) 产出，7 天窗口全量，只搬 id）----
    gdrill: dict = {}
    if geo and geo.get("districts"):
        for d, cell in geo["districts"].items():
            refs = cell.pop("refs", None)
            if refs:
                ids = []
                for x in refs:
                    k = str(x.get("i") or "")
                    if k and k not in posts:
                        # geo refs 是精简引用，转成帖对象入典（补 id 键）
                        posts[k] = {**x, "i": k, "p": PLATFORM_NAME.get(x.get("p"), x.get("p"))}
                        heat_of[k] = int(x.get("h") or 0)
                    if k:
                        ids.append(k)
                gdrill[d] = sorted(ids, key=lambda k: -heat_of.get(k, 0))
    drill["geo"] = gdrill
    if geo and geo.get("window"):
        drill["gwin"] = f'{geo["window"]["start"]}~{geo["window"]["end"]}（近 {geo["window"]["days"]} 天）'

    # ---- 热搜话题 → 命中帖（话题词正文子串匹配，全量，同日窗口）----
    topics: dict = {}
    for s, _lvl in (in_scope or []):
        kw = str(s.get("keyword") or "").strip()
        if len(kw) < 2:
            continue
        hits = [r for r in local if kw in str(r["content"] or "")]
        if hits:
            topics[kw] = [put(r) for r in sorted(hits, key=lambda x: -x["_heat"])]
    drill["topics"] = topics

    # ---- 属地帖 Top（KPI「属地帖」点击，全量按热度 ≤200）----
    drill["top"] = [put(r) for r in sorted(local, key=lambda x: -x["_heat"])[:200]]

    # ---- 热评 Top：comments 表没有 url，join posts 取「评论所属帖」链接 ----
    drill["comments"] = [{
        "p": PLATFORM_NAME.get(c["platform"], c["platform"]),
        "t": str(c["published_at"] or ""),
        "h": int(c["liked_count"] or 0),
        "c": re.sub(r"\s+", " ", str(c["content"] or ""))[:150]
             + ("…" if len(re.sub(r"\s+", " ", str(c["content"] or ""))) > 150 else ""),
        "u": c["post_url"] or "",
    } for c in conn.execute(
        """SELECT c.platform, c.published_at, c.liked_count, c.content, p.url AS post_url
             FROM comments c LEFT JOIN posts p ON p.id = c.post_id
            WHERE c.published_at >= ? AND c.content IS NOT NULL AND c.content != ''
            ORDER BY c.liked_count DESC LIMIT 20""", (ws,))]

    # ---- 负面帖评论（KPI「负面帖评论」点击，2026-11-16）：负面帖的评论，
    # 按点赞取 80 条。负面帖 = 负面情感属地帖 ∪ 负面事件成员帖（与 KPI 数量同口径；
    # neg_extra 由调用方传入事件成员帖 id——大事件帖子常不含属地词）----
    neg_pids = {str(p["id"]) for p in local
                if str(p.get("sentiment") or "").lower().startswith(("neg", "negative"))}
    neg_pids.update(str(x) for x in (neg_extra or []))
    neg_pid_list = list(neg_pids)
    neg_cms: list = []
    for i in range(0, len(neg_pid_list), 400):
        chunk = neg_pid_list[i:i + 400]
        qm = ",".join("?" * len(chunk))
        neg_cms += conn.execute(
            f"""SELECT c.id, c.platform, c.published_at, c.liked_count, c.content, p.url AS post_url
                  FROM comments c LEFT JOIN posts p ON p.id = c.post_id
                 WHERE c.post_id IN ({qm}) AND c.content IS NOT NULL AND c.content != ''
                 ORDER BY c.liked_count DESC LIMIT 200""", chunk).fetchall()
    neg_cms.sort(key=lambda c: -(c["liked_count"] or 0))
    drill["neg_comments"] = [{
        "p": PLATFORM_NAME.get(c["platform"], c["platform"]),
        "t": str(c["published_at"] or ""),
        "h": int(c["liked_count"] or 0),
        "c": re.sub(r"\s+", " ", str(c["content"] or ""))[:150]
             + ("…" if len(re.sub(r"\s+", " ", str(c["content"] or ""))) > 150 else ""),
        "u": c["post_url"] or "",
    } for c in neg_cms[:80]]

    # ---- 情感结构下钻（环形图/图例点击，全量）----
    sent_bucket: dict = {"neg": [], "neu": [], "pos": []}
    for r in sorted(local, key=lambda x: -x["_heat"]):
        s = str(r["sentiment"] or "").lower()
        s = s[:3] if s in ("neg", "negative", "pos", "positive", "neu", "neutral") else ""
        if s:
            sent_bucket[s].append(put(r))
    drill["sent"] = sent_bucket
    return drill


def _risk_label(r) -> str:
    """分析风险分 0~1 → 高/中/低（与 LLM 事件 risk 口径对齐）。"""
    try:
        r = float(r or 0)
    except (TypeError, ValueError):
        return "低"
    if r >= 0.7:
        return "高"
    if r >= 0.4:
        return "中"
    return "低"


def _risk_of(a: dict | None) -> str:
    """有分析 → 高/中/低；无分析 → 「未判」。

    旧写法 `_risk_label(a.get('risk') or 0)` 把「没分析」渲染成「低」——分析链断供的
    三天里，报告每个事件的风险列都是「低」，等于把「未知」显示成「安全」。
    """
    if not a or a.get("risk") is None:
        return "未判"
    return _risk_label(a.get("risk"))


def _sum_cell(e: dict, n: int = 46) -> str:
    """摘要列：单帖事件的摘要与名称同源，重复显示无信息量 → 折成 '-'。"""
    s = _esc(e.get("summary") or "")[:n]
    if not s or s == _esc(e.get("name") or "")[:n]:
        return "-"
    return s


def _post_nonlocal(a: dict | None) -> bool:
    """帖是否「明确判定非太原本地事件」。

    is_local_issue: 1 属地 / 0 非属地 / NULL 未判定（旧数据或模型未给）。
    仅显式 0 才降级；NULL 保守按属地保留在负面预警（不劣于修复前行为）。
    """
    return (a or {}).get("is_local_issue") == 0


def _event_nonlocal(e: dict, analyzed: dict) -> bool:
    """多帖聚类事件是否非本地：所有成员帖均有分析且全部判定非属地才降级；
    存在未判定成员 → 保守留在负面预警。"""
    flags = [analyzed.get(p["id"], {}).get("is_local_issue") for p in e["posts"]]
    if any(f is None for f in flags):
        return False
    return all(f == 0 for f in flags)


def _single_event(p, a: dict | None = None) -> dict:
    """把单个帖子渲染为「单帖事件」（与多帖事件同结构），供事件维度统一展示。

    名称/摘要取分析 summary（无则正文前缀），情感/风险映射自 analyses 表。
    """
    a_raw = a
    a = a or {}
    sentiment = str(a.get("sentiment") or "")
    sent_cn = _SENT_CN.get(sentiment, sentiment or "-")
    content = (p["content"] if "content" in p.keys() else "") or ""
    summary = re.sub(r"\s+", " ", str(a.get("summary") or content or "")).strip()[:200]
    name = summary[:30] or str(content or "")[:30]
    return {
        "name": name,
        "sentiment": sent_cn,
        "risk": _risk_of(a_raw),
        "summary": summary,
        "suggestion": "",
        "heat": _heat(p),
        "post_count": 1,
        "platforms": PLATFORM_NAME.get(p["platform"], p["platform"]),
        "first_ts": str(p["published_at"] or ""),
        "posts": [p],
    }


# 话题↔事件显著词归并（2026-11-10）：热搜话题是新闻标题句（#太原一建筑火灾已致14死#），
# 与 LLM 起的事件名（太原迎泽区豪生国际公寓火灾事故）字面相似度仅 0.27~0.38，过不了
# difflib 0.5 阈值 → 同一事件被拆成「多帖归组 1 行 + 热搜话题 N 行」（11-09 火灾实测）。
# 补两级：显著词重叠（确定性，LLM 挂了也生效）+ LLM 语义归属（兜底，见 _topic_llm_assign）。
_TOPIC_STOP_TERMS = {"太原", "山西", "迎泽区", "迎泽", "小店区", "小店", "杏花岭",
                     "尖草坪", "万柏林", "晋源", "清徐", "阳曲", "娄烦", "古交"}
_TOPIC_SYN = {"大火": "火灾", "起火": "火灾", "着火": "火灾"}
_TOPIC_TOKEN_RATIO = 0.30  # 实测：真重复 0.33~0.67，无关话题 0.00


def _kw_terms(text: str) -> set:
    """显著词集：jieba ≥2 字词，剥城市/区划词与纯数字英文，火灾家族词归一。"""
    try:
        import jieba
    except ImportError:
        return set()
    return {_TOPIC_SYN.get(w, w) for w in jieba.cut(text or "")
            if len(w) >= 2 and w not in _TOPIC_STOP_TERMS
            and not re.match(r"^[0-9a-zA-Z]+$", w)}


def _topic_match(kw: str, evs: list[dict], ratio: float = 0.5) -> dict | None:
    """话题词是否已被某个多帖归组事件覆盖 → 返回该事件（无覆盖返回 None）。

    没有这一步时，同一事件会出现两行：LLM 归组拿走「地铁车厢挂革命事迹」3 帖，
    热搜话题再拿剩下的 1 帖出一行「#太原地铁车厢挂满革命战士光荣事迹#」。
    阈值 0.5 实测：真重复 0.57~0.72，不同事件 0.09~0.44，分得开。
    命中后由调用方把剩余帖并入该事件（合并而非丢弃，源帖链接不丢）。

    2026-11-10 补显著词重叠规则：话题标题句与事件名句式不同，difflib 接不住
    同事件不同表述（11-09 火灾 3 条热搜话题全被拆行）。重叠系数 = |A∩B|/min(|A|,|B|)，
    A=话题显著词，B=事件名+摘要显著词；实测真重复 0.33~0.67、无关话题 0.00。
    """
    if not kw:
        return None
    for e in evs:
        name = str(e.get("name") or "")
        if not name:
            continue
        if difflib.SequenceMatcher(None, kw, name).ratio() >= ratio:
            return e
        if len(kw) >= 6 and kw in str(e.get("summary") or ""):
            return e
    kw_t = _kw_terms(kw)
    if len(kw_t) >= 2:
        for e in evs:
            ev_t = _kw_terms(str(e.get("name") or "") + " " + str(e.get("summary") or ""))
            if not ev_t:
                continue
            if len(kw_t & ev_t) / min(len(kw_t), len(ev_t)) >= _TOPIC_TOKEN_RATIO:
                return e
    return None


def _topic_llm_assign(cands: list[tuple], llm_evs: list[dict]) -> dict:
    """热搜话题 → 多帖事件的语义归属（一次本地 LLM 调用，2026-11-10 兜底）。

    词面规则（名称相似度/显著词重叠）接不住的同事件不同表述交给模型判；
    失败/模型不可用返回 {}，调用方退回「话题各自成行」——不劣于修复前行为。
    cands: [(kw, 全部话题帖, 未被归组的余帖)]；返回 {kw: 命中的事件 dict}。
    """
    if not cands or not llm_evs:
        return {}
    t_lines = []
    for i, (kw, ps, _psr) in enumerate(cands, 1):
        hottest = max(ps, key=_heat)
        c = re.sub(r"\s+", " ", str(hottest["content"] or ""))[:60]
        t_lines.append(f"T{i}. {kw}（{len(ps)}帖）代表帖: {c}")
    e_lines = [f"E{i}. {e.get('name', '')} —— {str(e.get('summary') or '')[:100]}"
               for i, e in enumerate(llm_evs, 1)]
    sys_p = (
        "你是太原舆情分析师。下面是「多帖归组事件」清单（E）与「同城热搜话题」清单（T）。"
        "请判断每个话题是否在描述某个事件的同一真实事件（同一地点/同一当事人/同一起事）。\n"
        "只输出一个 JSON 对象，不要其他文字：\n"
        '{"assign": [{"topic": 1, "event": 2}]}\n'
        "topic 为话题编号，event 为匹配的事件编号；不匹配任何事件时 event 填 0。"
        "每个 topic 必须恰好出现一次；宁缺勿滥，拿不准就填 0。"
    )
    try:
        import llm
        text = llm.chat([{"role": "system", "content": sys_p},
                         {"role": "user", "content": "\n".join(e_lines) + "\n\n" + "\n".join(t_lines)}],
                        temperature=0.1, max_tokens=1500)
        m = re.search(r"\{.*\}", text or "", re.S)
        if not m:
            return {}
        data = json.loads(m.group(0))
        out: dict = {}
        items = data.get("assign", []) if isinstance(data, dict) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                ti, ei = int(item.get("topic")), int(item.get("event"))
            except (TypeError, ValueError):
                continue
            if 1 <= ti <= len(cands) and 1 <= ei <= len(llm_evs):
                out[cands[ti - 1][0]] = llm_evs[ei - 1]
        n_hit = len(out)
        print(f"[report] 热搜话题语义归属：{len(cands)} 个待判话题，LLM 归并 {n_hit} 个")
        return out
    except Exception as exc:  # noqa: BLE001 —— 归属失败退回旧行为
        print(f"[report] 热搜话题语义归属不可用（话题各自成行）: {type(exc).__name__}: {exc}")
        return {}


def _absorb(ev: dict, posts: list) -> None:
    """把帖子并入已有事件（按 id 去重），并重算帖数/热度/平台/首发。"""
    have = {p["id"] for p in ev["posts"]}
    add = [p for p in posts if p["id"] not in have]
    if not add:
        return
    ev["posts"].extend(add)
    ev["post_count"] = len(ev["posts"])
    ev["heat"] = sum(_heat(p) for p in ev["posts"])
    ev["platforms"] = "·".join(sorted({PLATFORM_NAME.get(p["platform"], p["platform"])
                                      for p in ev["posts"]}))
    ev["first_ts"] = min(str(p["published_at"] or "") for p in ev["posts"])


def _topic_event(kw: str, posts: list, sig: dict, analyzed: dict) -> dict:
    """把「同城热搜话题 + 命中该话题的属地帖」合成一个事件（话题事件）。

    动机（2026-10-22）：同城热搜此前是概览里一张独立对照表，与「热点事件」互不相干，
    读报告的人得自己对榜位和事件；而热点事件里大量单帖（随手拍/银杏/吐槽）又把
    真正的榜上热点稀释。改为：榜上话题只要有属地帖，就作为一条事件进入热点事件表，
    名称用话题原文、帖子按话题聚合、榜位进「同城热搜」列。

    情感取成员帖多数票（pos/neg/neu → 正面/负面/中性），风险取最高档，
    摘要取最热成员帖的分析摘要（无则正文前缀）。数值全部 DB 实测。
    """
    a_list = [(analyzed.get(p["id"]) or {}) for p in posts]
    cnt = {"正面": 0, "负面": 0, "中性": 0}
    for a in a_list:
        s = _SENT_CN.get(str(a.get("sentiment") or ""))
        if s in cnt:          # 未分析的成员不计票，否则「没分析」会被算成「中性」
            cnt[s] += 1
    sentiment = max(cnt.items(), key=lambda kv: kv[1])[0] if any(cnt.values()) else "-"
    if not any(a_list):
        risk = "未判"
    else:
        risk = "低"
        for a in a_list:
            r = _risk_of(a)
            if r == "高" or (r == "中" and risk == "低"):
                risk = r
    hottest = max(posts, key=_heat)
    ha = analyzed.get(hottest["id"]) or {}
    summary = re.sub(r"\s+", " ", str(ha.get("summary")
                                      or (hottest["content"] if "content" in hottest.keys() else "")
                                      or "")).strip()[:200]
    return {
        "name": f"#{kw}#",
        "sentiment": sentiment,
        "risk": risk,
        "summary": summary,
        "suggestion": "",
        "heat": sum(_heat(p) for p in posts),
        "post_count": len(posts),
        "platforms": "·".join(sorted({PLATFORM_NAME.get(p["platform"], p["platform"])
                                      for p in posts})),
        "first_ts": min(str(p["published_at"] or "") for p in posts),
        "posts": posts,
        "source": "热搜话题",
    }


_SENT_RANK = (("负面", 5), ("争议", 4), ("中性偏负面", 3), ("中性", 2), ("正面", 1))


def _worse_sent(*vals) -> str:
    """合并同一事件的多行时取「最负面」的那一档（2026-12-08）。

    12-07 实测：初雪主事件（正面）+ 同 eid 的「降雪致交通受阻」（中性偏负面）
    并成一条后，整体被标成正面，负面榜上整条交通受阻消失。合并只应合并事实，
    不应把风险洗白，故取最负面档。
    """
    best, best_r = "", -1
    for v in vals:
        t = str(v or "")
        for k, r in _SENT_RANK:
            if k in t and r > best_r:
                best, best_r = t, r
                break
    return best


def _same_story_name(a, b) -> bool:
    """两个事件名是否指向同一件事：互相包含，或共有一段 ≥6 字连续片段。"""
    x = re.sub(r"[\s\W]+", "", str(a or ""))
    y = re.sub(r"[\s\W]+", "", str(b or ""))
    if not x or not y:
        return False
    if x in y or y in x:
        return True
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    for k in range(len(short) - 5):
        if short[k:k + 6] in long_:
            return True
    return False


def _merge_same_eid(evs: list[dict]) -> list[dict]:
    """按台账 eid 合并同一真实事件的行（2026-11-10）。

    场景：昨夜归组把某帖收进大事件、今夜重聚类它单飞成单帖高热事件，台账按帖子
    重叠把两者判到同一 eid → 报告里同一事件出现两行（11-09 火灾：主事件 + 忧患意识
    单帖均挂 eid 156）。保留帖数多的一方为主体，其余行帖子并入后整行删除。
    """
    prim: dict = {}
    drop: set = set()
    for e in evs:
        eid = e.get("eid")
        if not eid:
            continue
        p = prim.get(eid)
        if p is None:
            prim[eid] = e
            continue
        # 同名护栏（2026-12-08）：eid 是「事件实体」维度的粗归属，不同故事会被
        # 挂到同一条台账事件上（12-07 初雪事件 560 上一度挂着物业收费、公园打人、
        # 新店启幕等 8 条不相干事件，按 eid 合并把 208 帖的初雪撑成 361 帖，
        # 还顺手吞掉了 19 帖的暴雪预警）。名字接不上就不合，各算各的事件。
        if not _same_story_name(p.get("name"), e.get("name")):
            continue
        big, small = (p, e) if p.get("post_count", 0) >= e.get("post_count", 0) else (e, p)
        big["sentiment"] = _worse_sent(big.get("sentiment"), small.get("sentiment"))
        _absorb(big, small.get("posts", []))
        prim[eid] = big
        drop.add(id(small))
    if not drop:
        return evs
    print(f"[report] 台账同 eid 合行：{len(drop)} 行并入同事件主体")
    return [e for e in evs if id(e) not in drop]


def _last_report_ts(conn) -> str | None:
    """上期晚报生成时刻（state 表 report_last_generated，2026-11-06）。"""
    try:
        r = conn.execute(
            "SELECT value FROM state WHERE key='report_last_generated'").fetchone()
        return (r[0] if r else None) or None
    except sqlite3.OperationalError:      # 老库未迁移 state 表
        return None


def _late_posts(conn, ws: str, we: str) -> list:
    """补采回补（2026-11-06）：发布时间早于本期窗口、但在上期晚报生成后才采集入库的帖。

    用于堵住「发布在窗口内 → 晚报生成时还没入库 → 下一期窗口又不含它」的永久漏报。
    判定：published_at ∈ [ws-24h, ws) 且 collected_at ∈ [上期晚报生成时刻, we]。
    **只回看上一期窗口**（ws-24h）：官媒站点会批量回填几天前的旧稿，若不限界，
    晚报会被「3 天前的新闻」灌满。每帖只会在「采集完成后的第一期晚报」出现一次。
    """
    last = _last_report_ts(conn) or ws
    lo = (datetime.fromisoformat(ws) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    # 2026-12-01 P0：published_at 上界 ws → we（min(当日20:30, now)）。
    # 旧写法只捞「上期窗口之前」发布的迟到帖，漏掉「本期窗口终点 ~ 生成时刻」发布的帖
    # （11-29 案例：晚报 20:57 生成，宠物狗事件 20:07~20:35 发布的帖主查询不含、
    # 回补也不含，两头都不接）。collected_at ∈ [last, we] 已保证不与上期报过的重复；
    # 发布在 [ws, we) 的帖本就在主查询里，不会因上界放宽而重复计数。
    # collected_at 是 ISO 带 T（2026-11-06T00:05:01），必须 replace 后才可与空格口径比较
    try:
        return conn.execute(
            "SELECT * FROM posts"
            " WHERE published_at IS NOT NULL AND published_at != ''"
            "   AND published_at >= ? AND published_at < ?"
            "   AND replace(COALESCE(collected_at,''),'T',' ') >= ?"
            "   AND replace(COALESCE(collected_at,''),'T',' ') <= ?"
            " ORDER BY published_at", (lo, we, last, we)).fetchall()
    except sqlite3.OperationalError:
        return []


def _site_health(conn, we: str) -> dict:
    """官媒直采是否在运行（2026-12-03）。

    停摆与「采了但没有」在版面上必须说两句话。历史事故：`ai-sentiment-site` 计划任务
    从未注册成功，11-06 之后四周边一份官媒稿都没入库，而报告照常输出「本期央媒涉晋稿
    0 条，无涉太原稿件」——把「没去看」写成了「没有」，比缺功能更危险。

    两个信号取较差的：最近一次 site_collect 成功运行、最近一条 site 稿件的发布时间。
    任一缺失即视为停摆；都新鲜才允许说「0 条」。
    """
    def _parse(ts):
        try:
            return datetime.fromisoformat(str(ts).replace("T", " "))
        except (TypeError, ValueError):
            return None

    end = _parse(we) or datetime.now()
    last_run = last_ok = last_post = None
    failed_run = False
    try:
        row = conn.execute("SELECT ts, detail FROM run_log WHERE kind = 'site_collect'"
                           " ORDER BY ts DESC LIMIT 1").fetchone()
        if row:
            last_run = row["ts"]
            # 2026-12-03：七家信源全挂时任务照跑、run_log 照写，只写「新增 0 条」。
            # 采集侧现在会追加「全部源抓取失败」标记，据它把这种「跑了但没采到」
            # 与「跑过且没新稿」分开。
            failed_run = "全部源抓取失败" in (row["detail"] or "")
        row = conn.execute("SELECT ts FROM run_log WHERE kind = 'site_collect'"
                           " AND COALESCE(detail,'') NOT LIKE '%全部源抓取失败%'"
                           " ORDER BY ts DESC LIMIT 1").fetchone()
        last_ok = row["ts"] if row else None
    except sqlite3.Error:
        pass
    try:
        row = conn.execute("SELECT MAX(published_at) FROM posts"
                           " WHERE platform = 'site'").fetchone()
        last_post = row[0] if row else None
    except sqlite3.Error:
        pass
    # 主判据是「最近一次成功运行」（任务被停用/注册失败/脚本崩掉都会让这个时间停住）；
    # 稿件时间只在「从来没有运行记录」时兜底（历史手工导入过稿、任务却是空的）。
    # 不取两者最大值：站点连续几天确实没有新稿时，采集仍在跑，不能报成停摆。
    if _parse(last_ok) is not None:
        age = (end - _parse(last_ok)).total_seconds() / 3600.0
        stale = age > SITE_STALE_HOURS
    else:
        ages = [(end - t).total_seconds() / 3600.0
                for t in (_parse(last_run), _parse(last_post)) if t is not None]
        age = max(ages) if ages else None
        stale = age is None or age > SITE_STALE_HOURS
    return {"last_run": last_run, "last_ok": last_ok, "last_post": last_post,
            "age_hours": age, "stale": stale or failed_run, "failed": failed_run}


def _age_text(hours: float | None) -> str:
    """停摆时长的人话表达：按天还是按小时。"""
    if hours is None:
        return "时间未知"
    if hours >= 48:
        return f"{hours / 24:.0f} 天"
    return f"{max(hours, 1):.0f} 小时"


def _site_reason(st: dict) -> str:
    """官媒直采不可用的原因（写进报告，别让读者自己猜）。"""
    if st.get("failed"):
        return "最近一次运行七家信源全部抓取失败"
    if st.get("age_hours") is None:
        return "没有任何成功采集记录"
    return f"最近一次成功采集 {_age_text(st['age_hours'])}前"


def _backfill_stats(conn, day: str, lookback: int = 3) -> tuple[float | None, int]:
    """近 N 期「20:30 快照 → 现在」的回填倍率，用于估算快报的低估程度。

    2026-12-03（窗口四层改造·第一层/第四层）：快报 20:30 生成时，当晚 20:30 之后发布
    的帖还没采，20:30 前发布但采得慢的帖也还没入库。与其让读者把「37 条」当定论，
    不如用历史同口径样本算一个经验倍率：同一窗口（前一日 20:00 ~ 当日 20:30）里，
    「现在能看到的总量」÷「当期 20:30 当时已入库的量」。

    返回 (平均倍率, 有效样本期数)；样本不足返回 (None, 0)。
    """
    total_a = 0
    total_b = 0
    used = 0
    d0 = datetime.fromisoformat(day).replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(1, lookback + 1):
        d = d0 - timedelta(days=i)
        _ws = (d - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S")
        _we = (d + timedelta(hours=20, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        snap = (d + timedelta(hours=20, minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")
        a = conn.execute(
            "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at <= ?"
            " AND collected_at IS NOT NULL AND collected_at <= ?",
            (_ws, _we, snap)).fetchone()["c"]
        b = conn.execute(
            "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at <= ?",
            (_ws, _we)).fetchone()["c"]
        if a >= 20:          # 样本太小（当天采集异常）不参与，避免倍率被 1 帖放大
            total_a += a
            total_b += b
            used += 1
    if not total_a:
        return None, 0
    return total_b / total_a, used


def _maturity_text(conn, day: str, window: str, n_win: int, n_ty: int,
                   n_analyzed: int, cm_judged: int, cm_total: int,
                   full_day: bool = True) -> str:
    """报头「数据成熟度 / 覆盖率」一行（2026-12-03 四层改造第一、二、四层）。

    快报（rolling）：不假装是全天统计——给已入库量、分析覆盖、按历史回填倍率
    估算的最终量与「本期约含百分之几」。
    终版（day）：完整自然日，给分析覆盖率与评论覆盖率，供留档引用。
    """
    cov_a = (n_analyzed / n_ty) if n_ty else 1.0
    if window == "day":
        cov_c = (cm_judged / cm_total) if cm_total else None
        return (f"> 数据覆盖率：窗口内入库 **{n_win}** 帖（属地 {n_ty}），"
                f"已分析 {n_analyzed} 条（**{cov_a:.0%}**）"
                + (f"，评论已判 {cm_judged}/{cm_total}（{cov_c:.0%}）" if cov_c is not None
                   else "，本期无评论样本")
                + "。本版为**完整自然日终版**，数据已由次日全量批回填，可用于留档与汇报")
    ratio, used = _backfill_stats(conn, day)
    if ratio is None:
        return (f"> 数据成熟度：本期窗口已入库 **{n_win}** 帖（属地 {n_ty}），"
                f"已分析 {n_analyzed} 条（{cov_a:.0%}）；回填倍率样本不足，暂不估算最终量。"
                f"本版为「截至发布时刻已知」的快照，**不是全天统计**")
    est = max(n_win, int(round(n_win * ratio)))
    _share = (f"，**本期约含 {n_win / est:.0%}**" if full_day else "（本期尚未截窗）")
    return (f"> 数据成熟度：本期窗口已入库 **{n_win}** 帖（属地 {n_ty}），"
            f"已分析 {n_analyzed} 条（{cov_a:.0%}）；按近 {used} 期同口径回填倍率 "
            f"×{ratio:.2f} 估算，该窗口最终约 **{est}** 帖{_share}。"
            f"本版为「截至发布时刻已知」的快照，**不是全天统计**，完整数据见次日《日报（终版）》")


def build_report(conn, day: str, now: datetime | None = None,
                 payload_out: dict | None = None, window: str = "rolling") -> str:
    """生成舆情报告（markdown）。

    window（2026-12-03 四层改造）：
    - `rolling`（默认，20:30 快报）：统计窗口 = 发布时间 [前一日 20:00, 当日 20:30]，
      与前后各期首尾相接、互不重叠；报头标注数据成熟度与回填估算。
    - `day`（次日终版）：统计窗口 = 完整自然日 [当日 00:00, 当日 23:59:59]，
      数据已由次日 00:00 全量批回填，是给决策留档的权威版本。

    2026-11-06 口径修订（用户拍板）：滚动 24 小时窗口，与前后各期首尾相接、互不重叠。
    旧口径（自然日 [当日 00:00, now)，2026-10-27 定）有两个永久漏斗：① 20:30 晚报生成后
    才发布的帖，次日窗口从 00:00 起接不住；② 晚间发布、跨零点才采集入库的帖
    （2026-11-05 17:59 发布 / 次日 00:05 采集）两边窗口都不含。现由两处补齐：
    滚动窗口覆盖当天 20:00 前发布的内容；_late_posts()「补采回补」把上期晚报生成后
    才入库、发布在上一期窗口内的属地帖并回本期（报告头标注 + 文末明细）。

    payload_out（2026-10-22）：传入空 dict 时，额外把本报告的结构化数据填进去
    （概览 KPI / 负面事件 / 热点事件 / 热搜分档 / 研判），供 Web 页面直接渲染。
    markdown 与页面取自同一次计算，不存在「两套口径」。解析失败时 payload 留空，
    页面自动只用 markdown 降级渲染。
    """
    now = now or datetime.now()
    _hot_rise_lines: list[str] = []
    _hot_rise_hits: list[dict] = []
    # 事件级评论聚合分析（2026-11-16）：event_comments.py 出报前落表，这里按 eid 读最新
    _load_cm_analysis(conn, day)
    _load_topic_links(conn, day)
    _load_profile_links()
    day_start = datetime.fromisoformat(day).replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)          # 次日 00:00（不含）
    # 2026-11-06 口径修订（用户拍板）：晚报窗口 = 滚动 24h [前一日 20:00, 当日 20:00)。
    # 与前后各期首尾相接、互不重叠，且覆盖到「晚报 20:30 生成」之前的完整一天。
    # 旧口径（自然日 [当日 00:00, now)）有两个漏斗：① 20:30~24:00 发布的帖当晚报完才发、
    # 次日窗口又从 00:00 起 → 永远漏；② 晚间发布、跨零点才入库的帖（如 2026-11-05
    # 17:59 发布、次日 00:05 采集的「太原学校招聘薪酬为0」）两边窗口都接不住。
    # 2026-12-01 P0：窗口终点 20:00 → 20:30，与晚报 20:30 生成时刻对齐。
    # 旧终点下「发布 ∈ [20:00, 生成时刻)」的帖两头都不接：本期窗口不含（published_at > we），
    # 补采回补也不含（_late_posts 只回看 published_at < ws）→ 当晚爆发的热点整期消失
    # （11-29 宠物狗事件 28 帖中 10 帖发布于此区间，当日热度最高事件在晚报全程隐身）。
    # 次日全量批窗口 [前日00:00, 今日00:00) 会再采到这批帖，但下期晚报窗口从当日 20:00
    # 起同样不含它们——本修复同时堵住这条永久漏报路径。
    if window == "day":
        # 终版（2026-12-03）：完整自然日，次日 00:00 全量批之后生成，数据基本齐。
        w_start = day_start
        w_end = day_start + timedelta(days=1) - timedelta(seconds=1)
        full_day = True
    else:
        w_start = day_start - timedelta(hours=4)
        w_end_cap = day_start + timedelta(hours=20, minutes=30)
        w_end = min(w_end_cap, now)
        if w_end < w_start:
            w_end = w_start
        full_day = w_end >= w_end_cap - timedelta(seconds=1)
    ws = w_start.strftime("%Y-%m-%d %H:%M:%S")
    we = w_end.strftime("%Y-%m-%d %H:%M:%S")

    posts = conn.execute(
        "SELECT * FROM posts"
        " WHERE published_at IS NOT NULL AND published_at != ''"
        " AND published_at >= ? AND published_at <= ? ORDER BY published_at",
        (ws, we)).fetchall()
    excl = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at IS NULL OR published_at = ''").fetchone()["c"]

    # ---- 补采回补（2026-11-06）：上期晚报生成后才入库的「窗口之前发布」帖 ----
    # 只并入属地帖（避免把历史外地帖算进本期采集量）；这批帖在报告头显式标注，
    # 并进入情感分布/事件/预警/热点榜的全部计算，确保单源突发热点不漏报。
    # 终版（window='day'）不做回补：完整自然日的迟到帖在次日全量批后已基本入库，
    # 再并入「窗口之前发布」的帖会把别的日子算进来。
    late_rows = [] if window == "day" else _late_posts(conn, ws, we)
    late_ty = [p for p in late_rows if is_shudi_text(p["content"] or "")]
    if late_ty:
        posts = list(posts) + late_ty

    # ---- 属地过滤：报告只聚焦「太原属地相关」帖子（正文命中属地词）----
    # 搜索关键词（keyword）不作为属地证据——否则「太原曝光/太原」等搜索词会把
    # 全国性热帖误判为太原属地（历史噪声来源，见 2026-08-27 用户反馈）。
    ty_posts = [p for p in posts if is_shudi_text(p["content"] or "")]
    non_ty = len(posts) - len(ty_posts)

    # 采集渠道分桶（2026-10-27）：属地率的分子分母按「采集关键词类型」拆开，
    # 只用本地定向词桶算「定向命中率」，才是跨日可比的采集质量指标。
    # 混算时这个数会随当日跑了哪批词在 5.7%~75.7% 之间跳 13 倍（见 crawl_common 注释）。
    # 注意：属地一律取本报告的判定结果（is_shudi_text），不读 posts.is_local——
    # 后者是批次物化的，窗口内新帖可能还没标记（NULL），混用会让两个数对不上。
    _ty_ids = {p["id"] for p in ty_posts}
    ch_stats = channel_stats([{"keyword": p["keyword"],
                               "is_local": 1 if p["id"] in _ty_ids else 0} for p in posts])
    ch_local = ch_stats[CHANNEL_LOCAL]
    ch_media = ch_stats[CHANNEL_MEDIA]
    ch_paired = ch_stats[CHANNEL_PAIRED]
    ch_generic = ch_stats[CHANNEL_GENERIC]
    hit_rate = ch_stats["local_hit_rate"]

    # ---- 渠道大类分计（2026-11-06 官媒直采）----
    # 官媒（platform='site'）与自媒体（wb/dy/tt/xhs）并列入库，报告主口径仍是「综合」，
    # 这里只做分计：概览给一行构成、第四节给「央媒看太原」单列。
    # 口径统一用报告自己的属地判定（is_shudi_text 结果），不读 posts.is_local（批次物化、可能为 NULL）。
    _src_meta = {r["source_id"]: (r["name"], r["tier"] or "")
                 for r in conn.execute("SELECT source_id, name, tier FROM sources")}

    def _tier_of(p) -> str:
        """稿件档位：优先稿件级 source_tier（山西新闻网按来源报纸分档），再回退信源档。

        2026-11-06：山西新闻网一站聚合《山西日报》《山西晚报》与各市党报，
        只按 source_id 判会把「太原日报」的稿算成省媒，混淆省/市口径。
        """
        try:
            t = p["source_tier"]
        except (IndexError, KeyError):
            t = None
        return t or _src_meta.get(p["source_id"] or "", ("", ""))[1]

    site_posts = [p for p in posts if p["platform"] == "site"]
    site_local = [p for p in site_posts if p["id"] in _ty_ids]
    tier_counts: dict[str, int] = {}
    central_posts: list = []
    for p in site_local:
        _tier = _tier_of(p)
        tier_counts[_tier] = tier_counts.get(_tier, 0) + 1
        if _tier == "央媒":
            central_posts.append(p)
    central_posts.sort(key=lambda p: p["published_at"] or "", reverse=True)
    self_local_n = len(ty_posts) - len(site_local)
    central_fetched = sum(1 for p in site_posts if _tier_of(p) == "央媒")

    # 事件聚类（events.json 同窗口产物；缺失/过旧/为空 → 实时归组，再失败则逐帖降级）
    posts_by_id = {p["id"]: p for p in ty_posts}
    # 事件级属地继承（2026-11-09）：成员来源用全窗口帖（含非属地）——LLM 归组看内容，
    # 归进来的无属地词帖（转载/外地网友评本地事件）不再被属地过滤静默剔除。
    # 验收仍按 posts_by_id：事件须含 ≥1 属地成员；全非属地事件整条丢弃。
    ev_posts_by_id = {p["id"]: p for p in posts}
    evs_ok, evs = _load_events(conn, day, now, posts_by_id, ws,
                               ev_posts_by_id=ev_posts_by_id)
    evs_src = "events.json" if evs_ok else ""
    if not evs_ok:
        # 2026-10-22：events.json 由批次产物生成，晚报常在 8 小时后（文件过期）才跑，
        # 导致「热点事件」退化成帖子排行榜——真正的多帖同事件判不出来。
        # 这里补一次实时归组（一次 LLM 调用，失败/不可用即返回 None，绝不阻断报告）。
        try:
            from crawl_common import window_events
            # 用 w_end（不是 now）：回溯生成历史日期时，归组窗口不能被拉到今天，
            # 否则会把窗口外的帖子并进事件成员表（帖不在报告口径内却带着链接出现）。
            # window_events 的 end 是开区间（published_at < end），故 +1s 与报告闭区间对齐。
            ev_end = min(day_end, w_end + timedelta(seconds=1))
            fresh = window_events(conn, w_start, ev_end, top_n=80)
        except Exception as exc:  # noqa: BLE001 —— 归组不可用 → 单帖降级
            print(f"[report] 实时事件归组不可用，按单帖展示: {exc}")
            fresh = None
        if fresh:
            evs = []
            for e in fresh:
                members = e["posts"]
                evs.append({
                    "name": str(e.get("name") or "未命名事件")[:30],
                    "sentiment": str(e.get("sentiment") or ""),
                    "risk": str(e.get("risk") or ""),
                    "summary": str(e.get("summary") or ""),
                    "suggestion": str(e.get("suggestion") or ""),
                    "owner": _owner_vote(conn, [m["id"] for m in members],
                                         e.get("owner")),
                    "heat": sum(_heat(m) for m in members),
                    "post_count": len(members),
                    "inherited_n": sum(1 for m in members if m["id"] not in posts_by_id),
                    "platforms": e.get("platforms") or "",
                    "first_ts": min(str(m.get("published_at") or "") for m in members),
                    "posts": members,
                })
            evs.sort(key=lambda x: x["heat"], reverse=True)
            evs_ok = True
            evs_src = "实时归组"
            print(f"[report] events.json 过期，已实时归组 {len(evs)} 个多帖事件")

    # 热榜信号（2026-09 B 改造）：窗口内同城热搜快照 → 事件综合热度加权 + 热搜话题并入热点事件。
    # hot_topics 无数据时 signals={} → 全部热榜维度自动隐身，报告与旧口径一致。
    # 2026-10-22 P3：同城榜含本地流量池推送的域外话题，先按 classify_hot_topic 分档
    # （ty 太原 / prov 山西省内 / out 域外），只有 ty/prov 参与热榜加权；
    # 分档需要「该话题下有属地帖」作铁证，故信号与话题聚合统一放到下文（analyzed 之后）。
    signals = load_hot_signals(conn, ws, we)

    # 窗口内属地相关帖子的评论抽样（P2-2）：分 hot/rand/ride 三档，不合并统计。
    # 历史评论无记录 → 按「已判 X/Y」呈现，不假装全量。
    cm_sample = _comment_sample(conn, [p["id"] for p in ty_posts])
    comments_n = cm_sample["total"]
    # 平台侧标称评论数（2026-11-09 P2-4）：posts.comment_count 是采集快照里平台给的数字，
    # 与「库里真正抓到的评论行」是两回事——报告必须两个都给，否则「评论 16 条」会被误读成
    # 「这个窗口只有 16 条评论」（实测 11-07 窗口标称 3079 条）。
    plat_cm = sum(_cc(p) for p in ty_posts)
    cm_judged = cm_sample["judged"]
    cm_dist = {"pos": 0, "neg": 0, "neu": 0}
    for _d in cm_sample["by_kind"].values():
        for _s, _n in _d.items():
            if _s in cm_dist:
                cm_dist[_s] += _n

    # 报头延后到情感分布之后：数据成熟度/覆盖率需要「已分析条数」，
    # 而 analyzed 在上面的 dist 计算里才拿到（2026-12-03）。

    # ---- 情感分布（概览/负面/热点都要用，先算）----
    dist = {"pos": 0, "neg": 0, "neu": 0}
    analyzed: dict[str, dict] = {}
    ids = [p["id"] for p in ty_posts]   # 属地帖 id（情感分布/分析闸的取样域）
    if ids:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            if chunk:
                qm = ",".join("?" * len(chunk))
                for row in conn.execute(f"SELECT * FROM analyses WHERE post_id IN ({qm})", chunk):
                    s = (row["sentiment"] or "neu").lower()
                    dist[s if s in dist else "neu"] += 1
                    analyzed[row["post_id"]] = dict(row)
    total_a = sum(dist.values())
    # ---- 分析闸（2026-10-27）：覆盖率不足 → 「无负面」其实是「没看过」----
    cov = (total_a / len(ty_posts)) if ty_posts else 1.0
    gate_ok = (not ty_posts) or (cov >= ANALYSIS_MIN_COVER)
    if not gate_ok:
        print(f"[report] 分析闸触发：属地帖 {len(ty_posts)} 条，已分析 {total_a} 条"
              f"（覆盖率 {cov:.0%} < {ANALYSIS_MIN_COVER:.0%}）→ 负面研判降级为「不可用」")

    # ---- 报头（2026-12-03 四层改造）：标题分流 + 统计窗口 + 数据成熟度/覆盖率 ----
    if window == "day":
        _title = f"# 太原舆情日报（终版） · {day}"
        _win_label = "完整自然日，00:00 ~ 24:00，已由次日全量批回填"
    else:
        _title = f"# 太原舆情快报 · {day}（20:30 版）"
        _win_label = ("滚动 24.5 小时口径（前一日 20:00 ~ 当日 20:30），与前后各期首尾相接、互不重叠"
                      if full_day else
                      f"滚动 24.5 小时口径，本期截至 {we[11:16]}，此后内容归入下一期")
    lines = [_title, "",
             f"> 统计窗口：发布时间 **{ws[:16]} ~ {we[:16]}**（{_win_label}）",
             _maturity_text(conn, day, window, len(posts), len(ty_posts), total_a,
                            cm_sample["judged"], cm_sample["total"], full_day)]
    if late_ty:
        lines.append(f"> 补采回补：另有 **{len(late_ty)}** 条帖子发布于本期窗口之前、"
                     f"上期快报生成后才采集入库，已并入本期（避免漏报），明细见文末")
    if excl:
        lines.append(f"> 注：另有 {excl} 条库内帖子发布时间未知，未计入本报告")
    lines.append(f"> 热度说明：热度 = 互动（点赞+评论+转发）+ 报道加权（事件帖数-1）×{REPORT_WEIGHT}"
                 f" + 热榜加权（同城热搜 Top10 +{HOT_BONUS_TOP10}／其余 +{HOT_BONUS_REST}）；"
                 f"互动多与报道多都计入热度")
    for _al in _wb_city_alert():
        lines.append(f"> {_al}")
    try:
        for _al in _crawl_health_alerts(conn, ws, we):
            lines.append(f"> ⚠️ **采集健康**：{_al}")
    except Exception as exc:  # noqa: BLE001 —— 健康行不可用不影响出报
        print(f"[report] 采集健康告警不可用: {type(exc).__name__}: {exc}")
    for _al in _resurgence_alerts(conn, day):
        lines.append(f"> ⚠️ **二次发酵**：{_al}")
    _hot_rise_lines, _hot_rise_hits = _hot_rise_alerts(conn, day)
    for _al in _hot_rise_lines:
        lines.append(f"> 🔺 **热度快速上升**：{_al}")
    lines.append("")

    # ---- 同城热搜话题聚合（2026-10-22）：话题 → 属地帖，供「并入热点事件」使用 ----
    # 话题只要有属地帖命中，就以该话题为一条事件进入第二节；榜上话题无属地帖覆盖时
    # 折叠成脚注，读者仍能看到「官方榜在热什么」，但不会被当成事件、也不参与加权。
    topic_posts: dict[str, list] = {}
    if signals:
        for p in ty_posts:
            s = _post_hot(p, signals)
            if s:
                topic_posts.setdefault(s["keyword"], []).append(p)
        for kw, sig in signals.items():
            sig["level"] = classify_hot_topic(kw, len(topic_posts.get(kw, [])))
        n_out = sum(1 for v in signals.values() if v["level"] == "out")
        if n_out:
            print(f"[report] 同城热搜属地分档：{len(signals)} 个话题中 {n_out} 个为域外流量池，"
                  f"不计热榜加权（报告内折叠展示）")
    kw_hit = {kw: len(ps) for kw, ps in topic_posts.items()}
    snap_t, board = load_hot_board_latest(conn, ws, we) if signals else ("", [])
    # 热榜转采台账（2026-10-27 P2-1）：区分「榜上话题我们没去采」与「采了但没有属地帖」。
    # 两者的处置完全不同 —— 前者是采集缺口（该补），后者是话题本身不含太原信息（正常）。
    # 没有这张表时只能笼统写「本地暂无帖覆盖」，读者无法判断是漏采还是本就无帖。
    crawl_log = hot_crawl_seen(conn, "太原") if signals else {}
    in_scope, off_scope = [], []
    for s in board:
        kw = _norm_kw(s["keyword"])
        lvl = classify_hot_topic(kw, kw_hit.get(kw, 0))
        (off_scope if lvl == "out" else in_scope).append((s, lvl))

    # ---- 1. 概览（帖子/评论/情感/热搜各一行；明细全在第二、三节）----
    if not ty_posts:
        lines += ["> ⚠️ 统计窗口内无太原属地相关社媒帖子（可能登录态失效、采集任务未运行或新帖较少）。", ""]
    by_pf: dict[str, int] = {}
    for p in posts:
        by_pf[p["platform"]] = by_pf.get(p["platform"], 0) + 1
    pf_txt = " ｜ ".join(f"{PLATFORM_NAME.get(k, k)} {v} 帖" for k, v in by_pf.items()) or "-"
    # 停采平台标注（2026-10-22）：让读简报的人知道「某平台 0 帖」是主动停采、不是故障
    _off = sorted(platform_switch.disabled())
    if _off:
        pf_txt += "；已停采：" + "、".join(PLATFORM_NAME.get(p, p) for p in _off)
    lines += ["## 一、概览", "",
              f"- 窗口内帖子 **{len(posts)}** 条（{pf_txt}）",
              f"- 其中太原属地相关（正文命中属地词）**{len(ty_posts)}** 条，"
              f"另有 {non_ty} 条未命中属地（全国性内容/其他城市），不计入后续章节"]
    # 官媒/自媒体分栏（2026-11-06）：口径是「属地帖」，不含被折叠的省内外地稿；
    # 官媒再按 tier 拆央媒/省媒/市媒，让读者一眼看出「今天的属地信息里有多少来自官媒口径」。
    # 2026-12-03：改成恒定输出。旧写法只在 site_posts 非空时打印，直采停摆时整行消失，
    # 「没采」就被读成「官媒没报道」；现在停摆时显式标警并说明口径。
    _site = _site_health(conn, we)
    _tier_txt = " · ".join(f"{k or '未分级'} {v}" for k, v in
                           sorted(tier_counts.items(), key=lambda kv: -kv[1])) or "无"
    if _site["stale"]:
        lines.append(f"- 渠道构成（属地）：⚠ **官媒直采未在运行**（{_site_reason(_site)}），"
                     f"本期官媒 {len(site_local)} 条不能反映官媒报道情况"
                     f" ｜ 自媒体 **{self_local_n}** 条（微博/抖音/头条等）")
    elif site_posts:
        lines.append(f"- 渠道构成（属地）：官媒 **{len(site_local)}** 条（{_tier_txt}）"
                     f" ｜ 自媒体 **{self_local_n}** 条（微博/抖音/头条等）")
    else:
        lines.append(f"- 渠道构成（属地）：官媒 **0** 条（本期确无相关稿件）"
                     f" ｜ 自媒体 **{self_local_n}** 条（微博/抖音/头条等）")
    lines += [
              (f"- 采集渠道：本地定向词 **{ch_local['posts']}** 帖（属地 {ch_local['local']}，"
               f"**定向命中率 {hit_rate:.0%}**）· 媒体账号词 {ch_media['posts']} · "
               f"需伴随地标词 {ch_paired['posts']} · 通用主题词/热榜 {ch_generic['posts']}"
               if hit_rate is not None else
               "- 采集渠道：本窗口无「本地定向词」采集（全部来自通用主题词/热榜），"
               "定向命中率不可计算"),
              f"- 窗口内相关评论 **{comments_n}** 条（仅属地相关帖子；平台侧标称 "
              f"{plat_cm} 条，**采集覆盖 {comments_n * 100 // max(plat_cm, 1)}%**，"
              f"差额为平台折叠/未补采部分，非「无人讨论」）"]
    if comments_n and cm_judged:
        # P2-2：抽样估计。绝不把「已判 M 条」的分布写成「评论区 X%」——分母是全量评论
        # 时那是造假，分母是样本时必须标出抽样方式。两档差 <15pp 合并报（实测两档无
        # 显著差异，分开列只是噪音）；≥15pp 才拆开并以随机档为准。
        n_j = max(cm_judged, 1)
        # 全量判定档（2026-12-04）：分层采集 + 全量判后，'all' 档就是全部评论，
        # 再写「抽样估计」是低估口径。判据：'all' 档已判条数≥已判总数 90%。
        _all_n = sum((by_kind := cm_sample["by_kind"]).get("all", {}).values())
        full_judged = bool(_all_n) and _all_n >= cm_judged * 0.9
        head = (f"- 评论情绪（**全量判定**；属地域内共 {comments_n} 条评论，"
                f"已判 {cm_judged} 条 = {cm_judged / max(comments_n, 1):.0%}）："
                if full_judged else
                f"- 评论情绪（**抽样估计**，非全量；属地域内共 {comments_n} 条评论，"
                f"已判 {cm_judged} 条 = {cm_judged / max(comments_n, 1):.0%}）：") + (
                f"🟢 正面 {cm_dist['pos'] * 100 // n_j}%"
                f" · ⚪ 中性 {cm_dist['neu'] * 100 // n_j}%"
                f" · 🔴 负面 {cm_dist['neg'] * 100 // n_j}%")
        gap = cm_sample.get("gap_pp")
        by = cm_sample["by_kind"]

        def _rate(kind: str) -> tuple[str, int]:
            d = by.get(kind) or {}
            n = sum(d.values())
            return (f"{d.get('neg', 0) / n:.0%}" if n else ""), n

        if gap is not None and abs(gap) >= 15:
            hot_txt, hot_n = _rate("hot")
            rand_txt, rand_n = _rate("rand")
            lines.append(head + " —— ⚠️ **两档不一致，上面这个数不能用**")
            lines.append(
                f"  - 高赞档 {hot_n} 条负面 {hot_txt}，随机档 {rand_n} 条负面 {rand_txt}"
                f"（差 {abs(gap)} 个百分点）：本期高赞位与尾部评论情绪明显分化，"
                f"**判读以随机档 {rand_txt} 为准**（随机抽取不受点赞排序影响）。")
        else:
            note = ""
            hot_txt, hot_n = _rate("hot")
            rand_txt, rand_n = _rate("rand")
            if hot_n >= 5 and rand_n >= 5:
                note = (f"（高赞档负面 {hot_txt} vs 随机档 {rand_txt}，差 {gap:+d}pp，"
                        f"未见点赞偏倚，故合并报）")
            lines.append(head + note)
        if cm_sample["asks"]:
            lines.append("  - 评论区集中诉求："
                         + " ｜ ".join(f"{a}（{n}）" for a, n in cm_sample["asks"][:3]))
    elif comments_n:
        lines.append("- 评论情绪：（本期无评论抽样样本，随每日评论分析逐步覆盖）")
    if not gate_ok:
        lines.append(
            f"- 🔴 **分析链异常**：属地帖 **{len(ty_posts)}** 条，有分析结果 **{total_a}** 条"
            f"（覆盖率 {cov:.0%}，下限 {ANALYSIS_MIN_COVER:.0%}）。本期**情感分布 / 风险等级 /"
            f" 负面研判均不可用**；第二节的「无负面」不代表无风险，请先查 vLLM 与 "
            f"`analyses` 表最新时间。")
        if total_a:
            lines.append(
                f"　└ 仅就 {total_a} 条已分析帖的分布（不可外推）：🟢 正面 {dist['pos']}"
                f"  🔴 负面 {dist['neg']}  ⚪ 中性 {dist['neu']}；未分析 {len(ty_posts) - total_a} 条")
    elif total_a:
        lines.append(
            f"- 情感（属地帖）：🟢 正面 {dist['pos']}（{dist['pos'] * 100 // max(total_a, 1)}%）"
            f"  🔴 负面 {dist['neg']}（{dist['neg'] * 100 // max(total_a, 1)}%）"
            f"  ⚪ 中性 {dist['neu']}（{dist['neu'] * 100 // max(total_a, 1)}%）"
            f"　已分析 {total_a}/{len(ty_posts)}")
    else:
        lines.append("- 情感（属地帖）：（窗口内无分析结果，可能 vLLM 未就绪）")
    lines.append("")

    # ---- 事件池（2026-10-22 重构）----
    # 三类事件统一建池，第二、三节都从这里取，避免「热搜」和「事件」各说各话：
    #   ① 多帖归组（events.json，LLM 把多篇稿件合成一个事件）
    #   ② 热搜话题（同城榜话题 + 命中该话题的属地帖；此前是概览里一张孤立对照表）
    #   ③ 单帖（未被①②覆盖的属地帖，按热度排）
    # 去重优先级 ①>②>③：一个帖子只归属一条事件，避免同一内容在三类里重复出现。
    TOP_N = 20
    # 单帖占位上限（2026-10-27）：热点事件表原本按综合热度硬排，单帖（150+ 条、热度个位）
    # 会靠数量把真正的多帖事件和持续事件挤出前 20，榜单看起来每天都是全新的一批小事。
    # 改为「多帖事件 + 热搜话题优先占位，单帖只补位且最多 SINGLE_QUOTA 条」。
    SINGLE_QUOTA = 10
    llm_evs = evs if evs_ok else []
    llm_pids: set[str] = set()
    for e in llm_evs:
        # 2026-11-06：events.json 里的单帖高热事件（single=True/仅 1 帖）标「单帖」，
        # 不能冒充「多帖归组」——读者据此判断事件是否多源扩散。
        # 2026-12-09：老事件当天只进来 1 帖时不能标「单帖」。金屋大厦火灾第 13 天只剩
        # 1 条监控视频帖，累计 230 帖，标成「单帖」会让读者以为这是当天冒出来的孤立帖。
        # 只有「当日新建且只有 1 帖」才算单帖。
        _single = (e.get("post_count") == 1 or e.get("single"))
        if _single and int(e.get("day_index") or 1) > 1:
            _single = False          # 老事件当天只进来 1 帖，仍是「多帖归组」
        e["source"] = "单帖" if _single else "多帖归组"
        # 2026-12-08：事件名规范化（去句末标点、截断）。LLM 常把整句摘要当名字，
        # 近 100 个负面事件里 31 个带句号、超 40 字，标题栏和台账读起来像正文。
        e["name"] = _norm_ev_name(e.get("name"))
        llm_pids.update(p["id"] for p in e["posts"])
    # 事件级属地继承（2026-11-09）：LLM 归组看内容，正文无属地词的帖（转载/外地
    # 网友评本地事件）随已确认属地的事件并入展示；属地区统计（ty_posts 口径）不变。
    inherited_posts = [p for e in llm_evs for p in e.get("posts", [])
                       if p["id"] not in posts_by_id]
    topic_evs: list[dict] = []
    # 第一轮：词面规则（名称相似度 + 显著词重叠）能接住的直接并入
    deferred: list[tuple] = []
    for kw, ps in sorted(topic_posts.items(), key=lambda kv: -sum(_heat(p) for p in kv[1])):
        ps_rest = [p for p in ps if p["id"] not in llm_pids]
        if not ps_rest:
            continue
        mate = _topic_match(kw, llm_evs)
        if mate is not None:
            # 同一事件已被归组拿走大部分帖 → 余帖并入，不另起一行
            _absorb(mate, ps_rest)
            llm_pids.update(p["id"] for p in ps_rest)
            continue
        deferred.append((kw, ps, ps_rest))
    # 第二轮（2026-11-10）：词面接不住的话题，一次 LLM 调用做语义归属；
    # LLM 不可用时照旧各自成行（不劣于修复前）。
    assigned = _topic_llm_assign(deferred, llm_evs)
    for kw, ps, ps_rest in deferred:
        mate = assigned.get(kw)
        if mate is not None:
            _absorb(mate, ps_rest)
            llm_pids.update(p["id"] for p in ps_rest)
            continue
        topic_evs.append(_topic_event(kw, ps_rest, signals[kw], analyzed))
    topic_pids = {p["id"] for e in topic_evs for p in e["posts"]}
    rest = [p for p in ty_posts if p["id"] not in llm_pids and p["id"] not in topic_pids]
    singles_all: list[dict] = []
    for p in rest:
        e = _single_event(p, analyzed.get(p["id"]))
        e["source"] = "单帖"
        singles_all.append(e)
    # 负面单帖相关度复核（2026-12-08）：analysis_review 由 scripts/negative_relevance.py
    # 生成，A 属地铁证 / B 有主体或诉求 / C 都没命中（疑似误判）。只用于排序和灰标，
    # 不删条目——「没点名但真有事」的帖不能因为过滤掉了就消失。
    _REL: dict[str, str] = {}
    try:
        for _r in conn.execute("SELECT post_id, verdict FROM analysis_review"):
            _REL[str(_r["post_id"])] = str(_r["verdict"])
    except sqlite3.Error:
        pass

    def _rel_of(e: dict) -> str:
        return _REL.get(str(_pv((e.get("posts") or [{}])[0], "id")), "")

    pool = llm_evs + topic_evs + singles_all
    # 综述类事件不上榜（2026-12-11）：digest=1 是「多起/多地火灾」这种合集，没有单一
    # 主体和地点，进负面榜会写成一条派不出去的待办，还把它和单场事故并列成「又烧了一场」。
    # 口径是「撤榜不删数据」：话题热度仍在，只是不算作可处置事件。
    try:
        _digest_eids = {int(r[0]) for r in conn.execute(
            "SELECT id FROM events WHERE COALESCE(digest,0)=1")}
        if _digest_eids:
            pool = [e for e in pool if not (
                str(e.get("eid") or "").isdigit() and int(e.get("eid")) in _digest_eids)]
    except sqlite3.Error:
        pass
    # 单帖事件的「名字」其实就是帖文首句，常带句号（2026-12-08）：表格里和归组事件
    # 并排时更像正文。统一过一遍 _norm_ev_name（不动话题名，榜上标题要原样）。
    for _e in singles_all:
        if _e.get("source") == "单帖":
            _e["name"] = _norm_ev_name(_e.get("name"))
    if signals:
        apply_hot(pool, signals)

    # ---- 事件生命周期标注（2026-10-27）----
    # 旧口径下每期都在当期帖子上重跑 LLM 聚类，事件名由模型临时起、无 id，于是同一件
    # 真实事件每天换个名字出现、当天没新帖就整条消失（晋祠银杏 10-25 仅 4 帖 → 整条不见）。
    # 事件台账（pipeline/event_lifecycle.py）给出「首现日 / 第几天 / 本期新增」，让跨期
    # 可辨认；同时把「近 7 天仍在延续、本期无新帖」的事件单独捞出来（track_items），
    # 这才是回答「前天那件事今天怎么样了」的地方。台账不可用不影响报告生成。
    track_items: list[dict] = []
    ledger_items: list[dict] = []
    try:
        from event_lifecycle import (annotate as _lc_annotate, tracking as _lc_tracking,
                                     ledger as _lc_ledger)
        _lc_annotate(conn, day, llm_evs)
        _apply_stable_name(llm_evs)
        # 热搜话题行也接台账（2026-10-27）：榜上话题常常就是某件持续事件的当日发酵
        # （如 10-26「#在太原邂逅宇宙级浪漫#」= 火箭事件第 3 天）。不接台账的话它会
        # 以「-」出现在榜上，同时在延续追踪里再以事件身份出现一次，同一件事被读成两件。
        # 注意话题行的标题仍取话题原文（它代表的是「榜单在热什么」），只补持续天数。
        _lc_annotate(conn, day, topic_evs)
        # 同台账 eid 合行（2026-11-10）：台账把两条事件判为同一真实事件时
        # （典型：单帖高热事件匹配到昨日已收编的帖），并入多帖事件主体，不另出一行。
        llm_evs = _merge_same_eid(llm_evs)
        _kept_topics = []
        for te in topic_evs:
            _eid = te.get("eid")
            _mate = next((e for e in llm_evs if _eid and e.get("eid") == _eid), None)
            if _mate is not None:
                _absorb(_mate, te.get("posts", []))
                continue
            _kept_topics.append(te)
        topic_evs = _kept_topics
        pool = llm_evs + topic_evs + singles_all
        track_items = _lc_tracking(conn, day)
        ledger_items = _lc_ledger(conn, day)
        # 事件时间线缓存（2026-12-04）：台账、负面、热点、关注四个板块共用一份，
        # 同一条事件只算一次（timeline 要扫成员帖正文抽日期，重复算会拖慢出报）。
        _TL_FULL: dict = {}

        def _tl_full(eid, status=None):
            if not eid:
                return None
            key = (eid, status)
            if key not in _TL_FULL:
                try:
                    from event_timeline import timeline as _tb
                    _TL_FULL[key] = _tb(conn, int(eid), day, status)
                except Exception as exc:  # noqa: BLE001 —— 时间线不可用不影响出报
                    print(f"[report] 事件时间线不可用({eid}): {type(exc).__name__}: {exc}")
                    _TL_FULL[key] = None
            return _TL_FULL[key]

        def _tl_br(t):
            try:
                from event_timeline import brief as _tbr
                return _tbr(t) if t else {}
            except Exception:
                return {}

        def _tl_nodes(nodes, n):
            try:
                from event_timeline import trim_nodes
                return trim_nodes(nodes, n)
            except Exception:
                return nodes[:n]

        def _with_tl(e: dict) -> dict:
            """事件卡挂时间线：页面弹层里展开「关键节点」。"""
            e = dict(e)
            _t = _tl_full(e.get("eid"), e.get("status") or None)
            if _t:
                e["tl"] = _tl_br(_t)
            return e
        # 事件时间线（2026-12-04）：点进一条事件应能看到「哪天起、哪天上的热搜、
        # 官方什么时候表态、哪天量掉下来」。抽不到就不出现，不推断补位。
        try:
            for _v in ledger_items:
                _t = _tl_full(_v["eid"], _v.get("status"))
                _v["tl"] = _t
                _v["tl_brief"] = _tl_br(_t) if _t else {}
        except Exception as exc:  # noqa: BLE001 —— 时间线不可用不影响台账
            print(f"[report] 事件时间线不可用: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 —— 台账缺失/未回填的日期照常出报告
        print(f"[report] 事件生命周期标注不可用: {type(exc).__name__}: {exc}")

    # ---- 2. 负面舆情事件（负面 ∧ 太原属地）+ 关注事件（负面但事件主体非本地）----
    # 2026-08-31（文燕帖事故修复）：负面舆情只收「事件主体发生在太原属地」的负面——
    # 属地判定第二道闸 analyses.is_local_issue；显式非属地（=0）降级进「关注事件」
    # 子节（仍需知晓、不当作本地风险）；未判定（NULL）保守留在负面舆情。
    # 2026-10-22：负面池改为从统一事件池筛（多帖 + 热搜话题 + 单帖），
    # 热搜上的负面话题不再只出现在热点表里、却漏掉负面章节。
    neg_all = [e for e in pool if ("负面" in e["sentiment"] or "争议" in e["sentiment"])]
    neg_local = [e for e in neg_all if not _event_nonlocal(e, analyzed)]
    watch_evs = [e for e in neg_all if _event_nonlocal(e, analyzed)]
    # 单帖仍按热度门槛收敛（近零互动的负面单帖噪声大），多帖/热搜话题事件不设门槛
    # 2026-12-08 补：未进主榜的低热单帖不再只报个数，收进 low_evs 供页面展开看明细
    # （原状：文案说「18 条未展示」，读者在页面上一条也点不开）。
    low_evs: list[dict] = []
    kept: list[dict] = []
    for e in neg_local:
        # 0 互动的留给后面的 _split_zero_heat 单独一档（2026-12-08：原来这里
        # 用 <WARN_MIN_HEAT 会先把 0 互动的也吞进低热档，页面两个折叠块口径交叉）
        if (e.get("source") == "单帖" and 0 < e["heat"] < WARN_MIN_HEAT
                and not str(e.get("risk") or "").startswith("高")
                and not e.get("hot")):
            low_evs.append(e)
            continue
        kept.append(e)
    # 同名单帖合并（2026-12-08）：同一件事被拆成两条「单帖」时会以完全相同的名字
    # 各占一行（12-07「实名举报北京升运建筑公司拖欠农民工工资」出现两次）。
    _seen_single: dict[str, dict] = {}
    _dedup: list[dict] = []
    for e in kept:
        if e.get("source") == "单帖":
            _k = re.sub(r"\s+", "", str(e.get("name") or ""))
            _hit = _seen_single.get(_k)
            if _hit is not None:
                continue
            _seen_single[_k] = e
        _dedup.append(e)
    kept = _dedup
    # 同一件事被 LLM/单帖拆成多条 → 按实体、标题公共片段、同文正文并回一条
    kept = _merge_same_story(kept)
    # 0 互动的不进主榜，单列「低互动线索」（2026-12-08）
    kept, zero_evs = _split_zero_heat(kept)
    if kept:
        # 负面上榜后再合并一次：并完帖数变多，命名/排序按合并后的口径
        kept.sort(key=_ev_heat, reverse=True)
    single_cnt = sum(1 for e in kept if e.get("source") == "单帖")
    warn_evs = sorted(
        [e for e in kept if e.get("source") != "单帖"]
        + [e for e in kept if e.get("source") == "单帖"][:WARN_MAX_UNGROUPED],
        key=_ev_heat, reverse=True)

    # ---- 负面帖评论数（2026-11-16）：评论的价值在负面语境里。大屏 KPI 由
    # 「相关评论」（全量，独立榜单没意义）改为「负面帖评论」。
    # 口径 = 负面情感属地帖 ∪ 负面/关注/追踪事件成员帖——杀妻案这类大事件帖子常不含
    # 属地词、甚至整事件本期走「追踪」节（台账跨期），只数属地负面帖会把最重要的
    # 评论区漏掉（11-15 实测 52→0）。成员帖以 event_posts 台账为准，覆盖继承帖。
    neg_pids_ov: set[str] = {pid for pid, a in analyzed.items()
                             if str(a.get("sentiment") or "").lower().startswith("neg")}
    _neg_evs: list = list(warn_evs or []) + list(watch_evs or []) + list(track_items or [])
    _neg_eids: list[str] = [str(e.get("eid")) for e in _neg_evs if e.get("eid")]
    if _neg_eids:
        _qm = ",".join("?" * len(_neg_eids))
        # 成员帖限定本期窗口内发布——event_posts 是跨期台账，不卡窗口会把事件
        # 全部历史帖的评论都算进「当日」（11-15 实测 1948 vs 实际 ~52）
        for _r in conn.execute(
                f"""SELECT DISTINCT ep.post_id FROM event_posts ep
                     JOIN posts p ON p.id = ep.post_id
                    WHERE ep.event_id IN ({_qm})
                      AND p.published_at >= ? AND p.published_at < ?""",
                [*_neg_eids, ws, we]):
            neg_pids_ov.add(str(_r["post_id"]))
    for _e in _neg_evs:
        for _m in (_e.get("posts") or []):
            neg_pids_ov.add(str(_m["id"]))
    neg_comments_n = 0
    _neg_list = list(neg_pids_ov)
    for i in range(0, len(_neg_list), 400):
        chunk = _neg_list[i:i + 400]
        qm = ",".join("?" * len(chunk))
        neg_comments_n += conn.execute(
            f"SELECT COUNT(*) c FROM comments WHERE post_id IN ({qm})", chunk).fetchone()["c"]
    n_multi = sum(1 for e in warn_evs if e.get("source") == "多帖归组")
    n_topic = sum(1 for e in warn_evs if e.get("source") == "热搜话题")
    lines += ["## 二、负面舆情事件（太原属地）", ""]
    if not ty_posts:
        # 2026-12-10：属地帖为 0 时 gate_ok 走「除零保护」直接放行，再由下面那条分支打 ✅，
        # 于是「采集整体停摆」的当晚报告会说「一切正常」——这是最严重故障给了最相反的信号。
        # 零帖的语义只能是「本期没数据」，不能是「本期没风险」。
        lines += ["- 🔴 **本期窗口内没有任何太原属地帖**：这通常意味着采集停摆"
                  "（平台全挂 / 会话失效 / 出口被封），**而不是「本地无舆情」**。"
                  "请先核查采集状态，再读本报告。", ""]
    elif not gate_ok:
        # 分析闸：没跑通分析时，「无负面」是缺数据，不是没风险——绝不输出 ✅
        lines += [f"- 🔴 **本期未做负面研判**：分析覆盖率 {cov:.0%}（{total_a}/{len(ty_posts)}），"
                  f"无法判定是否存在负面事件。**这不等于「无负面」**，请勿据此下结论。", ""]
    if not warn_evs and ty_posts:
        if gate_ok:
            # 2026-12-10：主榜空 ≠ 无负面。11-02~11-04 连续三天误报「✅ 无负面事件」，
            # 而同一份报告的概览里明明写着「负面 6（7%）」——门槛把单帖负面全吞了，
            # 第二节却打了勾，报告自己打自己。只要低热档还有线索，就不能给 ✅。
            n_low = len(low_evs) + len(zero_evs)
            if n_low:
                lines += [f"- 主榜无高热度负面事件；**另有 {n_low} 条低热负面线索**"
                          f"（互动热度 < {WARN_MIN_HEAT}，未成事件，明细见文末折叠档）。"
                          f"**这不等于「无负面」**：还没发酵起来的个案正藏在这一档里。", ""]
            else:
                lines += ["- 窗口内无太原属地负面事件（情感负面/争议 ∧ 事件主体在本地）✅", ""]
    elif warn_evs:
        # 上面已用 ty_posts==0 单独出「采集可能停摆」的结论；零帖时不要再落到事件表，
        # 否则会打出「窗口内共 0 个太原属地负面事件」的空表头（2026-12-10 改）。
        if not gate_ok:
            lines += [f"> 下列 {len(warn_evs)} 个负面事件仅来自已分析的 {total_a} 条属地帖，"
                      f"覆盖不全，仅供参考：", ""]
        else:
            lines.append(f"窗口内共 **{len(warn_evs)}** 个太原属地负面事件"
                         f"（多帖事件 {n_multi} 个 + 热搜话题事件 {n_topic} 个 + "
                         f"单帖事件 {len(warn_evs) - n_multi - n_topic} 个），按综合热度降序：")
        if inherited_posts:
            lines.append(f"> 注：另有 {len(inherited_posts)} 帖正文未含属地词，因被归入"
                         f"已确认属地的同一事件而随事件展示（事件级属地判定）。")
        lines.append("")
        lines += ["| # | 事件 | 来源 | 情感 | 风险 | 帖数 | 持续 | 平台 | 综合热度 | 评论·负面 | 同城热搜 | 摘要 |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for i, e in enumerate(warn_evs[:10], 1):
            h = e.get("hot")
            hcell = f"#{h['rank']}" if h else "-"
            lines.append(f"| {i} | {_esc(e['name'])} | {e.get('source', '-')} | {e['sentiment']} "
                         f"| {e['risk']} | {_pc_cell(e)} | {_life_cell(e)} | {_esc(e['platforms'])} "
                         f"| {_ev_heat(e)} | {_cm_cell(e)} | {hcell} | {_sum_cell(e)} |")
        lines.append("")
        for i, e in enumerate(warn_evs[:5], 1):
            e["_cms"] = _event_comments(conn, e)
            lines += _event_block(i, e, e["_cms"])
        # 评论驱动补渲染（2026-11-16）：事件块原本只出热度 Top5，会挡掉「本期帖少
        # 但评论区沸腾」的事件——柳巷火灾本期仅 2 帖、热度 106 排第 7，评论却有
        # 2144 条。带评论聚合结论的事件最多再补 3 个，保证「按事件看评论」不被
        # 热度排序埋掉；顺序接在 Top5 之后，编号连续。
        _extra_cm = [e for e in warn_evs[5:]
                     if _CM_ANALYSIS.get(str(e.get("eid") or ""))]
        for i, e in enumerate(_extra_cm[:3], 6):
            e["_cms"] = _event_comments(conn, e)
            lines += _event_block(i, e, e["_cms"])
        # 未进主榜的单帖统一报一个总数再拆开说（2026-12-08）：原来「另有 17 条未展示」
        # 紧跟着「另有 2 条 0 赞 0 评」，两个「另有」互相矛盾——2 条也是没进主榜的，
        # 读者会算成 19 还是 17？
        _rk = {"A": 0, "B": 1, "C": 2, "": 1}
        low_evs.sort(key=lambda e: (_rk.get(_rel_of(e), 1), -int(e.get("heat") or 0)))
        zero_evs.sort(key=lambda e: (_rk.get(_rel_of(e), 1), -int(e.get("heat") or 0)))
        _hidden = len(low_evs) + len(zero_evs)
        if _hidden:
            _parts = []
            if zero_evs:
                _parts.append(f"{len(zero_evs)} 条 0 赞 0 评（明细见下）")
            if low_evs:
                _parts.append(f"{len(low_evs)} 条互动热度低于 {WARN_MIN_HEAT}（未成事件，明细见下）")
            _c_n = sum(1 for e in (low_evs + zero_evs) if _rel_of(e) == "C")
            _tail = ""
            if _c_n:
                _tail = (f"其中 {_c_n} 条正文既无具体主体、也无明确诉求或事件"
                         "（多为个人情绪表达或外地热点），已在明细里排到末尾并标注，"
                         "不作为本地负面线索研判。")
            lines.append(f"> 另有 {_hidden} 条负面单帖未进主榜：{'、'.join(_parts)}。"
                         "这不表示没有负面，只表示还没到可研判的量级。" + _tail)
            lines.append("")
        # 低互动线索（2026-12-08）：0 赞 0 评的负面内容不进主榜。严重性看内容，
        # 传播看互动，两件事不能混成「热度 0 = 不严重」。主榜为空时也要出。
    lines += _zero_lead_lines(zero_evs)

    # 关注事件：帖子正文命中太原属地，但 LLM 判定事件主体不在本地（如本地媒体
    # 转发全国灾害新闻）——不进负面舆情，单列供知晓。
    # 关注事件也做同样的同事件合并（2026-12-08）：12-07 三条「山西吕梁货车司机
    # 遇害」各占一行、热度 121/0/0，读者会以为是三起案子。
    watch_evs = _merge_same_story(watch_evs)
    watch_evs.sort(key=_ev_heat, reverse=True)
    if watch_evs:
        lines += ["### 关注事件（负面情感 · 事件主体非太原属地）", "",
                  f"共 **{len(watch_evs)}** 个：帖子含太原相关信号，但事件主体经研判"
                  "不在太原本地发生（多系本地媒体转发全国/外地新闻），不作本地负面舆情、"
                  "仅供知晓；如需完整研判可参考事件通稿口径。", ""]
        lines += ["| # | 事件 | 来源 | 情感 | 帖数 | 平台 | 综合热度 | 源帖 |",
                  "|---|---|---|---|---|---|---|---|"]
        for i, e in enumerate(watch_evs[:10], 1):
            hot_post = max(e["posts"], key=_heat)
            lines.append(f"| {i} | {_esc(e['name'])} | {e.get('source', '-')} | {e['sentiment']} "
                         f"| {e['post_count']} | {_esc(e['platforms'])} | {_ev_heat(e)} "
                         f"| {_link(hot_post)} |")
        lines.append("")

    # ---- 3. 热点事件（含同城热搜话题）----
    # 榜位分配（2026-10-27）：「多帖事件 + 热搜话题」优先占位，单帖只补位且限 SINGLE_QUOTA。
    # 旧写法 pool 整体按热度排，单帖动辄 150 条以上、热度个位数，靠数量把多帖事件和持续
    # 发酵事件挤出前 20 —— 榜单退化成「今天最碎的一批小事」，读者体感就是「每天全换」。
    _multi = sorted([e for e in pool if e.get("source") != "单帖"], key=_ev_heat, reverse=True)
    _single = sorted([e for e in pool if e.get("source") == "单帖"], key=_ev_heat, reverse=True)
    hot_items = _multi[:TOP_N]
    _room = TOP_N - len(hot_items)
    if _room > 0:
        hot_items = hot_items + _single[:min(_room, SINGLE_QUOTA)]
    hot_items.sort(key=_ev_heat, reverse=True)
    # 已上榜的事件不再进「延续追踪」（榜单和追踪各列一次 = 同一件事被读成两件）
    _listed = {e.get("eid") for e in hot_items[:TOP_N] if e.get("eid")}
    if _listed:
        track_items = [v for v in track_items if v["eid"] not in _listed]
    lines += [f"## 三、热点事件 TOP{TOP_N}（含同城热搜话题）", ""]
    if not evs_ok:
        lines += ["> ⚠️ 事件归组（events.json 与实时归组）均不可用，多帖事件未合并；"
                  "本节由「热搜话题 + 单帖」构成。", ""]
    elif evs_src == "实时归组":
        lines += ["> 注：事件归组产物（events.json）已过期或窗口不一致，本节多帖事件由实时归组生成"
                  "（一次本地模型调用；失败时自动退化为热搜话题 + 单帖）。", ""]
    if not hot_items:
        lines += ["- 窗口内无热点事件", ""]
    else:
        lines += [f"窗口内共 **{len(pool)}** 条候选（多帖归组 {len(llm_evs)} · "
                  f"热搜话题 {len(topic_evs)} · 单帖 {len(singles_all)}）；榜单优先收录"
                  f"多帖事件与持续发酵事件，单帖最多补位 {SINGLE_QUOTA} 条，按综合热度降序。"
                  f"「持续」列标出这件事是本期新增还是第几天，「来源」列标明事件是怎么来的。", ""]
        if inherited_posts:
            lines += [f"> 注：事件成员含 {len(inherited_posts)} 帖正文未含属地词"
                      f"（多为转载或外地视角讨论），因归入已确认属地的同一事件"
                      f"而随事件计入帖数与热度（属地区统计口径不受影响）。", ""]
        lines += ["| # | 事件 | 来源 | 情感 | 风险 | 帖数 | 持续 | 平台 | 综合热度 | 评论·负面 | 同城热搜 | 摘要 |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for i, e in enumerate(hot_items[:TOP_N], 1):
            h = e.get("hot")
            hcell = f"#{h['rank']}" + (f"（{h['heat']}）" if h.get("heat") else "") if h else "-"
            lines.append(f"| {i} | {_esc(e['name'])} | {e.get('source', '-')} | {e['sentiment']} "
                         f"| {e['risk']} | {e['post_count']} | {_life_cell(e)} | {_esc(e['platforms'])} "
                         f"| {_ev_heat(e)} | {_cm_cell(e)} | {hcell} | {_sum_cell(e)} |")
        lines.append("")
        for i, e in enumerate(hot_items[:5], 1):
            e["_cms"] = _event_comments(conn, e)
            lines += _event_block(i, e, e["_cms"])

        # 事件台账（2026-12-04）：回答「这件事从哪天起、现在走到哪一步」。
        # 原「事件延续追踪」只列本期没新帖的（提醒用），读者看不到正在发酵事件的全貌；
        # 合并成一张台账，用「状态」列区分，避免同一件事在两张表里各出现一次。
        if ledger_items:
            _STATUS_CN = {"active": "🔥发酵中", "cooling": "🌡降温中"}
            _cooling_n = sum(1 for v in ledger_items if v["status"] == "cooling")
            lines += ["", f"### 事件台账（近 7 天在册 · 起于何时、现在什么状态 · "
                          f"{len(ledger_items)} 条）", "",
                      "> 只列尚未平息的事件。状态口径：🔥发酵中＝当日仍有新帖；"
                      "🌡降温中＝当日无新帖但近 3 天内有。重大事件（高风险）观察期延长到 14 天，"
                      "不会 3 天不响就退出本表。「事发」是事件真实发生时间（可空，空则标「未标注」，"
                      "不用首现日顶替）；「首现」是本系统首次采到的时间；「已持续」按采集自然日计。", "",
                      "| 事件 | 地点 | 情感 | 风险 | 状态 | 事发 | 首现 | 已持续 | 累计帖 | 累计热度 | 峰值日 | 近 5 日新帖 | 代表帖 |",
                      "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
            # 2026-12-08：台账补情感/风险列。原来只有「状态」，14 条里混着「烈士寻亲成功」
            # 「城市形象推介」这类正向事件，读者把台账当日待办清单。
            _eid_meta: dict[int, tuple[str, str]] = {}
            try:
                for _r in conn.execute(
                        "SELECT id, sentiment, risk FROM events "
                        f"WHERE id IN ({','.join('?' * len(ledger_items))})",
                        [int(v["eid"]) for v in ledger_items]):
                    _eid_meta[int(_r[0])] = (str(_r[1] or ""), str(_r[2] or ""))
            except sqlite3.Error:
                pass
            for v in ledger_items:
                recent_txt = (" · ".join(f"{r['day'][5:]}:{r['n']}"
                                         for r in reversed(v.get("recent") or [])) or "-")
                rep = v.get("rep")
                link = (f"[{PLATFORM_NAME.get(rep['platform'], rep['platform'])}]"
                        f"({rep['url']})") if rep and rep.get("url") else "-"
                _pd = v.get("peak_day")
                peak = f"{_pd[0][5:]}（{_pd[1]}）" if _pd else "-"
                _fs = (v.get("first_seen") or "")[11:16]
                first = f"{v['first_day']}" + (f" {_fs}" if _fs else "")
                # 事发（2026-12-11）：未知就明写"未标注"，绝不回退成首现日——
                # 金屋 03-28 起火、11-26 才有帖，顶替会把两个月前的事写成今天的事。
                _occ = v.get("occurred_at") or ""
                if _occ:
                    occ = _occ[:16] if v.get("occurred_precision") == "minute" else _occ[:10]
                    _el = v.get("elapsed_days")
                    if _el and _el > int(v.get("day_index") or 1) + 3:
                        occ += f"（第{_el}天）"      # 事发视角比采集视角久得多，标出来
                else:
                    occ = "未标注"
                _sent, _risk = _eid_meta.get(int(v["eid"]), ("", ""))
                lines.append(
                    f"| {_esc(v['name'])} | {_esc(v.get('place') or '-')} | {_sent or '-'} | {_risk or '-'} "
                    f"| {_STATUS_CN.get(v['status'], v['status'])} | {occ} "
                    f"| {first} | {v['day_index']} 天 | {v['cum_posts']} | {v['cum_heat']} "
                    f"| {peak} | {recent_txt} | {link} |")
            # 口径注（2026-12-03 起保留）：读者会把「累计帖数」当全网讨论量。实测 12-01
            # 当日属地 531 帖，归进事件的只有 95 帖（17.9%）——事件是多帖聚合，散帖不成事件。
            lines += ["", "> 「累计帖数」= 归入该事件的多帖聚合量，不是全网讨论量；"
                          "单条散帖不成事件，不计入。"]
            if _cooling_n:
                lines += [f"> 其中 {_cooling_n} 条当日无新帖、但尚未平息（降温中）："
                          "降温≠了结，留意后续二次发酵。"]
            lines.append("")
            # 重点事件时间线（2026-12-04）：表格只给「现在什么状态」，读者还要问
            # 「中间发生了什么」。只挑「有过程」的几条——有热搜/官方口径/回落节点的
            # 优先，其次跨天多的；当日刚冒头的单日事件节点只有「首现+峰值」，放进来
            # 等于把表格抄一遍（实测 12-03 前 4 条全是单日新事件，无用）。
            def _tl_rich(v):
                _k = {n["kind"] for n in ((v.get("tl") or {}).get("nodes") or [])}
                return (len(_k & {"background", "hot", "official", "media", "relay", "fall"}),
                        int(v.get("day_index") or 1), int(v.get("cum_posts") or 0))

            _tl_pick = sorted([v for v in ledger_items if v.get("tl")],
                              key=_tl_rich, reverse=True)[:4]
            if _tl_pick:
                lines += ["#### 重点事件时间线", "",
                          "> 时刻均为**本系统采集到的时间**，不等于事件真实发生时间"
                          "（旧案被央媒重提时，首现日往往是报道日；帖文正文写到的"
                          "事发日单列为「事发时间」节点）。「官方口径」按演进顺序出节点："
                          "首次发声之后，每出现新的处置措辞（立案/查封/刑拘/问责/整改）"
                          "就单列一行，官方处置与媒体转述分别标注。", ""]
                for v in _tl_pick:
                    _tl = v["tl"]
                    _st = {"active": "发酵中", "cooling": "降温中",
                           "closed": "已平息"}.get(_tl["status"], _tl["status"])
                    lines += [f"**{_esc(_tl['name'])}**（{_st} · 累计 {v['cum_posts']} 帖）", ""]
                    if _tl.get("summary"):
                        lines += [f"> {_esc(_tl['summary'])}", ""]
                    for n in _tl_nodes(_tl["nodes"], 9):
                        _when = n["date"][5:] + (f" {n['time']}" if n["time"] else "")
                        _tail = f"（[原文]({n['url']})）" if n.get("url") else ""
                        lines.append(f"- `{_when}` **{_esc(n['title'])}** — {_esc(n['text'])}{_tail}")
                    lines.append("")
        # 同城热搜独立板块已移除（2026-11-16 用户拍板）：榜单对照表与「榜上热议 /
        # 未转采集 / 域外流量池」脚注不再输出。热搜话题仍照常并入热点事件、
        # 参与热榜加权与转采集（hot_crawl），只是不再单独展示榜单本身。

    # ---- 3.5 当日高频词（2026-10-28 词云）----
    # 文档频率口径（多少条帖提到）、只算属地帖；负面/正面分桶按 analyses.sentiment。
    try:
        from word_cloud import build as _wc_build, summarize_line as _wc_line
        wc = _wc_build(conn, day)
    except Exception as exc:  # noqa: BLE001 —— 词云不可用不阻断晚报
        wc = None
        print(f"[report] 词云计算不可用: {type(exc).__name__}: {exc}")
    if wc:
        n_all = len(wc["words"]["all"])
        if n_all:
            lines += ["### 当日高频词（词云）", "",
                      f"窗口内属地帖 {wc['posts']} 条，按**文档频率**（多少条帖提到该词）统计；"
                      "页面端有完整词云视图。", ""]
            lines.append(f"- **全部**（top15）：{_wc_line(wc['words']['all'])}")
            if wc["words"]["neg"]:
                lines.append(f"- **负面帖**（top15）：{_wc_line(wc['words']['neg'])}")
            if wc["words"]["pos"]:
                lines.append(f"- **正面帖**（top15）：{_wc_line(wc['words']['pos'])}")
            lines.append("")
        else:
            lines += ["### 当日高频词（词云）", "", "- 属地帖无可统计正文", ""]

    # ---- 3.6 区域分布（2026-10-28 区县热力）----
    # 滚动 7 天窗口归因到 10 区县（区县词直接命中 > 地标折算），页面端有 SVG 热力图。
    # 出页面数据时带 drill=True：区县代表帖进 drill.js（热力图点击看原帖用）。
    try:
        from geo import build as _geo_build, summarize_md as _geo_md
        geo = _geo_build(conn, day, drill=payload_out is not None)
        lines += ["### 区域分布（近 7 天）", ""] + _geo_md(geo)
        # 当日窗口副本（2026-11-13）：页面热力图「近7天/当日」口径切换用——
        # 解决"KPI 属地帖 89 vs 热力图迎泽 638"的口径混淆（89=当日，638=7 天累计）
        geo_today = _geo_build(conn, day, days=1)
    except Exception as exc:  # noqa: BLE001 —— 区域归因不可用不阻断晚报
        geo = None
        geo_today = None
        print(f"[report] 区域归因不可用: {type(exc).__name__}: {exc}")

    # ---- 4. 央媒看太原（2026-11-06）----
    # 独立模块：只取 tier=央媒 的官媒直采稿，且必须命中太原属地词。
    # 央广网/新华网的山西频道是省级页面，绝大多数稿件与太原无关，不能按「官媒条数」充数；
    # 电头（「新华网太原11月4日电」）已在采集层剥离，这里拿到的是真正的报道对象。
    lines += ["## 四、央媒看太原", ""]
    # 停摆时先挂一条醒目说明（2026-12-03）：不论本节有没有历史稿都要标，
    # 否则「有稿但只有早些时候的」会被当成「本期就这些」。
    if _site["stale"]:
        lines += [f"> ⚠ **官媒直采未在运行**（{_site_reason(_site)}）："
                  f"本节只反映库内已有稿件，不能代表本期央媒报道情况。", ""]
    # 口径里列出「配置了的所有央媒源」（不是只列今天有稿的）：读者才知道覆盖范围，
    # 也避免某家当天没更新就让人以为没接这家（人民网山西更新慢，常隔日才有稿）。
    _central_names = "、".join(sorted({n for n, t in _src_meta.values() if t == "央媒"})) or "央媒"
    if central_posts:
        lines.append(f"> 口径：{_central_names} 的稿件中，标题或正文命中太原属地词的部分"
                     f"（仅发稿地电头不计）。本期央媒涉晋稿 **{central_fetched}** 条，"
                     f"其中涉太原 **{len(central_posts)}** 条。")
        lines += ["", "| 时间 | 媒体 | 标题 |", "|---|---|---|"]
        for p in central_posts[:15]:
            _nm, _tier = _src_meta.get(p["source_id"] or "", (p["nickname"] or "", ""))
            _media = _nm or p["nickname"] or "央媒"
            # 央媒常转载市媒稿：nickname 与源名不是同一家才注明转载来源
            if p["nickname"] and p["nickname"] != _nm and not _same_outlet(p["nickname"], _nm):
                _media += f"（转{p['nickname']}）"
            _title = _esc((p["content"] or "").split("\n")[0])[:60]
            _url = p["url"] or ""
            _cell = f"[{_title}]({_url})" if _url else _title
            lines.append(f"| {(p['published_at'] or '')[5:16]} | {_esc(_media)} | {_cell} |")
        if len(central_posts) > 15:
            lines.append(f"| … | | 另有 {len(central_posts) - 15} 条未展示 |")
        lines.append("")
    else:
        lines += [f"> 口径：{_central_names} 的稿件中，标题或正文命中太原属地词的部分"
                  f"（仅发稿地电头不计）。本期央媒涉晋稿 **{central_fetched}** 条，"
                  f"**无涉太原稿件**。", ""]

    # ---- 5. 网友观点与风险研判（LLM 汇总）----
    lines += ["## 五、网友观点与风险研判", ""]
    if not gate_ok:
        lines += [f"> 🔴 分析覆盖率仅 {cov:.0%}（{total_a}/{len(ty_posts)}），下段研判基于"
                  f"不完整样本，不构成当期风险结论。", ""]
    # 评论覆盖降级（2026-12-08）：评论已判 < 30% 时，下面这段「网友观点」其实只看到
    # 一小撮评论（12-07 为 174/973=18%），却仍按全量口吻写"网友普遍认为"，误导性很强。
    _cov_c = (cm_judged / comments_n) if comments_n else None
    if _cov_c is not None and _cov_c < 0.30:
        lines += [f"> ⚠️ 评论样本覆盖 {cm_judged}/{comments_n}（{_cov_c:.0%}），"
                  f"不足三成，下段观点聚类**仅代表已判评论的倾向，不能视为网友整体态度**；"
                  f"如需引用请以具体帖文为准。", ""]
    insight = _llm_insight(conn, ty_posts, analyzed, day)
    lines += [insight, ""]

    lines += [f"---\n*由 ai-sentiment 流水线生成 · {now.strftime('%Y-%m-%d %H:%M')}*"]
    if hit_rate is not None:
        lines += ["", f"*口径说明：定向命中率 {hit_rate:.0%} = 本地定向词采集内、正文命中属地词的比例"
                      f"（本地定向词 = 太原/并州/区县名/专属地标，正文必含本地名）。媒体账号词、"
                      f"需伴随地标词、通用主题词三桶的属地率天然偏低且随当日词表波动，"
                      f"只报条数、不计入比率——混算会让属地率在 6%~76% 之间跳动，无法跨日比较。*"]

    # ---- 结构化载荷（Web 页面用；与上面 markdown 同源同口径）----
    # ---- 附：补采回补明细（2026-11-06）----
    if late_ty:
        lines += ["", "## 附：补采回补明细（上期晚报生成后入库，发布时间早于本期窗口）", "",
                  "| 发布时间 | 平台 | 热度 | 摘要 | 链接 |", "|---|---|---|---|---|"]
        for p in sorted(late_ty, key=_heat, reverse=True)[:20]:
            _summ = re.sub(r"\s+", " ", (p["content"] or "")).strip()[:60]
            _url = p["url"] or ""
            lines.append(f"| {str(p['published_at'])[:16]} "
                         f"| {PLATFORM_NAME.get(p['platform'], p['platform'])} "
                         f"| {_heat(p)} | {_summ} | "
                         + (f"[打开]({_url})" if _url else "-") + " |")

    # 记录本期生成时刻（供下期「补采回补」判定，2026-11-06）
    try:
        conn.execute("INSERT OR REPLACE INTO state(key, value)"
                     " VALUES('report_last_generated', ?)",
                     (now.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.commit()
    except sqlite3.OperationalError:
        pass

    if payload_out is not None:
        # 页面载荷给足评论：md 阶段只给前 5 个事件配了 3 条 _cms（版面考虑），
        # 这里统一按 EVENT_CMS_WEB_LIMIT 重取——markdown 已渲染完，不受影响。
        for e in warn_evs[:10]:
            e["_cms"] = _event_comments(conn, e, limit=EVENT_CMS_WEB_LIMIT)
        for e in watch_evs[:10]:
            e["_cms"] = _event_comments(conn, e, limit=EVENT_CMS_WEB_LIMIT)
        for e in hot_items[:TOP_N]:
            e["_cms"] = _event_comments(conn, e, limit=EVENT_CMS_WEB_LIMIT)
        payload_out.clear()
        payload_out.update({
            "date": day,
            "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "window": {"start": ws, "end": we, "full_day": full_day},
            "analysis_gate": {
                "ok": gate_ok,
                "coverage": round(cov, 3),
                "analyzed": total_a,
                "local_posts": len(ty_posts),
                "min_cover": ANALYSIS_MIN_COVER,
            },
            "events_source": evs_src,
            # 热度快速上升（报头同源）：负面/高风险事件当日声量骤升，供页面/大屏直接渲染
            "hot_rise": {"items": _hot_rise_hits, "lines": _hot_rise_lines},
            "overview": {
                "posts": len(posts),
                "local_posts": len(ty_posts),
                "non_local_posts": non_ty,
                "comments": comments_n,
                # 平台侧标称评论总数（2026-12-16）：与「库内实采评论行」是两个数。
                # 页面「覆盖 93%」的分母是实采 1450，不是平台标称 5910——不把标称数
                # 一起发给前端，读者会以为 93% 是对全网的覆盖（实际约 23%）。
                "platform_comments": plat_cm,
            # 负面帖评论（2026-11-16）：负面情感属地帖的评论行数，KPI「负面帖评论」口径
            "neg_comments": neg_comments_n,
                "comments_sentiment": cm_dist,
                "comments_judged": cm_judged,
                # P2-2 评论抽样：分档给页面，页面按随机档优先呈现（尾部情绪更接近真实）。
                "comment_sample": {
                    "total": cm_sample["total"],
                    "judged": cm_sample["judged"],
                    "cover": round(cm_sample["cover"], 3),
                    "by_kind": cm_sample["by_kind"],
                    "hot_neg": None if cm_sample["hot_neg"] is None
                    else round(cm_sample["hot_neg"], 3),
                    "rand_neg": None if cm_sample["rand_neg"] is None
                    else round(cm_sample["rand_neg"], 3),
                    "gap_pp": cm_sample["gap_pp"],
                    "asks": [{"text": a, "n": n} for a, n in cm_sample["asks"]],
                },
                "analyzed": total_a,
                "platforms": {PLATFORM_NAME.get(k, k): v for k, v in by_pf.items()},
                "sentiment": dist,
                "disabled_platforms": [PLATFORM_NAME.get(p, p) for p in _off],
                # 采集渠道分桶（2026-10-27）：页面「属地帖」KPI 副注用定向命中率，
                # 不再用「占采集 X%」（后者随当日词表在 6%~76% 跳动，读不出趋势）。
                "channels": {c: {"posts": ch_stats[c]["posts"], "local": ch_stats[c]["local"]}
                             for c in (CHANNEL_LOCAL, CHANNEL_MEDIA,
                                       CHANNEL_PAIRED, CHANNEL_GENERIC)},
                "local_hit_rate": None if hit_rate is None else round(hit_rate, 3),
            },
            # 官媒/自媒体分计 + 央媒看太原（2026-11-06）：页面/其它模块可直接取用，
            # 与 markdown 同源同口径，不存在两套算法。
            "official_media": {
                "site_posts": len(site_posts),
                "local_posts": len(site_local),
                "self_media_local": self_local_n,
                "by_tier": tier_counts,
                "central_fetched": central_fetched,
                # 直采是否在跑（2026-12-03）：页面据此决定是「0 条」还是「未采集」
                "collector": {
                    "stale": _site["stale"],
                    "last_run": _site["last_run"],
                    "last_post": _site["last_post"],
                    "age_hours": (None if _site["age_hours"] is None
                                  else round(_site["age_hours"], 1)),
                },
                "central": [{
                    "source": _src_meta.get(p["source_id"] or "", ("", ""))[0]
                    or p["nickname"] or "",
                    "media": p["nickname"] or "",
                    # 后端先判好是否转载：页面不再自己比字符串（别名会误判）
                    "reprint": bool(p["nickname"]) and not _same_outlet(
                        p["nickname"], _src_meta.get(p["source_id"] or "", ("", ""))[0]),
                    "published_at": p["published_at"],
                    "title": (p["content"] or "").split("\n")[0],
                    "url": p["url"] or "",
                } for p in central_posts],
            },
            # 同城热搜独立板块已移除（2026-11-16）：页面不再渲染榜单对照，
            # hotboard 载荷停发；热搜话题→事件并入与热榜加权逻辑不受影响。
            "negative": {
                "count": len(warn_evs),
                "multi": n_multi,
                "topic": n_topic,
                "single": len(warn_evs) - n_multi - n_topic,
                "low_heat_hidden": len(low_evs),
                # 未进主榜的单帖总数 = 低热 + 0 互动（2026-12-08：页面只报一个总数再拆开，
                # 原来「另有 17 条」和下面「2 条 0 赞 0 评」并存，读者会重复计算）
                "hidden_total": len(low_evs) + len(zero_evs),
                # 风险分级计数（2026-10-28 大屏预警带）：对全部 warn_evs 计数，
                # 不受 items[:10] 截断影响——预警带写「高风险 X 起」必须数全量。
                "risk_high": sum(1 for e in warn_evs
                                 if str(e.get("risk") or "").startswith("高")),
                "risk_mid": sum(1 for e in warn_evs
                                if str(e.get("risk") or "").startswith("中")),
                "items": [_ev_json(_with_tl(e)) for e in warn_evs[:10]],
                # 0 互动线索（2026-12-08）：不占负面主榜，页面折叠展示，大屏不显示
                # 低热度未进主榜的单帖（2026-12-08）：与 zero_heat 同结构，页面折叠展示
                "low_heat": {
                    "count": len(low_evs),
                    "items": [{
                        "name": _norm_ev_name(e.get("name")),
                        "risk": e.get("risk") or "",
                        "heat": int(e.get("heat") or 0),
                        "platform": PLATFORM_NAME.get(_pv((e.get("posts") or [{}])[0], "platform"), ""),
                        "ts": str(_pv((e.get("posts") or [{}])[0], "published_at")
                                  or e.get("first_ts") or "")[:16],
                        "url": _pv((e.get("posts") or [{}])[0], "url"),
                        "post_count": int(e.get("post_count") or 1),
                        "rel": _rel_of(e),
                    } for e in low_evs[:30]],
                },
                "zero_heat": {
                    "count": len(zero_evs),
                    "items": [{
                        "name": _norm_ev_name(e.get("name")),
                        "risk": e.get("risk") or "",
                        "platform": PLATFORM_NAME.get(_pv((e.get("posts") or [{}])[0], "platform"), ""),
                        "ts": str(_pv((e.get("posts") or [{}])[0], "published_at")
                                  or e.get("first_ts") or "")[:16],
                        "url": _pv((e.get("posts") or [{}])[0], "url"),
                        "post_count": int(e.get("post_count") or 1),
                        "rel": _rel_of(e),
                    } for e in zero_evs[:20]],
                },
            },
            "watch": {
                "count": len(watch_evs),
                "items": [_ev_json(_with_tl(e)) for e in watch_evs[:10]],
            },
            "hot": {
                "count": len(hot_items),
                "multi": len(llm_evs),
                "topic": len(topic_evs),
                "single": len(singles_all),
                "single_quota": SINGLE_QUOTA,
                "items": [_ev_json(_with_tl(e)) for e in hot_items[:TOP_N]],
            },
            # 事件延续追踪（2026-10-27）：近 7 天出现过、本期无新帖、尚未平息的事件。
            "tracking": [{
                "eid": v["eid"],
                "name": v["name"],
                "first_day": v["first_day"],
                "day_index": v["day_index"],
                "cum_posts": v["cum_posts"],
                "cum_heat": v["cum_heat"],
                "last_active": v["last_active"],
                "gap_days": (datetime.fromisoformat(day).date()
                             - datetime.fromisoformat(v["last_active"]).date()).days,
                "recent": v.get("recent") or [],
                "rep": ({"platform": PLATFORM_NAME.get(v["rep"]["platform"], v["rep"]["platform"]),
                         "url": v["rep"]["url"] or "",
                         "published_at": str(v["rep"]["published_at"] or "")}
                        if v.get("rep") else None),
                # 事件级评论聚合分析（2026-11-16）：追踪中的事件也挂，页面追踪弹层可见
                "cm_analysis": _CM_ANALYSIS.get(str(v.get("eid") or "")) or None,
            } for v in track_items],
            # 事件台账（2026-12-04）：页面「事件台账」节用。回答「这件事从哪天起、
            # 现在走到哪一步」——状态沿用 event_lifecycle 三态（active/cooling/closed），
            # 本表只含未平息的。
            "ledger": [{
                "eid": v["eid"],
                "name": v["name"],
                # 地点（2026-12-11）：同名不同址并排时靠它区分（柳巷街道 ≠ 柳巷商圈）
                "place": v.get("place") or "",
                "status": v["status"],
                "first_day": v["first_day"],
                # 事发视角（2026-12-11）：空串=未标注，页面不显示该列内容也不回落
                "occurred_at": v.get("occurred_at") or "",
                "occurred_precision": v.get("occurred_precision") or "unknown",
                "elapsed_days": v.get("elapsed_days"),
                "first_seen": str(v.get("first_seen") or ""),
                "day_index": v["day_index"],
                "cum_posts": v["cum_posts"],
                "cum_heat": v["cum_heat"],
                "last_active": v["last_active"],
                "peak_day": ({"day": v["peak_day"][0], "heat": v["peak_day"][1]}
                             if v.get("peak_day") else None),
                "recent": v.get("recent") or [],
                "sentiment": v.get("sentiment") or "",
                "risk": v.get("risk") or "",
                "rep": ({"platform": PLATFORM_NAME.get(v["rep"]["platform"], v["rep"]["platform"]),
                         "url": v["rep"]["url"] or ""}
                        if v.get("rep") else None),
                # 时间线（2026-12-04）：页面点开一行看「哪天起/上热搜/官方表态/量掉下来」
                "tl": v.get("tl_brief") or {},
            } for v in ledger_items],
            "insight": insight,
            # 词云（2026-10-28）：文档频率口径，属地帖，三桶
            "wordcloud": wc,
            # 区域归因（2026-10-28）：滚动 7 天，10 区县，页面热力图用
            "geo": geo,
            # 区域归因当日窗口（2026-11-13）：热力图「近7天/当日」口径切换
            "geo_today": geo_today,
            # 下钻明细（2026-11-13）：词/区县/话题→帖，export_web 单独落分片
            "drill": _build_drill(conn, day, wc, geo, in_scope,
                                  neg_extra=list(neg_pids_ov)),
        })
    return "\n".join(lines)


def _llm_insight(conn, posts, analyzed: dict, day: str) -> str:
    """一次全局 LLM 调用：基于负面帖与热门评论给出观点聚类与研判。失败时降级。"""
    try:
        import llm
    except Exception as e:
        return f"（LLM 模块不可用: {e}）"

    # 取样：负面帖全部 + 热帖前 10，评论各取前 3
    # （2026-08-31：非太原本地事件的负面帖不参与本地风险研判取样，防全国灾害稿带偏）
    focus = [p for p in posts
             if analyzed.get(p["id"], {}).get("sentiment") == "neg"
             and not _post_nonlocal(analyzed.get(p["id"]))]
    focus += [p for p in sorted(posts, key=_heat, reverse=True)[:10] if p not in focus]
    focus = focus[:15]
    if not focus:
        return "（窗口内无足够样本）"
    blocks = []
    for p in focus:
        cms = conn.execute(
            "SELECT content FROM comments WHERE post_id=? ORDER BY liked_count DESC LIMIT 3",
            (p["id"],)).fetchall()
        a = analyzed.get(p["id"])
        blocks.append(
            f"帖子({PLATFORM_NAME.get(p['platform'], p['platform'])}，发布 {_ts_disp(p['published_at'])}，"
            f"情感{a['sentiment'] if a else '未分析'}，热度{_heat(p)})：{(p['content'] or '')[:150]}\n"
            + "\n".join(f"  - {c['content'][:80]}" for c in cms))
    prompt = (
        "你是太原市委网信办的舆情研判助手。以下是统计窗口内（当日 00:00 至统计截止时刻发布）的"
        "社媒帖子与热门评论样本，主题围绕太原（民生/经济/政务突发/城市形象）。请用 Markdown 输出：\n"
        "1. **观点聚类**：3~6 个代表性网友观点（每条一句话）；\n"
        "2. **风险研判**：是否存在需要关注的负面舆情、可能的发酵方向；\n"
        "3. **建议**：1~3 条简短建议。\n"
        "总字数控制在 400 字以内，不要重复样本原文。\n\n样本：\n" + "\n\n".join(blocks))
    try:
        return llm.chat([
            {"role": "system", "content": "你是严谨的舆情分析师，输出简练、基于给定材料、不编造。"},
            {"role": "user", "content": prompt},
        ], temperature=0.4, max_tokens=900)
    except Exception as e:
        return f"（LLM 研判暂不可用: {e}）"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None,
                    help="报告日期；快报默认今天，终版默认昨天")
    ap.add_argument("--window", choices=["rolling", "day"], default="rolling",
                    help="rolling=20:30 快报（滚动 24.5h）；day=次日终版（完整自然日，默认取昨天）")
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--no-web", action="store_true",
                    help="不更新 Web 页面数据（web/data/reports.js）")
    args = ap.parse_args()

    day = args.date or ((date.today() - timedelta(days=1)).isoformat()
                        if args.window == "day" else date.today().isoformat())

    conn = get_conn()
    payload: dict = {}
    md = build_report(conn, day, payload_out=None if args.no_web else payload,
                      window=args.window)
    REPORT_DIR.mkdir(exist_ok=True)
    if args.window == "day":
        out = REPORT_DIR / f"{day}-舆情日报.md"
        title = f"太原舆情日报（终版） {day}"
        kind = "report_final"
    else:
        out = REPORT_DIR / f"{day}-舆情快报.md"
        title = f"太原舆情快报 {day}"
        kind = "report"
    out.write_text(md, encoding="utf-8")
    print(f"[report] 已生成 {out}")
    log_run(conn, kind, str(out))

    # 页面数据：与上面的 markdown 同一次计算，不重复调模型
    if payload:
        try:
            from export_web import save_day
            store = save_day(payload)
            print(f"[report] 页面数据已更新：web/data/reports.js（{len(store['days'])} 期）")
            log_run(conn, "web", f"day={day} exports={len(store['days'])}")
        except Exception as exc:  # noqa: BLE001 —— 页面失败不许影响晚报推送
            print(f"[report] 页面数据更新失败（晚报不受影响）: {type(exc).__name__}: {exc}")

    if not args.no_send:
        import notify
        notify.send_report(title, md)
        log_run(conn, "push", f"{kind} sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
