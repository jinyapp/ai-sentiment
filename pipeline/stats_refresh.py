"""互动数补读（2026-12-10）：把「从没读过数」的属地帖补读一遍。

背景（评估报告 89% 低热度的真正成因）：
  posts 的 likes/comments/share 只在【首次入库】和【重采同一帖】时写，而重采只发生在
  「已经热的帖子」身上（hot 刷新、dy_stats 的候选都按热度排序）。于是形成一个闭环：
  入库时数字低 → 永远不在候选里 → 永远不刷新 → 报告里永远低。
  实测近 3 天属地帖：wb 94%、dy 91%、tt 100%、xhs 95% 的 stats_refreshed_at 是空的。

  这直接污染了报告的口径：近 30 天 1530 条属地负面里 1205 条 heat<30，其中 1074 条
  （89%）从未读过数。豪生公寓火灾那批帖，库里一组热度 13/14/17，同事件刷新过的一组
  1451/341/239——差的不是火不火，是读没读。所以「低热度」不能直接拿来当门槛依据。

本脚本做的最小闭环（v1 只覆盖微博）：
  1. 选候选：近 N 天属地帖，stats_refreshed_at 为空或早于 --stale-hours；
  2. 微博走 https://m.weibo.cn/statuses/extend?id=<mid>（纯 HTTP，0.3 秒/帖，
     不用浏览器、不用 cookie，实测返回 attitudes/comments/reposts 三个数）；
  3. 写库走【无条件记刷新时刻】的语义（见 _write_back）——不是 db.bump_post_stats：
     那个只在数字变大时更新，真·0 互动的帖会被反复选中、永远刷不干净，
     而且永远分不清「读到 0」和「没读过」。这里改成「读到了就记时刻，数字只升不降」。

未覆盖（v2 再议）：dy 走 CDP（4 秒/帖，已有 dy_stats_refresh.py，候选同样只看热帖，
  要改的是它的 _candidates）；tt 要解析 trending 页；xhs 要签名。site 是自家站点抓取，
  本来就没有互动数，不参与。

用法：
  .venv\\Scripts\\python.exe pipeline/stats_refresh.py --dry-run --limit 20
  .venv\\Scripts\\python.exe pipeline/stats_refresh.py --days 3 --limit 150
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

from db import get_conn, log_run, now_iso  # noqa: E402

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")
WB_API = "https://m.weibo.cn/statuses/extend?id={mid}"
TT_HOT_BOARD = "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"


def _tt_hot_board(timeout: int = 15) -> dict[str, int]:
    """头条热榜一次拉全：{ClusterIdStr: HotValue}（50 条，一次请求）。

    头条这条路和微博不一样：热榜帖的赞/评/转在采集源头就是写死的 0（TrendRadar 只存
    title/rank/url，没有互动数），文章页 HTML 里也没有计数，搜索接口现在返回空。
    平台真正给的是榜单热度 HotValue（百万量级），所以这里写 hot_value 列，
    不动 liked/comment/share——混进 heat 会把所有 tt 帖一次性抬成「超高热度」。
    """
    req = urllib.request.Request(
        TT_HOT_BOARD,
        headers={"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/131.0.0.0 Safari/537.36"),
                 "Referer": "https://www.toutiao.com/"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return {}
    out: dict[str, int] = {}
    for it in (data.get("data") or []):
        cid = str(it.get("ClusterIdStr") or "")
        try:
            hv = int(it.get("HotValue") or 0)
        except Exception:
            hv = 0
        if cid and hv > 0:
            out[cid] = hv
    return out


def _refresh_tt(conn, days: int, dry_run: bool) -> tuple[int, int, int]:
    """把热榜帖的 HotValue 落库。返回 (榜上条数, 库里匹配到, 实际更新)。"""
    board = _tt_hot_board()
    if not board:
        print("[stats][tt] 热榜接口无数据（可能被风控），本轮跳过")
        return 0, 0, 0
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    ids = [f"tt:{k}" for k in board]
    hit = 0
    upd = 0
    for pid in ids:
        cid = pid.split(":", 1)[1]
        row = conn.execute(
            "SELECT 1 FROM posts WHERE id = ? AND replace(published_at,'T',' ') >= ?",
            (pid, since)).fetchone()
        if not row:
            continue
        hit += 1
        if dry_run:
            continue
        cur = conn.execute(
            "UPDATE posts SET hot_value = ?, stats_refreshed_at = ? "
            "WHERE id = ? AND COALESCE(hot_value, 0) <> ?",
            (board[cid], now_iso(), pid, board[cid]))
        if cur.rowcount:
            upd += 1
    conn.commit()
    print(f"[stats][tt] 热榜 {len(board)} 条 → 库里近 {days} 天匹配 {hit} 帖，"
          f"热度值更新 {upd} 帖{' DRY' if dry_run else ''}")
    return len(board), hit, upd


def _candidates(conn, hours: int, limit: int, stale_hours: int,
                only_neg: bool = False) -> list[dict]:
    """近 N 小时属地帖里，计数从未读过、或读得太久的那批（新帖优先）。

    only_neg：只挑「已被判为属地负面」的帖——回填历史用。判断报告口径时真正影响结论的
    就是这批（近 30 天 1533 条里 1256 条从未读过数），普通帖可以先放着。
    """
    since = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    stale = (datetime.now() - timedelta(hours=stale_hours)).strftime("%Y-%m-%d %H:%M:%S")
    join = ("JOIN analyses a ON a.post_id = posts.id "
            "AND a.sentiment = 'neg' AND a.is_local_issue = 1") if only_neg else ""
    rows = conn.execute(
        f"""SELECT posts.id, posts.platform, posts.url, posts.published_at,
                   posts.liked_count, posts.comment_count, posts.share_count
             FROM posts {join}
            WHERE posts.platform = 'wb'
              AND COALESCE(posts.is_local, 1) = 1
              AND replace(posts.published_at, 'T', ' ') >= ?
              AND (COALESCE(posts.stats_refreshed_at, '') = ''
                   OR replace(posts.stats_refreshed_at, 'T', ' ') < ?)
            ORDER BY posts.published_at DESC
            LIMIT ?""", (since, stale, limit)).fetchall()
    return [dict(r) for r in rows]


def _fetch_wb(mid: str, timeout: int = 12) -> dict | None:
    """读一条微博的互动数；返回 {'liked_count','comment_count','share_count'} 或 None。"""
    req = urllib.request.Request(
        WB_API.format(mid=mid),
        headers={"User-Agent": UA, "Referer": "https://m.weibo.cn/",
                 "X-Requested-With": "XMLHttpRequest",
                 "Accept": "application/json, text/plain, */*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return None
    d = data.get("data") or {}
    if not isinstance(d, dict) or "attitudes_count" not in d:
        return None
    return {"liked_count": int(d.get("attitudes_count") or 0),
            "comment_count": int(d.get("comments_count") or 0),
            "share_count": int(d.get("reposts_count") or 0)}


def _write_back(conn, pid: str, stats: dict) -> bool:
    """记刷新时刻（无论数字有无变化），数字只升不降。返回数字是否变高。"""
    cur = conn.execute(
        """UPDATE posts
              SET liked_count   = MAX(liked_count, ?),
                  comment_count = MAX(comment_count, ?),
                  share_count   = MAX(share_count, ?),
                  stats_refreshed_at = ?
            WHERE id = ?""",
        (stats["liked_count"], stats["comment_count"], stats["share_count"],
         now_iso(), pid))
    return cur.rowcount > 0


def main() -> int:
    ap = argparse.ArgumentParser(description="属地帖互动数补读（v1: 微博）")
    ap.add_argument("--days", type=int, default=3, help="只补近 N 天发布的帖")
    ap.add_argument("--limit", type=int, default=150, help="本轮最多读多少帖")
    ap.add_argument("--stale-hours", type=int, default=6, help="读过的超过 N 小时可重读")
    ap.add_argument("--sleep", type=float, default=0.4, help="每帖间隔秒数（节流）")
    ap.add_argument("--dry-run", action="store_true", help="只读不写库")
    ap.add_argument("--only-neg", action="store_true",
                    help="只补「属地负面」帖（回填历史口径用）")
    ap.add_argument("--platforms", default="wb,tt", help="要补的平台，逗号分隔（wb,tt）")
    args = ap.parse_args()
    plats = {s.strip() for s in args.platforms.split(",") if s.strip()}

    if "tt" in plats:
        _refresh_tt(get_conn(), args.days, args.dry_run)
        # _refresh_tt 自己开的连接已随函数结束而关闭

    conn = get_conn()
    if "wb" not in plats:
        conn.close()
        return 0
    cands = _candidates(conn, args.days * 24, args.limit, args.stale_hours, args.only_neg)
    if not cands:
        print("[stats] 无候选（近 %d 天属地微博均已读过）" % args.days)
        conn.close()
        return 0

    print(f"[stats] 候选 {len(cands)} 帖（近 {args.days} 天、属地{'负面' if args.only_neg else ''}、"
          f"未读或超 {args.stale_hours}h）")
    ok = miss = bumped = rose0 = 0
    t0 = time.time()
    samples: list[str] = []
    for i, p in enumerate(cands, 1):
        mid = str(p["id"]).split(":", 1)[-1]
        st = _fetch_wb(mid)
        if not st:
            miss += 1
            if len(samples) < 8:
                samples.append(f"{mid}:miss")
        else:
            ok += 1
            old = (p["liked_count"], p["comment_count"], p["share_count"])
            new = (st["liked_count"], st["comment_count"], st["share_count"])
            if not args.dry_run and _write_back(conn, p["id"], st):
                bumped += 1
            if new > old:
                rose0 += 1
                if len(samples) < 8:
                    samples.append(f"{mid}:{'/'.join(map(str, old))}->{'/'.join(map(str, new))}")
        if i % 25 == 0:
            conn.commit()
            print(f"  {i}/{len(cands)} ok={ok} miss={miss} 升数={rose0} "
                  f"{time.time() - t0:.0f}s")
        if args.sleep and i < len(cands):
            time.sleep(args.sleep)
    conn.commit()

    cost = time.time() - t0
    print(f"[stats] 读完 {len(cands)} 帖：命中 {ok}、失败 {miss}、数字变高 {rose0}、"
          f"用时 {cost:.0f}s（{cost / max(len(cands), 1):.2f}s/帖）"
          f"{' DRY' if args.dry_run else ''}")
    if samples:
        print("[stats] 样例 " + " ".join(samples))
    if not args.dry_run:
        log_run(conn, "stats_refresh",
                f"n={len(cands)} ok={ok} miss={miss} up={rose0} sec={cost:.0f}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())