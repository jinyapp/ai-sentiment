# 太原舆情系统 - 双层爬取任务计划配置脚本
# 以管理员身份运行：右键 -> 使用PowerShell运行（管理员）
# 按照Excel配置要求创建四个抓取层任务 + 保留原有晚报任务
#
# ⚠️ 2026-10-19 注意：本脚本用内置 here-string 覆盖生成 run_*.ps1，
#    而线上 run_full_crawl.ps1 / run_inc_18.ps1 已加入「出口租约」（批次切手机热点，
#    见 scripts\egress_lib.ps1、运维笔记 #69/#70）。直接运行会把这些改动冲掉！
#    需要重建任务时：先备份 run_*.ps1，只取本文件里的任务定义（Action/Trigger/Settings），
#    或改用 scripts\apply_task_changes.ps1 做增量修改。

$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"
$py = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# 隐藏窗口启动器（2026-09-15）：所有任务动作统一经 wscript 拉起 PowerShell（窗口隐藏），
# 解决 Interactive 任务每次触发弹蓝框/黑框的问题。启动器 = scripts\run_hidden.vbs
$vbs = Join-Path $root "scripts\run_hidden.vbs"

# ============================================
# 1. 每日00:00 - 全量爬取任务（2026-09-02 起 03:00→00:00：实测常态 6.4~7.9h，
#    00:00~08:00 给足低峰预算；软停 6.5h/硬顶 8h 见 crawl_common）
# ============================================
$taskName = "ai-sentiment-full"
$scriptPath = Join-Path $root "run_full_crawl.ps1"

# 创建执行脚本
@"
# 全量爬取 - 每日00:00执行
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
$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 00:00
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日00:00全量爬取（过去24小时，全主题兜底）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每日 00:00 执行)" -ForegroundColor Green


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
# $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
# $trigger = New-ScheduledTaskTrigger -Daily -At 10:00
# $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
# Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日10:00高频增量爬取（过去12小时，四大主题）" -RunLevel Highest -Force
# Write-Host "✅ 已创建任务：$taskName (每日 10:00 执行)" -ForegroundColor Green



# ============================================
# 3. 每日18:00 - 高频增量爬取（2026-10-19 由 15:00 改点；08-27 降频：10/16/22 三批 → 单批）
#    窗口 [今日00:00, 今日18:00)，批次号 18（WINDOW_HOURS["18"]=18）
# ============================================
$taskName = "ai-sentiment-inc-18"
$scriptPath = Join-Path $root "run_inc_18.ps1"

