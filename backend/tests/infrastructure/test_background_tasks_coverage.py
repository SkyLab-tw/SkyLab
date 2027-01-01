"""Coverage tests for app.infrastructure.worker.background_tasks."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.infrastructure.worker import background_tasks as bt
from app.infrastructure.worker.background_tasks import BackgroundTaskRunner


async def _drain(runner: BackgroundTaskRunner) -> None:
    for _ in range(50):
        if not runner._tasks:
            return
        await asyncio.sleep(0)
    await asyncio.gather(*list(runner._tasks.values()), return_exceptions=True)


@pytest.fixture(autouse=True)
def _reset_global_runner(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=bt.__name__)
    monkeypatch.setattr(bt, "_runner", None)
    yield
    bt._runner = None


async def test_submit_rejected_when_shutting_down() -> None:
    runner = BackgroundTaskRunner()
    runner._shutting_down = True

    async def work() -> None:
        return None

    coro = work()
    assert runner.submit(coro, name="x") == ""
    # coroutine was closed, awaiting it again raises
    with pytest.raises(RuntimeError):
        await asyncio.gather(coro)


async def test_submit_duplicate_id_is_skipped() -> None:
    runner = BackgroundTaskRunner()
    gate = asyncio.Event()

    async def work() -> None:
        await gate.wait()

    assert runner.submit(work(), task_id="dup") == "dup"
    second = work()
    assert runner.submit(second, task_id="dup") == "dup"
    with pytest.raises(RuntimeError):
        await asyncio.gather(second)
    gate.set()
    await _drain(runner)


async def test_submit_cancelled_while_waiting_for_semaphore_runs_cleanup() -> None:
    """等 semaphore 時被取消的任務仍要讓 coro 的收尾跑一次。

    整批執行的收尾（把子 run 標成 failed）在 coro 自己的
    except CancelledError 裡；任務還沒拿到名額就被取消時，
    coro 不能直接被丟掉，否則批次會停在 pending 等回收。
    """
    runner = BackgroundTaskRunner(max_concurrency=1)
    blocker_started = asyncio.Event()

    async def blocker() -> None:
        blocker_started.set()
        await asyncio.Event().wait()

    runner.submit(blocker(), name="blocker", task_id="blocker")
    await blocker_started.wait()

    cleaned = asyncio.Event()

    async def work() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaned.set()
            raise

    runner.submit(work(), name="queued", task_id="queued")
    await asyncio.sleep(0.1)
    task = runner._tasks["queued"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    assert cleaned.is_set()
    runner._tasks["blocker"].cancel()


async def test_submit_factory_cancelled_while_waiting_for_semaphore_does_not_start_work() -> (
    None
):
    """工廠任務還沒拿到名額就被取消時，工廠不可被呼叫，工作不能啟動。

    工廠產生的 coro 經 submit_sync 丟進執行緒池，執行緒一旦啟動就取消
    不掉；排隊中的規格或顯卡調整若在取消時啟動，會在關機途中真的動機器。
    """
    runner = BackgroundTaskRunner(max_concurrency=1)
    blocker_started = asyncio.Event()

    async def blocker() -> None:
        blocker_started.set()
        await asyncio.Event().wait()

    runner.submit(blocker(), name="blocker", task_id="blocker")
    await blocker_started.wait()

    calls: list[int] = []
    started = asyncio.Event()

    async def work() -> None:
        calls.append(1)
        started.set()
        await asyncio.Event().wait()

    runner.submit_factory(work, name="queued", task_id="queued")
    await asyncio.sleep(0.1)
    task = runner._tasks["queued"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    assert calls == []
    assert not started.is_set()
    runner._tasks["blocker"].cancel()


async def test_submit_sync_cancelled_while_waiting_for_semaphore_does_not_run_sync_function() -> (
    None
):
    """submit_sync 排隊中被取消時，同步函式不可被執行緒啟動。"""
    runner = BackgroundTaskRunner(max_concurrency=1)
    blocker_started = asyncio.Event()

    async def blocker() -> None:
        blocker_started.set()
        await asyncio.Event().wait()

    runner.submit(blocker(), name="blocker", task_id="blocker")
    await blocker_started.wait()

    calls: list[int] = []

    def work() -> None:
        calls.append(1)

    runner.submit_sync(work, name="queued", task_id="queued")
    await asyncio.sleep(0.1)
    task = runner._tasks["queued"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    await asyncio.sleep(0.1)
    assert calls == []
    runner._tasks["blocker"].cancel()


async def test_submit_sync_shutdown_while_waiting_does_not_run_sync_function() -> None:
    """shutdown 取消排隊中的 submit_sync 時，同步函式不可被執行緒啟動。

    submit_sync 經 submit_factory 丟進執行緒池，執行緒一旦啟動就取消
    不掉；排隊中的規格或顯卡調整若在關機途中開始，會在關機途中真的
    動機器。shutdown 逾時後取消等待中的任務，同樣不可呼叫工廠。
    """
    runner = BackgroundTaskRunner(max_concurrency=1)
    blocker_started = asyncio.Event()

    async def blocker() -> None:
        blocker_started.set()
        await asyncio.Event().wait()

    runner.submit(blocker(), name="blocker", task_id="blocker")
    await blocker_started.wait()

    calls: list[int] = []

    def work() -> None:
        calls.append(1)

    runner.submit_sync(work, name="queued", task_id="queued")
    await asyncio.sleep(0.1)
    await runner.shutdown(timeout=0.05)
    await asyncio.sleep(0.1)
    assert calls == []


async def test_submit_failure_is_logged(caplog) -> None:
    runner = BackgroundTaskRunner()

    async def boom() -> None:
        raise ValueError("bad")

    runner.submit(boom(), name="boom", task_id="b")
    await _drain(runner)
    assert "Background task 'boom' failed" in caplog.text
    assert "ValueError: bad" in caplog.text
    assert runner.is_active("b") is False


def test_task_info_keeps_only_read_fields() -> None:
    """TaskInfo 只保留有讀取端的欄位：name 與日誌用到的 attempt。

    沒有任何方法回傳 TaskInfo，寫進去又沒人讀的欄位不應再存在；
    失敗原因只寫日誌，不存在可查詢的 last_error。
    """
    assert {field.name for field in dataclasses.fields(bt.TaskInfo)} == {
        "name",
        "attempt",
    }
    info = bt.TaskInfo(name="work")
    assert info.name == "work"
    assert info.attempt == 1
    assert not hasattr(info, "last_error")
    assert not hasattr(info, "submitted_at")
    assert not hasattr(info, "max_retries")


async def test_submit_factory_retry_failure_logs_reason_and_attempts(caplog) -> None:
    """重試失敗時，失敗原因與嘗試次數要寫進日誌，任務結束後不再活躍。"""
    runner = BackgroundTaskRunner()
    attempts = []

    async def fail() -> None:
        attempts.append(1)
        raise RuntimeError("nope")

    runner.submit_factory(
        fail, name="retry-log", task_id="rl", max_retries=1, retry_delay=-1.0
    )
    await _drain(runner)
    assert len(attempts) == 2
    assert "failed (attempt 1/2): nope; retrying" in caplog.text
    assert "Background task 'retry-log' failed after 2 attempt(s)" in caplog.text
    assert "RuntimeError: nope" in caplog.text
    assert runner.is_active("rl") is False


async def test_submit_factory_rejected_when_shutting_down() -> None:
    runner = BackgroundTaskRunner()
    runner._shutting_down = True
    assert runner.submit_factory(lambda: asyncio.sleep(0), name="n") == ""


async def test_submit_factory_duplicate_is_skipped() -> None:
    runner = BackgroundTaskRunner()
    gate = asyncio.Event()
    calls = []

    def factory():
        calls.append(1)
        return gate.wait()

    assert runner.submit_factory(factory, name="n", task_id="d") == "d"
    assert runner.submit_factory(factory, name="n", task_id="d") == "d"
    await asyncio.sleep(0)
    gate.set()
    await _drain(runner)
    assert calls == [1]


async def test_submit_factory_gives_up_after_max_retries(caplog) -> None:
    runner = BackgroundTaskRunner()
    attempts = []

    async def always_fail() -> None:
        attempts.append(1)
        raise RuntimeError("nope")

    runner.submit_factory(always_fail, name="af", max_retries=1, retry_delay=-1.0)
    await _drain(runner)
    assert len(attempts) == 2
    assert "failed after 2 attempt(s)" in caplog.text


async def test_submit_factory_cancelled_during_attempt(caplog) -> None:
    runner = BackgroundTaskRunner()
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.Event().wait()

    runner.submit_factory(forever, name="fa", task_id="f")
    await started.wait()
    task = runner._tasks["f"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    assert "cancelled (attempt 1)" in caplog.text


async def test_submit_factory_cancelled_while_waiting_for_retry(caplog) -> None:
    runner = BackgroundTaskRunner()
    failed = asyncio.Event()

    async def fail() -> None:
        failed.set()
        raise RuntimeError("x")

    runner.submit_factory(
        fail, name="wait", task_id="w", max_retries=5, retry_delay=3600
    )
    await failed.wait()
    await asyncio.sleep(0)
    task = runner._tasks["w"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    assert "cancelled while waiting for retry" in caplog.text


async def test_spawn_from_thread_uses_bound_loop() -> None:
    runner = BackgroundTaskRunner()
    runner.bind_loop()
    out = []

    def work() -> None:
        out.append("ran")

    result = {}

    def call() -> None:
        result["tid"] = runner.submit_sync(work, task_id="thr")

    th = threading.Thread(target=call)
    th.start()
    th.join()
    tid = result["tid"]
    assert tid == "thr"
    for _ in range(20):
        await asyncio.sleep(0)
        if "thr" in runner._tasks:
            break
    await _drain(runner)
    assert out == ["ran"]


def test_spawn_with_closed_loop_drops_task() -> None:
    runner = BackgroundTaskRunner()
    loop = asyncio.new_event_loop()
    loop.close()
    runner._loop = loop

    async def work() -> None:
        return None

    coro = work()
    assert runner.submit(coro, name="closed") == ""
    coro.close()


async def test_shutdown_timeout_cancels_late_registered_task() -> None:
    """A task registered after shutdown snapshotted the list is cancelled too."""
    runner = BackgroundTaskRunner()
    started = asyncio.Event()
    late_holder: dict[str, asyncio.Task] = {}

    async def late() -> None:
        await asyncio.Event().wait()

    async def first() -> None:
        await asyncio.sleep(0)
        late_task = asyncio.create_task(late())
        late_holder["t"] = late_task
        runner._tasks["late"] = late_task
        started.set()
        await asyncio.Event().wait()

    runner.submit(first(), task_id="first")
    await runner.shutdown(timeout=0.05)
    assert started.is_set()
    late_task = late_holder["t"]
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(late_task)


def test_close_quietly_swallows_errors() -> None:
    class Bad:
        def close(self) -> None:
            raise RuntimeError("x")

    bt._close_quietly(Bad())  # type: ignore[arg-type]
    bt._close_quietly(object())  # type: ignore[arg-type]


def test_init_background_runner_outside_loop_warns(caplog) -> None:
    runner = bt.init_background_runner(max_concurrency=2)
    assert bt.get_runner() is runner
    assert runner.bound_loop() is None
    assert "outside a running event loop" in caplog.text


async def test_module_helpers_without_runner(caplog) -> None:
    await bt.shutdown_background_runner()

    async def work() -> None:
        return None

    coro = work()
    assert bt.submit(coro, name="x") == ""
    with pytest.raises(RuntimeError):
        await asyncio.gather(coro)

    def fn() -> None:
        return None

    assert bt.submit_sync(fn) == ""
    assert bt.is_active("anything") is False
    assert "Background runner not initialized" in caplog.text


async def test_module_helpers_with_runner() -> None:
    bt.init_background_runner()
    out = []
    gate = asyncio.Event()

    async def work() -> None:
        await gate.wait()
        out.append("a")

    def fn(x) -> None:
        out.append(x)

    assert bt.submit(work(), name="m", task_id="m1") == "m1"
    assert bt.submit_sync(fn, "b", task_id="m2", max_retries=1) == "m2"
    await asyncio.sleep(0)
    assert bt.is_active("m1") is True
    gate.set()
    await bt.shutdown_background_runner(timeout=5)
    assert sorted(out) == ["a", "b"]


async def test_submit_sync_uses_dedicated_executor_not_loop_default() -> None:
    """A saturated loop default pool must not block submit_sync work.

    Regression test: submit_sync previously used
    ``asyncio.to_thread``, so long tasks could exhaust the loop's
    default executor shared with readiness/VNC/terminal lookups.
    """
    runner = BackgroundTaskRunner(max_concurrency=2)
    loop = asyncio.get_running_loop()
    blocker_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-blocker")
    loop.set_default_executor(blocker_pool)
    started = threading.Event()
    release = threading.Event()

    def block_default_pool() -> str:
        started.set()
        release.wait(timeout=10)
        return "blocked"

    blocker = asyncio.create_task(asyncio.to_thread(block_default_pool))
    try:
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()

        seen: dict[str, str] = {}

        def work() -> None:
            seen["thread"] = threading.current_thread().name

        assert runner.submit_sync(work, task_id="dedicated") == "dedicated"
        for _ in range(100):
            if "thread" in seen:
                break
            await asyncio.sleep(0.01)
        assert seen["thread"].startswith("skylab-bg")
        assert not blocker.done()
    finally:
        release.set()
        blocker_pool.shutdown(wait=True)
        await blocker
        await runner.shutdown(timeout=5)
    assert runner._sync_executor is None


async def test_submit_sync_preserves_caller_contextvars() -> None:
    var = contextvars.ContextVar("bg_test_var", default="unset")
    token = var.set("from-caller")
    try:
        runner = BackgroundTaskRunner()
        seen: list[str] = []

        def work() -> None:
            seen.append(var.get())

        assert runner.submit_sync(work, task_id="ctx") == "ctx"
        await runner.shutdown(timeout=5)
    finally:
        var.reset(token)
    assert seen == ["from-caller"]


def test_default_executor_max_workers_follows_cpu_count() -> None:
    assert bt._default_executor_max_workers(4) == 24
    assert bt._default_executor_max_workers(20) == 24
    assert bt._default_executor_max_workers(28) == 32
    assert bt._default_executor_max_workers(64) == 32
    assert bt._default_executor_max_workers(None) == 24


async def test_bind_loop_installs_enlarged_default_executor() -> None:
    runner = BackgroundTaskRunner(max_concurrency=2)
    runner.bind_loop()
    executor = runner._default_executor
    assert executor is not None
    assert executor._max_workers == bt._default_executor_max_workers(os.cpu_count())

    seen: list[str] = []

    def work() -> None:
        seen.append(threading.current_thread().name)

    await asyncio.to_thread(work)
    assert seen and seen[0].startswith("skylab-loop")
    await runner.shutdown(timeout=5)
    assert runner._default_executor is None


async def test_bind_loop_default_executor_grows_on_many_core_hosts(
    monkeypatch,
) -> None:
    # 核心數超過 20 核時，池子要跟著標準預設放大到 32，而不是固定 24。
    monkeypatch.setattr(os, "cpu_count", lambda: 28)
    runner = BackgroundTaskRunner(max_concurrency=2)
    runner.bind_loop()
    executor = runner._default_executor
    assert executor is not None
    assert executor._max_workers == 32
    await runner.shutdown(timeout=5)
    assert runner._default_executor is None
