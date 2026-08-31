# RESUME —— 太原舆情监测系统 · 续作指南

> **新会话开始时先读这个文件**（配合 `docs/方案-舆情监测简报系统.md` 与 `docs/运维笔记.md`；**架构权威文档 = `docs/项目配置状态确认.md`（2026-08-31）**）。
> 用户说「继续执行」即从下方【恢复清单】开始。

## 项目目标

在 `E:\workspace\ai-sentiment` 建成太原舆情每日简报系统（**2026-08-27 起为双层爬取架构**）：
- **TrendRadar 热榜**（Docker，07:00 晨报 / 21:00 晚报窗口，命中太原关键词才推送）→ 邮件+飞书（飞书暂关）
- **社媒双层爬取**（MediaCrawler 微博/小红书/抖音 → SQLite → 本地 vLLM(Qwen3.8-27B) 情感/聚类 → 简报/晚报 → 邮件 jinyapp@163.com）：
  - 每日 03:00 **全量**（属地106词 × 3平台 + 近7天热帖评论刷新，`crawl_full.py`）
  - 每日 15:00 **增量批次**（主题词 T1-T4 + 属地剪枝，`crawl_incremental.py --batch 15`），出 `reports/{日期}-15点批次-简报.md` + 邮件
- **20:30 晚报**（计划任务 `ai-sentiment-evening`，**纯报告**：分析→聚类→舆情晚报→邮件，不再采集）

## 当前进度（2026-08-31：双层架构落地 + 两轮风控降频 + 自动健康告警 #40 + 告警去重 A+B 优化 #45 + 头条（tt）搜索采集+热榜适配 #49，进入日常运行态）

| 模块 | 状态 | 说明 |
|------|------|------|
| 社媒四层爬取 | ✅ 完成 | 全量 03:00（08-28 首个定时跑）+ 增量 15:00 单批（批次简报+邮件）；20:30 改纯晚报（08-27 用户确认）；08-27 首日 05:10 手动全量 + 11:13 二次全量验证跑通；**08-31 新增头条（tt）独立搜索采集 + TrendRadar 热榜适配（82 帖入库验证）** |
| 计划任务（5 活跃 + 3 禁用） | ✅ 已注册+运行 | 活跃：`ai-sentiment-full`（03:00，**08-28 03:00 首跑**）/ `ai-sentiment-inc-15`（**15:00，08-27 降频改单批**）/ `ai-sentiment-evening`（20:30 纯晚报）/ `ai-sentiment-weekly`（周一 09:00）/ `ai-sentiment-backlog`（**每 30 分钟**滚动情感分析补跑，08-28 06:00 上线）；**已禁用：inc-10 / inc-16 / inc-22**（08-27 23:1x + 08-28 15:00 两轮降频，State=Disabled）；包装脚本 `run_full_crawl.ps1` / `run_inc_15.ps1` / `run_backlog.ps1` / `run_weekly_review.ps1`（UTF-8 带 BOM） |
| 批次互斥锁 | ✅ 已接入（08-28 P0-3 重构，见运维笔记#37） | `logs\.crawl.lock`，TTL = **文件 mtime** 8h（stale 自动覆盖、fresh exit 3）+ **60s 心跳续期**（锁内容含 `last_hb=`；判活：mtime 持续更新=在跑，停更>10min=进程死）；**爬取段完成即 `release_lock`**（analyze/应用层/简报不占锁，独立 `logs/.analyze.lock`）；仅 crawl_full/crawl_incremental 入口取锁，`collect_social --ingest-only` 不取锁（见运维笔记#27） |
| MediaCrawler 三平台 | ✅ 完成 | 08-27 12:18 库内 wb 1803 / dy 724 / xhs 240 帖；**08-28 11:46 抖音换号**（旧 profile→`dy_user_data_dir_old_20260828_103213`，新 profile 扫码成功、验证 28 aweme/无风控，ingest +11 帖/+150 评论）；**08-28 12:49 xhs 换号**（旧 profile→`xhs_user_data_dir_old_20260828_124804`，见运维笔记#42）；**08-31 10:01 xhs 重登冒烟 pong=True**（08-29 16:58 起会话过期 3 天，08-31 扫码后搜索「太原」正常、无 461/216，见运维笔记#45；下次到期约 09-01 10:00）；**08-31 方案 B CDP 连真实 Chrome 落地**（见运维笔记#48） |
| 情感分析（analyze.py） | ✅ 08-28 重写完成 | 三模式 `new`（新爬窗口）/ `backlog`（全部未分析、热度优先、独占锁）/ `window`（published_at 窗口）；失败台账 `analyze_failures`（JSON 连续 3 败隔离 + `--show-failed`）；并发 workers + 轮内 JSON 重试；**08-28 05:47 存量积压 2600+ 帖清零** |
| 舆情晚报（report.py） | ✅ 完成 | 口径 = 发布时间窗口 [前一日 00:00, 执行时刻]，带发布时间列；**负面预警全事件维度（只收负面/争议）+ 热点事件 TOP20 + 综合热度（互动+报道加权，08-27 #31/#32）**；`reports/2026-08-27-舆情晚报.md`（00:22 生成，窗口 08-26 00:00 ~ 08-27 00:22，**未发送**，不含 05:10–12:17 批次补进的 xhs 数据；**08-27 12:35 用户确认：作废不发**，20:30 自动晚报为正式版本；12:39:05 曾 `--no-send` 重生成一版（窗口 08-26 00:00 ~ 08-27 12:38，121/339 已分析，仅供参考、未发送）） |
| 事件聚类（events.py） | ✅ 完成 | `data/events.json`；支持 `--window-start`（20:30 晚报用昨日 00:00 定窗） |
| 事件维度简报（批次+晚报） | ✅ 完成（08-27） | **15:00 批次简报** + 20:30 晚报：LLM 将多帖同事件合并为一个事件条目（Top10 表 + Top5 详情块；08-27 #29）；LLM 不可用自动降级逐帖（标注原因） |
| 邮件推送 | ✅ 完成 | 163 授权码 → jinyapp@163.com；飞书 disabled（`push.yaml` feishu.enabled=false）；**08-31 升级响应式 HTML（multipart/alternative）+ 企业微信群机器人通道**（`push.yaml` wecom 段，见运维笔记#46） |
| vLLM（Qwen3.8-27B-NVFP4 本地） | ✅ 运行 | `http://localhost:8000/v1`，`ensure_vllm()` 自动唤醒，运维见 `vllm-ops` skill |
| 自动健康监控/告警（#4） | ✅ 完成（08-28 上线，运维笔记#40；08-31 去重 A+B 优化 #45） | `pipeline/health_check.py`：每 30 分钟（计划任务 `ai-sentiment-health`）；检项：积压/锁残留/vLLM 探活/三平台采集新鲜度/xhs 会话过期/run_log 尾部（批次失败 `failures=wb,xhs` + 近 14h 无 push/brief → 邮件推送停摆）；**去重 A+B = 稳定指纹 `_fingerprint()`（动态数值抹平为占位符）+ 按类别窗口（xhs 会话/登录 12h、常规 3h）**（state 表 `health_last_alerts` 指纹→首次发现 ts，窗口内不重发）+ 恢复通知（`__RECOVERY__`，3h 窗口内不重发）；告警/恢复邮件走 `notify.py` 163 SMTP |

