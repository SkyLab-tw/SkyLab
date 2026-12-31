"""app.services.monitoring.heartbeat_service：Redis 寫入／讀取路徑與失敗退回記憶體。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services.monitoring import heartbeat_service
from app.services.notification import web_push_service


class _AsyncPipe:
    def __init__(self, owner: _AsyncRedis) -> None:
        self.owner = owner

    def __getattr__(self, name: str):
        def record(*args: Any, **kwargs: Any) -> None:
            self.owner.calls.append((name, args, kwargs))

        return record

    async def execute(self) -> list[Any]:
        if self.owner.fail:
            raise ConnectionError("redis down")
        return []


class _AsyncRedis:
    def __init__(self, *, fail: bool = False, task_set: set[str] | None = None) -> None:
        self.fail = fail
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.task_set = task_set or set()

    async def smembers(self, key: str):
        return self.task_set if key == heartbeat_service.TASKS_SET else set()

    def pipeline(self, transaction: bool = False) -> _AsyncPipe:
        assert transaction is False
        return _AsyncPipe(self)


@pytest.fixture(autouse=True)
def _clean_memory(monkeypatch: pytest.MonkeyPatch):
    heartbeat_service.reset_memory()
    monkeypatch.setattr(heartbeat_service._memory, "last_redis_warning", 0.0)
    yield
    heartbeat_service.reset_memory()


def _use_redis(monkeypatch: pytest.MonkeyPatch, redis: _AsyncRedis) -> None:
    async def fake_get_redis():
        return redis

    monkeypatch.setattr(heartbeat_service, "get_redis", fake_get_redis)


def test_warn_redis_failure_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        heartbeat_service.logger, "warning", lambda msg, *a, **k: warnings.append(msg)
    )
    monkeypatch.setattr(heartbeat_service.time, "monotonic", lambda: 1000.0)
    heartbeat_service._warn_redis_failure()
    heartbeat_service._warn_redis_failure()
    assert len(warnings) == 1
    assert heartbeat_service._memory.last_redis_warning == 1000.0


async def test_on_start_redis_failure_keeps_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warned: list[bool] = []
    monkeypatch.setattr(
        heartbeat_service, "_warn_redis_failure", lambda: warned.append(True)
    )
    _use_redis(monkeypatch, _AsyncRedis(fail=True))
    observer = heartbeat_service.HeartbeatObserver("scheduler", interval_seconds=60)
    await observer.on_start(["a"])
    assert warned == [True]
    assert ("scheduler", "a") in heartbeat_service._memory.tasks


async def test_on_start_prunes_tasks_removed_in_new_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改名或移除的任務：on_start 要從 TASKS_SET 移除、刪 hash，並清記憶體。"""
    redis = _AsyncRedis(
        task_set={"scheduler:a", "scheduler:removed", "wireguard:reconcile"}
    )
    _use_redis(monkeypatch, redis)
    with heartbeat_service._memory.lock:
        heartbeat_service._memory.tasks[("scheduler", "removed")] = {
            "loop": "scheduler",
            "task": "removed",
        }
    observer = heartbeat_service.HeartbeatObserver("scheduler", interval_seconds=60)
    await observer.on_start(["a"])
    assert ("scheduler", "removed") not in heartbeat_service._memory.tasks
    assert ("scheduler", "a") in heartbeat_service._memory.tasks
    calls = [(name, args) for name, args, _kwargs in redis.calls]
    assert ("srem", (heartbeat_service.TASKS_SET, "scheduler:removed")) in calls
    assert (
        "delete",
        (heartbeat_service._task_key("scheduler", "removed"),),
    ) in calls
    # 另一迴圈的任務不該被清掉
    assert not any(
        name == "srem" and "wireguard" in str(args) for name, args in calls
    )
    # 目前註冊清單寫進 per-loop key
    assert (
        "delete",
        (heartbeat_service._loop_tasks_key("scheduler"),),
    ) in calls
    assert ("sadd", (heartbeat_service._loop_tasks_key("scheduler"), "a")) in calls


