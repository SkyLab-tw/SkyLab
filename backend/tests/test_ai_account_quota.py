"""AI API 帳號扣點、模型每人上限、模型下線與同時進行數（不需 DB／Redis／模型）。

加權視窗以記憶體假實作取代 Redis Lua（Lua 本身在 test_redis_rate_limiter 驗證）；
relay 以假實作取代，結束時歸還名額，等同真實 RelayObservation.finish()。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app.api.routes import ai_proxy
from app.core import metrics
from app.core.config import settings as core_settings
from app.features.ai.config import AIAPIEnvSettings
from app.models.user import UserRole
from app.services.llm_gateway import relay_service
from app.services.llm_gateway.model_capacity import model_capacity
from app.services.resource import quota_service
from app.services.resource.quota_policy import AIQuotaConfig


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """Pure unit tests; no external database is required."""


class Settings:
    """可在測試中途改值的額度設定（等同管理員修改後快取已重新載入）。"""

    def __init__(self) -> None:
        self.config: AIQuotaConfig | None = None
        self.model_limits: dict[str, int | None] | None = None


class Windows:
    """60 秒加權視窗的記憶體版本：測試在同一分鐘內完成，不需模擬過期。"""

    def __init__(self) -> None:
        self.used: dict[str, int] = {}
        self.calls = 0

    async def check(
        self,
        _redis: object,
        *,
        key: str,
        budget: int,
        cost: int,
        window_seconds: int,
        scope: str,
    ) -> tuple[bool, dict[str, Any]]:
        assert scope == "ai-proxy" and cost > 0
        self.calls += 1
        current = self.used.get(key, 0)
        allowed = current + cost <= budget
        if allowed:
            current += cost
            self.used[key] = current
        return allowed, {
            "limit": budget,
            "current": current,
            "remaining": max(0, budget - current),
            "reset_at": datetime.now(timezone.utc),
            "window_seconds": window_seconds,
        }

    async def peek(self, _redis: object, *, key: str, window_seconds: int) -> int:
        del window_seconds
        return self.used.get(key, 0)


class Relay:
    """假 relay：可用 gate 讓請求停在處理中；結束時歸還同時進行數名額。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.gate: asyncio.Event | None = None

    async def __call__(self, **kwargs: Any) -> Response:
        self.calls.append(kwargs["model_name"])
        try:
            if self.gate is not None:
                await self.gate.wait()
            return Response(status_code=200)
        finally:
            kwargs["release_in_progress"]()


@pytest.fixture
def quota_env(monkeypatch: pytest.MonkeyPatch):
    state = Settings()
    windows = Windows()
    relay = Relay()

    async def config(_runner: Any) -> AIQuotaConfig | None:
        return state.config

    async def limits(_runner: Any) -> dict[str, int] | None:
        return state.model_limits

    async def get_redis() -> object:
        return object()

    monkeypatch.setattr(quota_service.ai_quota_config_cache, "get", config)
    monkeypatch.setattr(quota_service.ai_model_limits_cache, "get", limits)
    monkeypatch.setattr(ai_proxy, "get_redis", get_redis)
    monkeypatch.setattr(ai_proxy, "check_weighted_rate_limit_by_key", windows.check)
    monkeypatch.setattr(ai_proxy, "peek_weighted_rate_limit_by_key", windows.peek)
    monkeypatch.setattr(model_capacity, "aliases", [])
    monkeypatch.setattr(model_capacity, "capacities", {})
    monkeypatch.setattr(relay_service, "relay_generation", relay)
    monkeypatch.setattr(relay_service, "in_progress", relay_service.InProgressCounter())
    return SimpleNamespace(state=state, windows=windows, relay=relay)


async def _settle(predicate: Any) -> None:
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate()


def _user(
    role: UserRole = UserRole.student,
    override: int | None = None,
    in_progress: int | None = None,
) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        ai_rpm_override=override,
        ai_max_in_progress_override=in_progress,
        is_superuser=False,
    )


def _points(user: Any) -> str:
    return f"ai-quota:pts:{user.id}"


