# 同城/本地热榜榜单刷新 - 每120分钟(2小时)执行（2026-09-15 从 60 分钟降频）
# ① weibo_city_hot.py --refresh：微博太原同城热搜（CDP 登录态）
# ② douyin_city_hot.py --refresh：抖音全国热搜 + 山西/太原过滤（免登录）
# 产物 data/hot/weibo_taiyuan_*.{json,txt} / douyin_taiyuan_*.{json,txt}
# 供 TrendRadar 晨报 local_file 源（weibo-taiyuan / douyin-taiyuan）+ crawl_full T3 消费。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲 ~4KB：不加这行，批次跑完前日志像空的（09-02 复盘补）
$root = "E:\workspace\ai-sentiment"

# 2026-11-13：计划任务会话里 python tempfile 找不到可用临时目录（同 run_full_crawl.ps1
# 10-21 的坑，晚报从 10-28 起每晚 jieba 初始化即崩、晚报/事件归组全挂）。
# 整棵进程树钉到项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "wb_city_hot.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "wb_city_hot.log.old")
}

"=== 同城热搜刷新 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\weibo_city_hot.py") --refresh 2>&1 | Add-Content -Path $logFile -Encoding utf8
& $py (Join-Path $root "pipeline\douyin_city_hot.py") --refresh 2>&1 | Add-Content -Path $logFile -Encoding utf8

"=== 刷新结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
