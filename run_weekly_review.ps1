# ai-sentiment 每周复盘入口（Windows 计划任务，每周一 09:00 调用）
# 流程: 周度统计（命中量/平台/情感/预警质量）-> 关键词增删建议 -> 周复盘报告落盘 reports/
# 说明: 报告仅落盘，不推送邮件（如需推送，在 weekly_review.run_weekly_review 后调 notify.send_report）
# 铁律: 计划任务调用的 .ps1 一律 UTF-8 带 BOM（PS5.1 无 BOM 按 GBK 解析中文字面量）

$ErrorActionPreference = "Continue"
$root   = "E:\workspace\ai-sentiment"
$py     = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path $logDir "weekly_$stamp.log"

"=== ai-sentiment 每周复盘开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

& $py (Join-Path $root "pipeline\weekly_review.py") 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
