"""评论抽样分析（P2-2，2026-10-27）。

## 为什么要独立一批，而不是继续搭帖分析的便车

帖分析（analyze.py）的 prompt 本就带 8 条高赞评论，顺带判情感，零额外调用——看起来
已经「有评论分析」了。但覆盖面只有属地帖评论的 3.3%（722/21802），而且只覆盖「帖子
本身被分析过」的那部分，报告里的「评论区情绪」长期挂着一句「已判 X/Y」，等于没有。

**一个被实测推翻的假设（记在这里免得后人重走）**：本模块开工时的判断是「按 liked_count
取前 8 条会系统性偏正面」——高赞位被「支持」「点赞」这类零成本附和占满，批评沉在中后段。
听起来很合理，但实测不成立：53 个帖内两档配对比较，高赞档负面 61/306=20%、随机档
28/146=19%，差 −0.8pp；逐帖方向 12 帖随机更负 / 16 帖更负于高赞 / 25 帖持平，是噪声。
当初 727 条样本 60% 正面也不是偏倚，而是**跨全部帖（含大量正面帖）的分布**被误读成
「帖内偏倚」。教训：样本构成问题要拿帖内配对比较来验，不能拿跨帖分布推断。

所以随机档的角色从「主力样本」降为「**审计档**」：每帖只抽 2 条（风险帖 3 条），
量小但持续存在，用来长期监控「高赞档是不是开始偏了」。一旦哪期两档差 ≥15pp，
report.py 会显式告警并以随机档为准——有这个哨兵在，将来点赞机制若变化能第一时间发现。

## 本批真正交付的价值

① **覆盖面**：把评论判定从「分析帖的顺带产物」变成独立批次，覆盖全部属地帖评论，
   不再依赖帖子是否被分析过。
② **诉求抽取（points）**：这是原来完全没有的维度——原帖说事件，评论里骂的是处置。
   抽出的「指责物业不作为」「质疑收费依据」这类短句，直接构成报告的「评论区集中诉求」。
③ **风险帖加预算**：负面/高风险帖的高赞档 8 条、随机档 3 条（普通帖 5 + 2）。
   评论区是次生风险的主要来源，预算优先给最可能藏风险的评论区。
④ **批量打包，一次调用 12 条**。逐条调用会把 TTFT（实测 2.5~9s）乘 12；实测 40 次
   调用 0 失败、469 条评论 4.5 分钟，稳定优先于极端提速。

## 口径与边界

- 只判 sentiment + points，不重判帖子本身——帖子维度已有 analyses。
- 已判过的评论默认跳过（--redo 强制重判）。
- 报告层**必须标明这是抽样估计**，且两档差大时以随机档为准；不能把样本分布写成
  「评论区 X%」（那是把分母换成样本却不说，属于造假）。

## 口径与边界

- 只判 sentiment + points（诉求/指责对象），不重判帖子本身——帖子维度已有 analyses。
- 已经是 ride/hot 档判过的评论默认跳过（--redo 可强制重判）。
- 报告层消费时**必须分开报 hot 与 rand 两档**，否则抽样偏倚被平均掉；
  两档差异本身就是结论（见 report.py 的「评论区情绪」段）。

用法：
  python pipeline/comment_analyze.py                 # 增量：没判过的、近 7 天属地帖
  python pipeline/comment_analyze.py --backfill      # 全量回填（可配 --budget 限流）
  python pipeline/comment_analyze.py --limit 20 --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
import llm  # noqa: E402
import risk_control as rc_ctl  # noqa: E402  (读 comments.judge.mode)
from db import get_conn, log_run, now_iso  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# ---- 抽样参数 ---------------------------------------------------------------
# 随机档 = 审计档，不是主力：实测两档无显著差异（差 −0.8pp），加大只会浪费预算；
# 留少量持续跑，是为了将来点赞机制变化时能第一时间发现偏倚（见模块 docstring）。
HOT_N = 5              # 每帖保留的高赞评论数（头版可见内容，报告要引用的原文）
# 负面/高风险帖：高赞档加宽（评论本身是次生舆情）。
# 2026-11-09 P2-4：重点帖抓取上限提到 50 条（risk.yaml premium_max_comments_per_post），
# 判定样本同步 8→15 / 3→5 —— 抓 50 条却只判 11 条，评论情绪仍然只是 11 条的分布。
HOT_N_RISKY = 15
RAND_N = 2             # 审计档（尾部情绪，用于长期监控偏倚）
RAND_N_RISKY = 5
RISK_THRESHOLD = 0.5   # analyses.risk 达到此值视为高风险帖
MIN_CM_LEN = 4         # 太短的评论（表情/"哈哈"）没有判定价值，省 token
BATCH = 12             # 一次 LLM 调用打包多少条评论
# 全量判定档（2026-12-04）：分层采集把前 10 帖的评论采全（单帖可达 2000+ 条），
# 若仍按 hot5/rand2 抽样，就是「采了不判」——报告里 4000 条只判了 200 条，
# 负面率还是建立在 5% 样本上，采集白花钱。--all / comments.judge.mode=all 时
# 该帖**全部**评论送判，sample_kind 记 'all'（报告据此把「抽样估计」改成「全量判定」）。
ALL_BATCH = 20         # 全量档一次打包条数：20 条/次时单条评论仍只占 ~40 token，
                       # 再高则一批 JSON 解析失败会连带丢 30+ 条
MAX_CM_CHARS = 110     # 单条评论截断长度
DEFAULT_BUDGET = 4000  # 单轮最多判多少条评论（≈ 340 次调用 ≈ 20 分钟）
INCREMENTAL_DAYS = 7   # 增量模式只看近 N 天的属地帖
# 00:00~03:00 是全量批（采集+analyze+events）的窗口，本批与它抢 GPU 会拖慢 analyze，
# 进而拉低晚报的分析覆盖率（P0 的闸门就是按覆盖率卡的）。这段时间让路。
QUIET_HOURS = (0, 3)


SYSTEM_PROMPT = (
    "你是资深舆情分析师，负责判读网民评论。"
    "直接输出一个 JSON 对象，不要输出任何解释、前缀、后缀或代码块。"
    "铁律：只依据评论原文作答，不得补充原文没有的信息。"
)

USER_TEMPLATE = """下面是抽自同一条帖子的 {n} 条网友评论（帖子主题：{topic}）。

