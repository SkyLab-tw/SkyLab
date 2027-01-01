"""情境建構、runner、統計與報告。"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import math
import os
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .core import (
    DEFAULT_PROMPT,
    FAIRNESS_FIRST_KEY,
    RETRY_STATUSES,
    Credential,
    LoadCase,
    LoadConfigurationError,
    RequestCancelled,
    RequestResult,
)
from .http import _request_one, fetch_status


def choose_models(
    available: Sequence[str], requested: Sequence[str]
) -> tuple[str, ...]:
    if not requested:
        return tuple(available)
    selected: list[str] = []
    available_set = set(available)
    for model in requested:
        if model not in available_set:
            raise LoadConfigurationError(
                f"model is not available through public API: {model}"
            )
        if model not in selected:
            selected.append(model)
    return tuple(selected)


def build_cases(
    models: Sequence[str],
    credentials: Sequence[Credential],
    *,
    requests_per_scenario: int,
    stream_modes: Sequence[bool],
) -> tuple[LoadCase, ...]:
    cases: list[LoadCase] = []
    sequence = 0
    for model in models:
        for stream in stream_modes:
            for _ in range(requests_per_scenario):
                cases.append(
                    LoadCase(
                        sequence=sequence,
                        model=model,
                        stream=stream,
                        credential=credentials[sequence % len(credentials)],
                    )
                )
                sequence += 1
    return tuple(cases)


def scenario_cases(
    scenario: str,
    model: str,
    credentials: Sequence[Credential],
    *,
    total: int,
    stream: bool,
    per_key: int = 3,
) -> tuple[LoadCase, ...]:
    """burst／overflow：total 個平均分到各 key；fairness：key 01 送 3 個、其餘各 1 個。

    per_key 是帳號的同時進行上限（壓測前從 status 讀到的 max_in_progress）。
    """
    if scenario == "fairness":
        counts = [FAIRNESS_FIRST_KEY] + [1] * (len(credentials) - 1)
    elif scenario in {"burst", "overflow"}:
        base, extra = divmod(total, len(credentials))
        counts = [base + (index < extra) for index in range(len(credentials))]
    else:
        raise LoadConfigurationError(f"scenario has no fixed cases: {scenario}")
    if max(counts) > per_key:
        if scenario == "fairness":
            # fairness 固定讓第一把 key 送 FAIRNESS_FIRST_KEY 個，與 total 無關；
            # 增加金鑰數無法解決，唯一辦法是提高該帳號的同時進行上限。
            raise LoadConfigurationError(
                f"fairness would send {FAIRNESS_FIRST_KEY} requests on one key; "
                f"raise the in-progress limit to {FAIRNESS_FIRST_KEY} "
                f"(each account allows {per_key} at once)"
            )
        raise LoadConfigurationError(
            f"{scenario} would send {max(counts)} requests on one key; "
            f"use at least {math.ceil(total / per_key)} keys "
            f"(each account allows {per_key} at once) "
            f"or raise the in-progress limit to {max(counts)}"
        )
    cases: list[LoadCase] = []
    if scenario == "fairness":
        # 先送第一把 key 的全部請求，再送其他 key 各一個：這樣第一把 key 的
        # 第 2 個請求是先到的，公平排隊會把它排到其他人的第一個之後，
        # 純先到先服務則會讓它先完成，judge_fairness 才分得出來。
        for credential, count in zip(credentials, counts, strict=True):
            for _ in range(count):
                cases.append(LoadCase(len(cases), model, stream, credential))
    else:
        for round_index in range(max(counts)):
            for credential, count in zip(credentials, counts, strict=True):
                if count > round_index:
                    cases.append(LoadCase(len(cases), model, stream, credential))
    return tuple(cases)


# fairness 的前導請求要先確認已進入後端：in_progress 在 AdmissionQueue
# 之前就加一，等到達到預期數再留一小段緩衝，才送其他 key 的請求。
FAIRNESS_LEAD_TIMEOUT_SECONDS = 10.0
FAIRNESS_LEAD_POLL_SECONDS = 0.05
FAIRNESS_LEAD_BUFFER_SECONDS = 0.25


async def wait_first_key_in_progress(
    client: httpx.AsyncClient,
    proxy_url: str,
    credential: Credential,
    *,
    expected: int = FAIRNESS_FIRST_KEY,
    timeout_seconds: float = FAIRNESS_LEAD_TIMEOUT_SECONDS,
    poll_seconds: float = FAIRNESS_LEAD_POLL_SECONDS,
    buffer_seconds: float = FAIRNESS_LEAD_BUFFER_SECONDS,
) -> None:
    """輪詢第一把 key 的 status，等 ``in_progress`` 達到 ``expected``。

    逾時，或看到 in_progress 曾上升後又下降（有請求在其他請求進入前
    已完成，剩下的請求永遠湊不到 ``expected`` 個同時進行）時丟
    ``LoadConfigurationError``，呼叫端據此回報前提不成立，不可默默
    送出後段請求。達到預期數後留 ``buffer_seconds`` 緩衝，讓前導
    請求真的進到佇列再回傳。
    """
    deadline = time.monotonic() + timeout_seconds
    highest_seen = 0
    while True:
        status = await fetch_status(client, proxy_url, credential)
        current = status.get("in_progress")
        if not isinstance(current, int) or isinstance(current, bool):
            raise LoadConfigurationError(
                f"key {credential.index:02d} status is missing a valid in_progress"
            )
        if current >= expected:
            await asyncio.sleep(buffer_seconds)
            return
        if current < highest_seen:
            raise LoadConfigurationError(
                f"fairness premise not met: key {credential.index:02d} finished a "
                f"request before {expected} were in progress "
                f"(in_progress {highest_seen} -> {current})"
            )
        highest_seen = max(highest_seen, current)
        if time.monotonic() >= deadline:
            raise LoadConfigurationError(
                f"fairness premise not met: key {credential.index:02d} in_progress "
                f"did not reach {expected} within {timeout_seconds:g}s "
                f"(last seen {current})"
            )
        await asyncio.sleep(poll_seconds)


async def run_simultaneous(
    client: httpx.AsyncClient,
    proxy_url: str,
    cases: Sequence[LoadCase],
    *,
    max_tokens: int,
    secrets: Sequence[str],
    result_slots: list[RequestResult | None],
    prompt: str = DEFAULT_PROMPT,
    lead: int = 0,
    lead_ready: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """所有請求同時送出（burst／fairness／overflow）。

    ``lead`` > 0 時先送前 ``lead`` 個 case，等 ``lead_ready()`` 回來
    才送其餘 case；``lead`` 為 0 時行為不變。``lead_ready`` 失敗或
    被取消時，已建立的 task 一律取消並收齊後再往外拋。
    """
    started = time.perf_counter()

    async def one(index: int) -> None:
        sent_ms = max(0, round((time.perf_counter() - started) * 1000))
        try:
            row = await _request_one(
                client,
                proxy_url,
                cases[index],
                max_tokens=max_tokens,
                secrets=secrets,
                prompt=prompt,
            )
        except RequestCancelled as exc:
            result_slots[index] = replace(exc.result, scheduled_ms=0, sent_ms=sent_ms)
            raise
        result_slots[index] = replace(row, scheduled_ms=0, sent_ms=sent_ms)

    if lead < 0 or lead > len(cases):
        raise LoadConfigurationError(f"lead must be between 0 and {len(cases)}")
    tasks: list[asyncio.Task[None]] = []
    try:
        if lead:
            tasks = [
                asyncio.create_task(one(index)) for index in range(lead)
            ]
            if lead_ready is not None:
                await lead_ready()
            tasks.extend(
                asyncio.create_task(one(index))
                for index in range(lead, len(cases))
            )
        else:
            tasks = [
                asyncio.create_task(one(index)) for index in range(len(cases))
            ]
        await asyncio.gather(*tasks)
    except BaseException:
        # gather 在第一個子工作失敗時就把例外交出來、不等其他子工作；
        # 先取消並收齊，否則還在關閉連線的請求欄位還是 None，
        # 呼叫端會把已送出的請求誤記成 not_sent。lead_ready 失敗或
        # 被取消時同理：只取消已經建立的 task，不送後段。
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_retry_storm(
    client: httpx.AsyncClient,
    proxy_url: str,
    model: str,
    credentials: Sequence[Credential],
    *,
    stream: bool,
    duration: float,
    max_tokens: int,
    secrets: Sequence[str],
    rows: list[RequestResult],
    prompt: str = DEFAULT_PROMPT,
    per_key: int = 3,
) -> None:
    """每把 key per_key 個並行；被拒（429／503）就依 Retry-After（沒有則 1 秒）重送，
    其他失敗至少等 1 秒再重送，到 duration 停止。"""
    started = time.perf_counter()
    deadline = started + duration
    sequence = itertools.count()

    async def worker(credential: Credential) -> None:
        while time.perf_counter() < deadline:
            case = LoadCase(next(sequence), model, stream, credential)
            sent_ms = max(0, round((time.perf_counter() - started) * 1000))
            try:
                row = await _request_one(
                    client,
                    proxy_url,
                    case,
                    max_tokens=max_tokens,
                    secrets=secrets,
                    prompt=prompt,
                )
            except RequestCancelled as exc:
                rows.append(replace(exc.result, scheduled_ms=sent_ms, sent_ms=sent_ms))
                raise
            rows.append(replace(row, scheduled_ms=sent_ms, sent_ms=sent_ms))
            if not row.ok:
                # 429／503 依 Retry-After（沒有則 1 秒）；其他失敗（500、502、
                # 連線錯誤等）至少等 1 秒再重送，避免對故障中的伺服器全速狂送。
                if row.status_code in RETRY_STATUSES:
                    wait = row.retry_after if row.retry_after is not None else 1
                else:
                    wait = 1
                await asyncio.sleep(max(0.0, min(wait, deadline - time.perf_counter())))

    workers = [
        asyncio.create_task(worker(credential))
        for credential in credentials
        for _ in range(per_key)
    ]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise


async def run_cases(
    client: httpx.AsyncClient,
    proxy_url: str,
    cases: Sequence[LoadCase],
    *,
    concurrency: int,
    max_tokens: int,
    secrets: Sequence[str],
    arrival_rpm: float = 6.0,
    prompt: str = DEFAULT_PROMPT,
    result_slots: list[RequestResult | None] | None = None,
    started: float | None = None,
) -> tuple[RequestResult, ...]:
    """Fixed arrivals with bounded workers; delayed sends remain observable."""
    if concurrency < 1 or not 0 < arrival_rpm < float("inf"):
        raise LoadConfigurationError(
            "concurrency and finite arrival RPM must be positive"
        )
    results = result_slots if result_slots is not None else [None] * len(cases)
    if len(results) != len(cases):
        raise LoadConfigurationError("result slots must match planned cases")
    queue: asyncio.Queue[int] = asyncio.Queue()
    for index in range(len(cases)):
        queue.put_nowait(index)
    started = time.perf_counter() if started is None else started

    async def worker() -> None:
        while True:
            try:
                case_index = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                scheduled = case_index * 60.0 / arrival_rpm
                await asyncio.sleep(max(0.0, started + scheduled - time.perf_counter()))
                sent_ms = max(0, round((time.perf_counter() - started) * 1000))
                try:
                    results[case_index] = await _request_one(
                        client,
                        proxy_url,
                        cases[case_index],
                        max_tokens=max_tokens,
                        secrets=secrets,
                        prompt=prompt,
                    )
                except RequestCancelled as exc:
                    results[case_index] = replace(
                        exc.result,
                        scheduled_ms=round(scheduled * 1000),
                        sent_ms=sent_ms,
                    )
                    raise
                results[case_index] = replace(
                    results[case_index],
                    scheduled_ms=round(scheduled * 1000),
                    sent_ms=sent_ms,
                )
            finally:
                queue.task_done()

    worker_count = min(concurrency, len(cases))
    workers = [asyncio.create_task(worker()) for _ in range(worker_count)]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    if any(result is None for result in results):
        raise RuntimeError("load workers completed without a result")
    return tuple(result for result in results if result is not None)


def percentile(values: Sequence[int], ratio: float) -> float | None:
    """Return an interpolated percentile in milliseconds."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 2)


