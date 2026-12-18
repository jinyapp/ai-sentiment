# RESUME —— 太原舆情监测系统 · 续作指南

> 用途：新会话接手时先读本文件，快速掌握「现在是什么状态、异常怎么查、命令怎么写」。
> 链路细节以 [`docs/全链路逻辑梳理.md`](docs/全链路逻辑梳理.md) 为准；故障复盘查 [`docs/运维笔记.md`](docs/运维笔记.md)；**改配置前先查 [`docs/配置说明.md`](docs/配置说明.md)**（每份 yaml 谁在读、改了何时生效、哪些是生成物不能手改）；历史巡检记录归档在 [`docs/archive/RESUME-历史记录-截至2026-10-23.md`](docs/archive/RESUME-历史记录-截至2026-10-23.md)。

---

## 一、当前状态

**双层采集 + 三类报告，日常运行态，无需人工干预**（平台风控与登录态除外）。

| 模块 | 状态 | 要点 |
|---|---|---|
| 全量批 `crawl_full.py` | ✅ 每日 00:00 | 属地词半量（约 53 词）+ T3 同城热搜 + 评论补齐 + 7 天热帖刷新；窗口 `[前日 00:00, 今日 00:00)`；**当前采 5 平台：wb/xhs/dy/tt/ks**（tieba/bili/zhihu 已于 12-15 停采），剩余平台实测约 **3.4h**，硬顶 8h |
| 增量批 `crawl_incremental.py --batch 18` | ✅ 每日 18:00 | T1/T2/T4 共 44 词 + 属地/热度剪枝；窗口 `[今日 00:00, 18:00)` |
| 舆情晚报 `report.py` | ✅ 每日 20:30 | 纯报告不采集；四节（概览 / 负面事件 + 关注事件 / 热点 TOP20 / 研判）；属地兜底闸按 eid 查 `scope=0` 剔非属地事件 |
| 事件归组 `events.py` | ✅ 日报前置 | 入池前 `fiction_filter` 剔影视短剧帖；写台账前 `_apply_scope_gate` 统一判属地；`fiction_event_gate` 事件级剧情复核 |
| 日报终版 `run_final_report.ps1` | ✅ 每日 07:00 | `events.py` 先按完整自然日归组，再 `report.py --window day`；同时刷新 `web/data/reports.js`、`drill.js` |
| 周复盘 `weekly_review.py` | ✅ 周一 09:00 | 指标 + 词库建议，落盘后自动推送 |
| 积压分析 `analyze.py --mode backlog` | ✅ 每 30 分钟 | 全库未分析帖，`--max-run 400 --workers 6` |
| 健康检查 `health_check.py` | ✅ 每 30 分钟 | 12 项 + 告警去重（会话类 12h / 常规 3h）+ 恢复通知 |
| 同城热搜 `weibo_city_hot.py` | ✅ 每 2 小时 | 微博太原同城榜 + 抖音全国榜过滤 |
| TrendRadar 热榜 | ✅ 容器常驻 | 每 2h 奇数点采集，07:00 晨报 / 21:00 晚报推送 |
| CDP Chrome 保活 | ✅ 登录时 + 每 15 分钟 | 专用 profile 常开 9222 |
| 出口自动切换 | ✅ 批次内 | 批次切手机热点、结束归还；`egress-guard` 每 5 分钟兜底，并自愈 `127.0.0.1:7891` 分流代理（2026-12-15 新增） |
| 任务唤醒 | ✅ 已开 | 5 个关键任务 `WakeToRun=True`；跑批期间 `SetThreadExecutionState` 阻止待机（`scripts\power_keepawake.ps1`） |
| 采集平台 | ✅ wb / xhs / dy / tt / ks + site（官媒） | tieba/bili/zhihu 12-15 停采；tt 只取热榜+本地 feed（`hot_only:["tt"]`，搜索已修好但不划算）；开关见 `config/platforms.yaml` |
| 官媒直采 `site_collect.py` | ✅ 每日 08:00（`ai-sentiment-site`） | 7 家站点已注册：太原新闻网、太原广电网、央广网·山西、新华网·山西、人民网·山西、中新网·山西、山西新闻网；`platform='site'`、`source_class='官媒'`；12-03 起才真正出数；12-08 起带并发锁 `logs\.site.lock` |
| 开机自检补偿 `startup_catchup.ps1` | ✅ 开机登录后 120s（启动项） | 12-08 加。逐日探测「有帖没归组 / 没出报」，缺就补 events + 日报 + 网页数据（不发邮件）。**关机导致的断档靠这个兜，不靠 WakeToRun** |
| 临时目录清理 `clean_tmp.ps1` | ✅ 全量批收尾 + 每次开机 | 12-08 加。只删 .tmp 里 6 小时前的文件，`jieba.cache` 保留 |

**数据基线（2026-12-08 09:30）**：`posts` 113,072 · `comments` 82,162 · `analyses` 65,226 · `events` 569（active+cooling 146）· `warnings` 5,648 · `hot_topics` 35,272 · `sources` 11 条。`source_class`：自媒体 109,702 / 官媒 1,124 / 未标 62（官媒数待 12-10 满一周后复核）。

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

## 一之三、2026-12-08 断档复盘与修补（本次会话）

**事实**：12-04 22:11 关机 → 12-07 08:41 开机，中间 58 小时机器不通电。不是睡眠，是关机。
后果：12-05 只入库 57 帖（社交平台基本没采）、12-06 有 783 帖但**没有归组、没有日报**、
12-04 的终版日报也没生成（07:00 那条任务撞上关机）。`WakeToRun` 对关机完全无效——
机器没电，定时器无从触发，5 个任务的 `WakeToRun=True` 白设。

**已修**：

| 改动 | 内容 |
|---|---|
| `pipeline/gap_check.py`（新） | 逐日输出 帖数 / 事件台账行数 / 日报是否存在 / 该补什么（events·report·both·none）。`--json` 给脚本用 |
| `scripts/startup_catchup.ps1`（新） | 开机后按 gap_check 结果补 events + 日报（`-NoPush` 不发信）+ 网页数据；有爬取锁（<90 分钟心跳）就跳过；一次最多补 2 天 |
| 启动项 `ai-sentiment-catchup.vbs` | 放 `shell:startup`，登录后 120 秒拉起。**计划任务注册在这个会话里报「拒绝访问」（UAC 开着、非提权），所以走启动项目录** |
| `scripts/clean_tmp.ps1`（新） | 清 .tmp 里 6 小时前的文件；已挂到全量批收尾与每次开机 |
| `pipeline/site_collect.py` | 加并发锁 `logs\.site.lock`（12-07 10:00、12-08 08:00 各出现两个实例同时抓，请求量翻倍、日志交错） |
| `pipeline/events.py` | 单帖高热补位加属地闸：`is_local=0` 的帖不再进台账（补跑 12-06 时把「秦皇岛地震」「纽约厨师被打」这类外地高热稿塞进了太原台账） |
| `pipeline/export_web.py` | 日志行 `['hotboard']['total']` 改 `.get()`——没有热搜段的日子会抛 KeyError，数据已写入却算「失败」，补历史日全是假失败 |

**补出来的数据**：12-06、12-05 日报已生成，12-04 在补；12-06 台账从 5 行补到 11 行事件日。
12-05 只有 57 帖，属于**数据本身缺**（不是流水线问题），补不出来，见 `docs/断档补采可行性-2026-12-07.md`。

**留下的教训**：判断「断档」不要看任务有没有配 `WakeToRun`，要看 `Get-WinEvent System 6005/6006/1074`
的开关机时间，以及 `gap_check.py` 的逐日结果。关机只能靠开机自检补，不能靠唤醒。

---

## 一之四、2026-12-08 降耗与可读性五项（已提交）

用户口径：微博再降一档、头条只取热榜、官媒早 8 点 + 白天 3 轮、流量超额要告警、单日事件在网页上要看得出「只有一天」。

| 改动 | 落点 | 说明 |
|---|---|---|
| 微博直采再降档 | `pipeline/risk_control.py` 新增 `detail_wb`（28s 上限 / 8 片 / 片间 300s，原 `detail` 18/12/180 不动）；`collect_social.py` 用 `DETAIL_PROFILE_BY_PLATFORM={"wb":"detail_wb"}` 选 profile | 只压 wb，dy/xhs 仍走 `detail`；改的是 `prof` 变量，三处引用（breaker×2、mc_env、inter_run_sleep）统一 |
| 头条只取热榜 | `config/platforms.yaml` 加 `hot_only: ["tt"]`；`platform_switch.py` 加 `hot_only()/is_hot_only()`；`collect_social._crawl_toutiao` 首分支跳过关键词搜索 | **保留 TrendRadar 热榜与太原本地 feed**——后者是每日属地投稿唯一入口（1 个请求），本地 feed 只在无社媒词表时才走 |
| 官媒时段闸门 | `run_site_collect.ps1` 加 `param([switch]$Force)` + `@(8,12,16,20)` 闸门，不在时段写 `[gate]` 日志后 `exit 0` | 计划任务仍是 2 小时触发器（改触发器要提权），靠闸门过滤；手工补抓用 `-Force`。实测 09:50 一次落在 `[gate]`，未启动 python |
| 手机流量超额告警 | `health_check.py` 新增 `_traffic_state()`（读 `logs/traffic_stages.jsonl` 按日聚 `total_mb`，跳过 null 行）；常量 `TRAFFIC_DAY_WARN_MB=1200`、`TRAFFIC_7D_WARN_MB=6144`；报告多一行「手机流量」，超阈值进 `[告警]` | 只看 7 天，正常日 200~860 MB 不会吵。**阈值是按观测峰值定的，套餐额度确认后可改两个常量** |
| 单日事件可视化 | `report.py` 新增 `_ev_spans()`，`_ev_json` 输出 `days_span/single_day/last_active`；`web/index.html` 事件卡：跨天显示「第N天」，只一天显示灰虚线「仅 1 天」；延续追踪表同日口径 | 旧数据不重算 LLM，用 `scripts\backfill_event_span.py` 按 `event_days` 台账回填：102 天 / 1783 条，其中单日 370 条 |

