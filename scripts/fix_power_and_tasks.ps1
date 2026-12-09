# 一次性系统级修复（需要「以管理员身份运行 PowerShell」）
# 2026-12-09：以下三件事都要管理员，普通会话 Set-ScheduledTask / Register-ScheduledTask 会报「拒绝访问」。
#   .\scripts\fix_power_and_tasks.ps1
# 说明：自动睡眠已在普通会话用 powercfg 关掉了（standby/hibernate 的 AC/DC 都设为「从不」），
#       这里再设一遍是为了换电源方案后不反弹。

$ErrorActionPreference = "Continue"

Write-Host "[1/3] 关闭自动睡眠与休眠"
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change standby-timeout-dc 0
powercfg /change hibernate-timeout-dc 0
# 合盖/电源键动作保持不变，避免影响使用习惯

Write-Host "[2/3] 放开「用电池就不启动」"
# 这四个当初建任务时带了 DisallowStartIfOnBatteries=True，接 UPS 或掉电切电池时直接不跑；
# inc-18 还带 StopIfGoingOnBatteries=True，晚高峰增量会半路被杀。
$names = @(
    "ai-sentiment-backfill-local",
    "ai-sentiment-evening",
    "ai-sentiment-inc-18",
    "ai-sentiment-xhs-keepalive"
)
foreach ($n in $names) {
    $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if (-not $t) { Write-Host "  跳过（不存在）: $n"; continue }
    $s = $t.Settings
    $s.DisallowStartIfOnBatteries = $false
    $s.StopIfGoingOnBatteries = $false
    $s.StartWhenAvailable = $true
    try {
        Set-ScheduledTask -TaskName $n -Settings $s | Out-Null
        Write-Host "  已放开: $n"
    } catch {
        Write-Host "  失败: $n — $($_.Exception.Message)"
    }
}

Write-Host "[3/3] 注册 .tmp 每周清理"
# 本机 Python unlink 静默失效（删不掉也不报错），只能靠 PowerShell Remove-Item。
$cleanCmd = 'Remove-Item "E:\workspace\ai-sentiment\.tmp\*" -Recurse -Force -ErrorAction SilentlyContinue'
$act = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -Command $cleanCmd"
$trg = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 03:30
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
try {
    Register-ScheduledTask -TaskName "ai-sentiment-tmp-cleanup" -Action $act -Trigger $trg `
        -Settings $set -Description "每周清理 .tmp（Python unlink 在本机静默失效）" -Force | Out-Null
    Write-Host "  已注册 ai-sentiment-tmp-cleanup（每周日 03:30）"
} catch {
    Write-Host "  失败: $($_.Exception.Message)"
}

Write-Host "`n复核："
foreach ($n in $names + "ai-sentiment-tmp-cleanup") {
    $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if ($t) {
        "{0,-32} bat={1} stop={2} state={3}" -f $n,
            $t.Settings.DisallowStartIfOnBatteries, $t.Settings.StopIfGoingOnBatteries, $t.State
    }
}
powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE | Select-String "当前交流电源设置索引"