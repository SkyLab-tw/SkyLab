"""對公開 API 的低階探測：完整 status、單一請求、點數換算。"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from .core import DEFAULT_PROMPT, Credential, RemoteAPIError

# 與後端 quota_policy 一致：每個模型每分鐘最多用 20 點，點數以千分之一點計
BASE_POINTS = 20
POINT_SCALE = 1000
# 要模型寫很長的回答，生成才會持續夠久（max_tokens 決定在哪裡截斷）
LONG_PROMPT = (
    "Write a very long, detailed essay about the history of computing. "
    "Keep writing new paragraphs and do not stop before the length limit."
)


def call_cost(limit: int | None) -> int:
    """呼叫一次模型扣幾點（千分之一點）；不限（None）扣 0，下線（0）不可呼叫。"""
    if limit is None:
        return 0
    if limit <= 0:
        raise ValueError("offline model has no call cost")
    return max(1, BASE_POINTS * POINT_SCALE // limit)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class ModelStatus:
    model: str
    limit: int | None
    current: int
    remaining: int | None


@dataclass(frozen=True)
class AccountStatus:
    """/rate-limit/status 的完整內容；點數欄位是整數點，模型欄位是該模型的次數。"""

    source: str
    limit_per_minute: int | None
    current_usage: int
    remaining: int | None
    max_in_progress: int | None
    in_progress: int
    disabled: bool
    error: str | None
    models: Mapping[str, ModelStatus] = field(default_factory=dict)

    @property
    def is_admin(self) -> bool:
        return self.source == "admin"

    @property
    def budget(self) -> int | None:
        """每分鐘點數換成千分之一點；無限為 None。"""
        if self.limit_per_minute is None:
            return None
        return self.limit_per_minute * POINT_SCALE

    def model_status(self, model: str) -> ModelStatus | None:
        return self.models.get(model.lower())

    def limited_models(self) -> list[ModelStatus]:
        """每人有次數上限（N > 0）的模型，依 N 由小到大。"""
        return sorted(
            (m for m in self.models.values() if m.limit is not None and m.limit > 0),
            key=lambda m: (m.limit, m.model.lower()),
        )

    def used_candidates(self) -> list[int]:
        """符合 status 全部欄位的「已用點數（千分之一點）」。

        status 只回整數點與換算後的次數，已用點數要由它們反推；通常只有一個值。
        帳號點數無限時沒有意義，回傳空 list。
        """
        budget = self.budget
        if budget is None:
            return []
        low = self.current_usage * POINT_SCALE
        found: list[int] = []
        for used in range(low, low + POINT_SCALE):
            left = max(0, budget - used)
            if self.remaining != left // POINT_SCALE:
                continue
            for item in self.models.values():
                if item.limit is None or item.limit <= 0:
                    continue
                cost = call_cost(item.limit)
                if item.current != used // cost or item.remaining != left // cost:
                    break
            else:
                found.append(used)
        return found

    def is_clean(self) -> bool:
        """點數視窗乾淨：沒有已用點數（模型次數也都是 0）。"""
        if self.limit_per_minute is None:
            return True
        if self.current_usage != 0:
            return False
        return all(
            m.current == 0
            for m in self.models.values()
            if m.limit is not None and m.limit > 0
        )


def parse_status(body: Any, *, label: str) -> AccountStatus:
    if not isinstance(body, dict):
        raise RemoteAPIError(f"{label} returned invalid JSON")
    limit = body.get("limit_per_minute")
    source = body.get("source")
    in_progress = body.get("in_progress")
    usage = body.get("current_usage")
    if not isinstance(source, str) or not _is_int(usage) or not _is_int(in_progress):
        raise RemoteAPIError(f"{label}: status is missing required fields")
    for name in ("limit_per_minute", "remaining", "max_in_progress"):
        value = body.get(name)
        if value is not None and not _is_int(value):
            raise RemoteAPIError(f"{label}: status field {name} is not an integer")
    models: dict[str, ModelStatus] = {}
    items = body.get("model_limits")
    if not isinstance(items, list):
        raise RemoteAPIError(f"{label}: status is missing model_limits")
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("model"), str):
            raise RemoteAPIError(f"{label}: invalid model_limits entry")
        item_limit, current, left = (
            item.get("limit"),
            item.get("current"),
            item.get("remaining"),
        )
        if (item_limit is not None and not _is_int(item_limit)) or not _is_int(current):
            raise RemoteAPIError(f"{label}: invalid model_limits entry")
        if left is not None and not _is_int(left):
            raise RemoteAPIError(f"{label}: invalid model_limits entry")
        models[item["model"].lower()] = ModelStatus(
            item["model"], item_limit, current, left
        )
    return AccountStatus(
        source=source,
        limit_per_minute=limit,
        current_usage=usage,
        remaining=body.get("remaining"),
        max_in_progress=body.get("max_in_progress"),
        in_progress=in_progress,
        disabled=bool(body.get("disabled")),
        error=body.get("error") if isinstance(body.get("error"), str) else None,
        models=models,
    )


async def read_status(
    client: httpx.AsyncClient, proxy_url: str, credential: Credential
) -> AccountStatus:
    label = f"key {credential.index:02d} rate-limit status"
    try:
        response = await client.get(
            f"{proxy_url}/rate-limit/status",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {credential.value}",
            },
        )
    except httpx.HTTPError as exc:
        raise RemoteAPIError(f"{label} failed: {type(exc).__name__}") from exc
    if response.status_code != 200:
        raise RemoteAPIError(f"{label} returned HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError as exc:
        raise RemoteAPIError(f"{label} returned invalid JSON") from exc
    return parse_status(body, label=label)


@dataclass(frozen=True)
class Call:
    """一次生成請求的結果；傳輸錯誤時 status 為 None、exception 是例外名稱。"""

    status: int | None
    elapsed: float
    body: Any = None
    retry_after: int | None = None
    completed: bool = False
    exception: str | None = None

    @property
    def detail(self) -> dict[str, Any]:
        detail = self.body.get("detail") if isinstance(self.body, dict) else None
        return detail if isinstance(detail, dict) else {}

    @property
    def error_code(self) -> str | None:
        error = self.body.get("error") if isinstance(self.body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        return code if isinstance(code, str) else None

    @property
    def scope(self) -> str | None:
        scope = self.detail.get("scope")
        return scope if isinstance(scope, str) else None


def chat_payload(
    model: str, *, max_tokens: int, stream: bool, prompt: str = DEFAULT_PROMPT
) -> dict[str, Any]:
    # 代理會快取完全相同的請求並瞬間重放；每次加隨機前綴，確保測到的是真的生成
    nonce = uuid.uuid4().hex
    return {
        "model": model,
        "messages": [{"role": "user", "content": f"[run {nonce}] {prompt}"}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": stream,
    }


def _retry_after(response: httpx.Response) -> int | None:
    try:
        return int(response.headers.get("retry-after", ""))
    except ValueError:
        return None


async def call_chat(
    client: httpx.AsyncClient,
    proxy_url: str,
    credential: Credential,
    payload: Mapping[str, Any] | None = None,
    *,
    content: bytes | None = None,
) -> Call:
    """送一個 /chat/completions；``content`` 給壞 JSON 用。串流會讀到結束。"""
    started = time.perf_counter()
    headers = {
        "Authorization": f"Bearer {credential.value}",
        "Content-Type": "application/json",
    }
    body = content if content is not None else json.dumps(payload).encode()
    stream = bool(payload and payload.get("stream")) and content is None
    headers["Accept"] = "text/event-stream" if stream else "application/json"
    try:
        async with client.stream(
            "POST", f"{proxy_url}/chat/completions", headers=headers, content=body
        ) as response:
            raw = await response.aread()
            parsed: Any = None
            try:
                parsed = json.loads(raw) if raw.strip() else None
            except ValueError:
                parsed = None
            done = response.status_code == 200 and (
                b"data: [DONE]" in raw if stream else isinstance(parsed, dict)
            )
            return Call(
                status=response.status_code,
                elapsed=time.perf_counter() - started,
                body=parsed,
                retry_after=_retry_after(response),
                completed=done,
            )
    except httpx.HTTPError as exc:
        return Call(None, time.perf_counter() - started, exception=type(exc).__name__)


@dataclass(frozen=True)
class Chunk:
    """收到的一段 raw bytes 與收到的時間（距請求送出的秒數）。"""

    at: float
    data: bytes


@dataclass(frozen=True)
class TimedResponse:
    """逐段記錄時間的回應：headers 何時到、每段資料何時到。"""

    status: int | None
    headers_at: float | None
    chunks: tuple[Chunk, ...]
    finished_at: float
    retry_after: int | None = None
    exception: str | None = None
    # 讀到想要的位置就主動斷線（keepalive.disconnect 用）
    aborted: bool = False

    @property
    def raw(self) -> bytes:
        return b"".join(chunk.data for chunk in self.chunks)


async def timed_request(
    client: httpx.AsyncClient,
    proxy_url: str,
    credential: Credential,
    payload: Mapping[str, Any],
    *,
    stop_when: Callable[[bytes], bool] | None = None,
) -> TimedResponse:
    """用串流 API 讀 raw bytes（非串流請求也一樣），記錄 headers 與每段資料的時間。

    ``stop_when`` 收到「目前為止的全部 bytes」，回傳 True 就立刻關閉連線。
    """
    started = time.perf_counter()
    stream = bool(payload.get("stream"))
    headers = {
        "Accept": "text/event-stream" if stream else "application/json",
        "Authorization": f"Bearer {credential.value}",
        "Content-Type": "application/json",
    }
    chunks: list[Chunk] = []
    headers_at: float | None = None
    status: int | None = None
    retry_after: int | None = None
    aborted = False
    try:
        async with client.stream(
            "POST",
            f"{proxy_url}/chat/completions",
            headers=headers,
            content=json.dumps(payload).encode(),
        ) as response:
            headers_at = time.perf_counter() - started
            status = response.status_code
            retry_after = _retry_after(response)
            seen = b""
            async for data in response.aiter_raw():
                if not data:
                    continue
                chunks.append(Chunk(time.perf_counter() - started, data))
                seen += data
                if stop_when is not None and stop_when(seen):
                    aborted = True
                    break
    except httpx.HTTPError as exc:
        return TimedResponse(
            status,
            headers_at,
            tuple(chunks),
            time.perf_counter() - started,
            retry_after,
            type(exc).__name__,
        )
    return TimedResponse(
        status,
        headers_at,
        tuple(chunks),
        time.perf_counter() - started,
        retry_after,
        aborted=aborted,
    )
