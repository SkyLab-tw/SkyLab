"""對公開 API 的請求、/models、/rate-limit/status 與壓測前後檢查。"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from .core import (
    ADMIN_PER_KEY,
    DEFAULT_PROMPT,
    MAX_IN_PROGRESS_CAP,
    POSTFLIGHT_POLL_SECONDS,
    POSTFLIGHT_WAIT_SECONDS,
    Credential,
    LoadCase,
    RemoteAPIError,
    RequestCancelled,
    RequestResult,
)


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _usage_fields(usage: Any) -> tuple[int | None, int | None, int | None]:
    if not isinstance(usage, dict):
        return None, None, None
    return (
        _int_or_none(usage.get("prompt_tokens")),
        _int_or_none(usage.get("completion_tokens")),
        _int_or_none(usage.get("total_tokens")),
    )


def _finish_reason(value: Any) -> str | None:
    if value is None:
        return None
    return (
        value
        if value in ("stop", "length", "tool_calls", "function_call", "content_filter")
        else "other"
    )


def _not_sent(case: LoadCase, index: int, arrival_rpm: float) -> RequestResult:
    return RequestResult(
        sequence=case.sequence,
        model=case.model,
        stream=case.stream,
        key_index=case.credential.index,
        status_code=None,
        ok=False,
        error="not_sent",
        error_detail=None,
        duration_ms=None,
        ttft_ms=None,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        request_id=None,
        scheduled_ms=round(index * 60000 / arrival_rpm),
    )


def _result(
    *,
    case: LoadCase,
    status_code: int | None,
    ok: bool,
    error: str | None,
    error_detail: str | None,
    started_at: float,
    ttft_ms: int | None = None,
    usage: Any = None,
    request_id: str | None = None,
    finish_reason: str | None = None,
    retry_after: int | None = None,
    rejection_scope: str | None = None,
) -> RequestResult:
    prompt_tokens, completion_tokens, total_tokens = _usage_fields(usage)
    return RequestResult(
        sequence=case.sequence,
        model=case.model,
        stream=case.stream,
        key_index=case.credential.index,
        status_code=status_code,
        ok=ok,
        error=error,
        error_detail=error_detail,
        duration_ms=max(0, int((time.perf_counter() - started_at) * 1000)),
        ttft_ms=ttft_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        request_id=request_id,
        finish_reason=finish_reason,
        truncated=finish_reason == "length",
        retry_after=retry_after,
        rejection_scope=rejection_scope,
    )


def _rejection_fields(response: httpx.Response) -> dict[str, Any]:
    """Retry-After 與 429 的 detail.scope；回應內容不完整時留空。"""
    try:
        retry_after: int | None = int(response.headers.get("retry-after", ""))
    except ValueError:
        retry_after = None
    scope = None
    if response.status_code == 429:
        try:
            detail = response.json().get("detail")
        except (AttributeError, ValueError):
            detail = None
        if isinstance(detail, dict) and isinstance(detail.get("scope"), str):
            scope = detail["scope"]
    return {"retry_after": retry_after, "rejection_scope": scope}


def _request_payload(
    model: str, *, stream: bool, max_tokens: int, prompt: str = DEFAULT_PROMPT
) -> dict[str, Any]:
    # 代理會快取完全相同的請求並瞬間重放；每次加隨機前綴，確保測到的是真的生成
    # （報告仍對原始 prompt 記指紋，見 load.build_report）。
    nonce = uuid.uuid4().hex
    return {
        "model": model,
        "messages": [{"role": "user", "content": f"[run {nonce}] {prompt}"}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": stream,
    }


async def _request_one(
    client: httpx.AsyncClient,
    proxy_url: str,
    case: LoadCase,
    *,
    max_tokens: int,
    secrets: Sequence[str],
    prompt: str = DEFAULT_PROMPT,
) -> RequestResult:
    started_at = time.perf_counter()
    headers = {
        "Accept": "text/event-stream" if case.stream else "application/json",
        "Authorization": f"Bearer {case.credential.value}",
        "Content-Type": "application/json",
    }
    payload = _request_payload(
        case.model, stream=case.stream, max_tokens=max_tokens, prompt=prompt
    )
    # Keep partial stream evidence even when transport fails after first output.
    first_token_ms: int | None = None
    usage: Any = None
    request_id: str | None = None
    finish_reason: str | None = None
    status_code: int | None = None

    try:
        if not case.stream:
            response = await client.post(
                f"{proxy_url}/chat/completions",
                headers=headers,
                json=payload,
            )
            request_id = response.headers.get("x-request-id")
            status_code = response.status_code
            if response.status_code != 200:
                return _result(
                    case=case,
                    status_code=response.status_code,
                    ok=False,
                    error=f"http_{response.status_code}",
                    error_detail=None,
                    started_at=started_at,
                    request_id=request_id,
                    finish_reason=finish_reason,
                    **_rejection_fields(response),
                )
            try:
                body = response.json()
            except ValueError:
                return _result(
                    case=case,
                    status_code=response.status_code,
                    ok=False,
                    error="invalid_response",
                    error_detail="response_not_json",
                    started_at=started_at,
                    request_id=request_id,
                    finish_reason=finish_reason,
                )
            choices = body.get("choices") if isinstance(body, dict) else None
            usage = body.get("usage") if isinstance(body, dict) else None
            first_choice = choices[0] if isinstance(choices, list) and choices else None
            if isinstance(first_choice, dict):
                finish_reason = _finish_reason(first_choice.get("finish_reason"))
            if (
                not isinstance(first_choice, dict)
                or not isinstance(first_choice.get("message"), dict)
                or not isinstance(usage, dict)
                or not any(
                    first_choice["message"].get(key) not in (None, "", [])
                    for key in (
                        "content",
                        "tool_calls",
                        "function_call",
                        "reasoning_content",
                        "reasoning",
                    )
                )
            ):
                return _result(
                    case=case,
                    status_code=response.status_code,
                    ok=False,
                    error="invalid_response",
                    error_detail="choices_or_usage_missing",
                    started_at=started_at,
                    request_id=request_id,
                    finish_reason=finish_reason,
                )
            return _result(
                case=case,
                status_code=response.status_code,
                ok=True,
                error=None,
                error_detail=None,
                started_at=started_at,
                usage=usage,
                request_id=request_id,
                finish_reason=finish_reason,
            )

        saw_done = False
        saw_content = False
        async with client.stream(
            "POST",
            f"{proxy_url}/chat/completions",
            headers=headers,
            json=payload,
        ) as response:
            request_id = response.headers.get("x-request-id")
            status_code = response.status_code
            if response.status_code != 200:
                await response.aread()
                return _result(
                    case=case,
                    status_code=response.status_code,
                    ok=False,
                    error=f"http_{response.status_code}",
                    error_detail=None,
                    started_at=started_at,
                    request_id=request_id,
                    finish_reason=finish_reason,
                    **_rejection_fields(response),
                )

            async for line in response.aiter_lines():
                line = line.strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    saw_done = True
                    break
                try:
                    event = json.loads(data)
                except (TypeError, ValueError):
                    return _result(
                        case=case,
                        status_code=response.status_code,
                        ok=False,
                        error="invalid_response",
                        error_detail="stream_event_not_json",
                        started_at=started_at,
                        ttft_ms=first_token_ms,
                        usage=usage,
                        request_id=request_id,
                        finish_reason=finish_reason,
                    )
                if not isinstance(event, dict):
                    continue
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                choices = event.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                first_choice = choices[0]
                if not isinstance(first_choice, dict):
                    continue
                finish_reason = (
                    _finish_reason(first_choice.get("finish_reason")) or finish_reason
                )
                delta = first_choice.get("delta")
                if isinstance(delta, dict) and any(
                    delta.get(key) not in (None, "", [])
                    for key in (
                        "content",
                        "tool_calls",
                        "function_call",
                        "reasoning_content",
                        "reasoning",
                    )
                ):
                    saw_content = True
                    if first_token_ms is None:
                        first_token_ms = max(
                            0, int((time.perf_counter() - started_at) * 1000)
                        )

            if not saw_done:
                return _result(
                    case=case,
                    status_code=response.status_code,
                    ok=False,
                    error="invalid_response",
                    error_detail="stream_done_missing",
                    started_at=started_at,
                    ttft_ms=first_token_ms,
                    usage=usage,
                    request_id=request_id,
                    finish_reason=finish_reason,
                )
            if not saw_content or not isinstance(usage, dict):
                return _result(
                    case=case,
                    status_code=response.status_code,
                    ok=False,
                    error="invalid_response",
                    error_detail="stream_content_or_usage_missing",
                    started_at=started_at,
                    ttft_ms=first_token_ms,
                    usage=usage,
                    request_id=request_id,
                    finish_reason=finish_reason,
                )
            return _result(
                case=case,
                status_code=response.status_code,
                ok=True,
                error=None,
                error_detail=None,
                started_at=started_at,
                ttft_ms=first_token_ms,
                usage=usage,
                request_id=request_id,
                finish_reason=finish_reason,
            )
    except asyncio.CancelledError:
        raise RequestCancelled(
            _result(
                case=case,
                status_code=status_code,
                ok=False,
                error="cancelled",
                error_detail=None,
                started_at=started_at,
                ttft_ms=first_token_ms,
                usage=usage,
                request_id=request_id,
                finish_reason=finish_reason,
            )
        ) from None
    except httpx.TimeoutException:
        return _result(
            case=case,
            status_code=None,
            ok=False,
            error="timeout",
            error_detail="request_timeout",
            started_at=started_at,
            ttft_ms=first_token_ms,
            usage=usage,
            request_id=request_id,
            finish_reason=finish_reason,
        )
    except httpx.HTTPError as exc:
        detail = type(exc).__name__
        for secret in secrets:
            detail = detail.replace(secret, "<redacted>")
        return _result(
            case=case,
            status_code=None,
            ok=False,
            error="transport_error",
            error_detail=detail,
            started_at=started_at,
            ttft_ms=first_token_ms,
            usage=usage,
            request_id=request_id,
            finish_reason=finish_reason,
        )
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
        detail = type(exc).__name__
        for secret in secrets:
            detail = detail.replace(secret, "<redacted>")
        return _result(
            case=case,
            status_code=None,
            ok=False,
            error="client_error",
            error_detail=detail,
            started_at=started_at,
            ttft_ms=first_token_ms,
            usage=usage,
            request_id=request_id,
            finish_reason=finish_reason,
        )


async def _fetch_models(
    client: httpx.AsyncClient,
    proxy_url: str,
    credential: Credential,
) -> tuple[str, ...]:
    try:
        response = await client.get(
            f"{proxy_url}/models",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {credential.value}",
            },
        )
    except httpx.TimeoutException as exc:
        raise RemoteAPIError(
            f"key {credential.index:02d} model discovery timed out"
        ) from exc
    except httpx.HTTPError as exc:
        raise RemoteAPIError(
            f"key {credential.index:02d} model discovery failed: {type(exc).__name__}"
        ) from exc

    if response.status_code != 200:
        raise RemoteAPIError(
            f"key {credential.index:02d} model discovery returned HTTP {response.status_code}"
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise RemoteAPIError(
            f"key {credential.index:02d} model discovery returned invalid JSON"
        ) from exc
    items = body.get("data") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise RemoteAPIError(
            f"key {credential.index:02d} model discovery is missing data"
        )
    models: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip() and model_id not in models:
            models.append(model_id)
    if not models:
        raise RemoteAPIError(f"key {credential.index:02d} returned no models")
    return tuple(models)


async def preflight_models(
    client: httpx.AsyncClient,
    proxy_url: str,
    credentials: Sequence[Credential],
) -> tuple[str, ...]:
    """Validate every key and require a consistent public model catalogue."""
    expected: tuple[str, ...] | None = None
    expected_set: set[str] = set()
    for credential in credentials:
        models = await _fetch_models(client, proxy_url, credential)
        model_set = set(models)
        if expected is None:
            expected = models
            expected_set = model_set
        elif model_set != expected_set:
            raise RemoteAPIError(
                f"key {credential.index:02d} exposes a different model catalogue"
            )
    if expected is None:
        raise RemoteAPIError("model discovery returned no credentials")
    return expected


async def fetch_status(
    client: httpx.AsyncClient,
    proxy_url: str,
    credential: Credential,
) -> dict[str, Any]:
    """帳號額度狀態（不消耗額度）；只保留報告要用的欄位。"""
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
    if not isinstance(body, dict):
        raise RemoteAPIError(f"{label} returned invalid JSON")
    limits = body.get("model_limits")
    return {
        "source": body.get("source"),
        "limit_per_minute": body.get("limit_per_minute"),
        "current_usage": body.get("current_usage"),
        "remaining": body.get("remaining"),
        "max_in_progress": body.get("max_in_progress"),
        "in_progress": body.get("in_progress"),
        "disabled": body.get("disabled"),
        "error": body.get("error"),
        "model_limits": {
            item["model"]: {
                "limit": item.get("limit"),
                "remaining": item.get("remaining"),
            }
            for item in limits
            if isinstance(item, dict) and isinstance(item.get("model"), str)
        }
        if isinstance(limits, list)
        else {},
    }


async def preflight_status(
    client: httpx.AsyncClient,
    proxy_url: str,
    credentials: Sequence[Credential],
    *,
    allow_admin: bool = False,
) -> dict[int, dict[str, Any]]:
    """B-L1 前半：每把 key 都是一般帳號、額度功能有作用、沒有進行中的請求。

    allow_admin 時接受管理員 key：只驗排隊與併發，帳號額度不適用。
    一般帳號的點數與同時進行數可以是無限（null）。
    """
    statuses: dict[int, dict[str, Any]] = {}
    for credential in credentials:
        status = await fetch_status(client, proxy_url, credential)
        label = f"key {credential.index:02d}"
        if status["disabled"] or status["error"]:
            raise RemoteAPIError(f"{label}: rate limiting is unavailable")
        if status["source"] == "admin":
            if not allow_admin:
                raise RemoteAPIError(
                    f"{label} belongs to an admin account; admin keys bypass "
                    "account limits (use --allow-admin to test queueing only)"
                )
        elif not _int_or_unlimited(status["max_in_progress"]) or not _int_or_unlimited(
            status["remaining"]
        ):
            raise RemoteAPIError(f"{label}: status is missing account limits")
        if not isinstance(status["in_progress"], int):
            raise RemoteAPIError(f"{label}: status is missing in_progress")
        if status["in_progress"] != 0:
            raise RemoteAPIError(
                f"{label} already has {status['in_progress']} request(s) in progress"
            )
        statuses[credential.index] = status
    return statuses


def _int_or_unlimited(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def check_planned_load(
    statuses: Mapping[int, Mapping[str, Any]],
    model: str,
    planned: Mapping[int, int],
) -> None:
    """B-L1 後半：每把 key 要送的數量不超過同時進行數與該模型剩餘次數（管理員不適用）。

    額度以點數扣：模型的 ``remaining`` 是帳號剩餘點數換算成該模型的次數；status 沒有
    列出這個模型時，用帳號的 ``remaining``（等於預設 20 次的模型）。null 表示無限。
    """
    for index, count in sorted(planned.items()):
        status = statuses[index]
        label = f"key {index:02d}"
        if status["source"] == "admin":
            continue
        max_in_progress = status["max_in_progress"]
        if max_in_progress is not None and max_in_progress < count:
            raise RemoteAPIError(
                f"{label} allows {max_in_progress} in progress, scenario needs {count}"
            )
        model_status = status["model_limits"].get(model)
        if model_status is not None and model_status["limit"] == 0:
            raise RemoteAPIError(f"{label}: model is offline for this account: {model}")
        remaining = (
            status["remaining"] if model_status is None else model_status["remaining"]
        )
        if remaining is not None and remaining < count:
            raise RemoteAPIError(
                f"{label} has {remaining} request(s) of {model} left this minute, "
                f"scenario needs {count}"
            )


async def postflight_status(
    client: httpx.AsyncClient,
    proxy_url: str,
    credentials: Sequence[Credential],
) -> tuple[dict[int, dict[str, Any]], list[int]]:
    """B-L3：所有請求結束後，每把 key 的同時進行數要歸 0（最多等 5 秒）。"""
    deadline = time.perf_counter() + POSTFLIGHT_WAIT_SECONDS
    while True:
        statuses = {
            credential.index: await fetch_status(client, proxy_url, credential)
            for credential in credentials
        }
        leaked = [index for index, s in statuses.items() if s["in_progress"] != 0]
        if not leaked or time.perf_counter() >= deadline:
            return statuses, leaked
        await asyncio.sleep(POSTFLIGHT_POLL_SECONDS)


def _per_key(statuses: Mapping[int, Mapping[str, Any]]) -> int:
    """所有 key 中最小的同時進行上限；無限（含管理員）用 ADMIN_PER_KEY，最多 MAX_IN_PROGRESS_CAP。"""
    return min(
        MAX_IN_PROGRESS_CAP,
        *(
            ADMIN_PER_KEY
            if status["source"] == "admin" or status["max_in_progress"] is None
            else status["max_in_progress"]
            for status in statuses.values()
        ),
    )


def _status_report(statuses: Mapping[int, Mapping[str, Any]]) -> dict[str, Any]:
    return {f"{index:02d}": dict(status) for index, status in sorted(statuses.items())}
