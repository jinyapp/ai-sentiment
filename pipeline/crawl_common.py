"""爬取层共享原语（crawl_full / crawl_incremental 共用）。

- 属地词表 / 主题配置 / 平台与评论上限读取
- 时间窗口计算（xlsx L1314-1318 铁律 #1：固定窗口）
- 属地（shudi）/ 主题词命中判定（大小写不敏感子串，与应用层语义一致）
- 新帖剪枝（时间窗口 / AND 逻辑；删帖同步删评论，只增不删）
- 近 7 天热度 Top N（热帖评论刷新用）
- 批次简报 markdown + 邮件推送

设计约束（执行指令 #6/#7/#8 + 铁律）：
- 抓取层零过滤：入库仅按帖子 ID 去重（INSERT OR IGNORE）；
  时间窗口与 AND 剪枝只作用于「本次运行新增」的帖子，
  历史帖子及其全部评论永不触碰（评论跟随帖子，按 ID 去重保留首个）。
- MediaCrawler 无时间过滤 / 无热榜 API：窗口与热度都是后置过滤；
  主题3「本地热榜」用 属地词 + 热度阈值 作为文档化代用（themes.yaml proxy: true）。
"""
from __future__ import annotations

import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

from db import get_hot_articles, log_run  # noqa: E402
from keyword_utils import load_wordlist  # noqa: E402

THEMES_PATH = ROOT / "config" / "themes.yaml"
TOPICS_PATH = ROOT / "config" / "topics.yaml"
REPORTS = ROOT / "reports"
LOCK_FILE = ROOT / "logs" / ".crawl.lock"
LOCK_STALE_HOURS = 8.0


def acquire_lock(label: str) -> None:
    """运行互斥（计划任务无人值守保护）。

    另一全量/增量爬取仍在运行（锁文件存在且早于 LOCK_STALE_HOURS 内）时
    本次运行直接退出码 3 —— 避免两个 MediaCrawler 并行
    （共用浏览器 user-data-dir 会锁档冲突、SQLite 并写锁冲突）。
    超过阈值的锁文件视为崩溃残留，覆盖之。
    """
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        try:
            age_h = (time.time() - LOCK_FILE.stat().st_mtime) / 3600.0
        except OSError:
            age_h = 0.0
        if age_h < LOCK_STALE_HOURS:
            sys.stderr.write(
                f"[lock] 已有另一爬取在运行（锁文件 {LOCK_FILE.name} "
                f"{age_h:.1f} 小时前写入），本次运行跳过。\n")
            sys.exit(3)
        print(f"[lock] 锁文件已 {age_h:.1f} 小时（> {LOCK_STALE_HOURS:g}h），"
              f"视为崩溃残留并覆盖")
    LOCK_FILE.write_text(
        f"pid={os.getpid()} label={label} "
        f"started={datetime.now():%Y-%m-%d %H:%M:%S}\n", encoding="utf-8")


def release_lock() -> None:
    """释放运行互斥（finally 中调用）；文件已被删/被覆盖时静默。"""
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass


# ---------------- 词表与配置 ----------------

def shudi_words() -> list[str]:
    """属地词表（去重后约 106 词）—— 全量爬取与主题3代用的关键词来源。"""
    return load_wordlist("shudi")


