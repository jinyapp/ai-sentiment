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

# 占出口：切到手机热点（无手机网卡时记录告警，批次继续跑）
$code = 0
$egressOk = $false
try {
    . (Join-Path $root "scripts\egress_lib.ps1")
    Enter-CrawlerEgress -Job "full" -LogFile $logFile
    $egressOk = $true
} catch {
    "[egress] 占出口失败，本批按当前网络继续: $($_.Exception.Message)" | Out-File -Append -FilePath $logFile -Encoding utf8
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

# 收尾对账：风控类失败标 failed_risk（不再重试），供 health 与日报「采集完整度」用
& $py $ctl --job $jobName --finish --rc $code --log $logFile 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8

# 临时目录每天清一次（2026-12-08）：各脚本把 TEMP 钉在 .tmp，进程被强杀后留下垃圾，
# Python 侧不回收，实测一天能堆到 900 MB。只删 6 小时前的文件，不碰正在跑的批次。
try {
    & (Join-Path $root "scripts\clean_tmp.ps1") -Hours 6 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
} catch { }
