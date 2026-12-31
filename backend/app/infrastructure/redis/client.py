from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

try:
    from redis.asyncio import BlockingConnectionPool, Redis
except ModuleNotFoundError:  # pragma: no cover - depends on local env
    BlockingConnectionPool = Any  # type: ignore[assignment]
    Redis = Any  # type: ignore[assignment]

from app.core.config import settings as core_settings

logger = logging.getLogger(__name__)

_redis_pool: BlockingConnectionPool | None = None
_redis_client: Redis | None = None
_redis_backend_available = BlockingConnectionPool is not Any
_redis_enabled: bool = core_settings.REDIS_ENABLED and _redis_backend_available

# 請求路徑上的重連冷卻：Redis 掛掉時，若每個請求都重建連線池並 ping，
# 每個請求先吃滿連線逾時才拿到 None。冷卻期內直接回 None，讓限流／撤銷名單
# 立刻依 scope 決定放行或拒絕。冷卻只涵蓋「尚未建立 client」的重連路徑；
# 啟動成功後已建立的 client 執行中斷線時，靠下面的 2 秒逾時把每次失敗
# 限制在 2 秒內（與 sync_client 相同），指令例外仍由呼叫端依 scope 處理。
REINIT_COOLDOWN_SECONDS = 10.0
_last_init_failure_at: float | None = None


def redis_connection_label(dsn: str) -> str:
    """Return non-sensitive Redis connection coordinates for diagnostics."""
    try:
        parsed = urlsplit(dsn)
        host = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        return "redis://<invalid>"

    scheme = parsed.scheme or "redis"
    if scheme == "unix":
        return f"unix://{parsed.path or '<unknown>'}"
    if not host:
        return f"{scheme}://<unknown>"

    path = parsed.path
    if path in ("", "/"):
        query_db = parse_qs(parsed.query).get("db", [])
        if len(query_db) == 1 and query_db[0].isdigit():
            path = f"/{query_db[0]}"

    display_host = f"[{host}]" if ":" in host else host
    display_port = f":{port}" if port is not None else ""
    return f"{scheme}://{display_host}{display_port}{path}"


def redis_failures_are_fatal() -> bool:
    """非 local 環境把 Redis 當必要元件。

    限流與 JWT 撤銷名單都只存在 Redis 裡，連不上就等於這兩道防線不存在；
    正式環境寧可啟動失敗，也不要「看起來有保護、實際上全放行」。
    """
    return core_settings.ENVIRONMENT != "local"


async def init_redis(*, raise_on_failure: bool = True) -> None:
    """建立 Redis 連線池。

    ``raise_on_failure``：lifespan 啟動時用預設值（非 local 連不上就丟例外讓啟動失敗）；
    請求路徑上的重試則傳 False，由呼叫端自行決定放行或拒絕。
    """
    global _redis_pool, _redis_client, _last_init_failure_at

    fatal = raise_on_failure and redis_failures_are_fatal()

    if not _redis_backend_available:
        message = (
            "Redis Python package is not installed. "
            "Rate limiting and token revocation cannot work."
        )
        if core_settings.REDIS_ENABLED and fatal:
            raise RuntimeError(message)
        logger.warning("%s Functionality will be skipped.", message)
        return

    if not _redis_enabled:
        if fatal:
            # 非 local 關掉 Redis 等於撤銷名單與限流全都不存在：啟動時就擋下，
            # 不要啟動成功卻讓登入 503、已登入請求 401。
            raise RuntimeError(
                "REDIS_ENABLED=false is not allowed when "
                f"ENVIRONMENT={core_settings.ENVIRONMENT}: Redis is required "
                "for rate limiting and token revocation. "
                "Set REDIS_ENABLED=true and fix REDIS_URL."
            )
        logger.info(
            "Redis is disabled (REDIS_ENABLED=false). "
            "Rate limiting functionality will be skipped."
        )
        return

    try:
        # 用 BlockingConnectionPool：連線用盡時排隊等 timeout 秒，而不是立刻
        # 拋 MaxConnectionsError 被呼叫端誤判成「token 已撤銷」或限流 503。
        # socket 逾時與 sync_client 相同（2 秒），避免 Redis 變成黑洞時每個
        # 請求都等滿 5 秒才失敗。
        _redis_pool = BlockingConnectionPool.from_url(
            core_settings.REDIS_URL,
            decode_responses=True,
            max_connections=50,
            timeout=2,
            socket_connect_timeout=2,
            socket_timeout=2,
            socket_keepalive=True,
        )
        _redis_client = Redis(connection_pool=_redis_pool)
        await _redis_client.ping()
        _last_init_failure_at = None
        logger.info(
            "Redis connected successfully: %s",
            redis_connection_label(core_settings.REDIS_URL),
        )
    except Exception as exc:
        _redis_client = None
        if _redis_pool:
            await _redis_pool.aclose()
            _redis_pool = None
        _last_init_failure_at = time.monotonic()
        if fatal:
            raise RuntimeError(
                "Failed to connect to Redis "
                f"({redis_connection_label(core_settings.REDIS_URL)}; "
                f"error={type(exc).__name__}). "
                f"ENVIRONMENT={core_settings.ENVIRONMENT} requires a working Redis; "
                "fix REDIS_URL and keep REDIS_ENABLED=true."
            ) from None
        # 只有 local 才可以關掉 Redis 繞過；非 local 請求路徑上重連失敗時
        # 不要建議關掉，否則照做就會讓登入與已登入請求全數被拒。
        hint = (
            " To suppress this error, set REDIS_ENABLED=false in .env"
            if core_settings.ENVIRONMENT == "local"
            else ""
        )
        logger.error(
            "Failed to connect to Redis (%s; error=%s). "
            "Rate limiting will be disabled.%s",
            redis_connection_label(core_settings.REDIS_URL),
            type(exc).__name__,
            hint,
        )


async def get_redis() -> Redis | None:
    if not _redis_enabled:
        return None

    if _redis_client is None:
        if _in_reinit_cooldown():
            return None
        logger.warning("Redis not initialized, attempting to initialize now...")
        # 請求路徑上不丟例外：回 None 讓限流／撤銷名單依 scope 決定放行或拒絕，
        # 否則一次 Redis 抖動會讓所有端點變成 500。
        await init_redis(raise_on_failure=False)

    return _redis_client


def _in_reinit_cooldown() -> bool:
    if _last_init_failure_at is None:
        return False
    return (time.monotonic() - _last_init_failure_at) < REINIT_COOLDOWN_SECONDS


async def close_redis() -> None:
    global _redis_client, _redis_pool, _last_init_failure_at

    _last_init_failure_at = None

    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
        logger.info("Redis client closed")

    if _redis_pool is not None:
        await _redis_pool.aclose()
        _redis_pool = None
        logger.info("Redis connection pool closed")
