# coding=utf-8
"""独立注册 ai-sentiment-health 计划任务（不重跑全部 7 段）。

用法（管理员 PowerShell）:
  .venv\Scripts\python.exe scripts\_register_health.py
  # 或 PowerShell 直接执行:
  powershell -ExecutionPolicy Bypass -File scripts\_register_health.ps1
"""
import subprocess
import sys

PS = r"""
$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"

# 1. 生成 run_health_check.ps1（UTF-8 BOM，滚动日志 health_check.log）
$scriptPath = Join-Path $root "run_health_check.ps1"
$lines = @'
# 系统健康检查 - 每30分钟执行（待做事项 #4）
# 检项：积压/锁/vLLM/采集新鲜度/xhs 会话/run_log 尾部（批次失败+推送停摆）
# --quiet --send：正常静默；异常发告警邮件（3h 去重），恢复发一次"已恢复"
$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "health_check.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "health_check.log.old")
}

"=== 健康检查 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\health_check.py") --quiet --send 2>&1 | Add-Content -Path $logFile -Encoding utf8
$code = $LASTEXITCODE

"=== 健康检查结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit=$code ===" | Add-Content -Path $logFile -Encoding utf8
exit $code
'@
Set-Content -Path $scriptPath -Value $lines -Encoding utf8

# 2. 注册计划任务（每 30 分钟）
$taskName = "ai-sentiment-health"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 00:00
$rep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" -Namespace "Root/Microsoft/Windows/TaskScheduler" -Property @{ Interval = "PT30M" } -ClientOnly
$trigger.Repetition = $rep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每30分钟健康检查（积压/锁/vLLM/xhs/run_log 尾部，3h 去重告警邮件）" -RunLevel Highest -Force
Write-Host "OK 已创建/更新任务：$taskName (每 30 分钟)"

# 3. 复核（运维笔记 #20：注册后必查真实 Arguments）
$xml = schtasks /Query /XML "$taskName"
Write-Host "---- schtasks /Query /XML ----"
$xml
"""

r = subprocess.run(
    ["powershell", "-ExecutionPolicy", "Bypass", "-Command", PS],
    capture_output=True, text=True, encoding="utf-8", errors="replace",
)
sys.stdout.write(r.stdout or "")
sys.stderr.write(r.stderr or "")
sys.exit(r.returncode)
