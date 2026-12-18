# -*- coding: utf-8 -*-
"""
event_profile_v4.py — 事件画像 v4

在 v3 的基础上补三件事：
  1. 四轨并行：官方 / 媒体 / 公众自发 / 问责追问，各自一条时间线
  2. 小时级：事发后 72 小时内按小时聚合
  3. 判定层：规则产出结论，不再是纯描述

用法（参数与 v3 一致，另加 --dead 与 --case）：
  python event_profile_v4.py --case 迎泽火灾 --must 火灾 --any 迎泽,豪生,柳巷 ^
     --place 太原 --exclude 演练,培训,森林,自燃 ^
     --core 豪生,迎泽,柳巷 --name "11·08 迎泽豪生公寓火灾" ^
     --dead "2026-11-08 20:30:5,2026-11-09 08:00:14" ^
     --from 2026-11-08 --to 2026-12-11

  --case    事件标识，用来登记到 events.json
  --dead    伤亡数字变更，格式 "时间:数字"，逗号分隔；只用于判定，不参与取数
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(ROOT, "data", "sentiment.db")
GOV_DB = os.path.join(ROOT, "data", "gov.db")
OUT = os.path.join(HERE, "reports")
REG = os.path.join(HERE, "events.json")

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

PLATFORM = {"wb": "微博", "dy": "抖音", "xhs": "小红书", "tt": "今日头条", "site": "媒体网站"}
MEDIA = {"tynews": "太原新闻网", "sxtygdy": "太原广电网", "cnrsx": "央广网·山西",
         "xhsx": "新华网·山西", "rmx": "人民网·山西", "zwsx": "中新网·山西", "sxrb": "山西新闻网"}

MEDIA_NAME = ("新闻", "日报", "晚报", "电视台", "广播", "融媒", "传媒", "报业", "观察", "发布")
RELAY_MARK = ("媒体原创", "记者", "新华社", "央视", "人民网", "中新网", "澎湃", "据新华社", "版权")
ACCUSE = ("问责", "追责", "查处", "调查", "拘留", "立案", "失职", "隐瞒", "渎职",
          "为什么", "为啥", "交代", "查清", "严查", "必须查", "哪个部门", "谁负责")
OLD_CASE = ("台骀山", "旧案", "去年", "上次", "又一次", "又出事", "屡次")


def q(sql, args=(), db=None, one=False):
    c = sqlite3.connect(db or DB)
    c.row_factory = sqlite3.Row
    r = c.execute(sql, args).fetchall()
    c.close()
    return (r[0] if r else None) if one else r


def fetch_posts(must, any_words, place, exclude, d1, d2):
    where = ["content LIKE ?", "published_at >= ?", "published_at < ?"]
    args = ["%" + must + "%", d1, d2 + " 99"]
    if any_words:
        where.append("(" + " OR ".join(["content LIKE ?"] * len(any_words)) + ")")
        args += ["%" + w + "%" for w in any_words]
    if place:
        where.append("content LIKE ?")
        args.append("%" + place + "%")
    for w in exclude:
        where.append("content NOT LIKE ?")
        args.append("%" + w + "%")
    sql = """SELECT id,platform,content,nickname,source_id,source_class,url,
                    liked_count,comment_count,share_count,published_at,content_hash
             FROM posts WHERE """ + " AND ".join(where) + " ORDER BY published_at"
    return [dict(r) for r in q(sql, args)]


def fetch_posts_by_eid(eid, d1, d2):
    """从生命周期台账的成员帖取数（事件全生命周期 → 专项报告的打通点）。

    不再靠关键词回捞——关键词会串味、会漏，而 event_posts 是事件归组后已经认定的
    成员集合。这样专项报告和日报里同一个 eid 说的是同一批帖子，口径天然一致。
    d1/d2 用来把窗口截到事发段（台账成员可能跨到今天），留空则取全部成员。
    """
    sql = """SELECT p.id,p.platform,p.content,p.nickname,p.source_id,p.source_class,p.url,
                    p.liked_count,p.comment_count,p.share_count,p.published_at,p.content_hash
             FROM event_posts ep JOIN posts p ON p.id=ep.post_id
             WHERE ep.event_id=?"""
    args = [eid]
    if d1:
        sql += " AND substr(replace(p.published_at,'T',' '),1,10)>=?"
        args.append(d1)
    if d2:
        sql += " AND substr(replace(p.published_at,'T',' '),1,10)<=?"
        args.append(d2)
    sql += " ORDER BY p.published_at"
    return [dict(r) for r in q(sql, args)]


def params_from_eid(eid, d1, d2):
    """从事件台账记录直接派生画像参数：name/window/关键词核心/政务词。

    生命周期已经把事件的专名、地点、责任主体算好了（events.keywords/place/owner），
    专项报告直接复用，不再要人手工配 --must/--any/--core。返回的 dict 覆盖 argparse
    的对应字段。
    """
    ev = q("SELECT id,name,name_latest,summary,keywords,place,owner,first_day,last_day,"
           "risk,sentiment FROM events WHERE id=?", (eid,), one=True)
    if not ev:
        return None
    # 优先稳定定名（name）：name_latest 常是某一天的口水话标题（「柳巷商圈疑似火灾」），
    # 专项报告标题要用台账首次定名，才有跨期对照价值。
    name = ev["name"] or ev["name_latest"]
    try:
        kws = json.loads(ev["keywords"] or "[]")
    except (ValueError, TypeError):
        kws = []
    kws = [str(k).strip() for k in kws if str(k).strip()][:12]
    core = [x for x in (ev["owner"], ev["place"]) if x]
    gov = list(dict.fromkeys(kws[:5] + [name]))
    return {
        "case": "e%d" % eid,
        "tag": "e%d" % eid,
        "name": name,
        "d1": d1 or (ev["first_day"] or ""),
        "d2": d2 or (ev["last_day"] or ""),
        # 成员帖取数下 must 只做展示占位，不再过滤
        "must": name[:12],
        "any": ",".join(kws[:8]),
        "core": ",".join(core),
        "gov_any": ",".join(gov),
        "gov_kw": ",".join(kws[:3] or [name]),
        "place": "",
        "exclude": "",
        "topics": "",
        "require": "",
        "dead": "",
        "event_id": eid,
    }



def fetch_comments(ids):
    if not ids:
        return []
    out = []
    step = 400
    for i in range(0, len(ids), step):
        chunk = ids[i:i + step]
        sql = """SELECT c.id,c.post_id,c.content,c.liked_count,c.published_at,s.sentiment s
                 FROM comments c LEFT JOIN comment_sentiments s ON s.comment_id=c.id
                 WHERE c.post_id IN (%s)""" % ",".join("?" * len(chunk))
        out += [dict(r) for r in q(sql, chunk)]
    return out


def heat(p):
    return (p["liked_count"] or 0) + (p["comment_count"] or 0) * 2 + (p["share_count"] or 0) * 3


def is_official_media(p):
    return p["source_class"] == "官媒"


def is_media(p):
    if is_official_media(p):
        return True
    n = p["nickname"] or ""
    if any(k in n for k in MEDIA_NAME):
        return True
    t = (p["content"] or "")[:60]
    return any(k in t for k in RELAY_MARK)


def is_accuse(t):
    return any(k in t for k in ACCUSE)


ROUTINE = ("实训", "培训", "演练", "宣传", "大检查", "冬防", "必修课", "警示教育",
           "知识讲座", "进社区", "进校园", "比武", "拉动", "以练", "实操",
           "飞线", "充电", "夜查", "进小区")

# 官方对本事件的表态类用词；培训稿、宣传稿的标题不会带这些
RESPONSE = ("事故", "处置", "调查", "善后", "追责", "问责", "伤员", "救治",
            "通报", "遇难", "整改", "约谈",
            # 非事故类事件（降雪、停水、异味等）的官方表态形态
            "影响", "调整", "停驶", "停运", "缩线", "调度", "抢修", "恢复",
            "管制", "预警", "响应", "保障")


def is_routine(t):
    return any(k in t for k in ROUTINE)


def track_of(p, core=()):
    """四轨归属。官方轨的内容来自 gov.db，不在这里。
    媒体轨只认「媒体账号 + 点名本事件」，个人号转媒体稿仍算公众，另在报告里单列转载量。"""
    head = (p["content"] or "")[:60]
    core_hit = (not core) or any(k in head for k in core)
    media_acc = p["source_class"] == "官媒" or any(k in (p["nickname"] or "") for k in MEDIA_NAME)
    # 宣传/培训/检查类稿件会带地名与"公寓""火灾"等词，但不是对本事件的报道
    if media_acc and core_hit and not is_routine(p["content"] or ""):
        return "media"
    if is_accuse(p["content"] or ""):
        return "accuse"
    return "public"


def post_item(p, track=""):
    """一条内容的下钻详情。画像上的每个点、每个数字都要能落到这里。"""
    txt = (p["content"] or "").strip()
    return {
        "track": track,
        "ts": (p["published_at"] or "").replace("T", " ")[:16],
        "date": day_key(p["published_at"]),
        "platform": PLATFORM.get(p["platform"], p["platform"] or ""),
        "author": p["nickname"] or "",
        "title": txt[:42].replace("\n", " "),
        "text": txt[:600],
        "heat": heat(p),
        "likes": p["liked_count"] or 0,
        "comments": p["comment_count"] or 0,
        "url": p["url"] or "",
    }


def lifecycle(posts, by_day, cmt_day, tracks, gov, d1, d2):
    """把一条日量曲线切成阶段，并挑出每一段里真正有意义的那几个节点。

    阶段必须首尾相接、不漏天：一旦中间空一段，读图的人会以为那几天没人说话，
    而实际上是被切掉了（第一版就漏了 11-07、11-08 两天）。

    常规稿（培训、演练、宣传、清理通道）不当事件内容，阶段清单与节点都剔掉——
    这类稿子的日期跟事件无关，混进来会让"第一条"和"最后一条"全错。
    """
    real = [p for p in posts if not is_routine(p["content"] or "")]
    day_of = {}
    for p in real:
        k = day_key(p["published_at"])
        if k:
            day_of[k] = day_of.get(k, 0) + 1
    days = sorted(day_of)
    if not days:
        return {"phases": [], "nodes": [], "peak_day": None, "excluded_routine": len(posts)}

    peak_day = max(days, key=lambda d: day_of[d])

    def make(name, ds, note):
        ds = sorted(ds)
        return {"name": name, "start": ds[0], "end": ds[-1],
                "posts": sum(day_of[d] for d in ds),
                "comments": sum(cmt_day.get(d, 0) for d in ds),
                "days": len(ds), "note": note,
                "items": [post_item(p, track_of(p)) for p in real
                          if ds[0] <= day_key(p["published_at"]) <= ds[-1]][:40]}

    phases = []
    before = [d for d in days if d < peak_day]
    if before:
        phases.append(make("苗头", before,
                           "事发当天，量还没起来" if len(before) == 1
                           else "%d 天共 %d 条，零星几条，没形成话题"
                                % (len(before), sum(day_of[d] for d in before))))
    phases.append(make("引爆", [peak_day], "单日 %d 条，全程最高点" % day_of[peak_day]))

    after = [d for d in days if d > peak_day]
    med_last = tracks["media"]["last_day"]
    if after:
        if med_last and med_last > peak_day:
            spread = [d for d in after if d <= med_last]
            tail = [d for d in after if d > med_last]
        else:
            spread, tail = after, []
        if spread:
            note = ("媒体点名、官方表态、追问集中在这段"
                    if tracks["official"]["first_day"] else "媒体在这段点名报道")
            phases.append(make("扩散", spread, note))
        if tail:
            phases.append(make("长尾", tail, "媒体已经撤了，还有人在说"))

    ordered = sorted(real, key=lambda p: p["published_at"] or "")
    nodes = []
    if ordered:
        nodes.append(dict(post_item(ordered[0], track_of(ordered[0])),
                          kind="first", label="第一条内容"))
    same_day = [p for p in ordered if day_key(p["published_at"]) == peak_day]
    if same_day:
        p = max(same_day, key=heat)
        nodes.append(dict(post_item(p, track_of(p)), kind="peak", label="峰值当天最热"))
    if gov:
        g = sorted(gov, key=lambda x: x["date"])[0]
        nodes.append({"kind": "official", "track": "official", "date": g["date"],
                      "ts": g["date"], "label": "官方首次表态",
                      "title": g["title"][:42], "text": (g.get("text") or "")[:600],
                      "platform": "政务站", "author": g.get("channel") or "",
                      "likes": 0, "comments": 0, "url": "", "heat": 0})
    media_items = [p for p in ordered if track_of(p) == "media"]
    if media_items:
        p = media_items[0]
        nodes.append(dict(post_item(p, "media"), kind="media", label="媒体首次点名"))
    if ordered:
        nodes.append(dict(post_item(ordered[-1], track_of(ordered[-1])),
                          kind="last", label="最后一条内容"))

    return {"phases": phases, "nodes": nodes, "peak_day": peak_day,
            "excluded_routine": len(posts) - len(real),
            # 曲线与阶段必须同一口径：两者都剔除常规稿，否则纵轴峰值
            # 和阶段条数对不上，读者会以为数字打架
            "daily": [{"date": d, "posts": day_of[d]} for d in days]}


def hour_key(ts):
    ts = (ts or "").strip()
    return ts[:13].replace("T", " ") if len(ts) >= 13 else ""


def day_key(ts):
    return (ts or "")[:10]


def fetch_gov(gov_keys, d1, d2, core=()):
    if not os.path.exists(GOV_DB):
        return []
    sql = """SELECT title,publish_date,content,channel_name,url FROM gov_post
             WHERE publish_date BETWEEN ? AND ? ORDER BY publish_date"""
    rows = q(sql, (d1, d2), db=GOV_DB)
    out = []
    for r in rows:
        title = r["title"] or ""
        body = r["content"] or ""
        hit_title = any(k and k in title for k in gov_keys)
        hit_body = sum(1 for k in gov_keys if k and k in body) >= 2
        if not (hit_title or hit_body):
            continue
        # 培训、演练、宣传类稿件会带满关键词，但不是对本事件的回应
        if is_routine(title):
            continue
        # 官方轨要求事件锚点：正文提到本事件专名，或标题直接讲事故处置
        # 官方轨只收「对本事件的表态」：标题必须带处置类词，纯宣传/培训不进轨
        if not any(w in title for w in RESPONSE):
            continue
        anchored = any(k in (title + body) for k in core) or ("事故" in title)
        if core and not anchored:
            continue
        out.append({"date": r["publish_date"], "channel": r["channel_name"],
                    "title": title, "text": body[:220], "url": r["url"]})
    return out


def gov_cover(d1, d2):
    if not os.path.exists(GOV_DB):
        return None
    r = q("""SELECT COUNT(*) n, COUNT(DISTINCT publish_date) d, MIN(publish_date) a, MAX(publish_date) b
             FROM gov_post WHERE publish_date BETWEEN ? AND ?""", (d1, d2), db=GOV_DB, one=True)
    if not r:
        return None
    out = dict(r)
    days = [x["publish_date"] for x in
            q("SELECT DISTINCT publish_date FROM gov_post WHERE publish_date BETWEEN ? AND ? ORDER BY 1",
              (d1, d2), db=GOV_DB)]
    gaps = []
    for x, y in zip(days, days[1:]):
        gaps.append(((datetime.strptime(y, "%Y-%m-%d") - datetime.strptime(x, "%Y-%m-%d")).days, x, y))
    out["max_gap"] = max(gaps) if gaps else (0, None, None)
    out["days"] = days
    return out


# ---------------- 判定引擎 ----------------
def judge(e, posts, comments, tracks, gov, cover, dead_events, d1, d2):
    """每条规则返回 dict(level, title, evidence, advice)；没有触发就不出现。"""
    out = []
    days = sorted({day_key(p["published_at"]) for p in posts if p["published_at"]})
    if not days:
        return out

    first = min(p["published_at"] for p in posts)
    first_day = day_key(first)

    # 首波日期：零星预热帖不算「现场画面」，用日量达到峰值一成的第一天
    _cnt = Counter(day_key(p["published_at"]) for p in posts if p["published_at"])
    _peak = max(_cnt.values()) if _cnt else 0
    onset = min((d for d in _cnt if _cnt[d] >= max(1, _peak * 0.1)), default=first_day)

    # R1 公众先于官方
    if gov:
        gov_first = gov[0]["date"]
        gap = (datetime.strptime(gov_first, "%Y-%m-%d") - datetime.strptime(onset, "%Y-%m-%d")).days
        if gap > 0:
            out.append({
                "level": "red",
                "title": "官方发声晚于现场画面 %d 天" % gap,
                "evidence": "首波内容 %s，首条政务发布 %s（%s）" % (onset, gov_first, gov[0]["title"][:22]),
                "advice": "突发事件的第一条内容一定是现场，官方口径晚一天就已失去定义权。"})

    # R2 官方只发了一次（gov 为空时不下这个判断，交给 R9 说明覆盖不足）
    enough_cover = cover and cover["n"] and cover["n"] >= 5
    if enough_cover and gov:
        if len(gov) <= 1:
            out.append({
                "level": "red",
                "title": "官方全程只有 %d 次发布" % len(gov),
                "evidence": "窗口 %s 至 %s，共 %d 天" % (d1, d2, (datetime.strptime(d2, "%Y-%m-%d") - datetime.strptime(d1, "%Y-%m-%d")).days + 1),
                "advice": "重大事件至少需要三段发布：救援阶段、伤亡与原因阶段、问责与整改阶段。"})
        else:
            gaps = []
            for a, b in zip(gov, gov[1:]):
                gaps.append((datetime.strptime(b["date"], "%Y-%m-%d") - datetime.strptime(a["date"], "%Y-%m-%d")).days)
            if gaps and max(gaps) >= 7:
                out.append({
                    "level": "yellow",
                    "title": "官方两次发布之间空窗 %d 天" % max(gaps),
                    "evidence": "%d 次发布，最大间隔 %d 天" % (len(gov), max(gaps)),
                    "advice": "空窗期是猜测的温床，调查没结论也应定期给节点。"})

    # R3 媒体断档
    md = tracks["media"]["last_day"]
    if md and days:
        tail = (datetime.strptime(days[-1], "%Y-%m-%d") - datetime.strptime(md, "%Y-%m-%d")).days
        if tail >= 3:
            out.append({
                "level": "red",
                "title": "媒体停更后，公众仍在讨论 %d 天" % tail,
                "evidence": "最后一条媒体报道 %s，最后一条公众内容 %s" % (md, days[-1]),
                "advice": "媒体撤场不等于事件结束，解释性报道是拦住谣言最便宜的手段。"})

    # R4 评论密度异常（用非零中位数做基准，避免大量零评论把均值压扁）
    cmt = defaultdict(int)
    for c in comments:
        cmt[c["post_id"]] += 1
    if posts:
        vals = [cmt.get(p["id"], 0) for p in posts]
        nz = sorted(v for v in vals if v > 0)
        base = nz[len(nz) // 2] if nz else 1
        top = max(posts, key=lambda p: cmt.get(p["id"], 0))
        tval = cmt.get(top["id"], 0)
        if base and tval >= base * 5:
            out.append({
                "level": "yellow",
                "title": "单条内容的评论是有评论帖中位数的 %.0f 倍" % (tval / base),
                "evidence": "《%s》%d 条评论，中位数 %d 条" % ((top["content"] or "")[:26], tval, base),
                "advice": "评论越集中，说明回应越缺——这条内容下面就是该回应的地方。"})

    # R5 伤亡数字变更无说明（只看最后一次变更，前面几次都会被它覆盖）
    if dead_events and enough_cover:
        ts, num = dead_events[-1]
        d0 = day_key(ts)
        later = [g for g in gov if g["date"] >= d0]
        if not later:
            out.append({
                "level": "red",
                "title": "伤亡数字最终变为 %d 人，此后无任何官方说明" % num,
                "evidence": "%s 起口径为 %d，窗口内后续 %d 天未见相关政务发布" % (
                    ts, num, (datetime.strptime(d2, "%Y-%m-%d") - datetime.strptime(d0, "%Y-%m-%d")).days),
                "advice": "数字每变一次都要说清为什么变，这是最容易被解读为隐瞒的地方。"})

    # R6 旧案激活
    old = [p for p in posts if any(k in (p["content"] or "") for k in OLD_CASE)]
    if len(old) >= 3:
        hit_kw = next((k for k in OLD_CASE if k in (old[0]["content"] or "")), "")
        out.append({
            "level": "yellow",
            "title": "旧案被拉回：%d 条内容提到此前的同类事件" % len(old),
            "evidence": "命中「%s」，如：%s" % (hit_kw, (old[0]["content"] or "")[:38]),
            "advice": "旧案一旦接上，公众会用两次事故的处置对比来评价这一次。"})

    # R7 追问未收敛
    if days:
        tail_days = days[-7:]
        acc = [p for p in posts if day_key(p["published_at"]) in tail_days and is_accuse(p["content"] or "")]
        if len(acc) >= 3:
            out.append({
                "level": "yellow",
                "title": "窗口末尾 7 天仍有 %d 条追问" % len(acc),
                "evidence": "最早的追问出现在 %s" % day_key(min(p["published_at"] for p in acc)),
                "advice": "长尾不清，下一次同类事件会把这次一起带出来。"})

    # R8 通稿扩散
    hs = [p["content_hash"] for p in posts if p["content_hash"]]
    if hs:
        dup = len(hs) - len(set(hs))
        rate = dup / len(hs) * 100
        if rate >= 20:
            out.append({
                "level": "info",
                "title": "通稿扩散：%.0f%% 的内容是同一段文本" % rate,
                "evidence": "%d 条去重后 %d 条" % (len(hs), len(set(hs))),
                "advice": "重复率高说明扩散的是同一段话，不是多方独立信源，判断热度时要打折。"})

    # R10 内容极少、评论极密——信息真空型
    if posts:
        avg_all = len(comments) / len(posts)
        if avg_all >= 15:
            out.append({
                "level": "yellow",
                "title": "每条内容平均带 %.0f 条评论，属信息真空型" % avg_all,
                "evidence": "%d 条内容对应 %d 条评论" % (len(posts), len(comments)),
                "advice": "内容少而追问密，说明大家没有答案只能互相问。这类事件最该做的是给一条确定信息，哪怕只是「正在核实」。"})

    # R9 官方数据覆盖不足
    if cover and cover.get("max_gap"):
        gap, ga, gb = cover["max_gap"]
        span = (datetime.strptime(d2, "%Y-%m-%d") - datetime.strptime(d1, "%Y-%m-%d")).days + 1
        if (span > 14 and gap >= 10) or (cover["n"] or 0) <= 6:
            out.append({
                "level": "info",
                "title": "官方侧数据不全：政务库在窗口内空了 %d 天" % gap,
                "evidence": "%s 之后到 %s 之间没有任何政务记录（窗口共 %d 天，%d 条）" % (ga, gb, span, cover["n"]),
                "advice": "上面关于「官方没发」的结论都要打折。要补历史，需要回抓政务站存档页。"})
    return out


def build(args):
    must, anyw, place = args.must, [w.strip() for w in args.any.split(",") if w.strip()], args.place
    exclude = [w.strip() for w in args.exclude.split(",") if w.strip()]
    core = [w.strip() for w in args.core.split(",") if w.strip()]
    gov_keys = [w.strip() for w in args.gov_any.split(",") if w.strip()] or [must] + anyw
    d1, d2 = args.d1, args.d2

    # 先补官方侧历史：政务站列表页不能翻页，只有站内搜索能召回往期发布
    if args.pull:
        from gov_search import pull
        kws = [w.strip() for w in (args.gov_kw or "").split(",") if w.strip()] or [must]
        print("[回抓] %s | %s ~ %s" % ("、".join(kws), d1, d2))
        pull(kws, d1, d2, pages=args.pull_pages, quiet=False)

    # 事件全生命周期打通：给了 --eid 就从台账成员帖取数，不再关键词回捞。
    eid = getattr(args, "event_id", None)
    posts = fetch_posts_by_eid(eid, d1, d2) if eid else fetch_posts(must, anyw, place, exclude, d1, d2)
    require = [w.strip() for w in (args.require or "").split(",") if w.strip()]
    if require:
        posts = [p for p in posts if any(w in (p["content"] or "") for w in require)]
    comments = fetch_comments([p["id"] for p in posts])
    gov = fetch_gov(gov_keys, d1, d2, core)
    cover = gov_cover(d1, d2)

    by_day = defaultdict(int)
    cmt_day = defaultdict(int)
    by_hour = defaultdict(int)
    for p in posts:
        k = day_key(p["published_at"])
        if k:
            by_day[k] += 1
            hk = hour_key(p["published_at"])
            if hk:
                by_hour[hk] += 1
    for c in comments:
        k = day_key(c["published_at"])
        if k:
            cmt_day[k] += 1

    # 四轨
    tracks = {}
    for key, label in (("official", "官方"), ("media", "媒体"), ("public", "公众自发"), ("accuse", "问责追问")):
        if key == "official":
            ds = [g["date"] for g in gov]
            items = [{"date": g["date"], "title": g["title"], "channel": g["channel"]} for g in gov]
        else:
            src = [p for p in posts if track_of(p, core) == key]
            ds = [day_key(p["published_at"]) for p in src if p["published_at"]]
            items = [post_item(p, key) for p in sorted(src, key=heat, reverse=True)[:30]]
        days = sorted(d for d in ds if d)
        tracks[key] = {
            "label": label,
            "n": len(ds),
            "first_day": days[0] if days else None,
            "last_day": days[-1] if days else None,
            "active_days": len(set(days)),
            "daily": {d: sum(1 for x in ds if x == d) for d in sorted(set(days))},
            "items": items,
        }

    # 前 72 小时小时级：从爆发起点（首个达到日峰值一成量的那天）0 点起算，
    # 避免窗口兜底期的零星噪声把图拉空
    peak_day = max(by_day.values()) if by_day else 0
    starts = [d for d in sorted(by_day) if by_day[d] >= max(1, peak_day * 0.1)]
    first_day = starts[0] if starts else (min(by_day) if by_day else d1)
    h0 = datetime.strptime(first_day, "%Y-%m-%d")
    hourly = {k: v for k, v in sorted(by_hour.items())
              if 0 <= (datetime.strptime(k, "%Y-%m-%d %H") - h0).total_seconds() <= 72 * 3600}
    # 补齐空小时，让柱状图的间隔真实反映节奏
    hourly = {(h0 + timedelta(hours=i)).strftime("%Y-%m-%d %H"): hourly.get(
        (h0 + timedelta(hours=i)).strftime("%Y-%m-%d %H"), 0)
        for i in range(73)}

    # 子话题（沿用 v3 口径，便于对照）
    topics = {}
    for seg in (args.topics or "").split(";"):
        if ":" in seg:
            tname, kws = seg.split(":", 1)
            ks = [k.strip() for k in kws.split(",") if k.strip()]
            if tname.strip() and ks:
                topics[tname.strip()] = ks
    topic_out = []
    for tname, kws in topics.items():
        sub = [p for p in posts if any(k in (p["content"] or "") for k in kws)]
        subs = {p["id"] for p in sub}
        subc = [c for c in comments if c["post_id"] in subs]
        topic_out.append({"topic": tname, "posts": len(sub), "comments": len(subc),
                          "heat": sum(heat(p) for p in sub)})

    # 情绪与诉求
    senti = Counter((c["s"] or "unknown") for c in comments)
    neg = [c for c in comments if c["s"] == "neg"]
    demand = Counter()
    for c in neg:
        if is_accuse(c["content"]):
            demand.update(w for w in re.findall(r"[\u4e00-\u9fa5]{2,4}", c["content"]))

    dead_events = []
    for seg in (args.dead or "").split(","):
        if ":" in seg:
            ts, num = seg.rsplit(":", 1)
            if num.strip().isdigit():
                dead_events.append((ts.strip(), int(num.strip())))

    prof = {
        "case": args.case or args.tag or must,
        "event": {"name": args.name or must, "must": must, "any": anyw, "place": place,
                  "window": [d1, d2], "posts": len(posts), "comments": len(comments),
                  "claim_comments": sum((p["comment_count"] or 0) for p in posts)},
        "daily": [{"date": d, "posts": by_day[d], "comments": cmt_day.get(d, 0)} for d in sorted(by_day)],
        "hourly": [{"hour": h, "posts": n} for h, n in hourly.items()],
        "tracks": tracks,
        "lifecycle": lifecycle(posts, by_day, cmt_day, tracks, gov, d1, d2),
        "topics": topic_out,
        "gov": gov[:8],
        "sentiment": {k: senti.get(k, 0) for k in ("pos", "neu", "neg", "unknown")},
        "demand": demand.most_common(12),
        "verdicts": judge({}, posts, comments, tracks, gov, cover, dead_events, d1, d2),
    }
    return prof


def render(prof):
    e = prof["event"]
    L = []
    A = L.append
    A("# %s" % e["name"])
    A("")
    A("窗口 %s 至 %s，%d 条内容、%d 条评论。" % (e["window"][0], e["window"][1], e["posts"], e["comments"]))
    A("")
    A("## 判定")
    A("")
    if prof["verdicts"]:
        for v in prof["verdicts"]:
            mark = {"red": "●", "yellow": "○", "info": "◇"}[v["level"]]
            A("%s **%s**" % (mark, v["title"]))
            A("")
            A("  依据：%s" % v["evidence"])
            A("")
            A("  建议：%s" % v["advice"])
            A("")
    else:
        A("没有触发任何规则。")
        A("")
    A("## 四条轨道")
    A("")
    for k in ("official", "media", "public", "accuse"):
        t = prof["tracks"][k]
        span = "未出现" if not t["first_day"] else "%s → %s（%d 天有动静，%d 条）" % (
            t["first_day"], t["last_day"], t["active_days"], t["n"])
        A("- **%s**：%s" % (t["label"], span))
    A("")
    A("## 前 72 小时")
    A("")
    if prof["hourly"]:
        mx = max(h["posts"] for h in prof["hourly"])
        for h in prof["hourly"]:
            A("- %s  %s  %d" % (h["hour"], "▇" * max(1, round(h["posts"] / mx * 20)), h["posts"]))
    else:
        A("窗口内没有可用的时间数据。")
    A("")
    A("## 每日声量")
    A("")
    for d in prof["daily"]:
        A("- %s  内容 %d  评论 %d" % (d["date"], d["posts"], d["comments"]))
    A("")
    if prof["topics"]:
        A("## 子话题")
        A("")
        for t in prof["topics"]:
            A("- %s：%d 条 / %d 条评论 / 热度 %d" % (t["topic"], t["posts"], t["comments"], t["heat"]))
        A("")
    s = prof["sentiment"]
    tt = s["pos"] + s["neu"] + s["neg"] or 1
    A("## 情绪")
    A("")
    A("正 %d（%.1f%%）／中 %d（%.1f%%）／负 %d（%.1f%%），样本 %d 条评论" % (
        s["pos"], s["pos"] / tt * 100, s["neu"], s["neu"] / tt * 100, s["neg"], s["neg"] / tt * 100,
        s["pos"] + s["neu"] + s["neg"]))
    A("")
    if prof["gov"]:
        A("## 官方发布")
        A("")
        for g in prof["gov"]:
            A("- %s [%s] %s" % (g["date"], g["channel"], g["title"]))
        A("")
    return "\n".join(L)


def _emit(args):
    """真正产出：build → 写 json/md → 登记事件卡。命令行与进程内调用共用这一条路径。

    2026-12-16 从 main() 抽出来，为了给「进程内生成」用：治理台服务进程落在 Windows
    Job Object 里，子进程一律 rc=5（见 scripts/profile_queue.py 顶部），只能在本进程里跑。
    抽函数而不是复制一份逻辑，避免两条路径日后悄悄分叉（历史上 keywords 被重算清空过一次）。
    """
    prof = build(args)
    os.makedirs(OUT, exist_ok=True)
    tag = args.tag or args.case or args.must

    with open(os.path.join(OUT, tag + "-v4.json"), "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
    with open(os.path.join(OUT, tag + "-v4.md"), "w", encoding="utf-8") as f:
        f.write(render(prof))

    # 事件卡登记
    reg = {}
    if os.path.exists(REG):
        with open(REG, encoding="utf-8") as f:
            reg = json.load(f)
    # 追踪词与其它人工维护字段不在命令行里，重跑时必须原样保留，
    # 否则一次重算就把采集订阅悄悄清空（gov_kw 已经踩过这个坑）。
    prev = reg.get(prof["case"], {})
    eid = getattr(args, "event_id", 0)
    reg[prof["case"]] = {
        "name": prof["event"]["name"],
        "window": prof["event"]["window"],
        "posts": prof["event"]["posts"],
        "params": {"must": args.must, "any": args.any, "place": args.place,
                   "exclude": args.exclude, "core": args.core, "topics": args.topics,
                   "require": args.require, "gov_any": args.gov_any,
                   "gov_kw": args.gov_kw, "dead": args.dead},
        "verdicts": [v["title"] for v in prof["verdicts"]],
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    # 生命周期打通标记：eid 让日报/治理台能反查到这份专项报告；自动生成的不带 watch
    # （追踪词是人工配置的采集订阅，自动生成不碰它）。
    # 2026-12-16：source 区分「谁让它生成的」——auto=自动产线（event_bridge 达门槛），
    # manual=治理台手工点生成。两者产物完全一致，只在画像页标一个角标。
    if eid:
        reg[prof["case"]]["eid"] = int(eid)
        reg[prof["case"]]["source"] = getattr(args, "source", "") or "lifecycle"
    if prev.get("watch"):
        reg[prof["case"]]["watch"] = prev["watch"]
    with open(REG, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=2)

    print("[ok] %s：内容 %d / 评论 %d / 判定 %d 条" % (
        prof["event"]["name"], prof["event"]["posts"], prof["event"]["comments"], len(prof["verdicts"])))
    for v in prof["verdicts"]:
        print("   %s %s" % ({"red": "●", "yellow": "○", "info": "◇"}[v["level"]], v["title"]))
    print("[ok] %s" % os.path.join(OUT, tag + "-v4.md"))
    return prof


class _NS:
    """进程内调用时的参数容器，字段与命令行一一对应（默认值抄 argparse）。"""
    eid = 0
    must = ""
    any = ""
    place = ""
    exclude = ""
    core = ""
    require = ""
    pull = False
    gov_kw = ""
    pull_pages = 1
    topics = ""
    gov_any = ""
    d1 = ""
    d2 = ""
    tag = ""
    name = ""
    case = ""
    dead = ""
    source = ""

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def run_eid(eid: int, source: str = "manual"):
    """进程内生成某个 eid 的画像，返回 prof dict（失败返回 None）。

    专供治理台服务调用：服务进程起不了子进程（Job Object 限制），只能在同进程内跑。
    与命令行 `--eid` 完全同一条路径（都走 params_from_eid + _emit），产物一致。
    source="manual" 让画像页能标出「这份是有人点出来的」，与自动产线的 auto 区分。
    """
    derived = params_from_eid(eid, "", "")
    if not derived:
        print("[失败] 台账里没有事件 id=%d" % eid)
        return None
    ns = _NS(eid=int(eid), source=source,
             **{k: v for k, v in derived.items() if k != "event_id"})
    ns.event_id = int(eid)
    # 已有事件的 keywords 是人工/生命周期算好的采集订阅，_emit 会保留 prev["watch"]，
    # 但 params 会被本次派生值覆盖 —— 这是设计如此（参数跟着台账走）。
    return _emit(ns)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--eid", type=int, default=0,
                    help="生命周期事件 id：给定时从 event_posts 成员帖取数，参数自动派生，"
                         "无需 --must/--any/--core；这是「全生命周期 → 专项报告」的打通入口")
    ap.add_argument("--must", default="")
    ap.add_argument("--any", default="")
    ap.add_argument("--place", default="")
    ap.add_argument("--exclude", default="")
    ap.add_argument("--core", default="")
    ap.add_argument("--require", default="")
    ap.add_argument("--pull", action="store_true", help="先走政务站内搜索回抓历史发布")
    ap.add_argument("--gov-kw", default="", help="回抓关键词，逗号分隔；留空用 --must")
    ap.add_argument("--pull-pages", type=int, default=1)
    ap.add_argument("--topics", default="")
    ap.add_argument("--gov-any", default="")
    ap.add_argument("--from", dest="d1", default="")
    ap.add_argument("--to", dest="d2", default="")
    ap.add_argument("--tag", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--case", default="")
    ap.add_argument("--dead", default="")
    args = ap.parse_args()

    # --eid 模式：从事件台账派生全部参数，人工参数不传也能跑（打通入口）。
    if args.eid:
        derived = params_from_eid(args.eid, args.d1, args.d2)
        if not derived:
            print("[失败] 台账里没有事件 id=%d" % args.eid)
            return 1
        for key, val in derived.items():
            setattr(args, key, val)
    if not args.must:
        ap.error("--must 必填，除非用 --eid 让参数从生命周期台账自动派生")

    _emit(args)
    return 0


if __name__ == "__main__":
    main()