# ai-sentiment 晚间舆情晚报入口（Windows 计划任务 20:30 调用）
# 纯报告不采集：采集由 00:00 全量批（crawl_full.py）与 18:00 增量批（crawl_incremental.py --batch 18）
# 承担，两者持 logs\.crawl.lock 互斥；本脚本若再采集会与批次抢同一浏览器 profile。
# 流程: 窗口内未分析帖补分析 -> 重点帖评论定向补采 -> 评论情绪判定 -> 事件归并
#       -> 事件二次检索扩展(回搜挂回) -> 补分析 -> 事件评论聚合 -> 晚报推送
# 晚报窗口 = 前一日 20:00 ~ 当日 20:00（滚动 24h）；窗口内发布但晚报生成后才入库的帖，
# 由 report.py 的「补采回补」并回下一期（state 表 report_last_generated 判重）。
# 晨报（热榜关键词）由 TrendRadar 容器在 07:00 自动推送，本脚本不涉及。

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
$logFile = Join-Path $logDir "daily_$stamp.log"

"=== ai-sentiment 晚间晚报开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -FilePath $logFile -Encoding utf8

# 晚报窗口 [前一日 20:00, 当日 20:30)（2026-11-06 定滚动 24h；2026-12-01 终点 20:00→20:30）：
# 与前后各期首尾相接、互不重叠。旧终点 20:00 漏掉「发布 ∈ [20:00, 生成时刻)」的帖——
# 本期主查询不含（published_at > we）、补采回补也不含（旧上界 ws），当晚爆发的热点整期
# 隐身（11-29 宠物狗事件：当日热度最高、28 帖中 10 帖发布于该盲区，晚报全程未出现）。
# 其余漏斗同前：① 20:30 后发布的归次日批次；② 晚间发布跨零点入库的由 report.py
# 「补采回补」并回下一期（state 表 report_last_generated 判重）。
$ws = (Get-Date).Date.AddDays(-1).AddHours(20).ToString("yyyy-MM-dd HH:mm:ss")
$we = (Get-Date).Date.AddHours(20).AddMinutes(30).ToString("yyyy-MM-dd HH:mm:ss")
# 2026-08-28 建议②：晚报 analyze 只做"安全网"——只补分析晚报窗口内（published_at >= $ws）
# 的未分析帖；积压消化交给独立计划任务 ai-sentiment-backlog（*/30，--mode backlog，运维笔记 #36）
& $py (Join-Path $root "pipeline\analyze.py") --mode window --window-start $ws --limit 0 --max-run 500 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-11-09 P2-4：晚报前定向补一轮「本期重点帖」评论（高风险 或 互动≥1000）。
# 背景：评论补齐批挂在采集批（00:00/18:00）上，晚报 20:30 生成时当天帖子的评论还没到 →
# 报头「相关评论」恒为个位数（11-07 晚报 16 条 vs 次日后重算 322 条）。本步单帖上限
# premium_max_comments_per_post（默认 50，不足则抓全），预算 10 分钟，失败只丢评论不丢报告。
# 2026-12-10：本步降级为兜底。评论分层批（19:00）跑完后会内联补采一轮
# （见 run_comment_tiers.ps1），采过就写 run_log，这里 --skip-if-done-today 自动跳过；
# 只有评论批没跑成/超时才真正执行。同时该脚本已自行 acquire_lock，不再裸奔并发。
& $py (Join-Path $root "pipeline\comment_premium.py") --window-start $ws --window-end $we --budget-min 10 --skip-if-done-today 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 新补进来的评论要判情绪，否则报告里全是「未判」。预算 400 条 ≈ 2 分钟，只判未判过的样本。
& $py (Join-Path $root "pipeline\comment_analyze.py") --budget 400 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
& $py (Join-Path $root "pipeline\events.py") --limit 300 --window-start $ws --window-end $we 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-12-09：事件治理收尾——把「模型判同 + 专名对得上 + 间隔≤7天 + 体量悬殊或都≤25帖」
# 的配对直接并掉（每条都落 event_merge_log，可撤销），再把剩余待审配对写进
# data\gov_queue.json 供治理台 http://127.0.0.1:8787 查看。必须排在 report.py 之前，
# 合并才赶得上晚报取值。LLM 不可用时 scan 自动退化为纯规则队列，合并数变 0，不阻断晚报。
& $py (Join-Path $root "scripts\event_review.py") nightly --days 30 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-11-16 二次检索扩展：事件确定后拿事件名回搜各平台（real_time 实时流、只采帖
# 不采评论），相关新帖经规则+LLM 匹配挂回 event_posts 台账；评论由下一步 event_comments
# 统一补采聚合。锁被占用/平台熔断只丢扩展结果，绝不阻断晚报。
& $py (Join-Path $root "pipeline\event_search.py") --window-start $ws --window-end $we 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 二次检索新挂回的帖补一次分析安全网（与上面第 37 行同口径：只补窗口内未分析帖，
# 防止新增属地帖拉低分析覆盖率、误触闸门红条）
& $py (Join-Path $root "pipeline\analyze.py") --mode window --window-start $ws --limit 0 --max-run 500 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-11-16 评论驱动：热点事件评论聚合分析。事件成员帖定向补评论（尽量全）→ 补判情感
# → LLM 观点聚合（digest/观点/诉求/风险信号）落 event_comment_stats，report.py 按 eid 挂进
# 事件 JSON 供页面事件弹层渲染。失败只丢聚合结果，绝不阻断晚报。
& $py (Join-Path $root "pipeline\event_comments.py") --window-start $ws --window-end $we 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-12-08：入库层同文去重标记（同作者 24h 同文 -> is_repost=1，不删数据），
# 只扫近 3 天（新帖面小，全库扫描留给手动跑）。要治的现象是「同一条单帖在负面积里
# 被数 2~3 次」把 0 互动帖的计数吹大。失败不阻断晚报：只是这一期少标几条。
& $py (Join-Path $root "pipeline\dedupe_posts.py") --days 3 --apply 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-12-08：负面单帖相关度复核（A/B/C 三档，写 analysis_review）。report.py 据此把
# 「无具体主体、无诉求」的 C 档垫底并打「证据弱」灰标，而不是删除。必须在 report 之前。
& $py (Join-Path $root "scripts\negative_relevance.py") --days 3 --apply 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-12-10：互动数补读（只补微博，纯 HTTP 0.5 秒/帖）。治的是「热度永远是首采值」——
# 重采回路只喂已经热的帖，入库时数字低的帖永远轮不到，于是报告里 89% 的「低热」其实是
# 「我们没去数」。放在 report 之前：进榜前先把数字读一遍。预算 300 帖 ≈ 3 分钟。
& $py (Join-Path $root "pipeline\stats_refresh.py") --days 3 --limit 300 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 2026-12-17：事件领域归档（纯确定性、零 LLM、全量刷新）。events.py 归组后新事件没有
# domains，台账按「文旅/娱乐」筛就会漏掉当天新事。放这里是因为它必须在 events.py 之后、
# 且要跟报告同期。全量 710 条约 0.3 秒，不必只算增量。
& $py (Join-Path $root "scripts\classify_domains.py") --apply 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
# 地点热度（scripts\place_heat.py）**故意不挂这里**：它是查询时现算
# （近 7 天 3500 帖做地名抽取约 0.5 秒），不落库。这样改 config\places.yaml
# 立即生效，不用等下一批。台账页的「地点热度」面板直连它。