async def test_on_tick_writes_redis_and_handles_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _AsyncRedis()
    _use_redis(monkeypatch, redis)
    observer = heartbeat_service.HeartbeatObserver("scheduler", interval_seconds=60)
    await observer.on_tick(is_leader=True)
    assert [c[0] for c in redis.calls] == ["hset", "expire", "sadd"]
    mapping = redis.calls[0][2]["mapping"]
    assert "leader_last_tick_at" in mapping

    warned: list[bool] = []
    monkeypatch.setattr(
        heartbeat_service, "_warn_redis_failure", lambda: warned.append(True)
    )
    redis.fail = True
    await observer.on_tick(is_leader=False)
    assert warned == [True]


async def test_on_task_writes_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _AsyncRedis()
    _use_redis(monkeypatch, redis)
    observer = heartbeat_service.HeartbeatObserver("scheduler", interval_seconds=60)

    await observer.on_task("a", ok=True, duration_seconds=0.5, error=None)
    names = [c[0] for c in redis.calls]
    assert names == ["hset", "hincrby", "expire", "sadd"]
    assert redis.calls[0][2]["mapping"]["consecutive_failures"] == 0

    redis.calls.clear()
    await observer.on_task("a", ok=False, duration_seconds=0.1, error=None)
    names = [c[0] for c in redis.calls]
    assert names == ["hset", "hincrby", "hincrby", "hincrby", "expire", "sadd"]
    assert redis.calls[0][2]["mapping"]["last_error"] == ""

    redis.calls.clear()
    await observer.on_task(
        "a", ok=False, duration_seconds=0.1, error=RuntimeError("boom")
    )
    assert redis.calls[0][2]["mapping"]["last_error"] == "RuntimeError: boom"

    warned: list[bool] = []
    monkeypatch.setattr(
        heartbeat_service, "_warn_redis_failure", lambda: warned.append(True)
    )
    redis.fail = True
    await observer.on_task("a", ok=True, duration_seconds=0.1, error=None)
    assert warned == [True]


