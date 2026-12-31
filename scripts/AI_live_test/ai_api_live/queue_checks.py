"""排隊檢查：把既有壓測情境包成有通過標準的檢查；combo 是排隊加長輸出。

判定只用用戶端看得到的量（狀態碼、耗時、Retry-After、postflight 的 in_progress）。
LiteLLM 429 次數、``queue_full`` 紀錄、vLLM 執行數看不到，列在手動清單。
"""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx

from .checks import (
    FAIL,
    Check,
    HealthContext,
    Outcome,
    failed,
    passed,
    skipped,
)
from .core import (
    FAIRNESS_FIRST_KEY,
    Credential,
    LoadConfigurationError,
    RemoteAPIError,
    RequestResult,
)
from .http import (
    _per_key,
    check_planned_load,
    postflight_status,
    preflight_status,
)
from .keepalive_checks import Calibration, _measure, judge_stream
from .load import (
    build_cases,
    run_retry_storm,
    run_simultaneous,
    scenario_cases,
    wait_first_key_in_progress,
)
from .probe import LONG_PROMPT, Chunk, TimedResponse, chat_payload, timed_request
from .settings import queue_limit

# 排隊最久等 120 秒（後端 queue 上限）；burst 的耗時門檻再加單次生成時間
QUEUE_WAIT_SECONDS = 120.0
OVERFLOW_REJECT_SECONDS = 1.0
RETRY_AFTER_RANGE = (1, 120)
# 沒有排隊時各請求耗時幾乎一樣，公平性無從判定
FAIRNESS_MIN_SPREAD_MS = 1000
FAIRNESS_MIN_KEYS = 5
# sent_ms 只量到用戶端送出，請求到達後端還要建立連線；放行間隔
# 太短時，前導請求可能在後段請求到達前就已合法放行，另給這個餘裕
FAIRNESS_CONNECTION_MARGIN_MS = 500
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
def _invalid_200(result: RequestResult) -> bool:
    """200 但本文解析失敗：後端保活後才送的錯誤本文仍帶 200 狀態碼。

    ``_request_one`` 已把這種回應標成 ``ok=False``／``error="invalid_response"``；
    只看狀態碼會把錯誤本文算成成功。推理模型只吐 reasoning 的回應在
    ``_request_one`` 那邊仍是 ``ok=True``，不會被這裡誤判。
    """
    return result.status_code == 200 and not result.ok


