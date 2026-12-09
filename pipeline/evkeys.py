# -*- coding: utf-8 -*-
"""事件身份键（2026-12-09 第一步：只写不判）。

背景：现有归组只有「名称相似度 + 共享专名 + 时间接近」三样代理证据，气象预警、
停水通告、事故、纠纷这几类事件的身份根本不在名字里，导致同名不同场被并、异名
同场被拆（详见 docs 与 12-09 的实测：#244 两场大风并成一场、#156 与 #416 同一
起火却分成两条）。

本模块只做一件事：把模型在归组时给出的类型与身份要素拼成一个可索引的字符串，
写进 events.ev_key。**判定逻辑一律不读它**（第一阶段），等灰度统计出「按 key 会
并/会拆多少」再切换。

键格式（各类型都按「最能唯一定位这件事」的字段拼，用 | 分隔）：
  weather  属地层级|灾种|过程首日    太原市|大风+寒潮|2026-11-20
  accident 区县|地点名|日           迎泽区|豪生国际公寓|2026-11-08
  notice   发文单位|事项|生效日     太原供水|停水|2026-12-10
  dispute  责任主体|事由            北京升运建筑公司|欠薪
  topic    slug                     taiyuan-snow-2026
  other    无（不建键，仍走旧逻辑）

weather 的发布台取「层级」而不是台站名：2026-12-09 实测，9 条气象事件里 5 条内部
台站跨层级（#244 一条事件里 11 个台站，含古交/阳曲/娄烦等区县台与交城/吕梁等外地
转发），按台站名建键会被转发帖撕成十几个键。中央台与外地台不建键——它们发的是全国
或外省预报，'中央|大风|某日' 会把当天全国的天气并成一件。

merge_policy 与 ev_type 分开存，因为「是不是同一件事」和「要不要跨期归并」不是
同一个问题：话题有身份（slug 稳定）但跨期只追加不换身份；汇总性事件（"多起火灾"）
两者都没有。
"""
from __future__ import annotations

import json
import re

EV_TYPES = ("weather", "accident", "notice", "dispute", "topic", "other")
MERGE_POLICIES = ("identity", "append", "none")

DISTRICTS = ("小店区", "迎泽区", "杏花岭区", "尖草坪区", "万柏林区", "晋源区",
             "清徐县", "阳曲县", "娄烦县", "古交市")

# 模型给的 ev_type 可能是中文，统一映射
_TYPE_ALIAS = {
    "气象": "weather", "气象预警": "weather", "预警": "weather", "weather": "weather",
    "事故": "accident", "accident": "accident",
    "通告": "notice", "周期通告": "notice", "通知": "notice", "notice": "notice",
    "纠纷": "dispute", "维权": "dispute", "dispute": "dispute",
    "话题": "topic", "景观": "topic", "topic": "topic",
    "其他": "other", "other": "other", "": "other",
}


def _clean(s, n: int = 40) -> str:
    """去掉会破坏键结构的分隔符与空白，截断。"""
    s = re.sub(r"[|\s]+", "", str(s or ""))
    s = s.replace("（", "(").replace("）", ")").strip("()")
    return s[:n]


def norm_type(v) -> str:
    t = str(v or "").strip().lower()
    if t in _TYPE_ALIAS:
        return _TYPE_ALIAS[t]
    # 中文里带修饰的（"气象预警类"）按包含判断
    for k, out in _TYPE_ALIAS.items():
        if k and k in t:
            return out
    return "other"


def norm_issuer(s) -> str:
    """发布台归到层级，只保留太原市 / 山西省两级；中央、外地返回空（不建键）。"""
    s = str(s or "")
    if not s:
        return ""
    if "中央" in s or "国家气象" in s:
        return ""
    if any(c in s for c in ("小店", "迎泽", "杏花岭", "尖草坪", "万柏林", "晋源",
                            "清徐", "阳曲", "娄烦", "古交")) or "太原" in s:
        return "太原市"
    if "山西" in s:
        return "山西省"
    return ""


def norm_place(*texts) -> str | None:
    """抽区县枚举。只认太原市辖的十个区县市，认不出返回 None。

    不用「太原」凑数——市级通稿写「全市」时区县就是空的，硬填会让所有市级事件
    共享同一个 ev_place，筛选时全挤在一起。
    """
    blob = " ".join(str(t or "") for t in texts)
    for d in DISTRICTS:
        if d in blob:
            return d
    return None


def _date(s, fallback: str | None) -> str | None:
    m = re.search(r"(20\d\d)[-/.年](\d{1,2})[-/.月](\d{1,2})", str(s or ""))
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return fallback


def _norm_date_fallback(day) -> str | None:
    m = re.match(r"(20\d\d)-(\d{2})-(\d{2})", str(day or ""))
    return m.group(0) if m else None


def build(ev: dict, day: str | None = None) -> dict:
    """从一个事件对象算出身份字段。返回可直接 UPDATE/INSERT 的五个值。

    缺要素就不建键（ev_key=None），绝不拿「太原」「全市」这类兜底值凑——错误的键
    比没有键更糟：它会让两件不相干的事被判成同一件，且看不出来。
    """
    ev = ev or {}
    parts = ev.get("key_parts")
    if not isinstance(parts, dict):
        parts = {}
    et = norm_type(ev.get("ev_type") or ev.get("type"))
    d = _date(parts.get("date"), _norm_date_fallback(day))
    issuer = _clean(parts.get("issuer"), 24)
    subject = _clean(parts.get("subject"), 30)
    place_txt = _clean(parts.get("place") or ev.get("place"), 30)
    ev_place = norm_place(parts.get("place"), ev.get("place"), ev.get("name"), ev.get("summary"))
    key = None

    if et == "weather":
        types = [t for t in re.split(r"[,，、/+ ]+", str(parts.get("types") or "")) if t]
        types = sorted({_clean(t, 8) for t in types if _clean(t, 8)})
        issuer = norm_issuer(issuer)
        if issuer and types and d:
            key = f"{issuer}|{'+'.join(types)}|{d}"
    elif et == "accident":
        # 区县已经在第一段，地点名里的区县前缀要剥掉，否则 key 变成
        # 「小店区|小店区亲贤北街金屋大厦」，同一栋楼换个写法就对不上。
        nm = place_txt or subject
        if ev_place:
            nm = nm.replace(ev_place, "").lstrip("市区县")
        if ev_place and nm and d:
            key = f"{ev_place}|{nm}|{d}"
    elif et == "notice":
        matter = _clean(parts.get("subject") or parts.get("matter"), 24)
        if issuer and matter and d:
            key = f"{issuer}|{matter}|{d}"
    elif et == "dispute":
        if subject:
            matter = _clean(parts.get("matter") or parts.get("types"), 20)
            key = f"{subject}|{matter}" if matter else None
    elif et == "topic":
        slug = re.sub(r"[^a-z0-9\-]+", "", str(parts.get("slug") or "").lower())[:48]
        key = slug or None

    if et == "topic":
        policy = "append"
    elif key:
        policy = "identity"
    else:
        policy = None            # 没键就不表态，仍走旧逻辑

    return {
        "ev_type": et,
        "ev_key": key[:160] if key else None,
        "ev_place": ev_place,
        "ev_key_parts": json.dumps(parts, ensure_ascii=False)[:600] if parts else None,
        "merge_policy": policy,
    }