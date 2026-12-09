"""本地 LLM 客户端封装：自动唤醒 WSL 并等待服务就绪。

服务: http://localhost:8000/v1（OpenAI 兼容）。模型名不再硬编码：
本机在 vLLM(NVFP4) 与 llama.cpp(GGUF) 两套推理间切换，模型 id 不同，
写死会在切换后全部 404。改为「环境变量 LLM_MODEL > /v1/models 自动探测」。
冷启动约 2–5 分钟（模型在 D 盘）。
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = ROOT / "config" / "llm.yaml"

# 环境变量优先（临时调试 / 单次跑批）；不设时由 config\llm.yaml 决定
_ENV_URL = os.environ.get("LLM_BASE_URL", "").strip().rstrip("/")
MODEL = os.environ.get("LLM_MODEL", "").strip()

_CACHE: dict = {"url": "", "model": "", "id": ""}

DEFAULT_ENDPOINTS = [
    {"id": "llama", "name": "llama.cpp Qwen3.8-27B",
     "base_url": "http://localhost:8000/v1", "note": ""},
    {"id": "strata", "name": "Strata Flash-Next 125B",
     "base_url": "http://localhost:8081/v1", "note": ""},
]


def _load_cfg() -> dict:
    try:
        import yaml

        d = yaml.safe_load(CFG_PATH.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 —— 配置缺失时退回默认，不能拦住分析
        d = {}
    eps = [e for e in (d.get("endpoints") or []) if isinstance(e, dict)
           and str(e.get("base_url") or "").strip()]
    for e in eps:
        e["base_url"] = str(e["base_url"]).strip().rstrip("/")
    return {"active": str(d.get("active") or "auto").strip(), "endpoints": eps or DEFAULT_ENDPOINTS}


def _probe(url: str, timeout: float = 3) -> bool:
    try:
        return requests.get(f"{url}/models", timeout=timeout).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def endpoints() -> list[dict]:
    """可用端点清单（含存活状态），给页面展示用。"""
    out = []
    for e in _load_cfg()["endpoints"]:
        out.append({**e, "alive": _probe(e["base_url"])})
    return out


def _resolve() -> dict:
    """只算「该用哪条端点」，不查模型 id（避免与 model_name 互相递归）。"""
    if _ENV_URL:
        return {"id": "env", "name": "环境变量 LLM_BASE_URL", "base_url": _ENV_URL,
                "alive": _probe(_ENV_URL), "source": "env"}
    cfg = _load_cfg()
    eps = cfg["endpoints"]
    active = cfg["active"] or "auto"
    if active != "auto":
        for e in eps:
            if e["id"] == active:
                return {**e, "alive": _probe(e["base_url"]), "source": f"config:{active}"}
    for e in eps:
        if _probe(e["base_url"]):
            return {**e, "alive": True, "source": "auto-probe"}
    e = eps[0]
    return {**e, "alive": False, "source": "fallback"}


def current(refresh: bool = False) -> dict:
    """当前生效的端点：{id, name, base_url, model, alive, source}。

    优先级：环境变量 LLM_BASE_URL > config/llm.yaml 的 active(id 或 auto)
            > auto 时按 endpoints 顺序第一个探活的 > 第一个配置项。
    """
    ep = _resolve()
    return {**ep, "model": model_name()}


def set_endpoint(eid: str, force: bool = False) -> dict:
    """切换端点并写回 config/llm.yaml（页面/接口用）。eid="auto" 表示自动探测。

    目标端点没探活时默认拒绝（force=True 跳过检查）——切到一条空的端口上，会让
    下一轮分析、事件归组、晚报全部失败，这种「顺手一点就瘫痪」的操作不该允许。
    """
    import yaml

    cfg = _load_cfg()
    ids = [e["id"] for e in cfg["endpoints"]] + ["auto"]
    if eid not in ids:
        raise ValueError(f"未知端点 {eid}（可选：{', '.join(ids)}）")
    if eid != "auto" and not force:
        target = next((e for e in cfg["endpoints"] if e["id"] == eid), None)
        if target and not _probe(target["base_url"]):
            raise ValueError(
                f"{eid}（{target['base_url']}）没有响应；确认它已启动，或用 force 强制切换")
    # 只改 active 那一行，保住文件里的注释和顺序（整份 safe_dump 会把说明全冲掉）
    text = CFG_PATH.read_text(encoding="utf-8") if CFG_PATH.exists() else ""
    lines = text.splitlines()
    hit = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith("active:") and not ln.startswith((" ", "\t")):
            lines[i] = f"active: {eid}"
            hit = True
            break
    if not hit:
        lines.insert(0, f"active: {eid}")
    CFG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _CACHE.update(url="", model="", id="")
    return current(refresh=True)


def base_url() -> str:
    """当前生效的 base_url（每次调用都解析，切换端点后立即生效）。"""
    u = _resolve()["base_url"]
    _CACHE["url"] = u
    return u


def model_name(refresh: bool = False) -> str:
    """返回服务端真实可用的模型 id（探测失败时退回环境变量/空串）。

    按 base_url 缓存：llama.cpp 与 Strata 的模型 id 不同，切换端点后必须重探，
    否则会出现「404 model not found」。
    """
    global MODEL
    url = base_url()
    if MODEL and not refresh:
        return MODEL
    if _CACHE.get("model") and _CACHE.get("url") == url:
        return _CACHE["model"]
    try:
        r = requests.get(f"{url}/models", timeout=5)
        if r.status_code == 200:
            data = r.json().get("data") or []
            if data:
                MODEL = data[0].get("id") or ""
                _CACHE.update(url=url, model=MODEL)
    except Exception:
        pass
    return MODEL


def _probe_alive() -> bool:
    return _probe(base_url())


def ensure_vllm(timeout: int = 420) -> bool:
    """确保 vLLM 就绪：唤醒 WSL → 若服务被停则拉起 → 轮询端口等待。

    LLM_NO_WAKE=1：只探针、不唤醒，未就绪立刻抛错。用于「wsl.exe 被安全策略
    拦截」或「不想为一个可选步骤占 7 分钟」的场景（2026-11-16 事件聚合踩过：
    12 个事件每个卡 420s 等待，整批被拖死）。调用方本来就把 LLM 失败当成
    「本轮不落聚合结论」的可恢复错误，快速失败更划算。
    """
    if _probe_alive():
        return True
    ep = _resolve()
    if ep["id"] in ("llama", "strata"):
        # 本机双栈由 D:\ai-tools\switch-local-stack.ps1 管，不归 WSL 的 vllm.service
        raise RuntimeError(
            f"{ep['name']} 未就绪（{ep['base_url']}）；先跑桌面 Local stack status.cmd 起栈")
    if os.environ.get("LLM_NO_WAKE", "").strip() in ("1", "true", "yes"):
        raise RuntimeError("LLM_NO_WAKE=1：vLLM 未就绪且禁止唤醒")
    print("[llm] vLLM 未就绪，尝试唤醒 WSL ...")
    try:
        subprocess.run(["wsl.exe", "-d", "Ubuntu-22.04", "--", "true"],
                       check=False, timeout=30)
    except Exception as e:
        print(f"[llm] 唤醒命令异常: {e}")
    # 服务可能处于停机状态（如用户白天手动停过），显式拉起
    try:
        active = subprocess.run(
            ["wsl.exe", "-d", "Ubuntu-22.04", "-u", "root", "--",
             "systemctl", "is-active", "vllm"],
            capture_output=True, text=True, timeout=30).stdout.strip()
        if active != "active":
            print(f"[llm] vllm.service 状态={active}，执行 systemctl start ...")
            subprocess.run(
                ["wsl.exe", "-d", "Ubuntu-22.04", "-u", "root", "--",
                 "systemctl", "start", "vllm"],
                check=False, timeout=60)
    except Exception as e:
        print(f"[llm] 服务状态检查异常: {e}")
    t0 = time.time()
    while time.time() - t0 < timeout:
        if _probe_alive():
            print(f"[llm] vLLM 就绪（等待 {int(time.time() - t0)}s）")
            return True
        time.sleep(10)
    raise RuntimeError(f"vLLM 在 {timeout}s 内未就绪")


def _trim_messages(messages: list[dict], max_chars_per_msg: int = 2000) -> list[dict]:
    """上下文超限兜底：把每条消息正文截断到 max_chars_per_msg 字（保留尾部，防丢关键信息）。"""
    out = []
    for m in messages:
        c = m.get("content", "")
        if isinstance(c, str) and len(c) > max_chars_per_msg:
            c = c[:max_chars_per_msg] + f"\n...[上下文超限已截断，保留前 {max_chars_per_msg} 字]...\n" + c[-300:]
        out.append({**m, "content": c})
    return out


def chat(messages: list[dict], temperature: float = 0.3, max_tokens: int = 2000) -> str:
    """单轮对话，返回模型文本。

    直接用 requests 调 OpenAI 兼容接口：实测 openai SDK 的 httpx2 传输层
    与 WSL2 localhost 中继不兼容（502），requests 稳定可用。
    容错（2026-08-28 增强）：
    - 400「上下文超限」错误自动截断重试一次；
    - 5xx（502/503/504 等）与网络层异常（超时/连接失败）自动重试 2 次退避，
      避免无人值守任务因瞬时抖动直接中断。
    """
    ensure_vllm()
    msgs = messages
    for attempt in (0, 1, 2):
        payload = {"model": model_name(), "messages": msgs,
                   "temperature": temperature, "max_tokens": max_tokens,
                   # Qwen3.8: 关闭思考模式，直接输出结果（否则会先输出大段推理文本）
                   "chat_template_kwargs": {"enable_thinking": False}}
        try:
            r = requests.post(f"{base_url()}/chat/completions", json=payload, timeout=300)
        except requests.RequestException as e:
            if attempt < 2:
                wait = 3 * (attempt + 1)
                print(f"[llm] 请求异常（{e}），{wait}s 后重试（{attempt + 1}/2）")
                time.sleep(wait)
                continue
            raise RuntimeError(f"vLLM 请求失败: {e}") from e
        if r.status_code == 200:
            data = r.json()
            return data["choices"][0]["message"]["content"] or ""
        err = r.text[:400]
        # 404 模型不存在：多半是 vLLM / llama.cpp 切换导致 id 变了 → 重探一次再试
        if r.status_code == 404 and attempt == 0 and model_name(refresh=True):
            print(f"[llm] 模型 id 失配，已重新探测为 {model_name()}，重试")
            continue
        if r.status_code == 400 and ("context" in err.lower() or "max" in err.lower()
                                     or "token" in err.lower()):
            # 上下文超限：截断单条正文后重试一次（不无限重试，避免死循环）
            msgs = _trim_messages(messages)
            continue
        if r.status_code >= 500 and attempt < 2:
            wait = 3 * (attempt + 1)
            print(f"[llm] vLLM HTTP {r.status_code}（{err[:120]}），{wait}s 后重试（{attempt + 1}/2）")
            time.sleep(wait)
            continue
        raise RuntimeError(f"vLLM HTTP {r.status_code}: {r.text[:200]}")
    raise RuntimeError(f"vLLM HTTP 400（上下文超限，截断重试仍失败）: {r.text[:200]}")
