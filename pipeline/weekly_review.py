# coding=utf-8
"""
每周复盘模块

执行指令第19条（建议）：
每周复盘一次：统计各词库的抓取命中量、噪音率、预警命中率、漏抓率，动态增删关键词；新出现的谐音、规避变体及时入库。

口径（2026-10-22 起）：除「总抓取稿件/总评论」为采集量外，所有统计（平台分布、关键词命中、
情感分布、预警质量、词库增删建议）一律按**太原属地**计算 —— 属地判定 = posts.is_local
（is_shudi_text 物化列，见 pipeline/local_flag.py）。改前全量口径会让「拖欠工资教程」
这类全国内容主导词库建议，把本地高频场景词误判成高噪音。
"""

import sys
import os
from datetime import datetime, timedelta
from typing import Dict, List, Tuple
from collections import defaultdict

# 确保项目根目录在路径中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫，待做事项#3 收口)

from pipeline.db import get_db, log_run
from pipeline.crawl_common import is_shudi_text


def _install_local_temp(cursor, start_str: str, end_str: str) -> int:
    """把窗口内「太原属地」帖的 id 装进 TEMP 表 _local_ids，供各统计 SQL JOIN。

    属地口径 = posts.is_local（is_shudi_text 物化列，见 pipeline/local_flag.py）。
    is_local 为 NULL 的帖（刚入库、应用层还没跑到）在本函数里按正文补判，
    既避免漏算新帖，也避免把未判定的全当成属地。

    为什么周报要加这个口径（2026-10-22）：改前所有统计都是全库全量，噪音率/漏抓率
    和词库增删建议被「拖欠工资怎么办」「劳动仲裁教程」这类全国内容带偏——周报会
    建议停用明明是本地高频的场景词。改为属地口径后，建议只反映太原本地信号。
    """
    ids = [r[0] for r in cursor.execute(
        """SELECT id FROM posts
           WHERE published_at >= ? AND published_at < ? AND is_local = 1""",
        (start_str, end_str))]
    for pid, content in cursor.execute(
            """SELECT id, content FROM posts
               WHERE published_at >= ? AND published_at < ? AND is_local IS NULL""",
            (start_str, end_str)):
        if is_shudi_text(content or ""):
            ids.append(pid)
    cursor.execute("CREATE TEMP TABLE IF NOT EXISTS _local_ids(post_id TEXT PRIMARY KEY)")
    cursor.execute("DELETE FROM _local_ids")
    cursor.executemany("INSERT OR IGNORE INTO _local_ids(post_id) VALUES (?)",
                       [(i,) for i in ids])
    return len(ids)


