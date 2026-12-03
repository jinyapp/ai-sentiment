# ai-sentiment 每周复盘入口（Windows 计划任务，每周一 09:00 调用）
# 流程: 周度统计（命中量/平台/情感/预警质量）-> 关键词增删建议 -> 周复盘报告落盘 reports/
# 推送: 2026-09-15 起报告经 notify.send_report 推送至启用渠道（邮件/企业微信），失败不阻断
# 铁律: 计划任务调用的 .ps1 一律 UTF-8 带 BOM（PS5.1 无 BOM 按 GBK 解析中文字面量）
# 用法: 计划任务无参调用（会推送）；手工验证用 `-NoPush` 只落盘不推送。

param([switch]$NoPush)

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"   # PS5.1 管道下 python stdout 块缓冲 ~4KB：不加这行，批次跑完前日志像空的（09-02 复盘补）
$root   = "E:\workspace\ai-sentiment"

# 2026-11-13：计划任务会话里 python tempfile 找不到可用临时目录（同 run_full_crawl.ps1
# 10-21 的坑，晚报从 10-28 起每晚 jieba 初始化即崩、晚报/事件归组全挂）。
# 整棵进程树钉到项目 .tmp（E: 盘可写、与 logs 同卷），不再依赖用户/系统 TEMP。
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py     = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path $logDir "weekly_$stamp.log"

"=== ai-sentiment 每周复盘开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

$pyArgs = @()
if ($NoPush) { $pyArgs += "--no-push" }

& $py (Join-Path $root "pipeline\weekly_review.py") @pyArgs 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

# 2026-12-03：wscript 不管子进程成败都返回 0，任务历史一直是 0x0，
# 下面这行把真实退出码写进日志（原先 PermissionError 崩了 11 周没人发现）。
$code = $LASTEXITCODE
if ($code -ne 0) {
    "=== 失败 exit=$code $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
} else {
    "=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
}
