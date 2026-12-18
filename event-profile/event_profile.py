#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
event_profile.py — 事件全画像 v3

结构：主事件 → 子话题簇 → 传播阶段 → 信源分层 → 公众评论

用法:
    python event_profile.py --must 初雪 --place 太原 --from 2026-12-05 --to 2026-12-11 \
        --topics "景观:雪景,星河,灯光,拍照;清雪:清雪,除冰,环卫,市政;出行:高速,封路,公交,地铁,打车,路滑"

    python event_profile.py --must 异味 --place 太原 --any 空气,气味 --from 2026-10-01 --to 2026-12-11

输出:
    reports/<tag>.md    报告
    reports/<tag>.json  结构化数据，供前端出图谱
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB = r"E:\workspace\ai-sentiment\data\sentiment.db"
GOV_DB = r"E:\workspace\ai-sentiment\data\gov.db"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "reports")
NICK_MAP = os.path.join(os.path.dirname(HERE), "data", "nickname_org_map.json")


def load_nick_map():
    """脱敏昵称 → 机构名。参 data/nickname_org_map.json 的 _readme 看收录门槛。

    自媒体渠道的昵称在采集端就被压成「首字+***+尾字」，全名在库里不存在。
    这里的映射是从「机构在自己正文里写自家名字」反推的，属**推断**而非官方登记，
    所以页面上必须带「推断」标记，不能和 site 渠道的真实账号名混同。
    映射为空（文件缺失/损坏）时返回空 dict，调用方按原样显示脱敏名。
    """
    try:
        with open(NICK_MAP, encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in (d.get("map") or {}).items() if isinstance(v, dict) and v.get("org")}
    except Exception:
        return {}


NICK_ORG = load_nick_map()


def real_nick(n):
    """脱敏名 → 机构名；没有可靠映射就原样返回。"""
    hit = NICK_ORG.get(n or "")
    return hit["org"] if hit else (n or "")


def is_inferred(n):
    return (n or "") in NICK_ORG

PLATFORM = {"wb": "微博", "dy": "抖音", "xhs": "小红书", "tt": "今日头条"}
MEDIA = {"sxrb": "山西新闻网", "tynews": "太原新闻网", "sxtygdy": "太原广电网",
         "zwsx": "中新网·山西", "rmx": "人民网·山西", "xhsx": "新华网·山西", "cnrsx": "央广网·山西"}
CENTRAL = {"zwsx", "rmx", "xhsx", "cnrsx"}
CITY = {"tynews", "sxtygdy"}
STOP = set("的 了 是 在 我 你 他 她 它 这 那 有 和 就 都 也 还 不 人 一个 什么 怎么 为什么 "
           "自己 现在 已经 可以 没有 我们 他们 你们 这个 那个 就是 还是 但是 因为 所以 感觉 真的 "
           "一下 时候 知道 觉得 应该 可能 需要 这样 那样 不是 这么 那么 一二三".split())
CN = re.compile(r"^[\u4e00-\u9fa5]{2,}$")

try:
    import jieba
    jieba.setLogLevel(20)
    HAS_JIEBA = True
except Exception:
    HAS_JIEBA = False


def words(text):
    if not text:
        return []
    if HAS_JIEBA:
        return [w for w in jieba.cut(text) if CN.match(w) and w not in STOP]
    return [text[i:i + 2] for i in range(len(text) - 1) if CN.match(text[i:i + 2]) and text[i:i + 2] not in STOP]


def fetch_posts(conn, must, any_words, place, exclude, d1, d2):
    q = ["SELECT p.id,p.platform,p.source_id,p.source_class,p.content,p.nickname,",
         "p.liked_count,p.comment_count,p.share_count,p.published_at,p.url,a.sentiment s",
         "FROM posts p LEFT JOIN analyses a ON a.post_id=p.id",
         "WHERE date(p.published_at) BETWEEN ? AND ? AND p.content LIKE ?"]
    params = [d1, d2, f"%{must}%"]
    if any_words:
        q.append("AND (" + " OR ".join(["p.content LIKE ?"] * len(any_words)) + ")")
        params += [f"%{w}%" for w in any_words]
    if place:
        q.append("AND p.content LIKE ?")
        params.append(f"%{place}%")
    for w in exclude:
        q.append("AND p.content NOT LIKE ?")
        params.append(f"%{w}%")
    return [dict(r) for r in conn.execute(" ".join(q), params).fetchall()]


def fetch_comments(conn, post_ids):
    if not post_ids:
        return []
    marks = ",".join("?" * len(post_ids))
    rows = conn.execute(f"""
        SELECT c.id,c.post_id,c.platform,c.content,c.nickname,c.liked_count,c.published_at,
               cs.sentiment s
        FROM comments c LEFT JOIN comment_sentiments cs ON cs.comment_id=c.id
        WHERE c.post_id IN ({marks}) AND c.content IS NOT NULL AND length(c.content)>=4
    """, post_ids).fetchall()
    return [dict(r) for r in rows]


