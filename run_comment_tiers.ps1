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

& $py @pyArgs 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

# wscript 不管子进程成败都返回 0：真实退出码必须写进日志，否则又是「静默失败」
$code = $LASTEXITCODE
if ($code -ne 0) {
    "=== 失败 exit=$code $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
        Out-File -Append -FilePath $logFile -Encoding utf8
    exit $code
}
"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" |
    Out-File -Append -FilePath $logFile -Encoding utf8
