"""點數檢查的離線測試：每項各有「正確假代理 → PASS」與「故意做錯 → FAIL」。"""

from __future__ import annotations

import json

import httpx
from ai_api_live import points_checks as pc
from ai_api_live.checks import FAIL, PASS, SKIP
from health_support import make_ctx, make_proxy

MODELS = {"model-a": 20, "model-b": 10, "free": None, "off": 0}


def proxy(n=3, **kwargs):
    kwargs.setdefault("limits", dict(MODELS))
    return make_proxy(n, **kwargs)


async def run(check, px, **options):
    ctx = make_ctx(px, **options)
    await ctx.refresh_statuses()
    return await check(ctx), ctx


# ── status-math ─────────────────────────────────────────────
async def test_status_math_passes_on_clean_and_used_accounts():
    px = proxy()
    px.keys["ccai_key2"].used.append((px.clock.now(), 2333))
    outcome, _ = await run(pc.check_status_math, px)
    assert outcome.status == PASS, outcome.evidence


async def test_status_math_fails_when_remaining_is_wrong():
    outcome, _ = await run(pc.check_status_math, proxy(bugs={"status_off_by_one"}))
    assert outcome.status == FAIL
    assert "key 01" in outcome.evidence


async def test_status_math_accepts_admin_and_unlimited_accounts():
    px = proxy(2)
    px.keys["ccai_key1"].admin = True
    px.keys["ccai_key2"].points = None
    outcome, _ = await run(pc.check_status_math, px, allow_admin=True)
    assert outcome.status == PASS, outcome.evidence


# ── shared-pool ─────────────────────────────────────────────
async def test_shared_pool_passes_and_charges_the_shared_account():
    px = proxy()
    outcome, _ = await run(pc.check_shared_pool, px)
    assert outcome.status == PASS, outcome.evidence
    assert px.generated == 3
    assert "點數共用" in outcome.evidence


async def test_shared_pool_fails_when_proxy_undercharges():
    outcome, _ = await run(pc.check_shared_pool, proxy(bugs={"under_charge"}))
    assert outcome.status == FAIL


async def test_shared_pool_skips_without_two_distinct_limited_models():
    px = proxy(limits={"model-a": 20, "model-b": 20})
    outcome, _ = await run(pc.check_shared_pool, px)
    assert outcome.status == SKIP


async def test_shared_pool_does_not_use_model_missing_from_models():
    # status 有 old-model（N 最小），但 /models 沒有它：first／second
    # 都應從上線的有限模型選，不應對 old-model 送請求
    px = proxy(
        limits={"old-model": 5, "model-a": 20, "model-b": 10, "free": None, "off": 0}
    )
    requested: list[str] = []
    original = px.handler

    async def recording(request):
        if request.url.path.endswith("/chat/completions"):
            try:
                requested.append(json.loads(request.content)["model"])
            except (KeyError, TypeError, ValueError):
                pass
        return await original(request)

    px.handler = recording
    ctx = make_ctx(px)
    await ctx.refresh_statuses()
    ctx.models = ("model-a", "model-b")
    outcome = await pc.check_shared_pool(ctx)
    assert outcome.status == PASS, outcome.evidence
    assert "old-model" not in requested
    assert outcome.details["model_a"] == "model-b"
    assert outcome.details["model_b"] == "model-a"


async def test_shared_pool_skips_when_all_limited_models_are_offline():
    # 全部有限模型都不在 /models 時應 SKIP，而不是對下線模型送請求後 FAIL
    px = proxy(limits={"old-model": 5, "old-other": 10})
    ctx = make_ctx(px)
    await ctx.refresh_statuses()
    ctx.models = ("model-a",)
    outcome = await pc.check_shared_pool(ctx)
    assert outcome.status == SKIP, outcome.evidence
    assert px.generated == 0


# ── exhaust ─────────────────────────────────────────────────
async def test_exhaust_passes_with_exact_success_count():
    px = proxy()
    outcome, _ = await run(pc.check_exhaust, px)
    assert outcome.status == PASS, outcome.evidence
    assert outcome.details["successes"] == 10  # model-b：20 點 ÷ 2 點


async def test_exhaust_fails_on_wrong_scope_and_retry_after_and_undercharge():
    for bug in ("wrong_scope", "bad_retry_after", "under_charge"):
        outcome, _ = await run(pc.check_exhaust, proxy(bugs={bug}))
        assert outcome.status == FAIL, bug