def gov_range(d1=None, d2=None):
    """政务库覆盖情况。处罚页带老日期，所以除全库范围外还要看窗口内实际有几天记录。"""
    if not os.path.exists(GOV_DB):
        return None
    try:
        c = sqlite3.connect(GOV_DB)
        mn, mx, n = c.execute("SELECT MIN(publish_date), MAX(publish_date), COUNT(*) FROM gov_post").fetchone()
        days = 0
        first = None
        in_win = 0
        if d1 and d2:
            days = c.execute("SELECT COUNT(DISTINCT publish_date) FROM gov_post WHERE publish_date BETWEEN ? AND ?",
                             (d1, d2)).fetchone()[0]
            first = c.execute("SELECT MIN(publish_date) FROM gov_post WHERE publish_date BETWEEN ? AND ?",
                              (d1, d2)).fetchone()[0]
            in_win = c.execute("SELECT COUNT(*) FROM gov_post WHERE publish_date BETWEEN ? AND ?",
                               (d1, d2)).fetchone()[0]
        c.close()
        return {"min": mn, "max": mx, "n": n, "days": days, "first": first, "in_window": in_win}
    except Exception:
        return None


def fetch_gov(gov_keys, d1, d2):
    """政务发布口：标题或正文命中任一锚点词即收，窗口按发布日"""
    if not os.path.exists(GOV_DB):
        return []
    try:
        c = sqlite3.connect(GOV_DB)
        c.row_factory = sqlite3.Row
        rows = c.execute("""SELECT title,publish_date,content,channel_name,url
                            FROM gov_post WHERE publish_date BETWEEN ? AND ?""", (d1, d2)).fetchall()
        c.close()
    except Exception:
        return []
    out = []
    for r in rows:
        title = r["title"] or ""
        body = r["content"] or ""
        # 标题命中即收；正文需命中两个以上不同锚点词才算，避免"排放""空气"这类
        # 通用词在无关公文里误命中（如获奖通报里带到供热排放）
        hit_title = any(k and k in title for k in gov_keys)
        hit_body = sum(1 for k in gov_keys if k and k in body) >= 2
        if hit_title or hit_body:
            out.append({"date": r["publish_date"], "channel": r["channel_name"],
                        "title": title, "text": body[:260], "url": r["url"]})
    return out


def split_phases(by_day):
    if not by_day:
        return []
    days = sorted(by_day)
    peak = max(by_day, key=lambda d: by_day[d])
    i = days.index(peak)
    out = []
    if i > 0:
        head = sum(by_day[d] for d in days[:i])
        # 突发事故首日就有量，叫"酝酿"是误导；只有量小、逐日爬升才算酝酿
        first = "事发" if head >= 20 and head >= by_day[peak] * 0.15 else "酝酿"
        out.append({"phase": first, "start": days[0], "end": days[i - 1],
                    "volume": head})
    out.append({"phase": "爆发", "start": peak, "end": peak, "volume": by_day[peak]})
    after = days[i + 1:]
    if after:
        sec = max(after, key=lambda d: by_day[d])
        if by_day[sec] >= max(3, by_day[peak] * 0.3) and after.index(sec) > 0:
            j = after.index(sec)
            out.append({"phase": "回落", "start": after[0], "end": after[j - 1],
                        "volume": sum(by_day[d] for d in after[:j])})
            out.append({"phase": "再起", "start": sec, "end": after[-1],
                        "volume": sum(by_day[d] for d in after[j:])})
        else:
            out.append({"phase": "长尾", "start": after[0], "end": after[-1],
                        "volume": sum(by_day[d] for d in after)})
    return out


def heat(p):
    return (p["liked_count"] or 0) + (p["comment_count"] or 0) * 2 + (p["share_count"] or 0) * 3


def pick(posts, n=3):
    return sorted(posts, key=heat, reverse=True)[:n]


# 机构账号识别（2026-12-16 重做）
# 起因：自媒体渠道（wb/dy/xhs/tt）的昵称在采集端就被 MediaCrawler 脱敏成「太***报」
# （vendor/MediaCrawler/store/*/__init__.py 里 mask_nickname 只留首尾字），
# 于是旧规则 any(k in n for k in ("新闻","日报","电视台",...)) 永远匹配不到——
# 「太***报」里既没有「日报」也没有「新闻」。实测迎泽火灾窗口 949 条：
# 尾字像机构的 234 条**全部**被判成「普通用户」，信源结构里 机构账号 = 0。
# 现在改为按首尾字判：脱敏名的**末字**是关键信号（报/网/社/闻/频/防…个人昵称极少这样收尾）。
# 未脱敏的昵称（官媒直采、旧数据）仍走原来的子串规则，两条路都保留。
ORG_SUF = set("报网台社闻频线道视媒刊端察")      # 媒体类：报社/网站/电视台/频道
ORG_SUF_GOV = set("防警布局厅委部院")            # 政务类：消防/交警/发布/政府/局委
NICK_KW = ("新闻", "日报", "晚报", "电视台", "融媒", "官方", "发布", "文旅",
           "广播", "传媒", "网信", "消防", "公安", "交警", "应急", "政府")
