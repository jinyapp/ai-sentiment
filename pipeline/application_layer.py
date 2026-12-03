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
  - 预警触发 = 同一帖子正文【至少 1 个场景词】AND【至少 1 个负面信号词】同时命中，
    且两者**同一句内、间隔 ≤ max_gap 字**、负面词命中位置**不在排除搭配内**
    （2026-10-22 收紧：拆解 3560 条存活预警，50% 两词相距 >80 字、77% 跨句，
    本质是文档级共现；单字负面词又大量命中 急难愁盼/难题/难得/贵州/温差 等固定搭配。
    参数真源 config/warn_rules.yaml，缺省值见 DEFAULTS）
    不满足的共现只计入 stats['warn_weak']，不入 warnings 表、不进简报
  - **属地闸（2026-10-22）**：仅「正文命中属地词」（is_shudi_text）的帖才产预警；
    非属地帖照常打标但不入 warnings（存入 stats['warn_nonlocal'] 观测）。此前只在
    展示层过滤，库里 915 条预警仅 265 条真属地（近 24h 65 条仅 1 条），周报噪音率、
    健康检查等直接读 warnings 的消费者全被污染。存量可用 --prune-nonlocal 收敛。
  - 拼音缩写三形态（wtm/WTM/Wtm）、数字双版本（地铁1号线/地铁一号线）均已在词库内物化为独立行，
    无需程序再展开
  - 仅扫描帖子正文 posts.content（评论采集已由 MediaCrawler 子进程随帖入库，
    评论端预警/打标按同规则扩展时在此接入；原 comment_collector 模块已移除）
  - warnings.evidence 存命中片段（两词共现上下文 ≤60 字），简报展示、人工可核验

幂等：每次运行对处理到的帖子先删旧 tag/warning 再重建，可安全重复运行；
state 存 app_layer.last_run，run_log 记 kind='app_layer'。
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path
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
# 属地闸（2026-10-22）：warnings 是「本地负面舆情预警」的原料表，非属地帖不该进来。
# 此前只在展示层（top_warnings / report）过滤，库里 915 条预警只有 265 条真属地
# （近 24h 65 条仅 1 条），任何直接读 warnings 的消费者（周报噪音率、健康检查、
# 简报应用层计数）都被污染。crawl_common 只依赖 db/keyword_utils，无循环导入。
from pipeline.crawl_common import is_shudi_text  # noqa: E402

_ALNUM_WORD = re.compile(r"[A-Za-z0-9]+")

# ---- 负面预警收紧参数（真源 config/warn_rules.yaml；此处为缺省，缺失/字段缺省逐项回落） ----
DEFAULTS = {
    "max_gap": 40,                                  # 场景词与负面词间隔上限（同句内）
    "sentence_breaks": "。！？；!?;…\n\r",           # 两词之间出现即跨句
    "exclude_phrases": {},                          # {负面词: [固定搭配...]}
    "exclude_phrases_scene": {},                    # {场景词: [口语搭配...]}（谐音变体误中）
}
RULES_PATH = Path(__file__).resolve().parent.parent / "config" / "warn_rules.yaml"

# 模型驱动预警阈值（2026-10-27）：analyses.sentiment='neg' 且 risk>=此值 且词表未命中
# 时产 source='model' 预警。0.5 与 0.6 实测命中集合相同（risk 是量化档），
# 取 0.5 留一点余量；近 7 天该口径候选 81 条 ≈ 12 条/天，值班可消费。
MODEL_RISK_MIN = 0.5


def load_warn_rules() -> dict:
    """读取收紧参数；文件缺失/解析失败时整份回落到 DEFAULTS（不阻断入库）。"""
    rules = {**DEFAULTS, "exclude_phrases": {}, "exclude_phrases_scene": {}}
    try:
        import yaml  # 仅此处需要；venv 已装，守卫计划任务环境缺依赖
    except ImportError:
        return rules
    try:
        raw = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return rules
    except Exception as exc:  # noqa: BLE001 —— 配置坏了不能拖垮整批入库
        print(f"[app_layer] warn_rules.yaml 解析失败，按默认规则继续: {exc}")
        return rules
    prox = raw.get("proximity") or {}
    try:
        rules["max_gap"] = int(prox.get("max_gap", rules["max_gap"]))
    except (TypeError, ValueError):
        pass
    if prox.get("sentence_breaks"):
        rules["sentence_breaks"] = str(prox["sentence_breaks"])
    for k, v in (raw.get("exclude_phrases") or {}).items():
        rules["exclude_phrases"][str(k)] = [str(x) for x in (v or [])]
    for k, v in (raw.get("exclude_phrases_scene") or {}).items():
        rules["exclude_phrases_scene"][str(k)] = [str(x) for x in (v or [])]
    return rules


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


