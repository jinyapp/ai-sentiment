# 太原舆情系统 - 双层爬取任务计划配置脚本
# 以管理员身份运行：右键 -> 使用PowerShell运行（管理员）
# 按照Excel配置要求创建四个抓取层任务 + 保留原有晚报任务

$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"
$py = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# ============================================
# 1. 每日03:00 - 全量爬取任务
# ============================================
$taskName = "ai-sentiment-full"
$scriptPath = Join-Path $root "run_full_crawl.ps1"

# 创建执行脚本
@"
# 全量爬取 - 每日03:00执行
`$ErrorActionPreference = "Continue"
`$root = "E:\workspace\ai-sentiment"
`$py   = Join-Path `$root ".venv\Scripts\python.exe"
`$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
`$logFile = Join-Path (`$root + "\logs") "full_`$stamp.log"

"=== 全量爬取开始 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath `$logFile -Encoding utf8

# 全量爬取：过去24小时所有命中属地词的内容（入口：顶层 crawl_full.py）
& `$py (Join-Path `$root "crawl_full.py") 2>&1 | Out-File -Append -FilePath `$logFile -Encoding utf8

"=== 全量爬取结束 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath `$logFile -Encoding utf8
"@ | Out-File -FilePath $scriptPath -Encoding utf8

# 创建任务计划
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 03:00
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日03:00全量爬取（过去24小时，全主题兜底）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每日 03:00 执行)" -ForegroundColor Green


# ============================================
# 2. 每日10:00 - 高频增量爬取
# 【08-27 风控降频】已停用：上午 10:00 批次是 xhs 461 风控高发时段
#   （08-26 09:25 / 08-27 10:26 两次 461 均落在上午），且 03:00 全量已覆盖
#   [前日03:00, 今日03:00) 窗口，10:00 增量与全量间隔过密。
#   保留 16:00 + 22:00 两个增量批次（每日 4 采集窗口 → 3）。
#   如需恢复：取消下面整段注释后重新以管理员运行本脚本。
# ============================================
# $taskName = "ai-sentiment-inc-10"
# $scriptPath = Join-Path $root "run_inc_10.ps1"
#
# @"
# # 高频增量爬取 - 每日10:00执行
# `$ErrorActionPreference = "Continue"
# `$root = "E:\workspace\ai-sentiment"
# `$py   = Join-Path `$root ".venv\Scripts\python.exe"
# `$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
# `$logFile = Join-Path (`$root + "\logs") "inc_10_`$stamp.log"
#
# "=== 高频增量(10:00)开始 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath `$logFile -Encoding utf8
#
# # 高频增量：过去12小时四大主题专项抓取（入口：顶层 crawl_incremental.py）
# & `$py (Join-Path `$root "crawl_incremental.py") --batch 10 2>&1 | Out-File -Append -FilePath `$logFile -Encoding utf8
#
# "=== 高频增量(10:00)结束 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath `$logFile -Encoding utf8
# "@ | Out-File -FilePath $scriptPath -Encoding utf8
#
# $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
# $trigger = New-ScheduledTaskTrigger -Daily -At 10:00
# $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
# Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日10:00高频增量爬取（过去12小时，四大主题）" -RunLevel Highest -Force
# Write-Host "✅ 已创建任务：$taskName (每日 10:00 执行)" -ForegroundColor Green



# ============================================
# 3. 每日15:00 - 高频增量爬取（08-27 降频：10/16/22 三批 → 15:00 单批）
# ============================================
$taskName = "ai-sentiment-inc-15"
$scriptPath = Join-Path $root "run_inc_15.ps1"

@"
# 高频增量爬取 - 每日15:00执行
`$ErrorActionPreference = "Continue"
`$root = "E:\workspace\ai-sentiment"
`$py   = Join-Path `$root ".venv\Scripts\python.exe"
`$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
`$logFile = Join-Path (`$root + "\logs") "inc_15_`$stamp.log"

"=== 高频增量(15:00)开始 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath `$logFile -Encoding utf8

# 高频增量：过去12小时（[今日03:00, 今日15:00)）四大主题专项抓取（入口：顶层 crawl_incremental.py）
& `$py (Join-Path `$root "crawl_incremental.py") --batch 15 2>&1 | Out-File -Append -FilePath `$logFile -Encoding utf8

"=== 高频增量(15:00)结束 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath `$logFile -Encoding utf8
"@ | Out-File -FilePath $scriptPath -Encoding utf8

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 15:00
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日15:00高频增量爬取（过去12小时，四大主题）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每日 15:00 执行)" -ForegroundColor Green


