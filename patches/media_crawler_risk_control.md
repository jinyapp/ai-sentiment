# MediaCrawler 补丁：风控控制面（env 注入 + 关键词熔断 + 评论兜底）（2026-09-02 B.1）

配套项目侧改动：`config/risk.yaml`（策略唯一真源）、`pipeline/risk_control.py`
（熔断器/节流/预算）、`pipeline/collect_social.py`（词表分片跑）、
`pipeline/comment_backfill.py`（评论补齐批）、运维笔记 #57。
本文件记录**厂商侧**的全部改动点位，上游升级后按本清单逐一复核。

改动清单（5 处修改 + 1 个新增文件）：

| # | 文件 | 性质 |
|---|---|---|
| 1 | `config/base_config.py` | 3 个配置项改为环境变量可覆盖 |
| 2 | `tools/risk_guard.py` | **本仓库新增文件**（连续失败熔断器） |
| 3 | `media_platform/weibo/core.py` | 关键词循环隔离 + 评论批兜底 + import |
| 4 | `media_platform/xhs/core.py` | 同上 + `get_comments` 补异常处理 |
| 5 | `media_platform/douyin/core.py` | 同上（评论批调用原本在 try 之外） |

---

## 1. `config/base_config.py`：三个开关改 env 可覆盖

沿用本项目既有范式（CDP 的 `MC_ENABLE_CDP_MODE`、`MC_WEIBO_SEARCH_TYPE`）：
`base_config` 在 import 时求值，故必须由**父进程在启动子进程前**设置环境变量
（`collect_social._mc_run_once` 用 `subprocess.run(env=...)` 注入）。

```python
MAX_CONCURRENCY_NUM = int(os.getenv("MC_MAX_CONCURRENCY_NUM", "1"))
ENABLE_GET_COMMENTS = os.getenv("MC_ENABLE_GET_COMMENTS", "1") == "1"
CRAWLER_MAX_SLEEP_SEC = int(os.getenv("MC_CRAWLER_MAX_SLEEP_SEC", "5"))
```

**为什么**：`CRAWLER_MAX_SLEEP_SEC` 是请求节流的真开关，但改一次要动厂商文件、
还会与项目侧配置漂移（本项目已出现 throttle 值散落两处）。现在节流只有
`config/risk.yaml` 一处，厂商侧退化为「读 env，否则用缺省」。

**兼容性**：`MC_ENABLE_GET_COMMENTS` 未设置时 = `"1"` = 厂商原默认（开评论）；
手动 `uv run main.py` 完全不受影响。三个平台 `core.py::batch_get_note_comments`
都有 `if not config.ENABLE_GET_COMMENTS: return` 早退
（weibo L236 / xhs L354 / dy L238），所以这是一个干净的总闸。

## 2. `tools/risk_guard.py`（新增文件）

`KeywordBreaker`：数「连续失败的搜索关键词」，到阈值（env `MC_RISK_BREAK_LIMIT`，
默认 3）告诉调用方放弃剩余关键词并正常收尾。**只记账、不抛异常、不碰网络与存储。**

注意：这是**新增文件**而非修改厂商文件，`git submodule update --remote` 不会带丢它，
但厂商目录结构若变（`tools/` 改名）需同步调整 import。

## 3-5. 三平台 `core.py::search()` 关键词循环 + 评论兜底

### 共同结构（三平台一致）

```python
kw_breaker = KeywordBreaker("weibo")          # 新增
for keyword in config.KEYWORDS.split(","):
    kw_failed = False                          # 新增
    while <分页条件>:
        try:
            <搜索接口调用>                      # weibo 原本完全裸奔
        except DataFetchError:
            kw_failed = True; break            # 只跳出「本词」分页循环
        except Exception as ex:                # 原本会冒泡终止整轮关键词
            kw_failed = True; break
        ...
    if kw_failed:
        if kw_breaker.fail(keyword, ...): return   # 熔断 → 已采数据正常收尾
    else:
        kw_breaker.ok()
```

### 各平台原有缺陷（改前事实）

