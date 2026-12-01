"""P2 真实社媒采集后端（2026-11-06 新增）。

经实测可达性（本机无任何平台登录态）：

| 通道 | 方式 | 结果 |
|---|---|---|
| 百度搜索 | www.baidu.com/s，cosc-title-a 取跳转链再跟到真实页 | 200，可拿正文（搜狐/百家号/百度动态/知乎/贴吧） |
| B 站 | api.bilibili.com/x/web-interface/search/type（需先取 buvid3） | 200，code=0，可翻 50 页 |
| 公众号 | weixin.sogou.com 微信搜索 | 200，标题+摘要（正文需 JS 跳转，拿不到全文） |
| 小红书 | 搜索页需 x-s 签名、详情页需登录 | 拿不到，明确不假装有 |

设计取舍：
- **一条帖子一条记录**，`platform` 记真实来源域名，`query` 记检索词，便于回溯。
- 只收 UGC/自媒体白名单域；百科、文库、下载站一律丢。
- 正文抓到就存正文，抓不到存摘要，并在 `title` 前面留「[摘要]」标记，报告里能区分可信度。
"""
from __future__ import annotations

import html
import random
import re
import time
import urllib.parse as up
from collections import Counter

from . import db

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 只收 UGC / 自媒体；百科文库下载站不要
UGC_HOSTS = {
    "mp.weixin.qq.com": "weixin", "zhihu.com": "zhihu",
    "tieba.baidu.com": "tieba", "xiaohongshu.com": "xiaohongshu",
    "weibo.com": "weibo", "weibo.cn": "weibo", "douban.com": "douban",
    "sohu.com": "sohu", "baijiahao.baidu.com": "baijiahao",
    "mbd.baidu.com": "baidu_dt", "toutiao.com": "toutiao",
    "163.com": "netease", "qq.com": "qq", "sina.com.cn": "sina",
    "sina.cn": "sina", "bilibili.com": "bilibili", "jianshu.com": "jianshu",
    "bendibao.com": "bendibao", "jzb.com": "jzb",
    "douyin.com": "douyin", "iesdouyin.com": "douyin",
}
DROP_HOST_HINT = ("baike.baidu", "wenku.baidu", "kuku.baidu", "baidu.com/s?",
                  "zhidao.baidu", "map.baidu", "image.baidu", "v.baidu",
                  "top.baidu", "cp.baidu", "baidu.com/link")


def _session():
    """curl_cffi 的浏览器指纹会话；不可用时降级 requests。"""
    try:
        from curl_cffi import requests as cr
        return cr.Session(impersonate="chrome"), True
    except Exception:
        import requests
        s = requests.Session()
        s.headers["User-Agent"] = UA
        return s, False


def platform_of(url: str) -> str | None:
    host = up.urlparse(url).netloc.lower()
    if not host or any(k in url for k in DROP_HOST_HINT):
        return None
    if host in UGC_HOSTS:          # 精确优先，避免 mp.weixin.qq.com 被判成 qq
        return UGC_HOSTS[host]
    for h, p in UGC_HOSTS.items():
        if host.endswith("." + h):
            return p
    return None


def _clean(h: str) -> str:
    h = re.sub(r"<script.*?</script>", " ", h, flags=re.S | re.I)
    h = re.sub(r"<style.*?</style>", " ", h, flags=re.S | re.I)
    h = re.sub(r"<!--.*?-->", " ", h, flags=re.S)
    h = re.sub(r"<br\s*/?>|</p>|</div>|</h\d>|</li>|</tr>", "\n", h, flags=re.I)
    t = re.sub(r"<[^>]+>", "", h)
    t = html.unescape(t).replace("\u3000", " ")
    lines = [re.sub(r"\s+", " ", x).strip() for x in t.split("\n")]
    # 去掉导航/版权这类极短噪音行
    lines = [x for x in lines if len(x) >= 10]
    return "\n".join(lines)


