"""點數檢查：資料導向，預期值全從 /rate-limit/status 算，不改任何後台設定。

預期值：每次扣點 ``max(1, 20000 // N)``（千分之一點），``N`` 是 status
``model_limits[].limit``；帳號預算 ``limit_per_minute × 1000``；模型 ``remaining``
= ``(預算 - 已用) // 扣點``。
"""

from __future__ import annotations

import asyncio
from typing import Any

from .checks import (
    Check,
    HealthContext,
    NoEligibleKey,
    Outcome,
    failed,
    passed,
    skipped,
)
from .core import Credential
from .probe import (
    LONG_PROMPT,
    AccountStatus,
    Call,
    call_chat,
    call_cost,
    chat_payload,
    read_status,
)

# 對最小 N 的模型連續呼叫的點數視窗是 60 秒；超過這個時間還沒 429 就不能下結論
EXHAUST_WINDOW_LIMIT = 55.0
IN_PROGRESS_SETTLE_SECONDS = 5.0
IN_PROGRESS_POLL_SECONDS = 0.5


def _limited_account(status: AccountStatus) -> bool:
    return not status.is_admin and status.limit_per_minute is not None


def _view(status: AccountStatus) -> tuple[Any, ...]:
    """用量相關欄位；比較前後是否「沒扣點」。"""
    return (
        status.current_usage,
        status.remaining,
        tuple(
            (m.model.lower(), m.current, m.remaining)
            for m in sorted(status.models.values(), key=lambda m: m.model.lower())
        ),
    )


async def _chat(
    ctx: HealthContext,
    credential: Credential,
    model: str,
    *,
    max_tokens: int = 1,
    stream: bool = False,
    prompt: str | None = None,
) -> Call:
    ctx.mark_used(credential)
    payload = chat_payload(
        model,
        max_tokens=max_tokens,
        stream=stream,
        **({} if prompt is None else {"prompt": prompt}),
    )
    return await call_chat(ctx.client, ctx.proxy_url, credential, payload)


def _describe(call: Call) -> str:
    return f"HTTP {call.status}" if call.status is not None else str(call.exception)


# ── points.status-math ──────────────────────────────────────
def _status_math_problem(label: str, status: AccountStatus) -> str | None:
    if status.is_admin:
        if (
            status.models
            or status.limit_per_minute is not None
            or status.remaining is not None
        ):
            return f"{label}: 管理員的點數與 model_limits 應為無限／空"
        return None
    for item in status.models.values():
        if item.limit == 0 and item.remaining != 0:
            return f"{label}: 下線模型 {item.model} 的 remaining 應為 0（得到 {item.remaining}）"
        if item.limit is None and item.remaining is not None:
            return f"{label}: 不限模型 {item.model} 的 remaining 應為 null（得到 {item.remaining}）"
    if status.limit_per_minute is None:
        if status.remaining is not None:
            return f"{label}: 點數無限時 remaining 應為 null"
        leaked = [m.model for m in status.limited_models() if m.remaining is not None]
        if leaked:
            return f"{label}: 點數無限時 {leaked[0]}.remaining 應為 null"
        return None
    if not status.used_candidates():
        sample = status.limited_models()[:1]
        shown = (
            f"{sample[0].model}.current={sample[0].current}, remaining={sample[0].remaining}"
            if sample
            else "沒有有限模型"
        )
        return (
            f"{label}: 沒有任何已用點數能同時解釋 status（預算 {status.limit_per_minute} 點，"
            f"current_usage={status.current_usage}, remaining={status.remaining}, {shown}）"
        )
    return None


async def check_status_math(ctx: HealthContext) -> Outcome:
    statuses = await ctx.refresh_statuses()
    for index, status in statuses.items():
        problem = _status_math_problem(f"key {index:02d}", status)
        if problem:
            return failed(problem)
    return passed(
        f"{len(statuses)} 把金鑰的 remaining 與 (預算 − 已用) ÷ 扣點 一致",
        keys=len(statuses),
    )


