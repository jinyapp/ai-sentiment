# RESUME —— 太原舆情监测系统 · 续作指南

> 用途：新会话接手时先读本文件，快速掌握「现在是什么状态、异常怎么查、命令怎么写」。
> 链路细节以 [`docs/全链路逻辑梳理.md`](docs/全链路逻辑梳理.md) 为准；故障复盘查 [`docs/运维笔记.md`](docs/运维笔记.md)；历史巡检记录归档在 [`docs/archive/RESUME-历史记录-截至2026-10-23.md`](docs/archive/RESUME-历史记录-截至2026-10-23.md)。

---

## 一、当前状态

**双层采集 + 三类报告，日常运行态，无需人工干预**（平台风控与登录态除外）。

| 模块 | 状态 | 要点 |
|---|---|---|
| 全量批 `crawl_full.py` | ✅ 每日 00:00 | 属地词半量（约 53 词）+ T3 同城热搜 + 评论补齐 + 7 天热帖刷新；窗口 `[前日 00:00, 今日 00:00)`；近期实测 1~2.5h（最快 7min，最慢 2h14m），软停 6.5h / 硬顶 8h |
| 增量批 `crawl_incremental.py --batch 18` | ✅ 每日 18:00 | T1/T2/T4 共 44 词 + 属地/热度剪枝；窗口 `[今日 00:00, 18:00)` |
| 舆情晚报 `report.py` | ✅ 每日 20:30 | 纯报告不采集；四节（概览 / 负面事件 + 关注事件 / 热点 TOP20 / 研判） |
| 日报终版 `run_final_report.ps1` | ✅ 每日 07:00 | `events.py` 先按完整自然日归组，再 `report.py --window day`；同时刷新 `web/data/reports.js`、`drill.js` |
| 周复盘 `weekly_review.py` | ✅ 周一 09:00 | 指标 + 词库建议，落盘后自动推送 |
| 积压分析 `analyze.py --mode backlog` | ✅ 每 30 分钟 | 全库未分析帖，`--max-run 400 --workers 6` |
| 健康检查 `health_check.py` | ✅ 每 30 分钟 | 12 项 + 告警去重（会话类 12h / 常规 3h）+ 恢复通知 |
| 同城热搜 `weibo_city_hot.py` | ✅ 每 2 小时 | 微博太原同城榜 + 抖音全国榜过滤 |
| TrendRadar 热榜 | ✅ 容器常驻 | 每 2h 奇数点采集，07:00 晨报 / 21:00 晚报推送 |
| CDP Chrome 保活 | ✅ 登录时 + 每 15 分钟 | 专用 profile 常开 9222 |
| 出口自动切换 | ✅ 批次内 | 批次切手机热点、结束归还；`egress-guard` 每 5 分钟兜底 |
| 任务唤醒 | ✅ 已开 | 5 个关键任务 `WakeToRun=True`；跑批期间 `SetThreadExecutionState` 阻止待机（`scripts\power_keepawake.ps1`） |
| 采集平台 | ✅ 微博 / 抖音 / 头条 / 小红书（`disabled: []`） | 小红书 12-04 掉到 10 条，登录态不稳，见待办 |
| 官媒直采 `site_collect.py` | ✅ 每日 08:00（`ai-sentiment-site`） | 7 家站点已注册：太原新闻网、太原广电网、央广网·山西、新华网·山西、人民网·山西、中新网·山西、山西新闻网；`platform='site'`、`source_class='官媒'`；12-03 起才真正出数 |

**数据基线（2026-12-07）**：`posts` 110,888 · `comments` 80,749 · `analyses` 63,257 · `events` 523（active+cooling 118）· `warnings` 5,344 · `hot_topics` 34,359 · `sources` 11 条。`source_class`：自媒体 109,702 / 官媒 1,124 / 未标 62。

---

## 一之二、最近三次改动的结论（2026-12-07，已提交）

