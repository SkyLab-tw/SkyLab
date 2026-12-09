"""AI API 認證快取：熱路徑不查 DB、single-flight、失效點（真實 DB，mock 上游與 Redis）。"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Generator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, delete

from app.api.deps import ai_api_key
from app.api.routes import ai_proxy
from app.core.config import settings
from app.core.db import engine
from app.features.ai.config import settings as ai_api_settings
from app.models import AIAPICredential, AIModelLimit, get_datetime_utc
from app.models.user import UserRole
from app.services.llm_gateway import auth_cache, relay_service
from app.services.llm_gateway.auth_cache import (
    AIAPICredentialSnapshot,
    AIAPIUserSnapshot,
    AIAuthCache,
    ai_auth_cache,
)
from tests.api.routes.test_ai_proxy_routes import (
    _fake_upstream_client,
    _issue_ai_api_key,
)

STATUS = f"{settings.API_V1_STR}/ai-proxy/rate-limit/status"
CHAT = f"{settings.API_V1_STR}/ai-proxy/chat/completions"


class SQLCounter:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def __call__(self, _conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        self.statements.append(statement)

    def usage_inserts(self) -> list[str]:
        return [
            s
            for s in self.statements
            if s.lstrip().upper().startswith("INSERT INTO AI_API_USAGE")
        ]

    def other_than_usage_inserts(self) -> list[str]:
        return [
            s
            for s in self.statements
            if not s.lstrip().upper().startswith("INSERT INTO AI_API_USAGE")
        ]


@pytest.fixture
def sql() -> Generator[SQLCounter, None, None]:
    counter = SQLCounter()
    event.listen(engine, "before_cursor_execute", counter)
    try:
        yield counter
    finally:
        event.remove(engine, "before_cursor_execute", counter)


class Windows:
    """加權視窗（扣點）的記憶體版本。"""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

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
        del scope
        current = self.counts.get(key, 0)
        allowed = current + cost <= budget
        if allowed:
            current += cost
            self.counts[key] = current
        return allowed, {
            "limit": budget,
            "current": current,
            "remaining": max(0, budget - current),
            "reset_at": get_datetime_utc(),
            "window_seconds": window_seconds,
        }

    async def peek(self, _redis: object, *, key: str, window_seconds: int) -> int:
        del window_seconds
        return self.counts.get(key, 0)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    fake_client = _fake_upstream_client(captured)()
    windows = Windows()

    async def get_redis() -> object:
        return object()

    async def catalogue() -> set[str]:
        return {"node-model-a", "fable-a", "gemma"}

    monkeypatch.setattr(relay_service, "_get_relay_http_client", lambda: fake_client)
    monkeypatch.setattr(relay_service, "public_models", catalogue)
    monkeypatch.setattr(ai_api_settings, "ai_api_base_url", "http://litellm.test:4000")
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")
    monkeypatch.setattr(ai_proxy, "get_redis", get_redis)
    monkeypatch.setattr(ai_proxy, "check_weighted_rate_limit_by_key", windows.check)
    monkeypatch.setattr(ai_proxy, "peek_weighted_rate_limit_by_key", windows.peek)
    return captured


@pytest.fixture
def model_limits(db: Session) -> Generator[None, None, None]:
    db.exec(delete(AIModelLimit))  # type: ignore[call-overload]
    db.add(AIModelLimit(model="fable-a", user_rpm=2))
    db.add(AIModelLimit(model="gemma", user_rpm=0))
    db.commit()
    yield
    db.exec(delete(AIModelLimit))  # type: ignore[call-overload]
    db.commit()


def _chat(client: TestClient, api_key: str, model: str) -> int:
    return client.post(
        CHAT,
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
    ).status_code


def _status(client: TestClient, api_key: str) -> Any:
    return client.get(STATUS, headers={"Authorization": f"Bearer {api_key}"})


# ─── A22：熱路徑不查 DB ───────────────────────────────────────────────────────


def test_hot_path_issues_no_sql_after_the_first_request(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    sql: SQLCounter,
    upstream: dict[str, Any],
    model_limits: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key, credential_id, _headers = _issue_ai_api_key(
        client=client, db=db, superuser_token_headers=superuser_token_headers
    )
    credential = db.get(AIAPICredential, credential_id)
    assert credential is not None
    user_id = credential.user_id
    assert _chat(client, api_key, "node-model-a") == 200  # 載入認證與設定快取
    sql.statements.clear()

    statuses = [_chat(client, api_key, "fable-a") for _ in range(3)]
    statuses += [_chat(client, api_key, "gemma") for _ in range(3)]
    releases = [relay_service.in_progress.acquire(str(user_id), 3) for _ in range(3)]
    statuses += [_chat(client, api_key, "node-model-a") for _ in range(2)]
    for release in releases:
        release()
    with monkeypatch.context() as patch:  # 整體同時進行上限已滿 → 排隊 503
        overloaded = relay_service.AdmissionQueue(max_in_progress=0)
        patch.setattr(relay_service, "_get_admission_queue", lambda: overloaded)
        statuses.append(_chat(client, api_key, "node-model-a"))
    statuses += [_chat(client, api_key, "node-model-a") for _ in range(41)]

    assert len(statuses) == 50
    # 學生 20 點：fable-a（N=2）每次 10 點；gemma 下線不扣點；
    # 同時進行數滿與排隊 503 的請求已扣點（各 1 點）
    assert statuses[:8] == [200, 429, 429, 403, 403, 403, 429, 429]
    assert statuses[8] == 503
    assert statuses[9:15] == [200] * 6  # 1 + 10 + 2 + 1 + 6 = 20 點
    assert set(statuses[15:]) == {429}
    upstream_calls = len(upstream["chat_requests"]) - 1
    assert upstream_calls == 7
    # 入帳：送到上游的各 1 筆，排隊被拒的那筆在 1 秒內以批次寫入
    deadline = time.monotonic() + 5
    while len(sql.usage_inserts()) < upstream_calls + 1:
        assert time.monotonic() < deadline, sql.usage_inserts()
        time.sleep(0.05)
    assert len(sql.usage_inserts()) == upstream_calls + 1
    assert sql.other_than_usage_inserts() == []

    for _ in range(10):
        assert _status(client, api_key).status_code == 200
    assert sql.other_than_usage_inserts() == []


# ─── A23：同時未命中只查一次 ──────────────────────────────────────────────────


def _identity(index: int = 0) -> tuple[AIAPIUserSnapshot, AIAPICredentialSnapshot]:
    user_id = uuid.uuid5(uuid.NAMESPACE_OID, str(index))
    return (
        AIAPIUserSnapshot(
            id=user_id,
            email=f"{index}@example.com",
            role=UserRole.student,
            is_active=True,
            ai_rpm_override=None,
            ai_max_in_progress_override=None,
        ),
        AIAPICredentialSnapshot(
            id=uuid.uuid4(), user_id=user_id, request_id=uuid.uuid4(), expires_at=None
        ),
    )


async def test_concurrent_misses_load_once_per_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def authenticate(authorization: str) -> Any:
        calls.append(authorization)
        index = int(authorization.rsplit("-", 1)[1])
        return "invalid_or_revoked" if index < 0 else _identity(index)

    monkeypatch.setattr(ai_api_key, "_authenticate", authenticate)

    same = await asyncio.gather(
        *(ai_api_key.authenticate_ai_api_key("Bearer ccai_k-1") for _ in range(100))
    )
    assert len(calls) == 1 and len({id(item) for item in same}) == 1

    calls.clear()
    await asyncio.gather(
        *(
            ai_api_key.authenticate_ai_api_key(f"Bearer ccai_k-{index}")
            for index in range(100, 140)
            for _ in range(3)
        )
    )
    assert len(calls) == 40


async def test_wrong_key_is_cached_for_ten_seconds() -> None:
    now = [0.0]
    cache = AIAuthCache(clock=lambda: now[0])
    loads = 0

    async def load() -> str:
        nonlocal loads
        loads += 1
        return "invalid_or_revoked"

    for step in range(20):
        now[0] = step * 0.45
        assert await cache.get("ccai_wrong", load) == "invalid_or_revoked"
    assert loads == 1
    now[0] = 10.0
    await cache.get("ccai_wrong", load)
    assert loads == 2


async def test_other_rejections_are_not_cached() -> None:
    cache = AIAuthCache()
    loads = 0

    async def load() -> str:
        nonlocal loads
        loads += 1
        return "user_inactive"

    await cache.get("ccai_k", load)
    await cache.get("ccai_k", load)
    assert loads == 2


async def test_cancelled_only_waiter_cancels_the_load() -> None:
    cache = AIAuthCache()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def load() -> Any:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return _identity()

    waiter = asyncio.create_task(cache.get("ccai_k", load))
    await started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.wait_for(cancelled.wait(), 1)
    assert len(cache) == 0


async def test_lru_keeps_at_most_max_entries() -> None:
    cache = AIAuthCache(max_entries=3)
    for index in range(5):

        async def load(index: int = index) -> Any:
            return _identity(index)

        await cache.get(f"ccai_{index}", load)
    assert len(cache) == 3
    assert set(cache._by_user) == {_identity(i)[0].id for i in (2, 3, 4)}


# ─── A24：失效 ────────────────────────────────────────────────────────────────


def test_cache_keys_are_sha256_and_hold_no_plaintext(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    upstream: dict[str, Any],
) -> None:
    api_key, _credential_id, _headers = _issue_ai_api_key(
        client=client, db=db, superuser_token_headers=superuser_token_headers
    )
    assert _status(client, api_key).status_code == 200
    keys = ai_auth_cache.keys()
    assert len(keys) == 1 and re.fullmatch(r"[0-9a-f]{64}", keys[0])
    assert api_key not in repr(ai_auth_cache._entries)


def test_revoked_and_rotated_keys_fail_immediately(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    upstream: dict[str, Any],
) -> None:
    api_key, credential_id, headers = _issue_ai_api_key(
        client=client, db=db, superuser_token_headers=superuser_token_headers
    )
    assert _status(client, api_key).status_code == 200
    rotated = client.post(
        f"{settings.API_V1_STR}/ai-api/credentials/{credential_id}/rotate",
        headers=headers,
    )
    assert rotated.status_code == 200
    new_key = rotated.json()["api_key"]
    assert _status(client, api_key).status_code == 401
    assert _status(client, new_key).status_code == 200

    deleted = client.delete(
        f"{settings.API_V1_STR}/ai-api/credentials/{rotated.json()['id']}",
        headers=headers,
    )
    assert deleted.status_code == 200
    assert _status(client, new_key).status_code == 401


def test_user_changes_apply_on_the_next_request(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    upstream: dict[str, Any],
) -> None:
    api_key, credential_id, _headers = _issue_ai_api_key(
        client=client, db=db, superuser_token_headers=superuser_token_headers
    )
    credential = db.get(AIAPICredential, credential_id)
    assert credential is not None
    user_url = f"{settings.API_V1_STR}/users/{credential.user_id}"
    assert _status(client, api_key).json()["limit_per_minute"] == 20

    def patch(body: dict[str, Any]) -> None:
        response = client.patch(user_url, headers=superuser_token_headers, json=body)
        assert response.status_code == 200, response.text

    patch({"ai_rpm_override": 120})
    assert _status(client, api_key).json()["limit_per_minute"] == 120
    patch({"ai_rpm_override": None, "role": "teacher"})
    body = _status(client, api_key).json()
    assert (body["limit_per_minute"], body["source"]) == (50, "role_default")
    patch({"ai_max_in_progress_override": 10})
    assert _status(client, api_key).json()["max_in_progress"] == 10
    patch({"ai_rpm_override": 0, "ai_max_in_progress_override": 0})
    body = _status(client, api_key).json()
    assert (body["limit_per_minute"], body["max_in_progress"]) == (None, None)
    patch({"ai_rpm_override": None, "ai_max_in_progress_override": None})
    patch({"is_active": False})
    assert _status(client, api_key).status_code == 401
    patch({"is_active": True})
    assert _status(client, api_key).status_code == 200


def test_expiry_is_checked_from_the_snapshot_without_sql(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    sql: SQLCounter,
    upstream: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key, credential_id, _headers = _issue_ai_api_key(
        client=client, db=db, superuser_token_headers=superuser_token_headers
    )
    assert _status(client, api_key).status_code == 200
    credential = db.get(AIAPICredential, credential_id)
    assert credential is not None and credential.expires_at is not None
    expired_at = credential.expires_at + timedelta(seconds=1)
    monkeypatch.setattr(auth_cache, "get_datetime_utc", lambda: expired_at)
    sql.statements.clear()

    response = _status(client, api_key)
    assert response.status_code == 401
    assert sql.statements == []
