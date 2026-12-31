"""排程迴圈的不變量：leader 才跑任務、leader 鎖在執行緒進出、資料庫斷線只停本輪。

用腳本化的 leader gate、任務與觀察者驅動 ``run_polling_scheduler``：每一輪
gate 回傳（或拋出）什麼、每個任務成功或拋什麼例外都由 Hypothesis 產生，
跑完再比對實際的呼叫紀錄。不碰資料庫：OperationalError 是手動拋的。
"""

import asyncio
import inspect
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Literal

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy.exc import OperationalError

from app.domain.scheduling import runner
from app.domain.scheduling.models import ScheduledTask

GateOutcome = Literal["leader", "follower", "db_down", "broken"]
TaskOutcome = Literal["ok", "db_down", "error"]


def _db_down() -> OperationalError:
    return OperationalError("SELECT 1", {}, Exception("database is down"))


@dataclass
class Script:
    gates: list[GateOutcome]
    # 每一輪、每個任務的結果
    tasks: list[list[TaskOutcome]]
    observer_breaks: bool = False


@dataclass
class _MidStopCase:
    # 在第 stop_tick 輪的第 stop_index 個任務執行期間設定停止訊號；
    # 前面每一輪都完整跑完，停止那一輪之後不可以再開始任務或新的一輪。
    task_count: int
    stop_tick: int
    stop_index: int
    with_gate: bool
    handler_kind: Literal["sync", "async"]


@dataclass
class Record:
    loop_thread: int = 0
    tick: int = -1
    enters: list[int] = field(default_factory=list)  # 執行緒 id
    exits: list[tuple[int, tuple[object, ...]]] = field(default_factory=list)
    runs: list[tuple[int, int]] = field(default_factory=list)  # (第幾輪, 第幾個任務)
    on_start: list[list[str]] = field(default_factory=list)
    on_tick: list[bool] = field(default_factory=list)
    on_task: list[tuple[str, bool, type | None, float]] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)


class _Gate:
    def __init__(self, outcome: GateOutcome, record: Record) -> None:
        self.outcome = outcome
        self.record = record

    def __enter__(self) -> bool:
        self.record.enters.append(threading.get_ident())
        if self.outcome == "db_down":
            raise _db_down()
        if self.outcome == "broken":
            raise RuntimeError("gate exploded")
        return self.outcome == "leader"

    def __exit__(self, *args: object) -> None:
        self.record.exits.append((threading.get_ident(), args))


class _ExhaustedGate:
    """腳本外的第 N+1 輪 gate：只負責讓迴圈停下來，不留任何紀錄。

    stop 要在最後一輪的任務跑完之後才設；若在最後一輪開始前就設，
    runner 會在每個任務前檢查 stop 而跳過整輪。
    """

    def __enter__(self) -> bool:
        raise RuntimeError("script exhausted")

    def __exit__(self, *args: object) -> None:
        return None


class _Observer:
    def __init__(self, record: Record, breaks: bool) -> None:
        self.record = record
        self.breaks = breaks

    def _maybe_break(self) -> None:
        if self.breaks:
            raise RuntimeError("observer exploded")

    async def on_start(self, task_names: list[str]) -> None:
        self.record.on_start.append(task_names)
        self._maybe_break()

    async def on_tick(self, *, is_leader: bool) -> None:
        self.record.on_tick.append(is_leader)
        self._maybe_break()

    async def on_task(
        self,
        task_name: str,
        *,
        ok: bool,
        duration_seconds: float,
        error: BaseException | None,
    ) -> None:
        self.record.on_task.append(
            (task_name, ok, type(error) if error else None, duration_seconds)
        )
        self._maybe_break()


class _MidStopObserver:
    """中途停止測試用的觀察者：記下目前是第幾輪，讓 handler 認得自己是哪一輪。"""

    def __init__(self, record: Record, state: dict[str, object]) -> None:
        self.record = record
        self.state = state

    async def on_start(self, task_names: list[str]) -> None:
        self.record.on_start.append(task_names)

    async def on_tick(self, *, is_leader: bool) -> None:
        self.record.on_tick.append(is_leader)
        self.state["tick"] = len(self.record.on_tick) - 1

    async def on_task(
        self,
        task_name: str,
        *,
        ok: bool,
        duration_seconds: float,
        error: BaseException | None,
    ) -> None:
        self.record.on_task.append(
            (task_name, ok, type(error) if error else None, duration_seconds)
        )


