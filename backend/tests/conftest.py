import os
from collections.abc import Generator, Iterable
from typing import Any
from urllib.parse import urlparse, urlunparse

# pytest-xdist worker isolation — must run before any app module is imported,
# because ``app.core.config.settings`` and ``app.core.db.engine`` are built
# from the environment at import time. Each worker gets its own PostgreSQL
# database (``gw0_app_test`` for the ``gw0`` worker, …) cloned from the
# migrated base database by the ``_worker_database`` fixture below, so the
# session-scoped ``db`` fixture keeps its serial, shared-session semantics
# inside one worker while workers run in parallel. A shared database would
# race on the same test users, and the single shared ``Session`` would mix
# transactions between workers. Localhost Redis gets a per-worker DB index
# for the same reason; non-localhost Redis is left untouched.
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")
_WORKER_TEMPLATE_DB = ""
# Redis has 16 databases by default: 0 belongs to the application and 15 to
# the Redis tests that pick their own (test_redis_rate_limiter.py and
# test_token_blacklist.py), which leaves 1-14 for the workers.
_MAX_REDIS_WORKERS = 14


def _worker_redis_url(url: str, worker: str) -> str:
    """Give a worker its own database on a localhost Redis."""
    parsed = urlparse(url)
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or not parsed.path:
        return url
    number = int(worker.removeprefix("gw")) + 1
    if number > _MAX_REDIS_WORKERS:
        raise RuntimeError(
            f"At most {_MAX_REDIS_WORKERS} pytest workers can share a local Redis "
            "(one database each); use a smaller -n, or -n auto --maxprocesses=8"
        )
    return urlunparse(parsed._replace(path=f"/{number}"))


def _read_dotenv_value(name: str) -> str:
    from pathlib import Path

    env_file = Path(__file__).resolve().parents[2] / ".env"
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


if _XDIST_WORKER:
    _WORKER_TEMPLATE_DB = os.environ.get("POSTGRES_DB") or _read_dotenv_value(
        "POSTGRES_DB"
    )
    if _WORKER_TEMPLATE_DB:
        os.environ["POSTGRES_DB"] = f"{_XDIST_WORKER}_{_WORKER_TEMPLATE_DB}"
    # The teacher-judge migration tests read this URL directly and assert
    # the database name ends in ``_test``; prefixing with the worker id
    # keeps that invariant while isolating the worker.
    _tj_url = os.environ.get("TEACHER_JUDGE_TEST_DATABASE_URL", "")
    if _tj_url:
        parsed = urlparse(_tj_url)
        if parsed.path:
            os.environ["TEACHER_JUDGE_TEST_DATABASE_URL"] = urlunparse(
                parsed._replace(path=f"/{_XDIST_WORKER}_{parsed.path.lstrip('/')}")
            )
    _redis_url = os.environ.get("REDIS_URL", "")
    if _redis_url:
        os.environ["REDIS_URL"] = _worker_redis_url(_redis_url, _XDIST_WORKER)

# Disable background jobs that reach external systems (Proxmox API, etc.)
# before any app module is imported — otherwise settings caches the default.
# CI runners cannot reach Proxmox, so scheduler ticks would time out and
# block TestClient startup.
os.environ.setdefault("SCHEDULER_ENABLED", "false")
os.environ.setdefault("WIREGUARD_RECONCILE_ENABLED", "false")

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

# Manual smoke scripts that use a `test_` prefix for CLI ergonomics but are not
# pytest tests. Excluding them prevents pytest from collecting their top-level
# functions (which take positional CLI args, not fixtures).
collect_ignore = ["test_ai_api.py"]

from app.core.config import settings

# 本機 .env 可能填了正式的 SENTRY_DSN：測試會刻意製造例外（排程任務失敗、
# PVE 連不上…），不能送進真的 Sentry 專案。必須在 import app.main（會呼叫
# init_sentry）之前關掉；env_ignore_empty=True 讓空字串環境變數蓋不掉 .env。
settings.SENTRY_DSN = None

# 本機 .env 填了 Cloudflare Turnstile 金鑰時，登入／註冊端點會要求機器人驗證
# token，直接打這些端點的測試會一律拿到 400（CI 沒有 .env 所以不受影響）。
# 測試預設關閉；要測驗證本身的案例自己用 monkeypatch 開（test_turnstile_service）。
settings.TURNSTILE_SITE_KEY = None
settings.TURNSTILE_SECRET_KEY = None

from app.features.ai.config import settings as ai_api_settings