def _latency_summary(
    results: Sequence[RequestResult], field: str
) -> dict[str, float | int | None]:
    values = [getattr(result, field) for result in results]
    numeric_values = [value for value in values if isinstance(value, int)]
    return {
        "samples": len(numeric_values),
        "p50": percentile(numeric_values, 0.50),
        "p95": percentile(numeric_values, 0.95),
        "p99": percentile(numeric_values, 0.99),
    }


def summarize_results(results: Sequence[RequestResult]) -> dict[str, Any]:
    status_counts = Counter(map(_status_label, results))
    success_count = sum(result.ok for result in results)
    http_failure_count = sum(
        not result.ok and result.status_code is not None for result in results
    )
    error_count = len(results) - success_count - http_failure_count
    usage_total = sum(result.total_tokens or 0 for result in results if result.ok)

    scenarios: dict[tuple[str, bool], list[RequestResult]] = defaultdict(list)
    for result in results:
        scenarios[(result.model, result.stream)].append(result)
    scenario_summaries: list[dict[str, Any]] = []
    for (model, stream), scenario_results in scenarios.items():
        scenario_success = sum(result.ok for result in scenario_results)
        scenario_summaries.append(
            {
                "title": f"{model} / {'stream' if stream else 'non-stream'}",
                "model": model,
                "stream": stream,
                "total": len(scenario_results),
                "success": scenario_success,
                "failed": len(scenario_results) - scenario_success,
                "latency_ms": _latency_summary(scenario_results, "duration_ms"),
                "ttft_ms": _latency_summary(scenario_results, "ttft_ms"),
                "success_latency_ms": _latency_summary(
                    [r for r in scenario_results if r.ok], "duration_ms"
                ),
                "failed_latency_ms": _latency_summary(
                    [r for r in scenario_results if not r.ok], "duration_ms"
                ),
                "missing_ttft": sum(
                    r.stream and r.ttft_ms is None for r in scenario_results
                ),
            }
        )
    scheduled = [
        r for r in results if r.sent_ms is not None and r.scheduled_ms is not None
    ]
    delays = [max(0, r.sent_ms - r.scheduled_ms) for r in scheduled]
    last_finish = max((r.sent_ms + (r.duration_ms or 0) for r in scheduled), default=0)
    send_span = max((r.sent_ms for r in scheduled), default=0) - min(
        (r.sent_ms for r in scheduled), default=0
    )
    return {
        "total": len(results),
        "success": success_count,
        "failed": len(results) - success_count,
        "http_failures": http_failure_count,
        "client_errors": error_count,
        "success_rate": round(success_count / len(results), 4) if results else 0.0,
        "status_counts": dict(sorted(status_counts.items())),
        "latency_ms": _latency_summary(results, "duration_ms"),
        "ttft_ms": _latency_summary(results, "ttft_ms"),
        "success_latency_ms": _latency_summary(
            [r for r in results if r.ok], "duration_ms"
        ),
        "failed_latency_ms": _latency_summary(
            [r for r in results if not r.ok], "duration_ms"
        ),
        "missing_ttft": sum(r.stream and r.ttft_ms is None for r in results),
        "error_counts": dict(Counter(r.error for r in results if r.error)),
        "not_sent": sum(r.error == "not_sent" for r in results),
        "cancelled": sum(r.error == "cancelled" for r in results),
        "truncated": sum(r.truncated for r in results),
        "finish_reason_counts": dict(
            Counter(r.finish_reason for r in results if r.finish_reason)
        ),
        # ok means transport/parser success; length is not transport failure.
        "complete_success": sum(
            r.ok and r.finish_reason in {"stop", "tool_calls", "function_call"}
            for r in results
        ),
        "complete_success_latency_ms": _latency_summary(
            [
                r
                for r in results
                if r.ok and r.finish_reason in {"stop", "tool_calls", "function_call"}
            ],
            "duration_ms",
        ),
        "unknown_finish_reason": sum(
            r.ok and r.finish_reason in {None, "other"} for r in results
        ),
        "filtered_output": sum(r.finish_reason == "content_filter" for r in results),
        "scheduled_samples": len(scheduled),
        "send_delay_ms": {
            "p50": percentile(delays, 0.5),
            "p95": percentile(delays, 0.95),
            "max": max(delays, default=None),
        },
        "delayed_over_100ms": sum(delay > 100 for delay in delays),
        "actual_arrival_rpm": round((len(scheduled) - 1) * 60000 / send_span, 3)
        if send_span > 0
        else None,
        "completed_requests_per_second": round(
            sum(r.error != "cancelled" for r in scheduled) * 1000 / last_finish, 3
        )
        if last_finish > 0
        else None,
        "load_duration_ms": last_finish if scheduled else None,
        "prompt_tokens": sum(r.prompt_tokens or 0 for r in results if r.ok),
        "completion_tokens": sum(r.completion_tokens or 0 for r in results if r.ok),
        "total_tokens": usage_total,
        "token_scope": "successful_transport_rows",
        "all_reported_tokens": {
            "prompt": sum(r.prompt_tokens or 0 for r in results),
            "completion": sum(r.completion_tokens or 0 for r in results),
            "total": sum(r.total_tokens or 0 for r in results),
            "missing_usage": sum(
                r.duration_ms is not None and r.total_tokens is None for r in results
            ),
        },
        "scenarios": scenario_summaries,
        "by_key": _by_key(results),
        "retry_after_503": dict(
            sorted(
                Counter(
                    str(r.retry_after) if r.retry_after is not None else "missing"
                    for r in results
                    if r.status_code == 503
                ).items()
            )
        ),
        "rate_limit_scopes": dict(
            sorted(
                Counter(
                    r.rejection_scope or "unknown"
                    for r in results
                    if r.status_code == 429
                ).items()
            )
        ),
    }


