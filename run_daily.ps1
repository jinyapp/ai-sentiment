# ai-sentiment 晚间舆情晚报入口（Windows 计划任务 20:30 调用）
# 2026-08-27 修订：移除社媒采集步骤（旧 pipeline\collect_social.py 全量爬取）——
#   采集已统一由新双层架构承担：03:00 全量 + 10/16/22 增量（顶层 crawl_full.py /
#   crawl_incremental.py，带 logs\.crawl.lock 互斥锁）。旧任务爬取无时间窗、无锁，
#   会与 22:00 批次撞车（双 MediaCrawler 实例互抢同一浏览器 profile 锁），内容重复。
# 流程: vLLM 情感分析(补齐未分析) -> 事件聚类(对齐晚报窗口) -> 舆情晚报推送(邮件+飞书)
# 晚报汇总当日各批次数据（数据截至 16:00 批次）；16:00~22:00 部分由 22:00 批次简报覆盖。
# 晨报(热榜关键词)由 TrendRadar 容器在 07:00 自动推送，本脚本不涉及。

$ErrorActionPreference = "Continue"
$root   = "E:\workspace\ai-sentiment"
$py     = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path $logDir "daily_$stamp.log"

"=== ai-sentiment 晚间晚报开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

# 晚报窗口 [前一日 00:00, now]（本地时间字符串，与 posts.published_at 直接比较）
# 注意：必须 .Date 归零到 00:00，不能用 AddDays(-1)（那是"昨日同一时刻"，会把
# 昨日 00:00~同一时刻 的帖子排除在事件聚类外，导致它们只能降级成单帖事件）。
$ws = (Get-Date).Date.AddDays(-1).ToString("yyyy-MM-dd HH:mm:ss")
# 2026-08-28 建议②：晚报 analyze 只做"安全网"——只补分析晚报窗口内（published_at >= $ws）
# 的未分析帖；积压消化交给独立计划任务 ai-sentiment-backlog（*/30，--mode backlog，运维笔记 #36）
& $py (Join-Path $root "pipeline\analyze.py") --mode window --window-start $ws --limit 0 --max-run 500 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
& $py (Join-Path $root "pipeline\events.py") --limit 300 --window-start $ws 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
& $py (Join-Path $root "pipeline\report.py") 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
