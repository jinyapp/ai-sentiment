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
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline")]

DB_PATH = ROOT / "data" / "sentiment.db"
QUEUE_JSON = ROOT / "data" / "gov_queue.json"   # 治理台待审队列缓存（夜里跑批刷新）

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
                                   "_b": _detail(conn, p["b"]["id"])} for p in out[:80]])
        kept = []
        for i, p in enumerate(out[:80]):
            v = judged.get(i)
            p["llm"] = v or ""
            if v == "different":
                continue
            if v == "same":
                p["score"] = max(p["score"], 0.95)
            kept.append(p)
        for p in kept:
            # 标出「这条不用你点，机器自己会并」还是「体量相当，得你看一眼」
            # 标了「自动」说明这条机器够胆自己并；还留在队列里，只是这一轮没跑自动合并
            p["auto"] = auto_reason(p)
        print(f"[scan] 模型判定 {len(judged)}/{min(len(out), 80)} 对，"
              f"判不同 {min(len(out), 80) - len(kept)} 条已剔除")
        out = kept + [p for p in out[80:] if p["tier"] == "A"]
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

def _snapshot(conn, dup: int) -> dict:
    """把一条事件完整序列化，供撤销时原样写回。"""
    def rows(sql: str) -> list[dict]:
        return [dict(r) for r in conn.execute(sql, (dup,))]
    ev = conn.execute("SELECT * FROM events WHERE id=?", (dup,)).fetchone()
    return {
        "event": dict(ev) if ev else None,
        "posts": rows("SELECT post_id, day FROM event_posts WHERE event_id=?"),
        "days": rows("SELECT * FROM event_days WHERE event_id=?"),
        "stats": rows("SELECT * FROM event_comment_stats WHERE event_id=?"),
        "overrides": rows("SELECT * FROM event_override WHERE event_id=?"),
        "aliases": rows("SELECT alias, note, created_at FROM event_alias WHERE event_id=?"),
    }


def merge(conn, dup: int, keeper: int, mode: str = "manual", reason: str = "") -> dict:
    """把 dup 并进 keeper：成员帖、评论聚合、逐日快照全部改挂，dup 删掉。

    合并前把 dup 整条序列化进 event_merge_log，撤销时按快照写回；
    合并后把 dup 的名字登记成 keeper 的别名，下次同样的标题直接归位。
    """
    dup, keeper = int(dup), int(keeper)
    if dup == keeper:
        raise ValueError("两条事件 id 相同")
    a = conn.execute("SELECT * FROM events WHERE id=?", (dup,)).fetchone()
    b = conn.execute("SELECT * FROM events WHERE id=?", (keeper,)).fetchone()
    if not b:
        raise ValueError(f"目标事件 #{keeper} 不存在（可能已被并掉），刷新队列后重试")
    if not a:
        # 队列是扫描快照，合并后卡片不会自己消失，用户再点一次就会走到这里。
        # 这种情况不是错误（活已经干完了），按「已经并过」返回，让前端刷新而不是报红。
        prev = conn.execute(
            """SELECT id FROM event_merge_log
                WHERE dup=? AND keeper=? AND undone=0 ORDER BY id DESC LIMIT 1""",
            (dup, keeper)).fetchone()
        if prev:
            after = dict(conn.execute(
                "SELECT id, name, first_day, last_day, posts_total, heat_total, status"
                " FROM events WHERE id=?", (keeper,)).fetchone())
            return {"merged": dup, "keeper": after, "alias": "",
                    "log_id": int(prev["id"]), "already": True}
        raise ValueError(f"事件 #{dup} 不存在（可能已被并进别的事件），刷新队列后重试")
    snap = _snapshot(conn, dup)
    alias_key = ea.norm(a["name"])
    conn.execute(
        """INSERT INTO event_merge_log(at, dup, keeper, mode, dup_name, keeper_name,
                                      reason, snapshot) VALUES (?,?,?,?,?,?,?,?)""",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), dup, keeper, mode,
         a["name"], b["name"], reason, json.dumps(snap, ensure_ascii=False)))
    log_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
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
    if alias_key:
        ea.add(conn, alias_key, keeper, note=f"由合并 {dup}→{keeper} 自动登记")
    after = dict(conn.execute(
        "SELECT id, name, first_day, last_day, posts_total, heat_total, status"
        " FROM events WHERE id=?", (keeper,)).fetchone())
    return {"merged": dup, "keeper": after, "alias": alias_key, "log_id": log_id}