@"
# 高频增量爬取 - 每日18:00执行
`$ErrorActionPreference = "Continue"
`$root = "E:\workspace\ai-sentiment"
`$py   = Join-Path `$root ".venv\Scripts\python.exe"
`$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
`$logFile = Join-Path (`$root + "\logs") "inc_18_`$stamp.log"

"=== 高频增量(18:00)开始 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath `$logFile -Encoding utf8

# 高频增量：窗口 [今日00:00, 今日18:00)（WINDOW_HOURS["18"]=18）四大主题专项抓取（入口：顶层 crawl_incremental.py）
& `$py (Join-Path `$root "crawl_incremental.py") --batch 18 --themes T1,T2,T4,T5 2>&1 | Out-File -Append -FilePath `$logFile -Encoding utf8

"=== 高频增量(18:00)结束 `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath `$logFile -Encoding utf8
"@ | Out-File -FilePath $scriptPath -Encoding utf8

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 18:00
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日18:00增量爬取（窗口[今日00:00,18:00)，四大主题）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每日 18:00 执行)" -ForegroundColor Green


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
# $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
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
# $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
# $trigger = New-ScheduledTaskTrigger -Daily -At 22:00
# $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
# Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每日22:00高频增量爬取（过去6小时，四大主题）" -RunLevel Highest -Force
# Write-Host "✅ 已创建任务：$taskName (每日 22:00 执行)" -ForegroundColor Green


# ============================================
# 5. 每周一 09:00 - 每周复盘（周度统计 + 关键词增删建议，报告落盘 reports/）
# ============================================
$taskName = "ai-sentiment-weekly"
$scriptPath = Join-Path $root "run_weekly_review.ps1"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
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

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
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

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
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

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn
$triggerKeep = New-ScheduledTaskTrigger -Daily -At 00:00
$repKeep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" -Namespace "Root/Microsoft/Windows/TaskScheduler" -Property @{ Interval = "PT15M" } -ClientOnly
$triggerKeep.Repetition = $repKeep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($triggerLogon, $triggerKeep) -Settings $settings -Description "太原舆情系统 - CDP 专用真实 Chrome 保活（--remote-debugging-port=9222 常开，方案 B 运维笔记 #48）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (登录时 + 每 15 分钟保活)" -ForegroundColor Green


# ============================================
# 9. 每120分钟(2小时) - 微博太原同城热搜榜单刷新（2026-xx 接入；2026-09-15 60→120 分钟降频）
#    产物：data/hot/weibo_taiyuan_{hot.json,topics.txt,newsnow.json}
#    用途：① TrendRadar 晨报线 local_file 数据源（weibo-taiyuan 平台）消费
#          data/hot/weibo_taiyuan_newsnow.json；② crawl_full 的 T3 本地热榜
#          用 topics.txt 话题词做微博搜索关键词。
#    依赖：CDP 真实 Chrome（任务 ai-sentiment-chrome-cdp）在跑且 m.weibo.cn 已登录；
#          不可用/微博未登录/接口被拦 → 模块静默失败并回落旧榜单，不阻断任何批次。
#    负载：2 次请求/小时 → 1 次（12 次/天）。同城榜本身 1~2h 才更新，每小时抓重复度高，
#          且本任务走 CDP 登录态打微博接口，降频可减少自动化特征暴露（2026-09-15 降频）。
# ============================================
$taskName = "ai-sentiment-wb-city-hot"
$scriptPath = Join-Path $root "run_wb_city_hot.ps1"

@"
# 同城/本地热榜榜单刷新 - 每120分钟(2小时)执行（2026-09-15 从 60 分钟降频）
# ① weibo_city_hot.py --refresh：微博太原同城热搜（CDP 登录态）
# ② douyin_city_hot.py --refresh：抖音全国热搜 + 山西/太原过滤（免登录）
# 产物 data/hot/weibo_taiyuan_*.{json,txt} / douyin_taiyuan_*.{json,txt}
# 供 TrendRadar 晨报 local_file 源（weibo-taiyuan / douyin-taiyuan）+ crawl_full T3 消费。
`$ErrorActionPreference = "Continue"
`$root = "E:\workspace\ai-sentiment"
`$py   = Join-Path `$root ".venv\Scripts\python.exe"
`$logFile = Join-Path (`$root + "\logs") "wb_city_hot.log"

if ((Test-Path `$logFile) -and ((Get-Item `$logFile).Length -gt 5MB)) {
    Move-Item -Force `$logFile (Join-Path (`$root + "\logs") "wb_city_hot.log.old")
}

"=== 同城热搜刷新 `$$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path `$logFile -Encoding utf8

& `$py (Join-Path `$root "pipeline\weibo_city_hot.py") --refresh 2>&1 | Add-Content -Path `$logFile -Encoding utf8
& `$py (Join-Path `$root "pipeline\douyin_city_hot.py") --refresh 2>&1 | Add-Content -Path `$logFile -Encoding utf8

"=== 刷新结束 `$$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path `$logFile -Encoding utf8
"@ | Out-File -FilePath $scriptPath -Encoding utf8

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 00:00
$rep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" -Namespace "Root/Microsoft/Windows/TaskScheduler" -Property @{ Interval = "PT2H" } -ClientOnly
$trigger.Repetition = $rep
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 每2小时刷新微博太原同城热搜榜单（data/hot/，供 TrendRadar 晨报 + T3 采集消费）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每 120 分钟 刷新同城热搜榜单)" -ForegroundColor Green

# ---- 晚报前补采（2026-12-10 新增）：填 18:00-20:00 采集空窗 ----
# inc-18 的窗口钉在 [00:00,18:00)，18 点后发的帖要等次日 00:00 才入库。
# 本任务 19:55 只补 dy+tt、只入库不采评论（8-10 分钟），赶在 20:30 出报前入库。
# 微博那段（18-20 点占 44%）塞不进 30 分钟窗口，仍走 _late_posts() 次日回补。
$taskName = "ai-sentiment-inc-eve"
$scriptPath = Join-Path $root "run_inc_eve.ps1"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$scriptPath`""
$trigger = New-ScheduledTaskTrigger -Daily -At 19:55
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 25)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "太原舆情系统 - 19:55 补采 18:00-now 的 dy/tt 帖（只入库不采评论）" -RunLevel Highest -Force
Write-Host "✅ 已创建任务：$taskName (每日 19:55 补采)" -ForegroundColor Green


Write-Host ""
Write-Host "🎉 所有任务计划创建完成！" -ForegroundColor Cyan
Write-Host ""
Write-Host "当前所有任务："
Get-ScheduledTask -TaskName "ai-sentiment*" | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host ""
Write-Host "注意：任务脚本调用顶层 crawl_full.py / crawl_incremental.py（入口已实现）。"
Write-Host "     全量爬取完成后会自动跑 分析 -> 应用层 -> 批次简报（邮件推送）。"
