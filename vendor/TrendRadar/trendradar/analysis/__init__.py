# coding=utf-8
"""
事件聚合分析模块
将不同平台、不同标题但报道同一事件的文章聚合为主题事件
"""
from trendradar.analysis.event_clustering import EventCluster, EventClustering

__all__ = ["EventCluster", "EventClustering"]
