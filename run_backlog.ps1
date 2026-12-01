# 积压消化 - 每30分钟执行（计划任务 ai-sentiment-backlog，运维笔记 #36，2026-08-28 建议②）
# 跑 analyze --mode backlog --max-run 400 --workers 6，消化全部未分析帖（热度优先）。
# 互斥：logs\.analyze.lock（上一轮未结束则本轮直接跳过，analyze 内部 exit 3）。
# 日志：单滚动文件 logs\backlog_digest.log（每轮带时间戳头尾；超 5MB 轮转为 .old）。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲 ~4KB：不加这行，批次跑完前日志像空的（09-02 复盘补）
$root = "E:\workspace\ai-sentiment"
# 2026-10-21：计划任务会话里 python tempfile 找不到可用临时目录（tempfile.gettempdir()
# 抛 FileNotFoundError），导致 sqlite 外部排序 / Playwright mkdtemp 失败。整棵进程树钉到
# 项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "backlog_digest.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "backlog_digest.log.old")
}

"=== 积压消化开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\analyze.py") --mode backlog --limit 0 --max-run 400 --workers 6 2>&1 | Add-Content -Path $logFile -Encoding utf8

"=== 积压消化结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
