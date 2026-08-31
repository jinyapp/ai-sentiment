# coding=utf-8
"""
事件聚类核心模块
实现同一事件多来源报道的聚合
"""
import re
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Set
from datetime import datetime, timedelta

from trendradar.storage.base import NewsItem


@dataclass
class EventCluster:
    """代表一个聚合后的主题事件"""
    event_id: Optional[int] = None
    event_title: str = ""
    articles: List[NewsItem] = field(default_factory=list)
    first_publish_time: Optional[str] = None
    last_publish_time: Optional[str] = None
    hot_topic_tags: List[str] = field(default_factory=list)
    content_category: Optional[str] = None
    
    @property
    def total_articles(self) -> int:
        return len(self.articles)
    
    @property
    def platforms(self) -> Set[str]:
        return {article.source_id for article in self.articles}
    
    @property
    def total_platforms(self) -> int:
        return len(self.platforms)


class EventClustering:
    """
    事件聚类器
    将多篇报道按照主题事件聚合
    
    聚类策略：
    1. 时间窗口：只对最近N天内的文章进行聚类（同一事件的报道通常集中在短时间内爆发）
    2. 相似度计算：基于标题关键词的Jaccard相似度
    3. 贪心聚类：从第一篇开始，不断将相似度超过阈值的文章合并进来
    """
    
    def __init__(
        self,
        similarity_threshold: float = 0.3,
        max_time_window_days: int = 7,
        min_common_words: int = 2
    ):
        """
        初始化聚类器
        
        Args:
            similarity_threshold: Jaccard相似度阈值，超过此阈值认为是同一事件
            max_time_window_days: 最大时间窗口（天），超过此时间间隔不合并
            min_common_words: 最少公共关键词数量
        """
        self.similarity_threshold = similarity_threshold
        self.max_time_window_days = max_time_window_days
        self.min_common_words = min_common_words
    
    def _tokenize_title(self, title: str) -> Set[str]:
        """将标题分词，提取关键词，去除停用词"""
        # 去除标点符号和常见虚词
        stopwords = {'的', '了', '和', '是', '在', '我', '有', '也', '就', '不', 
                    '要', '会', '可以', '这个', '那个', '一个', '什么', '哪些',
                    '如何', '怎么', '为什么', '啊', '哦', '呢', '吧', '吗', '啦'}
        
        # 简单分词（按字符/词语分割，后续可以升级为更准确的分词）
        title = re.sub(r'[^\w\u4e00-\u9fff]+', ' ', title)
        words = set()
        
        # 按词语分割，同时保留单个字（对于中文，有些单字也是重要关键词）
        for word in title.split():
            if len(word) == 1:
                if word not in stopwords:
                    words.add(word)
            else:
                # 添加整个词
                if word not in stopwords:
                    words.add(word)
                # 对于长词，也添加单字
                for char in word:
                    if char not in stopwords and len(char.strip()) > 0:
                        words.add(char)
        
        return words
    
    def _jaccard_similarity(self, words1: Set[str], words2: Set[str]) -> float:
        """计算Jaccard相似度"""
        if not words1 or not words2:
            return 0.0
        intersection = len(words1 & words2)
        union = len(words1 | words2)
        return intersection / union if union > 0 else 0.0
    
    def _parse_time(self, time_str: str) -> datetime:
        """解析时间字符串为datetime"""
        # 格式通常是 "YYYY-MM-DD HH:MM:SS" 或者 "YYYY-MM-DD"
        try:
            if ' ' in time_str:
                return datetime.strptime(time_str, '%Y-%m-%d %H:%M:%S')
            else:
                return datetime.strptime(time_str, '%Y-%m-%d')
        except ValueError:
            # 如果解析失败，返回当前时间
            return datetime.now()
    
    def _is_time_overlap(self, time1: str, time2: str) -> bool:
        """检查两篇文章的时间是否在允许的时间窗口内"""
        dt1 = self._parse_time(time1)
        dt2 = self._parse_time(time2)
        delta = abs((dt1 - dt2).days)
        return delta <= self.max_time_window_days
    
    def cluster(self, articles: List[NewsItem]) -> List[EventCluster]:
        """
        对文章列表进行事件聚类
        
        Args:
            articles: 待聚类的文章列表
            
        Returns:
            聚类后的事件列表
        """
        if not articles:
            return []
        
        # 按时间排序（从早到晚）
        sorted_articles = sorted(
            articles,
            key=lambda x: self._parse_time(x.first_time or x.crawl_time)
        )
        
        clusters: List[EventCluster] = []
        unclustered = list(sorted_articles)
        
        # 贪心聚类
        while unclustered:
            # 取出第一篇作为新聚类的种子
            current_article = unclustered.pop(0)
            current_words = self._tokenize_title(current_article.title)
            current_time = current_article.first_time or current_article.crawl_time
            
            cluster = EventCluster(
                event_title=current_article.title,
                articles=[current_article],
                first_publish_time=current_time,
                last_publish_time=current_time
            )
            
            # 查找所有和当前聚类相似的文章
            i = 0
            while i < len(unclustered):
                article = unclustered[i]
                article_time = article.first_time or article.crawl_time
                
                # 先检查时间窗口
                if not self._is_time_overlap(current_time, article_time):
                    i += 1
                    continue
                
                # 计算相似度
                article_words = self._tokenize_title(article.title)
                similarity = self._jaccard_similarity(current_words, article_words)
                intersection = len(current_words & article_words)
                
                # 如果相似度超过阈值并且公共词达到最小数量，合并到当前聚类
                if similarity >= self.similarity_threshold and intersection >= self.min_common_words:
                    cluster.articles.append(article)
                    # 更新最新发布时间
                    article_dt = self._parse_time(article_time)
                    last_dt = self._parse_time(cluster.last_publish_time)
                    if article_dt > last_dt:
                        cluster.last_publish_time = article_time
                    # 更新关键词集合
                    current_words.update(article_words)
                    # 从未聚类列表移除
                    unclustered.pop(i)
                else:
                    i += 1
            
            # 如果聚类后只有一篇文章，仍然保留（单独作为一个事件）
            # 这样所有文章都会被分配到某个事件
            clusters.append(cluster)
        
        # 为每个事件生成概括标题（取字数适中、关键词最多的标题）
        for cluster in clusters:
            if cluster.total_articles > 1:
                self._generate_event_title(cluster)
        
        return clusters
    
    def _generate_event_title(self, cluster: EventCluster) -> None:
        """为事件生成概括标题（选择最有代表性的标题）"""
        # 策略：选择包含最多公共关键词的标题作为事件标题
        all_words = set()
        for article in cluster.articles:
            all_words.update(self._tokenize_title(article.title))
        
        max_score = 0
        best_title = cluster.articles[0].title
        
        for article in cluster.articles:
            words = self._tokenize_title(article.title)
            # 分数 = 公共关键词数量 / 标题长度
            common = len(words & all_words)
            score = common / (len(article.title) + 1)
            if score > max_score:
                max_score = score
                best_title = article.title
        
        # 如果标题太长，做适当截断
        if len(best_title) > 30:
            # 尝试在合适的位置截断
            best_title = best_title[:27] + "..."
        
        cluster.event_title = best_title
    
    def get_article_event_mapping(self, clusters: List[EventCluster]) -> Dict[int, int]:
        """获取文章ID到事件ID的映射关系"""
        mapping = {}
        for cluster in clusters:
            if cluster.event_id is None:
                continue
            for article in cluster.articles:
                if hasattr(article, 'id') and article.id is not None:
                    mapping[article.id] = cluster.event_id
        return mapping