> （历史）08-25 全链路完成状态（TrendRadar 部署/三平台首采/326 帖分析/关键词 7→14 词扩展等）详见 `docs/方案-舆情监测简报系统.md` 与运维笔记#12–26。

## 恢复清单（用户说「继续执行」时按序做）

> **2026-08-27 起新口径（双层爬取，权威 = `docs/项目配置状态确认.md`）**——「继续执行」巡检顺序：
> 1. 读本文件 + `docs/运维笔记.md`（尤其 #27、#33）+ `docs/项目配置状态确认.md`。
> 2. ① 今晨 07:00 晨报：`docker logs trendradar --since 3h`（窗口内应见「邮件发送成功」或「跳过通知（0 命中，预期）」）。
> 3. ② 昨日 15:00 批次：`logs/inc_15_*.log` + `reports/{昨日}-15点批次-简报.md` + 邮件；③ 昨日 20:30 晚报：`logs/daily_*.log` 尾部 `=== 结束 ===` + `reports/{日期}-舆情晚报.md` + 邮件。
> 4. ④ 今日 03:00 全量（`logs/full_*.log` + 全量简报）；⑤ `run_log` 最新行（DB 查询，见速查）+ `logs/.crawl.lock` 残留检查（有残留且无进程：按 mtime TTL 8h 判 stale，stale 删之；`--ingest-only` 不建锁）。
> 5. ⑥ xhs 会话新鲜度——`health_check.py` 已自动按 `xhs_user_data_dir` mtime（≈最近扫码时间，寿命 ~24–25h）告警：>21h 即将过期、>23h 已过期；**过期/风控后换号 = 改名旧 profile + 用户扫码 120s 窗口**（dy 08-28 11:46 已换；xhs 08-28 12:49 换号、**08-31 10:01 重登 pong=True 冒烟通过**，下次到期约 09-01 10:00）。
> 6. 异常按运维笔记#27 排查（xhs 461/216 / 锁 / 扫码过期；216 比 461 更重、拦 search+comment，461 只打评论端点）。
> 7. **降频后任务表（08-27/28 两轮后）**：full(03:00) / inc-15(15:00) / evening(20:30) / weekly(周一 09:00) 活跃 + **backlog（每 30 分钟，08-28 06:00 上线）**；inc-10/16/22 禁用。

> **2026-08-27 12:18 巡检（双层首日，全绿）**：① 07:00 TrendRadar 晨报 ✅（容器 Up 37h，07:00:21「邮件发送成功 [当前榜单] -> jinyapp@163.com」，热榜 1 条；其后 */30 运行 0 命中→跳过推送，预期）。② run_log 时间线：00:22 report(42) → 05:10 全量(43，手动补爬；xhs 属地搜索 05:10→10:26 跑了 5.4h，**10:26:55 461 RetryError 崩**，部分结果已入库) → 11:13 二次全量(49；hot_refresh dy+230 帖/wb+1161/xhs+16) → 12:17 xhs ingest-only 抢救(55，+1)。③ xhs：11:20:28 用户重新扫码（08-26 会话已死：461 风控 + ~24h 寿命），11:20:33 search 正常、**评论端点 461 至 ~16:00**；r2 的 20 帖 JSONL 经 `--ingest-only` 抢救 +1（19 帖已在库=证明 05:10 跑已入库）。④ 删陈旧锁（pwsh 手动建 pid=0，不删 16:00 批次会被误跳过）。⑤ DB：posts 2767（wb 1803/dy 724/xhs 240）/ comments 22302 / analyses 1181 / warnings 1066；vLLM 健康；无残留 MediaCrawler 进程。⑥ 窗口内 xhs 81 帖（多为旧热帖，xhs 日常量本稀疏 ~14 帖/天）。**后续自动**：16:00 inc-16（xhs 评论 461 风险、search OK；xhs 段失败不影响 wb/dy，22:00 自愈）→ 20:30 晚报 → 22:00 inc-22 → 08-28 03:00 首个定时全量。**决策（08-27 12:35 用户确认）**：作废 00:22 版、不发送；20:30 自动晚报（覆盖同窗口 + 16:00 批次数据）为正式版本，批次简报即时推送增量——16:00–20:30 窗口内无需人工干预。