| 提交 | 内容 | 关键结论 |
|---|---|---|
| `e59b784` | 单日事件也出时间线 + 日报头「采集健康」告警 | 全量 118 条在册事件零空白时间线；告警含出口异常次数、详情/搜索熔断、单平台零产出 |
| `e1b2079` | 二次发酵告警 `pipeline/resurgence.py` | 判据＝静默≥3天（且静默期有采集）＋回流≥3帖且≥峰值10%＋事件负面或高风险。回测 9 月至今 9 次回流，过滤后仅 1 条，周期性话题（大风预警 38 帖）被挡掉；报告头只在命中日出，时间线常驻 `resurge` 节点 |
| `e74eae4` / `418c3e9` | 断档补采结论、趋势图缺日标注、任务唤醒与阻止待机 | 12-05/06 社交平台补不回来（详见 `docs/断档补采可行性-2026-12-07.md`）；官媒可补 38 条；趋势图现在点名缺哪天 |

**出口相关**（`scripts/egress_lib.ps1`、`net_egress.ps1`）两处坑已修：`Get-CurlPath` 兜底 System32 的 curl；`bind/office` 改读 `.egress_lease.json`（原来读 `.egress_state.json` 会抛 `pin cannot be found`）。非管理员会话改路由会报「拒绝访问」属正常——写租约后由 guard 接管，`Enter-CrawlerEgress` 会等最多 150 秒再判定，不再误发告警。

**手机出口实测是「中国联通」**（218.26.81.17），不是移动。判断是否已切换到手机只能看路由模式，不能看 ISP 字符串。

---

## 二、日常巡检顺序

1. **昨夜全量**：`logs/full_*.log` 尾部有无 `=== 全量爬取结束 ===`；对应简报 `reports/{前一日}-full点批次-简报.md` 是否更新；`run_log` 有 `brief` 与 `push` 行。
2. **07:00 晨报**：`docker logs trendradar --since 12h`，应见「邮件发送成功」或「跳过通知（0 命中，预期）」。
3. **昨傍晚增量 / 晚报**：`logs/inc_18_*.log`、`logs/daily_*.log` 尾部 `=== 结束 ===`；`reports/{日期}-18点批次-简报.md`、`reports/{日期}-舆情晚报.md` 是否生成。
4. **健康面**：`.venv/Scripts/python.exe pipeline/status.py` —— 在跑什么、三平台新鲜度、风控冷却、积压、最近 run_log 一屏看完。
5. **锁**：`logs/.crawl.lock` 存在时看内容 `pid= / last_hb=`；pid 已退出=死锁（下批自动覆盖，无需处理）；pid 存活且心跳在刷=真在跑，勿动。
6. **异常**：先 `health_check.py` 看告警项，再按 `docs/运维笔记.md` 里同现象条目排查。

**判断依据**：报告有没有内容，看 `posts` 最新 `published_at` 的帖龄；邮箱收到空报告 = 采集端已断供，不是报告问题。

---

## 三、常用命令

```powershell
# 状态与体检
cd E:\workspace\ai-sentiment
.venv\Scripts\python.exe pipeline\status.py [--json]
.venv\Scripts\python.exe pipeline\health_check.py            # 只打印，不发信
.venv\Scripts\python.exe pipeline\health_check.py --reset-dedup   # 清告警去重窗口

# 手工跑批次（自取 logs\.crawl.lock，计划任务在跑时勿重跑）
.venv\Scripts\python.exe crawl_full.py --no-send
.venv\Scripts\python.exe crawl_full.py --platforms wb,dy --no-send
.venv\Scripts\python.exe crawl_incremental.py --batch 18 --no-send
.venv\Scripts\python.exe crawl_full.py --start "2026-10-21 00:00:00" --end "2026-10-22 00:00:00"   # 补爬窗口

# 分析 / 事件 / 报告
.venv\Scripts\python.exe pipeline\analyze.py --mode new|backlog|window [--window-start "YYYY-MM-DD HH:MM:SS"] [--limit 0] [--max-run 500] [--workers 6]
.venv\Scripts\python.exe pipeline\analyze.py --show-failed     # 查被隔离帖
.venv\Scripts\python.exe pipeline\events.py [--limit 300] [--window-start "YYYY-MM-DD HH:MM:SS"]
.venv\Scripts\python.exe pipeline\report.py [--date 2026-10-22]
.venv\Scripts\python.exe pipeline\notify.py --test

# 采集工具
.venv\Scripts\python.exe pipeline\collect_social.py [--platforms wb] [--ingest-only]   # 不取锁、幂等
.venv\Scripts\python.exe scripts\sync_word_sources.py check|apply|drift|show

# 计划任务
Get-ScheduledTask | Where-Object {$_.TaskName -like 'ai-sentiment*'} | Select TaskName,State
schtasks /Query /TN ai-sentiment-inc-18 /XML     # 注册/改动后必做：动作参数逐字节核对

# TrendRadar
docker ps --filter name=trendradar
docker logs trendradar --since 30m
cd E:\workspace\ai-sentiment\vendor\TrendRadar\docker; docker compose up -d trendradar
powershell -ExecutionPolicy Bypass -File E:\workspace\ai-sentiment\scripts\ensure_docker_trendradar.ps1 [-CheckOnly]

# 本地模型
Invoke-RestMethod http://localhost:8000/v1/models
wsl.exe -d Ubuntu-22.04 -u root -- systemctl start vllm
```

