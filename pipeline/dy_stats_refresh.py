"""抖音互动数刷新（2026-12-03）：用 CDP 打开视频页，截页面自己发的 detail 响应。

为什么需要这个文件：
  MediaCrawler 的 douyin detail 走 httpx，需要 x-secsdk-web-signature（浏览器 JS 现算），
  httpx 侧拿不到 → `get_aweme_detail` 一律返回 None（vendor 里 2026-11-16 已有注释）。
  后果：7 天热帖刷新对抖音只能刷到评论，点赞/评论/分享数永远不更新——
  「热度 6 的投诉帖后来爆了」在报告里永远是 6；run_log 只写 new_posts=0，看起来像正常空跑。

做法：
  在已登录的常开 Chrome（config/cdp.yaml，9222）里新开一个标签页打开
  https://www.douyin.com/video/<id>，页面自身会用合规签名请求
  /aweme/v1/web/aweme/detail/，我们只听这条响应、取 statistics：
  digg_count / comment_count / share_count / collect_count。
  媒体（mp4/m3u8/图片）请求一律 abort，省流量；标签页用完即关。

  bump 仍走 db.bump_post_stats：只升不降（MAX），刷新时刻记 stats_refreshed_at。

运行环境：必须用 MediaCrawler 的 venv（只有它有 playwright）：
  vendor/MediaCrawler/.venv/Scripts/python.exe pipeline/dy_stats_refresh.py --ids 123,456
  vendor/MediaCrawler/.venv/Scripts/python.exe pipeline/dy_stats_refresh.py --top 15
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

from db import bump_post_stats, get_conn, log_run, now_iso  # noqa: E402

BLOCK_HINTS = (".mp4", ".m3u8", "/media/", ".webp", ".jpeg", ".jpg", ".png", ".gif")


def _candidates(conn, top: int, days: int, min_heat: int,
                gap_top: int = 0, gap_hours: int = 24) -> list[str]:
    """候选 = 近 N 天属地热帖 Top N + 近 gap_hours 小时「没读过数」的属地帖。

    2026-12-10 第二段改造：原来只取热帖（热度≥min_heat），于是入库时数字小的帖
    永远进不了候选，热度永远冻在首采值——这是「89% 低热度」的一半成因。
    现在补一条「gap 通道」：近 24 小时发布、属地、stats_refreshed_at 为空的帖，
    最多 gap_top 条，新帖优先。热帖通道保持不变（那批是报告主榜的来源）。
    """
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT id, (liked_count + comment_count + share_count) AS hot
             FROM posts
            WHERE platform = 'dy' AND COALESCE(is_local, 1) = 1
              AND published_at >= ? AND (liked_count + comment_count + share_count) >= ?
            ORDER BY hot DESC LIMIT ?""", (cutoff, min_heat, top)).fetchall()
    ids = [str(r["id"]).split(":", 1)[1] for r in rows]

    if gap_top > 0:
        since = (datetime.now() - timedelta(hours=gap_hours)).strftime("%Y-%m-%d %H:%M:%S")
        rows2 = conn.execute(
            """SELECT id FROM posts
                WHERE platform = 'dy' AND COALESCE(is_local, 1) = 1
                  AND replace(published_at, 'T', ' ') >= ?
                  AND (COALESCE(stats_refreshed_at, '') = ''
                       OR replace(stats_refreshed_at, 'T', ' ') < ?)
                ORDER BY published_at DESC LIMIT ?""",
            (since, since, gap_top)).fetchall()
        seen = set(ids)
        for r in rows2:
            mid = str(r["id"]).split(":", 1)[1]
            if mid not in seen:
                seen.add(mid)
                ids.append(mid)
    return ids