验证：5 个 py 文件 `py_compile` 通过；`run_site_collect.ps1` BOM `239,187,191`、Parser 0 错；`health_check` 实跑输出「今日 306 MB，近 7 天 2.02 GB，[正常]」；前端脚本 `node --check` 通过，无头 Edge 截图确认「第2天」「仅 1 天」两种徽标并排显示。

**仍未做**：抖音详情通道脆弱、快代理 `config/proxy.yaml` 仍 `enabled: false`、官媒各站产出极不均。

---

## 一之五、2026-12-08 三通道窄口 + 报告口径修补（本次会话）

用户口径：抖音详情通道为什么会崩、官媒 7 家产量极不均怎么治、日报与大屏还有什么毛病——「都做了」。

| 改动 | 落点 | 说明 |
|---|---|---|
| 抖音详情 NameError 修复 | `vendor/MediaCrawler/media_platform/douyin/client.py` 顶部补 `import config` | 12-04 加楼中楼下钻时引用了 `config.CRAWLER_MAX_SUB_COMMENT_PAGES` 却没导模块，**带回复的评论一进子评论就抛 `NameError`，整条 `get_comments` 任务被丢弃**（三批日志共 36 次）。这是「详情通道脆弱」的第一因，不是风控 |
| 抖音详情降档 | `risk_control.PROFILES` 新增 `detail_dy`（24s 上限 / 8 片 / 片间 240s）；`collect_social.DETAIL_PROFILE_BY_PLATFORM` 映射 `dy→detail_dy` | `dy:detail` 累计 52 次熔断，形态 `blocked` → `216` 硬封 → `timeout`；原 18/12/180 对抖音太激进 |
| 抖音熔断后不再自我连击 | `risk_control.TRIP_BACKOFF_MIN` + `trip_backoff_sec()`；`collect_social.crawl_by_ids()` 在片间 sleep 之后判退避 | 12-08 03:10:02 失败、03:11:06 又起一轮（64 秒），刚被封就再敲一次，只会把封禁窗口拉长。现按 marker 给 10~60s 最小等待，期间直接跳过并计 `backoff_skipped` |
| 采集脚本报错告警 | `health_check._code_error_state()` | 扫 `logs/*_crawl_detail.log` 最后一轮，命中 `Traceback/NameError/…` 即进 `[告警]`。这类 bug 以前只写在日志里，没人看 |
| 官媒属地判定失灵 | `config/sites.yaml`：`sxtygdy.local_policy: text → always` | 实测 `--dry-run` 抓到的全是本地新闻（「一夜清冰除雪」「太原地铁2号线」），但标题不带「太原」→ 154 帖只 44 条属地。广电稿标题天然不带地名，只能按「站即属地」判 |
| 官媒属地失灵监控 | `health_check._site_local_blind_state(runs=3)` | 某源最近 3 轮「窗口内 ≥5 帖、属地 0 条」即报，跳过 `tier=央媒`（央媒走全国稿，标题常无地名，属正常） |
| 官媒双实例并发 | `site_collect._acquire_site_flock()` + 重写 `_acquire_site_lock()` | 原锁是 check-then-write 的 TOCTOU，08:00:00 与 08:00:02 两实例同时起、各跑一轮 tynews。现加 `msvcrt.locking` 内核锁（进程退出自动释放），占位文件改 `O_CREAT|O_EXCL` 原子创建 |
| 终版不再绕开网页 | `run_final_report.ps1` 去掉 `--no-web` | 12-07 网页 1250 帖 / 负面 10 条全单帖，终版 1202 帖 / 8 事件含 2 个多帖，当天最重要的「小店区农民工讨薪」在网页上根本不存在。终版才是权威口径 |
| 负面榜单去噪 | `report.py`：`WARN_MIN_HEAT` 2→30、`WARN_MAX_UNGROUPED` 10→3；单帖过滤留 `risk 高` / 上热搜 的例外；低热单帖改口径说明 | 近 14 天负面事件 100 个里 76 个是单帖（热度 2~13），榜单被散帖顶满、真事件被挤掉 |
| 熔断文案「命中 未知」 | `report._breaker_alerts()` 改从 `trip_log` 按同 `ts` 取 marker | 原来读 `last_marker`，熔断恢复后被清空 → 报告头出现「命中 未知」 |
| 事件名规范化 | `report._norm_ev_name()`（去句末标点、30 字截断），作用于事件池 | 100 个事件名里 31 个是整句带句号，标题像正文 |
| 台账补情感/风险列 | `report.py` 台账表 + `web/index.html` 台账表 | 14 条里混着「烈士寻亲成功」「城市形象推介」这类正向事件，读者把台账当待办清单。情感/风险按 eid 从 `events` 表取，无 eid 给 `-` |
| 大屏单日徽标 | `web/index.html::wallEvCard()` + `body.wall .badge.od` | 普通视图已有「仅 1 天」，大屏只有「新增/第N天」，领导看不出是只烧了一天 |
| 评论覆盖不足降级措辞 | `report.py` 第五章前 | 12-07 评论已判 174/973（18%），仍在按全量口吻写「网友观点」。现 <30% 明确标注「仅代表已判评论倾向，不能视为整体态度」 |

验证：6 个 py 文件 `ast.parse` 通过（`py_compile` 因 pycache 权限失败）、前端脚本括号配对均衡；12-07 实跑重渲 → 网页 1202 帖、负面 3 条、低热隐藏 19；台账 13 条已带情感/风险；报告出现「评论样本覆盖 174/973（18%）」降级提示。

**仍未做**：抖音单 IP 无代理（`config/proxy.yaml` `enabled: false`，换 IP 才是根治）、大屏白天无当日数据、`cnr/people` 分页无收益（页已覆盖 48h，产量低是站本身日更 3 条级别）。

### 一之五补、同事件合并与「0 互动」分档（同日续做）

用户反馈：12-07 页面上「小店区农民工讨薪」「实名举报北京升运建筑公司…」三张卡并排，其实是一封举报信；另有热度 0 的事件占榜。

| 改动 | 落点 | 说明 |
|---|---|---|
| 同事件合并 | `report._merge_same_story()`，作用于负面主榜与关注事件 | 判同一件事三条：① 共享同一机构实体（整词 ≥5 字，如「北京升运建筑公司」）；② 事件名有 ≥10 字连续公共片段；③ 成员帖正文前 40 字一致。实测把 575/505/两条单帖并成 1 条 |
| 同文刷屏去重 | 同上 | 8 条一模一样的举报帖并成 1 条，重复条数记 `_dup_posts`；页面显示「7 帖 · 同文 6」，报告表格「7（同文 6）」，不把刷屏读成规模扩散 |
| 0 互动分档 | `report._split_zero_heat()` + `_zero_lead_lines()`；`web/index.html::zeroBlock()` | 只降「单帖且 0 赞 0 评」：进负面章节下的折叠块「低互动负面线索（未扩散，单列留痕）」，不进主榜/大屏、不计负面事件数。多帖事件哪怕 0 互动仍留主榜（有人反复发＝真事件），卡上打「0 互动」灰标 |
| 文案立场 | 报告与页面同文 | 明写「互动为 0 不代表事情不严重」——分档是为了把「已扩散 / 还没扩散」分开，不是判轻重 |

**已知边界**：合并只在出报这一层，`events` 台账里 575/505 仍是两条独立事件（按 eid 各算生命周期），跨期统计会重复计；台账层去重没做。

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

## 三之二、待优化清单（2026-12-08 复核，按影响排序）

> 12-08 复核结论：①② 已证伪，封口不再投入；⑥（小红书）仍未解决且**已连续两晚失效**；
> ⑦（抖音详情）与 ⑨（快代理）原样开放。新增问题见「三之三」。

