"""
轻量级事件聚类模块（不依赖 sentence-transformers）
使用 TF-IDF + 余弦相似度进行事件识别
"""
import json
import sqlite3
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from math import log

DB_PATH = Path(__file__).parent.parent / "data" / "sentiment.db"

def load_posts(days: int = 7):
    """从数据库加载帖子（默认最近 7 天，微博帖子发布时间跨度大）"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.execute(f"""
        SELECT id, content, comment_count, liked_count, published_at, keyword
        FROM posts
        WHERE published_at > datetime('now', '-{days} day')
    """)
    posts = []
    for row in cursor:
        posts.append({
            "post_id": row[0],
            "content": row[1] or "",
            "comments_count": row[2] or 0,
            "likes_count": row[3] or 0,
            "created_at": row[4],
            "source_keyword": row[5]
        })
    conn.close()
    return posts

def tokenize(text):
    """简单的中文分词（基于字符和常见词组）"""
    # 移除标点和特殊字符
    text = re.sub(r'[^\w\s]', ' ', text)
    # 提取 2-4 字的词组（简单启发式）
    words = []
    for i in range(len(text) - 1):
        if text[i].isalpha() or '\u4e00' <= text[i] <= '\u9fff':
            words.append(text[i:i+2])
        if i < len(text) - 2:
            words.append(text[i:i+3])
    return words

def compute_tfidf(posts):
    """计算 TF-IDF"""
    # 统计每个词在多少帖子中出现
    doc_freq = Counter()
    post_terms = []
    
    for post in posts:
        terms = tokenize(post["content"])
        post_terms.append(terms)
        unique_terms = set(terms)
        for term in unique_terms:
            doc_freq[term] += 1
    
    # 计算 TF-IDF
    tfidf_vectors = []
    n_docs = len(posts)
    
    for terms in post_terms:
        tf = Counter(terms)
        tfidf = {}
        for term, count in tf.items():
            idf = log(n_docs / (1 + doc_freq[term]))
            tfidf[term] = count * idf
        tfidf_vectors.append(tfidf)
    
    return tfidf_vectors

def cosine_similarity(v1, v2):
    """计算余弦相似度"""
    common_terms = set(v1.keys()) & set(v2.keys())
    if not common_terms:
        return 0.0
    
    dot_product = sum(v1[t] * v2[t] for t in common_terms)
    norm1 = sum(v ** 2 for v in v1.values()) ** 0.5
    norm2 = sum(v ** 2 for v in v2.values()) ** 0.5
    
    if norm1 == 0 or norm2 == 0:
        return 0.0
    
    return dot_product / (norm1 * norm2)

def cluster_events(posts, tfidf_vectors, threshold=0.3):
    """基于相似度阈值进行事件聚类"""
    n = len(posts)
    clusters = []
    assigned = [False] * n
    
    for i in range(n):
        if assigned[i]:
            continue
        
        # 创建新簇
        cluster = [i]
        assigned[i] = True
        
        # 找到所有相似的帖子
        for j in range(i + 1, n):
            if assigned[j]:
                continue
            sim = cosine_similarity(tfidf_vectors[i], tfidf_vectors[j])
            if sim >= threshold:
                cluster.append(j)
                assigned[j] = True
        
        clusters.append(cluster)
    
    return clusters

def analyze_clusters(posts, clusters):
    """分析每个事件簇"""
    events = []
    
    for cluster_indices in clusters:
        if len(cluster_indices) < 2:  # 忽略单个帖子的簇
            continue
        
        cluster_posts = [posts[i] for i in cluster_indices]
        
        # 计算簇特征
        total_comments = sum(p["comments_count"] for p in cluster_posts)
        total_likes = sum(p["likes_count"] for p in cluster_posts)
        
        # 找到代表性帖子（评论数最多的）
        representative = max(cluster_posts, key=lambda p: p["comments_count"])
        
        # 提取关键词（出现频率最高的 2-3 字词组）
        all_terms = []
        for p in cluster_posts:
            all_terms.extend(tokenize(p["content"]))
        top_terms = Counter(all_terms).most_common(5)
        
        events.append({
            "event_id": len(events) + 1,
            "post_count": len(cluster_posts),
            "total_comments": total_comments,
            "total_likes": total_likes,
            "representative_post": representative,
            "top_terms": [t[0] for t in top_terms],
            "post_ids": [p["post_id"] for p in cluster_posts]
        })
    
    # 按帖子数量排序
    events.sort(key=lambda e: e["post_count"], reverse=True)
    return events

def identify_hot_events(events, min_posts=3, min_comments=20):
    """识别大舆情事件"""
    hot_events = []
    for event in events:
        if event["post_count"] >= min_posts or event["total_comments"] >= min_comments:
            event["is_hot"] = True
            hot_events.append(event)
        else:
            event["is_hot"] = False
    
    return hot_events

def main():
    print("[cluster] 加载帖子数据...")
    posts = load_posts()
    if not posts:
        print("[cluster] 没有帖子数据")
        return
    
    print(f"[cluster] 加载了 {len(posts)} 篇帖子")
    
    print("[cluster] 计算 TF-IDF...")
    tfidf_vectors = compute_tfidf(posts)
    
    print("[cluster] 事件聚类中...")
    clusters = cluster_events(posts, tfidf_vectors, threshold=0.3)
    
    print(f"[cluster] 发现 {len(clusters)} 个事件簇")
    
    events = analyze_clusters(posts, clusters)
    hot_events = identify_hot_events(events, min_posts=3, min_comments=20)
    
    print(f"[cluster] 识别出 {len(hot_events)} 个大舆情事件\n")
    
    # 打印摘要
    print("=" * 80)
    print("📊 事件聚类结果")
    print("=" * 80)
    
    for i, event in enumerate(events[:10], 1):
        hot_marker = "🔥" if event["is_hot"] else "  "
        print(f"\n{hot_marker} 事件 #{i}: {event['post_count']} 帖 / {event['total_comments']} 评论 / {event['total_likes']} 点赞")
        print(f"   关键词: {', '.join(event['top_terms'][:5])}")
        print(f"   代表帖: {event['representative_post']['content'][:100]}...")
    
    # 保存结果
    output_path = Path(__file__).parent.parent / "data" / "events.json"
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(events, f, ensure_ascii=False, indent=2)
    
    print(f"\n[cluster] 事件分析结果已保存到 {output_path}")

if __name__ == "__main__":
    main()
