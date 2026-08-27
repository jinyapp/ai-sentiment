# 全量爬取 - 每日03:00执行
$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$py   = Join-Path $root ".venv\Scripts\python.exe"
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path ($root + "\logs") "full_$stamp.log"

"=== 全量爬取开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

# 全量爬取：过去24小时所有命中属地词的内容（入口：顶层 crawl_full.py）
& $py (Join-Path $root "crawl_full.py") 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

"=== 全量爬取结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