1. **「正文缺失」是错口径，已证伪（2026-12-07）**：原判据是「正文 <40 字」，把打卡类真短帖（「晚安💤快来太原！」12 字）和被截断的帖混在一起。按截断标记（省略号/展开/全文）重算，近 14 天属地短帖里真截断的只有 dy 4 条、wb 11 条，占短帖 1.5%/1.6%。结论是**不做详情回补**：dy 的 detail 元数据要 x-secsdk 签名、httpx 一律拿不到（`crawl_full.py` 早有注释），wb 就算回补也只有 11 条收益，还要新开一条 content 更新通道（`insert_post` 是 INSERT OR IGNORE，正文永不更新）。判据已固化成 `scripts/content_health.py`。
2. **「分析覆盖率 75%」也是错口径，已证伪（2026-12-07）**：分母把非属地帖算进去了，而非属地帖按设计不送分析。分开看：属地帖 5753/5758＝**99.9%**、非属地 3141/6474＝48.5%、全部帖 72.7%。属地口径没有缺口，`analyze_failures` 也没堆积（表早已改结构，`reason` 列不存在）。
3. **官媒样本仅两天**：7 站 12-03 才出数，且产出极不均（山西日报每轮 ~140 条，其余站窗口内个位数）。任何「官媒覆盖」结论都要等满一周。
4. **事件归并与主题线（三步全部完成 2026-12-07）**：523 条事件里 6 对重复候选中，真正该合的只有 2 对（168/180 山西自驾线路入选、341/344 长治胡人陶俑文创），其余 4 对是「同背景不同事」（两种天气预警、同政策不同领域、同系列不同子话题），按关键词重叠≥2 判会误报 4/6。① 已把 `_match_by_name` 与 `premerge_batch` 统一成同一套分档（≥0.92 直接合／0.60~0.92 需第二证据：同 owner 或二元组 Jaccard≥0.55，且候选最后一天距该日≤1 天／<0.60 不碰）。② 已加批内语义互判 `batch_llm_merge`：先用 `name_sim≥0.35` 并簇收口（7 天 122 条事件只出 6 簇、最大 5 条），再一簇一次 LLM 判「哪些是同一件事」，并用 `EVENT_TYPES` 类型词一票否决（实测模型会把「大风」和「沙尘」两场预警合成一场）。③ 已加跨期主题线 `pipeline/topics.py`：`topics` 表 + `events.topic_id`，全确定性不调 LLM，规则是「共享 ≥3 字、出现在事件名里、全库出现 2~6 个事件」的专名 + 首现日相差 ≤90 天，成线 15 条（武宿机场 4、山西高校 4、古县城 3、空气质量 3…），日报事件块出一行「🔗 同主题」且按 as-of 日截断不剧透；网页事件卡展开区与大屏弹层也各有一块「同主题」（`wTopicBlock`，浅/深两套配色）。
5. **流量计量（已修 2026-12-07）**：`[traffic] 快照失败（忽略）: [WinError 2]` 的根因是 `subprocess` 调 `powershell` 靠 PATH，agent 的 pwsh 会话 PATH 不含 System32 → 整阶段 `total_mb=null`（1029 条记录里 2 条为空，都是 12-07 补采期间）。已加 `_ps_exe()` 绝对路径回落；汇总多打一行「N 个阶段没取到网卡计数」；`_append` 写盘失败由 `except: pass` 改为 stderr 告警一次（成功一次后重新计数）。
6. **小红书登录态不稳**：12-03 采到 174 条、12-04 只剩 10 条，`disabled: []` 但近似半瘫；需重新填 `config/xhs_cookies.txt` 的 `web_session` 并 `scripts/xhs_probe.py` 验证。
7. **抖音详情通道**：即使出口正常，仍是最脆弱的一环，评论浅。另：dy 的 detail 元数据要 x-secsdk 签名，httpx 侧拿不到（互动数靠 `dy_stats_refresh.py` 走 CDP 截包）。
8. **网页端 `single` 未展示**：`brief()` 已带 `single` 字段（10 条事件），页面还没用，单日事件在页面上看不出「只有一天」。
9. **快代理未续**：`config/proxy.yaml` 仍 `enabled: false`，长期依赖手机热点，流量成本与稳定性无人监控。

## 三之三、2026-12-08 新发现（还没做的）

1. **小红书连续两晚失效**：12-07 12:00 冷却到 12-08 19:19，12-08 01:08 保活再判死，冷却到 12-09 01:08。
   产出：12-03 174 条 → 12-04 6 条 → 12-05/06 0 条 → 12-07 38 条。`d37af30` 只是修探测误报，
   病根是 `web_session` 过期，必须扫码或重填 `config/xhs_cookies.txt`，没有自动化余地。
2. **微博评论通道在掉片**：12-08 01:43 `wb/detail` 因 `blocked`(soft) 熔断弃 4 片，已 **2 连击**；
   `dy/detail` 12-07 21:13 `timeout` 弃 2 片。评论抽样覆盖 68.2%（32301/47389）。wb 离
   `breaker.trip_after_chunks` 只差一次，值得把 detail 的并发/节奏再降一档。
3. **头条关键词搜索恒为 0**：12-07 18:00 增量里 tt = 「搜索 0 + 热榜 98 + 本地 feed 6」，
   T2/T4 也是搜索 0。tt 现在实质只是热榜搬运，44 个词在头条上白占 45 次请求和几百 MB 流量。
4. **官媒夜间只出转载**：12-08 00:00/02:00/04:00/06:00 四轮全是「属地 0、新增 0」，
   等于每 2 小时抓 2563 条/7 家只为等早高峰。可按站点把窗口调成早 8 点集中一轮 + 白天 3 轮。
5. **快代理仍 `enabled: false`**：靠手机热点，实测每天 200~860 MB（12-04 峰值 862 MB，近一周约 3.2 GB），
   没有流量上限或超额告警。
6. **单日事件网页上看不出来**：`brief()` 的 `single` 已进 `reports.js`，`index.html` 只把
   `src==="单帖"` 映射成 `.ev.single` 样式，没有「仅一天」标识。
7. **官媒采集的重复执行只堵了一半**：锁能挡住并发，但没查清 12-07 10:00 / 12-08 08:00
   那两个实例到底从哪拉起的（只有一个 `ai-sentiment-site` 任务，`MultipleInstances=IgnoreNew`）。
   下次再出现，先看 `Task Scheduler` 操作日志与 `run_hidden.vbs` 的调用方。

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

**断档自愈（2026-12-08）**
- 关机（不是睡眠）导致断档时，`WakeToRun` 完全无效，只能靠开机后的自检：`scripts\startup_catchup.ps1`
  由启动项 `ai-sentiment-catchup.vbs` 拉起，等 120 秒后按 `gap_check.py` 补 events / 日报 / 网页数据。
- 先看缺口再决定补什么：`.venv\Scripts\python.exe pipeline\gap_check.py --days 7`。
  判据是「当日帖数 ≥ 80 却 0 条事件 = 归组没跑」；低于 80 帖的日子按真没事件处理。
- 只想补台账不补报告：`events.py --window-start "<日> 00:00:00" --window-end "<次日> 00:00:00"`。
  只补网页数据/报告：`export_web.py --date <日> --force --write-md`（这份是「快报」窗口，
  和 `run_final_report.ps1 -Date <日> -NoPush` 出来的「日报」是两份文件，都要才算齐）。
- 计划任务注册需要提权，非提权会话会「拒绝访问」；启动项目录是等价替代。

**清理与删除**
- **别用 Python 删文件**：在 agent 会话里跑 `.venv\Scripts\python.exe` 时，`os.remove/unlink`
  不抛错但文件仍在（本机文件系统/工具链行为，`os.path.exists` 也仍为 True）；
  PowerShell 的 `Remove-Item` 正常。清理、删锁、删临时文件一律走 PowerShell。
  所以 `site_collect.py` 的锁释放改成写 `released=1` 标记，而不是删 `logs\.site.lock`。
- `.tmp` 是各跑批脚本钉住的 TEMP 目录，进程被强杀就留垃圾；`scripts\clean_tmp.ps1` 已挂到
  全量批收尾与每次开机，健康检查阈值是 5000 个 / 800 MB。

### 一之五补二（2026-12-08 下午）负面未进主榜两档可展开
- `report.py`：低热单帖从「只计数」改为 `low_evs` 列表，payload 新增 `negative.low_heat{count,items}`（时间/平台/标题/热度/原帖），与 `zero_heat` 同结构；门槛改为 `0 < heat < 30`，0 互动的留给 `_split_zero_heat`，两档不再交叉（改前 0 热度会被低热档先吞掉，页面出现「4 条 0 赞 0 评 + 18 条低热」里混着 0 热度的条目）。
- `web/index.html`：新增 `lowBlock()` 折叠块，文案「另有 N 条互动热度低于 30 的负面单帖（未成事件，展开看明细）」；`hidden_total` 说明句补「（下方可展开）」。
- 12-07 实测：hidden_total 22 = 15 条 0 赞 0 评 + 7 条热度 1~13。