> **2026-08-27 15:07 巡检（双层首日，全绿）**：① TrendRadar ✅（容器 Up 40h；今日 */30 轮次 75–79 全部 job succeeded，14:59 最新 255 条/0 命中→跳过推送，预期；07:00:21 晨报「邮件发送成功」已在 12:18 巡检确认）。② 昨夜 22:00 批次：无（inc 任务今日 08-27 才注册，首个 22:00 批次为今晚，预期）。③ 08-26 20:30 晚报 ✅（`daily_2026-08-26_2030.log` 尾部 `=== 结束 2026-08-26 23:01:51 ===`；analyze 335/335；xhs crawl exit 1 但 +44 帖/+336 评论入库；报告生成 + 邮件已发 jinyapp@163.com；events JSON 解析 2 次失败→0 事件，非阻塞）。④ 03:00 全量未定时执行（任务注册晚于 03:00，首个定时运行 08-28 03:00；05:10+11:13 全量已覆盖窗口）；**10:00 批次锁跳过**（`inc_10_2026-08-27_1000.log`：锁文件 0.8h 前写入→exit 3，无批次简报——与仍在运行的 05:10 全量竞争锁，设计内安全跳过；该 12h 主题词缺口由 05:10 全量（属地106词）+11:13 二次全量（近7天热帖）部分覆盖，不补采，与 12:35 决策一致）。⑤ run_log 末行 = 56 report（12:39:05 重生成 `reports/2026-08-27-舆情晚报.md`，**其后无 push 行 = --no-send，符合 #28 决策「00:22 版作废不发」**）；`logs/.crawl.lock` 无残留；无采集进程残留（08-24 常驻 python 为 ComfyUI，与本项目无关）。⑥ xhs 会话 11:20:28 扫码 → 预计 ~08-28 11:20 有效；评论端点 461 冷却至 ~16:00（search/detail 正常；16:00 inc-16 xhs 评论抓取可能部分失败，不干预）。DB：posts 2767 / analyses 1181 / warnings 1066；窗口（pub ≥ 08-26 00:00）339 帖中 218 未分析（wb 196 / dy 22）——analyze.py 热度优先 + 20:30 晚报含 `analyze --limit 500` + 规则型负面预警不依赖 LLM → 无需预补。vLLM 健康（Qwen3.8-27B-NVFP4）；5 计划任务全 Ready（inc-16→今日 16:00 / inc-22→22:00 / evening→20:30 / full→08-28 03:00 首跑）。清理：删工作区根 0 字节垃圾文件 `=`（早先重定向误操作残留）。**后续自动（不干预）**：16:00 inc-16 → 20:30 晚报（正式版，邮件）→ 22:00 inc-22 → 08-28 03:00 首个定时全量。

> **2026-08-27 16:30 事件维度简报 + themes.yaml 修复 + inc-16 补跑（推翻 15:07「不干预」尾部：inc-16 已崩溃并获批补跑）**：① **用户要求「同事件不同稿件合并为一个」已实现**——`events.py` 新增 `--window-start`；`report.py` 三、四节事件维度（16:07 `--no-send` rc=0 验证）；`crawl_common.window_events` + 批次简报「事件聚合」章节（0 事件/LLM-None 降级/5 真实事件三分支渲染冒烟均过）；`run_daily.ps1` 昨日 00:00 定窗。**20:30 晚报为首个新格式生产运行**（16/22:00 批次简报同样）。② **16:00 inc-16 于 16:00:04 崩溃** = `config/themes.yaml` 3 行 `note:` 未引号 `: `（YAML ScannerError，00:21 编辑引入、此前从未真正解析）→ 已加引号修复 + `load_themes()` 验证 T1–T4，22:00 与 08-28 03:00 解锁。③ **用户批准 inc-16 补跑**（16:25，job pwsh-56，`powershell -File run_inc_16.ps1`——后台 job shell 无嵌套 pwsh 须用 powershell）；锁 16:25:04（pid=26060），python+chrome 进程活跃；**爬取期日志恒 58 字节 = ps1 管道块缓冲非死机**；预计 ~19:00–20:00 完成出 16 点批次简报（若中途崩，锁残留 8h 挡 22:00——盯 pwsh-56）。④ 数据缺口实证：16:27 时 DB [10:26, 16:26) 内 0 帖（inc-10 被锁跳过 + inc-16 崩溃），补跑窗口 ≈[10:2x, 16:2x) 回补。LLM 输出说明（铁头 中性/警示/中 正确过滤、15 帖事件=长征六号丙火箭）见运维笔记 #29。
>
> **2026-08-27 17:21 巡检（inc-16 补跑进行中，总体绿）**：① TrendRadar ✅（Up 42h；16:59 轮 iteration=83 job succeeded，255 条/0 命中→跳过推送，预期；今晨 07:00:21 晨报邮件已于 12:18/15:07 两次确认）。② **inc-16 补跑进行中**（16:25 启动，锁 pid=26060 新鲜 0.95h；4 python + 多 chrome 活跃；**weibo JSONL 活跃写入**——17:21 search_contents 2.7MB / 17:22 search_comments 3.9MB = weibo 评论阶段；dy/xhs 段未开始；`inc_16_2026-08-27_1625.log` 恒 58 字节 = 管道块缓冲预期现象）。③ vLLM 健康（Qwen3.8-27B-NVFP4）。④ run_log 末行 57 report（16:08:04 `--no-send` 验证，无 push 行，符合 #28/#29 口径）；DB posts 2767 / comments 22302 / analyses 1181 / warnings 1066（补跑 ingest 在爬取结束才落库，暂不变）。⑤ 5 计划任务全 Ready。⑥ xhs 会话 11:20:28 扫码（~08-28 11:20 有效）；评论端点 461 冷却 ~16:00 结束，补跑 16:25 起、xhs 评论抓取本次应恢复（完成后看补跑日志有无 xhs 461）。⑦ 清理：删工作区根遗留临时文件 `_tmp_check3.py`（上次巡检 17:14 创建，用完即删惯例）。**后续自动**：补跑预计 ~19:00–20:00 完成出 16 点批次简报+邮件（**若中途崩：锁残留 8h 挡 22:00，22:00 前须查锁、stale 则删**）→ 20:30 晚报 = 事件维度新格式首个生产运行（无锁、不受补跑影响）→ 22:00 inc-22（themes.yaml 已修复解锁）→ 08-28 03:00 首个定时全量。
 **17:30 复核（本巡检后 8 分钟，用户再次触发）**：weibo 段完成（search_contents 2.62MB / search_comments 3.8MB，17:26:35/17:27:51 末次写入）；**xhs 段 17:28 启动**（新 python 21368/42508 @17:28:24）——search_contents 0.12MB（17:29:19）+ search_comments 0.02MB（17:30:01）双端点正常写入、**暂未出现 461 = 评论端点恢复的初步实证**；dy 段未开始；锁/进程正常，日志仍 58 字节（管道缓冲预期）。