| 平台 | 缺陷 | 后果 |
|---|---|---|
| weibo | `get_note_by_keyword` **没有任何 try/except** | 单词 461/JSON 异常 → 异常冒泡出 `search()` → 该批**剩余全部关键词**不跑 |
| xhs | `except DataFetchError: break`（无 generic 分支）；且 `get_comments` **完全没有异常处理** | ① 评论端点炸 → 从页级 try 冒出来 → break 掉本词剩余页；② 非 DataFetchError（RetryError 等）直接终止整轮 |
| douyin | `batch_get_note_comments(page_aweme_list)` 调用**在 try 之外**；搜索只 catch DataFetchError | 评论批任何非 DataFetchError 异常终止整轮关键词 |

三处「评论批兜底」统一改成：

```python
try:
    await self.batch_get_notes_comments(note_id_list)     # weibo
    await self.batch_get_note_comments(page_aweme_list)   # douyin
except Exception as ex:
    utils.logger.error(f"... 评论批次异常（已采帖子不受影响）: {ex}")
```

xhs 则在 `get_comments` 内部补 `except DataFetchError` + `except Exception`
（与 weibo/dy 同口径，逐帖跳过）。

### 效果

- **评论失败丢不到帖子**：三平台所有搜索页里，`store.update_*`（写 jsonl）都发生在
  评论调用**之前**，评论异常此后被逐帖/逐批两级兜底吃掉。
- **风控不再吞掉整批词**：单词失败只跳过该词剩余页；连片失败才熔断，
  熔断后 `return` 正常收尾（不是 `raise`），已采数据照常落盘、进程退出码 0。
- 熔断阈值来自 `config/risk.yaml breaker.mc_keyword_break_limit` →
  `MC_RISK_BREAK_LIMIT`（父进程注入）。

## 与 pipeline 侧熔断的分工

| 层 | 粒度 | 判据 | 动作 |
|---|---|---|---|
| 厂商 `KeywordBreaker` | 关键词（片内） | 连续 N 个词抛异常 | 放弃本片剩余词，正常退出 |
| 项目 `risk_control.Breaker` | 词片（进程间） | 连续 N 片日志含 461/216/blocked/timeout 标记 | 跳过该平台**剩余片** + 写自适应冷却 |
| 项目 `Budget` | 平台/阶段 | 墙钟到点（`chunk_timeout_min` / `platform_budget_min` / `backfill_budget_min` / 全量软停 6.5h） | 放弃剩余采集，已采数据照常入库/分析/简报 |

三层都是同一个原则：**宁可少采，不可丢整份简报**。

---

## 6. 关键词间停顿 `MC_KEYWORD_GAP_SEC`（2026-11-16 新增）

**问题**：三平台搜索循环只在**翻页后** sleep，词与词之间零间隔
（`weibo/core.py:209`、`xhs/core.py:226` 都只有 page 级 sleep）。小批量任务
（事件二次检索 `event_search.py`、热榜转采 `hot_crawl.py`）只有 5~8 个词，
表现为「几秒内连着打 6~8 次搜索请求」——这是最像脚本的请求特征，风控优先抓这个。

**改法**（4 处）：

| 文件 | 改动 |
|---|---|
| `config/base_config.py` | 新增 `CRAWLER_KEYWORD_GAP_SEC = int(os.getenv("MC_KEYWORD_GAP_SEC", "0"))` |
| `media_platform/weibo/core.py` | 关键词循环体首行插入 gap 睡眠（并把 `# import random` 恢复为 `import random`） |
| `media_platform/xhs/core.py` | 同上（该文件已有 `import random`） |
| `media_platform/douyin/core.py` | 同上 |

```python
for keyword in config.KEYWORDS.split(","):
    if getattr(config, "CRAWLER_KEYWORD_GAP_SEC", 0) > 0:
        _kw_gap = config.CRAWLER_KEYWORD_GAP_SEC * (1 + random.random() * 0.6)
        utils.logger.info(f"[keyword-gap] 词间停顿 {_kw_gap:.0f}s，下一个词: {keyword}")
        await asyncio.sleep(_kw_gap)
```

**取值**：缺省 0 = 旧行为（词间不停顿）；实际等待 = `gap × (1 + U(0,0.6))`。
项目侧真源 `config/risk.yaml throttle.keyword_gap_sec`，经
`risk_control.mc_env()` 注入 `MC_KEYWORD_GAP_SEC`。

**运维提示**：日志里出现 `[keyword-gap] 词间停顿 Ns` 才说明补丁生效；
词间停顿只加在**同一进程内的词循环**，跨进程（分片）由
`inter_run_sleep_sec + inter_run_jitter_sec` 负责，两者叠加使用。