# ── points.shared-pool ──────────────────────────────────────
async def check_shared_pool(ctx: HealthContext) -> Outcome:
    try:
        credential, before = await ctx.clean_credential(_limited_account)
    except NoEligibleKey:
        return skipped("沒有點數有限的一般帳號金鑰")
    limited = ctx.available_limited_models(before)
    wanted = (ctx.default_model() or "").lower()
    first = next((m for m in limited if m.model.lower() == wanted), None) or (
        limited[0] if limited else None
    )
    second = next(
        (m for m in limited if first and call_cost(m.limit) != call_cost(first.limit)),
        None,
    )
    if first is None or second is None:
        return skipped("需要兩個每人上限 N 不同的有限模型")
    budget = before.budget or 0
    cost_a = call_cost(first.limit)
    times = min(3, budget // cost_a - 1)
    if times < 1:
        return skipped(f"{first.model} 單次扣點太大，預算不夠安全呼叫")
    for _ in range(times):
        call = await _chat(ctx, credential, first.model)
        if call.status != 200:
            return failed(f"呼叫 {first.model} 失敗：{_describe(call)}")
    after = await read_status(ctx.client, ctx.proxy_url, credential)
    expected = {u + times * cost_a for u in before.used_candidates()}
    matched = sorted(expected & set(after.used_candidates()))
    if not matched:
        return failed(
            f"呼叫 {first.model} {times} 次（每次 {cost_a / 1000:g} 點）後，"
            f"status 無法對應到預期扣點 {times * cost_a / 1000:g} 點"
            f"（{first.model}.remaining={after.model_status(first.model).remaining if after.model_status(first.model) else '?'}，"
            f"{second.model}.remaining={after.model_status(second.model).remaining if after.model_status(second.model) else '?'}）"
        )
    other = after.model_status(second.model)
    if other is None or other.remaining is None or second.remaining is None:
        return failed(f"{second.model} 的 remaining 缺失")
    if (
        times * cost_a >= call_cost(second.limit)
        and other.remaining >= second.remaining
    ):
        return failed(
            f"{second.model}.remaining 沒有因 {first.model} 的呼叫而減少"
            f"（{second.remaining} → {other.remaining}）"
        )
    return passed(
        f"呼叫 {first.model} ×{times} 後，{second.model}.remaining "
        f"{second.remaining} → {other.remaining}（點數共用）",
        model_a=first.model,
        model_b=second.model,
        calls=times,
    )


# ── points.exhaust ──────────────────────────────────────────
def _plan_exhaust(ctx: HealthContext) -> str:
    model = ctx.default_model()
    for status in ctx.statuses.values():
        item = status.model_status(model) if model else None
        if _limited_account(status) and item and item.remaining:
            return f"最多 {item.remaining + 1} 個請求（{item.model}）"
    return "≤ 20 個請求"


async def check_exhaust(ctx: HealthContext) -> Outcome:
    try:
        credential, before = await ctx.clean_credential(_limited_account)
    except NoEligibleKey:
        return skipped("沒有點數有限的一般帳號金鑰")
    model = ctx.default_model()
    item = before.model_status(model) if model else None
    if item is None or item.limit is None or item.limit <= 0 or item.remaining is None:
        return skipped(f"{model or '(無模型)'} 不是有限模型，無法耗盡點數")
    remaining = item.remaining
    if remaining + 1 > ctx.options.max_calls:
        return skipped(
            f"耗盡需要 {remaining + 1} 個請求，超過 --max-calls {ctx.options.max_calls}"
        )
    started = ctx.clock()
    successes = 0
    rejected: Call | None = None
    for _ in range(remaining + 1):
        call = await _chat(ctx, credential, item.model)
        if call.status == 200:
            successes += 1
        elif call.status == 429:
            rejected = call
            break
        else:
            return failed(
                f"第 {successes + 1} 次呼叫回 {_describe(call)}（預期 200 或 429）"
            )
    elapsed = ctx.clock() - started
    if rejected is None:
        if elapsed > EXHAUST_WINDOW_LIMIT:
            return skipped(
                f"{remaining + 1} 次呼叫花了 {elapsed:.0f} 秒，點數視窗已滑動，無法判定"
            )
        return failed(
            f"呼叫 {remaining + 1} 次都沒有 429（預期第 {remaining + 1} 次被擋）"
        )
    problems: list[str] = []
    if successes != remaining:
        problems.append(f"成功 {successes} 次，預期 {remaining} 次")
    if rejected.scope != "account":
        problems.append(f"429 scope={rejected.scope!r}，預期 'account'")
    if rejected.detail.get("limit") != before.limit_per_minute:
        problems.append(
            f"429 limit={rejected.detail.get('limit')!r}，預期 {before.limit_per_minute}"
        )
    if rejected.retry_after != 60:
        problems.append(f"Retry-After={rejected.retry_after!r}，預期 60")
    after = await read_status(ctx.client, ctx.proxy_url, credential)
    left = after.model_status(item.model)
    if left is None or left.remaining != 0:
        problems.append(
            f"耗盡後 {item.model}.remaining={left.remaining if left else '?'}，預期 0"
        )
    if problems:
        return failed("；".join(problems), successes=successes, expected=remaining)
    return passed(
        f"{item.model} 成功 {successes} 次後第 {successes + 1} 次回 429 "
        f"(scope=account, limit={before.limit_per_minute}, Retry-After=60)，remaining=0",
        successes=successes,
        expected=remaining,
    )


# ── points.no-charge ────────────────────────────────────────
async def check_no_charge(ctx: HealthContext) -> Outcome:
    try:
        credential, before = await ctx.clean_credential(_limited_account)
    except NoEligibleKey:
        return skipped("沒有點數有限的一般帳號金鑰")
    notes: list[str] = []

    async def unchanged(label: str) -> str | None:
        after = await read_status(ctx.client, ctx.proxy_url, credential)
        if _view(after) != _view(before):
            return f"{label} 後用量改變了：{_view(before)[:2]} → {_view(after)[:2]}"
        return None

    unlimited = next((m for m in before.models.values() if m.limit is None), None)
    if unlimited is None:
        notes.append("不限模型：略過（沒有這類模型）")
    else:
        for _ in range(3):
            call = await _chat(ctx, credential, unlimited.model)
            if call.status != 200:
                return failed(f"不限模型 {unlimited.model} 呼叫失敗：{_describe(call)}")
        if problem := await unchanged(f"呼叫不限模型 {unlimited.model} 3 次"):
            return failed(problem)
        notes.append(f"不限模型 {unlimited.model} ×3 不扣點")

    model = ctx.default_model() or next(iter(before.models), "model")
    ctx.mark_used(credential)
    bad_json = await call_chat(
        ctx.client, ctx.proxy_url, credential, content=b"{not valid json"
    )
    missing = await call_chat(
        ctx.client,
        ctx.proxy_url,
        credential,
        {"messages": [{"role": "user", "content": "x"}], "max_tokens": 1},
    )
    for label, call in (("壞 JSON", bad_json), ("缺 model", missing)):
        if call.status != 400:
            return failed(f"{label} 回 {_describe(call)}（預期 400）")
    if problem := await unchanged("送出 400 請求"):
        return failed(problem)
    notes.append(f"400 ×2 不扣點（{model} 未被呼叫）")

    offline = next((m for m in before.models.values() if m.limit == 0), None)
    if offline is None:
        notes.append("下線模型：略過（沒有這類模型）")
    else:
        call = await _chat(ctx, credential, offline.model)
        if call.status != 403 or call.error_code != "model_not_allowed":
            return failed(
                f"下線模型 {offline.model} 回 {_describe(call)} code={call.error_code!r}"
                "（預期 403 model_not_allowed）"
            )
        if problem := await unchanged(f"呼叫下線模型 {offline.model}"):
            return failed(problem)
        notes.append(f"下線模型 {offline.model} → 403 且不扣點")
    return passed("；".join(notes))


# ── points.in-progress ──────────────────────────────────────
def _long_tokens(ctx: HealthContext) -> int:
    return min(ctx.options.long_tokens_cap, 256)


async def check_in_progress(ctx: HealthContext) -> Outcome:
    try:
        credential, before = await ctx.clean_credential(_limited_account)
    except NoEligibleKey:
        return skipped("沒有點數有限的一般帳號金鑰")
    cap = before.max_in_progress
    if cap is None:
        return skipped("帳號同時進行數無限")
    if cap + 1 > ctx.options.max_calls:
        return skipped(
            f"需要 {cap + 1} 個請求，超過 --max-calls {ctx.options.max_calls}"
        )
    model = ctx.default_model()
    item = before.model_status(model) if model else None
    if item is None or item.limit is None or item.limit <= 0:
        return skipped(f"{model or '(無模型)'} 不是有限模型")
    if (cap + 1) * call_cost(item.limit) > (before.budget or 0):
        return skipped(f"點數不夠同時送 {cap + 1} 個 {item.model} 請求")
    calls = await asyncio.gather(
        *(
            _chat(
                ctx,
                credential,
                item.model,
                max_tokens=_long_tokens(ctx),
                stream=True,
                prompt=LONG_PROMPT,
            )
            for _ in range(cap + 1)
        )
    )
    ok = [c for c in calls if c.status == 200]
    if any(not c.completed for c in ok):
        return failed("有放行的串流沒有完整結束（沒收到 data: [DONE]）")
    limited = [c for c in calls if c.status == 429 and c.scope == "in_progress"]
    other = [c for c in calls if c not in ok and c not in limited]
    if other:
        return failed(
            "出現非預期結果："
            + ", ".join(sorted({_describe(c) + f" scope={c.scope}" for c in other}))
        )
    if len(ok) != cap or len(limited) != 1:
        return failed(
            f"同時送 {cap + 1} 個：200 有 {len(ok)} 個、429 in_progress 有 {len(limited)} 個，預期 {cap} 與 1"
        )
    deadline = ctx.clock() + IN_PROGRESS_SETTLE_SECONDS
    while True:
        after = await read_status(ctx.client, ctx.proxy_url, credential)
        if after.in_progress == 0:
            break
        if ctx.clock() >= deadline:
            return failed(f"全部結束後 in_progress 仍是 {after.in_progress}")
        await ctx.sleep(IN_PROGRESS_POLL_SECONDS)
    return passed(
        f"同時送 {cap + 1} 個：{cap} 個 200、1 個 429 scope=in_progress；結束後 in_progress=0",
        cap=cap,
    )


# ── points.unlimited-account ────────────────────────────────
async def check_unlimited_account(ctx: HealthContext) -> Outcome:
    try:
        credential, status = await ctx.clean_credential(
            lambda s: s.limit_per_minute is None
        )
    except NoEligibleKey:
        return skipped(
            "沒有點數無限的帳號（需要 --allow-admin 與管理員金鑰，或被設為無限的帳號）"
        )
    model = ctx.default_model() or (ctx.models[0] if ctx.models else None)
    if model is None:
        return skipped("沒有可用模型")
    total = ctx.options.max_calls
    width = min(8, status.max_in_progress or 8)
    rejected = 0
    sent = 0
    while sent < total:
        batch = min(width, total - sent)
        calls = await asyncio.gather(
            *(_chat(ctx, credential, model) for _ in range(batch))
        )
        sent += batch
        for call in calls:
            if call.status == 429:
                rejected += 1
            elif call.status != 200:
                return failed(f"呼叫回 {_describe(call)}（預期 200）")
    if rejected:
        return failed(f"連續 {total} 次呼叫出現 {rejected} 個 429（點數應為無限）")
    return passed(f"連續 {total} 次呼叫（{model}）沒有 429", calls=total)


CHECKS = (
    Check(
        "points.status-math",
        "points",
        check_status_math,
        "零請求：每個模型的 remaining 等於 (預算 − 已用) ÷ 扣點",
        "0",
    ),
    Check(
        "points.shared-pool",
        "points",
        check_shared_pool,
        "呼叫模型 A 後，模型 B 的 remaining 同步減少（點數共用）",
        "3",
        plan=lambda _ctx: "最多 3 個請求（2 個模型）",
    ),
    Check(
        "points.exhaust",
        "points",
        check_exhaust,
        "連續呼叫到第一個 429：成功次數、scope、limit、Retry-After、remaining=0",
        "≤ 20",
        profiles=frozenset({"full"}),
        plan=_plan_exhaust,
    ),
    Check(
        "points.no-charge",
        "points",
        check_no_charge,
        "不限模型、400、下線模型 403 都不扣點",
        "≤ 3",
        plan=lambda _ctx: "最多 3 個請求＋2 個 400（不扣點）",
    ),
    Check(
        "points.in-progress",
        "points",
        check_in_progress,
        "同時送 M+1 個：M 個 200、1 個 429 scope=in_progress，結束後歸 0",
        "M+1",
        plan=lambda ctx: "M+1 個串流請求（M 為帳號同時進行數）",
    ),
    Check(
        "points.unlimited-account",
        "points",
        check_unlimited_account,
        "點數無限的帳號連續 --max-calls 次不出現 429",
        "≤ 120",
        profiles=frozenset({"full"}),
        plan=lambda ctx: f"{ctx.options.max_calls} 個請求（僅無限帳號）",
    ),
)
