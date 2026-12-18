"""热点事件评论聚合分析（2026-11-16，评论驱动的舆情核心）。

为什么要有这一步（用户的定位：**基于评论分析舆情**）：
帖子告诉你「发生了什么」，评论区告诉你「公众怎么看、在担心什么、要求什么」。
此前的链路里评论只有两个角色：搭车抽样判情感（comment_analyze）+ 晚报前重点帖补采
（comment_premium）——都是**帖级**视角，评论没有被聚合到**事件**上。

本脚本在晚报生成前跑（run_daily.ps1：comment_premium → comment_analyze → 本脚本 → report）：

  1. 选事件：负面事件（风险高/中，含单帖）全收 + 其余多帖热点事件按窗口热度
     补位（select_events，event_search.py 二次检索共用同一口径）；
  2. 定向补采：事件成员帖逐帖补评论（comment_backfill.run，上限 --max-per-post），
     「尽量评论要全」——事件级视角下评论不全，聚合结论就是偏的；
  3. 补判：事件内未判的高赞评论抽一批判情感（judge_batch，sample_kind='event'）；
  4. 聚合分析：事件名/摘要 + 代表性评论（高赞 + 已判样本混合）→ LLM 输出观点聚合
     {digest, viewpoints[], demands[{text,target}], leads[事实线索], risk_signal}，
     落 event_comment_stats 表；
  5. 报告侧：report._load_cm_analysis 按 eid 读最新一期，挂进事件 JSON，页面事件弹层渲染。

失败语义：任何一步失败只丢当前事件的聚合结果，绝不阻断晚报（与 comment_premium 同哲学）。

用法：python pipeline/event_comments.py --window-start "2026-11-15 20:00:00" \
          --window-end "2026-11-16 20:00:00" --events 5 --max-per-post 200 --judge-budget 60
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import risk_control as rc_ctl  # noqa: E402
from comment_analyze import judge_batch  # noqa: E402
from comment_backfill import run as run_backfill  # noqa: E402
from db import get_conn, log_run  # noqa: E402
import llm  # noqa: E402

# LLM 聚合分析的输出契约（2026-11-17 扩容）：digest ≤120 字；viewpoints 每条 ≤40 字；
# neg_share 是估算的负面观点占比（0~100），只做参考（真值以已判样本统计为准，页面双报）。
# leads = 评论区事实线索（2026-11-17 新增）：目击信息/进展更新/补充事实/传闻——帖子正文
# 里没有、只有评论区才有的第一手信息。**必须标 cred（可信度），报告侧一律挂「未经核实」**。
# demands 升级为对象：text ≤30 字 + target（诉求指向的主体：消防/物业/公安/气象/交通/
# 教育/市场监管/政府部门/媒体/其他）——「群众向谁提什么要求」，不据评论猜定真主体。
SYS_PROMPT = (
    "你是舆情分析助手。输入是一个属地热点事件的名称、摘要和评论区代表性留言。"
    "请聚合公众观点并只输出 JSON："
    '{"digest": "≤120字的评论区整体舆论概括", '
    '"neg_share": 0到100的整数（负面/批评观点的大致占比估计）, '
    '"viewpoints": [{"point": "≤40字的观点概括", "tone": "支持|反对|质疑|担忧|调侃|建议", '
    '"share": 0到100的整数（该观点大致占比）}], '
    '"demands": [{"text": "诉求，≤30字", "target": "诉求指向的主体，如消防/物业/公安/气象/交通/其他"}], '
    '"leads": [{"lead": "评论透露的事实线索，≤50字", "kind": "目击|进展|补充事实|传闻", '
    '"quote": "支撑该线索的原文关键片段，≤30字", "cred": "高|中|低"}], '
    '"risk_signal": "高|中|低"}。'
    "viewpoints 最多6条按占比降序；demands 最多4条；leads 最多4条，只收有具体信息量的"
    "（时间/地点/人物/经过/后续），纯观点、纯情绪不算线索；信息只在评论里、正文没有的才收。"
    "只输出 JSON，不要解释。")

STATS_DDL = """
CREATE TABLE IF NOT EXISTS event_comment_stats (
    event_id    TEXT NOT NULL,
    day         TEXT NOT NULL,
    total_comments INTEGER NOT NULL DEFAULT 0,
    judged      INTEGER NOT NULL DEFAULT 0,
    neg_share   REAL,
    digest      TEXT,
    viewpoints  TEXT,
    demands     TEXT,
    risk_signal TEXT,
    leads       TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (event_id, day)
)
"""


def _migrate(conn) -> None:
    """老库缺 leads 列（2026-11-17 前建的表）→ 补列。幂等。"""
    cols = {r[1] for r in conn.execute("pragma table_info(event_comment_stats)")}
    if "leads" not in cols:
        conn.execute("ALTER TABLE event_comment_stats ADD COLUMN leads TEXT")


def _extract_json(raw: str) -> dict | None:
    import analyze
    return analyze._extract_json(raw)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def select_events(conn, ws: str, we: str, limit: int) -> list[dict]:
    """窗口内需要做事件级评论分析的事件：负面事件（风险高/中）+ 多帖热点事件。

    台账是跨期事件的唯一事实源（eid 贯通报告与页面）。选材口径（2026-11-16
    用户拍板「每件负面舆情事件和热点事件都做事件评论分析」）：
      - 风险 高/中 的事件**全部入选**，含单帖——单帖负面事件的评论区同样是
        次生舆情主战场，帖级抽样（comment_analyze）覆盖不了「聚合观点」这个层；
      - 其余多帖事件（热点/热搜话题，无论风险等级）按窗口热度降序补位；
      - 总量仍受 --events 上限约束（LLM 聚合 + 补判有预算），排序保证
        高风险优先、热度次之，超限的留待下期（事件评论天然跨期可持续）。
    """
    rows = conn.execute(
        """SELECT ev.id, ev.name, ev.name_latest, ev.summary, ev.risk, ev.owner,
                  COUNT(DISTINCT ep.post_id) AS win_posts,
                  SUM(COALESCE(p.liked_count,0) + COALESCE(p.comment_count,0)
                      + COALESCE(p.share_count,0)) AS win_heat,
                  GROUP_CONCAT(DISTINCT p.platform) AS platforms
             FROM events ev
             JOIN event_posts ep ON ep.event_id = ev.id
             JOIN posts p ON p.id = ep.post_id
            WHERE p.published_at >= ? AND p.published_at < ?
              AND COALESCE(ev.scope,-1) <> 0
            GROUP BY ev.id
           HAVING win_posts >= 2 OR ev.risk LIKE '高%' OR ev.risk LIKE '中%'
            ORDER BY CASE WHEN ev.risk LIKE '高%' THEN 0
                          WHEN ev.risk LIKE '中%' THEN 1
                          ELSE 2 END,
                     win_heat DESC, win_posts DESC
            LIMIT ?""", (ws, we, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["name_use"] = d.get("name_latest") or d["name"]
        post_rows = conn.execute(
            """SELECT ep.post_id, p.platform, COALESCE(p.comment_count,0) AS cc
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id = ?
                ORDER BY cc DESC""", (d["id"],)).fetchall()
        d["member_ids"] = [str(r["post_id"]) for r in post_rows]
        # 窗口内成员帖（published_at 卡窗口）：评论补采只用它。全量 member_ids
        # 是事件诞生以来的累计（柳巷 304 帖），每晚补采都从头重请求历史帖——
        # 历史帖评论早已入库、采集器去重跳过，请求全白打，2026-11-16 实测
        # 12 事件 71 分钟跑不完。补判/统计仍用全量：判定表天然去重，
        # 统计口径是「事件累计评论」（跨期 total）。
        win_rows = conn.execute(
            """SELECT ep.post_id
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id = ? AND p.published_at >= ? AND p.published_at < ?
                ORDER BY COALESCE(p.comment_count,0) DESC""",
            (d["id"], ws, we)).fetchall()
        d["win_member_ids"] = [str(x["post_id"]) for x in win_rows]
        d["platforms_list"] = sorted({r["platform"] for r in post_rows if r["platform"]})
        out.append(d)
    return out


def crawl_event_comments(conn, ev: dict, max_per_post: int, budget_min: float | None,
                         platforms: list[str] | None = None) -> dict:
    """事件成员帖定向补评论（尽量全）。失败只丢本轮，不阻断。

    platforms 非空时只补这些平台（如只补抖音）——用于「某平台通道刚修好、
    只回补它」的场景，避免顺带打到刚解禁的平台又触发风控。
    """
    try:
        plats = [p for p in (platforms or []) if p] or ev["platforms_list"] or ["weibo"]
        # 2026-11-16：只补窗口内成员帖。全量 member_ids 会把事件诞生以来的
        # 历史帖全部重请求一遍（历史帖评论已入库，采集器去重跳过 → 请求全白打，
        # 柳巷 304 帖 vs 窗口 68 帖，71 分钟跑不完即此因）。
        # 窗口为空（极端：事件只挂了窗口外旧帖）退回全量，保底不空转。
        ids = ev.get("win_member_ids") or ev["member_ids"]
        print(f"[evcm] 「{ev['name_use'][:20]}」补采 {len(ids)} 帖"
              f"（窗口内；全量 {len(ev['member_ids'])} 帖不再重跑）")
        return run_backfill(conn, ids, plats,
                            max_comments=max_per_post,
                            soft_stop_label="事件评论补采",
                            min_comment_count=1,
                            budget_min=budget_min)
    except Exception as e:  # noqa: BLE001
        print(f"[evcm] 事件「{ev['name_use'][:24]}」补采失败（跳过聚合）: "
              f"{type(e).__name__}: {e}")
        return {}


def judge_event_comments(conn, ev: dict, budget: int) -> int:
    """事件内未判的高赞评论补判（sample_kind='event'）。返回判成条数。"""
    if budget <= 0:
        return 0
    qm = ",".join("?" * len(ev["member_ids"][:400]))
    rows = conn.execute(
        f"""SELECT c.id, c.content
              FROM comments c
              LEFT JOIN comment_sentiments cs ON cs.comment_id = c.id
             WHERE c.post_id IN ({qm}) AND cs.comment_id IS NULL
               AND length(coalesce(c.content,'')) >= 4
             ORDER BY c.liked_count DESC LIMIT ?""",
        (*ev["member_ids"][:400], budget)).fetchall()
    if not rows:
        return 0
    items = [{"id": str(r["id"]), "content": r["content"], "sample_kind": "event"}
             for r in rows]
    # 必须小批切分：judge_batch 的 max_tokens=900 装不下几十条评论的 JSON，
    # 一次投 80 条会被截断 → _extract_json 失败 → 静默返回 0（2026-11-16 实测：
    # 8 条输出已 600 字符，80 条必然超额，补判全量空转且无任何报错日志）。
    # 每批 20 条：输出约 1500 字符，留足余量；批次间无额外开销（同一 HTTP 连接）。
    BATCH = 20
    ts = _now_iso()
    n = 0
    for i in range(0, len(items), BATCH):
        chunk = items[i:i + BATCH]
        res = judge_batch(chunk, topic=ev["name_use"][:60])
        if not res:
            print(f"[evcm] 补判第 {i // BATCH + 1} 批（{len(chunk)} 条）无返回，跳过该批")
            continue
        for it in chunk:
            got = res.get(it["id"])
            if not got:
                continue
            conn.execute(
                """INSERT INTO comment_sentiments
                       (comment_id, sentiment, analyzed_at, points, sample_kind, source)
                   VALUES (?,?,?,?,?,'event_comments')
                   ON CONFLICT(comment_id) DO UPDATE SET
                       sentiment = excluded.sentiment,
                       analyzed_at = excluded.analyzed_at,
                       points = excluded.points,
                       sample_kind = 'event'""",
                (it["id"], got["sentiment"], ts, got["points"] or None, "event"))
            n += 1
        conn.commit()
    return n


def collect_event_comments(conn, ev: dict) -> dict:
    """聚合事件全部评论 + 已判情感分布 + 代表性留言（高赞 40 条）。

    统计口径（2026-11-16 修正）：已判分布与 judged **按全量评论算**，不再只数
    高赞 top120 抽样。原来那样会让「覆盖率」严重失真——柳巷全量 1935/2144 已判，
    页面却显示「已判样本 116」，看起来像没分析过。代表留言仍取高赞（LLM 看的是
    代表性，不是分布），两件事解耦：dist = 全量事实，rep = 取样给模型。
    """
    ids = ev["member_ids"][:400]
    qm = ",".join("?" * len(ids))
    total = conn.execute(
        f"SELECT COUNT(*) c FROM comments WHERE post_id IN ({qm})", ids).fetchone()["c"]
    dist = {"neg": 0, "neu": 0, "pos": 0}
    for r in conn.execute(
            f"""SELECT cs.sentiment AS s, COUNT(*) AS n
                  FROM comments c
                  JOIN comment_sentiments cs ON cs.comment_id = c.id
                 WHERE c.post_id IN ({qm})
                 GROUP BY cs.sentiment""", ids):
        s = str(r["s"] or "").lower()
        if s in dist:
            dist[s] = int(r["n"] or 0)
    judged = sum(dist.values())
    rep: list[dict] = []
    seen: set[str] = set()
    for r in conn.execute(
            f"""SELECT c.content, c.liked_count, cs.sentiment, cs.points, c.published_at
                  FROM comments c
                  JOIN comment_sentiments cs ON cs.comment_id = c.id
                 WHERE c.post_id IN ({qm}) AND length(coalesce(c.content,'')) >= 4
                 ORDER BY c.liked_count DESC LIMIT 120""", ids):
        txt = re.sub(r"\s+", " ", r["content"] or "").strip()
        if not txt or txt in seen:
            continue
        seen.add(txt)
        s = str(r["sentiment"] or "").lower()
        if len(rep) < 40:
            rep.append({"t": txt[:120], "s": s or "neu", "h": r["liked_count"] or 0})
    # 高赞评论很多还没判 → 从未判高赞里补 10 条进代表样本（LLM 聚合用，不落判定表）
    if len(rep) < 40:
        for r in conn.execute(
                f"""SELECT c.content, c.liked_count
                      FROM comments c
                      LEFT JOIN comment_sentiments cs ON cs.comment_id = c.id
                     WHERE c.post_id IN ({qm}) AND cs.comment_id IS NULL
                       AND length(coalesce(c.content,'')) >= 4
                     ORDER BY c.liked_count DESC LIMIT 10""", ids):
            txt = re.sub(r"\s+", " ", r["content"] or "").strip()
            if txt and txt not in seen:
                seen.add(txt)
                rep.append({"t": txt[:120], "s": "neu", "h": r["liked_count"] or 0})
    neg_share = round(dist["neg"] / judged, 3) if judged >= 5 else None
    return {"total": total, "judged": judged, "dist": dist,
            "neg_share": neg_share, "represent": rep}


def synthesize(ev: dict, agg: dict) -> dict | None:
    """LLM 观点聚合。失败返回 None（本轮不落聚合结论，下轮重试）。

    demands 归一成 {text, target}（兼容模型回退成纯字符串的输出）；
    leads 归一成 {lead, kind, quote, cred}，无信息量的直接丢弃。
    """
    if not agg["represent"]:
        return None
    rep_lines = "\n".join(
        f"{i}. [{it['s']}] {it['t']}" for i, it in enumerate(agg["represent"], 1))
    fact = (f"事件：{ev['name_use']}\n摘要：{(ev.get('summary') or '')[:160]}\n"
            f"评论总数（库内）：{agg['total']}，已判情感样本：{agg['judged']}"
            f"（负面 {agg['dist']['neg']} / 中性 {agg['dist']['neu']} / 正面 {agg['dist']['pos']}）\n"
            f"代表性留言（[情感] 留言）：\n{rep_lines}")
    for attempt, temp in enumerate((0.2, 0.0)):
        try:
            raw = llm.chat(
                [{"role": "system", "content": SYS_PROMPT},
                 {"role": "user", "content": fact}],
                temperature=temp, max_tokens=1400)
        except Exception as e:  # noqa: BLE001
            print(f"[evcm] LLM 聚合失败（第 {attempt + 1} 次）: {e}")
            continue
        data = _extract_json(raw)
        if not isinstance(data, dict):
            continue
        vps = data.get("viewpoints")
        digest = str(data.get("digest") or "").strip()[:200]
        if not digest or not isinstance(vps, list):
            continue
        vps = [{"point": str(v.get("point") or "")[:40],
                "tone": str(v.get("tone") or "")[:4],
                "share": int(v.get("share") or 0) if str(v.get("share") or "0").isdigit() else 0}
               for v in vps if isinstance(v, dict) and v.get("point")][:6]
        dms = []
        for x in (data.get("demands") or []):
            if isinstance(x, dict) and str(x.get("text") or "").strip():
                dms.append({"text": str(x["text"]).strip()[:30],
                            "target": str(x.get("target") or "").strip()[:12]})
            elif str(x or "").strip():
                dms.append({"text": str(x).strip()[:30], "target": ""})
        dms = dms[:4]
        lds = []
        for x in (data.get("leads") or []):
            if not isinstance(x, dict):
                continue
            lead = str(x.get("lead") or "").strip()
            if not lead:
                continue
            cred = str(x.get("cred") or "").strip()[:2]
            lds.append({"lead": lead[:50], "kind": str(x.get("kind") or "").strip()[:6],
                        "quote": str(x.get("quote") or "").strip()[:40],
                        "cred": cred if cred in ("高", "中", "低") else "低"})
        lds = lds[:4]
        sig = str(data.get("risk_signal") or "").strip()[:2]
        if sig not in ("高", "中", "低"):
            sig = ""
        return {"digest": digest,
                "neg_share_llm": data.get("neg_share"),
                "viewpoints": vps, "demands": dms, "leads": lds, "risk_signal": sig}
    return None


def run(ws: str, we: str, events_n: int = 5, max_per_post: int = 200,
        judge_budget: int = 60, budget_min: float | None = None,
        platforms: list[str] | None = None, crawl: bool = True) -> dict:
    """crawl=False 只做「判定 + 聚合 + 落库」，不发起采集（评论已在库时用）。"""
    conn = get_conn()
    try:
        conn.execute(STATS_DDL)
        _migrate(conn)
        conn.commit()
        evs = select_events(conn, ws, we, events_n)
        if not evs:
            print("[evcm] 窗口内无多帖热点事件（正常情况之一），本轮无事可做")
            log_run(conn, "event_comments", "events=0")
            conn.commit()
            return {"events": 0}
        print(f"[evcm] 窗口内热点事件 {len(evs)} 个："
              + "、".join(e["name_use"][:16] for e in evs))
        day = we[:10]
        done = 0
        for ev in evs:
            if crawl:
                crawl_event_comments(conn, ev, max_per_post, budget_min, platforms)
            n_judged = judge_event_comments(conn, ev, judge_budget)
            agg = collect_event_comments(conn, ev)
            syn = synthesize(ev, agg)
            if syn is None:
                # LLM 聚合失败也要落统计行（评论数/情感分布是实算，别浪费），
                # digest 留空 → 页面只渲染统计部分
                syn = {"digest": "", "viewpoints": [], "demands": [], "leads": [],
                       "risk_signal": ""}
            if agg["total"] == 0 and not syn["digest"] and not syn["viewpoints"]:
                # 事件一条评论都没有（小帖无人评论/平台冷却没采到）：不落空行。
                # 否则页面数据里会积一堆「评论 0 条 / 已判 0」的记录，既增体积
                # 又让「这个事件分析过没有」变得难以判断（2026-11-16 实测 12 个
                # 事件里有 9 个是空行）。同 day 旧行一并清掉，保持幂等。
                conn.execute(
                    "DELETE FROM event_comment_stats WHERE event_id=? AND day=?",
                    (str(ev["id"]), day))
                conn.commit()
                print(f"  · [{ev['name_use'][:20]}] 无评论可分析，跳过落库")
                continue
            conn.execute(
                """INSERT INTO event_comment_stats
                       (event_id, day, total_comments, judged, neg_share, digest,
                        viewpoints, demands, risk_signal, leads, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(event_id, day) DO UPDATE SET
                       total_comments = excluded.total_comments,
                       judged = excluded.judged,
                       neg_share = excluded.neg_share,
                       digest = excluded.digest,
                       viewpoints = excluded.viewpoints,
                       demands = excluded.demands,
                       risk_signal = excluded.risk_signal,
                       leads = excluded.leads,
                       updated_at = excluded.updated_at""",
                (str(ev["id"]), day, agg["total"], agg["judged"], agg["neg_share"],
                 syn["digest"], json.dumps(syn["viewpoints"], ensure_ascii=False),
                 json.dumps(syn["demands"], ensure_ascii=False),
                 syn["risk_signal"], json.dumps(syn["leads"], ensure_ascii=False),
                 _now_iso()))
            conn.commit()
            done += 1
            print(f"  · [{ev['name_use'][:20]}] 评论 {agg['total']} 条 / 已判 {agg['judged']}"
                  f"（补判 {n_judged}）· digest {'✓' if syn['digest'] else '✗ LLM 失败'}")
        log_run(conn, "event_comments", f"events={done}")
        conn.commit()
        print(f"[evcm] 完成：{done} 个事件的评论聚合已落库")
        return {"events": done}
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="热点事件评论聚合分析（出报前跑）")
    ap.add_argument("--window-start", required=True, help="统计窗口起点 YYYY-MM-DD HH:MM:SS")
    ap.add_argument("--window-end", required=True, help="统计窗口终点（不含）")
    ap.add_argument("--events", type=int, default=8,
                    help="最多分析的事件数（默认 8；高风险事件优先入选）")
    ap.add_argument("--max-per-post", type=int, default=200, help="每帖评论补采上限（默认 200）")
    ap.add_argument("--judge-budget", type=int, default=60, help="每事件补判评论预算（默认 60）")
    ap.add_argument("--budget-min", type=float, default=None, help="时刻预算（分钟）")
    ap.add_argument("--platforms", default="",
                    help="只对这些平台补采（逗号分隔，如 dy；空=事件成员帖的全部平台）")
    ap.add_argument("--no-crawl", action="store_true",
                    help="跳过采集，只用库里已有评论做判定与聚合（评论已入库时用）")
    args = ap.parse_args()
    cfg = rc_ctl.section("comments") or {}
    plats = [p.strip() for p in args.platforms.split(",") if p.strip()]
    run(args.window_start, args.window_end, args.events, args.max_per_post,
        args.judge_budget,
        args.budget_min if args.budget_min is not None
        else float(cfg.get("premium_budget_min", 10)),
        platforms=plats or None, crawl=not args.no_crawl)
    return 0


if __name__ == "__main__":
    sys.exit(main())