---

## 三之二、待优化清单（2026-12-07 实测口径，按影响排序）

1. **「正文缺失」是错口径，已证伪（2026-12-07）**：原判据是「正文 <40 字」，把打卡类真短帖（「晚安💤快来太原！」12 字）和被截断的帖混在一起。按截断标记（省略号/展开/全文）重算，近 14 天属地短帖里真截断的只有 dy 4 条、wb 11 条，占短帖 1.5%/1.6%。结论是**不做详情回补**：dy 的 detail 元数据要 x-secsdk 签名、httpx 一律拿不到（`crawl_full.py` 早有注释），wb 就算回补也只有 11 条收益，还要新开一条 content 更新通道（`insert_post` 是 INSERT OR IGNORE，正文永不更新）。判据已固化成 `scripts/content_health.py`。
2. **「分析覆盖率 75%」也是错口径，已证伪（2026-12-07）**：分母把非属地帖算进去了，而非属地帖按设计不送分析。分开看：属地帖 5753/5758＝**99.9%**、非属地 3141/6474＝48.5%、全部帖 72.7%。属地口径没有缺口，`analyze_failures` 也没堆积（表早已改结构，`reason` 列不存在）。
3. **官媒样本仅两天**：7 站 12-03 才出数，且产出极不均（山西日报每轮 ~140 条，其余站窗口内个位数）。任何「官媒覆盖」结论都要等满一周。
4. **事件归并与主题线（三步全部完成 2026-12-07）**：523 条事件里 6 对重复候选中，真正该合的只有 2 对（168/180 山西自驾线路入选、341/344 长治胡人陶俑文创），其余 4 对是「同背景不同事」（两种天气预警、同政策不同领域、同系列不同子话题），按关键词重叠≥2 判会误报 4/6。① 已把 `_match_by_name` 与 `premerge_batch` 统一成同一套分档（≥0.92 直接合／0.60~0.92 需第二证据：同 owner 或二元组 Jaccard≥0.55，且候选最后一天距该日≤1 天／<0.60 不碰）。② 已加批内语义互判 `batch_llm_merge`：先用 `name_sim≥0.35` 并簇收口（7 天 122 条事件只出 6 簇、最大 5 条），再一簇一次 LLM 判「哪些是同一件事」，并用 `EVENT_TYPES` 类型词一票否决（实测模型会把「大风」和「沙尘」两场预警合成一场）。③ 已加跨期主题线 `pipeline/topics.py`：`topics` 表 + `events.topic_id`，全确定性不调 LLM，规则是「共享 ≥3 字、出现在事件名里、全库出现 2~6 个事件」的专名 + 首现日相差 ≤90 天，成线 15 条（武宿机场 4、山西高校 4、古县城 3、空气质量 3…），日报事件块出一行「🔗 同主题」且按 as-of 日截断不剧透；网页事件卡展开区与大屏弹层也各有一块「同主题」（`wTopicBlock`，浅/深两套配色）。
5. **流量计量（已修 2026-12-07）**：`[traffic] 快照失败（忽略）: [WinError 2]` 的根因是 `subprocess` 调 `powershell` 靠 PATH，agent 的 pwsh 会话 PATH 不含 System32 → 整阶段 `total_mb=null`（1029 条记录里 2 条为空，都是 12-07 补采期间）。已加 `_ps_exe()` 绝对路径回落；汇总多打一行「N 个阶段没取到网卡计数」；`_append` 写盘失败由 `except: pass` 改为 stderr 告警一次（成功一次后重新计数）。
6. **小红书登录态不稳**：12-03 采到 174 条、12-04 只剩 10 条，`disabled: []` 但近似半瘫；需重新填 `config/xhs_cookies.txt` 的 `web_session` 并 `scripts/xhs_probe.py` 验证。
7. **抖音详情通道**：即使出口正常，仍是最脆弱的一环，评论浅。另：dy 的 detail 元数据要 x-secsdk 签名，httpx 侧拿不到（互动数靠 `dy_stats_refresh.py` 走 CDP 截包）。
8. **网页端 `single` 未展示**：`brief()` 已带 `single` 字段（10 条事件），页面还没用，单日事件在页面上看不出「只有一天」。
9. **快代理未续**：`config/proxy.yaml` 仍 `enabled: false`，长期依赖手机热点，流量成本与稳定性无人监控。

