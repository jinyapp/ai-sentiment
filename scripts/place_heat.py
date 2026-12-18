# -*- coding: utf-8 -*-
"""地点热度聚合（2026-12-17）—— 回答「最近一周太原哪里游玩比较热」。

为什么要有这一层
----------------
`events.place` 是**事件级**字段，属地文旅事件里只有 38% 有值，
按它聚合会丢掉三分之二的数据。而事件名里常常不写地点
（「太原秋日文旅宣传热潮」没说是哪儿），所以从事件聚合也答不了「哪里」。

地名真正的密集处是**帖子正文**：近一周 3504 条属地帖里，地名命中 573 次
（晋祠 119、柳巷 71、钟楼街 55…），和实际热度对得上。

所以这一层做的是「帖 → 地点」反查，再把地点上的量聚起来。

聚合口径（为什么这么定）
------------------------
- **只数属地帖**（`is_local=1`）：全网热榜里提到「太原」的多是外地人围观，
  不是本地游玩热度。
- **用「游玩语义词」判别，而不是用事件领域**——这一点被实测纠正过两次：
  ① 第一版完全不过滤，「太原西站」以 7115 热度排第一，正文是「太绥高铁获批、
     投资 854 亿」，是高铁政务新闻；
  ② 改成按事件领域（tourism/cityscape/…）过滤，晋祠从 116 条掉到 7 条——
     因为真正在推荐晋祠的都是**没有归入事件**的散帖（「太原·晋祠」签到、
     「晋祠真的好美」），而 `event_posts` 只覆盖 8024 帖，绝大多数游玩帖不在里面。
  所以改为**看帖子自己说了什么**：正文命中游玩语义词（攻略/打卡/出片/赏花/
  雪景/一日游…）才算游玩内容。实测含「晋祠」的 119 条帖里命中 47%，
  未命中的是社区新闻、高速路况、房产广告——判别是准的。
- **热榜排序用「互动帖数」而不是总点赞**：一条 8 千赞的爆款能把一个地点顶上去，
  但那是单帖效应；5 条各 100 赞的帖子说明「很多人都在去」，才是游玩热度。
  所以主排序是 `posts`（提及帖数），heat 只作参考。
- **情绪要分开看**：「晋祠」116 条帖里可能一半是投诉。所以输出
  `pos / neu / neg` 三档，并给一个 `pos_ratio`，正面占比低的地点不能算「热」，
  那是「有争议」。默认排序用 `pos_posts`（正面帖数）。
- **一条帖可命中多个地点**：一篇「晋祠+天龙山一日游」两个地点都该记一票。
  这会虚增总帖数，所以每个地点各自算，不做加总。

用法:
    python scripts/place_heat.py                    # 近 7 天，按正面帖数排
    python scripts/place_heat.py --days 14
    python scripts/place_heat.py --district 晋源区   # 只看某区
    python scripts/place_heat.py --kind 景区
    python scripts/place_heat.py --json             # 给接口/前端用
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "sentiment.db"
CFG = ROOT / "config" / "places.yaml"

import yaml  # noqa: E402


def load_places() -> tuple[list[dict], dict[str, list[str]], list[dict]]:
    with open(CFG, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    places = cfg.get("places") or []
    # 最长优先：「太原古县城」必须先于「晋阳古城」判定，「晋祠公园」先于「晋祠」
    places = sorted(places, key=lambda p: -len(p["name"]))
    excl = {}
    for e in cfg.get("exclude_patterns") or []:
        excl[e["name"]] = e.get("when_with") or []
    return places, excl, (cfg.get("play_kinds") or [])


def play_kinds(text: str, kinds: list[dict]) -> list[str]:
    """这条帖在玩什么（可多归属）。返回中文标签列表。"""
    if not text:
        return []
    return [k["label"] for k in kinds if any(w in text for w in (k.get("words") or []))]


def extract(text: str, places: list[dict], excl: dict[str, list[str]]) -> set[str]:
    """从一条帖子里抽地名。返回命中的地点名集合（去重）。"""
    if not text:
        return set()
    hit: set[str] = set()
    consumed: list[tuple[int, int]] = []      # 已被更长地名占用的区间，防重复计
    for p in places:                          # 已按长度降序
        name = p["name"]
        start = 0
        while True:
            i = text.find(name, start)
            if i < 0:
                break
            j = i + len(name)
            start = i + 1
            if any(i < ce and j > cs for cs, ce in consumed):
                continue                      # 这段被更长地名吃掉了
            # 排除词：地名命中但同文出现干扰词时丢弃
            bad = excl.get(name)
            if bad and any(b in text for b in bad):
                continue
            consumed.append((i, j))
            hit.add(name)
            break                             # 同一地点一条帖只记一票
    return hit


def window_start(days: int) -> str:
    d = datetime.now() - timedelta(days=days)
    return d.strftime("%Y-%m-%d")


# 算「游玩热」的语义词。看到帖子正文命中这些词才认为它在讲「去哪儿玩」。
# 与 config/domains.yaml 斜交但不等价：领域判的是**事件**归属，这里判的是**单条帖**
# 的语气，后者才能覆盖没归入事件的散帖（正是游玩内容的主体）。
PLAY_WORDS = (
    "旅游", "游玩", "游玩攻略", "攻略", "打卡", "必去", "推荐去", "遛娃", "一日游",
    "两日游", "city walk", "citywalk", "散步", "逛", "好玩", "出片", "拍照",
    "景区", "门票", "游客", "旅行", "游记", "vlog", "风景", "景色", "美景",
    "赏花", "赏秋", "赏雪", "赏灯", "看展", "展览", "演出", "演唱会", "市集",
    "庙会", "雪景", "银杏", "红叶", "秋景", "夜景", "灯光秀", "夜景", "古镇",
    "古建", "文物", "博物馆", "非遗", "研学", "美食", "小吃", "探店",
    # 夜游/路线类：本地人写「夜游3H保姆攻略」不会用「旅游」这个词
    "夜游", "路线", "动线", "city", "氛围", "节日气氛", "人气",
    # 主观评价：游客的真实反馈常常只有一句感叹，没有「玩」字
    "好看", "好美", "真美", "太美", "绝了", "值了", "不虚此行", "值得去",
    "涩谷", "网红", "打卡地", "小众", "宝藏",
)

# 反向排除：出现这些词说明在讲事，不是讲玩。
# 注意别写太泛的词——第一版写了「入口」「出口」「社区」「隐患」，
# 结果「钟楼街的入口处、走路两分钟到铜锣湾」这类**正经推荐帖**被误杀。
# 排除词必须是「只在非游玩语境出现」的组合，越具体越好。
PLAY_EXCLUDE = (
    "路况", "恢复正常通行", "高速封闭", "交通管制", "限行通知",
    "楼盘", "户型", "售楼处", "烂尾", "交房延期",
    "入户走访", "网格员", "工单派", "排查隐患", "消防通道",
    "党纪处分", "免职处理", "被刑拘", "法院判决",
    # 交通枢纽的"攻略"全是停车/安检/转机，不是游玩。
    # 实测「太原武宿机场」被停车省钱攻略、T3 航站楼竣工验收、智能关锁通关
    # 三类内容顶上榜，还因为提到「云冈石窟/悬空寺」被误标为古建文物。
    "停车费", "停车场", "停车攻略", "竣工验收", "航站楼", "值机", "安检",
    "转机", "登机", "托运", "保税区", "海关",
)

# 这些 kind 的地点本身不是游玩目的地，默认不参与「哪里游玩热」的排名。
# 想看它们得显式 --kind 枢纽。
NON_PLAY_KINDS = ("枢纽",)


def is_play_post(text: str) -> bool:
    """这条帖是不是在讲「去哪儿玩」。"""
    if not text:
        return False
    if any(b in text for b in PLAY_EXCLUDE):
        return False
    return any(w in text for w in PLAY_WORDS)


def window_start(days: int) -> str:
    d = datetime.now() - timedelta(days=days)
    return d.strftime("%Y-%m-%d")


def aggregate(days: int = 7, district: str = "", kind: str = "",
              any_post: bool = False) -> tuple[list[dict], dict[str, int]]:
    places, excl, kinds = load_places()
    meta = {p["name"]: p for p in places}
    sql = """
        SELECT p.id, p.content, IFNULL(p.liked_count,0) AS liked,
               IFNULL(p.comment_count,0) AS cmt, IFNULL(p.share_count,0) AS shr,
               p.platform, p.published_at, a.sentiment
          FROM posts p
          LEFT JOIN analyses a ON a.post_id = p.id
         WHERE p.is_local = 1
           AND replace(substr(p.published_at,1,10),'T',' ') >= ?
    """
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, (window_start(days),)).fetchall()
    finally:
        conn.close()

    stat: dict[str, dict] = collections.defaultdict(
        lambda: {"posts": 0, "pos": 0, "neu": 0, "neg": 0,
                 "heat": 0, "liked": 0, "comments": 0, "shares": 0,
                 "platforms": collections.Counter(), "days": set(),
                 "kinds": collections.Counter()})
    kind_stat: collections.Counter = collections.Counter()   # 全局玩法分布
    scan = 0
    for r in rows:
        text = r["content"] or ""
        if not any_post and not is_play_post(text):
            continue                      # 不是「讲玩」的帖，不计入
        scan += 1
        hits = extract(text, places, excl)
        if not hits:
            continue
        pk = play_kinds(text, kinds)
        for k in pk:
            kind_stat[k] += 1
        s = (r["sentiment"] or "").strip()
        for name in hits:
            m = stat[name]
            m["posts"] += 1
            for k in pk:
                m["kinds"][k] += 1
            if s == "pos":
                m["pos"] += 1
            elif s == "neg":
                m["neg"] += 1
            elif s == "neu":
                m["neu"] += 1
            m["liked"] += r["liked"] or 0
            m["comments"] += r["cmt"] or 0
            m["shares"] += r["shr"] or 0
            m["platforms"][r["platform"]] += 1
            m["days"].add((r["published_at"] or "")[:10])
    # 总热度（沿用项目口径：赞+评*2+转*3，与 stats_refresh 一致）
    out = []
    for name, m in stat.items():
        pinfo = meta.get(name, {})
        if district and pinfo.get("district") != district:
            continue
        if kind and pinfo.get("kind") != kind:
            continue
        # 枢纽（机场/车站）默认不出现在"游玩热"榜里：那里的讨论是停车、安检、
        # 转机、竣工验收，不是游玩。想看得显式 --kind 枢纽。
        if not kind and pinfo.get("kind") in NON_PLAY_KINDS:
            continue
        heat = m["liked"] + m["comments"] * 2 + m["shares"] * 3
        pos_ratio = m["pos"] / m["posts"] if m["posts"] else 0.0
        out.append({
            "place": name,
            "district": pinfo.get("district") or "",
            "kind": pinfo.get("kind") or "",
            "posts": m["posts"],
            "pos_posts": m["pos"],
            "neu_posts": m["neu"],
            "neg_posts": m["neg"],
            "pos_ratio": round(pos_ratio, 2),
            "heat": heat,
            "liked": m["liked"],
            "active_days": len(m["days"]),
            "platforms": dict(m["platforms"]),
            "play_kinds": [k for k, _ in m["kinds"].most_common()],
        })
    # 主排序：正面帖数（「游玩热」= 很多人在推荐），并列时看帖数、再看热度
    out.sort(key=lambda x: (-x["pos_posts"], -x["posts"], -x["heat"]))
    return out, dict(kind_stat.most_common())


def render(items: list[dict], days: int, kind_stat: dict[str, int]) -> None:
    if not items:
        print(f"近 {days} 天没有抽出地名。检查 config/places.yaml 或时间窗口。")
        return
    print(f"近 {days} 天 · 太原地点热度（按正面帖数排）")
    print(f"{'地点':<12}{'区':<8}{'类型':<6}{'帖':>4}{'正':>4}{'中':>4}{'负':>4}"
          f"{'正比':>6}{'热':>8}{'天':>4}  玩法")
    print("-" * 92)
    for x in items:
        ks = "/".join(x["play_kinds"][:3])
        print(f"{x['place']:<12}{x['district']:<8}{x['kind']:<6}"
              f"{x['posts']:>4}{x['pos_posts']:>4}{x['neu_posts']:>4}{x['neg_posts']:>4}"
              f"{x['pos_ratio']:>6.0%}{x['heat']:>8}{x['active_days']:>4}  {ks}")
    print("-" * 92)
    # 区级汇总：回答「哪个区最热」
    by_d = collections.Counter()
    for x in items:
        by_d[x["district"]] += x["pos_posts"]
    if by_d:
        print("按区（正面帖数）：", "  ".join(f"{k} {v}" for k, v in by_d.most_common()))
    if kind_stat:
        print("都在玩什么：", "  ".join(f"{k} {v}" for k, v in kind_stat.items()))


def cross_table(days: int = 7, top: int = 4) -> dict[str, list[tuple[str, int]]]:
    """玩法 × 地点交叉表：回答「去玩什么 → 该去哪儿」。

    与 aggregate() 的区别：那边回答「这个地点在玩什么」，这边回答
    「想玩这一类，去哪儿最集中」。同一份数据两个切法，用户关心的方向不同。
    """
    places, excl, kinds = load_places()
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT content FROM posts WHERE is_local = 1
                AND replace(substr(published_at,1,10),'T',' ') >= ?""",
            (window_start(days),)).fetchall()
    finally:
        conn.close()
    buckets: dict[str, collections.Counter] = collections.defaultdict(
        collections.Counter)
    for r in rows:
        text = r["content"] or ""
        if not is_play_post(text):
            continue
        hs = extract(text, places, excl)
        if not hs:
            continue
        for k in play_kinds(text, kinds):
            for h in hs:
                buckets[k][h] += 1
    return {k: v.most_common(top) for k, v in buckets.items()}


