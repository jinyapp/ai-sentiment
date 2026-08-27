# coding=utf-8
"""已废弃占位：增量爬取入口已迁移到项目根目录 crawl_incremental.py。

旧版骨架（本文件）按最终架构拆分为：
  - crawl_incremental.py      顶层入口（10/16/22 点增量批次，按主题搜索）
  - pipeline/crawl_common.py  共享原语（窗口/词表/剪枝/简报/邮件）
  - pipeline/collect_social.py MediaCrawler 子进程封装与 JSONL 入库

请直接运行：  python crawl_incremental.py --help
"""
import sys

print("pipeline/crawl_incremental.py 已废弃：请使用顶层入口 crawl_incremental.py")
sys.exit(2)
