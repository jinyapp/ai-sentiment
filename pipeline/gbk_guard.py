"""计划任务 GBK(cp936) 控制台守卫（运维笔记 #23 铁律）。

Windows 计划任务下 Python 的 stdout/stderr 编码为 cp936：print 含 emoji 或
非 GBK 字符时会抛 UnicodeEncodeError 中断该步（08-25 events.py 曾因此崩溃）。
本模块在 import 时把 stdout/stderr 统一 reconfigure(errors="replace")——不可编码
字符降级为 `?`，中文不受影响、日志保持可读。

用法：在计划路径脚本（analyze/report/crawl_full/crawl_incremental/collect_social/
application_layer/health_check/weibo_city_hot/douyin_city_hot/status/weekly_review/
events）顶部 `import gbk_guard  # noqa: F401`（副作用导入即可；先保证 pipeline 目录在
sys.path，再 import）。2026-09-02 起全部计划入口已覆盖（待做事项#3 收口）。
文件内容里的 emoji（report.py 生成的 markdown、邮件正文）不受影响——它们写 UTF-8
文件，不经过控制台编码。
"""
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):  # 非计划任务环境（交互终端）可能不支持 reconfigure
        pass
