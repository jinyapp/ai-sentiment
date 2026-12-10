# 晚报前补采 - 每日 20:00 执行（2026-12-10 新增）
#
# 解决的问题：18:00-20:00 的结构性采集空窗。
#   inc-18 的搜索窗口在启动那一刻就钉死在 [00:00, 18:00)，18 点之后发的帖它看不见；
#   19:00 的评论分层批只对"库里已有"的帖采评论，不负责发现新帖；
#   下一个能发现新帖的批次是次日 00:00 全量批 —— 于是每天 18:00-20:00 发布的帖
#   要到次日凌晨才入库，只能靠 report.py 的 _late_posts() 回补进次日快报（晚一天）。
#   实测近 7 天 18-20 点发帖 1226 条，占当日帖量约 12%。
#
# 本批做法：只采 dy + tt，只入库不采评论（--max-comments 0），约 8-10 分钟。
#   平台选择依据（近 7 天 18-20 点发帖分布）：dy 38.3% / tt 10.2% / wb 44.0%。
#   微博占 44% 但 T1 单主题就要 23 分钟、T1+T2 需 45 分钟，塞不进 20:00-20:30 的
#   30 分钟窗口，所以微博这段仍靠次日回补。要覆盖微博，只能等"晚报链整体后移"方案。
#
# 时间位置：由 run_comment_tiers.ps1 在 19:00 评论批结束后内联调用（约 19:45），锁已释放；
# 也可手工跑。带 --dry-run，只做「爬取+入库+剪枝」，不跑 analyze/应用层/批次简报——
# 分析与快报统一交给 20:30 的 run_daily，避免重复出简报和抢分析预算。
# 出口/电源处理与 run_inc_18.ps1 一致。
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
$py      = Join-Path $root ".venv\Scripts\python.exe"
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path ($root + "\logs") "inc_eve_$stamp.log"

# 窗口：今日 18:00 → 本次启动时刻（不是 20:00 写死，避免任务晚起时漏掉后段）
$startAt = (Get-Date).Date.AddHours(18).ToString("yyyy-MM-dd HH:mm:ss")
$endAt   = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")

"=== 晚报前补采(18:00-now)开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8
"[inc-eve] 窗口 [$startAt, $endAt) 平台 dy,tt 主题 T1,T2,T4 不采评论" | Out-File -Append -FilePath $logFile -Encoding utf8

# ---- 编排闸门：不在时段 / 今日已跑过 / 平台全冷却 → 直接跳过 ----
$jobName = "crawl_inc_eve"
$ctl     = Join-Path $root "pipeline\jobctl.py"
& $py $ctl --job $jobName --check 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
$gate = $LASTEXITCODE
"=== 闸门 gate=$gate $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8
if ($gate -ne 0) { exit 0 }

$code = 0
$egressOk = $false
$egressMode = if ($env:AI_EGRESS_MODE) { $env:AI_EGRESS_MODE.ToLower() } else { "split" }
if ($egressMode -eq "whole") {
    try {
        . (Join-Path $root "scripts\egress_lib.ps1")
        Enter-CrawlerEgress -Job "inceve" -LogFile $logFile
        $egressOk = $true
    } catch {
        "[egress] 占出口失败，本批按当前网络继续: $($_.Exception.Message)" | Out-File -Append -FilePath $logFile -Encoding utf8
    }
} else {
    "[egress] 分流模式：采集 API 走手机（127.0.0.1:7891），全机默认出口保持办公网" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    try { & (Join-Path $root "scripts\net_split.ps1") ensure | Out-File -Append -FilePath $logFile -Encoding utf8 } catch { }
}

try {
    . (Join-Path $root "scripts\power_keepawake.ps1")
    $awakeOk = Start-KeepAwake
    "[power] 已申请阻止待机: $awakeOk" | Out-File -Append -FilePath $logFile -Encoding utf8

    # T6 排除理由同 inc-18：全平台跑一遍约 15 分钟，文旅正面内容一天一次足够（交给 00:00 全量批）
    & $py (Join-Path $root "crawl_incremental.py") --batch 18 --themes T1,T2,T4 `
        --platforms dy,tt --max-comments 0 --no-send --dry-run --start $startAt --end $endAt 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
    $code = $LASTEXITCODE
} finally {
    if ($egressOk) {
        try { Exit-CrawlerEgress -Job "inceve" -LogFile $logFile } catch { }
    }
    try {
        if (Get-Command Stop-KeepAwake -ErrorAction SilentlyContinue) {
            [void](Stop-KeepAwake)
            "[power] 已释放阻止待机" | Out-File -Append -FilePath $logFile -Encoding utf8
        }
    } catch { }
    "=== 晚报前补采结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
}

& $py $ctl --job $jobName --finish --rc $code --log $logFile 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8