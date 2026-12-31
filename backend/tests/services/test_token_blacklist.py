"""Tests for the Redis-backed JWT revocation blacklist.

Uses a real Redis client (skipped if unavailable) to verify that
revoke→check round-trips behave correctly and that TTL is honoured.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse

import pytest

redis_asyncio = pytest.importorskip("redis.asyncio")
Redis = redis_asyncio.Redis

from app.infrastructure.redis import token_blacklist
from app.infrastructure.redis.token_blacklist import is_jti_revoked, revoke_jti

# 測試專用的 Redis db：不用應用程式的 db 0，免得清測試數據時順手清掉
# 正式的撤銷名單與佇列。
_TEST_REDIS_DB = 15


def _test_redis_url(url: str | None = None) -> str:
    """測試連線位址：明確指定 REDIS_TEST_URL 時照用，
    否則把應用程式的 REDIS_URL 改到測試專用的 db。"""
    explicit = os.getenv("REDIS_TEST_URL", "").strip()
    if explicit:
        return explicit
    if url is None:
        from app.features.ai.config import settings

        url = settings.redis_url
    return urlunparse(urlparse(url)._replace(path=f"/{_TEST_REDIS_DB}"))


@dataclass
class _RedisTest:
    client: Redis
    prefix: str


def _redis_test_required() -> bool:
    """CI 可用這個開關要求測試 Redis 必須連得上，連不上要失敗而不是略過。"""
    return os.getenv("REDIS_TEST_REQUIRED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def _redis_available(client: Redis) -> bool:
    """先 ping 測試 Redis：連不上就關掉連線並回 False，交給呼叫端決定略過或失敗。

    沒有這一步，連不上時測試會在第一次操作（或 teardown 清 key）拋
    ConnectionError 變成 ERROR，而不是依檔案說明被略過。
    """
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        return False
    return True


@pytest.fixture
async def redis_client():
    """每支測試用專屬前綴的 jti，結束只清自己的 key，不整庫清空。"""
    client = Redis.from_url(
        _test_redis_url(),
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    if not await _redis_available(client):
        if _redis_test_required():
            pytest.fail("Redis is required for token blacklist tests but unreachable")
        pytest.skip("Redis unavailable for token blacklist tests")
    prefix = f"skylab-test:{uuid.uuid4().hex}"
    try:
        yield _RedisTest(client=client, prefix=prefix)
    finally:
        try:
            for pattern in (
                f"revoked_jti:{prefix}:*",
                f"refresh_used:{prefix}:*",
            ):
                async for key in client.scan_iter(match=pattern):
                    await client.delete(key)
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_revoke_then_check_returns_true(redis_client: _RedisTest) -> None:
    jti = f"{redis_client.prefix}:abc123"
    exp = int(time.time()) + 60
    ok = await revoke_jti(redis_client.client, jti, exp)
    assert ok is True
    assert await is_jti_revoked(redis_client.client, jti) is True


@pytest.mark.asyncio
async def test_check_unrevoked_returns_false(redis_client: _RedisTest) -> None:
    assert (
        await is_jti_revoked(redis_client.client, f"{redis_client.prefix}:never-seen")
        is False
    )


@pytest.mark.asyncio
async def test_revoke_with_past_exp_is_noop(redis_client: _RedisTest) -> None:
    jti = f"{redis_client.prefix}:expired"
    past = int(time.time()) - 10
    ok = await revoke_jti(redis_client.client, jti, past)
    assert ok is False
    assert await is_jti_revoked(redis_client.client, jti) is False


@pytest.mark.asyncio
async def test_revoke_with_none_redis_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Redis is disabled in local, revocation is a no-op and check returns False."""
    # 固定成 local 的行為：非 local 時 is_jti_revoked(None) 會丟
    # RevocationUnavailableError，而不是回 False。
    monkeypatch.setattr(token_blacklist, "redis_failures_are_fatal", lambda: False)
    assert await revoke_jti(None, "x", int(time.time()) + 60) is False
    assert await is_jti_revoked(None, "x") is False


@pytest.mark.asyncio
async def test_is_jti_revoked_with_none_redis_fails_closed_when_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 local 沒有 Redis 時查不到撤銷狀態，要丟 503 而不是當成未撤銷放行。"""
    monkeypatch.setattr(token_blacklist, "redis_failures_are_fatal", lambda: True)
    assert await revoke_jti(None, "x", int(time.time()) + 60) is False
    with pytest.raises(token_blacklist.RevocationUnavailableError):
        await is_jti_revoked(None, "x")


@pytest.mark.asyncio
async def test_ttl_aligned_to_token_expiry(redis_client: _RedisTest) -> None:
    jti = f"{redis_client.prefix}:ttl-check"
    exp = int(time.time()) + 30
    await revoke_jti(redis_client.client, jti, exp)
    ttl = await redis_client.client.ttl(f"revoked_jti:{jti}")
    assert 1 <= ttl <= 30


def test_test_redis_url_uses_a_dedicated_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """測試連線不碰應用程式的 db 0；明確指定測試位址時照用。"""
    monkeypatch.delenv("REDIS_TEST_URL", raising=False)
    assert _test_redis_url("redis://localhost:6379/0") == "redis://localhost:6379/15"
    monkeypatch.setenv("REDIS_TEST_URL", "redis://test-redis:6379/3")
    assert _test_redis_url("redis://localhost:6379/0") == "redis://test-redis:6379/3"


class _FakeRedis:
    def __init__(self, *, reachable: bool) -> None:
        self.reachable = reachable
        self.closed = False

    async def ping(self) -> bool:
        if not self.reachable:
            raise ConnectionError("unreachable")
        return True

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_redis_available_reports_unreachable_client() -> None:
    client = _FakeRedis(reachable=False)
    assert await _redis_available(client) is False
    assert client.closed is True


@pytest.mark.asyncio
async def test_redis_available_reports_reachable_client() -> None:
    client = _FakeRedis(reachable=True)
    assert await _redis_available(client) is True
    assert client.closed is False
