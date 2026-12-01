# _hide_task_windows.ps1 - 把所有 ai-sentiment-* 计划任务的动作改为经 run_hidden.vbs 隐藏启动
# 解决：Interactive 任务每次触发弹蓝框/黑框（2026-09-15）。
# 幂等：可重复执行。以管理员身份运行。
# 回滚：重跑 setup_scheduled_tasks.ps1 前把其中的 wscript 动作改回 powershell 即可，
#       或手动把任务动作改回 powershell.exe -File <原ps1>。
$ErrorActionPreference = "Stop"
$root = "E:\workspace\ai-sentiment"
$vbs = Join-Path $root "scripts\run_hidden.vbs"
if (-not (Test-Path $vbs)) { throw "missing $vbs" }

$changed = 0
$skipped = 0
$failed = 0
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
            Write-Host ("[ok] " + $t.TaskName)
            $changed++
        } catch {
            Write-Host ("[FAIL] " + $t.TaskName + " : " + $_.Exception.Message)
            $failed++
        }
    } else {
        Write-Host ("[skip] " + $t.TaskName + " (no powershell action)")
        $skipped++
    }
}
Write-Host ("done: changed=" + $changed + " skipped=" + $skipped + " failed=" + $failed)
if ($failed -gt 0) {
    Write-Host "有任务修改失败(拒绝访问) => 请右键『以管理员身份运行』本脚本后重试。" -ForegroundColor Yellow
    exit 1
}
