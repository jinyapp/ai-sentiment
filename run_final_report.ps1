# ai-sentiment 舆情日报（终版）入口（Windows 计划任务，每日 08:30 调用；
# 2026-12-10 评估报告建议再后移到 D+1 傍晚，等长尾帖入库齐，改计划任务需管理员权限，
# 已列入待办，脚本本身不依赖触发时刻）
# 2026-12-03 窗口四层改造·第二层：20:30 的快报只是「截至发布时刻已知」的快照，
# 夜间 00:00 全量批把前一日帖子回填齐之后，用完整自然日 [当日 00:00, 24:00) 重渲一版
# 权威终版，供留档与汇报；数据早已在库里，这一步只是渲染+推送。
# 铁律: 计划任务调用的 .ps1 一律 UTF-8 带 BOM（PS5.1 无 BOM 按 GBK 解析中文字面量）
# 用法: 计划任务无参调用（默认报昨天并推送）；手工补跑 `-Date 2026-12-02 -NoPush`

param([string]$Date = "", [switch]$NoPush)

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"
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

# 跑批期间钉住电源：终版包含事件归组（LLM，可能跑十几分钟），中途待机会让 reports.js 写一半
. (Join-Path $root "scripts\power_keepawake.ps1")
$awakeOk = Start-KeepAwake
"[power] 已申请阻止待机: $awakeOk" | Out-File -Append -FilePath $logFile -Encoding utf8

# 事件归组必须先按「完整自然日」跑一遍（2026-12-03 补）：report 用的是 events.json，
# 而 20:30 快报那份 events.json 的窗口是 [前一日20:00, 当日20:30]，与终版窗口
# [当日00:00, 次日00:00) 差 4 小时 → 超出 90 分钟容差 → 终版每次都判定「产物不可用」
# 退回实时归组：白烧一次 LLM，且两次归组结果不同（同一事件快报/终版名字、成员不一致）。
$partialCode = 0
$day = if ($Date) { $Date } else { (Get-Date).Date.AddDays(-1).ToString("yyyy-MM-dd") }
$ws  = "$day 00:00:00"
$we  = ([datetime]::ParseExact($day, "yyyy-MM-dd", $null).AddDays(1)).ToString("yyyy-MM-dd 00:00:00")

& $py (Join-Path $root "pipeline\events.py") --window-start $ws --window-end $we --limit 600 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8
if ($LASTEXITCODE -ne 0) {
    $partialCode = $LASTEXITCODE
    "=== 事件归组失败 exit=$LASTEXITCODE（继续渲染，报告会退回实时归组）===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
}

# 2026-12-14：事件全生命周期 → 专项报告自动打通。台账归组完成后，把达到「重大事件」
# 门槛的属地事件按成员帖出四轨专项报告，记账保证幂等；失败不影响日报渲染。
"=== 生命周期→专项报告桥开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8
& $py (Join-Path $root "pipeline\event_bridge.py") --day $day 2>&1 |
    Out-File -Append -FilePath $logFile -Encoding utf8
$bridgeCode = $LASTEXITCODE
if ($bridgeCode -ne 0) { $partialCode = $bridgeCode }
"=== 生命周期→专项报告桥结束 exit=$bridgeCode $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8

# 2026-12-08：终版同时回写 web/data/reports.js（去掉 --no-web）。此前只有 20:30 快报写网页，
# 结果同一天网页与终版日报是两套数（12-07：网页 1250 帖 / 负面 10 个全单帖，终版 1202 帖 /
# 8 个事件含 2 个多帖），当天最重要的「小店区农民工讨薪」在网页上根本看不到，
# 大屏负面趋势也被一堆单帖顶出假高点。终版才是权威口径，页面必须以它为准。
$pyArgs = @((Join-Path $root "pipeline\report.py"), "--window", "day")
if ($Date)    { $pyArgs += @("--date", $Date) }
if ($NoPush)  { $pyArgs += "--no-send" }

& $py @pyArgs 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

# wscript 不管子进程成败都返回 0：真实退出码必须写进日志，否则又是「静默失败」
$code = $LASTEXITCODE
if ($code -eq 0 -and $partialCode -ne 0) { $code = $partialCode }
try { [void](Stop-KeepAwake) } catch { }
if ($code -ne 0) {
    "=== 失败 exit=$code $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
    exit $code
} else {
    "=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
}
