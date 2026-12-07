# 官媒网站直采 - 每 120 分钟执行（2026-11-06）
# 采集 7 家：太原新闻网、太原广电网 ｜ 央广网·山西、新华网·山西、人民网·山西、中新网·山西 ｜ 山西新闻网
# 入库：posts（platform='site'，source_id/source_class/source_tier 区分信源、渠道大类与档位）
# 与社媒采集完全解耦：不取 logs\.crawl.lock、不占出口、风控无关，只发少量静态请求。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲 ~4KB（09-02 复盘）
$root = "E:\workspace\ai-sentiment"

# 2026-11-13：计划任务会话里 python tempfile 找不到可用临时目录（同 run_full_crawl.ps1
# 10-21 的坑，晚报从 10-28 起每晚 jieba 初始化即崩、晚报/事件归组全挂）。
# 整棵进程树钉到项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "site_collect_task.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "site_collect_task.log.old")
}

"=== 官媒直采 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

# 跑批期间钉住电源（交流电空闲 5 分钟即待机，睡过去等同没跑）
. (Join-Path $root "scripts\power_keepawake.ps1")
$awakeOk = Start-KeepAwake
"[power] 已申请阻止待机: $awakeOk" | Add-Content -Path $logFile -Encoding utf8
try {
    & $py (Join-Path $root "pipeline\site_collect.py") 2>&1 | Add-Content -Path $logFile -Encoding utf8
} finally {
    try { [void](Stop-KeepAwake) } catch { }
}

"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
