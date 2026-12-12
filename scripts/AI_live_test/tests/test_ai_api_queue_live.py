"""排隊檢查的離線測試：判定函式（合成結果）與包裝情境（假代理）。"""

from __future__ import annotations

from ai_api_live import queue_checks as qc
from ai_api_live.checks import FAIL, PASS, SKIP
from ai_api_live.core import RequestResult
from ai_api_live.probe import Chunk, TimedResponse
from ai_api_live.settings import HealthOptions
from fake_ai_api import FakeAccount, KeepaliveProxy
from health_support import make_ctx, make_proxy


def row(sequence=0, *, key=1, status=200, ms=100, retry_after=None, error=None):
    return RequestResult(
        sequence,
        "m",
        False,
        key,
        status,
        status == 200,
        error,
        None,
        ms,
        None,
        1,
        1,
        2,
        "id",
        retry_after=retry_after,
    )


# ── burst ───────────────────────────────────────────────────
def test_burst_passes_when_all_ok_and_not_too_slow():
    rows = [row(i, ms=5000) for i in range(10)]
    assert qc.judge_burst(rows, slack=30, leaked=[]).status == PASS


def test_burst_fails_on_non_200_too_slow_or_leak():
    assert (
        qc.judge_burst([row(0), row(1, status=503)], slack=30, leaked=[]).status == FAIL
    )
    assert qc.judge_burst([row(0, ms=151_000)], slack=30, leaked=[]).status == FAIL
    assert qc.judge_burst([row(0, ms=149_000)], slack=30, leaked=[]).status == PASS
    assert qc.judge_burst([row(0)], slack=30, leaked=[2]).status == FAIL


# ── fairness ────────────────────────────────────────────────
def _fair(second_ms, others_ms):
    rows = [row(0, key=1, ms=others_ms[0]), row(1, key=1, ms=second_ms)]
    rows += [row(2 + i, key=2 + i, ms=ms) for i, ms in enumerate(others_ms)]
    return rows


def test_fairness_passes_when_same_user_second_request_waits_longer():
    out = qc.judge_fairness(
        _fair(9000, [2000, 3000, 4000, 5000]), first_key=1, leaked=[]
    )
    assert out.status == PASS


def test_fairness_fails_when_same_user_second_request_is_faster():
    out = qc.judge_fairness(
        _fair(1500, [2000, 3000, 4000, 5000]), first_key=1, leaked=[]
    )
    assert out.status == FAIL


def test_fairness_fails_on_errors_and_leaks_and_skips_without_queueing():
    assert (
        qc.judge_fairness(
            [*_fair(9000, [2000, 3000])[:-1], row(9, key=9, status=503)],
            first_key=1,
            leaked=[],
        ).status
        == FAIL
    )
    assert (
        qc.judge_fairness(
            _fair(9000, [2000, 3000, 4000, 5000]), first_key=1, leaked=[3]
        ).status
        == FAIL
    )
    assert (
        qc.judge_fairness(
            _fair(500, [300, 350, 400, 450]), first_key=1, leaked=[]
        ).status
        == SKIP
    )


# ── overflow ────────────────────────────────────────────────
def test_overflow_passes_with_fast_503_and_retry_after():
    rows = [row(i) for i in range(5)] + [
        row(10 + i, status=503, ms=30, retry_after=5) for i in range(3)
    ]
    out = qc.judge_overflow(rows, leaked=[])
    assert out.status == PASS and out.details["rejected"] == 3


def test_overflow_fails_when_rejection_is_slow_or_lacks_retry_after():
    assert (
        qc.judge_overflow(
            [row(0), row(1, status=503, ms=1500, retry_after=5)], leaked=[]
        ).status
        == FAIL
    )
    assert (
        qc.judge_overflow(
            [row(0), row(1, status=503, ms=30, retry_after=None)], leaked=[]
        ).status
        == FAIL
    )
    assert (
        qc.judge_overflow(
            [row(0), row(1, status=503, ms=30, retry_after=999)], leaked=[]
        ).status
        == FAIL
    )


