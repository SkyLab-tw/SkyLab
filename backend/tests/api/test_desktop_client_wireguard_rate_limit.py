"""桌面端 WireGuard 連線與續租的每位使用者節流。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.deps import rate_limit as rate_limit_deps
from app.api.routes import desktop_client as routes


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


async def _exercise_limit(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dependency,
    scope: str,
    limit: int,
) -> None:
    calls: list[tuple[str, int, int]] = []
    counts: dict[str, int] = {}

    async def check(
        _redis: Any, *, key: str, limit: int, window_seconds: int, scope: str = ""
    ):
        calls.append((key, limit, window_seconds))
        current = counts.get(key, 0)
        if current >= limit:
            return False, {"current": current, "window_seconds": window_seconds}
        counts[key] = current + 1
        return True, {"current": current + 1, "window_seconds": window_seconds}

    async def get_redis() -> object:
        return object()

    monkeypatch.setattr(rate_limit_deps, "get_redis", get_redis)
    monkeypatch.setattr(rate_limit_deps, "check_rate_limit_by_key", check)

    first = SimpleNamespace(id=uuid.uuid4())
    second = SimpleNamespace(id=uuid.uuid4())

    for _ in range(limit):
        await dependency(current_user=first)
    with pytest.raises(HTTPException) as caught:
        await dependency(current_user=first)
    assert caught.value.status_code == 429
    # 另一位使用者不受前一位使用者的額度影響
    await dependency(current_user=second)

    assert {key for key, _limit, _window in calls} == {
        f"user:{scope}:{first.id}",
        f"user:{scope}:{second.id}",
    }
    assert {(limit_, window) for _key, limit_, window in calls} == {(limit, 60)}


async def test_wireguard_connect_rate_limit_is_per_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _exercise_limit(
        monkeypatch,
        dependency=routes._WIREGUARD_CONNECT_RATE_LIMIT.dependency,
        scope="wireguard-connect",
        limit=20,
    )


async def test_wireguard_refresh_rate_limit_is_per_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _exercise_limit(
        monkeypatch,
        dependency=routes._WIREGUARD_REFRESH_RATE_LIMIT.dependency,
        scope="wireguard-refresh",
        limit=20,
    )


def test_wireguard_routes_carry_the_rate_limit_dependencies() -> None:
    by_path = {
        route.path: route
        for route in routes.router.routes
        if getattr(route, "path", None) is not None
    }
    connect_calls = [
        dependency.call
        for dependency in by_path[
            "/desktop-client/wireguard/connect"
        ].dependant.dependencies
    ]
    refresh_calls = [
        dependency.call
        for dependency in by_path[
            "/desktop-client/wireguard/refresh"
        ].dependant.dependencies
    ]
    assert routes._WIREGUARD_CONNECT_RATE_LIMIT.dependency in connect_calls
    assert routes._WIREGUARD_REFRESH_RATE_LIMIT.dependency in refresh_calls