def get_weekly_stats(weeks_ago: int = 1) -> Dict:
    """
    统计过去一周的各项数据
    
    Args:
        weeks_ago: 统计前几周的数据，默认1周
        
    Returns:
        统计结果字典
    """
    end_date = datetime.now()
    start_date = end_date - timedelta(weeks=weeks_ago)
    
    start_str = start_date.strftime("%Y-%m-%d 00:00:00")
    end_str = end_date.strftime("%Y-%m-%d %H:%M:%S")
    
    db = get_db()
    cursor = db.cursor()
    # 属地口径（2026-10-22）：本表后续所有 SQL 都 JOIN _local_ids，
    # 只有「正文命中属地词」的帖参与统计（total_articles 例外，保留采集量口径）
    local_n = _install_local_temp(cursor, start_str, end_str)

    stats = {
        "period": {
            "start": start_str,
            "end": end_str,
        },
        "total_articles": 0,
        "local_articles": local_n,
        "total_comments": 0,
        "local_comments": 0,
        "platform_stats": {},
        "keyword_hit_stats": {},
        "negative_stats": {
            "total": 0,
            "pos": 0,
            "neg": 0,
            "neu": 0,
        },
        "warning_stats": {
            "total_warnings": 0,
            "true_positive": 0,  # 预警命中且确实是负面
            "false_positive": 0, # 预警命中但实际中性/正面（噪音）
            "missed_negative": 0, # 负面但没命中预警（漏抓）
        },
        "top_keywords": [],
        "top_negative_events": [],
        "noise_rate": 0.0,
        "warning_hit_rate": 0.0,
        "miss_rate": 0.0,
    }
    
    # 总文章数
    cursor.execute("""
        SELECT COUNT(*) FROM posts 
        WHERE published_at >= ? AND published_at < ?
    """, (start_str, end_str))
    stats["total_articles"] = cursor.fetchone()[0]
    
    # 总评论数（全量 + 属地帖评论）
    cursor.execute("""
        SELECT COUNT(*) FROM comments
        WHERE published_at >= ? AND published_at < ?
    """, (start_str, end_str))
    stats["total_comments"] = cursor.fetchone()[0]
    cursor.execute("""
        SELECT COUNT(*) FROM comments c
        JOIN _local_ids l ON l.post_id = c.post_id
        WHERE c.published_at >= ? AND c.published_at < ?
    """, (start_str, end_str))
    stats["local_comments"] = cursor.fetchone()[0]

    # 平台分布（属地口径）
    cursor.execute("""
        SELECT p.platform, COUNT(*) as cnt
        FROM posts p
        JOIN _local_ids l ON l.post_id = p.id
        WHERE p.published_at >= ? AND p.published_at < ?
        GROUP BY p.platform
        ORDER BY cnt DESC
    """, (start_str, end_str))
    stats["platform_stats"] = {row[0]: row[1] for row in cursor.fetchall()}
    
    # 关键词命中分布（属地口径）
    # keyword 为空的是官媒直采稿（site 平台按站点抓，不走向关键词检索），
    # 原先直接 GROUP BY keyword 会打出一行「None 133」——看着像 bug，其实是渠道差异（2026-12-03）
    _KW = "CASE WHEN p.keyword IS NULL OR p.keyword = '' THEN '（官媒/网站直采）' ELSE p.keyword END"
    cursor.execute(f"""
        SELECT {_KW} AS kw, COUNT(*) as cnt
        FROM posts p
        JOIN _local_ids l ON l.post_id = p.id
        WHERE p.published_at >= ? AND p.published_at < ?
        GROUP BY kw
        ORDER BY cnt DESC
        LIMIT 20
    """, (start_str, end_str))
    stats["keyword_hit_stats"] = {row[0]: row[1] for row in cursor.fetchall()}
    stats["top_keywords"] = list(stats["keyword_hit_stats"].items())[:10]
    
    # 情感分布（属地口径）
    cursor.execute("""
        SELECT a.sentiment, COUNT(*) as cnt
        FROM analyses a
        JOIN posts p ON a.post_id = p.id
        JOIN _local_ids l ON l.post_id = a.post_id
        WHERE p.published_at >= ? AND p.published_at < ?
        GROUP BY a.sentiment
    """, (start_str, end_str))
    for row in cursor.fetchall():
        sentiment, count = row[0], row[1]
        stats["negative_stats"]["total"] += count
        if sentiment == "pos":
            stats["negative_stats"]["pos"] = count
        elif sentiment == "neg":
            stats["negative_stats"]["neg"] = count
        elif sentiment == "neu":
            stats["negative_stats"]["neu"] = count
    
    # 预警相关统计（warnings 表：场景词 AND 负面信号词；属地口径 join）
    # created_at 是 now_iso() 写的 ISO 格式（"2026-10-22T15:39:33"，带 T），而本函数
    # 的窗口串是 "YYYY-MM-DD HH:MM:SS"（带空格）。直接字符串比较时 'T'(84) > ' '(32)，
    # 当天写入的预警会被判成「晚于窗口终点」全部漏掉——周报预警质量长期为 0 的根因
    # （2026-10-22 查实）。此处统一把 T 归一成空格再比。
    _CA = "replace(w.created_at, 'T', ' ')"
    # 2026-10-27：预警改双路后，真/假阳性指标只评「词表路」（source='kw'）——
    # model 行本身就是模型判负面的产物，拿它算精确率是恒真、会虚高质量分。
    _KW = "COALESCE(w.source, 'kw') = 'kw'"
    cursor.execute(f"""
        SELECT w.scene_word, w.neg_word, a.sentiment, COUNT(DISTINCT w.post_id) AS cnt
        FROM warnings w
        LEFT JOIN analyses a ON a.post_id = w.post_id
        JOIN _local_ids l ON l.post_id = w.post_id
        WHERE {_CA} >= ? AND {_CA} < ? AND {_KW}
        GROUP BY w.scene_word, w.neg_word, a.sentiment
    """, (start_str, end_str))
    ws = stats["warning_stats"]
    for row in cursor.fetchall():
        sent, cnt = row[2], row[3]
        if sent == "neg":
            ws["true_positive"] += cnt
        else:
            ws["false_positive"] += cnt
    ws["total_warnings"] = ws["true_positive"] + ws["false_positive"]
    # 模型路单列计数（不进精确率分母）：供周报「本期模型驱动预警 N 条」使用
    cursor.execute(f"""
        SELECT COUNT(DISTINCT w.post_id) FROM warnings w
        JOIN _local_ids l ON l.post_id = w.post_id
        WHERE {_CA} >= ? AND {_CA} < ? AND COALESCE(w.source, 'kw') = 'model'
    """, (start_str, end_str))
    ws["model_warnings"] = cursor.fetchone()[0]

    # 漏抓：情感为负面但未触发预警的稿件（属地口径）
    cursor.execute("""
        SELECT COUNT(DISTINCT a.post_id)
        FROM analyses a
        JOIN posts p ON a.post_id = p.id
        JOIN _local_ids l ON l.post_id = a.post_id
        LEFT JOIN warnings w ON w.post_id = a.post_id
        WHERE a.sentiment = 'neg'
          AND p.published_at >= ? AND p.published_at < ?
          AND w.post_id IS NULL
    """, (start_str, end_str))
    ws["missed_negative"] = cursor.fetchone()[0]

    # 本周重点事件（2026-12-03 落地，此前是「待实现」占位）：
    # 按 event_days 窗口内累计热度排序。事件是现成的产物（events/event_days 由 events.py 维护），
    # 周报引用它比再单独聚合帖子更省且和其他产物同口径。
    try:
        cursor.execute("""
            SELECT e.name, e.sentiment, e.status, e.active_days, e.first_day, e.last_day,
                   SUM(d.day_heat) AS heat, SUM(d.new_posts) AS posts
            FROM event_days d JOIN events e ON e.id = d.event_id
            WHERE d.day >= ? AND d.day < ?
            GROUP BY e.id
            ORDER BY heat DESC
            LIMIT 5
        """, (start_str[:10], end_str[:10]))
        stats["top_events"] = [dict(r) for r in cursor.fetchall()]
    except Exception:  # noqa: BLE001 —— 事件表缺失/结构变动不应阻断周报
        stats["top_events"] = []

    db.close()

    # 计算比率
    ws = stats["warning_stats"]
    total_neg = stats["negative_stats"]["neg"]
    if ws["total_warnings"] > 0:
        stats["noise_rate"] = ws["false_positive"] / ws["total_warnings"]      # 噪音率 = 误报 / 预警总数
        stats["warning_hit_rate"] = ws["true_positive"] / ws["total_warnings"] # 命中率 = 真负面 / 预警总数
    if total_neg > 0:
        stats["miss_rate"] = ws["missed_negative"] / total_neg                 # 漏抓率 = 未预警负面 / 总负面

    return stats


