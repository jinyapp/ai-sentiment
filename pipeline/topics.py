"""跨期主题线（2026-12-07）：把同一主题的一串事件挂到同一条线上，只关联不合并。

为什么需要：事件归并解决的是「同一件事被拆成两条」，但有另一类情况——「太原武宿机场
冬航季开启」「T3 航站楼竣工」「T3 获钢结构金奖」是同一主体的三次独立传播，热度各自
起落、生命周期也对不上，硬合并会把时间线糊成一条。这类只能「关联」：读者看单个事件
时知道它还属于哪条线，舆情口径里也还是各算各的。

判定规则（全确定性，不调 LLM，成本为零）：
  1) 从 `events.keywords`（事件名归一化时产出的主题词）里取词；
  2) 只认「真专名」：长度 ≥3 字、在事件名里原样出现、且全库出现 2~6 个事件（df>6 的
     是「山西」「太原」「关注」这类通用词，df=1 的是孤例，都连不出线）；
  3) 两个事件共享至少一个这样的词、且首次出现日相差 ≤ TOPIC_SPAN_DAYS，就并到一条线；
  4) 一条线至少 2 个事件才落库，标签取成员共享最多的那个词。

实测（2026-12-07，523 个事件）：候选词 30 个、成线 15 条，人工抽查全部成立
（武宿机场 4 条、山西高校 4 条、古县城秋 3 条、空气质量 3 条、大风预警 2 条…），
误连的全被「词必须出现在事件名里」这条挡掉了——早期只用稀有词时，「山西省文旅厅」
把芦芽山秋色和晋祠难老泉连成 14 条大杂烩。

用法：
    python topics.py rebuild          # 全量重算并写库（attach_day 每期末尾会自动跑）
    python topics.py 427              # 看某个事件所属主题线与同线事件
    python topics.py --list           # 列出所有主题线
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime

TOPIC_SPAN_DAYS = 90      # 同一条线上的事件，首现日最多相隔多少天
TOPIC_MIN_LEN = 3         # 专名最短字数（「十五五」3 字，2 字的多是省名缩写）
TOPIC_DF_LO = 2           # 至少被 2 个事件关联才算有线
TOPIC_DF_HI = 6           # 超过 6 个事件关联的词按通用词处理（「山西省文旅厅」这类主体词也会被挡）
TOPIC_MIN_EVENTS = 2      # 一条线至少几个事件才成立


def _nn(s: str) -> str:
    """只留汉字字母数字，去引号空格标点——关键词和事件名比对用。"""
    return re.sub(r"[^\w\u4e00-\u9fa5]", "", str(s or ""))


def _kws(raw) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x).strip()]
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [str(x) for x in data if str(x).strip()] if isinstance(data, list) else []


def _load(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT id, name, first_day, last_day, keywords, status
             FROM events WHERE keywords IS NOT NULL AND TRIM(keywords) != ''""").fetchall()
    out = []
    for r in rows:
        name = str(r["name"] or "")
        out.append({
            "id": int(r["id"]), "name": name, "nn": _nn(name),
            "first": str(r["first_day"] or ""), "last": str(r["last_day"] or ""),
            "status": r["status"], "kw": _kws(r["keywords"]),
        })
    return out


def _proper_words(evs: list[dict]) -> dict[int, list[str]]:
    """每个事件可用的「专名」：短、稀有、且确实出现在事件名里。"""
    df = Counter()
    for e in evs:
        for k in set(e["kw"]):
            df[k] += 1
    out: dict[int, list[str]] = {}
    for e in evs:
        keep = []
        for k in dict.fromkeys(e["kw"]):        # 去重且保序
            nk = _nn(k)
            if (len(nk) >= TOPIC_MIN_LEN and TOPIC_DF_LO <= df[k] <= TOPIC_DF_HI
                    and nk in e["nn"]):
                keep.append(k)
        out[e["id"]] = keep
    return out


def _span_ok(a: dict, b: dict) -> bool:
    try:
        gap = abs((date.fromisoformat(a["first"]) - date.fromisoformat(b["first"])).days)
    except (TypeError, ValueError):
        return False
    return gap <= TOPIC_SPAN_DAYS


