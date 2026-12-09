from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

try:
    from redis.asyncio import Redis
except ModuleNotFoundError:  # pragma: no cover - depends on local env
    Redis = Any  # type: ignore[assignment]

from app.core.i18n import t
from app.exceptions import AppError
from app.infrastructure.redis.client import redis_failures_are_fatal

logger = logging.getLogger(__name__)

# 這些 scope 沒有第二道防線：Redis 不見了就等於暴力破解與配額完全不設防，
# 所以非 local 環境寧可整條路徑回 503，也不放行。
# 其餘 scope（一般操作節流）照舊 fail-open，只留 log。
FAIL_CLOSED_SCOPES = frozenset(
    {
        "ai-proxy",
        "ai-proxy-models",
        "ai-api-request",
        "ai-api-rotate",
        "login",
        "login-ldap",
        "pwd-recovery",
        "pwd-reset",
        "signup",
    }
)

AI_PROXY_SCOPE = "ai-proxy"
_KEY_PREFIX = "rate_limit:"

# 滑動視窗：ZSET 以毫秒時間戳為 score，先淘汰視窗外成員再計數；
# 整段在 Lua 內原子執行，避免「讀到 limit-1 後兩個請求同時寫入」。
_SLIDING_WINDOW_SCRIPT = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_start_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local member = ARGV[5]

redis.call('ZREMRANGEBYSCORE', key, '-inf', window_start_ms)
local current = redis.call('ZCARD', key)

if current >= limit then
    return {0, current}
end

redis.call('ZADD', key, now_ms, member)
redis.call('EXPIRE', key, ttl)

return {1, current + 1}
"""

_PEEK_WINDOW_SCRIPT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
return redis.call('ZCARD', KEYS[1])
"""


# 加權滑動視窗（AI API 扣點）：ZSET 成員為 ``{cost}:{now_ms}:{uuid}``、score 為毫秒時間戳，
# 另存總和 ``{key}:sum``。過期成員從字串解析 cost 逐筆扣掉，只處理過期的，不必每次掃整個視窗；
# 總和遺失（例如被淘汰）時以視窗內成員重算。peek（cost=0）也會清過期並寫回總和，
# 否則被它移除的成員不會再從總和扣掉。
_WEIGHTED_WINDOW_SCRIPT = """
local key = KEYS[1]
local sum_key = KEYS[2]
local now_ms = tonumber(ARGV[1])
local window_start_ms = tonumber(ARGV[2])
local budget = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])
local member = ARGV[6]

local function cost_of(m)
    return tonumber(string.match(m, '^(%d+):')) or 0
end

local raw = redis.call('GET', sum_key)
local total = 0
if raw then
    total = tonumber(raw) or 0
    for _, m in ipairs(redis.call('ZRANGEBYSCORE', key, '-inf', window_start_ms)) do
        total = total - cost_of(m)
    end
end
redis.call('ZREMRANGEBYSCORE', key, '-inf', window_start_ms)
if redis.call('ZCARD', key) == 0 then
    total = 0
elseif not raw then
    for _, m in ipairs(redis.call('ZRANGE', key, 0, -1)) do
        total = total + cost_of(m)
    end
end
if total < 0 then
    total = 0
end

local allowed = 0
if cost > 0 and total + cost <= budget then
    redis.call('ZADD', key, now_ms, member)
    total = total + cost
    allowed = 1
end
if redis.call('EXISTS', key) == 1 then
    redis.call('SET', sum_key, total, 'EX', ttl)
    redis.call('EXPIRE', key, ttl)
else
    redis.call('DEL', sum_key)
end
return {allowed, total}
"""


def ai_points_rate_limit_key(user_id: str) -> str:
    """AI API 帳號扣點視窗：同帳號所有金鑰、所有模型共用，輪替金鑰不重置。

    與舊的次數視窗（``ai_account_rate_limit_key``）分開，滾動部署或回滾時新舊計數互不干擾。
    """
    return f"ai-quota:pts:{user_id}"


def ai_account_rate_limit_key(user_id: str) -> str:
    """AI API 帳號總額度：同帳號所有金鑰共用，輪替金鑰不重置。"""
    return f"ai-quota:user:{user_id}"


def ai_model_rate_limit_key(user_id: str, model: str) -> str:
    """AI API 模型每人上限：每個公開 alias（小寫）各自一個桶。"""
    return f"ai-quota:user:{user_id}:model:{model.strip().lower()}"


def _require_redis_or_fail_closed(scope: str) -> None:
    """Redis 不可用時，依 scope 決定放行或直接擋下。"""
    if not redis_failures_are_fatal():
        logger.debug("Redis is disabled. Rate limiting skipped for scope=%s", scope)
        return
    if scope in FAIL_CLOSED_SCOPES:
        logger.error(
            "Redis unavailable; refusing request on fail-closed scope=%s", scope
        )
        raise AppError(t("rate_limit.backend_unavailable"), 503)
    logger.warning("Redis unavailable; allowing request on fail-open scope=%s", scope)


def _reset_at(now_ms: int, window_seconds: int) -> datetime:
    return datetime.fromtimestamp(
        (now_ms + window_seconds * 1000) / 1000, tz=timezone.utc
    )


def _bypass_info(
    *, limit: int, window_seconds: int, reset_at: datetime, **extra: Any
) -> dict[str, Any]:
    return {
        "limit": limit,
        "current": 0,
        "remaining": limit,
        "reset_at": reset_at,
        "window_seconds": window_seconds,
        **extra,
    }