# ---------------- 百度：发现层 ----------------
def baidu_search(q: str, sess=None, cris: bool = True, pages: int = 1) -> list[dict]:
    """返回 [{title, url(真实页), snippet}]。跳转链跟到真实 URL；跟不到就丢。

    ⚠️ 百度只认最朴素的 `?wd=`：多带 rn/pn 等参数会直接命中「百度安全验证」（实测 1.4KB 空壳页）。
    所以这里不做分页，一页 10 条够用；被拦就退避 8s 再试一次。
    """
    s = sess or _session()[0]
    out: list[dict] = []
    for pn in range(max(1, pages)):
        try:
            if pn == 0:
                r = s.get("https://www.baidu.com/s", params={"wd": q}, timeout=25)
            else:
                r = s.get("https://www.baidu.com/s",
                          params={"wd": q, "pn": pn * 10}, timeout=25)
        except Exception as e:
            print(f"[web] 百度 {q} 请求失败：{e}")
            break
        if r.status_code != 200:
            print(f"[web] 百度 {q} HTTP {r.status_code}")
            break
        h = r.text
        if "百度安全验证" in h:
            time.sleep(8)
            try:
                r = s.get("https://www.baidu.com/s", params={"wd": q}, timeout=25)
                h = r.text
            except Exception:
                break
            if "百度安全验证" in h:
                print(f"[web] 百度 {q} 触发安全验证，跳过")
                break
        items = re.findall(
            r'<a class="cosc-title-a[^"]*" href="(http://www\.baidu\.com/link\?url=[^"]+)"'
            r'[^>]*>(.*?)</a>', h, re.S)
        if not items:  # 老版式兜底
            items = re.findall(
                r'<h3[^>]*>\s*<a[^>]+href="(https?://www\.baidu\.com/link\?url=[^"]+)"'
                r'[^>]*>(.*?)</a>', h, re.S)
        for link, title in items:
            title = html.unescape(re.sub(r"<[^>]+>", "", title)).strip()
            try:
                rr = s.get(link, timeout=25, allow_redirects=True)
                real = rr.url
            except Exception:
                continue
            if platform_of(real) is None:
                continue
            snippet = ""
            m = re.search(re.escape(link) + r'".{0,6000}?</div>', h, re.S)
            if m:
                snippet = _clean(m.group(0))[:300]
            out.append({"title": title, "url": real, "snippet": snippet})
            time.sleep(random.uniform(0.8, 1.6))
        time.sleep(random.uniform(1.2, 2.2))
    return out


# ---------------- 正文抓取 ----------------
def fetch_text(url: str, sess=None, max_chars: int = 4000) -> str:
    s = sess or _session()[0]
    try:
        r = s.get(url, timeout=25, allow_redirects=True)
    except Exception:
        return ""
    if r.status_code != 200:
        return ""
    txt = _clean(r.text)
    bad = ("登录后查看", "验证码", "安全验证", "环境异常", "您访问的页面不存在")
    if len(txt) < 60 or any(b in txt[:400] for b in bad):
        return ""
    return txt[:max_chars]


# ---------------- B 站官方接口 ----------------
def collect_bilibili_api(conn, queries: list[str], pages: int = 1) -> int:
    s, cris = _session()
    n = 0
    try:
        r = s.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=15)
        d = r.json()["data"]
        s.cookies.set("buvid3", d["b_3"], domain=".bilibili.com")
        s.cookies.set("buvid4", d["b_4"], domain=".bilibili.com")
    except Exception as e:
        print(f"[web] bilibili 取 buvid 失败：{e}")
        return 0
    for q in queries:
        for p in range(1, pages + 1):
            try:
                r = s.get("https://api.bilibili.com/x/web-interface/search/type",
                          params={"search_type": "video", "keyword": q, "page": p},
                          timeout=20,
                          headers={"Referer": "https://search.bilibili.com/"})
                j = r.json()
            except Exception as e:
                print(f"[web] bilibili {q} 失败：{e}")
                break
            if j.get("code") != 0:
                print(f"[web] bilibili {q} code={j.get('code')} {j.get('message')}")
                break
            res = (j.get("data") or {}).get("result") or []
            for it in res:
                title = re.sub(r"<[^>]+>", "", it.get("title") or "")
                desc = it.get("description") or ""
                text = f"{title}。{desc}".strip("。")
                if len(text) < 12:
                    continue
                url = f"https://www.bilibili.com/video/{it.get('bvid','')}"
                key = _dedup("bilibili", url, text)
                n += _insert(conn, "bilibili", url, title, text,
                             it.get("author") or "", str(it.get("pubdate") or ""), q, key,
                             origin="bilibili")
            time.sleep(random.uniform(1.0, 2.0))
    conn.commit()
    return n


