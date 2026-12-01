# TrendRadar 补丁：微博太原同城热搜数据源（weibo-taiyuan）

## 背景
晨报热榜线原用全国热榜（newsnow API），太原专属条目极少（实测 255 条 0 命中）。
微博 App「同城热搜」按城市返回本地热榜，命中率量级提升。

## 实现（双线接入，2026-08-31）
- 宿主机 `pipeline/weibo_city_hot.py`：经 CDP Chrome 登录态（httpOnly SUB）抓取
  `m.weibo.cn/api/container/getIndex?containerid=106003type=25&...&lon/lat=太原坐标`，
  落盘 `data/hot/weibo_taiyuan_{hot.json,topics.txt,newsnow.json}`。
- 晨报线：TrendRadar 新增 `weibo-taiyuan` 本地 JSON 数据源，容器读 newsnow 格式文件。
- 采集线：`crawl_full.py` T3 步骤用 topics.txt 话题词做微博搜索关键词。

## 本文件（文档）与代码
补丁代码**原地改在 `vendor/TrendRadar/trendradar/` 下**（与项目对 MediaCrawler 的
补丁惯例一致），本 .md 只做文档记录：
- `trendradar/crawler/fetcher.py`：`fetch_data` 支持 `(id, name, local_file)` 三元组，local_file
  非空时读本地 JSON（newsnow items 格式）代替远程 API；`crawl_websites` 适配三元组。
- `trendradar/__main__.py`：`_crawl_data` 把 `platform.local_file` 透传进 ids 三元组。

**部署方式（2026-08-31 固化进镜像）**：补丁已随 `docker-compose-build.yml` 重建
固化进 `wantcat/trendradar:latest` 镜像（Dockerfile `COPY trendradar/` 带上已补丁代码），
`docker-compose.yml` **不再做文件级 bind-mount**（镜像为单一来源）。
> 过渡说明：Docker Hub 一度不可达，曾用文件级 bind-mount 注入补丁；恢复可达后已
> 改回镜像固化，bind-mount 方案废弃（见 git 历史 / 运维笔记 #50）。

## 配置
- `vendor/TrendRadar/config/config.yaml`：
  - `platforms.sources` 新增 `weibo-taiyuan`（`expected_domain: weibo.cn` 注意后缀；
    `local_file: /app/data_hot/weibo_taiyuan_newsnow.json`）+ `douyin-taiyuan`
    （`expected_domain: douyin.com`；`local_file: /app/data_hot/douyin_taiyuan_newsnow.json`，
    抖音全国热搜按山西/太原过滤的补充源，运维笔记 #51）。
  - `report.regions.standalone: true` + `report.standalone.platforms:
    ["weibo-taiyuan", "douyin-taiyuan"]`：独立展示区完整列出本地热榜（微博 25 条；
    抖音平时为空自动隐藏），不受关键词过滤。
- `vendor/TrendRadar/docker/docker-compose.yml` / `docker-compose-build.yml`：均挂载
  `../../../data/hot:/app/data_hot:ro`（相对 compose 目录，注意是 ../../../ 三级）；
  build compose 带 `image: wantcat/trendradar:latest` 标签，两文件镜像引用一致。

## 部署/回滚
- 只改配置（config.yaml 挂载 :ro，重启即生效）：
  `cd vendor/TrendRadar/docker && docker compose up -d trendradar`
- 改补丁代码（fetcher.py / __main__.py）后需重建固化：
  `cd vendor/TrendRadar/docker && docker compose -f docker-compose-build.yml up -d --build trendradar`
- 回滚：从 vendor 代码移除补丁 → 重建镜像；并从 config.yaml 移除 weibo-taiyuan 源配置 → 重启。

## 验证（2026-08-31 实测）
- 容器日志：`获取 weibo-taiyuan 成功（本地文件 /app/data_hot/weibo_taiyuan_newsnow.json）`
- 今日 DB：`weibo-taiyuan: 25 条`（news_items.platform_id）
- HTML 报告：独立展示区按排名显示太原同城热搜（含 #山西一煤企被查处21次仍违法占地# 等）

## 注意
- 微博登录态在 CDP Chrome（`ai-sentiment-chrome-cdp` 任务保活），SUB 失效时需在该
  Chrome 重新登录微博；失效期间本模块静默失败并回落旧榜单，不阻断批次。
- 链接为 m.weibo.cn（.weibo.cn 后缀），域名安全校验用 weibo.cn，勿改成 weibo.com。
