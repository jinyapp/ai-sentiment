# MediaCrawler 补丁：WEIBO_SEARCH_TYPE 环境变量覆盖（2026-09 A 改造）

## 改了什么

`vendor/MediaCrawler/config/weibo_config.py`：

```python
# 原
WEIBO_SEARCH_TYPE = "default"
# 现
WEIBO_SEARCH_TYPE = os.getenv("MC_WEIBO_SEARCH_TYPE", "default")
```

仅此一处；无其他厂商文件改动。

## 为什么

ai-sentiment 的 T3「本地热榜」用微博太原同城热搜话题词做关键词搜索，但一直走
`default`（综合）流——搜到的是话题下的长尾普通帖，不是头部热帖。微博搜索接口本身
支持 `popular`（热门）流（枚举在 `media_platform/weibo/field.py SearchType`，
`media_platform/weibo/core.py` 读 `config.WEIBO_SEARCH_TYPE`），需要按调用注入。

不改命令行（`cmd_arg/arg.py` 无该选项），而是走**环境变量覆盖**：与本项目
`base_config.py` 已有的 CDP `MC_*` 环境变量先例（2026-08-31 方案 B，运维笔记 #48）
保持同一模式——base_config 在 import 时求值，故必须在子进程启动前经 env 注入；
`pipeline/collect_social.py::crawl(weibo_search_type=...)` 已实现该注入。

## 影响面

- 不设 `MC_WEIBO_SEARCH_TYPE` 时行为与厂商原版完全一致（default 综合流）。
- 属地词主批、增量批、detail 直采均不传该参数 → 不受影响。
- 仅 T3 同城热搜话题词批次（`pipeline/weibo_city_hot.py::crawl_t3_hot_topics`）
  传 `popular` → 采话题下按热度排序的头部帖。热门流结果偏旧，由 crawl_full
  第 3 步出窗剪枝自动清理，不污染统计窗口。

## 验证（2026-09-01）

MC venv 内 `import config; config.WEIBO_SEARCH_TYPE`：
未设变量 → `default`；`MC_WEIBO_SEARCH_TYPE=popular` → `popular`。

## 升级 MediaCrawler 时

重放本补丁：只需给 `weibo_config.py` 的 `WEIBO_SEARCH_TYPE` 赋值套上
`os.getenv("MC_WEIBO_SEARCH_TYPE", <厂商默认值>)` 即可。