# 正文里的媒体结构标记：首字是字母/数字的昵称（C***线、V***视）光看尾字不够，
# 要正文也像机构发布才算。这里**只认结构标记，不认「通报」这类内容词**——
# 「V***视」正文是「太原发生了这么严重的火灾啊……刚刚发布情况通报」，带「通报」却是个人号。
MEDIA_MARK = ("【", "】", "#", "据新华社", "据央视", "据人民网", "记者从", "记者 ",
              "本报讯", "责任编辑", "编辑：", "来源：")


def _org_name_by_rule(n):
    """真名是否机构号 —— 直接复用采集端 `is_org_name()` 的同一套规则。

    为什么必须复用而不是在这里另写一套：回填（scripts/backfill_nickname.py）把
    「太***报」还原成「太原晚报」「山西云媒体」之后，本文件原先的 `NICK_KW` 子串规则
    就漏了——「山西云媒体」不含 新闻/日报/电视台，会被判成普通用户，信源结构里
    媒体账号凭空少一截。判据只该有一份，在采集端，这里只是调用。
    取不到模块（vendor 被裁剪、路径变化）时返回 None，调用方回落到本地规则。
    """
    global _ORG_NAME_FN
    if _ORG_NAME_FN is None:
        try:
            vp = os.path.join(os.path.dirname(HERE), "vendor", "MediaCrawler")
            if vp not in sys.path:
                sys.path.insert(0, vp)
            from tools.user_hash import is_org_name  # noqa: PLC0415
            _ORG_NAME_FN = is_org_name
        except Exception:  # noqa: BLE001 —— 取不到就回落，绝不因此崩
            _ORG_NAME_FN = False
    return None if _ORG_NAME_FN is False else _ORG_NAME_FN(n)


_ORG_NAME_FN = None


def _nick_is_org(n, text=""):
    """判断昵称是否属于机构号。兼容「太***报」这种首尾脱敏形态。

    text 只对「首字非汉字」的昵称起作用（英文缩写号需要正文佐证）；
    汉字开头的脱敏名（太***报/央***网）只看末字即可，不受单条正文影响，
    保证同一账号在整批数据里判定一致。
    """
    if not n:
        return False
    if "***" not in n:
        # 未脱敏：可能是官媒直采的真名，也可能是回填回来的真名。
        # 优先用采集端同一套 is_org_name()（回填后「山西云媒体」这类才判得对），
        # 模块不可用时退回子串规则。
        by_rule = _org_name_by_rule(n)
        if by_rule is not None:
            return by_rule or any(k in n for k in NICK_KW)
        return any(k in n for k in NICK_KW)
    if len(n) < 4:                          # 「太**」这类太短，判不了
        return False
    if not (n[-1] in ORG_SUF or n[-1] in ORG_SUF_GOV):
        return False
    # 首字不是汉字（英文缩写号）时要求正文也有媒体结构，避开个人号
    if not ("\u4e00" <= n[0] <= "\u9fa5"):
        return any(k in (text or "") for k in MEDIA_MARK)
    return True


def acct_is_org(posts):
    """按**账号**（昵称）判定是否机构号，返回 {nickname: bool}。

    必须先聚合再判定：英文缩写名要正文佐证，逐条判会让同一账号在不同帖下
    一会儿是机构号、一会儿是普通用户，信源结构统计就自相矛盾。
    聚合规则：该昵称下有任意一条正文带媒体结构，整个账号就算机构号。
    """
    seen = {}
    for p in posts:
        n = p["nickname"] or ""
        if not n:
            continue
        # 回填后的真名也要按账号聚合，否则「山西云媒体」这类不会被算进机构账号。
        # 真名走 is_org_name()，脱敏名走首尾字规则，两条路都不要求正文结构标记。
        if "***" not in n:
            seen[n] = bool(_nick_is_org(n, p["content"] or ""))
            continue
        if len(n) < 4:
            continue
        if not (n[-1] in ORG_SUF or n[-1] in ORG_SUF_GOV):
            continue
        if "\u4e00" <= n[0] <= "\u9fa5":
            seen[n] = True
        elif n not in seen:
            seen[n] = any(k in (p["content"] or "") for k in MEDIA_MARK)
        elif not seen[n]:
            seen[n] = any(k in (p["content"] or "") for k in MEDIA_MARK)
    return seen


_ORG_CACHE = {}


def tier_of(p):
    if p["source_class"] == "官媒":
        sid = p["source_id"]
        return "央媒" if sid in CENTRAL else ("市级媒体" if sid in CITY else "省级媒体")
    n = p["nickname"] or ""
    if "***" not in n:
        return "机构账号" if any(k in n for k in NICK_KW) else "普通用户"
    if n in _ORG_CACHE:
        return "机构账号" if _ORG_CACHE[n] else "普通用户"
    return "机构账号" if _nick_is_org(n, p["content"] or "") else "普通用户"


def warm_acct_cache(posts):
    """跑统计前先按账号聚合一次，把结果灌进 _ORG_CACHE。"""
    _ORG_CACHE.clear()
    _ORG_CACHE.update(acct_is_org(posts))


