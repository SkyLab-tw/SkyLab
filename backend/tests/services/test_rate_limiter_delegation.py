"""限流兩個入口共用同一套滑動視窗實作（不需要真的 Redis）。"""

from __future__ import annotations

import pytest

from app.exceptions import AppError
from app.infrastructure.redis import rate_limiter


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


class _FakeRedis:
    """只模擬滑動視窗 Lua 腳本會用到的行為：每個 key 一個計數。"""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.eval_calls: list[tuple[str, int, int]] = []

    async def eval(self, _script: str, _numkeys: int, key: str, *argv):
        if "ZADD" not in _script:
            return self.counts.get(key, 0)
        limit = int(argv[2])
        self.eval_calls.append((key, limit, int(argv[3])))
        current = self.counts.get(key, 0)
        if current >= limit:
            return [0, current]
        self.counts[key] = current + 1
        return [1, current + 1]

    async def zremrangebyscore(self, key: str, *_args) -> int:
        return 0

    async def zcard(self, key: str) -> int:
        return self.counts.get(key, 0)


async def _check(redis, key: str, limit: int = 20):
    """AI API 帳號／模型額度在 ai_proxy 路由的呼叫方式。"""
    return await rate_limiter.check_rate_limit_by_key(
        redis,
        key=key,
        limit=limit,
        window_seconds=60,
        scope=rate_limiter.AI_PROXY_SCOPE,
    )


def test_ai_quota_keys_are_per_account_and_model() -> None:
    assert rate_limiter.ai_account_rate_limit_key("u1") == "ai-quota:user:u1"
    assert (
        rate_limiter.ai_model_rate_limit_key("u1", " Fable-A ")
        == "ai-quota:user:u1:model:fable-a"
    )


async def test_ai_account_limit_uses_generic_key_limiter() -> None:
    redis = _FakeRedis()

    allowed, info = await _check(
        redis, rate_limiter.ai_account_rate_limit_key("user-1"), limit=2
    )

    assert allowed is True
    assert info["current"] == 1
    assert info["remaining"] == 1
    assert redis.eval_calls == [("rate_limit:ai-quota:user:user-1", 2, 120)]


async def test_ai_account_limit_blocks_and_peek_does_not_consume() -> None:
    redis = _FakeRedis()
    key = rate_limiter.ai_account_rate_limit_key("user-2")
    for _ in range(2):
        await _check(redis, key, limit=2)

    allowed, info = await _check(redis, key, limit=2)
    assert allowed is False
    assert info["remaining"] == 0

    peeked = await rate_limiter.peek_rate_limit_by_key(
        redis, key=key, window_seconds=60
    )
    assert peeked == 2
    assert redis.counts["rate_limit:ai-quota:user:user-2"] == 2


async def test_ai_account_and_model_buckets_are_independent() -> None:
    redis = _FakeRedis()
    account_a = rate_limiter.ai_account_rate_limit_key("user-a")
    for _ in range(2):
        await _check(redis, account_a, limit=2)

    blocked_a, _ = await _check(redis, account_a, limit=2)
    allowed_b, info_b = await _check(
        redis, rate_limiter.ai_account_rate_limit_key("user-b"), limit=2
    )
    allowed_model, _ = await _check(
        redis, rate_limiter.ai_model_rate_limit_key("user-a", "fable-a"), limit=2
    )

    assert blocked_a is False
    assert allowed_b is True
    assert info_b["current"] == 1
    assert allowed_model is True


async def test_peek_returns_none_without_redis() -> None:
    assert (
        await rate_limiter.peek_rate_limit_by_key(None, key="user:x", window_seconds=60)
        is None
    )


async def test_ai_quota_fails_closed_without_redis_outside_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: True)

    with pytest.raises(AppError) as excinfo:
        await _check(None, rate_limiter.ai_account_rate_limit_key("user-3"))
    assert excinfo.value.status_code == 503


async def test_ai_quota_fails_open_without_redis_in_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: False)

    allowed, info = await _check(None, rate_limiter.ai_account_rate_limit_key("user-4"))

    assert allowed is True
    assert info["disabled"] is True


async def _weighted(redis):
    return await rate_limiter.check_weighted_rate_limit_by_key(
        redis,
        key=rate_limiter.ai_points_rate_limit_key("user-5"),
        budget=20_000,
        cost=1000,
        window_seconds=60,
        scope=rate_limiter.AI_PROXY_SCOPE,
    )


def test_ai_points_key_is_separate_from_count_key() -> None:
    assert rate_limiter.ai_points_rate_limit_key("u1") == "ai-quota:pts:u1"


async def test_weighted_limit_fails_closed_without_redis_outside_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: True)

    with pytest.raises(AppError) as excinfo:
        await _weighted(None)
    assert excinfo.value.status_code == 503


async def test_weighted_limit_fails_closed_when_redis_breaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Broken:
        async def eval(self, *_args):
            raise ConnectionError("down")

    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: True)
    with pytest.raises(AppError) as excinfo:
        await _weighted(_Broken())
    assert excinfo.value.status_code == 503
    assert (
        await rate_limiter.peek_weighted_rate_limit_by_key(
            _Broken(), key="ai-quota:pts:x", window_seconds=60
        )
        is None
    )


async def test_weighted_limit_fails_open_without_redis_in_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: False)

    allowed, info = await _weighted(None)

    assert allowed is True
    assert info["disabled"] is True
    assert info["limit"] == 20_000