# AI API 的對外網址沒有預設值，沒填就不能核准金鑰申請。CI 沒有 .env，測試自己帶一個；
# 不寫進環境變數，否則讀同一個變數的實測腳本（ai_api_live）的測試會跟著變。
if not ai_api_settings.resolved_public_base_url:
    ai_api_settings.ai_api_public_base_url = "https://ai-api.example.com"

from app.core.db import engine, ensure_first_superuser, init_db
from app.main import app
from app.models import (
    AIAPICredential,
    AIAPIRequest,
    AIAPIUsage,
    FirewallLayout,
    Resource,
    SpecChangeRequest,
    TeachingClass,
    User,
    VMRequest,
)
from app.models.trash import with_trashed
from tests.utils.sqlite import sqlite_engine
from tests.utils.user import authentication_token_from_email
from tests.utils.utils import get_superuser_token_headers

_APPLICATION_ENGINE_CONNECT = engine.connect


def _needs_worker_database(items: Iterable[Any]) -> bool:
    """Whether the selected tests reach PostgreSQL: through the ``db``
    fixture, or through the URL the teacher-judge migration tests read."""
    return bool(os.environ.get("TEACHER_JUDGE_TEST_DATABASE_URL")) or any(
        _uses_application_db(item) for item in items
    )


@pytest.fixture(scope="session", autouse=True)
def _worker_database(request: pytest.FixtureRequest) -> None:
    """Give each xdist worker its own migrated database (see the bootstrap
    at the top of this file). ``db`` and ``_seed_first_superuser`` depend on
    it, so they see a ready database. Runs without xdist, and runs whose tests
    never reach PostgreSQL, must not connect to a server at all.
    """
    if not _XDIST_WORKER or not _needs_worker_database(request.session.items):
        return
    import subprocess
    import sys
    from pathlib import Path

    import psycopg
    from psycopg import sql

    worker_db = settings.POSTGRES_DB
    # Only ever drop a database this bootstrap itself would have named.
    if not worker_db.startswith(f"{_XDIST_WORKER}_"):
        raise RuntimeError(
            f"Refusing to prepare unexpected worker database {worker_db!r}"
        )
    _assert_safe_pytest_database_target()
    with psycopg.connect(
        host=settings.POSTGRES_SERVER,
        port=settings.POSTGRES_PORT,
        user=settings.POSTGRES_USER,
        password=settings.POSTGRES_PASSWORD or None,
        dbname="postgres",
        autocommit=True,
    ) as admin:
        with admin.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (_WORKER_TEMPLATE_DB,),
            )
            template_exists = cursor.fetchone() is not None
            cursor.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(worker_db)
                )
            )
            if template_exists:
                cursor.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(worker_db),
                        sql.Identifier(_WORKER_TEMPLATE_DB),
                    )
                )
            else:
                cursor.execute(
                    sql.SQL("CREATE DATABASE {}").format(sql.Identifier(worker_db))
                )
    if not template_exists:
        # No migrated base database (e.g. a first local ``pytest -n`` run
        # without prestart): migrate this worker's database itself, the
        # same way prestart does. Workers migrate concurrently, each on
        # its own database, so this only costs wall time once per worker.
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "POSTGRES_DB": worker_db},
            check=True,
        )


@pytest.fixture(autouse=True)
def _clear_proxmox_caches() -> Generator[None, None, None]:
    """PVE 設定、叢集清單、即時 IP 與近期任務是行程內 TTL 快取：每個測試各自 mock，不能吃到上一個測試的結果。"""
    from app.infrastructure.proxmox.operations import invalidate_cluster_resources_cache
    from app.infrastructure.proxmox.settings import invalidate_proxmox_settings_cache
    from app.services.jobs.jobs_service import clear_recent_jobs_cache
    from app.services.proxmox import gpu_service
    from app.services.resource.live_ip import clear_live_ip_cache
    from app.services.vm import placement_support

    invalidate_proxmox_settings_cache()
    invalidate_cluster_resources_cache()
    clear_recent_jobs_cache()
    clear_live_ip_cache()
    gpu_service.invalidate_caches()
    placement_support.invalidate_cluster_cache()
    yield


@pytest.fixture(autouse=True)
def _clear_ai_api_caches() -> Generator[None, None, None]:
    """AI API 認證快取與額度設定快取是程序內快取：每個測試從未載入的狀態開始。"""
    from app.services.llm_gateway.auth_cache import ai_auth_cache
    from app.services.resource import quota_service

    ai_auth_cache.clear()
    quota_service.ai_quota_config_cache.reset()
    quota_service.ai_model_limits_cache.reset()
    yield