def _status_label(result: RequestResult) -> str:
    if result.status_code is not None:
        return str(result.status_code)
    return result.error if result.error in {"cancelled", "not_sent"} else "transport"


def _by_key(results: Sequence[RequestResult]) -> dict[str, Any]:
    """依 key 序號分組（不含 key 值）：狀態碼與延遲。"""
    groups: dict[int, list[RequestResult]] = defaultdict(list)
    for result in results:
        groups[result.key_index].append(result)
    return {
        f"{index:02d}": {
            "total": len(rows),
            "success": sum(r.ok for r in rows),
            "status_counts": dict(sorted(Counter(map(_status_label, rows)).items())),
            "latency_ms": _latency_summary(rows, "duration_ms"),
        }
        for index, rows in sorted(groups.items())
    }


async def probe_general_api(
    client: httpx.AsyncClient,
    url: str,
    *,
    requests: int,
    arrival_rpm: float,
    rows: list[dict[str, Any]] | None = None,
    started: float | None = None,
) -> list[dict[str, Any]]:
    """Fixed read-only liveness workload; this does not prove auth/DB health."""
    rows = [] if rows is None else rows
    started = time.perf_counter() if started is None else started
    for sequence in range(requests):
        scheduled = sequence * 60.0 / arrival_rpm
        await asyncio.sleep(max(0.0, started + scheduled - time.perf_counter()))
        sent = time.perf_counter()
        status = None
        error = None
        try:
            response = await client.get(url)
            status = response.status_code
        except httpx.HTTPError as exc:
            error = type(exc).__name__
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        finally:
            rows.append(
                {
                    "sequence": sequence,
                    "scheduled_ms": round(scheduled * 1000),
                    "sent_ms": round((sent - started) * 1000),
                    "duration_ms": round((time.perf_counter() - sent) * 1000),
                    "status_code": status,
                    "error": error,
                }
            )
    return rows


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary_name, path)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise


