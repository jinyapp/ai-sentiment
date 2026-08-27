# coding=utf-8
"""
每周复盘模块

执行指令第19条（建议）：
每周复盘一次：统计各词库的抓取命中量、噪音率、预警命中率、漏抓率，动态增删关键词；新出现的谐音、规避变体及时入库。
"""

import sys
import os
from datetime import datetime, timedelta
from typing import Dict, List, Tuple
from collections import defaultdict

# 确保项目根目录在路径中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.db import get_db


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
    
    stats = {
        "period": {
            "start": start_str,
            "end": end_str,
        },
        "total_articles": 0,
        "total_comments": 0,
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
    
    # 总评论数
    cursor.execute("""
        SELECT COUNT(*) FROM comments
        WHERE published_at >= ? AND published_at < ?
    """, (start_str, end_str))
    stats["total_comments"] = cursor.fetchone()[0]
    
    # 平台分布
    cursor.execute("""
        SELECT platform, COUNT(*) as cnt 
        FROM posts
        WHERE published_at >= ? AND published_at < ?
        GROUP BY platform
        ORDER BY cnt DESC
    """, (start_str, end_str))
    stats["platform_stats"] = {row[0]: row[1] for row in cursor.fetchall()}
    
    # 关键词命中分布
    cursor.execute("""
        SELECT keyword, COUNT(*) as cnt
        FROM posts
        WHERE published_at >= ? AND published_at < ?
        GROUP BY keyword
        ORDER BY cnt DESC
        LIMIT 20
    """, (start_str, end_str))
    stats["keyword_hit_stats"] = {row[0]: row[1] for row in cursor.fetchall()}
    stats["top_keywords"] = list(stats["keyword_hit_stats"].items())[:10]
    
    # 情感分布
    cursor.execute("""
        SELECT a.sentiment, COUNT(*) as cnt
        FROM analyses a
        JOIN posts p ON a.post_id = p.id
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
    
    # 预警相关统计（warnings 表：场景词 AND 负面信号词）
    cursor.execute("""
        SELECT w.scene_word, w.neg_word, a.sentiment, COUNT(DISTINCT w.post_id) AS cnt
        FROM warnings w
        LEFT JOIN analyses a ON a.post_id = w.post_id
        WHERE w.created_at >= ? AND w.created_at < ?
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

    # 漏抓：情感为负面但未触发预警的稿件
    cursor.execute("""
        SELECT COUNT(DISTINCT a.post_id)
        FROM analyses a
        JOIN posts p ON a.post_id = p.id
        LEFT JOIN warnings w ON w.post_id = a.post_id
        WHERE a.sentiment = 'neg'
          AND p.published_at >= ? AND p.published_at < ?
          AND w.post_id IS NULL
    """, (start_str, end_str))
    ws["missed_negative"] = cursor.fetchone()[0]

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

    # 高噪音场景词：warnings 表中误报占比 > 80% 且预警 >= 3 次的场景词
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT w.scene_word,
               SUM(CASE WHEN a.sentiment = 'neg' THEN 1 ELSE 0 END) AS tp,
               COUNT(*) AS total
        FROM warnings w
        LEFT JOIN analyses a ON a.post_id = w.post_id
        WHERE w.created_at >= ? AND w.created_at < ?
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
    report = f"""# 太原舆情系统 · 每周复盘报告

**统计周期**：{stats['period']['start']} ~ {stats['period']['end']}
**生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

---

## 一、整体数据概览

| 指标 | 数量 |
|------|------|
| 总抓取稿件 | {stats['total_articles']} 篇 |
| 总采集评论 | {stats['total_comments']} 条 |
| 负面稿件 | {stats['negative_stats']['neg']} 篇 |
| 正面稿件 | {stats['negative_stats']['pos']} 篇 |
| 中性稿件 | {stats['negative_stats']['neu']} 篇 |

### 平台分布

"""
    
    for platform, count in stats["platform_stats"].items():
        report += f"- {platform}: {count} 篇\n"
    
    report += f"""
---

## 二、关键词命中 TOP 10

| 关键词 | 命中次数 |
|--------|---------|
"""
    
    for keyword, count in stats["top_keywords"]:
        report += f"| {keyword} | {count} |\n"
    
    report += f"""
---

## 三、预警质量分析

- **噪音率**：{stats['noise_rate']:.2%}
- **预警命中率**：{stats['warning_hit_rate']:.2%}
- **漏抓率**：{stats['miss_rate']:.2%}

> 说明：
> - 噪音率 = 预警中误报数 / 预警总数（越低越好）
> - 漏抓率 = 实际负面但未预警数 / 总负面数（越低越好）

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

## 五、本周重点事件（待实现）

_自动提取本周最热Top5事件及情感走向_

---

*本报告由系统自动生成，供参考使用。关键词调整请人工确认后再操作。*
"""
    
    return report


def run_weekly_review(output_dir: str = "reports") -> Tuple[str, Dict, Dict]:
    """
    执行每周复盘
    
    Args:
        output_dir: 报告输出目录
        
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
    
    # 保存
    os.makedirs(output_dir, exist_ok=True)
    date_str = datetime.now().strftime("%Y-%m-%d")
    report_path = os.path.join(output_dir, f"{date_str}-每周复盘.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)
    
    print(f"[每周复盘] 报告已生成：{report_path}")
    print(f"[每周复盘] 总稿件：{stats['total_articles']} 篇，总评论：{stats['total_comments']} 条")
    print("=" * 60)
    
    return report_path, stats, suggestions


if __name__ == "__main__":
    run_weekly_review()