@pytest.fixture(autouse=True)
def _fast_ai_proxy_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """AI API 依模型容量的速率放行（預設 20／分鐘，約 3.3 秒一個）。

    一般測試不等放行間隔；測排隊速率的測試自行注入容量（AdmissionQueue(capacity=...)）。
    """
    from app.services.llm_gateway import model_capacity

    monkeypatch.setattr(model_capacity, "FALLBACK_RPM", 6_000_000)


@pytest.fixture(scope="session", autouse=True)
def _offline_model_capabilities(
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[None, None, None]:
    """System AI 模型能力判斷不連真的閘道、不讀寫本機生成檔（TestClient 的 lifespan 也一樣）。

    需要判斷結果的測試用 ``model_capabilities.install`` 自己指定，或傳入假 transport。
    """
    import httpx

    from app.infrastructure.ai import model_capabilities

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "model capabilities are offline in tests", request=request
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            model_capabilities, "_default_transport", httpx.MockTransport(refuse)
        )
        patch.setattr(
            model_capabilities,
            "CAPABILITIES_FILE",
            tmp_path_factory.mktemp("model-capabilities") / "model-capabilities.json",
        )
        yield


@pytest.fixture(autouse=True)
def _reset_model_capabilities() -> Generator[None, None, None]:
    from app.infrastructure.ai import model_capabilities

    model_capabilities.reset()
    yield
    model_capabilities.reset()


@pytest.fixture(autouse=True)
def _isolate_system_ai_adherence_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有業務單元測試不額外消耗第二組模型回覆。

    檢查器本身與各服務的 block/fail-closed 整合由 focused tests 覆蓋；個別測試仍可
    在此 fixture 之後覆寫模組內的 ``check_adherence``。
    """
    from app.ai.assistant import service as assistant_service
    from app.ai.pve_log import chat as pve_chat
    from app.ai.role_contracts import (
        AdherenceReason,
        AdherenceResult,
        AdherenceVerdict,
    )
    from app.ai.teacher_judge import service as teacher_judge_service
    from app.api.routes import ai_template_recommendation

    async def allow(*_args, **_kwargs) -> AdherenceResult:
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    monkeypatch.setattr(assistant_service, "check_adherence", allow)
    monkeypatch.setattr(pve_chat, "check_adherence", allow)
    if hasattr(teacher_judge_service, "check_adherence"):
        monkeypatch.setattr(teacher_judge_service, "check_adherence", allow)
    monkeypatch.setattr(ai_template_recommendation, "check_adherence", allow)


@pytest.fixture(autouse=True)
def _no_backup_purge_on_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """resource_service.delete 成功後會順手清掉機器的備份（要查連線設定、打 PVE）。

    一般測試只 mock 刪除本身，不該因此多連一次資料庫或 PVE；要測這個掛鉤的案例
    自己再換一個替身（見 test_delete_running_resource）。
    """
    from app.services.resource import resource_service

    monkeypatch.setattr(
        resource_service, "_purge_backups_best_effort", lambda **kwargs: None
    )


@pytest.fixture(autouse=True)
def _no_qemu_ssh_login_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """QEMU 開機後的 sshd 設定在背景執行緒等 guest agent（會打 PVE）。

    一般測試只 mock 開機本身；背景工作換成什麼都不做，test_guest_ssh_login 自己測它。
    """
    from app.services.resource import guest_ssh_login

    monkeypatch.setattr(
        guest_ssh_login,
        "_run_qemu",
        lambda node, vmid: guest_ssh_login._pending.discard((node, vmid)),
    )


@pytest.fixture(autouse=True)
def _no_platform_template_db_lookup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """平台範本 VMID 與同來源複製鎖都要連應用程式 DB。

    單元測試預設沒有平台範本、複製不排隊；要測這兩者的測試在模組載入時
    先取得原函式，再傳入隔離的 engine 呼叫。
    """
    if _uses_application_db(request.node):
        return
    from contextlib import nullcontext

    from app.infrastructure.proxmox import operations

    monkeypatch.setattr(operations, "platform_template_vmids", lambda **_: set())
    monkeypatch.setattr(operations, "_platform_template_nodes", lambda **_: {})
    monkeypatch.setattr(operations, "trashed_template_vmids", lambda **_: set())
    monkeypatch.setattr(
        operations, "clone_source_lock", lambda _vmid, **_: nullcontext()
    )


@pytest.fixture(autouse=True)
def _no_gpu_reservation_db_lookup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建機掛顯卡前要扣已核准未套用的顯卡調整預留，查詢會自己開應用程式 DB。

    單元測試預設沒有這項預留；要測它的測試標 ``real_gpu_reservations``，
    自己準備資料或替身。
    """
    if _uses_application_db(request.node) or request.node.get_closest_marker(
        "real_gpu_reservations"
    ):
        return
    from app.services.proxmox import gpu_assignment_service

    monkeypatch.setattr(
        gpu_assignment_service, "reserved_total", lambda _mapping_id, **_kwargs: 0
    )