>
> **2026-08-27 21:50 晚报质量修复（用户 4 问：属地误标/排序/续跑）**：① 负面预警改按热度降序 + 滤 0/1 热度噪音（`report.py` `WARN_MIN_HEAT=2`）；②③ LLM 摘要不得据关键词杜撰「太原」（`analyze.py` prompt 铁律 + 关键词标注「仅搜索词」）；④ 非属地帖不进入热点 TOP5/负面预警——`report.py` 新增 `_is_shudi()`（正文命中属地词）过滤 + `crawl_common.post_text→post_content` + `crawl_full` 新增正文属地 keep_filter（入库层剪掉，存量靠报告层兜底）；⑤ 上下文超限续跑——本地 vLLM `--max-model-len 65536`（64K 非 128K，已对齐 `llm_client.py` 常量）+ `llm.py` 400 上下文错误自动截断重试；本任务挂 goal 追踪、进度落盘 RESUME/运维笔记#30。**重出晚报已验证**：`reports/2026-08-27-舆情晚报.md`（--no-send，未发邮件；甲醛白菜/交通事故/宁宁 3 帖已消失，负面预警按热度 6 帖 + 暴雨事件，TOP5 全属地）。详见运维笔记 #30。
>
> **2026-08-27 22:15 晚报结构再调（用户确认口径）**：① 负面预警**只收负面事件**——「暴雨防汛预警」情感=中性/关切，从负面预警移除（`neg_events` 去掉 `risk==高` 兜底，仅 负面/争议）；② 负面预警**全事件维度**——未归组负面帖渲染为「单帖事件」（`_single_event`），不再平铺帖表；③ 热点事件 **TOP5→TOP20**，每条（多帖事件或单帖）均按「事件1」详情块展示（`_event_block`）；④ 弱信号属地词 `_SHUDI_WEAK={双塔,龙城}`——只命中这类词的帖子不判属地（足球「双塔」误报已剔除）。已验证：负面预警 6 个单帖事件全负面、TOP20 全属地（含晋祠/迎泽公园/太原北站夜景等）。详见运维笔记 #31。
>
> **2026-08-27 22:34 综合热度（互动+报道加权）**：用户问「热度怎么算」「报道多算不算热度」，改为 `综合热度 = (点赞+评论+转发) + (事件帖数-1)×50`（`REPORT_WEIGHT` 可调）。暴雨防汛预警（8 帖，互动 0）→ 综合 350 进 TOP20 #8；火箭（15 帖）→ 735 #6；单帖榜不变。报告头已注明公式。详见运维笔记 #32。
>
> **【已执行】2026-08-27 23:1x 风控降频（用户确认三项决策，详见运维笔记#33）**：用户问「当前爬取频率/时长是否易触发风控、是否降频」→ 评估 = 会且当天已实证（05:10 全量 xhs 461 崩、18:51 xhs 搜索再 461、22:50 weibo 评论端点 blocked 连续；原设计 ~1350 次搜索/天 + 当天 3 轮全量级）。已落地：① **杀掉 inc-16 补跑**（6.8h 卡 T3 微博段，进程树全杀+删锁，避免 03:00 全量撞车；T1/T2 已入库的 647+415 帖保留，微博 JSONL 留盘可 --ingest-only 抢救）；② **修 run_daily.ps1 丢失 BOM 的真 Bug**（PS5.1 按 GBK 解码把中文注释与 `$ws=` 合并 → 20:30 events.py --window-start 空值失败；已重存 UTF-8 带 BOM，**此后每天 20:30 查 daily_*.log 有无该错误**）；③ `themes.yaml` T3 platforms 置空（只在全量跑）+ heat_min 1000→2000 + max_comments 10→5；④ **禁用 ai-sentiment-inc-10**（上午是 xhs 461 高发时段，且与 03:00 全量间隔过密），保留 16/22 增量。降频后 ~580 次/天、3 采集窗口。

> **【已执行】2026-08-28 第二轮降频（用户确认）：增量 3 批 → 15:00 单批**：`WINDOW_HOURS` 加 `"15": 12`（窗口 = [今日03:00, 今日15:00)，恰好接在 03:00 全量之后，不重叠）；`crawl_incremental.py --batch` 选项 `[10,16,22]` → `[15,10,16,22]`（15 为当前启用，10/16/22 保留兼容）；新建 `run_inc_15.ps1`（UTF-8 BOM）；注册 `ai-sentiment-inc-15`（15:00，Ready）+ **禁用 inc-16 / inc-22**（State=Disabled）；`setup_scheduled_tasks.ps1` 改为仅 full + inc-15 两个活跃注册（16/22 段整体注释，重跑不会复活）。**任务现状：full(03:00) / inc-15(15:00) / evening(20:30) 三个活跃；inc-10/16/22 全禁用。** 负载 ≈ 03:00 全量 318 + 15:00 增量 ~132 ≈ **~450 次/天**、2 个采集窗口。窗口含义：15:00 增量不搜属地词（只搜主题词 44 词×3 平台 + 属地/热度剪枝），属地词（含 太原/太原市，109 词表）只在 03:00 全量搜索。

> **【待办】2026-08-27 22:4x 新问题：爬虫登录验证 + 账号安全（建议新会话执行）**：用户提出 ① 现在登录要每天扫码（尤其 xhs 会话 ~24-25h 寿命、过期需重扫），问能否改「账号密码登录」实现免扫码、更高自动化；② 用私人账号爬微博/抖音/小红书会被封吗、有无对策。**方向**：当前爬取用 MediaCrawler（`vendor/MediaCrawler`），登录态靠浏览器 profile 持久化 + 定期人工扫码（xhs 尤甚）；已遇到 461 CAPTCHA 风控（可只打评论端点、冷却 ≥2-4h）；RESUME 关键提醒已写「务必用小号、控制频率」。新会话路径：读本条目 + `docs/运维笔记.md`（#25 xhs 登录过期、#26 461 风控、#27 巡检、#33 降频）+ `vendor/MediaCrawler` 登录相关代码（`crawl_common.py` 登录态校验、各平台 login/扫码流程）→ web 调研三平台登录自动化与封禁策略 → 出方案（可能的选项：账号密码登录可行性/风险、cookie 持久化+定时保活、小号+控频+代理、账号分级、失败降级等），是否写代码另议。

