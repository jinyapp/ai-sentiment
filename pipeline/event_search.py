# -*- coding: utf-8 -*-
"""热点事件二次检索扩展（2026-11-16，评论驱动的舆情核心第二步）。

## 定位（用户需求原话）

「每个热点事件希望能确定后，再次检索相关事件，尽量把所有渠道相关评论都搜集下来，
并分析。」——事件归组（events.py）只看**已采到的帖子**，单帖事件的评论只有那一条
帖的评论区；同一件事在微博/头条/小红书别的角落还有大量相关帖与评论没进库。
本模块在事件确定后（run_daily 顺序：events → **本模块** → event_comments → report）：

  1. 选事件：与 event_comments 同一套口径（select_events：负面 高/中风险全收
     + 多帖热点事件，按风险优先、热度降序）；
  2. 回搜：把事件名**拆成搜索式**（jieba 去概括词，留「地名 + 核心词」，见
     build_queries），投各平台搜索流（wb=real_time 实时流 / xhs / tt），
     max_comments=0 只采帖（评论端点风控最高，评论统一由 event_comments 补采）；
  3. 挂回：候选帖 = 本轮新采 + 窗口内**未挂任何事件的孤儿帖**（跨批也幂等）；
     四级判定——名称原样出现 / 相似度 ≥0.55 / 非地名特征词命中 ≥2 直挂；
     单特征词命中或 0.30~0.55 走 LLM 语义判定（失败退回不挂，宁缺勿错）；
     纯地名命中不算（满屏都是「太原」）；
     挂回 = event_posts 台账 + _recompute 重算聚合（帖量/热度/逐日快照）；
  4. 评论：下一步 event_comments 会把新挂回的成员帖一并定向补评论、判情感、
     聚合观点——本模块只负责「把帖子找回来」，不碰评论。

## 口径铁律（继承 hot_crawl 的血泪）

  - **ingest 窗口 = 报告窗口 [ws, we)**：绝不用宽窗。搜索结果里的历史帖（几天前
    发布）会被窗口过滤挡在库外——它们属于已发晚报的旧口径，事后改写统计是大忌。
  - **搜索流 = real_time 实时流**：热门流按互动排序，返回的多是几天前的帖，
    当日窗口下入库 0（2026-10-27 实测 1152 条命中全部出窗）。
  - **采集互斥**：与全量/增量批共用 Chrome profile + SQLite，先抢 logs\.crawl.lock，
    锁被占（18:00 增量还没跑完）→ 本轮整体跳过，不硬跑。

## 失败语义

任何一步失败只丢当轮扩展结果（事件少挂几条帖），绝不阻断晚报：
平台级失败 continue、LLM 判定失败退回规则匹配、匹配 0 条也正常收尾。
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "pipeline") not in sys.path:
    sys.path.insert(0, str(ROOT / "pipeline"))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from crawl_common import acquire_lock, release_lock  # noqa: E402
from db import get_conn, log_run  # noqa: E402
from event_comments import select_events  # noqa: E402  (同一套选事件口径)
from event_lifecycle import _norm, _recompute, name_sim  # noqa: E402

# 名称相似度直挂阈值：这里只决定「帖子挂到哪个已有事件」，不写事件台账，故比
# event_lifecycle 的合并阈值（NAME_WEAK 0.60 + 第二证据）松一档，取 0.55。
# 低于它的走 LLM 语义判定兜底，LLM 挂了就不挂——「宁可少挂，不可错挂」，
# 错帖混进事件会把评论聚合的观点带偏（比少挂几条严重得多）。
DIRECT_MATCH = 0.55
LLM_MATCH_LO = 0.30
LLM_CAND_CAP = 30          # 每事件送 LLM 判定的边缘候选上限
KW_MAX_LEN = 30            # 事件名截断长度（搜索关键词过长召回发散）

SYS_PROMPT = (
    "你是舆情分析助手。给你一个已登记的舆情事件和一批刚采到的新帖标题。"
    "请判断哪些帖子讲的是**同一件真实发生的事**（同一人物/同一地点/同一主体），"
    "只输出 JSON：{\"ids\": [命中帖子的序号, ...]}。"
    "注意：同一大类但不同具体事件（两起不同火灾）不算同一条；拿不算就不选。"
    "没有命中的话输出 {\"ids\": []}。不要解释。")


def _event_keyword(ev: dict) -> str:
    """事件名 → 搜索关键词：剥话题符号，截断到 KW_MAX_LEN。"""
    kw = re.sub(r"[#＃]", "", str(ev.get("name_use") or ev.get("name") or "")).strip()
    return kw[:KW_MAX_LEN]


# 概括词黑名单（2026-11-16 实测后新增）：事件名是 LLM 写的**摘要式短语**
# （「太原初雪美景」「太原路段施工进展」），微博搜索按词匹配正文，这种短语
# 几乎不会原样出现 —— 实测完整名召回的全是几个月前的旧帖（出窗即被丢），
# 剥掉概括词、留「地名 + 核心名词」后才有当天新帖：
#   太原初雪美景   → 10 条全旧帖   ｜ 太原 初雪 → 当天/隔天多条
#   太原路段施工进展 → 10 条全旧帖 ｜ 太原路段施工 → 当天高速路况多条
# 只去概括词、不删实义词，避免把「施工」这类真正的信号词一起丢掉。
GENERIC_WORDS = {
    "事件", "情况", "进展", "最新", "消息", "通报", "舆情", "关注", "热议", "引发",
    "持续", "后续", "问题", "现象", "美景", "现场", "视频", "曝光", "回应", "调查",
    "处置", "影响", "原因", "结果", "相关", "发生", "出现", "进行", "已经", "目前",
    "表示", "认为", "网友", "市民", "居民", "有关", "方面", "工作", "活动", "系列",
}


def build_queries(evs: list[dict], cap: int = 12) -> list[tuple[dict, str]]:
    """事件 → 搜索式（每个事件 1 个，按事件顺序，去重后截断到 cap）。

    规则：jieba 分词 → 去概括词 → 取前 3 个实义词用空格连接（微博按 AND 匹配，
    空格只影响可读性）。剥完不足 4 字或分词失败 → 退回事件名原文。
    """
    import jieba

    out: list[tuple[dict, str]] = []
    seen: set[str] = set()
    for ev in evs:
        name = _event_keyword(ev)
        if not name:
            continue
        try:
            terms = [w for w in jieba.cut(name)
                     if (len(w) >= 2 or w.isdigit()) and w not in GENERIC_WORDS]
        except Exception:  # noqa: BLE001 —— jieba 词典异常不该毁掉整轮
            terms = []
        q = " ".join(terms[:3]).strip()
        if len(q) < 4:
            q = name[:KW_MAX_LEN]
        if q in seen:
            continue
        seen.add(q)
        out.append((ev, q[:KW_MAX_LEN]))
        if len(out) >= cap:
            break
    return out


def _dedup_kws(kws: list[str]) -> list[str]:
    """子串去重：互为子串时只留更长的一方（同一事件的两种表述，交集极大）。"""
    out: list[str] = []
    for k in sorted({k for k in kws if k}, key=lambda x: -len(x)):
        if not any(k in held or held in k for held in out):
            out.append(k)
    return out


def _head(content: str | None, n: int = 100) -> str:
    return re.sub(r"\s+", " ", str(content or "")).strip()[:n]


def _llm_assign(ev: dict, cands: list[dict]) -> set[str]:
    """LLM 语义判定边缘候选。失败/不可用 → 空集（调用方全部不挂）。"""
    if not cands:
        return set()
    try:
        import llm
        from analyze import _extract_json
    except Exception as e:  # noqa: BLE001
        print(f"[ev-search] LLM 不可用，边缘候选全部不挂: {type(e).__name__}: {e}")
        return set()
    listing = "\n".join(
        f"{i + 1}. {_head(c['content'])}" for i, c in enumerate(cands))
    fact = (f"事件：{ev['name_use']}\n"
            f"摘要：{(ev.get('summary') or '')[:120]}\n"
            f"新帖候选：\n{listing}")
    for attempt, temp in enumerate((0.0, 0.0)):
        try:
            raw = llm.chat(
                [{"role": "system", "content": SYS_PROMPT},
                 {"role": "user", "content": fact}],
                temperature=temp, max_tokens=300)
        except Exception as e:  # noqa: BLE001
            print(f"[ev-search] LLM 判定失败（第 {attempt + 1} 次）: {e}")
            continue
        data = _extract_json(raw)
        if not isinstance(data, dict):
            continue
        ids = data.get("ids")
        if not isinstance(ids, list):
            continue
        out = set()
        for x in ids:
            try:
                idx = int(x)
            except (TypeError, ValueError):
                continue
            if 1 <= idx <= len(cands):
                out.add(str(cands[idx - 1]["id"]))
        return out
    return set()


# 纯地名/区划词：单独命中不算「同一件事」的信号（满屏都是「太原」），
# 只作为特征词命中的加权条件，不能单独把帖子挂进某个事件。
PLACE_HITS = {
    "太原", "太原市", "山西", "山西省", "并州", "迎泽", "迎泽区", "小店", "小店区",
    "杏花岭", "杏花岭区", "尖草坪", "尖草坪区", "万柏林", "万柏林区", "晋源", "晋源区",
    "清徐", "阳曲", "娄烦", "古交",
}


def _event_terms(ev: dict) -> list[str]:
    """事件名 → 特征词（与 build_queries 同一套 jieba + 概括词剥离口径）。

    为什么需要它：事件名是 6~10 字的**概括短语**，帖文是几十上百字，字符级
    name_sim 天然接近 0（实测同一场初雪：`太原初雪美景` vs 「太原娄烦县皇姑山初雪」
    只有 0.04），光靠相似度永远挂不上。改成「特征词命中」后语义一致就能被识别。
    """
    import jieba
    name = _event_keyword(ev)
    try:
        return [w for w in jieba.cut(name)
                if (len(w) >= 2 or w.isdigit()) and w not in GENERIC_WORDS]
    except Exception:  # noqa: BLE001
        return []


def match_posts_to_events(conn, new_posts: list[dict], evs: list[dict],
                          use_llm: bool = True) -> dict[str, list[dict]]:
    """新帖 → 事件归属。返回 {event_id: [post, ...]}（一帖只归最匹配的一个事件）。

    判定顺序（前三级直挂，第四级交 LLM，都不中就不挂）：
      ① 归一化事件名是帖文子串（强信号，如热搜话题名原样出现）；
      ② name_sim ≥ DIRECT_MATCH（0.55，长度接近的标题）；
      ③ 事件**非地名特征词**命中 ≥2 个（如「初雪」+「雾凇」）——短名 vs 长文的
         主力通道，2026-11-16 实测补上：缺这级时同一场初雪的帖全挂不上；
      ④ 只有 1 个非地名特征词命中，或 name_sim 在 0.30~0.55 → LLM 语义判定
         （判断「同一件真实发生的事」，失败退回不挂）。
    纯地名（太原/山西/区县）单独命中**不挂**——满屏都是「太原」，那是噪声不是信号。
    """
    terms_map = {str(ev["id"]): [_norm(t) for t in _event_terms(ev)] for ev in evs}
    scored: dict[str, list[tuple[float, dict]]] = {}
    borderline: dict[str, list[dict]] = {}
    for p in new_posts:
        head_n = _norm(_head(p["content"], 120))
        if not head_n:
            continue
        best_direct: tuple[float, dict | None] = (0.0, None)
        best_border: tuple[float, dict | None] = (0.0, None)
        for ev in evs:
            eid = str(ev["id"])
            ev_n = _norm(ev["name_use"])
            sim = name_sim(_head(p["content"], 60), ev["name_use"])
            hits = [t for t in terms_map.get(eid) or [] if t and t in head_n]
            strong = [t for t in hits if t not in PLACE_HITS]
            if ev_n and len(ev_n) >= 4 and ev_n in head_n:
                sc = max(0.90, sim)                 # ① 名称原样出现
            elif sim >= DIRECT_MATCH:
                sc = sim                            # ② 标题近似
            elif len(strong) >= 2:
                sc = 0.65                           # ③ 两个特征词同现
            else:
                sc = 0.0
            if sc > best_direct[0]:
                best_direct = (sc, ev)
                continue
            if sc == 0.0 and (sim >= LLM_MATCH_LO or strong):
                bsc = max(sim, 0.40 if strong else 0.0)
                if bsc > best_border[0]:
                    best_border = (bsc, ev)
        if best_direct[1] is not None:
            scored.setdefault(str(best_direct[1]["id"]), []).append((best_direct[0], p))
        elif best_border[1] is not None:
            borderline.setdefault(str(best_border[1]["id"]), []).append(p)
    if use_llm and borderline:
        for eid, ev in ((str(e["id"]), e) for e in evs):
            cands = borderline.get(eid) or []
            if not cands:
                continue
            hit = _llm_assign(ev, cands[:LLM_CAND_CAP])
            if hit:
                print(f"[ev-search] LLM 边缘判定：事件「{ev['name_use'][:20]}」"
                      f"候选 {min(len(cands), LLM_CAND_CAP)} 条命中 {len(hit)} 条")
                for p in cands:
                    if str(p["id"]) in hit:
                        scored.setdefault(eid, []).append((LLM_MATCH_LO, p))
    # 一帖只归一个事件：按分数取最高
    post_best: dict[str, tuple[float, str, dict]] = {}
    for eid, lst in scored.items():
        for sc, p in lst:
            pid = str(p["id"])
            if pid not in post_best or sc > post_best[pid][0]:
                post_best[pid] = (sc, eid, p)
    out: dict[str, list[dict]] = {}
    for _, eid, p in post_best.values():
        out.setdefault(eid, []).append(p)
    return out


def attach(conn, eid: str, posts: list[dict], run_day: str) -> int:
    """帖子挂进 event_posts 台账 + 重算事件聚合。返回新增挂载数。"""
    n = 0
    for p in posts:
        day = (p.get("published_at") or run_day)[:10]
        cur = conn.execute(
            "INSERT OR IGNORE INTO event_posts(event_id, post_id, day) VALUES (?,?,?)",
            (int(eid), str(p["id"]), day))
        n += cur.rowcount if cur.rowcount > 0 else 0
    conn.commit()
    if n:
        _recompute(conn, int(eid), run_day)
    return n


def run(ws: str, we: str, max_events: int = 8, budget_min: float | None = None,
        platforms: list[str] | None = None, use_llm: bool = True,
        pace: str | None = "slow", crawl_sources: bool = True) -> dict:
    conn = get_conn()
    t0 = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        # 节奏档案（2026-11-16）：本模块只搜 5~8 个事件名，是「短时高频」的典型
        # 受害场景（词与词之间厂商侧无停顿）。默认走 slow：2 词/片 + 片间 20~35s +
        # 单请求 12s，压成人工逐条搜索的节奏。
        import risk_control as rc_ctl
        prof = rc_ctl.apply_profile(pace)
        if prof:
            t = rc_ctl.section("throttle")
            print(f"[ev-search] 节奏档案 {pace}：单请求间距 {t['crawl_max_sleep_sec']}s / "
                  f"片间 {t['inter_run_sleep_sec']}+U(0,{t['inter_run_jitter_sec']})s / "
                  f"{rc_ctl.section('breaker').get('chunk_size')} 词 1 片（模拟逐条人工搜索）")
        evs = select_events(conn, ws, we, max_events)
        if not evs:
            print("[ev-search] 窗口内无待扩展事件，本轮跳过")
            log_run(conn, "event_search", "events=0")
            conn.commit()
            return {"events": 0}
        pairs = build_queries(evs)
        kws = [q for _, q in pairs]
        print(f"[ev-search] 待扩展事件 {len(evs)} 个 / 回搜式 {len(kws)} 个：")
        for ev, q in pairs:
            print(f"  · 「{ev['name_use'][:24]}」→ 搜索式「{q}」")

        from collect_social import crawl, ingest_platform, load_platforms
        pls = [p.strip() for p in (platforms or load_platforms()) if p.strip()]

        new_posts: list[dict] = []
        rc_worst = 0
        if not crawl_sources:
            print("[ev-search] --no-crawl：跳过采集，只对窗口内帖子重跑匹配")
            pls = []
        # 采集互斥：锁被占（增量批没跑完）→ 整体跳过（SystemExit 3 由调用方吞）
        if crawl_sources:
            acquire_lock("event_search")
        try:
            for pf in pls:
                st: dict = {}
                try:
                    rc = crawl(pf, kws, max_comments=0,
                               weibo_search_type="real_time",
                               stats_out=st, budget_min=budget_min)
                    if rc != 0:
                        rc_worst = max(rc_worst, rc)
                except Exception as e:  # noqa: BLE001 —— 平台级失败不牵连其他平台
                    print(f"[ev-search] 平台 {pf} 回搜失败（跳过）: "
                          f"{type(e).__name__}: {e}")
                    continue
                np_, _ = ingest_platform(conn, pf, window=(ws, we),
                                         files_since=ws[:10])
                tripped = "（熔断，部分词放弃）" if st.get("breaker_tripped") else ""
                print(f"[ev-search] 平台 {pf}: 新增帖 {np_} 条 rc={rc}{tripped}")
            # 新采帖 is_local 未判定 → 先物化属地标记（评论聚合不依赖，但
            # 事件属地口径/后续分析要用）
            try:
                from local_flag import refresh_flags
                fl = refresh_flags(conn, only_unset=True)
                print(f"[ev-search] 属地标记回填：判 {fl.get('scanned', 0)} 条"
                      f"（属地 {fl.get('local', 0)}）")
            except Exception as e:  # noqa: BLE001
                print(f"[ev-search] 属地标记回填失败（不影响挂载）: {e}")
            # 候选帖 = 本轮新增（collected_at ≥ t0，ISO 带 T 老坑 → replace）
            #        ∪ 窗口内**尚未挂任何事件**的孤儿帖。
            # 为什么加后半段（2026-11-16）：帖子可能已被别的批次（增量批/热榜转采）
            # 采过，此时「新增」为空，但正是这些帖最该被补挂——只看新增会让二次检索
            # 在重复运行/跨批场景下永远挂不上，也破坏了幂等可重跑。
            rows = conn.execute(
                """SELECT p.id, p.platform, p.content, p.published_at FROM posts p
                    WHERE p.published_at >= ? AND p.published_at < ?
                      AND (replace(p.collected_at,'T',' ') >= ?
                           OR NOT EXISTS (SELECT 1 FROM event_posts ep
                                           WHERE ep.post_id = p.id))""",
                (ws, we, t0)).fetchall()
            new_posts = [dict(r) for r in rows]
            print(f"[ev-search] 候选帖 {len(new_posts)} 条（本轮新增 + 窗口内孤儿帖），开始匹配")
            by_event = match_posts_to_events(conn, new_posts, evs, use_llm=use_llm)
            day = we[:10]
            total_attach = 0
            for eid, posts in by_event.items():
                ev = next(e for e in evs if str(e["id"]) == eid)
                n = attach(conn, eid, posts, day)
                total_attach += n
                print(f"  · 「{ev['name_use'][:20]}」新挂 {n} 帖"
                      f"（{_head(posts[0]['content'], 24)}… 等）")
            log_run(conn, "event_search",
                    f"events={len(evs)} kws={len(kws)} new_posts={len(new_posts)} "
                    f"attached={total_attach} rc={rc_worst}")
            conn.commit()
            print(f"[ev-search] 完成：新帖 {len(new_posts)} 条 → 挂回事件 {total_attach} 条"
                  f"（rc={rc_worst}）")
            return {"events": len(evs), "new_posts": len(new_posts),
                    "attached": total_attach, "rc": rc_worst}
        finally:
            if crawl_sources:
                release_lock()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="热点事件二次检索扩展（出报前跑）")
    ap.add_argument("--window-start", required=True,
                    help="统计窗口起点 YYYY-MM-DD HH:MM:SS")
    ap.add_argument("--window-end", required=True, help="统计窗口终点（不含）")
    ap.add_argument("--events", type=int, default=8,
                    help="最多扩展的事件数（默认 8，与 event_comments 同口径）")
    ap.add_argument("--budget-min", type=float, default=None,
                    help="单平台搜索预算（分钟），默认走配置")
    ap.add_argument("--platforms", default=None,
                    help="逗号分隔平台（默认 topics.yaml settings.platforms）")
    ap.add_argument("--no-llm", action="store_true",
                    help="关闭边缘候选的 LLM 语义判定（只用规则直挂）")
    ap.add_argument("--no-crawl", action="store_true",
                    help="跳过采集，只用窗口内已有帖子重跑事件匹配（调试/补挂用）")
    ap.add_argument("--pace", default="slow", choices=["slow", "normal"],
                    help="采集节奏：slow（默认，1 词 1 片 + 12s 请求间距 + 20~35s 片间停顿，"
                         "压成人工搜索节奏）/ normal（沿用全量批节奏）")
    args = ap.parse_args()
    try:
        run(args.window_start, args.window_end, args.events, args.budget_min,
            args.platforms.split(",") if args.platforms else None,
            use_llm=not args.no_llm,
            pace=None if args.pace == "normal" else args.pace,
            crawl_sources=not args.no_crawl)
    except SystemExit as e:
        # acquire_lock 锁被占时 sys.exit(3)：晚报主流程继续，本步只跳过
        if e.code == 3:
            print("[ev-search] 另一采集任务在跑（锁占用），本轮跳过")
            return 3
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