def analyze_variants_and_suggestions(stats: Dict) -> Dict:
    """
    分析关键词命中情况，给出增删建议
    
    Args:
        stats: 周统计结果
        
    Returns:
        建议字典
    """
    suggestions = {
        "add_keywords": [],      # 建议新增的关键词
        "remove_keywords": [],   # 建议停用的关键词
        "new_variants": [],      # 建议新增的变体
        "high_noise_words": [],  # 高噪音词（建议优化）
    }
    
    # 低命中关键词 → 建议停用（TOP20 中命中 <= 2 的关键词）
    for keyword, count in stats.get("keyword_hit_stats", {}).items():
        if keyword and count <= 2:
            suggestions["remove_keywords"].append(f"{keyword}（一周仅 {count} 次命中）")

    # 高噪音场景词：warnings 表中误报占比 > 80% 且预警 >= 3 次的场景词（属地口径）
    db = get_db()
    cursor = db.cursor()
    # 建议也必须走属地口径：否则「拖欠工资教程」这类全国内容会把本地高频场景词
    # 判成高噪音，周报反过来建议停用真正有用的词（2026-10-22）
    _install_local_temp(cursor, stats["period"]["start"], stats["period"]["end"])
    _CA = "replace(w.created_at, 'T', ' ')"   # 同上：ISO 的 T 与空格格式对齐
    # 只评词表路：model 行的 scene_word 是固定占位「模型研判」，混进来会出现在
    # 高噪音榜里且永不误报，污染词库运营结论（2026-10-27）
    cursor.execute(f"""
        SELECT w.scene_word,
               SUM(CASE WHEN a.sentiment = 'neg' THEN 1 ELSE 0 END) AS tp,
               COUNT(*) AS total
        FROM warnings w
        LEFT JOIN analyses a ON a.post_id = w.post_id
        JOIN _local_ids l ON l.post_id = w.post_id
        WHERE {_CA} >= ? AND {_CA} < ? AND COALESCE(w.source, 'kw') = 'kw'
        GROUP BY w.scene_word
        HAVING COUNT(*) >= 3
        ORDER BY (COUNT(*) - SUM(CASE WHEN a.sentiment = 'neg' THEN 1 ELSE 0 END)) * 1.0 / COUNT(*) DESC
    """, (stats["period"]["start"], stats["period"]["end"]))
    for row in cursor.fetchall():
        scene_word, tp, total = row[0], row[1], row[2]
        noise = (total - tp) * 1.0 / total
        if noise > 0.8:
            suggestions["high_noise_words"].append(
                f"{scene_word}（{total} 次预警中 {total - tp} 次非负面，噪音率 {noise:.0%}）")
    db.close()

    # 新变体检测（谐音/错字挖掘）需要词库+文本比对，v1 暂不实现，留空
    # TODO: 结合 keyword_utils.normalize_to_standard 对高频未归一化词做建议

    return suggestions


