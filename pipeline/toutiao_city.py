# -*- coding: utf-8 -*-
"""今日头条「太原本地」频道 feed 采集（第三条 tt 通道，运维笔记 #54）。

背景（probe 6~9 轮收口，2026-09-01，报告 data/tmp/tt_board_probe6~9.json）：
    www.toutiao.com 顶栏频道 TAB（推荐/太原/视频/财经/科技/热点/国际…）全部走同一接口
        GET https://www.toutiao.com/api/pc/list/feed?channel_id=<id>&category=pc_profile_channel
    太原城市频道 channel_id=3202164697（「太原」tab 实为 .ttp-city-selector 城市选择器，按 IP 定城）。
    风控定性：
      - 唯一门槛是 a_bogus+msToken 签名：**绑参**（改任何 query 参数即失效）但**不严格绑时**
        （同一签名 URL ≥2 分钟可反复重放，且每次返回随机子集——同 URL 重放 5 次 → 66 条独立）；
      - cookie / 登录态无关（整套登录 cookie 无签名照样空 body）；TLS 指纹无关（curl_cffi 伪装失败）。
      - 纯 python 重放签名 URL 可行但需要换票；**CDP 真实 Chrome 页内 fetch 无需手工签名**
        （浏览器安全 SDK 自动满足风控，实测去 cookie 也通）——与抖音全国热榜「页内 fetch 补签名」同理。
    价值：城市 feed 本地命中率 ≈50%（13~15 条里 6~8 条含太原/山西），对比全国热榜 0/50（笔记 #8）。

架构：
    crawl_tt_city()（项目 venv 运行）
      → socket 探测 CDP Chrome（config/cdp.yaml；不在 → 返回 0 静默跳过，不阻断批次）
      → subprocess 起 MediaCrawler venv python（有 playwright）跑页内 fetch helper：
          连 CDP → 新开 tab 进 www.toutiao.com（同域）→ 页内 fetch 太原 feed ×N 轮
          （每轮新 max_behot_time=当前秒，轮间随机 4~8s）→ 结果 JSON 写临时文件
      → 本模块读文件 → note_id 去重（读已有 jsonl）→ 统一 MediaCrawler schema
      → 追加写 data/social_raw/tt/jsonl/tt_太原本地feed_contents.jsonl
    ingest_platform 按 tt_ 前缀 + _contents.jsonl glob 零分支消化。

用法：
    python pipeline/toutiao_city.py            # 采集一轮（4 次拉取）
    python pipeline/toutiao_city.py --rounds 6
    由 collect_social.crawl("tt") 自动挂入（搜索 + 热榜 + 本地feed）。
"""
from __future__ import annotations

import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from crawl_common import ROOT  # noqa: F401  (项目根)

RAW = ROOT / "data" / "social_raw"
LOG_DIR = ROOT / "logs"
MC_DIR = ROOT / "vendor" / "MediaCrawler"

CITY_NAME = "太原"
CITY_CHANNEL_ID = "3202164697"   # probe8 实证；换城市需重新在浏览器里点该城市 tab 抓 channel_id
DEFAULT_ROUNDS = 4               # 每轮 ≈13-15 条随机子集，4 轮去重后 ≈45-55 条
PAGE_SLEEP = (4, 8)              # 轮间随机间隔（秒）

OUT_JSONL = RAW / "tt" / "jsonl" / "tt_太原本地feed_contents.jsonl"