async def test_exhaust_skips_when_budget_exceeds_max_calls():
    outcome, _ = await run(pc.check_exhaust, proxy(points=500))
    assert outcome.status == SKIP
    assert "--max-calls" in outcome.evidence
    outcome, _ = await run(pc.check_exhaust, proxy(), max_calls=5)
    assert outcome.status == SKIP


async def test_exhaust_skips_when_window_slides_before_rejection():
    px = proxy()
    original = px.handler

    async def slow(request):
        if request.url.path.endswith("/chat/completions"):
            px.clock.value += 10  # 每次呼叫 10 秒，視窗一直在滑動
        return await original(request)

    px.handler = slow
    outcome, _ = await run(pc.check_exhaust, px)
    assert outcome.status == SKIP


# ── no-charge ───────────────────────────────────────────────
async def test_no_charge_passes_for_unlimited_400_and_offline():
    px = proxy()
    outcome, _ = await run(pc.check_no_charge, px)
    assert outcome.status == PASS, outcome.evidence
    assert "不限模型" in outcome.evidence and "下線模型" in outcome.evidence


async def test_no_charge_fails_when_400_or_unlimited_model_is_charged():
    for bug in ("charge_on_400", "charge_unlimited"):
        outcome, _ = await run(pc.check_no_charge, proxy(bugs={bug}))
        assert outcome.status == FAIL, bug


async def test_no_charge_notes_missing_model_kinds():
    px = proxy(limits={"model-a": 20, "model-b": 10})
    outcome, _ = await run(pc.check_no_charge, px)
    assert outcome.status == PASS
    assert outcome.evidence.count("略過") == 2


async def test_no_charge_fails_when_offline_model_is_not_rejected():
    px = proxy()
    original = px.handler

    async def handler(request):
        response = await original(request)
        if response.status_code == 403:
            return httpx.Response(200, json={"choices": []})
        return response

    px.handler = handler
    outcome, _ = await run(pc.check_no_charge, px)
    assert outcome.status == FAIL


# ── in-progress ─────────────────────────────────────────────
async def test_in_progress_allows_exactly_the_cap():
    px = proxy(generation_delay=0.05)
    outcome, _ = await run(pc.check_in_progress, px)
    assert outcome.status == PASS, outcome.evidence


async def test_in_progress_fails_without_limit_or_with_leak():
    for bug in ("no_in_progress_limit", "leak_in_progress"):
        px = proxy(generation_delay=0.05, bugs={bug})
        outcome, _ = await run(pc.check_in_progress, px)
        assert outcome.status == FAIL, bug


async def test_in_progress_skips_when_unlimited_or_too_many_calls():
    outcome, _ = await run(pc.check_in_progress, proxy(max_in_progress=None))
    assert outcome.status == SKIP
    outcome, _ = await run(pc.check_in_progress, proxy(), max_calls=2)
    assert outcome.status == SKIP


# ── unlimited-account ───────────────────────────────────────
async def test_unlimited_account_passes_for_admin_key():
    px = proxy(2)
    px.keys["ccai_key1"].admin = True
    outcome, _ = await run(
        pc.check_unlimited_account, px, allow_admin=True, max_calls=20
    )
    assert outcome.status == PASS, outcome.evidence


async def test_unlimited_account_fails_when_proxy_rejects():
    px = proxy(2, bugs={"reject_unlimited"})
    px.keys["ccai_key1"].admin = True
    outcome, _ = await run(
        pc.check_unlimited_account, px, allow_admin=True, max_calls=20
    )
    assert outcome.status == FAIL


async def test_unlimited_account_skips_without_such_account():
    outcome, _ = await run(pc.check_unlimited_account, proxy())
    assert outcome.status == SKIP


# ── 換 key 與視窗 ───────────────────────────────────────────
async def test_consuming_checks_prefer_an_unused_key_and_need_no_wait():
    px = proxy(4)
    ctx = make_ctx(px)
    await ctx.refresh_statuses()
    await pc.check_shared_pool(ctx)
    await pc.check_exhaust(ctx)
    assert len(ctx.used_keys) == 2
    assert px.clock.slept == []  # 沒有為了等視窗而睡


async def test_consuming_checks_wait_for_window_when_all_keys_used():
    px = proxy(1)
    ctx = make_ctx(px)
    await ctx.refresh_statuses()
    assert (await pc.check_shared_pool(ctx)).status == PASS
    assert (await pc.check_exhaust(ctx)).status == PASS
    assert sum(px.clock.slept) >= 55
