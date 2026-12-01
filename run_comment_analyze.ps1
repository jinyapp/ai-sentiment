<#
  ai-sentiment 评论抽样分析批（P2-2，2026-10-27）

  为什么独立一个计划任务，而不是塞进 run_daily：
    run_daily 20:30 跑，它决定晚报能不能按时发。评论判定是「补维度」不是「出报告」，
    一旦卡住（模型慢/超时）不该拖住发报。独立任务崩了只影响评论区情绪的新鲜度，
    体检会对「近 24h 零新增」告警。

  时段：每 2 小时一次，:20 触发；00:20/02:20 落在全量批窗口内，脚本自己让路
  （QUIET_HOURS，GPU 让给 analyze，避免拉低晚报分析覆盖率）。
#>
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

# 2026-11-13：计划任务会话里 python tempfile 找不到可用临时目录（同 run_full_crawl.ps1
# 10-21 的坑，晚报从 10-28 起每晚 jieba 初始化即崩、晚报/事件归组全挂）。
# 整棵进程树钉到项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$logFile = Join-Path $logDir "comment_analyze.log"

"=== 开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
& $py (Join-Path $root "pipeline\comment_analyze.py") --budget 1500 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8
"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
