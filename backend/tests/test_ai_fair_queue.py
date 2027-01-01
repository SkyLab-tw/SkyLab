"""公平排隊（AdmissionQueue）：依模型容量的速率放行、使用者輪流、讓位、逾時與 cooldown。

時鐘與計時器都換成虛擬時間：放行間隔與 120 秒排隊時限可以精確驗證，不必真的等。
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import statistics
from collections.abc import Callable
from typing import Any

import pytest

from app.core import metrics
from app.services.llm_gateway import relay_service as relay
from app.services.monitoring import ai_metrics


class _Handle:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


async def drain() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class VirtualTime:
    """AdmissionQueue 的 clock 與 call_later；advance() 依序觸發到期的計時器。"""

    def __init__(self) -> None:
        self.now = 0.0
        self._timers: list[tuple[float, int, _Handle, Callable[[], None]]] = []
        self._order = itertools.count()

    def __call__(self) -> float:
        return self.now

    def call_later(self, delay: float, callback: Callable[[], None]) -> _Handle:
        handle = _Handle()
        heapq.heappush(
            self._timers,
            (self.now + max(0.0, delay), next(self._order), handle, callback),
        )
        return handle

    async def advance(self, seconds: float) -> None:
        target = self.now + seconds
        await drain()
        while self._timers and self._timers[0][0] <= target:
            when, _, handle, callback = heapq.heappop(self._timers)
            if handle.cancelled:
                continue
            self.now = max(self.now, when)
            callback()
            await drain()
        self.now = target
        await drain()


def make_queue(
    vt: VirtualTime,
    capacity: int | dict[str, int | None] = 60,
    *,
    timeout: float = 120.0,
    max_in_progress: int = 300,
    seats: int | dict[str, int | None] = 1000,
    max_processing: int = 1000,
) -> relay.AdmissionQueue:
    def capacity_for(model: str | None) -> int | None:
        if isinstance(capacity, dict):
            return capacity.get(model or "", 60)
        return capacity

    def seats_for(model: str | None) -> int | None:
        if isinstance(seats, dict):
            return seats.get(model or "", 1000)
        return seats

    return relay.AdmissionQueue(
        wait_timeout_seconds=timeout,
        max_in_progress=max_in_progress,
        capacity=capacity_for,
        seats=seats_for,
        max_processing=max_processing,
        clock=vt,
        call_later=vt.call_later,
    )


class Releases:
    """記錄放行時間與順序；放行後立即歸還（速率放行與處理中數量無關）。"""

    def __init__(self, queue: relay.AdmissionQueue, vt: VirtualTime) -> None:
        self.queue = queue
        self.vt = vt
        self.log: list[tuple[float, str | None, str | None]] = []
        self.rejected: list[tuple[str | None, str | None, relay.AdmissionRejected]] = []
        self.waits: dict[str, float] = {}

    def submit(
        self, model: str = "A", user: str | None = None, label: str | None = None
    ) -> asyncio.Task[Any]:
        ticket = self.queue.ticket(model, user=user)
        sent_at = self.vt.now

        async def run() -> Any:
            try:
                lease = await self.queue.acquire(ticket)
            except relay.AdmissionRejected as exc:
                self.rejected.append((user, label, exc))
                return exc
            self.log.append((self.vt.now, model, label or user))
            if label is not None:
                self.waits[label] = self.vt.now - sent_at
            lease.release()
            return lease

        return asyncio.create_task(run())

    def times(self) -> list[float]:
        return [when for when, _, _ in self.log]


def max_in_any_window(times: list[float], window: float = 60.0) -> int:
    ordered = sorted(times)
    best = 0
    for index, start in enumerate(ordered):
        count = sum(1 for when in ordered[index:] if when < start + window - 1e-9)
        best = max(best, count)
    return best


# ─── A15：放行速率 ────────────────────────────────────────────────────────────


async def test_release_rate_is_capacity_times_point_nine() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    tasks = []
    # 200 個請求在 100 秒內陸續送達（20 位使用者輪流），超過速率的部分排隊
    for index in range(200):
        tasks.append(releases.submit(user=f"u{index % 20}"))
        await vt.advance(0.5)
    await vt.advance(240)
    await asyncio.gather(*tasks)

    times = releases.times()
    assert len(times) + len(releases.rejected) == 200
    assert max_in_any_window(times) <= 54
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    assert min(gaps) >= 60 / 54 - 0.001
    # 持續有人排隊時確實以每分鐘 54 個放行，不是更慢
    # （視窗起點與放行時間的相位不同，半開視窗內是 53 或 54 個）
    assert sum(1 for when in times if 10 <= when < 70) in (53, 54)
    assert queue.waiting == queue.active == 0


async def test_idle_queue_does_not_bank_releases() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    await vt.advance(600)
    tasks = [releases.submit(user=f"u{index}") for index in range(5)]
    await vt.advance(10)
    await asyncio.gather(*tasks)
    gaps = [later - earlier for earlier, later in itertools.pairwise(releases.times())]
    assert min(gaps) >= 60 / 54 - 0.001


# ─── A16：使用者輪流 ──────────────────────────────────────────────────────────


async def test_users_take_turns() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    tasks = [releases.submit(user="A", label=f"A{i}") for i in range(1, 6)]
    tasks += [
        releases.submit(user="B", label="B1"),
        releases.submit(user="C", label="C1"),
    ]
    await vt.advance(30)
    await asyncio.gather(*tasks)
    assert [label for _, _, label in releases.log] == [
        "A1",
        "B1",
        "C1",
        "A2",
        "A3",
        "A4",
        "A5",
    ]


async def test_newcomer_is_not_queued_behind_second_requests() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    tasks = [releases.submit(user="A", label=f"A{i}") for i in range(1, 4)]
    await vt.advance(0.5)
    tasks.append(releases.submit(user="D", label="D1"))
    await vt.advance(30)
    await asyncio.gather(*tasks)
    assert [label for _, _, label in releases.log] == ["A1", "D1", "A2", "A3"]


# ─── A17：佇列滿時讓位 ────────────────────────────────────────────────────────


async def test_full_queue_displaces_the_heaviest_users_newest_request() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    queue.queue_limit = lambda _model: 4  # type: ignore[method-assign, assignment]
    releases = Releases(queue, vt)
    head = releases.submit(user="X", label="X1")  # 立即放行
    await drain()
    a = [releases.submit(user="A", label=f"A{i}") for i in range(1, 5)]
    await drain()
    assert queue.waiting == 4

    b1 = releases.submit(user="B", label="B1")
    await drain()
    assert queue.waiting == 4
    assert isinstance(await a[3], relay.AdmissionRejected)
    displaced = a[3].result()
    assert displaced.reason == "displaced" and displaced.retry_after >= 1

    b2 = releases.submit(user="B", label="B2")
    await drain()
    assert isinstance(await a[2], relay.AdmissionRejected)
    # A、B 各排 2 個：B 再送就是自己排最多，拒絕新請求
    b3 = releases.submit(user="B", label="B3")
    rejected = await b3
    assert isinstance(rejected, relay.AdmissionRejected)
    assert rejected.reason == "queue_full" and (rejected.retry_after or 0) >= 1

    await vt.advance(30)
    await asyncio.gather(head, *a, b1, b2)
    assert [label for _, _, label in releases.log] == ["X1", "A1", "B1", "A2", "B2"]


async def test_accepted_requests_survive_late_cut_ins() -> None:
    """真實驗收 B5 的情境：一個帳號排滿佇列，之後有人依輪流規則插到前面。

    10 秒緩衝容得下的插隊次數 k 滿足 (佇列上限 + k) × 放行間隔 < 120：容量 10 是 1 次、容量 60 是 8 次。
    """
    vt = VirtualTime()
    queue = make_queue(vt, 10)  # 每 6.67 秒放行一個、佇列上限 16
    releases = Releases(queue, vt)
    own = [releases.submit(user="A", label=f"A{i}") for i in range(28)]
    await drain()
    assert len(releases.log) == 1 and len(releases.rejected) == 11
    assert all(r.reason == "queue_full" for _, _, r in releases.rejected)
    await vt.advance(50)
    cut_in = releases.submit(user="B", label="B")
    await vt.advance(130)
    await asyncio.gather(*own, cut_in)
    assert len(releases.rejected) == 11  # 被收下的 17 個與插隊的 1 個都沒有逾時
    assert len(releases.log) == 18
    assert max(releases.waits.values()) < 120


async def test_capacity_60_queue_absorbs_eight_cut_ins() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)  # 每 1.11 秒放行一個、佇列上限 99
    releases = Releases(queue, vt)
    own = [releases.submit(user="A", label=f"A{i}") for i in range(110)]
    await drain()
    assert len(releases.rejected) == 10
    await vt.advance(30)
    cut_ins = [releases.submit(user=f"u{i}", label=f"u{i}") for i in range(8)]
    await vt.advance(130)
    await asyncio.gather(*own, *cut_ins)
    assert len(releases.rejected) == 10
    assert len(releases.log) == 108
    assert max(releases.waits.values()) < 120


# ─── A18：逾時與取消 ──────────────────────────────────────────────────────────


async def test_queue_timeout_is_120_seconds() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 1)  # 每 66.7 秒放行一個
    queue.queue_limit = lambda _model: 10  # type: ignore[method-assign, assignment]
    releases = Releases(queue, vt)
    tasks = [releases.submit(user=f"u{i}", label=f"u{i}") for i in range(3)]
    await vt.advance(119.9)
    assert len(releases.log) == 2 and not releases.rejected
    await vt.advance(0.2)
    await asyncio.gather(*tasks)
    assert [label for _, label, _ in releases.rejected] == ["u2"]
    assert releases.rejected[0][2].reason == "timeout"
    assert queue.waiting == 0 and not queue._retained


async def test_cancelled_waiter_does_not_use_a_release() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    head = releases.submit(user="X", label="X")
    first = releases.submit(user="A", label="A")
    second = releases.submit(user="B", label="B")
    await drain()
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert queue.waiting == 1
    await vt.advance(60 / 54)
    await asyncio.gather(head, second)
    assert releases.log[1] == (pytest.approx(60 / 54), "A", "B")  # type: ignore[comparison-overlap]


# ─── A19：模型之間互不影響 ────────────────────────────────────────────────────


async def test_a_full_model_does_not_block_another() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, {"A": 1, "B": 60})
    releases = Releases(queue, vt)
    held = [releases.submit("A", user=f"u{i}") for i in range(3)]
    await drain()
    assert len(queue._models["A"].waiters) == queue.queue_limit("A")
    other = releases.submit("B", user="v", label="B1")
    await drain()
    assert other.done() and releases.log[-1] == (0.0, "B", "B1")
    await vt.advance(200)
    await asyncio.gather(*held)


# ─── A21：100 人模擬 ──────────────────────────────────────────────────────────


async def test_hundred_users_are_all_served_within_the_wait_budget() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    tasks = [releases.submit(user=f"u{i}", label=f"u{i}") for i in range(100)]
    await vt.advance(200)
    await asyncio.gather(*tasks)
    assert not releases.rejected and len(releases.log) == 100
    assert max(releases.waits.values()) <= 120
    assert max_in_any_window(releases.times()) <= 54


async def test_heavy_user_does_not_delay_light_users() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    tasks = [releases.submit(user="heavy", label=f"heavy{i}") for i in range(1, 4)]
    tasks += [releases.submit(user=f"u{i}", label=f"u{i}") for i in range(9)]
    await vt.advance(60)
    await asyncio.gather(*tasks)
    light = statistics.mean(releases.waits[f"u{i}"] for i in range(9))
    assert light <= releases.waits["heavy2"]


# ─── LiteLLM 429 的暫停與 probe（保留的防線） ─────────────────────────────────


async def test_cooldown_single_probe_stale_success_and_probe_failure() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 6_000_000)
    stale = await queue.acquire(queue.ticket("A"))
    await vt.advance(1)
    ticket = queue.ticket("A")
    rejected = await queue.acquire(ticket)
    queue.rate_limited(rejected, "5")
    retry = asyncio.create_task(queue.acquire(ticket))
    fresh = asyncio.create_task(queue.acquire(queue.ticket("A")))
    await drain()
    assert queue.waiting == 2
    other = await queue.acquire(queue.ticket("B"))
    queue.accepted(stale)
    assert queue._models["A"].recovering
    await vt.advance(5)
    probe = await retry
    assert probe.probe and not fresh.done()
    queue.rate_limited(probe, "10")
    retried = asyncio.create_task(queue.acquire(ticket))
    await drain()
    assert queue._models["A"].cooldown_until == 16
    await vt.advance(9.9)
    assert not retried.done() and not fresh.done()
    await vt.advance(0.1)
    next_probe = await retried
    queue.accepted(next_probe)
    assert not queue._models["A"].recovering
    await vt.advance(0.001)
    following = await fresh
    for lease in (stale, next_probe, following, other):
        lease.release()
    assert queue.active == queue.waiting == 0


async def test_probe_cancel_returns_the_probe_right() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 6_000_000)
    ticket = queue.ticket("A")
    initial = await queue.acquire(ticket)
    queue.rate_limited(initial, "1")
    pending = asyncio.create_task(queue.acquire(ticket))
    await drain()
    vt.now = 1
    queue.dispatch()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(pending)
    assert queue.active == 0 and queue._models["A"].probe is None
    await vt.advance(1)
    replacement = await queue.acquire(queue.ticket("A"))
    assert replacement.probe
    replacement.release()


async def test_wait_budget_is_not_reset_on_requeue() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 6_000_000, timeout=10)
    ticket = queue.ticket("A", user="u")
    first = await queue.acquire(ticket)
    queue.rate_limited(first, "4")
    retry = asyncio.create_task(queue.acquire(ticket))
    await vt.advance(4)
    probe = await retry
    assert ticket.wait_remaining == 6
    queue.rate_limited(probe, "20")
    again = asyncio.create_task(queue.acquire(ticket))
    await vt.advance(6)
    with pytest.raises(relay.AdmissionRejected, match="timeout"):
        await asyncio.gather(again)
    assert queue.waiting == queue.active == 0


async def test_requeued_after_rate_limit_keeps_its_round() -> None:
    """上游 429 重排的請求沿用原輪次，不該排到其他人的第一個請求後面。"""
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    ticket = queue.ticket("A", user="u0")
    first = await queue.acquire(ticket)
    assert ticket.tag == 1
    queue.rate_limited(first, "1")
    others = [
        asyncio.create_task(queue.acquire(queue.ticket("A", user=f"u{i}")))
        for i in range(1, 4)
    ]
    retry = asyncio.create_task(queue.acquire(ticket))
    await drain()
    assert queue.waiting == 4
    # probe 要同時等冷卻（1 秒）與放行間隔：首筆放行把
    # next_release_at 推到 60/54≈1.11 秒，只推進冷卻還不放行
    await vt.advance(2)
    await drain()
    assert retry.done()
    probe = retry.result()
    assert probe.probe and not any(task.done() for task in others)
    probe.release()
    await vt.advance(10)
    for task in others:
        task.result().release()
    assert queue.waiting == queue.active == 0


async def test_requeued_after_rate_limit_keeps_its_round_with_sibling_waiting() -> None:
    """同一使用者另有請求在排隊時，收到 429 重排的請求仍沿用原輪次。

    u0 的第一個請求已放行（輪次 1）、第二個請求在排隊（輪次 2），u1 的
    請求在排隊（輪次 1）。第一個請求收到 429 後重排時若重算輪次，會排到
    輪次 2 的請求後面；正確行為是仍是輪次 1，恢復後先當 probe 放行。
    """
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    ticket = queue.ticket("A", user="u0")
    first = await queue.acquire(ticket)
    assert ticket.tag == 1
    second_ticket = queue.ticket("A", user="u0")
    second = asyncio.create_task(queue.acquire(second_ticket))
    other_ticket = queue.ticket("A", user="u1")
    other = asyncio.create_task(queue.acquire(other_ticket))
    await drain()
    assert queue.waiting == 2
    assert second_ticket.tag == 2 and other_ticket.tag == 1
    queue.rate_limited(first, "1")
    retry = asyncio.create_task(queue.acquire(ticket))
    await drain()
    assert queue.waiting == 3
    assert ticket.tag == 1
    # probe 要同時等冷卻（1 秒）與放行間隔：首筆放行把
    # next_release_at 推到 60/54≈1.11 秒，只推進冷卻還不放行
    await vt.advance(2)
    await drain()
    assert retry.done()
    probe = retry.result()
    assert probe.probe and not second.done() and not other.done()
    probe.release()
    await vt.advance(10)
    await drain()
    assert second.done() and other.done()
    second.result().release()
    other.result().release()
    assert queue.waiting == queue.active == 0


async def test_cancelled_waiter_gives_back_its_round() -> None:
    """排隊中取消的請求不算用掉一輪：重送應排在別人的第二個請求之前。"""
    vt = VirtualTime()
    queue = make_queue(vt, 60)
    releases = Releases(queue, vt)
    head = releases.submit(user="X", label="X")
    await drain()
    a1 = releases.submit(user="A", label="A1")
    b1 = releases.submit(user="B", label="B1")
    b2 = releases.submit(user="B", label="B2")
    await drain()
    assert queue.waiting == 3
    a1.cancel()
    await asyncio.gather(a1, return_exceptions=True)
    assert queue.waiting == 2
    a2 = releases.submit(user="A", label="A2")
    await drain()
    await vt.advance(30)
    await asyncio.gather(head, b1, b2, a2)
    assert [label for _, _, label in releases.log] == ["X", "B1", "A2", "B2"]


async def test_timed_out_waiter_gives_back_its_round() -> None:
    """排隊逾時同樣退回輪次，下一個請求從原輪次重新起算。"""
    vt = VirtualTime()
    queue = make_queue(vt, capacity=600, seats=1, timeout=10)
    holder = await queue.acquire(queue.ticket("A", user="long"))
    waiter = asyncio.create_task(queue.acquire(queue.ticket("A", user="A")))
    await drain()
    assert queue._models["A"].user_tags["A"] == 1
    await vt.advance(10)
    with pytest.raises(relay.AdmissionRejected, match="timeout"):
        await asyncio.gather(waiter)
    assert queue._models["A"].user_tags["A"] == 0
    holder.release()
    ticket = queue.ticket("A", user="A")
    lease = await queue.acquire(ticket)
    assert ticket.tag == 1
    lease.release()


async def test_bounded_backoff_and_cooldown_never_shortened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 6_000_000)
    monkeypatch.setattr(
        "app.services.llm_gateway.relay_service.random.uniform", lambda *_: 1.0
    )
    delays = []
    for _ in range(5):
        lease = await queue.acquire(queue.ticket("A"))
        delays.append(queue.rate_limited(lease, "invalid"))
        await vt.advance(delays[-1])
    assert delays == [5, 10, 20, 30, 30]


async def test_shutdown_wakes_waiters_and_refuses_new_admission() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 1)
    first = await queue.acquire(queue.ticket("A"))
    pending = asyncio.create_task(queue.acquire(queue.ticket("A")))
    await drain()
    await queue.close()
    with pytest.raises(relay.AdmissionRejected, match="shutdown"):
        await asyncio.gather(pending)
    with pytest.raises(relay.AdmissionRejected, match="shutdown"):
        await queue.acquire(queue.ticket("A"))
    first.release()
    assert queue.waiting == queue.active == 0


# ─── 指標 ────────────────────────────────────────────────────────────────────


async def test_model_gauges_return_to_zero() -> None:
    ai_metrics.reset_known_models()
    ai_metrics.remember_models(["gauge-model"])

    def gauge(metric: Any) -> float:
        return float(metric.labels(model="gauge-model")._value.get())

    vt = VirtualTime()
    queue = make_queue(vt, 60)
    first = await queue.acquire(queue.ticket("gauge-model"))
    waiter = asyncio.create_task(queue.acquire(queue.ticket("gauge-model")))
    await drain()
    assert (
        gauge(metrics.AI_PROXY_MODEL_INFLIGHT),
        gauge(metrics.AI_PROXY_MODEL_WAITING),
    ) == (1, 1)
    await vt.advance(60 / 54)
    second = await waiter
    assert (
        gauge(metrics.AI_PROXY_MODEL_INFLIGHT),
        gauge(metrics.AI_PROXY_MODEL_WAITING),
    ) == (2, 0)
    first.release()
    second.release()
    assert (
        gauge(metrics.AI_PROXY_MODEL_INFLIGHT),
        gauge(metrics.AI_PROXY_MODEL_WAITING),
    ) == (0, 0)
    ai_metrics.reset_known_models()


async def _hold(queue: relay.AdmissionQueue, model: str, user: str) -> Any:
    return await queue.acquire(queue.ticket(model, user=user))


# ─── 不限速模型（litellm.rpm: false → 容量與席位為 None） ─────────────────────


async def test_unlimited_model_keeps_cooldown_and_single_probe() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, capacity={"F": None}, seats={"F": None})
    ticket = queue.ticket("F")
    first = await queue.acquire(ticket)
    queue.rate_limited(first, "5")
    retry = asyncio.create_task(queue.acquire(ticket))
    fresh = [asyncio.create_task(queue.acquire(queue.ticket("F"))) for _ in range(3)]
    await drain()
    assert queue.waiting == 4
    await vt.advance(4.9)
    assert not retry.done()
    await vt.advance(0.1)
    probe = await retry
    assert probe.probe and not any(task.done() for task in fresh)
    queue.accepted(probe)
    await drain()
    assert all(task.done() for task in fresh)
    for lease in [probe, *(task.result() for task in fresh)]:
        lease.release()
    assert queue.active == queue.waiting == 0


async def test_unlimited_waiter_times_out_when_processing_stays_full() -> None:
    vt = VirtualTime()
    queue = make_queue(vt, capacity={"F": None}, seats={"F": None}, max_processing=1)
    holder = asyncio.create_task(_hold(queue, "F", "long"))
    waiter = asyncio.create_task(_hold(queue, "F", "short"))
    await vt.advance(120)
    assert isinstance(waiter.exception(), relay.AdmissionRejected)
    assert waiter.exception().reason == "timeout"
    assert waiter.exception().retry_after == 1
    holder.result().release()


async def test_overloaded_retry_after_with_limited_and_unlimited_waiting() -> None:
    vt = VirtualTime()
    queue = make_queue(
        vt,
        capacity={"A": 60, "F": None},
        seats={"A": 1, "F": None},
        max_processing=2,
    )
    tasks = [
        asyncio.create_task(_hold(queue, model, f"{model}{i}"))
        for model in ("A", "F")
        for i in range(3)
    ]
    await vt.advance(0)
    assert {model for model, state in queue._models.items() if state.waiters} == {
        "A",
        "F",
    }
    # 有限模型 A 有 2 個在等、間隔 60/54 秒：ceil(2 × 60/54) = 3；
    # 不限速模型 F 的 2 個等待者不列入分子，否則會算成 ceil(4 × 60/54) = 5
    assert queue._overloaded_retry_after() == 3
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in tasks:
        if not task.cancelled() and task.exception() is None:
            task.result().release()