---

## 四、关键提醒

**模型调用**
- `pipeline/llm.py` 用 `requests` 直连 `http://localhost:8000/v1`，**不要换 openai SDK**（httpx2 经 WSL2 中继会 502）。
- 请求必须带 `chat_template_kwargs.enable_thinking=false`，否则先吐大段推理。
- 长文本走 `llm_client.smart_chat`（自动压缩 / map-reduce / 重试）。

**批次与锁**
- 入口取 `logs/.crawl.lock`：TTL = mtime 8h + 60s 心跳 + 锁主 pid 存活探测；三个条件都满足才算在跑，否则自动覆盖。**爬取段结束即释放**，分析与简报不占锁。
- 全量批软停 6.5h（`FULL_SOFT_MAX_HOURS`）只放弃剩余采集、照常出简报；硬顶 8h（`FULL_MAX_HOURS`）自杀释放锁。
- `.ps1` 一律 UTF-8 带 BOM（编辑后核对首 3 字节 `EF BB BF`）；`edit` 工具会剥掉 BOM。
- 永久 30 分钟重复触发：`New-ScheduledTaskTrigger -Daily -At 00:00` + `New-CimInstance -ClassName MSFT_TaskRepetitionPattern -Namespace Root/Microsoft/Windows/TaskScheduler -Property @{Interval='PT30M'} -ClientOnly`。

**采集与风控**
- 461 CAPTCHA / 216 账号级风控：触发即熔断并写冷却（xhs 4h / wb 2h / dy 4h，216 停到次日 00:00）。冷却期内**不要重试**，重试只会延长封禁。
- 判定风控只扫日志里的 WARNING/ERROR 段；正文 JSON 的 `creator_hash '461b…'` 含 "461" 子串，会假命中。
- xhs 登录态寿命短：12-03 采到 174 条、12-04 只剩 10 条，属会话失效而非词表问题。恢复需 `config/xhs_cookies.txt` 填 `web_session`（`scripts/xhs_check_cookie.py` 验证）或扫码；`platforms.yaml` 的 `disabled` 现为空。
- jsonl 永不删除、不轮转，`--ingest-only` 重跑幂等，可用于抢救。

**数据**
- `posts` 主键是 `id`（`平台:note_id`），不是 `note_id`。
- SQLite `datetime('now')` 是 UTC，窗口统计一律按 `published_at`（本地时间字符串）。
- 单帖分析结果由 `post_id` 主键 + `INSERT OR IGNORE` 保证并发安全。
- 临时脚本一律用 `from db import get_conn`，别直接 `sqlite3.connect`：默认连接没设 `temp_store=MEMORY` 和 `busy_timeout`，大排序/GROUP BY 偶发 `sqlite3.OperationalError: unable to open database file`（2026-12-07 在 `.tmp` 脚本里遇到两次，换 get_conn 立即正常）。