def _key() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), request_id=uuid.uuid4())


def _request(model: str, body: bytes | None = None) -> Request:
    body = (
        body
        if body is not None
        else json.dumps({"model": model, "messages": []}).encode()
    )
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/ai-proxy/chat/completions",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }
    return Request(scope, receive)


async def _send(
    user: Any, key: Any, model: str = "gemma", body: bytes | None = None
) -> int | dict[str, Any]:
    """回傳 200／400／403 狀態碼；429 回傳 detail 方便檢查 scope。"""
    try:
        response = await ai_proxy._relay_generation(
            endpoint="chat/completions",
            request=_request(model, body),
            user_and_credential=(user, key),
        )
    except HTTPException as exc:
        assert exc.status_code == 429
        assert exc.headers is not None and "Retry-After" in exc.headers
        return exc.detail
    if isinstance(response, JSONResponse) and response.status_code == 403:
        assert json.loads(response.body)["error"]["code"] == "model_not_allowed"
    return response.status_code


# ─── A2：.env 舊變數不生效 ────────────────────────────────────────────────────


async def test_legacy_rate_limit_env_is_ignored(
    quota_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_API_RATE_LIMIT_PER_MINUTE", "5")
    monkeypatch.setenv("AI_API_RATE_LIMIT_WINDOW_SECONDS", "10")
    loaded = AIAPIEnvSettings()
    assert not hasattr(loaded, "ai_api_rate_limit_per_minute")
    assert not hasattr(loaded, "ai_api_rate_limit_window_seconds")

    quota = await ai_proxy._account_quota(_user())
    assert (quota.source, quota.rpm) == ("role_default", 20)


# ─── A8：帳號總額度 ───────────────────────────────────────────────────────────


async def test_student_quota_is_shared_by_every_key_of_the_account(
    quota_env: Any,
) -> None:
    student, other = _user(), _user()
    key_a, key_b = _key(), _key()

    results = [await _send(student, key_a if i % 2 else key_b) for i in range(20)]
    assert results == [200] * 20
    rejected = await _send(student, key_a)
    assert isinstance(rejected, dict)
    assert (rejected["scope"], rejected["limit"]) == ("account", 20)
    # 帳號 429 的訊息以點數表達（不再寫「次請求」）
    assert "point" in rejected["message"].lower() or "點" in rejected["message"]
    assert await _send(other, _key()) == 200


async def test_teacher_quota_and_admin_exemption(quota_env: Any) -> None:
    teacher = _user(UserRole.teacher)
    assert [await _send(teacher, _key()) for _ in range(50)] == [200] * 50
    rejected = await _send(teacher, _key())
    assert isinstance(rejected, dict) and rejected["scope"] == "account"

    admin = _user(UserRole.admin)
    before = quota_env.windows.calls
    assert [await _send(admin, _key()) for _ in range(200)] == [200] * 200
    assert quota_env.windows.calls == before
    assert _points(admin) not in quota_env.windows.used


async def test_rotating_a_key_does_not_reset_the_account_quota(quota_env: Any) -> None:
    student = _user()
    old_key = _key()
    assert [await _send(student, old_key) for _ in range(15)] == [200] * 15
    rotated = SimpleNamespace(id=uuid.uuid4(), request_id=old_key.request_id)
    assert [await _send(student, rotated) for _ in range(5)] == [200] * 5
    rejected = await _send(student, rotated)
    assert isinstance(rejected, dict) and rejected["scope"] == "account"


async def test_role_defaults_follow_the_global_settings(quota_env: Any) -> None:
    quota_env.state.config = AIQuotaConfig(
        ai_rpm_student=2, ai_rpm_teacher=3, ai_max_in_progress=3
    )
    student = _user()
    assert [await _send(student, _key()) for _ in range(2)] == [200, 200]
    assert isinstance(await _send(student, _key()), dict)
    overridden = _user(override=4)
    assert [await _send(overridden, _key()) for _ in range(4)] == [200] * 4
    assert isinstance(await _send(overridden, _key()), dict)


# ─── 扣點換算（模型 N 次 = 20 點，每次扣 20 ÷ N 點） ─────────────────────────


async def _count_until_rejected(user: Any, model: str, limit: int = 2000) -> int:
    for sent in range(limit):
        result = await _send(user, _key(), model)
        if result != 200:
            assert isinstance(result, dict) and result["scope"] == "account"
            return sent
    return limit


@pytest.mark.parametrize(("n", "calls"), [(10, 10), (3, 3), (1000, 1000), (100, 100)])
async def test_model_n_gives_n_calls_for_twenty_points(
    quota_env: Any, n: int, calls: int
) -> None:
    quota_env.state.model_limits = {"fable-a": n}
    assert await _count_until_rejected(_user(), "fable-a") == calls


async def test_model_without_row_defaults_to_twenty_calls(quota_env: Any) -> None:
    quota_env.state.model_limits = {"fable-a": 3}
    student = _user()
    assert await _count_until_rejected(student, "FABLE-B") == 20
    rejected = await _send(student, _key(), "fable-b")
    assert isinstance(rejected, dict)
    assert (rejected["scope"], rejected["limit"], rejected["current"]) == (
        "account",
        20,
        20,
    )
    assert "model" not in rejected


async def test_unlimited_model_does_not_touch_redis(quota_env: Any) -> None:
    quota_env.state.model_limits = {"free": None}
    student = _user()
    assert [await _send(student, _key(), "Free") for _ in range(1000)] == [200] * 1000
    assert quota_env.windows.calls == 0


async def test_models_share_the_account_points(quota_env: Any) -> None:
    """N=10 的模型用 5 次（10 點）後，預設 20 的模型只剩 10 次。"""
    quota_env.state.model_limits = {"fable-a": 10}
    student = _user()
    assert [await _send(student, _key(), "fable-a") for _ in range(5)] == [200] * 5
    assert await _count_until_rejected(student, "gemma") == 10
    assert await _send(_user(), _key(), "fable-a") == 200


async def test_account_override_outranks_model_limit(quota_env: Any) -> None:
    quota_env.state.model_limits = {"fable-a": 10, "gone": 0}
    assert await _count_until_rejected(_user(override=100), "fable-a") == 50

    unlimited = _user(override=0)
    before = quota_env.windows.calls
    assert [await _send(unlimited, _key(), "fable-a") for _ in range(300)] == [
        200
    ] * 300
    assert quota_env.windows.calls == before
    # 無限不是管理員：下線模型仍擋
    assert await _send(unlimited, _key(), "gone") == 403

    admin = _user(UserRole.admin)
    assert [await _send(admin, _key(), "gone") for _ in range(3)] == [200] * 3


async def test_role_default_zero_is_unlimited(quota_env: Any) -> None:
    quota_env.state.config = AIQuotaConfig(
        ai_rpm_student=0, ai_rpm_teacher=50, ai_max_in_progress=3
    )
    student = _user()
    assert [await _send(student, _key()) for _ in range(100)] == [200] * 100
    assert quota_env.windows.calls == 0
    teacher = _user(UserRole.teacher)
    assert await _count_until_rejected(teacher, "gemma") == 50


# ─── 檢查順序（D2）：格式錯誤與下線不扣點 ─────────────────────────────────────


async def test_invalid_body_and_offline_model_do_not_consume_points(
    quota_env: Any,
) -> None:
    quota_env.state.model_limits = {"gone": 0}
    student = _user()
    assert await _send(student, _key(), body=b"{not json") == 400
    assert await _send(student, _key(), body=b'{"messages": []}') == 400
    assert await _send(student, _key(), "gone") == 403
    assert quota_env.windows.calls == 0
    assert await _count_until_rejected(student, "gemma") == 20


def test_model_rate_limit_message_is_removed() -> None:
    root = Path(ai_proxy.__file__).resolve().parents[2] / "locales"
    for lang in ("en", "ja", "zh-TW"):
        messages = json.loads((root / lang / "routes_b.json").read_text("utf-8"))
        assert "aiProxy.modelRateLimitExceeded" not in messages
        assert "aiProxy.rateLimitExceeded" in messages


# ─── A10：模型下線（設 0） ────────────────────────────────────────────────────


async def test_offline_model_rejects_new_requests_but_not_accepted_ones(
    quota_env: Any,
) -> None:
    quota_env.state.model_limits = {"fable-a": 10}
    student, teacher, admin = _user(), _user(UserRole.teacher), _user(UserRole.admin)
    quota_env.relay.gate = asyncio.Event()
    accepted = asyncio.create_task(_send(student, _key(), "fable-a"))
    await _settle(lambda: quota_env.relay.calls == ["fable-a"])

    quota_env.state.model_limits = {"fable-a": 0}
    quota_env.relay.gate.set()
    assert await accepted == 200

    used = quota_env.windows.used[_points(student)]
    assert used == 2000
    assert await _send(student, _key(), "fable-a") == 403
    assert await _send(teacher, _key(), "Fable-A") == 403
    assert quota_env.windows.used[_points(student)] == used
    assert _points(teacher) not in quota_env.windows.used
    assert await _send(admin, _key(), "fable-a") == 200

    quota_env.state.model_limits = {"fable-a": 10}
    assert await _send(student, _key(), "fable-a") == 200


async def test_lowering_a_model_limit_keeps_accepted_requests(quota_env: Any) -> None:
    quota_env.state.model_limits = {"fable-a": 20}
    student = _user()
    quota_env.relay.gate = asyncio.Event()
    accepted = [
        asyncio.create_task(_send(student, _key(), "fable-a")) for _ in range(3)
    ]
    await _settle(lambda: len(quota_env.relay.calls) == 3)
    # 3 點已用；改成 N=2（每次 10 點）後只剩 1 次
    quota_env.state.model_limits = {"fable-a": 2}
    quota_env.relay.gate.set()
    assert await asyncio.gather(*accepted) == [200, 200, 200]
    assert await _send(student, _key(), "fable-a") == 200
    rejected = await _send(student, _key(), "fable-a")
    assert isinstance(rejected, dict) and rejected["scope"] == "account"


# ─── A11：同時進行數 ──────────────────────────────────────────────────────────


async def test_in_progress_cap_per_account(quota_env: Any) -> None:
    student = _user()
    quota_env.relay.gate = asyncio.Event()
    running = [asyncio.create_task(_send(student, _key())) for _ in range(3)]
    await _settle(lambda: len(quota_env.relay.calls) == 3)
    rejected = await _send(student, _key())
    assert isinstance(rejected, dict)
    assert (rejected["scope"], rejected["limit"], rejected["current"]) == (
        "in_progress",
        3,
        3,
    )

    quota_env.relay.gate.set()
    assert await asyncio.gather(*running) == [200, 200, 200]
    assert relay_service.in_progress.count(str(student.id)) == 0
    quota_env.relay.gate = None
    assert await _send(student, _key()) == 200


async def test_in_progress_cap_follows_global_setting_and_skips_admin(
    quota_env: Any,
) -> None:
    quota_env.state.config = AIQuotaConfig(
        ai_rpm_student=20, ai_rpm_teacher=50, ai_max_in_progress=5
    )
    student, admin = _user(), _user(UserRole.admin)
    quota_env.relay.gate = asyncio.Event()
    running = [asyncio.create_task(_send(student, _key())) for _ in range(5)]
    running += [asyncio.create_task(_send(admin, _key())) for _ in range(10)]
    await _settle(lambda: len(quota_env.relay.calls) == 15)
    assert relay_service.in_progress.count(str(student.id)) == 5
    assert relay_service.in_progress.count(str(admin.id)) == 10
    rejected = await _send(student, _key())
    assert isinstance(rejected, dict) and rejected["scope"] == "in_progress"
    quota_env.relay.gate.set()
    assert await asyncio.gather(*running) == [200] * 15


@pytest.mark.parametrize(
    ("global_limit", "personal", "accepted"),
    [(3, 10, 10), (3, 0, 20), (0, None, 20), (0, 2, 2)],
)
async def test_in_progress_personal_override_and_unlimited(
    quota_env: Any, global_limit: int, personal: int | None, accepted: int
) -> None:
    """個人覆寫凌駕全域；0 = 無限（仍受 relay 的全域 300 限制，見 test_ai_fair_queue）。"""
    quota_env.state.config = AIQuotaConfig(
        ai_rpm_student=0, ai_rpm_teacher=50, ai_max_in_progress=global_limit
    )
    student = _user(in_progress=personal)
    quota_env.relay.gate = asyncio.Event()
    running = [asyncio.create_task(_send(student, _key())) for _ in range(20)]
    await _settle(lambda: all(task.done() for task in running[accepted:]))
    await _settle(lambda: len(quota_env.relay.calls) == accepted)
    rejected = [task.result() for task in running[accepted:]]
    assert all(isinstance(r, dict) and r["scope"] == "in_progress" for r in rejected)
    quota_env.relay.gate.set()
    assert await asyncio.gather(*running[:accepted]) == [200] * accepted


async def test_in_progress_slot_is_returned_when_relay_fails_early(
    quota_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(**_kwargs: Any) -> Response:
        raise RuntimeError("relay setup failed")

    monkeypatch.setattr(relay_service, "relay_generation", broken)
    student = _user()
    with pytest.raises(RuntimeError):
        await _send(student, _key())
    assert relay_service.in_progress.count(str(student.id)) == 0


# ─── A13：status ─────────────────────────────────────────────────────────────


async def test_status_matches_usage_and_does_not_consume_quota(
    quota_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        model_capacity, "aliases", ["Fable-A", "gemma", "embed", "fable-a-legacy"]
    )
    quota_env.state.model_limits = {
        "fable-a": 10,
        "gemma": 0,
        "embed": None,
        "retired": 5,
    }
    student = _user()
    key_a, key_b = _key(), _key()
    await _send(student, key_a, "fable-a")
    await _send(student, key_b, "fable-a")
    await _send(student, key_a, "other")
    before = quota_env.windows.calls

    first = await ai_proxy.get_rate_limit_status(user_and_credential=(student, key_a))
    second = await ai_proxy.get_rate_limit_status(user_and_credential=(student, key_b))
    assert quota_env.windows.calls == before
    assert first.model_dump(exclude={"reset_at"}) == second.model_dump(
        exclude={"reset_at"}
    )
    # 已用 2 + 2 + 1 = 5 點
    assert (first.limit_per_minute, first.current_usage, first.remaining) == (20, 5, 15)
    assert first.source == "role_default"
    assert (first.max_in_progress, first.in_progress) == (3, 0)
    by_model = {
        item.model: (item.limit, item.current, item.remaining)
        for item in first.model_limits
    }
    assert by_model == {
        "embed": (None, 0, None),
        "Fable-A": (10, 2, 7),
        "fable-a-legacy": (20, 5, 15),
        "gemma": (0, 0, 0),
        "retired": (5, 1, 3),
    }
    assert [item.model for item in first.model_limits] == [
        "embed",
        "Fable-A",
        "fable-a-legacy",
        "gemma",
        "retired",
    ]
    assert quota_env.windows.used[_points(student)] == 5000


async def test_status_lists_only_db_rows_when_litellm_never_loaded(
    quota_env: Any,
) -> None:
    quota_env.state.model_limits = {"fable-a": 10}
    status = await ai_proxy.get_rate_limit_status(user_and_credential=(_user(), _key()))
    assert [(m.model, m.limit, m.remaining) for m in status.model_limits] == [
        ("fable-a", 10, 10)
    ]


async def test_status_for_unlimited_account(quota_env: Any) -> None:
    quota_env.state.model_limits = {"fable-a": 10}
    status = await ai_proxy.get_rate_limit_status(
        user_and_credential=(_user(override=0, in_progress=0), _key())
    )
    assert (status.limit_per_minute, status.remaining, status.source) == (
        None,
        None,
        "user_override",
    )
    assert status.max_in_progress is None
    assert [(m.model, m.limit, m.remaining) for m in status.model_limits] == [
        ("fable-a", 10, None)
    ]


async def test_status_without_redis_is_disabled(
    quota_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_redis() -> None:
        return None

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    quota_env.state.model_limits = {"fable-a": 10}
    status = await ai_proxy.get_rate_limit_status(user_and_credential=(_user(), _key()))
    assert status.disabled is True
    assert (status.current_usage, status.remaining) == (0, 20)
    assert [(m.model, m.current, m.remaining) for m in status.model_limits] == [
        ("fable-a", 0, 10)
    ]


async def test_status_for_admin_has_no_limit(quota_env: Any) -> None:
    quota_env.state.model_limits = {"fable-a": 3}
    status = await ai_proxy.get_rate_limit_status(
        user_and_credential=(_user(UserRole.admin), _key())
    )
    assert (status.limit_per_minute, status.remaining, status.source) == (
        None,
        None,
        "admin",
    )
    assert status.max_in_progress is None
    assert status.model_limits == []


# ─── A7：讀不到設定時 ─────────────────────────────────────────────────────────


def _failure_count(setting: str) -> float:
    return metrics.AI_QUOTA_SETTINGS_LOAD_FAILURES.labels(setting=setting)._value.get()


async def _fail(_fn: Any) -> Any:
    raise RuntimeError("database unavailable")


async def _succeed(fn: Any) -> Any:
    del fn
    return {"fable-a": 3, "gemma": 0}


async def test_never_loaded_settings_fall_back_to_backend_defaults(
    quota_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config_cache = quota_service.AISettingsCache("quota_config", lambda _s: None)
    limits_cache = quota_service.AISettingsCache("model_limits", lambda _s: None)
    monkeypatch.setattr(quota_service, "ai_quota_config_cache", config_cache)
    monkeypatch.setattr(quota_service, "ai_model_limits_cache", limits_cache)
    monkeypatch.setattr(ai_proxy, "run_ai_db", _fail)
    before = _failure_count("model_limits")

    student = _user()
    with caplog.at_level(logging.WARNING):
        assert [await _send(student, _key(), "fable-a") for _ in range(4)] == [200] * 4
    # 從未載入：每個模型都用預設 20（每次 1 點），沒有模型被當成下線
    assert await _send(student, _key(), "gemma") == 200
    assert quota_env.windows.used[_points(student)] == 5000
    assert _failure_count("model_limits") == before + 1
    assert any("never loaded" in record.getMessage() for record in caplog.records)

    quota = await ai_proxy._account_quota(_user(UserRole.teacher))
    assert (quota.rpm, quota.max_in_progress) == (50, 3)
    assert (await ai_proxy._account_quota(student)).rpm == 20


async def test_failed_reload_keeps_the_last_model_limits(
    quota_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits_cache = quota_service.AISettingsCache("model_limits", lambda _s: None)
    monkeypatch.setattr(quota_service, "ai_model_limits_cache", limits_cache)
    monkeypatch.setattr(ai_proxy, "run_ai_db", _succeed)
    assert await ai_proxy._model_limits() == {"fable-a": 3, "gemma": 0}

    limits_cache.invalidate()
    monkeypatch.setattr(ai_proxy, "run_ai_db", _fail)
    student = _user()
    assert [await _send(student, _key(), "fable-a") for _ in range(3)] == [200] * 3
    rejected = await _send(student, _key(), "fable-a")
    assert isinstance(rejected, dict) and rejected["scope"] == "account"
    assert await _send(student, _key(), "gemma") == 403


def test_core_settings_has_no_legacy_rate_limit() -> None:
    # Settings 的欄位一律大寫，屬性存取也區分大小寫：只檢查小寫名稱永遠
    # 通過。改以不分大小寫比對欄位名稱，舊設定用任何大小寫加回都會被擋下。
    field_names = {name.upper() for name in type(core_settings).model_fields}
    assert "AI_API_RATE_LIMIT_PER_MINUTE" not in field_names
    assert not hasattr(core_settings, "AI_API_RATE_LIMIT_PER_MINUTE")
