# register_console_task.ps1 - 注册事件治理台常驻任务（2026-12-16）
#
# 幂等：重复执行覆盖同名任务。任务名 ai-sentiment-console。
# 触发：当前用户登录时自启；由 scripts\gov_console_keepalive.ps1 负责进程退出 5s 自动重拉。
# 启动：Start-ScheduledTask -TaskName "ai-sentiment-console"
# 撤销：Unregister-ScheduledTask -TaskName "ai-sentiment-console" -Confirm:$false
#
# 走 Schedule.Service COM（非管理员会话下 Register-ScheduledTask 会 0x80070005 拒绝访问，
# COM 以 TASK_LOGON_INTERACTIVE_TOKEN + LUA 在「登录时」任务上可成）。

$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"
$vbs  = Join-Path $root "scripts\run_hidden.vbs"
$ps1  = Join-Path $root "scripts\gov_console_keepalive.ps1"
if (-not (Test-Path $vbs)) { throw "missing $vbs" }
if (-not (Test-Path $ps1)) { throw "missing $ps1" }

$svc = New-Object -ComObject Schedule.Service
$svc.Connect()
$folder = $svc.GetFolder("\")
$def = $svc.NewTask(0)
$def.RegistrationInfo.Description = "太原舆情系统 - 事件治理台 8787 常驻（退出5s自动重拉，登录自启）"
$def.Settings.Enabled = $true
$def.Settings.ExecutionTimeLimit = "PT0S"
$def.Settings.MultipleInstances = 2          # IgnoreNew
$def.Settings.DisallowStartIfOnBatteries = $false
$def.Settings.StopIfGoingOnBatteries = $false
$def.Settings.StartWhenAvailable = $true

$trig = $def.Triggers.Create(9)              # TASK_TRIGGER_LOGON
$trig.UserId = "$env:USERDOMAIN\$env:USERNAME"
$trig.Enabled = $true

$act = $def.Actions.Create(0)                # TASK_ACTION_EXEC
$act.Path = "wscript.exe"
$act.Arguments = "`"$vbs`" `"$ps1`""

$def.Principal.LogonType = 3                 # TASK_LOGON_INTERACTIVE_TOKEN
$def.Principal.RunLevel = 0                  # TASK_RUNLEVEL_LUA

$folder.RegisterTaskDefinition("ai-sentiment-console", $def, 6, "", "", 3) | Out-Null
Write-Host "已注册: ai-sentiment-console"
