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

from db import bump_post_stats, get_conn, log_run  # noqa: E402

BLOCK_HINTS = (".mp4", ".m3u8", "/media/", ".webp", ".jpeg", ".jpg", ".png", ".gif")


def _candidates(conn, top: int, days: int, min_heat: int) -> list[str]:
    """近 N 天属地热帖 Top N（与 hot_items_by_platform 同口径：热度≥min_heat）。"""
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT id, (liked_count + comment_count + share_count) AS hot
             FROM posts
            WHERE platform = 'dy' AND COALESCE(is_local, 1) = 1
              AND published_at >= ? AND (liked_count + comment_count + share_count) >= ?
            ORDER BY hot DESC LIMIT ?""", (cutoff, min_heat, top)).fetchall()
    return [str(r["id"]).split(":", 1)[1] for r in rows]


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
        ids = _candidates(conn, args.top, args.days, args.min_heat)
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
