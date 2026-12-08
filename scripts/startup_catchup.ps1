# 开机自检补偿（2026-12-08）
# 背景：12-05、12-06 机器被关机（不是睡眠），两天的 events 归组与日报全部没跑，
# 台账与 reports 目录永久留洞。WakeToRun 对「关机」无能为力——机器没电，定时器
# 无从触发；health_check 也只能事后告警，人不在就没人补。
# 做法：开机后（或每天 09:10 兜底）逐日探测缺口，把「已入库但没归组 / 没出报」
# 的日子补上。采集不补（窗口已过，补不到，见 docs/断档补采可行性）。
# 幂等：gap_check 判无缺口就什么都不做；events 按日重挂、report 覆盖同名 md。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\startup_catchup.ps1
#   ... -Days 5 -DryRun      # 只看要补什么
# 计划任务：ai-sentiment-catchup（AtStartup + 3 分钟延迟；另加每日 09:10）
param([int]$Days = 3, [switch]$DryRun, [int]$DelaySec = 0)

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"

$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py      = Join-Path $root ".venv\Scripts\python.exe"
$logDir  = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir ("catchup_{0}.log" -f (Get-Date -Format "yyyy-MM-dd"))

function Write-Log($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    $line | Out-File -Append -FilePath $logFile -Encoding utf8
}

Write-Log "=== 开机自检开始（Days=$Days DryRun=$DryRun）==="

# 开机时先等一会儿：网络与本地 vLLM（WSL）都还没就绪，归组会直接失败
if ($DelaySec -gt 0) {
    Write-Log "等待 $DelaySec 秒（等网络与 vLLM 就绪）"
    Start-Sleep -Seconds $DelaySec
}

# 顺手清一次临时目录：跑批脚本把 TEMP 钉在 .tmp，进程被强杀就留下垃圾
# （2026-12-08 实测 2825 个 / 907 MB）。只删 6 小时前的文件，不动在跑的批次。
& (Join-Path $root "scripts\clean_tmp.ps1") -Hours 6 2>&1 | Out-Null

# 采集在跑时不碰库：events/report 会与跑批抢 SQLite 写锁，也会让日报读到半截数据
$crawlLock = Join-Path $root "logs\.crawl.lock"
if (Test-Path $crawlLock) {
    $ageMin = [math]::Round(((Get-Date) - (Get-Item $crawlLock).LastWriteTime).TotalMinutes, 1)
    if ($ageMin -lt 90) {
        Write-Log ("检测到爬取锁（{0} 分钟前心跳），本次跳过，等下次开机/09:10" -f $ageMin)
        exit 0
    }
    Write-Log ("爬取锁已 {0} 分钟未刷心跳，视为死锁残留，继续执行" -f $ageMin)
}

$gapJson = & $py (Join-Path $root "pipeline\gap_check.py") --days $Days --json 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Log "缺口探测失败 exit=$LASTEXITCODE：$gapJson"
    exit 1
}
try {
    $rows = ($gapJson | Where-Object { $_ -match '^\[' } | Select-Object -Last 1) | ConvertFrom-Json
} catch {
    Write-Log "缺口探测输出无法解析：$gapJson"
    exit 1
}

$todo = @($rows | Where-Object { $_.gap -ne "none" } | Sort-Object day -Descending)
foreach ($r in $rows) {
    Write-Log ("  {0} 帖 {1} / 事件 {2} / 日报 {3} -> {4}" -f $r.day, $r.posts, $r.event_days, $r.report, $r.gap)
}
if ($todo.Count -eq 0) {
    Write-Log "无缺口，结束"
    exit 0
}

# 一次最多补 2 天：每天 events+report 都是 LLM 活，开机就狂跑会占用机器
$todo = @($todo | Select-Object -First 2)
if ($DryRun) {
    Write-Log ("DryRun：将补 " + ($todo.day -join ", ") )
    exit 0
}

. (Join-Path $root "scripts\power_keepawake.ps1")
$awakeOk = Start-KeepAwake
Write-Log "[power] 已申请阻止待机: $awakeOk"

foreach ($r in $todo) {
    $d  = $r.day
    $ws = "$d 00:00:00"
    $we = ([datetime]::ParseExact($d, "yyyy-MM-dd", $null).AddDays(1)).ToString("yyyy-MM-dd 00:00:00")
    Write-Log "--- 补 $d（缺口 $($r.gap)）"

    if ($r.gap -eq "events" -or $r.gap -eq "both") {
        & $py (Join-Path $root "pipeline\events.py") --window-start $ws --window-end $we 2>&1 |
            Out-File -Append -FilePath $logFile -Encoding utf8
        Write-Log "events exit=$LASTEXITCODE"
    }
    if ($r.gap -eq "report" -or $r.gap -eq "both") {
        & (Join-Path $root "run_final_report.ps1") -Date $d -NoPush 2>&1 |
            Out-File -Append -FilePath $logFile -Encoding utf8
        Write-Log "report exit=$LASTEXITCODE"
    }
    # 网页趋势图按 web/data/reports.js 的日期画点，缺一天就显示「缺日」，
    # 所以补完日报再补一条页面数据（已存在则自动跳过，不重复调 LLM）
    & $py (Join-Path $root "pipeline\export_web.py") --date $d 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
    Write-Log "web exit=$LASTEXITCODE"
}

try { [void](Stop-KeepAwake) } catch { }
Write-Log "=== 开机自检结束 ==="
exit 0