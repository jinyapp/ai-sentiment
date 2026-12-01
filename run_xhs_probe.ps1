# xhs 最小验证探针（2026-10-23）
# 用途：判断 xhs 采集失败到底是「cookie 失效 / 账号被标记」还是「采集量太大」。
#       不进入 crawl_full / crawl_incremental 主流程，不入库、不发简报、不改词表。
#
# 用法（二选一）：
#   powershell -ExecutionPolicy Bypass -File E:\workspace\ai-sentiment\run_xhs_probe.ps1
#   或直接：E:\workspace\ai-sentiment\.venv\Scripts\python.exe scripts\xhs_probe.py
#
# 换完 cookie 后跑这个，看报告最后一行【判定】：
#   USABLE            → 链路通了，可以谈恢复采集
#   COOKIE_EXPIRED    → 这枚 web_session 还是死的，重新登录后再取
#   BLOCKED_ON_FIRST  → 登录有效但首个请求就被 461，账号/出口被标记（压量无用）
param(
    [string]$Words = "",
    [switch]$WithPhoneEgress
)
$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$env:TEMP = Join-Path $root ".tmp"
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"

$stamp = Get-Date -Format "yyyy-MM-dd_HHmm"
$runLog = Join-Path ($root + "\logs") "probe_run_$stamp.txt"

$pyArgs = @((Join-Path $root "scripts\xhs_probe.py"))
if ($Words) { $pyArgs += @("--words", $Words) }

$egressOk = $false
if ($WithPhoneEgress) {
    try {
        . (Join-Path $root "scripts\egress_lib.ps1")
        Enter-CrawlerEgress -Job "xhsprobe" -LogFile $runLog
        $egressOk = $true
    } catch {
        "[egress] 占出口失败，按当前网络继续: $($_.Exception.Message)" | Out-File -Append -FilePath $runLog -Encoding utf8
    }
}

try {
    & (Join-Path $root ".venv\Scripts\python.exe") @pyArgs 2>&1 |
        Out-File -FilePath $runLog -Encoding utf8
    "exit=$LASTEXITCODE" | Out-File -Append -FilePath $runLog -Encoding utf8
} finally {
    if ($egressOk) {
        try { Exit-CrawlerEgress -Job "xhsprobe" -LogFile $runLog } catch { }
    }
}

# 把判定段回显到控制台（报告全文在 logs/xhs_probe_*.log）
Get-Content $runLog -Encoding utf8 | Select-Object -First 26
