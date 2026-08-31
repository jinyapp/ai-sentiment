"""本地模型智能客户端（agent 手册工具，非流水线运行依赖）。

注意：本模块不参与 pipeline 自动运行（无任何运行路径 import 它），仅供 agent
在会话中按需调用；流水线实际推理走 llm.py。移动/删除前请先确认无引用。

对 agent 提供 `smart_chat(messages)`，屏蔽本地 vLLM 的上下文限制：
- 自动估算输入 token；
- 超过 100K 自动压缩上下文（摘要老消息 / 截断超长单条 / 丢弃旧历史）；
- 单条任务超过限制时自动 map-reduce；
- 路由层返回 413/500 时自动压缩重试。

用法:
    from llm_client import smart_chat
    text = smart_chat(messages, max_output=2000)
"""
from __future__ import annotations

import json
import re
from typing import Callable, Iterable

# 复用底层 raw chat（自动唤醒 vLLM）
from llm import chat as _raw_chat, ensure_vllm

# 本地模型上下文参数（与 vLLM 服务 --max-model-len 65536 对齐，实测 64K 非 128K）
MAX_SEQ_LEN = 65_536         # 模型最大序列长度（vllm.service --max-model-len 65536）
OUTPUT_RESERVE = 8_192         # 预留给输出的 buffer（含开销）
MAX_INPUT_TOKENS = 50_000      # 工具端硬上限，超过即压缩（留足输出余量）
MAX_OUTPUT_TOKENS = 8_000      # 单条最大输出


def _estimate_tokens(text: str) -> int:
    """快速估算 token 数（中文≈1字/token，英文≈1词/1.3 token）。"""
    if not text:
        return 0
    # 简单启发：中文字符 + 英文单词数 * 1.3
    cn_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    en_words = len(re.findall(r"[a-zA-Z]+", text))
    others = len(text) - cn_chars - en_words
    return int(cn_chars + en_words * 1.3 + others * 0.5) + 1


def _count_messages(messages: list[dict]) -> int:
    return sum(_estimate_tokens(m.get("content", "")) for m in messages)


def _compress_long_message(content: str, max_chars: int = 6000) -> str:
    """对超长单条用户消息做截断 + 提示。"""
    if len(content) <= max_chars:
        return content
    kept = content[:max_chars]
    tail = content[-500:] if len(content) > max_chars + 500 else ""
    return f"{kept}\n... [内容已截断，保留前 {max_chars} 字与尾部 {len(tail)} 字] ...\n{tail}"