# 页内 fetch helper（跑在 MediaCrawler venv，那里有 playwright）。
# 结果写 argv[5] 指定文件——不走 stdout 管道（沙箱禁 CreatePipe，见笔记 #53；文件法两处环境通用）。
_HELPER = r"""
import asyncio, json, random, sys, urllib.request
port, ch, rounds, out_path = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
JS = '''
async (ch) => {
  const ts = Math.floor(Date.now() / 1000);
  const u = 'https://www.toutiao.com/api/pc/list/feed?channel_id=' + ch
    + '&max_behot_time=' + ts + '&offset=0&category=pc_profile_channel'
    + '&client_extra_params=%7B%22short_video_item%22%3A%22filter%22%7D'
    + '&aid=24&app_name=toutiao_web';
  const res = await fetch(u, {credentials: 'omit'});
  const t = await res.text();
  if (!t) return {err: 'empty', status: res.status};
  const j = JSON.parse(t);
  return {items: (j.data || []).map(d => ({
    item_id: String(d.item_id || d.group_id || ''),
    title: (d.title || '').trim(),
    url: d.source_url || d.display_url || '',
    source: d.source || d.media_name || '',
    comment_count: d.comment_count || 0,
    digg_count: d.digg_count || 0,
    forward_count: d.forward_count || 0,
    behot_time: d.behot_time || 0,
    publish_time: d.publish_time || 0,
    datetime: d.datetime || '',
    has_video: !!(d.has_video || d.video_duration)
  }))};
}
'''
async def main():
    from playwright.async_api import async_playwright
    ws = json.loads(urllib.request.urlopen(
        f'http://127.0.0.1:{port}/json/version', timeout=5).read())['webSocketDebuggerUrl']
    items: dict[str, dict] = {}
    err = None
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        page = await b.contexts[0].new_page()
        try:
            await page.goto('https://www.toutiao.com/',
                            wait_until='domcontentloaded', timeout=45000)
            await page.wait_for_timeout(5000)
            for i in range(rounds):
                try:
                    r = await page.evaluate(JS, ch)
                    if r.get('err'):
                        err = f"round{i}: {r['err']} status={r.get('status')}"
                    for d in r.get('items') or []:
                        iid = d.get('item_id') or ''
                        if iid and iid not in items:
                            items[iid] = d
                except Exception as e:
                    err = f'round{i}: {e!r}'[:200]
                if i < rounds - 1:
                    await asyncio.sleep(random.uniform(4, 8))
        finally:
            await page.close()
            await b.close()
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump({'items': list(items.values()), 'err': err}, f, ensure_ascii=False)
asyncio.run(main())
"""