def build_report(
    *,
    started_at: datetime,
    completed_at: datetime,
    proxy_url: str,
    available_models: Sequence[str],
    selected_models: Sequence[str],
    credentials: Sequence[Credential],
    requests_per_scenario: int,
    concurrency: int,
    max_tokens: int,
    stream_modes: Sequence[bool],
    results: Sequence[RequestResult],
    arrival_rpm: float = 6.0,
    prompt: str = DEFAULT_PROMPT,
    general_api_results: Sequence[Mapping[str, Any]] = (),
    timeout_seconds: float = 120.0,
    interrupted: bool = False,
    scenario: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    summary = summarize_results(results)
    probe_end = max(
        (r["sent_ms"] + r["duration_ms"] for r in general_api_results), default=None
    )
    ai_end = summary["load_duration_ms"]
    return {
        "schema_version": 2,
        "interrupted": interrupted,
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "public_proxy_url": proxy_url,
        "available_models": list(available_models),
        "selected_models": list(selected_models),
        "credential_count": len(credentials),
        "credential_indexes": [credential.index for credential in credentials],
        "config": {
            "requests_per_scenario": requests_per_scenario,
            "concurrency": concurrency,
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "timeout_seconds": timeout_seconds,
            "stream_modes": list(stream_modes),
            "arrival_rpm": arrival_rpm,
            # A fingerprint fixes workload identity without storing prompt text.
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "scenario": dict(scenario or {"name": "default"}),
        },
        "summary": summary,
        "results": [asdict(result) for result in results],
        "general_api": {
            "endpoint": proxy_url.removesuffix("/ai-proxy") + "/utils/health-check/",
            "scope": "liveness_only_not_authenticated_db",
            "results": list(general_api_results),
            "samples": len(general_api_results),
            "planned_samples": len(results),
            "not_sent": max(0, len(results) - len(general_api_results)),
            "first_sent_ms": min(
                (r["sent_ms"] for r in general_api_results), default=None
            ),
            "last_finished_ms": probe_end,
            "ai_last_finished_ms": ai_end,
            "covers_ai_completion": probe_end >= ai_end
            if probe_end is not None and ai_end is not None
            else None,
            "tail_unobserved_ms": max(0, ai_end - probe_end)
            if probe_end is not None and ai_end is not None
            else None,
            "p50_ms": percentile([r["duration_ms"] for r in general_api_results], 0.5),
            "p95_ms": percentile([r["duration_ms"] for r in general_api_results], 0.95),
            "failed": sum(r["status_code"] != 200 for r in general_api_results),
        },
    }