def render_cross(ct: dict[str, list[tuple[str, int]]], days: int) -> None:
    if not ct:
        print(f"近 {days} 天无交叉数据。")
        return
    # 按帖量降序，不按字典序——用户关心的是「哪类玩得最多」
    order = sorted(ct, key=lambda k: -sum(n for _, n in ct[k]))
    print(f"近 {days} 天 · 玩什么 → 去哪儿（玩法 × 地点，按热度降序）")
    for k in order:
        tot = sum(n for _, n in ct[k])
        print(f"\n{k}（{tot} 帖，Top {len(ct[k])} 地点）")
        for name, n in ct[k]:
            print(f"    {name:<12}{n:>4} 帖  {'█' * min(n, 40)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--district", default="")
    ap.add_argument("--kind", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all-post", action="store_true",
                    help="不过滤游玩语义（会混进高铁/路况/楼盘等内容，仅供对照）")
    ap.add_argument("--top", type=int, default=0, help="只显示前 N 个")
    ap.add_argument("--cross", action="store_true",
                    help="玩法 × 地点交叉表：想玩哪一类，去哪儿最集中")
    a = ap.parse_args()
    if a.cross:
        render_cross(cross_table(a.days), a.days)
        return 0
    items, kind_stat = aggregate(a.days, a.district, a.kind, a.all_post)
    if a.top:
        items = items[:a.top]
    if a.json:
        print(json.dumps({"days": a.days, "items": items, "play_kinds": kind_stat},
                         ensure_ascii=False, indent=1))
    else:
        render(items, a.days, kind_stat)
    return 0


if __name__ == "__main__":
    sys.exit(main())