def _log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with open(LOG_DIR / "tt_crawl.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _cdp_port() -> int | None:
    """config/cdp.yaml：enabled 时返回调试端口，否则 None（不启用则不采）。"""
    try:
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        if not cfg.get("enabled"):
            return None
        return int(cfg.get("debug_port", 9222) or 9222)
    except (OSError, ValueError):
        return None


def _cdp_alive(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _feed_to_record(item: dict[str, Any], crawl_time: str) -> dict[str, Any] | None:
    """feed 条目 → 统一 jsonl 记录（与搜索/热榜通道同 schema）；无效条目返回 None。"""
    item_id = str(item.get("item_id") or "").strip()
    title = str(item.get("title") or "").strip()
    if not item_id or not title:  # 广告卡/占位卡：无 item_id 或无标题
        return None
    url = str(item.get("url") or "").strip()
    if not url.startswith("http"):
        url = f"https://www.toutiao.com/group/{item_id}/"
    # 时间：datetime 字符串 > publish_time(秒) > behot_time(秒，热度游标近似) > 抓取时刻
    create_time = ""
    dt = str(item.get("datetime") or "").strip()
    if dt:
        create_time = dt
    else:
        for key in ("publish_time", "behot_time"):
            ts = item.get(key)
            if isinstance(ts, (int, float)) and ts > 1_500_000_000:
                create_time = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                break
    if not create_time:
        create_time = crawl_time
    def _i(v: Any) -> int:
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0
    return {
        "note_id": item_id,
        "source_keyword": "太原本地feed",
        "title": title,
        "content": title,  # feed 只有标题+摘要级信息，与热榜通道同处理
        "nickname": str(item.get("source") or "").strip() or "头条·太原本地",
        "creator_hash": "",
        "note_url": url.rstrip(),
        "like_count": _i(item.get("digg_count")),
        "comment_count": _i(item.get("comment_count")),
        "share_count": _i(item.get("forward_count")),
        "create_time": create_time,
        "tt_meta": {
            "item_id": item_id,
            "read_count": 0,
            "is_video": bool(item.get("has_video")),
            "media_name": str(item.get("source") or ""),
            "group_source": "city_feed",
            "crawl_time": crawl_time,
            "channel_id": CITY_CHANNEL_ID,
            "channel_name": CITY_NAME,
        },
    }


def crawl_tt_city(rounds: int = DEFAULT_ROUNDS) -> int:
    """采集太原本地频道 feed；返回新增条数。CDP 不可用/异常 → 0（上层静默，不阻断批次）。"""
    port = _cdp_port()
    if port is None:
        _log("[tt-city] cdp.yaml enabled=false → 跳过本地feed")
        return 0
    if not _cdp_alive(port):
        _log(f"[tt-city] CDP Chrome 未运行（:{port}）→ 跳过本地feed")
        return 0
    mc_py = MC_DIR / ".venv" / "Scripts" / "python.exe"
    if not mc_py.exists():
        _log(f"[tt-city] MediaCrawler venv 不存在（{mc_py}）→ 跳过")
        return 0

    t0 = time.time()
    tag = f"{os.getpid()}_{int(time.time())}"
    # 2026-10-20：系统 Temp 偶发不可用/EPERM，改用项目内 .tmp（同 collect_social._tmp_env）
    _tmpdir = Path(__file__).resolve().parent.parent / ".tmp"
    try:
        _tmpdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        _tmpdir = Path(tempfile.gettempdir())
    helper_path = _tmpdir / f"tt_city_helper_{tag}.py"
    out_path = _tmpdir / f"tt_city_out_{tag}.json"
    try:
        helper_path.write_text(_HELPER, encoding="utf-8")
        # 2026-10-20：helper 子进程原先继承父进程 TEMP（=系统 Temp）。系统 Temp 偶发
        # 不可用时，playwright/asyncio 内部 tempfile.mktemp 直接 FileNotFoundError
        # （日志实测候选目录含 C:\WINDOWS\system32 仍全不可用），helper 退出码 1。
        # 与 collect_social._tmp_env() 同口径：TEMP/TMP/TMPDIR 钉到项目 .tmp。
        _env = os.environ.copy()
        _env.update({"TEMP": str(_tmpdir), "TMP": str(_tmpdir), "TMPDIR": str(_tmpdir)})
        r = subprocess.run([str(mc_py), str(helper_path), str(port), CITY_CHANNEL_ID,
                            str(max(1, rounds)), str(out_path)],
                           timeout=240, env=_env)
        if r.returncode != 0:
            _log(f"[tt-city] helper 退出码 {r.returncode} → 跳过")
            return 0
        try:
            payload = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            _log(f"[tt-city] 结果文件读取失败: {e!r}")
            return 0
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"[tt-city] helper 运行异常: {e!r}")
        return 0
    finally:
        for p in (helper_path, out_path):
            try:
                p.unlink()
            except OSError:
                pass

    items = payload.get("items") or []
    if payload.get("err"):
        _log(f"[tt-city] 部分轮次异常（已尽量收量）: {payload['err']}")
    if not items:
        _log("[tt-city] 无条目返回（风控收紧或页面异常）→ 本批 0 条")
        return 0

    # 跨批次去重：读已有 jsonl 的 note_id
    seen: set[str] = set()
    if OUT_JSONL.exists():
        for line in OUT_JSONL.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(str(json.loads(line).get("note_id")))
            except ValueError:
                continue

    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    records = []
    for item in items:
        rec = _feed_to_record(item, crawl_time)
        if rec and rec["note_id"] not in seen:
            records.append(rec)
            seen.add(rec["note_id"])
    if records:
        OUT_JSONL.parent.mkdir(parents=True, exist_ok=True)
        with open(OUT_JSONL, "a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    _log(f"[tt-city] 太原本地feed：拉回 {len(items)} 条 → 新增 {len(records)} 条"
         f" → {OUT_JSONL.name}（{(time.time() - t0) / 60:.1f} min）")
    return len(records)


if __name__ == "__main__":
    n_rounds = DEFAULT_ROUNDS
    if "--rounds" in sys.argv:
        try:
            n_rounds = int(sys.argv[sys.argv.index("--rounds") + 1])
        except (IndexError, ValueError):
            pass
    sys.exit(0 if crawl_tt_city(n_rounds) >= 0 else 1)