def judge_burst(
    results: Sequence[RequestResult], *, slack: float, leaked: Sequence[int]
) -> Outcome:
    bad = [r for r in results if r.status_code != 200 or _invalid_200(r)]
    if bad:
        return failed(
            f"{len(bad)}/{len(results)} 個請求不是有效的 200（{_status_counts(results)}）"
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


def _finish_ms(result: RequestResult) -> int | None:
    """完成時間（相對 run_simultaneous 開始的 sent_ms＋duration_ms）。"""
    if result.sent_ms is None or result.duration_ms is None:
        return None
    return result.sent_ms + result.duration_ms


def judge_fairness(
    results: Sequence[RequestResult],
    *,
    first_key: int,
    leaked: Sequence[int],
    release_interval_ms: float | None = None,
) -> Outcome:
    bad = [r for r in results if r.status_code != 200 or _invalid_200(r)]
    if bad:
        return failed(
            f"{len(bad)}/{len(results)} 個請求不是有效的 200（{_status_counts(results)}）"
        )
    first_rows = [r for r in results if r.key_index == first_key]
    other_keys = sorted({r.key_index for r in results if r.key_index != first_key})
    if len(first_rows) < 2 or not other_keys:
        return failed("fairness 情境的請求數不對（key 01 至少 2 個、其餘 key 各 1 個）")
    finishes: list[int] = []
    for result in results:
        finish = _finish_ms(result)
        if finish is None:
            return failed(
                "fairness 情境缺少 sent_ms／duration_ms，無法依完成時間判定公平性"
            )
        finishes.append(finish)
    if max(finishes) - min(finishes) < FAIRNESS_MIN_SPREAD_MS:
        return skipped(
            f"所有請求完成時間差距只有 {max(finishes) - min(finishes)} ms，沒有觀察到排隊，無法判定公平性"
            "（要用席位較少的模型，或確認容量設定）"
        )
    # 同一把 key 的請求彼此也可能換順序，依完成時間排序取第 2 個，
    # 不可用 sequence。其他每一把 key 取完成最早的第一個。
    # 上面已確認每個結果都有完成時間，``or 0`` 只為型別檢查。
    first_by_finish = sorted(first_rows, key=lambda r: _finish_ms(r) or 0)
    second_finish = _finish_ms(first_by_finish[1]) or 0
    other_firsts = [
        (
            key,
            min(_finish_ms(r) or 0 for r in results if r.key_index == key),
        )
        for key in other_keys
    ]
    slowest_other_key, slowest_other_finish = max(
        other_firsts, key=lambda item: item[1]
    )
    if second_finish <= slowest_other_finish:
        if release_interval_ms is not None:
            # 放行間隔太短時，第 2 個請求可能在其他 key 的請求到達
            # 後端前就已合法放行，這不是公平性失效。sent_ms 只量到
            # 用戶端送出，加上連線建立餘裕後達到放行間隔時無法判定；
            # leaked 是真失敗，不可被這個 SKIP 蓋掉。
            if (failure := _leak_failure(leaked)) is not None:
                return failure
            sent_gap = max(
                r.sent_ms or 0 for r in results if r.key_index != first_key
            ) - min(r.sent_ms or 0 for r in first_rows)
            if (
                sent_gap + FAIRNESS_CONNECTION_MARGIN_MS >= release_interval_ms
            ):
                return skipped(
                    f"key {first_key:02d} 第 2 個完成的請求在 {second_finish} ms 完成，"
                    f"不晚於 key {slowest_other_key:02d} 的第一個請求"
                    f"（{slowest_other_finish} ms），但放行間隔只有 "
                    f"{release_interval_ms:g} ms，其他 key 最晚的送出時間比 key "
                    f"{first_key:02d} 最早的送出時間晚 {sent_gap} ms"
                    f"（加連線建立餘裕 {FAIRNESS_CONNECTION_MARGIN_MS} ms 後達到"
                    "放行間隔），第 2 個請求可能在其他人到達前就已合法放行，"
                    "無法判定公平性（改用容量較小的模型，或在離平台較近的"
                    "網路執行）"
                )
        return failed(
            f"key {first_key:02d} 第 2 個完成的請求在 {second_finish} ms 完成，"
            f"不晚於 key {slowest_other_key:02d} 的第一個請求（{slowest_other_finish} ms）"
            "（同一人的多個請求應排在其他人之後）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(
        f"key {first_key:02d} 第 2 個完成的請求在 {second_finish} ms 完成，"
        f"晚於其他 {len(other_firsts)} 把 key 的第一個請求（最晚 {slowest_other_finish} ms）；"
        "全部 200，postflight 歸 0",
        second_finish_ms=second_finish,
        slowest_other_first_finish_ms=slowest_other_finish,
        other_key_count=len(other_firsts),
    )


def judge_overflow(
    results: Sequence[RequestResult], *, leaked: Sequence[int]
) -> Outcome:
    invalid = [r for r in results if _invalid_200(r)]
    if invalid:
        return failed(f"{len(invalid)} 個 200 回應的本文無效（invalid_response）")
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
    invalid = [r for r in results if _invalid_200(r)]
    if invalid:
        return failed(f"{len(invalid)} 個 200 回應的本文無效（invalid_response）")
    odd = [r for r in results if r.status_code not in STORM_ALLOWED_STATUSES]
    if odd:
        return failed(f"出現非預期狀態碼（{_status_counts(odd)}）")
    successes = sum(r.status_code == 200 and r.ok for r in results)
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
    bad = [r for r in results if r.status_code != 200 or _invalid_200(r)]
    if bad:
        return failed(
            f"不限速模型應全部有效的 200，但 {len(bad)}/{len(results)} 個不是（{_status_counts(bad)}）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    return passed(f"{len(results)} 個同時請求全部 200，沒有 429／503；postflight 歸 0")


# ── 執行 ────────────────────────────────────────────────────
class Unmet(Exception):
    """前提不成立（金鑰數、額度）；檢查轉成 SKIP 並說明原因。"""


class _MaxCallsClient:
    """只包 retry-storm 的 client：依實際送出的請求計數，達到上限就不再送。

    計數在送出前同步遞增，所以並行 worker 之間不會超送；達到上限後的
    worker 停在等待上（不發請求），等外層取消工作階段。只攔
    ``/chat/completions`` 的送出路徑（``post``／``stream``），
    preflight／postflight 仍走原始 client、不計入。
    """

    def __init__(self, client: httpx.AsyncClient, max_calls: int) -> None:
        self._client = client
        self._max_calls = max_calls
        self.sent = 0

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        if self.sent >= self._max_calls:
            await asyncio.Event().wait()
        self.sent += 1
        return await self._client.post(*args, **kwargs)

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        @asynccontextmanager
        async def _guarded():
            if self.sent >= self._max_calls:
                await asyncio.Event().wait()
            self.sent += 1
            async with self._client.stream(*args, **kwargs) as response:
                yield response

        return _guarded()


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
    credentials: Sequence[Credential] | None = None,
) -> tuple[list[RequestResult], list[int], bool]:
    """前置檢查（B-L1）→ 送出 → 後置檢查（B-L3）。

    只有情境本身的前提（``scenario_cases`` 的組裝、``check_planned_load`` 的
    金鑰數／額度）不成立時丟 ``Unmet``（檢查轉成 SKIP）；``preflight_status``
    的錯誤（status 端點故障、額度功能失效）直接往外拋，由 ``_run_one`` 記為
    FAIL，不能被包裝成前提不成立。第三個回傳值是 retry-storm 是否因
    達到 ``--max-calls`` 而提早停止（其他情境恆為 False）。
    """
    credentials = (
        tuple(credentials) if credentials is not None else ctx.credentials
    )
    await ctx.wait_all_clean(credentials)
    # preflight_status 在 try 外：它的 RemoteAPIError 不轉成 Unmet。
    statuses = await preflight_status(
        ctx.client, ctx.proxy_url, credentials, allow_admin=ctx.options.allow_admin
    )
    per_key = ctx.options.per_key or _per_key(statuses)
    secrets = ctx.secrets
    capped = False
    try:
        if scenario == "retry-storm":
            # 第一波就是 len(credentials) × per_key 個並行請求，
            # 超過上限時一個都不送，直接 SKIP。
            parallel = len(credentials) * per_key
            if parallel > ctx.options.max_calls:
                raise Unmet(
                    f"retry-storm 每一波就要送 {parallel} 個請求"
                    f"（{len(credentials)} 把 key × 每把 {per_key} 個），"
                    f"超過 --max-calls {ctx.options.max_calls}"
                )
            check_planned_load(statuses, model, dict.fromkeys(statuses, per_key))
            rows: list[RequestResult] = []
            counting = _MaxCallsClient(ctx.client, ctx.options.max_calls)
            storm = asyncio.create_task(
                run_retry_storm(
                    counting,  # type: ignore[arg-type]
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
            )
            # retry-storm 的請求數由時間決定，事先算不出來；以實際送出
            # 數（counting.sent）封頂，不看已完成列數——只看 rows 會
            # 漏掉正在進行的並行請求而超送。包裝已保證送出數不超過
            # 上限，達到上限就取消工作階段，停在等待上的 worker
            # 會以 cancelled 列收尾。
            try:
                while not storm.done():
                    if counting.sent >= ctx.options.max_calls:
                        capped = True
                        storm.cancel()
                        break
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                storm.cancel()
                try:
                    await asyncio.gather(storm, return_exceptions=True)
                except asyncio.CancelledError:
                    pass
                raise
            if capped:
                # gather 把 storm 自己的取消收進結果裡；外層被取消時
                # gather 會照常往外拋 CancelledError，不可像直接 await
                # 那樣把外部取消誤當成封頂取消吞掉。storm 若以其他
                # 例外結束（例如取消處理中又出錯），要重新拋出。
                outcomes = await asyncio.gather(storm, return_exceptions=True)
                if isinstance(outcomes[0], BaseException) and not isinstance(
                    outcomes[0], asyncio.CancelledError
                ):
                    raise outcomes[0]
            else:
                await storm
            results = sorted(rows, key=lambda row: row.sequence)
        else:
            cases = scenario_cases(
                scenario, model, credentials, total=total, stream=False, per_key=per_key
            )
            if len(cases) > ctx.options.max_calls:
                raise Unmet(
                    f"需要 {len(cases)} 個請求，超過 --max-calls {ctx.options.max_calls}"
                )
            check_planned_load(
                statuses, model, Counter(case.credential.index for case in cases)
            )
            slots: list[RequestResult | None] = [None] * len(cases)
            if scenario == "fairness":
                # 先送第一把 key 的 FAIRNESS_FIRST_KEY 個，等它們的
                # in_progress 達到預期數（已進佇列）再送其他 key；
                # wait_first_key_in_progress 逾時或請求已先完成時丟
                # LoadConfigurationError，由下面的 except 轉成 Unmet
                # 讓檢查 SKIP，不可默默送出後段。
                await run_simultaneous(
                    ctx.client,
                    ctx.proxy_url,
                    cases,
                    max_tokens=ctx.options.queue_max_tokens,
                    secrets=secrets,
                    result_slots=slots,
                    lead=FAIRNESS_FIRST_KEY,
                    lead_ready=lambda: wait_first_key_in_progress(
                        ctx.client, ctx.proxy_url, credentials[0]
                    ),
                )
            else:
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
    return results, leaked, capped


async def check_burst(ctx: HealthContext) -> Outcome:
    found = _capacity(ctx)
    if isinstance(found, Outcome):
        return found
    model, capacity = found
    total = min(BURST_CAP, queue_limit(capacity))
    if total > ctx.options.max_calls:
        return skipped(
            f"burst 需要 {total} 個請求，超過 --max-calls {ctx.options.max_calls}"
        )
    try:
        results, leaked, _capped = await _scenario(ctx, "burst", model, total=total)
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
    # 後端最多收下 1 個立即放行＋Q 個排隊，超過就回 503；請求數是
    # 3＋（金鑰數−1），只取前 Q−2 把金鑰（留一格餘裕）才保證全部收下。
    # 席位數不影響這個上限：放行間隔本身就會讓請求排隊，是否真的排隊
    # 交給 judge_fairness 依耗時差距判斷，不在此提前 SKIP。
    allowed = queue_limit(capacity) - 2
    use = ctx.credentials[:allowed] if allowed > 0 else ()
    if len(use) < FAIRNESS_MIN_KEYS:
        return skipped(
            f"佇列上限 Q={queue_limit(capacity)}（C={capacity}），容量太小："
            f"fairness 最多只能用 {max(allowed, 0)} 把金鑰，需要至少 "
            f"{FAIRNESS_MIN_KEYS} 把"
        )
    planned = 3 + len(use) - 1
    if planned > ctx.options.max_calls:
        return skipped(
            f"fairness 需要 {planned} 個請求，超過 --max-calls {ctx.options.max_calls}"
        )
    try:
        results, leaked, _capped = await _scenario(
            ctx, "fairness", model, credentials=use
        )
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    outcome = judge_fairness(
        results,
        first_key=use[0].index,
        leaked=leaked,
        release_interval_ms=60000 / (0.9 * capacity),
    )
    outcome.evidence = f"{model}：{outcome.evidence}"
    return outcome


async def check_overflow(ctx: HealthContext) -> Outcome:
    found = _capacity(ctx)
    if isinstance(found, Outcome):
        return found
    model, capacity = found
    total = queue_limit(capacity) + OVERFLOW_EXTRA
    if total > ctx.options.max_calls:
        return skipped(
            f"overflow 需要 {total} 個請求，超過 --max-calls {ctx.options.max_calls}"
        )
    try:
        results, leaked, _capped = await _scenario(ctx, "overflow", model, total=total)
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    outcome = judge_overflow(results, leaked=leaked)
    outcome.evidence = (
        f"{model}（Q={queue_limit(capacity)}，送 {total} 個）：{outcome.evidence}"
    )
    return outcome


def _retry_storm_real_failure(
    results: Sequence[RequestResult], *, leaked: Sequence[int]
) -> bool:
    """封頂時要算失敗的情況（不含「全程沒有成功」）。

    提早停止可能還沒跑到成功，「沒有成功」不算失敗；連線錯誤、
    200 錯誤本文、非預期狀態碼（例如 500）與 in_progress 沒歸 0
    則是真的失敗，封頂也不能蓋掉。
    """
    return (
        any(r.status_code is None for r in results)
        or any(_invalid_200(r) for r in results)
        or any(r.status_code not in STORM_ALLOWED_STATUSES for r in results)
        or bool(leaked)
    )


async def check_retry_storm(ctx: HealthContext) -> Outcome:
    model = _queue_model(ctx)
    if model is None:
        return skipped("沒有可用的模型（用 --queue-model 或 --model 指定）")
    duration = ctx.options.duration
    if duration > 120 and not ctx.options.yes:
        return skipped(f"持續 {duration:g} 秒超過 120 秒，需要 --yes")
    try:
        results, leaked, capped = await _scenario(
            ctx, "retry-storm", model, duration=duration
        )
    except Unmet as exc:
        return skipped(f"前提不成立：{exc}")
    if capped:
        # 封頂是提早取消，cancelled 列不是平台的失敗，排除後再判定；
        # 已完成的列若真的有失敗就回 FAIL，沒有失敗才略過。
        completed = [r for r in results if r.error != "cancelled"]
        outcome = judge_retry_storm(completed, leaked=leaked)
        if outcome.status == FAIL and _retry_storm_real_failure(
            completed, leaked=leaked
        ):
            outcome.evidence = f"{model}，{duration:g} 秒：{outcome.evidence}"
            return outcome
        return skipped(
            f"{model}，{duration:g} 秒：retry-storm 達到 --max-calls "
            f"{ctx.options.max_calls}，停止並略過（沒跑滿 {duration:g} 秒；"
            f"已完成 {len(completed)} 個請求）"
        )
    outcome = judge_retry_storm(results, leaked=leaked)
    outcome.evidence = f"{model}，{duration:g} 秒：{outcome.evidence}"
    return outcome


async def check_unlimited_model(ctx: HealthContext) -> Outcome:
    # 平台不限速看的是 models.json 的 litellm.rpm（false），status 沒有提供；
    # status 的每人上限為不限（limit 為 None）只代表不扣點，兩者互相獨立，
    # 所以只測明確指定的模型，不可自動挑「每人不限」的模型。
    if not ctx.options.unlimited_model:
        return skipped(
            "沒有明確指定平台不限速的模型：用 --unlimited-model MODEL 指定"
            "（models.json 的 litellm.rpm 為 false 的模型）；"
            "status 的每人上限為不限（limit 為 None）不代表平台不限速，"
            "不能自動挑選"
        )
    model = ctx.options.unlimited_model
    if ctx.models and model.lower() not in {m.lower() for m in ctx.models}:
        return skipped(f"--unlimited-model 指定的 {model} 不在 /models 清單中")
    statuses = await ctx.refresh_statuses()
    admins = [c for c in ctx.credentials if statuses[c.index].is_admin]
    if not admins:
        return skipped("需要管理員金鑰與 --allow-admin（管理員沒有點數與同時數限制）")
    if UNLIMITED_MODEL_REQUESTS > ctx.options.max_calls:
        return skipped(
            f"不限速模型需要 {UNLIMITED_MODEL_REQUESTS} 個請求，"
            f"超過 --max-calls {ctx.options.max_calls}"
        )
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
async def _calibrate_queue_model(ctx: HealthContext, model: str) -> Calibration | Outcome:
    """量 combo 實際要打的排隊模型的速度。

    ``calibrate`` 量的是 ``--long-model``、沒指定時取最慢的有限模型，
    與排隊模型可以不同；用它的 ``max_tokens`` 估排隊模型會讓生成時間
    偏離 ``--long-seconds``。量過的結果先查 ``ctx.shared`` 的快取，
    沒量過才送一個校準請求，並照 ``calibrate`` 檢查 ``long_tokens_cap``。
    """
    # 四個來源（shared['calibration']、shared['calibrations']、
    # shared['calibration_measurements'] 的已量清單、剛量到的結果）收斂成
    # 同一個 result，最後統一檢查 long_tokens_cap；快取命中也要檢查，
    # 否則 calibrations 裡量過的快模型會繞過上限直接用來估 max_tokens。
    # calibrate 因超過上限 SKIP 時不會寫入前兩個 key，但
    # calibration_measurements 仍保留量到的結果，不可再量一次。
    cached = ctx.shared.get("calibration")
    if isinstance(cached, Calibration) and cached.model.lower() == model.lower():
        result = cached
    else:
        result = None
        calibrations = ctx.shared.get("calibrations")
        if isinstance(calibrations, dict):
            for item in calibrations.values():
                if isinstance(item, Calibration) and item.model.lower() == model.lower():
                    result = item
                    break
        if result is None:
            measurements = ctx.shared.get("calibration_measurements")
            if isinstance(measurements, (list, tuple)) and measurements:
                first = measurements[0]
                if isinstance(first, (list, tuple)):
                    for item in first:
                        if isinstance(item, Calibration) and item.model.lower() == model.lower():
                            result = item
                            break
        if result is None:
            measured = await _measure(ctx, model)
            if isinstance(measured, Outcome):
                return measured
            result = measured
    if result.max_tokens > ctx.options.long_tokens_cap:
        return skipped(
            f"{result.model} 約 {result.tokens_per_second:.0f} tokens/秒，要生成 "
            f"{ctx.options.long_seconds:g} 秒需要 {result.max_tokens} tokens，超過上限 "
            f"{ctx.options.long_tokens_cap}（模型太快或上限太低；調高 --long-tokens-cap）",
            tokens_per_second=round(result.tokens_per_second, 1),
        )
    return result


async def check_long_under_queue(ctx: HealthContext) -> Outcome:
    model = _queue_model(ctx) or ctx.options.long_model
    if model is None:
        return skipped("沒有可用的模型（用 --queue-model 或 --model 指定）")
    seats = ctx.options.seats.get(model.lower())
    if seats is None:
        return skipped(
            f"沒有 {model} 的席位數 S：在 .env.ai-api-load.local 設 AI_API_SEATS={model}=<S>，或用 --seats {model}=<S>"
        )
    total = seats + COMBO_EXTRA
    if total > ctx.options.max_calls:
        return skipped(
            f"combo 需要 {total} 個請求，超過 --max-calls {ctx.options.max_calls}"
        )
    capacity = ctx.options.capacity.get(model.lower())
    if capacity is None:
        return skipped(
            f"沒有 {model} 的容量 C：在 .env.ai-api-load.local 設 AI_API_CAPACITY={model}=<C>，或用 --capacity {model}=<C>"
        )
    calibration = await _calibrate_queue_model(ctx, model)
    if isinstance(calibration, Outcome):
        return calibration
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
    for credential in ctx.credentials:
        ctx.mark_used(credential)
    # 每個請求各呼叫一次 chat_payload：共用同一份 payload 時隨機前綴相同，
    # 上游快取可能重放先前完成的結果，排隊請求就沒有真的生成。
    responses = await asyncio.gather(
        *(
            timed_request(
                ctx.client,
                ctx.proxy_url,
                c,
                chat_payload(
                    model,
                    max_tokens=calibration.max_tokens,
                    stream=True,
                    prompt=LONG_PROMPT,
                ),
            )
            for c in assigned
        )
    )
    _, leaked = await postflight_status(ctx.client, ctx.proxy_url, ctx.credentials)
    return judge_combo(
        responses, seats=seats, options=ctx.options, leaked=leaked, capacity=capacity
    )


def judge_combo(responses, *, seats, options, leaked, capacity) -> Outcome:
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
    # 後端保活從放行（headers）起算，排隊期間不送 headers 也不送註解；
    # 把每個放行回應的起點移到 headers，排隊時間不算進首字與保活判定。
    verdicts: list[Outcome] = []
    for row in admitted:
        if row.headers_at is None:
            return failed("放行的請求沒有收到 headers，無法判定保活")
        rebased = TimedResponse(
            row.status,
            0.0,
            tuple(
                Chunk(max(0.0, chunk.at - row.headers_at), chunk.data)
                for chunk in row.chunks
            ),
            max(0.0, row.finished_at - row.headers_at),
            row.retry_after,
            row.exception,
            row.aborted,
        )
        verdict = judge_stream(rebased, options)
        if verdict.status == "FAIL":
            return failed(f"放行的請求保活異常：{verdict.evidence}")
        verdicts.append(verdict)
    # judge_stream 對沒跨過保活時間點回 SKIP，不是通過；沒有任何一個
    # 放行請求在 headers 後真的跨過保活時間點時，保活就沒有被測到。
    # 但 SKIP 只能在沒有任何失敗時回傳：leaked 與立即放行數不足都是
    # 真失敗，必須先於這個 SKIP 判斷，否則會把失敗掩蓋成「未測到」。
    keepalive_passed = sum(1 for verdict in verdicts if verdict.status == "PASS")
    # 後端每隔 60 ÷ (0.9 × C) 秒才放行一個，保活時間窗內放行的上限
    # 是 1 ＋ floor(時窗 ÷ 放行間隔)，再受席位數限制；不能直接要求
    # 席位數個請求都落在時窗內（C 小時放行間隔本身就超過時窗）。
    # 預期數仍用時窗 options.keepalive_after 計算，計數則放寬到
    # keepalive_after + keepalive_slack：headers 晚到一點首字與網路
    # 延遲是正常的，落在寬限內仍算立即放行（預設寬限 8 秒）。
    interval = 60.0 / (0.9 * capacity)
    expected = min(seats, 1 + math.floor(options.keepalive_after / interval))
    immediate = [
        r
        for r in admitted
        if r.headers_at is not None
        and r.headers_at <= options.keepalive_after + options.keepalive_slack
    ]
    if len(immediate) < expected:
        return failed(
            f"立刻放行的請求只有 {len(immediate)} 個，少於預期 {expected} 個"
            f"（席位數 {seats}、放行間隔約 {interval:.1f} 秒、"
            f"時窗 {options.keepalive_after:g} 秒＋{options.keepalive_slack:g} 秒寬限）"
        )
    if (failure := _leak_failure(leaked)) is not None:
        return failure
    if admitted and keepalive_passed == 0:
        return skipped(
            f"沒有任何放行請求在 headers 後跨過 {options.keepalive_after:g} 秒的保活時間點"
            "（排隊時間不算，依 headers 起算），無法判定保活"
            "（提高 --long-seconds 或換較慢的模型）"
        )
    return passed(
        f"{len(responses)} 個長生成串流：{len(admitted)} 個放行（{len(immediate)} 個立即、"
        f"{keepalive_passed} 個跨過保活時間點）、{len(rejected)} 個 503；postflight 歸 0",
        admitted=len(admitted),
        rejected=len(rejected),
        immediate=len(immediate),
        keepalive_passed=keepalive_passed,
    )


def _fairness_plan_count(ctx: HealthContext) -> int:
    """dry-run 預覽：有容量設定時依 Q−2 裁剪金鑰數，與 check_fairness 一致。"""
    model = _queue_model(ctx)
    capacity = ctx.options.capacity.get(model.lower()) if model else None
    if capacity is None:
        return 3 + len(ctx.credentials) - 1
    use = min(len(ctx.credentials), max(0, queue_limit(capacity) - 2))
    return 3 + use - 1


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
            f"fairness：{_fairness_plan_count(ctx)} 個請求（需要 AI_API_CAPACITY）"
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
        "平台不限速模型：管理員 key 同時 40 個請求全 200"
        "（需 --allow-admin 與 --unlimited-model 指定平台不限速模型）",
        "40",
        profiles=frozenset({"full"}),
        plan=lambda ctx: (
            f"{UNLIMITED_MODEL_REQUESTS} 個同時請求"
            "（需要管理員 key、--allow-admin 與 --unlimited-model；"
            "每人不限不代表平台不限速）"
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
            "席位數＋2 個長生成串流（需要 AI_API_SEATS 與 AI_API_CAPACITY，會佔滿該模型席位數分鐘）"
        ),
    ),
)