def undo_merge(conn, log_id: int) -> dict:
    """按快照把一次合并撤回：事件、成员帖、逐日、评论聚合、覆盖、别名全部还原。"""
    row = conn.execute("SELECT * FROM event_merge_log WHERE id=?", (int(log_id),)).fetchone()
    if not row:
        raise ValueError("没有这条合并记录")
    if row["undone"]:
        raise ValueError("这条合并已经撤回过")
    snap = json.loads(row["snapshot"] or "{}")
    ev, dup, keeper = snap.get("event"), int(row["dup"]), int(row["keeper"])
    if not ev:
        raise ValueError("快照里没有事件主体，无法还原")
    posts = snap.get("posts") or []
    if posts:
        q = ",".join("?" * len(posts))
        conn.execute(f"DELETE FROM event_posts WHERE event_id=? AND post_id IN ({q})",
                     (keeper, *[p["post_id"] for p in posts]))
    cols = [c for c in ev if c != "id"]
    conn.execute(f"INSERT OR REPLACE INTO events(id, {', '.join(cols)}) "
                 f"VALUES ({', '.join('?' * (len(cols) + 1))})",
                 (ev["id"], *[ev[c] for c in cols]))
    for p in posts:
        conn.execute("INSERT OR IGNORE INTO event_posts(event_id, post_id, day) VALUES (?,?,?)",
                     (dup, p["post_id"], p["day"]))
    for d in snap.get("days") or []:
        conn.execute("INSERT OR REPLACE INTO event_days(event_id, day, new_posts, cum_posts,"
                     " day_heat, cum_heat, status) VALUES (?,?,?,?,?,?,?)",
                     (dup, d["day"], d.get("new_posts"), d.get("cum_posts"),
                      d.get("day_heat"), d.get("cum_heat"), d.get("status")))
    for s in snap.get("stats") or []:
        conn.execute("INSERT OR REPLACE INTO event_comment_stats(event_id, day, total_comments,"
                     " judged, neg_share, digest, viewpoints, demands, risk_signal, updated_at,"
                     " leads) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (dup, s["day"], s.get("total_comments"), s.get("judged"),
                      s.get("neg_share"), s.get("digest"), s.get("viewpoints"),
                      s.get("demands"), s.get("risk_signal"), s.get("updated_at"),
                      s.get("leads")))
    for o in snap.get("overrides") or []:
        conn.execute("INSERT OR REPLACE INTO event_override(event_id, field, value, note,"
                     " decided_at) VALUES (?,?,?,?,?)",
                     (dup, o["field"], o.get("value"), o.get("note"), o.get("decided_at")))
    for al in snap.get("aliases") or []:
        conn.execute("INSERT OR IGNORE INTO event_alias(alias, event_id, note, created_at)"
                     " VALUES (?,?,?,?)",
                     (al["alias"], dup, al.get("note"), al.get("created_at")))
    # 合并时自动登记的那条别名撤掉（否则下次同名帖还会被引到 keeper）
    auto_alias = ea.norm(row["dup_name"] or "")
    if auto_alias:
        conn.execute("DELETE FROM event_alias WHERE alias=? AND event_id=?",
                     (auto_alias, keeper))
    conn.execute("UPDATE event_merge_log SET undone=1 WHERE id=?", (int(log_id),))
    # 撤销等于「别再自动并这一对」：落一条 later，扫描队列里不再出现，
    # 否则今晚的自动合并会照着同样的理由再并一次。
    ea.decide_pair(conn, dup, keeper, "later", note=f"撤销合并 #{int(log_id)}")
    conn.commit()
    today = datetime.now().strftime("%Y-%m-%d")
    _recompute(conn, dup, today)
    _recompute(conn, keeper, today)
    refresh_all_status(conn, today)
    return {"undone": int(log_id), "restored": dup, "keeper": keeper}