def _summarize_old_messages(messages: list[dict], keep_recent: int = 2) -> list[dict]:
    """保留最近 N 条消息，把更早的消息压缩成一段摘要。"""
    if len(messages) <= keep_recent + 1:
        return messages

    system_msg = messages[0] if messages and messages[0].get("role") == "system" else None
    body = messages[1:] if system_msg else messages

    keep = body[-keep_recent:] if keep_recent > 0 else []
    old = body[:-keep_recent] if keep_recent > 0 else body

    # 把旧消息拼接成文本，让模型自己摘要（轻量调用）
    old_text = "\n".join(f"{m['role']}: {m.get('content', '')[:200]}" for m in old)
    prompt = (
        "请用 200 字以内概括以下对话历史的核心信息，不要遗漏关键事实：\n" + old_text
    )
    try:
        summary = _raw_chat(
            [{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=500,
        )
    except Exception:
        summary = "（历史消息已省略）"

    compressed = [{"role": "user", "content": f"[历史上下文摘要]\n{summary}"}]
    result = ([system_msg] if system_msg else []) + compressed + keep
    return result


def _fit_messages(messages: list[dict], max_input: int = MAX_INPUT_TOKENS) -> list[dict]:
    """把 messages 压缩到 max_input token 以内。"""
    # 1. 单条过长则截断
    new_msgs = []
    for m in messages:
        content = m.get("content", "")
        if _estimate_tokens(content) > max_input // 4:  # 单条超过 1/4 上限则截断
            content = _compress_long_message(content, max_chars=max_input // 2)
        new_msgs.append({"role": m["role"], "content": content})

    # 2. 整体仍超则摘要老消息
    while _count_messages(new_msgs) > max_input and len(new_msgs) > 3:
        new_msgs = _summarize_old_messages(new_msgs, keep_recent=max(1, len(new_msgs) // 2 - 1))

    # 3. 兜底：直接截断最旧消息
    while _count_messages(new_msgs) > max_input and len(new_msgs) > 2:
        new_msgs = [new_msgs[0]] + new_msgs[2:]

    return new_msgs


def smart_chat(
    messages: list[dict],
    *,
    temperature: float = 0.3,
    max_output: int = 2000,
    auto_compress: bool = True,
) -> str:
    """智能 chat 入口：自动处理上下文长度。"""
    max_output = min(max_output, MAX_OUTPUT_TOKENS)

    if auto_compress:
        messages = _fit_messages(messages)

    try:
        return _raw_chat(messages, temperature=temperature, max_tokens=max_output)
    except RuntimeError as e:
        err = str(e)
        if "413" in err or "500" in err or "context" in err.lower():
            # 路由层/模型因上下文报错：再压一次，更激进
            messages = _fit_messages(messages, max_input=MAX_INPUT_TOKENS // 2)
            return _raw_chat(messages, temperature=temperature, max_tokens=max_output)
        raise


def _split_text(text: str, chunk_size: int = 3000, overlap: int = 200) -> list[str]:
    """按字符切分长文本，相邻块有重叠。"""
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        start += chunk_size - overlap
    return chunks


def map_reduce(
    items: list[str],
    map_prompt_template: str,
    reduce_prompt: str,
    *,
    temperature: float = 0.3,
    max_output: int = 2000,
) -> str:
    """通用 map-reduce：对大量文本先分块处理，再合并汇总。

    Args:
        items: 待处理的文本条目（如 100 篇帖子摘要）。
        map_prompt_template: 单条处理 prompt，必须包含 {item} 占位符。
        reduce_prompt: 合并所有 map 结果后执行的 prompt。
    """
    ensure_vllm()
    map_results = []

    # 控制每个 map 任务的输入规模，单任务不超过 8K token
    for i, item in enumerate(items, 1):
        if _estimate_tokens(item) > 6000:
            item = _compress_long_message(item, 5000)
        prompt = map_prompt_template.format(item=item)
        messages = [{"role": "user", "content": prompt}]
        # 继续切分到 fit
        messages = _fit_messages(messages, max_input=8_000)
        print(f"[map_reduce] map {i}/{len(items)} ...")
        result = _raw_chat(messages, temperature=temperature, max_tokens=800)
        map_results.append(result)

    # reduce 阶段：把 map 结果拼接，超长则摘要压缩
    combined = "\n\n".join(map_results)
    while _estimate_tokens(combined) > MAX_INPUT_TOKENS - 4000:
        # 太长时先让模型把前半部分摘要
        half = combined[: len(combined) // 2]
        rest = combined[len(combined) // 2 :]
        summary = _raw_chat(
            [{"role": "user", "content": f"请压缩以下内容为 500 字以内摘要：\n{half}"}],
            temperature=0.2,
            max_tokens=600,
        )
        combined = summary + "\n\n" + rest

    reduce_messages = [
        {"role": "user", "content": f"{reduce_prompt}\n\n{combined}"},
    ]
    reduce_messages = _fit_messages(reduce_messages)
    return _raw_chat(reduce_messages, temperature=temperature, max_tokens=max_output)


def chunk_summarize(
    long_text: str,
    chunk_size: int = 4000,
    instruction: str = "请总结以下内容的要点：",
) -> str:
    """长文本分块摘要后再汇总。"""
    chunks = _split_text(long_text, chunk_size=chunk_size)
    summaries = []
    for i, chunk in enumerate(chunks, 1):
        print(f"[chunk_summarize] {i}/{len(chunks)}")
        messages = [{"role": "user", "content": f"{instruction}\n\n{chunk}"}]
        messages = _fit_messages(messages)
        summaries.append(_raw_chat(messages, max_tokens=800, temperature=0.3))
    final_prompt = "请根据以下各段摘要，生成一份整体摘要：\n\n" + "\n\n".join(summaries)
    final_messages = _fit_messages([{"role": "user", "content": final_prompt}])
    return _raw_chat(final_messages, max_tokens=2000, temperature=0.3)


# 兼容旧接口，让已有代码无需改动即可使用智能压缩
if __name__ == "__main__":
    # 简单自测
    msgs = [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "请总结今天的新闻。"},
    ]
    print(smart_chat(msgs))