> **2026-08-28 06:1x 积压清零 + 30 分钟情感分析补跑任务（用户三项建议落地，详见运维笔记 #36）**：① **analyze.py 重写**（三模式 new/backlog/window、失败台账 `analyze_failures`、并发 workers、轮内 JSON 重试、`logs/.analyze.lock` 独占锁 TTL 6h）；批次流只分析新爬帖（`crawl_full/crawl_incremental` → `--mode new --window-hours 6 --limit 0 --max-run 500`），20:30 晚报用 `--mode window`。② **存量积压（2619 帖 / 31% 覆盖）05:11 用户手动补跑 → 05:47:50 全部分析完**（analyzed=2616 failed=3）；05:59 新 30 分钟任务首轮接住这 3 条失败帖并全部成功（新代码重试生效）。③ **新注册 `ai-sentiment-backlog`**（每 30 分钟、`run_backlog.ps1` → `--mode backlog --max-run 400 --workers 6`、`MultipleInstances=IgnoreNew`、限时 1h、滚动日志 `logs/backlog_digest.log` >5MB 转 .old）；PS 5.1 触发器教训：Daily 参数集无重复参数 → `New-CimInstance -ClassName MSFT_TaskRepetitionPattern -Namespace Root/Microsoft/Windows/TaskScheduler -Property @{Interval='PT30M'} -ClientOnly`（漏 -Namespace → 0x80041010 无效类；参数是 -ClassName 非 -CimClassName），schtasks 验证 Repeat Every 30 min / Until None / Stop If Still Running Disabled。④ **08-28 03:00 首个定时全量进行中**（03:00 起 3h+，wb qrcode 段）。⑤ DB（06:0x）：posts 3829 / analyses 3800 / **pending 29（全 dy = 03:00 全量新入库，06:30 轮次接住）** / analyze_failures 0 / 隔离 0。⑥ **工具教训**：edit 工具会剥掉 .ps1 的 BOM（每次编辑后必查首 3 字节 239,187,191，缺则 `Set-Content -Encoding utf8` 重加）；`.venv\Scripts\python.exe` 派生 uv-python 子进程 = 正常 shim 重执行，不是重复进程（勿误杀）。
>
> **【已执行】2026-08-28 11:4x 抖音换号 + 批次A 四项落地（用户要求换 dy/xhs 账号；dy 已换完，xhs 待风控冷却）**：
> ① **抖音账号已换**——旧 profile 改名 `dy_user_data_dir_old_20260828_103213`，新 profile `dy_user_data_dir` 于 11:46:26 用户扫码成功（MediaCrawler `main.py --platform dy --lt qrcode`，**平台标志是 `dy` 不是 `douyin`**）；验证 = 搜「太原」出 28 条真实 aweme（非空 aweme_list、无风控拦截），`collect_social.py --ingest-only --platforms dy` 入库 **11 新帖 + 150 新评论**（按 ID 去重）。
> ② **批次A 四项全部完成**：A1 `crawl_incremental.py` `--themes` 过滤改按 `id`/`theme_id`/`name` 三键匹配（原只匹配 id 类键，themes.yaml 实际键是 `name`，导致过滤永远空）；A2 `crawl_common.build_batch_brief` 新增 `_pf_risk_marker()`（内联扫描 `logs/{pf}_crawl.log` 末段 `===== crawl {pf} =====` 后的风险标记 `_BRIEF_RISK_MARKERS=("461","blocked","captcha","登录已过期","datafetcherror")`），rc 行命中时显示 `⚠️ 风控/登录标记：{marker}（退出码 N）`——因循环导入约束（collect_social 反向 import crawl_common，crawl_common 不能 import collect_social），故内联而非复用 `last_risk_marker`；A3 删陈旧 `logs/.crawl.lock`（03:00 跑 pid=51696、无心跳、08:53 死、7.58h 陈旧）；A4 `health_check.py` 新增 xhs 会话过期告警——`_xhs_profile_age_h()` 读 `xhs_user_data_dir` mtime（≈最近一次有效扫码时间），`_xhs_session_expiring()` 在 >23h（已过期）或 >21h（2h 内将过期）时返回告警串，接入 `run()` alerts（`XHS_SESSION_LIFE_H=23.0`/`XHS_EXPIRE_MARGIN_H=2.0`）。
> ③ **xhs 账号待换（风控冷却后）**——当前 `xhs_user_data_dir` mtime 08-27 18:51:09，会话寿命 ~24h → **预计 08-28 18:51 过期**；且当前处于 **CAPTCHA 216 风控**（比 461 更重，client.py L158 只匹配 471/461 不匹配 216，但 216 以 DataFetchError 表面化，`_RISK_MARKERS` 的 `datafetcherror` 可捕获）。换号步骤与 dy 相同：等 461/216 风控冷却 1–2h → 改名 `xhs_user_data_dir` → `xhs_user_data_dir_old_{ts}` → `main.py --platform xhs --lt qrcode` 用户扫新号 QR → 搜词验证。
> ④ **08-28 03:00 全量不完整**：wb 段 03:00→08:53 跑死后死（部分入库）、xhs/dy 段该次未跑、**无简报发出**；11:46 手动 dy 爬取部分补了缺口（11 帖/150 评论已入库）。
> ⑤ **15:00 inc-15 预期**：wb/dy 换号后应正常、xhs 仍被 216 风控/临近过期（简报 rc 行将带 `⚠️ 风控/登录标记`）。
> **批次B（A 之后做）**：xhs ping_search 保活 + 定时保活任务 + 修 subprocess timeout kill-parent bug（用户四方向之 (b) cookie 持久化+保活为主修）。
>
> **2026-08-25：恢复清单全部完成 ✅。** 系统进入日常运行态：每日 07:00 TrendRadar 晨报 + 20:30 计划任务自动跑「采集→分析→聚类→晚报推送」，无需人工干预（偶发滑块验证码除外）。
> 下次「继续执行」时：先读本文件，再确认 ① 今晨 07:00 晨报是否正常（`docker logs trendradar --since 3h`）② 昨晚 20:30 计划任务是否跑完（查 `logs/*_crawl.log` + `reports/` 最新文件 + 邮件是否收到），异常则按运维笔记排查。
>
> **2026-08-25 18:40 每日巡检**：① 07:00 晨报窗口复核正常（255 条 0 命中 → 跳过推送，预期）；② 发现并修复计划任务动作参数损坏的致命 bug（运维笔记#20）；③ run_daily.ps1 补聚类步骤 + analyze `--limit 500`（运维笔记#21）。**今晚 20:30 首次自动运行**：跑完后查 `logs/daily_2026-08-25_2030.log` + `reports/2026-08-25-舆情晚报.md` 是否更新 + 邮件（今日 15:25 已手动推过一次 08-25 晚报，今晚是第二次、内容更全，属正常）。
>
> **2026-08-25 20:16 首跑前巡检（全绿）**：① TrendRadar 容器 Up 22h，14h 日志无 error/Traceback；② 07:00 晨报窗口复核正常（07-00/07-29 两次运行均「采集,推送」，255 条 0 命中 → 跳过推送，预期）；③ `ai-sentiment-evening` schtasks /XML 复核动作参数完好（`powershell.exe -NoProfile -ExecutionPolicy Bypass -File E:\workspace\ai-sentiment\run_daily.ps1`，每日 20:30 触发）；④ vLLM 运行中（Qwen3.8-27B-NVFP4）。20:30 首次自动运行前置条件齐备；完成后查 `logs/daily_2026-08-25_2030.log`（尾部 `=== 结束 ===` 标记）+ `reports/2026-08-25-舆情晚报.md` 更新 + 邮件。
>
> **2026-08-25 23:11 关键词扩展落地（经用户确认，方案=批量+7词并提高单量上限）**：① `base_config.py` KEYWORDS 7→14 词（新增 太原企业/教育/医疗/建设/供暖/就业/房价）+ `CRAWLER_MAX_NOTES_COUNT` 10→20（下次采集自动读取，无需重启）；② `frequency_words.txt` 民生组+建设/施工/工地（供暖/教育/医疗/就业/房价本组原已有）、经济组+企业/用工/裁员/倒闭/破产/产业园，`docker compose restart` 成功、config 加载无报错；③ `topics.yaml` 民生+建设/施工、经济+企业/用工/裁员/产业园。新配置 **08-26 20:30 首次生效**：届时查 `run_log` 新词命中数 + `logs/*_crawl.log` failures。
>
> **2026-08-25 23:55 首次自动运行结果 + 编码修复**：① `ai-sentiment-evening` 首跑成功：20:30:01 启动，采集 wb 40 / xhs 35 / dy 23 帖 + 885 评论（0 失败、无滑块），analyze 98/98 failed=0，events 7 天窗口 51 帖 → 2 事件（太原旅游公路推广/山西铁头团伙被抓，21:18:53 落盘），report 21:19:04 生成（315 帖/2911 评论，当日累计口径）+ 邮件送达，结束 21:19:06（约 49 分钟）。② 发现并修复两个编码 bug（运维笔记#23）：`events.py` emoji print 在计划任务 GBK 控制台崩溃（文件写在 print 前，数据无损）→ 去 emoji + 模块头部 `errors="replace"` 守卫（已实测不崩）；`run_daily.ps1` 无 BOM → PS 5.1 把中文字面量按 GBK 解析、日志标记乱码（`缁撴潫`）→ 已重存为 UTF-8 **带 BOM**（内容未动）。从此 `logs/daily_*.log` 的 `=== 结束 ===` 标记正常，监控可直接匹配。③ TrendRadar 21:00–21:59 晚报窗口正常（21:27 首次推送 0 命中 → 跳过，21:57 二次跳过，均预期）。④ 明日 08-26 20:30 首跑即 14 词新配置（见 23:11 条目），巡检口径：`logs/daily_2026-08-26_2030.log` 尾部 `=== 结束 ===` + `reports/2026-08-26-舆情晚报.md` + 邮件 + `run_log` 新词命中。
>
> **2026-08-26 08:53 晨跑（新窗口口径首验）+ xhs 登录过期**：① 06:40 手动晨跑 08:08 完成：采集 wb 242 / xhs 3 / dy 179 帖 + 2560 评论（424 帖，14 词 × 单量 20 新配置生效验证）；**xhs 失败=登录已过期**（`DataFetchError: 登录已过期`，08-25 12:54 扫码会话隔夜失效，笔记搜索部分完成后评论抓取崩溃；详见运维笔记#25，需用户重新扫码）。② analyze 422/422 failed=0（2 条抖音空帖无内容无时间戳，不分析，报告头部注释排除）。③ report `--no-send` 生成 `reports/2026-08-26-舆情晚报.md`：**新窗口口径首份报告验证通过**——头部「统计窗口：发布时间 2026-08-25 00:00 ~ 2026-08-26 08:53」，窗口内 130 帖（wb 114 / dy 16）/ 213 评论 / 130 分析（pos 72 / neg 21 / neu 37），负面预警与 TOP5 每行「发布时间」列且全部落窗内，3 月/7 月常青旧帖消失。④ 待用户决策：是否立即扫码重登 xhs（重采 xhs 后重出报告），否则等今晚 20:30 定时任务（**新窗口口径首次自动推送**）；今晨报告是否邮件发送由用户定。
>
> **2026-08-26 09:35 xhs 重登 + 两处 vendor 修复 + 461 风控分轮补采（用户已确认：现在扫码、重出报告后发邮件）**：① 07:44 stale-True 根因确诊（pong=selfinfo 宽松为 True、search 严格拒绝）→ 改走 `xhs_user_data_dir` 改名（备份 `xhs_user_data_dir_stale_20260826`）+ 新 profile QR 流程，**09:11:49 用户 47s 扫码成功**、会话持久化。② 登录后首次重采（09:11 跑）崩溃于 `extract_note_detail_from_html` JSONDecodeError——**贪婪正则 `({.*})</script>` 越过状态 JSON 边界**（页面尾部新增脚本块）；已修 `xhs/extractor.py` 改非贪婪 `({.*?})` + `xhs/core.py get_note_detail_async_task` 补 `RetryError` 单帖跳过守卫（py_compile 通过，详见运维笔记#26）。③ 09:14 重跑：pong True 免扫码、正则修复生效（0 JSONDecodeError），前 5 词（民生/经济/事故/维权/曝光）完成、**新增 18 帖 / 235 评论入库**（窗口内仅 3 帖全属「太原事故」，其余 15 为相关度排序带出的历史旧帖），第 6 词「太原美食」搜索 API 触发 **HTTP 461 CAPTCHA**（新会话 2 小时内第 3 次运行，风控）→ 崩。④ **第二轮补采已排程**（后台 job pwsh-38）：~09:51 冷却后仅跑剩余 9 词（`base_config.KEYWORDS` 临时 9 词，`base_config.py.full14` 为 14 词备份、跑完自动恢复）；ingest 自动去重。⑤ 待补采完成后：`analyze.py --limit 500` → **重新生成报告**（窗口 08-25 00:00 ~ 跑时，含 xhs）→ **邮件发 jinyapp@163.com**（用户已确认发送重生成版）。