@pytest.fixture(autouse=True)
def _no_gpu_change_guard_db_lookup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """電源、改規格、重置、備份、還原、刪除、快照回滾與定期開機會先查這台機器
    有沒有顯卡調整正在套用。

    很多單元測試傳假的 session（``MagicMock()``、``object()``），查詢結果是
    truthy 的替身，會被當成「套用中」。預設當成沒有套用中的調整；要測這項
    檢查的測試標 ``real_gpu_change_guard``，自己準備資料。
    """
    if _uses_application_db(request.node) or request.node.get_closest_marker(
        "real_gpu_change_guard"
    ):
        return
    from app.services.vm import gpu_change_guard

    monkeypatch.setattr(
        gpu_change_guard, "is_applying", lambda *_args, **_kwargs: False
    )


@pytest.fixture(autouse=True)
def _no_mining_guard_db_lookup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """開機、重置、快照回滾、備份還原與申請單的自動開機會先查這台機器有沒有因
    疑似挖礦被暫停。

    很多單元測試傳假的 session，重置與還原的任務本體則自己開應用程式 DB。預設
    當成沒有；要測這項檢查的測試在模組載入時先取得原函式
    （``mining_guard.hold_status``），再換回去、自己準備資料。

    刪除佇列認領之後也會查「送單後有沒有新的挖礦事件」。只換掉傳假 session 的：
    真的 SQLite session 照常查，相關測試不必另外還原。
    """
    if _uses_application_db(request.node):
        return
    from app.repositories import mining as mining_repo
    from app.services.security import mining_guard

    monkeypatch.setattr(mining_guard, "hold_status", lambda *_args, **_kwargs: None)
    real_check = mining_repo.has_current_open_incident

    def check_unless_fake(*, session: object, **kwargs: Any) -> bool:
        if not isinstance(session, Session):
            return False
        return real_check(session=session, **kwargs)

    monkeypatch.setattr(mining_repo, "has_current_open_incident", check_unless_fake)


