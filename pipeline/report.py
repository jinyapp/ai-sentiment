"""舆情晚报生成与推送。

用法:
  python pipeline/report.py            # 生成当日舆情晚报并推送（邮件+飞书）
  python pipeline/report.py --no-send  # 只生成不推送
  python pipeline/report.py --date 2026-08-24

统计口径: 只统计发布时间落在 [前一日 00:00, 本次执行时刻] 窗口内的帖子
（即"当天 + 前一天"，窗口相对执行时刻滚动，早/晚任何时刻执行都成立）。
每行帖子均带"发布时间"列（如 08-25 14:23），一眼可辨帖子真实发布时间。

报告结构: 概览 / 情感分布 / 负面预警（事件维度：聚类负面事件 + 未归组残留逐帖）/
          热点事件 TOP5（事件与独立帖按总热度混排）/ 网友观点与风险研判（LLM）
事件维度数据源: data/events.json（events.py 同窗口产物）；文件缺失/过旧/为空时
          负面预警与热点事件自动降级为逐帖展示（旧口径），晚报绝不阻断。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import get_conn, log_run  # noqa: E402
from keyword_utils import load_wordlist  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "reports"
PLATFORM_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音"}
EMOJI = {"pos": "🟢", "neg": "🔴", "neu": "⚪"}
EVENTS_FILE = ROOT / "data" / "events.json"
EVENTS_FRESH_HOURS = 8.0  # events.json 生成时间距今超过该小时数视为不可用

# 负面预警逐帖清单的最低展示热度：热度 0/1（近零互动）视为噪音，不进报告。
# 多帖归组的“事件”不受此阈值限制——多帖共指同一事件本身即是信号（如暴雨预警 8 帖）。
WARN_MIN_HEAT = 2
WARN_MAX_UNGROUPED = 10  # 未归组负面帖最多展示条数（按热度取 Top）

# 报道加权：事件每多一篇帖子/报道，综合热度 +REPORT_WEIGHT。
# 综合热度 = 互动（点赞+评论+转发）+ (事件帖数-1)×REPORT_WEIGHT；
# 互动多与报道多都计入热度；单帖（帖数=1）不加权。可调，默认 50。
REPORT_WEIGHT = 50


def _heat(p) -> int:
    return (p["liked_count"] or 0) + (p["comment_count"] or 0) + (p["share_count"] or 0)


def _ev_heat(e) -> int:
    """事件综合热度 = 互动热度（e['heat'] 已含）+ 报道加权（(帖数-1)×REPORT_WEIGHT）。"""
    return e["heat"] + max(0, e["post_count"] - 1) * REPORT_WEIGHT


_SHDI_CI: list[str] | None = None
# 弱信号属地词：单独出现不足以判定太原属地（高频别称/地标，如足球圈「双塔」、
# 外地「龙城」等），仅命中这些词的帖子不视为属地相关（报告展示层，不动抓取词库）。
# 注：「晋阳」是太原古称，属强信号，不入此集合。
_SHUDI_WEAK = {"双塔", "龙城"}


def _shudi_ci() -> list[str]:
    """属地词小写去重（懒加载），用于「正文属地命中」判定。"""
    global _SHDI_CI
    if _SHDI_CI is None:
        _SHDI_CI = sorted({w.strip().lower() for w in load_wordlist("shudi")
                           if w and w.strip()})
    return _SHDI_CI


def _is_shudi(p) -> bool:
    """帖子是否属地相关：只看正文 content 是否命中属地词。

    关键：搜索关键词（p['keyword']，如「太原曝光」「太原」）只是搜索词，
    不是帖子本身属地证据——否则全国性热帖会被误判为太原属地（历史噪声来源）。
    另：仅命中 _SHUDI_WEAK 弱信号词（如足球「双塔」）不判属地，避免误报。
    """
    text = (p["content"] or "").lower()
    hits = [w for w in _shudi_ci() if w in text]
    if not hits:
        return False
    return any(w not in _SHUDI_WEAK for w in hits)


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


def _link(p) -> str:
    return f"[打开]({p['url']})" if p["url"] else "-"


def _load_events(now: datetime, posts_by_id: dict) -> tuple[bool, list[dict]]:
    """读 data/events.json（events.py 同窗口产物）做新鲜度校验。

    返回 (ok, events)：
    - ok=False：文件缺失 / 解析失败 / 生成时间距今超过 EVENTS_FRESH_HOURS
      → 调用方按逐帖降级展示（旧口径），晚报绝不阻断；
    - events：成员帖限定本窗口内（posts_by_id）且 ≥2 帖才保留，
      数值字段（热度/平台/时间）全部用 DB 实测重算，按总热度降序。
    """
    try:
        data = json.loads(EVENTS_FILE.read_text(encoding="utf-8"))
        gen = datetime.fromisoformat(data["generated_at"])
        if (now - gen).total_seconds() > EVENTS_FRESH_HOURS * 3600:
            return False, []
    except Exception:
        return False, []
    out = []
    for ev in data.get("events", []):
        members = [posts_by_id[i] for i in ev.get("post_ids", []) if i in posts_by_id]
        if len(members) < 2:
            continue
        out.append({
            "name": str(ev.get("name") or "未命名事件")[:30],
            "sentiment": str(ev.get("sentiment") or ""),
            "risk": str(ev.get("risk") or ""),
            "summary": str(ev.get("summary") or ""),
            "suggestion": str(ev.get("suggestion") or ""),
            "heat": sum(_heat(m) for m in members),
            "post_count": len(members),
            "platforms": "·".join(sorted({PLATFORM_NAME.get(m["platform"], m["platform"])
                                          for m in members})),
            "first_ts": min(str(m["published_at"] or "") for m in members),
            "posts": members,
        })
    out.sort(key=lambda x: x["heat"], reverse=True)
    return True, out


def _event_block(i: int, ev: dict) -> list[str]:
    """事件详情块：名称 + 情感/风险 + 摘要 + 源帖表 + 建议。"""
    bonus = max(0, ev["post_count"] - 1) * REPORT_WEIGHT
    if bonus:
        head = (f"#### 事件 {i} · {ev['name']}（{ev['post_count']} 帖 · "
                f"互动热度 {ev['heat']} + 报道加权 {bonus} = 综合 {_ev_heat(ev)} · "
                f"首发 {_ts_disp(ev['first_ts'])}）")
    else:
        head = (f"#### 事件 {i} · {ev['name']}（{ev['post_count']} 帖 · "
                f"综合热度 {_ev_heat(ev)} · 首发 {_ts_disp(ev['first_ts'])}）")
    L = [head, ""]
    L.append(f"> 情感 {ev['sentiment'] or '-'} ｜ 风险 {ev['risk'] or '-'}")
    if ev.get("summary"):
        L += ["", f"> {ev['summary']}"]
    L += ["", "| 源帖 | 发布时间 | 🔥热度 | 链接 |",
          "|---|---|---|---|"]
    for p in sorted(ev["posts"], key=_heat, reverse=True):
        L.append(f"| {PLATFORM_NAME.get(p['platform'], p['platform'])} "
                 f"| {_ts_disp(p['published_at'])} | {_heat(p)} | {_link(p)} |")
    if ev.get("suggestion"):
        L += ["", f"> 建议: {ev['suggestion']}"]
    L.append("")
    return L


_SENT_CN = {"pos": "正面", "neg": "负面", "neu": "中性"}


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


def _single_event(p, a: dict | None = None) -> dict:
    """把单个帖子渲染为「单帖事件」（与多帖事件同结构），供事件维度统一展示。

    名称/摘要取分析 summary（无则正文前缀），情感/风险映射自 analyses 表。
    """
    a = a or {}
    sentiment = str(a.get("sentiment") or "")
    sent_cn = _SENT_CN.get(sentiment, sentiment or "-")
    content = (p["content"] if "content" in p.keys() else "") or ""
    summary = re.sub(r"\s+", " ", str(a.get("summary") or content or "")).strip()[:200]
    name = summary[:30] or str(content or "")[:30]
    return {
        "name": name,
        "sentiment": sent_cn,
        "risk": _risk_label(a.get("risk") or 0),
        "summary": summary,
        "suggestion": "",
        "heat": _heat(p),
        "post_count": 1,
        "platforms": PLATFORM_NAME.get(p["platform"], p["platform"]),
        "first_ts": str(p["published_at"] or ""),
        "posts": [p],
    }


def build_report(conn, day: str, now: datetime | None = None) -> str:
    """统计发布时间落在 [前一日 00:00, now] 的帖子生成报告。"""
    now = now or datetime.now()
    day_dt = datetime.fromisoformat(day)
    w_start = (day_dt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    ws = w_start.strftime("%Y-%m-%d %H:%M:%S")
    we = now.strftime("%Y-%m-%d %H:%M:%S")

    posts = conn.execute(
        "SELECT * FROM posts"
        " WHERE published_at IS NOT NULL AND published_at != ''"
        " AND published_at >= ? AND published_at <= ? ORDER BY published_at",
        (ws, we)).fetchall()
    excl = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at IS NULL OR published_at = ''").fetchone()["c"]

    # ---- 属地过滤：报告只聚焦「太原属地相关」帖子（正文命中属地词）----
    # 搜索关键词（keyword）不作为属地证据——否则「太原曝光/太原」等搜索词会把
    # 全国性热帖误判为太原属地（历史噪声来源，见 2026-08-27 用户反馈）。
    ty_posts = [p for p in posts if _is_shudi(p)]
    non_ty = len(posts) - len(ty_posts)

    # 事件聚类（events.json 同窗口产物；缺失/过旧/为空 → evs_ok=False，逐帖降级）
    posts_by_id = {p["id"]: p for p in ty_posts}
    evs_ok, evs = _load_events(now, posts_by_id)

    # 窗口内属地相关帖子的评论数
    comments_n = 0
    ids = [p["id"] for p in ty_posts]
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        if chunk:
            qm = ",".join("?" * len(chunk))
            comments_n += conn.execute(
                f"SELECT COUNT(*) c FROM comments WHERE post_id IN ({qm})", chunk).fetchone()["c"]

    lines = [f"# 太原舆情晚报 · {day}", "",
             f"> 统计窗口：发布时间 **{ws[:16]} ~ {we[:16]}**（仅含本时间段内发布的帖子/评论）"]
    if excl:
        lines.append(f"> 注：另有 {excl} 条库内帖子发布时间未知，未计入本报告")
    lines.append(f"> 热度说明：热度 = 互动（点赞+评论+转发）+ 报道加权（事件帖数-1）×{REPORT_WEIGHT}；互动多与报道多都计入热度")
    lines.append("")

    # ---- 1. 概览 ----
    if not ty_posts:
        lines += ["> ⚠️ 统计窗口内无太原属地相关社媒帖子（可能登录态失效、采集任务未运行或新帖较少）。", ""]
    by_pf: dict[str, int] = {}
    for p in posts:
        by_pf[p["platform"]] = by_pf.get(p["platform"], 0) + 1
    pf_txt = " ｜ ".join(f"{PLATFORM_NAME.get(k, k)} {v} 帖" for k, v in by_pf.items()) or "-"
    lines += ["## 一、概览", "",
              f"- 窗口内帖子 **{len(posts)}** 条（{pf_txt}）",
              f"- 其中太原属地相关（正文命中属地词）**{len(ty_posts)}** 条，"
              f"另有 {non_ty} 条未命中属地（全国性内容/其他城市），不计入后续章节",
              f"- 窗口内相关评论 **{comments_n}** 条（仅属地相关帖子）", ""]

    # ---- 2. 情感分布 ----
    dist = {"pos": 0, "neg": 0, "neu": 0}
    analyzed: dict[str, dict] = {}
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
    if total_a:
        lines += ["## 二、情感分布", "",
                  f"- 🟢 正面 {dist['pos']}（{dist['pos'] * 100 // max(total_a,1)}%）"
                  f"  🔴 负面 {dist['neg']}（{dist['neg'] * 100 // max(total_a,1)}%）"
                  f"  ⚪ 中性 {dist['neu']}（{dist['neu'] * 100 // max(total_a,1)}%）",
                  f"- 已分析 {total_a}/{len(ty_posts)} 帖（属地相关）", ""]
    else:
        lines += ["## 二、情感分布", "", "- （窗口内无分析结果，可能 vLLM 未就绪）", ""]

    # ---- 3. 负面预警（只展示负面事件，全部按事件维度）----
    # 事件维度：多帖事件（LLM 归组，情感 负面/争议）+ 未归组负面帖渲染为「单帖事件」，
    # 不再出现逐帖平铺表；中性/关切等非负面情感不进入负面预警。
    neg_events = ([e for e in evs
                   if ("负面" in e["sentiment"] or "争议" in e["sentiment"])] if evs_ok else [])
    neg_posts = [p for p in ty_posts if analyzed.get(p["id"], {}).get("sentiment") == "neg"]
    ev_pids: set[str] = set()
    for e in neg_events:
        ev_pids.update(p["id"] for p in e["posts"])
    single_neg = [p for p in neg_posts if p["id"] not in ev_pids]
    neg_low_n = len([p for p in single_neg if _heat(p) < WARN_MIN_HEAT])
    single_evs = [_single_event(p, analyzed[p["id"]]) for p in
                  sorted([p for p in single_neg if _heat(p) >= WARN_MIN_HEAT],
                         key=_heat, reverse=True)[:WARN_MAX_UNGROUPED]]
    warn_evs = neg_events + single_evs
    warn_evs.sort(key=_ev_heat, reverse=True)
    lines += ["## 三、负面预警", ""]
    if not warn_evs:
        lines += ["- 窗口内无负面事件（情感负面/争议）✅", ""]
    else:
        lines.append(f"窗口内共 **{len(warn_evs)}** 个负面事件"
                     f"（多帖事件 {len(neg_events)} 个 + 单帖事件 {len(single_evs)} 个），按综合热度降序：")
        lines.append("")
        lines += ["| # | 事件 | 情感 | 风险 | 帖数 | 平台 | 综合热度 | 摘要 |",
                  "|---|---|---|---|---|---|---|---|"]
        for i, e in enumerate(warn_evs[:10], 1):
            lines.append(f"| {i} | {_esc(e['name'])} | {e['sentiment']} | {e['risk']} "
                         f"| {e['post_count']} | {_esc(e['platforms'])} | {_ev_heat(e)} "
                         f"| {_esc(e['summary'])[:50]} |")
        lines.append("")
        for i, e in enumerate(warn_evs[:5], 1):
            lines += _event_block(i, e)
        if neg_low_n:
            lines.append(f"> 另有 {neg_low_n} 条热度 {WARN_MIN_HEAT - 1} 及以下的负面单帖（近零互动）未展示。")
            lines.append("")

    # ---- 4. 热点事件 TOP20（事件维度：多帖事件 + 单帖均按「事件」详情块展示）----
    TOP_N = 20
    lines += [f"## 四、热点事件 TOP{TOP_N}（窗口内）", ""]
    if evs_ok:
        clustered_pids: set[str] = set()
        for e in evs:
            clustered_pids.update(p["id"] for p in e["posts"])
        singles = [p for p in ty_posts if p["id"] not in clustered_pids]
        items = evs + [_single_event(p, analyzed.get(p["id"])) for p in singles]
        items.sort(key=_ev_heat, reverse=True)
    else:
        # events.json 不可用：属地帖按热度渲染为单帖事件
        items = [_single_event(p, analyzed.get(p["id"]))
                 for p in sorted(ty_posts, key=_heat, reverse=True)[:TOP_N]]
    if not items:
        lines += ["- 窗口内无热点事件", ""]
    else:
        for i, e in enumerate(items[:TOP_N], 1):
            lines += _event_block(i, e)

    # ---- 5. 网友观点与风险研判（LLM 汇总）----
    lines += ["## 五、网友观点与风险研判", ""]
    insight = _llm_insight(conn, ty_posts, analyzed, day)
    lines += [insight, ""]

    lines += [f"---\n*由 ai-sentiment 流水线生成 · {now.strftime('%Y-%m-%d %H:%M')}*"]
    return "\n".join(lines)


def _llm_insight(conn, posts, analyzed: dict, day: str) -> str:
    """一次全局 LLM 调用：基于负面帖与热门评论给出观点聚类与研判。失败时降级。"""
    try:
        import llm
    except Exception as e:
        return f"（LLM 模块不可用: {e}）"

    # 取样：负面帖全部 + 热帖前 10，评论各取前 3
    focus = [p for p in posts if analyzed.get(p["id"], {}).get("sentiment") == "neg"]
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
        "你是太原市委网信办的舆情研判助手。以下是统计窗口内（前一日 00:00 至现在发布）的"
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
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--no-send", action="store_true")
    args = ap.parse_args()

    conn = get_conn()
    md = build_report(conn, args.date)
    REPORT_DIR.mkdir(exist_ok=True)
    out = REPORT_DIR / f"{args.date}-舆情晚报.md"
    out.write_text(md, encoding="utf-8")
    print(f"[report] 已生成 {out}")
    log_run(conn, "report", str(out))

    if not args.no_send:
        import notify
        notify.send_report(f"太原舆情晚报 {args.date}", md)
        log_run(conn, "push", "evening report sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