1. ✅ 读本文件 + `docs/运维笔记.md`
2. ✅ 小红书采集完成（123 帖 + 1149 评论，登录态已持久化）
3. ✅ 抖音采集完成（94 帖 + 877 评论，登录态已持久化）
4. ✅ 三平台全链路完成：analyze 326/326 → events 3 事件 → 晚报 `reports/2026-08-25-舆情晚报.md` 已推送
5. ✅ 08-25 07:28 晨报窗口检查完成（0 命中 → 跳过推送，预期）
6. ✅ `docs/方案-舆情监测简报系统.md` 状态表已更新至 08-25

## 常用命令速查

```powershell
# TrendRadar 容器
docker ps --filter name=trendradar
docker logs trendradar --since 30m
cd E:\workspace\ai-sentiment\vendor\TrendRadar\docker; docker compose up -d

# 流水线（务必用项目 venv）
cd E:\workspace\ai-sentiment
.venv\Scripts\python.exe pipeline\collect_social.py [--platforms wb] [--ingest-only]   # 采集或仅入库（不取锁、幂等）
.venv\Scripts\python.exe pipeline\analyze.py --mode new|backlog|window [--window-start "YYYY-MM-DD HH:MM:SS"] [--window-hours 6] [--limit 0] [--max-run 500] [--workers 6]
.venv\Scripts\python.exe pipeline\analyze.py --show-failed    # 查被隔离帖（JSON 连续 3 败，台账 analyze_failures）
.venv\Scripts\python.exe pipeline\events.py [--days 7] [--limit 300] [--window-start "YYYY-MM-DD HH:MM:SS"]
.venv\Scripts\python.exe pipeline\report.py [--date 2026-08-24]
.venv\Scripts\python.exe pipeline\notify.py --test
.venv\Scripts\python.exe pipeline\status.py [--json]   # 实时状态快照（在跑什么/三平台新鲜度/风控冷却/积压/最近run_log），GUI 实时面板的数据源，见运维笔记#43

# 双层入口（自取互斥锁 logs\.crawl.lock，TTL=mtime 8h；计划任务已跑时勿手动重跑）
.venv\Scripts\python.exe crawl_full.py
.venv\Scripts\python.exe crawl_incremental.py --batch 15    # 当前启用；10/16/22 已禁用

# 计划任务巡检
Get-ScheduledTask | Where-Object {$_.TaskName -like 'ai-sentiment*'} | Select TaskName,State,NextRunTime
schtasks /Query /TN ai-sentiment-inc-15 /XML                # 注册/改动后必做：动作参数逐字节验证

# vLLM（WSL Ubuntu-22.04 systemd，冷启动 2–5 分钟）
Invoke-RestMethod http://localhost:8000/v1/models
wsl.exe -d Ubuntu-22.04 -u root -- systemctl start vllm
```