def senti_of(items, key="s"):
    c = Counter((i.get(key) or "unknown") for i in items)
    return {k: c.get(k, 0) for k in ("pos", "neu", "neg", "unknown")}

# 全量清单（2026-12-14）：此前 JSON 只留代表帖（top 5 / 每主题 top 3 / 每信源 top 2），
# 页面上点到哪都只有那几条，既看不到原帖链接也翻不到全量。这里补两份清单：
#   posts_all    窗口内全部内容（带 id / url / 热度 / 信源层 / 所属子话题 / 评论数）
#   comments_all 全部已入库评论（带所属帖 id / 情感 / 赞数）
# 正文截断到能看清来龙去脉即可，详情统一跳原帖。
POST_CLIP = 300
CMT_CLIP = 140


def attach_lists(prof, conn, posts=None, comments=None):
    e = prof["event"]
    if posts is None:
        posts = fetch_posts(conn, e["must"], e["any"] or [], e["place"] or "",
                            e["exclude"] or [], *e["window"])
        warm_acct_cache(posts)
    if comments is None:
        comments = fetch_comments(conn, [p["id"] for p in posts])
    cmt_n = Counter(c["post_id"] for c in comments)

    # 子话题归属两套口径，缺一不可（2026-12-16）：
    # ① topic_hit —— 命中即算，一帖可属多簇。明细列表用它，读者要的是「哪些内容在说隐患」。
    # ② topic     —— 互斥主归属，每帖只留一个簇，构成柱图用它，否则四项加不出总数。
    #    主归属取「命中关键词数最多者胜」，平手按簇顺序。原来是纯按顺序抢先，
    #    火情排第一就吃掉一切，隐患 145 条里 138 条被抢走，柱图只剩 1 条。
    topics_def = prof.get("topics") or []
    topic_hit = {}
    topic_main = {}
    for p in posts:
        txt = p["content"] or ""
        scores = [sum(1 for k in (t.get("keywords") or []) if k in txt) for t in topics_def]
        hit = [i for i, s in enumerate(scores) if s > 0]
        topic_hit[p["id"]] = hit
        # 命中最多者胜；平手时 scores.index 天然取更靠前的簇，与旧行为一致
        topic_main[p["id"]] = scores.index(max(scores)) if hit else -1

    def _plat(p):
        return PLATFORM.get(p["platform"], MEDIA.get(p["source_id"], p["source_id"] or ""))

    prof["posts_all"] = [{
        "id": p["id"], "platform": _plat(p), "author": p["nickname"] or "",
        # 机构名是推断出来的（正文自证），单独给字段，别覆盖 author 这个原始脱敏名
        "org": real_nick(p["nickname"]) if is_inferred(p["nickname"]) else "",
        "inferred": is_inferred(p["nickname"]),
        "date": (p["published_at"] or "")[:10], "heat": heat(p),
        "text": (p["content"] or "")[:POST_CLIP], "url": p["url"] or "",
        "cut": len(p["content"] or "") > POST_CLIP,
        "tier": tier_of(p), "topic": topic_main.get(p["id"], -1),
        "topics": topic_hit.get(p["id"], []),
        "claim": p["comment_count"] or 0, "likes": p["liked_count"] or 0,
        "ncmt": cmt_n.get(p["id"], 0),
    } for p in posts]
    prof["comments_all"] = [{
        "post": c["post_id"], "platform": PLATFORM.get(c["platform"], c["platform"] or ""),
        "author": c["nickname"] or "", "date": (c["published_at"] or "")[:10],
        "text": (c["content"] or "")[:CMT_CLIP], "like": c["liked_count"] or 0,
        "s": c["s"] or "unknown",
    } for c in comments]
    # 2026-12-14：出页现查库补全量清单时，同步把 KPI 的评论口径刷新到库内真值。
    # 补采/判定后 reports/*.json 里的 e.comments 是旧快照，不同步就会出现
    # 「顶部 981 条、列表却 1300 条」的自相矛盾。评论情绪也一并现算，避免新入库
    # 评论还是 unknown 拉低占比。
    e["comment_posts"] = len(cmt_n)
    e["comments"] = len(prof["comments_all"])
    e["comment_sentiment"] = senti_of(comments)
    # 内容条数同理：窗口数据有增补时 reports/*.json 会落后，页面所有分母都用它
    e["posts"] = len(prof["posts_all"])
    e["claim_comments"] = sum(p.get("claim") or 0 for p in prof["posts_all"])

    # 2026-12-16：信源结构也现算。tier_of 修好后机构账号 0→172，旧报告里
    # 「普通用户 515 / 央媒 4 / 市级媒体 3」三项加不出 522（缺了机构账号这一层），
    # 而明细列表是现查库的，同一页上就出现「首页按钮 515、列表里 343」。
    # 只更新计数，top 样例沿用报告，避免重算排序。
    tier_cnt = Counter(p["tier"] for p in prof["posts_all"])
    new_tiers = {}
    for name, n in tier_cnt.most_common():
        old = (prof.get("tiers") or {}).get(name) or {}
        new_tiers[name] = {"n": n, "top": old.get("top") or []}
    if new_tiers:
        prof["tiers"] = new_tiers

    # 2026-12-16：子话题条数也现算。reports/*.json 里的 topics[].posts 是旧快照，
    # 而明细列表是现查库，不同步就会出现「卡上 25 条、列表列出 26 条」。
    # 只更新计数与日声量，关键词 / 代表内容沿用报告（重算代价高且无必要）。
    cmt_cnt = Counter(c["post"] for c in prof["comments_all"])
    for i, t in enumerate(prof.get("topics") or []):
        ids = [p["id"] for p in posts if i in topic_hit.get(p["id"], [])]
        t["posts"] = len(ids)
        t["comments"] = sum(cmt_cnt.get(pid, 0) for pid in ids)
        t["daily"] = {d: sum(1 for p in posts
                             if i in topic_hit.get(p["id"], [])
                             and (p["published_at"] or "").startswith(d))
                      for d in sorted({(p["published_at"] or "")[:10] for p in posts
                                       if p["published_at"]})}
        subs = [p for p in posts if i in topic_hit.get(p["id"], [])]
        subc = [c for c in comments if c["post_id"] in {p["id"] for p in subs}]
        if subc:
            t["sentiment"] = senti_of(subc)
    e["unclustered"] = sum(1 for p in posts if not topic_hit.get(p["id"]))

    # 2026-12-16：媒体侧也现算。旧报告的 media_voice 是「18 条候选里挑 12 条」的快照，
    # 而 tier_of 修好后机构账号 0→172，媒体侧实际 179 条。不重算的话，「媒体侧发布」
    # 会永远停在 2 条，账号显示就白做了。
    # core（事件专名）现在存进 e["core"]；老报告没有这个键时退回旧快照，不抛错。
    core_words = e.get("core") or []
    if core_words:
        media_items = [p for p in posts
                       if p["source_class"] == "官媒" or tier_of(p) == "机构账号"]

        def _is_core(p):
            t = (p["content"] or "")[:60]     # 只看开头，理由见 build()
            return any(k in t for k in core_words)

        m_core = [p for p in media_items if _is_core(p)]
        m_side = [p for p in media_items if not _is_core(p)]
        mv = cluster_media(m_core)
        prof["media_voice"] = mv
        prof["media_sum"] = {"posts": len(m_core), "pieces": len(mv),
                             "accts": len({(p["nickname"] or "") for p in m_core}),
                             "related": len(m_side)}
        prof["media_related"] = {
            "n": len(m_side),
            "items": [{"source": MEDIA.get(p["source_id"], PLATFORM.get(p["platform"], "")),
                       "date": (p["published_at"] or "")[:10],
                       "text": (p["content"] or "")[:80]} for p in m_side[:6]],
        }
    return prof


