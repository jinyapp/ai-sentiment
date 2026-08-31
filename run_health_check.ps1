# 系统健康检查 - 每30分钟执行（待做事项 #4）
# 检项：积压/锁/vLLM/采集新鲜度/xhs 会话/run_log 尾部（批次失败+推送停摆）
# --quiet --send：正常静默；异常发告警邮件（3h 去重），恢复发一次"已恢复"
$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$py   = Join-Path $root ".venv\Scripts\python.exe"
$logFile = Join-Path ($root + "\logs") "health_check.log"

if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 5MB)) {
    Move-Item -Force $logFile (Join-Path ($root + "\logs") "health_check.log.old")
}

"=== 健康检查 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Add-Content -Path $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\health_check.py") --quiet --send 2>&1 | Add-Content -Path $logFile -Encoding utf8
$code = $LASTEXITCODE

"=== 健康检查结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit=$code ===" | Add-Content -Path $logFile -Encoding utf8
exit $code