def _positions(text: str, compiled: List[Tuple[dict, "re.Pattern"]]
               ) -> Dict[str, List[Tuple[str, int, int]]]:
    """{标准词: [(分类, 起, 止), ...]}——保留全部出现位置，供共现/间隔判定。"""
    d: Dict[str, List[Tuple[str, int, int]]] = {}
    for e, pat in compiled:
        for m in pat.finditer(text):
            d.setdefault(e["standard_word"], []).append(
                (e["category"], m.start(), m.end()))
    return d


def _excluded(text: str, start: int, end: int, phrases: List[str]) -> bool:
    """命中位置 [start,end) 是否落在某个排除搭配内部（如「难题」里的「难」）。"""
    for p in phrases:
        i = text.find(p)
        while i != -1:
            if i <= start and end <= i + len(p):
                return True
            i = text.find(p, i + 1)
    return False


def _cooccur(text: str, s_occs, n_occs, rules: dict) -> Tuple[bool, str]:
    """判断场景词与负面词是否「强共现」：同一句 + 间隔 <= max_gap。

    返回 (是否强共现, 证据片段)。证据 = 两词中较近那次共现的上下文（≤60 字）。
    """
    breaks = rules["sentence_breaks"]
    max_gap = rules["max_gap"]
    best_gap = None
    best_span = None
    for _, s0, s1 in s_occs:
        for _, n0, n1 in n_occs:
            lo = min(s0, n0)
            hi = max(s1, n1)
            if any(ch in breaks for ch in text[lo:hi]):   # 跨句 → 非共现
                continue
            gap = max(0, n0 - s1) if n0 >= s1 else max(0, s0 - n1)
            if best_gap is None or gap < best_gap:
                best_gap, best_span = gap, (lo, hi)
    if best_gap is None or best_gap > max_gap:
        return False, ""
    lo, hi = best_span
    snippet = text[max(0, lo - 8):hi + 8].replace("\n", " ").strip()
    return True, snippet[:60]