def _content_key(t):
    """内容归簇键：去掉标点空白后取前 28 字。

    通稿在各号之间只差 #话题标签#、导语顺序和十几个字，前 28 字足以对齐；
    取太长会把「同一篇稿的不同截取」拆成两簇，取太短会把不同天的进展混一簇。
    """
    t = re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]", "", t or "")
    return t[:28]


def cluster_media(items, limit=200):
    """把媒体侧帖子按独立稿归簇，每簇出一张卡。

    tier_of 修好后机构账号从 0 → 172，若不归簇，「媒体侧发布」卡会从 2 条暴涨到 152 条，
    且 152 条里只有 97 篇独立稿 —— 一稿多号被当成多篇独立报道，是明显夸大的口径。
    簇内保留首发时间、扩散号数、号名列表，读者要判断的是「谁在发、扩散多广」。
    """
    groups = {}
    for p in items:
        groups.setdefault(_content_key(p["content"]), []).append(p)
    out = []
    for grp in groups.values():
        # 簇内最早那条当代表稿；同时间按热度取高的
        grp.sort(key=lambda p: (p["published_at"] or "", -heat(p)))
        lead = grp[0]
        names = []
        for p in grp:
            n = (p["nickname"] or "").strip()
            if n and n not in names:
                names.append(n)
        out.append({
            "source": MEDIA.get(lead["source_id"], PLATFORM.get(lead["platform"], "")),
            "date": (lead["published_at"] or "")[:10],
            "text": (lead["content"] or "")[:120],
            "n_post": len(grp),          # 该稿被发了几条
            "n_acct": len(names),        # 几个号发过
            # 号名优先给推断出的机构名，拿不到就退回脱敏名；n_infer 告诉前端有几个是推断的
            "accts": [real_nick(n) for n in names[:8]],
            "masks": names[:8],          # 对应的原始脱敏名，供前端标「推断」时对照
            "n_infer": sum(1 for n in names[:8] if is_inferred(n)),
            "heat": sum(heat(p) for p in grp),
        })
    # 扩散广的、热度高的排前面：读者先看「铺得最开的那条」
    out.sort(key=lambda x: (-x["n_acct"], -x["n_post"], -x["heat"]))
    return out[:limit]