@pytest.fixture(autouse=True)
def _no_operation_lease_for_test_doubles(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use real lease logic with an explicit in-memory repository for test doubles.

    Isolated SQLModel engines and available application DBs use the real
    repository.  Fake sessions and the blocked unit-test engine use a small
    in-memory implementation of the same repository contract; acquire, renewal,
    release, ownership, and expiry are still exercised rather than skipped.
    """
    from datetime import UTC
    from types import SimpleNamespace

    from app.models.resource_operation_lease import ResourceOperationLease
    from app.repositories import resource_operation_lease as lease_repo
    from app.services.resource import operation_lease_service as leases

    names = ("acquire", "renew", "release", "get_lease", "get_active_lease")
    real = {name: getattr(lease_repo, name) for name in names}
    store: dict[int, ResourceOperationLease] = {}
    marked_real = request.node.get_closest_marker("real_operation_lease") is not None

    def as_utc(value):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value

    def use_real(session) -> bool:
        if marked_real:
            return True
        if not isinstance(session, Session):
            return False
        bind = session.get_bind()
        bind_engine = getattr(bind, "engine", bind)
        if bind_engine is not engine:
            return True
        current_connect = getattr(engine.connect, "__func__", engine.connect)
        original_connect = getattr(
            _APPLICATION_ENGINE_CONNECT, "__func__", _APPLICATION_ENGINE_CONNECT
        )
        return current_connect is original_connect

    real_lease_session = leases._lease_session

    def lease_session(session):
        if use_real(session):
            return real_lease_session(session)
        return (
            SimpleNamespace(
                commit=lambda: None, rollback=lambda: None, close=lambda: None
            ),
            False,
        )

    monkeypatch.setattr(leases, "_lease_session", lease_session)

    def acquire(session, *, vmid, operation, owner, expires_at, now):
        if use_real(session):
            return real["acquire"](
                session,
                vmid=vmid,
                operation=operation,
                owner=owner,
                expires_at=expires_at,
                now=now,
            )
        existing = store.get(vmid)
        if existing is not None:
            if as_utc(existing.expires_at) > now:
                # Same operation and owner renews in place: the pending-task
                # fence belongs to that attempt and must survive the renewal.
                if not (existing.operation == operation and existing.owner == owner):
                    return False
                existing.expires_at = expires_at
                return True
            # An expired row is only takeable once its fence is empty, just
            # like the database upsert's WHERE clause.
            if getattr(existing, "pending_tasks", "[]") != "[]":
                return False
        store[vmid] = ResourceOperationLease(
            vmid=vmid, operation=operation, owner=owner, expires_at=expires_at
        )
        return True

    def renew(session, *, vmid, operation, owner, expires_at, now):
        if use_real(session):
            return real["renew"](
                session,
                vmid=vmid,
                operation=operation,
                owner=owner,
                expires_at=expires_at,
                now=now,
            )
        existing = store.get(vmid)
        if (
            existing is None
            or existing.owner != owner
            or as_utc(existing.expires_at) <= now
            or (operation is not None and existing.operation != operation)
        ):
            return False
        existing.expires_at = expires_at
        return True

    def release(session, *, vmid, operation, owner):
        if use_real(session):
            return real["release"](session, vmid=vmid, operation=operation, owner=owner)
        existing = store.get(vmid)
        if (
            existing is not None
            and existing.operation == operation
            and existing.owner == owner
            and getattr(existing, "pending_tasks", "[]") == "[]"
        ):
            store.pop(vmid, None)

    def get_lease(session, vmid):
        if use_real(session):
            return real["get_lease"](session, vmid)
        return store.get(vmid)

    def get_active_lease(session, vmid, *, now):
        if use_real(session):
            return real["get_active_lease"](session, vmid, now=now)
        existing = store.get(vmid)
        if existing is not None and as_utc(existing.expires_at) > now:
            return existing
        return None

    monkeypatch.setattr(lease_repo, "acquire", acquire)
    monkeypatch.setattr(lease_repo, "renew", renew)
    monkeypatch.setattr(lease_repo, "release", release)
    monkeypatch.setattr(lease_repo, "get_lease", get_lease)
    monkeypatch.setattr(lease_repo, "get_active_lease", get_active_lease)


@pytest.fixture(autouse=True)
def _empty_proxmox_registry_for_blocked_db(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Generator[None, None, None]:
    """單元測試裡應用程式 DB 被 ``_block_unrequested_application_db`` 擋著時，
    節點與連線的登記查詢預設當成「平台還沒登記任何連線與節點」。

    ``client._node_map_entry`` 與 ``settings.list_enabled_connection_ids`` 讀不到
    資料庫時改成拋錯（刻意修正，不可改回）；這裡把
    ``proxmox_node.get_all_nodes`` 與 ``proxmox_connection.get_all_connections``
    包一層：傳入的 session 綁的是被擋住的應用程式 engine 時回空清單，其餘情況
    （測試自己的隔離 engine、真的可連線的資料庫、假的 session 物件）呼叫
    原本的函式。判斷比照 ``_no_operation_lease_for_test_doubles`` 的 ``use_real``。
    所有使用端都是模組屬性存取或呼叫時匯入，換 repository 模組上的名稱即生效。

    要驗證「資料庫讀不到就拋錯」的測試標 ``real_proxmox_registry``，不套用
    這個替身。節點對照的行程內快取每個測試開始前（與結束後）清空，避免吃到
    上一個測試的結果。
    """
    from app.infrastructure.proxmox import client as proxmox_client
    from app.repositories import proxmox_connection as connection_repo
    from app.repositories import proxmox_node as node_repo

    def _clear_node_map() -> None:
        with proxmox_client._node_connection_map_lock:
            proxmox_client._node_connection_map.clear()
            proxmox_client._node_connection_map_at = 0.0

    _clear_node_map()
    if request.node.get_closest_marker("real_proxmox_registry"):
        yield
        _clear_node_map()
        return

    real_get_all_nodes = node_repo.get_all_nodes
    real_get_all_connections = connection_repo.get_all_connections

    def _is_blocked(session) -> bool:
        if not isinstance(session, Session):
            return False
        bind = session.get_bind()
        bind_engine = getattr(bind, "engine", bind)
        if bind_engine is not engine:
            return False
        current_connect = getattr(engine.connect, "__func__", engine.connect)
        original_connect = getattr(
            _APPLICATION_ENGINE_CONNECT, "__func__", _APPLICATION_ENGINE_CONNECT
        )
        return current_connect is not original_connect

    def get_all_nodes(session, *args, **kwargs):
        if _is_blocked(session):
            return []
        return real_get_all_nodes(session, *args, **kwargs)

    def get_all_connections(session, *args, **kwargs):
        if _is_blocked(session):
            return []
        return real_get_all_connections(session, *args, **kwargs)

    monkeypatch.setattr(node_repo, "get_all_nodes", get_all_nodes)
    monkeypatch.setattr(connection_repo, "get_all_connections", get_all_connections)
    yield
    _clear_node_map()


@pytest.fixture(autouse=True)
def _no_gpu_restore_db_lookup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重置、備份還原、快照回滾之後要把顯卡恢復成最近一次已套用的顯卡調整，
    查詢會自己開應用程式 DB。

    單元測試裡應用程式 DB 被 ``_block_unrequested_application_db`` 擋著：不換掉
    的話，每次重置／還原／回滾都會撞上它，記一筆 ERROR、回傳多一則「顯卡沒恢復」
    的警告（目前既有測試沒有斷言完整回傳值，所以不會變紅，只是多了雜訊與一次
    DB 存取的嘗試）。預設當成沒事；要測這項恢復的測試標 ``real_gpu_restore``，
    自己準備資料或替身。
    """
    if _uses_application_db(request.node) or request.node.get_closest_marker(
        "real_gpu_restore"
    ):
        return
    from app.services.vm import gpu_change_runner

    monkeypatch.setattr(
        gpu_change_runner, "restore_intended_gpus", lambda *_args, **_kwargs: None
    )


@pytest.fixture(autouse=True)
def _no_restored_firewall_refresh(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """備份還原之後會清這台的舊防火牆規則，要查應用程式 DB 與 PVE。

    預設當成沒事；要測這一步的測試在模組載入時先取得原函式
    （``backup_service._refresh_restored_firewall``），再換回去、自己準備資料。
    """
    if _uses_application_db(request.node):
        return
    from app.services.resource import backup_service

    monkeypatch.setattr(
        backup_service, "_refresh_restored_firewall", lambda *_args: None
    )


@pytest.fixture(autouse=True)
def _no_trashed_lookup_for_backup_workers(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """備份／還原任務執行時會查這台機器有沒有在資源回收桶裡。

    查詢會自己開應用程式 DB：單元測試預設當成不在回收桶裡，要測這項檢查的
    測試在自己的 fixture 裡換掉 ``backup_service._is_in_recycle_bin``。
    只換 backup_service 自己的 helper，不影響其他服務的回收桶查詢。
    """
    if _uses_application_db(request.node):
        return
    from app.services.resource import backup_service

    monkeypatch.setattr(
        backup_service, "_is_in_recycle_bin", lambda *_args, **_kwargs: False
    )


@pytest.fixture(autouse=True)
def _no_gpu_attachment_pve_lookup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反挖礦的暫停保護與延期的顯卡預約檢查會讀 PVE 上這台實際掛的顯卡
    （``find_resource`` 加上讀設定）。

    沒換掉的話，單元測試會去打真的 PVE client：延期與管理員直接調整到期的測試
    因 ProxmoxError 變紅，反挖礦的測試因讀不到顯卡狀態而不暫停。預設當成沒掛卡；
    要測這項讀取的測試標 ``real_gpu_attachments``，自己準備 PVE 替身，要模擬掛著
    卡的測試在測試裡再換一次。

    和上面幾個不同，用真資料庫（``db`` fixture）的測試也一樣換掉：它們有資料庫，
    但一樣沒有 PVE。
    """
    if request.node.get_closest_marker("real_gpu_attachments"):
        return
    from app.services.proxmox import gpu_assignment_service

    monkeypatch.setattr(
        gpu_assignment_service, "attached_mapping_ids", lambda _vmid: []
    )


@pytest.fixture(autouse=True)
def _no_classroom_start_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    """教室 session 連線完成後會再確認一次班級還在開課中（自己開應用程式 DB）。

    單元測試預設當成還能觀看；要測這次複查的測試在測試裡把原函式
    換回去，再換掉 ``vnc_session_manager._class_still_watchable``。
    """
    from app.services.classroom.vnc_session_manager import VncSessionManager

    async def _pass(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(VncSessionManager, "_recheck_class_still_watchable", _pass)


def _is_truthy_env(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _assert_safe_pytest_database_target() -> None:
    """
    Guard rail: refuse running DB-backed tests against non-test-like databases.

    Override only when you explicitly know what you are doing:
    PYTEST_ALLOW_NON_TEST_DB=1
    """
    if _is_truthy_env(os.getenv("PYTEST_ALLOW_NON_TEST_DB")):
        return

    host = settings.POSTGRES_SERVER.strip().lower()
    db_name = settings.POSTGRES_DB.strip().lower()

    # Only the known local / test-stack hosts are trusted, and only when the
    # database name clearly indicates test usage. A test-looking name alone
    # proves nothing: ``ci`` also matches production names such as
    # ``science`` or ``social``, so a test-looking name on an arbitrary host
    # is refused.
    if host in {"localhost", "127.0.0.1", "::1", "db", "pgbouncer"} and any(
        token in db_name for token in ("test", "pytest", "ci")
    ):
        return

    raise RuntimeError(
        "Refusing to run pytest DB fixture on a non-test database target. "
        "Set PYTEST_ALLOW_NON_TEST_DB=1 to override explicitly."
    )


def _is_test_user_email(email: str) -> bool:
    lowered = email.strip().lower()
    if lowered == str(settings.EMAIL_TEST_USER).strip().lower():
        return True

    # Reserved test domains and common prefixes used across this test suite.
    if lowered.endswith(("@example.com", "@example.org", "@example.net")):
        return True
    return lowered.startswith(("test-", "pytest-", "ai-api-", "user-", "admin-"))


def _uses_application_db(item) -> bool:
    definitions = getattr(
        getattr(item, "_fixtureinfo", None), "name2fixturedefs", {}
    ).get("db", ())
    return bool(definitions and definitions[-1].func is db.__wrapped__)


@pytest.fixture
def session() -> Generator[Session, None, None]:
    """全新的記憶體 SQLite，資料表都建好，每支測試各一份；要真的 PostgreSQL 用 ``db``。"""
    with Session(sqlite_engine()) as sqlite:
        yield sqlite


@pytest.fixture(scope="session")
def db(_worker_database: None) -> Generator[Session, None, None]:
    """
    Session-scoped DB fixture that connects to the real PostgreSQL.

    IMPORTANT: autouse is intentionally set to False (default) so this
    fixture only activates for tests that explicitly declare `db` as a
    parameter. This prevents the teardown logic from running automatically
    and wiping the remote database on every pytest invocation.

    Safety strategy:
    - Hard guard to prevent DB-backed tests from accidentally running
      against non-test-like DB targets.
    - Cleanup is opt-in via PYTEST_ENABLE_DB_CLEANUP=1.
    - FIRST_SUPERUSER account is always preserved.
    """
    _assert_safe_pytest_database_target()
    with Session(engine) as session:
        init_db(session)
        ensure_first_superuser(session)
        yield session
        session.rollback()
        if _is_truthy_env(os.getenv("PYTEST_ENABLE_DB_CLEANUP")):
            _cleanup_test_data(session)


def _cleanup_test_data(session: Session) -> None:
    """
    Remove only the data that was created during the test run.

    Rules:
    - Never delete the FIRST_SUPERUSER account.
    - Delete non-superuser test users and their owned rows only.
    - AuditLog is NOT manually deleted: its user_id FK is ondelete=SET NULL,
      so the DB handles nullification automatically when the user is deleted.
      Audit history is preserved intentionally.
    - Only rows whose user_id is explicitly in test_user_ids are deleted,
      avoiding accidental removal of rows with NULL user_id.
    """
    from sqlmodel import col

    # Collect identifiable test-created users while preserving all superusers.
    candidate_users = session.exec(
        select(User).where(User.email != settings.FIRST_SUPERUSER)
    ).all()
    test_users = [
        user
        for user in candidate_users
        if (not user.is_superuser) and _is_test_user_email(str(user.email))
    ]
    test_user_ids = list({u.id for u in test_users})

    if not test_user_ids:
        return  # Nothing to clean up

    # Models with user_id FK (NOT NULL) — delete rows owned by test users only.
    # AuditLog is excluded: ondelete=SET NULL means DB nullifies user_id automatically.
    # 順序是外鍵決定的：AIAPIUsage.credential_id 沒有 ondelete，刪金鑰前
    # 必須先刪用量（user_id 的 CASCADE 要到刪使用者才生效，金鑰比使用者先刪）；
    # 金鑰的 request_id 也沒有 ondelete，金鑰必須先於 AIAPIRequest 刪。
    # 每個模型刪完就 flush，讓下一個模型的查詢看到刪除結果、順序固定。
    user_owned_models: list[type] = [
        AIAPIUsage,  # credential_id / 複合外鍵 → ai_api_credentials.id（無 ondelete）
        FirewallLayout,  # user_id NOT NULL, FK → user.id
        AIAPICredential,  # user_id NOT NULL
        AIAPIRequest,  # user_id NOT NULL
        SpecChangeRequest,
        VMRequest,
        Resource,
    ]
    for model in user_owned_models:
        # 在資源回收桶裡的機器也要清，否則刪使用者時會被外鍵擋下
        rows = session.exec(  # type: ignore[call-overload]
            with_trashed(
                select(model).where(col(model.user_id).in_(test_user_ids))  # type: ignore[attr-defined]
            )
        ).all()
        for row in rows:
            session.delete(row)
        session.flush()

    # teaching_classes.owner_id 是 RESTRICT（欄位名不是 user_id），
    # 刪使用者前要先刪測試使用者擁有的班級，子表由資料庫 CASCADE 處理。
    owned_classes = session.exec(
        with_trashed(
            select(TeachingClass).where(col(TeachingClass.owner_id).in_(test_user_ids))
        )
    ).all()
    for owned_class in owned_classes:
        session.delete(owned_class)
    session.flush()

    # Delete the test users themselves (AuditLog.user_id becomes NULL via DB cascade)
    for user in test_users:
        session.delete(user)

    session.commit()


@pytest.fixture(scope="session", autouse=True)
def _seed_first_superuser(
    request: pytest.FixtureRequest, _worker_database: None
) -> None:
    """Ensure FIRST_SUPERUSER exists and its password matches settings.

    Runs only when a collected test resolves the guarded application DB fixture.
    If the superuser already exists but the stored password doesn't verify
    against FIRST_SUPERUSER_PASSWORD (e.g. a shared dev DB), the hash is
    refreshed so auth-dependent tests can log in deterministically.
    """
    # Pure unit suites must never seed the configured application database.
    # Check the target before the first Session, including this autouse path.
    if not any(_uses_application_db(item) for item in request.session.items):
        return
    _assert_safe_pytest_database_target()
    from app.core.security import get_password_hash, verify_password

    with Session(engine) as session:
        init_db(session)
        ensure_first_superuser(session)
        user = session.exec(
            select(User).where(User.email == settings.FIRST_SUPERUSER)
        ).first()
        if user is not None:
            pw_ok, _ = verify_password(
                settings.FIRST_SUPERUSER_PASSWORD, user.hashed_password
            )
            if not pw_ok:
                user.hashed_password = get_password_hash(
                    settings.FIRST_SUPERUSER_PASSWORD
                )
                session.add(user)
                session.commit()


@pytest.fixture(autouse=True)
def _block_unrequested_application_db(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None, None, None]:
    if _uses_application_db(request.node):
        yield
        return

    def blocked_connect(*_args, **_kwargs):
        raise RuntimeError(
            "Unit tests must use an isolated engine; application DB access requires the guarded db fixture"
        )

    monkeypatch.setattr(engine, "connect", blocked_connect)
    from app.api import ai_capacity
    from app.services.llm_gateway import usage_writer

    writer = usage_writer.UsageWriter()
    monkeypatch.setattr(usage_writer, "_writer", writer)
    monkeypatch.setattr(ai_capacity, "_executor", None)
    monkeypatch.setattr(ai_capacity, "_pending", set())
    monkeypatch.setattr(ai_capacity, "_closed", False)
    try:
        yield
    finally:
        # Drain before monkeypatch restores engine.connect or mocked recorders.
        # No detached accounting work may escape a unit test's DB guard.
        current = usage_writer.get_usage_writer()
        current.executor.shutdown(wait=True, cancel_futures=True)
        if current is not writer:
            writer.executor.shutdown(wait=True, cancel_futures=True)
        if ai_capacity._executor is not None:
            ai_capacity._executor.shutdown(wait=True, cancel_futures=True)


@pytest.fixture(scope="module")
def client() -> Generator[TestClient, None, None]:
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def superuser_token_headers(client: TestClient, db: Session) -> dict[str, str]:
    # 取得 superuser token 會實際呼叫登入路由並讀取 application DB；
    # 明確宣告 guarded fixture，避免測試被 DB guard 誤判為純單元測試。
    return get_superuser_token_headers(client)


@pytest.fixture(scope="module")
def normal_user_token_headers(client: TestClient, db: Session) -> dict[str, str]:
    return authentication_token_from_email(
        client=client, email=settings.EMAIL_TEST_USER, db=db
    )
