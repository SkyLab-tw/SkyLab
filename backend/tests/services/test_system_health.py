"""平台健康：判定規則、心跳 observer、runner 掛勾、readiness 與系統告警。

全部不需要真的 DB／Redis／PVE：探測函式與 Redis client 以 monkeypatch 替換。
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.domain.scheduling import runner
from app.domain.scheduling.models import ScheduledTask
from app.services.monitoring import (
    health_policy,
    heartbeat_service,
    system_health_service,
)

NOW = 1_800_000_000.0


# ─── health_policy：任務／迴圈狀態 ─────────────────────────────────────────


def test_task_status_pending_until_first_run() -> None:
    assert health_policy.task_status({}, interval_seconds=60, now=NOW) == "pending"


def test_task_status_ok_warning_failing() -> None:
    base = {"last_run_at": NOW - 30}
    assert health_policy.task_status({**base, "consecutive_failures": 0}, interval_seconds=60, now=NOW) == "ok"
    assert health_policy.task_status({**base, "consecutive_failures": 1}, interval_seconds=60, now=NOW) == "warning"
    assert (
        health_policy.task_status(
            {**base, "consecutive_failures": health_policy.FAILING_THRESHOLD},
            interval_seconds=60,
            now=NOW,
        )
        == "failing"
    )


def test_task_status_stale_uses_minimum_window() -> None:
    # 60 秒間隔 × 5 = 300 秒，但下限 600 秒：一輪 tick 本來就可能跑好幾分鐘
    entry = {"last_run_at": NOW - 500, "consecutive_failures": 0}
    assert health_policy.task_status(entry, interval_seconds=60, now=NOW) == "ok"
    entry = {"last_run_at": NOW - 601, "consecutive_failures": 0}
    assert health_policy.task_status(entry, interval_seconds=60, now=NOW) == "stale"


def test_failing_takes_priority_over_stale() -> None:
    entry = {"last_run_at": NOW - 10_000, "consecutive_failures": 5}
    assert health_policy.task_status(entry, interval_seconds=60, now=NOW) == "failing"


def test_loop_status_tracks_leader_tick() -> None:
    assert health_policy.loop_status({"interval_seconds": 60}, now=NOW) == "pending"
    fresh = {"interval_seconds": 60, "leader_last_tick_at": NOW - 90}
    assert health_policy.loop_status(fresh, now=NOW) == "ok"
    # 非 leader 行程一直有 tick，但沒有人拿到 leader → 仍算停擺
    stale = {"interval_seconds": 60, "last_tick_at": NOW, "leader_last_tick_at": NOW - 3600}
    assert health_policy.loop_status(stale, now=NOW) == "stale"


def test_overall_status_down_only_for_core_dependencies() -> None:
    ok = [{"name": "database", "status": "ok"}, {"name": "redis", "status": "ok"}]
    assert health_policy.overall_status(ok, [], []) == "ok"
    worker_down = [*ok, {"name": "worker", "status": "down"}]
    assert health_policy.overall_status(worker_down, [], []) == "degraded"
    db_down = [{"name": "database", "status": "down"}, {"name": "redis", "status": "ok"}]
    assert health_policy.overall_status(db_down, [], []) == "down"


def test_overall_status_ignores_single_task_warning() -> None:
    comps = [{"name": "database", "status": "ok"}]
    assert health_policy.overall_status(comps, [], [{"status": "warning"}]) == "ok"
    assert health_policy.overall_status(comps, [], [{"status": "failing"}]) == "degraded"
    assert health_policy.overall_status(comps, [{"status": "stale"}], []) == "degraded"


# ─── health_policy：系統告警 ───────────────────────────────────────────────


def test_build_findings_covers_tasks_loops_and_components() -> None:
    findings = health_policy.build_findings(
        components=[
            {"name": "database", "status": "down"},  # DB 掛了寫不進告警，交給外部探測
            {"name": "worker", "label": "Worker", "status": "down", "detail": "no heartbeat"},
            {"name": "pve:1", "label": "Proxmox VE · lab", "status": "ok"},
            {"name": "redis", "status": "unknown"},
        ],
        loops=[{"loop": "web_push", "status": "stale"}, {"loop": "scheduler", "status": "ok"}],
        tasks=[
            {"loop": "scheduler", "task": "a", "status": "failing", "consecutive_failures": 4, "last_error": "boom"},
            {"loop": "scheduler", "task": "b", "status": "warning", "consecutive_failures": 1},
            {"loop": "scheduler", "task": "c", "status": "stale", "interval_seconds": 60},
        ],
    )
    by_target = {f.target: f for f in findings if not f.undetermined}
    assert set(by_target) == {
        "task:scheduler/a",
        "task:scheduler/c",
        "loop:web_push",
        "component:worker",
    }
    # redis 查不到（unknown）只產生 undetermined 標記，不算有問題的告警，
    # 但要保留住已開的告警不被誤判為已恢復
    assert [f.target for f in findings if f.undetermined] == ["component:redis:undetermined"]
    assert by_target["task:scheduler/a"].value == 4
    assert "boom" in by_target["task:scheduler/a"].message
    assert "Worker" in by_target["component:worker"].message


def test_evaluate_system_alerts_opens_resolves_and_respects_cooldown() -> None:
    findings = [
        health_policy.SystemFinding("component:worker", 0, 1, "worker down"),
        health_policy.SystemFinding("task:scheduler/a", 3, 3, "failing"),
        health_policy.SystemFinding("loop:web_push", 0, 1, "stale"),
    ]
    decision = health_policy.evaluate_system_alerts(
        findings,
        open_targets=["component:worker", "component:redis"],
        last_created={"loop:web_push": NOW - 60},
        cooldown_seconds=1800,
        now=NOW,
    )
    # worker 已經開著不重複開；web_push 在冷卻期內；redis 恢復了要收掉
    assert [f.target for f in decision.new_findings] == ["task:scheduler/a"]
    assert decision.resolved_targets == ["component:redis"]


def test_attention_escalating_to_down_opens_a_new_alert() -> None:
    """憑證快到期的 attention 告警開著時，Gateway 真的 down 仍要新開一筆。"""
    attention = health_policy.build_findings(
        [{"name": "gateway", "status": "attention", "alert_message": "憑證快到期"}], [], []
    )
    assert [f.target for f in attention] == ["component:gateway:attention"]
    down = health_policy.build_findings(
        [{"name": "gateway", "status": "down", "alert_message": "nginx 掛了"}], [], []
    )
    decision = health_policy.evaluate_system_alerts(
        down,
        open_targets=["component:gateway:attention"],
        last_created={},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=[f.target for f in down],
    )
    assert [f.target for f in decision.new_findings] == ["component:gateway"]
    assert decision.resolved_targets == ["component:gateway:attention"]


def test_unconfirmed_down_keeps_attention_alert_open() -> None:
    """down 還沒連續兩輪確認時，attention 告警不能收掉，否則恢復後會重開重寄。"""
    decision = health_policy.evaluate_system_alerts(
        [],
        open_targets=["component:gateway:attention"],
        last_created={},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=["component:gateway"],
    )
    assert decision.new_findings == []
    assert decision.resolved_targets == []


def test_down_in_cooldown_keeps_attention_alert_open() -> None:
    """down 已出現但還在冷卻期、沒有新開告警時，attention 告警要保留。"""
    down = health_policy.SystemFinding("component:gateway", 0, 1, "nginx 掛了")
    decision = health_policy.evaluate_system_alerts(
        [down],
        open_targets=["component:gateway:attention"],
        last_created={"component:gateway": NOW - 60},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=["component:gateway"],
    )
    assert decision.new_findings == []
    assert decision.resolved_targets == []


def test_down_already_open_resolves_attention_alert() -> None:
    """down 告警已開著時，attention 告警應收掉，避免兩筆同時掛著。"""
    down = health_policy.SystemFinding("component:gateway", 0, 1, "nginx 掛了")
    decision = health_policy.evaluate_system_alerts(
        [down],
        open_targets=["component:gateway", "component:gateway:attention"],
        last_created={},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=["component:gateway"],
    )
    assert decision.new_findings == []
    assert decision.resolved_targets == ["component:gateway:attention"]


def test_unknown_component_keeps_open_alert() -> None:
    """worker 變成 unknown（Redis 掛了查不到）不是恢復，已開告警不能收掉。"""
    raw = health_policy.build_findings(
        [{"name": "worker", "status": "unknown", "detail": "redis unavailable"}], [], []
    )
    assert [f.target for f in raw] == ["component:worker:undetermined"]
    # 第一輪（尚未確認）與確認後都不收、不開新告警
    for findings in ([], raw):
        decision = health_policy.evaluate_system_alerts(
            findings,
            open_targets=["component:worker"],
            last_created={},
            cooldown_seconds=1800,
            now=NOW,
            current_targets=[f.target for f in raw],
        )
        assert decision.new_findings == []
        assert decision.resolved_targets == []
    # 真的恢復（這一輪完全沒看到）才收
    decision = health_policy.evaluate_system_alerts(
        [],
        open_targets=["component:worker"],
        last_created={},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=[],
    )
    assert decision.resolved_targets == ["component:worker"]


def test_ai_gateway_down_keeps_model_alerts_open() -> None:
    """LiteLLM 連不上時清單只剩 ai_gateway，模型告警不能被誤判為已恢復。"""
    raw = health_policy.build_findings(
        [{"name": "ai_gateway", "status": "down", "alert_message": "無法連線"}], [], []
    )
    decision = health_policy.evaluate_system_alerts(
        raw,
        open_targets=["component:ai_gateway", "component:ai_model:chat-a"],
        last_created={},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=[f.target for f in raw],
    )
    assert decision.resolved_targets == []
    assert [f.target for f in decision.new_findings] == []


def test_pve_listing_failure_keeps_connection_alerts_open() -> None:
    """列 PVE 連線失敗只回聚合的 pve unknown，個別 pve:<id> 告警不能收掉。"""
    raw = health_policy.build_findings(
        [{"name": "pve", "status": "unknown", "detail": "timeout"}], [], []
    )
    assert [f.target for f in raw] == ["component:pve:undetermined"]
    decision = health_policy.evaluate_system_alerts(
        raw,
        open_targets=["component:pve:1"],
        last_created={},
        cooldown_seconds=1800,
        now=NOW,
        current_targets=[f.target for f in raw],
    )
    assert decision.new_findings == []
    assert decision.resolved_targets == []


# ─── heartbeat_service：observer（Redis 停用 → 只用記憶體） ────────────────


@pytest.fixture
def memory_only_heartbeat(monkeypatch: pytest.MonkeyPatch):
    async def no_redis():
        return None

    monkeypatch.setattr(heartbeat_service, "get_redis", no_redis)
    monkeypatch.setattr(heartbeat_service, "get_sync_redis", lambda: None)
    heartbeat_service.reset_memory()
    yield
    heartbeat_service.reset_memory()


async def test_observer_tracks_consecutive_failures(memory_only_heartbeat) -> None:
    observer = heartbeat_service.HeartbeatObserver("pytest_loop", interval_seconds=30)
    await observer.on_start(["job", "never_ran"])
    await observer.on_tick(is_leader=True)
    await observer.on_task("job", ok=False, duration_seconds=0.1, error=RuntimeError("x" * 500))
    await observer.on_task("job", ok=False, duration_seconds=0.1, error=RuntimeError("again"))

    snap = heartbeat_service.snapshot()
    assert snap.source == "memory"
    tasks = {t["task"]: t for t in snap.tasks}
    assert tasks["job"]["consecutive_failures"] == 2
    assert tasks["job"]["total_failures"] == 2
    assert tasks["job"]["last_error"] == "RuntimeError: again"
    assert "last_run_at" not in tasks["never_ran"]

    await observer.on_task("job", ok=True, duration_seconds=0.2, error=None)
    job = next(t for t in heartbeat_service.snapshot().tasks if t["task"] == "job")
    assert job["consecutive_failures"] == 0
    assert job["total_runs"] == 3
    assert job["last_success_at"] >= job["last_failure_at"]

    loop = next(item for item in heartbeat_service.snapshot().loops if item["loop"] == "pytest_loop")
    assert loop["interval_seconds"] == 30
    assert loop["leader_last_tick_at"] is not None


async def test_observer_error_message_is_truncated(memory_only_heartbeat) -> None:
    observer = heartbeat_service.HeartbeatObserver("pytest_loop", interval_seconds=30)
    await observer.on_task("job", ok=False, duration_seconds=0.1, error=RuntimeError("x" * 500))
    job = heartbeat_service.snapshot().tasks[0]
    assert len(job["last_error"]) == heartbeat_service.MAX_ERROR_LENGTH


async def test_non_leader_tick_does_not_refresh_leader_timestamp(memory_only_heartbeat) -> None:
    observer = heartbeat_service.HeartbeatObserver("pytest_loop", interval_seconds=30)
    await observer.on_tick(is_leader=False)
    loop = heartbeat_service.snapshot().loops[0]
    assert loop.get("last_tick_at") is not None
    assert loop.get("leader_last_tick_at") is None


# ─── runner：observer 掛勾 ────────────────────────────────────────────────


class _RecordingObserver:
    def __init__(self, stop: asyncio.Event) -> None:
        self.stop = stop
        self.events: list[tuple[Any, ...]] = []

    async def on_start(self, task_names: list[str]) -> None:
        self.events.append(("start", tuple(task_names)))

    async def on_tick(self, *, is_leader: bool) -> None:
        self.events.append(("tick", is_leader))

    async def on_task(self, task_name, *, ok, duration_seconds, error) -> None:
        self.events.append(("task", task_name, ok, type(error).__name__ if error else None))
        if task_name == "last":
            self.stop.set()


async def test_runner_reports_success_and_failure_to_observer() -> None:
    stop = asyncio.Event()
    observer = _RecordingObserver(stop)

    def boom() -> None:
        raise ValueError("nope")

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop,
            interval_seconds=1,
            tasks=[
                ScheduledTask(name="good", handler=lambda: 1),
                ScheduledTask(name="bad", handler=boom),
                ScheduledTask(name="last", handler=lambda: None),
            ],
            observer=observer,
        ),
        timeout=5,
    )

    assert observer.events == [
        ("start", ("good", "bad", "last")),
        ("tick", True),
        ("task", "good", True, None),
        ("task", "bad", False, "ValueError"),
        ("task", "last", True, None),
    ]


async def test_runner_marks_database_outage_as_failure_and_stops_tick() -> None:
    stop = asyncio.Event()
    observer = _RecordingObserver(stop)
    calls: list[str] = []

    def db_down() -> None:
        calls.append("db_down")
        stop.set()
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop,
            interval_seconds=1,
            tasks=[
                ScheduledTask(name="db_down", handler=db_down),
                ScheduledTask(name="skipped", handler=lambda: calls.append("skipped")),
            ],
            observer=observer,
        ),
        timeout=5,
    )

    assert calls == ["db_down"]
    assert ("task", "db_down", False, "OperationalError") in observer.events


async def test_runner_survives_broken_observer() -> None:
    stop = asyncio.Event()
    ran: list[str] = []

    class Broken:
        async def on_start(self, task_names):
            raise RuntimeError("observer start broke")

        async def on_tick(self, *, is_leader):
            raise RuntimeError("observer tick broke")

        async def on_task(self, *args, **kwargs):
            raise RuntimeError("observer task broke")

    def task() -> None:
        ran.append("task")
        stop.set()

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop,
            interval_seconds=1,
            tasks=[ScheduledTask(name="t", handler=task)],
            observer=Broken(),
        ),
        timeout=5,
    )
    assert ran == ["task"]


async def test_runner_non_leader_ticks_without_running_tasks() -> None:
    stop = asyncio.Event()
    observer = _RecordingObserver(stop)
    ran: list[str] = []

    @contextmanager
    def not_leader():
        stop.set()
        yield False

    await asyncio.wait_for(
        runner.run_polling_scheduler(
            stop_event=stop,
            interval_seconds=1,
            tasks=[ScheduledTask(name="t", handler=lambda: ran.append("t"))],
            leader_gate=not_leader,
            observer=observer,
        ),
        timeout=5,
    )
    assert ran == []
    assert ("tick", False) in observer.events


# ─── system_health_service：readiness 與彙總 ───────────────────────────────


def _comp(name: str, status: str) -> dict[str, Any]:
    return {"name": name, "label": name, "status": status, "latency_ms": None, "detail": None}


def test_readiness_requires_database_and_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_health_service, "check_database", lambda: _comp("database", "ok"))
    monkeypatch.setattr(system_health_service, "check_redis", lambda: _comp("redis", "ok"))
    assert system_health_service.readiness() == {
        "status": "ok",
        "checks": {"database": True, "redis": True},
    }

    monkeypatch.setattr(system_health_service, "check_redis", lambda: _comp("redis", "down"))
    assert system_health_service.readiness()["status"] == "fail"

    # Redis 停用（REDIS_ENABLED=false）不算失敗
    monkeypatch.setattr(system_health_service, "check_redis", lambda: _comp("redis", "disabled"))
    assert system_health_service.readiness() == {
        "status": "ok",
        "checks": {"database": True, "redis": None},
    }

    monkeypatch.setattr(system_health_service, "check_database", lambda: _comp("database", "down"))
    assert system_health_service.readiness()["status"] == "fail"


def test_check_worker_reads_arq_health_key(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePipe:
        def __init__(self, health: str | None) -> None:
            self.health = health

        def get(self, key):
            assert key == "skylab:tasks:health-check"

        def zcard(self, key):
            assert key == "skylab:tasks"

        def execute(self):
            return [self.health, 7]

    class FakeRedis:
        def __init__(self, health: str | None) -> None:
            self.health = health

        def pipeline(self, transaction=False):
            return FakePipe(self.health)

    monkeypatch.setattr(system_health_service, "get_sync_redis", lambda: FakeRedis("j_complete=3"))
    assert system_health_service.check_worker(redis_ok=True)["status"] == "ok"

    monkeypatch.setattr(system_health_service, "get_sync_redis", lambda: FakeRedis(None))
    worker = system_health_service.check_worker(redis_ok=True)
    assert worker["status"] == "down"
    assert "queued=7" in worker["detail"]

    assert system_health_service.check_worker(redis_ok=False)["status"] == "unknown"

    monkeypatch.setattr(system_health_service, "get_sync_redis", lambda: None)
    assert system_health_service.check_worker(redis_ok=False)["status"] == "disabled"


def test_collect_system_health_merges_components_and_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        system_health_service,
        "collect_components",
        lambda **_: [_comp("database", "ok"), _comp("redis", "ok"), _comp("worker", "down")],
    )
    now = datetime.now(timezone.utc).timestamp()
    monkeypatch.setattr(
        heartbeat_service,
        "snapshot",
        lambda: heartbeat_service.HeartbeatSnapshot(
            loops=[{"loop": "scheduler", "interval_seconds": 60.0, "leader_last_tick_at": now}],
            tasks=[
                {"loop": "scheduler", "task": "b", "last_run_at": now, "consecutive_failures": 0},
                {"loop": "scheduler", "task": "a", "last_run_at": now, "consecutive_failures": 3},
            ],
            source="redis",
        ),
    )
    health = system_health_service.collect_system_health()
    assert health["status"] == "degraded"
    assert [t["task"] for t in health["tasks"]] == ["a", "b"]
    assert health["tasks"][0]["status"] == "failing"
    assert health["tasks"][0]["interval_seconds"] == 60.0
    assert health["loops"][0]["status"] == "ok"


async def test_readiness_route_returns_503_when_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import utils as utils_routes

    monkeypatch.setattr(
        system_health_service,
        "readiness",
        lambda: {"status": "fail", "checks": {"database": False, "redis": True}},
    )
    response = await utils_routes.readiness_check()
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"

    monkeypatch.setattr(
        system_health_service,
        "readiness",
        lambda: {"status": "ok", "checks": {"database": True, "redis": None}},
    )
    assert (await utils_routes.readiness_check()).status_code == 200


# ─── system_health_service：告警要連續出現兩輪才開 ─────────────────────────


def test_findings_need_two_consecutive_rounds() -> None:
    system_health_service.reset_alert_state()
    worker = health_policy.SystemFinding("component:worker", 0, 1, "worker down")
    pve = health_policy.SystemFinding("component:pve:1", 0, 1, "pve down")

    assert system_health_service._confirmed([worker]) == []
    assert system_health_service._confirmed([worker, pve]) == [worker]
    # worker 恢復一輪又壞掉 → 重新計數
    assert system_health_service._confirmed([pve]) == [pve]
    assert system_health_service._confirmed([worker, pve]) == [pve]
    system_health_service.reset_alert_state()


# ─── DB 探測卡住不能拖垮 Redis 檢查（L-1329） ─────────────────────────────


def test_hung_database_probe_does_not_starve_redis_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    probe_calls: list[str] = []

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def execute(self, *_a: Any) -> None:
            probe_calls.append("probe")
            started.set()
            release.wait(10)

    monkeypatch.setattr(system_health_service, "PROBE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        system_health_service, "engine", SimpleNamespace(connect=lambda: _Conn())
    )
    monkeypatch.setattr(
        system_health_service, "get_sync_redis", lambda: SimpleNamespace(ping=lambda: True)
    )
    system_health_service._db_probe_future = None
    results: list[dict[str, Any]] = []
    try:
        thread = threading.Thread(
            target=lambda: results.append(system_health_service.check_database())
        )
        thread.start()
        assert started.wait(5)
        # 前一筆 DB 探測還在執行中：共用同一筆進行中的探測，等到
        # 逾時才回 timeout，且只執行一次
        second = system_health_service.check_database()
        assert second["status"] == "down"
        assert second["detail"] == "timeout"
        assert len(probe_calls) == 1
        # Redis 用獨立的執行緒池，不受卡住的 DB 探測影響
        assert system_health_service.check_redis()["status"] == "ok"
        thread.join(5)
        assert results and results[0]["status"] == "down"
    finally:
        release.set()
        thread.join(5)
        future = system_health_service._db_probe_future
        if future is not None:
            try:
                future.result(timeout=5)
            except Exception:
                pass
        system_health_service._db_probe_future = None


def test_concurrent_database_probes_share_single_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_calls: list[str] = []

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def execute(self, *_a: Any) -> None:
            probe_calls.append("probe")
            time.sleep(0.05)

    monkeypatch.setattr(system_health_service, "PROBE_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(
        system_health_service, "engine", SimpleNamespace(connect=lambda: _Conn())
    )
    system_health_service._db_probe_future = None
    barrier = threading.Barrier(5)
    results: list[dict[str, Any]] = []

    def call() -> None:
        barrier.wait(timeout=5)
        results.append(system_health_service.check_database())

    threads = [threading.Thread(target=call) for _ in range(5)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert len(results) == 5
        assert all(result["status"] == "ok" for result in results)
        # 五個呼叫端共用同一筆探測，只執行一次
        assert len(probe_calls) == 1
    finally:
        system_health_service._db_probe_future = None


def test_stuck_task_record_counts_does_not_block_database_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    counts_calls: list[str] = []

    def stuck_counts() -> dict[str, int]:
        counts_calls.append("counts")
        started.set()
        release.wait(10)
        return {"queued": 0, "running": 0, "failed_24h": 0, "succeeded_24h": 0}

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def execute(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(system_health_service, "PROBE_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(
        system_health_service, "engine", SimpleNamespace(connect=lambda: _Conn())
    )
    monkeypatch.setattr(system_health_service, "_task_record_counts", stuck_counts)
    system_health_service._task_record_counts_future = None
    errors: list[BaseException] = []

    def run_counts() -> None:
        try:
            system_health_service._run_task_record_counts(
                system_health_service._task_record_counts, 0.05
            )
        except BaseException as exc:  # noqa: BLE001 - 測試要觀察逾時例外
            errors.append(exc)

    thread = threading.Thread(target=run_counts)
    try:
        thread.start()
        assert started.wait(5)
        # 統計查詢卡住時，DB 探測用自己的執行緒，仍回 ok
        assert system_health_service.check_database()["status"] == "ok"
        # 前一筆統計還沒結束時，下一輪直接略過，不再送出新的查詢
        with pytest.raises(FutureTimeout):
            system_health_service._run_task_record_counts(
                system_health_service._task_record_counts, 0.05
            )
        assert len(counts_calls) == 1
        thread.join(5)
        assert errors and isinstance(errors[0], FutureTimeout)
    finally:
        release.set()
        thread.join(5)
        future = system_health_service._task_record_counts_future
        if future is not None:
            try:
                future.result(timeout=5)
            except Exception:
                pass
        system_health_service._task_record_counts_future = None


# ─── 系統告警信：跳脫 HTML 與失敗記錄（L-551、L-552） ─────────────────────


def _payload(**overrides: Any) -> system_health_service._SystemAlertPayload:
    base: dict[str, Any] = {
        "target": "component:pve:1 <x>",
        "message": "<html>502 Bad Gateway</html> & boom",
        "created_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    }
    base.update(overrides)
    return system_health_service._SystemAlertPayload(**base)


def test_send_system_alert_emails_escapes_html_and_logs_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        system_health_service, "settings", SimpleNamespace(emails_enabled=True)
    )
    sent: list[dict[str, Any]] = []

    def fake_send(*, email_to: str, subject: str, html_content: str) -> None:
        if email_to == "bad@example.com":
            raise RuntimeError("smtp auth failed")
        sent.append({"email_to": email_to, "subject": subject, "html": html_content})

    exceptions: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr("app.utils.send_email", fake_send)
    monkeypatch.setattr(
        system_health_service.logger,
        "exception",
        lambda msg, *a, **k: exceptions.append((msg, a)),
    )
    system_health_service._send_system_alert_emails(
        ["ok@example.com", "bad@example.com"], [_payload()]
    )
    assert len(sent) == 1
    assert "&lt;html&gt;502 Bad Gateway&lt;/html&gt; &amp; boom" in sent[0]["html"]
    assert "&lt;x&gt;" in sent[0]["html"]
    assert "<html>502" not in sent[0]["html"]
    # 寄信失敗要記 ERROR 並附例外內容與 traceback
    assert exceptions == [
        (
            "Failed to send system alert email to %s for %s",
            ("bad@example.com", "component:pve:1 <x>"),
        )
    ]


def test_send_system_alert_emails_skips_when_email_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        system_health_service, "settings", SimpleNamespace(emails_enabled=False)
    )
    sent: list[dict[str, Any]] = []
    errors: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr("app.utils.send_email", lambda **kw: sent.append(kw))
    monkeypatch.setattr(
        system_health_service.logger,
        "error",
        lambda msg, *a, **k: errors.append((msg, a)),
    )
    system_health_service._send_system_alert_emails(["admin@example.com"], [_payload()])
    assert sent == []
    assert len(errors) == 1
    assert "not configured" in errors[0][0]


def test_notify_admins_escapes_html(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        system_health_service, "settings", SimpleNamespace(emails_enabled=True)
    )
    monkeypatch.setattr(
        "app.services.monitoring.alert_service.list_active_admin_emails",
        lambda _s: ["admin@example.com"],
    )
    sent: list[str] = []
    monkeypatch.setattr(
        "app.utils.send_email", lambda **kw: sent.append(kw["html_content"])
    )
    system_health_service._notify_admins(
        object(),  # type: ignore[arg-type]
        [
            SimpleNamespace(
                target="component:gateway <b>",
                message="<script>alert(1)</script>",
                created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )
        ],
    )
    assert sent
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in sent[0]
    assert "<script>" not in sent[0]


# ─── 告警 tick 的探測與寄信不佔用資料庫交易（L-553） ─────────────────────


def test_process_alerts_probes_and_emails_outside_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.models import AlertEvent

    class _TrackingSession:
        def __init__(self) -> None:
            self.added: list[Any] = []
            self.commits = 0
            self.closed = True

        def __enter__(self) -> _TrackingSession:
            self.closed = False
            return self

        def __exit__(self, *exc: object) -> None:
            self.closed = True
            return None

        def add(self, obj: Any) -> None:
            self.added.append(obj)

        def commit(self) -> None:
            self.commits += 1

        def refresh(self, obj: Any) -> None:
            return None

    session = _TrackingSession()
    probe_closed: list[bool] = []
    send_closed: list[bool] = []
    sent: list[dict[str, Any]] = []

    def fake_collect_components() -> list[dict[str, Any]]:
        probe_closed.append(session.closed)
        return [
            {
                "name": "gateway",
                "label": "Gateway",
                "status": "down",
                "latency_ms": None,
                "detail": "SSH 失敗",
            }
        ]

    monkeypatch.setattr(system_health_service, "Session", lambda _engine: session)
    monkeypatch.setattr(
        system_health_service, "settings", SimpleNamespace(emails_enabled=True)
    )
    monkeypatch.setattr(
        system_health_service.governance_repo,
        "get_governance_config",
        lambda session: SimpleNamespace(
            alerts_enabled=True,
            alert_check_interval_seconds=60,
            alert_cooldown_minutes=30,
            alert_email_enabled=True,
        ),
    )
    monkeypatch.setattr(system_health_service, "collect_components", fake_collect_components)
    monkeypatch.setattr(system_health_service, "check_ai", lambda: [])
    monkeypatch.setattr(system_health_service, "check_gateway", lambda: [])
    monkeypatch.setattr(system_health_service, "check_pve", lambda: [])
    monkeypatch.setattr(
        system_health_service, "_heartbeat_view", lambda now: ([], [], "memory")
    )
    monkeypatch.setattr(
        system_health_service.governance_repo,
        "get_open_system_alerts",
        lambda session: [],
    )
    monkeypatch.setattr(
        system_health_service.governance_repo,
        "get_system_alerts_since",
        lambda session, since: [],
    )
    monkeypatch.setattr(
        "app.services.monitoring.alert_service.list_active_admin_emails",
        lambda _s: ["admin@example.com"],
    )

    def fake_send(**kw: Any) -> None:
        send_closed.append(session.closed)
        sent.append(kw)

    monkeypatch.setattr("app.utils.send_email", fake_send)

    system_health_service.reset_alert_state()
    try:
        # 第一輪只計數（連續兩輪才開告警），不寄信
        assert system_health_service.process_system_health_alerts() == 0
        assert sent == []
        # 模擬間隔已過
        system_health_service._alert_state.last_run_monotonic = 0.0
        assert system_health_service.process_system_health_alerts() == 1
    finally:
        system_health_service.reset_alert_state()

    assert any(isinstance(obj, AlertEvent) for obj in session.added)
    assert len(sent) == 1
    # 探測與寄信時 Session 都已關閉，不佔用資料庫連線
    assert probe_closed and all(probe_closed)
    assert send_closed == [True]
