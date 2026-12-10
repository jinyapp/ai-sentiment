# 热榜话题增量转采集 - 每120分钟执行（2026-10-27 P2-1）
# 与 run_wb_city_hot.ps1（x:00 抓榜）错开 30 分钟：x:30 时榜单已刷新完，采的是最新话题。
# hot_crawl.py 自己做四道保护：活跃时段（07~23）/ 风控冷却 / 采集锁 / 单轮限额，
# 任一不满足就静默跳过，绝不阻断——本脚本只管调用和记日志。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲，不加这行日志像空的
$root = "E:\workspace\ai-sentiment"

# 2026-11-13：计划任务会话里 python tempfile 找不到可用临时目录（同 run_full_crawl.ps1
# 10-21 的坑，晚报从 10-28 起每晚 jieba 初始化即崩、晚报/事件归组全挂）。
# 整棵进程树钉到项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "hot_crawl.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "hot_crawl.log.old")
}

"=== 热榜转采集 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

# 跑批期间钉住电源（交流电空闲 5 分钟即待机，睡过去等同没跑）
. (Join-Path $root "scripts\power_keepawake.ps1")
$awakeOk = Start-KeepAwake
"[power] 已申请阻止待机: $awakeOk" | Add-Content -Path $logFile -Encoding utf8
try {
    & $py (Join-Path $root "pipeline\hot_crawl.py") 2>&1 | Add-Content -Path $logFile -Encoding utf8
} finally {
    try { [void](Stop-KeepAwake) } catch { }
}

# 2026-12-10：头条热榜热度值落库（1 次 HTTP 请求，0.3 秒）。头条帖的赞/评/转在采集源头
# 就是写死的 0（TrendRadar 只存 title/rank/url），唯一能拿到的是榜单 HotValue。热榜条目不
# 留档、几小时就换一批，所以要跟着 2 小时一轮的热榜节奏抓，事后再补就补不到了。
& $py (Join-Path $root "pipeline\stats_refresh.py") --platforms tt --days 2 2>&1 | Add-Content -Path $logFile -Encoding utf8

"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
