# -*- coding: utf-8 -*-
"""事件级追踪词：把「某个具体事件」临时加进采集订阅。

背景：采集器是关键词订阅式的，事件是事后从流里捞出来的。一场火从苗头到长尾
十来天，如果它的专名（豪生公寓、柳巷）不在订阅词里，那几天的内容就永久缺失，
事后只能做抽样的画像。这个模块让「事件」本身成为一个临时主题。

数据源 config/event_watch.yaml，与词库真源（word_sources.yaml）分开：
  - word_sources.yaml 是长期词库，改动要跑 sync，影响所有主题；
  - event_watch.yaml 是短期追踪，到期自动失效，不参与词库同步。

三种词，各管一件事：

  keywords   平台上真实存在的连续串。既拿去搜，也单独作命中证据。
             例：太原豪生公寓、柳巷火灾
  pairs      组合：必须同时出现在同一篇里才算命中。用来描述「写法不固定」
             的事件——火可能叫公寓火灾，也可能叫起火、着火。
             例：[迎泽, 公寓火灾]
  搜索侧因此会比关键词多出去一些：单个成分（如「公寓火灾」）单独搜会拉回
  外地同类事件，但组合判定会把它们剪掉。这是有意为之——漏采补不回来，
  多采的能剪掉。

产出结构与 config/themes.yaml 的 theme 一致，采集入口直接接上即可。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WATCH_PATH = ROOT / "config" / "event_watch.yaml"


def load_raw(path: Path | None = None) -> dict:
    p = path or WATCH_PATH
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def active_watch(today: str | None = None, path: Path | None = None) -> list[dict]:
    """返回今天仍然有效的追踪事件（未过期且 enabled）。"""
    cfg = load_raw(path)
    d0 = today or date.today().isoformat()
    out = []
    for ev in cfg.get("events") or []:
        if not isinstance(ev, dict):
            continue
        if ev.get("enabled") is False:
            continue
        until = str(ev.get("until") or "").strip()
        if until and until < d0:
            continue
        kws = [str(w).strip() for w in (ev.get("keywords") or []) if str(w).strip()]
        pairs = [[str(x).strip() for x in p if str(x).strip()]
                 for p in (ev.get("pairs") or []) if isinstance(p, (list, tuple))]
        pairs = [p for p in pairs if len(p) >= 2]
        if not kws and not pairs:
            continue
        out.append({**ev, "keywords": kws, "pairs": pairs})
    return out


def _bare(words, qualifier="太原"):
    """剥掉开头的属地前缀：搜索用「太原豪生公寓」，正文只会写「豪生公寓火灾」，
    剪枝按连续子串匹配，必须拿裸词去判。"""
    out = []
    for w in words:
        w = str(w).strip()
        out.append(w[len(qualifier):] if qualifier and w.startswith(qualifier)
                   and len(w) > len(qualifier) else w)
    return out


def _qualify(word, qualifier="太原"):
    """反过来：判定用的裸词要拿去搜，得把属地加回去，否则搜出全国同名词。"""
    w = str(word).strip()
    if qualifier and w and not w.startswith(qualifier):
        return qualifier + w
    return w


def match_terms(ev) -> list[str]:
    """判定词。单个词是裸串；组合词用空格连接，表示「同帖全中」。

    组合词不套属地：正文常只写「迎泽区一公寓着火」，没有「太原」二字。
    """
    terms = list(_bare(ev.get("keywords") or []))
    for p in ev.get("pairs") or []:
        parts = [str(x).strip() for x in p if str(x).strip()]
        if len(parts) >= 2:
            terms.append(" ".join(parts))
    return terms


# 泛动词不进搜索池：搜「太原着火」几乎等于把全城火灾流拉一遍，
# 抓取量和风控成本都不划算。它们只在判定侧当条件用（要跟地名同帖才成立）。
GENERIC = {"着火", "起火", "失火", "冒烟", "火灾", "事故"}


def search_words(ev) -> list[str]:
    """搜索词。组合词拆成单个成分分别搜，再补上组合串本身。

    拆开搜是必须的：平台搜索按整串匹配，「迎泽 公寓火灾」这种带空格的组合
    召回很不稳定，而「公寓火灾」能搜到、正文里带不带「迎泽」交给判定去管。
    泛动词（着火、起火）不单独搜，只在判定侧用。
    """
    out = [str(w).strip() for w in (ev.get("keywords") or []) if str(w).strip()]
    for p in ev.get("pairs") or []:
        parts = [str(x).strip() for x in p if str(x).strip()]
        if len(parts) < 2:
            continue
        for x in parts:
            if x in GENERIC:
                continue
            out.append(_qualify(x))
    seen, uniq = set(), []
    for w in out:
        if w and w not in seen:
            seen.add(w)
            uniq.append(w)
    return uniq


def hits(body: str, terms) -> bool:
    """判定：任一词条命中即算。含空格的词条要求每个成分都出现（不分先后）。"""
    b = (body or "").lower()
    if not b:
        return False
    for t in terms or []:
        parts = [p.lower() for p in str(t).split() if p]
        if parts and all(p in b for p in parts):
            return True
    return False


def as_themes(today: str | None = None, path: Path | None = None) -> list[dict]:
    """转成 themes 结构，供 crawl_incremental / crawl_full 直接接在常规主题前面。

    heat_min 设 0：事件追踪不该被热度门槛挡掉，冷帖也要。
    no_qualify 默认 True：追踪词本身就是可搜的完整串，再套属地前缀会搜不到。
    """
    cfg = load_raw(path)
    default_pf = list((cfg.get("settings") or {}).get("default_platforms")
                      or ["wb", "xhs", "dy", "tt"])
    out = []
    for ev in active_watch(today, path):
        pf = list(ev.get("platforms") or default_pf)
        tid = "ev-%s" % (ev.get("case") or ev.get("name") or "event")
        out.append({
            "id": tid,
            "theme_id": tid,
            "name": "事件追踪·%s" % (ev.get("name") or ev.get("case") or ""),
            "keywords": search_words(ev),
            "match_terms": match_terms(ev),
            "platforms": pf,
            "proxy": False,
            "heat_min": 0,
            "no_qualify": bool(ev.get("no_qualify", True)),
            "until": ev.get("until"),
            "event_watch": True,
        })
    return out


if __name__ == "__main__":
    ts = as_themes()
    if not ts:
        print("当前没有生效的事件追踪词。")
    for t in ts:
        print("%s | 到 %s" % (t["name"], t["until"]))
        print("   搜 %d 词：%s" % (len(t["keywords"]), "、".join(t["keywords"])))
        print("   判 %d 条：%s" % (len(t["match_terms"]),
                                 " / ".join(t["match_terms"])))