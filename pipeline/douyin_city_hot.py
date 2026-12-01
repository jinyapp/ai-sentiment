# -*- coding: utf-8 -*-
"""抖音全国热搜采集 + 太原/山西过滤（2026-xx 接入，运维笔记 #xx）。

背景（与微博同城热搜的关键差异，实测 2026-xx）:
  抖音热搜接口（移动端 aweme.snssdk.com / Web 端 www.douyin.com）**不接受城市参数**，
  city_name/city_code/city_id/lnglat 全部被忽略，固定返回全国榜（城市由服务端按
  IP/GPS 判定，无显式坐标端点；「抖音同城热榜」真实数据在创作者中心/热点宝，响应
  gsvmp 加密，无法直接 API 调取——见运维笔记 #xx）。
  → 故采用「稳健桥接」方案（用户确认）:
    ① 把微博太原同城热搜话题词投到抖音 T3 搜索（真实太原抖音内容进采集层 + 晨报）；
    ② 抖音全国热搜（免签名）抓取后按 山西/太原 关键词过滤，做晨报补充榜单。

数据源（实测可用，无需登录、无需签名）:
  GET https://aweme.snssdk.com/aweme/v1/hot/search/list/
      ?device_platform=android&version_name=13.2.0&version_code=130200&aid=1128
  仅需 user-agent: okhttp3 → 200，data.word_list[] 49 条全国热搜，字段:
  position（排名）/ word（热词）/ hot_value（热度）/ word_type / sentence_id 等。
  （douyin-hot-hub 同款端点，2026-xx 实测 200。）

产物（data/hot/）:
  douyin_taiyuan_hot.json          榜单（fetched_at/national_count/items_full/items[过滤后]/filter_words）
  douyin_taiyuan_topics.txt        过滤后的话题词（每行一个，供 T3 采集作搜索词）
  douyin_taiyuan_newsnow.json      newsnow items 格式（供 TrendRadar local_file 数据源读入晨报）

用法:
  python pipeline/douyin_city_hot.py --refresh     # 抓取并落盘（force）
  python pipeline/douyin_city_hot.py               # 缓存新鲜(<3h)则跳过，否则抓取落盘
  python pipeline/douyin_city_hot.py --show        # 打印当前落盘榜单
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401

HOT_DIR = ROOT / "data" / "hot"
HOT_JSON = HOT_DIR / "douyin_taiyuan_hot.json"
TOPICS_TXT = HOT_DIR / "douyin_taiyuan_topics.txt"
NEWSNOW_JSON = HOT_DIR / "douyin_taiyuan_newsnow.json"

API_URL = "https://aweme.snssdk.com/aweme/v1/hot/search/list/"
API_PARAMS = {
    "device_platform": "android",
    "version_name": "13.2.0",
    "version_code": "130200",
    "aid": "1128",
}
HEADERS = {"user-agent": "okhttp3"}

# 太原/山西关键词（按「山西/太原」过滤全国热榜做补充榜单）
TAIYUAN_WORDS = [
    "太原", "晋源", "小店", "杏花岭", "万柏林", "迎泽", "尖草坪",
    "清徐", "阳曲", "娄烦", "古交",
]
SHANXI_WORDS = [
    "山西", "大同", "朔州", "忻州", "晋中", "阳泉", "长治", "晋城",
    "临汾", "运城", "吕梁", "晋祠", "平遥", "五台山", "云冈", "恒山",
    "应县木塔", "乔家大院", "皇城相府", "碛口", "雁门关", "壶口", "悬空寺",
    "汾河", "太行山", "娘子关", "平朔", "阳高", "右玉", "偏关",
]
FILTER_WORDS = TAIYUAN_WORDS + SHANXI_WORDS


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _write_atomic(path: Path, content: str) -> None:
    HOT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _search_url(word: str) -> str:
    return f"https://www.douyin.com/search/{quote(word)}?type=general"


def _filter_taiyuan(items: list[dict]) -> list[dict]:
    """全国热榜条目按 山西/太原 关键词过滤（命中任一即保留）。

    2026-11-06 修复：fetch_national_hot 产出的条目字段是 topic/keyword
    （接口原始 word 已映射改名），旧代码读 it.get("word") 恒为空串 →
    过滤自上线起永远 0 条（wb_city_hot.log 2991 批全 0，从未命中过）。
    兼容读 topic/keyword/word 三个键。
    """
    out = []
    for it in items:
        w = it.get("topic") or it.get("keyword") or it.get("word") or ""
        if any(kw in w for kw in FILTER_WORDS):
            out.append(it)
    return out


# ---------------- 抓取 ----------------

def fetch_national_hot() -> list[dict] | None:
    """抓抖音全国热搜（免登录免签名）；失败返回 None（上层静默跳过）。"""
    import requests
    try:
        r = requests.get(API_URL, params=API_PARAMS, headers=HEADERS, timeout=20)
    except Exception as e:
        print(f"[dy-hot] 请求失败: {e}")
        return None
    if r.status_code != 200:
        print(f"[dy-hot] HTTP {r.status_code}（len {len(r.text)}）")
        return None
    try:
        obj = r.json()
        wl = (obj.get("data") or {}).get("word_list") or []
    except Exception as e:
        print(f"[dy-hot] 解析失败（可能被反爬拦截）: {e}")
        return None
    if not wl:
        print("[dy-hot] 接口返回 0 条热搜")
        return None
    items = []
    for it in wl:
        items.append({
            "rank": len(items) + 1,
            "topic": it.get("word") or "",
            "keyword": (it.get("word") or "").strip(),
            "heat": it.get("hot_value"),
            "url": _search_url(it.get("word") or ""),
            "word_type": it.get("word_type"),
            "sentence_id": it.get("sentence_id"),
        })
    return items


# ---------------- 落盘与读取 ----------------

def write_artifacts(items_full: list[dict]) -> dict:
    """写榜单 JSON + 过滤话题词 txt + newsnow items JSON，返回榜单 dict。"""
    taiyuan = _filter_taiyuan(items_full)
    for it in items_full:
        it["url"] = _search_url(it["topic"] or it["keyword"])
    data = {
        "fetched_at": _now(),
        "national_count": len(items_full),
        "items_full": items_full,
        "items": taiyuan,
        "filter_words": FILTER_WORDS,
    }
    _write_atomic(HOT_JSON, json.dumps(data, ensure_ascii=False, indent=2))
    kws = list(dict.fromkeys(it["keyword"] for it in taiyuan if it.get("keyword")))
    _write_atomic(TOPICS_TXT, "\n".join(kws) + "\n")
    news_items = [{"title": it["topic"] or it["keyword"],
                   "url": it["url"], "mobileUrl": it["url"]} for it in taiyuan]
    _write_atomic(NEWSNOW_JSON,
                  json.dumps({"items": news_items}, ensure_ascii=False, indent=2))
    print(f"[dy-hot] 落盘: {HOT_JSON.name}（全国 {len(items_full)} 条 / "
          f"太原过滤 {len(taiyuan)} 条） / {TOPICS_TXT.name}（{len(kws)} 词）"
          f" / {NEWSNOW_JSON.name}")
    # 落库 hot_topics（2026-11-06）：此前过滤结果只写文件、零消费者，是个死胡同。
    # 现在进 hot_topics 表（source='抖音热榜'）→ hot_crawl 自动转成搜索词，
    # 抖音侧才真正具备热榜兜底能力。报告侧 load_hot_signals / load_hot_board_latest
    # 已排除本 source —— 抖音话题只参与转采，不参与晚报热榜加权（防双源重复加权）。
    if taiyuan:
        try:
            from db import get_conn, save_hot_topics
            rows = [{**it, "source": "抖音热榜"} for it in taiyuan]
            conn = get_conn()
            try:
                n = save_hot_topics(conn, "太原", data["fetched_at"], rows)
            finally:
                conn.close()
            if n:
                print(f"[dy-hot] hot_topics 落库 +{n} 行（抖音热榜太原话题，快照 "
                      f"{data['fetched_at']}）")
        except Exception as e:
            print(f"[dy-hot] hot_topics 落库失败（不阻断）: {e}")
    return data


def load_hot(max_age_h: float = 3.0) -> dict | None:
    """读落盘榜单；不存在或超龄返回 None。max_age_h=0 表示不过期检查。"""
    if not HOT_JSON.exists():
        return None
    try:
        d = json.loads(HOT_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not d.get("items_full"):
        return None
    if max_age_h <= 0:
        return d
    fetched = d.get("fetched_at")
    if not fetched:
        return None
    try:
        age = (datetime.now() - datetime.strptime(fetched, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
    except ValueError:
        return None
    if age > max_age_h:
        return None
    return d


def refresh(force: bool = False, max_age_h: float = 3.0) -> dict | None:
    """抓取并落盘（新鲜缓存命中则跳过）；失败回落旧榜单兜底。返回榜单 dict 或 None。"""
    if not force:
        cached = load_hot(max_age_h)
        if cached:
            print(f"[dy-hot] 缓存新鲜（{cached['fetched_at']}），跳过抓取")
            return cached
    items = fetch_national_hot()
    if items is None:
        stale = load_hot(0)
        if stale:
            print(f"[dy-hot] 抓取失败，回落旧榜单兜底"
                  f"（{stale['fetched_at']}，全国 {stale['national_count']} 条）")
            return stale
        return None
    return write_artifacts(items)


# ---------------- 采集层 T3 集成 ----------------

def t3_keywords(max_n: int = 25, force_refresh: bool = False,
                refresh_max_age_h: float = 3.0) -> list[str]:
    """取抖音太原过滤话题词（全国热榜中命中山西/太原的词），供 T3 采集作搜索词补充。

    榜单缺失/过期 → 尝试刷新；刷新失败 → 用旧榜单兜底；仍无 → 空列表。
    通常很少（全国榜里山西/太原条目不多），主要靠微博话题词桥接（见下）。
    """
    d = refresh(force=force_refresh, max_age_h=refresh_max_age_h)
    if not d:
        return []
    kws = [it["keyword"] for it in d.get("items", []) if it.get("keyword")]
    return kws[:max_n]


def crawl_t3_dy_topics(conn, max_comments: int | None = 0,
                       max_topics: int = 25, refresh_max_age_h: float = 3.0,
                       window=None) -> dict:
    """T3「本地热榜」抖音侧：微博同城热搜话题词（桥接）+ 抖音太原过滤词 在 dy 搜索。

    用户确认的「稳健桥接」方案（运维笔记 #xx）——抖音无城市参数热搜接口，
    用微博太原同城热搜话题词在抖音搜索，得到真实的太原抖音内容。

    风控设计：
      - max_comments 默认 0 = 只搜不抓评论（抖音 get_aweme_all_comments 在
        max_count=0 时 while len(result)<0 不进循环，零评论接口调用；抖音 461
        风控主要打评论端点，搜索-only 显著降险，落 00:00 全量低峰窗口（2026-09-02 起））。
      - 词量 = 微博话题词(≤25) + 抖音太原过滤词，去重后 ≤ max_topics；
        与属地词半量（53 词/平台）同量级；dy 若频繁 461/216 用 crawl_full --no-t3 关闭。

    返回 {"dy": {rc, new_posts, new_comments, topics}} 或 {}（任一不可用静默跳过）。
    """
    from weibo_city_hot import t3_keywords as wb_topics
    kws = wb_topics(max_n=max_topics, refresh_max_age_h=refresh_max_age_h)
    dy_kws = t3_keywords(max_n=max_topics, refresh_max_age_h=refresh_max_age_h)
    kws = list(dict.fromkeys(kws + dy_kws))[:max_topics]
    if not kws:
        print("[t3] 无同城热搜话题词（微博/抖音均无），跳过抖音 T3 采集")
        return {}
    from collect_social import crawl, ingest_platform, in_risk_cooldown
    if in_risk_cooldown("dy"):
        print("[t3] dy 风控冷却中，跳过话题词搜索")
        return {}
    print(f"[t3] dy: 用 {len(kws)} 个同城热搜话题词搜索（本地热榜，桥接微博话题词）")
    rc = crawl("dy", kws, max_comments=max_comments)
    np_, nc_ = ingest_platform(conn, "dy", window=window)
    return {"dy": {"rc": rc, "new_posts": np_, "new_comments": nc_, "topics": len(kws)}}


# ---------------- CLI ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="抖音全国热搜 + 太原过滤采集")
    ap.add_argument("--refresh", action="store_true", help="强制抓取并落盘")
    ap.add_argument("--show", action="store_true", help="打印当前落盘榜单")
    args = ap.parse_args()

    if args.show:
        d = load_hot(0)
        if not d:
            print("无落盘榜单")
            return 1
        print(f"榜单时间: {d['fetched_at']}（全国 {d['national_count']} 条 / "
              f"太原过滤 {len(d['items'])} 条）")
        for it in d["items"][:25]:
            print(f"  {it['rank']:>2}. {it['topic']}（热度 {it['heat']}）")
        return 0

    d = refresh(force=args.refresh)
    if not d:
        print("[dy-hot] 抓取失败（接口异常），无落盘")
        return 1
    print(f"[dy-hot] OK: {d['fetched_at']} 全国 {d['national_count']} 条 / "
          f"太原过滤 {len(d['items'])} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
