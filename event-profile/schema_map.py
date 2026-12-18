# -*- coding: utf-8 -*-
"""把 v4 报告（event_profile_v4.py 产物）适配成 template.html 认的旧结构。

为什么需要这一层
----------------
系统里有两套报告 schema，模板只认旧的：

    旧 reports/<case>.json   event / phases / gov_blast / daily / topics / tiers
                             / gov_voice / gov_range / media_voice / media_sum
    v4 reports/<case>-v4.json case / event / daily / hourly / tracks / lifecycle
                             / topics / gov / sentiment / demand / verdicts

template.html 实际读 8 个顶层键（实测统计）：
    daily(14) event(13) topics(11) media_voice(4) phases(3) gov_voice(3)
    media_sum(2) tiers(1)

映射关系（不是猜测，逐字段核对过）：
    phases       ← lifecycle.phases     name/start/end/posts → phase/start/end/volume
    tiers        ← 由 ep.attach_lists 现算（v4 没有这个字段，但 posts 表有 p.tier）
    gov_voice    ← gov                  v4 的 gov 条目字段兼容，多一层容错
    media_voice  ← tracks.media.items   推文级（一稿一卡），与旧结构一致
    media_sum    ← tracks.media 现算    posts/pieces/accounts/related
    topics       ← topics（v4 多为空）  空就让它空，模板会显示「未归入子话题」
    daily/event  ← 直接复用（字段同名同义）

关键点：**不要伪造 eid**。映射只做结构转换，v4 报告的成员帖是 event_posts 台账
的真实集合，attach_lists 重查时以 eid 为准（有 eid 用 event_posts，否则退关键词）。
"""
from __future__ import annotations

import json
import os
import sqlite3

import event_profile as ep


def _phase_rows(v4: dict) -> list[dict]:
    """lifecycle.phases → phases（模板要 phase/volume，v4 是 name/posts）。"""
    phs = ((v4.get("lifecycle") or {}).get("phases")) or []
    out = []
    for p in phs:
        out.append({
            "phase": p.get("name") or p.get("phase") or "",
            "start": p.get("start") or "",
            "end": p.get("end") or "",
            "volume": int(p.get("posts") or p.get("volume") or 0),
        })
    return out


def _gov_voice(v4: dict) -> list[dict]:
    """v4.gov → gov_voice。模板用 date/channel/title/text 四个字段。"""
    out = []
    for g in (v4.get("gov") or []):
        if not isinstance(g, dict):
            continue
        out.append({
            "date": g.get("date") or "",
            "channel": g.get("channel") or g.get("source") or "政务发布",
            "title": g.get("title") or "",
            "text": g.get("text") or g.get("summary") or "",
        })
    return out


def _media(v4: dict) -> tuple[list[dict], dict]:
    """tracks.media → (media_voice, media_sum)。

    v4 的 media.items 已经是去重后的独立稿（cluster_media 的产物），
    一篇稿一条，与旧 media_voice 的语义一致，直接搬运即可。
    """
    tr = (v4.get("tracks") or {}).get("media") or {}
    items = tr.get("items") or []
    voice = []
    for m in items:
        voice.append({
            "source": m.get("author") or m.get("platform") or "",
            "date": m.get("date") or "",
            "text": (m.get("text") or m.get("title") or ""),
        })
    accts = {(m.get("author") or "") for m in items if m.get("author")}
    summ = {
        "posts": int(tr.get("n") or len(items)),
        "pieces": len(items),
        "accts": len(accts),
        "related": 0,
    }
    return voice, summ


def adapt(v4: dict, conn: sqlite3.Connection, eid: int | None = None) -> dict:
    """v4 报告 → 模板可渲染的结构。返回新 dict，不改原对象。"""
    prof = {
        "event": dict(v4.get("event") or {}),
        "daily": list(v4.get("daily") or []),
        "phases": _phase_rows(v4),
        "topics": [
            # 旧结构模板要 topic/keywords/posts/comments/heat/daily/top/top_comments
            {
                "topic": t.get("topic") or t.get("name") or "未命名",
                "keywords": t.get("keywords") or [],
                "posts": int(t.get("posts") or 0),
                "comments": int(t.get("comments") or 0),
                "heat": int(t.get("heat") or 0),
                "daily": t.get("daily") or {},
                "top": t.get("top") or [],
                "top_comments": t.get("top_comments") or [],
            }
            for t in (v4.get("topics") or []) if isinstance(t, dict)
        ],
        "tiers": {},                     # attach_lists 会现算
        "gov_voice": _gov_voice(v4),
        "gov_range": [],
        "gov_blast": {},
        # v4 的 sentiment 就是模板的 comment_sentiment（字段同名不同，别漏）
        "comment_sentiment": {
            "pos": int((v4.get("sentiment") or {}).get("pos") or 0),
            "neu": int((v4.get("sentiment") or {}).get("neu") or 0),
            "neg": int((v4.get("sentiment") or {}).get("neg") or 0),
        },
    }
    prof["media_voice"], prof["media_sum"] = _media(v4)

    # 忠告级判定（v4 的精华）单独放一处，模板不认识但报告页/MD 用得到
    prof["_verdicts"] = v4.get("verdicts") or []
    prof["_schema"] = "v4"

    # 关键：成员帖必须按 eid 走 event_posts 台账，别让 attach_lists 用 must/any 关键词重捞。
    # 关键词重捞会串味（同一段词捞到别的事）也会漏（成员帖不带关键词），
    # 而 event_posts 是事件归组时已认定的集合，与日报同一口径。
    posts = None
    if eid:
        import event_profile_v4 as v4eng
        w = prof["event"].get("window") or ["", ""]
        posts = v4eng.fetch_posts_by_eid(eid, w[0], w[1] if len(w) > 1 else "")
        if not posts:
            posts = None          # 台账成员为空时退回关键词，至少不空页
        else:
            ep.warm_acct_cache(posts)
    ep.attach_lists(prof, conn, posts=posts)

    # attach_lists 之后才有评论明细，sentiment 以实查为准（v4 快照可能早于最新评论）
    cm = prof.get("comments_all") or []
    if cm:
        c = {"pos": 0, "neu": 0, "neg": 0}
        for x in cm:
            s = x.get("s") or ""
            if s in c:
                c[s] += 1
        if sum(c.values()):
            prof["comment_sentiment"] = c

    # 代表性评论样本（模板 comment_samples.pos/neg 各取 2 条）
    samples = {"pos": [], "neg": []}
    for x in sorted(cm, key=lambda z: -(z.get("like") or 0)):
        s = x.get("s")
        if s in samples and len(samples[s]) < 6:
            samples[s].append({"text": x.get("text") or "", "like": int(x.get("like") or 0),
                               "platform": x.get("platform") or ""})
    prof["comment_samples"] = samples
    prof.setdefault("top_posts", [])
    return prof


def load(case: str, report_path: str, conn: sqlite3.Connection,
         eid: int | None = None) -> dict:
    """按文件路径加载并适配。v4 走映射，旧 schema 原样返回。"""
    with open(report_path, encoding="utf-8") as f:
        d = json.load(f)
    if "-v4" in os.path.basename(report_path):
        return adapt(d, conn, eid=eid)
    # 旧 schema：仍要补全量清单
    ep.attach_lists(d, conn)
    d["_schema"] = "legacy"
    return d