def redo_merge(conn, log_id: int) -> dict:
    """把撤销过的合并再合回去（2026-12-09）：撤销只该是 reversible，不是判决。

    撤销时会落一条 `later` 判定，扫描队列里不再出现这对——那是为了防今晚自动合并
    照着同样理由再并一次，代价是「撤销点错了」之后再也没入口。这里给它一条回头路：
    清掉那条 later、用原记录里的 dup/keeper 重新并一遍，并照常写新流水（旧记录保留
    undone=1 的历史事实，不篡改）。
    """
    row = conn.execute("SELECT * FROM event_merge_log WHERE id=?", (int(log_id),)).fetchone()
    if not row:
        raise ValueError("没有这条合并记录")
    if not row["undone"]:
        raise ValueError("这条合并还在生效，没有可恢复的东西")
    dup, keeper = int(row["dup"]), int(row["keeper"])
    for eid, who in ((dup, "被并事件"), (keeper, "宿主事件")):
        if not conn.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
            raise ValueError(f"{who} #{eid} 已不存在，可能又被别的操作处理过")
    ea.decide_pair(conn, dup, keeper, "same",
                   note=f"撤销合并 #{int(log_id)} 后人工恢复")
    res = merge(conn, dup, keeper, mode="manual",
                reason=f"恢复合并 #{int(log_id)}（撤销后误操作回滚）")
    res["restored_from"] = int(log_id)
    return res


