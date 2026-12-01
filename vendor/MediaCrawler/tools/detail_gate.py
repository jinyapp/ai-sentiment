# -*- coding: utf-8 -*-
"""ai-sentiment 补丁（2026-10-23）：小红书详情请求闸门。

背景（实测）：
  11:04 / 11:10 / 11:22 三轮、每轮 3 词 × 20 条详情，共 180 次详情全部成功；
  11:28 最后一轮结束后空闲 9 分钟，11:37 新一轮首个搜索仍 pong=True、搜索也返回 21 条，
  但这 20 条详情**全部** `Failed to get note detail`，随后两个词的搜索直接 DataFetchError，
  11:39 复测 pong=False —— 会话被平台作废。

结论：搜索便宜（1 词 1 页 = 1 次请求），详情昂贵（1 词 1 页 = 20 次请求），
风控真正卡的是详情。原实现「搜索到什么就抓什么详情」，等于把风控额度花在广告、
租房、招生贴上。本模块给详情加三道闸，搜索逻辑一行不改：

  ① 去重：近 N 天 jsonl 里已采过的 note_id，不再重复抓详情；
  ② 标题闸门：display_title 不命中相关性词表 → 跳过（视频类无标题时放行，宁多勿漏）；
  ③ 预算：本轮详情总量上限，用尽即优雅收尾（不抛异常、不计入关键词熔断连击）。

环境变量（由 pipeline/collect_social.py 注入，缺省即关闭）：
  MC_XHS_DEDUP_DAYS     去重回看天数，0=关闭（默认 7）
  MC_XHS_TITLE_GATE     标题词表路径，空=关闭（逐字命中，任一即可）
  MC_XHS_DETAIL_BUDGET  本轮详情上限，0=不限（默认 150）
"""
import json
import os
import time
from pathlib import Path

from tools import utils


class DetailGate:
    """决定「这一条搜索结果值不值得花一次详情请求」。"""

    def __init__(self, data_path: str, platform: str = "xhs") -> None:
        self.budget = max(0, int(os.getenv("MC_XHS_DETAIL_BUDGET", "150") or 0))
        self.dedup_days = max(0, int(os.getenv("MC_XHS_DEDUP_DAYS", "7") or 0))
        self.words = self._load_words(os.getenv("MC_XHS_TITLE_GATE", "").strip())
        self.known = self._load_known_ids(data_path, platform)
        self.used = 0
        self.skipped_dup = 0
        self.skipped_gate = 0
        self.passed_by_empty = 0

    # ---------- 初始化 ----------

    @staticmethod
    def _load_words(path: str) -> list[str]:
        if not path:
            return []
        p = Path(path)
        if not p.exists():
            utils.logger.warning(f"[xhs-gate] 标题词表不存在，闸门关闭: {path}")
            return []
        words = [ln.strip() for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines()]
        words = [w for w in words if w and not w.startswith("#")]
        utils.logger.info(f"[xhs-gate] 标题词表 {len(words)} 词（{p.name}）")
        return words

    def _load_known_ids(self, data_path: str, platform: str) -> set[str]:
        """近 N 天已落盘的 note_id。只读当日/近期 contents 文件，跳过 comments。"""
        if not self.dedup_days or not data_path:
            utils.logger.info("[xhs-gate] 去重关闭")
            return set()
        d = Path(data_path) / platform / "jsonl"
        if not d.exists():
            return set()
        cutoff = time.time() - self.dedup_days * 86400
        ids: set[str] = set()
        files = 0
        for f in d.glob("*content*.jsonl"):
            try:
                if f.stat().st_mtime < cutoff:
                    continue
                files += 1
                for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        nid = json.loads(line).get("note_id")
                    except json.JSONDecodeError:
                        continue
                    if nid:
                        ids.add(str(nid))
            except OSError:
                continue
        utils.logger.info(f"[xhs-gate] 去重回看 {self.dedup_days} 天 / {files} 个文件 / {len(ids)} 个已知 id")
        return ids

    # ---------- 判定 ----------

    def accept(self, note_id: str, title: str) -> bool:
        nid = str(note_id or "")
        if nid and nid in self.known:
            self.skipped_dup += 1
            return False
        if self.words:
            t = (title or "").strip()
            if not t:
                # 视频类常无 display_title，判不了就放行（宁可多花请求，不漏事件）
                self.passed_by_empty += 1
                return True
            if not any(w in t for w in self.words):
                self.skipped_gate += 1
                return False
        return True

    def reserve(self, want: int) -> int:
        """预约 want 个详情额度，返回实际可用数（0 = 预算已尽）。"""
        if not self.budget:
            self.used += want
            return want
        left = max(0, self.budget - self.used)
        got = min(want, left)
        self.used += got
        return got

    @property
    def exhausted(self) -> bool:
        return bool(self.budget) and self.used >= self.budget

    def summary(self, total: int, taken: int) -> str:
        return (f"[xhs-gate] 候选 {total} → 详情 {taken}"
                f"（去重跳过 {self.skipped_dup} / 标题不命中 {self.skipped_gate}"
                f" / 无标题放行 {self.passed_by_empty}"
                f" / 预算 {self.used}/{self.budget or '不限'}）")
