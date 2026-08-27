# 高频增量爬取 - 每日15:00执行（08-27 降频：10/16/22 三批 → 15:00 单批）
$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$py   = Join-Path $root ".venv\Scripts\python.exe"
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path ($root + "\logs") "inc_15_$stamp.log"

"=== 高频增量(15:00)开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

# 高频增量：过去12小时（[今日03:00, 今日15:00)）四大主题专项抓取（入口：顶层 crawl_incremental.py）
& $py (Join-Path $root "crawl_incremental.py") --batch 15 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

"=== 高频增量(15:00)结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
