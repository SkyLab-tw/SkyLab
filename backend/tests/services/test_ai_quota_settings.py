"""AI 帳號額度解析（純函式）與設定快取（single-flight、讀不到時的後備）。"""

from __future__ import annotations

import asyncio
import logging
import threading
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
        # 依呼叫順序各自等待的 gate（給需要分別放行兩次載入的測試用）
        self.gates: list[asyncio.Event] | None = None

    async def __call__(self, operation: Callable[[], Any]) -> Any:
        del operation
        self.calls += 1
        # 進 gate 前先決定這次要回的值：等 gate 期間若有別的載入開始，
        # 兩次放行時 self.calls 已變，事後取值會讓兩次都回同一個值
        value = self.values[min(self.calls - 1, len(self.values) - 1)]
        gate = self.gates.pop(0) if self.gates else self.gate
        if gate is not None:
            await gate.wait()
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
    first_gate, second_gate = asyncio.Event(), asyncio.Event()
    loader.gates = [first_gate, second_gate]
    first = asyncio.create_task(cache.get(loader))
    # 等第一次載入真的進到 loader（已取走 stale）才 invalidate，
    # 否則 _load 進場時讀到的已是新世代，根本不是「invalidate 前開始」
    while loader.calls < 1:
        await asyncio.sleep(0)
    cache.invalidate()
    second = asyncio.create_task(cache.get(loader))
    while loader.calls < 2:
        await asyncio.sleep(0)
    # 先放行第二次載入寫入 fresh，再放行第一次：若世代檢查失效，
    # 第一次回來的 stale 會覆蓋 fresh，first 會拿到 stale
    second_gate.set()
    assert await second == {"a": "fresh"}
    first_gate.set()
    assert await first == {"a": "fresh"}
    assert cache.value == {"a": "fresh"}
    assert cache.valid


async def test_invalidate_from_another_thread_during_first_load() -> None:
    """同步路由在 threadpool 執行緒呼叫 invalidate()：載入中的舊值不得寫回
    覆蓋失效後的狀態，等待中的請求要拿到新值而不是 TypeError。"""
    cache, clock = _cache()
    loader = Loader([{"a": "stale"}, {"a": "fresh"}])
    loader.gate = asyncio.Event()
    first = asyncio.create_task(cache.get(loader))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert loader.calls == 1
    thread = threading.Thread(target=cache.invalidate)
    thread.start()
    thread.join()
    loader.gate.set()
    assert await first == {"a": "fresh"}
    assert cache.value == {"a": "fresh"}
    assert cache.valid
    assert cache.until > clock.now


async def test_invalidate_from_thread_while_many_gets_load() -> None:
    """多個等待中的請求與另一個執行緒反覆失效時不應拋錯，結果只能是新值。"""
    cache, _clock = _cache()
    loader = Loader([{"a": "fresh"}])
    loader.gate = asyncio.Event()
    waiters = [asyncio.create_task(cache.get(loader)) for _ in range(10)]
    await asyncio.sleep(0)

    def _hammer() -> None:
        for _ in range(20):
            cache.invalidate()

    thread = threading.Thread(target=_hammer)
    thread.start()
    loader.gate.set()
    thread.join()
    results = await asyncio.gather(*waiters)
    assert results == [{"a": "fresh"}] * 10
    assert cache.value == {"a": "fresh"}


async def test_invalidate_from_thread_during_get_task_creation() -> None:
    """get() 剛把 _task 設成非 None、另一條執行緒就 invalidate() 時，
    等待的任務不應變成 None 而拋 TypeError。"""

    class _Cache(AISettingsCache[Any]):
        def __setattr__(self, name: str, value: Any) -> None:
            super().__setattr__(name, value)
            if (
                name == "_task"
                and value is not None
                and not getattr(self, "_task_hook_fired", False)
            ):
                object.__setattr__(self, "_task_hook_fired", True)
                thread = threading.Thread(target=self.invalidate)
                object.__setattr__(self, "_invalidate_thread", thread)
                thread.start()
                # 有鎖時 invalidate 會等 get() 放鎖，所以只能等有時限
                thread.join(timeout=0.2)

    cache = _Cache("model_limits", lambda _session: None, clock=FakeClock())

    async def runner(_operation: Callable[[], Any]) -> str:
        return "v"

    assert await cache.get(runner) == "v"
    thread = cache._invalidate_thread  # type: ignore[attr-defined]
    thread.join()
    assert not thread.is_alive()


async def test_invalidate_from_thread_during_load_writeback() -> None:
    """_load 寫回舊值之前另一條執行緒 invalidate() 時，舊值不得把
    valid 寫回 True；下一個請求要拿到新值。"""

    class _Cache(AISettingsCache[Any]):
        def __setattr__(self, name: str, value: Any) -> None:
            if (
                name == "value"
                and value == "stale"
                and not getattr(self, "_stale_hook_fired", False)
            ):
                object.__setattr__(self, "_stale_hook_fired", True)
                thread = threading.Thread(target=self.invalidate)
                object.__setattr__(self, "_invalidate_thread", thread)
                thread.start()
                # 有鎖時 invalidate 會等 _load 放鎖，所以只能等有時限
                thread.join(timeout=0.2)
            super().__setattr__(name, value)

    cache = _Cache("model_limits", lambda _session: None, clock=FakeClock())
    loader = Loader(["stale", "fresh"])
    await cache.get(loader)
    thread = cache._invalidate_thread  # type: ignore[attr-defined]
    thread.join()
    assert await cache.get(loader) == "fresh"


def test_loaders_read_database(db) -> None:
    from sqlmodel import delete, select

    from app.models import AIModelLimit, QuotaConfig

    original = db.get(QuotaConfig, 1)
    snapshot = (
        (original.ai_rpm_student, original.ai_rpm_teacher, original.ai_max_in_progress)
        if original
        else None
    )
    # 備份既有的模型上限，清理時要還原而不是清空整張表
    original_limits = [
        (row.model, row.user_rpm, row.updated_by)
        for row in db.exec(select(AIModelLimit)).all()
    ]
    try:
        quota_service.update_global_quota(
            db, {"ai_rpm_student": 25, "ai_rpm_teacher": 60, "ai_max_in_progress": 4}
        )
        assert quota_service.load_ai_quota_config(db) == AIQuotaConfig(25, 60, 4)
        # 先清掉既有的上限（已備份），否則同名模型會撞主鍵、斷言也會混入舊資料
        db.exec(delete(AIModelLimit))
        db.commit()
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
        # 前半段 commit 失敗時先 rollback，否則下一個 db.exec 會是
        # PendingRollbackError，且還原用的變數可能根本沒賦值
        db.rollback()
        db.exec(delete(AIModelLimit))
        for model, user_rpm, updated_by in original_limits:
            db.add(
                AIModelLimit(model=model, user_rpm=user_rpm, updated_by=updated_by)
            )
        config = db.get(QuotaConfig, 1)
        if snapshot is not None:
            if config is None:
                config = QuotaConfig(id=1)
            (
                config.ai_rpm_student,
                config.ai_rpm_teacher,
                config.ai_max_in_progress,
            ) = snapshot
            db.add(config)
        elif config is not None:
            db.delete(config)
        db.commit()
