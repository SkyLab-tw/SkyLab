"""Coverage for app.domain.scheduling.runner (recovery / gate failures) and app.domain.username_policy loader."""

from __future__ import annotations

import asyncio
import threading
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.domain import username_policy
from app.domain.scheduling import runner
from app.domain.scheduling.models import ScheduledTask


def _op_error() -> OperationalError:
    return OperationalError("SELECT 1", {}, Exception("db down"))


class _Observer:
    def __init__(
        self,
        stop_event: asyncio.Event,
        *,
        stop_after_ticks: int,
        stop_after_tasks: int | None = None,
    ) -> None:
        self.stop_event = stop_event
        self.stop_after_ticks = stop_after_ticks
        self.stop_after_tasks = stop_after_tasks
        self.ticks: list[bool] = []
        self.tasks: list[tuple[str, bool]] = []

    async def on_start(self, task_names: list[str]) -> None:
        return None

    async def on_tick(self, *, is_leader: bool) -> None:
        self.ticks.append(is_leader)
        if self.stop_after_tasks is None and len(self.ticks) >= self.stop_after_ticks:
            self.stop_event.set()

    async def on_task(
        self,
        task_name: str,
        *,
        ok: bool,
        duration_seconds: float,
        error: BaseException | None,
    ) -> None:
        self.tasks.append((task_name, ok))
        if (
            self.stop_after_tasks is not None
            and len(self.tasks) >= self.stop_after_tasks
        ):
            self.stop_event.set()


async def test_scheduler_recovers_after_database_outage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop_event = asyncio.Event()
    outcomes: list[Exception | None] = [_op_error(), None]

    async def _fake_run(task: ScheduledTask) -> object:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return None

    monkeypatch.setattr(runner, "run_sync_task", _fake_run)
    observer = _Observer(stop_event, stop_after_ticks=2, stop_after_tasks=2)
    caplog.set_level("INFO", logger=runner.logger.name)

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=0,
            tasks=[ScheduledTask(name="job", handler=lambda: None)],
            observer=observer,
        ),
        5,
    )

    assert observer.tasks == [("job", False), ("job", True)]
    assert "database connection recovered" in caplog.text


class _FailingGate(AbstractContextManager[bool]):
    def __init__(self, error: BaseException | None) -> None:
        self.error = error

    def __enter__(self) -> bool:
        if self.error is not None:
            raise self.error
        return False

    def __exit__(self, *_exc: Any) -> None:
        return None


async def test_scheduler_survives_leader_gate_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop_event = asyncio.Event()
    errors: list[BaseException | None] = [
        _op_error(),
        _op_error(),
        RuntimeError("gate exploded"),
        None,
    ]

    def _gate() -> _FailingGate:
        return _FailingGate(errors.pop(0))

    observer = _Observer(stop_event, stop_after_ticks=1)
    caplog.set_level("INFO", logger=runner.logger.name)

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=0,
            tasks=[],
            leader_gate=_gate,
            observer=observer,
        ),
        5,
    )

    assert observer.ticks == [False]
    assert caplog.text.count("database is unavailable") == 1
    assert "Scheduler leader gate failed" in caplog.text


class _SqlstateError(Exception):
    def __init__(self, sqlstate: str, message: str = "db error") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _op_error_with_sqlstate(sqlstate: str) -> OperationalError:
    return OperationalError("SELECT 1", {}, _SqlstateError(sqlstate))


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [
        ("40P01", False),  # deadlock detected
        ("40001", False),  # serialization failure
        ("55P03", False),  # lock not available
        ("57014", False),  # query canceled
        ("08006", True),  # connection failure
        ("57P01", True),  # admin shutdown
        ("57P03", True),  # cannot connect now
    ],
)
def test_is_database_unavailable_only_for_connection_errors(
    sqlstate: str, expected: bool
) -> None:
    assert (
        runner._is_database_unavailable(_op_error_with_sqlstate(sqlstate)) is expected
    )


def test_is_database_unavailable_for_invalidated_or_unknown_errors() -> None:
    invalidated = _op_error()
    invalidated.connection_invalidated = True
    assert runner._is_database_unavailable(invalidated) is True
    # 拿不到 sqlstate 時維持舊行為：視為不可用
    assert runner._is_database_unavailable(_op_error()) is True


async def test_deadlock_does_not_skip_remaining_tasks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop_event = asyncio.Event()

    async def _fake_run(task: ScheduledTask) -> object:
        if task.name == "first":
            raise _op_error_with_sqlstate("40P01")
        return None

    monkeypatch.setattr(runner, "run_sync_task", _fake_run)
    observer = _Observer(stop_event, stop_after_ticks=1, stop_after_tasks=2)
    caplog.set_level("INFO", logger=runner.logger.name)

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=0,
            tasks=[
                ScheduledTask(name="first", handler=lambda: None),
                ScheduledTask(name="second", handler=lambda: None),
            ],
            observer=observer,
        ),
        5,
    )

    assert observer.tasks == [("first", False), ("second", True)]
    assert "database is unavailable" not in caplog.text
    assert "Scheduled task 'first' failed" in caplog.text


