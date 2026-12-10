"""排隊檢查：把既有壓測情境包成有通過標準的檢查；combo 是排隊加長輸出。

判定只用用戶端看得到的量（狀態碼、耗時、Retry-After、postflight 的 in_progress）。
LiteLLM 429 次數、``queue_full`` 紀錄、vLLM 執行數看不到，列在手動清單。
"""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import Sequence
from statistics import mean

from .checks import (
    Check,
    HealthContext,
    Outcome,
    failed,
    passed,
    skipped,
)
from .core import Credential, LoadConfigurationError, RemoteAPIError, RequestResult
from .http import (
    _per_key,
    check_planned_load,
    postflight_status,
    preflight_status,
)
from .keepalive_checks import calibrate, judge_stream
from .load import build_cases, run_retry_storm, run_simultaneous, scenario_cases
from .probe import LONG_PROMPT, chat_payload, timed_request
from .settings import queue_limit

# 排隊最久等 120 秒（後端 queue 上限）；burst 的耗時門檻再加單次生成時間
QUEUE_WAIT_SECONDS = 120.0
OVERFLOW_REJECT_SECONDS = 1.0
RETRY_AFTER_RANGE = (1, 120)
# 沒有排隊時各請求耗時幾乎一樣，公平性無從判定
FAIRNESS_MIN_SPREAD_MS = 1000
FAIRNESS_MIN_KEYS = 5
BURST_CAP = 100
OVERFLOW_EXTRA = 10
UNLIMITED_MODEL_REQUESTS = 40
COMBO_EXTRA = 2
STORM_ALLOWED_STATUSES = frozenset({200, 429, 503})


def _status_counts(results: Sequence[RequestResult]) -> str:
    counts = Counter(
        r.status_code if r.status_code is not None else "連線錯誤" for r in results
    )
    return ", ".join(
        f"{k}×{v}" for k, v in sorted(counts.items(), key=lambda i: str(i[0]))
    )


def _leak_failure(leaked: Sequence[int]) -> Outcome | None:
    if leaked:
        return failed(
            "postflight：key "
            + ", ".join(f"{i:02d}" for i in leaked)
            + " 的 in_progress 沒有歸 0"
        )
    return None


# ── 判定（純函式）───────────────────────────────────────────
def judge_burst(
    results: Sequence[RequestResult], *, slack: float, leaked: Sequence[int]
) -> Outcome:
    bad = [r for r in results if r.status_code != 200]
    if bad:
        return failed(
            f"{len(bad)}/{len(results)} 個請求不是 200（{_status_counts(results)}）"
        )
    slowest = max((r.duration_ms or 0) for r in results) / 1000
    limit = QUEUE_WAIT_SECONDS + slack
    if slowest > limit:
        return failed(
            f"最慢請求 {slowest:.1f} 秒，超過 {limit:g} 秒（排隊上限 120 秒＋{slack:g} 秒）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(
        f"{len(results)} 個請求全部 200，最慢 {slowest:.1f} 秒（門檻 {limit:g}），postflight 歸 0",
        slowest_seconds=round(slowest, 1),
        total=len(results),
    )


def judge_fairness(
    results: Sequence[RequestResult], *, first_key: int, leaked: Sequence[int]
) -> Outcome:
    bad = [r for r in results if r.status_code != 200]
    if bad:
        return failed(
            f"{len(bad)}/{len(results)} 個請求不是 200（{_status_counts(results)}）"
        )
    ordered = sorted(
        (r for r in results if r.key_index == first_key), key=lambda r: r.sequence
    )
    others = [r for r in results if r.key_index != first_key]
    if len(ordered) < 2 or not others:
        return failed("fairness 情境的請求數不對（key 01 至少 2 個、其餘 key 各 1 個）")
    durations = [r.duration_ms or 0 for r in results]
    if max(durations) - min(durations) < FAIRNESS_MIN_SPREAD_MS:
        return skipped(
            f"所有請求耗時差距只有 {max(durations) - min(durations)} ms，沒有觀察到排隊，無法判定公平性"
            "（要用席位較少的模型，或確認容量設定）"
        )
    second = ordered[1].duration_ms or 0
    average = mean(r.duration_ms or 0 for r in others)
    if second < average:
        return failed(
            f"key 01 的第 2 個請求耗時 {second} ms，比其餘 {len(others)} 個請求的平均 {average:.0f} ms 還短"
            "（同一人的多個請求應排在其他人之後）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(
        f"key 01 第 2 個請求 {second} ms ≥ 其餘 {len(others)} 個平均 {average:.0f} ms；全部 200，postflight 歸 0",
        second_ms=second,
        others_mean_ms=round(average),
    )


