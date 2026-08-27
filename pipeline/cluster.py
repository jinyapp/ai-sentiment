"""
事件聚类模块：识别热点舆情事件
用法：python cluster.py [--min-cluster-size 5] [--eps 0.5]
"""
import sys
import json
import argparse
import sqlite3
from datetime import datetime
from pathlib import Path

import numpy as np
from sklearn.cluster import DBSCAN
from sentence_transformers import SentenceTransformer

# 配置
DB_PATH = Path(__file__).parent.parent / "data" / "sentiment.db"
MODEL_NAME = "BAAI/bge-m3"  # 本地模型，支持中文

def load_posts():
    """从数据库加载帖子"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.execute("""
        SELECT post_id, content, comments_count, likes_count, created_at
        FROM posts
        WHERE created_at > datetime('now', '-1 day')
    """)
    posts = []
    for row in cursor:
        posts.append({
            "post_id": row[0],
            "content": row[1],
            "comments_count": row[2] or 0,
            "likes_count": row[3] or 0,
            "created_at": row[4]
        })
    conn.close()
    return posts

def embed_posts(posts, model):
    """将帖子内容向量化"""
    print(f"[cluster] 向量化 {len(posts)} 篇帖子...")
    contents = [p["content"] for p in posts]
    embeddings = model.encode(contents, show_progress_bar=True)
    return embeddings

def cluster_events(embeddings, min_cluster_size=5, eps=0.5):
    """用 DBSCAN 聚类事件"""
    print(f"[cluster] 聚类中（min_cluster_size={min_cluster_size}, eps={eps}）...")
    clustering = DBSCAN(eps=eps, min_samples=min_cluster_size, metric='cosine')
    labels = clustering.fit_predict(embeddings)
    
    # 统计每个簇
    clusters = {}
    for i, label in enumerate(labels):
        if label == -1:  # 噪声点（不属于任何簇）
            continue
        if label not in clusters:
            clusters[label] = []
        clusters[label].append(i)
    
    print(f"[cluster] 发现 {len(clusters)} 个事件簇")
    return clusters, labels

def analyze_clusters(posts, clusters, labels, embeddings):
    """分析每个事件簇的特征"""
    events = []
    
    for cluster_id, post_indices in clusters.items():
        cluster_posts = [posts[i] for i in post_indices]
        
        # 计算簇特征
        total_comments = sum(p["comments_count"] for p in cluster_posts)
        total_likes = sum(p["likes_count"] for p in cluster_posts)
        
        # 找到代表性帖子（距离质心最近）
        cluster_embeddings = embeddings[post_indices]
        centroid = cluster_embeddings.mean(axis=0)
        distances = np.linalg.norm(cluster_embeddings - centroid, axis=1)
        representative_idx = post_indices[np.argmin(distances)]
        representative_post = posts[representative_idx]
        
        events.append({
            "event_id": cluster_id,
            "post_count": len(cluster_posts),
            "total_comments": total_comments,
            "total_likes": total_likes,
            "representative_post": representative_post,
            "post_ids": [posts[i]["post_id"] for i in post_indices]
        })
    
    # 按帖子数量排序
    events.sort(key=lambda e: e["post_count"], reverse=True)
    return events

def identify_hot_events(events, min_posts=5, min_comments=50):
    """识别大舆情事件"""
    hot_events = []
    for event in events:
        if event["post_count"] >= min_posts or event["total_comments"] >= min_comments:
            event["is_hot"] = True
            hot_events.append(event)
        else:
            event["is_hot"] = False
    
    print(f"[cluster] 识别出 {len(hot_events)} 个大舆情事件")
    return hot_events

def save_events(events, output_path):
    """保存事件分析结果"""
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(events, f, ensure_ascii=False, indent=2)
    print(f"[cluster] 事件分析结果已保存到 {output_path}")

def main():
    parser = argparse.ArgumentParser(description="事件聚类分析")
    parser.add_argument("--min-cluster-size", type=int, default=5, help="最小簇大小")
    parser.add_argument("--eps", type=float, default=0.5, help="DBSCAN 距离阈值")
    parser.add_argument("--output", type=str, default="data/events.json", help="输出文件路径")
    args = parser.parse_args()
    
    # 加载模型
    print(f"[cluster] 加载模型 {MODEL_NAME}...")
    model = SentenceTransformer(MODEL_NAME)
    
    # 加载帖子
    posts = load_posts()
    if not posts:
        print("[cluster] 没有帖子数据")
        return
    
    print(f"[cluster] 加载了 {len(posts)} 篇帖子")
    
    # 向量化
    embeddings = embed_posts(posts, model)
    
    # 聚类
    clusters, labels = cluster_events(embeddings, args.min_cluster_size, args.eps)
    
    # 分析事件
    events = analyze_clusters(posts, clusters, labels, embeddings)
    
    # 识别大舆情
    hot_events = identify_hot_events(events, args.min_cluster_size)
    
    # 保存结果
    save_events(events, args.output)
    
    # 打印摘要
    print("\n[cluster] 事件摘要：")
    for i, event in enumerate(events[:10], 1):
        hot_marker = "🔥" if event["is_hot"] else "  "
        print(f"{hot_marker} 事件 #{i}: {event['post_count']} 帖 / {event['total_comments']} 评论")
        print(f"   代表帖: {event['representative_post']['content'][:80]}...")

if __name__ == "__main__":
    main()
