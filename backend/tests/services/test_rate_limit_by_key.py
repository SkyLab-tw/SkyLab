"""Tests for the generic key-based rate limiter (used by IP-scoped limits)."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

import pytest

redis_asyncio = pytest.importorskip("redis.asyncio")
Redis = redis_asyncio.Redis

from app.exceptions import AppError
from app.infrastructure.redis import rate_limiter
from app.infrastructure.redis.rate_limiter import (
    FAIL_CLOSED_SCOPES,
    check_rate_limit_by_key,
)


def _redis_test_url() -> str:
    """測試用的 Redis 位址：優先用專用的 ``REDIS_TEST_URL``，沒設才用應用程式設定。

    測試一律用隨機前綴的 key、只刪自己的 key，絕不 flushdb：應用程式設定的
    Redis 可能就是開發或部署中的那台，db 0 同時放 arq 佇列、JWT 撤銷名單與
    限流計數，整庫清空會讓排隊中的任務與撤銷紀錄一起消失。
    """
    dedicated = os.environ.get("REDIS_TEST_URL")
    if dedicated:
        return dedicated
    from app.features.ai.config import settings

    return settings.redis_url


@dataclass
class _RedisTest:
    client: Redis
    prefix: str


@pytest.fixture
async def redis_client():
    client = Redis.from_url(_redis_test_url(), decode_responses=True)
    prefix = f"skylab-test:{uuid.uuid4().hex}"
    try:
        yield _RedisTest(client=client, prefix=prefix)
    finally:
        try:
            # check_rate_limit_by_key 會在 key 前加 rate_limit:；只清自己這次
            # 的前綴，平行 worker 與開發中的佇列都不受影響
            async for key in client.scan_iter(match=f"rate_limit:{prefix}:*"):
                await client.delete(key)
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_blocks_over_limit(redis_client: _RedisTest) -> None:
    for _ in range(5):
        await check_rate_limit_by_key(
            redis_client.client,
            key=f"{redis_client.prefix}:block",
            limit=5,
            window_seconds=60,
        )
    allowed, info = await check_rate_limit_by_key(
        redis_client.client,
        key=f"{redis_client.prefix}:block",
        limit=5,
        window_seconds=60,
    )
    assert allowed is False
    assert info["remaining"] == 0


@pytest.mark.asyncio
async def test_redis_disabled_fails_open() -> None:
    allowed, info = await check_rate_limit_by_key(
        None, key="anything", limit=1, window_seconds=10
    )
    assert allowed is True
    assert info.get("disabled") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    ["signup", "ai-api-request", "ai-api-rotate", "password-change", "totp-disable"],
)
async def test_control_plane_scopes_fail_closed_without_redis(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: True)
    assert scope in FAIL_CLOSED_SCOPES
    with pytest.raises(AppError) as exc_info:
        await check_rate_limit_by_key(
            None,
            key=f"test:{scope}",
            limit=1,
            window_seconds=60,
            scope=scope,
        )
    assert exc_info.value.status_code == 503
