# ai-sentiment 评论分层采集入口（2026-12-04）
#
# 两个计划任务共用本脚本，靠 -Tiers 区分：
#   ai-sentiment-comment-tiers-18  每日 19:00  -Tiers deep,base,rand
#       —— 18:00 增量批把新帖采进来后，给长尾帖补保底评论，赶在 20:30 快报前
#   ai-sentiment-comment-full      每日 03:10  -Tiers full
#       —— 前 10 热点帖全量抓（含楼中楼）。单帖最多 106 页连续翻页，是风控最敏感的
#          动作，必须单独跑、不与主采集抢带宽（00:00 全量批 03:00 左右收尾）
#
# 分层参数全部在 config\risk.yaml 的 comments.tiers；改档位/上限不用动本脚本。
# 铁的约定: 计划任务调用的 .ps1 一律 UTF-8 带 BOM（PS5.1 无 BOM 按 GBK 解析中文字面量）
#
# 用法：
#   .\run_comment_tiers.ps1                            # 默认 deep,base,rand，报昨天
#   .\run_comment_tiers.ps1 -Tiers full                # 只跑全量档
#   .\run_comment_tiers.ps1 -Date 2026-12-03 -Plan     # 只看计划不抓

param([string]$Tiers = "deep,base,rand", [string]$Date = "", [switch]$Plan)

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"

# 计划任务会话没有可用 TEMP（同 run_full_crawl.ps1 / run_final_report.ps1 的坑），
# 整棵进程树（含 MediaCrawler 的 Playwright）钉到项目 .tmp
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
$env:PYTHONPATH = "$root;$root\pipeline"

$py     = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$tag      = ($Tiers -replace ",", "-")
$stamp    = Get-Date -Format "yyyy-MM-dd_HHmm"
$logFile  = Join-Path $logDir "comment_tiers_${tag}_$stamp.log"

"=== 评论分层采集 tiers=$Tiers 开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -FilePath $logFile -Encoding utf8

$pyArgs = @((Join-Path $root "pipeline\comment_tiers.py"), "--tiers", $Tiers)
if ($Date) { $pyArgs += @("--date", $Date) }
if ($Plan) { $pyArgs += "--plan" } else { $pyArgs += "--run" }

# ---- 编排闸门（2026-12-04 档一）----
# 以前 19:00 这批撞上 18:00 增量批的 .crawl.lock 就直接丢弃、当天不再补。
# 现在改为：等项目里定义的前置任务完成（最多 30 分钟）、再排队等锁（最多 50 分钟），
# 只有真的等不到才放弃，并记一笔 skipped 让 health 能看见。
$jobName = if ($Tiers -eq "full") { "comment_full" } else { "comment_tiers_18" }
$ctl     = Join-Path $root "pipeline\jobctl.py"

if (-not $Plan) {
    # 等待预算按批次给：凌晨全量评论批可以等全量采集批收尾（2h），
    # 19:00 这批必须赶 20:30 晚报，只能等 15 分钟依赖 + 30 分钟锁
    if ($jobName -eq "comment_full") {
        $waitAfter = 7200; $waitLock = 2400
    } else {
        $waitAfter = 900;  $waitLock = 1800
    }
    & $py $ctl --job $jobName --check --wait-lock $waitLock --wait-after $waitAfter 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
    $gate = $LASTEXITCODE
    "=== 闸门 gate=$gate $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    if ($gate -ne 0) {
        # 10 依赖未完成 / 11 超时段 / 12 今日已完成 / 13 风控冷却 / 14 等锁超时
        # 都算「正常跳过」，不标失败，避免计划任务天天红
        exit 0
    }
}

# ---- 执行（失败按类型决定是否重试）----
# 风控类失败（461/216/CAPTCHA/blocked）重试只会加重处罚，直接放弃；
# 网络抖动、超时、临时缺文件这类才值得再试一次。
$code    = 0
$maxTry  = if ($Plan) { 1 } else { 2 }
for ($i = 1; $i -le $maxTry; $i++) {
    "=== 第 $i/$maxTry 次执行 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    & $py @pyArgs 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
    $code = $LASTEXITCODE
    if ($code -eq 0) { break }
    & $py $ctl --job $jobName --classify --rc $code --log $logFile 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
    if ($LASTEXITCODE -eq 3) { break }          # 风控：不重试
    if ($i -lt $maxTry) { Start-Sleep -Seconds 300 }
}

# ---- 收尾对账 ----
if (-not $Plan) {
    & $py $ctl --job $jobName --finish --rc $code --log $logFile 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
}

# wscript 不管子进程成败都返回 0：真实退出码必须写进日志，否则又是「静默失败」
if ($code -ne 0) {
    "=== 失败 exit=$code $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    exit $code
}
"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8
