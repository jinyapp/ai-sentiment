# -*- coding: utf-8 -*-
"""公众号投喂式直取（2026-12-14）：人给单篇 URL，脚本取正文入库。

## 定位（先看清楚边界）
这是**半自动**链路里"取回 + 解析 + 入库"那一段，不负责"发现新文章"：
  - 微信不开放「按公众号 ID 拉历史文章」接口，给账号名/ID 爬不了；
  - 搜索引擎发现（百度/搜狗/Bing）实测撞验证页或语法失效，见事件画像方案.md；
  - 唯一稳定的是 `mp.weixin.qq.com/s/...` 单篇直取 —— 就是本脚本做的事。
所以「哪些文章要采」由人决定：看到相关文章 → 复制链接 → 丢进清单文件。

## 用法
  python pipeline/wechat_watch.py --add "https://mp.weixin.qq.com/s/xxxx"   # 加一条链接
  python pipeline/wechat_watch.py --list                                    # 看清单
  python pipeline/wechat_watch.py --dry-run                                 # 只解析不入库（先看对不对）
  python pipeline/wechat_watch.py                                           # 正式取回并入库
  python pipeline/wechat_watch.py --force                                   # 已入库的也重新取（更新正文）

## 入库口径（与 site_collect 一致）
  - platform='site'，source_id='wxfeed'，source_class='自媒体'
  - 主键 site:wxfeed:<url_md5>，INSERT OR IGNORE → 重复跑无副作用
  - 属地判定走 crawl_common.is_shudi_text（正文全文为证据）
  - 撞验证页/环境异常 → 明确报出并跳过，绝不把验证页正文入库

## 撞验证页怎么办（重要）
单篇反爬最弱，但仍会偶发「环境异常 / 请在微信客户端打开」。处理方式：
  1. 在**已登录微信网页版**的 Chrome 里打开该链接，确认能看正文；
  2. F12 → Network → 复制该请求的 Cookie，整行写进 config/wechat_cookies.txt；
  3. 重跑本脚本（会自动带上该 Cookie）。Cookie 是可选文件，不存在也能跑。
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from crawl_common import is_shudi_text  # noqa: E402
from db import get_conn, log_run, now_iso  # noqa: E402

URL_FILE = ROOT / "config" / "wechat_urls.txt"
COOKIE_FILE = ROOT / "config" / "wechat_cookies.txt"
LOG_PATH = ROOT / "logs" / "wechat_watch.log"
SOURCE_ID = "wxfeed"
TIME_FMT = "%Y-%m-%d %H:%M:%S"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime(TIME_FMT)}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


# ─────────────────────────── 清单管理 ───────────────────────────

def read_urls() -> list[str]:
    if not URL_FILE.exists():
        return []
    out, seen = [], set()
    for raw in URL_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        url = line.split()[0]
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def add_url(url: str) -> None:
    if not re.match(r"https?://mp\.weixin\.qq\.com/", url):
        log(f"[warn] 不是 mp.weixin.qq.com 链接，拒绝加入：{url[:80]}")
        return
    existing = read_urls()
    if url in existing:
        log(f"[skip] 清单里已有：{url[:70]}")
        return
    URL_FILE.parent.mkdir(parents=True, exist_ok=True)
    with URL_FILE.open("a", encoding="utf-8") as f:
        if URL_FILE.stat().st_size == 0:
            f.write("# 公众号文章清单：一行一个 mp.weixin.qq.com/s/... 链接，# 开头为注释\n")
        f.write(url + "\n")
    log(f"[add] 已加入清单：{url[:70]}")


def canon_key(url: str) -> str:
    """幂等键：优先用微信文章四元组（__biz/mid/idx/sn），否则用完整 URL。

    与 site_collect.canon_url 不同 —— 那里丢 query，但微信文章唯一性全在
    query 里，丢掉会让同一账号所有文章撞主键。这里保留决定唯一性的参数。
    """
    u = urlparse(url)
    if "mp.weixin.qq.com" not in u.netloc:
        return url
    q = parse_qs(u.query)
    biz, mid, idx, sn = (q.get(k, [""])[0] for k in ("__biz", "mid", "idx", "sn"))
    if sn:
        return f"https://mp.weixin.qq.com/s?__biz={biz}&mid={mid}&idx={idx}&sn={sn}"
    if u.path.startswith("/s/"):
        return f"https://mp.weixin.qq.com{u.path}"
    return url


def make_id(url: str) -> str:
    return f"site:{SOURCE_ID}:{hashlib.md5(canon_key(url).encode('utf-8')).hexdigest()[:12]}"


# ─────────────────────────── 抓取与解析 ───────────────────────────

def _blocked_reason(h: str) -> str | None:
    """识别验证页 / 环境异常页 —— 这类页面绝不能当正文入库。"""
    head = h[:20000]
    if "secitptpage" in head or "secitptpage/verify" in head:
        return "微信安全验证页（secitptpage）"
    if re.search(r"环境异常|行为异常|访问过于频繁|请在微信客户端打开|去验证", head):
        return "环境异常 / 需在微信客户端打开"
    if re.search(r'<meta[^>]+refresh[^>]+verify', head, re.I):
        return "验证跳转页"
    return None


def _unescape_clean(s: str) -> str:
    s = html_lib.unescape(s)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("\u3000", " ").replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"[ \t]+", " ", s).strip()


def _extract_div(html_text: str, div_id: str) -> str:
    """按 id 取 div 内部 HTML，用 div 配对计数找结束标签（正文里有嵌套 div）。"""
    m = re.search(r"<div\b[^>]*\bid\s*=\s*[\"']" + re.escape(div_id) + r"[\"'][^>]*>", html_text, re.I)
    if not m:
        return ""
    start = m.end()
    depth, pos = 1, start
    for tok in re.finditer(r"<(/?)div\b", html_text[start:], re.I):
        if tok.group(1):
            depth -= 1
            if depth == 0:
                return html_text[start:start + tok.start()]
        else:
            depth += 1
        pos = start + tok.end()
        if pos - start > 2_000_000:
            break
    return html_text[start:start + 500_000]


def _parse_intro(html_text: str) -> str:
    """正文首段：优先 js_content 前的描述，给标题党兜底。"""
    m = re.search(r"<meta[^>]+(?:name|property)=[\"'](?:description|og:description)[\"'][^>]+content=[\"']([^\"']+)", html_text, re.I)
    return _unescape_clean(m.group(1)) if m else ""


def parse_article(html_text: str, url: str) -> dict:
    reason = _blocked_reason(html_text)
    if reason:
        return {"blocked": reason}

    # 标题：msg_title(JS) > og:title > activity-name > title
    title = ""
    for pat in (
        r"var\s+msg_title\s*=\s*['\"]([^'\"]+)['\"]",
        r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)",
        r"<h1[^>]*\bid=[\"']activity-name[\"'][^>]*>(.*?)</h1>",
        r"<title>(.*?)</title>",
    ):
        m = re.search(pat, html_text, re.I | re.S)
        if m:
            title = _unescape_clean(m.group(1))
            if title:
                break

    # 账号：nickname(JS) > js_name > og:article:author
    account = ""
    for pat in (
        r"var\s+nickname\s*=\s*['\"]([^'\"]+)['\"]",
        r"<a[^>]*\bid=[\"']js_name[\"'][^>]*>(.*?)</a>",
        r"<meta[^>]+property=[\"']og:article:author[\"'][^>]+content=[\"']([^\"']+)",
    ):
        m = re.search(pat, html_text, re.I | re.S)
        if m:
            account = _unescape_clean(m.group(1))
            if account:
                break

    # 发布时间：ct(Unix秒) > publish_time(JS) > publish_time 元素
    pub = ""
    m = re.search(r"var\s+ct\s*=\s*[\"'](\d{10})[\"']", html_text)
    if m:
        try:
            pub = datetime.fromtimestamp(int(m.group(1))).strftime(TIME_FMT)
        except (ValueError, OSError):
            pass
    if not pub:
        m = re.search(r"var\s+publish_time\s*=\s*['\"]([^'\"]+)['\"]", html_text)
        if m:
            pub = _unescape_clean(m.group(1))[:19]
    if not pub:
        m = re.search(r"\bid=[\"']publish_time[\"'][^>]*>([^<]+)", html_text, re.I)
        if m:
            pub = _unescape_clean(m.group(1))[:19]

    # 正文：#js_content，剥标签但保留段落换行
    inner = _extract_div(html_text, "js_content")
    if not inner:
        return {"blocked": "未找到 #js_content 正文容器（页面结构异常或已改版）"}
    body = re.sub(r"<\s*br\s*/?\s*>", "\n", inner, flags=re.I)
    body = re.sub(r"</\s*(p|div|section|h[1-6]|li)\s*>", "\n", body, flags=re.I)
    body = html_lib.unescape(body)
    body = re.sub(r"<[^>]+>", "", body)
    body = body.replace("\u3000", " ").replace("\xa0", " ").replace("\u200b", "")
    body = "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in body.splitlines())
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    if len(body) < 30:
        return {"blocked": f"正文过短（{len(body)} 字），疑似解析失败"}

    return {
        "title": title or "(无标题)",
        "account": account or "(未知公众号)",
        "published_at": pub or now_iso(),
        "time_est": not bool(pub),
        "summary": _parse_intro(html_text),
        "body": body,
    }


def fetch(url: str, sess: requests.Session) -> tuple[str | None, str | None]:
    try:
        r = sess.get(url, timeout=30)
        r.encoding = r.apparent_encoding or "utf-8"
        return r.text, None
    except Exception as e:  # noqa: BLE001
        return None, f"请求失败：{e}"


# ─────────────────────────── 入库 ───────────────────────────

def sync_source(conn) -> None:
    conn.execute(
        """INSERT INTO sources
             (source_id, name, org, source_class, tier, type, url, enabled, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(source_id) DO UPDATE SET
             name=excluded.name, source_class=excluded.source_class,
             type=excluded.type, enabled=excluded.enabled, updated_at=excluded.updated_at""",
        (SOURCE_ID, "微信公众号（投喂直取）", "各公众号", "自媒体", None, "wxfeed",
         "https://mp.weixin.qq.com/", 1, now_iso()),
    )
    conn.commit()


def insert_article(conn, url: str, art: dict) -> bool:
    content = art["title"] + "\n" + art["body"]
    raw = {
        "source_id": SOURCE_ID,
        "channel": art["account"],
        "published_at": art["published_at"],
        "time_est": art["time_est"],
        "summary": art["summary"],
        "url": canon_key(url),
        "via": "投喂直取",
    }
    iid = make_id(url)
    is_local = 1 if is_shudi_text(content) else 0
    cur = conn.execute(
        """INSERT OR IGNORE INTO posts
             (id, platform, keyword, content, nickname, author_hash, url,
              liked_count, comment_count, share_count, published_at, collected_at,
              raw_json, is_local, source_id, source_class, source_tier)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (iid, "site", None, content, art["account"], None, url,
         0, 0, 0, art["published_at"], now_iso(),
         json.dumps(raw, ensure_ascii=False), is_local,
         SOURCE_ID, "自媒体", None),
    )
    return cur.rowcount > 0


