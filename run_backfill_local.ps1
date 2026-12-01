# is_local_issue 回填补完 - 一次性（2026-09-02 排程，09-03 白天执行，避开 00:00 全量）
# 跑 analyze --backfill-local --limit 0 --max-run 5000 --workers 8，补判旧帖属地字段。
# 不取 .analyze.lock（backfill-local 模式自带），与 backlog/批次流程可并行。
# 日志：单滚动文件 logs\backfill_local.log（带时间戳头尾；超 5MB 轮转 .old）。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲 ~4KB：不加这行，跑完前日志像空的
$root = "E:\workspace\ai-sentiment"

# 2026-11-13：计划任务会话里 python tempfile 找不到可用临时目录（同 run_full_crawl.ps1
# 10-21 的坑，晚报从 10-28 起每晚 jieba 初始化即崩、晚报/事件归组全挂）。
# 整棵进程树钉到项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "backfill_local.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "backfill_local.log.old")
}

"=== 属地回填开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

# 回填前快照（自验证：count(1) 避开 PS 对 * 的 globbing）
$before = & $py -c "import sqlite3; print(sqlite3.connect(r'E:\workspace\ai-sentiment\data\sentiment.db').execute('select count(1) from analyses where is_local_issue is null').fetchone()[0])" 2>&1
"[verify] 回填前 is_local_issue NULL = $before" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\analyze.py") --backfill-local --limit 0 --max-run 5000 --workers 8 2>&1 | Add-Content -Path $logFile -Encoding utf8

# 回填后快照（自验证）
$after = & $py -c "import sqlite3; print(sqlite3.connect(r'E:\workspace\ai-sentiment\data\sentiment.db').execute('select count(1) from analyses where is_local_issue is null').fetchone()[0])" 2>&1
"[verify] 回填后 is_local_issue NULL = $after（应远小于 $before）" | Add-Content -Path $logFile -Encoding utf8

"=== 属地回填结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