class _ListHandler(logging.Handler):
    def __init__(self, record: Record) -> None:
        super().__init__(level=logging.DEBUG)
        self.record = record

    def emit(self, record: logging.LogRecord) -> None:
        self.record.logs.append(record.getMessage())


def _run(script: Script, *, with_gate: bool = True) -> Record:
    record = Record()
    task_count = len(script.tasks[0]) if script.tasks else 0

    def handler_for(index: int):
        def handler() -> None:
            record.runs.append((record.tick, index))
            outcome = script.tasks[record.tick][index]
            if outcome == "db_down":
                raise _db_down()
            if outcome == "error":
                raise ValueError("task failed")

        return handler

    tasks = [ScheduledTask(name=f"task-{i}", handler=handler_for(i)) for i in range(task_count)]

    async def main() -> None:
        record.loop_thread = threading.get_ident()
        stop = asyncio.Event()
        last = len(script.gates) - 1

        def gate_factory() -> _Gate | _ExhaustedGate:
            record.tick += 1
            if record.tick > last:
                # 腳本的每一輪都跑完之後才停；stop 設在下一輪開始時，
                # 這一輪的任務不能被 stop 檢查跳過。
                stop.set()
                return _ExhaustedGate()
            return _Gate(script.gates[record.tick], record)

        class _Stopper(_Observer):
            async def on_tick(self, *, is_leader: bool) -> None:
                record.tick += 1
                if record.tick == last and task_count == 0:
                    # 沒有任務時 on_tick 就是本輪最後一個動作，之後才停。
                    stop.set()
                await super().on_tick(is_leader=is_leader)

            async def on_task(
                self,
                task_name: str,
                *,
                ok: bool,
                duration_seconds: float,
                error: BaseException | None,
            ) -> None:
                if record.tick == last:
                    index = int(task_name.rsplit("-", 1)[1])
                    # 最後一個任務跑完、或資料庫斷線會停掉本輪剩下任務，
                    # 這兩種情況之後本輪都不會再跑任務，才停迴圈。
                    if index == task_count - 1 or isinstance(error, OperationalError):
                        stop.set()
                await super().on_task(
                    task_name,
                    ok=ok,
                    duration_seconds=duration_seconds,
                    error=error,
                )

        observer = (
            _Observer(record, script.observer_breaks)
            if with_gate
            else _Stopper(record, script.observer_breaks)
        )
        await asyncio.wait_for(
            runner.run_polling_scheduler(
                stop_event=stop,
                interval_seconds=0,
                tasks=tasks,
                leader_gate=gate_factory if with_gate else None,
                observer=observer,
            ),
            timeout=30,
        )

    handler = _ListHandler(record)
    runner.logger.addHandler(handler)
    previous_level = runner.logger.level
    runner.logger.setLevel(logging.DEBUG)
    try:
        asyncio.run(main())
    finally:
        runner.logger.removeHandler(handler)
        runner.logger.setLevel(previous_level)
    return record


def _run_mid_stop(case: _MidStopCase) -> Record:
    record = Record()
    state: dict[str, object] = {"tick": -1, "loop": None}

    async def _fake_run_async(task: ScheduledTask) -> object:
        # 非同步 handler 在 event loop 上執行：直接呼叫並等它跑完，
        # 這裡設定停止訊號不需要跨執行緒。
        result = task.handler()
        if inspect.isawaitable(result):
            await result
        return None

    async def main() -> None:
        record.loop_thread = threading.get_ident()
        stop = asyncio.Event()
        state["loop"] = asyncio.get_running_loop()

        def sync_handler_for(index: int):
            def handler() -> None:
                tick = state["tick"]
                record.runs.append((tick, index))  # type: ignore[arg-type]
                if tick == case.stop_tick and index == case.stop_index:
                    loop = state["loop"]
                    assert isinstance(loop, asyncio.AbstractEventLoop)
                    loop.call_soon_threadsafe(stop.set)
                    # 等停止訊號真的生效再結束，否則 runner 還沒看到
                    # 就開始下一個任務，測試會不穩定。
                    deadline = time.monotonic() + 5
                    while not stop.is_set():
                        if time.monotonic() > deadline:
                            raise RuntimeError("stop_event was not set from handler thread")
                        time.sleep(0.001)

            return handler

        def async_handler_for(index: int):
            async def handler() -> None:
                tick = state["tick"]
                record.runs.append((tick, index))  # type: ignore[arg-type]
                if tick == case.stop_tick and index == case.stop_index:
                    stop.set()

            return handler

        if case.handler_kind == "sync":
            tasks = [
                ScheduledTask(name=f"task-{i}", handler=sync_handler_for(i))
                for i in range(case.task_count)
            ]
        else:
            tasks = [
                ScheduledTask(name=f"task-{i}", handler=async_handler_for(i))
                for i in range(case.task_count)
            ]

        def gate_factory() -> _Gate:
            return _Gate("leader", record)

        await asyncio.wait_for(
            runner.run_polling_scheduler(
                stop_event=stop,
                interval_seconds=0,
                tasks=tasks,
                leader_gate=gate_factory if case.with_gate else None,
                observer=_MidStopObserver(record, state),
            ),
            timeout=30,
        )

    if case.handler_kind == "async":
        original_run_sync_task = runner.run_sync_task
        runner.run_sync_task = _fake_run_async  # type: ignore[assignment]
        try:
            asyncio.run(main())
        finally:
            runner.run_sync_task = original_run_sync_task
    else:
        asyncio.run(main())
    return record