# ─────────────────────────── 主流程 ───────────────────────────

def run(dry: bool, force: bool, limit: int) -> int:
    urls = read_urls()
    if not urls:
        log(f"[stop] 清单为空。先用 --add 加链接：python pipeline/wechat_watch.py --add \"URL\"")
        return 0

    sess = requests.Session()
    sess.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    sess.trust_env = False  # 绕开本机代理（项目惯例，代理常 502）
    if COOKIE_FILE.exists():
        cookie = COOKIE_FILE.read_text(encoding="utf-8").strip()
        if cookie:
            sess.headers["Cookie"] = cookie
            log(f"[info] 已加载 config/wechat_cookies.txt（{len(cookie)} 字符）")

    conn = get_conn()
    sync_source(conn)
    known = {r[0] for r in conn.execute("SELECT id FROM posts WHERE platform='site'")}

    stat = {"total": len(urls), "fetched": 0, "blocked": 0, "new": 0, "dup": 0, "err": 0}
    for i, url in enumerate(urls[:limit] if limit else urls):
        iid = make_id(url)
        if iid in known and not force:
            stat["dup"] += 1
            continue
        html_text, err = fetch(url, sess)
        if err:
            log(f"[err ] {err} | {url[:70]}")
            stat["err"] += 1
            continue
        stat["fetched"] += 1
        art = parse_article(html_text, url)
        if art.get("blocked"):
            log(f"[blocked] {art['blocked']} | {url[:70]}")
            log("          → 用已登录 Chrome 打开该链接确认可读，复制 Cookie 到 config/wechat_cookies.txt 后重跑")
            stat["blocked"] += 1
            continue
        local = "属地" if is_shudi_text(art["title"] + "\n" + art["body"]) else "非属地"
        if dry:
            log(f"[dry ] {art['published_at']} [{local}] {art['account']}｜{art['title'][:34]}｜正文 {len(art['body'])} 字"
                + ("（时间估算）" if art["time_est"] else ""))
            continue
        if force and iid in known:
            conn.execute("DELETE FROM posts WHERE id=?", (iid,))
        ok = insert_article(conn, url, art)
        if ok:
            stat["new"] += 1
            log(f"[new ] {art['published_at']} [{local}] {art['account']}｜{art['title'][:34]}")
        else:
            stat["dup"] += 1
        time.sleep(1.2)  # 单篇直取也要留间隔，别把自己刷进风控
    conn.commit()
    conn.close()
    log(f"[done] 清单 {stat['total']} 条｜取回 {stat['fetched']}｜入库 {stat['new']}｜" 
        f"已存在 {stat['dup']}｜被拦 {stat['blocked']}｜失败 {stat['err']}")
    if not dry:
        c = get_conn()
        log_run(c, "wechat_watch", json.dumps(stat, ensure_ascii=False))
        c.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="公众号投喂式直取：人给单篇 URL，脚本取正文入库")
    ap.add_argument("--add", metavar="URL", help="把一条 mp.weixin.qq.com 链接加入清单")
    ap.add_argument("--list", action="store_true", help="列出清单里的链接")
    ap.add_argument("--dry-run", action="store_true", help="只解析不入库")
    ap.add_argument("--force", action="store_true", help="已入库的也重新取回覆盖")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多处理几条（0=全部）")
    args = ap.parse_args()
    if args.add:
        add_url(args.add)
        return 0
    if args.list:
        urls = read_urls()
        print(f"清单共 {len(urls)} 条（{URL_FILE}）：")
        for u in urls:
            print("  " + u)
        return 0
    return run(args.dry_run, args.force, args.limit)


if __name__ == "__main__":
    raise SystemExit(main())
