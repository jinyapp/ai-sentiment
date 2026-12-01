"""清扫 CDP Chrome 里残留的平台标签页（2026-10-22）。

背景与实测数据见 pipeline/tab_sweeper.py。本脚本只是命令行入口。

用法：
    python scripts/close_stray_tabs.py            # 关掉所有平台标签（保留空白页）
    python scripts/close_stray_tabs.py --dry-run  # 只列出不关
    python scripts/close_stray_tabs.py --keep-weibo   # 只关抖音等（调试用）
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))

from tab_sweeper import DOMAINS, close_stray, list_pages  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="清扫 CDP Chrome 残留平台标签页")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-weibo", action="store_true", help="保留微博标签（调试用）")
    a = ap.parse_args()
    doms = [d for d in DOMAINS if not (a.keep_weibo and d == "weibo.com")]
    total = len(list_pages())
    if not total:
        print("[tabs] CDP 未运行或没有页面")
        return 0
    if a.dry_run:
        print(f"[tabs] 当前页面 {total} 个，其中平台标签：")
    n = close_stray(domains=doms, dry_run=a.dry_run)
    if not a.dry_run:
        print(f"[tabs] 关闭 {n} 个 / 原有 {total} 个页面"
              + ("" if n else "（无残留）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