def judge_overflow(
    results: Sequence[RequestResult], *, leaked: Sequence[int]
) -> Outcome:
    rejected = [r for r in results if r.status_code == 503]
    others = [r for r in results if r.status_code not in (200, 503)]
    if others:
        return failed(f"出現 200／503 以外的結果（{_status_counts(others)}）")
    if not rejected:
        return failed(
            f"{len(results)} 個請求都被接受，沒有任何 503（佇列上限可能高於 floor(1.65×C)，或容量設定偏小）"
        )
    low, high = RETRY_AFTER_RANGE
    for row in rejected:
        if row.retry_after is None or not low <= row.retry_after <= high:
            return failed(
                f"503 的 Retry-After={row.retry_after!r}，預期整數 {low}–{high}"
            )
    slow = [
        r for r in rejected if (r.duration_ms or 0) > OVERFLOW_REJECT_SECONDS * 1000
    ]
    if slow:
        return failed(
            f"{len(slow)} 個 503 超過 {OVERFLOW_REJECT_SECONDS:g} 秒才回（最慢 {max(r.duration_ms or 0 for r in slow)} ms）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    worst = max(r.duration_ms or 0 for r in rejected)
    return passed(
        f"{len(rejected)} 個 503（Retry-After {min(r.retry_after for r in rejected)}–"
        f"{max(r.retry_after for r in rejected)} 秒，最慢 {worst} ms 回）；其餘 {len(results) - len(rejected)} 個 200；postflight 歸 0",
        rejected=len(rejected),
        accepted=len(results) - len(rejected),
    )


def judge_retry_storm(
    results: Sequence[RequestResult], *, leaked: Sequence[int]
) -> Outcome:
    errors = [r for r in results if r.status_code is None]
    if errors:
        return failed(f"{len(errors)} 個請求發生連線層錯誤（{errors[0].error}）")
    odd = [r for r in results if r.status_code not in STORM_ALLOWED_STATUSES]
    if odd:
        return failed(f"出現非預期狀態碼（{_status_counts(odd)}）")
    successes = sum(r.status_code == 200 for r in results)
    if not successes:
        return failed(f"全程沒有任何成功的請求（{_status_counts(results)}）")
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(
        f"{len(results)} 個請求（{_status_counts(results)}），沒有連線錯誤或非預期狀態；postflight 歸 0",
        total=len(results),
        successes=successes,
    )


def judge_unlimited_model(
    results: Sequence[RequestResult], *, leaked: Sequence[int]
) -> Outcome:
    bad = [r for r in results if r.status_code != 200]
    if bad:
        return failed(
            f"不限速模型應全部 200，但 {len(bad)}/{len(results)} 個不是（{_status_counts(bad)}）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(f"{len(results)} 個同時請求全部 200，沒有 429／503；postflight 歸 0")


# ── 執行 ────────────────────────────────────────────────────
class Unmet(Exception):
    """前提不成立（金鑰數、額度）；檢查轉成 SKIP 並說明原因。"""


def _queue_model(ctx: HealthContext) -> str | None:
    return ctx.options.queue_model or ctx.default_model()


def _capacity(ctx: HealthContext) -> tuple[str, int] | Outcome:
    model = _queue_model(ctx)
    if model is None:
        return skipped("沒有可用的模型（用 --queue-model 或 --model 指定）")
    capacity = ctx.options.capacity.get(model.lower())
    if capacity is None:
        return skipped(
            f"沒有 {model} 的容量 C：在 .env.ai-api-load.local 設 AI_API_CAPACITY={model}=<C>，或用 --capacity {model}=<C>"
        )
    return model, capacity


async def _scenario(
    ctx: HealthContext,
    scenario: str,
    model: str,
    *,
    total: int = 0,
    duration: float = 0.0,
) -> tuple[list[RequestResult], list[int]]:
    """前置檢查（B-L1）→ 送出 → 後置檢查（B-L3）；前提不成立丟 Unmet。"""
    credentials = ctx.credentials
    await ctx.wait_all_clean()
    try:
        statuses = await preflight_status(
            ctx.client, ctx.proxy_url, credentials, allow_admin=ctx.options.allow_admin
        )
        per_key = ctx.options.per_key or _per_key(statuses)
        secrets = ctx.secrets
        if scenario == "retry-storm":
            check_planned_load(statuses, model, dict.fromkeys(statuses, per_key))
            rows: list[RequestResult] = []
            await run_retry_storm(
                ctx.client,
                ctx.proxy_url,
                model,
                credentials,
                stream=False,
                duration=duration,
                max_tokens=ctx.options.queue_max_tokens,
                secrets=secrets,
                rows=rows,
                per_key=per_key,
            )
            results = sorted(rows, key=lambda row: row.sequence)
        else:
            cases = scenario_cases(
                scenario, model, credentials, total=total, stream=False, per_key=per_key
            )
            check_planned_load(
                statuses, model, Counter(case.credential.index for case in cases)
            )
            slots: list[RequestResult | None] = [None] * len(cases)
            await run_simultaneous(
                ctx.client,
                ctx.proxy_url,
                cases,
                max_tokens=ctx.options.queue_max_tokens,
                secrets=secrets,
                result_slots=slots,
            )
            results = [row for row in slots if row is not None]
    except (RemoteAPIError, LoadConfigurationError) as exc:
        raise Unmet(str(exc)) from exc
    for credential in credentials:
        ctx.mark_used(credential)
    _, leaked = await postflight_status(ctx.client, ctx.proxy_url, credentials)
    return results, leaked


async def check_burst(ctx: HealthContext) -> Outcome:
    found = _capacity(ctx)
    if isinstance(found, Outcome):
        return found
    model, capacity = found
    total = min(BURST_CAP, queue_limit(capacity))
    try:
        results, leaked = await _scenario(ctx, "burst", model, total=total)
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    outcome = judge_burst(results, slack=ctx.options.queue_slack, leaked=leaked)
    outcome.evidence = (
        f"{model}（C={capacity}，Q={queue_limit(capacity)}）：{outcome.evidence}"
    )
    return outcome


async def check_fairness(ctx: HealthContext) -> Outcome:
    found = _capacity(ctx)
    if isinstance(found, Outcome):
        return found
    model, capacity = found
    if len(ctx.credentials) < FAIRNESS_MIN_KEYS:
        return skipped(
            f"fairness 需要至少 {FAIRNESS_MIN_KEYS} 把金鑰（目前 {len(ctx.credentials)} 把）"
        )
    seats = ctx.options.seats.get(model.lower())
    planned = 3 + len(ctx.credentials) - 1
    if seats is not None and seats >= planned:
        return skipped(f"席位數 {seats} ≥ 請求數 {planned}，不會排隊，公平性無從判定")
    try:
        results, leaked = await _scenario(ctx, "fairness", model)
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    outcome = judge_fairness(results, first_key=ctx.credentials[0].index, leaked=leaked)
    outcome.evidence = f"{model}：{outcome.evidence}"
    return outcome


async def check_overflow(ctx: HealthContext) -> Outcome:
    found = _capacity(ctx)
    if isinstance(found, Outcome):
        return found
    model, capacity = found
    total = queue_limit(capacity) + OVERFLOW_EXTRA
    try:
        results, leaked = await _scenario(ctx, "overflow", model, total=total)
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    outcome = judge_overflow(results, leaked=leaked)
    outcome.evidence = (
        f"{model}（Q={queue_limit(capacity)}，送 {total} 個）：{outcome.evidence}"
    )
    return outcome


async def check_retry_storm(ctx: HealthContext) -> Outcome:
    model = _queue_model(ctx)
    if model is None:
        return skipped("沒有可用的模型（用 --queue-model 或 --model 指定）")
    duration = ctx.options.duration
    if duration > 120 and not ctx.options.yes:
        return skipped(f"持續 {duration:g} 秒超過 120 秒，需要 --yes")
    try:
        results, leaked = await _scenario(ctx, "retry-storm", model, duration=duration)
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    outcome = judge_retry_storm(results, leaked=leaked)
    outcome.evidence = f"{model}，{duration:g} 秒：{outcome.evidence}"
    return outcome


async def check_unlimited_model(ctx: HealthContext) -> Outcome:
    statuses = await ctx.refresh_statuses()
    admins = [c for c in ctx.credentials if statuses[c.index].is_admin]
    if not admins:
        return skipped("需要管理員金鑰與 --allow-admin（管理員沒有點數與同時數限制）")
    model = next(
        (
            m.model
            for s in statuses.values()
            if not s.is_admin
            for m in s.models.values()
            if m.limit is None
        ),
        None,
    )
    if model is None:
        return skipped("沒有每人不限速的模型（或沒有一般帳號金鑰可以讀出模型上限）")
    cases = build_cases(
        [model],
        admins,
        requests_per_scenario=UNLIMITED_MODEL_REQUESTS,
        stream_modes=[False],
    )
    slots: list[RequestResult | None] = [None] * len(cases)
    await run_simultaneous(
        ctx.client,
        ctx.proxy_url,
        cases,
        max_tokens=ctx.options.queue_max_tokens,
        secrets=ctx.secrets,
        result_slots=slots,
    )
    _, leaked = await postflight_status(ctx.client, ctx.proxy_url, admins)
    outcome = judge_unlimited_model(
        [row for row in slots if row is not None], leaked=leaked
    )
    outcome.evidence = f"{model}：{outcome.evidence}"
    return outcome


# ── combo ───────────────────────────────────────────────────
async def check_long_under_queue(ctx: HealthContext) -> Outcome:
    model = _queue_model(ctx) or ctx.options.long_model
    if model is None:
        return skipped("沒有可用的模型（用 --queue-model 或 --model 指定）")
    seats = ctx.options.seats.get(model.lower())
    if seats is None:
        return skipped(
            f"沒有 {model} 的席位數 S：在 .env.ai-api-load.local 設 AI_API_SEATS={model}=<S>，或用 --seats {model}=<S>"
        )
    calibration = await calibrate(ctx)
    if isinstance(calibration, Outcome):
        return calibration
    total = seats + COMBO_EXTRA
    await ctx.wait_all_clean()
    statuses = await preflight_status(
        ctx.client, ctx.proxy_url, ctx.credentials, allow_admin=ctx.options.allow_admin
    )
    per_key = ctx.options.per_key or _per_key(statuses)
    if len(ctx.credentials) * per_key < total:
        return skipped(
            f"{total} 個同時請求需要至少 {math.ceil(total / per_key)} 把金鑰"
            f"（每個帳號同時 {per_key} 個，目前 {len(ctx.credentials)} 把）"
        )
    assigned: list[Credential] = [
        ctx.credentials[i % len(ctx.credentials)] for i in range(total)
    ]
    try:
        check_planned_load(statuses, model, Counter(c.index for c in assigned))
    except RemoteAPIError as exc:
        return skipped(f"前提不成立：{exc}")
    payload = chat_payload(
        model, max_tokens=calibration.max_tokens, stream=True, prompt=LONG_PROMPT
    )
    for credential in ctx.credentials:
        ctx.mark_used(credential)
    responses = await asyncio.gather(
        *(timed_request(ctx.client, ctx.proxy_url, c, payload) for c in assigned)
    )
    _, leaked = await postflight_status(ctx.client, ctx.proxy_url, ctx.credentials)
    return judge_combo(responses, seats=seats, options=ctx.options, leaked=leaked)


def judge_combo(responses, *, seats, options, leaked) -> Outcome:
    rejected = [r for r in responses if r.status == 503]
    unexpected = [r for r in responses if r.status not in (200, 503)]
    if unexpected:
        return failed(
            "出現 200／503 以外的結果："
            + ", ".join(sorted({str(r.status or r.exception) for r in unexpected}))
        )
    low, high = RETRY_AFTER_RANGE
    for row in rejected:
        if row.retry_after is None or not low <= row.retry_after <= high:
            return failed(
                f"503 的 Retry-After={row.retry_after!r}，預期整數 {low}–{high}"
            )
    admitted = [r for r in responses if r.status == 200]
    for row in admitted:
        verdict = judge_stream(row, options)
        if verdict.status == "FAIL":
            return failed(f"放行的請求保活異常：{verdict.evidence}")
    immediate = [
        r
        for r in admitted
        if r.headers_at is not None and r.headers_at <= options.keepalive_after
    ]
    if len(immediate) < seats:
        return failed(
            f"立刻放行的請求只有 {len(immediate)} 個，少於席位數 {seats}（席位設定偏大？）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(
        f"{len(responses)} 個長生成串流：{len(admitted)} 個放行（{len(immediate)} 個立即）、"
        f"{len(rejected)} 個 503；放行者保活正常；postflight 歸 0",
        admitted=len(admitted),
        rejected=len(rejected),
        immediate=len(immediate),
    )


CHECKS = (
    Check(
        "queue.burst",
        "queue",
        check_burst,
        "burst：min(100, Q) 個同時請求全 200、最慢 ≤ 120 秒＋slack、postflight 歸 0",
        "min(100,Q)",
        plan=lambda ctx: (
            "burst：min(100, floor(1.65×C)) 個請求（需要 AI_API_CAPACITY）"
        ),
    ),
    Check(
        "queue.fairness",
        "queue",
        check_fairness,
        "fairness：key 01 的第 2 個請求不比其他人快（需 ≥ 5 把 key）",
        "3+(N−1)",
        plan=lambda ctx: (
            f"fairness：{3 + len(ctx.credentials) - 1} 個請求（需要 AI_API_CAPACITY）"
        ),
    ),
    Check(
        "queue.overflow",
        "queue",
        check_overflow,
        "overflow：Q+10 個請求，多出的 503＋Retry-After 且 1 秒內回",
        "Q+10",
        profiles=frozenset({"full"}),
        plan=lambda ctx: "overflow：floor(1.65×C)+10 個請求（需要 AI_API_CAPACITY）",
    ),
    Check(
        "queue.retry-storm",
        "queue",
        check_retry_storm,
        "retry-storm：被拒依 Retry-After 重送 --duration 秒，無連線錯誤、postflight 歸 0",
        "持續送",
        profiles=frozenset({"full"}),
        plan=lambda ctx: f"retry-storm：每把 key 並行重送 {ctx.options.duration:g} 秒",
    ),
    Check(
        "queue.unlimited-model",
        "queue",
        check_unlimited_model,
        "不限速模型：管理員 key 同時 40 個請求全 200（需 --allow-admin）",
        "40",
        profiles=frozenset({"full"}),
        plan=lambda ctx: (
            f"{UNLIMITED_MODEL_REQUESTS} 個同時請求（需要管理員 key 與不限速模型）"
        ),
    ),
)

COMBO_CHECKS = (
    Check(
        "combo.long-under-queue",
        "combo",
        check_long_under_queue,
        "席位數＋2 個長生成串流同時送：放行者保活、其餘排隊或 503",
        "S+2（長）",
        profiles=frozenset({"full"}),
        needs_yes=True,
        plan=lambda ctx: (
            "席位數＋2 個長生成串流（需要 AI_API_SEATS，會佔滿該模型席位數分鐘）"
        ),
    ),
)
