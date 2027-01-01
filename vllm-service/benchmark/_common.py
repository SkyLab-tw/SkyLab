"""Benchmark 共用：串流請求計時、百分位數與延遲統計。"""

from __future__ import annotations

import ipaddress
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from openai import AsyncOpenAI


@dataclass(frozen=True)
class StreamOutcome:
    """一次串流 chat completion 的量測結果（秒）。

    ``first_token_latency`` 是第一個產生的 token（content、reasoning、
    reasoning_content 或 tool_calls 任一），推理模型的 TTFT 因此不含
    「等推理結束」這段；``first_content_latency`` 另記第一個回答
    （content）token 的時間，兩者可能不同。
    """

    latency: float
    first_token_latency: float | None
    prompt_tokens: int
    completion_tokens: int
    text: str
    first_content_latency: float | None = None


def percentile(sorted_data: list[float], p: float) -> float:
    """以線性內插計算已排序資料的百分位數。"""
    if not sorted_data:
        return 0.0
    k = (len(sorted_data) - 1) * p / 100.0
    f = int(k)
    c = f + 1 if f + 1 < len(sorted_data) else f
    d = k - f
    return sorted_data[f] + d * (sorted_data[c] - sorted_data[f])


def latency_stats(values: list[float]) -> dict[str, float]:
    """回傳 avg/min/max/p50/p90/p95/p99；空清單全部為 0。"""
    if not values:
        return {key: 0.0 for key in ("avg", "min", "max", "p50", "p90", "p95", "p99")}
    ordered = sorted(values)
    return {
        "avg": sum(ordered) / len(ordered),
        "min": ordered[0],
        "max": ordered[-1],
        "p50": percentile(ordered, 50),
        "p90": percentile(ordered, 90),
        "p95": percentile(ordered, 95),
        "p99": percentile(ordered, 99),
    }


def _is_loopback_url(raw_url: str) -> bool:
    """判斷 URL 的主機是否為本機 loopback（localhost、127.0.0.0/8 或 ::1）。"""
    hostname = urlparse(raw_url.strip()).hostname
    if not hostname:
        return False
    hostname = hostname.lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _create_openai_client(base_url: str, api_key: str, timeout: float) -> AsyncOpenAI:
    """建立 benchmark 用的 AsyncOpenAI 客戶端。

    關閉 SDK 內建重試（max_retries=0），只留呼叫端的外層重試：SDK 的
    退避會被算進 TTFT 與延遲，實際請求數也會比外層宣稱的多。
    base URL 是 loopback 時傳入 trust_env=False 的 SDK 預設 httpx client，
    避免為了下載模型而設的 HTTP_PROXY 把本機請求送去代理（見 core/engine.py）；
    用 DefaultAsyncHttpxClient 而非裸 httpx.AsyncClient，是為了保留 SDK
    預設的連線池上限（1000／keepalive 100）與 follow_redirects，壓測高併發
    時不會被 httpx 預設的 100 條連線卡住。
    """
    # 延後匯入，讓 --help 與設定解析不必先裝 openai
    from openai import AsyncOpenAI

    if _is_loopback_url(base_url):
        from openai import DefaultAsyncHttpxClient

        return AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(trust_env=False, timeout=timeout),
        )
    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
        max_retries=0,
    )


def _delta_field(delta: object, name: str) -> object:
    """取 delta 的欄位，支援 SDK 物件與 dict 兩種形狀；缺欄位回傳 None。"""
    if isinstance(delta, dict):
        return delta.get(name)
    return getattr(delta, name, None)


async def stream_chat(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    max_tokens: int,
    temperature: float,
) -> StreamOutcome:
    """送出一個串流請求並量測 TTFT／端到端延遲；錯誤直接往上拋。

    usage 取自最後一個 chunk（stream_options.include_usage）；上游沒回 usage 時
    以「字元數 // 4」粗估 token 數。TTFT 從第一個產生的 token 算起，含
    reasoning／reasoning_content／tool_calls；text 只收 content。
    """
    start = time.perf_counter()
    first_token_at: float | None = None
    first_content_at: float | None = None
    parts: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0

    stream = await client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        stream=True,
        stream_options={"include_usage": True},
    )
    async for chunk in stream:
        if chunk.choices:
            delta = chunk.choices[0].delta
            content = _delta_field(delta, "content")
            if first_token_at is None and (
                content
                or _delta_field(delta, "reasoning")
                or _delta_field(delta, "reasoning_content")
                or _delta_field(delta, "tool_calls")
            ):
                first_token_at = time.perf_counter()
            if isinstance(content, str) and content:
                if first_content_at is None:
                    first_content_at = time.perf_counter()
                parts.append(content)
        usage = getattr(chunk, "usage", None)
        if usage:
            prompt_tokens = usage.prompt_tokens
            completion_tokens = usage.completion_tokens

    end = time.perf_counter()
    text = "".join(parts)
    if completion_tokens == 0:
        completion_tokens = max(1, len(text) // 4)
    if prompt_tokens == 0:
        prompt_tokens = sum(len(str(m.get("content", ""))) // 4 for m in messages)

    return StreamOutcome(
        latency=end - start,
        first_token_latency=(first_token_at - start) if first_token_at is not None else None,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        text=text,
        first_content_latency=(
            (first_content_at - start) if first_content_at is not None else None
        ),
    )
