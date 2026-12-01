# -*- coding: utf-8 -*-
"""ai-sentiment 补丁（2026-09-02 B.1）：厂商侧「连续失败熔断」最小实现。

为什么要有这个文件
------------------
厂商三个平台的 `search()` 关键词循环里，搜索接口一旦抛非预期异常
（weibo 完全没包；xhs/dy 只 `except DataFetchError` 且失败即 `break` 出页循环），
**该次运行剩余的关键词就全都不跑了**——表现为「53 个属地词的批只跑了 6 个词就结束」，
而 pipeline 侧只能看到一个退出码，看不出丢了多少词。更糟的是风控期继续逐词硬打会加速封号。

本模块只做一件事：数「连续失败的关键词」，到阈值就告诉调用方「停下剩余循环，
把已采的数据正常收尾」。它不碰网络、不碰存储、不抛异常，因此对厂商逻辑零侵入；
真正的进程级熔断/冷却在 pipeline 侧 config/risk.yaml + pipeline/risk_control.py。

上游升级冲突提示：这是本仓库新增文件（非修改厂商文件），`git submodule update`
不会自动带上它；若厂商 `search()` 结构变化，见 patches/media_crawler_risk_control.md
的「三平台补丁点位」逐一复核。
"""
from __future__ import annotations

import os
from typing import List

from tools.utils import logger


class KeywordBreaker:
    """连续失败 N 个关键词 → 熔断（放弃剩余关键词，正常收尾）。

    阈值 env `MC_RISK_BREAK_LIMIT`（默认 3），由 pipeline 侧 config/risk.yaml 注入；
    单页失败只算「该词失败一次」，同词后续页不再追（调用方 break 出页循环）。
    """

    def __init__(self, platform: str, limit: int | None = None):
        self.platform = platform
        try:
            self.limit = int(limit if limit is not None
                             else os.getenv("MC_RISK_BREAK_LIMIT", "3"))
        except (TypeError, ValueError):
            self.limit = 3
        self.limit = max(1, self.limit)
        self.consec = 0
        self.tripped = False
        self.failed: List[str] = []

    def fail(self, keyword: str, err: BaseException | str = "") -> bool:
        """记录一个失败关键词；返回 True = 已熔断，调用方应停止剩余关键词。"""
        self.consec += 1
        self.failed.append(keyword)
        if self.consec >= self.limit:
            self.tripped = True
            logger.error(
                f"[ai-sentiment][risk-guard:{self.platform}] 连续 {self.consec} 个关键词失败"
                f"（{self.failed[-self.limit:]}）≥ 阈值 {self.limit} → 熔断，"
                f"放弃剩余关键词并正常收尾（已采数据已落盘）；err={err}")
            return True
        logger.warning(
            f"[ai-sentiment][risk-guard:{self.platform}] 关键词 `{keyword}` 失败"
            f"（连击 {self.consec}/{self.limit}），继续下一个词；err={err}")
        return False

    def ok(self) -> None:
        if self.consec:
            logger.info(f"[ai-sentiment][risk-guard:{self.platform}] 关键词恢复，"
                        f"连击计数清零（此前连败 {self.consec}）")
        self.consec = 0