### 一之五补三（2026-12-08 晚）出口 IP 守卫：按出口统计失败率 + 超阈值熔断
- 背景：三平台被出口 IP 级风控（抖音 461/216、微博 blocked）反复打断，而现有 `risk_control.Breaker` 只看日志标记与连续失败，**封的是平台**；实际坏掉的是某一条出口（代理端口/某张卡）。同一平台换条线本可继续跑，熔断却把整个平台停掉。
- `pipeline/ip_guard.py`（新）：读 `config/egress.yaml` 的 `slots`，`pick(platform)` 按顺序返回第一条未封禁出口；`report()/note_failed_marker()` 按「一次采集子进程 = 一个样本」记成败，近 `window_min` 分钟样本数 ≥ `min_samples` 且失败率 ≥ `fail_rate` 就把该 slot 封 `cooldown_min` 分钟，状态写 `logs/ip_guard.json`。同一平台全部 slot 在封禁期抛 `EgressBlocked`。手机网卡不在位时，本机手机代理 slot（`127.0.0.1`）也视为不可用——`phone_nic_available()`/`_is_phone_slot()`，失败开放：xhs 无办公 slot 故跳过本片、wb/dy 照常走办公网，不退回直连打脏 IP（2026-12-18 #121）。
- `collect_social.py`：`_proxy_env()` 改为先问 `ip_guard.pick()`（无 slot 时回落 `proxy.yaml` 旧口径，`enabled: false` 时行为不变）；搜索批与详情批捕获 `EgressBlocked` 后**跳过本轮而不是退回直连**——退回直连等于拿主出口去顶坏掉的代理，正是之前把办公网 IP 一起搭进去的路子。片末按 `returncode != 0` 或日志风控标记记一次失败样本，纯空结果（退出码 0、无标记）不算失败，避免把「今天真没内容」记成 IP 坏。
- `health_check.py`：新增 `_egress_msgs()`，把「哪条线被封、失败率多少、封到几点、怎么手动解」写进 30 分钟巡检告警，与既有「风控熔断」条目并列但不重复（一个说平台被停，一个说线路被停）。
- 配置：`config/egress.yaml` 入 `.gitignore`（含代理账号口令），入库的是 `config/egress.example.yaml`。**手机流量那条线不在这里配**——它是整机路由切换（`scripts\net_egress.ps1` + `egress_lib.ps1`，批次占用/结束归还），本文件只管「同一台机器按平台走不同 HTTP 代理」的场景（机房专线拆多个代理端口）。
- 自测：造 4 次失败 → 第 4 次触发封禁，`pick()` 自动换到下一条；两条都封 → 抛 `EgressBlocked`；`--unblock all` 后恢复。`health_check._egress_msgs()` 告警文本已实测输出。
- 待办（需要外部条件）：机房专线是否允许跑爬虫需先问网信/办公室；机房机器有无 GPU 决定「采集在机房、分析在本地」是否可行；10 个地址与平台的绑定表未定。

### 一之五补四（2026-12-09）「金屋大厦火灾及后续」为什么没并进 11-26 那条
- 现象：12-08 日报里「太原金屋大厦火灾及后续」单独成条（6 帖），与 11-26 起、12-01 收尾的「太原金屋大厦火灾」（229 帖）并列，累计被劈成两截。
- 原因（三道匹配都没过）：① 名称相似度 0.85，落在弱档（0.60~0.92），弱档要求候选「该日之前 1 天内还在延续」，实际间隔 7 天 → 否；② 机构实体匹配只认「公司/集团/事务所」这类后缀，楼宇名不在其中；③ LLM 兜底看的是「候选前 30 条」，12-08 有 172 个候选、按 last_day 倒序，11-26 的老事件排到 30 名以外，模型根本没看到它。候选池本身也只回溯 7 天，12-01 刚好卡在边界上。
- 修法：`event_lifecycle.py` 新增 `_match_followup()`——名称相似度 ≥0.75 且最长公共片段剥掉通用词后还剩 ≥3 字（本例剥出「金屋大厦」）即认作同一事件，间隔放宽到 30 天（`FOLLOWUP_DAYS`），排在名称弱档之后、LLM 之前；`_llm_judge` 的候选改为「最近 12 条 + 名称最像的 12 条」，不再只给最新的 30 条。
- 数据回填：634（6 帖）并入 357，摘掉误挂的「#吉坑隧道致26死」那条（异事），重算后 357 = 230 帖、累计热度 29.3 万、状态 active、第 13 天；`events.json` 同步，12-08 日报与页面数据重出。
- 另修两处显示：老事件当天只进 1 帖时不再标「单帖」（原来「第13天 + 单帖」自相矛盾），改为「多帖归组」；卡片徽标直接写「第13天 · 累计230帖」，帖数行写「本期 1 帖」，不再让人以为是当天冒出来的孤立帖。
- 遗留：① 同一起火灾在库里有三个别名（金屋大厦 / 豪生国际公寓 / 茂业天地），别名表还没建，「太原豪生公寓火灾」（544，12-03 起 6 帖）仍是另一条，且成员帖基本是关键词误挂的噪声；② LLM 归组偶尔把「隧道起火」这类同词不同事的帖塞进火灾事件，本次是人工摘除，没有通用护栏。
- 闸门（2026-12-09 补）：`_RECUR_WORDS` 命中「预警/提示/通知/管控/管制/频发/纠纷/整治/排查/演练/天气/限行/停水停电/检修/招聘/开学/放假/社保/医保/缴费」的事件不做后续匹配。回测近七周，不加这道闸门会多出 7 例误并（两次大风预警、两期流感提示、两次高速管控等，同名不同场次）。加后仅剩 1 例：544「太原豪生公寓火灾」→ 256「太原豪生公寓火灾及消防夜查」，同一栋楼，算可接受。

### 一之五补五（2026-12-09）事件治理台：别名、待审配对、成员帖纠错、人工覆盖
- 为什么要做：自动匹配只能覆盖「名字像 / 同一家机构 / 模型看得出来」三种情况，剩下的（同一栋楼多个叫法、同一件事换了标题、模型把无关帖塞进事件）只能人工判。以前改一条要手写 SQL，所以只有出事才动。现在给一个本机网页，日常顺手就能修。
- 三层数据（`pipeline/db.py` SCHEMA 新增，均带索引）：
  - `event_alias(alias PK, event_id, note, created_at)`——同一件事的另一种叫法。`event_alias.norm()` 去标点空格并剥「太原市/太原/山西省/山西」前缀；`resolve()` 先精确命中，再退一步取最长（≥3 字）的包含匹配，所以「太原金屋大厦火灾及后续」「金屋大厦火灾细节曝光」都能落回同一条事件。
  - `event_override(event_id, field, value, note, decided_at, orig)`——人工改判。`_recompute` 落库之后 `apply_overrides()` 再盖回去，重跑不会冲掉；`orig` 记登记时原值，撤销时写回（risk/owner 这类字段 `_recompute` 根本不重算，只删记录会把人工值永久留在库里——这个坑是自测时发现的）。
  - `event_pair_decision(a_id, b_id, verdict)`——「判过不是同一件事」留痕，同一对以后不再问。
- 接线（`pipeline/event_lifecycle.py`）：`attach_day` 在分配前先问 `resolve()`（命中且事件存在就直接归位，跳过后续所有匹配）；`_recompute` 末尾调 `_apply_ov`。
- 治理业务层（`scripts/event_review.py`）：`scan / merge / diff / alias / override / posts` 六个子命令。`merge` 搬 event_posts → event_comment_stats → 删 event_days/override/events → `_recompute` → `refresh_all_status`，并把被并事件名自动登记成 keeper 的别名。
- 待审队列怎么降噪（今天最费时间的一段）：
  1. 规则并集仍太宽，共享专名的多是话题词 → 加 `_TAIL_NOISE` 剥尾词（预警/大风/走红/战胜/曝光…），剥后不足 3 字不算专名；间隔 >7 天且只有「同专名」的直接不进队列。
  2. 模型判对曾经「看起来没生效」：先是 `chat` 被 import 在另一个函数作用域里（`NameError` 被 except 吞掉、只打一行日志），修好后又不稳——模型一次只回前几对，剩下的默认当「留着」。改成多轮补齐（6 对 → 3 对 → 1 对逐轮收），并打印「判定 x/y 对」。另外 `max_tokens` 从 800 降到 200，一轮 60 对从 6 分钟降到 1 分钟。
  3. 结果：45 天窗口 100+ 对候选 → 模型判掉 45 对 → 队列剩 15 对，全部是「同一件事换个标题」（流感提示、淡厚然归队、马拉松金标、铃停公交、空气质量、秋假研学、医养结合、大学图书馆、手帐集市、APEC 深圳、汾河秋景、全民健身、校园霸凌、滨河路限行、胡人陶俑）。