def build(conn, must, any_words, place, exclude, topics, d1, d2, gov_keys=None,
          name=None, core_words=None):
    posts = fetch_posts(conn, must, any_words, place, exclude, d1, d2)
    warm_acct_cache(posts)      # 机构号按账号聚合判定，必须先于任何 tier_of 调用
    comments = fetch_comments(conn, [p["id"] for p in posts])
    cmt_by_post = defaultdict(list)
    for c in comments:
        cmt_by_post[c["post_id"]].append(c)

    by_day = defaultdict(int)
    cmt_day = defaultdict(int)
    for p in posts:
        d = (p["published_at"] or "")[:10]
        if d:
            by_day[d] += 1
    for c in comments:
        d = (c["published_at"] or "")[:10]
        if d:
            cmt_day[d] += 1

    tiers = defaultdict(list)
    for p in posts:
        tiers[tier_of(p)].append(p)

    # 子话题分簇
    topic_out = []
    assigned = set()
    for tname, kws in topics.items():
        sub = [p for p in posts if any(k in (p["content"] or "") for k in kws)]
        for p in sub:
            assigned.add(p["id"])
        subc = [c for p in sub for c in cmt_by_post.get(p["id"], [])]
        topic_out.append({
            "topic": tname, "keywords": kws, "posts": len(sub), "comments": len(subc),
            "heat": sum(heat(p) for p in sub),
            "daily": {d: sum(1 for p in sub if (p["published_at"] or "").startswith(d)) for d in sorted(by_day)},
            "sentiment": senti_of(subc or sub),
            "top": [{"platform": PLATFORM.get(p["platform"], MEDIA.get(p["source_id"], p["source_id"] or "")),
                     "text": (p["content"] or "")[:90], "heat": heat(p), "date": (p["published_at"] or "")[:10]}
                    for p in pick(sub, 3)],
            "top_comments": [{"text": c["content"][:70], "like": c["liked_count"] or 0, "s": c["s"]}
                             for c in sorted(subc, key=lambda x: -(x["liked_count"] or 0))[:4]],
        })
    rest = [p for p in posts if p["id"] not in assigned]

    cpos = [c for c in comments if c["s"] == "pos"]
    cneg = [c for c in comments if c["s"] == "neg"]
    demand_words = Counter()
    demand_samples = []
    for c in cneg:
        t = c["content"]
        if any(k in t for k in ("应该", "希望", "建议", "为什么", "怎么", "能不能", "到底", "必须", "负责", "管理")):
            demand_words.update(words(t))
            if len(demand_samples) < 6:
                demand_samples.append({"text": t[:70], "like": c["liked_count"] or 0})

    # 媒体侧：官媒与机构账号的全部内容。带专名的算直接报道，其余是同期同类议题
    core_words = core_words or []
    media_items = [p for p in posts if p["source_class"] == "官媒" or tier_of(p) == "机构账号"]

    def is_core(p):
        if not core_words:
            return True
        # 只看开头：转载稿常在正文后段带一大串地名，全文匹配会把无关稿吸成直接报道
        t = (p["content"] or "")[:60]
        return any(k in t for k in core_words)

    media_core = [p for p in media_items if is_core(p)]
    media_side = [p for p in media_items if not is_core(p)]

    # 2026-12-16：媒体侧按「独立稿」计数，不再按帖子条数。
    # tier_of 修好后机构账号从 0 → 172，媒体侧候选 2 → 179 条，但其中大量是同一篇
    # 通稿被多家号转载（实测 152 条直接报道只对应 97 篇独立稿，最大一簇 9 个号发同一段）。
    # 直接把 152 条铺成卡片，「媒体侧发布」会变成流水账，也夸大了独立报道量。
    # 这里归簇后每簇出一张卡，同时保留 n_acct 表示扩散号数。
    media_voice = cluster_media(media_core)

    phases = split_phases(by_day)
    blast = next((x for x in phases if x["phase"] == "爆发"), None)
    gov_blast = None
    if blast and os.path.exists(GOV_DB):
        try:
            c2 = sqlite3.connect(GOV_DB)
            gov_blast = c2.execute("SELECT COUNT(*) FROM gov_post WHERE publish_date BETWEEN ? AND ?",
                                   (blast["start"], blast["end"])).fetchone()[0]
            c2.close()
        except Exception:
            gov_blast = None

    # 普通用户名下其实混着大量媒体稿搬运，用文内标记估一下比例
    relay_mark = ("媒体原创", "记者", "新华社", "央视", "人民网", "中新网", "据新华社")
    relay_n = sum(1 for p in posts if tier_of(p) == "普通用户"
                  and any(k in (p["content"] or "") for k in relay_mark))

    prof = {
        # core 也存进来：出页时 attach_lists 要用它重算媒体侧，否则只能沿用旧快照
        "event": {"name": name or must, "must": must, "any": any_words, "place": place,
                  "exclude": exclude, "core": core_words, "window": [d1, d2],
                  "posts": len(posts), "comments": len(comments), "heat": sum(heat(p) for p in posts),
                  "claim_comments": sum((p["comment_count"] or 0) for p in posts),
                  "relay": relay_n,
                  "unclustered": len(rest)},
        "phases": phases,
        "gov_blast": gov_blast,
        "daily": [{"date": d, "posts": by_day[d], "comments": cmt_day.get(d, 0)} for d in sorted(by_day)],
        "topics": topic_out,
        "tiers": {k: {"n": len(v),
                      "top": [{"platform": PLATFORM.get(p["platform"], MEDIA.get(p["source_id"], p["source_id"] or "")),
                               "author": p["nickname"], "text": (p["content"] or "")[:80],
                               "date": (p["published_at"] or "")[:10], "heat": heat(p)} for p in pick(v, 2)]}
                  for k, v in tiers.items()},
        "gov_voice": fetch_gov(gov_keys or ([must] + any_words), d1, d2),
        "gov_range": gov_range(d1, d2),
        "media_voice": media_voice,
        "media_sum": {"posts": len(media_core), "pieces": len(media_voice),
                      "accts": len({(p["nickname"] or "") for p in media_core}),
                      "related": len(media_side)},
        "media_related": {"n": len(media_side),
                          "items": [{"source": MEDIA.get(p["source_id"], PLATFORM.get(p["platform"], "")),
                                     "date": (p["published_at"] or "")[:10],
                                     "text": (p["content"] or "")[:80]} for p in media_side[:6]]},
        "comment_sentiment": senti_of(comments),
        "comment_top_words": Counter(w for c in comments for w in words(c["content"])).most_common(20),
        "demand_words": demand_words.most_common(10),
        "comment_samples": {
            "pos": [{"text": c["content"][:70], "like": c["liked_count"] or 0}
                    for c in sorted(cpos, key=lambda x: -(x["liked_count"] or 0))[:4]],
            "neg": [{"text": c["content"][:70], "like": c["liked_count"] or 0}
                    for c in sorted(cneg, key=lambda x: -(x["liked_count"] or 0))[:4]],
            "demand": demand_samples,
        },
        "top_posts": [{"platform": PLATFORM.get(p["platform"], MEDIA.get(p["source_id"], "")),
                       "author": p["nickname"], "text": (p["content"] or "")[:90],
                       "heat": heat(p), "date": (p["published_at"] or "")[:10]} for p in pick(posts, 5)],
    }
    return attach_lists(prof, conn, posts, comments)