def build(conn: sqlite3.Connection) -> list[dict]:
    """算出当前所有主题线（不写库）。返回 [{label, members:[ev…], first_day, last_day}]。"""
    evs = _load(conn)
    words = _proper_words(evs)
    parent = {e["id"]: e["id"] for e in evs}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_word: dict[str, list[dict]] = defaultdict(list)
    for e in evs:
        for k in words[e["id"]]:
            by_word[k].append(e)
    for group in by_word.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                if _span_ok(group[i], group[j]):
                    union(group[i]["id"], group[j]["id"])

    grouped: dict[int, list[dict]] = defaultdict(list)
    for e in evs:
        grouped[find(e["id"])].append(e)
    lines = []
    for members in grouped.values():
        if len(members) < TOPIC_MIN_EVENTS:
            continue
        shared = Counter()
        for e in members:
            shared.update(words[e["id"]])
        # 标签优先取成员里覆盖最多的专名；并列时取更长的（信息量更大）
        label = sorted(shared.items(), key=lambda kv: (-kv[1], -len(kv[0])))[0][0]
        firsts = sorted(m["first"] for m in members if m["first"])
        lasts = sorted(m["last"] for m in members if m["last"])
        lines.append({
            "label": label,
            "members": sorted(members, key=lambda m: m["first"]),
            "first_day": firsts[0] if firsts else "",
            "last_day": lasts[-1] if lasts else "",
        })
    lines.sort(key=lambda x: (-len(x["members"]), x["label"]))
    return lines


def rebuild(conn: sqlite3.Connection) -> int:
    """重算并写库：topics 表整体重建，events.topic_id 逐个回填。返回成线条数。

    每期重算（attach_day 末尾调用）：事件会新增、会冷却，df 与成线都会变，增量维护
    的复杂度远高于重算——523 个事件、30 个候选词，实测 0.1 秒级。
    """
    lines = build(conn)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE events SET topic_id = NULL")
    conn.execute("DELETE FROM topics")
    for ln in lines:
        cur = conn.execute(
            """INSERT INTO topics (label, first_day, last_day, event_count, created_at, updated_at)
               VALUES (?,?,?,?,?,?)""",
            (ln["label"], ln["first_day"], ln["last_day"], len(ln["members"]), now, now))
        tid = int(cur.lastrowid)
        for m in ln["members"]:
            conn.execute("UPDATE events SET topic_id=? WHERE id=?", (tid, m["id"]))
    conn.commit()
    return len(lines)


def links(conn: sqlite3.Connection) -> dict[int, dict]:
    """{event_id: {topic_id, label, others:[{id, name, first_day}]}}，供报告/时间线取用。

    读的是已落库的 topics/events.topic_id，不重算——出报时多算一遍会拖慢且口径可能
    与库内不一致。需最新结果时先跑 rebuild（attach_day 已自动跑）。
    """
    try:
        rows = conn.execute(
            """SELECT id, label FROM topics""").fetchall()
    except sqlite3.OperationalError:      # 老库还没建表
        return {}
    label = {int(r["id"]): r["label"] for r in rows}
    if not label:
        return {}
    out: dict[int, dict] = {}
    rows = conn.execute(
        """SELECT id, name, first_day, last_day, topic_id, status
             FROM events WHERE topic_id IS NOT NULL ORDER BY first_day, id""").fetchall()
    bucket: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        bucket[int(r["topic_id"])].append(r)
    for tid, members in bucket.items():
        for r in members:
            others = [
                {"id": int(o["id"]), "name": o["name"], "first_day": o["first_day"],
                 "last_day": o["last_day"], "status": o["status"]}
                for o in members if int(o["id"]) != int(r["id"])]
            out[int(r["id"])] = {"topic_id": tid, "label": label.get(tid, ""), "others": others}
    return out


def line(conn: sqlite3.Connection, eid: int) -> str:
    """单事件的主题线摘要（CLI 用）。"""
    info = links(conn).get(int(eid))
    if not info:
        return "（该事件不在任何主题线上）"
    body = "；".join(f"#{o['id']} {o['name']}（{o['first_day']}）" for o in info["others"])
    return f"主题线「{info['label']}」另有 {len(info['others'])} 件：{body}"


def main() -> int:
    ap = argparse.ArgumentParser(description="跨期主题线：同主题事件只关联不合并")
    ap.add_argument("eid", nargs="?", type=int, help="查看某个事件所属主题线")
    ap.add_argument("--rebuild", action="store_true", help="全量重算并写库")
    ap.add_argument("--list", action="store_true", help="列出所有主题线")
    args = ap.parse_args()

    from db import get_conn
    conn = get_conn()
    try:
        if args.rebuild:
            print(f"成线 {rebuild(conn)} 条")
        if args.list:
            rows = conn.execute(
                """SELECT t.id, t.label, t.event_count, t.first_day, t.last_day,
                          GROUP_CONCAT(e.id || ':' || e.name, ' | ') names
                     FROM topics t LEFT JOIN events e ON e.topic_id = t.id
                    GROUP BY t.id ORDER BY t.event_count DESC, t.label""").fetchall()
            for r in rows:
                print(f"[{r['event_count']}条] {r['label']}  {r['first_day']}→{r['last_day']}")
                for part in str(r["names"] or "").split(" | "):
                    if part:
                        print(f"    {part}")
                print()
        if args.eid:
            print(line(conn, args.eid))
        if not (args.rebuild or args.list or args.eid):
            ap.print_help()
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())