# ai-sentiment 评论分层采集入口（2026-12-04）
#
# 两个计划任务共用本脚本，靠 -Tiers 区分：
#   ai-sentiment-comment-tiers-18  每日 19:00  -Tiers deep,base,rand
#       —— 18:00 增量批把新帖采进来后，给长尾帖补保底评论，赶在 20:30 快报前
#   ai-sentiment-comment-full      每日 03:10 + 09:30 补跑  -Tiers full
#       —— 前 10 热点帖全量抓（含楼中楼）。03:10 起等待 crawl_full 真正完成，
#          最长等到 08:10；未完成则由 09:30 同一任务补跑一次（jobctl 幂等）。
#          单帖最多 106 页连续翻页，是风控最敏感的动作，必须单独跑。
#
# 分层参数全部在 config\risk.yaml 的 comments.tiers；改档位/上限不用动本脚本。
# 铁的约定: 计划任务调用的 .ps1 一律 UTF-8 带 BOM（PS5.1 无 BOM 按 GBK 解析中文字面量）
#
# 用法：
#   .\run_comment_tiers.ps1                            # 默认 deep,base,rand，报昨天
#   .\run_comment_tiers.ps1 -Tiers full                # 只跑全量档
#   .\run_comment_tiers.ps1 -Date 2026-12-03 -Plan     # 只看计划不抓

param([string]$Tiers = "deep,base,rand", [string]$Date = "", [switch]$Plan,
      [string]$Caps = "", [switch]$IgnoreHours, [string]$Deadline = "")

$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$root = "E:\workspace\ai-sentiment"

# 晚报口径（2026-12-10 第二次调整）：计划任务的动作把参数写死成 -Tiers deep,base,rand，
# 改任务动作需要管理员，所以在这里就地映射，不动任务。
#   1-10 名（full + full2）30 条   11-30 名（deep）10 条   base/rand 不跑
# 为什么不像夜间那样 100/60/30：晚报只要求"能看出评论风向"，10-30 条足够做
# 负面占比与观点归纳；真正需要上百条的统计稳定性由 03:10 comment_full 对"昨天"
# 做完整深采来保证。晚报要的是快，不是全。
# 对象也改成**今天**（--date）：分层批原先默认 --date 昨天，等于每天给昨天的帖
# 加深评论，而昨天那批凌晨 03:10 已经深采过一遍——重复劳动，且当天的帖一条没采到。
# 18:00 增量批把当天 00:00-18:00 的帖采进来，19:00 正好按当天热度排 top30。
# full/full2 在 risk.yaml 里是 only_hours [0,6] 的夜间档，晚报要浅采它们，
# 只能显式 --ignore-hours；30 条也就 1-2 页，不是上百页那种高危动作。
if ($Tiers -eq "full") {
    # 全量批可能跑到 08:00；09:30 补跑后留到 13:30（干跑估算约 225 分钟）。
    if (-not $Deadline) { $Deadline = "13:30" }
}

if ($Tiers -eq "deep,base,rand") {
    $Tiers = "full,deep"             # full 在 python 侧展开成 full + full2；base 不跑
    if (-not $Caps) { $Caps = "full=30,full2=30,deep=10" }
    $IgnoreHours = $true
    # 19:00 起跑，30 帖 × 1-2 页 + 3 次片间停顿 ≈ 30 分钟，20:25 只是保险丝
    if (-not $Deadline) { $Deadline = "20:25" }
    # 按发布日选帖：不传就是昨天，这里显式钉成今天
    if (-not $Date) { $Date = (Get-Date).ToString("yyyy-MM-dd") }
}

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
if ($Caps) { $pyArgs += @("--caps", $Caps) }
if ($IgnoreHours) { $pyArgs += "--ignore-hours" }
if ($Deadline) { $pyArgs += @("--deadline", $Deadline) }
if ($Plan) { $pyArgs += "--plan" } else { $pyArgs += "--run" }