- 治理台（`scripts/gov_server.py` + `web/gov.html`，标准库 http.server，只监听 127.0.0.1:8787，不做登录）：左栏待审配对（合并到 A / 合并到 B / 不是同一件事 / 稍后），右栏事件搜索 + 详情（别名增删、六个字段人工改判与撤销、成员帖逐条摘出）。扫描是后台线程，页面轮询 `/api/status`，结果落 `data/gov_queue.json`（data/ 已在 .gitignore）。
- 自测：别名增删 → `resolve('太原茂业天地起火')` 命中 357；覆盖 risk 高 → 重算后仍高 → 撤销回「中」；`/api/event?id=357` 返回 230 帖明细；页面用无头 Edge 截图核对两栏均正常。
- 启用：`cd E:\workspace\ai-sentiment; .\.venv\Scripts\python.exe scripts\gov_server.py`，浏览器开 http://127.0.0.1:8787
- 未做/待定：别名清单要人工录（已知候选：金屋大厦 / 豪生国际公寓 / 茂业天地 → 357，但 256、544 里也有同楼但不同事的帖，先不自动登记，留给界面点）；逐日跑批还没自动接 `scan`。

### 一之五补六（2026-12-09）自动合并档：明显的当场并，并错能撤
- 用户问「太原流感流行提示 / 太原流感流行期提示 这么明显，为什么还要我点」。答：不该点，但要并得可撤——直接把合并写成不可逆动作，迟早并错一次就没人敢用。
- 分级：`auto_reason()` 三条同时满足才不动手——① 模型判同一件事；② 体量悬殊：小的那条 ≤30 帖且 ≤ 大的 35%；③ 间隔 ≤7 天；另外要求「名称相似 ≥0.95 命中」或「共享专名 ≥3 字」。45 天窗口实测：15 对里 6 对落进这一档（609→412、531→409、362→283、187→153、500→397、302→278），其余 9 对（马拉松 21↔14、空气质量 19↔13、图书馆 4↔10……）坚持留给人判——体量相当的两条并错了看不出来，统计口径也会被搅在一起。
- 可撤销：新表 `event_merge_log`，合并前把被并事件整条序列化（事件行 + 成员帖 + 逐日快照 + 评论聚合 + 覆盖 + 别名），`undo` 按快照原样写回，并顺手撤掉合并时自动登记的别名；撤销同时落一条 `event_pair_decision(later)`，避免下一次自动合并照着同样理由再并一遍。
- 自测：6 对已合并（412=28 帖/12-01~12-04、409=61 帖、283=25 帖、153=20 帖、397=14 帖、278=11 帖），撤销 #6（302→278）后 278 回到 9 帖、302 复活为 2 帖、别名无残留、配对判定已落库。队列由 15 对降到 8 对。
- 界面：左栏顶部「最近合并」逐条列出（自动/人工、时间、理由 tooltip、撤销按钮），表头新增「自动合并」按钮（后台线程跑，跑完自动刷新队列）。
- CLI：`automerge --days 45 [--apply]`（不带 --apply 是预演）、`undo <log_id>`、`merges`。
- 遗留：已合并事件的历史日报/页面数据（reports.js、drill.js）还是合并前的口径，涉及 11-07、11-19、11-27、12-01、12-04 几期；12-08 日报不受影响（这几条都已 closed）。需要时按天重跑 `events.py` + `report.py`。

### 一之五补七（2026-12-09）自动合并加「小事件档」：体量相当的也别让人点
- 用户追问「马拉松 21↔14、空气质量 19↔13、图书馆 4↔10、APEC 6↔8 这些不能自动合并吗」。这些确实该并——原来只按「体量悬殊」判，把「两边都只有十几帖」的挡在了人工队列外，纯属多此一举：影响面本来就小，并错也能撤销。
- 判据改成两档（都要模型判同、间隔 ≤7 天、且对上专名或名称相似 ≥0.95）：
  - 悬殊档：小的 ≤30 帖且 ≤ 大的 35%；
  - 小事件档：两条都不超过 25 帖（`AUTO_BOTH_SMALL`）。
- 本轮实并 15 对：609→412、531→409、362→283、187→153、500→397、302→278（悬殊档）+ 433→383、434→449、74→121、235→225、95→80、502→504、344→341、36→114、655→629（小事件档）。队列从 15 对降到 1 对。
- 队列里唯一剩下的是 256「太原豪生公寓火灾及消防夜查」（57 帖）↔ 544「太原豪生公寓火灾」（6 帖）：间隔 10 天超过 7 天闸门，而且 256 的实际内容是培训机构停业、不是火灾，必须人判——这正是留人工该留下的那种。
- 顺带：模型判定上限从 60 对提到 80 对（此前排在 60 名外的配对没被判过，UI 里会显示成「需人工」但其实没人看过）；队列卡片新增「自动合并档 / 需人工」标签，标题栏写明「标自动合并档的点自动合并就会自己并掉」。
- 注意：同一对在不同轮次可能被判成 different（模型抖动），表现为「标了自动合并档但还在队列里」。这是模型判定的固有波动，点一次「自动合并」即可；不打算为此加固，因为判不同不写库，下一轮自然会重新看。

### 一之五补八（2026-12-09）治理接进晚报跑批：`nightly` 一步做完「自动合并 + 刷队列」
- `scripts/event_review.py` 新增 `nightly --days 30`：先 `automerge(apply=True)`，再把剩余配对扫一遍写进 `data\gov_queue.json`（路径常量 `QUEUE_JSON`，`gov_server.py` 改为共用，不再各写一份）。
- `run_daily.ps1`：插在 `events.py` 之后、`report.py` 之前——合并必须赶在晚报取值前生效。实测 67 秒（两次 LLM 调用：合并判定一遍、队列重扫一遍），晚报整体流程可接受；LLM 不可用时 scan 退化为纯规则队列、合并数为 0，不阻断晚报。
- 合并逻辑沉淀成一句话，便于对外解释：
  1. **入库归组（events.py）**：只把帖挂到已有事件，从不合并事件。顺序是 别名 → 名称强档(≥0.92) → 名称弱档(0.60~0.92 且近 1 天活跃) → 机构实体 → 后续匹配（30 天内、相似 ≥0.75 且共享专名 ≥3 字） → LLM 兜底（最近 12 条 + 最像 12 条）；`_RECUR_WORDS` 模板名直接不做后续匹配。
  2. **事后并事件（治理台）**：只有三信号都成立才动——模型判「同一件事」、间隔 ≤7 天、对得上专名（或名称相似 ≥0.95）；再按体量分两档（悬殊：小的 ≤30 且 ≤35%；都小：两条 ≤25 帖）自动并，其余进人工队列，并错可 `undo`。
  3. 所以「可信度高自动、可信度低人工」这个说法成立，但要注意它的方向性：**模型判「不同」的配对根本不会进自动档**，其中真有同一件事的（模型抖动或资料不足）只能靠人扫队列时发现，不会自动纠正。

### 一之五补九（2026-12-09）三处收口：待审积压提示、金屋/豪生误并、词云署名噪声
- **健康检查加待审积压提示**：`health_check._gov_backlog_msgs()` 读 `data\gov_queue.json`，≥ `GOV_BACKLOG_ALERT=10` 对提示一次，告警里带前 3 对名字并指向治理台。阈值 10 对是用户定的（原提 5 对太早）。自测：1 对静默、12 对出提示。
- **金屋大厦火灾 × 豪生公寓火灾**：查清了不是治理台的合并流水干的（`event_merge_log` 15 条无此对），是**入库归组**把 11·8 柳巷豪生国际公寓火灾的家属悼念帖挂进了 357「太原金屋大厦火灾」。诱因是 357 摘要里写着「金屋大厦（豪生国际公寓）」，模型看到同一个楼名就判了同一件事。处置：
  1. 9 条 11·8 帖从 357 摘出、归入 156「太原柳巷火灾」（357: 230→221，156: 304→313），两边 `_recompute` 重算；
  2. 两个事件的摘要都走 `event_override` 人工改写（357 去掉「豪生国际公寓」的错误括注，并写明与 11·8 是两起事故；156 补入家属悼念与市委书记表态），以后重跑不会被模型冲掉；
  3. 加硬闸门 `event_lifecycle._accident_conflict()`：两条名字都含事故词（火灾/火情/爆炸/坍塌/中毒/泄漏/踩踏）却没有任何 ≥3 字非通用专名重合 → 一律不许归并，接入 `_match_by_name`、`_match_by_entity`、`_match_followup` 与 LLM 判定结果的人工驳回，`event_review.auto_reason` 也拒绝自动并；LLM 提示词补「同一楼在不同时间的两起事故是两件事，摘要提到同一楼名不能作为依据」。
- **词云「米国伟」**：根因是官媒稿正文尾部的署名段（`［图片新闻］太原晚报 贾鹏 米国伟`、`记者 徐方伟 通讯员 杨润德 崔莉霞`）被 jieba 切成 2~3 字人名，同批噪声还有「版权所有/主办/涉企/侵权/专区/掌握/提供/推动/进入/集中/场所」。`word_cloud.py` 改为**分词前剥署名**：`_RE_FOOTER` 从「版权所有/涉企侵权/主办：/ICP备」处整段截断，`_RE_BYLINE` 吃「媒体名＋记者/通讯员/摄影＋2~4 字人名」，`_RE_CREDIT_NAME` 兜住无媒体名前缀的署名；停用词补官媒排版词与公文套话。用 `web/data/reports.js` 里 103 天 payload 重算词云并回写（备份 `reports.js.bak-20261209`），`agg.js` 同步重建；12-08 热词已无记者名。

