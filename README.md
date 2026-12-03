# 太原舆情监测系统

按「太原」相关词与同城热搜采集微博 / 抖音 / 小红书 / 今日头条的内容，过滤出太原本地帖，用本地大模型判情感与事件，产出**批次简报、舆情晚报、周复盘**三类报告，邮件推送并同步网页。

- 全本地运行：模型（`localhost:8000/v1`）+ SQLite + 报告，无外部 API
- 无人值守：Windows 计划任务驱动，健康检查每 30 分钟自检并告警

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/全链路逻辑梳理.md`](docs/全链路逻辑梳理.md) | **权威链路说明**：九段链路、窗口拼接、口径字典、配置真源、降级矩阵、已知缺口 |
| [`docs/系统功能梳理.md`](docs/系统功能梳理.md) | 功能清单：20 项能力、采集通道、分析链、报告与推送、运维 |
| [`docs/词库真源.md`](docs/词库真源.md) | 词库唯一真源、派生链、改词纪律与当前规模 |
| [`docs/事件聚合功能说明.md`](docs/事件聚合功能说明.md) | 多帖事件归并（`events.py`）的规则与降级 |
| [`docs/方案-手机流量专用出口.md`](docs/方案-手机流量专用出口.md) | 批次出口自动切换到手机热点的租约模型 |
| [`RESUME.md`](RESUME.md) | 续作指南：模块状态、恢复清单、常用命令速查 |
| [`docs/运维笔记.md`](docs/运维笔记.md) | 按编号记录的故障复盘与改造过程（排同类问题先查它） |

## 目录

```
crawl_full.py            全量批入口（每日 00:00）
crawl_incremental.py     增量批入口（每日 18:00，--batch 18）
pipeline/                采集/入库/分析/应用层/事件/报告/推送/运维
pipeline/site_collect.py 官媒直采（7 家官媒网站，每 2 小时）
config/                  词库真源、平台开关、官媒信源（sites.yaml）、风控策略、预警规则、推送配置
data/                    SQLite 主库、原始 jsonl、热榜快照、events.json
reports/                 四类报告产物
web/                     网页入口与每日数据文件
scripts/                 词库同步、出口切换、CDP 保活等工具
vendor/                  MediaCrawler（采集）与 TrendRadar（热榜）
logs/                    批次日志、体检日志、锁与状态文件
docs/                    全部文档
```

## 快速开始

```bash
# 环境
.venv/Scripts/python.exe -m pip install -r requirements.txt

# 体检（不发送告警）
.venv/Scripts/python.exe pipeline/health_check.py

# 当前状态总览
.venv/Scripts/python.exe pipeline/status.py

# 手工跑一批（不推送）
.venv/Scripts/python.exe crawl_full.py --no-send
.venv/Scripts/python.exe crawl_incremental.py --batch 18 --no-send

# 只出晚报（不采集）
.venv/Scripts/python.exe pipeline/report.py

# 词库：改 config/word_sources.yaml 后
.venv/Scripts/python.exe scripts/sync_word_sources.py apply
```

## 官媒直采（2026-11-06）

社媒之外单独采本地官媒网站，入库 `posts`（`platform='site'`，`source_id` + `source_class` 区分信源与渠道大类），
报告仍综合出；将来「央媒看太原」等模块按 `source_class='官媒' ∧ tier='央媒'` 过滤即可。

```bash
.venv/Scripts/python.exe pipeline/site_collect.py --dry-run   # 看解析结果
.venv/Scripts/python.exe pipeline/site_collect.py             # 入库（幂等）
.venv/Scripts/python.exe pipeline/site_collect.py --sources tynews --hours 72
```

- 信源清单：`config/sites.yaml`，官媒 7 家按三层分档：
  - 市媒：太原新闻网 `tynews`、太原广电网 `sxtygdy`
  - 央媒：央广网·山西 `cnrsx`、新华网·山西 `xhsx`、人民网·山西 `rmx`、中新网·山西 `zwsx`
  - 省媒：山西新闻网 `sxrb`（山西日报社官网，《山西日报》《山西晚报》主渠道）
- **稿件级档位 `posts.source_tier`**：山西新闻网一站聚合省报系与各市党报，
  开 `tier_by_media` 后按详情页「来源」再分档——《山西日报》《山西晚报》→ 省媒、
  《太原日报》《长治日报》等 → 市媒、人民日报/新华社 → 央媒；其余信源整站一个档
- **央媒看太原**：报告第四节与页面第 04 节单列央媒涉太原稿件。央媒省级页面
  电头是「新华网太原X月X日电」（仅发稿地），采集层 `strip_dateline` 已剥离后再判属地，
  晋城/运城稿不会被误计；「转XX」标注央媒转载市媒稿（首发并非央媒），
  同名别名（中新网山西=中国新闻网、人民网山西=人民网－山西频道）不会误标转载
- **日期级兜底**：人民网/中新网/山西新闻网列表只给日期（按 00:00 入库），
  窗口判定按「同日全收」，详情页把时间修正到分钟；`raw_json.time_est` 标记估算时间
- 加站点 = 配置加一行 + `site_collect.py` 的 `PARSERS` 加一个解析函数
- 属地口径走 `is_shudi_text`（太原新闻网会转载全国稿，不能整站标属地）
- 每 2 小时的计划任务 `ai-sentiment-site`（**2026-12-03 已注册并验证**）：
  此前因未注册，11-06 至 12-03 官媒直采停摆 27 天，期间报告第四节照常输出
  「央媒涉晋稿 0 条」。重新注册需提权（普通会话 `Register-ScheduledTask` 会「拒绝访问」，
  用 `Start-Process pwsh -Verb RunAs` 走 UAC）：

```powershell
$root='E:\workspace\ai-sentiment'
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "`"$root\scripts\run_hidden.vbs`" `"$root\run_site_collect.ps1`""
$trigger = New-ScheduledTaskTrigger -Daily -At 08:00
$trigger.Repetition = New-CimInstance -ClassName MSFT_TaskRepetitionPattern -Namespace Root/Microsoft/Windows/TaskScheduler -Property @{Interval='PT2H'; Duration='P1D'} -ClientOnly
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName 'ai-sentiment-site' -Action $action -Trigger $trigger -Settings $settings -Description '太原舆情 - 官媒网站直采（每2小时）' -Force
```

## 计划任务

| 时刻 | 任务 | 作用 |
|---|---|---|
| 00:00 | `ai-sentiment-full` | 全量批（覆盖前一日全天） |
| 18:00 | `ai-sentiment-inc-18` | 增量批（覆盖当日 0~18 点） |
| 20:30 | `ai-sentiment-evening` | 舆情晚报（纯报告） |
| 周一 09:00 | `ai-sentiment-weekly` | 周复盘 |
| 每 30 分钟 | `ai-sentiment-backlog` / `ai-sentiment-health` | 积压分析 / 健康检查 |
| 每 2 小时 | `ai-sentiment-wb-city-hot` | 同城热搜榜 |
| 每 2 小时 | `ai-sentiment-site` | 官媒直采（7 家官媒网站） |
| 每 15 / 5 分钟 | `ai-sentiment-chrome-cdp` / `ai-sentiment-egress-guard` | CDP 保活 / 出口回收 |

注册与修改：`setup_scheduled_tasks.ps1`（`.ps1` 必须 UTF-8 带 BOM）。