**升级复核**：上游若重写搜索循环，需把这段插回 `for keyword in ...` 循环体首行，
三个平台各一处。

## 7. detail 通道独立节流档案 + 批次间隔拉长（2026-11-16 二次调整）

**触发**：11-16 晚复盘三平台风控，发现前一轮「加词间停顿」只治了搜索批，
评论补齐批（detail）根本没走 slow 档案，仍在用 `risk.yaml` 的 5s/帖；且下午
18:00~19:43 连续打了 20 个采集进程，进程间隙只有 8~15s。

**当天实测证据（三平台病因不同，不能统一加间隔）**：

| 平台 | 触发记录 | 病因 |
|---|---|---|
| wb:detail | 19:43，chunk 2/2 ids=20 | 真频率：18 分钟打 40 帖、每帖 5s，实际 10~15 req/min |
| dy:detail | 00:16 / 15:53 / 19:54，**每次 chunk 1/1 ids=2** | 与频率无关：`Blocked by ArgusSecurityPlugin Uifid Not Found`，设备指纹被标记，2 个请求即封 |
| xhs:search | 每天固定两批，第一片即 datafetcherror | 与频率无关：登录态/接口变更 |
| wb:search / dy:search | 今日 0 次 | 词间停顿已生效，搜索端点不再触雷 |

**改法（pipeline 侧，不动厂商）**：

1. `pipeline/risk_control.py`
   - `PROFILES["detail"]`：`crawl_max_sleep_sec=18`、`detail_chunk_size=12`、
     `detail_gap_sec=180`（只写偏离项，其余继承 `risk.yaml`）。
   - `section(name, profile=None)` / `mc_env(enable_comments, profile=None)` /
     `inter_run_sleep(platform, why, profile=None)` 新增 profile 参数：
     **一次调用内覆盖，不改进程级 `_override`**（同一进程随后可能还要跑搜索批）。
2. `pipeline/collect_social.py::crawl_by_ids`
   - 常量 `DETAIL_PROFILE = "detail"`，取 chunk/gap/env/片间睡眠全部带该档案。
3. `config/risk.yaml`
   - `throttle.inter_run_sleep_sec` 8 → **60**、`inter_run_jitter_sec` 7 → **30**
     （相邻采集进程至少歇 60s、平均 75s）。
   - `breaker.detail_chunk_size` 20 → **12**、`detail_gap_sec` 90 → **180**（兜底值）。

**节奏对照（微博 60 帖评论补齐）**：

| 项 | 改前 | 改后 |
|---|---|---|
| 单帖间隔 | 5s | 18s |
| 片大小 | 20 帖 | 12 帖 |
| 片间停顿 | 90 + 8~15s ≈ 100s | 180 + 60~90s ≈ 240~270s |
| 总耗时 | ≈ 20min，40 帖即被封 | ≈ 35min，5 片跑完不被掐 |

**运维提示**：
- 验证生效看 detail 日志里 `Sleeping for 18 seconds`（改前全是 5）。
- 抖音、小红书**不要再靠加间隔解决**——加间隔只会白等，需单独排查设备指纹 / 登录态。
- `backfill_budget_min=90` 与改后节奏基本匹配（60 帖 ≈ 35min），帖量放大到 200 时
  会被预算截断，属预期（宁可少采不可被封）。

## 8. 抖音 `ArgusSecurityPlugin Uifid Not Found`（2026-11-16 修，真因是请求参数）

**症状**：dy detail 每次 `chunk 1/1 ids=2` 就被 blocked，2 个请求即封。此前一直按
「频率」处置（chunk 50→20→12、片间 90→180s），trips 攒到 49 次一次没少。

**诊断**（`scripts/dy_probe.py` + `scripts/dy_trace.py`，只读不写）：
用 CDP 连真实浏览器，读 navigator 指纹与全量 cookie；再让页面自己发一次 detail/评论，
把完整 URL 参数抄下来逐项对照。结果：