& $py (Join-Path $root "pipeline\report.py") 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8

# 2026-12-10：前端报告口径烟测。web\_smoke.js（146 条断言）与 web\_smoke_gate.js（38 条，
# 专验「分析闸」降级三态）写完一直没人调用，等于没有回归保护。挂在 report 之后跑；
# 晚报已经发出去了，所以烟测失败只记一行 SMOKE_FAIL 供排查，不阻断、不改退出码。
$nodeExe = $null
foreach ($cand in @((Join-Path $env:ProgramFiles "nodejs\node.exe"),
                    (Join-Path $env:LOCALAPPDATA "Programs\nodejs\node.exe"))) {
    if (Test-Path $cand) { $nodeExe = $cand; break }
}
if (-not $nodeExe) {
    $nc = Get-Command node -ErrorAction SilentlyContinue
    if ($nc) { $nodeExe = $nc.Source }
}
if ($nodeExe) {
    foreach ($js in @("web\_smoke.js", "web\_smoke_gate.js")) {
        $sp = Join-Path $root $js
        if (-not (Test-Path -LiteralPath $sp)) { continue }
        "=== 烟测 $js start $(Get-Date -Format 'HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
        Push-Location -LiteralPath $root
        try { & $nodeExe $sp 2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8 }
        finally { Pop-Location }
        if ($LASTEXITCODE -ne 0) {
            "SMOKE_FAIL $js rc=$LASTEXITCODE" | Out-File -Append -FilePath $logFile -Encoding utf8
        }
    }
} else {
    "=== 烟测跳过：未找到 node（装 Node LTS 后自动生效）===" | Out-File -Append -FilePath $logFile -Encoding utf8
}

# 2026-12-16 每日兜底：低覆盖高标称帖定向补评（原为每周一，改每天跑以便跨日爆帖及时补、失败次日再试）。
# 判据见 scripts\backfill_event_comments.py --scan-low-coverage：属地帖 + 标称>=50 +
# 入库/标称<30% + 缺口>=50 + 发布满2天（给主链 detail 留采集窗口）；排除 dy/tt
# （comment_count 口径不可信 / 无 detail 通道）。连续3次无增长判 exhausted 不再扫。
# 分层并行（总预算 60min）：深挖层缺口>=2000 且「有事件归属 OR 负面情绪」（价值门槛，
#   挡掉标称十几万的营销/宣传帖）、3帖/天、5000封顶/30min、7天轮转让位；
#   广覆盖层缺口<2000、5帖/天、800封顶/30min、不受价值门槛限制。层预算由层内条数共享。
# 价值门槛每天随 event_posts/analyses 重算，动态不永久；连续3天因风控(rc=4)整片跳过会告警。
# 排在每天晚报与烟测之后，用独立预算，不抢占当日主链；失败只丢评论，不改变晚报结果。
"=== 每日低覆盖补采 start $(Get-Date -Format 'HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
& $py (Join-Path $root "scripts\backfill_event_comments.py") --scan-low-coverage `
    --max-posts 5 --max-per-post 800 --budget-min 60 --max-ratio 0.3 --min-age-days 2 --exhaust-after 3 `
    --deep-gap 2000 --deep-slots 3 --deep-cap 5000 --deep-repeat-days 7 --deep-value-gate on --deep-budget-min 30 --wide-budget-min 30 `
    2>&1 | Out-File -Append -FilePath $logFile -Encoding utf8
"=== 每日低覆盖补采 end $(Get-Date -Format 'HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8

"=== 结束 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -FilePath $logFile -Encoding utf8
