# ai-sentiment 舆情日报（终版）入口（Windows 计划任务，每日 07:00 调用）
# 2026-12-03 窗口四层改造·第二层：20:30 的快报只是「截至发布时刻已知」的快照，
# 夜间 00:00 全量批把前一日帖子回填齐之后，用完整自然日 [当日 00:00, 24:00) 重渲一版
# 权威终版，供留档与汇报；数据早已在库里，这一步只是渲染+推送。
# 铁律: 计划任务调用的 .ps1 一律 UTF-8 带 BOM（PS5.1 无 BOM 按 GBK 解析中文字面量）
# 用法: 计划任务无参调用（默认报昨天并推送）；手工补跑 `-Date 2026-12-02 -NoPush`

param([string]$Date = "", [switch]$NoPush)

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"

# 同 run_weekly_review.ps1：计划任务会话没有可用 TEMP，整棵进程树钉到项目 .tmp
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$env:PYTHONPATH = "$root;$root\pipeline"

$py     = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stamp   = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile = Join-Path $logDir "daily_final_$stamp.log"

"=== ai-sentiment 日报终版开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

$pyArgs = @((Join-Path $root "pipeline\report.py"), "--window", "day", "--no-web")
if ($Date)    { $pyArgs += @("--date", $Date) }
if ($NoPush)  { $pyArgs += "--no-send" }

& $py @pyArgs 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

# wscript 不管子进程成败都返回 0：真实退出码必须写进日志，否则又是「静默失败」
$code = $LASTEXITCODE
if ($code -ne 0) {
    "=== 失败 exit=$code $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
    exit $code
} else {
    "=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
}