def _fetch_stats(page, uid: str, timeout_ms: int, wait_ms: int) -> dict | None:
    """打开视频页，截 aweme/detail 响应；返回 statistics 或 None。"""
    got: list[dict] = []

    def on_resp(r):
        if "aweme/detail" in r.url and not got:
            try:
                got.append(r.json())
            except Exception:
                pass

    page.on("response", on_resp)
    page.route("**/*", lambda r: r.abort()
               if any(h in r.request.url for h in BLOCK_HINTS) else r.continue_())
    page.goto(f"https://www.douyin.com/video/{uid}", wait_until="domcontentloaded",
              timeout=timeout_ms)
    # 等页面发出 detail 请求（多数 1~2s，最多等 wait_ms）
    waited = 0
    while not got and waited < wait_ms:
        page.wait_for_timeout(500)
        waited += 500
    if not got:
        return None
    detail = got[0].get("aweme_detail") or {}
    st = detail.get("statistics") or {}
    if not st:
        return None
    return {"liked_count": int(st.get("digg_count") or 0),
            "comment_count": int(st.get("comment_count") or 0),
            "share_count": int(st.get("share_count") or 0),
            "collect_count": int(st.get("collect_count") or 0)}


def main() -> int:
    ap = argparse.ArgumentParser(description="抖音互动数刷新（CDP 页面内签名）")
    ap.add_argument("--ids", default=None, help="逗号分隔的 aweme id（不给则按 --top 选）")
    ap.add_argument("--top", type=int, default=15, help="不传 --ids 时取近 7 天属地热帖 Top N")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--min-heat", type=int, default=100)
    ap.add_argument("--gap-top", type=int, default=40,
                    help="额外补采「近 --gap-hours 小时没读过数」的属地帖上限（0=关）")
    ap.add_argument("--gap-hours", type=int, default=24)
    ap.add_argument("--port", type=int, default=9222, help="CDP 调试端口")
    ap.add_argument("--sleep", type=float, default=4.0, help="每帖间隔秒数（节流）")
    ap.add_argument("--timeout", type=int, default=30000, help="单页加载超时毫秒")
    ap.add_argument("--wait", type=int, default=8000, help="等 detail 响应的上限毫秒")
    ap.add_argument("--dry-run", action="store_true", help="只抓不写库")
    args = ap.parse_args()

    conn = get_conn()
    if args.ids:
        ids = [s.strip() for s in args.ids.split(",") if s.strip()]
    else:
        ids = _candidates(conn, args.top, args.days, args.min_heat,
                          args.gap_top, args.gap_hours)
    if not ids:
        print("[dy-stats] 无候选")
        conn.close()
        return 0

    from playwright.sync_api import sync_playwright  # 只有 MC venv 有

    ok = bumped = 0
    detail_rows: list[str] = []
    t0 = time.time()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        for i, uid in enumerate(ids, 1):
            stats = None
            for attempt in (1, 2):
                page = None
                try:
                    page = ctx.new_page()
                    stats = _fetch_stats(page, uid, args.timeout, args.wait)
                    break
                except Exception as e:  # 标签页被清扫/超时：重开一次
                    print(f"[dy-stats] {i}/{len(ids)} {uid} 第 {attempt} 次失败：{type(e).__name__}")
                finally:
                    try:
                        if page:
                            page.close()
                    except Exception:
                        pass
            if not stats:
                detail_rows.append(f"{uid}:miss")
                continue
            ok += 1
            if not args.dry_run and bump_post_stats(conn, {"id": f"dy:{uid}", **stats}):
                bumped += 1
                detail_rows.append(f"{uid}:{stats['liked_count']}/{stats['comment_count']}")
            else:
                detail_rows.append(f"{uid}:same")
                # 2026-12-10：读到了就记刷新时刻，哪怕数字没变。bump_post_stats 只在
                # 数字变大时才写 stats_refreshed_at，真·0 互动（或本来就很热、数字没动）
                # 的帖会永远留在候选里，每晚重来一遍。
                if not args.dry_run:
                    conn.execute("UPDATE posts SET stats_refreshed_at = ? WHERE id = ?",
                                 (now_iso(), f"dy:{uid}"))
            if i < len(ids) and args.sleep:
                time.sleep(args.sleep)
        conn.commit()

    if not args.dry_run:
        log_run(conn, "dy_stats",
                f"ids={len(ids)} ok={ok} bump={bumped} "
                f"sec={time.time() - t0:.0f} {' '.join(detail_rows[:8])}")
    conn.close()
    print(f"[dy-stats] ids={len(ids)} ok={ok} bump={bumped} "
          f"{'DRY' if args.dry_run else ''} 用时 {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
