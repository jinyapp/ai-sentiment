# register_egress_guard.ps1 - 注册出口守护计划任务（2026-10-19）
#
# 幂等：重复执行会覆盖同名任务（-Force）。
# 以管理员身份运行：右键 PowerShell「以管理员身份运行」，然后
#   powershell -ExecutionPolicy Bypass -File E:\workspace\ai-sentiment\scripts\register_egress_guard.ps1
#
# 作用：每 5 分钟跑 scripts\egress_guard.ps1（内部 = Invoke-EgressReconcile）。
#   拔插数据线后手机路由恢复 metric=0、批次被强杀导致出口卡在手机 —— 都能在 5 分钟内自愈。
# 撤销：Unregister-ScheduledTask -TaskName "ai-sentiment-egress-guard" -Confirm:$false

$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"
$vbs  = Join-Path $root "scripts\run_hidden.vbs"
$ps1  = Join-Path $root "scripts\egress_guard.ps1"

if (-not (Test-Path $vbs)) { throw "missing $vbs" }
if (-not (Test-Path $ps1)) { throw "missing $ps1" }

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$ps1`""
$trigger = New-ScheduledTaskTrigger -Daily -At 00:00
$rep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" `
    -Namespace "Root/Microsoft/Windows/TaskScheduler" `
    -Property @{ Interval = "PT5M" } -ClientOnly
$trigger.Repetition = $rep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)

Register-ScheduledTask -TaskName "ai-sentiment-egress-guard" -Action $action -Trigger $trigger `
    -Settings $settings -RunLevel Highest -Force `
    -Description "太原舆情系统 - 出口守护（每5分钟 reconcile：批次占手机出口/其余时间回收办公网）" | Out-Null

$t = Get-ScheduledTask -TaskName "ai-sentiment-egress-guard"
Write-Host ("已注册: " + $t.TaskName + "  state=" + $t.State + "  interval=" + $t.Triggers[0].Repetition.Interval)
