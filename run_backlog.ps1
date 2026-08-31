# 积压消化 - 每30分钟执行（计划任务 ai-sentiment-backlog，运维笔记 #36，2026-08-28 建议②）
# 跑 analyze --mode backlog --max-run 400 --workers 6，消化全部未分析帖（热度优先）。
# 互斥：logs\.analyze.lock（上一轮未结束则本轮直接跳过，analyze 内部 exit 3）。
# 日志：单滚动文件 logs\backlog_digest.log（每轮带时间戳头尾；超 5MB 轮转为 .old）。
$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "backlog_digest.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "backlog_digest.log.old")
}

"=== 积压消化开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\analyze.py") --mode backlog --limit 0 --max-run 400 --workers 6 2>&1 | Add-Content -Path $logFile -Encoding utf8

"=== 积压消化结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
