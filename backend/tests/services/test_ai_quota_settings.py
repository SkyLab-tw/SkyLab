"""AI 帳號額度解析（純函式）與設定快取（single-flight、讀不到時的後備）。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import pytest

from app.core import metrics
from app.models import UserRole
from app.services.resource import quota_service
from app.services.resource.quota_policy import (
    AI_MODEL_DEFAULT_USER_RPM,
    DEFAULT_AI_QUOTA_CONFIG,
    AIQuotaConfig,
    ai_call_cost,
    resolve_ai_account_quota,
    resolve_ai_model_limit,
)
from app.services.resource.quota_service import AISettingsCache


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _failures(setting: str) -> float:
    return metrics.AI_QUOTA_SETTINGS_LOAD_FAILURES.labels(setting=setting)._value.get()


# ── 解析（A4） ───────────────────────────────────────────────────────────────


def test_role_defaults_and_admin_exemption() -> None:
    student = resolve_ai_account_quota(
        role=UserRole.student,
        admin=False,
        override=None,
        config=DEFAULT_AI_QUOTA_CONFIG,
    )
    teacher = resolve_ai_account_quota(
        role="teacher", admin=False, override=None, config=DEFAULT_AI_QUOTA_CONFIG
    )
    admin = resolve_ai_account_quota(
        role=UserRole.admin, admin=True, override=80, config=DEFAULT_AI_QUOTA_CONFIG
    )
    assert (student.source, student.rpm, student.max_in_progress) == (
        "role_default",
        20,
        3,
    )
    assert (teacher.rpm, teacher.max_in_progress) == (50, 3)
    assert admin.exempt and admin.rpm is None and admin.max_in_progress is None
    assert admin.source == "admin"


def test_missing_config_row_uses_builtin_defaults() -> None:
    assert (
        resolve_ai_account_quota(
            role=UserRole.student, admin=False, override=None, config=None
        ).rpm
        == 20
    )
    assert (
        resolve_ai_account_quota(
            role=UserRole.teacher, admin=False, override=None, config=None
        ).rpm
        == 50
    )


def test_override_only_changes_the_account_total() -> None:
    quota = resolve_ai_account_quota(
        role=UserRole.student, admin=False, override=80, config=DEFAULT_AI_QUOTA_CONFIG
    )
    assert (quota.source, quota.rpm, quota.max_in_progress) == ("user_override", 80, 3)


def test_global_values_and_role_change_apply() -> None:
    config = AIQuotaConfig(ai_rpm_student=25, ai_rpm_teacher=50, ai_max_in_progress=5)
    assert (
        resolve_ai_account_quota(
            role=UserRole.student, admin=False, override=None, config=config
        ).rpm
        == 25
    )
    promoted = resolve_ai_account_quota(
        role=UserRole.teacher, admin=False, override=None, config=config
    )
    assert (promoted.rpm, promoted.max_in_progress) == (50, 5)


def test_model_limit_lookup_is_case_insensitive() -> None:
    limits: dict[str, int | None] = {"fable-a": 3, "gemma": 0, "free": None}
    assert resolve_ai_model_limit("Fable-A", limits) == 3
    assert resolve_ai_model_limit("gemma", limits) == 0
    # NULL = 不限；沒有這筆或設定從未載入 = 預設 20
    assert resolve_ai_model_limit("Free", limits) is None
    assert resolve_ai_model_limit("other", limits) == AI_MODEL_DEFAULT_USER_RPM == 20
    assert resolve_ai_model_limit("fable-a", None) == 20
    assert resolve_ai_model_limit("fable-a", {}) == 20


def test_unlimited_values_resolve_to_none_but_are_not_admin() -> None:
    """帳號層 0 = 無限（None）；無限不是管理員，仍受模型下線限制（exempt 為 False）。"""
    config = AIQuotaConfig(ai_rpm_student=0, ai_rpm_teacher=50, ai_max_in_progress=0)
    student = resolve_ai_account_quota(
        role=UserRole.student, admin=False, override=None, config=config
    )
    assert (student.source, student.rpm, student.max_in_progress) == (
        "role_default",
        None,
        None,
    )
    assert not student.exempt
    override = resolve_ai_account_quota(
        role=UserRole.teacher,
        admin=False,
        override=0,
        config=DEFAULT_AI_QUOTA_CONFIG,
        in_progress_override=0,
    )
    assert (override.source, override.rpm, override.max_in_progress) == (
        "user_override",
        None,
        None,
    )
    assert not override.exempt


def test_in_progress_override_beats_global() -> None:
    quota = resolve_ai_account_quota(
        role=UserRole.student,
        admin=False,
        override=None,
        config=AIQuotaConfig(
            ai_rpm_student=20, ai_rpm_teacher=50, ai_max_in_progress=0
        ),
        in_progress_override=10,
    )
    assert (quota.source, quota.rpm, quota.max_in_progress) == ("role_default", 20, 10)


@pytest.mark.parametrize(
    ("model_limit", "cost", "calls_per_20_points"),
    [
        (None, 0, None),
        (20, 1000, 20),
        (10, 2000, 10),
        (3, 6666, 3),
        (7, 2857, 7),
        (100, 200, 100),
        (1000, 20, 1000),
    ],
)
def test_call_cost_uses_whole_budget_exactly_n_times(
    model_limit: int | None, cost: int, calls_per_20_points: int | None
) -> None:
    assert ai_call_cost(model_limit) == cost
    if calls_per_20_points is not None:
        assert 20_000 // cost == calls_per_20_points


def test_call_cost_rejects_offline_model() -> None:
    with pytest.raises(ValueError):
        ai_call_cost(0)


# ── 快取（A6、A7、A23 的設定快取部分） ────────────────────────────────────────


class Loader:
    """以假 runner 取代 run_ai_db：記錄呼叫次數、可指定失敗或阻塞。"""

    def __init__(self, values: list[Any]) -> None:
        self.values = values
        self.calls = 0
        self.gate: asyncio.Event | None = None

    async def __call__(self, operation: Callable[[], Any]) -> Any:
        del operation
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        value = self.values[min(self.calls - 1, len(self.values) - 1)]
        if isinstance(value, Exception):
            raise value
        return value


def _cache(name: str = "model_limits") -> tuple[AISettingsCache[Any], FakeClock]:
    clock = FakeClock()
    return AISettingsCache(name, lambda _session: None, clock=clock), clock


async def test_invalidate_applies_on_the_next_request() -> None:
    cache, _clock = _cache()
    loader = Loader([{"fable-a": 3}, {"fable-a": 0}])
    assert await cache.get(loader) == {"fable-a": 3}
    assert await cache.get(loader) == {"fable-a": 3}
    assert loader.calls == 1
    cache.invalidate()
    assert await cache.get(loader) == {"fable-a": 0}
    assert loader.calls == 2


async def test_reload_after_ttl_uses_old_value_meanwhile() -> None:
    cache, clock = _cache()
    loader = Loader([{"a": 1}, {"a": 2}])
    assert await cache.get(loader) == {"a": 1}
    clock.now += 29.9
    assert await cache.get(loader) == {"a": 1}
    assert loader.calls == 1
    clock.now += 0.2
    # 到期：本次先回舊值，背景載入完成後換新
    assert await cache.get(loader) == {"a": 1}
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert loader.calls == 2
    assert await cache.get(loader) == {"a": 2}


async def test_expiry_single_flight_100_requests_load_once() -> None:
    cache, clock = _cache()
    loader = Loader([{"a": 1}, {"a": 2}])
    await cache.get(loader)
    clock.now += 31
    loader.gate = asyncio.Event()
    results = await asyncio.gather(*(cache.get(loader) for _ in range(100)))
    assert results == [{"a": 1}] * 100
    loader.gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert loader.calls == 2


async def test_first_load_single_flight() -> None:
    cache, _clock = _cache()
    loader = Loader([{"a": 1}])
    loader.gate = asyncio.Event()
    waiters = [asyncio.create_task(cache.get(loader)) for _ in range(100)]
    await asyncio.sleep(0)
    loader.gate.set()
    assert await asyncio.gather(*waiters) == [{"a": 1}] * 100
    assert loader.calls == 1


async def test_never_loaded_failure_returns_none_with_log_and_metric(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache, clock = _cache("model_limits")
    loader = Loader([RuntimeError("db down"), {"a": 1}])
    before = _failures("model_limits")
    with caplog.at_level(logging.WARNING):
        assert await cache.get(loader) is None
        assert await cache.get(loader) is None
    assert loader.calls == 1
    assert _failures("model_limits") == before + 1
    assert any("never loaded" in record.message for record in caplog.records)
    # 不在每個請求都重試；隔一段時間才再試，成功後套用
    clock.now += quota_service.AI_SETTINGS_RETRY_SECONDS + 0.1
    await cache.get(loader)
    assert await cache.get(loader) == {"a": 1}


async def test_reload_failure_keeps_the_last_value() -> None:
    cache, clock = _cache("quota_config")
    loader = Loader([{"a": 3}, RuntimeError("db down")])
    before = _failures("quota_config")
    assert await cache.get(loader) == {"a": 3}
    cache.invalidate()
    assert await cache.get(loader) == {"a": 3}
    assert _failures("quota_config") == before + 1
    clock.now += 1
    assert await cache.get(loader) == {"a": 3}
    assert loader.calls == 2


async def test_load_started_before_invalidate_is_not_used() -> None:
    cache, _clock = _cache()
    loader = Loader([{"a": "stale"}, {"a": "fresh"}])
    loader.gate = asyncio.Event()
    first = asyncio.create_task(cache.get(loader))
    await asyncio.sleep(0)
    cache.invalidate()
    second = asyncio.create_task(cache.get(loader))
    await asyncio.sleep(0)
    loader.gate.set()
    assert await second == {"a": "fresh"}
    assert await first == {"a": "fresh"}


def test_loaders_read_database(db) -> None:
    from sqlmodel import delete

    from app.models import AIModelLimit, QuotaConfig

    original = db.get(QuotaConfig, 1)
    snapshot = (
        (original.ai_rpm_student, original.ai_rpm_teacher, original.ai_max_in_progress)
        if original
        else None
    )
    try:
        config = quota_service.update_global_quota(
            db, {"ai_rpm_student": 25, "ai_rpm_teacher": 60, "ai_max_in_progress": 4}
        )
        assert quota_service.load_ai_quota_config(db) == AIQuotaConfig(25, 60, 4)
        db.add(AIModelLimit(model="fable-a", user_rpm=3))
        db.add(AIModelLimit(model="gemma", user_rpm=0))
        db.add(AIModelLimit(model="free", user_rpm=None))
        db.commit()
        assert quota_service.load_ai_model_limits(db) == {
            "fable-a": 3,
            "gemma": 0,
            "free": None,
        }
    finally:
        db.exec(delete(AIModelLimit))
        if snapshot is not None:
            config.ai_rpm_student, config.ai_rpm_teacher, config.ai_max_in_progress = (
                snapshot
            )
            db.add(config)
        else:
            db.delete(config)
        db.commit()