# ---- 编排闸门（2026-12-04 档一）----
# 以前 19:00 这批撞上 18:00 增量批的 .crawl.lock 就直接丢弃、当天不再补。
# 现在改为：等项目里定义的前置任务完成（最多 30 分钟）、再排队等锁（最多 50 分钟），
# 只有真的等不到才放弃，并记一笔 skipped 让 health 能看见。
$jobName = if ($Tiers -eq "full") { "comment_full" } else { "comment_tiers_18" }
$ctl     = Join-Path $root "pipeline\jobctl.py"

if (-not $Plan) {
    # 等待预算由 config\jobs.yaml 的 wait_after_sec / wait_lock_sec 决定，
    # 这里不再硬编码，避免两处口径打
    & $py $ctl --job $jobName --check 2>&1 |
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

# ---- 晚报前补采 18:00→now（2026-12-10：填 18:00-20:00 采集空窗）----
# inc-18 的搜索窗口在启动时就钉在 [00:00,18:00)，18 点之后发的帖它看不见；19:00 的
# 评论批只对库里已有的帖采评论，也不发现新帖。于是这段帖只能等次日 00:00 全量批入库，
# 靠 report.py 的 _late_posts() 回补进次日快报 —— 晚一天。实测近 7 天 18-20 点发帖
# 1226 条（占当日 12%），落在晚报覆盖不到的地方，属于结构性空窗。
# 这里在评论批跑完、锁已释放后补一段 dy+tt（只入库不采评论，实测 3-5 分钟），
# 让 18:00 之后的内容当天就能进 20:30 快报；随后 premium 也能看到这些新帖。
# 微博那段不补：18-20 点它占 44%，但 T1 单主题就要 23 分钟，塞不进窗口，仍走次日回补。
if (-not $Plan -and $jobName -eq "comment_tiers_18") {
    "=== 晚报前补采 dy+tt（18:00→now）$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "run_inc_eve.ps1") 2>&1 |
        Out-File -Append -FilePath $logFile -Encoding utf8
    "=== 晚报前补采结束 rc=$LASTEXITCODE $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
}

# ---- 晚报内联补采（2026-12-10：comment_premium 合并进本批）----
# 原来由 run_daily.ps1 在 20:30 单独跑，问题有两个：
#   ① 它不拿 .crawl.lock，20:30 时评论批往往还在跑（12-09 跑到 21:12），
#      两个 MediaCrawler 进程在同一个 Chrome / SQLite 上裸奔并发；
#   ② 采的多是同一批重点帖，和评论批重复。
# 现在改成：评论批跑完、锁释放之后紧接着补一轮。run_daily 里那步保留作兜底，
# 带 --skip-if-done-today，今天这里采过就自动跳过，不会重复。
if (-not $Plan -and $code -eq 0 -and $jobName -eq "comment_tiers_18") {
    $now = Get-Date
    if ($now.Hour -lt 20 -or ($now.Hour -eq 20 -and $now.Minute -lt 10)) {
        $pws = $now.Date.AddDays(-1).AddHours(20).ToString("yyyy-MM-dd HH:mm:ss")
        $pwe = $now.Date.AddHours(20).AddMinutes(30).ToString("yyyy-MM-dd HH:mm:ss")
        "=== 内联补采 comment_premium 窗口 [$pws, $pwe) $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
            Out-File -Append -FilePath $logFile -Encoding utf8
        & $py (Join-Path $root "pipeline\comment_premium.py") --window-start $pws --window-end $pwe --budget-min 8 2>&1 |
            Out-File -Append -FilePath $logFile -Encoding utf8
        "=== 内联补采结束 rc=$LASTEXITCODE $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
            Out-File -Append -FilePath $logFile -Encoding utf8
    } else {
        "=== 内联补采跳过：已过 20:10，交给晚报兜底 $(Get-Date -Format 'HH:mm') ===" |
            Out-File -Append -FilePath $logFile -Encoding utf8
    }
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
