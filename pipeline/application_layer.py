# coding=utf-8
"""
应用层入库后处理：内容打标 + 负面预警（AND 规则）。

实现新需求 19 条指令（xlsx《太原舆情系统爬取配置方案（监测+分析最终版·双层爬取架构+热点主题词库）》）：
  #10  场景词 AND 负面信号词 → 负面预警        -> warnings 表
  #11  场景词给数据打场景类别标签              -> post_tags(tag_type='scene')
  #15  谐音/错字/拼音变体同权重 + 归一统计     -> tag_value / 预警词一律存【标准词】
  #18  热点主题打标（109 词，多标签）          -> post_tags(tag_type='hot_topic')
  内容分类标签库（21 标签）                   -> post_tags(tag_type='category')

匹配规则：
  - 中文词：精确子串匹配
  - 纯字母/字母数字词（拼音、拼音缩写、英文缩写）：忽略大小写 + 两侧须为非字母数字边界，
    防止嵌在英文单词内误中（如 "Taiyuan" 不命中 "Taiyuanmall" 之外的词内嵌）
  - 预警触发 = 同一帖子正文【至少 1 个场景词】AND【至少 1 个负面信号词】同时命中
    （词库匹配逻辑列："入库后处理：与场景词同时命中触发预警（AND右侧），不参与抓取判定"）；
    拼音缩写三形态（wtm/WTM/Wtm）、数字双版本（地铁1号线/地铁一号线）均已在词库内物化为独立行，
    无需程序再展开
  - 仅扫描帖子正文 posts.content；评论扫描待 comment_collector 接通后按同规则扩展

幂等：每次运行对处理到的帖子先删旧 tag/warning 再重建，可安全重复运行；
state 存 app_layer.last_run，run_log 记 kind='app_layer'。
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from typing import Dict, List, Optional, Tuple

# 确保项目根目录在路径中（与 weekly_review.py 一致）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 计划任务 GBK(cp936) 控制台守卫（运维笔记 #23）：不可编码字符降级为 ?
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

from pipeline.db import get_db, log_run, now_iso  # noqa: E402
from pipeline.keyword_utils import load_wordlib  # noqa: E402

_ALNUM_WORD = re.compile(r"[A-Za-z0-9]+")


def _compile(entries: List[dict]) -> List[Tuple[dict, "re.Pattern"]]:
    """为一组词库条目预编译匹配 pattern，返回 [(entry, pattern), ...]。"""
    out = []
    for e in entries:
        w = e["word"]
        if _ALNUM_WORD.fullmatch(w):
            # 纯拼音/缩写：忽略大小写 + 非字母数字边界
            pat = re.compile(r"(?<![0-9A-Za-z])" + re.escape(w) + r"(?![0-9A-Za-z])",
                             re.IGNORECASE)
        else:
            pat = re.compile(re.escape(w))
        out.append((e, pat))
    return out


def _hits(text: str, compiled: List[Tuple[dict, "re.Pattern"]]) -> Dict[str, str]:
    """返回 {标准词: 分类}——同一标准词的多个变体行只记一次（取先出现的分类）。"""
    d: Dict[str, str] = {}
    for e, pat in compiled:
        if pat.search(text):
            d.setdefault(e["standard_word"], e["category"])
    return d


class ApplicationLayer:
    """三套打标器 + 负面预警检测器，持有预编译词库 pattern。"""

    def __init__(self) -> None:
        self.hot = load_wordlib("hot")          # 109
        self.scene = load_wordlib("scene")      # 148
        self.neg = load_wordlib("neg")          # 160
        self.category = load_wordlib("category")  # 21
        self._c_hot = _compile(self.hot)
        self._c_scene = _compile(self.scene)
        self._c_neg = _compile(self.neg)
        self._c_category = _compile(self.category)

    def process_all(self, conn: sqlite3.Connection,
                    dry_run: bool = False,
                    limit: Optional[int] = None,
                    since: Optional[str] = None) -> dict:
        """单遍处理帖子打标 + 负面预警（AND）。

        幂等：对处理到的帖子先 DELETE 旧行再重建；limit 仅抽样验证用。
        since（本地时间串，来自 state app_layer.last_run）非 None 时只处理：
          - collected_at >= since 的新帖（本批/本日新增）；
          - 尚无任何 tag 的帖（历史遗留/中断自愈兜底）；
        否则全表处理（手动 --dry-run / --limit 抽样用）。
        返回 stats: {posts, hot_topic, scene, category, warnings, warn_posts}
        """
        sql = "SELECT id, content, platform FROM posts"
        params: List = []
        if since:
            sql += (" WHERE collected_at >= ? "
                    " OR id NOT IN (SELECT post_id FROM post_tags)")
            params.append(since)
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()

        stats = {"posts": len(rows), "hot_topic": 0, "scene": 0,
                 "category": 0, "warnings": 0, "warn_posts": 0}
        now = now_iso()
        tag_rows: List[tuple] = []
        warn_rows: List[tuple] = []

        for p in rows:
            text = p["content"] or ""
            hot = _hits(text, self._c_hot)
            scene = _hits(text, self._c_scene)
            neg = _hits(text, self._c_neg)
            cat = _hits(text, self._c_category)

            if dry_run:
                stats["hot_topic"] += len(hot)
                stats["scene"] += len(scene)
                stats["category"] += len(cat)
                if scene and neg:
                    stats["warn_posts"] += 1
                    stats["warnings"] += len(scene) * len(neg)
                continue

            # 幂等重建
            conn.execute("DELETE FROM post_tags WHERE post_id=?", (p["id"],))
            conn.execute("DELETE FROM warnings WHERE post_id=?", (p["id"],))

            for std, c in hot.items():
                tag_rows.append((p["id"], "hot_topic", std, c))
            for std, c in scene.items():
                tag_rows.append((p["id"], "scene", std, c))
            for std, c in cat.items():
                # 内容分类库“标签即词”：tag_category 存标签本身
                tag_rows.append((p["id"], "category", std, std or c))

            if scene and neg:
                stats["warn_posts"] += 1
                for s_std, s_cat in scene.items():
                    for n_std, n_cat in neg.items():
                        warn_rows.append(
                            (p["id"], p["platform"], s_std, n_std, s_cat, n_cat, now))

            stats["hot_topic"] += len(hot)
            stats["scene"] += len(scene)
            stats["category"] += len(cat)
            stats["warnings"] += len(scene) * len(neg)

        if not dry_run:
            conn.executemany(
                "INSERT OR IGNORE INTO post_tags(post_id, tag_type, tag_value, tag_category) "
                "VALUES (?,?,?,?)", tag_rows)
            conn.executemany(
                "INSERT INTO warnings(post_id, platform, scene_word, neg_word, "
                "scene_category, neg_category, created_at) VALUES (?,?,?,?,?,?,?)",
                warn_rows)
            conn.commit()
        return stats


def get_state(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    r = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?,?)", (key, value))
    conn.commit()


def run_application_layer(conn: Optional[sqlite3.Connection] = None,
                          dry_run: bool = False,
                          limit: Optional[int] = None) -> dict:
    """入口：供定时任务 / 爬取脚本在入库后调用。dry_run 只统计不落库。

    增量口径：since = 上次运行时间（state app_layer.last_run）→ 只处理
    [since 之后采集] 或 [尚无 tag] 的帖，避免每批全表 DELETE+重建
    （2026-08-28 优化：此前全表处理，帖子涨到上万后每批明显变慢）。
    """
    own = conn is None
    if own:
        conn = get_db()
    al = ApplicationLayer()
    since = None if dry_run else get_state(conn, "app_layer.last_run")
    stats = al.process_all(conn, dry_run=dry_run, limit=limit, since=since)
    if not dry_run:
        set_state(conn, "app_layer.last_run", now_iso())
        log_run(conn, "app_layer",
                f"posts={stats['posts']} tags=hot:{stats['hot_topic']}/"
                f"scene:{stats['scene']}/cat:{stats['category']} "
                f"warn={stats['warnings']}/{stats['warn_posts']}posts")
    if own:
        conn.close()
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="应用层入库后处理：打标 + 负面预警(AND)")
    ap.add_argument("--dry-run", action="store_true", help="只统计不落库")
    ap.add_argument("--limit", type=int, default=None, help="仅处理前 N 条（抽样验证）")
    args = ap.parse_args()
    r = run_application_layer(dry_run=args.dry_run, limit=args.limit)
    print(f"[{'dry-run' if args.dry_run else 'run'}] posts={r['posts']} "
          f"hot={r['hot_topic']} scene={r['scene']} category={r['category']} "
          f"warnings={r['warnings']} (posts={r['warn_posts']})")