async def test_on_task_success_clears_previous_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功後舊錯誤要清掉，否則健康頁會把已恢復的任務永遠標著紅字舊錯誤。"""
    redis = _AsyncRedis()
    _use_redis(monkeypatch, redis)
    observer = heartbeat_service.HeartbeatObserver("scheduler", interval_seconds=60)

    await observer.on_task(
        "a", ok=False, duration_seconds=0.1, error=RuntimeError("boom")
    )
    assert heartbeat_service._memory.tasks[("scheduler", "a")]["last_error"] == (
        "RuntimeError: boom"
    )

    redis.calls.clear()
    await observer.on_task("a", ok=True, duration_seconds=0.1, error=None)
    assert "last_error" not in heartbeat_service._memory.tasks[("scheduler", "a")]
    assert redis.calls[0][2]["mapping"]["last_error"] == ""


def test_coerce_handles_bad_values() -> None:
    out = heartbeat_service._coerce(
        {
            "last_run_at": "not-a-number",
            "interval_seconds": "60",
            "consecutive_failures": "x",
            "total_runs": "3",
            "last_error": "",
            "last_success_at": "",
        }
    )
    assert out["last_run_at"] is None
    assert out["interval_seconds"] == 60.0
    assert out["consecutive_failures"] == 0
    assert out["total_runs"] == 3
    assert out["last_error"] is None
    assert out["last_success_at"] == ""


class _SyncPipe:
    def __init__(
        self,
        store: dict[str, dict[str, Any] | None],
        fail: bool,
        registry: dict[str, set[str]],
    ) -> None:
        self.store = store
        self.fail = fail
        self.registry = registry
        self.ops: list[tuple[str, str]] = []

    def hgetall(self, key: str) -> None:
        self.ops.append(("hgetall", key))

    def smembers(self, key: str) -> None:
        self.ops.append(("smembers", key))

    def execute(self) -> list[Any]:
        if self.fail:
            raise ConnectionError("redis down")
        results: list[Any] = []
        for kind, key in self.ops:
            if kind == "hgetall":
                results.append(self.store.get(key))
            else:
                results.append(self.registry.get(key, set()))
        return results


class _SyncRedis:
    def __init__(
        self,
        loops: set[str] | None,
        tasks: set[str] | None,
        store: dict[str, dict[str, Any] | None],
        *,
        fail: bool = False,
        registry: dict[str, set[str]] | None = None,
    ) -> None:
        self.sets = {
            heartbeat_service.LOOPS_SET: loops,
            heartbeat_service.TASKS_SET: tasks,
        }
        self.store = store
        self.fail = fail
        self.registry = registry or {}

    def smembers(self, key: str):
        if key in self.registry:
            return self.registry[key]
        return self.sets[key]

    def pipeline(self, transaction: bool = False) -> _SyncPipe:
        return _SyncPipe(self.store, self.fail, self.registry)


def test_snapshot_reads_redis_and_merges_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with heartbeat_service._memory.lock:
        heartbeat_service._memory.loops["scheduler"] = {
            "loop": "scheduler",
            "interval_seconds": 1,
        }
        heartbeat_service._memory.loops["web_push"] = {
            "loop": "web_push",
            "interval_seconds": 5,
        }
        heartbeat_service._memory.tasks[("scheduler", "a")] = {
            "loop": "scheduler",
            "task": "a",
        }
        heartbeat_service._memory.tasks[("scheduler", "new")] = {
            "loop": "scheduler",
            "task": "new",
        }

    client = _SyncRedis(
        {"scheduler"},
        {"scheduler:a", "scheduler:b"},
        {
            "skylab:hb:loop:scheduler": {
                "interval_seconds": "60",
                "last_tick_at": "10",
            },
            "skylab:hb:task:scheduler:a": {
                "consecutive_failures": "2",
                "last_error": "",
            },
            "skylab:hb:task:scheduler:b": None,
        },
    )
    monkeypatch.setattr(heartbeat_service, "get_sync_redis", lambda: client)
    snap = heartbeat_service.snapshot()
    assert snap.source == "redis"
    assert [loop["loop"] for loop in snap.loops] == ["scheduler", "web_push"]
    assert snap.loops[0]["interval_seconds"] == 60.0
    assert [(t["loop"], t["task"]) for t in snap.tasks] == [
        ("scheduler", "a"),
        ("scheduler", "b"),
        ("scheduler", "new"),
    ]
    assert snap.tasks[0]["consecutive_failures"] == 2
    assert snap.tasks[0]["last_error"] is None


def test_snapshot_ignores_tasks_not_in_current_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TASKS_SET 還留著已移除任務時，per-loop 註冊清單說了算，不列出來。"""
    with heartbeat_service._memory.lock:
        heartbeat_service._memory.tasks[("scheduler", "removed")] = {
            "loop": "scheduler",
            "task": "removed",
        }
    client = _SyncRedis(
        {"scheduler"},
        {"scheduler:a", "scheduler:removed"},
        {
            "skylab:hb:loop:scheduler": {"interval_seconds": "60"},
            "skylab:hb:task:scheduler:a": {},
            "skylab:hb:task:scheduler:removed": {},
        },
        registry={heartbeat_service._loop_tasks_key("scheduler"): {"a"}},
    )
    monkeypatch.setattr(heartbeat_service, "get_sync_redis", lambda: client)
    snap = heartbeat_service.snapshot()
    assert [(t["loop"], t["task"]) for t in snap.tasks] == [("scheduler", "a")]


def test_snapshot_falls_back_to_memory_on_redis_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with heartbeat_service._memory.lock:
        heartbeat_service._memory.loops["scheduler"] = {"loop": "scheduler"}
    client = _SyncRedis({"scheduler"}, set(), {}, fail=True)
    monkeypatch.setattr(heartbeat_service, "get_sync_redis", lambda: client)
    snap = heartbeat_service.snapshot()
    assert snap.source == "memory"
    assert snap.loops == [{"loop": "scheduler"}]


