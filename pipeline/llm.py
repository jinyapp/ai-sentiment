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

import requests

VLLM_URL = os.environ.get("LLM_BASE_URL", "http://localhost:8000/v1").rstrip("/")
# 环境变量优先；留空则由 model_name() 在首次调用时向 /v1/models 探测
MODEL = os.environ.get("LLM_MODEL", "").strip()


def model_name(refresh: bool = False) -> str:
    """返回服务端真实可用的模型 id（探测失败时退回环境变量/空串）。"""
    global MODEL
    if MODEL and not refresh:
        return MODEL
    try:
        r = requests.get(f"{VLLM_URL}/models", timeout=5)
        if r.status_code == 200:
            data = r.json().get("data") or []
            if data:
                MODEL = data[0].get("id") or ""
    except Exception:
        pass
    return MODEL


def _probe() -> bool:
    try:
        r = requests.get(f"{VLLM_URL}/models", timeout=5)
        return r.status_code == 200
    except Exception:
        return False


def ensure_vllm(timeout: int = 420) -> bool:
    """确保 vLLM 就绪：唤醒 WSL → 若服务被停则拉起 → 轮询端口等待。

    LLM_NO_WAKE=1：只探针、不唤醒，未就绪立刻抛错。用于「wsl.exe 被安全策略
    拦截」或「不想为一个可选步骤占 7 分钟」的场景（2026-11-16 事件聚合踩过：
    12 个事件每个卡 420s 等待，整批被拖死）。调用方本来就把 LLM 失败当成
    「本轮不落聚合结论」的可恢复错误，快速失败更划算。
    """
    if _probe():
        return True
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
        if _probe():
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
            r = requests.post(f"{VLLM_URL}/chat/completions", json=payload, timeout=300)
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