# ============================================
# 4. 原每日16:00/22:00 - 高频增量爬取
# 【08-27 风控降频】已停用：与 15:00 单批合并，10/16/22 三批 → 15:00 单批。
#   如需恢复：取消下面整段注释后重新以管理员运行本脚本。
# ============================================
# $taskName = "ai-sentiment-inc-16"
# $scriptPath = Join-Path $root "run_inc_16.ps1"
#
# @"
# # 高频增量爬取 - 每日16:00执行
# `$ErrorActionPreference = "Continue"
# `$root = "E:\workspace\ai-sentiment"
# `$py   = Join-Path `$root ".venv\Scripts\python.exe"
# `$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
# `$logFile = Join-Path (`$root + "\logs") "inc_16_`$stamp.log"
#
# "=== 高频增量(16:00)开始 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath `$logFile -Encoding utf8
#
# # 高频增量：过去6小时四大主题专项抓取（入口：顶层 crawl_incremental.py）
# & `$py (Join-Path `$root "crawl_incremental.py") --batch 16 2>&1 | Out-File -Append -FilePath `$logFile -Encoding utf8
#
# "=== 高频增量(16:00)结束 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath `$logFile -Encoding utf8
# "@ | Out-File -FilePath $scriptPath -Encoding utf8
#
# $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
# $trigger = New-ScheduledTaskTrigger -Daily -At 16:00
# $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
# Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日16:00高频增量爬取（过去6小时，四大主题）" -RunLevel Highest -Force
# Write-Host "✅ 已创建任务：$taskName (每日 16:00 执行)" -ForegroundColor Green
#
# $taskName = "ai-sentiment-inc-22"
# $scriptPath = Join-Path $root "run_inc_22.ps1"
#
# @"
# # 高频增量爬取 - 每日22:00执行
# `$ErrorActionPreference = "Continue"
# `$root = "E:\workspace\ai-sentiment"
# `$py   = Join-Path `$root ".venv\Scripts\python.exe"
# `$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
# `$logFile = Join-Path (`$root + "\logs") "inc_22_`$stamp.log"
#
# "=== 高频增量(22:00)开始 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath `$logFile -Encoding utf8
#
# # 高频增量：过去6小时四大主题专项抓取（入口：顶层 crawl_incremental.py）
# & `$py (Join-Path `$root "crawl_incremental.py") --batch 22 2>&1 | Out-File -Append -FilePath `$logFile -Encoding utf8
#
# "=== 高频增量(22:00)结束 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath `$logFile -Encoding utf8
# "@ | Out-File -FilePath $scriptPath -Encoding utf8
#
# $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
# $trigger = New-ScheduledTaskTrigger -Daily -At 22:00
# $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
# Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日22:00高频增量爬取（过去6小时，四大主题）" -RunLevel Highest -Force
# Write-Host "✅ 已创建任务：$taskName (每日 22:00 执行)" -ForegroundColor Green


# ============================================
# 5. 每周一 09:00 - 每周复盘（周度统计 + 关键词增删建议，报告落盘 reports/）
# ============================================
$taskName = "ai-sentiment-weekly"
$scriptPath = Join-Path $root "run_weekly_review.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 09:00
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每周一09:00周复盘（统计+关键词建议，报告落盘 reports/）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每周一 09:00 执行)" -ForegroundColor Green


# ============================================
# 6. 每30分钟 - 积压消化（2026-08-28 建议②：积压消化与批次流程解耦，运维笔记 #36）
#    触发器：每日 00:00 + CIM 重复模式（Interval=PT30M，无 End = 永久每 30 分钟）
#    （PS 5.1 的 -Daily 参数集无重复参数，须 New-CimInstance MSFT_TaskRepetitionPattern 设置）
#    互斥：logs\.analyze.lock（analyze 内部处理；上一轮未结束则本轮跳过）
# ============================================
$taskName = "ai-sentiment-backlog"
$scriptPath = Join-Path $root "run_backlog.ps1"

@"
# 积压消化 - 每30分钟执行（计划任务 ai-sentiment-backlog，运维笔记 #36，2026-08-28 建议②）
# 跑 analyze --mode backlog --max-run 400 --workers 6，消化全部未分析帖（热度优先）。
# 互斥：logs\.analyze.lock（上一轮未结束则本轮直接跳过，analyze 内部 exit 3）。
# 日志：单滚动文件 logs\backlog_digest.log（每轮带时间戳头尾；超 5MB 轮转为 .old）。
`$ErrorActionPreference = "Continue"
`$root = "E:\workspace\ai-sentiment"
`$py   = Join-Path `$root ".venv\Scripts\python.exe"
`$logFile = Join-Path (`$root + "\logs") "backlog_digest.log"

if ((Test-Path `$logFile) -and ((Get-Item `$logFile).Length -gt 5MB)) {
    Move-Item -Force `$logFile (Join-Path (`$root + "\logs") "backlog_digest.log.old")
}