def prune_nonlocal_warnings(conn: sqlite3.Connection) -> int:
    """清理存量：删除 warnings 表中「正文未命中属地词」的派生行。

    属地闸是 2026-10-22 才加到应用层的，此前入库的预警没有属地约束，存量 915 条里
    650 条非属地。warnings 是纯派生表（可由 posts + 词库完整重建），删行安全、
    不影响帖子与评论；但只删用户显式要求时执行（--prune-nonlocal），不在每批默认跑。
    返回删除行数。
    """
    rows = conn.execute(
        "SELECT w.id, p.content FROM warnings w JOIN posts p ON p.id = w.post_id").fetchall()
    bad = [r["id"] for r in rows if not is_shudi_text(r["content"] or "")]
    for i in range(0, len(bad), 500):
        chunk = bad[i:i + 500]
        conn.execute(f"DELETE FROM warnings WHERE id IN ({','.join('?' * len(chunk))})", chunk)
    if bad:
        conn.commit()
    return len(bad)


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
        self.rules = load_warn_rules()           # 同句/近距/排除搭配（config/warn_rules.yaml）

    def process_all(self, conn: sqlite3.Connection,
                    dry_run: bool = False,
                    limit: Optional[int] = None,
                    since: Optional[str] = None) -> dict:
        """单遍处理帖子打标 + 负面预警（AND + 同句近距 + 排除搭配）。

        幂等：对处理到的帖子先 DELETE 旧行再重建；limit 仅抽样验证用。
        since（本地时间串，来自 state app_layer.last_run）非 None 时只处理：
          - collected_at >= since 的新帖（本批/本日新增）；
          - 尚无任何 tag 的帖（历史遗留/中断自愈兜底）；
        否则全表处理（手动 --dry-run / --limit 抽样用）。
        返回 stats: {posts, hot_topic, scene, category, warnings, warn_posts, warn_weak}
          warnings/warn_posts 只计「属地 ∧ 强共现」（同句 + 间隔<=max_gap + 未命中排除搭配）；
          warn_weak 是被距离/语境规则挡下的弱共现条数（不入库，仅用于观测误报压缩效果）；
          warn_nonlocal 是「场景词∧负面词但帖非太原属地」被属地闸挡下的帖数。
        """
        if not dry_run:
            # 孤儿清理（2026-10-22）：剪枝/换源删帖后，warnings/post_tags 会留下无主行
            # （实测 12306/15866 条预警指向已删帖，把「难」类噪音统计放大了 7 倍）。
            orphan_w = conn.execute(
                "DELETE FROM warnings WHERE post_id NOT IN (SELECT id FROM posts)").rowcount
            orphan_t = conn.execute(
                "DELETE FROM post_tags WHERE post_id NOT IN (SELECT id FROM posts)").rowcount
            if orphan_w or orphan_t:
                conn.commit()
                print(f"[app_layer] 孤儿清理：warnings {orphan_w} 条 / post_tags {orphan_t} 条")

        sql = """SELECT p.id, p.content, p.platform, p.is_local,
                        a.sentiment AS a_sentiment, a.risk AS a_risk,
                        a.summary AS a_summary
                 FROM posts p LEFT JOIN analyses a ON a.post_id = p.id"""
        params: List = []
        if since:
            # 增量口径（2026-10-27 扩，2026-12-03 修）：三个条件
            # ① 本批新入库；② 应用层还没处理过（app_layer_at IS NULL）；
            # ③ 模型预警回补：分析结果 负面∧risk>=阈值 但整帖还没有任何预警。
            #
            # 2026-12-03 两处修正（根因见 warnings.created_at 事故）：
            # - ② 原为「p.id NOT IN (SELECT post_id FROM post_tags)」。全文没命中任何词库的
            #   帖（77k 条，占多数）永远不产 tag，于是每批都被判「未处理」重算一遍；
            #   现改为 app_layer_at 标记，处理过即不再进批次。
            # - ③ 原为「没有 source='model' 的预警」。而词表路命中后按设计**不会**再产 model 行，
            #   于是「有 kw 预警的帖」恒满足该条件 → 每批都被 DELETE+重插一次，
            #   created_at 被刷成当天（12-03 一天 3371 条 = 全库）。改为「没有任何预警」。
            #   同时补 is_local=1：非属地帖按属地闸永远不产预警，不收窄的话这批
            #   （实测 2537 条）恒满足条件，每批陪跑。
            # - ③ 还需「分析新于本帖上次应用层处理」：判定为负∧risk 达阈值、但正文不过
            #   属地闸（is_local 是帖级物化，和 is_shudi_text 正文判断不等价）的帖永远
            #   产不出预警，仍会每批陪跑（实测 58 条恒在批次里）。加 analyzed_at 比较后，
            #   处理过一次即 app_layer_at >= analyzed_at，自然退出，回补只服务「分析晚到」。
            sql += (" WHERE (p.collected_at >= ? OR p.app_layer_at IS NULL"
                    " OR (p.id IN (SELECT post_id FROM analyses"
                    "      WHERE sentiment='neg' AND risk >= ?)"
                    "   AND p.id NOT IN (SELECT post_id FROM warnings)"
                    "   AND COALESCE(p.is_local, 1) = 1"
                    "   AND (p.app_layer_at IS NULL OR"
                    "        COALESCE(replace(a.analyzed_at,'T',' '), '') >"
                    "        COALESCE(replace(p.app_layer_at,'T',' '), ''))))")
            params.append(since)
            params.append(MODEL_RISK_MIN)
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()

        stats = {"posts": len(rows), "hot_topic": 0, "scene": 0,
                 "category": 0, "warnings": 0, "warn_posts": 0, "warn_weak": 0,
                 "warn_nonlocal": 0, "model_warn": 0}
        now = now_iso()
        tag_rows: List[tuple] = []
        warn_rows: List[tuple] = []
        flag_rows: List[tuple] = []   # (is_local, post_id)：属地折叠标记回写
        touch_rows: List[tuple] = []  # (now, post_id)：应用层处理进度（2026-12-03）
        excl = self.rules["exclude_phrases"]
        excl_scene = self.rules["exclude_phrases_scene"]

        for p in rows:
            text = p["content"] or ""
            hot = _hits(text, self._c_hot)
            scene_pos = _positions(text, self._c_scene)
            neg_pos = _positions(text, self._c_neg)
            cat = _hits(text, self._c_category)

            # 属地闸（2026-10-22）：非属地帖照常打标（标签用于内容统计/词库运营），
            # 但不产预警——否则「拖欠工资教程」这类全国内容会把本地预警表撑满。
            # 打标与预警同帖不同表，重置口径互不影响。
            local = is_shudi_text(text)
            if p["is_local"] != int(local):
                # 顺带把判定结果物化到 posts.is_local（供 analyze 前置 / 热帖候选 /
                # 周报 SQL 过滤；content 入库后不可变，故标记一次即稳定）
                flag_rows.append((int(local), p["id"]))

            # 强共现判定：场景词 × 负面词，逐出现位置过「排除搭配 + 同句 + 近距」
            strong: List[tuple] = []   # (s_std, n_std, s_cat, n_cat, evidence)
            weak = 0
            for s_std, s_occs in (scene_pos.items() if local else ()):
                # 场景词侧排除：谐音变体落在口语搭配里（太刚了/太重了）不算命中
                s_occs = [o for o in s_occs
                          if not _excluded(text, o[1], o[2], excl_scene.get(s_std, ()))]
                if not s_occs:
                    continue
                s_cat = s_occs[0][0]
                for n_std, n_occs in neg_pos.items():
                    n_cat = n_occs[0][0]
                    kept = [o for o in n_occs
                            if not _excluded(text, o[1], o[2], excl.get(n_std, ()))]
                    if not kept:
                        continue
                    ok, ev = _cooccur(text, s_occs, kept, self.rules)
                    if ok:
                        strong.append((s_std, n_std, s_cat, n_cat, ev))
                    else:
                        weak += 1
            if not local and scene_pos and neg_pos:
                stats["warn_nonlocal"] += 1

            # 模型驱动路（2026-10-27）：词表强共现没命中，但模型判了 负面∧risk>=阈值。
            # 词表路证据链更硬（能给到命中词），命中时不重复产 model 行；
            # model 行的 scene/neg 词用固定占位（表结构 NOT NULL），evidence 存模型摘要。
            model_row = None
            if (not strong and local
                    and p["a_sentiment"] == "neg"
                    and (p["a_risk"] or 0) >= MODEL_RISK_MIN):
                model_row = (p["id"], p["platform"], "模型研判", "负面",
                             "模型驱动", f"risk≥{MODEL_RISK_MIN}",
                             (p["a_summary"] or "")[:200], now,
                             "model", p["a_risk"])

            if dry_run:
                stats["hot_topic"] += len(hot)
                stats["scene"] += len(scene_pos)
                stats["category"] += len(cat)
                if strong:
                    stats["warn_posts"] += 1
                    stats["warnings"] += len(strong)
                elif model_row is not None:
                    stats["warnings"] += 1
                    stats["model_warn"] += 1
                stats["warn_weak"] += weak
                continue

            # 幂等重建（2026-12-03 修订）：删除前先记下旧预警的 created_at。
            # created_at 语义是「首次判定时刻」，重建只是重算，不能改成今天——
            # 否则周报「本期预警质量」按日统计全部塌到重建当天（12-03 实测 3371 条 = 全库）。
            # 键用 (scene_word, neg_word)，与该帖预警行的业务身份一致。
            prev_ca: dict[tuple, str] = {}
            for w in conn.execute("SELECT scene_word, neg_word, created_at FROM warnings"
                                  " WHERE post_id = ?", (p["id"],)):
                prev_ca[(w["scene_word"], w["neg_word"])] = w["created_at"]
            if model_row is not None:
                # model 行的首次判定时刻同样要延续（占位词固定，两点即可命中）
                model_row = model_row[:7] + (
                    prev_ca.get(("模型研判", "负面"), now),) + model_row[8:]

            conn.execute("DELETE FROM post_tags WHERE post_id=?", (p["id"],))
            conn.execute("DELETE FROM warnings WHERE post_id=?", (p["id"],))

            for std, c in hot.items():
                tag_rows.append((p["id"], "hot_topic", std, c))
            for std, c in scene_pos.items():
                tag_rows.append((p["id"], "scene", std, c[0][0]))
            for std, c in cat.items():
                # 内容分类库“标签即词”：tag_category 存标签本身
                tag_rows.append((p["id"], "category", std, std or c))

            # 处理进度标记：本批处理过就不再被判「未处理」重算（零命中帖尤其多）
            touch_rows.append((now, p["id"]))

            if strong:
                stats["warn_posts"] += 1
                for s_std, n_std, s_cat, n_cat, ev in strong:
                    warn_rows.append((p["id"], p["platform"], s_std, n_std,
                                      s_cat, n_cat, ev,
                                      prev_ca.get((s_std, n_std), now), "kw", None))
            elif model_row is not None:
                warn_rows.append(model_row)
                stats["model_warn"] += 1

            stats["hot_topic"] += len(hot)
            stats["scene"] += len(scene_pos)
            stats["category"] += len(cat)
            stats["warnings"] += len(strong) + (1 if model_row is not None else 0)
            stats["warn_weak"] += weak

        if not dry_run:
            conn.executemany(
                "INSERT OR IGNORE INTO post_tags(post_id, tag_type, tag_value, tag_category) "
                "VALUES (?,?,?,?)", tag_rows)
            conn.executemany(
                "INSERT INTO warnings(post_id, platform, scene_word, neg_word, "
                "scene_category, neg_category, evidence, created_at, source, model_risk) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", warn_rows)
            if flag_rows:
                conn.executemany("UPDATE posts SET is_local = ? WHERE id = ?", flag_rows)
            if touch_rows:
                conn.executemany("UPDATE posts SET app_layer_at = ? WHERE id = ?", touch_rows)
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
                          limit: Optional[int] = None,
                          prune_nonlocal: bool = False) -> dict:
    """入口：供定时任务 / 爬取脚本在入库后调用。dry_run 只统计不落库。

    增量口径：since = 上次运行时间（state app_layer.last_run）→ 只处理
    [since 之后采集] 或 [尚无 tag] 的帖，避免每批全表 DELETE+重建
    （2026-08-28 优化：此前全表处理，帖子涨到上万后每批明显变慢）。
    prune_nonlocal=True：先清一遍存量非属地预警（见 prune_nonlocal_warnings），
    只在手动收敛时用，批次正常调用不传。
    """
    own = conn is None
    if own:
        conn = get_db()
    if prune_nonlocal and not dry_run:
        n = prune_nonlocal_warnings(conn)
        print(f"[app_layer] 存量非属地预警清理：删除 {n} 条")
        log_run(conn, "app_layer", f"prune_nonlocal={n}")
    al = ApplicationLayer()
    since = None if dry_run else get_state(conn, "app_layer.last_run")
    stats = al.process_all(conn, dry_run=dry_run, limit=limit, since=since)
    if not dry_run:
        set_state(conn, "app_layer.last_run", now_iso())
        log_run(conn, "app_layer",
                f"posts={stats['posts']} tags=hot:{stats['hot_topic']}/"
                f"scene:{stats['scene']}/cat:{stats['category']} "
                f"warn={stats['warnings']}/{stats['warn_posts']}posts "
                f"(model={stats.get('model_warn', 0)}) "
                f"weak={stats.get('warn_weak', 0)} "
                f"nonlocal={stats.get('warn_nonlocal', 0)}")
    if own:
        conn.close()
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="应用层入库后处理：打标 + 负面预警(AND+同句近距)")
    ap.add_argument("--dry-run", action="store_true", help="只统计不落库")
    ap.add_argument("--limit", type=int, default=None, help="仅处理前 N 条（抽样验证）")
    ap.add_argument("--prune-nonlocal", action="store_true",
                    help="先删除存量「正文未命中属地词」的预警行（一次性收敛，可重建）")
    args = ap.parse_args()
    r = run_application_layer(dry_run=args.dry_run, limit=args.limit,
                              prune_nonlocal=args.prune_nonlocal)
    print(f"[{'dry-run' if args.dry_run else 'run'}] posts={r['posts']} "
          f"hot={r['hot_topic']} scene={r['scene']} category={r['category']} "
          f"warnings={r['warnings']} (posts={r['warn_posts']}, "
          f"model={r.get('model_warn', 0)}) "
          f"weak_blocked={r.get('warn_weak', 0)} "
          f"nonlocal_blocked={r.get('warn_nonlocal', 0)}")
