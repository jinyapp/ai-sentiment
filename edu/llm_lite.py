"""极简本地 LLM 客户端（OpenAI 兼容），只为 edu 子系统服务。

与 pipeline/llm.py 的区别：不负责唤醒 WSL，只做「探测模型 id + 稳健重试」，
并兼容两种 /v1/models 返回结构（vLLM 的 data[] 与 llama.cpp 的 models[]）。
"""
from __future__ import annotations

import json
import os
import re
import time

import requests

from . import config

_UA = {"Content-Type": "application/json"}


def model_id(refresh: bool = False) -> str:
    env = os.environ.get("LLM_MODEL", "").strip()
    if env and not refresh:
        return env
    try:
        r = requests.get(f"{config.llm_base()}/models", timeout=6)
        if r.status_code == 200:
            d = r.json()
            for key in ("data", "models"):
                arr = d.get(key) or []
                if arr:
                    return arr[0].get("id") or arr[0].get("model") or arr[0].get("name") or ""
    except Exception:
        pass
    return env


def available() -> bool:
    try:
        return requests.get(f"{config.llm_base()}/models", timeout=5).status_code == 200
    except Exception:
        return False


def chat(messages: list[dict], temperature: float = 0.1, max_tokens: int = 1500) -> str:
    payload = {"model": model_id(), "messages": messages,
               "temperature": temperature, "max_tokens": max_tokens,
               "chat_template_kwargs": {"enable_thinking": False}}
    last = ""
    for attempt in range(3):
        try:
            r = requests.post(f"{config.llm_base()}/chat/completions",
                              json=payload, timeout=300, headers=_UA)
        except requests.RequestException as e:
            last = str(e)
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 200:
            return r.json()["choices"][0]["message"]["content"] or ""
        if r.status_code == 404 and attempt == 0:
            payload["model"] = model_id(refresh=True)
            continue
        last = f"HTTP {r.status_code}: {r.text[:200]}"
        if r.status_code >= 500:
            time.sleep(3 * (attempt + 1))
            continue
        break
    raise RuntimeError(f"LLM 调用失败：{last}")


def chat_json(messages: list[dict], temperature: float = 0.1, max_tokens: int = 1500):
    """要求模型输出 JSON，容忍 ```json 包裹与前后废话。"""
    text = chat(messages, temperature, max_tokens)
    m = re.search(r"[\[{].*[\]}]", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