**词库**
- 改词只改 `config/word_sources.yaml` 再 `apply`；`themes.yaml`、`word_libs/*.txt`、`frequency_words.txt` 都是生成物。
- `check` 已并入健康检查，漂移会发告警。

**其它**
- 凭据文件均在 `.gitignore`；社媒采集用小号、控频。
- 官媒帖主键 `site:<source_id>:<url_md5>`，`platform='site'`；属地一律走 `is_shudi_text`
  （太原新闻网转载全国稿，不能整站标属地）。加信源只改 `config/sites.yaml` + 一个解析函数。
- 全国热榜命中「太原」偏少属正常，本地内容主力靠社媒关键词采集。
- vendor 两个子模块：`git submodule update --init --recursive` 恢复。
- `.tmp` 里放大体积库副本不可靠：12-07 实测 `Copy-Item` 或 `VACUUM INTO` 出的 400MB `attach_test.db` 打开后 `page_count=0`（文件还在但内容空了），`E:\workspace` 下也建不了新目录（WinError 5）。要跑集成测试就用 `sqlite3.connect(":memory:")` + `db._migrate(conn)` 造小库，别再复制生产库。

**出口（2026-12-07 修订）**
- 出口脚本必须用 Windows PowerShell 5.1 绝对路径调用（pwsh 7 下 `powershell`／`curl.exe` 不在 PATH）：
  `& "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File scripts\net_egress.ps1 check`
- 租约文件是 `logs\.egress_lease.json`（`holders` + `pin`），告警状态在 `logs\.egress_state.json`，两者别混。
- 非管理员进程改不了默认路由，`Enter-CrawlerEgress` 会等 guard（管理员，5 分钟一跳）接管，最多 150 秒；「拒绝访问」是预期日志，不是故障。
- 手机出口是联通 218.26.81.17；判断是否切到手机看 `routeMode`，不看 ISP。

**时间线与事件**
- `event_timeline.py` 必须 `cd pipeline` 后直接跑（`-m` 会 `ModuleNotFoundError: db`）：`..\.venv\Scripts\python.exe event_timeline.py 357 522`
- 单日事件不再返回空：`single=True`，只出「首次进入采集 + 当前状态」；峰值节点仅多日事件输出。
- `NODE_PRIORITY` 固定保留 `now`；回流节点 kind 是 `resurge`，网页配色 `.tl-resurge`。
- `report.py` 头部三行类告警：`_wb_city_alert`、`_crawl_health_alerts`（出口/熔断/零产出）、`_resurgence_alerts`（二次发酵，无命中不出行）。

**事件归并（2026-12-07）**
- 名称匹配分档常量：`NAME_STRONG=0.92`／`NAME_WEAK=0.60`（+第二证据）／`NAME_DISPLAY=0.55`（仅出报展示，不写库）。
- 批内语义互判：`attach_day` 里 `premerge_batch` → `batch_llm_merge` → 查台账。送审下限 `BATCH_SIM_LO=0.35`，一簇最多 `BATCH_LLM_MAX=5` 条，判不出来就各自留着。
- `EVENT_TYPES` 类型词是一票否决：名称各含不同气象/灾种词（大风 vs 沙尘）即使模型说要合也不合。
- `candidates()` 用 `SELECT *`，因为 `owner` 列是 `_migrate` 补的，写死列名会在新库上报 no such column。
- 跨期主题线：`python topics.py --rebuild|--list|<eid>`；表是 `topics` + `events.topic_id`，`attach_day` 末尾每期全量重算（0.1 秒）。规则写在 `topics.py` 头部注释里，核心是「专名必须出现在事件名中」，去掉这条会立刻变成 14 条大杂烩（「山西省文旅厅」把芦芽山和晋祠连一起）。

**断档与补采**
- `crawl_full.py --start/--end` 是后置时间过滤，两天前的日子基本补不到（实测微博 18.7 万条出窗丢弃、只中 1 条）。补采前先看日志里的「出窗丢弃 : 新增」比值。
- 官媒能补（列表页有归档）：`site_collect.py --hours 60`。
- 补采脚本 `scripts\backfill_days.ps1`，用完记得确认 `logs\.egress_lease.json` 的 `holders` 已空。
