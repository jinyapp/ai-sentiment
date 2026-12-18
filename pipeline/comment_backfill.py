"""评论补齐批（B.1「评论抓取与搜索/详情彻底解耦」，2026-09-02）。

背景（运维笔记 #56 事故链）：旧口径下 MediaCrawler 的搜索批是「搜一词 → 立刻给这词的
每帖抓评论」。评论端点是全链路风险最高、最慢的一段（xhs 461 / wb blocked / dy 461，
外加零评论长尾帖的重试风暴），于是：
  - 评论失败会把**该词剩余页甚至整轮关键词**一起带走（xhs 页级 `except DataFetchError: break`）；
  - 评论慢会把整批拖过软停，丢的是**当天整份简报**。
本模块把评论抓取从搜索时间轴上摘下来，成为独立一步：
  ① 搜索批 `max_comments=0`（并 MC_ENABLE_GET_COMMENTS=0 双保险）→ 只采帖，快、稳；
  ② 本批新增帖（剪枝后仍在库的）按热度降序、且「搜索快照显示有评论」的，
     走 detail 直采统一补评论（`collect_social.crawl_by_ids`，自带分片 + 熔断 + 冷却）；
  ③ 整个补齐阶段共享一个墙钟预算（comments.backfill_budget_min），到点放弃剩余——
     **最多丢评论，绝不丢帖、绝不丢简报**。
回滚：config/risk.yaml `comments.decoupled: false` 一行回到旧行为（crawl_full/crawl_incremental
就不会把搜索批设成 max_comments=0，本模块 run() 也直接返回空）。

依赖方向：本模块 import collect_social + crawl_common + risk_control；
crawl_common 不得反向 import 本模块（循环导入约束，见运维笔记 #33/A2）。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import risk_control as rc_ctl  # noqa: E402
from collect_social import crawl_by_ids, ingest_platform  # noqa: E402
from crawl_common import detail_id_form, full_soft_stop_hit  # noqa: E402


def select_targets(conn, candidate_ids, platforms: list[str], per_platform: int | None = None,
                   min_comment_count: int | None = None,
                   premium_per_platform: int | None = None
                   ) -> dict[str, dict[str, list[str]]]:
    """从本批候选帖（新增 ID 集合）里挑「值得补评论」的，**按档位分组**返回。

    返回 {platform: {"premium": [...], "normal": [...]}}；ID 形态由
    `crawl_common.detail_id_form` 统一决定：
      - 要完整 URL：xhs / bili / ks / zhihu —— 它们的 core 用 `parse_video_info_from_url`、
        `judge_zhihu_url` 解析，喂裸 ID 会**静默失败**（缺 URL 则跳过该帖并计数）；
      - 裸帖 ID：wb / dy / tt / tieba。

    两档的唯一差别是**单帖评论上限**（2026-11-09 P2-4）：
      - premium：analyses.risk ≥ premium_risk_min 或 互动（赞+评+转）≥ premium_heat_min
        —— 风险帖/热帖的评论区是次生舆情主战场，上限放到
        comments.premium_max_comments_per_post（默认 50，不足则自然抓全）；
      - normal：其余长尾帖，维持 comments.backfill_max_comments_per_post（默认 10）。

    - 只取**仍在库**的：候选集是 prune_posts 之前算出的新增 ID，已被剪掉的帖查不到，
      天然等于「剪枝后存活集」——不给会被报告忽略的帖白烧评论配额。
    - 热度降序 + 每平台上限：零评论长尾帖是旧重试风暴的来源，
      `comment_count >= backfill_min_comment_count` 直接过滤掉。
    """
    cfg = rc_ctl.section("comments")
    per = int(per_platform if per_platform is not None
              else cfg.get("backfill_top_per_platform", 200))
    per_prem = int(premium_per_platform if premium_per_platform is not None
                   else cfg.get("premium_top_per_platform", 40))
    min_cc = int(min_comment_count if min_comment_count is not None
                 else cfg.get("backfill_min_comment_count", 1))
    risk_min = float(cfg.get("premium_risk_min", 0.6))
    heat_min = int(cfg.get("premium_heat_min", 1000))
    ids = [str(x) for x in (candidate_ids or []) if str(x).strip()]
    if not ids or (per <= 0 and per_prem <= 0):
        return {}
    out: dict[str, dict[str, list[str]]] = {}
    CH = 900  # SQLite 变量上限兜底（IN 分批），本批量级通常远小于此
    rows: list = []
    for i in range(0, len(ids), CH):
        part = ids[i:i + CH]
        ph = ",".join("?" * len(part))
        rows += conn.execute(
            f"""SELECT p.id, p.platform, p.url,
                       (COALESCE(p.liked_count, 0) + COALESCE(p.comment_count, 0)
                        + COALESCE(p.share_count, 0)) AS hot_score,
                       COALESCE(a.risk, 0) AS risk
                  FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
                 WHERE p.id IN ({ph}) AND COALESCE(p.comment_count, 0) >= ?
                   AND p.platform IN ({",".join("?" * len(platforms))})
                 ORDER BY hot_score DESC""",
            part + [min_cc] + list(platforms)).fetchall()
    skipped_nourl: dict[str, int] = {}
    for r in (dict(x) for x in rows):
        pf = r["platform"]
        tier = ("premium" if ((r["risk"] or 0) >= risk_min
                              or (r["hot_score"] or 0) >= heat_min) else "normal")
        bucket = out.setdefault(pf, {"premium": [], "normal": []})
        if len(bucket[tier]) >= (per_prem if tier == "premium" else per):
            continue
        form = detail_id_form(pf, r["id"], r.get("url"))
        if form is None:
            skipped_nourl[pf] = skipped_nourl.get(pf, 0) + 1
            continue
        bucket[tier].append(form)
    if skipped_nourl:
        print(f"[comment] 缺 URL 跳过评论补齐：{skipped_nourl}"
              f"（这些平台 detail 模式只认完整 URL，裸 ID 无效）")
    return {pf: b for pf, b in out.items() if b["premium"] or b["normal"]}


def run(conn, candidate_ids, platforms: list[str], max_comments: int | None = None,
        soft_stop_label: str = "评论补齐",
        per_platform: int | None = None,
        min_comment_count: int | None = None,
        window=None,
        budget_min: float | None = None,
        premium_only: bool = False) -> dict[str, dict]:
    """执行评论补齐批，返回 {platform: {ids, premium_ids, new_comments, ...}}。

    阶段级共享预算：comments.backfill_budget_min 是**整个补齐阶段**（跨平台）的上限，
    每个平台拿剩余值——三平台平分不如先到先得，谁先跑谁吃满，后面的自然放弃。

    两档顺序（2026-11-09 P2-4）：**premium 先跑**，预算先给高价值评论；premium 跑完
    （或熔断/超预算）再跑 normal。premium 熔断只丢自己剩余部分，normal 档不受牵连。
    premium 档单帖上限取 comments.premium_max_comments_per_post，normal 档取
    max_comments（批次传入）或 comments.backfill_max_comments_per_post。
    premium_only=True：只跑重点帖（晚报前的定向补采，见 pipeline/comment_premium.py）。

    per_platform / min_comment_count / budget_min：覆盖 yaml 的选帖与预算口径
    （冒烟/人工补录/晚报前补采用，批次正常调用不传 → 走 config/risk.yaml）。
    """
    cfg = rc_ctl.section("comments")
    if not cfg.get("decoupled", True):
        print("[comment] config/risk.yaml comments.decoupled=false → 沿用旧口径"
              "（搜索批内抓评论），本步跳过")
        return {}
    budget_min = float(budget_min if budget_min is not None
                       else cfg.get("backfill_budget_min", 90))
    mc_normal = int(max_comments if max_comments is not None
                    else cfg.get("backfill_max_comments_per_post", 10))
    mc_premium = int(cfg.get("premium_max_comments_per_post", 50))
    targets = select_targets(conn, candidate_ids, [p for p in platforms if p != "tt"],
                             per_platform=per_platform, min_comment_count=min_comment_count)
    if not targets:
        print(f"[comment] 本批无需补齐的帖（候选 {len(candidate_ids or [])} 帖，"
              f"过滤条件=搜索快照评论数≥"
              f"{min_comment_count if min_comment_count is not None else cfg.get('backfill_min_comment_count', 1)}）")
        return {}
    deadline = datetime.now() + timedelta(minutes=budget_min)
    n_prem = sum(len(b["premium"]) for b in targets.values())
    n_norm = sum(len(b["normal"]) for b in targets.values())
    print(f"[comment] 评论补齐开始：重点 {n_prem} 帖（单帖≤{mc_premium}）"
          f" + 普通 {n_norm} 帖（单帖≤{mc_normal}）"
          f"{'（仅重点档）' if premium_only else ''}"
          f"；阶段预算 {budget_min:g}min，截止 {deadline:%H:%M}")
    stats: dict[str, dict] = {}
    for tier in (("premium",) if premium_only else ("premium", "normal")):
        cap = mc_premium if tier == "premium" else mc_normal
        for pf, bucket in targets.items():
            id_list = bucket.get(tier) or []
            if not id_list:
                continue
            st = stats.setdefault(pf, {
                "ids": 0, "premium_ids": 0, "rc": 0, "new_posts": 0,
                "new_comments": 0, "premium_new_comments": 0,
                "budget_hit": False, "breaker_tripped": False,
                "chunks_skipped": 0, "chunks_total": 0})
            left = (deadline - datetime.now()).total_seconds() / 60.0
            if left <= 0:
                print(f"[comment] 阶段预算已用尽（截止 {deadline:%H:%M}），"
                      f"放弃剩余 {tier} 档（自 {pf} 起）——只丢评论，不丢帖")
                st["budget_hit"] = True
                continue
            if full_soft_stop_hit():
                print(f"[comment] 全量软停已触发，跳过 {pf} {tier} 档评论补齐")
                st["soft_stopped"] = True
                continue
            if tier == "premium":
                st["premium_ids"] = len(id_list)
            st["ids"] += len(id_list)
            rst: dict = {}
            rc_ = crawl_by_ids(pf, id_list, max_comments=cap, stats_out=rst,
                              budget_min=left)
            np_, nc_ = ingest_platform(conn, pf, window=window)
            st["new_posts"] += np_
            st["new_comments"] += nc_
            if tier == "premium":
                st["premium_new_comments"] = nc_
            st["rc"] = rc_
            for k in ("chunks_total", "chunks_done", "chunks_skipped",
                      "breaker_tripped", "budget_hit", "markers", "worst_rc"):
                if k in rst:
                    st[k] = rst[k]
            # 2026-12-03：记录「本批已 detail 直采过评论」的帖 ID，供 crawl_full 第 4 步
            # 热帖刷新做差集。同一批里两步候选高度重叠（热帖 Top N 就是本批新增热帖），
            # 重复直采既白烧配额（每帖约 18s）又叠加微博「开启防火墙」风控。
            # 只在**整片跑完**（无熔断、无预算截断）时记账，否则视为未覆盖，交给第 4 步补。
            if not (rst.get("breaker_tripped") or rst.get("budget_hit")):
                st.setdefault("covered", []).extend(str(i) for i in id_list)
            if rst.get("breaker_tripped"):
                print(f"[comment] {pf} {tier} 档熔断，剩余片已跳过")
    tripped = [pf for pf, s in stats.items() if s.get("breaker_tripped")]
    print(f"[comment] 评论补齐完成：新增评论 "
          f"{ {k: s.get('new_comments', 0) for k, s in stats.items()} }"
          f"（其中重点帖 { {k: s.get('premium_new_comments', 0) for k, s in stats.items()} }）"
          + (f"；熔断平台 {','.join(tripped)}（剩余评论片已跳过）" if tripped else ""))
    return stats