## 关键提醒（细节见运维笔记，08-27 起重点 #27，08-28 #37/#38/#40，08-29 #41，08-30 #44，08-31 #45）

- `pipeline/llm.py` 用 **requests** 调 vLLM，**不要**换回 openai SDK（httpx2 经 WSL2 中继会 502）
- LLM 请求必须带 `chat_template_kwargs.enable_thinking=false`
- **Token 优化**：采集日志已重定向到 `logs/{platform}_crawl.log`（不进会话）；analyze.py 每 10 帖打印一次进度；report.py 只打印路径不打印全文
- **llm_client.py**：智能上下文管理（自动压缩/map-reduce/重试），`from llm_client import smart_chat` 即可用
- 全国热榜命中「太原」少属正常；太原本地内容主力靠社媒关键词采集
- 凭据文件已入 `.gitignore`；社媒采集务必用小号、控制频率
- Hindsight 云端记忆当前 401 不可用，知识沉淀一律写 `docs/`
- **双层爬取（08-27/28 两轮降频后）**：03:00 全量 + **15:00 增量**（inc-10/16/22 已禁用；各出批次简报+邮件），20:30 纯晚报（不采集）；入口取互斥锁 `logs\.crawl.lock`（**TTL = 文件 mtime 8h + 60s 心跳续期**（内容含 `last_hb=`），stale 自动覆盖、fresh exit 3；**爬取段完成即 release，analyze/简报不占锁**——08-28 P0-3，见运维笔记#37），`--ingest-only` 不取锁；`themes.yaml` T3 只在全量跑、heat_min=2000、单帖评论≤5；增量批窗口 `"15": 12h`（[今日03:00, 15:00)）
- **xhs**：会话寿命 ~24–25h；**08-31 起优先用 cookie 登录**（`config/xhs_cookies.txt` 填 `web_session`，`scripts\xhs_check_cookie.py` 验证，见运维笔记#47），cookie 失效才回落扫码；461 CAPTCHA 是风控（**可只打评论端点**，search/detail 不受影响），触发后冷却 ≥2–4h 且只补未完成词，勿短时多次运行
- **JSONL**：`data\social_raw\{xhs,weibo,douyin}\jsonl\*_{日期}.jsonl`，ingest **不删除/不轮转**，重跑 `--ingest-only` 幂等安全；进程崩于 ingest 前时用它抢救入库
- **DB**：posts 表主键列是 `id`（`平台:note_id` 复合，如 `xhs:68c5362a...`），**不是 `note_id`**；SQLite `datetime('now')` 是 UTC，窗口统计一律用 localtime
- **pwsh 5.1**：.ps1 一律 UTF-8 带 BOM；`python -c` 含 SQL `*`/多行会被参数绑定截断 → 写临时 .py 再跑（用完即删）；**edit 工具会剥掉 .ps1 的 BOM**（每次编辑后必查首 3 字节 239,187,191，缺则 `Set-Content -Encoding utf8 -NoNewline` 重加）；永久 30 分钟重复触发 = `New-ScheduledTaskTrigger -Daily -At 00:00` + `$trigger.Repetition = New-CimInstance -ClassName MSFT_TaskRepetitionPattern -Namespace Root/Microsoft/Windows/TaskScheduler -Property @{Interval='PT30M'} -ClientOnly`（Daily 参数集无 -Repetition* 参数）
- **analyze.py（08-28 重写）**：独占锁 `logs/.analyze.lock` TTL 6h（仅 backlog 模式取锁：stale 覆盖、fresh exit 3）；失败台账 `analyze_failures`（JSON 连续 3 败→隔离，`--show-failed` 查、`--retry-failed` 重放）；并发重复分析安全（`post_id` 主键 + `INSERT OR REPLACE`）；批次流只分析新爬帖（`--mode new --window-hours 6`）、20:30 用 `--mode window`（published_at 窗口）、积压由 `ai-sentiment-backlog` 30 分钟任务兜底（`logs/backlog_digest.log`）
- **health_check.py（08-28 待做事项 #4，运维笔记#40；08-31 去重 A+B 优化 #45）**：每 30 分钟（`ai-sentiment-health` 计划任务）；`--quiet --send` 走 `notify.py` 163 SMTP；**去重 = 稳定指纹 `_fingerprint()`（动态数值抹平）+ 按类别窗口（xhs 会话/登录 12h、常规 3h）**（state 表 `health_last_alerts` 指纹→首次发现 ts，窗口内不重发）+ 恢复通知（`__RECOVERY__`，3h 窗口内不重发，指纹清空便于复发立即重发）；`--reset-dedup` 手动清去重窗口；检项：积压/锁/vLLM/三平台采集新鲜度/xhs 会话/run_log 尾部（批次失败 `failures=wb,xhs` + 近 14h 无 push/brief → 邮件推送停摆）；锁带心跳续期（正常在跑）仅摘要展示、不落告警（2026-08-28 P0-3）
- **实时状态（08-28，运维笔记#43）**：`pipeline/status.py` 是项目级文件，任何会话都能跑 `python pipeline/status.py`（人类可读）或 `--json`（喂 GUI 面板）；GUI 的 dsh-ui 实时面板**绑定当前会话**，换新会话需 agent 重跑 status.py 重渲染（对用户说「看实时状态/刷新面板」即此）
- **结构优化（2026-08-29，已落地）**：① 词库**运行时真源** = `config/word_libs/` 5 个 txt（`keyword_utils.py` 解析，勿删/改名）；过时设计稿与未接线 `keyword_library.json` 归档 `docs/archive/`（详见该目录 README.md）；② 健康任务注册脚本移到 `scripts\_register_health.py`（已纳入 git）；③ vendor 补 `.gitmodules`（MediaCrawler=NanmiCoder/MediaCrawler、TrendRadar=sansan0/TrendRadar，pin 即各自上游 HEAD），换机后 `git submodule update --init --recursive` 恢复

