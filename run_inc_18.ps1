# 高频增量爬取 - 每日 18:00 执行
# 批次号 18 → 窗口 [今日 00:00, 今日 18:00)，接在 00:00 全量批的 [前日 00:00, 今日 00:00) 之后
# 批次期间自动占用手机热点出口，结束后自动归还办公网（scripts\egress_lib.ps1 租约）
#
# 手工补跑：run_inc_18.ps1 -Force
# 计划任务异常终止（返回码 1073807364 之类）后，jobctl 里的状态会一直停在 started，
# 4 小时内再开都被当重复批挡掉，必须带 -Force 才放行。
param([switch]$Force)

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
$logFile = Join-Path ($root + "\logs") "inc_18_$stamp.log"

"=== 高频增量(18:00)开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

# ---- 编排闸门（2026-12-04 档一）：不在时段 / 今日已跑过 / 平台全冷却 → 直接跳过 ----
$jobName = "crawl_inc_18"
$ctl     = Join-Path $root "pipeline\jobctl.py"
& $py $ctl --job $jobName --check 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
$gate = $LASTEXITCODE
if ($gate -ne 0 -and $Force) {
    "[gate] 常规闸门返回 $gate，-Force 强制放行（多为上次异常终止后状态卡在 started）" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    & $py $ctl --job $jobName --check --force --force-window 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
    $gate = $LASTEXITCODE
}
"=== 闸门 gate=$gate $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8
if ($gate -ne 0) { exit 0 }

$code = 0
$egressOk = $false
# 2026-12-09 出口分流：默认「分流」——默认路由留在办公有线，只有采集 API 层经
# 127.0.0.1:7891（pipeline\netbind.py，出站绑手机网卡）走手机流量。批跑期间你在电脑上
# 办公/开会/远程都不再吃手机流量。要回到旧的「整批全机走手机」：设 AI_EGRESS_MODE=whole。
$egressMode = if ($env:AI_EGRESS_MODE) { $env:AI_EGRESS_MODE.ToLower() } else { "split" }
if ($egressMode -eq "whole") {
    try {
        . (Join-Path $root "scripts\egress_lib.ps1")
        Enter-CrawlerEgress -Job "inc18" -LogFile $logFile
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

    # 批次前空转基线（2026-10-22 流量治理）：区分「后台流量」与「爬虫流量」
    & $py (Join-Path $root "pipeline\traffic_meter.py") --idle 45 --batch inc18 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8

    # 高频增量：窗口 [今日00:00, 今日18:00)（WINDOW_HOURS["18"]=18）四大主题专项抓取（入口：顶层 crawl_incremental.py）
    # 2026-12-10：显式白名单，排除 T6（城市文旅正面）。T6 已从「xhs 专属」扩到 wb/dy/tt/xhs，
    # 全跑一遍约 15 分钟；本批是晚报 20:30 窗口的直接前置、本来就 38~86 分钟，不能再加。
    # 文旅正面内容一天采一次足够，交给 00:00 全量批（crawl_full 不带 --themes，覆盖全部主题）。
    & $py (Join-Path $root "crawl_incremental.py") --batch 18 --themes T1,T2,T4,T5 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
    $code = $LASTEXITCODE
} finally {
    if ($egressOk) {
        try { Exit-CrawlerEgress -Job "inc18" -LogFile $logFile } catch { }
    }
    try {
        if (Get-Command Stop-KeepAwake -ErrorAction SilentlyContinue) {
            [void](Stop-KeepAwake)
            "[power] 已释放阻止待机" | Out-File -Append -FilePath $logFile -Encoding utf8
        }
    } catch { }
    "=== 高频增量(18:00)结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
}

# 收尾对账：风控类失败标 failed_risk（不再重试），供 health 与日报「采集完整度」用
& $py $ctl --job $jobName --finish --rc $code --log $logFile 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8
