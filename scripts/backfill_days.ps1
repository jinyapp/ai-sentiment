# Backfill missing days: re-run the full crawl per calendar day with --start/--end.
# Usage: powershell -File scripts\backfill_days.ps1 2026-12-05 2026-12-06
#
# Why: the 00:00 full batch only covers "yesterday". If the machine is off that day the
# hole is permanent and nothing retries it. Backfill must leave via the phone: the office
# IP was already rate-limited by douyin/weibo detail APIs. So take the lease, wait for
# egress-guard (elevated, 5-min tick) to actually move the default route to the phone and
# verify the public IP is not the office one; abort rather than crawl from the office IP.
param([Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)][string[]]$Days)

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"
$env:TEMP = Join-Path $root ".tmp"
$env:TMP = $env:TEMP
$env:PYTHONIOENCODING = "utf-8"
$py = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path $root ("logs\backfill_" + ($Days -join "_") + ".log")

function Say($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss"), $msg
    $line | Tee-Object -FilePath $logFile -Append
}

"=== backfill start $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') days: $($Days -join ', ') ===" |
    Out-File -FilePath $logFile -Encoding utf8

. (Join-Path $root "scripts\egress_lib.ps1")
$officeIp = "111.53.225.234"
$ok = $false
try {
    Enter-CrawlerEgress -Job "backfill" -LogFile $logFile
    $ok = $true
} catch {
    Say "egress acquire failed: $($_.Exception.Message)"
}

if ($ok) {
    for ($i = 1; $i -le 32; $i++) {
        Start-Sleep -Seconds 15
        $st = Get-EgressStatus
        $info = Get-PublicInfo
        Say ("probe {0}: route={1} exit={2} {3}" -f $i, $st.routeMode, $info.ip, $info.isp)
        if ($st.routeMode -eq "phone" -and $info.ip -and $info.ip -ne $officeIp) {
            Say "phone egress confirmed, starting crawl"
            break
        }
    }
    $st = Get-EgressStatus
    if ($st.routeMode -ne "phone") {
        Say "!!! phone egress not ready within 8 min, abort to avoid risk control"
        try { Exit-CrawlerEgress -Job "backfill" -LogFile $logFile } catch { }
        exit 2
    }
}

$fail = @()
foreach ($d in $Days) {
    $s = "$d 00:00:00"
    $e = "$d 23:59:59"
    Say "---- backfill $d window $s ~ $e ----"
    & $py (Join-Path $root "crawl_full.py") --start $s --end $e --no-send 2>&1 |
        Out-File -FilePath $logFile -Append -Encoding utf8
    $rc = $LASTEXITCODE
    Say "$d done rc=$rc"
    if ($rc -ne 0) { $fail += $d }
}

if ($ok) { try { Exit-CrawlerEgress -Job "backfill" -LogFile $logFile } catch { } }
$failTxt = if ($fail.Count) { $fail -join "," } else { "none" }
Say "=== backfill end, failed: $failTxt ==="