def merges(conn, limit: int = 20) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT id, at, dup, keeper, mode, dup_name, keeper_name, reason, undone
             FROM event_merge_log ORDER BY id DESC LIMIT ?""", (int(limit),))]


# ---------------------------------------------------------------- 自动合并

AUTO_MAX_SMALL = 30      # 悬殊档：小事件帖数上限
AUTO_RATIO = 0.35        # 悬殊档：小/大 帖数比上限
AUTO_BOTH_SMALL = 25     # 小事件档：两条都不超过这个帖数就直接并（影响面小，并错也补得回来）
AUTO_GAP = 7             # 间隔上限（天）


def auto_reason(p: dict) -> str:
    """能不能不问人就合并。返回理由串（空串＝不能）。

    两档，都要模型先判「同一件事」、间隔不超一周、并且对得上具体专名：

    · 悬殊档：小的那条只是个零头（≤30 帖且不到大的 35%）。这种并错，把几条帖摘掉就
      修回来了，不必问人；金屋大厦 6 帖并进 230 帖就属于这一档。
    · 小事件档：两条都不超过 25 帖。影响面本来就只有几条帖，并错也能撤销，
      与其让 21 帖 vs 14 帖这种天天排队等人点，不如直接并掉。
    · 其余（两边都是几十帖的大事件、体量又相当）留人工——并错了看不出，统计口径也会混。
    """
    if p.get("llm") != "same" or p.get("gap_days", 99) > AUTO_GAP:
        return ""
    a, b = p["a"], p["b"]
    # 事故类闸门（2026-12-09）：同城不同场的事故（3·28 金屋大厦火灾 × 11·08 豪生酒店
    # 火灾）名称/摘要都只共享「太原+火灾」，模型也常被同一个楼名带偏，绝不自动并。
    try:
        from event_lifecycle import _accident_conflict
        if _accident_conflict(a.get("name"), b.get("name"),
                              a.get("summary"), b.get("summary"),
                              a.get("place"), b.get("place")):
            return ""
    except Exception:
        pass
    big, small = max(a["posts_total"], b["posts_total"]), min(a["posts_total"], b["posts_total"])
    why = p.get("why") or ""
    prop = ""
    m = re.search(r"同专名「(.+?)」", why)
    if m:
        prop = m.group(1)
    sim_hit = "名称相似" in why and float(p.get("score") or 0) >= 0.95
    if not (sim_hit or len(prop) >= 3):
        return ""
    tail = f"；间隔 {p['gap_days']} 天" + (f"；共享专名「{prop}」" if prop else "")
    if big > 0 and small <= AUTO_MAX_SMALL and small / big <= AUTO_RATIO:
        return f"模型判同一件事；{small} 帖并入 {big} 帖（{small / big:.0%}）{tail}"
    if big <= AUTO_BOTH_SMALL:
        return f"模型判同一件事；两条都是小事件（{big} / {small} 帖）{tail}"
    return ""


def automerge(conn, days: int = 14, apply: bool = False) -> list[dict]:
    """扫一遍最近 days 天，把够胆量的配对直接合并（写流水，可撤销）。"""
    rows = scan(conn, days, 60, use_llm=True)
    done = []
    for p in rows:
        reason = auto_reason(p)
        if not reason:
            continue
        a, b = p["a"], p["b"]
        # 留帖多的那条当 keeper
        dup, keeper = (b["id"], a["id"]) if a["posts_total"] >= b["posts_total"] else (a["id"], b["id"])
        item = {"dup": dup, "dup_name": (b if dup == b["id"] else a)["name"],
                "keeper": keeper, "reason": reason}
        if apply:
            try:
                r = merge(conn, dup, keeper, mode="auto", reason=reason)
                item["log_id"] = r["log_id"]
            except ValueError as exc:
                item["error"] = str(exc)
        done.append(item)
    return done


def nightly(conn, days: int = 30) -> dict:
    """夜里跑批用：先把够胆量的配对自动并掉，再重扫一遍把剩余配对写进队列缓存。

    放在 events.py 之后、report.py 之前——合并要赶在晚报取值之前生效。
    """
    done = automerge(conn, days, apply=True)
    rows = scan(conn, days, 80, use_llm=True)
    QUEUE_JSON.parent.mkdir(parents=True, exist_ok=True)
    QUEUE_JSON.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"merged": len(done), "queue": len(rows)}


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

    p_auto = sub.add_parser("automerge", help="体量悬殊且模型判同的对直接并掉（可撤销）")
    p_auto.add_argument("--days", type=int, default=14)
    p_auto.add_argument("--apply", action="store_true", help="不写库只预演")

    p_undo = sub.add_parser("undo", help="撤销一次合并（按流水快照还原）")
    p_undo.add_argument("log_id", type=int)

    p_night = sub.add_parser("nightly", help="跑批用：自动合并 + 刷新治理台队列")
    p_night.add_argument("--days", type=int, default=30)

    p_log = sub.add_parser("merges", help="列出最近合并流水")
    p_log.add_argument("--limit", type=int, default=20)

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
    if args.cmd == "automerge":
        rows = automerge(conn, args.days, apply=args.apply)
        for r in rows:
            tag = "已合并" if args.apply and "log_id" in r else ("预演" if not args.apply else "失败")
            print(f"[{tag}] {r['dup']} {r['dup_name']}  →  {r['keeper']}  {r['reason']}"
                  + (f"  (log {r['log_id']}，可撤销)" if r.get("log_id") else "")
                  + (f"  错误：{r['error']}" if r.get("error") else ""))
        print(f"[automerge] {len(rows)} 对" + ("（已写库）" if args.apply else "（预演，加 --apply 才执行）"))
        return 0
    if args.cmd == "nightly":
        r = nightly(conn, args.days)
        print(f"[nightly] 自动合并 {r['merged']} 对；待审队列 {r['queue']} 对")
        return 0
    if args.cmd == "undo":
        print(json.dumps(undo_merge(conn, args.log_id), ensure_ascii=False))
        return 0
    if args.cmd == "merges":
        for r in merges(conn, args.limit):
            flag = "已撤销" if r["undone"] else "有效"
            print(f"#{r['id']} {r['at']} [{r['mode']}/{flag}] {r['dup']} {r['dup_name']}"
                  f" → {r['keeper']} {r['keeper_name']}  {r['reason'] or ''}")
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