async def check_rate_limit_by_key(
    redis: Redis | None,
    *,
    key: str,
    limit: int,
    window_seconds: int,
    scope: str = "",
) -> tuple[bool, dict[str, Any]]:
    """Sliding-window rate limit check keyed by an arbitrary string.

    Use this for IP-based limits (e.g. login brute-force protection), per-user
    throttling, or any other scope; ``key`` is namespaced under ``rate_limit:``.

    Redis 不可用時的行為由 ``scope`` 決定：local 一律放行；非 local 只有
    ``FAIL_CLOSED_SCOPES`` 裡的認證類 scope 會拋 503，其餘仍放行並留 log。
    """
    now_ms = int(time.time() * 1000)
    reset_at = _reset_at(now_ms, window_seconds)

    if redis is None:
        _require_redis_or_fail_closed(scope)
        return True, _bypass_info(
            limit=limit,
            window_seconds=window_seconds,
            reset_at=reset_at,
            disabled=True,
        )

    window_start_ms = now_ms - (window_seconds * 1000)
    redis_key = f"{_KEY_PREFIX}{key}"

    try:
        result = await redis.eval(
            _SLIDING_WINDOW_SCRIPT,
            1,
            redis_key,
            now_ms,
            window_start_ms,
            limit,
            window_seconds * 2,
            f"{now_ms}:{uuid.uuid4().hex}",
        )
        allowed_int, current_count = result[0], result[1]
        allowed = allowed_int == 1
        info = {
            "limit": limit,
            "current": current_count,
            "remaining": max(0, limit - current_count),
            "reset_at": reset_at,
            "window_seconds": window_seconds,
        }
        if not allowed:
            logger.warning(
                "Rate limit exceeded for key=%s: %d/%d in %ds",
                key,
                current_count,
                limit,
                window_seconds,
            )
        return allowed, info
    except Exception as exc:
        logger.error("Redis rate limit check failed for key=%s: %s.", key, exc)
        # 連線中途壞掉跟一開始就沒有 Redis 是同一件事，套同一套政策
        _require_redis_or_fail_closed(scope)
        return True, _bypass_info(
            limit=limit,
            window_seconds=window_seconds,
            reset_at=reset_at,
            error=str(exc),
        )


async def peek_rate_limit_by_key(
    redis: Redis | None,
    *,
    key: str,
    window_seconds: int,
) -> int | None:
    """回傳 ``key`` 目前視窗內的計數，不佔用額度；Redis 不可用回 None。

    給「查看剩餘額度」這類唯讀端點用，避免查詢本身吃掉一次配額。
    """
    if redis is None:
        return None
    now_ms = int(time.time() * 1000)
    window_start_ms = now_ms - (window_seconds * 1000)
    redis_key = f"{_KEY_PREFIX}{key}"
    try:
        return int(
            await redis.eval(_PEEK_WINDOW_SCRIPT, 1, redis_key, window_start_ms)
        )
    except Exception as exc:
        logger.error("Redis rate limit peek failed for key=%s: %s.", key, exc)
        return None


async def check_weighted_rate_limit_by_key(
    redis: Redis | None,
    *,
    key: str,
    budget: int,
    cost: int,
    window_seconds: int,
    scope: str = "",
) -> tuple[bool, dict[str, Any]]:
    """加權滑動視窗：視窗內已扣的點數加上 ``cost`` 不超過 ``budget`` 才放行並扣點。

    ``budget``、``cost`` 為正整數（呼叫端自訂單位，例如千分之一點）；扣點為 0 或不限額度時
    呼叫端不應呼叫本函式。Redis 不可用時的政策與 :func:`check_rate_limit_by_key` 相同。
    回傳的 ``limit``、``current``、``remaining`` 都是點數。
    """
    now_ms = int(time.time() * 1000)
    reset_at = _reset_at(now_ms, window_seconds)

    if redis is None:
        _require_redis_or_fail_closed(scope)
        return True, _bypass_info(
            limit=budget,
            window_seconds=window_seconds,
            reset_at=reset_at,
            disabled=True,
        )

    redis_key = f"{_KEY_PREFIX}{key}"
    try:
        result = await redis.eval(
            _WEIGHTED_WINDOW_SCRIPT,
            2,
            redis_key,
            f"{redis_key}:sum",
            now_ms,
            now_ms - window_seconds * 1000,
            budget,
            cost,
            window_seconds * 2,
            f"{cost}:{now_ms}:{uuid.uuid4().hex}",
        )
        allowed, total = result[0] == 1, int(result[1])
        if not allowed:
            logger.warning(
                "Weighted rate limit exceeded for key=%s: %d+%d/%d in %ds",
                key,
                total,
                cost,
                budget,
                window_seconds,
            )
        return allowed, {
            "limit": budget,
            "current": total,
            "remaining": max(0, budget - total),
            "reset_at": reset_at,
            "window_seconds": window_seconds,
        }
    except Exception as exc:
        logger.error("Redis weighted rate limit failed for key=%s: %s.", key, exc)
        _require_redis_or_fail_closed(scope)
        return True, _bypass_info(
            limit=budget,
            window_seconds=window_seconds,
            reset_at=reset_at,
            error=str(exc),
        )


async def peek_weighted_rate_limit_by_key(
    redis: Redis | None,
    *,
    key: str,
    window_seconds: int,
) -> int | None:
    """加權視窗目前已扣的點數，不扣點；Redis 不可用回 None。"""
    if redis is None:
        return None
    now_ms = int(time.time() * 1000)
    redis_key = f"{_KEY_PREFIX}{key}"
    try:
        result = await redis.eval(
            _WEIGHTED_WINDOW_SCRIPT,
            2,
            redis_key,
            f"{redis_key}:sum",
            now_ms,
            now_ms - window_seconds * 1000,
            0,
            0,
            window_seconds * 2,
            "",
        )
        return int(result[1])
    except Exception as exc:
        logger.error("Redis weighted rate limit peek failed for key=%s: %s.", key, exc)
        return None