async def test_non_leader_recovery_allows_next_outage_to_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop_event = asyncio.Event()
    errors: list[BaseException | None] = [_op_error(), None, _op_error(), None]

    def _gate() -> _FailingGate:
        return _FailingGate(errors.pop(0))

    observer = _Observer(stop_event, stop_after_ticks=2)
    caplog.set_level("INFO", logger=runner.logger.name)

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=0,
            tasks=[],
            leader_gate=_gate,
            observer=observer,
        ),
        5,
    )

    assert observer.ticks == [False, False]
    assert caplog.text.count("database is unavailable") == 2
    assert caplog.text.count("connection recovered") == 2


async def test_cancellation_waits_for_handler_thread_before_gate_exit() -> None:
    started = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def handler() -> None:
        started.set()
        release.wait(timeout=5)
        order.append("handler-done")

    class _Gate(AbstractContextManager[bool]):
        def __enter__(self) -> bool:
            return True

        def __exit__(self, *_exc: Any) -> None:
            order.append("gate-exit")

    stop_event = asyncio.Event()
    scheduler = asyncio.create_task(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=10,
            tasks=[ScheduledTask(name="job", handler=handler)],
            leader_gate=lambda: _Gate(),
        )
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    scheduler.cancel()
    await asyncio.sleep(0.1)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await scheduler
    assert order == ["handler-done", "gate-exit"]


async def test_cancellation_during_gate_enter_still_exits_gate() -> None:
    started = threading.Event()
    release = threading.Event()
    exits: list[tuple[Any, ...]] = []

    class _Gate(AbstractContextManager[bool]):
        def __enter__(self) -> bool:
            started.set()
            release.wait(timeout=5)
            return True

        def __exit__(self, *_exc: Any) -> None:
            exits.append(_exc)

    stop_event = asyncio.Event()
    scheduler = asyncio.create_task(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=10,
            tasks=[],
            leader_gate=lambda: _Gate(),
        )
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    scheduler.cancel()
    await asyncio.sleep(0.1)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await scheduler
    assert exits == [(None, None, None)]


async def test_cancellation_with_failing_handler_still_cancels_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    started = threading.Event()
    release = threading.Event()
    order: list[str] = []
    executed: list[str] = []

    def bad_handler() -> None:
        started.set()
        release.wait(timeout=5)
        order.append("handler-done")
        raise RuntimeError("pve down")

    def second_handler() -> None:
        executed.append("second")

    class _Gate(AbstractContextManager[bool]):
        def __enter__(self) -> bool:
            return True

        def __exit__(self, *_exc: Any) -> None:
            order.append("gate-exit")

    caplog.set_level("ERROR", logger=runner.logger.name)
    stop_event = asyncio.Event()
    scheduler = asyncio.create_task(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=10,
            tasks=[
                ScheduledTask(name="bad", handler=bad_handler),
                ScheduledTask(name="second", handler=second_handler),
            ],
            leader_gate=lambda: _Gate(),
        )
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    scheduler.cancel()
    await asyncio.sleep(0.1)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await scheduler
    assert executed == []
    assert order == ["handler-done", "gate-exit"]
    assert "pve down" in caplog.text


async def test_stop_event_set_during_task_prevents_next_task() -> None:
    started = threading.Event()
    release = threading.Event()
    executed: list[str] = []

    def first_handler() -> None:
        started.set()
        release.wait(timeout=5)
        executed.append("first")

    def second_handler() -> None:
        executed.append("second")

    stop_event = asyncio.Event()
    scheduler = asyncio.create_task(
        runner.run_polling_scheduler(
            stop_event=stop_event,
            interval_seconds=10,
            tasks=[
                ScheduledTask(name="first", handler=first_handler),
                ScheduledTask(name="second", handler=second_handler),
            ],
        )
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    stop_event.set()
    release.set()
    await asyncio.wait_for(scheduler, 5)
    assert executed == ["first"]


# ---------------------------------------------------------------- username_policy


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "username_policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_policy_rejects_non_mapping(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be a mapping"):
        username_policy.load_policy(_write(tmp_path, "- a\n- b\n"))


def test_load_policy_requires_linux_section(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="'linux' section"):
        username_policy.load_policy(_write(tmp_path, "platform_reserved: []\n"))


def test_load_policy_rejects_non_string_list(tmp_path: Path) -> None:
    text = (
        "linux:\n"
        "  pattern: '^[a-z]+$'\n"
        "  min_length: 1\n"
        "  max_length: 32\n"
        "  reserved: [root, 3]\n"
        "  reserved_prefixes: []\n"
        "  default_user_warn: []\n"
        "platform_reserved: []\n"
    )
    with pytest.raises(ValueError, match="'reserved' must be a list of strings"):
        username_policy.load_policy(_write(tmp_path, text))


def test_validate_username_field_passes_none() -> None:
    assert username_policy.validate_username_field(None) is None
