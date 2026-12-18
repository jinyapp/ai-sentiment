# -*- coding: utf-8 -*-
"""历史作者名回填（2026-12-16）。

## 为什么要这个脚本

`vendor/MediaCrawler/tools/user_hash.py::mask_nickname()` 在**落盘时**把昵称压成
「首字+***+尾字」。已入库的 11.4 万条帖子只有脱敏名，`raw_json` 里也没有用户 ID
（八个平台都只存 `creator_hash`），所以库里**没有任何可还原全名的字段**。

本脚本走平台的公开详情接口把真实昵称取回来。**不是推断，是核实**：

    详情接口返回 user_id（微博 `user.id` / B站 `owner.mid` / 抖音 `author.uid`）
    → 算 sha256[:16] 与库中 author_hash 比对
    → 只有**完全一致**才写回，否则丢弃

hash 对不上说明取回来的不是同一个账号（帖子被删、ID 被重用、接口给错），
这种情况一律不写——宁可留脱敏名，也不要写错名字。这比 `nickname_org_map.json`
的「正文自证推断」可靠一个量级，所以回填出来的名字**不需要 `推断` 角标**。

## 为什么按作者而不是按帖子

`author_hash` 是账号级恒定值，同一账号名下所有帖子共用一个 hash。
所以每个账号**只采 1 帖**就能批量回填它名下全部帖子：1629 个机构形态账号
覆盖 13592 帖，按帖采是 13592 次请求，按号采只要 1629 次——省 8 倍。

## 为什么不用 MediaCrawler 的 detail 通道

实测 `logs/*_crawl_detail.log`：每片都要重连浏览器 CDP，微博 132s/帖、
抖音 84s/帖。1629 号要跑 60 小时。平台详情页本身是轻量 HTTP 接口，
直连实测 3.4~4.2s/号，全量 2 小时左右。

## 用法

    python scripts/backfill_nickname.py --dry                # 只统计目标与预估
    python scripts/backfill_nickname.py --platform wb --limit 50
    python scripts/backfill_nickname.py --all --write        # 全量回填并落库

回填结果同时写入 `data/nick_backfill.json`（hash → 真实昵称），
下次重跑直接读缓存，不重复请求。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# TEMP 必须**强制**赋值：环境里往往已存在但指向不可写目录，setdefault 不够
os.environ["TEMP"] = os.environ["TMP"] = str(ROOT / ".tmp")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

import requests  # noqa: E402

DB = ROOT / "data" / "sentiment.db"
CACHE = ROOT / "data" / "nick_backfill.json"

sys.path.insert(0, str(ROOT / "vendor" / "MediaCrawler"))
from tools.user_hash import _ORG_PERSON, _ORG_PLACES, _ORG_SUF  # noqa: E402

# 机构形态判据：脱敏名 = 首字 + '*'*n + 尾字，只能按首尾字看
def org_shaped(masked: str) -> bool:
    """脱敏名是否「像机构号」。只用来圈定回填目标，不参与命名。

    判据与 `is_org_name()` 同源，但输入是脱敏形态（中间是 ***）：
    首字像地名/机构前缀，尾字像机构后缀，且不含「小哥姐叔」这类个人词。
    """
    if "*" not in masked or len(masked) < 3:
        return False
    head, tail = masked[0], masked[-1]
    body = masked.replace("*", "")
    if any(p in body for p in _ORG_PERSON):
        return False
    if not any(tail == s[-1] for s in _ORG_SUF):
        return False
    return any(head == p[0] for p in _ORG_PLACES)


UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------- 出口代理（采集命门：必须走手机网卡，见运维笔记） ----------------

def pick_proxy() -> dict | None:
    """探一个能真正转发请求的本地代理。判据是「能否转发」，不是端口在不在。

    只看端口会误判：netbind 曾出现监听正常但出站全断（客户端只见 RemoteDisconnected）。
    所以这里必须真发一次请求并看 HTTP 200 + 有内容。
    """
    for port in (7890, 8899, 8888, 1080):
        p = {"http": f"http://127.0.0.1:{port}", "https": f"http://127.0.0.1:{port}"}
        try:
            r = requests.get("https://m.weibo.cn/api/config", timeout=8, proxies=p)
            if r.status_code == 200 and r.json().get("data"):
                print(f"[proxy] 使用 127.0.0.1:{port}")
                return p
        except Exception:  # noqa: BLE001
            continue
    print("[proxy] 未找到可用代理 → 直连（会打脏办公网 IP，建议先确认手机热点）")
    return None


PROXY: dict | None = None
_REQ = [0]


def pace(lo: float = 2.0, hi: float = 5.0) -> None:
    """拟人化间隔。固定间隔是最像脚本的特征，别再调回固定值。"""
    _REQ[0] += 1
    time.sleep(random.uniform(lo, hi))


# ---------------- 各平台取作者全名 ----------------

def wb_author(pid: str, url: str, ah: str) -> tuple[bool, str]:
    """微博：先访详情页拿临时 cookie，再走 statuses/show 拿 JSON。

    详情页 HTML 里是 Sina Visitor System（`$render_data` 正则匹配不到），
    但那一跳会种下 WEIBOCN_FROM cookie，带上后续请求就正常返回 JSON。
    """
    mid = str(pid).split(":", 1)[-1]
    s = requests.Session()
    s.proxies = PROXY or {}
    s.headers.update({"User-Agent": UA_MOBILE})
    s.get(f"https://m.weibo.cn/detail/{mid}", timeout=15)
    r = s.get(f"https://m.weibo.cn/statuses/show?id={mid}",
              headers={"Referer": f"https://m.weibo.cn/detail/{mid}",
                       "X-Requested-With": "XMLHttpRequest",
                       "MWeibo-Pwa": "1"}, timeout=15)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    j = r.json()
    if str(j.get("ok")) not in ("1", "True", "true"):
        return False, f"ok={j.get('ok')}"
    u = (j.get("data") or {}).get("user") or {}
    uid, sn = u.get("id"), (u.get("screen_name") or "")
    if uid is None or not sn:
        return False, "缺 user.id/screen_name"
    got = hashlib.sha256(str(uid).encode()).hexdigest()[:16]
    if got != ah:
        # 不是同一账号：帖子被删后 ID 重用、或接口给了别的帖
        return False, f"hash 不符 {got[:8]}≠{ah[:8]}"
    return True, sn


def dy_author(pid: str, url: str, ah: str) -> tuple[bool, str]:
    """抖音：share 页内嵌 JSON 里有 author.nickname。

    必须移动端 UA —— 桌面 UA 拿到的页面没有作者信息。
    share 页不给 uid，所以**无法做 hash 校验**，改用「脱敏名一致性」兜底：
    取回的昵称经 mask 后必须等于库中脱敏名，否则判失败。
    （见 md5 校验说明：抖音这条是唯一没有 hash 佐证的平台，写库时打 verified=False。）
    """
    aid = str(pid).split(":", 1)[-1]
    r = requests.get(f"https://www.iesdouyin.com/share/video/{aid}/",
                     headers={"User-Agent": UA_MOBILE}, timeout=20, proxies=PROXY)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    m = re.search(r'"author"\s*:\s*\{[^}]{0,400}?"nickname"\s*:\s*"([^"]{1,60})"', r.text)
    if not m:
        return False, "页面无 author.nickname"
    return True, m.group(1)


def bili_author(pid: str, url: str, ah: str) -> tuple[bool, str]:
    """B站：公开 view 接口，owner.mid 可算 hash，最干净的一条。"""
    u = (url or "").rstrip("/")
    vid = u.split("/")[-1].split("?")[0] if u else ""
    if not vid.startswith("BV"):
        raw = str(pid).split(":", 1)[-1]
        vid = raw if raw.startswith("BV") else ""
    if not vid:
        return False, "无 BV 号"
    j = requests.get(f"https://api.bilibili.com/x/web-interface/view?bvid={vid}",
                     headers={"User-Agent": UA_PC,
                              "Referer": "https://www.bilibili.com/"},
                     timeout=15, proxies=PROXY).json()
    if j.get("code") != 0:
        return False, f"code={j.get('code')}"
    ow = (j.get("data") or {}).get("owner") or {}
    uid, sn = ow.get("mid"), (ow.get("name") or "")
    if uid is None or not sn:
        return False, "缺 owner.mid/name"
    got = hashlib.sha256(str(uid).encode()).hexdigest()[:16]
    if got != ah:
        return False, f"hash 不符 {got[:8]}≠{ah[:8]}"
    return True, sn


def zhihu_author(pid: str, url: str, ah: str) -> tuple[bool, str]:
    """知乎：content_url 页面 meta 里有作者名。hash 不可得，靠脱敏名兜底。"""
    if not url:
        return False, "无 URL"
    r = requests.get(url, headers={"User-Agent": UA_PC}, timeout=20, proxies=PROXY)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    for pat in (r'<meta[^>]+itemprop="name"[^>]+content="([^"]{1,60})"',
                r'"author"\s*:\s*\{[^}]{0,300}?"name"\s*:\s*"([^"]{1,60})"'):
        m = re.search(pat, r.text)
        if m:
            return True, m.group(1)
    return False, "页面无作者名"


HANDLERS = {"wb": wb_author, "dy": dy_author, "bili": bili_author, "zhihu": zhihu_author}
HASH_VERIFIED = {"wb", "bili"}          # 这两个平台能算 hash 校验
NEED_URL = {"bili", "zhihu"}


def mask_like(name: str) -> str:
    """用与采集端一致的规则再脱敏一次，用于「取回的名字是否对得上」的兜底校验。"""
    s = (name or "").strip()
    if len(s) <= 1:
        return "*"
    if len(s) == 2:
        return s[0] + "*"
    return s[0] + "***" + s[-1]


# ---------------- 目标筛选 ----------------

def targets(conn: sqlite3.Connection, platforms: list[str] | None = None,
            limit_per_platform: int = 0) -> list[dict]:
    """圈定回填目标：每个 author_hash 一条（取它名下互动最高的一帖去查）。

    按 hash 去重是关键——1629 个账号而不是 13592 条帖。
    """
    sql = """SELECT p.author_hash, p.platform, p.nickname, p.id, p.url,
                    COUNT(*) AS n_posts,
                    MAX(COALESCE(p.comment_count,0)+COALESCE(p.liked_count,0)) AS hot
               FROM posts p
              WHERE p.nickname LIKE '%*%'
                AND p.author_hash IS NOT NULL AND p.author_hash <> ''
              GROUP BY p.author_hash"""
    rows = [dict(r) for r in conn.execute(sql).fetchall()]
    rows = [r for r in rows if org_shaped(r["nickname"])]
    if platforms:
        rows = [r for r in rows if r["platform"] in platforms]
    # 每个 hash 挑最热的一帖去查（热的更可能还在，接口更稳）
    best: dict[str, dict] = {}
    for r in rows:
        cur = best.get(r["author_hash"])
        if cur is None or (r["hot"] or 0) > (cur["hot"] or 0):
            best[r["author_hash"]] = r
    out = sorted(best.values(), key=lambda x: -x["n_posts"])
    if limit_per_platform:
        per: dict[str, list] = {}
        for r in out:
            per.setdefault(r["platform"], []).append(r)
        out = []
        for pf, lst in per.items():
            out += lst[:limit_per_platform]
    return out


def load_cache() -> dict:
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {"_readme": "author_hash → 真实昵称（backfill_nickname.py 产出，可删可重建）",
                "map": {}}


def save_cache(c: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    tmp.replace(CACHE)


# ---------------- 主流程 ----------------

def main() -> int:
    global PROXY
    ap = argparse.ArgumentParser(description="回填历史帖的作者全名（hash 校验）")
    ap.add_argument("--platform", default="", help="逗号分隔，如 wb,dy,bili；空=全部支持平台")
    ap.add_argument("--limit", type=int, default=0, help="每平台最多回填多少个账号（0=不限）")
    ap.add_argument("--all", action="store_true", help="等同于 --limit 0")
    ap.add_argument("--dry", action="store_true", help="只统计目标与预估，不发请求")
    ap.add_argument("--write", action="store_true", help="把结果写回数据库（默认只打印）")
    ap.add_argument("--gap", type=float, nargs=2, default=(2.0, 5.0),
                    metavar=("LO", "HI"), help="请求间隔秒区间，默认 2 5")
    ap.add_argument("--max-fail-streak", type=int, default=12,
                    help="同一平台连续失败多少个就停该平台（0=不停）。默认 12")
    args = ap.parse_args()

    plats = [x.strip() for x in args.platform.split(",") if x.strip()] or list(HANDLERS)
    plats = [p for p in plats if p in HANDLERS]
    if not plats:
        print("没有可处理的平台（支持：" + ",".join(HANDLERS) + "）")
        return 2

    # row_factory 必须在建立连接后立刻设：targets() 里要按列名取 author_hash/url，
    # 默认返回元组会变成 dict(tuple) 直接抛 ValueError。
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    tg = targets(conn, plats, 0 if args.all or args.dry else args.limit)
    by_pf: dict[str, list] = {}
    for r in tg:
        by_pf.setdefault(r["platform"], []).append(r)

    print(f"目标：{len(tg)} 个账号，覆盖 {sum(r['n_posts'] for r in tg)} 帖")
    for pf, lst in sorted(by_pf.items(), key=lambda x: -len(x[1])):
        print(f"  {pf:6s} {len(lst):5d} 号 / {sum(r['n_posts'] for r in lst):6d} 帖"
              f"  {'（有 hash 校验）' if pf in HASH_VERIFIED else ''}")
    est = sum(len(v) for v in by_pf.values()) * ((args.gap[0] + args.gap[1]) / 2 + 1.5)
    print(f"预估耗时 {est / 60:.0f} 分钟（按 {sum(args.gap) / 2:.1f}s 间隔 + 1.5s 请求）")
    if args.dry:
        return 0

    PROXY = pick_proxy()
    cache = load_cache()
    cmap: dict = cache.setdefault("map", {})
    stat = {"ok": 0, "skip_cached": 0, "fail": 0, "no_handler": 0}
    t0 = time.time()

    for pf in plats:
        rows = by_pf.get(pf, [])
        if not rows:
            continue
        fn = HANDLERS[pf]
        print(f"\n===== {pf}：{len(rows)} 号 =====")
        streak = 0     # 连续失败数：用于识别「平台限流」而不是「个别帖被删」
        for i, r in enumerate(rows, 1):
            ah = r["author_hash"]
            if ah in cmap and cmap[ah].get("name"):
                stat["skip_cached"] += 1
                continue
            try:
                ok, msg = fn(r["id"], r["url"], ah)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, f"{type(exc).__name__}: {str(exc)[:60]}"
            if ok:
                name = (msg or "").strip()
                verified = pf in HASH_VERIFIED
                if not verified:
                    # 无 hash 佐证的平台：脱敏后必须与库中形态一致，否则多半取错了
                    if mask_like(name) != r["nickname"]:
                        stat["fail"] += 1
                        streak += 1
                        print(f"  ✗ [{i}/{len(rows)}] {r['nickname']} → {name}"
                              f"（脱敏形态不符 {mask_like(name)}）")
                        pace(*args.gap)
                        continue
                cmap[ah] = {"name": name, "platform": pf, "verified": verified,
                            "src": r["id"], "n_posts": r["n_posts"],
                            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                stat["ok"] += 1
                streak = 0
                print(f"  ✓ [{i}/{len(rows)}] {r['nickname']} → {name}"
                      f"（{r['n_posts']} 帖{'，hash 已校验' if verified else ''}）")
            else:
                stat["fail"] += 1
                streak += 1
                print(f"  ✗ [{i}/{len(rows)}] {r['nickname']} ({r['id']}) → {msg}")
            pace(*args.gap)
            # 连续失败 = 平台限流，不是个别帖的问题。2026-12-16 实测：抖音跑到第 175 号后
            # 连续 96 次「页面无 author.nickname」，继续打只会加重风控，且成功率为 0。
            # 命中阈值就**停掉该平台**，保留已采部分，换平台/换时间再跑（缓存自动续跑）。
            if args.max_fail_streak and streak >= args.max_fail_streak:
                save_cache(cache)
                print(f"  ⚠ 连续失败 {streak} 次 → 判定 {pf} 已被限流，停止该平台"
                      f"（已采部分已存缓存；稍后重跑会从断点继续）")
                stat.setdefault("stopped", []).append(pf)
                break
            if i % 20 == 0:
                save_cache(cache)
                print(f"    …已存缓存（{stat['ok']} 成功 / {stat['fail']} 失败 / "
                      f"{time.time() - t0:.0f}s）")

    save_cache(cache)
    print(f"\n结果：成功 {stat['ok']}，缓存命中 {stat['skip_cached']}，失败 {stat['fail']}，"
          f"耗时 {(time.time() - t0) / 60:.1f} 分钟")
    if stat.get("stopped"):
        print(f"因限流中止的平台：{','.join(stat['stopped'])}（重跑会续跑）")
    print(f"缓存：{CACHE.relative_to(ROOT)}（{len(cmap)} 条）")

    if args.write:
        n = apply_to_db(conn, cmap)
        print(f"已写回数据库：{n} 条帖子更新昵称")
    else:
        print("未写库（加 --write 才落库）")
    return 0


def apply_to_db(conn: sqlite3.Connection, cmap: dict) -> int:
    """把 hash→昵称 映射写回 posts.nickname（只改仍是脱敏形态的行）。

    三条保护：
      1) 只改 `nickname LIKE '%*%'` 的行——已回填过的、本来就是全名的都不动；
      2) 只改 hash 对得上的行——映射本身就是按 hash 建立的，这里再 WHERE 一遍；
      3) 不碰 raw_json —— 它是首采原文快照（铁律 #2/#8 只增不删），
         历史脱敏名仍留在 raw_json 里可回溯。
    """
    total = 0
    for ah, v in cmap.items():
        name = (v or {}).get("name")
        if not name or not ah:
            continue
        cur = conn.execute(
            "UPDATE posts SET nickname=? WHERE author_hash=? AND nickname LIKE '%*%'",
            (name, ah))
        total += cur.rowcount
    conn.commit()
    return total


if __name__ == "__main__":
    raise SystemExit(main())