"=== 积压消化开始 `$$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path `$logFile -Encoding utf8

& `$py (Join-Path `$root "pipeline\analyze.py") --mode backlog --limit 0 --max-run 400 --workers 6 2>&1 | Add-Content -Path `$logFile -Encoding utf8

"=== 积压消化结束 `$$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path `$logFile -Encoding utf8
"@ | Out-File -FilePath $scriptPath -Encoding utf8

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 00:00
$rep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" -Namespace "Root/Microsoft/Windows/TaskScheduler" -Property @{ Interval = "PT30M" } -ClientOnly
$trigger.Repetition = $rep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每30分钟积压消化（analyze --mode backlog，与批次流程解耦，运维笔记 #36）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每 30 分钟 执行)" -ForegroundColor Green


# ============================================
# 7. 每30分钟 - 系统健康检查（2026-08-28 待做事项 #4）
#    检项：积压/锁残留/vLLM 探活/采集日志新鲜度/xhs 会话过期/run_log 尾部
#    （批次失败 failures= + 近 14h 无 push/brief → 邮件推送停摆）
#    告警去重：同一指纹 3h 内不重发（state 表 health_last_alerts），恢复发一次"已恢复"
#    日志：单滚动文件 logs\health_check.log（超 5MB 轮转为 .old）
# ============================================
$taskName = "ai-sentiment-health"
$scriptPath = Join-Path $root "run_health_check.ps1"

@"
# 系统健康检查 - 每30分钟执行（待做事项 #4）
# 检项：积压/锁/vLLM/采集新鲜度/xhs 会话/run_log 尾部（批次失败+推送停摆）
# --quiet --send：正常静默；异常发告警邮件（3h 去重），恢复发一次"已恢复"
`$ErrorActionPreference = "Continue"
`$root = "E:\workspace\ai-sentiment"
`$py   = Join-Path `$root ".venv\Scripts\python.exe"
`$logFile = Join-Path (`$root + "\logs") "health_check.log"

if ((Test-Path `$logFile) -and ((Get-Item `$logFile).Length -gt 5MB)) {
    Move-Item -Force `$logFile (Join-Path (`$root + "\logs") "health_check.log.old")
}

"=== 健康检查 `$$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path `$logFile -Encoding utf8

& `$py (Join-Path `$root "pipeline\health_check.py") --quiet --send 2>&1 | Add-Content -Path `$logFile -Encoding utf8
`$code = `$LASTEXITCODE

"=== 健康检查结束 `$$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit=`$$code ===" | Add-Content -Path `$logFile -Encoding utf8
exit `$code
"@ | Out-File -FilePath $scriptPath -Encoding utf8

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -File `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 00:00
$rep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" -Namespace "Root/Microsoft/Windows/TaskScheduler" -Property @{ Interval = "PT30M" } -ClientOnly
$trigger.Repetition = $rep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每30分钟健康检查（积压/锁/vLLM/xhs/run_log 尾部，3h 去重告警邮件）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每 30 分钟 执行)" -ForegroundColor Green


# ============================================
# 8. CDP 真实 Chrome 保活（2026-08-31 方案 B，运维笔记 #48）
#    触发器：登录时 + 每 15 分钟（CIM 重复模式）
#    作用：确保专用 profile 的真实 Chrome 带 --remote-debugging-port=9222 常开；
#         MediaCrawler 经 CDP_CONNECT_EXISTING 连它（真实指纹 + 登录态 → 免每日扫码）。
#    幂等：ensure_chrome_cdp.ps1 检测端口已监听则直接退出，Chrome 挂了才拉起。
# ============================================
$taskName = "ai-sentiment-chrome-cdp"
$scriptPath = Join-Path $root "scripts\ensure_chrome_cdp.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`""
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn
$triggerKeep = New-ScheduledTaskTrigger -Daily -At 00:00
$repKeep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" -Namespace "Root/Microsoft/Windows/TaskScheduler" -Property @{ Interval = "PT15M" } -ClientOnly
$triggerKeep.Repetition = $repKeep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($triggerLogon, $triggerKeep) -Settings $settings -Description "太原舆情系统 - CDP 专用真实 Chrome 保活（--remote-debugging-port=9222 常开，方案 B 运维笔记 #48）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (登录时 + 每 15 分钟保活)" -ForegroundColor Green


Write-Host ""
Write-Host "🎉 所有任务计划创建完成！" -ForegroundColor Cyan
Write-Host ""
Write-Host "当前所有任务："
Get-ScheduledTask -TaskName "ai-sentiment*" | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host ""
Write-Host "注意：任务脚本调用顶层 crawl_full.py / crawl_incremental.py（入口已实现）。"
Write-Host "     全量爬取完成后会自动跑 分析 -> 应用层 -> 批次简报（邮件推送）。"