### 一之六（2026-12-09）出口分流：采集走手机流量，办公仍走有线
- 用户问「整机连热点是不是电脑干什么都走手机流量，能不能只让舆情系统的某些任务走手机」。查证：批结束后 `net_egress` 已把默认路由还回办公网（默认出口 = 办公 111.53.225.234 移动；手机网卡 = 218.26.81.124 联通），但**批跑期间是整机切**，6~8 小时里在这台机器上办公照样吃手机流量；且手机网卡 IPv6 绑定已关（`ms_tcpip6 = False`）、无 ::/0 默认路由，所以不存在「IPv6 偷偷走手机」。
- 新增 `pipeline\netbind.py`：本地 HTTP 代理（默认 127.0.0.1:7891），每条出站 socket 用 `source_address` 绑到手机网卡 IP（Windows 按源地址选路，实测可用）。**不动路由表、不需管理员**，只影响显式走这个代理的请求；CONNECT 隧道 + 普通 HTTP 都支持。
- 新增 `scripts\net_split.ps1 start|stop|restart|ensure|status`（ensure 幂等，供批次脚本调用）；代理自己写 `logs\netbind.pid`，自愈拉起后也能被 stop 停掉。坑：Windows 上 `SO_REUSEADDR` 会让两个进程同时监听同端口、偶发 10054，已改成不用它 + 端口占用直接退出。
- `config\egress.yaml`（gitignore）加 slot `phone-hotspot` → `http://127.0.0.1:7891`，平台 `wb`/`xhs`（这两家 API 层原走 proxy.yaml 静态代理，现改走手机）；`dy` 不挂（空结果根因是指纹不是 IP）。
- `collect_social._proxy_env`：slot 指本机时先探活，死了自愈拉起一次（每进程一次），仍失败就退回直连——不会让整片采集白挨一轮连接拒绝。
- `run_full_crawl.ps1` / `run_inc_18.ps1`：默认改「分流」模式（不再 `Enter-CrawlerEgress` 整机切，改为 `net_split.ps1 ensure`）；要旧行为设 `AI_EGRESS_MODE=whole`。健康检查里的 `Invoke-EgressReconcile` 保留不动（接管手工 bind 的现场）。
- 实测：经 7891 出口 = 联通 218.26.81.124，直连 = 移动 111.53.225.234；拉 5MB 文件，手机网卡 rx +4.97MB（经代理）/ +0.00MB（直连）。
- 边界：只覆盖 HTTP(S) 的 API 层。CDP 真实 Chrome（登录态、页面加载）不认代理，仍在办公网；要浏览器也走手机，只能整机切或另开带 `--proxy-server` 的独立 Chrome。

### 一之七（2026-12-09）出口再细分：xhs 常态手机、wb 只 T3 走手机、主体办公+461 兜底
- 用户拍板：xhs 常态走手机；wb 只 T3 同城热搜词走手机；wb 属地词搜索/评论主体平时直连办公，真被 461 挡住再切手机跑一轮。
- 为此给出口选择加了「阶段」维度（此前只有平台）：`ip_guard.slots_for(platform, cfg, stage)`，slot 写 `stages: ["T3"]` 表示只对该阶段生效，不写则全阶段适用；`load_cfg` 保留 `stages` 字段。
- 贯通：`collect_social.crawl(..., stage=None)` → `_mc_run_once(..., stage)` → `_proxy_env(platform, stage)`；`weibo_city_hot.crawl_t3_hot_topics` 两处 `crawl(..., stage="T3")`（popular 主搜与实时流补搜都算 T3）。`crawl_by_ids`（评论补齐）不带阶段，按平台默认走。
- `config\egress.yaml`（gitignore）现在四条：`xhs-phone`(7891)、`wb-t3-phone`(7891, stages T3)、`wb-main-office`(直连)、`wb-phone-fallback`(7891)，顺序即优先级；`enabled: true` 只为让「③被封→顺延④」自动生效（阈值沿用 4 片/40%/90 分钟）。
- 自测：`pick` xhs→xhs-phone、wb/T3→wb-t3-phone、wb/main→直连、dy→None；模拟 wb-main-office 封禁 60 分钟后 `pick("wb","main")` 自动落到 wb-phone-fallback，T3 不受影响。
- 已知残余风险（当初反对按阶段切的理由，现按用户决定保留）：同一批里 T3 与主体走不同运营商出口，平台侧会看到同账号短时 IP 跳变；缓解点是每个分片是独立子进程、片内出口一致，且 T3 与主体本就是不同搜索流。

### 一之八（2026-12-09）手机流量额度闸门 + dy 兜底槽位
- 额度：`traffic_meter.phone_usage()` 按月累计手机网卡 recv+tx 增量（.NET GetIPStatistics），状态 `logs/phone_quota.json`（month/used/last）；`config\network.yaml` 新增 `quota_gb`（0=不限额，现设 10）；`phone_reset()` + CLI `--phone-usage` / `--phone-reset`。
- 闸门：`collect_social._phone_quota_ok()` 在 `_proxy_env` 里先于「代理存活探测」判断——超额则整条手机 slot 跳过，xhs/wb-T3 自动退回直连，等换月或手动清零。自测：模拟 used=11GB/quota=10GB 后 xhs、wb/T3 均返回 None（直连），`--phone-reset` 后恢复。
- dy：`config\egress.yaml` 增 `dy-main-office`（直连）+ `dy-phone-fallback`（7891），靠 ip_guard 封禁顺延实现「被风控时切手机跑一轮」；注意 dy 历史空结果根因是指纹/签名而非 IP，故仅兜底不常态。自测：模拟 dy-main-office 封禁 60 分钟后 `pick("dy")` 落到 dy-phone-fallback。
- 现状槽位顺序：xhs-phone → wb-t3-phone(stages T3) → wb-main-office → wb-phone-fallback → dy-main-office → dy-phone-fallback。

### 一之九（2026-12-09）方案 A 落地：wb 不再跨出口 + 兜底延迟 20 分钟
- 用户拍板 A：wb 全回办公（含 T3），手机只留给 xhs 与兜底，消除「同账号短时换运营商」的 IP 跳变。`config\egress.yaml` 删 `wb-t3-phone`，现为 xhs-phone → wb-main-office → wb-phone-fallback → dy-main-office → dy-phone-fallback。
- 兜底延迟：`ip_guard` 新增 slot 字段 `fallback_after_min`（现 wb/dy 都设 20）；`report` 封禁时记 `blocked_at`；`pick` 遇到「前一条被封」+ 本 slot 要求延迟时，未满 20 分钟直接抛 EgressBlocked（该片跳过，不采也不换线），满 20 分钟才启用兜底。新增 `_parse_ts()`。
- 自测：xhs→手机、wb(T3/main)→直连、dy→直连；模拟 wb-main-office 刚封 → EgressBlocked（提示 20 分钟后 16:57 才启用）；把 blocked_at 回拨 25 分钟 → 正常落到 wb-phone-fallback。

### 一之十（2026-12-09）模型端点改为配置驱动，可看可切
- `config\llm.yaml`：`active: auto|llama|strata|remote` + endpoints（id/name/base_url/note）。本机双栈不能共存（llama 8000 / Strata 8081），跑 Strata 时 8000 空着，auto 会按顺序探活命中在跑的那个。
- `pipeline\llm.py`：`_resolve()` 只算端点不碰模型 id（避免与 `model_name()` 递归），`base_url()/model_name()/endpoints()/set_endpoint(eid, force)`；模型 id 按 base_url 缓存，切端点后重探（否则 404 model not found）；`ensure_vllm()` 对 llama/strata 不再跑 WSL 那套（改为提示起栈），只有 legacy 远程/环境变量路径保留 WSL 唤醒。
- `set_endpoint` 只改 `active:` 一行（保住 YAML 注释），目标端点没探活默认拒绝（`force=True` 才强切）——防「顺手一点把分析链路切空」。接口：`GET /api/llm`、`POST /api/llm {id, force?}`，页面顶部下拉即调它。
- 自测：auto→llama（Qwen3.8-27B-NVFP4，alive），strata 未起时切换被拒并给出提示；`chat()` 端到端返回正常。

