"""crawl_full._run 全流程冒烟测试（桩替身，不碰真实网络/DB/logs）。

背景（2026-09-16 事故）：T3 顺序前置改造漏上移 `crawl_stats`/`soft_stopped` 初始化，
`py_compile` 通过但运行时 NameError，00:00 全量批崩在 T3 收尾（属地批/剪枝/分析/简报
全没跑）。本测试用桩替身把 `_run` 完整跑一遍，**专抓这一类"编译过、跑起来炸"的流程错误**。

用法：
  python scripts/verify_crawl_full_smoke.py     # 全 PASS 退出码 0
原则：只 patch `crawl_full` 模块命名空间内的导入符号；不写库、不发邮件、不取真锁。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

import crawl_full  # noqa: E402

calls: list[str] = []


def _rec(name):
    def f(*a, **k):
        calls.append(name)
        return None
    return f


def fake_crawl(pf, kws, max_comments=0, stats_out=None, **k):
    calls.append(f"crawl:{pf}")
    if stats_out is not None:
        stats_out.update({"chunks_done": 1, "chunks_total": 1})
    return 0


def fake_ingest(conn, pf):
    calls.append(f"ingest:{pf}")
    return (3, 20)   # 3 新帖 20 评论


def fake_prune(conn, new_ids, start, end, keep_filter=None):
    calls.append("prune")
    return {"kept": len(new_ids), "dropped": 0}


def fake_backfill(conn, new_ids, platforms, max_comments=0):
    calls.append("comment_backfill")
    return {"wb": {"ids": 2, "new_comments": 5}}


def fake_hot_by_platform(conn, per_platform=30):
    calls.append("hot_items")
    return {"wb": ["wb:1", "wb:2"], "tt": ["tt:1"]}


def fake_neg_ids(conn, per_platform=20):
    return {"wb": ["wb:3"]}


def fake_crawl_by_ids(pf, ids, max_comments=0, stats_out=None, **k):
    calls.append(f"crawl_by_ids:{pf}")
    if stats_out is not None:
        stats_out.update({"chunks_done": 1, "chunks_total": 1})
    return 0


def fake_push(conn, kind, start, end, crawl_stats, prune, hot_stats, **k):
    calls.append("push_brief")
    # 简报层要的键都在（昨夜事故的另一类隐患：键缺失要到推送层才炸）
    assert isinstance(crawl_stats, dict), "crawl_stats 必须是 dict"
    assert f"wb_t3" in " ".join(crawl_stats), f"T3 统计应并入 crawl_stats，实际 {crawl_stats.keys()}"


class FakeConn:
    def execute(self, *a, **k):
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    def commit(self):
        pass


def main() -> int:
    # ---- 打桩：替换 crawl_full 命名空间里的全部外部依赖 ----
    crawl_full.crawl = fake_crawl
    crawl_full.crawl_by_ids = fake_crawl_by_ids
    crawl_full.ingest_platform = fake_ingest
    crawl_full.crawl_t3_hot_topics = lambda platforms, conn, **k: (
        calls.append("t3_wb") or {"wb": {"rc": 0, "new_posts": 1, "new_comments": 0, "topics": 15}})
    crawl_full.crawl_t3_dy_topics = lambda conn, **k: (
        calls.append("t3_dy") or {"dy": {"rc": 0, "new_posts": 1, "new_comments": 0, "topics": 15}})
    crawl_full.run_comment_backfill = fake_backfill
    crawl_full.acquire_lock = _rec("lock")
    crawl_full.release_lock = _rec("unlock")
    crawl_full.log_run = _rec("log_run")
    crawl_full.get_conn = lambda: FakeConn()
    crawl_full.all_post_ids = lambda conn: set()
    crawl_full.new_post_ids = lambda conn, snap: ["wb:1", "wb:2", "wb:3"]
    crawl_full.prune_posts = fake_prune
    crawl_full.hot_items_by_platform = fake_hot_by_platform
    crawl_full.negative_refresh_ids = fake_neg_ids
    crawl_full.push_batch_brief = fake_push
    crawl_full.shudi_words = lambda: ["太原"]
    crawl_full.shudi_words_daily = lambda: ["太原"]
    crawl_full.platforms_from_topics = lambda: ["wb"]
    crawl_full.max_comments_from_topics = lambda: 10
    crawl_full.full_soft_stop_hit = lambda: False
    crawl_full.last_risk_marker = lambda pf: None
    crawl_full.is_shudi_text = lambda text: True

    # ---- 跑 _run（dry-run=False，走完整 analyze 子进程？不行——桩掉 subprocess）----
    # 注意：_run 内部是函数级 `from application_layer import run_application_layer`，
    # 必须桩 application_layer 模块本身，patch crawl_full 命名空间无效（本测试踩过）。
    crawl_full.subprocess.run = lambda *a, **k: SimpleNamespace(returncode=0)
    import application_layer  # noqa: E402
    application_layer.run_application_layer = lambda conn: {"tagged": 3}

    args = SimpleNamespace(dry_run=False, no_send=True, platforms="wb", start=None,
                           end=None, hot_top=30, refresh_neg=20, no_t3=False)
    start = datetime(2026, 9, 15, 0, 0, 0)
    end = datetime(2026, 9, 16, 0, 0, 0)
    rc = crawl_full._run(args, start, end)

    must_have = ["t3_wb", "t3_dy", "crawl:wb", "ingest:wb", "prune",
                 "comment_backfill", "crawl_by_ids:wb", "push_brief"]
    missing = [m for m in must_have if m not in calls]
    print("CALLS:", " ".join(calls))
    print("RC:", rc, "| MISSING:", missing or "none")

    # 顺序断言：T3 必须先于属地词批（2026-09-15 前置改造的回归保护）
    assert calls.index("t3_wb") < calls.index("crawl:wb"), "T3 应排在属地词批之前"
    assert rc == 0, f"_run 退出码应为 0，实际 {rc}"
    assert not missing, f"缺少关键步骤：{missing}"
    print("SMOKE: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
