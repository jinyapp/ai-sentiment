# 积压消化 - 每30分钟执行（计划任务 ai-sentiment-backlog，运维笔记 #36，2026-08-28 建议②）
# 跑 analyze --mode backlog --max-run 400 --workers 6，消化全部未分析帖（热度优先）。
# 互斥：logs\.analyze.lock（上一轮未结束则本轮直接跳过，analyze 内部 exit 3）。
# 日志：单滚动文件 logs\backlog_digest.log（每轮带时间戳头尾；超 5MB 轮转为 .old）。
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
$logFile = Join-Path ($root + "\logs") "backlog_digest.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "backlog_digest.log.old")
}

"=== 积压消化开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\analyze.py") --mode backlog --limit 0 --max-run 400 --workers 6 2>&1 | Add-Content -Path $logFile -Encoding utf8

"=== 积压消化结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

# 2026-12-15：评论深采的当日兜底。无需修改计划任务（当前会话无管理员权限），
# 复用每 30 分钟的积压任务，在 09:30 触发一次；jobctl 保证已开始/已完成时自动跳过。
#
# 2026-12-15 二次修正：原来用 Start-Process 直接拉 powershell.exe，12-15 09:30
# 只写下了「[comment-full] 09:30 当日补跑」这一行，却没有任何 comment_tiers 日志
# —— 父进程（本脚本）退出时子进程被一起带走了。改用 wscript + run_hidden.vbs：
# 那是全部计划任务（含跑 6h52m 的全量批）都在用的启动方式，子进程与父进程彻底脱离，
# 已由长时间批次实证可用。同时把 PID 与预期日志名记进日志，避免再出现「静默没起来」。
$now = Get-Date
if ($now.Hour -eq 9 -and $now.Minute -ge 30) {
    $vbs = Join-Path $root "scripts\run_hidden.vbs"
    $tiers = Join-Path $root "run_comment_tiers.ps1"
    $expLog = Join-Path $root ("logs\comment_tiers_full_" + $now.ToString("yyyy-MM-dd_HHmm") + ".log")
    "[comment-full] 09:30 当日补跑 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Add-Content -Path $logFile -Encoding utf8
    if (-not (Test-Path -LiteralPath $vbs)) {
        "[comment-full] 跳过：找不到 $vbs" | Add-Content -Path $logFile -Encoding utf8
    } else {
        # wscript 即发即返；-Tiers full 由 vbs 转成 run_comment_tiers.ps1 的位置参数
        & "$env:SystemRoot\System32\wscript.exe" $vbs $tiers "-Tiers" "full"
        "[comment-full] 已交给 wscript 拉起（vbs=$([IO.Path]::GetFileName($vbs))），预期日志 $([IO.Path]::GetFileName($expLog))" |
            Add-Content -Path $logFile -Encoding utf8
    }
}
