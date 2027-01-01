"""連線池兩層上限必須對齊，否則高併發時排程會先被餓死。

SQLAlchemy 客戶端池（``backend/app/core/db.py``）只比 anyio threadpool 的
40 條多一點點，lifespan 的三個迴圈（主排程、Web Push、WireGuard）各要
一把 leader 鎖連線加一條任務連線，async 長串流也可能抱著交易；PgBouncer
的 server 池若又比客戶端池上限小，客戶端拿到連線後還要在 PgBouncer 排隊，
就會出現 ``query_wait_timeout``。兩層都不能只看一層。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _sqlalchemy_pool_limits() -> tuple[int, int]:
    tree = ast.parse(
        (ROOT / "backend" / "app" / "core" / "db.py").read_text(encoding="utf-8")
    )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Name) and func.id == "create_engine"):
            continue
        limits: dict[str, int] = {}
        for keyword in node.keywords:
            if keyword.arg in {"pool_size", "max_overflow"} and isinstance(
                keyword.value, ast.Constant
            ):
                limits[keyword.arg] = int(keyword.value.value)
        if {"pool_size", "max_overflow"} <= limits.keys():
            return limits["pool_size"], limits["max_overflow"]
    raise AssertionError("backend/app/core/db.py 找不到 create_engine 的 pool 設定")


def _pgbouncer_env() -> dict[str, Any]:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"]["pgbouncer"]["environment"]


def test_pgbouncer_server_pool_covers_sqlalchemy_client_pool() -> None:
    pool_size, max_overflow = _sqlalchemy_pool_limits()
    env = _pgbouncer_env()

    # server 池要涵蓋單一行程的客戶端池上限（backend），否則客戶端連線
    # 拿到後還要在 PgBouncer 等 server 連線，觸發 query_wait_timeout
    assert int(env["DEFAULT_POOL_SIZE"]) >= pool_size + max_overflow
    # reserve 池加起來不能超過 MAX_DB_CONNECTIONS，否則 PgBouncer 啟動即拒絕
    assert int(env["DEFAULT_POOL_SIZE"]) + int(env["RESERVE_POOL_SIZE"]) <= int(
        env["MAX_DB_CONNECTIONS"]
    )
    assert int(env["MIN_POOL_SIZE"]) <= int(env["DEFAULT_POOL_SIZE"])


def test_client_pool_leaves_headroom_beyond_threadpool() -> None:
    pool_size, max_overflow = _sqlalchemy_pool_limits()
    # anyio threadpool 預設 40 條：同步端點全滿時，lifespan 三個迴圈與
    # async 長串流仍要留得出連線，否則排程任務等 30 秒後 QueuePool TimeoutError
    assert pool_size + max_overflow > 40