def test_overflow_fails_without_any_503_or_with_other_status_or_leak():
    assert qc.judge_overflow([row(0), row(1)], leaked=[]).status == FAIL
    assert (
        qc.judge_overflow([row(0), row(1, status=429, ms=30)], leaked=[]).status == FAIL
    )
    assert (
        qc.judge_overflow(
            [row(0), row(1, status=503, ms=30, retry_after=5)], leaked=[1]
        ).status
        == FAIL
    )


# ── retry-storm / unlimited-model ───────────────────────────
def test_retry_storm_verdicts():
    ok = [row(0), row(1, status=429, ms=20), row(2, status=503, ms=20)]
    assert qc.judge_retry_storm(ok, leaked=[]).status == PASS
    assert (
        qc.judge_retry_storm(
            [*ok, row(3, status=None, error="timeout")], leaked=[]
        ).status
        == FAIL
    )
    assert qc.judge_retry_storm([*ok, row(3, status=500)], leaked=[]).status == FAIL
    assert qc.judge_retry_storm([row(0, status=429)], leaked=[]).status == FAIL
    assert qc.judge_retry_storm(ok, leaked=[2]).status == FAIL


def test_unlimited_model_verdicts():
    assert (
        qc.judge_unlimited_model([row(i) for i in range(5)], leaked=[]).status == PASS
    )
    assert (
        qc.judge_unlimited_model([row(0), row(1, status=429)], leaked=[]).status == FAIL
    )
    assert qc.judge_unlimited_model([row(0)], leaked=[1]).status == FAIL


# ── 包裝情境（假代理）──────────────────────────────────────
def proxy(n=6, **kwargs):
    kwargs.setdefault("limits", {"model-a": 20})
    kwargs.setdefault("generation_delay", 0.05)
    return make_proxy(n, **kwargs)


async def run(check, px, **options):
    ctx = make_ctx(px, **{"window_poll": 1.0, **options})
    await ctx.refresh_statuses()
    return await check(ctx), ctx


async def test_burst_wrapper_passes_against_a_healthy_proxy():
    out, _ = await run(qc.check_burst, proxy(), capacity={"model-a": 10})
    assert out.status == PASS, out.evidence
    assert out.details["total"] == 16  # floor(1.65 × 10)


async def test_burst_wrapper_fails_when_proxy_rejects_some_requests():
    px = proxy(queue_capacity=5)
    out, _ = await run(qc.check_burst, px, capacity={"model-a": 10})
    assert out.status == FAIL


async def test_queue_checks_skip_without_capacity_with_a_clear_reason():
    for check in (qc.check_burst, qc.check_fairness, qc.check_overflow):
        out, _ = await run(check, proxy())
        assert out.status == SKIP
        assert "AI_API_CAPACITY" in out.evidence


async def test_burst_wrapper_skips_when_keys_are_not_enough():
    out, _ = await run(qc.check_burst, proxy(3), capacity={"model-a": 10})
    assert out.status == SKIP
    assert "前提不成立" in out.evidence


async def test_per_key_override_lets_admin_keys_carry_a_bigger_burst():
    def admin_proxy():
        px = proxy(3)
        for key in px.keys.values():
            key.admin = True
        return px

    options = {
        "capacity": {"model-a": 10},
        "allow_admin": True,
        "queue_model": "model-a",
    }
    out, _ = await run(qc.check_burst, admin_proxy(), **options)
    assert out.status == SKIP and "前提不成立" in out.evidence
    out, _ = await run(qc.check_burst, admin_proxy(), per_key=6, **options)
    assert out.status == PASS, out.evidence
    assert out.details["total"] == 16


async def test_overflow_wrapper_passes_and_fails_like_the_real_contract():
    px = proxy(9, queue_capacity=10)
    out, _ = await run(qc.check_overflow, px, capacity={"model-a": 10})
    assert out.status == PASS, out.evidence
    assert out.details["rejected"] >= 1
    for bug in ("slow_reject", "no_retry_after"):
        out, _ = await run(
            qc.check_overflow,
            proxy(9, queue_capacity=10, bugs={bug}),
            capacity={"model-a": 10},
        )
        assert out.status == FAIL, bug