def generate_weekly_report(stats: Dict, suggestions: Dict) -> str:
    """
    生成每周复盘报告（Markdown格式）
    
    Args:
        stats: 统计数据
        suggestions: 建议
        
    Returns:
        Markdown格式报告
    """
    local_n = stats.get("local_articles", 0)
    total_n = stats.get("total_articles", 0) or 1
    report = f"""# 太原舆情系统 · 每周复盘报告

**统计周期**：{stats['period']['start']} ~ {stats['period']['end']}
**生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

---

## 一、整体数据概览

| 指标 | 数量 |
|------|------|
| 总抓取稿件 | {stats['total_articles']} 篇 |
| 其中太原属地（正文命中属地词） | {local_n} 篇（{local_n / total_n:.1%}） |
| 非属地（全国/外地，不计入后续分析） | {stats['total_articles'] - local_n} 篇 |
| 总采集评论 | {stats['total_comments']} 条 |
| 其中属地帖评论 | {stats.get('local_comments', 0)} 条 |
| 负面稿件（属地） | {stats['negative_stats']['neg']} 篇 |
| 正面稿件（属地） | {stats['negative_stats']['pos']} 篇 |
| 中性稿件（属地） | {stats['negative_stats']['neu']} 篇 |

> 口径（2026-10-22 起）：除「总抓取/总评论」为采集量外，本报告第二~四章全部按
> **太原属地**统计（正文命中属地词，含 city/行政区划/专属地标，媒体署名不算）。
> 非属地帖按「折叠不删除」保留在库，只是不计入分析与统计。

### 平台分布（属地）

"""
    
    for platform, count in stats["platform_stats"].items():
        report += f"- {platform}: {count} 篇\n"
    
    report += f"""
---

## 二、关键词命中 TOP 10（属地）

| 关键词 | 命中次数 |
|--------|---------|
"""
    
    for keyword, count in stats["top_keywords"]:
        report += f"| {keyword} | {count} |\n"
    
    report += f"""
---

## 三、预警质量分析（属地口径）

- **噪音率**：{stats['noise_rate']:.2%}
- **预警命中率**：{stats['warning_hit_rate']:.2%}
- **漏抓率**：{stats['miss_rate']:.2%}

> 说明：
> - 分母均为**太原属地**预警/负面帖（非属地内容不参与，避免外地教程类内容拉高噪音率）
> - 噪音率 = 预警中误报数 / 预警总数（越低越好）
> - 漏抓率 = 实际负面但未预警数 / 总负面数（越低越好）
> - 2026-10-22 起 warnings 表本身已加属地闸，噪音率可直接用于调词库

---

## 四、关键词优化建议

### 建议新增
"""
    
    if suggestions["add_keywords"]:
        for kw in suggestions["add_keywords"]:
            report += f"- {kw}\n"
    else:
        report += "- 暂无建议\n"
    
    report += """
### 建议停用
"""
    
    if suggestions["remove_keywords"]:
        for kw in suggestions["remove_keywords"]:
            report += f"- {kw}\n"
    else:
        report += "- 暂无建议\n"
    
    report += """
### 建议新增变体
"""
    
    if suggestions["new_variants"]:
        for kw in suggestions["new_variants"]:
            report += f"- {kw}\n"
    else:
        report += "- 暂无建议\n"
    
    report += """
---

## 五、本周重点事件
"""

    evs = stats.get("top_events") or []
    if evs:
        report += "\n| # | 事件 | 情感 | 状态 | 周期 | 本周热度 | 本周新增帖 |\n"
        report += "|---|------|------|------|------|---------|-----------|\n"
        for i, e in enumerate(evs, 1):
            report += (f"| {i} | {e.get('name') or '（未命名）'} | {e.get('sentiment') or '—'} | "
                       f"{e.get('status') or '—'} | {e.get('first_day') or '?'}~{e.get('last_day') or '?'}"
                       f"（{e.get('active_days') or 0} 天） | {int(e.get('heat') or 0)} | "
                       f"{int(e.get('posts') or 0)} |\n")
        report += ("\n> 口径：热度 = 窗口内 event_days.day_heat 之和；事件归组由 pipeline/events.py 生成，"
                   "跨周持续的事件只计本周新增部分。\n")
    else:
        report += "\n_本周无归组事件（events 为空或归组分片失败，查 data/events.json 与 events 运行日志）_\n"

    report += """
---

*本报告由系统自动生成，供参考使用。关键词调整请人工确认后再操作。*
"""
    
    return report


