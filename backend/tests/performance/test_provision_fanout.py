"""層 2 壓測：200 個克隆請求的 fan-out 吞吐（無 DB / PVE / Redis）。

走 REDIS_ENABLED=false 的本機 fallback：入列 → 行程內 runner → 註冊的
``vm_request.provision`` handler。驗證：併發峰值 == 上限（名額滿時 Retry
重排且真的發生過重排）、每個 request 恰好處理一次（job id 去重）、
總耗時顯著優於循序。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from app.core.config import settings as core_settings
from app.infrastructure.queue import dispatch, registry
from app.infrastructure.worker import background_tasks
from app.services.scheduling import provision_pool

pytestmark = pytest.mark.performance

# 名額必須明顯小於 runner 上限（fixture 的 8）：否則 runner 的 semaphore
# 會先把同時執行的任務擋在 8 個以內，名額檢查永遠看不到滿額、Retry
# 重排路徑一次也不會執行，峰值斷言也只是在複誦 semaphore 的效果。
CONCURRENCY = 3
TOTAL_REQUESTS = 200
FAKE_CLONE_SECONDS = 0.02


@pytest.fixture()
async def runner(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[background_tasks.BackgroundTaskRunner]:
    """本機 fallback 環境：沒有 Redis、TaskRecord 寫入全部 stub 掉。"""
    r = background_tasks.init_background_runner(max_concurrency=8)
    provision_pool.reset_in_flight()
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(registry, "_mark_running", lambda _tid: None)
    monkeypatch.setattr(registry, "_mark_requeued", lambda _tid: None)
    monkeypatch.setattr(registry, "_mark_finished", lambda *_a, **_k: None)
    monkeypatch.setattr(
        dispatch.task_record_repo,
        "create_task_record",
        lambda **kw: SimpleNamespace(id=uuid.uuid4(), task_type=kw["task_type"]),
    )
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)
    # 上限改由 worker 每次執行重讀 GovernanceConfig；壓測無 DB，stub 成固定值
    monkeypatch.setattr(provision_pool, "_current_provision_concurrency", lambda: CONCURRENCY)
    # 壓測不等 15 秒重排
    monkeypatch.setattr(provision_pool, "PROVISION_RETRY_DEFER_SECONDS", 0.005)
    yield r
    await background_tasks.shutdown_background_runner(timeout=10)
    provision_pool.reset_in_flight()


def _submit_all(ids: list[uuid.UUID]) -> None:
    # sync 入列必須在 threadpool（模擬 sync 路由），不能在 loop 執行緒上；
    # 整批在同一條執行緒循序送，等同排程 tick 的行為
    for request_id in ids:
        provision_pool.submit_provision(
            object(),  # type: ignore[arg-type]
            request_id=request_id,
            user_id=uuid.uuid4(),
            concurrency=CONCURRENCY,
        )


async def test_200_requests_fanout_throughput(
    runner: background_tasks.BackgroundTaskRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_flight = 0
    peak = 0
    done: list[uuid.UUID] = []
    requeued: list[uuid.UUID] = []

    # 名額滿時 handler 拋 Retry，registry 會呼叫 _mark_requeued 退回
    # queued 等重排：計數下來，證明重排路徑真的被走過（fixture 預設
    # stub 成 no-op，這裡換成計數版）。
    monkeypatch.setattr(
        registry, "_mark_requeued", lambda tid: requeued.append(tid)
    )

    async def fake_execute(request_id: uuid.UUID) -> bool:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            await asyncio.sleep(FAKE_CLONE_SECONDS)
            done.append(request_id)
            return True
        finally:
            in_flight -= 1

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)

    ids = [uuid.uuid4() for _ in range(TOTAL_REQUESTS)]
    start = time.monotonic()
    await asyncio.to_thread(_submit_all, ids)

    deadline = time.monotonic() + 30
    while len(done) < TOTAL_REQUESTS and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    elapsed = time.monotonic() - start

    # 不重不漏
    assert len(done) == TOTAL_REQUESTS
    assert len(set(done)) == TOTAL_REQUESTS
    # 併發受名額限制且真的用滿：名額（3）小於 runner 上限（8），
    # 峰值 == 名額只能由名額檢查達成；峰值若只有 ≤，刪掉名額檢查
    # 時測試仍會全綠。滿了就 Retry 重排（不是排隊等），重排次數
    # 必須大於 0，否則重排路徑沒有被驗到。
    assert peak == CONCURRENCY
    assert len(requeued) > 0
    # 顯著優於循序（循序需 200 × 0.02 = 4 秒；並行理論值約 1.33 秒 + 重排開銷）
    sequential_seconds = TOTAL_REQUESTS * FAKE_CLONE_SECONDS
    assert elapsed < sequential_seconds / 2, (
        f"fan-out took {elapsed:.2f}s — not meaningfully faster than "
        f"sequential {sequential_seconds:.2f}s"
    )


async def test_duplicate_storm_processed_once(
    runner: background_tasks.BackgroundTaskRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一批 request 被連續多個 tick 重複提交 — 每個仍只 clone 一次。

    去重靠 job id（本機 fallback 是 runner 的 task id）只擋「仍在進行中」的
    任務，所以假任務要等三個 tick 全部送完才放行；否則在計時器粒度較粗的
    平台（Windows 約 15ms）第三個 tick 會落在第一批任務完成之後，被視為新
    任務而重複執行。
    """
    done: list[uuid.UUID] = []
    release = asyncio.Event()

    async def fake_execute(request_id: uuid.UUID) -> bool:
        await release.wait()
        await asyncio.sleep(0.01)
        done.append(request_id)
        return True

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)

    ids = [uuid.uuid4() for _ in range(50)]
    for _tick in range(3):  # 模擬 3 個 scheduler tick 重複掃到同批 request
        await asyncio.to_thread(_submit_all, ids)
        await asyncio.sleep(0.02)
    release.set()

    deadline = time.monotonic() + 30
    while len(done) < len(ids) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)  # 若有重複任務會在此期間完成

    assert sorted(map(str, done)) == sorted(map(str, ids))
