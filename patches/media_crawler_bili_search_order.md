# MediaCrawler 补丁：B站 搜索排序可配（MC_BILI_SEARCH_ORDER）（2026-12-14）

## 症状

接入 B站 后，搜索批跑完 rc=0、日志干净，但当日窗口入库 0。实测「太原」搜回的 20 帖：

    2026-12-09 / 2026-12-03 / 2026-11-23 / 2026-11-13 / 2026-08-12 …

最新的一条也是 5 天前。原因是 `search_by_keywords` 把排序写死成综合排序：

```python
order=SearchOrderType.DEFAULT,
```

综合排序按「综合得分」（播放/互动/相关度加权）排，搜城市名必然召回历年爆款视频。
和 xhs 当初 `popularity_descending`、dy 当初 `PUBLISH_TIME_TYPE=0` 是同一个坑。

## 改动（1 处）

`media_platform/bilibili/core.py`

1. 新增模块级辅助函数 `_bili_search_order()`（放在 playwright import 之后）：

```python
def _bili_search_order():
    from media_platform.bilibili.field import SearchOrderType
    raw = (os.getenv("MC_BILI_SEARCH_ORDER", "") or "").strip()
    if not raw:
        return SearchOrderType.DEFAULT
    for t in SearchOrderType:
        if t.value == raw:
            return t
    utils.logger.warning(f"[BilibiliCrawler] 忽略未知 MC_BILI_SEARCH_ORDER={raw!r}，回退综合排序")
    return SearchOrderType.DEFAULT
```

2. `search_by_keywords` 里的 `order=SearchOrderType.DEFAULT` → `order=_bili_search_order()`。

## 项目侧配套

`pipeline/collect_social.py::_mc_run_once` 对 bili 注入：

```python
env["MC_BILI_SEARCH_ORDER"] = "pubdate"
```

## 兼容性

- 未设置该 env 时 = `SearchOrderType.DEFAULT` = 厂商原行为，手动 `uv run main.py` 完全不受影响。
- 只影响**搜索流**；detail 直采（`get_specified_videos`）不走这段代码。
- 宽召回不污染报告：批次窗口剪枝（当日 00:00 起）仍是最终守门人。

## 可选的其他取值

`field.py::SearchOrderType`：`""`=综合、`pubdate`=最新发布、`click`=最多播放、
`dm`=最多弹幕、`stow`=最多收藏。想采「属地爆款」时可临时改成 `click`。

## 升级复核点

上游 MediaCrawler 更新后，检查 `search_by_keywords` 是否又把 `order` 写死回
`SearchOrderType.DEFAULT`。若上游开始支持配置项，可去掉本补丁，改配 config。