### 一之十一（2026-12-09）控制台：五张页面 + 两处埋点 + 一键启动
- 埋点①：`logs/egress_chunks.jsonl`（`traffic_meter.chunk_begin/chunk_log/egress_rows`）——每片采集一行：平台/阶段/片/词数/槽位/出口类型(/`ip_guard.slot_kind`)/手机 MB/rc/风控标记。埋点②：`pipeline\netbind.py` 按目标域名累计字节，每 15s 落 `logs\netbind_stats.json`（不另开端口，`--stats` 命令行可看）。
- 控制台并入 `scripts\gov_server.py`（8787 一个端口，避免为只读页再起服务）：静态服务 `web/`（`/` = 日报大屏 index.html，另 `/gov.html /crawl.html /traffic.html /words.html /console.css /console.js`）；`scripts\console_api.py` 提供 `traffic_payload / crawl_payload / words_payload`，对应 `GET /api/traffic /api/crawl?day= /api/words`。
- 流量页：月额度（含按天趋势，`phone_usage` 新增 `days`）、代理存活、槽位封禁、分片台账（平台×出口，手机 MB/失败/风控标记）、代理按域名、今日阶段、最近分片。采集页：`job_runs` 批次、平台产量 vs 前日、失败分片、评论期望/实得/止损原因（按 `crawled_at` 过滤，hot_only 平台不报「静默失败」）。词表页：只读结构 + 属地词 30 天产帖排行/零产出/后 25% 观察项（明确不自动改词）。
- 启动：`scripts\start_ai_sentiment.ps1` + 根目录 `启动舆情控制台.cmd`——模型（都不通则 `switch-local-stack.ps1 -To llama` 并等 3 分钟）→ CDP Chrome（`ensure_chrome_cdp.ps1`，幂等）→ 分流代理（`net_split.ps1 ensure`，手机不在就直连）→ 控制台 8787 → 开浏览器。参数 `-NoModel` / `-NoBrowser`。

### 一之十二（2026-12-15）采集页日期/评论口径与编码修复
- 采集页查询未来日期时自动回退服务器今天并提示，避免把“尚未发生”显示成批次全 0；评论 KPI 按 `comments.collected_at` 实际入库统计，不再依赖不完整的 `comment_crawl_log`。
- 修复专项报告桥 `✓` 的 GBK 异常、xhs 登录态子进程 GBK 解码异常；日报终版保留渲染但会把局部失败累计到最终退出码。
- 已补跑女篮事件专项报告（e762，149 帖）。详见 `docs/运维笔记.md` #93。控制台后端改动需重启 8787 服务加载。

### 一之十三（2026-12-15）评论深采依赖驱动 + 09:30 当日兜底
- 全量批改为尾部抖音补读结束后才标记 done，并立即触发评论深采；03:10 首次触发最长等到 08:10。现有积压任务在 09:30~09:59 做一次幂等补跑，避免管理员权限不足时改不动计划任务。full/full2 仅允许 10 点前起步，13:30 wall deadline 截断。详见 `docs/运维笔记.md` #95。

### 一之十四（2026-12-15）上一轮的触发链路被证伪，四处二次修正
- **`Start-Process` 拉起的子进程活不过父脚本**：`run_full_crawl.ps1` / `run_backlog.ps1` 里的评论深采触发与 09:30 兜底**当天全部没起来**（只有一行日志、零 comment_tiers 产物）。已统一改用 `wscript.exe + scripts\run_hidden.vbs`——即现有 `ai-sentiment-comment-full` 任务的动作形式，12-15 03:10 实跑 `LastTaskResult=0` 有实证。**以后在本项目里派生需长期存活的子进程，一律走这条路径，不要用 `Start-Process`。**
- `comment_full.wait_after_sec` 18000→**25200（7h）**：12-15 全量批 06:52 才结束，评论批 06:09:59 差 42 分钟放弃，当天 10 个热点帖零评论。
- `crawl_inc_eve.window` 19:30→**19:00**：该批从未注册成计划任务，唯一调用方是评论批结束后的内联触发，而评论批常在 19:00~19:30 结束，12-12/12-13 两次全被 `out_of_window` 丢弃。
- 手机出口代理 **`127.0.0.1:7891` 加自愈**：`egress_guard.ps1`（每 5 分钟）在「端口未监听 ∧ 手机网卡在位」时补起；此前代理只在批次开头拉起一次，热点一断就再无重试，导致全平台挤在办公网 IP 上（当月手机流量仅 12-10 一天有量）。`net_split.ps1` 同时修掉 `http_proxy`/`HTTP_PROXY` 大小写重名导致的 `Start-Process` 字典异常。
- 详见 `docs/运维笔记.md` #96。~~**待办**：八平台全量批已 6h52m、擦边越过 6.5h 软停线，加平台前必须先解决容量。~~
  → **已于同日中午处理完，见「一之十五」**。

### 一之十五（2026-12-15 中午）全量批容量：bili/tieba 隔天轮换 + 热帖刷新无收益收窄

- **成因查清**：耗时不是卡死，而是可复算的 `词数 × 每词条数 × 单帖间隔`。12-15 全量批 6.85h 里，
  `搜索-tieba`（6971s / 63词×20条×12s）+ `搜索-bili`（6418s / 63词×20条×5s）合计 **3.72h = 54%**，
  当天这两家的属地产出是 2 帖（疏通下水道广告、修仙小说网盘）+ 3 帖（旅行 vlog、雕刻 logo、吴彦祖）全噪音。
- **关键坑：`notes_per_keyword` 对这两家无效**——`bilibili/core.py:209-211` 把 `bili_limit_count` 写死 20，
  且 `MAX_NOTES_COUNT < 20` 会被**反向抬回 20**（配 8 等于没配）；`tieba/core.py:157-159` 写死 10。
  只有 tieba 配 10 是有效下限。改配置前先看这两个文件，别以为调小就能快。
- **改动**：
  1. `config/platforms.yaml` 新增 `platforms_alternate: ["bili","tieba"]` —— 按日期奇偶隔天轮换，单日只跑一家
     （与 `shudi_words_daily` 同一套 `toordinal()%2` 口径）。
  2. `platform_switch.py` 新增 `alternate()` / `alternate_off()`，`filter_enabled()` 叠加轮空判定；
     **`is_enabled()` 刻意不含轮空**（否则轮空那天健康检查会误报 0 产出）。
  3. `crawl_incremental.py` 原来直接用 `disabled()` 绕过了轮换，已改为 `disabled() | alternate_off()`。
  4. `health_check._platform_zero_yield()` 显式跳过今日轮空平台。
  5. `notes_per_keyword: tieba: 10`；bili 故意不配（配了无效且误导）。
  6. `crawl_common._hot_refresh_cap()` 新增「无收益自动收窄」：连续 3 次 `hot_refresh` 台账
     `new_comments=0` → 该平台热帖名额 30→8，刷出评论立即恢复。wb 近 9 天有 5 天为 0（每次仍烧 65 分钟）。
     `negative_refresh_ids` 走原额，负面预警通道不受影响。
- **预期**：6.85h → 约 **5.07h**，离 6.5h 软停线留 1.43h。
- 详见 `docs/运维笔记.md` #97。

### 一之十六（2026-12-15 10:40）停采 tieba/bili/zhihu，剩余五平台约 3.4h

- `config/platforms.yaml` → `disabled: ["tieba", "bili", "zhihu"]`。这三家在 12-15 实批合计 **3.74h（54.6%）**，
  属地产出 5 帖全噪音；zhihu 虽 89s，但近 8 天存量 5 帖、属地 1 帖。
- **剩余平台只有 wb/xhs/dy/tt/ks 五个**，实测耗时：
  - **稳态预期 ≈ 3.4h**（四平台时代中位 + ks 实测）
  - 乐观 3.10h（12-15 实批剔除，但 wb 当天 blocked 计 0）
  - 悲观上界 6.43h（各项取历史最大）
  - 离 6.5h 软停线余量约 3h
- 剩余最贵三项：热帖刷新-dy 1.06h、搜索-wb 0.85h、评论补齐 0.70h。
  ks 只有 1 次样本（914s），可靠性弱；若后续偏高可一并停采或纳入轮换。
- `platforms_alternate` 保留但不空转（`disabled` 优先级更高，取并集）。
  将来想改回「低频不停」，把 bili/tieba 从 `disabled` 删掉即可自动按奇偶轮换。
- 详见 `docs/运维笔记.md` #98。

### 一之十七（2026-12-15 10:53）修掉僵尸代理：在听但一条也转不出去

- **故障**：7891 在听（PID 75484），但 `logs/netbind_stats.json` 是
  `phone_ip: 172.20.10.8 / requests: 0`，而本机早已没有手机网卡（只剩 `172.31.0.1` WSL 和
  `172.15.37.72` 办公网）。穿代理实测 `RemoteDisconnected`（0.0 秒）。
  批次会以为出口正常，实际所有走 7891 的请求都在出站第一步断掉——很容易被误读成平台风控。
- **两个根因**：① `netbind.serve()` 启动时解析一次 `phone_ip` 就**冻结**进 `_handle(c, ip)`；
  ② `egress_guard.ps1` 的 `Test-BindPort` 只看 `$c.Connected`，握手成功即判健康，永不重起。
  `net_split.ps1 ensure` 同样只看端口，僵尸占着端口还会让新进程 bind 失败。