@st.composite
def scripts(draw: st.DrawFn, gate_outcomes: tuple[GateOutcome, ...] = ("leader", "follower", "db_down", "broken")) -> Script:
    ticks = draw(st.integers(1, 6))
    task_count = draw(st.integers(0, 4))
    gates = draw(st.lists(st.sampled_from(gate_outcomes), min_size=ticks, max_size=ticks))
    tasks = [
        draw(
            st.lists(
                st.sampled_from(["ok", "db_down", "error"]),
                min_size=task_count,
                max_size=task_count,
            )
        )
        for _ in range(ticks)
    ]
    return Script(gates=gates, tasks=tasks, observer_breaks=draw(st.booleans()))


@st.composite
def mid_stop_cases(draw: st.DrawFn) -> _MidStopCase:
    task_count = draw(st.integers(2, 4))
    return _MidStopCase(
        task_count=task_count,
        stop_tick=draw(st.integers(0, 3)),
        stop_index=draw(st.integers(0, task_count - 2)),
        with_gate=draw(st.booleans()),
        handler_kind=draw(st.sampled_from(("sync", "async"))),
    )


def _expected_runs(script: Script) -> list[tuple[int, int]]:
    """leader 那幾輪依序跑任務；遇到資料庫斷線就停掉本輪剩下的任務。"""
    runs: list[tuple[int, int]] = []
    for tick, gate in enumerate(script.gates):
        if gate != "leader":
            continue
        for index, outcome in enumerate(script.tasks[tick]):
            runs.append((tick, index))
            if outcome == "db_down":
                break
    return runs


@settings(max_examples=60)
@given(script=scripts())
def test_tasks_run_only_when_this_worker_holds_the_leader_lock(script: Script) -> None:
    """只有拿到 leader 鎖的那幾輪會跑任務；資料庫斷線停掉本輪剩下的任務，下一輪從頭再跑。

    Regression: dd436ce3 排程器原本沒有 leader 鎖，多副本部署時每個行程都在跑
    同一批排程任務；leader gate 自己出錯（拿鎖時資料庫掛了）也不能讓迴圈停掉。
    """
    record = _run(script)
    assert record.runs == _expected_runs(script)
    # 每一輪都有問 gate，gate 出錯也不會讓迴圈停下來
    assert len(record.enters) == len(script.gates)


@settings(max_examples=60)
@given(script=scripts())
def test_leader_lock_is_entered_and_released_off_the_event_loop(script: Script) -> None:
    """leader 鎖的進出都在別的執行緒；進得去的每一輪剛好釋放一次，任務失敗也一樣。

    Regression: 57f03e4c leader 鎖是同步的資料庫 I/O，原本直接在 event loop
    上 ``with gate``，資料庫慢的時候整個 event loop 被凍住。
    """
    record = _run(script)
    entered_ok = sum(1 for gate in script.gates if gate in ("leader", "follower"))
    assert len(record.exits) == entered_ok
    assert all(args == (None, None, None) for _, args in record.exits)
    assert record.loop_thread not in record.enters
    assert all(thread != record.loop_thread for thread, _ in record.exits)


@settings(max_examples=60)
@given(script=scripts())
def test_observer_sees_every_tick_and_task_and_cannot_stop_the_loop(script: Script) -> None:
    """觀察者收到每一輪與每個任務的結果；觀察者自己拋例外也不影響排程。"""
    record = _run(script)
    names = [f"task-{i}" for i in range(len(script.tasks[0]))]
    assert record.on_start == [names]
    assert record.on_tick == [
        gate == "leader" for gate in script.gates if gate in ("leader", "follower")
    ]
    expected_tasks = [
        (
            f"task-{index}",
            script.tasks[tick][index] == "ok",
            {"ok": None, "db_down": OperationalError, "error": ValueError}[
                script.tasks[tick][index]
            ],
        )
        for tick, index in _expected_runs(script)
    ]
    assert [(name, ok, err) for name, ok, err, _ in record.on_task] == expected_tasks
    assert all(duration >= 0 for *_, duration in record.on_task)
    # 觀察者壞掉時任務照跑
    assert record.runs == _expected_runs(script)


