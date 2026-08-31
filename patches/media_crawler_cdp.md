# MediaCrawler CDP 补丁（ai-sentiment 方案 B，2026-08-31）

`vendor/MediaCrawler` 是**未初始化的 git submodule**（index 是 gitlink，目录内无独立 `.git`，
`.gitmodules` 有 url 但从未 `git submodule update --init`，且本机访问 GitHub 被重置）。
因此主仓库从不跟踪 vendor 内容，本补丁记录 ai-sentiment 对 MediaCrawler 的两处本地修改，
供 **重新 `git submodule update --init` 后重放** 或换机部署时应用。

> 上游基准 commit（gitlink 指向）：`d6f7c5bb906b6dac40ddf343ef9e26438a3de092`
> 来源：https://github.com/NanmiCoder/MediaCrawler.git

---

## Patch 1 — `vendor/MediaCrawler/config/base_config.py`：CDP 开关环境变量化

文件位置：`config/base_config.py`，CDP 配置区（约 L55-90）。

将 `ENABLE_CDP_MODE` / `CDP_DEBUG_PORT` / `CDP_HEADLESS` / `CDP_CONNECT_EXISTING`
四个开关改为**环境变量可覆盖**（缺省保持厂商默认 = 关闭），使 collect_social.py
能按 `config/cdp.yaml` 在子进程启动前注入：

```python
import os  # noqa: E402

ENABLE_CDP_MODE = os.getenv("MC_ENABLE_CDP_MODE", "0") == "1"
CDP_DEBUG_PORT = int(os.getenv("MC_CDP_DEBUG_PORT", "9222"))
CDP_HEADLESS = os.getenv("MC_CDP_HEADLESS", "0") == "1"
CDP_CONNECT_EXISTING = os.getenv("MC_CDP_CONNECT_EXISTING", "0") == "1"
```

- `MC_ENABLE_CDP_MODE=1` 开启 CDP 模式（连用户真实浏览器）
- `MC_CDP_CONNECT_EXISTING=1` 连接已打开的远程调试浏览器（不自行启动）
- `MC_CDP_DEBUG_PORT=<port>` 调试端口（默认 9222）
- `MC_CDP_HEADLESS=1` 无头模式（一般不用，真实指纹需 headful）

注意：`base_config.py` 在 import 时即求值，故 env 必须在**进程启动前**设置
（collect_social.py 用 `subprocess.run(..., env=...)` 注入，见 patch 主仓库侧文档）。

---

## Patch 2 — `vendor/MediaCrawler/tools/cdp_browser.py`：cleanup 不关用户真实 Chrome

文件位置：`tools/cdp_browser.py`，`CDPBrowserManager.cleanup()` 开头（约 L444-460）。

在原有「Close browser context」逻辑**之前**插入早退分支：`CDP_CONNECT_EXISTING` 模式下
只断开 playwright 连接、**绝不 `browser_context.close()`**（实测会对 CDP 连接的现有
context 断开整个连接、并关掉用户真实 Chrome 的标签页）；真实 Chrome 进程保持常开
（由计划任务 ai-sentiment-chrome-cdp 保活）：

```python
try:
    # ai-sentiment（2026-08-31 方案 B，运维笔记 #48）：CDP_CONNECT_EXISTING 连接的是
    # 用户真实 Chrome 的现有 context —— 绝不能 browser_context.close()（会关掉用户的
    # 真实标签页并断开整个连接），只断开 playwright 连接即可；真实 Chrome 进程保持原样
    # （由计划任务 ai-sentiment-chrome-cdp 保活，常开带登录态）。
    if config.CDP_CONNECT_EXISTING:
        if self.browser and self.browser.is_connected():
            try:
                # browser.close() on CDP 连接 = 仅断开连接，不关闭远程 Chrome（已实测）
                await self.browser.close()
                utils.logger.info("[CDPBrowserManager] CDP connection closed (real Chrome kept running)")
            except Exception as e:
                utils.logger.debug(f"[CDPBrowserManager] Disconnect real Chrome failed: {e}")
        self.browser_context = None
        self.browser = None
        utils.logger.info("[CDPBrowserManager] Cleanup done (connect-existing: real Chrome untouched)")
        return
```

（其后的 context-close / disconnect / process-close 逻辑保留，仅 CDP_CONNECT_EXISTING 走早退。）
`main.py` 的 `crawler.cdp_manager.cleanup(force=True)` 覆盖此路径，无需额外改动。

---

## 重放方法（换机 / 重装 MediaCrawler 后）

```bash
cd vendor
git clone https://github.com/NanmiCoder/MediaCrawler.git
cd MediaCrawler
git checkout d6f7c5bb906b6dac40ddf343ef9e26438a3de092
# 然后按 Patch 1 / Patch 2 手工应用两处改动
# 再 cd 到 vendor/MediaCrawler && uv sync（若 venv 缺失）
```
