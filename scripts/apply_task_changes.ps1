# apply_task_changes.ps1 - 计划任务批量变更 / 复查（2026-09-15 采集降频）
# 用途：① ai-sentiment-wb-city-hot 重复间隔 PT1H -> PT2H（微博/抖音太原同城榜 24 次/天 -> 12 次/天）
#       ② 幂等复查全部 ai-sentiment-* 任务动作 = 隐藏窗口启动器（wscript + run_hidden.vbs）
#
# 以管理员身份运行：右键 PowerShell「以管理员身份运行」，然后
#   powershell -ExecutionPolicy Bypass -File E:\workspace\ai-sentiment\scripts\apply_task_changes.ps1
#
# 幂等：可重复执行，已符合预期的项打印 [skip]。
# 回滚：把下面 $INTERVAL 改回 "PT1H" 再跑一次即可（或重跑 setup_scheduled_tasks.ps1）。
$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"
$vbs = Join-Path $root "scripts\run_hidden.vbs"

$TASK = "ai-sentiment-wb-city-hot"
$INTERVAL = "PT2H"          # 目标重复间隔（PT2H = 每 2 小时，12 次/天）

$failed = 0

# ============================================
# ① 同城热搜刷新任务：重复间隔 -> PT2H
#    触发器重建为「每日 00:00 + 重复 PT2H（无 End = 永久）」，与 setup_scheduled_tasks.ps1 一致
# ============================================
try {
    $cur = @((Get-ScheduledTask -TaskName $TASK).Triggers |
             ForEach-Object { $_.Repetition.Interval }) -join ","
    if ($cur -eq $INTERVAL) {
        Write-Host ("[skip] " + $TASK + " 重复间隔已是 " + $INTERVAL)
    } else {
        $trigger = New-ScheduledTaskTrigger -Daily -At 00:00
        $rep = New-CimInstance -ClassName "MSFT_TaskRepetitionPattern" `
            -Namespace "Root/Microsoft/Windows/TaskScheduler" `
            -Property @{ Interval = $INTERVAL } -ClientOnly
        $trigger.Repetition = $rep
        Set-ScheduledTask -TaskName $TASK -Trigger $trigger | Out-Null
        $now = @((Get-ScheduledTask -TaskName $TASK).Triggers |
                 ForEach-Object { $_.Repetition.Interval }) -join ","
        Write-Host ("[ok] " + $TASK + " 重复间隔 " + $cur + " -> " + $now)
    }
} catch {
    Write-Host ("[FAIL] " + $TASK + " : " + $_.Exception.Message)
    $failed++
}

# ============================================
# ② 幂等复查：任务动作统一为隐藏窗口启动器（解决 Interactive 任务弹蓝框）
#    2026-09-15 已全量转换完成，此处只做兜底（新注册任务若漏改会被自动修正）
# ============================================
if (-not (Test-Path $vbs)) { throw "missing $vbs" }
$changed = 0; $skipped = 0
foreach ($t in (Get-ScheduledTask -TaskName "ai-sentiment-*")) {
    $modified = $false
    foreach ($a in $t.Actions) {
        if ($a.Execute -match "powershell") {
            if ($a.Arguments -match '-File\s+(.+)$') {
                $ps1 = $Matches[1].Trim().Trim('"')
                $a.Execute = "wscript.exe"
                $a.Arguments = '"' + $vbs + '" "' + $ps1 + '"'
                $modified = $true
            }
        }
    }
    if ($modified) {
        try {
            Set-ScheduledTask -TaskPath $t.TaskPath -TaskName $t.TaskName -Action $t.Actions | Out-Null
            Write-Host ("[ok] " + $t.TaskName + " 动作已改为隐藏启动")
            $changed++
        } catch {
            Write-Host ("[FAIL] " + $t.TaskName + " : " + $_.Exception.Message)
            $failed++
        }
    } else {
        $skipped++
    }
}
Write-Host ("隐藏启动复查: changed=" + $changed + " already-ok=" + $skipped + " failed=" + $failed)

Write-Host ""
Write-Host "当前任务一览（应见 wb-city-hot 为 PT2H）:"
Get-ScheduledTask -TaskName "ai-sentiment-*" | ForEach-Object {
    $iv = @($_.Triggers | ForEach-Object { $_.Repetition.Interval }) -join ","
    if (-not $iv) { $iv = "-" }
    "{0,-32} {1,-8} rep={2}" -f $_.TaskName, $_.State, $iv
}

if ($failed -gt 0) {
    Write-Host "有修改失败 => 请确认本窗口是『以管理员身份运行』的 PowerShell。" -ForegroundColor Yellow
    exit 1
}
Write-Host "全部完成。" -ForegroundColor Green
exit 0