@settings(max_examples=60)
@given(script=scripts())
def test_database_outage_is_logged_once_per_outage(script: Script) -> None:
    """資料庫斷線只在剛斷的那一次記警告、恢復時記一次，不會每輪刷一次。"""
    record = _run(script)
    events: list[bool] = []  # True＝資料庫可用的證據，False＝斷線
    for tick, gate in enumerate(script.gates):
        if gate == "db_down":
            events.append(False)
        elif gate == "follower":
            # 非 leader 也進得了 gate 就證明資料庫連得上，runner 會清除
            # 斷線旗標並記恢復；leader 進得來還要看任務成不成功。
            events.append(True)
        elif gate == "leader":
            for outcome in script.tasks[tick]:
                if outcome == "db_down":
                    events.append(False)
                    break
                if outcome == "ok":
                    events.append(True)
    # 一開始視為可用：每段連續的斷線算一次，斷線後第一次成功算一次恢復
    previous = [True, *events]
    outages = sum(1 for before, ok in zip(previous, events, strict=False) if before and not ok)
    recoveries = sum(1 for before, ok in zip(previous, events, strict=False) if not before and ok)
    paused = [m for m in record.logs if m.startswith("Scheduler paused")]
    recovered = [m for m in record.logs if "connection recovered" in m]
    assert len(paused) == outages
    assert len(recovered) == recoveries


@settings(max_examples=60)
@given(script=scripts())
def test_leadership_changes_are_logged_only_on_change(script: Script) -> None:
    """leader 身分只在改變時（含第一輪）記一筆，不是每輪都記。"""
    record = _run(script)
    seen = [gate == "leader" for gate in script.gates if gate in ("leader", "follower")]
    changes = sum(1 for i, value in enumerate(seen) if i == 0 or seen[i - 1] != value)
    leadership = [m for m in record.logs if m.startswith("Scheduler leadership")]
    assert len(leadership) == changes


@settings(max_examples=40)
@given(script=scripts(gate_outcomes=("leader",)))
def test_without_a_gate_every_tick_runs_the_tasks(script: Script) -> None:
    """沒有 leader gate（單行程部署）時每一輪都跑任務。"""
    record = _run(script, with_gate=False)
    assert record.runs == _expected_runs(script)
    assert record.enters == []


@settings(max_examples=60)
@given(case=mid_stop_cases())
def test_stop_set_during_a_task_prevents_remaining_tasks_in_the_tick(case: _MidStopCase) -> None:
    """任務執行期間收到停止訊號時，本輪剩下的任務與後續每一輪都不再開始。

    停止訊號在第 stop_tick 輪的第 stop_index 個任務裡設定：那個任務要跑完
    並通知觀察者，之後的任務不能開始，迴圈要自己結束（不是靠逾時）。
    有 gate 與沒有 gate、handler 在執行緒跑與在 event loop 上跑都要測。
    """
    record = _run_mid_stop(case)
    expected_runs = [
        (tick, index)
        for tick in range(case.stop_tick + 1)
        for index in range(case.task_count if tick < case.stop_tick else case.stop_index + 1)
    ]
    assert record.runs == expected_runs
    assert record.on_tick == [True] * (case.stop_tick + 1)
    assert [(name, ok, err) for name, ok, err, _ in record.on_task] == [
        (f"task-{index}", True, None) for _, index in expected_runs
    ]
    assert all(duration >= 0 for *_, duration in record.on_task)
    # 設停止訊號的那個任務有跑完並通知觀察者，且它是最後一個被通知的任務。
    assert record.on_task[-1][0] == f"task-{case.stop_index}"
    assert record.on_task[-1][1] is True
    assert record.on_task[-1][2] is None
    if case.with_gate:
        assert len(record.enters) == case.stop_tick + 1
        assert len(record.exits) == len(record.enters)
        assert all(args == (None, None, None) for _, args in record.exits)
        assert record.loop_thread not in record.enters
        assert all(thread != record.loop_thread for thread, _ in record.exits)
    else:
        assert record.enters == []
        assert record.exits == []