def load_themes() -> dict:
    """config/themes.yaml → {"settings": {...}, "themes": [{theme_id,name,keywords,platforms,heat_min,proxy}]}"""
    with open(THEMES_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_topics() -> dict:
    with open(TOPICS_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def platforms_from_topics() -> list[str]:
    return list(load_topics().get("settings", {}).get("platforms", ["wb", "xhs", "dy"]))


def max_comments_from_topics() -> int:
    """全量爬取单帖评论上限（topics.yaml settings.max_comments_per_post，默认 30）。"""
    return int(load_topics().get("settings", {}).get("max_comments_per_post", 30))


# ---------------- 命中判定 ----------------

def _ci(words) -> list[str]:
    """小写去重排序，供子串命中。"""
    return sorted({w.strip().lower() for w in words if w and w.strip()})


def hits_any(text: str, words_ci: list[str]) -> bool:
    if not text:
        return False
    t = text.lower()
    return any(w in t for w in words_ci)


def post_content(row: dict) -> str:
    """属地/主题判定文本 = 帖子正文 content。

    刻意不含 keyword：keyword 只是搜索词（如「太原」「太原曝光」），把搜索词
    当作帖子属地证据会导致全国性热帖被误判为太原属地（2026-08-27 用户反馈的
    「甲醛白菜/交通事故/宁宁和孩子」等非属地帖进入报告即由此而来）。
    """
    return row.get("content") or ""


# 弱信号属地词：单独出现不足以判定太原属地（高频别称/地标，如足球圈「双塔」、
# 外地「龙城」等），仅命中这些词的帖子不视为属地相关（展示/预警层，不动抓取词库）。
# 注：「晋阳」是太原古称，属强信号，不入此集合。
_SHUDI_WEAK = {"双塔", "龙城"}

_SHDI_CI: list[str] | None = None


def _shudi_ci() -> list[str]:
    """属地词小写去重（懒加载），供正文属地命中判定。"""
    global _SHDI_CI
    if _SHDI_CI is None:
        _SHDI_CI = sorted({w.strip().lower() for w in shudi_words() if w and w.strip()})
    return _SHDI_CI


def is_shudi_text(text: str) -> bool:
    """帖子正文是否属地相关：命中属地词，且命中词不全在弱信号集内。

    与 report.py 的展示口径一致（正文 content 判属地、搜索词不作证据）；
    供批次简报负面预警等展示层过滤非太原噪音（2026-08-28 核查：医保/社保/
    12345 等全国性帖因命中场景+负面词混入批次简报预警）。
    """
    if not text:
        return False
    t = text.lower()
    hits = [w for w in _shudi_ci() if w in t]
    if not hits:
        return False
    return any(w not in _SHUDI_WEAK for w in hits)


def heat_of(row: dict) -> int:
    """热度 = 点赞 + 评论 + 转发（posts 表字段口径，与 get_hot_articles 一致）。"""
    return (int(row.get("liked_count") or 0) + int(row.get("comment_count") or 0)
            + int(row.get("share_count") or 0))


# ---------------- 时间窗口 ----------------

# xlsx L1314-1318：full [前日03:00,今日03:00)≈(now-24h,now)；
# 15 [今日03:00,今日15:00)≈(now-12h,now)，接在 03:00 全量之后（08-27 降频改为单批）
# 10 [前日22:00,今日10:00)≈(now-12h,now)；16 [今日10:00,16:00)；22 [今日16:00,22:00)。【10/16/22 已停用】
WINDOW_HOURS = {"full": 24, "15": 12, "10": 12, "16": 6, "22": 6}


def window_for(batch: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """固定窗口（铁律 #1）。batch ∈ full/15/10/16/22（10/16/22 已停用，仅保留 15）。"""
    if batch not in WINDOW_HOURS:
        raise ValueError(f"未知窗口类型: {batch}（可选 full/10/16/22）")
    now = now or datetime.now()
    return now - timedelta(hours=WINDOW_HOURS[batch]), now


# ---------------- 新帖与剪枝 ----------------

def all_post_ids(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM posts")}


def new_post_ids(conn, snapshot: set[str]) -> list[str]:
    return sorted(all_post_ids(conn) - snapshot)


def prune_posts(conn, new_ids: list[str], start: datetime, end: datetime,
                keep_filter=None) -> dict:
    """剪枝不合规的「本次新增」帖子（时间窗口 / AND 条件），删帖同步删其评论。

    只触碰 new_ids（本次运行新增），历史帖子与既有评论永不触碰（铁律 #2/#8）。
    keep_filter: fn(post_row dict) -> bool；None 时仅时间窗口过滤。
    published_at 为 None 的帖子无法验证窗口 → 按出窗处理（严格窗口）。
    返回 {"kept", "dropped_window", "dropped_filter"}。
    """
    if not new_ids:
        return {"kept": 0, "dropped_window": 0, "dropped_filter": 0}
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    kept = dw = df = 0
    drop: list[str] = []
    for pid in new_ids:
        row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
        if row is None:
            continue
        d = dict(row)
        pa = d.get("published_at")
        if not (pa is not None and s <= pa < e):
            drop.append(pid)
            dw += 1
            continue
        if keep_filter is not None and not keep_filter(d):
            drop.append(pid)
            df += 1
            continue
        kept += 1
    for pid in drop:
        conn.execute("DELETE FROM comments WHERE post_id=?", (pid,))
        conn.execute("DELETE FROM posts WHERE id=?", (pid,))
    conn.commit()
    print(f"[prune] 新增帖 {len(new_ids)}: 保留 {kept} | 出窗删 {dw} | AND 不满足删 {df}")
    return {"kept": kept, "dropped_window": dw, "dropped_filter": df}


# ---------------- 热帖刷新 ----------------

def hot_items_by_platform(conn, per_platform: int = 30, days: int = 7,
                          min_hot: int = 100) -> dict[str, list[str]]:
    """近 7 天热度 Top N（每平台）→ {platform: [id_or_url, ...]}。

    wb/dy 用裸帖子 ID（posts.id 去平台前缀）；xhs 用完整笔记 URL（无 URL 则跳过并提示）。
    """
    arts = get_hot_articles(conn, days=days, min_hot=min_hot)
    per: dict[str, list[str]] = {}
    skipped_xhs_nourl = 0
    for a in arts:
        pf = a["platform"]
        if len(per.get(pf, [])) >= per_platform:
            continue
        raw_id = str(a["id"])
        suffix = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
        if pf == "xhs":
            if not a.get("url"):
                skipped_xhs_nourl += 1
                continue
            per.setdefault(pf, []).append(a["url"])
        else:
            per.setdefault(pf, []).append(suffix)
    if skipped_xhs_nourl:
        print(f"[hot] xhs 有 {skipped_xhs_nourl} 条热帖缺 URL，跳过 detail 直采")
    return per


# ---------------- 批次简报 ----------------

def window_stats(conn, start: datetime, end: datetime) -> dict:
    """窗口内帖子/评论统计（简报用，含历史运行入库的帖子）。"""
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    posts = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at < ?",
        (s, e)).fetchone()["c"]
    comments = conn.execute(
        """SELECT COUNT(*) c FROM comments c JOIN posts p ON c.post_id = p.id
           WHERE c.published_at >= ? AND c.published_at < ?""",
        (s, e)).fetchone()["c"]
    per_pf = {r["platform"]: r["c"] for r in conn.execute(
        """SELECT platform, COUNT(*) c FROM posts
           WHERE published_at >= ? AND published_at < ? GROUP BY platform""",
        (s, e))}
    return {"posts": posts, "comments": comments, "per_platform": per_pf}


def top_warnings(conn, start: datetime, end: datetime, limit: int = 10) -> list[dict]:
    """窗口内负面预警（warnings ∧ 窗口帖）Top N，按热度降序。

    只保留「正文命中属地词」的帖（is_shudi_text，与晚报 _is_shudi 口径一致），
    避免全国性帖因命中场景+负面词混入批次简报的负面预警（2026-08-28 核查发现）。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT w.scene_word, w.neg_word, w.scene_category, w.neg_category,
                   p.id, p.platform, p.content, p.url,
                   (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                    +COALESCE(p.share_count,0)) AS heat
           FROM warnings w JOIN posts p ON p.id = w.post_id
           WHERE p.published_at >= ? AND p.published_at < ?
           ORDER BY heat DESC, p.published_at DESC""",
        (s, e)).fetchall()
    out = []
    for r in rows:
        if not is_shudi_text(r["content"] or ""):
            continue
        d = dict(r)
        d["content"] = (r["content"] or "")[:40]
        out.append(d)
        if len(out) >= limit:
            break
    return out


# ---------------- 事件聚合（事件维度，LLM 语义归组） ----------------

PF_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音"}


def _cell(v) -> str:
    """markdown 表格单元格：去换行、转义竖线。"""
    return re.sub(r"[\r\n]+", " ", str(v or "")).replace("|", "∣")


def _ts_disp(ts) -> str:
    """时间显示 'MM-DD HH:MM'（库内为 'YYYY-MM-DD HH:MM:SS' 本地时间字符串）。"""
    s = str(ts or "")
    if len(s) >= 16:
        return f"{s[5:10]} {s[11:16]}"
    return s[:10] or "-"


def window_events(conn, start: datetime, end: datetime,
                  top_n: int = 80) -> list[dict] | None:
    """窗口内帖子做事件归组：热度 Top top_n 帖一次本地 vLLM 调用，
    把「多篇稿件讨论同一事件」合并为一个事件；数值（热度/平台/时间）全部用 DB 实测重算。

    返回：
    - 事件列表（可为空）：每项含 name/sentiment/risk/summary/suggestion/heat/
      post_count/platforms/first_ts/posts（posts 为 DB 行 dict，含 url）；
    - None：窗口帖数不足 2，或 LLM 调用/解析失败 —— 调用方按逐帖降级展示，
      绝不阻断批次简报。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    total_n = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at < ?",
        (s, e)).fetchone()["c"]
    rows = conn.execute(
        """
        SELECT p.id, p.platform, p.keyword, p.content, p.url,
               p.comment_count, p.liked_count, p.share_count, p.published_at,
               a.sentiment, a.risk, a.topic
        FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
        WHERE p.published_at >= ? AND p.published_at < ?
        ORDER BY (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                  +COALESCE(p.share_count,0)) DESC, p.published_at DESC
        LIMIT ?""", (s, e, top_n)).fetchall()
    if len(rows) < 2:
        return []
    by_id: dict[str, dict] = {}
    posts = []
    for r in rows:
        d = dict(r)
        d["content"] = re.sub(r"\s+", " ", d.get("content") or "").strip()[:120]
        d["sentiment"] = d.get("sentiment") or "未知"
        d["risk"] = d.get("risk") or "未知"
        by_id[d["id"]] = d
        posts.append(d)
    valid_ids = set(by_id)
    try:
        from events import build_prompt, parse_events
        from llm import chat
        text = chat(build_prompt(posts, 1, 1), temperature=0.2, max_tokens=4000)
        evs = parse_events(text, valid_ids)
    except Exception as exc:
        print(f"[brief][events] 事件归组不可用，降级逐帖展示: {exc}")
        return None
    out = []
    for ev in evs:
        members = [by_id[i] for i in ev.get("post_ids", []) if i in by_id]
        if len(members) < 2:
            continue
        out.append({
            "name": str(ev.get("name") or "未命名事件")[:30],
            "sentiment": str(ev.get("sentiment") or ""),
            "risk": str(ev.get("risk") or ""),
            "summary": str(ev.get("summary") or ""),
            "suggestion": str(ev.get("suggestion") or ""),
            "heat": sum(heat_of(m) for m in members),
            "post_count": len(members),
            "platforms": "·".join(sorted({PF_NAME.get(m["platform"], m["platform"])
                                          for m in members})),
            "first_ts": min(str(m.get("published_at") or "") for m in members),
            "posts": members,
        })
    out.sort(key=lambda x: x["heat"], reverse=True)
    if total_n > top_n:
        print(f"[brief][events] 窗口内 {total_n} 帖，取热度 Top {top_n} 参与归组")
    return out


def build_batch_brief(conn, batch: str, start: datetime, end: datetime,
                      crawl_stats: dict, prune: dict, hot_stats: dict,
                      app_stats: dict | None = None,
                      events: list[dict] | None = None) -> str:
    """批次简报 markdown（DB 为主；事件聚合为 LLM 可选，None 时降级逐帖）。

    crawl_stats: {platform: {rc, new_posts, new_comments}}（本次运行）
    prune: prune_posts 返回（仅对本次新增生效）
    hot_stats: {platform: {ids, rc, new_posts, new_comments}} 或 {}（增量批次无热帖刷新）
    app_stats: run_application_layer 返回 或 None
    events: window_events 返回（事件 dict 列表）；None = LLM 不可用 → 标注降级
    """
    ws = window_stats(conn, start, end)
    pf_names = {"wb": "微博", "xhs": "小红书", "dy": "抖音"}
    L: list[str] = []
    L.append(f"# 舆情爬取批次简报 · {batch} 点批次")
    L.append("")
    L.append(f"> 窗口 **[{start:%Y-%m-%d %H:%M}, {end:%Y-%m-%d %H:%M})**（固定窗口，铁律 #1）")
    L.append("> 抓取层零损失：仅对本次运行新增帖子做窗口/AND 剪枝；历史帖子与全部评论永不删除。")
    L.append("")
    L.append("## 爬取与入库（本次运行）")
    L.append("")
    L.append("| 平台 | 爬取状态 | 新增帖子 | 新增评论 |")
    L.append("|---|---|---|---|")
    for pf, s in crawl_stats.items():
        rc = "OK" if s.get("rc") == 0 else f"退出码 {s.get('rc')}"
        L.append(f"| {pf_names.get(pf, pf)} | {rc} | {s.get('new_posts', 0)} | {s.get('new_comments', 0)} |")
    if not crawl_stats:
        L.append("| - | （未爬取） | - | - |")
    L.append("")
    L.append(f"剪枝（仅新增 {sum(s.get('new_posts', 0) for s in crawl_stats.values())} 帖）："
             f"保留 {prune.get('kept', 0)} | 出窗删 {prune.get('dropped_window', 0)} "
             f"| AND 不满足删 {prune.get('dropped_filter', 0)}")
    L.append("")
    L.append("## 窗口统计（库内，含历史运行）")
    L.append("")
    per = " ｜ ".join(f"{pf_names.get(k, k)} {v}" for k, v in sorted(ws["per_platform"].items())) or "无"
    L.append(f"- 窗口内帖子 **{ws['posts']}** 条（{per}）")
    L.append(f"- 窗口内相关评论 **{ws['comments']}** 条")
    L.append("")
    # ---- 事件聚合（事件维度：LLM 把多帖同事件合并；数值以 DB 实测重算） ----
    L.append("## 事件聚合（窗口内，多帖同事件合并）")
    L.append("")
    if events is None:
        L.append("> ⚠️ LLM 事件归组本次不可用（服务未启动/调用失败），其余章节仍按逐帖展示。")
        L.append("")
    elif not events:
        L.append("窗口内未发现多帖同事件。")
        L.append("")
    else:
        L.append("| # | 事件 | 情感 | 风险 | 帖数 | 平台 | 总热度 | 摘要 |")
        L.append("|---|------|------|------|------|------|--------|------|")
        for i, ev in enumerate(events[:10], 1):
            L.append(f"| {i} | {_cell(ev['name'])} | {_cell(ev['sentiment'])} "
                     f"| {_cell(ev['risk'])} | {ev['post_count']} "
                     f"| {_cell(ev['platforms'])} | {ev['heat']} | {_cell(ev['summary'])} |")
        L.append("")
        for i, ev in enumerate(events[:5], 1):
            L.append(f"**事件 {i} · {ev['name']}**（{ev['post_count']} 帖 · "
                     f"总热度 {ev['heat']} · 首发 {_ts_disp(ev['first_ts'])}）")
            L.append("")
            if ev.get("summary"):
                L.append(f"> {ev['summary']}")
                L.append("")
            L.append("| 源帖 | 平台 | 发布时间 | 热度 | 内容摘录 | 链接 |")
            L.append("|------|------|----------|------|----------|------|")
            for p in sorted(ev["posts"], key=heat_of, reverse=True):
                link = f"[打开]({p['url']})" if p.get("url") else "-"
                L.append(f"| {pf_names.get(p['platform'], p['platform'])} "
                         f"| {_ts_disp(p.get('published_at'))} | {heat_of(p)} "
                         f"| {_cell(p.get('content') or '')[:40]} | {link} |")
            if ev.get("suggestion"):
                L.append("")
                L.append(f"> 建议: {ev['suggestion']}")
            L.append("")
    if hot_stats:
        L.append("## 7 天热帖评论增量刷新")
        L.append("")
        L.append("| 平台 | 直采 | 新增帖子 | 新增评论 |")
        L.append("|---|---|---|---|")
        for pf, s in hot_stats.items():
            rc = "OK" if s.get("rc") == 0 else f"退出码 {s.get('rc')}"
            L.append(f"| {pf_names.get(pf, pf)} | {s.get('ids', 0)} 条（{rc}） "
                     f"| {s.get('new_posts', 0)} | {s.get('new_comments', 0)} |")
        L.append("")
    warns = top_warnings(conn, start, end)
    L.append(f"## 负面预警（场景词 ∧ 负面信号词，窗口内 Top {len(warns)}）")
    L.append("")
    if warns:
        L.append("| 场景词 | 负面词 | 场景/负面类别 | 平台 | 热度 | 帖子 |")
        L.append("|---|---|---|---|---|---|")
        for w in warns:
            content = (w["content"] or "").replace("|", "/").replace("\n", " ")
            link = f"[链接]({w['url']})" if w["url"] else "-"
            cats = f"{w['scene_category'] or '-'}/{w['neg_category'] or '-'}"
            L.append(f"| {w['scene_word']} | {w['neg_word']} | {cats} "
                     f"| {pf_names.get(w['platform'], w['platform'])} | {w['heat']} "
                     f"| {content[:30]}… {link} |")
    else:
        L.append("（无）")
    L.append("")
    if app_stats:
        L.append("## 应用层（入库后处理）")
        L.append("")
        L.append(f"- 处理帖子 {app_stats.get('posts', 0)}：热点话题 {app_stats.get('hot_topic', 0)} "
                 f"| 场景 {app_stats.get('scene', 0)} | 类别 {app_stats.get('category', 0)}")
        L.append(f"- 负面预警（AND）{app_stats.get('warnings', 0)} 条 / "
                 f"{app_stats.get('warn_posts', 0)} 帖")
        L.append("")
    L.append(f"_生成时间 {datetime.now():%Y-%m-%d %H:%M:%S} · 太原舆情监测系统_")
    return "\n".join(L)


def push_batch_brief(conn, batch: str, start: datetime, end: datetime,
                     crawl_stats: dict, prune: dict, hot_stats: dict,
                     app_stats: dict | None = None, send: bool = True) -> Path:
    """生成简报 → 写 reports/ → （可选）邮件推送 → 记 runs 日志。返回文件路径。"""
    # 事件聚合（1 次 LLM 调用）：失败/服务不可用返回 None → 简报标注降级逐帖，绝不阻断批次
    events = None
    try:
        events = window_events(conn, start, end)
    except Exception as exc:
        print(f"[brief] 事件归组异常，降级逐帖展示: {exc}")
    md = build_batch_brief(conn, batch, start, end, crawl_stats, prune, hot_stats,
                           app_stats, events=events)
    REPORTS.mkdir(exist_ok=True)
    date_str = start.strftime("%Y-%m-%d")
    path = REPORTS / f"{date_str}-{batch}点批次-简报.md"
    path.write_text(md, encoding="utf-8")
    print(f"[brief] 已生成 {path}")
    log_run(conn, "brief",
            f"{batch}点 窗口={start:%m-%d %H:%M}~{end:%m-%d %H:%M} "
            f"新增={sum(s.get('new_posts', 0) for s in crawl_stats.values())} "
            f"保留={prune.get('kept', 0)} 出窗={prune.get('dropped_window', 0)} "
            f"AND删={prune.get('dropped_filter', 0)}")
    if send:
        import notify
        notify.send_report(f"太原舆情爬取批次简报 {batch} 点 {start:%m-%d %H:%M}", md)
        print("[brief] 邮件已推送")
    return path
