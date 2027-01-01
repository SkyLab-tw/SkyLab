"""arq Redis 任務隊列連線管理。

App 端（FastAPI lifespan）呼叫 init/close 管理 enqueue 用的連線池；
worker 端由 arq CLI 依 WorkerSettings 自行建池。
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qs, unquote, urlparse

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.core.config import settings
from app.infrastructure.redis.client import redis_connection_label

logger = logging.getLogger(__name__)

QUEUE_NAME = "skylab:tasks"

_pool: ArqRedis | None = None


def get_redis_settings() -> RedisSettings:
    parsed = RedisSettings.from_dsn(settings.REDIS_URL)
    # arq 的 from_dsn 直接使用 urlparse 的 username／password，不做百分號解碼；
    # redis-py 的 from_url 會解碼，同一條 REDIS_URL 兩邊認證結果因此不一致。
    # 密碼含 @、/、# 等字元時 URL 內必須寫成 %40 這類形式，arq 會拿未解碼
    # 的字串去認證而 WRONGPASS。這裡補上解碼，讓兩邊用同一個實際密碼。
    if parsed.username:
        parsed.username = unquote(parsed.username)
    if parsed.password:
        parsed.password = unquote(parsed.password)
    if parsed.unix_socket_path:
        parsed.unix_socket_path = unquote(parsed.unix_socket_path)
    # from_dsn 只讀 db 查詢參數，其餘（rediss 的 TLS 憑證等）全部丟掉；
    # parse_qs 已對查詢值做百分號解碼，與 redis-py 的行為一致。
    query = parse_qs(urlparse(settings.REDIS_URL).query)
    for name in (
        "ssl_ca_certs",
        "ssl_certfile",
        "ssl_keyfile",
        "ssl_ca_data",
        "ssl_cert_reqs",
    ):
        if query.get(name):
            setattr(parsed, name, query[name][0])
    if query.get("ssl_check_hostname"):
        raw = query["ssl_check_hostname"][0].lower()
        if raw in ("1", "true", "yes", "on"):
            parsed.ssl_check_hostname = True
        elif raw in ("0", "false", "no", "off"):
            parsed.ssl_check_hostname = False
        else:
            raise ValueError(f"Invalid ssl_check_hostname value: {raw!r}")
    return parsed


async def init_arq_pool() -> None:
    global _pool
    if _pool is not None:
        return
    if not settings.REDIS_ENABLED:
        logger.info("arq pool is disabled (REDIS_ENABLED=false)")
        return
    try:
        _pool = await create_pool(get_redis_settings())
        logger.info(
            "arq pool connected: %s", redis_connection_label(settings.REDIS_URL)
        )
    except Exception as exc:
        logger.error(
            "Failed to connect arq pool (%s; error=%s)",
            redis_connection_label(settings.REDIS_URL),
            type(exc).__name__,
        )
        _pool = None


async def get_arq_pool() -> ArqRedis:
    if not settings.REDIS_ENABLED:
        raise RuntimeError("arq pool is disabled (REDIS_ENABLED=false)")
    if _pool is None:
        await init_arq_pool()
    if _pool is None:
        raise RuntimeError(
            "arq pool is not available; check REDIS_URL / Redis connectivity"
        )
    return _pool


async def close_arq_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
        _pool = None
        logger.info("arq pool closed")