{lines}

请逐条判断，输出 JSON：
{{
  "items": [
    {{"i": 序号,
      "s": "pos|neg|neu 三选一（评论本身表达的情绪，不是帖子整体倾向；反讽、阴阳怪气算 neg）",
      "p": "该条的核心诉求或指责对象，14 字以内；正面/中性评论给空字符串"}}
  ]
}}

要求：
- items 数量必须等于 {n}，序号从 1 开始，不得跳过或合并。
- p 只写评论里真实出现的内容（如「要求退费」「质疑收费依据」「指责物业不作为」），
  不要写「表示不满」这种空话，也不要补充评论没提的主体。
- 纯表情、纯标点、无意义的评论给 neu，p 给空字符串。"""

RETRY_SUFFIX = (
    "\n\n注意：你上一次的输出无法解析为 JSON。请严格只输出一个 JSON 对象，"
    "不要任何解释、前缀、后缀或代码块围栏。"
)


# ---- 抽样 -------------------------------------------------------------------
def _h(key: str) -> str:
    """稳定哈希：同一条评论在任何机器、任何时刻的抽样顺序都一致。"""
    return hashlib.md5(key.encode("utf-8")).hexdigest()


def sample_comments(conn, post_id: str, hot_n: int, rand_n: int,
                    skip_judged: bool = True, all_mode: bool = False) -> list[dict]:
    """从一条帖子的评论里抽样本 → [{'id','content','liked_count','sample_kind'}]。

    高赞档：liked_count DESC 前 hot_n 条。
    随机档：**排除已选中的高赞条**后，按 md5(comment_id) 排序取前 rand_n 条。
    两档合并去重；任一条只出现一次（同一条不会被算两次情绪）。
    all_mode=True：不抽样，全部未判评论送判，sample_kind='all'（全量判定档）。
    """
    rows = conn.execute(
        """SELECT c.id, c.content, c.liked_count, cs.sentiment
             FROM comments c
             LEFT JOIN comment_sentiments cs ON cs.comment_id = c.id
            WHERE c.post_id = ?
              AND length(coalesce(c.content,'')) >= ?""",
        (post_id, MIN_CM_LEN)).fetchall()
    if skip_judged:
        rows = [r for r in rows if not r["sentiment"]]
    if not rows:
        return []
    if all_mode:
        rows = sorted(rows, key=lambda r: (-(r["liked_count"] or 0), r["id"]))
        return [{**dict(r), "sample_kind": "all"} for r in rows]
    hot = sorted(rows, key=lambda r: (-(r["liked_count"] or 0), r["id"]))[:hot_n]
    hot_ids = {r["id"] for r in hot}
    rest = [r for r in rows if r["id"] not in hot_ids]
    # 哈希排序 = 与点赞/时间都无关的均匀抽样；同一帖两次跑抽出同一组
    rest.sort(key=lambda r: _h(f"{post_id}:{r['id']}"))
    rand = rest[:rand_n]
    out = [{**dict(r), "sample_kind": "hot"} for r in hot]
    out += [{**dict(r), "sample_kind": "rand"} for r in rand]
    return out


def target_posts(conn, days: int | None, limit: int | None,
                 post_ids: list[str] | None = None) -> list[dict]:
    """待抽样的帖子：属地 ∧ 有评论 ∧ 还有未判评论。

    排序按「负面/高风险优先 → 评论多优先」：预算有限时先判最可能藏风险的评论区。
    days=None 表示不限时间（全量回填）。
    """
    sql = """
        SELECT p.id, p.keyword, p.comment_count,
               a.sentiment, COALESCE(a.risk, 0) AS risk, a.topic,
               (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) AS cm_total,
               (SELECT COUNT(*) FROM comments c
                  LEFT JOIN comment_sentiments cs ON cs.comment_id = c.id
                 WHERE c.post_id = p.id AND cs.comment_id IS NULL
                   AND length(coalesce(c.content,'')) >= :minlen) AS cm_todo
          FROM posts p
          JOIN analyses a ON a.post_id = p.id
         WHERE COALESCE(p.is_local, 1) = 1
           AND EXISTS (SELECT 1 FROM comments c WHERE c.post_id = p.id)"""
    params: dict = {"minlen": MIN_CM_LEN}
    if post_ids:
        qm = ",".join(f":id{i}" for i in range(len(post_ids)))
        sql += f" AND p.id IN ({qm})"
        params.update({f"id{i}": v for i, v in enumerate(post_ids)})
    elif days:
        sql += " AND p.published_at >= :since"
        params["since"] = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    sql += """
         ORDER BY (CASE WHEN a.sentiment = 'neg' OR COALESCE(a.risk,0) >= :risk
                        THEN 0 ELSE 1 END),
                  cm_todo DESC, p.comment_count DESC"""
    params["risk"] = RISK_THRESHOLD
    rows = [dict(r) for r in conn.execute(sql, params)]
    rows = [r for r in rows if (r["cm_todo"] or 0) > 0]
    return rows[:limit] if limit else rows


# ---- 批量判定 ---------------------------------------------------------------
def _extract_json(raw: str) -> dict | None:
    """从模型输出里抠 JSON（复用 analyze.py 的容错逻辑，避免两处实现漂移）。"""
    import analyze
    return analyze._extract_json(raw)


def judge_batch(items: list[dict], topic: str = "") -> dict[str, dict] | None:
    """一次调用判一批评论 → {comment_id: {'sentiment','points'}}；失败返回 None。

    模型输出按序号对齐（items[].i），不按顺序对齐——实测模型偶发重排，
    按位置 zip 会串行错位（帖子分析的 comment_sentiments 就有这个隐患，
    这里用显式序号堵掉）。
    """
    lines = "\n".join(
        f"{i}. {(it['content'] or '').strip()[:MAX_CM_CHARS]}"
        for i, it in enumerate(items, 1))
    user_msg = USER_TEMPLATE.format(n=len(items), topic=topic or "（未标注）", lines=lines)
    payload = None
    for attempt, extra in enumerate(("", RETRY_SUFFIX)):
        try:
            raw = llm.chat(
                [{"role": "system", "content": SYSTEM_PROMPT},
                 {"role": "user", "content": user_msg + extra}],
                temperature=0.1 if attempt == 0 else 0.0, max_tokens=900)
        except Exception as e:  # noqa: BLE001
            print(f"[cm] LLM 调用失败（第 {attempt + 1} 次）: {e}")
            continue
        data = _extract_json(raw)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            payload = data
            break
    if payload is None:
        return None

    out: dict[str, dict] = {}
    for row in payload["items"]:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("i"))
        except (TypeError, ValueError):
            continue
        if not (1 <= idx <= len(items)):
            continue
        sv = str(row.get("s") or "").strip().lower()[:3]
        if sv not in ("pos", "neg", "neu"):
            continue
        pt = str(row.get("p") or "").strip()[:20]
        out[items[idx - 1]["id"]] = {"sentiment": sv, "points": pt}
    return out or None


def run(backfill: bool = False, budget: int = DEFAULT_BUDGET, limit: int | None = None,
        dry_run: bool = False, redo: bool = False, post_ids: list[str] | None = None,
        all_mode: bool = False) -> dict:
    """主流程：选帖 → 逐帖抽样 → 批量判 → 落库。返回统计。"""
    h_lo, h_hi = QUIET_HOURS
    if not backfill and not dry_run and h_lo <= datetime.now().hour < h_hi:
        print(f"[cm] {h_lo:02d}:00~{h_hi:02d}:00 是全量批窗口，本轮让路（GPU 让给 analyze）")
        return {"posts": 0, "judged": 0, "calls": 0, "failed": 0, "skipped": "quiet_hours"}
    conn = get_conn()
    try:
        days = None if backfill else INCREMENTAL_DAYS
        posts = target_posts(conn, days, limit, post_ids)
        if not posts:
            print("[cm] 没有待判评论的帖子（全部已覆盖）")
            return {"posts": 0, "judged": 0, "calls": 0, "failed": 0}

        print(f"[cm] 待抽样帖子 {len(posts)} 条，预算 {budget} 条评论"
              f"（{'全量回填' if backfill else f'近 {days} 天'}）")

        judged = calls = failed = 0
        pending: list[dict] = []
        ts = now_iso()

        def flush() -> None:
            nonlocal judged, calls, failed
            if not pending:
                return
            res = judge_batch(pending)
            calls += 1
            if res is None:
                failed += 1
                print(f"[cm] 一批 {len(pending)} 条判定失败，跳过（下轮重试）")
                pending.clear()
                return
            for it in pending:
                got = res.get(it["id"])
                if not got:
                    continue
                conn.execute(
                    """INSERT INTO comment_sentiments
                           (comment_id, sentiment, analyzed_at, points, sample_kind, source)
                       VALUES (?,?,?,?,?,'sample')
                       ON CONFLICT(comment_id) DO UPDATE SET
                           sentiment = excluded.sentiment,
                           analyzed_at = excluded.analyzed_at,
                           points = excluded.points,
                           sample_kind = excluded.sample_kind,
                           source = 'sample'""",
                    (it["id"], got["sentiment"], ts, got["points"] or None,
                     it["sample_kind"]))
                judged += 1
            conn.commit()
            pending.clear()

        for n, p in enumerate(posts, 1):
            risky = (p["sentiment"] == "neg") or (p["risk"] or 0) >= RISK_THRESHOLD
            picked = sample_comments(
                conn, p["id"],
                HOT_N_RISKY if risky else HOT_N,
                RAND_N_RISKY if risky else RAND_N,
                skip_judged=not redo, all_mode=all_mode)
            if not picked:
                continue
            if dry_run:
                kind_txt = ("全量档" if all_mode else
                            f"hot {sum(1 for x in picked if x['sample_kind'] == 'hot')} / "
                            f"rand {sum(1 for x in picked if x['sample_kind'] == 'rand')}")
                print(f"  · [{n}/{len(posts)}] {p['id']} 抽 {len(picked)} 条"
                      f"（{'风险帖' if risky else '普通帖'}：{kind_txt}）")
                continue
            batch_n = ALL_BATCH if all_mode else BATCH
            for it in picked:
                pending.append(it)
                if len(pending) >= batch_n:
                    flush()
            if judged >= budget:
                print(f"[cm] 达到预算 {budget} 条，本轮提前收尾")
                break

        flush()
        detail = (f"posts={len(posts)} judged={judged} calls={calls} failed={failed} "
                  f"mode={'backfill' if backfill else 'incr'}")
        if not dry_run:
            log_run(conn, "comment_analyze", detail)
            conn.commit()
        print(f"[cm] 完成：{judged} 条评论已判（{calls} 次调用，失败 {failed} 批）")
        return {"posts": len(posts), "judged": judged, "calls": calls, "failed": failed}
    finally:
        conn.close()


def coverage(conn=None) -> dict:
    """评论判定覆盖度（供体检/报告口径自证）。"""
    own = conn is None
    conn = conn or get_conn()
    try:
        total = conn.execute(
            """SELECT COUNT(*) c FROM comments c JOIN posts p ON p.id = c.post_id
                WHERE COALESCE(p.is_local,1) = 1
                  AND length(coalesce(c.content,'')) >= ?""", (MIN_CM_LEN,)).fetchone()["c"]
        rows = conn.execute(
            """SELECT COALESCE(cs.sample_kind,'ride') k, cs.sentiment s, COUNT(*) c
                 FROM comments c
                 JOIN posts p ON p.id = c.post_id
                 JOIN comment_sentiments cs ON cs.comment_id = c.id
                WHERE COALESCE(p.is_local,1) = 1
                GROUP BY k, s""").fetchall()
        by: dict[str, dict[str, int]] = {}
        for r in rows:
            by.setdefault(r["k"], {})[r["s"]] = r["c"]
        judged = sum(sum(v.values()) for v in by.values())
        return {"total": total, "judged": judged,
                "cover": (judged / total) if total else 0.0, "by_sample": by}
    finally:
        if own:
            conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="评论抽样分析（P2-2）")
    ap.add_argument("--backfill", action="store_true", help="全量回填（不限时间）")
    ap.add_argument("--budget", type=int, default=None,
                    help="本轮最多判多少条评论（默认取 comments.judge.budget，兜底 4000）")
    ap.add_argument("--limit", type=int, default=None, help="最多处理多少条帖子（调试用）")
    ap.add_argument("--post", action="append", default=None, help="只处理指定 post_id（可多次）")
    ap.add_argument("--redo", action="store_true", help="已判过的也重判")
    ap.add_argument("--dry-run", action="store_true", help="只打印抽样计划，不调模型")
    ap.add_argument("--all", action="store_true",
                    help="全量判定：不抽样，每帖全部未判评论送判（配合分层采集）")
    ap.add_argument("--coverage", action="store_true", help="只打印覆盖度")
    args = ap.parse_args()
    if args.coverage:
        cov = coverage()
        print(f"属地帖评论 {cov['judged']}/{cov['total']} 已判"
              f"（覆盖 {cov['cover']:.1%}）")
        for k, v in sorted(cov["by_sample"].items()):
            n = sum(v.values())
            print(f"  {k:<5} {n:>6} 条  " + "  ".join(f"{s} {v.get(s,0)}" for s in ("pos", "neg", "neu")))
        return
    all_mode = args.all or (rc_ctl.section("comments").get("judge") or {}).get("mode") == "all"
    budget = args.budget or int((rc_ctl.section("comments").get("judge") or {})
                               .get("budget", DEFAULT_BUDGET) or DEFAULT_BUDGET)
    run(backfill=args.backfill, budget=budget, limit=args.limit,
        dry_run=args.dry_run, redo=args.redo, post_ids=args.post, all_mode=all_mode)


if __name__ == "__main__":
    main()
