"""app.services.scheduling.leader 的 advisory lock context manager 測試（假 engine）。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

from app.services.scheduling import leader


class _FakeConnection:
    def __init__(self, acquired: Any, *, rollback_error: bool = False) -> None:
        self.acquired = acquired
        self.rollback_error = rollback_error
        self.executed: list[tuple[str, dict]] = []
        self.rollbacks = 0
        self.closed = False

    def execute(self, statement, params):
        self.executed.append((str(statement), params))
        return SimpleNamespace(scalar=lambda: self.acquired)

    def rollback(self) -> None:
        self.rollbacks += 1
        if self.rollback_error:
            raise RuntimeError("connection already closed")

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.closed = True
        return False


def _fake_engine(dialect: str, connection: _FakeConnection | None = None):
    return SimpleNamespace(
        dialect=SimpleNamespace(name=dialect),
        connect=lambda: connection,
    )


def test_non_postgres_is_always_leader(monkeypatch) -> None:
    monkeypatch.setattr(leader, "engine", _fake_engine("sqlite"))
    with leader.scheduler_leader_lock() as acquired:
        assert acquired is True


def test_postgres_uses_xact_lock_with_given_key(monkeypatch) -> None:
    connection = _FakeConnection(True)
    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(leader, "engine", _fake_engine("postgresql", connection))

    with leader.scheduler_leader_lock(12345) as acquired:
        assert acquired is True

    assert connection.executed == [
        ("SELECT pg_try_advisory_xact_lock(:key)", {"key": 12345})
    ]
    assert connection.rollbacks == 1
    assert connection.closed is True


def test_postgres_not_acquired_yields_false_and_still_rolls_back(monkeypatch) -> None:
    connection = _FakeConnection(False)
    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(leader, "engine", _fake_engine("postgresql", connection))

    with leader.scheduler_leader_lock() as acquired:
        assert acquired is False

    assert connection.executed == [
        (
            "SELECT pg_try_advisory_xact_lock(:key)",
            {"key": leader.SCHEDULER_LEADER_LOCK_KEY},
        )
    ]
    assert connection.rollbacks == 1
    assert connection.closed is True


def test_postgres_rollback_failure_is_logged_not_raised(monkeypatch, caplog) -> None:
    connection = _FakeConnection(True, rollback_error=True)
    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(leader, "engine", _fake_engine("postgresql", connection))

    with caplog.at_level("WARNING", logger=leader.logger.name):
        with leader.scheduler_leader_lock() as acquired:
            assert acquired is True

    assert connection.rollbacks == 1
    assert "Failed to release scheduler leader lock" in caplog.text


class _FakeRedis:
    """模擬租約 Lua 腳本的行為：未到期且持有者不同就擋下。"""

    def __init__(self, *, broken: bool = False) -> None:
        self.store: dict[str, tuple[str, float]] = {}
        self.broken = broken

    def _live(self, key: str) -> str | None:
        entry = self.store.get(key)
        if entry is None or entry[1] <= time.monotonic():
            self.store.pop(key, None)
            return None
        return entry[0]

    def eval(self, _script: str, _numkeys: int, *args: Any) -> int:
        if self.broken:
            raise RuntimeError("redis down")
        if len(args) == 2:
            # 釋放租約：只有持有者本人才刪得到
            key, owner = args
            if self._live(key) == owner:
                self.store.pop(key, None)
                return 1
            return 0
        key, owner, ttl = args[0], args[1], int(args[2])
        current = self._live(key)
        if current is not None and current != owner:
            return 0
        self.store[key] = (owner, time.monotonic() + ttl)
        return 1


def _enable_lease(monkeypatch, redis: _FakeRedis, process_id: str) -> None:
    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(leader, "get_sync_redis", lambda: redis)
    monkeypatch.setattr(leader, "_PROCESS_ID", process_id)
    monkeypatch.setattr(
        leader, "engine", _fake_engine("postgresql", _FakeConnection(True))
    )


def test_redis_lease_blocks_other_process_between_ticks(monkeypatch) -> None:
    """DB 鎖每輪結束就釋放，但租約還在持有者手上時其他行程仍不能接手。"""
    redis = _FakeRedis()
    _enable_lease(monkeypatch, redis, "process-a")
    with leader.scheduler_leader_lock(
        leader.PUSH_NOTIFIER_LEADER_LOCK_KEY, use_lease=True
    ) as got:
        assert got is True
    first_expiry = redis.store[f"skylab:leader:{leader.PUSH_NOTIFIER_LEADER_LOCK_KEY}"][
        1
    ]

    # 睡眠期間 DB 鎖已空著，B 進來仍應被租約擋下
    monkeypatch.setattr(leader, "_PROCESS_ID", "process-b")
    with leader.scheduler_leader_lock(
        leader.PUSH_NOTIFIER_LEADER_LOCK_KEY, use_lease=True
    ) as got:
        assert got is False

    # A 下一輪進來續約成功，且期限被往後延
    monkeypatch.setattr(leader, "_PROCESS_ID", "process-a")
    with leader.scheduler_leader_lock(
        leader.PUSH_NOTIFIER_LEADER_LOCK_KEY, use_lease=True
    ) as got:
        assert got is True
    assert (
        redis.store[f"skylab:leader:{leader.PUSH_NOTIFIER_LEADER_LOCK_KEY}"][1]
        >= first_expiry
    )


def test_expired_lease_can_be_taken_over(monkeypatch) -> None:
    redis = _FakeRedis()
    _enable_lease(monkeypatch, redis, "process-a")
    with leader.scheduler_leader_lock(
        leader.PUSH_NOTIFIER_LEADER_LOCK_KEY, use_lease=True
    ) as got:
        assert got is True
    # 持有者停掉後租約到期，B 才能接手
    key = f"skylab:leader:{leader.PUSH_NOTIFIER_LEADER_LOCK_KEY}"
    owner, _expiry = redis.store[key]
    redis.store[key] = (owner, time.monotonic() - 1)
    monkeypatch.setattr(leader, "_PROCESS_ID", "process-b")
    with leader.scheduler_leader_lock(
        leader.PUSH_NOTIFIER_LEADER_LOCK_KEY, use_lease=True
    ) as got:
        assert got is True


def test_redis_failure_fails_closed_and_releases_db_lock(monkeypatch) -> None:
    connection = _FakeConnection(True)
    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(leader, "get_sync_redis", lambda: _FakeRedis(broken=True))
    monkeypatch.setattr(leader, "engine", _fake_engine("postgresql", connection))

    import pytest

    with pytest.raises(RuntimeError, match="redis down"):
        with leader.scheduler_leader_lock(use_lease=True):
            pass
    assert connection.rollbacks == 1


def test_redis_disabled_uses_db_lock_only(monkeypatch) -> None:
    def _no_redis() -> None:
        raise AssertionError("Redis 停用時不該碰 Redis")

    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(leader, "get_sync_redis", _no_redis)
    monkeypatch.setattr(
        leader, "engine", _fake_engine("postgresql", _FakeConnection(True))
    )
    with leader.scheduler_leader_lock(use_lease=True) as got:
        assert got is True


def test_scheduler_and_wireguard_still_lead_when_redis_eval_fails(
    monkeypatch,
) -> None:
    """主排程與 WireGuard 不用租約：Redis 連不上時仍只靠 DB 鎖跑，
    否則健康告警（要發「Redis 連不上」）與自動關機、TTL、刪除佇列都會停。"""
    redis_calls: list[str] = []

    def _redis() -> _FakeRedis:
        redis_calls.append("called")
        return _FakeRedis(broken=True)

    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(leader, "get_sync_redis", _redis)
    monkeypatch.setattr(
        leader, "engine", _fake_engine("postgresql", _FakeConnection(True))
    )

    with leader.scheduler_leader_lock() as got:
        assert got is True
    with leader.scheduler_leader_lock(
        leader.WIREGUARD_RECONCILER_LEADER_LOCK_KEY
    ) as got:
        assert got is True
    assert redis_calls == []


def test_push_gate_raises_when_redis_eval_fails(monkeypatch) -> None:
    """推播用租約：Redis 連不上時寧可這一輪不跑，也不放行重複推播。"""
    import pytest

    from app.services.notification import web_push_service

    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(leader, "get_sync_redis", lambda: _FakeRedis(broken=True))
    monkeypatch.setattr(
        leader, "engine", _fake_engine("postgresql", _FakeConnection(True))
    )

    with pytest.raises(RuntimeError, match="redis down"):
        with web_push_service.push_notifier_leader_gate():
            pass


def test_release_leader_lease_only_deletes_own_lease(monkeypatch) -> None:
    redis = _FakeRedis()
    _enable_lease(monkeypatch, redis, "process-a")
    with leader.scheduler_leader_lock(
        leader.PUSH_NOTIFIER_LEADER_LOCK_KEY, use_lease=True
    ) as got:
        assert got is True
    key = f"skylab:leader:{leader.PUSH_NOTIFIER_LEADER_LOCK_KEY}"
    assert key in redis.store

    # 別的行程關機時不能刪掉 A 的租約
    monkeypatch.setattr(leader, "_PROCESS_ID", "process-b")
    leader.release_leader_lease(leader.PUSH_NOTIFIER_LEADER_LOCK_KEY)
    assert redis.store[key][0] == "process-a"

    # 持有者自己釋放才會刪掉
    monkeypatch.setattr(leader, "_PROCESS_ID", "process-a")
    leader.release_leader_lease(leader.PUSH_NOTIFIER_LEADER_LOCK_KEY)
    assert key not in redis.store


def test_release_leader_lease_failure_is_logged_not_raised(monkeypatch, caplog) -> None:
    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(leader, "get_sync_redis", lambda: _FakeRedis(broken=True))

    with caplog.at_level("ERROR", logger=leader.logger.name):
        leader.release_leader_lease(leader.PUSH_NOTIFIER_LEADER_LOCK_KEY)

    assert "Failed to release Redis leader lease" in caplog.text


def test_release_leader_lease_noop_when_redis_disabled(monkeypatch) -> None:
    def _no_redis() -> None:
        raise AssertionError("Redis 停用時不該碰 Redis")

    monkeypatch.setattr(leader.settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(leader, "get_sync_redis", _no_redis)
    leader.release_leader_lease(leader.PUSH_NOTIFIER_LEADER_LOCK_KEY)
