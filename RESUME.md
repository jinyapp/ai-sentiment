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
| 周复盘 `weekly_review.py` | ✅ 周一 09:00 | 指标 + 词库建议，落盘后自动推送 |
| 积压分析 `analyze.py --mode backlog` | ✅ 每 30 分钟 | 全库未分析帖，`--max-run 400 --workers 6` |
| 健康检查 `health_check.py` | ✅ 每 30 分钟 | 12 项 + 告警去重（会话类 12h / 常规 3h）+ 恢复通知 |
| 同城热搜 `weibo_city_hot.py` | ✅ 每 2 小时 | 微博太原同城榜 + 抖音全国榜过滤 |
| TrendRadar 热榜 | ✅ 容器常驻 | 每 2h 奇数点采集，07:00 晨报 / 21:00 晚报推送 |
| CDP Chrome 保活 | ✅ 登录时 + 每 15 分钟 | 专用 profile 常开 9222 |
| 出口自动切换 | ✅ 批次内 | 批次切手机热点、结束归还；`egress-guard` 每 5 分钟兜底 |
| 采集平台 | ⚠️ 微博 / 抖音 / 头条启用，小红书停采 | `config/platforms.yaml` 的 `disabled: [xhs]` |
| 官媒直采 `site_collect.py` | ✅ 可手动跑（计划任务待注册） | 太原新闻网 + 太原广电网 + 央广网·山西 + 新华网·山西，`platform='site'`、`source_class='官媒'`；央媒 `tier='央媒'`，报告第四节/页面 04 节「央媒看太原」单列；信源表 `config/sites.yaml`，每 2 小时 |

**数据基线（2026-10-23）**：`posts` 14995 · `comments` 51409 · `analyses` 14882 · `warnings` 287；`analyses.is_local_issue` 有 3034 条 NULL（保守按属地保留）。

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
- xhs 停采中：会话寿命约 24h，恢复需 `config/xhs_cookies.txt` 填 `web_session`（`scripts/xhs_check_cookie.py` 验证）或扫码，然后从 `platforms.yaml` 的 `disabled` 删掉。
- jsonl 永不删除、不轮转，`--ingest-only` 重跑幂等，可用于抢救。

**数据**
- `posts` 主键是 `id`（`平台:note_id`），不是 `note_id`。
- SQLite `datetime('now')` 是 UTC，窗口统计一律按 `published_at`（本地时间字符串）。
- 单帖分析结果由 `post_id` 主键 + `INSERT OR REPLACE` 保证并发安全。

**词库**
- 改词只改 `config/word_sources.yaml` 再 `apply`；`themes.yaml`、`word_libs/*.txt`、`frequency_words.txt` 都是生成物。
- `check` 已并入健康检查，漂移会发告警。

**其它**
- 凭据文件均在 `.gitignore`；社媒采集用小号、控频。
- 官媒帖主键 `site:<source_id>:<url_md5>`，`platform='site'`；属地一律走 `is_shudi_text`
  （太原新闻网转载全国稿，不能整站标属地）。加信源只改 `config/sites.yaml` + 一个解析函数。
- 全国热榜命中「太原」偏少属正常，本地内容主力靠社媒关键词采集。
- vendor 两个子模块：`git submodule update --init --recursive` 恢复。
