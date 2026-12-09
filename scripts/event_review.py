"""事件治理：别名、待审配对、合并、成员帖纠错（2026-12-09）。

为什么需要这一层：自动匹配只能处理「名字像」「同一家机构」「LLM 判得出来」这三种。
剩下的靠规则永远算不出来——同一栋楼有多个叫法、同一件事换了个完全不同的标题、
模型把无关帖塞进事件。这些必须人工看一眼，而人工看一眼的成本取决于工具好不好用：
现在改一条要写 SQL，所以只有出问题时才去动。

命令行用法：
    python scripts/event_review.py scan                 # 列出待审配对
    python scripts/event_review.py scan --days 60
    python scripts/event_review.py merge 634 357        # 把 634 并进 357（前者被并掉）
    python scripts/event_review.py diff 544 256         # 标记「不是同一件事」，以后不再问
    python scripts/event_review.py alias add 豪生国际公寓 357
    python scripts/event_review.py alias list
    python scripts/event_review.py override 357 name 太原金屋大厦火灾
    python scripts/event_review.py posts 357            # 列成员帖
    python scripts/event_review.py posts 357 --remove dy:7716...

也可以起界面：python scripts/gov_server.py 然后开 http://127.0.0.1:8787
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline")]

DB_PATH = ROOT / "data" / "sentiment.db"

import event_alias as ea  # noqa: E402
from event_lifecycle import (  # noqa: E402
    _recompute, _shared_proper, name_sim, refresh_all_status, story_ents,
)
from textnorm import normalize_name  # noqa: E402

PAIR_WINDOW_DAYS = 45     # 两条事件出现日相距超过这个天数就不问了
MIN_SIM = 0.60            # 名称相似度下限（弱档起点）
# 「同专名」这一列的噪声词（2026-12-09）：去掉这些词之后还剩不到 3 字，说明所谓
# 专名其实是个模板尾巴——「大风蓝色预警」「及消防」「景走红」「男篮战胜」。这类
# 配对一天能冒出十几条，全是不同场次，会把真正要判的那几条埋掉。
_TAIL_NOISE = ("预警", "蓝色", "黄色", "橙色", "红色", "大风", "寒潮", "暴雪", "沙尘",
               "走红", "战胜", "击败", "夺冠", "消防", "频发", "纠纷", "通知", "管控",
               "提示", "热议", "曝光", "事件", "事故", "及", "的", "与", "和")


def connect() -> sqlite3.Connection:
    # 走统一入口：db.get_conn 会执行 SCHEMA（含 2026-12-09 新增的三张治理表）
    # 并设好 WAL / busy_timeout。直接 sqlite3.connect 在老库上会报 no such table。
    from db import get_conn
    return get_conn()


# ---------------------------------------------------------------- 事件读取

def _events(conn, days: int | None = None) -> list[dict]:
    sql = ("SELECT id, name, name_latest, summary, sentiment, risk, first_day, last_day,"
           " posts_total, heat_total, status FROM events")
    args: tuple = ()
    if days:
        sql += " WHERE last_day >= ?"
        args = ((date.today().toordinal() - days),)
        # last_day 是 ISO 文本，直接算日期字符串
        sql = sql.replace("last_day >= ?", "last_day >= ?")
        args = ((date.fromordinal(date.today().toordinal() - days)).isoformat(),)
    return [dict(r) for r in conn.execute(sql + " ORDER BY first_day, id", args)]


def _entity_set(conn, eid: int, ev: dict) -> set[str]:
    """机构实体：事件名/摘要 + 前 8 条成员帖正文（摘要常常只写「某公司」）。"""
    texts = [ev.get("name"), ev.get("name_latest"), ev.get("summary")]
    rows = conn.execute(
        """SELECT p.content FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id=? ORDER BY ep.day LIMIT 8""", (eid,)).fetchall()
    texts += [str(r[0] or "")[:200] for r in rows]
    return story_ents(*texts)


def _gap_days(a: dict, b: dict) -> int:
    try:
        a0 = date.fromisoformat(str(a["first_day"])[:10])
        a1 = date.fromisoformat(str(a["last_day"])[:10])
        b0 = date.fromisoformat(str(b["first_day"])[:10])
        b1 = date.fromisoformat(str(b["last_day"])[:10])
    except (ValueError, KeyError):
        return 10 ** 6
    if a1 < b0:
        return (b0 - a1).days
    if b1 < a0:
        return (a0 - b1).days
    return 0


def _post_overlap(conn, a: int, b: int) -> int:
    return int(conn.execute(
        """SELECT COUNT(*) FROM event_posts x JOIN event_posts y ON y.post_id = x.post_id
            WHERE x.event_id=? AND y.event_id=?""", (a, b)).fetchone()[0])


def scan(conn, days: int = 45, limit: int = 60, use_llm: bool = True) -> list[dict]:
    """待审配对：疑似同一件事、但现在是两条事件。

    判据取并集（任一条命中就列出来，宁多勿漏，人工一秒能判掉）：
      · 名称相似度 >= 0.60
      · 共享机构实体
      · 成员帖有重叠（重复挂载）
    已判过「不同事件 / 以后再议」的配对不再出现。
    """
    evs = _events(conn, days)
    decided = ea.decided_pairs(conn)
    ents = {e["id"]: _entity_set(conn, e["id"], e) for e in evs}
    out: list[dict] = []
    for i, a in enumerate(evs):
        for b in evs[i + 1:]:
            gap = _gap_days(a, b)
            if gap > PAIR_WINDOW_DAYS:
                continue
            key = (min(a["id"], b["id"]), max(a["id"], b["id"]))
            if decided.get(key) in ("different", "later", "same"):
                continue
            s = name_sim(a["name"], b["name"])
            shared_ent = sorted(ents[a["id"]] & ents[b["id"]])
            shared_prop = _shared_proper(a["name"], b["name"])
            resid = shared_prop
            for w in _TAIL_NOISE:
                resid = resid.replace(w, "")
            if len(resid) < 3:
                shared_prop = ""
            overlap = _post_overlap(conn, a["id"], b["id"])
            why = []
            score = s
            if s >= MIN_SIM:
                why.append(f"名称相似 {s:.2f}")
            if shared_prop and len(shared_prop) >= 3:
                why.append(f"同专名「{shared_prop}」")
                score = max(score, 0.8)
            if shared_ent:
                why.append("同机构「" + "、".join(shared_ent[:2]) + "」")
                score = max(score, 0.85)
            if overlap:
                why.append(f"成员帖重叠 {overlap} 条")
                score = 1.0
            if not why:
                continue
            # 长间隔又只有「同专名」的，基本都是共享话题词（武宿机场、文旅宣传、
            # 全民健身），人工看一百条也判不出一条真合并，直接挡在队列外。
            if gap > 7 and not (shared_ent or overlap or s >= 0.75):
                continue
            tier = "A" if (overlap or shared_ent or
                          (shared_prop and gap <= 7)) else "B"
            out.append({
                "a": {k: a[k] for k in ("id", "name", "first_day", "last_day",
                                        "posts_total", "heat_total", "status", "sentiment")},
                "b": {k: b[k] for k in ("id", "name", "first_day", "last_day",
                                        "posts_total", "heat_total", "status", "sentiment")},
                "gap_days": gap,
                "score": round(min(score, 1.0), 3),
                "tier": tier,
                "why": "；".join(why),
            })
    out.sort(key=lambda x: (x["tier"] != "A", -x["score"],
                            -max(x["a"]["posts_total"], x["b"]["posts_total"])))
    # 模型判一遍：判「不同」的直接剔出默认队列（不写库，下次重扫还会再看一次，
    # 想彻底不再问就点「不同事件」，落 event_pair_decision）
    if use_llm and out:
        judged = _llm_pair_judge([{**p, "_a": _detail(conn, p["a"]["id"]),
                                   "_b": _detail(conn, p["b"]["id"])} for p in out[:60]])
        kept = []
        for i, p in enumerate(out[:60]):
            v = judged.get(i)
            p["llm"] = v or ""
            if v == "different":
                continue
            if v == "same":
                p["score"] = max(p["score"], 0.95)
            kept.append(p)
        print(f"[scan] 模型判定 {len(judged)}/{min(len(out), 60)} 对，"
              f"判不同 {min(len(out), 60) - len(kept)} 条已剔除")
        out = kept + [p for p in out[60:] if p["tier"] == "A"]
    return out[:limit]


def _detail(conn, eid: int) -> dict:
    r = dict(conn.execute("SELECT id, name, first_day, last_day, posts_total, summary"
                          " FROM events WHERE id=?", (eid,)).fetchone())
    return r


# ---------------------------------------------------------------- LLM 配对判定

_PAIR_SYS = (
    "你是太原舆情分析师的助手。给你若干对「事件」，每条有名称、日期区间、摘要。"
    "请判断每一对是不是同一件真实发生的事（只是标题措辞不同、报道角度不同、"
    "中间隔了几天），而不是同一类话题下的两件事。\n"
    "判断要点：\n"
    "1) 指向同一个具体对象（同一栋楼、同一家公司、同一起事故、同一个人物）才算同一件；\n"
    "2) 「两次不同的火灾」「两场不同的比赛」「两次不同的天气过程」不算；\n"
    "3) 只是共享一个地名或人群词（太原、山西、大学生、博物馆、空气质量）不算；\n"
    "4) 拿不准就判不同；\n"
    "5) 不要输出任何推理过程。\n"
    '只输出 JSON，不要解释：{"pairs":[{"i":1,"same":1}]}，same 取 1 或 0。'
)


def _llm_pair_judge(pairs: list[dict], batch: int = 6) -> dict[int, str]:
    """让模型判「这两条是不是同一件真实发生的事」。

    为什么不用纯规则：共享专名分不开口语和身份——「晋阳湖」是地名，「大学生」
    是人群，「空气质量」是话题，规则一律当成专名，队列一天能冒出三十条。模型
    看摘要能区分「同一场火灾的两篇报道」和「同一话题的两件事」。
    解析失败/模型不可用 → 返回空字典，调用方按规则队列照常展示。
    """
    out: dict[int, str] = {}
    if not pairs:
        return out
    # 多轮补齐：模型一次常只回前几对（或 JSON 被截断），未判的进下一轮，批次递减
    pending = list(range(len(pairs)))
    for bs in (batch, 3, 1):
        pending = [i for i in pending if i not in out]
        if not pending:
            break
        _judge_round(pairs, pending, bs, out)
    return out


def _judge_round(pairs: list[dict], idxs: list[int], batch: int,
                 out: dict[int, str]) -> None:
    try:
        from llm import chat
    except Exception:
        return
    for off in range(0, len(idxs), batch):
        sel = idxs[off:off + batch]
        chunk = [pairs[i] for i in sel]
        lines = []
        for i, p in enumerate(chunk, 1):
            a, b = p["_a"], p["_b"]
            lines.append(
                f"{i}. A：{a['name']}（{a['first_day']}~{a['last_day']}，{a['posts_total']} 帖）"
                f" 摘要：{(a.get('summary') or '无')[:70]}\n"
                f"   B：{b['name']}（{b['first_day']}~{b['last_day']}，{b['posts_total']} 帖）"
                f" 摘要：{(b.get('summary') or '无')[:70]}")
        try:
            text = chat([{"role": "system", "content": _PAIR_SYS},
                         {"role": "user", "content": "\n".join(lines)}],
                        temperature=0.1, max_tokens=200)
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] LLM 判对失败（忽略）：{type(exc).__name__}: {exc}")
            continue
        import re as _re
        m = _re.search(r"\{.*\}", text, _re.S)
        if not m:
            print(f"[scan] LLM 返回里没有 JSON（第 {off // batch + 1} 批，{len(chunk)} 对）")
            continue
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            print(f"[scan] LLM JSON 解析失败（第 {off // batch + 1} 批）：{text[:80]}")
            continue
        for it in data.get("pairs") or []:
            try:
                i = int(it.get("i"))
            except (TypeError, ValueError):
                continue
            if 1 <= i <= len(chunk):
                out[sel[i - 1]] = "same" if int(it.get("same") or 0) else "different"


# ---------------------------------------------------------------- 合并 / 判定

def merge(conn, dup: int, keeper: int) -> dict:
    """把 dup 并进 keeper：成员帖、评论聚合、逐日快照全部改挂，dup 删掉。

    合并后自动把被并事件的名字登记成 keeper 的别名，下次同样的标题直接归位，
    不必等人工再判一次。
    """
    dup, keeper = int(dup), int(keeper)
    if dup == keeper:
        raise ValueError("两条事件 id 相同")
    a = conn.execute("SELECT * FROM events WHERE id=?", (dup,)).fetchone()
    b = conn.execute("SELECT * FROM events WHERE id=?", (keeper,)).fetchone()
    if not a or not b:
        raise ValueError("事件不存在")
    conn.execute(
        """INSERT OR IGNORE INTO event_posts(event_id, post_id, day)
           SELECT ?, post_id, day FROM event_posts WHERE event_id=?""", (keeper, dup))
    conn.execute("DELETE FROM event_posts WHERE event_id=?", (dup,))
    conn.execute("UPDATE OR IGNORE event_comment_stats SET event_id=? WHERE event_id=?",
                 (keeper, dup))
    conn.execute("DELETE FROM event_comment_stats WHERE event_id=?", (dup,))
    conn.execute("DELETE FROM event_days WHERE event_id=?", (dup,))
    conn.execute("DELETE FROM event_override WHERE event_id=?", (dup,))
    conn.execute("DELETE FROM events WHERE id=?", (dup,))
    conn.commit()
    _recompute(conn, keeper, datetime.now().strftime("%Y-%m-%d"))
    refresh_all_status(conn, datetime.now().strftime("%Y-%m-%d"))
    alias_key = ea.norm(a["name"])
    if alias_key:
        ea.add(conn, alias_key, keeper, note=f"由合并 {dup}→{keeper} 自动登记")
    after = dict(conn.execute(
        "SELECT id, name, first_day, last_day, posts_total, heat_total, status"
        " FROM events WHERE id=?", (keeper,)).fetchone())
    return {"merged": dup, "keeper": after, "alias": alias_key}


def remove_post(conn, event_id: int, post_id: str) -> dict:
    """把一条帖从事件里摘掉（只摘归属，帖子本身保留）。"""
    cur = conn.execute("DELETE FROM event_posts WHERE event_id=? AND post_id=?",
                       (int(event_id), post_id))
    conn.commit()
    if cur.rowcount:
        _recompute(conn, int(event_id), datetime.now().strftime("%Y-%m-%d"))
    return {"removed": cur.rowcount, "event_id": int(event_id)}


def add_post(conn, event_id: int, post_id: str) -> dict:
    row = conn.execute("SELECT published_at FROM posts WHERE id=?", (post_id,)).fetchone()
    if not row:
        raise ValueError("帖子不存在")
    day = str(row[0] or "")[:10] or datetime.now().strftime("%Y-%m-%d")
    conn.execute("DELETE FROM event_posts WHERE post_id=? AND event_id<>?",
                 (post_id, int(event_id)))
    conn.execute("INSERT OR IGNORE INTO event_posts(event_id, post_id, day) VALUES (?,?,?)",
                 (int(event_id), post_id, day))
    conn.commit()
    _recompute(conn, int(event_id), datetime.now().strftime("%Y-%m-%d"))
    return {"added": 1, "event_id": int(event_id)}


# ---------------------------------------------------------------- CLI

def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan")
    p_scan.add_argument("--days", type=int, default=45)
    p_scan.add_argument("--limit", type=int, default=60)
    p_scan.add_argument("--json", dest="json_out")
    p_scan.add_argument("--no-llm", action="store_true", help="只按规则列，不调模型判")

    p_merge = sub.add_parser("merge")
    p_merge.add_argument("dup", type=int)
    p_merge.add_argument("keeper", type=int)

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("a", type=int)
    p_diff.add_argument("b", type=int)

    p_alias = sub.add_parser("alias")
    p_alias.add_argument("action", choices=["add", "remove", "list"])
    p_alias.add_argument("alias", nargs="?")
    p_alias.add_argument("eid", nargs="?", type=int)

    p_ov = sub.add_parser("override")
    p_ov.add_argument("eid", type=int)
    p_ov.add_argument("field", nargs="?", default=None)
    p_ov.add_argument("value", nargs="?", default=None)

    p_posts = sub.add_parser("posts")
    p_posts.add_argument("eid", type=int)
    p_posts.add_argument("--remove")
    p_posts.add_argument("--add")

    args = ap.parse_args()
    conn = connect()

    if args.cmd == "scan":
        rows = scan(conn, args.days, args.limit, use_llm=not args.no_llm)
        for r in rows:
            print(f"[{r['score']:.2f}] {r['a']['id']} {r['a']['name']} "
                  f"({r['a']['first_day']}~{r['a']['last_day']}, {r['a']['posts_total']} 帖)  ↔  "
                  f"{r['b']['id']} {r['b']['name']} ({r['b']['first_day']}~{r['b']['last_day']}, "
                  f"{r['b']['posts_total']} 帖)  gap={r['gap_days']}d  {r['why']}")
        print(f"[scan] 共 {len(rows)} 对")
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
        return 0
    if args.cmd == "merge":
        print(json.dumps(merge(conn, args.dup, args.keeper), ensure_ascii=False))
        return 0
    if args.cmd == "diff":
        ea.decide_pair(conn, args.a, args.b, "different")
        print(f"[diff] 已记录 {args.a} 与 {args.b} 不是同一件事")
        return 0
    if args.cmd == "alias":
        if args.action == "list":
            for r in ea.list_all(conn):
                print(f"{r['alias']}  →  {r['event_id']} {r['event_name']}  {r['note']}")
        elif args.action == "add":
            if not args.alias or not args.eid:
                raise SystemExit("用法：alias add <别名> <事件id>")
            print("已登记：" + ea.add(conn, args.alias, args.eid))
        else:
            if not args.alias:
                raise SystemExit("用法：alias remove <别名>")
            print("已删除 %d 条" % ea.remove(conn, args.alias))
        return 0
    if args.cmd == "override":
        if not args.field:
            for r in conn.execute("SELECT * FROM event_override WHERE event_id=?",
                                  (args.eid,)):
                print(dict(r))
            return 0
        if args.value is None:
            print("已清除 %d 条" % ea.clear_override(conn, args.eid, args.field))
            return 0
        ea.set_override(conn, args.eid, args.field, args.value)
        print(f"[override] {args.eid}.{args.field} = {args.value}")
        return 0
    if args.cmd == "posts":
        if args.remove:
            print(remove_post(conn, args.eid, args.remove))
        elif args.add:
            print(add_post(conn, args.eid, args.add))
        else:
            for r in conn.execute(
                    """SELECT p.id, p.platform, p.published_at, p.liked_count, p.content
                         FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                        WHERE ep.event_id=? ORDER BY p.published_at""", (args.eid,)):
                print(f"{r['id']}  {r['platform']}  {str(r['published_at'])[:16]}  "
                      f"赞{r['liked_count']}  {(r['content'] or '')[:60]}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())