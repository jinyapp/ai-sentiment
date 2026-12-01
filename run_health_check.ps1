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

"=== 健康检查结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit=$code ===" | Add-Content -Path $logFile -Encoding utf8
exit $code
