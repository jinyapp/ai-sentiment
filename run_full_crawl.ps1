# 全量爬取 - 每日 00:00 执行（软停 6.5h / 硬顶 8h 见 crawl_common.py 常量）
# 批次期间自动占用手机热点出口，结束后自动归还办公网（scripts\egress_lib.ps1 租约）
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲 ~4KB：不加这行，批次跑完前日志像空的（09-02 复盘补）
$root = "E:\workspace\ai-sentiment"
# 2026-10-21：计划任务会话里 python tempfile 找不到可用临时目录（tempfile.gettempdir()
# 抛 FileNotFoundError），导致 sqlite 外部排序 / Playwright mkdtemp 失败。整棵进程树钉到
# 项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
$py   = Join-Path $root ".venv\Scripts\python.exe"
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path ($root + "\logs") "full_$stamp.log"

"=== 全量爬取开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

# ---- 编排闸门（2026-12-04 档一）：不在时段 / 今日已跑过 / 平台全冷却 → 直接跳过 ----
$jobName = "crawl_full"
$ctl     = Join-Path $root "pipeline\jobctl.py"
& $py $ctl --job $jobName --check 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
$gate = $LASTEXITCODE
"=== 闸门 gate=$gate $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8
if ($gate -ne 0) { exit 0 }

# 出口（2026-12-09 改分流）：默认不再整机切手机，只让采集 API 层走 127.0.0.1:7891
# （pipeline\netbind.py 出站绑手机网卡），默认路由保持办公有线——批跑 6~8 小时期间
# 你在这台机器上的办公、会议、远程都不吃手机流量。要旧行为（全机走手机）：AI_EGRESS_MODE=whole
$code = 0
$egressOk = $false
$egressMode = if ($env:AI_EGRESS_MODE) { $env:AI_EGRESS_MODE.ToLower() } else { "split" }
if ($egressMode -eq "whole") {
    try {
        . (Join-Path $root "scripts\egress_lib.ps1")
        Enter-CrawlerEgress -Job "full" -LogFile $logFile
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
    # 跑批期间钉住电源：交流电空闲 5 分钟就会睡，唤醒后跑到一半睡过去等同于没跑
    . (Join-Path $root "scripts\power_keepawake.ps1")
    $awakeOk = Start-KeepAwake
    "[power] 已申请阻止待机: $awakeOk" | Out-File -Append -FilePath $logFile -Encoding utf8

    # 批次前空转基线（2026-10-22 流量治理）：把「后台流量」与「爬虫流量」分开计量。
    # 之前 280MB/批 里含 ~4MB/s 的残留抖音标签视频流（CDP 复用模式不关页导致）。
    & $py (Join-Path $root "pipeline\traffic_meter.py") --idle 45 --batch full 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8

    # 全量爬取：过去24小时所有命中属地词的内容（入口：顶层 crawl_full.py）
    & $py (Join-Path $root "crawl_full.py") 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
    $code = $LASTEXITCODE
} finally {
    if ($egressOk) {
        try { Exit-CrawlerEgress -Job "full" -LogFile $logFile } catch { }
    }
    try {
        if (Get-Command Stop-KeepAwake -ErrorAction SilentlyContinue) {
            [void](Stop-KeepAwake)
            "[power] 已释放阻止待机" | Out-File -Append -FilePath $logFile -Encoding utf8
        }
    } catch { }
    "=== 全量爬取结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
}

# 2026-12-10：抖音计数补读「gap 通道」。全量批内部那一步只刷热帖（--ids 来自热度榜），
# 入库时数字小的帖永远轮不到。这里再按「近 24 小时未读过的属地帖」补一轮，上限 40 条。
# 实测 6.5 秒/帖、每天约 10 条 ≈ 1 分钟，趁凌晨 Chrome 闲置（CDP 单实例，不能和采集并发）。
# 必须用 MediaCrawler 的 venv：只有它装了 playwright。
$mcPy = Join-Path $root "vendor\MediaCrawler\.venv\Scripts\python.exe"
if (Test-Path $mcPy) {
    & $mcPy (Join-Path $root "pipeline\dy_stats_refresh.py") --top 15 --gap-top 40 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
} else {
    "[dy-stats] 跳过：没找到 MediaCrawler venv" | Out-File -Append -FilePath $logFile -Encoding utf8
}

# 收尾对账必须放在抖音补读之后：comment_full 依赖 done 后立即开跑，
# 若提前到这里，评论采集会与尾部 dy_stats_refresh 抢同一个 CDP Chrome。
& $py $ctl --job $jobName --finish --rc $code --log $logFile 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8

# 2026-12-15：全量批一结束就触发夜间评论档，不再只靠 03:10 的固定触发。
# run_comment_tiers 内的 jobctl 会做幂等：若 03:10 等待方已抢先开跑，这里自动跳过。
#
# 2026-12-15 二次修正：原来用 Start-Process 拉 powershell.exe，父进程（本脚本）
# 收尾退出时子进程会被一起带走，等于没触发（12-15 就是这样：全量 06:52 结束，
# 评论批没有任何日志）。改用 wscript + run_hidden.vbs —— 与全部计划任务同一套
# 启动方式，子进程完全脱离父进程，已由长时间批次实证。
if ($code -eq 0) {
    "[comment-full] 全量批完成，触发评论深采 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    $vbs = Join-Path $root "scripts\run_hidden.vbs"
    if (Test-Path -LiteralPath $vbs) {
        & "$env:SystemRoot\System32\wscript.exe" $vbs (Join-Path $root "run_comment_tiers.ps1") "-Tiers" "full"
        "[comment-full] 已交给 wscript 拉起" | Out-File -Append -FilePath $logFile -Encoding utf8
    } else {
        "[comment-full] 跳过：找不到 $vbs" | Out-File -Append -FilePath $logFile -Encoding utf8
    }
}

# 临时目录每天清一次（2026-12-08）：各脚本把 TEMP 钉在 .tmp，进程被强杀后留下垃圾，
# Python 侧不回收，实测一天能堆到 900 MB。只删 6 小时前的文件，不碰正在跑的批次。
try {
    & (Join-Path $root "scripts\clean_tmp.ps1") -Hours 6 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
} catch { }