def test_snapshot_lists_tasks_when_registry_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒有 per-loop 註冊清單（空集合）時，TASKS_SET 的任務照舊列出來。"""
    client = _SyncRedis(
        {"scheduler"},
        {"scheduler:a", "scheduler:b"},
        {
            "skylab:hb:loop:scheduler": {"interval_seconds": "60"},
            "skylab:hb:task:scheduler:a": {},
            "skylab:hb:task:scheduler:b": {},
        },
        registry={heartbeat_service._loop_tasks_key("scheduler"): set()},
    )
    monkeypatch.setattr(heartbeat_service, "get_sync_redis", lambda: client)
    snap = heartbeat_service.snapshot()
    assert [(t["loop"], t["task"]) for t in snap.tasks] == [
        ("scheduler", "a"),
        ("scheduler", "b"),
    ]


# ─── forget_loop：整個迴圈不啟動時清掉心跳 ────────────────────────────────


class _SharedAsyncPipe:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str):
        def record(*args: Any, **kwargs: Any) -> None:
            self.ops.append((name, args, kwargs))

        return record

    async def execute(self) -> list[Any]:
        sets: dict[str, set[str]] = self.state["sets"]
        hashes: dict[str, dict[str, Any]] = self.state["hashes"]
        for name, args, kwargs in self.ops:
            if name == "srem":
                for member in args[1:]:
                    sets.get(args[0], set()).discard(str(member))
            elif name == "sadd":
                sets.setdefault(args[0], set()).update(str(m) for m in args[1:])
            elif name == "delete":
                for key in args:
                    sets.pop(key, None)
                    hashes.pop(key, None)
            elif name == "hset":
                hashes.setdefault(args[0], {}).update(kwargs.get("mapping") or {})
        return []


class _SharedAsyncRedis:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def smembers(self, key: str):
        return set(self.state["sets"].get(key, set()))

    def pipeline(self, transaction: bool = False) -> _SharedAsyncPipe:
        return _SharedAsyncPipe(self.state)


class _SharedSyncPipe:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.ops: list[tuple[str, str]] = []

    def hgetall(self, key: str) -> None:
        self.ops.append(("hgetall", key))

    def smembers(self, key: str) -> None:
        self.ops.append(("smembers", key))

    def execute(self) -> list[Any]:
        results: list[Any] = []
        for kind, key in self.ops:
            if kind == "hgetall":
                data = self.state["hashes"].get(key)
                results.append(dict(data) if data is not None else None)
            else:
                results.append(set(self.state["sets"].get(key, set())))
        return results


class _SharedSyncRedis:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    def smembers(self, key: str):
        return set(self.state["sets"].get(key, set()))

    def pipeline(self, transaction: bool = False) -> _SharedSyncPipe:
        return _SharedSyncPipe(self.state)


async def test_run_push_notifier_clears_web_push_heartbeat_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pywebpush 不可用時迴圈不啟動，Redis 與記憶體裡的 web_push 心跳要清掉。"""
    state: dict[str, Any] = {
        "sets": {
            heartbeat_service.LOOPS_SET: {"web_push", "scheduler"},
            heartbeat_service.TASKS_SET: {
                "web_push:process_push_notifications",
                "scheduler:a",
            },
            heartbeat_service._loop_tasks_key("web_push"): {
                "process_push_notifications"
            },
            heartbeat_service._loop_tasks_key("scheduler"): {"a"},
        },
        "hashes": {
            heartbeat_service._loop_key("web_push"): {"interval_seconds": "10"},
            heartbeat_service._loop_key("scheduler"): {"interval_seconds": "60"},
            heartbeat_service._task_key("web_push", "process_push_notifications"): {},
            heartbeat_service._task_key("scheduler", "a"): {},
        },
    }
    with heartbeat_service._memory.lock:
        heartbeat_service._memory.loops["web_push"] = {
            "loop": "web_push",
            "interval_seconds": 10,
        }
        heartbeat_service._memory.tasks[("web_push", "process_push_notifications")] = {
            "loop": "web_push",
            "task": "process_push_notifications",
        }

    async def fake_get_redis():
        return _SharedAsyncRedis(state)

    monkeypatch.setattr(heartbeat_service, "get_redis", fake_get_redis)
    monkeypatch.setattr(
        heartbeat_service, "get_sync_redis", lambda: _SharedSyncRedis(state)
    )
    monkeypatch.setattr(web_push_service, "is_available", lambda: False)

    await web_push_service.run_push_notifier(asyncio.Event())

    snap = heartbeat_service.snapshot()
    assert [loop["loop"] for loop in snap.loops] == ["scheduler"]
    assert [(t["loop"], t["task"]) for t in snap.tasks] == [("scheduler", "a")]
    assert "web_push" not in state["sets"][heartbeat_service.LOOPS_SET]
    assert "web_push:process_push_notifications" not in state["sets"][
        heartbeat_service.TASKS_SET
    ]
    assert heartbeat_service._loop_key("web_push") not in state["hashes"]
