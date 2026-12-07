# Enable "wake the computer to run this task" on the core ai-sentiment tasks.
# Must run elevated (Set-ScheduledTask needs admin). Writes a result log either way.
$root = "E:\workspace\ai-sentiment"
$log = Join-Path $root "logs\set_task_wake.log"
$names = @(
    "ai-sentiment-full",
    "ai-sentiment-inc-18",
    "ai-sentiment-site",
    "ai-sentiment-hot-crawl",
    "ai-sentiment-final-report"
)

"=== set wake start $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $log -Encoding utf8
foreach ($n in $names) {
    try {
        $t = Get-ScheduledTask -TaskName $n -ErrorAction Stop
        $s = $t.Settings
        $s.WakeToRun = $true
        Set-ScheduledTask -TaskName $n -Settings $s -ErrorAction Stop | Out-Null
        $now = (Get-ScheduledTask -TaskName $n).Settings.WakeToRun
        "$n -> WakeToRun=$now" | Out-File -FilePath $log -Append -Encoding utf8
    } catch {
        "$n -> FAILED $($_.Exception.Message)" | Out-File -FilePath $log -Append -Encoding utf8
    }
}
"=== set wake end $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $log -Append -Encoding utf8