| 项 | client.py 硬编码 | 真实浏览器 |
|---|---|---|
| browser_platform | MacIntel | **Win32** |
| os_name / os_version | Mac OS / 10.15.7 | **Windows / 10** |
| browser_version | 125.0.0.0 | **157.0.0.0** |
| cpu_core_num / device_memory | 8 / 8 | **24 / 32** |
| screen | 2560×1440 | **1920×1080** |
| uifid（query 参数） | **完全没带** | cookie `UIFID` 全值 320 字符 |
| fp / verifyFp | **没带** | cookie `s_v_web_id` |
| downlink / origin_type / request_source / support_* / timestamp | **没带** | 页面每次都带 |

即：请求头 UA 说「Windows + Chrome 157」，query 说「Mac + Chrome 125 + 8 核」，
且缺 uifid —— Argus 一眼判脚本。

**改法**：

1. `media_platform/douyin/client.py`
   - 新增 `_device()`：一次 `evaluate` 取 navigator（UA/platform/cores/memory/screen）
     与 localStorage，缓存到 `_fp_cache`，不当每请求都读。
   - `__process_req_params` 全部改取真实值；版本号 190600/19.6.0 → **190500/19.5.0**（对齐页面）。
   - 补 `uifid`（cookie `UIFID`）、`fp`/`verifyFp`（cookie `s_v_web_id`）、
     `pc_libra_divert`/`downlink`/`support_dash`/`support_h265`/`timestamp`；
     detail 加 `origin_type=video_page`、`request_source=600`。
2. `media_platform/douyin/core.py::get_aweme_detail`
   - detail 接口另需 `x-secsdk-web-signature`（浏览器 secsdk JS 生成，httpx 侧无法构造），
     必失败。**降级为 INFO 日志**并跳过元数据刷新——评论链路用的是原始 ID 列表，不受影响。
     关键：不能留 ERROR，否则 `last_risk_marker` 会命中 "Blocked by" 写 4h 冷却。

**实测**（清我方冷却后）：

| 项 | 改前 | 改后 |
|---|---|---|
| detail 接口 | `Uifid Not Found` | `Signature Not Found`（已知限制，已降级 INFO） |
| 评论接口 | 失败 | **返回 20 条 has_more=1** |
| 单帖批 | blocked，2 请求即封 | `markers: []`，评论入库 10 / 19 条 |
| 搜索批回归 | — | 14 帖、零 ERROR |

## 9. 小红书 cookie 必须导出全量（2026-11-16 修，`datafetcherror` 真因）

**症状**：xhs 从 11-10 起每天固定两批（00:0x 全量 / 18:1x 补采），**第一片就
`datafetcherror`**，连击 3 词熔断。此前一直归因为「登录失效」或「压量不够」。

**诊断**：`config/xhs_cookies.txt` 里只有 **1 个键** `web_session`（38 字符）。
浏览器里实际有 **12 个**：`a1, abRequestId, ets, gid, id_token, loadts, webId,
web_session, websectiga, x-rednote-datactry, x-rednote-holderctry, xsecappid`。
xhs 的 `x-s` / `x-s-common` 签名由 `playwright_sign.sign_with_xhshow` 在浏览器内生成，
**签名体内含 a1**，服务端拿 a1 校验一致性 —— 只带 web_session 必然验签失败。

根因在 `scripts/xhs_cookie_from_cdp.py`：它当时只 `next(c for c if name == 'web_session')`
写单键，把 a1 等全丢了。

**改法**：

1. `scripts/xhs_cookie_from_cdp.py` 改为导出 `ctx.cookies("https://www.xiaohongshu.com")`
   **全部非空键**，`k=v; k=v` 拼接写入；无 `a1` 时打警告；备份/指纹比对逻辑保留
   （仍以 web_session 值判「登录动作是否发生」）。
2. 顺带修 `media_platform/xhs/core.py` 的可观测性：新增 `_err_brief(ex)` 展开
   `tenacity.RetryError` 内层异常——原来只打
   `RetryError[<Future ... raised DataFetchError>]`，真实 msg 全丢；
   `except DataFetchError:` 连 ex 都没接，只写「Get note detail error」。

**实测**：重新导出 12 键（a1 有、web_session 有效期 2027-11-16）后跑单关键词搜索：
`has_more: True`、19 条笔记入库、**零 ERROR/WARNING**。

**运维提示**：以后 xhs 出问题，先看 `config/xhs_cookies.txt` 的**键数**——
只有 1 个 web_session 就是签名缺 a1，不用怀疑登录态、也不用加间隔。
