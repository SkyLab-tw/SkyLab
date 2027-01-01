"""排隊檢查的離線測試：判定函式（合成結果）與包裝情境（假代理）。"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from ai_api_live import queue_checks as qc
from ai_api_live.checks import FAIL, PASS, SKIP
from ai_api_live.core import RemoteAPIError, RequestResult
from ai_api_live.probe import Chunk, TimedResponse
from ai_api_live.settings import HealthOptions
from fake_ai_api import FakeAccount, FakeProxy, KeepaliveProxy, QueuingProxy
from health_support import make_ctx, make_proxy


def row(
    sequence=0, *, key=1, status=200, ms=100, retry_after=None, error=None, sent_ms=0
):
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
        scheduled_ms=sent_ms,
        sent_ms=sent_ms,
        retry_after=retry_after,
    )


def bad_200(sequence=0, *, key=1, ms=100):
    """200 狀態碼但本文是錯誤 JSON（保活後才送的錯誤）：_request_one 標 ok=False。"""
    return RequestResult(
        sequence,
        "m",
        False,
        key,
        200,
        False,
        "invalid_response",
        "choices_or_usage_missing",
        ms,
        None,
        None,
        None,
        None,
        "id",
    )


def _chat_count(px):
    return sum(1 for _, path in px.requests if path.endswith("/chat/completions"))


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


def test_fairness_uses_completion_time_not_sequence_or_duration():
    # key 01 依 sequence 的第 2 個請求完成得早（3000 ms），但依完成
    # 時間排序的第 2 個是 9000 ms，晚於其他每個人的第一個。
    rows = [
        row(0, key=1, ms=1000, sent_ms=9000),
        row(1, key=1, ms=3000, sent_ms=0),
        row(2, key=1, ms=9000, sent_ms=0),
        row(3, key=2, ms=2000, sent_ms=0),
        row(4, key=3, ms=4000, sent_ms=0),
        row(5, key=4, ms=5000, sent_ms=0),
        row(6, key=5, ms=6000, sent_ms=0),
    ]
    assert qc.judge_fairness(rows, first_key=1, leaked=[]).status == PASS
    # 同一把 key 依完成時間排序的第 2 個是 4000 ms，不晚於
    # 其他人中有人（6000 ms）。
    rows[1] = row(1, key=1, ms=3000, sent_ms=0)
    rows[2] = row(2, key=1, ms=4000, sent_ms=0)
    assert qc.judge_fairness(rows, first_key=1, leaked=[]).status == FAIL


def test_fairness_short_release_interval_skips_instead_of_failing():
    # 同一組完成時間：第 2 個在 1500 ms 完成，比其他人最晚的
    # 5000 ms 早。放行間隔 333 ms 時其他 key 晚到就可能讓第 2 個
    # 合法先放行，應 SKIP；間隔 1111 ms 時仍 FAIL。
    rows = _fair(1500, [2000, 3000, 4000, 5000])
    out = qc.judge_fairness(
        rows, first_key=1, leaked=[], release_interval_ms=333
    )
    assert out.status == SKIP, out.evidence
    assert "放行間隔" in out.evidence and "333" in out.evidence
    assert (
        qc.judge_fairness(
            rows, first_key=1, leaked=[], release_interval_ms=1111
        ).status
        == FAIL
    )
    # leaked 是真失敗，不可被短間隔的 SKIP 蓋掉。
    assert (
        qc.judge_fairness(
            rows, first_key=1, leaked=[1], release_interval_ms=333
        ).status
        == FAIL
    )
    # 狀態碼／invalid_response 的失敗也不受放行間隔影響。
    assert (
        qc.judge_fairness(
            [*_fair(9000, [2000, 3000])[:-1], bad_200(9, key=9)],
            first_key=1,
            leaked=[],
            release_interval_ms=333,
        ).status
        == FAIL
    )
    # PASS 的條件不變：間隔再短，第 2 個晚於其他人仍是 PASS。
    assert (
        qc.judge_fairness(
            _fair(9000, [2000, 3000, 4000, 5000]),
            first_key=1,
            leaked=[],
            release_interval_ms=333,
        ).status
        == PASS
    )


def test_fairness_fails_without_sent_ms():
    rows = _fair(9000, [2000, 3000, 4000, 5000])
    rows[0] = row(0, key=1, ms=2000, sent_ms=None)
    assert qc.judge_fairness(rows, first_key=1, leaked=[]).status == FAIL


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


# ── 200 但本文無效（保活後才送錯誤）────────────────────────
def test_judges_fail_on_200_with_invalid_body():
    # 修正前這些全部只看狀態碼，會誤判 PASS。
    assert (
        qc.judge_burst([row(0), bad_200(1)], slack=30, leaked=[]).status == FAIL
    )
    assert (
        qc.judge_fairness(
            [*_fair(9000, [2000, 3000, 4000, 5000])[:-1], bad_200(9, key=9)],
            first_key=1,
            leaked=[],
        ).status
        == FAIL
    )
    assert (
        qc.judge_overflow(
            [row(0), bad_200(1), row(2, status=503, ms=30, retry_after=5)],
            leaked=[],
        ).status
        == FAIL
    )
    assert (
        qc.judge_retry_storm(
            [row(0), bad_200(1), row(2, status=429, ms=20)], leaked=[]
        ).status
        == FAIL
    )
    assert qc.judge_unlimited_model([row(0), bad_200(1)], leaked=[]).status == FAIL
    # ok=True 的 200（例如推理模型只吐 reasoning）仍算成功。
    assert qc.judge_burst([row(0), row(1)], slack=30, leaked=[]).status == PASS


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


async def test_fairness_wrapper_does_not_skip_on_seats_alone():
    # 席位數 ≥ 請求數不代表不會排隊（放行間隔仍會排隊）；檢查應照常送出，
    # 假代理耗時差距太小所以由 judge_fairness SKIP，但不能是席位提前 SKIP。
    out, _ = await run(
        qc.check_fairness, proxy(), capacity={"model-a": 10}, seats={"model-a": 50}
    )
    assert out.status == SKIP and "不會排隊" not in out.evidence
    out, _ = await run(qc.check_fairness, proxy(4), capacity={"model-a": 10})
    assert out.status == SKIP and "5 把" in out.evidence


def queuing_proxy(order, n=5):
    keys = {
        f"ccai_key{i}": FakeAccount(points=20, max_in_progress=3)
        for i in range(1, n + 1)
    }
    return QueuingProxy(
        keys=keys,
        limits={"model-a": 20},
        order=order,
        service_delay=0.4,
        connection_jitter=0.02,
        seed=7,
    )


async def test_fairness_wrapper_fails_against_a_fifo_queuing_proxy():
    # 單席位依到達順序放行：lead 階段先送 key 01 的 3 個並等
    # in_progress 達到 3，才送其他 key；FIFO 仍會先放行 key 01
    # 的第 2、3 個，judge_fairness 依完成時間必須 FAIL。
    out, _ = await run(
        qc.check_fairness, queuing_proxy("fifo"), capacity={"model-a": 10}
    )
    assert out.status == FAIL, out.evidence


async def test_fairness_wrapper_passes_against_a_round_robin_queuing_proxy():
    # 同一個假代理改成依使用者輪流放行：每人第一個先放行，
    # key 01 的第 2 個完成時間晚於其他每個人的第一個。
    out, _ = await run(
        qc.check_fairness, queuing_proxy("round_robin"), capacity={"model-a": 10}
    )
    assert out.status == PASS, out.evidence


class _IntervalTicket:
    def __init__(self, key_value: str, arrival: int) -> None:
        self.key_value = key_value
        self.arrival = arrival
        self.released = asyncio.Event()


class IntervalQueuingProxy(FakeProxy):
    """依放行間隔放行、依使用者輪流的假代理，模擬 AdmissionQueue。

    ``admit``（in_progress 加一）後才入佇列；worker 依
    ``next_release_at`` 放行（放行間隔 60／(0.9×C) 秒），放行
    後才生成。前 3 個（lead）之外的請求先睡 ``tail_delay`` 才
    admit，模擬連線建立延遲：間隔短時 key 01 的第 2 個可能在
    後段請求到達前就放行。``mode="fifo"`` 時只依到達順序放行，
    等於每請求當不同使用者（AdmissionQueue 的 user=None）。
    """

    def __init__(
        self,
        *,
        capacity: int,
        mode: str = "round_robin",
        tail_delay: float = 0.25,
        generation_delay: float = 0.4,
        **kwargs,
    ) -> None:
        super().__init__(generation_delay=generation_delay, **kwargs)
        if mode not in {"round_robin", "fifo"}:
            raise ValueError(f"unknown queue mode: {mode}")
        self.capacity = capacity
        self.mode = mode
        self.tail_delay = tail_delay
        self.interval = 60.0 / (0.9 * capacity)
        self._pending: list[_IntervalTicket] = []
        self._arrival_counter = 0
        self._chat_seen = 0
        self._served: dict[str, int] = {}
        self._next_release_at = 0.0
        self._wakeup = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None

    async def chat(self, request, account):
        seen = self._chat_seen
        self._chat_seen += 1
        if seen >= 3 and self.tail_delay:
            await asyncio.sleep(self.tail_delay)
        payload, rejection = await self.admit(request, account)
        if rejection is not None:
            return rejection
        key_value = request.headers.get("authorization", "").removeprefix(
            "Bearer "
        )
        ticket = _IntervalTicket(key_value, self._arrival_counter)
        self._arrival_counter += 1
        self._pending.append(ticket)
        self._wakeup.set()
        if self._worker is None:
            self._worker = asyncio.create_task(self._serve())
        await ticket.released.wait()
        return await self.generate(payload, account)

    async def _serve(self) -> None:
        while True:
            if not self._pending:
                self._wakeup.clear()
                if self._pending:
                    continue
                await self._wakeup.wait()
                continue
            # 先等到放行時間再挑：等待期間到達的請求也要
            # 參與這一次的輪流／到達順序判斷。
            now = asyncio.get_running_loop().time()
            if self._next_release_at > now:
                await asyncio.sleep(self._next_release_at - now)
                continue
            if self.mode == "round_robin":
                ticket = min(
                    self._pending,
                    key=lambda item: (
                        self._served.get(item.key_value, 0),
                        item.arrival,
                    ),
                )
            else:
                ticket = min(self._pending, key=lambda item: item.arrival)
            self._pending.remove(ticket)
            self._next_release_at = asyncio.get_running_loop().time() + self.interval
            self._served[ticket.key_value] = (
                self._served.get(ticket.key_value, 0) + 1
            )
            ticket.released.set()


def interval_proxy(capacity, mode, n=5):
    keys = {
        f"ccai_key{i}": FakeAccount(points=20, max_in_progress=3)
        for i in range(1, n + 1)
    }
    return IntervalQueuingProxy(
        keys=keys, limits={"model-a": 20}, capacity=capacity, mode=mode
    )


async def test_fairness_wrapper_skips_when_release_interval_too_short_for_late_tail():
    # C=200 的放行間隔約 333 ms：公平佇列也可能在後段請求
    # 到達前放行 key 01 的第 2 個，正常後端不應被判 FAIL。
    out, _ = await run(
        qc.check_fairness,
        interval_proxy(200, "round_robin"),
        capacity={"model-a": 200},
    )
    assert out.status == SKIP, out.evidence
    assert "放行間隔" in out.evidence


async def test_fairness_wrapper_passes_with_interval_round_robin_at_c60():
    # C=60 的放行間隔約 1111 ms，後段請求在第 2 個放行前就
    # 到達，公平佇列把每人第一個排在 key 01 的第 2 個之前。
    out, _ = await run(
        qc.check_fairness,
        interval_proxy(60, "round_robin"),
        capacity={"model-a": 60},
    )
    assert out.status == PASS, out.evidence


async def test_fairness_wrapper_fails_with_interval_fifo_at_c60():
    # 每個請求當不同使用者放行（FIFO），C=60 間隔夠長，
    # 仍應 FAIL，不可被短間隔的 SKIP 蓋掉。
    out, _ = await run(
        qc.check_fairness,
        interval_proxy(60, "fifo"),
        capacity={"model-a": 60},
    )
    assert out.status == FAIL, out.evidence


async def test_fairness_wrapper_trims_keys_to_queue_limit():
    # 20 把 key、C=10（Q=16）時只取前 Q−2=14 把，送 3+13=16 個，
    # 不送 22 個把佇列塞爆而誤判 FAIL。
    px = proxy(20)
    out, _ = await run(qc.check_fairness, px, capacity={"model-a": 10})
    assert _chat_count(px) == 16
    assert out.status == SKIP  # 假代理耗時差距太小，judge 無從判定
    # C=3（Q=4）時 Q−2=2 < 5，容量太小直接 SKIP 且不送請求。
    px = proxy(6)
    out, _ = await run(qc.check_fairness, px, capacity={"model-a": 3})
    assert out.status == SKIP and "容量太小" in out.evidence
    assert _chat_count(px) == 0


async def test_retry_storm_wrapper_and_long_duration_guard():
    px = proxy(3, generation_delay=0.01)
    out, _ = await run(qc.check_retry_storm, px, duration=0.3)
    assert out.status == PASS, out.evidence
    out, _ = await run(qc.check_retry_storm, proxy(3), duration=500.0)
    assert out.status == SKIP and "--yes" in out.evidence


async def test_unlimited_model_wrapper():
    px = proxy(3, limits={"model-a": 20, "free": None})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(
        qc.check_unlimited_model, px, allow_admin=True, unlimited_model="free"
    )
    assert out.status == PASS, out.evidence
    px = proxy(3, limits={"model-a": 20, "free": None}, bugs={"reject_unlimited"})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(
        qc.check_unlimited_model, px, allow_admin=True, unlimited_model="free"
    )
    assert out.status == FAIL
    # 沒明確指定平台不限速模型時 SKIP，即使有每人上限為不限的模型
    # （limit 為 None 只代表不扣點，不代表平台不限速）。
    px = proxy(3, limits={"model-a": 20, "free": None})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(qc.check_unlimited_model, px, allow_admin=True)
    assert out.status == SKIP and "--unlimited-model" in out.evidence
    assert _chat_count(px) == 0
    out, _ = await run(
        qc.check_unlimited_model, proxy(3), allow_admin=True, unlimited_model="free"
    )
    assert out.status == SKIP


async def test_unlimited_model_skips_when_specified_model_not_in_catalogue():
    px = proxy(3, limits={"model-a": 20})
    px.keys["ccai_key1"].admin = True
    ctx = make_ctx(px, allow_admin=True, unlimited_model="ghost", window_poll=1.0)
    ctx.models = ("model-a",)
    out = await qc.check_unlimited_model(ctx)
    assert out.status == SKIP and "ghost" in out.evidence
    assert _chat_count(px) == 0


async def test_preflight_failure_propagates_instead_of_becoming_skip(monkeypatch):
    # status 端點故障／額度功能失效是平台真的壞了：_scenario 不得把它
    # 包成 Unmet 讓檢查 SKIP（_run_one 會把 RemoteAPIError 記成 FAIL）。
    async def broken_preflight(*_args, **_kwargs):
        raise RemoteAPIError("key 01: rate limiting is unavailable")

    monkeypatch.setattr(qc, "preflight_status", broken_preflight)
    ctx = make_ctx(proxy(), capacity={"model-a": 10}, window_poll=1.0)
    await ctx.refresh_statuses()
    with pytest.raises(RemoteAPIError, match="rate limiting is unavailable"):
        await qc.check_burst(ctx)


async def test_queue_checks_skip_when_planned_requests_exceed_max_calls():
    # burst C=10 要 16 個、overflow 要 26 個、fairness 6 把 key 要 8 個。
    px = proxy()
    out, _ = await run(qc.check_burst, px, capacity={"model-a": 10}, max_calls=10)
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 0
    px = proxy(9)
    out, _ = await run(qc.check_overflow, px, capacity={"model-a": 10}, max_calls=20)
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 0
    px = proxy()
    out, _ = await run(qc.check_fairness, px, capacity={"model-a": 10}, max_calls=5)
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 0
    # 不限速模型固定 40 個。
    px = proxy(3, limits={"model-a": 20, "free": None})
    px.keys["ccai_key1"].admin = True
    out, _ = await run(
        qc.check_unlimited_model,
        px,
        allow_admin=True,
        unlimited_model="free",
        max_calls=20,
    )
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 0


async def test_retry_storm_stops_at_max_calls():
    px = proxy(3, generation_delay=0.01)
    out, _ = await run(qc.check_retry_storm, px, duration=5.0, max_calls=1)
    assert out.status == SKIP and "--max-calls" in out.evidence


async def test_retry_storm_first_wave_over_max_calls_sends_nothing():
    # 12 把 key × 每把 3 個並行 = 第一波 36 個，max_calls=5 時
    # 送出前就應 SKIP，一個請求都不送。
    px = proxy(12, generation_delay=0.01)
    out, _ = await run(qc.check_retry_storm, px, duration=5.0, max_calls=5)
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 0


async def test_retry_storm_sent_count_never_exceeds_max_calls():
    # 並行數 9、max_calls=12：第二波只送 3 個就到上限，
    # 實際送出數不可超過 12（只看已完成列數會漏掉進行中的請求）。
    px = proxy(3, generation_delay=0.01)
    out, _ = await run(qc.check_retry_storm, px, duration=5.0, max_calls=12)
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 12


async def test_retry_storm_capped_with_500_before_cap_is_fail():
    class FirstChat500Proxy(FakeProxy):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._seen_chat = False

        async def chat(self, request, account):
            if not self._seen_chat:
                self._seen_chat = True
                return httpx.Response(500, json={"error": {"message": "boom"}})
            return await super().chat(request, account)

    px = FirstChat500Proxy(
        keys={
            f"ccai_key{i}": FakeAccount(points=20, max_in_progress=3)
            for i in range(1, 4)
        },
        limits={"model-a": 20},
        generation_delay=0.01,
    )
    out, _ = await run(qc.check_retry_storm, px, duration=5.0, max_calls=12)
    assert out.status == FAIL, out.evidence
    assert _chat_count(px) <= 12


async def test_retry_storm_capped_with_leaked_in_progress_is_fail(monkeypatch):
    async def leaked_postflight(*_args, **_kwargs):
        return {}, [1]

    monkeypatch.setattr(qc, "postflight_status", leaked_postflight)
    px = proxy(3, generation_delay=0.01)
    out, _ = await run(qc.check_retry_storm, px, duration=5.0, max_calls=12)
    assert out.status == FAIL, out.evidence
    assert _chat_count(px) <= 12


async def test_retry_storm_capped_outer_cancel_is_not_swallowed(monkeypatch):
    """封頂後等待 storm 結束期間外層被取消，取消不可被吞掉繼續跑後置檢查。"""
    cleanup_started = asyncio.Event()

    async def capped_storm(client, *_args, **_kwargs):
        # 假裝已送達上限，讓外層輪詢封頂並取消本任務；被取消後
        # 再停一會兒，給外層取消一個落在封頂收尾期間的時機。
        client.sent = 999
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await asyncio.sleep(30)

    monkeypatch.setattr(qc, "run_retry_storm", capped_storm)
    ctx = make_ctx(proxy(3), duration=5.0, max_calls=12, window_poll=1.0)
    await ctx.refresh_statuses()
    outer = asyncio.create_task(qc.check_retry_storm(ctx))
    await asyncio.wait_for(cleanup_started.wait(), timeout=5)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer


async def test_retry_storm_capped_storm_error_is_reraised(monkeypatch):
    async def failing_storm(client, *_args, **_kwargs):
        client.sent = 999
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("storm failed while stopping")

    monkeypatch.setattr(qc, "run_retry_storm", failing_storm)
    ctx = make_ctx(proxy(3), duration=5.0, max_calls=12, window_poll=1.0)
    await ctx.refresh_statuses()
    with pytest.raises(RuntimeError, match="storm failed while stopping"):
        await qc.check_retry_storm(ctx)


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
    assert (
        qc.judge_combo(
            responses, seats=3, options=OPTIONS, leaked=[], capacity=60
        ).status
        == PASS
    )


def test_combo_fails_on_bad_503_unexpected_status_few_admissions_or_leak():
    base = [tr() for _ in range(3)]
    assert (
        qc.judge_combo(
            [*base, tr(503, retry_after=None)],
            seats=3,
            options=OPTIONS,
            leaked=[],
            capacity=60,
        ).status
        == FAIL
    )
    assert (
        qc.judge_combo(
            [*base, tr(500)], seats=3, options=OPTIONS, leaked=[], capacity=60
        ).status
        == FAIL
    )
    assert (
        qc.judge_combo(
            base[:2] + [tr(headers_at=45.0)],
            seats=3,
            options=OPTIONS,
            leaked=[],
            capacity=60,
        ).status
        == FAIL
    )
    assert (
        qc.judge_combo(base, seats=3, options=OPTIONS, leaked=[1], capacity=60).status
        == FAIL
    )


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
        capacity={"model-a": 10},
        yes=True,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
    )
    assert out.status == PASS, out.evidence


async def test_combo_wrapper_skips_when_seats_plus_extra_exceeds_max_calls():
    # S=2 要送 4 個，--max-calls 3 時在校準前就 SKIP，不送任何生成請求。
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
        max_calls=3,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
    )
    assert out.status == SKIP and "--max-calls" in out.evidence
    assert _chat_count(px) == 0


def test_combo_queued_long_passes_with_first_token_right_after_headers():
    # 排隊約 50 秒後放行、0.5 秒出首字（放行後沒有註解是正常的），
    # 保活應依 headers 起算判定，不應因絕對時間超過 30 秒就 FAIL。
    queued = TimedResponse(
        200,
        50.0,
        tuple(
            [Chunk(t, b": keep-alive\n\n") for t in (52.0, 64.0, 76.0, 88.0, 100.0)]
            + [
                Chunk(50.5, b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'),
                Chunk(
                    110.0,
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
                ),
            ]
        ),
        110.0,
    )
    responses = [tr() for _ in range(3)] + [queued]
    out = qc.judge_combo(responses, seats=3, options=OPTIONS, leaked=[], capacity=60)
    assert out.status == PASS, out.evidence


def test_combo_skips_when_no_request_crosses_keepalive_after_headers():
    # 全部在 20 秒內結束（headers 後也沒跨過 30 秒）：judge_stream 回 SKIP，
    # 不是通過；舊實作只把 FAIL 當失敗，會誤判 PASS「保活正常」。
    responses = [tr(finished=20.0) for _ in range(3)]
    out = qc.judge_combo(responses, seats=3, options=OPTIONS, leaked=[], capacity=60)
    assert out.status == SKIP, out.evidence
    assert "跨過" in out.evidence


def test_combo_failures_take_precedence_over_no_keepalive_skip():
    # 所有請求都沒跨過保活時間點時，若 leaked 或立即放行數不足，
    # 是真失敗，不可被「未測到保活」的 SKIP 蓋掉。
    short = [tr(finished=20.0) for _ in range(3)]
    assert (
        qc.judge_combo(short, seats=3, options=OPTIONS, leaked=[1], capacity=60).status
        == FAIL
    )
    few_immediate = [
        tr(finished=20.0),
        tr(finished=20.0),
        tr(headers_at=45.0, finished=60.0),
    ]
    assert (
        qc.judge_combo(
            few_immediate, seats=3, options=OPTIONS, leaked=[], capacity=60
        ).status
        == FAIL
    )


@pytest.mark.parametrize("capacity", [9, 18, 20, 40])
def test_combo_immediate_allows_keepalive_slack(capacity):
    # S=24、放行間隔 60/(0.9*C)，headers 依間隔＋0.5 秒產生：
    # 預期數用 30 秒時窗算，計數放寬到 30＋8 秒寬限才夠數。
    interval = 60.0 / (0.9 * capacity)
    responses = [
        tr(headers_at=i * interval + 0.5, finished=i * interval + 60.5)
        for i in range(24)
    ]
    assert (
        qc.judge_combo(
            responses, seats=24, options=OPTIONS, leaked=[], capacity=capacity
        ).status
        == PASS
    )
    doubled = [
        tr(headers_at=i * interval * 2 + 0.5, finished=i * interval * 2 + 60.5)
        for i in range(24)
    ]
    assert (
        qc.judge_combo(
            doubled, seats=24, options=OPTIONS, leaked=[], capacity=capacity
        ).status
        == FAIL
    )


def test_combo_immediate_expected_uses_release_interval_not_seats():
    # C=10 時放行間隔約 6.7 秒，30 秒內最多放行 5 個；席位 24 不可能
    # 在時窗內全部放行，預期數應是 min(席位, 1 + floor(時窗 ÷ 間隔))。
    immediate = [tr() for _ in range(5)]
    queued = [tr(headers_at=40.0, finished=100.0) for _ in range(2)]
    out = qc.judge_combo(
        [*immediate, *queued], seats=24, options=OPTIONS, leaked=[], capacity=10
    )
    assert out.status == PASS, out.evidence
    out = qc.judge_combo(
        [*immediate[:3], *queued], seats=24, options=OPTIONS, leaked=[], capacity=10
    )
    assert out.status == FAIL, out.evidence


async def test_combo_wrapper_skips_without_capacity():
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
    assert out.status == SKIP and "AI_API_CAPACITY" in out.evidence
    assert _chat_count(px) == 0


def _combo_stream_response():
    chunks = (
        Chunk(0.15, b": keep-alive\n\n"),
        Chunk(0.3, b": keep-alive\n\n"),
        Chunk(0.45, b": keep-alive\n\n"),
        Chunk(0.6, b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'),
        Chunk(
            0.6,
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        ),
    )
    return TimedResponse(200, 0.0, chunks, 0.6)


async def test_combo_calibrates_queue_model_and_sends_distinct_payloads(monkeypatch):
    from ai_api_live.keepalive_checks import Calibration

    measured: list[str] = []

    async def fake_measure(_ctx, model):
        measured.append(model)
        return Calibration(model, 10.0, 0.1, 999)

    monkeypatch.setattr(qc, "_measure", fake_measure)
    payloads: list[dict] = []

    async def fake_timed_request(_client, _proxy_url, _credential, payload, **_kw):
        payloads.append(payload)
        return _combo_stream_response()

    monkeypatch.setattr(qc, "timed_request", fake_timed_request)
    px = KeepaliveProxy(
        keys={f"ccai_key{i}": FakeAccount() for i in range(1, 4)},
        limits={"fast-model": 20, "slow-model": 20},
        total=1.0,
    )
    out, _ = await run(
        qc.check_long_under_queue,
        px,
        seats={"fast-model": 2},
        capacity={"fast-model": 10},
        queue_model="fast-model",
        long_model="slow-model",
        yes=True,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
    )
    assert out.status == PASS, out.evidence
    assert measured == ["fast-model"]
    assert len(payloads) == 4
    assert {p["model"] for p in payloads} == {"fast-model"}
    assert {p["max_tokens"] for p in payloads} == {999}
    assert len({p["messages"][0]["content"] for p in payloads}) == 4


async def test_combo_skips_when_queue_model_calibration_exceeds_the_cap(monkeypatch):
    from ai_api_live.keepalive_checks import Calibration

    async def fake_measure(_ctx, model):
        return Calibration(model, 1000.0, 0.1, 9999)

    monkeypatch.setattr(qc, "_measure", fake_measure)
    px = KeepaliveProxy(
        keys={f"ccai_key{i}": FakeAccount() for i in range(1, 4)},
        limits={"model-a": 20},
        total=1.0,
    )
    out, _ = await run(
        qc.check_long_under_queue,
        px,
        seats={"model-a": 2},
        capacity={"model-a": 10},
        yes=True,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
        long_tokens_cap=10,
    )
    assert out.status == SKIP, out.evidence
    assert "上限" in out.evidence
    assert _chat_count(px) == 0


async def test_combo_cached_calibration_over_cap_skips_without_sending(monkeypatch):
    # 快取命中也要檢查 long_tokens_cap：shared['calibrations'] 裡已有
    # 排隊模型的校準值且 max_tokens 超過上限時，必須 SKIP 且不送生成請求。
    from ai_api_live.keepalive_checks import Calibration

    async def forbidden_measure(_ctx, _model):
        raise AssertionError("快取命中不應再送校準請求")

    monkeypatch.setattr(qc, "_measure", forbidden_measure)
    px = KeepaliveProxy(
        keys={f"ccai_key{i}": FakeAccount() for i in range(1, 4)},
        limits={"model-a": 20},
        total=1.0,
    )
    ctx = make_ctx(
        px,
        seats={"model-a": 2},
        capacity={"model-a": 10},
        yes=True,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
        long_tokens_cap=10,
        window_poll=1.0,
    )
    ctx.shared["calibrations"] = {"model-a": Calibration("model-a", 1000.0, 0.1, 999)}
    await ctx.refresh_statuses()
    out = await qc.check_long_under_queue(ctx)
    assert out.status == SKIP, out.evidence
    assert "上限" in out.evidence
    assert _chat_count(px) == 0


async def test_combo_single_cached_calibration_over_cap_skips(monkeypatch):
    from ai_api_live.keepalive_checks import Calibration

    async def forbidden_measure(_ctx, _model):
        raise AssertionError("快取命中不應再送校準請求")

    monkeypatch.setattr(qc, "_measure", forbidden_measure)
    px = KeepaliveProxy(
        keys={f"ccai_key{i}": FakeAccount() for i in range(1, 4)},
        limits={"model-a": 20},
        total=1.0,
    )
    ctx = make_ctx(
        px,
        seats={"model-a": 2},
        capacity={"model-a": 10},
        yes=True,
        keepalive_after=0.3,
        keepalive_interval=0.15,
        headers_early=0.1,
        keepalive_slack=0.25,
        long_seconds=0.6,
        long_tokens_cap=10,
        window_poll=1.0,
    )
    ctx.shared["calibration"] = Calibration("model-a", 1000.0, 0.1, 999)
    await ctx.refresh_statuses()
    out = await qc.check_long_under_queue(ctx)
    assert out.status == SKIP, out.evidence
    assert "上限" in out.evidence
    assert _chat_count(px) == 0


async def test_calibrate_queue_model_reuses_measurements_after_calibrate_over_cap(
    monkeypatch,
):
    # calibrate 因超過上限 SKIP 時不會寫入 calibration／calibrations，
    # 但 calibration_measurements 仍保留量到的結果：combo 校準應重用
    # 它並照樣檢查上限，不可再呼叫 _measure。
    from ai_api_live import keepalive_checks as kc

    px = KeepaliveProxy(
        keys={f"ccai_key{i}": FakeAccount() for i in range(1, 4)},
        limits={"model-a": 20},
        total=1.0,
    )
    ctx = make_ctx(
        px,
        long_model="model-a",
        long_seconds=0.6,
        long_tokens_cap=10,
        window_poll=1.0,
    )
    await ctx.refresh_statuses()
    first = await kc.calibrate(ctx)
    assert first.status == SKIP, first.evidence
    assert "上限" in first.evidence
    assert "calibration" not in ctx.shared
    assert "calibrations" not in ctx.shared
    assert ctx.shared["calibration_measurements"][0]

    async def forbidden_measure(_ctx, _model):
        raise AssertionError("已量過的模型不應再送校準請求")

    monkeypatch.setattr(qc, "_measure", forbidden_measure)
    result = await qc._calibrate_queue_model(ctx, "model-a")
    assert result.status == SKIP, result.evidence
    assert "上限" in result.evidence


def test_request_payload_adds_a_unique_prefix_each_call():
    # queue.* 情境經 _request_one → _request_payload，每次呼叫都要有
    # 不同前綴，否則上游快取會重放先前完成的結果。
    from ai_api_live.http import _request_payload

    contents = {
        _request_payload("model-a", stream=False, max_tokens=16)["messages"][0][
            "content"
        ]
        for _ in range(5)
    }
    assert len(contents) == 5