def run_weekly_review(output_dir: str = "reports", push: bool = True) -> Tuple[str, Dict, Dict]:
    """
    执行每周复盘

    Args:
        output_dir: 报告输出目录（相对路径按**项目根**解析）
        push: 是否推送（定时任务用 True；手动验证用 False，避免多发一封邮件）

    Returns:
        (报告路径, 统计数据, 建议)
    """
    print("=" * 60)
    print("太原舆情系统 · 每周复盘")
    print("=" * 60)

    # 统计数据
    stats = get_weekly_stats(weeks_ago=1)

    # 生成建议
    suggestions = analyze_variants_and_suggestions(stats)

    # 生成报告
    report = generate_weekly_report(stats, suggestions)

    # 保存。2026-12-03 修：原写法 os.path.abspath("reports") 是**按进程 CWD** 解析的，
    # 计划任务用 wscript 拉起、没有 Start In，CWD = C:\WINDOWS\system32，
    # 于是每晚想往 system32\reports 写 → PermissionError，脚本在落盘这行崩掉。
    # wscript 无论子进程成败都返回 0，任务历史一直显示 0x0，11 周无人发现
    # （logs\weekly_*.log 里有现场：2026-11-30 09:00 PermissionError）。
    # 现改为按**文件所在项目根**解析，与 CWD 解耦。
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_abs = output_dir if os.path.isabs(output_dir) else os.path.join(root, output_dir)
    os.makedirs(out_abs, exist_ok=True)
    date_str = datetime.now().strftime("%Y-%m-%d")
    report_path = os.path.join(out_abs, f"{date_str}-每周复盘.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)

    print(f"[每周复盘] 报告已生成：{report_path}")
    print(f"[每周复盘] 总稿件：{stats['total_articles']} 篇，总评论：{stats['total_comments']} 条")

    # 运行台账（2026-12-03）：此前只落文件、不写 run_log，停摆期间体检与周报都看不见
    try:
        db = get_db()
        log_run(db, "weekly",
                f"report={os.path.basename(report_path)} posts={stats['total_articles']} "
                f"local={stats.get('local_articles', 0)} "
                f"warn={stats['warning_stats']['total_warnings']} "
                f"noise={stats['noise_rate']:.2f} miss={stats['miss_rate']:.2f}")
        db.close()
    except Exception as e:  # noqa: BLE001
        print(f"[每周复盘] 台账写入失败（不影响报告）：{e}")

    # 推送（2026-09-15 接线）：走 notify 汇总入口 = 所有启用渠道（email / 企业微信…）。
    # 推送失败只打日志，不阻断报告落盘与函数返回（报告本身已安全）。
    if push:
        try:
            from notify import send_report
            send_report(f"太原舆情·每周复盘 {date_str}", report)
            print("[每周复盘] 已推送至启用渠道")
        except Exception as e:  # noqa: BLE001
            print(f"[每周复盘] 推送失败（报告已落盘 {report_path}）：{e}")

    print("=" * 60)

    return report_path, stats, suggestions


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="每周复盘：命中量/情感/预警质量 + 词库增删建议")
    ap.add_argument("--no-push", action="store_true", help="只落盘不推送（手动验证用）")
    ap.add_argument("--weeks-ago", type=int, default=1, help="统计前 N 周（默认 1）")
    ap.add_argument("--out", default="reports", help="输出目录（相对路径按项目根）")
    _a = ap.parse_args()
    _p, _s, _g = run_weekly_review(output_dir=_a.out, push=not _a.no_push)
    print(f"window {_s['period']['start']} ~ {_s['period']['end']} | "
          f"属地 {_s.get('local_articles', 0)} | 预警 {_s['warning_stats']['total_warnings']} "
          f"(噪音率 {_s['noise_rate']:.0%} 漏抓率 {_s['miss_rate']:.0%})")