async def test_overflow_wrapper_fails_when_nothing_is_rejected():
    out, _ = await run(qc.check_overflow, proxy(9), capacity={"model-a": 10})
    assert out.status == FAIL


async def test_fairness_wrapper_skips_when_seats_cover_every_request():
    out, _ = await run(
        qc.check_fairness, proxy(), capacity={"model-a": 10}, seats={"model-a": 50}
    )
    assert out.status == SKIP and "不會排隊" in out.evidence
    out, _ = await run(qc.check_fairness, proxy(4), capacity={"model-a": 10})
    assert out.status == SKIP and "5 把" in out.evidence


async def test_retry_storm_wrapper_and_long_duration_guard():
    px = proxy(3, generation_delay=0.01)
    out, _ = await run(qc.check_retry_storm, px, duration=0.3)
    assert out.status == PASS, out.evidence
    out, _ = await run(qc.check_retry_storm, proxy(3), duration=500.0)
    assert out.status == SKIP and "--yes" in out.evidence


async def test_unlimited_model_wrapper():
    px = proxy(3, limits={"model-a": 20, "free": None})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(qc.check_unlimited_model, px, allow_admin=True)
    assert out.status == PASS, out.evidence
    px = proxy(3, limits={"model-a": 20, "free": None}, bugs={"reject_unlimited"})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(qc.check_unlimited_model, px, allow_admin=True)
    assert out.status == FAIL
    out, _ = await run(qc.check_unlimited_model, proxy(3), allow_admin=True)
    assert out.status == SKIP
    px = proxy(3, limits={"model-a": 20})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(qc.check_unlimited_model, px, allow_admin=True)
    assert out.status == SKIP


# ── combo ───────────────────────────────────────────────────
OPTIONS = HealthOptions()


def tr(status=200, headers_at=2.0, retry_after=None, finished=60.0):
    """放行後每 12 秒一個 SSE 註解，最後才出現 token（首字晚於 30 秒）。"""
    times = []
    moment = headers_at
    while moment < finished - 1:
        times.append(moment)
        moment += 12.0
    chunks = [Chunk(t, b": keep-alive\n\n") for t in times]
    chunks.append(
        Chunk(finished - 0.1, b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
    )
    chunks.append(
        Chunk(
            finished,
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )
    )
    return TimedResponse(status, headers_at, tuple(chunks), finished, retry_after)


def test_combo_passes_when_seats_admit_immediately_and_extras_wait_or_503():
    responses = [tr() for _ in range(3)] + [
        tr(headers_at=40.0),
        tr(503, retry_after=7),
    ]
    assert qc.judge_combo(responses, seats=3, options=OPTIONS, leaked=[]).status == PASS


def test_combo_fails_on_bad_503_unexpected_status_few_admissions_or_leak():
    base = [tr() for _ in range(3)]
    assert (
        qc.judge_combo(
            [*base, tr(503, retry_after=None)], seats=3, options=OPTIONS, leaked=[]
        ).status
        == FAIL
    )
    assert (
        qc.judge_combo([*base, tr(500)], seats=3, options=OPTIONS, leaked=[]).status
        == FAIL
    )
    assert (
        qc.judge_combo(
            base[:2] + [tr(headers_at=45.0)],
            seats=3,
            options=OPTIONS,
            leaked=[],
        ).status
        == FAIL
    )
    assert qc.judge_combo(base, seats=3, options=OPTIONS, leaked=[1]).status == FAIL


async def test_combo_wrapper_skips_without_seats_and_passes_on_a_scaled_proxy():
    out, _ = await run(qc.check_long_under_queue, proxy(3))
    assert out.status == SKIP and "AI_API_SEATS" in out.evidence
    px = KeepaliveProxy(
        keys={f"ccai_key{i}": FakeAccount() for i in range(1, 4)},
        limits={"model-a": 20},
        total=1.0,
    )
    out, _ = await run(
        qc.check_long_under_queue,
        px,
        seats={"model-a": 2},
        yes=True,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
    )
    assert out.status == PASS, out.evidence