# ---------------- 公众号（搜狗微信） ----------------
def collect_weixin(conn, queries: list[str]) -> int:
    s, _ = _session()
    n = 0
    for q in queries:
        try:
            r = s.get("https://weixin.sogou.com/weixin",
                      params={"type": 2, "query": q, "ie": "utf8"}, timeout=25,
                      headers={"Referer": "https://weixin.sogou.com/"})
        except Exception as e:
            print(f"[web] 微信 {q} 失败：{e}")
            continue
        if r.status_code != 200 or "antispider" in r.text:
            print(f"[web] 微信 {q} 被拦（HTTP {r.status_code}）")
            time.sleep(3)
            continue
        blocks = re.findall(r'<div class="txt-box">(.*?)</div>\s*</div>', r.text, re.S)
        for b in blocks:
            m = re.search(r'<h3>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
            if not m:
                continue
            href, title = m.group(1), html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            sn = re.search(r'<p class="txt-info"[^>]*>(.*?)</p>', b, re.S)
            snippet = html.unescape(re.sub(r"<[^>]+>", "", sn.group(1))).strip() if sn else ""
            text = f"{title}。{snippet}".strip("。")
            if len(text) < 15:
                continue
            url = href if href.startswith("http") else "https://weixin.sogou.com" + href
            key = _dedup("weixin", url, text)
            n += _insert(conn, "weixin", url, f"[摘要]{title}", text, "", "", q, key,
                         origin="weixin")
        time.sleep(random.uniform(2.0, 3.5))
    conn.commit()
    return n


# ---------------- 编排：发现 -> 抓正文 -> 落库 ----------------
def _dedup(platform: str, url: str, text: str) -> str:
    import hashlib
    return hashlib.md5(f"{platform}|{url}|{text[:120]}".encode("utf-8")).hexdigest()


def _insert(conn, platform, url, title, text, author, published, query, key,
            origin="web") -> int:
    cur = conn.execute(
        "INSERT OR IGNORE INTO social_post(platform,url,title,text,author,published_at,"
        "fetched_at,query,origin,dedup_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (platform, url, title, text, author, published, db.now(), query, origin, key))
    return cur.rowcount


def collect_web(conn, queries: list[str], per_query: int = 6, fetch_full: bool = True) -> dict:
    """百度发现 -> 跟真实页 -> 抓正文。抓不到正文的降级存摘要并打标。"""
    s, _ = _session()
    stat = Counter()
    for q in queries:
        results = baidu_search(q, sess=s)
        seen_host = Counter()
        for it in results:
            plat = platform_of(it["url"])
            if plat is None:
                stat["drop"] += 1
                continue
            if seen_host[plat] >= per_query:  # 单站限流，避免一家占满
                continue
            seen_host[plat] += 1
            full = fetch_text(it["url"], sess=s) if fetch_full else ""
            if full:
                text, flag = full, ""
                stat["full"] += 1
            else:
                text, flag = it["snippet"] or "", "[摘要]"
                stat["snippet_only"] += 1
            if len(text) < 30:
                stat["too_short"] += 1
                continue
            key = _dedup(plat, it["url"], text)
            stat["inserted"] += _insert(conn, plat, it["url"], flag + it["title"],
                                        text, "", "", q, key, origin="web")
            time.sleep(random.uniform(0.6, 1.4))
        print(f"[web] {q} -> 命中 {len(results)} 条，累计写入 {stat['inserted']}")
        time.sleep(random.uniform(2.0, 3.5))
    conn.commit()
    return dict(stat)


def build_queries(conn, limit: int = 8) -> list[str]:
    """检索词：校名 + 属地词（必须带太原，否则百度给一堆外地同名学校）。"""
    rows = list(conn.execute(
        "SELECT name FROM entity WHERE etype='school' AND stage='小学' AND nature='公办'"
        " ORDER BY (group_name IS NULL) DESC, id LIMIT ?", (limit,)))
    out: list[str] = []
    for r in rows:
        out.append(f"{r['name']} 太原 家长")
        out.append(f"{r['name']} 太原 怎么样")
    return out
