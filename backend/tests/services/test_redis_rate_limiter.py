"""
Redis Rate Limiter 測試
"""

import asyncio
import os
import uuid
from urllib.parse import urlparse, urlunparse

import pytest

redis_asyncio = pytest.importorskip("redis.asyncio")
Redis = redis_asyncio.Redis

from app.infrastructure.redis.rate_limiter import (
    AI_PROXY_SCOPE,
    ai_points_rate_limit_key,
    check_rate_limit_by_key,
    check_weighted_rate_limit_by_key,
    peek_weighted_rate_limit_by_key,
)


async def check_account_window(redis, user_id, limit=20, window_seconds=60):
    """通用滑動視窗；key 沿用舊版 AI 帳號次數視窗的格式（ai-quota:user:{id}）。"""
    return await check_rate_limit_by_key(
        redis,
        key=f"ai-quota:user:{user_id}",
        limit=limit,
        window_seconds=window_seconds,
        scope=AI_PROXY_SCOPE,
    )


# 測試專用的 Redis db：永遠不用應用程式的 db 0，免得清測試數據時
# 順手清掉 arq 佇列、撤銷名單等正式資料。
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


async def _delete_own_keys(redis: Redis, run_id: str) -> None:
    """只刪帶著本次測試專屬標記的 key，不碰其他測試或正式資料。"""
    keys = [key async for key in redis.scan_iter(match=f"rate_limit:*:*{run_id}*")]
    if keys:
        await redis.delete(*keys)


@pytest.fixture
async def redis_client():
    """創建 Redis 測試客戶端；每支測試用專屬標記隔離 key，結束只清自己的。"""
    run_id = uuid.uuid4().hex
    redis = Redis.from_url(_test_redis_url(), decode_responses=True)
    redis.test_run_id = run_id  # type: ignore[attr-defined]
    try:
        yield redis
    finally:
        try:
            await _delete_own_keys(redis, run_id)
        finally:
            await redis.aclose()


@pytest.mark.asyncio
async def test_rate_limit_blocks_over_limit(redis_client: Redis):
    """測試：超過限制應該拒絕"""
    user_id = f"test-user-2-{redis_client.test_run_id}"

    # 發送 20 個請求
    for i in range(20):
        allowed, info = await check_account_window(
            redis_client, user_id, limit=20, window_seconds=60
        )
        assert allowed is True
        assert info["current"] == i + 1

    # 第 21 個應該被拒絕
    allowed, info = await check_account_window(
        redis_client, user_id, limit=20, window_seconds=60
    )
    assert allowed is False
    assert info["remaining"] == 0
    assert info["current"] == 20


# ─── 加權滑動視窗（AI API 扣點） ───────────────────────────────────────────────


async def consume_points(redis, user_id, cost, budget=20_000, window_seconds=60):
    return await check_weighted_rate_limit_by_key(
        redis,
        key=ai_points_rate_limit_key(user_id),
        budget=budget,
        cost=cost,
        window_seconds=window_seconds,
        scope=AI_PROXY_SCOPE,
    )


async def peek_points(redis, user_id, window_seconds=60):
    return await peek_weighted_rate_limit_by_key(
        redis, key=ai_points_rate_limit_key(user_id), window_seconds=window_seconds
    )


@pytest.mark.asyncio
async def test_weighted_window_sums_costs_and_blocks_over_budget(redis_client: Redis):
    user_id = f"weighted-1-{redis_client.test_run_id}"
    for cost, total in ((2000, 2000), (6666, 8666), (1000, 9666)):
        allowed, info = await consume_points(redis_client, user_id, cost, budget=10_000)
        assert allowed is True
        assert info["current"] == total
        assert info["remaining"] == 10_000 - total
        assert info["limit"] == 10_000

    allowed, info = await consume_points(redis_client, user_id, 1000, budget=10_000)
    assert allowed is False
    assert info["current"] == 9666
    # 被拒絕的請求不扣點；剛好用完的仍可放行
    allowed, info = await consume_points(redis_client, user_id, 334, budget=10_000)
    assert allowed is True
    assert info["current"] == 10_000


@pytest.mark.asyncio
async def test_weighted_window_concurrent_requests_never_overspend(redis_client: Redis):
    results = await asyncio.gather(
        *(
            consume_points(
                redis_client,
                f"weighted-burst-{redis_client.test_run_id}",
                1000,
                budget=10_000,
            )
            for _ in range(20)
        )
    )
    assert sum(allowed for allowed, _ in results) == 10
    assert (
        await peek_points(redis_client, f"weighted-burst-{redis_client.test_run_id}")
        == 10_000
    )