def render(prof):
    e = prof["event"]
    L = []
    A = L.append
    A(f"# {e['name']} 事件画像")
    A("")
    A(f"观察窗口 {e['window'][0]} 至 {e['window'][1]}，{e['posts']} 条内容、{e['comments']} 条评论。")
    A("")
    A("## 传播阶段")
    A("")
    for p in prof["phases"]:
        A(f"- **{p['phase']}**（{p['start']} 至 {p['end']}）：{p['volume']} 条")
    A("")
    A("## 每日声量")
    A("")
    A("| 日期 | 内容 | 评论 | 形态 |")
    A("| --- | --- | --- | --- |")
    mx = max([d["posts"] for d in prof["daily"]] or [1])
    for d in prof["daily"]:
        A(f"| {d['date']} | {d['posts']} | {d['comments']} | {'■' * max(1, round(d['posts'] / mx * 12))} |")
    A("")
    if prof["topics"]:
        A("## 子话题分簇")
        A("")
        for t in prof["topics"]:
            A(f"### {t['topic']}（{t['posts']} 条 / {t['comments']} 条评论）")
            A("")
            for x in t["top"]:
                A(f"- {x['date']} [{x['platform']}] 热度 {x['heat']}：{x['text']}")
            if t["top_comments"]:
                A("")
                A("评论：")
                for c in t["top_comments"][:2]:
                    A(f"- {c['text']}")
            A("")
        if e["unclustered"]:
            A(f"未归簇内容 {e['unclustered']} 条，未计入以上子话题。")
            A("")
    A("## 信源结构")
    A("")
    tot = e["posts"] or 1
    for k, v in sorted(prof["tiers"].items(), key=lambda x: -x[1]["n"]):
        A(f"- {k}：{v['n']} 条（{v['n'] / tot * 100:.1f}%）")
    claim = e.get("claim_comments") or 0
    got = e["comments"] or 0
    if claim:
        A("")
        A(f"帖面声称评论 {claim} 条，实际入库并参与分析 {got} 条（{got / claim * 100:.1f}%）。"
          f"下面所有情绪、诉求、代表评论只代表这 {got} 条样本。")
    if e.get("relay"):
        A("")
        A(f"另有 {e['relay']} 条记在普通用户名下，但正文带记者、通讯社或「媒体原创」标记，"
          f"是媒体稿的搬运，不是网民自发表达。判断「谁在说」时要从普通用户数里扣掉这部分。")
    A("")
    A("## 政务侧怎么说")
    A("")
    if prof["gov_voice"]:
        for g in prof["gov_voice"]:
            A(f"- {g['date']} [{g['channel']}] **{g['title']}**")
            A(f"  {g['text']}")
    else:
        A("窗口内市政府门户没有与事件相关的发布。")
    A("")
    A("## 媒体侧怎么说")
    A("")
    ms = prof.get("media_sum") or {}
    if prof["media_voice"]:
        if ms.get("pieces"):
            A(f"媒体与机构账号共 {ms['pieces']} 篇独立稿，来自 {ms['accts']} 个账号"
              f"（入库 {ms['posts']} 条，同稿多号会重复计）。")
            A("")
        for m in prof["media_voice"][:8]:
            tag = f"（{m['n_acct']} 个号转发）" if (m.get("n_acct") or 1) > 1 else ""
            A(f"- {m['date']} [{m['source']}] {m['text']}{tag}")
            if (m.get("n_acct") or 1) > 1:
                A(f"  转发：{'、'.join(m.get('accts') or [])}")
    else:
        A("窗口内没有媒体或机构账号发文直接提到这件事。")
    rel = prof.get("media_related") or {}
    if rel.get("n"):
        A("")
        A(f"另有 {rel['n']} 条官媒或机构账号的内容谈到同类议题，但没有点名本事件：")
        for m in rel["items"]:
            A(f"- {m['date']} [{m['source']}] {m['text']}")
    A("")
    A("## 公众情绪")
    A("")
    s = prof["comment_sentiment"]
    tt = sum(s[k] for k in ("pos", "neu", "neg")) or 1
    A(f"正 {s['pos']}（{s['pos'] / tt * 100:.1f}%）／中 {s['neu']}（{s['neu'] / tt * 100:.1f}%）／负 {s['neg']}（{s['neg'] / tt * 100:.1f}%）")
    A("")
    A("## 评论高频词")
    A("")
    A("、".join(f"{w}({n})" for w, n in prof["comment_top_words"][:15]))
    A("")
    A("## 诉求与争议")
    A("")
    if prof["demand_words"]:
        A("负向评论里的集中点：" + "、".join(f"{w}({n})" for w, n in prof["demand_words"]))
        A("")
    for d in prof["comment_samples"]["demand"]:
        A(f"> {d['text']}")
    if not prof["comment_samples"]["demand"]:
        A("窗口内没有形成集中的诉求表达。")
    A("")
    A("## 代表评论")
    A("")
    A("正面：")
    for c in prof["comment_samples"]["pos"][:3]:
        A(f"- {c['text']}")
    A("")
    A("负面：")
    for c in prof["comment_samples"]["neg"][:3]:
        A(f"- {c['text']}")
    A("")
    A("## 热度前五")
    A("")
    for t in prof["top_posts"]:
        A(f"- {t['date']} [{t['platform']}] 热度 {t['heat']}：{t['text']}")
    A("")
    A("---")
    A("")
    A("数据来源为公开平台内容与评论聚合，只反映讨论热度，不代表事实认定。")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--must", required=True)
    ap.add_argument("--any", default="")
    ap.add_argument("--place", default="")
    ap.add_argument("--exclude", default="")
    ap.add_argument("--topics", default="")
    ap.add_argument("--from", dest="d1", required=True)
    ap.add_argument("--to", dest="d2", required=True)
    ap.add_argument("--tag", default="")
    ap.add_argument("--gov-any", default="", help="政务口径关键词，逗号分隔；留空则用 must 加全部子话题词")
    ap.add_argument("--name", default="", help="报告标题用的事件名，留空用 must")
    ap.add_argument("--core", default="", help="事件专名（地点、单位），媒体侧据此区分直接报道与同类议题")
    args = ap.parse_args()
    core_words = [w.strip() for w in args.core.split(",") if w.strip()]

    any_words = [w.strip() for w in args.any.split(",") if w.strip()]
    exclude = [w.strip() for w in args.exclude.split(",") if w.strip()]
    topics = {}
    for seg in args.topics.split(";"):
        if ":" in seg:
            name, kws = seg.split(":", 1)
            ks = [k.strip() for k in kws.split(",") if k.strip()]
            if name.strip() and ks:
                topics[name.strip()] = ks

    gov_keys = [w.strip() for w in args.gov_any.split(",") if w.strip()]
    if not gov_keys:
        gov_keys = [args.must] + any_words

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    prof = build(conn, args.must, any_words, args.place, exclude, topics, args.d1, args.d2, gov_keys,
                 name=args.name or None, core_words=core_words)
    conn.close()

    os.makedirs(OUT, exist_ok=True)
    tag = args.tag or f"{args.must}-{datetime.now().strftime('%m%d')}"
    with open(os.path.join(OUT, f"{tag}.md"), "w", encoding="utf-8") as f:
        f.write(render(prof))
    with open(os.path.join(OUT, f"{tag}.json"), "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)

    e = prof["event"]
    print(f"[ok] {e['name']}: 内容 {e['posts']} 评论 {e['comments']} 未归簇 {e['unclustered']}")
    print(f"[ok] 阶段 {len(prof['phases'])} 段 / 子话题 {len(prof['topics'])} 簇 / 信源 {len(prof['tiers'])} 类")
    print(f"[ok] {os.path.join(OUT, tag + '.md')}")


if __name__ == "__main__":
    main()