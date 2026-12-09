# -*- coding: utf-8 -*-
"""微博太原同城热搜采集与落盘（2026-xx 接入，运维笔记 #xx）。

数据源（实测可用，无额外登录操作）:
  GET https://m.weibo.cn/api/container/getIndex
      ?containerid=106003type%3D25%26t%3D3%26disable_hot%3D1%26filter_type%3Dregion
       %26lon%3D112.5489%26lat%3D37.8706
  按经纬度定位城市，返回 ok:1，data.cards 中 card_type==11 的卡片
  card_group 里 card_type==25 的组 = 同城热搜话题（共 25 条）。
  每条: desc="同城热度 6397 | @潮咖娱乐"，scheme=话题搜索链接（q= 内含话题词 #…#）。

关键约束（实测 2026-xx）:
  - 裸 requests/curl 直连被微博反爬拦截（HTTP 432 / 新浪访客验证页）。
  - 必须携带「已通过反爬的登录会话 cookie（httpOnly SUB）」，取自项目 CDP Chrome
    （config/cdp.yaml，9222 端口，计划任务 ai-sentiment-chrome-cdp 保活，
    真实 Chrome 里 m.weibo.cn 已登录）。本模块用 MediaCrawler venv 的
    playwright connect_over_cdp 取 context.cookies，再纯 requests 抓取。
  - CDP Chrome 未运行 / 微博未登录 → 抓取返回 None，上层静默跳过（不阻断批次），
    并回落上次落盘的旧榜单兜底。

产物（data/hot/）:
  weibo_taiyuan_hot.json         榜单（city/fetched_at/items[{rank,topic,keyword,heat,source,url}]）
  weibo_taiyuan_topics.txt       清洗后的话题词（每行一个，# 已剥除，供 T3 采集作搜索词）
  weibo_taiyuan_newsnow.json     newsnow items 格式（供 TrendRadar local_file 数据源读入晨报）
  + SQLite hot_topics 表（2026-09 B 改造）：每次落盘的榜单快照逐条入库
    （city/keyword/topic/rank_no/heat/fetched_at，按快照时刻去重），
    供 pipeline/report.py 做「热榜命中」加权与同城热搜对照表。

用法:
  python pipeline/weibo_city_hot.py --refresh     # 抓取并落盘（force）
  python pipeline/weibo_city_hot.py               # 缓存新鲜(<3h)则跳过，否则抓取落盘
  python pipeline/weibo_city_hot.py --show        # 打印当前落盘榜单
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, unquote

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401
import yaml  # noqa: E402
from collect_social import CDP, MC_DIR  # noqa: E402  (cdp.yaml + MediaCrawler 目录)

HOT_DIR = ROOT / "data" / "hot"
HOT_JSON = HOT_DIR / "weibo_taiyuan_hot.json"
TOPICS_TXT = HOT_DIR / "weibo_taiyuan_topics.txt"
NEWSNOW_JSON = HOT_DIR / "weibo_taiyuan_newsnow.json"
OUT_LOG = HOT_DIR / "out_topic_search_log.json"   # 域外话题补采台账 {kw: last_date}

# 太原中心坐标（同城热搜按 lon/lat 定位城市；换城市坐标即可换城市）
CITY = {"name": "太原", "lon": 112.5489, "lat": 37.8706}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")

API_URL = (
    "https://m.weibo.cn/api/container/getIndex?containerid="
    "106003type%3D25%26t%3D3%26disable_hot%3D1%26filter_type%3Dregion"
    f"%26lon%3D{CITY['lon']}%26lat%3D{CITY['lat']}"
)


def _cdp_port() -> int:
    """读取 config/cdp.yaml 的调试端口；缺省 9222。"""
    try:
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        return int(cfg.get("debug_port", 9222) or 9222)
    except OSError:
        return 9222


# ---------------- CDP 取 cookie ----------------

def extract_cookies(port: int | None = None) -> dict[str, str] | None:
    """从 CDP Chrome 取 m.weibo.cn 的登录 cookie（含 httpOnly SUB）。

    用 MediaCrawler venv 的 playwright connect_over_cdp（项目同款通道，cdp_check.py
    已验证）。CDP 未开 / 连接失败 / 无 m.weibo.cn 会话 → 返回 None。
    """
    port = port or _cdp_port()
    if not MC_DIR.exists():
        return None
    mc_py = MC_DIR / ".venv" / "Scripts" / "python.exe"
    if not mc_py.exists():
        return None
    snippet = (
        "import asyncio, json, sys, urllib.request\n"
        "from playwright.async_api import async_playwright\n"
        "async def _m():\n"
        "    ws = json.loads(urllib.request.urlopen('http://127.0.0.1:%d/json/version', timeout=5).read())['webSocketDebuggerUrl']\n"
        "    async with async_playwright() as pw:\n"
        "        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)\n"
        "        out = {}\n"
        "        for ctx in b.contexts:\n"
        "            try:\n"
        "                for c in await ctx.cookies(urls=['https://m.weibo.cn']):\n"
        "                    out[c['name']] = c['value']\n"
        "            except Exception:\n"
        "                continue\n"
        "        await b.close()\n"
        "        print(json.dumps(out, ensure_ascii=False))\n"
        "asyncio.run(_m())\n" % port
    )
    try:
        # 2026-10-20：子进程的 Playwright 会在 TEMP 下 mkdtemp；系统 Temp 偶发 EPERM，
        # 钉到项目 .tmp（昨晚 00:00 全量批即因该错误导致 CDP 取 cookie/连接全部失败）。
        _tmpdir = ROOT / ".tmp"
        try:
            _tmpdir.mkdir(parents=True, exist_ok=True)
            _env = {**os.environ, "TEMP": str(_tmpdir), "TMP": str(_tmpdir),
                    "TMPDIR": str(_tmpdir)}
        except OSError:
            _env = None
        r = subprocess.run([str(mc_py), "-c", snippet], capture_output=True,
                           text=True, timeout=60, env=_env)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[wb-city] CDP 取 cookie 失败: {e}")
        return None
    if r.returncode != 0:
        print(f"[wb-city] CDP 取 cookie 退出码 {r.returncode}: "
              f"{r.stderr.strip()[-300:]}")
        return None
    out = r.stdout.strip()
    try:
        ck = json.loads(out.splitlines()[-1])
    except (ValueError, IndexError):
        print(f"[wb-city] CDP cookie 解析失败: {out[:200]}")
        return None
    if not ck:
        print("[wb-city] CDP 浏览器里没有 m.weibo.cn cookie（微博未登录）")
        return None
    if "SUB" not in ck:
        print("[wb-city] CDP cookie 缺少 SUB（微博登录态失效）")
    return ck


# ---------------- 解析 ----------------

def _topic_from_scheme(scheme: str) -> str:
    """从话题搜索链接里取话题词（q= 参数，URL 二次编码，如 D%23太原5条%23）。"""
    if not scheme:
        return ""
    s = scheme
    for sep in ("q%3D", "q="):
        i = s.find(sep)
        if i >= 0:
            s = s[i + len(sep):]
            break
    s = s.split("&")[0]
    return unquote(s)  # 单次 unquote（链接里 q 值是已编码的）


def _clean_topic(raw: str) -> tuple[str, str]:
    """raw 形如 'D#太原5条道路将雨污管线改造施工#'。

    返回 (display, keyword)：display=#…#（晨报/展示用）；keyword=剥 # 的纯文本
    （MediaCrawler 搜索词用，避免 # 影响微博搜索语法）。无 # 时原样兜底。
    """
    s = (raw or "").strip()
    i = s.find("#")
    if i > 0:
        s = s[i:]  # 去掉话题标志前缀（D/S 等）
    disp = s
    kw = s.strip("#").strip()
    return disp, kw


def _heat_from_desc(desc: str) -> int | None:
    m = re.search(r"(\d[\d,]*)", desc or "")
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _src_from_desc(desc: str) -> str:
    m = re.search(r"@([^|]+)$", desc or "")
    return m.group(1).strip() if m else ""


def parse_response(text: str) -> list[dict]:
    """把接口 JSON 文本解析为 [{rank,topic,keyword,heat,source,url}]。"""
    j = json.loads(text)
    if j.get("ok") != 1:
        raise RuntimeError(f"微博接口返回 ok={j.get('ok')}（非 1），url={j.get('url')}")
    cards = (j.get("data") or {}).get("cards") or []
    items: list[dict] = []
    for c in cards:
        for g in (c.get("card_group") or []):
            if g.get("card_type") != 25:
                continue
            desc = g.get("desc") or ""
            scheme = g.get("scheme") or ""
            disp, kw = _clean_topic(_topic_from_scheme(scheme))
            items.append({
                "rank": len(items) + 1,
                "topic": disp,
                "keyword": kw or disp.strip("#"),
                "heat": _heat_from_desc(desc),
                "source": _src_from_desc(desc),
                "url": scheme or f"https://s.weibo.com/weibo?q={quote(kw)}",
            })
    return items


# ---------------- 抓取 ----------------

def fetch_hot_topics() -> list[dict] | None:
    """抓取太原同城热搜；失败/CDP 不可用返回 None（上层静默跳过）。"""
    cookies = extract_cookies()
    if not cookies:
        return None
    import requests
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://m.weibo.cn/",
        "X-Requested-With": "XMLHttpRequest",
    }
    try:
        r = requests.get(API_URL, headers=headers, cookies=cookies, timeout=20)
    except Exception as e:
        print(f"[wb-city] 请求失败: {e}")
        return None
    if r.status_code != 200:
        print(f"[wb-city] HTTP {r.status_code}（len {len(r.text)}）")
        return None
    try:
        items = parse_response(r.text)
    except Exception as e:
        # 访客验证页等非 JSON 场景
        print(f"[wb-city] 解析失败（可能被反爬拦截）: {e}")
        return None
    if not items:
        print("[wb-city] 接口返回 0 条话题")
        return None
    return items


# ---------------- 落盘与读取 ----------------

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _write_atomic(path: Path, content: str) -> None:
    HOT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _short_url(disp: str, kw: str) -> str:
    """干净的 m.weibo.cn 话题搜索链接（接口返回的 scheme 带超长 extparam，改用短链）。"""
    return f"https://m.weibo.cn/search?containerid=100103type%3D1%26t%3D10%26q%3D{quote(disp or kw)}"


def write_artifacts(items: list[dict]) -> dict:
    """写榜单 JSON + 话题词 txt + newsnow items JSON，返回榜单 dict。

    附带落库 hot_topics（2026-09 B 改造：热榜 rank/热度进晚报口径）；
    落库失败只提示不阻断（与「绝不阻断批次」哲学一致）。
    """
    for it in items:
        it["url"] = _short_url(it.get("topic", ""), it.get("keyword", ""))
    data = {"city": CITY["name"], "lon": CITY["lon"], "lat": CITY["lat"],
            "fetched_at": _now(), "items": items}
    _write_atomic(HOT_JSON, json.dumps(data, ensure_ascii=False, indent=2))
    kws = list(dict.fromkeys(it["keyword"] for it in items if it.get("keyword")))
    _write_atomic(TOPICS_TXT, "\n".join(kws) + "\n")
    news_items = [{"title": it["topic"] or it["keyword"],
                   "url": it["url"], "mobileUrl": it["url"]} for it in items]
    _write_atomic(NEWSNOW_JSON,
                  json.dumps({"items": news_items}, ensure_ascii=False, indent=2))
    print(f"[wb-city] 落盘: {HOT_JSON.name}（{len(items)} 条）"
          f" / {TOPICS_TXT.name}（{len(kws)} 词） / {NEWSNOW_JSON.name}")
    try:
        from db import get_conn, save_hot_topics
        conn = get_conn()
        try:
            n = save_hot_topics(conn, data["city"], data["fetched_at"], items)
        finally:
            conn.close()
        print(f"[wb-city] hot_topics 落库 +{n} 行（快照 {data['fetched_at']}）")
    except Exception as e:
        print(f"[wb-city] hot_topics 落库失败（不阻断）: {e}")
    return data


def load_hot(max_age_h: float = 3.0) -> dict | None:
    """读落盘榜单；不存在或超龄返回 None。max_age_h=0 表示不过期检查。"""
    if not HOT_JSON.exists():
        return None
    try:
        d = json.loads(HOT_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not d.get("items"):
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


# ---------------- 数据源健康（2026-11-06）----------------
# wb-city 是热榜转采集的唯一话题源；登录态失效时它静默回落旧榜（实测断供 28h
# 无任何告警，2026-11-05「太原学校招聘薪酬为0」漏报复盘）。这里把每次抓取成败
# 记进状态文件，晚报（report._wb_city_alert）连续失败 ≥3 次时显式告警。
STATUS_JSON = HOT_DIR / "wb_city_status.json"
FAIL_ALERT_STREAK = 3    # 2h 一班 → 连续 3 次 ≈ 6h 断供即告警


def _load_status() -> dict:
    try:
        return json.loads(STATUS_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"fail_streak": 0, "last_ok": None, "last_fail": None}


def _save_status(st: dict) -> None:
    try:
        _write_atomic(STATUS_JSON, json.dumps(st, ensure_ascii=False, indent=2))
    except OSError as e:
        print(f"[wb-city] 状态文件写失败（不阻断）: {e}")


def refresh(force: bool = False, max_age_h: float = 3.0) -> dict | None:
    """抓取并落盘（新鲜缓存命中则跳过）；失败回落旧榜单兜底。返回榜单 dict 或 None。"""
    if not force:
        cached = load_hot(max_age_h)
        if cached:
            print(f"[wb-city] 缓存新鲜（{cached['fetched_at']}），跳过抓取")
            return cached
    items = fetch_hot_topics()
    if items is None:
        st = _load_status()
        st["fail_streak"] = int(st.get("fail_streak") or 0) + 1
        st["last_fail"] = _now()
        _save_status(st)
        if st["fail_streak"] == FAIL_ALERT_STREAK:
            print(f"[wb-city] ⚠️ 已连续 {st['fail_streak']} 次抓取失败"
                  f"（上次成功 {st.get('last_ok') or '未知'}）——热榜通道断供，"
                  f"晚报将告警；请检查专用 Chrome 的微博登录态")
        stale = load_hot(0)
        if stale:
            print("[wb-city] 抓取失败，回落旧榜单兜底"
                  f"（{stale['fetched_at']}，{len(stale['items'])} 条）")
            return stale
        return None
    st = _load_status()
    if int(st.get("fail_streak") or 0):
        print(f"[wb-city] ✅ 恢复：此前连续 {st['fail_streak']} 次失败，本次成功")
    _save_status({"fail_streak": 0, "last_ok": _now(),
                  "last_fail": st.get("last_fail")})
    return write_artifacts(items)


# ---------------- 采集层 T3 集成 ----------------

def t3_keywords(max_n: int = 25, force_refresh: bool = False,
                refresh_max_age_h: float = 3.0) -> list[str]:
    """取太原同城热搜话题词（剥 # 的纯文本），供 T3 采集作搜索关键词。

    榜单缺失/过期 → 尝试刷新；刷新失败 → 用旧榜单兜底；仍无 → 空列表。

    2026-10-22 P3：榜单含本地流量池推送的域外话题（实测 12 条里 5 条纯域外：
    河南交通广播的社会新闻、大皖的幼儿园、三湘的山西大同降雪…）。这些话题拿去
    搜索，命中正文含属地词的比例接近 0 —— 纯烧采集配额。故按
    crawl_common.classify_hot_topic 过滤掉 out（域外）话题，只保留太原/山西省内。
    """
    d = refresh(force=force_refresh, max_age_h=refresh_max_age_h)
    if not d:
        return []
    kws = [it["keyword"] for it in d.get("items", []) if it.get("keyword")]
    try:
        from crawl_common import classify_hot_topic
    except Exception:  # noqa: BLE001 —— 词库/依赖异常时不阻断采集，退化为旧行为
        return kws[:max_n]
    kept = [k for k in kws if classify_hot_topic(k) != "out"]
    if len(kept) < len(kws):
        print(f"[t3] 属地分档：{len(kws)} 个榜单话题中 {len(kws) - len(kept)} 个为域外流量池，"
              f"不作搜索词（保留 {len(kept)} 个太原/山西省内话题）")
    return kept[:max_n]


def _kw_counts(conn, platform: str, kws: list[str]) -> dict[str, int]:
    """一批话题词当前在库的帖子数 → {kw: n}（用于判定「某词采到 0 结果」）。"""
    if not kws:
        return {}
    out: dict[str, int] = {}
    qm = ",".join("?" * len(kws))
    for row in conn.execute(
            f"""SELECT keyword, COUNT(*) n FROM posts
                 WHERE platform=? AND keyword IN ({qm}) GROUP BY keyword""",
            [platform] + list(kws)):
        out[row["keyword"]] = row["n"]
    return out


def out_top_topics(max_n: int = 3, max_rank: int = 3) -> list[dict]:
    """当天榜前 max_rank 里 classify=out 的话题（文本无属地词但上了太原同城榜）。

    2026-11-09：out 话题被完全丢弃导致「标题不带太原的本地大事」漏采——
    11-07「无薪酬招募跟岗老师小学已叫停」上同城榜第 1 位，却因标题无属地字样
    被 hot_crawl / t3_keywords 的 classify 过滤掉，从未转采（台账 0 条为证）。
    折中口径（与 2026-10-22 P3「out 话题纯烧配额」的教训平衡）：
    - 只取榜前 max_rank：真正的外地流量池话题大多排位低；
    - 每话题每天最多补搜 1 次（OUT_LOG 台账去重）；
    - 每次（每批次）最多 max_n 个。
    返回 [{"rank", "keyword"}]，按榜位升序。
    """
    d = load_hot(0)
    if not d:
        return []
    try:
        from crawl_common import classify_hot_topic
    except Exception:  # noqa: BLE001 —— 词库异常时不阻断批次
        return []
    try:
        state = json.loads(OUT_LOG.read_text(encoding="utf-8")) if OUT_LOG.exists() else {}
    except Exception:
        state = {}
    today = date.today().isoformat()
    out: list[dict] = []
    for it in d.get("items", []):
        kw = (it.get("keyword") or "").strip()
        try:
            rank = int(it.get("rank") or 999)
        except (TypeError, ValueError):
            rank = 999
        if not kw or rank > max_rank or classify_hot_topic(kw) != "out":
            continue
        if state.get(kw) == today:      # 今天已补采过 → 跳过
            continue
        out.append({"rank": rank, "keyword": kw})
    out.sort(key=lambda x: x["rank"])
    return out[:max_n]


def mark_out_topics(kws: list[str]) -> None:
    """记域外话题补采台账（每话题每天一次的去重依据），只保留近 14 天防膨胀。"""
    try:
        state = json.loads(OUT_LOG.read_text(encoding="utf-8")) if OUT_LOG.exists() else {}
    except Exception:
        state = {}
    today = date.today().isoformat()
    for kw in kws or []:
        state[kw] = today
    cutoff = (date.today().toordinal() - 14)
    state = {k: v for k, v in state.items()
             if date.fromisoformat(v).toordinal() >= cutoff}
    OUT_LOG.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def crawl_t3_hot_topics(platforms: list[str], conn, max_comments: int | None = 0,
                        max_topics: int = 25, refresh_max_age_h: float = 3.0,
                        window=None) -> dict:
    """用太原同城热搜话题词做关键词在指定平台搜索采集（T3「本地热榜」真数据源）。

    替换 themes.yaml 文档化的「属地词 + 热度阈值」代用方案：话题词来自微博同城热搜，
    天生太原/山西本地，命中率远高于全国热榜。当前只投 wb（话题源即微博；
    dy/xhs 后续按需加，注意 461 风控）。

    风控设计（2026-08-31 实测，运维笔记 #50）：
      - max_comments 默认 0 = 只搜帖子不抓评论（微博评论端点最易触发 216/461；
        评论由 crawl_full 的 7 天热帖刷新步骤 crawl_by_ids 统一负责，这里不重复打评论端点）。
      - 25 个话题词 × 1 平台 ≈ 25 次纯搜索/天，落在 00:00 低峰窗口，与属地词半量
        （53 词）同量级；若账号仍频繁 216/461，用 crawl_full --no-t3 关闭。

    热门流 0 结果兜底（2026-10-27 P2-1 补）：
      popular 热门流对长尾话题常常返回 0 条（10-26 实测 12 个话题里有 5 个：
      #晋祠博物馆#、#太空水母火箭云形成有3个条件#、#山西省2家银行支行终止营业#…），
      而这些词在 real_time 实时流是有内容的 —— 「榜上有、库里没有」有一半是这个原因。
      故采完回头数一遍：**一个词都没采到的，转实时流补搜一次**。只补 0 结果的词，
      成本随命中率走，不会让整体搜索量翻倍。

    返回 {platform: {rc, new_posts, new_comments, topics, empty_kws}}；
    任一环节不可用（无榜单 / 无话题词 / 平台冷却 / 不在白名单）→ 静默返回空 dict，
    绝不阻断批次（与 toutiao.py 同哲学）。
    """
    kws = t3_keywords(max_n=max_topics, refresh_max_age_h=refresh_max_age_h)
    if not kws:
        print("[t3] 无同城热搜话题词，跳过 T3 采集")
        return {}
    out: dict[str, dict] = {}
    for pf in platforms:
        if pf not in ("wb",):
            print(f"[t3] {pf} 不在 T3 话题词投放白名单（当前仅 wb），跳过")
            continue
        from collect_social import crawl, ingest_platform, in_risk_cooldown
        if in_risk_cooldown(pf):
            print(f"[t3] {pf} 风控冷却中，跳过话题词搜索")
            continue
        print(f"[t3] {pf}: 用 {len(kws)} 个同城热搜话题词搜索（本地热榜，popular 热门流）")
        # 2026-09 A 改造：话题词来自同城热搜，本身即热事件，用 popular 热门流采集，
        # 采到的是话题下高互动头部帖，而非 default 综合流的长尾（属地词仍走综合流兜底
        # 低热度投诉个案，两路互补；popular 帖偏旧由 crawl_full 出窗剪枝自动清理）。
        before = _kw_counts(conn, pf, kws)
        rc = crawl(pf, kws, max_comments=max_comments, weibo_search_type="popular",
                   stage="T3")
        np_, nc_ = ingest_platform(conn, pf, window=window)

        # 热门流 0 结果的词 → 实时流补搜（见 docstring）
        empty = [k for k in kws if _kw_counts(conn, pf, [k]).get(k, 0)
                 <= before.get(k, 0)]
        if empty:
            print(f"[t3] {pf}: {len(empty)}/{len(kws)} 个话题热门流 0 结果，"
                  f"转实时流补搜：{' ｜ '.join(empty)}")
            rc2 = crawl(pf, empty, max_comments=max_comments,
                        weibo_search_type="real_time", stage="T3")
            np2, nc2 = ingest_platform(conn, pf, window=window)
            np_ += np2
            nc_ += nc2
            if rc2 != 0 and rc == 0:
                rc = rc2
            still = [k for k in empty if _kw_counts(conn, pf, [k]).get(k, 0)
                     <= before.get(k, 0)]
            if still:
                print(f"[t3] {pf}: 实时流仍 0 结果 {len(still)} 个：{' ｜ '.join(still)}")

        out[pf] = {"rc": rc, "new_posts": np_, "new_comments": nc_,
                   "topics": len(kws), "empty_kws": empty}
    return out


# ---------------- CLI ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="微博太原同城热搜采集")
    ap.add_argument("--refresh", action="store_true", help="强制抓取并落盘")
    ap.add_argument("--show", action="store_true", help="打印当前落盘榜单")
    args = ap.parse_args()

    if args.show:
        d = load_hot(0)
        if not d:
            print("无落盘榜单")
            return 1
        print(f"榜单时间: {d['fetched_at']}（{len(d['items'])} 条）")
        for it in d["items"][:25]:
            print(f"  {it['rank']:>2}. {it['topic'] or it['keyword']}"
                  f"（热度 {it['heat']} · {it['source']}）")
        return 0

    d = refresh(force=args.refresh)
    if not d:
        print("[wb-city] 抓取失败（CDP 不可用 / 微博未登录 / 接口异常），无落盘")
        return 1
    print(f"[wb-city] OK: {d['fetched_at']} {len(d['items'])} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
