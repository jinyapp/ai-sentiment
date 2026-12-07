"""内容与口径体检（2026-12-07）：把「正文是不是真的缺」「分析是不是真的漏」量出来。

为什么另起一个脚本：此前的两个「待优化」是用错口径量出来的——
  ① 「抖音 37%/微博 19% 正文 <40 字」把「打卡类真短帖」和「被截断」混为一谈；
  ② 「分析覆盖率 75%」的分母把非属地帖也算进去了，而非属地帖本来就不送分析。
两条都被当成采集缺陷追了几天。这个脚本按「能说明问题的量」重算一遍：
  截断率看省略号/展开标记，分析覆盖率看属地/非属地分开的口径。

用法：
    python scripts/content_health.py            # 近 14 天
    python scripts/content_health.py --days 7
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

from db import get_conn  # noqa: E402

TRUNC_LIKE = ("%...%", "%…%", "%展开%", "%全文%")
SHORT = 40          # 正文不满这个字数才需要看「是不是被截断」


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    args = ap.parse_args()
    since = (date.today() - timedelta(days=args.days)).isoformat()
    conn = get_conn()
    try:
        print(f"== 内容与口径体检（{since} 起，近 {args.days} 天）==\n")

        print("① 分析覆盖率（口径必须分开看）")
        for label, cond in (("属地帖", "p.is_local = 1"),
                            ("非属地帖", "COALESCE(p.is_local,0) != 1"),
                            ("台账全部帖", "1=1")):
            r = conn.execute(f"""SELECT COUNT(*) n,
                       SUM(CASE WHEN a.post_id IS NOT NULL THEN 1 ELSE 0 END) done
                  FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
                 WHERE p.published_at >= ? AND {cond}""", (since,)).fetchone()
            n, done = r["n"] or 0, r["done"] or 0
            rate = f"{done / n * 100:5.1f}%" if n else "    -"
            print(f"   {label:<8} {n:>6} 帖  已判 {done:>6}  {rate}")
        print("   注：非属地帖按设计不送分析（只入库、不进热帖候选与口径统计），\n"
              "       所以「全部帖」的覆盖率天然偏低，不能当缺陷读。\n")

        print("② 正文完整性（只看「短帖里有没有截断痕迹」）")
        for plat in ("dy", "wb", "xhs", "site", "tt"):
            r = conn.execute(f"""SELECT COUNT(*) n,
                       SUM(CASE WHEN LENGTH(TRIM(COALESCE(content,''))) < {SHORT}
                                THEN 1 ELSE 0 END) short,
                       SUM(CASE WHEN LENGTH(TRIM(COALESCE(content,''))) < {SHORT}
                                 AND ({' OR '.join(f"content LIKE '{x}'" for x in TRUNC_LIKE)})
                                THEN 1 ELSE 0 END) trunc
                  FROM posts WHERE platform=? AND is_local=1 AND published_at >= ?""",
                             (plat, since)).fetchone()
            n, short, trunc = r["n"] or 0, r["short"] or 0, r["trunc"] or 0
            if not n:
                continue
            print(f"   {plat:<5} {n:>5} 帖  短帖 {short:>4}（{short / n * 100:4.1f}%）"
                  f"  带截断标记 {trunc:>3}")
        print("   注：短帖多属打卡/话题类真短帖（「晚安💤快来太原！」这类），\n"
              "       真正被截断的看最后一列，14 天里是个位数。\n")

        print("③ 采集断档（有日报却零帖的日子）")
        rows = conn.execute("""SELECT d, SUM(n) n FROM (
                    SELECT substr(published_at,1,10) d, COUNT(*) n FROM posts
                     WHERE published_at >= ? GROUP BY d) GROUP BY d ORDER BY d""",
                            (since,)).fetchall()
        have = {r["d"]: r["n"] for r in rows}
        d0 = date.fromisoformat(since)
        gaps = []
        for i in range(args.days + 1):
            d = (d0 + timedelta(days=i)).isoformat()
            if d > date.today().isoformat():
                break
            if have.get(d, 0) == 0:
                gaps.append(d)
        print("   " + ("、".join(gaps) if gaps else "无零帖日"))
        if gaps:
            print("   注：零帖日先查机器是否休眠（任务 WakeToRun）与出口是否可用，"
                  "不是平台没内容。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())