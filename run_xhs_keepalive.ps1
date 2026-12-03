# 小红书登录态保活 - 每 3 小时（2026-12-03）
# 作用：CDP Chrome 里打开/复用 xhs 页 → 读真实登录态 → 活着就同步 cookie + 清风控冷却；
#       掉线就写 logs\xhs_alert.txt 与 run_log(kind='xhs_keepalive')，由 health_check 的告警链路带走。
# 为什么不用 .venv：判活与 cookie 同步都依赖 playwright，只有 MediaCrawler 的 venv 有。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
$py = Join-Path $root "vendor\MediaCrawler\.venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "xhs_keepalive.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 3MB)) {
    Move-Item -Force $logFile ($logFile + ".old")
}

"=== xhs 保活 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8
& $py (Join-Path $root "scripts\xhs_keepalive.py") 2>&1 | Add-Content -Path $logFile -Encoding utf8
$code = $LASTEXITCODE
"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit=$code ===" | Add-Content -Path $logFile -Encoding utf8
exit $code
