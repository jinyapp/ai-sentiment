# MediaCrawler 补丁：微博零评论帖短路返回（2026-09-02）

## 改了什么

`vendor/MediaCrawler/media_platform/weibo/client.py` `WeiboClient.request()`：
在既有「这里还没有内容」空结果短路之后，新增一个同类分支——

```python
if "还没有人评论" in msg:
    utils.logger.info(f"[WeiboClient.request] zero-comment post for {url}, return empty comments")
    return {"data": [], "max_id": 0, "max_id_type": 0}
```

仅此一处；无其他厂商文件改动。

## 为什么

微博 `/comments/hotflow` 对**零评论帖**返回 `{'ok': 0, 'msg': '还没有人评论哦~快来抢沙发！'}`
——这是正常空态，不是风控。但 `request()` 原逻辑把一切 `ok:0`（除已短路的空搜索结果）
抛 `DataFetchError`，被 `get_note_comments` 外层的 tenacity 重试装饰器吃掉：
每篇零评论帖重试 5 次、每次退避 3~5s。属地词批每词采 Top 帖评论、7 天热帖刷新逐帖
detail，库里绝大多数帖是零评论长尾 → 重试风暴是全量批 6h 跑不完的主因之一
（2026-09-02 批次日志实测：08:51 仍在 5s/条地重试抢沙发）。

## 返回形状安全性

调用方 `get_note_all_comments`（client.py:224-238）翻页判尾用
`max_id = comments_res.get("max_id")` / `is_end = max_id == 0`、
`comment_list = comments_res.get("data", [])`——返回
`{"data": [], "max_id": 0, "max_id_type": 0}` 时循环一轮即正常结束，
空 `comment_list` 进 callback 与子评论展开均为无操作。

## 与风控语义的边界

只放行「还没有人评论」这一 msg；461/216/blocked 等真风控仍走
`DataFetchError → 重试 → may be been blocked` 原路径与标记检测，不受影响。
