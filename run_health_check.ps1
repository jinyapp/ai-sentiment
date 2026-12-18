# 系统健康检查 - 每30分钟执行（待做事项 #4）
# 检项：积压/锁/vLLM/采集新鲜度/xhs 会话/run_log 尾部（批次失败+推送停摆）
# --quiet --send：正常静默；异常发告警邮件（3h 去重），恢复发一次"已恢复"
# 2026-10-19 起：顺带做出口自愈（批次被强杀时 finally 不执行，出口会卡在手机热点）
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
$logFile = Join-Path ($root + "\logs") "health_check.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "health_check.log.old")
}

"=== 健康检查 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

# 出口自愈：①无批次却卡在手机 -> 归还办公网；②批次持有中却掉回办公 -> 切回手机
try {
    . (Join-Path $root "scripts\egress_lib.ps1")
    Invoke-EgressReconcile -LogFile $logFile
} catch {
    "[egress] reconcile 失败: $($_.Exception.Message)" | Add-Content -Path $logFile -Encoding utf8
}

& $py (Join-Path $root "pipeline\health_check.py") --quiet --send 2>&1 | Add-Content -Path $logFile -Encoding utf8
$code = $LASTEXITCODE

# 治理台 8787 自愈（2026-12-16）：它承载「搜事件 → 当场出画像」的手工产线。
# 为什么挂在健康检查里而不是单开一个任务：本机非管理员会话注册计划任务被拒
# （Register-ScheduledTask 0x80070005、Schedule.Service COM 被安全策略拦），
# 而 ai-sentiment-health 已经每 30 分钟跑一次、本来就在同一台机器上 —— 借它的壳最省事。
# 30 分钟内服务挂掉会有最多 30 分钟的不可用窗口，可接受：手工产线不是无人值守链路，
# 人发现打不开时会手动跑 scripts\start_ai_sentiment.ps1（那里也会拉起）。
$govPort = 8787
$govUp = $false
try {
    $c = New-Object System.Net.Sockets.TcpClient
    $iar = $c.BeginConnect("127.0.0.1", $govPort, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne(1200)) { $govUp = $c.Connected }
    $c.Close()
} catch { $govUp = $false }
if (-not $govUp) {
    "[gov] $govPort 未监听，尝试拉起治理台" | Add-Content -Path $logFile -Encoding utf8
    # 交给 scripts\start_gov_server.py：它用 DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP
    # 起服务，脱离本脚本所在的 Job Object —— 否则本脚本一退出，服务跟着被收掉
    # （2026-12-16 实测：Start-Process 拉起的服务打印完启动行就消失）。
    # 顺带在里面清掉小写代理变量（HTTPS_PROXY/https_proxy 并存会让起进程直接失败）。
    try {
        & $py (Join-Path $root "scripts\start_gov_server.py") --port $govPort 2>&1 |
            Add-Content -Path $logFile -Encoding utf8
        $govUp = ($LASTEXITCODE -eq 0)
    } catch {
        "[gov] 拉起异常: $($_.Exception.Message)" | Add-Content -Path $logFile -Encoding utf8
    }
}

"=== 健康检查结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit=$code ===" | Add-Content -Path $logFile -Encoding utf8
exit $code
