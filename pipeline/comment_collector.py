# coding=utf-8
"""
评论采集模块

执行指令第8条：
- 评论跟着稿件走：不按评论时间单独反查（多数平台API不支持）
- 先取时间窗口内稿件，再按稿件ID拉取其全部已有评论（不限评论发布时间）
- 同时对近7天高热度稿件做评论增量刷新（只拉新评论）
- 评论按评论ID去重
"""

import sys
import os
from datetime import datetime, timedelta
from typing import List, Dict, Set, Optional

# 确保项目根目录在路径中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.db import get_db, get_hot_articles


def get_window_articles(start_time: str, end_time: str) -> List[Dict]:
    """
    获取时间窗口内的新稿件列表
    
    Args:
        start_time: 开始时间
        end_time: 结束时间
        
    Returns:
        稿件列表，每项包含 article_id, url, platform 等
    """
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT id, url, platform, published_at, liked_count, comment_count, share_count
        FROM posts
        WHERE published_at >= ? AND published_at < ?
        ORDER BY published_at DESC
    """, (start_time, end_time))
    
    columns = [desc[0] for desc in cursor.description]
    result = [dict(zip(columns, row)) for row in cursor.fetchall()]
    
    db.close()
    return result


def get_hot_articles_last_7days(days: int = 7, min_hot: int = 100) -> List[Dict]:
    """
    获取近N天高热度稿件列表（用于评论增量刷新）
    
    热度 = 点赞 + 评论 + 转发
    
    Args:
        days: 天数，默认7天
        min_hot: 最低热度阈值，默认100
        
    Returns:
        高热度稿件列表
    """
    db = get_db()
    cursor = db.cursor()
    
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    
    cursor.execute("""
        SELECT id, url, platform, published_at, 
               liked_count, comment_count, share_count,
               (liked_count + comment_count + share_count) as hot_score
        FROM posts
        WHERE published_at >= ?
          AND (liked_count + comment_count + share_count) >= ?
        ORDER BY hot_score DESC
    """, (cutoff, min_hot))
    
    columns = [desc[0] for desc in cursor.description]
    result = [dict(zip(columns, row)) for row in cursor.fetchall()]
    
    db.close()
    return result


def get_existing_comment_ids(article_id: str) -> Set[str]:
    """
    获取某稿件已采集的评论ID集合（用于增量去重）
    
    Args:
        article_id: 稿件ID
        
    Returns:
        已存在的评论ID集合
    """
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT id FROM comments WHERE post_id = ?
    """, (article_id,))
    
    result = {row[0] for row in cursor.fetchall()}
    db.close()
    return result


def collect_comments_for_article(article: Dict) -> Dict:
    """
    采集单篇稿件的所有评论
    
    规则：
    - 不按评论时间筛选，拉取全部已有评论
    - 按评论ID去重（INSERT OR IGNORE）
    
    Args:
        article: 稿件信息字典
        
    Returns:
        统计结果：新增评论数、总评论数
    """
    article_id = article["id"]
    platform = article["platform"]
    
    # TODO: 调用对应平台的评论API
    # 不同平台有不同的评论获取方式
    # 这里是占位实现
    
    existing_ids = get_existing_comment_ids(article_id)
    
    # 模拟获取评论（实际需要对接各平台API）
    new_comments = []  # 实际应该从API获取
    
    # 过滤已存在的评论（按评论ID去重）
    new_filtered = [c for c in new_comments if c["id"] not in existing_ids]
    
    # 入库
    if new_filtered:
        db = get_db()
        cursor = db.cursor()
        for comment in new_filtered:
            cursor.execute("""
                INSERT OR IGNORE INTO comments 
                (id, post_id, platform, content, nickname, 
                 liked_count, published_at, collected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                comment["id"],
                article_id,
                platform,
                comment.get("content", ""),
                comment.get("nickname", ""),
                comment.get("liked_count", 0),
                comment.get("published_at", ""),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
        db.commit()
        db.close()
    
    return {
        "article_id": article_id,
        "total_existing": len(existing_ids),
        "new_count": len(new_filtered),
        "total_after": len(existing_ids) + len(new_filtered),
    }


def collect_comments_incremental(articles: List[Dict]) -> Dict:
    """
    批量增量采集评论
    
    规则：
    - 只拉新评论，已有评论不重复采集
    - 按评论ID去重
    
    Args:
        articles: 稿件列表
        
    Returns:
        统计结果
    """
    total_new = 0
    total_articles = len(articles)
    failed_articles = 0
    
    for article in articles:
        try:
            result = collect_comments_for_article(article)
            total_new += result["new_count"]
        except Exception as e:
            print(f"[评论采集] 失败 {article['id']}: {e}")
            failed_articles += 1
    
    return {
        "total_articles": total_articles,
        "total_new_comments": total_new,
        "failed_articles": failed_articles,
    }


def run_comment_collection(start_time: str, end_time: str, enable_hot_refresh: bool = True) -> Dict:
    """
    执行完整的评论采集流程
    
    流程：
    1. 拉取时间窗口内新稿件的全部评论
    2. （可选）对近7天高热度稿件做评论增量刷新
    
    Args:
        start_time: 开始时间
        end_time: 结束时间
        enable_hot_refresh: 是否启用高热度稿件增量刷新
        
    Returns:
        统计结果
    """
    print(f"[评论采集] 时间窗口: [{start_time}, {end_time})")
    
    # 第一步：新稿件评论全量采集
    window_articles = get_window_articles(start_time, end_time)
    print(f"[评论采集] 窗口内新稿件: {len(window_articles)} 篇")
    
    window_result = collect_comments_incremental(window_articles)
    print(f"[评论采集] 新稿件新增评论: {window_result['total_new_comments']} 条")
    
    # 第二步：近7天高热度稿件增量刷新
    hot_result = {"total_articles": 0, "total_new_comments": 0}
    if enable_hot_refresh:
        hot_articles = get_hot_articles_last_7days(days=7, min_hot=100)
        # 排除已经在窗口内的稿件（避免重复采集）
        window_ids = {a["id"] for a in window_articles}
        hot_to_refresh = [a for a in hot_articles if a["id"] not in window_ids]
        print(f"[评论采集] 近7天高热度稿件（需增量刷新）: {len(hot_to_refresh)} 篇")
        
        if hot_to_refresh:
            hot_result = collect_comments_incremental(hot_to_refresh)
            print(f"[评论采集] 高热度稿件新增评论: {hot_result['total_new_comments']} 条")
    
    # 汇总
    total_new = window_result["total_new_comments"] + hot_result["total_new_comments"]
    total_articles = window_result["total_articles"] + hot_result["total_articles"]
    
    print(f"[评论采集] 完成：共处理 {total_articles} 篇，新增 {total_new} 条评论")
    
    return {
        "window_articles": window_result["total_articles"],
        "window_new_comments": window_result["total_new_comments"],
        "hot_articles": hot_result["total_articles"],
        "hot_new_comments": hot_result["total_new_comments"],
        "total_new_comments": total_new,
        "failed_articles": window_result.get("failed_articles", 0) + hot_result.get("failed_articles", 0),
    }


if __name__ == "__main__":
    # 测试占位
    print("评论采集模块就绪")
    print("功能：")
    print("  1. 评论跟着稿件走，不按评论时间筛选")
    print("  2. 按评论ID去重")
    print("  3. 近7天高热度稿件评论增量刷新")
    print("  4. 对接各平台评论API后即可使用")