> **2026-08-31 xhs 会话过期→重登 + 健康告警去重 A+B 优化（详见运维笔记#45）**：① xhs 会话 08-29 16:58 起 pong=False（08-29/30/31 多次 120s 扫码超时，断供 3 天）；08-31 10:01 `collect_social.py --platforms xhs --keywords 太原`（须用项目 venv `.venv\Scripts\python.exe`）冒烟 **pong=True、搜索「太原」真实数据、无 461/216** → 登录态恢复，下次到期约 09-01 10:00。② 用户反馈"告警每 3 小时一封垃圾邮件"根因 = `health_check.py` 去重指纹含动态数值（`最近扫码 {age:.0f}h 前` 每小时变、批次失败 `{TS}` 每次变）→ 3h 去重窗口失效。已修：A `_fingerprint()` 稳定指纹（动态值抹平为占位符）+ B `XHS_ALERT_DEDUP_HOURS=12.0`（xhs 会话/登录类长窗口，常规仍 3h）；`py_compile` + `scripts/verify_health_dedup.py` ALL PASS。效果：xhs 单独断供 ≈ **2–4 封/天**（修复前 ~24 封/天）。

> **2026-08-31 多渠道自适应推送（详见运维笔记#46）**：用户反馈邮件手机看不友好、未来要走微信 → 实现"内容一次建模、渲染按渠道适配"：新增 `pipeline/render.py`（`md_to_email_html` 响应式单列邮件 + `md_to_wecom` 企业微信 markdown，微信不支持表格→转列表）；`notify.send_email` 改 `multipart/alternative`（纯文本+HTML 双 part）；新增企业微信群机器人 `send_wecom` 并接入 `send_report` 汇总入口（email/feishu/wecom 三渠互不阻断）。配置在 `config/push.yaml`（gitignored）wecom 段，填 webhook 后 `python pipeline/notify.py --test` 验证。预览：`python pipeline/render.py --md reports/xxx.md --out preview.html`。

> **2026-08-31 xhs 免每日扫码 · 方案 A cookie 登录（详见运维笔记#47）**：调研确认 xhs 会话过期 = 服务端对 `web_session` cookie 的 TTL（~24–25h），**ping 保活无效**。落地方案 A：`config/xhs_cookies.txt`（gitignored）填 `web_session` 后，`collect_social._build_cmd` 自动改用 `--lt cookie --cookies`（未填回落 qrcode），覆盖 03:00 全量/15:00 增量/热帖刷新全部路径；新增 `scripts/xhs_check_cookie.py` 一键验证。刷新 = 从自己 Chrome 复制 cookie（比扫码省事，真实浏览器会话可能更长）。

> **2026-08-31 xhs 免每日扫码 · 方案 B CDP 连真实 Chrome（详见运维笔记#48，用户确认「做B方案」）**：目标免每天扫码 + 会话寿命长。落地：`config/cdp.yaml`（enabled=true）+ `scripts/ensure_chrome_cdp.ps1`（专用 profile 启动 Chrome `--remote-debugging-port=9222`，**UTF-8 带 BOM**）+ 计划任务 **`ai-sentiment-chrome-cdp`**（登录时+每 15 分钟保活）→ Chrome 常开；MediaCrawler base_config CDP 开关改 env 可覆盖、`cdp_browser.cleanup()` patch（connect-existing **不关用户真实 Chrome**）；`collect_social` 读 cdp.yaml 注入 env（`--no-cdp` 回落）+ `scripts/cdp_check.py` 一键验证 + `health_check` CDP 存活告警（CDP 态抑制旧 xhs mtime 告警）。**原因：Chrome 136+ 禁止默认 user-data-dir 开远程调试，必须专用 profile。** 待办：① 首次在专用 Chrome 窗口登录三平台（小号）一次；② 观察 CDP 态 xhs 会话实际寿命；③ IP 代理（等用户提供）。
