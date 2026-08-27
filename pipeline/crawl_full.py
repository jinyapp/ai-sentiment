# coding=utf-8
"""已废弃占位：全量爬取入口已迁移到项目根目录 crawl_full.py。

旧版骨架（本文件）按最终架构拆分为：
  - crawl_full.py            顶层入口（03:00 全量批次，含热帖评论刷新）
  - pipeline/crawl_common.py 共享原语（窗口/词表/剪枝/简报/邮件）
  - pipeline/collect_social.py MediaCrawler 子进程封装与 JSONL 入库

请直接运行：  python crawl_full.py --help
"""
import sys

print("pipeline/crawl_full.py 已废弃：请使用顶层入口 crawl_full.py")
sys.exit(2)
