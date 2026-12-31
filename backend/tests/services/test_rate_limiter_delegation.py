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
        self.weighted_totals: dict[str, int] = {}
        self.eval_calls: list[tuple[str, int, int]] = []

    async def eval(self, _script: str, _numkeys: int, key: str, *argv):
        if "sum_key" in _script:
            # 加權視窗：argv 是 (sum_key, now_ms, window_start_ms, budget,
            # cost, ttl, member)；cost 為 0 的呼叫是 peek，不扣點也不改變總和。
            budget = int(argv[3])
            cost = int(argv[4])
            total = self.weighted_totals.get(key, 0)
            if cost == 0 or total + cost > budget:
                return [0, total]
            self.weighted_totals[key] = total + cost
            return [1, total + cost]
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


async def _check(
    redis, key: str, limit: int = 20, scope: str = rate_limiter.AI_PROXY_SCOPE
):
    """通用滑動視窗：以任意 key 呼叫，``scope`` 只決定 Redis 不可用時的政策。"""
    return await rate_limiter.check_rate_limit_by_key(
        redis,
        key=key,
        limit=limit,
        window_seconds=60,
        scope=scope,
    )


async def test_sliding_window_uses_generic_key_limiter() -> None:
    redis = _FakeRedis()

    allowed, info = await _check(
        redis, "ip:login:203.0.113.10", limit=2, scope="login"
    )

    assert allowed is True
    assert info["current"] == 1
    assert info["remaining"] == 1
    assert redis.eval_calls == [("rate_limit:ip:login:203.0.113.10", 2, 120)]


async def test_sliding_window_blocks_and_peek_does_not_consume() -> None:
    redis = _FakeRedis()
    key = "ip:login:203.0.113.11"
    for _ in range(2):
        await _check(redis, key, limit=2, scope="login")

    allowed, info = await _check(redis, key, limit=2, scope="login")
    assert allowed is False
    assert info["remaining"] == 0

    peeked = await rate_limiter.peek_rate_limit_by_key(
        redis, key=key, window_seconds=60
    )
    assert peeked == 2
    assert redis.counts["rate_limit:ip:login:203.0.113.11"] == 2


async def test_sliding_window_buckets_are_independent_by_key() -> None:
    redis = _FakeRedis()
    key_a = "ip:login:203.0.113.20"
    for _ in range(2):
        await _check(redis, key_a, limit=2, scope="login")

    blocked_a, _ = await _check(redis, key_a, limit=2, scope="login")
    allowed_b, info_b = await _check(
        redis, "ip:login:203.0.113.21", limit=2, scope="login"
    )

    assert blocked_a is False
    assert allowed_b is True
    assert info_b["current"] == 1


async def test_peek_returns_none_without_redis() -> None:
    assert (
        await rate_limiter.peek_rate_limit_by_key(None, key="user:x", window_seconds=60)
        is None
    )


async def test_sliding_window_fails_closed_without_redis_outside_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: True)

    with pytest.raises(AppError) as excinfo:
        await _check(None, "ip:login:203.0.113.30", scope="login")
    assert excinfo.value.status_code == 503


async def test_sliding_window_fails_open_without_redis_in_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limiter, "redis_failures_are_fatal", lambda: False)

    allowed, info = await _check(None, "ip:login:203.0.113.31", scope="login")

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


async def _consume_points(redis, user_id: str, *, cost: int, budget: int = 2000):
    return await rate_limiter.check_weighted_rate_limit_by_key(
        redis,
        key=rate_limiter.ai_points_rate_limit_key(user_id),
        budget=budget,
        cost=cost,
        window_seconds=60,
        scope=rate_limiter.AI_PROXY_SCOPE,
    )


async def test_ai_points_window_is_shared_per_account_and_independent_between_accounts() -> None:
    """同一帳號不分模型共用一個扣點視窗，不同帳號互不影響。

    扣點視窗的 key 只由帳號決定：同一帳號連續扣兩次（不論呼叫端代表哪個
    模型）會累加到同一視窗、用完後被擋；另一帳號仍有完整的額度。
    """
    redis = _FakeRedis()

    allowed, info = await _consume_points(redis, "user-a", cost=1000)
    assert allowed is True
    assert info["current"] == 1000
    assert info["remaining"] == 1000

    allowed, info = await _consume_points(redis, "user-a", cost=1000)
    assert allowed is True
    assert info["current"] == 2000
    assert info["remaining"] == 0

    assert (
        await rate_limiter.peek_weighted_rate_limit_by_key(
            redis,
            key=rate_limiter.ai_points_rate_limit_key("user-a"),
            window_seconds=60,
        )
        == 2000
    )
    allowed, info = await _consume_points(redis, "user-a", cost=1)
    assert allowed is False
    assert info["current"] == 2000

    allowed, info = await _consume_points(redis, "user-b", cost=1000)
    assert allowed is True
    assert info["current"] == 1000
    assert info["remaining"] == 1000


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