- **改动**：
  1. `pipeline/netbind.py`：源地址**每条连接现取**（`current_source()`，2s 缓存）；
     取不到时**回 502 + `X-Netbind-Error: no-phone-source`，绝不退回直连**（直连会打脏办公网 IP）；
     绑定 IP 变化同步写进 stats。新增 `--selftest`（穿代理真打 CONNECT，拿到 200 才算可用）。
  2. `scripts/egress_guard.ps1`：新增 `Test-ProxyHealth()` —— 比对 `stats.phone_ip` 是否还在
     `Get-NetIPAddress` 里 + 跑 `--selftest`。不健康先 `net_split.ps1 stop` 收僵尸，再按网卡是否在位
     决定补起或不动。
  3. `collect_social._local_proxy_alive()`：加同样的绑定 IP 比对（零网络开销）；判不健康且端口还开着时
     先 `_kill_stale_proxy()` 再 Popen，避免 bind 失败。
- **验证**：`有效源地址 200` / `普通HTTP转发 200` / `网卡消失→502` / `网卡恢复→自动继续` **4/4**；
  `_local_proxy_alive` 四场景 **4/4**；实跑守护打出「僵尸：绑定源地址 172.20.10.8 已不在本机 →
  手机网卡不在位 → 不补起代理」，7891 已清空。
- **仍未验证**：热点插上后的端到端（本次会话全程无手机网卡）。恢复后看
  `logs/netbind_stats.json` 的 `requests` 是否开始增长。
- 详见 `docs/运维笔记.md` #99。

### 一之十八（2026-12-15 11:20）头条搜索根因收口：桌面 UA 被弹滑块，改移动端 UA

- **一句话结论**：接口没坏，是**请求指纹被判自动化**。桌面 UA 下，
  不带 cookie 回「抱歉，未找到相关结果」，带 `ttwid` 直接回**滑块页**
  （`challenge_code: 1366`，`type: verify / subtype: slide`）。
- **排除法做全了**：UA 126→158、补全套 `sec-ch-ua`/`sec-fetch-*`、cookie 四态
  （无/仅 ttwid/去登录态/全套 18 个）、换手机出口 IP —— **全部照弹**。
  最硬的证据：**CDP 打开真实 Chrome 158 访问同一 URL 也是空页**（`bodyLen=87`），
  页内 `fetch` 直接 `challenge:true`。→ 与 IP、cookie、UA 版本号都无关。
- **正解**：移动端 UA（`iPhone OS 17_0`），**不需要任何 cookie**。连打 12 次 + 追加 8 次
  （累计 30+ 请求）**0 次滑块**；`offset 0/15/30/45` 返回互不相同 ID，翻页有效；
  单页 10 卡有 5~7 张有效内容卡。
- **另两处必修**：① 时间字段是 `publish_time`（秒级字符串），旧代码读 `create_time` → `ts` 恒 None
  全被丢；② 平台**已取消时间窗**（`source_time_type` 传什么结果都一样）→ 必须应用层自卡，
  新增 `TT_MAX_AGE_HOURS = 27.0` + `_fresh_enough()`。
- **`hot_only: ["tt"]` 保留，但理由变了**：实测 10 词 × 2 页 = **36.9 MB**，
  100 卡 → 31 有效 → **27h 内仅 2 条**；按 44 词推算 ≈160MB/天换个位数产出，
  而热榜 0 额外成本就有 98 条/天。想恢复：删掉列表里的 `"tt"` 即可，代码已能跑通。
- **顺带纠正一个误解**：tt **从来没停摆**，每天仍入 138~160 条（热榜 + 太原本地 feed），
  只有关键词搜索通道是 0，而它 12-08 起就被主动关了。
- 详见 `docs/运维笔记.md` #100 / #101。

### 一之十九（2026-12-15 11:28）xhs 无需重扫码；`Login state False` 是噪声

- **手机出口已恢复**：11:00:10 守护打出 `手机网卡 172.20.10.8 在位 → 补起代理` →
  `代理已恢复且转发正常`；`--selftest` 拿到 CONNECT 200。两条出口确实分开：
  直连 `111.53.225.234`（办公网移动）vs 走 7891 `218.26.158.184`（手机联通）。
- **xhs 登录态有效**：CDP 里 `logged_in: true`（`小红薯63BFD384`）；
  `xhs_cookie_from_cdp.py` 同步后 16 个键、`a1` 在、有效至 2027-12-11。
- **`scripts/xhs_check_cookie.py` 实跑 PASS**（搜索「太原」正常、评论逐条拉到）。
- **修正一条旧认知**：`Login state result: False` **不是**失效信号。`xhs/core.py:222`
  的 `pong()` 失败只表示 `query_self` 没通，随后会走 `login_by_cookies` 注入文件 cookie 继续，
  业务不受影响（12-12、12-14、12-15 都是 False 但每次都正常搜到并抓了评论）。
  真判据 = 有没有搜出内容 + 有没有评论入库；硬信号是「连续 0 帖 + `xhs search page error` + 三连熔断」。
- **已清 `logs/risk_cooldown.json` 的 xhs 项**（12-15 00:17 的 `216`）。
  那次 216 的成因是当时手机出口断了、请求落到办公网 IP（与 #99 同一因果链）。
- 详见 `docs/运维笔记.md` #102。

### 一之二十（2026-12-16）治理台、采集运行与专项画像九问收口
- 治理台：加详情加载遮罩／连点防抖、摘要建议多行显示、成员贴原帖链接；待审 0 已重扫验证（70 对规则候选经模型全判不同），页面补扫描时间与口径说明。
- 采集运行：任务／状态／rc／说明／止损原因中文化；评论“帖面期望、这些帖库存、当日全渠道新增”三列分开口径。12-15 当日全渠道新增 970 条。
- 公告台账：12-15 无本地寒潮预警原文，故不建事件；修重建时旧 key 冲突。专项画像：当前 9 个事件卡，非全量自动生成；“1 条”是当前 522 条内容子列表中的隐患帖数，“145 条”是该子话题全事件内容数，不是判定条数。
- 详见 `docs/运维笔记.md` #104 / #107。8787 已重启，成员贴 URL 接口生效；桌面启动器闪退、子话题柱图部分无响应也已修复。

### 一之廿一（2026-12-17）事件 822「太原小区火灾疑云」= 影视短剧，四层防线失守收口
- 根因：两条「火场追凶」短剧解说（豪宅火灾/妻子烧成干尸）靠关键词「太原 小区 火灾」被抓回，
  is_local=0 不送分析 → 归组 LLM 把它和看房 vlog/物业纠纷揉成一件事并起名带「太原」→
  属地闸第①档只看事件名直接放行。属地闸只认地名、不认「内容是不是真事」。
- 修系统（治本）：新增 `pipeline/fiction_filter.py`（影视账号后缀/连载话题标签为强信号、
  剧情钩子词≥3 为弱信号，7/7 验证不误杀真新闻）；`events.py::load_posts` 入池前剔除；
  `report.py::_load_events` 加 eid→scope 兜底闸；`geo.py`、`rebuild_events_json.py` 补 scope 过滤。
- 剔存量（治标）：822 `scope=0`；events.json / reports.js/json / agg.js / md 全快照清除（grep=0）。
- 烟测：gov 44/44、lifecycle 17/17 全过；`_smoke.js` 一项 221/312 硬编码断言改动前即失败，非回归。
- 见 `docs/运维笔记.md` #119。

> **2026-12-17 20:15 补：事件级剧情伪事件闸（#120）**。边界测试发现 #119 的单帖闸只认强标记，
> 换马甲剧情帖（去掉剧/追凶标记、改成爆料口吻）3/3 放行；且属地闸第①档看事件名带「太原」
> 直接放行，剧情帖没机会被拦。新增 `pipeline/fiction_event_gate.py` 事件级闸：判据A 事件
> 元数据剧情钩子≥2（822 型）、判据B 成员帖短剧占比≥50%且非正当影视题材（e201 型），
> 题材词保护伞防误杀拍短剧/漫剧/微短剧等正当事件。接入归组/运行时/存量回填三处，只在
> event_scope 判属地时复核。全库 716 事件 dry-run 只命中 822/201、零误杀，构造事件端到端
> 被拦，烟测全过。三道防线叠加（单帖闸+事件闸+scope 兜底）。见 `docs/运维笔记.md` #120。

> **2026-12-18 09:00 补：手机出口不在位时的采集降级（#121）**。12-17 缺 18 点批次简报，
> 根因链里查出更要命的隐患：手机网卡掉了之后 `collect_social._proxy_env` 对 xhs（唯一 slot
> 是手机代理）`_ensure_local_proxy` 失败会 pop 掉 slot、落回 proxy.yaml(关闭)→直连办公网，
> 正是「绝不退回直连」红线要防的打脏 IP 路径。修在 `pipeline/ip_guard.py::pick`：新增
> `phone_nic_available()`（调 `netbind.phone_ip()`，异常失败开放）与 `_is_phone_slot()`，
> 手机网卡不在时把本机手机代理 slot 视为不可用——xhs 抛 `EgressBlocked`（两处调用方均已捕获）
> 本片跳过，wb/dy 主出口是办公网直连照常跑。只改采集层一处，full/inc18 自动共用；改编排层
> 收益低（实测 `net_split.ps1 ensure` 并不卡死）。4 场景断言全过、health 基线不变。18 点简报
> 未补（窗口已过补不回数据）。见 `docs/运维笔记.md` #121。
