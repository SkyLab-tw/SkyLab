"""Centralized Proxmox VE API operations.

Provides a single place for common PVE interactions (resource lookup, config,
control, resize, specs, session ticket, etc.) so that callers no longer
duplicate the same cluster.resources iteration or qemu/lxc dispatch logic.
"""

import asyncio
import ipaddress
import logging
import re
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from sqlalchemy import text

from app.exceptions import (
    BadRequestError,
    NotFoundError,
    ProxmoxError,
    PveTaskFailedError,
)
from app.infrastructure.proxmox import (
    ProxmoxSettings,
    basic_blocking_task_status,
    build_ws_ssl_context,
    client_generation,
    get_active_host,
    get_connection_id_for_node,
    get_proxmox_api,
    get_proxmox_api_for_node,
    get_proxmox_settings,
    get_proxmox_settings_for_node,
    list_enabled_connection_ids,
)

logger = logging.getLogger(__name__)

ResourceType = Literal["qemu", "lxc"]


@dataclass(frozen=True)
class TaskWaitPolicy:
    """Lease-aware task waiting supplied by the service layer.

    The service records a durable fence before submitting the task and clears
    it only after PVE confirms the UPID stopped.  The optional legacy callback
    remains for compatibility with external callers; the lease service uses the
    pre-submission callback for new task-producing operations.
    """

    renew: Callable[[], float | None]
    on_unresolved: Callable[[str, Callable[[], Any]], None] | None = None
    on_task_start: Callable[[str, str], None] | None = None
    on_task_prepare: Callable[[str], Callable[[str, str], None]] | None = None
    on_task_complete: Callable[[str, str], None] | None = None
    on_task_unresolved: Callable[[str, str], None] | None = None
    timeout_seconds: float = 60.0


_task_wait_policy: ContextVar[TaskWaitPolicy | None] = ContextVar(
    "proxmox_task_wait_policy", default=None
)
_task_submission_register: ContextVar[Callable[[str, str], None] | None] = ContextVar(
    "proxmox_task_submission_register", default=None
)


@contextmanager
def task_wait_policy(policy: TaskWaitPolicy) -> Iterator[None]:
    token = _task_wait_policy.set(policy)
    try:
        yield
    finally:
        _task_wait_policy.reset(token)


@contextmanager
def _task_submission(node: str) -> Iterator[None]:
    """Durably fence a submission before PVE can return its UPID.

    The prepare callback returns the registration callback for this exact
    submission.  Keeping it in the context until the wait finishes links the
    returned UPID to the pre-registered unknown fence without a second global
    task map.
    """
    policy = _task_wait_policy.get()
    if policy is None or policy.on_task_prepare is None:
        yield
        return
    register = policy.on_task_prepare(node)
    token = _task_submission_register.set(register)
    try:
        yield
    finally:
        _task_submission_register.reset(token)


def _wait_for_task(
    node: str,
    task: str,
    *,
    timeout_seconds: float | None = None,
    always: bool = False,
) -> dict:
    """Wait for a UPID, with a durable fence while a lease is active."""
    policy = _task_wait_policy.get()
    task_id = str(task).strip() if task is not None else ""
    if policy is not None:
        register = _task_submission_register.get()
        if register is not None:
            # Replace the pre-submission unknown fence with the returned UPID.
            register(task_id, node)
        elif policy.on_task_start is not None:
            # Compatibility for policies that do not pre-register a submission.
            # Register before the first status request so a timeout, outage, or
            # process loss leaves a durable fence rather than only an in-memory
            # watcher.
            policy.on_task_start(task_id, node)
        if not task_id:
            raise ProxmoxError(
                f"PVE returned no usable task UPID for {node}"
            )
        try:
            result = basic_blocking_task_status(
                node,
                task_id,
                timeout_seconds=(
                    timeout_seconds
                    if timeout_seconds is not None
                    else policy.timeout_seconds
                ),
                wait_callback=policy.renew,
            )
        except PveTaskFailedError:
            # A non-OK exit status still proves that the task stopped.
            if policy.on_task_complete is not None:
                policy.on_task_complete(task_id, node)
            raise
        except Exception:
            # Timeout, outage, and unknown results deliberately leave the
            # durable fence in place.  Mark the wait inactive so a later
            # acquire can reconcile it without disturbing an active wait.
            if policy.on_task_unresolved is not None:
                policy.on_task_unresolved(task_id, node)
            raise
        if policy.on_task_complete is not None:
            policy.on_task_complete(task_id, node)
        return result

    if not task_id:
        raise ProxmoxError(f"PVE returned no usable task UPID for {node}")
    if always and timeout_seconds is None:
        return basic_blocking_task_status(node, task_id)
    if timeout_seconds is not None:
        return basic_blocking_task_status(
            node, task_id, timeout_seconds=timeout_seconds
        )
    return basic_blocking_task_status(node, task_id)


def _submit_and_wait(
    node: str,
    submit: Callable[[], Any],
    *,
    timeout_seconds: float | None = None,
    always: bool = True,
) -> Any:
    """Submit one PVE task with a durable pre-submission fence and bounded wait."""
    with _task_submission(node):
        task = submit()
        _wait_for_task(
            node, task, timeout_seconds=timeout_seconds, always=always
        )
    return task


class ProxmoxConnectionUnavailableError(ProxmoxError):
    """找不到機器，但有 PVE 連線列不出資源：無法判定機器是否還在。

    ``find_resource(strict=True)`` 專用。呼叫端（排程器）把它當成「略過這一輪、
    等連線恢復再判斷」，與 VMID 重複等其他 ``ProxmoxError`` 區分開來。
    """


# ``cluster.nextid`` is a hint, not a reservation.  Every backend worker can
# observe the same hint before the first worker's clone is visible in PVE, so
# the lock must live outside the Python process.  PostgreSQL advisory locks
# give us that cross-worker boundary without adding a migration or a stale
# lease table.  The thread lock is still useful for SQLite-based tests and
# keeps same-process callers from opening needless DB connections.
_VMID_ALLOCATION_LOCK_KEY = 0x534B594C4142564  # stable 64-bit PostgreSQL key
_vmid_allocation_thread_lock = threading.Lock()


@contextmanager
def vmid_allocation_lock(*, db_engine: Any | None = None) -> Iterator[None]:
    """Serialize VMID selection through the first PVE clone/create call.

    ``next_vmid()`` only inspects PVE and therefore must be called inside this
    context, which must remain held until the mutating PVE request returns.

    The lock is transaction-level (``pg_advisory_xact_lock``): SQLAlchemy opens
    a transaction on the first execute and rolls it back when the connection
    context exits, so the lock lives exactly as long as this context.  A
    session-level lock would be unsafe behind PgBouncer's transaction pooling
    (an unreleased lock would stay on the pooled server connection).  PostgreSQL
    also releases it if the worker dies; the SQLite/no-database path retains
    the process lock for unit-test callers.
    """
    with _vmid_allocation_thread_lock:
        if db_engine is None:
            from app.core.db import engine as resolved_engine
        else:
            resolved_engine = db_engine

        if resolved_engine.dialect.name != "postgresql":
            yield
            return

        connection_context = (
            resolved_engine.connect()
            if hasattr(resolved_engine, "connect")
            else nullcontext(resolved_engine)
        )
        with connection_context as connection:
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": _VMID_ALLOCATION_LOCK_KEY},
            )
            try:
                yield
            finally:
                try:
                    connection.rollback()
                except Exception:
                    # Closing the connection ends the transaction and releases
                    # the xact-level lock; do not mask the provisioning exception.
                    logger.warning(
                        "Failed to explicitly release VMID allocation lock",
                        exc_info=True,
                    )


# 從一般 CT（非 PVE 範本）複製時，PVE 會在來源加 ``disk`` 鎖直到磁碟複製完，
# 同一個來源同時複製第二台會直接失敗（CT is locked）。平台範本的 CT 母機不轉成
# PVE 範本，同一個來源的複製必須跨 worker 排隊；鍵為 (namespace, 來源 VMID)。
_CLONE_SOURCE_LOCK_NAMESPACE = 0x534B4C43
_clone_source_thread_lock = threading.Lock()


@contextmanager
def clone_source_lock(vmid: int, *, db_engine: Any | None = None) -> Iterator[None]:
    """同一個來源 CT 的複製逐一進行（交易層級 advisory lock，PgBouncer 安全）。"""
    if db_engine is None:
        from app.core.db import engine as resolved_engine
    else:
        resolved_engine = db_engine

    if resolved_engine.dialect.name != "postgresql":
        with _clone_source_thread_lock:
            yield
        return

    with resolved_engine.connect() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, :vmid)"),
            {"namespace": _CLONE_SOURCE_LOCK_NAMESPACE, "vmid": int(vmid)},
        )
        try:
            yield
        finally:
            try:
                connection.rollback()
            except Exception:
                # 關閉連線一樣會結束交易並釋放鎖；不蓋掉複製本身的例外
                logger.warning(
                    "Failed to explicitly release clone source lock for %s",
                    vmid,
                    exc_info=True,
                )


@dataclass(frozen=True)
class MonitoringSnapshot:
    """同一輪監控取樣的節點、資源與連線完成度。"""

    nodes: list[dict[str, Any]]
    resources: list[dict[str, Any]]
    failed_connections: int
    total_connections: int


def _connection_keys() -> list[int | None]:
    """回傳要彙總的連線 key 清單；尚未建立連線資料時退回單連線行為。"""
    connection_ids = list_enabled_connection_ids()
    if connection_ids:
        return list(connection_ids)
    return [None]


def list_connection_keys() -> list[int | None]:
    """``iter_connection_clients`` 會走的所有連線 key，連不上而被它略過的也在內。

    呼叫端拿它和實際交得出 client 的連線比對，找出這次被略過的連線。
    """
    return _connection_keys()


def iter_connection_clients():
    """Yield (connection_key, client) for every enabled connection.

    連不上的連線記 warning 後略過；全部失敗時 yield 不出任何項目，
    由呼叫端決定要視為空結果或錯誤。
    """
    for key in _connection_keys():
        try:
            yield key, get_proxmox_api(key)
        except Exception as exc:
            logger.warning(
                "Skipping unavailable Proxmox connection %s: %s", key, exc
            )


# ---------------------------------------------------------------------------
# Resource lookup
# ---------------------------------------------------------------------------


def _gather_per_connection(
    fetch: Callable[[Any], Iterable[dict]], *, what: str
) -> list[tuple[int | None, list[dict]]]:
    """對每個連線呼叫 ``fetch(client)``，回傳 (connection_key, 結果) 清單。

    單一連線失敗只記 warning 後略過；每個連線都失敗時才拋 ``ProxmoxError``。
    ``what`` 只用於 log 文字。
    """
    results: list[tuple[int | None, list[dict]]] = []
    errors: list[str] = []
    keys = _connection_keys()
    for key in keys:
        try:
            results.append((key, list(fetch(get_proxmox_api(key)))))
        except Exception as exc:
            errors.append(str(exc))
            logger.warning(
                "Failed to list %s for Proxmox connection %s: %s", what, key, exc
            )
    if errors and not results and len(errors) == len(keys):
        raise ProxmoxError(f"All Proxmox connections are unavailable. {errors[0]}")
    return results


# /cluster/resources 短暫快取：逐台迴圈（排程 tick、清單頁、拓撲）原本每台都重抓
# 整份清單，N 台就是 N×C 次。PVE 自己的 status 也是 pvestatd 約 10 秒更新一次，
# 幾秒的快取不會讓狀態明顯變舊。剛建立的機器由 find_resource 找不到時強制重抓，
# next_vmid 一律重抓，不會因快取漏看。
_CLUSTER_RESOURCES_TTL_SECONDS = 3.0
# 抓取期間一直持有：同時進來的呼叫排隊等同一份結果（single-flight）
_cluster_resources_lock = threading.Lock()


class _ClusterResourcesCache:
    refreshed_at: float = 0.0
    listed: list[tuple[int | None, list[dict]]] = []


class _LastSeenVmids:
    """每個連線最近一次成功列出的 VMID（含範本）。

    不隨 ``invalidate_cluster_resources_cache`` 清掉：某個連線暫時連不上時，
    next_vmid 仍照常配號，但要避開它上次列到的號碼，免得在別的叢集建出
    同號機器（之後兩邊都會因「VMID 出現在多個連線」而無法操作）。
    """

    by_connection: dict[int | None, frozenset[int]] = {}


def _remember_listed_vmids(listed: list[tuple[int | None, list[dict]]]) -> None:
    """呼叫端須持有 ``_cluster_resources_lock``。"""
    for key, vms in listed:
        vmids: set[int] = set()
        for vm in vms:
            try:
                vmids.add(int(vm["vmid"]))
            except (KeyError, TypeError, ValueError):
                continue
        _LastSeenVmids.by_connection[key] = frozenset(vmids)


def invalidate_cluster_resources_cache() -> None:
    with _cluster_resources_lock:
        _ClusterResourcesCache.refreshed_at = 0.0
        _ClusterResourcesCache.listed = []


def _raw_vms_by_connection(
    *, fresh: bool = False
) -> list[tuple[int | None, list[dict]]]:
    """Return (connection_key, resources) for every connection, without pool filtering.

    ``fresh=True`` 略過快取（需要確定看到最新機器清單的呼叫端用）。回傳的條目
    都是複本，呼叫端可以自由修改。
    """
    with _cluster_resources_lock:
        age = time.monotonic() - _ClusterResourcesCache.refreshed_at
        if fresh or age >= _CLUSTER_RESOURCES_TTL_SECONDS:
            _ClusterResourcesCache.listed = _gather_per_connection(
                lambda proxmox: proxmox.cluster.resources.get(type="vm"),
                what="resources",
            )
            _ClusterResourcesCache.refreshed_at = time.monotonic()
            _remember_listed_vmids(_ClusterResourcesCache.listed)
        listed = _ClusterResourcesCache.listed
    return [(key, [dict(vm) for vm in vms]) for key, vms in listed]


def list_connection_vms(connection_id: int | None) -> list[dict]:
    """單一連線的 ``/cluster/resources?type=vm``（不論啟用與否、不套 pool 篩選）。

    錯誤直接往上拋，由呼叫端決定如何處理。
    """
    return list(get_proxmox_api(connection_id).cluster.resources.get(type="vm"))


def find_vmid_on_connections(
    vmid: int, connection_ids: Iterable[int | None]
) -> tuple[int | None, dict] | None:
    """逐一詢問給定的連線（不套 pool 篩選），回傳第一個 vmid 相符的 (連線, 條目)。

    用於「確認機器真的不在任何 PVE 上」：呼叫端應傳入所有連線（含停用中的）。
    本模組沒有 DB session，因此連線清單由呼叫端提供。任何一個連線列不出清單
    都丟 ``ProxmoxError``（訊息含連線 id），因為那條連線上可能還有這台機器；
    vmid 不是整數的條目略過。
    """
    for connection_id in connection_ids:
        try:
            vms = list_connection_vms(connection_id)
        except Exception as exc:
            raise ProxmoxError(
                f"Proxmox connection {connection_id} could not be listed: {exc}"
            ) from exc
        for vm in vms:
            try:
                matched = int(vm.get("vmid")) == vmid
            except (TypeError, ValueError):
                continue
            if matched:
                return connection_id, vm
    return None


def _raw_vms(*, fresh: bool = False) -> list[dict]:
    """Return all resources of type vm across all connections, without pool filtering."""
    return [vm for _key, vms in _raw_vms_by_connection(fresh=fresh) for vm in vms]


def _in_own_pool(connection_key: int | None, vms: Iterable[dict]) -> list[dict]:
    """只留下該連線自己 pool 內的條目（pool 名稱是每個連線各自的設定）。"""
    pool = get_proxmox_settings(connection_key).pool_name
    return [vm for vm in vms if vm.get("pool") == pool]


def _pool_vms(*, fresh: bool = False) -> list[dict]:
    """Return vm resources inside each connection's own pool.

    pool 名稱是每個連線（叢集）自己的設定，因此比對必須逐連線進行，
    不能用單一 pool 名稱去篩全部連線的資源。
    """
    matched: list[dict] = []
    for key, vms in _raw_vms_by_connection(fresh=fresh):
        matched.extend(_in_own_pool(key, vms))
    return matched


def _single_match(matches: list[dict], vmid: int) -> dict | None:
    """多連線下同一 VMID 出現在多個叢集時不能猜：回第一筆可能操作到別人的機器。"""
    if len(matches) > 1:
        nodes = ", ".join(str(r.get("node")) for r in matches)
        raise ProxmoxError(
            f"VMID {vmid} exists on multiple Proxmox connections ({nodes}); "
            "refusing to guess which one is meant."
        )
    return matches[0] if matches else None


def find_resource(vmid: int, *, strict: bool = False) -> dict:
    """Find any resource (qemu or lxc) by VMID in its connection's pool.

    預設（``strict=False``）會略過連不上的連線，只要還有一個連線答得出來，
    那些連線上的機器就會被當成 ``NotFoundError``。

    ``strict=True`` 給「NotFound 代表機器被刪了」的呼叫端（例如排程器）：
    找不到且有連線列不出清單（含全部連線都失敗）時改丟
    ``ProxmoxConnectionUnavailableError``，只有每個連線都列得到才回
    ``NotFoundError``。同一 VMID 出現在多個連線時兩種模式都丟一般的
    ``ProxmoxError``（不是連線問題，重試也不會好）。
    """
    if not strict:
        found = _single_match([r for r in _pool_vms() if r["vmid"] == vmid], vmid)
        if found is None:
            # 快取裡沒有可能只是剛建立：重抓一次再下結論
            found = _single_match(
                [r for r in _pool_vms(fresh=True) if r["vmid"] == vmid], vmid
            )
        if found is None:
            raise NotFoundError(f"Resource {vmid} not found")
        return found

    connection_keys = _connection_keys()

    def _match(listed: list[tuple[int | None, list[dict]]]) -> dict | None:
        return _single_match(
            [
                vm
                for key, vms in listed
                for vm in _in_own_pool(key, vms)
                if vm.get("vmid") == vmid
            ],
            vmid,
        )

    def _list(*, fresh: bool) -> list[tuple[int | None, list[dict]]]:
        try:
            return _raw_vms_by_connection(fresh=fresh)
        except ProxmoxError as exc:  # 全部連線都失敗
            raise ProxmoxConnectionUnavailableError(str(exc)) from exc

    listed = _list(fresh=False)
    found = _match(listed)
    if found is None:
        # 「找不到」會被當成機器已刪除，一定要以最新清單判斷
        listed = _list(fresh=True)
        found = _match(listed)
    if found is not None:
        return found
    listed_keys = {key for key, _vms in listed}
    unreachable = [key for key in connection_keys if key not in listed_keys]
    if unreachable:
        raise ProxmoxConnectionUnavailableError(
            f"Resource {vmid} not found while Proxmox connection(s) "
            f"{unreachable} are unavailable"
        )
    raise NotFoundError(f"Resource {vmid} not found")


def find_lxc(vmid: int) -> dict:
    """Find an LXC container by VMID in its connection's pool."""
    def _match(vms: list[dict]) -> dict | None:
        return _single_match(
            [r for r in vms if r["vmid"] == vmid and r["type"] == "lxc"], vmid
        )

    found = _match(_pool_vms())
    if found is None:
        found = _match(_pool_vms(fresh=True))
    if found is None:
        raise NotFoundError(f"LXC container {vmid} not found")
    return found


def list_all_resources() -> list[dict]:
    """Return all cluster resources of type vm in each connection's pool."""
    return _pool_vms()


def list_all_resources_by_vmid() -> dict[int, dict]:
    """vmid → cluster/resources 條目（單次 PVE 呼叫；治理／反挖礦掃描共用）。"""
    return {
        int(r["vmid"]): r
        for r in list_all_resources()
        if r.get("vmid") is not None
    }


def list_nodes() -> list[dict]:
    """Return all nodes across all connections."""
    return [
        node
        for _key, nodes in _gather_per_connection(
            lambda proxmox: proxmox.nodes.get(), what="nodes"
        )
        for node in nodes
    ]


def collect_monitoring_snapshot() -> MonitoringSnapshot:
    """以每個連線一次取回 nodes/resources，供監控讀模型使用。

    ``list_nodes`` 與 ``list_all_resources`` 各自查詢時，可能在兩次呼叫間
    得到不同的連線可用性；監控需要知道這一輪是否只拿到部分叢集資料，
    因此在同一個 connection client 上完成兩項取樣並保留失敗數。
    """
    nodes: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    failures: list[str] = []
    keys = _connection_keys()

    for key in keys:
        try:
            proxmox = get_proxmox_api(key)
            nodes.extend(proxmox.nodes.get())
            raw_resources = list(proxmox.cluster.resources.get(type="vm"))
            pool_name = get_proxmox_settings(key).pool_name
            resources.extend(
                resource
                for resource in raw_resources
                if resource.get("pool") == pool_name
            )
        except Exception as exc:
            failures.append(str(exc))
            logger.warning(
                "Failed to collect monitoring snapshot for Proxmox connection %s: %s",
                key,
                exc,
            )

    if failures and not nodes and not resources and len(failures) == len(keys):
        raise ProxmoxError(
            f"All Proxmox connections are unavailable. {failures[0]}"
        )

    return MonitoringSnapshot(
        nodes=nodes,
        resources=resources,
        failed_connections=len(failures),
        total_connections=len(keys),
    )


def admin_disabled_node_names() -> set[str]:
    """讀取被管理員停用的節點名稱；DB 讀取失敗時不過濾（fail-open）。

    placement advisor 與節點挑選共用同一份判斷。
    """
    try:
        from sqlmodel import Session

        from app.core.db import engine
        from app.repositories.proxmox_node import get_disabled_node_names

        with Session(engine) as session:
            return get_disabled_node_names(session)
    except Exception:
        # fail-open 是刻意的，但必須留下痕跡：這段期間停用中的節點也會被挑去建機
        logger.error(
            "Unable to read admin-disabled Proxmox nodes; not filtering any node",
            exc_info=True,
        )
        return set()


def get_available_nodes() -> list[dict]:
    """Return online nodes first, or all nodes if status data is unavailable.

    管理員停用的節點一律排除（停用＝不接收新 VM）。
    """
    disabled = admin_disabled_node_names()
    nodes = [
        node for node in list_nodes()
        if str(node.get("node") or node.get("name") or "") not in disabled
    ]
    online_nodes = [node for node in nodes if node.get("status") == "online"]
    return online_nodes or nodes


def _default_node_candidates() -> list[str]:
    """各連線自己設定的預設節點，預設連線優先。"""
    candidates: list[str] = []
    for key in _connection_keys():
        try:
            default_node = get_proxmox_settings(key).default_node
        except Exception as exc:
            logger.warning(
                "Unable to read default node for Proxmox connection %s: %s", key, exc
            )
            continue
        if default_node and default_node not in candidates:
            candidates.append(default_node)
    return candidates


def pick_target_node(preferred_node: str | None = None) -> str:
    """Pick a usable target node, preferring an explicitly requested one.

    Priority: preferred_node > 各連線的 default_node（預設連線優先） > nodes[0]
    """
    nodes = get_available_nodes()
    if not nodes:
        raise ProxmoxError("No Proxmox nodes are available")

    candidates = [preferred_node] if preferred_node else _default_node_candidates()
    for candidate in candidates:
        for node in nodes:
            node_name = node.get("node") or node.get("name")
            if node_name == candidate:
                return node_name
    if candidates:
        logger.warning(
            "Preferred node(s) %s not found or offline; falling back to first available node",
            ", ".join(candidates),
        )

    selected = nodes[0].get("node") or nodes[0].get("name")
    if not selected:
        raise ProxmoxError("No usable Proxmox node name was returned")
    return selected


def list_node_storages(node: str) -> list[dict]:
    """Return storages visible on a node."""
    proxmox = get_proxmox_api_for_node(node)
    return proxmox.nodes(node).storage.get()


def _storage_name(storage: dict) -> str | None:
    return storage.get("storage") or storage.get("id")


def _storage_is_enabled(storage: dict) -> bool:
    enabled = storage.get("enabled")
    if enabled is None:
        return storage.get("disable") not in (1, "1", True, "true")
    return enabled not in (0, "0", False, "false")


def _storage_is_active(storage: dict) -> bool:
    active = storage.get("active")
    if active is None:
        return storage.get("status") != "disabled"
    return active not in (0, "0", False, "false")


def _storage_supports_content(storage: dict, required_content: str) -> bool:
    content = storage.get("content")
    if not content:
        return True
    supported = {part.strip() for part in str(content).split(",") if part.strip()}
    return required_content in supported


def resolve_target_storage(
    node: str,
    requested_storage: str | None,
    *,
    required_content: Literal["images", "rootdir"],
) -> str:
    """Pick a usable storage on a node, falling back when the requested one is unavailable."""
    storages = list_node_storages(node)
    compatible = [
        storage
        for storage in storages
        if _storage_is_enabled(storage)
        and _storage_is_active(storage)
        and _storage_supports_content(storage, required_content)
    ]

    if requested_storage:
        for storage in compatible:
            if _storage_name(storage) == requested_storage:
                return requested_storage

        logger.warning(
            "Storage %s is unavailable on node %s for content %s; attempting fallback",
            requested_storage,
            node,
            required_content,
        )

    if compatible:
        fallback = _storage_name(compatible[0])
        if fallback:
            return fallback

    available_names = [
        name
        for storage in storages
        if (name := _storage_name(storage))
    ]
    raise BadRequestError(
        "No enabled Proxmox storage is available on "
        f"node '{node}' for content '{required_content}'. "
        f"Requested storage: {requested_storage!r}. "
        f"Node storages: {', '.join(available_names) if available_names else 'none'}."
    )


def platform_template_vmids(*, db_engine: Any | None = None) -> set[int]:
    """平台範本（ready／updating）的 VMID。

    平台範本在 PVE 端不轉換，母機維持一般關機的 VM／CT（template=0）；
    範本身分以 DB 為準。先前轉成 PVE 範本的舊範本仍以 template=1 認得。

    資源回收桶裡的範本也算：母機還在 PVE 上，少了這層身分它會被當成一般機器
    列出來，可以開機、可以刪。
    """
    from sqlmodel import Session, col, select

    from app.models import VMTemplate, VMTemplateStatus
    from app.models.trash import with_trashed

    if db_engine is None:
        from app.core.db import engine as db_engine

    with Session(db_engine) as session:
        rows = session.exec(
            with_trashed(
                select(VMTemplate.pve_vmid).where(
                    col(VMTemplate.status).in_(
                        [VMTemplateStatus.ready, VMTemplateStatus.updating]
                    )
                )
            )
        ).all()
    return {int(vmid) for vmid in rows}


def trashed_template_vmids(*, db_engine: Any | None = None) -> set[int]:
    """資源回收桶裡的範本的 VMID。

    這些母機仍算範本（``platform_template_vmids`` 會列進去，才不會被當成一般機器），
    但不能再當來源：找範本與列範本的地方都要扣掉它們，否則回收桶裡的範本照樣
    出現在申請表單、照樣被拿去克隆。
    """
    from sqlmodel import Session, col, select

    from app.models import VMTemplate
    from app.models.trash import with_trashed

    if db_engine is None:
        from app.core.db import engine as db_engine

    with Session(db_engine) as session:
        rows = session.exec(
            with_trashed(
                select(VMTemplate.pve_vmid).where(
                    col(VMTemplate.trashed_at).is_not(None)
                )
            )
        ).all()
    return {int(vmid) for vmid in rows}


def _is_template_guest(vm: dict[str, Any], platform_vmids: set[int]) -> bool:
    return vm.get("template") == 1 or int(vm["vmid"]) in platform_vmids


def find_vm_template(template_id: int) -> dict[str, Any]:
    """Find a template guest (PVE template or platform template) by VMID in its pool.

    資源回收桶裡的範本找不到：這是所有以 VMID 克隆的路徑共用的入口，擋在這裡
    回收桶裡的範本就不會被拿去建機。
    """
    if template_id in trashed_template_vmids():
        raise NotFoundError(f"VM template {template_id} not found")
    platform_vmids = platform_template_vmids()
    for vm in _pool_vms():
        if vm["vmid"] == template_id and _is_template_guest(vm, platform_vmids):
            return vm
    raise NotFoundError(f"VM template {template_id} not found")


# ---------------------------------------------------------------------------
# Node helper — dispatches qemu / lxc transparently
# ---------------------------------------------------------------------------


def _resource_api(node: str, vmid: int, resource_type: ResourceType):
    """Return the proxmoxer node resource handle (qemu or lxc)."""
    proxmox = get_proxmox_api_for_node(node)
    if resource_type == "qemu":
        return proxmox.nodes(node).qemu(vmid)
    return proxmox.nodes(node).lxc(vmid)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def get_config(
    node: str, vmid: int, resource_type: ResourceType, *, current: bool = False
) -> dict:
    """GET /nodes/{node}/{type}/{vmid}/config

    預設回傳的是「含 pending 的設定」：執行中的機器若有尚未生效的變更
    （例如改了 cores 但還沒重開機），拿到的會是那個尚未生效的值。
    ``current=True`` 改要實際生效中的值。
    """
    api = _resource_api(node, vmid, resource_type).config
    return api.get(current=1) if current else api.get()


def update_config(
    node: str, vmid: int, resource_type: ResourceType, **params
) -> None:
    """PUT /nodes/{node}/{type}/{vmid}/config"""
    _resource_api(node, vmid, resource_type).config.put(**params)


def list_storage_content(
    node: str, storage: str, content: str | None = None
) -> list[dict]:
    """GET /nodes/{node}/storage/{storage}/content（可用 content=iso 過濾）"""
    api = get_proxmox_api_for_node(node).nodes(node).storage(storage).content
    items = api.get(content=content) if content else api.get()
    return list(items or [])


def list_iso_images(node: str) -> list[dict]:
    """列出該節點 ISO 儲存區上的 ISO 映像（儲存區取自該節點所屬連線的設定）。"""
    iso_storage = get_proxmox_settings_for_node(node).iso_storage
    if not iso_storage:
        return []
    return [
        item
        for item in list_storage_content(node, iso_storage, "iso")
        if str(item.get("content") or "iso") == "iso"
    ]


# ---------------------------------------------------------------------------
# Control (start / stop / reboot / shutdown / reset)
# ---------------------------------------------------------------------------

# 電源動作 → 該資源「應該」處於的開機狀態；onboot 跟著它走，不開放使用者自行設定：
# 主機重開後只把本來就該開著的機器拉起來，關掉／暫停的機器不會偷偷復活。
_ONBOOT_BY_ACTION: dict[str, int] = {
    "start": 1,
    "resume": 1,
    "reboot": 1,
    "reset": 1,
    "stop": 0,
    "shutdown": 0,
    "suspend": 0,
}


def sync_onboot(
    node: str, vmid: int, resource_type: ResourceType, action: str
) -> None:
    """依電源動作把 guest config 的 ``onboot`` 對齊到應有狀態（best-effort）。

    寫入失敗（例如 guest 被 backup/snapshot 鎖住）只記 warning，不能讓
    已成功送出的電源動作跟著報錯；下一次開關機會再對齊一次。
    """
    onboot = _ONBOOT_BY_ACTION.get(action)
    if onboot is None:
        return
    try:
        update_config(node, vmid, resource_type, onboot=onboot)
    except Exception as exc:
        logger.warning(
            "Failed to sync onboot=%s for %s %s on %s after %s: %s",
            onboot, resource_type, vmid, node, action, exc,
        )


def control(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    action: str,
    *,
    wait_timeout_seconds: float | None = None,
) -> None:
    """Execute a power action on a resource.

    ``wait_timeout_seconds`` 有值時阻塞等待 PVE 任務結束：任務失敗拋
    ``ProxmoxError``（訊息含 task log tail，可辨識 vGPU 開機失敗等原因），
    逾時拋 ``TimeoutError``（任務在 PVE 端照跑）。預設 fire-and-forget。

    電源動作送出成功後會順手把 ``onboot`` 對齊（start/resume/reboot/reset → 1，
    stop/shutdown/suspend → 0），見 :func:`sync_onboot`。
    """
    policy = _task_wait_policy.get()
    with _task_submission(node):
        upid = getattr(_resource_api(node, vmid, resource_type).status, action).post()
        task_id = str(upid).strip() if upid is not None else ""
        if not task_id:
            if wait_timeout_seconds is not None or policy is not None:
                _wait_for_task(
                    node,
                    "",
                    timeout_seconds=wait_timeout_seconds,
                    always=True,
                )
            raise ProxmoxError(
                f"PVE returned no UPID for {resource_type} {vmid} {action}"
            )
        if wait_timeout_seconds is not None or policy is not None:
            _wait_for_task(
                node,
                task_id,
                timeout_seconds=wait_timeout_seconds,
                always=True,
            )
    if policy is not None and _ONBOOT_BY_ACTION.get(action) is not None:
        # The final poll can race with a replacement lease.  Recheck and renew
        # ownership immediately before the post-task configuration write.
        policy.renew()
    sync_onboot(node, vmid, resource_type, action)


def get_status(node: str, vmid: int, resource_type: ResourceType) -> dict:
    """GET /nodes/{node}/{type}/{vmid}/status/current"""
    return _resource_api(node, vmid, resource_type).status.current.get()


# 開機類 task 跑完前 QEMU 的 QMP 可能還沒就緒（GPU 直通機要先配置並鎖定整段
# 記憶體），這時開 vncproxy 會 ``set_password`` 逾時；cluster/resources 卻早已
# 回報 running，所以要另外看節點上進行中的 task。
BOOT_TASK_TYPES = frozenset({"qmstart", "qmreboot", "vzstart", "vzreboot"})


def list_booting_vmids(nodes: Iterable[str]) -> set[int]:
    """回傳指定節點上開機 task 仍在進行中的 VMID。

    查的是各節點自己的 ``tasks?source=active``（權威、即時），而不是
    ``cluster/tasks``（經 pmxcfs 同步，剛開機的前幾秒可能還沒出現）。
    查不到的節點記 warning 後略過，視為沒有開機中的機器。
    """
    booting: set[int] = set()
    for node in sorted({n for n in nodes if n}):
        try:
            tasks = get_proxmox_api_for_node(node).nodes(node).tasks.get(
                source="active"
            )
        except Exception as exc:
            logger.warning("Failed to list active tasks on node %s: %s", node, exc)
            continue
        for task in tasks or []:
            if task.get("type") not in BOOT_TASK_TYPES:
                continue
            try:
                booting.add(int(task.get("id")))
            except (TypeError, ValueError):
                continue
    return booting


# ---------------------------------------------------------------------------
# Main disk（平台管理大小的那顆磁碟）
# ---------------------------------------------------------------------------

_QEMU_BOOT_DISK_KEYS = ("scsi0", "virtio0", "sata0", "ide0")


def qemu_boot_disk(config: dict[str, Any]) -> tuple[str, str] | None:
    """qemu config 的開機磁碟 (key, 原始設定字串)；找不到回 None。

    先看 ``bootdisk``，沒有再依 scsi0 → virtio0 → sata0 → ide0 取第一個。
    轉範本偵測磁碟大小、克隆後調整磁碟與規格調整都用同一套判斷。
    """
    bootdisk = str(config.get("bootdisk") or "")
    if bootdisk and config.get(bootdisk):
        return bootdisk, str(config[bootdisk])
    for key in _QEMU_BOOT_DISK_KEYS:
        if config.get(key):
            return key, str(config[key])
    return None


def main_disk(
    config: dict[str, Any], resource_type: ResourceType
) -> tuple[str, str] | None:
    """機器的主磁碟 (key, 原始設定字串)：VM 是開機磁碟、LXC 是 rootfs。

    「目前磁碟大小」、磁碟所在的儲存區與要放大的磁碟必須是同一顆，一律從
    這裡取。VM 的開機磁碟不一定是 scsi0（Windows 沒裝 VirtIO 驅動時常見
    sata0／ide0），寫死 scsi0 會讀不到大小、resize 時 PVE 也找不到磁碟。
    """
    if resource_type == "lxc":
        rootfs = config.get("rootfs")
        return ("rootfs", str(rootfs)) if rootfs else None
    return qemu_boot_disk(config)


def main_disk_key(node: str, vmid: int, resource_type: ResourceType) -> str | None:
    """要放大的磁碟 key：LXC 一律 rootfs，VM 讀實際生效的 config 找開機磁碟。

    VM 找不到開機磁碟時回 None，由呼叫端決定怎麼報錯 —— 不要改猜 scsi0。
    """
    if resource_type == "lxc":
        return "rootfs"
    config = get_config(node, vmid, resource_type, current=True)
    disk = main_disk(config, resource_type)
    return disk[0] if disk else None


# ---------------------------------------------------------------------------
# Disk resize
# ---------------------------------------------------------------------------


def resize_disk(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    disk: str,
    size: str,
) -> str:
    """PUT /nodes/{node}/{type}/{vmid}/resize and cover its UPID."""
    task = _submit_and_wait(
        node,
        lambda: _resource_api(node, vmid, resource_type).resize.put(
            disk=disk, size=size
        ),
    )
    return str(task).strip() if task is not None else ""


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------

# PVE 快照名稱格式（pve-configid，2～40 字）。名稱會被 proxmoxer 當成 URL 路徑
# 片段，requests/urllib3 又會消去 dot segment：不先驗證的話 snapname=".." 會讓
# DELETE .../snapshot/.. 變成 DELETE /nodes/{node}/{type}/{vmid}，直接刪掉整台機器。
_SNAPNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,39}$")


def _validate_snapname(snapname: object) -> None:
    if not isinstance(snapname, str) or not _SNAPNAME_RE.fullmatch(snapname):
        raise BadRequestError(f"Invalid snapshot name: {snapname!r}")


def has_snapshot_feature(node: str, vmid: int, resource_type: ResourceType) -> bool:
    """GET /nodes/{node}/{type}/{vmid}/feature?feature=snapshot

    PVE 依這台機器「目前」所有磁碟（VM 的 scsi/virtio/efidisk/tpmstate…、
    LXC 的 rootfs/mp*）所在 storage 與格式判斷能否做快照，和它自己在建立
    快照前做的檢查是同一套；例如 LVM（非 thin）、目錄型 storage 上的 raw
    磁碟、已轉成範本的機器都會回 hasFeature=0。VM 與 LXC 都有這支端點。
    """
    result = _resource_api(node, vmid, resource_type).feature.get(feature="snapshot")
    if not isinstance(result, dict):
        return False
    return bool(result.get("hasFeature"))


def list_snapshots(node: str, vmid: int, resource_type: ResourceType) -> list:
    return _resource_api(node, vmid, resource_type).snapshot.get()


def create_snapshot(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    wait_timeout_seconds: float | None = None,
    **params,
) -> str:
    _validate_snapname(params.get("snapname"))
    return _submit_and_wait(
        node,
        lambda: _resource_api(node, vmid, resource_type).snapshot.post(**params),
        timeout_seconds=wait_timeout_seconds,
    )


def delete_snapshot(
    node: str, vmid: int, resource_type: ResourceType, snapname: str
) -> str:
    _validate_snapname(snapname)
    return _submit_and_wait(
        node,
        lambda: _resource_api(node, vmid, resource_type).snapshot(snapname).delete(),
    )


def rollback_snapshot(
    node: str, vmid: int, resource_type: ResourceType, snapname: str
) -> str:
    _validate_snapname(snapname)
    return _submit_and_wait(
        node,
        lambda: _resource_api(
            node, vmid, resource_type
        ).snapshot(snapname).rollback.post(),
    )


# ---------------------------------------------------------------------------
# Backups (vzdump)
# ---------------------------------------------------------------------------

BackupMode = Literal["snapshot", "suspend", "stop"]


def storage_accepts_backups(node: str, storage: str) -> bool:
    """這個節點上是否看得到名為 ``storage``、已啟用、在線且可放備份的 storage。"""
    for item in list_node_storages(node):
        if _storage_name(item) != storage:
            continue
        content = {
            part.strip() for part in str(item.get("content") or "").split(",")
        }
        return (
            _storage_is_enabled(item)
            and _storage_is_active(item)
            and "backup" in content
        )
    return False


def list_backups(node: str, storage: str, vmid: int) -> list[dict]:
    """GET /nodes/{node}/storage/{storage}/content?content=backup&vmid={vmid}

    回傳這個 storage 上屬於該 VMID 的**所有**備份（含機構自己排程的備份），
    每筆有 volid／ctime／size／format／subtype，另有選填的 notes／protected。
    哪些算「SkyLab 建的」由 service 層依 notes 標記判斷。
    """
    api = get_proxmox_api_for_node(node).nodes(node).storage(storage).content
    return list(api.get(content="backup", vmid=vmid) or [])


def create_backup(
    node: str,
    vmid: int,
    storage: str,
    *,
    mode: BackupMode,
    notes: str,
    wait_timeout_seconds: float | None = None,
) -> str:
    """POST /nodes/{node}/vzdump：對單一機器做一次備份並等它完成。

    - ``protected=1``：這份備份不參與 storage／PBS 的 prune。備份 storage 常與
      機構排程備份共用，不保護的話使用者的還原點會被排程的保留策略清掉，也會
      佔掉排程備份的保留名額。
    - ``remove=0``：這次備份不觸發 prune，不會順手刪掉同一台機器的其他備份。
    - ``notes-template`` 裡的反斜線與 ``{{…}}`` 會被 PVE 展開，呼叫端要先清掉。
    """
    params: dict[str, Any] = {
        "vmid": str(vmid),
        "storage": storage,
        "mode": mode,
        "compress": "zstd",
        "protected": 1,
        "remove": 0,
        "notes-template": notes,
    }
    return _submit_and_wait(
        node,
        lambda: get_proxmox_api_for_node(node).nodes(node).vzdump.post(**params),
        timeout_seconds=wait_timeout_seconds,
    )


def restore_backup(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    volid: str,
    *,
    storage: str | None = None,
    unprivileged: bool | None = None,
    wait_timeout_seconds: float | None = None,
) -> str:
    """以備份覆蓋還原同一個 VMID（機器必須已關機）。

    - VM：POST /nodes/{node}/qemu，``archive`` + ``force=1``；不帶 storage，磁碟回到
      備份設定檔裡記的原 storage。
    - LXC：POST /nodes/{node}/lxc，``ostemplate`` + ``restore=1`` + ``force=1``。LXC
      還原不帶 storage 時 PVE 一律放到 ``local``，所以呼叫端要傳目前 rootfs 所在
      的 storage。``unprivileged`` 也要明確帶：非 root 的 API 帳號還原時 PVE 不會
      沿用備份裡的設定，不帶的話非特權容器可能被還原成特權容器。
    """
    proxmox = get_proxmox_api_for_node(node)

    def submit() -> Any:
        if resource_type == "qemu":
            return proxmox.nodes(node).qemu.post(
                vmid=vmid, archive=volid, force=1
            )
        params: dict[str, Any] = {
            "vmid": vmid,
            "ostemplate": volid,
            "restore": 1,
            "force": 1,
        }
        if storage:
            params["storage"] = storage
        if unprivileged is not None:
            params["unprivileged"] = 1 if unprivileged else 0
        return proxmox.nodes(node).lxc.post(**params)

    try:
        task = _submit_and_wait(
            node, submit, timeout_seconds=wait_timeout_seconds, always=True
        )
    finally:
        # 還原會重建機器：成功或半途失敗，快取的叢集清單都不可信
        invalidate_cluster_resources_cache()
    return task


def delete_backup(
    node: str,
    storage: str,
    volid: str,
    *,
    wait_timeout_seconds: float | None = 300.0,
) -> None:
    """DELETE /nodes/{node}/storage/{storage}/content/{volid}

    ``volid`` 會成為 URL 路徑的一部分，呼叫端只能傳 ``list_backups`` 回來的值，
    不可直接轉送使用者輸入。受保護的備份要先解除保護才刪得掉。
    """
    volume = get_proxmox_api_for_node(node).nodes(node).storage(storage).content(volid)
    try:
        volume.put(protected=0)
    except Exception:
        # 本來就沒保護、或 storage 不支援保護旗標：直接往下刪，刪不掉再報錯
        logger.debug("Could not clear protection on backup %s", volid, exc_info=True)
    with _task_submission(node):
        result = volume.delete()
        task_id = result.strip() if isinstance(result, str) else ""
        if _task_wait_policy.get() is not None or task_id:
            # Inside a lease an empty/unknown result is fenced and rejected, never
            # silently treated as a completed deletion.
            _wait_for_task(
                node, task_id, timeout_seconds=wait_timeout_seconds, always=True
            )
        elif result is not None:
            raise ProxmoxError("PVE returned an unknown backup deletion task")


# ---------------------------------------------------------------------------
# Offline migration (same cluster)
# ---------------------------------------------------------------------------


def migrate_vm(
    node: str,
    vmid: int,
    target: str,
    *,
    with_local_disks: bool,
    targetstorage: str | None = None,
    timeout_seconds: float,
) -> None:
    """POST /nodes/{node}/qemu/{vmid}/migrate：把關機的 VM 離線搬到同叢集的 ``target``。

    - 一律 ``online=0``；機器要先關機，不做線上搬移。
    - ``with_local_disks``：磁碟在節點本機 storage 時要帶，PVE 才會連磁碟一起複製；
      ``targetstorage`` 有值時磁碟放到目標節點的這個 storage。
    - 等待照 ``restore_backup``：任務失敗時 ``basic_blocking_task_status`` 拋的
      ``ProxmoxError`` 已含 UPID 與 exitstatus，原樣往上拋；逾時（``TimeoutError``）
      轉成 ``ProxmoxError``。逾時不會取消 PVE 端的任務，機器可能還在搬。
    """
    params: dict[str, Any] = {"target": target, "online": 0}
    if with_local_disks:
        params["with-local-disks"] = 1
    if targetstorage:
        params["targetstorage"] = targetstorage
    try:
        with _task_submission(node):
            task = _resource_api(node, vmid, "qemu").migrate.post(**params)
            try:
                _wait_for_task(
                    node, task, timeout_seconds=timeout_seconds, always=True
                )
            except TimeoutError as exc:
                raise ProxmoxError(
                    f"Migration of VM {vmid} from {node} to {target} (task {task}) "
                    f"did not finish: {exc}"
                ) from exc
    finally:
        # 搬移會改機器所在的節點：成功或半途失敗，快取的叢集清單都不可信
        invalidate_cluster_resources_cache()


def migrate_precheck(node: str, vmid: int, target: str) -> dict:
    """GET /nodes/{node}/qemu/{vmid}/migrate?target=…：PVE 的搬移前檢查，原樣回傳。"""
    return _resource_api(node, vmid, "qemu").migrate.get(target=target)


# ---------------------------------------------------------------------------
# RRD stats
# ---------------------------------------------------------------------------


def get_rrd_data(
    node: str, vmid: int, resource_type: ResourceType, timeframe: str
) -> list[dict]:
    return _resource_api(node, vmid, resource_type).rrddata.get(timeframe=timeframe)


def get_node_rrd_data(node: str, timeframe: str) -> list[dict]:
    """GET /nodes/{node}/rrddata"""
    proxmox = get_proxmox_api_for_node(node)
    return proxmox.nodes(node).rrddata.get(timeframe=timeframe)


# ---------------------------------------------------------------------------
# Delete resource
# ---------------------------------------------------------------------------


def delete_resource(
    node: str, vmid: int, resource_type: ResourceType, **params
) -> str:
    with _task_submission(node):
        task = _resource_api(node, vmid, resource_type).delete(**params)
        try:
            _wait_for_task(node, task, always=True)
        finally:
            invalidate_cluster_resources_cache()
    return task


# ---------------------------------------------------------------------------
# IP address
# ---------------------------------------------------------------------------


_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")


def _is_usable_ipv4(ip: str) -> bool:
    """過濾 loopback、link-local、multicast 等不可用的 IPv4 位址。

    改用 ``ipaddress`` 實際解析：字串前綴比對擋不掉 ``0.0.0.1``、
    ``224.x``（multicast）、``240.x``（reserved）這類位址，也會把
    ``127.0.0.1/8`` 之外寫法不同的 loopback 漏掉。解析不了就當作不可用。
    """
    if not ip:
        return False
    try:
        addr = ipaddress.IPv4Address(ip.strip())
    except (ipaddress.AddressValueError, ValueError):
        return False
    return not (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
        # 0.0.0.0/8（RFC 1122 this network）：is_unspecified 只涵蓋 0.0.0.0 一個位址
        or addr in _THIS_NETWORK
    )


def get_ip_address(node: str, vmid: int, resource_type: ResourceType) -> str | None:
    """取得 VM 的 IP 位址，掃描全部網卡（跳過 loopback / link-local）。"""
    proxmox = get_proxmox_api_for_node(node)
    try:
        if resource_type == "lxc":
            interfaces = proxmox.nodes(node).lxc(vmid).interfaces.get()
            for iface in interfaces or []:
                if iface.get("name") == "lo":
                    continue
                inet = iface.get("inet")
                if inet:
                    ip = inet.split("/")[0]
                    if _is_usable_ipv4(ip):
                        return ip
        else:
            network_info = (
                proxmox.nodes(node)
                .qemu(vmid)("agent")("network-get-interfaces")
                .get()
            )
            if network_info and "result" in network_info:
                for iface in network_info["result"]:
                    if iface.get("name") == "lo":
                        continue
                    for ip_entry in iface.get("ip-addresses", []):
                        if ip_entry.get("ip-address-type") == "ipv4":
                            ip = ip_entry.get("ip-address", "")
                            if _is_usable_ipv4(ip):
                                return ip
    except Exception as e:
        logger.debug(f"Failed to get IP for VMID {vmid}: {e}")
    return None


# ---------------------------------------------------------------------------
# Current specs (parsed from config)
# ---------------------------------------------------------------------------


def get_current_specs(node: str, vmid: int, resource_type: ResourceType) -> dict:
    """Returns {"cpu": int|None, "memory": int|None, "disk": int|None}.

    讀實際生效值（current=1），規格調整申請的「目前規格」才不會抄到
    尚未生效的 pending 設定。
    """
    config = get_config(node, vmid, resource_type, current=True)

    current_cpu = config.get("cores") or config.get("cpus")
    current_memory = config.get("memory")
    current_disk = None

    disk = main_disk(config, resource_type)
    if disk is not None and "size=" in disk[1]:
        size_str = disk[1].split("size=")[1].split(",")[0].split(")")[0]
        if size_str.endswith("G"):
            current_disk = int(size_str[:-1])

    return {"cpu": current_cpu, "memory": current_memory, "disk": current_disk}


# ---------------------------------------------------------------------------
# LXC creation
# ---------------------------------------------------------------------------


def create_lxc(node: str, **config) -> str:
    """Create an LXC container and wait for the task to finish. Returns UPID."""
    proxmox = get_proxmox_api_for_node(node)
    with _task_submission(node):
        task = proxmox.nodes(node).lxc.create(**config)
        try:
            _wait_for_task(node, task, always=True)
        finally:
            invalidate_cluster_resources_cache()
    return task


# ---------------------------------------------------------------------------
# VM clone + configure
# ---------------------------------------------------------------------------


def clone_vm(node: str, template_id: int, **clone_config) -> str:
    """Clone a VM template and wait. Returns UPID."""
    proxmox = get_proxmox_api_for_node(node)
    with _task_submission(node):
        task = proxmox.nodes(node).qemu(template_id).clone.post(**clone_config)
        try:
            _wait_for_task(node, task, always=True)
            _clear_inherited_template_marks(
                str(clone_config.get("target") or node),
                int(clone_config["newid"]),
                "qemu",
            )
        finally:
            invalidate_cluster_resources_cache()
    return task


def clone_lxc(node: str, template_id: int, **clone_config) -> str:
    """Clone an LXC container and wait. Returns UPID.

    來源可能是一般 CT（平台範本），同一個來源的複製以 ``clone_source_lock`` 排隊。
    """
    proxmox = get_proxmox_api_for_node(node)
    with clone_source_lock(template_id):
        with _task_submission(node):
            task = proxmox.nodes(node).lxc(template_id).clone.post(**clone_config)
            try:
                _wait_for_task(node, task, always=True)
                _clear_inherited_template_marks(
                    str(clone_config.get("target") or node),
                    int(clone_config["newid"]),
                    "lxc",
                )
            finally:
                invalidate_cluster_resources_cache()
    return task


# 寫在平台範本母機的 PVE 備註最前面；給直接登入 PVE 的管理員看
TEMPLATE_GUEST_NOTE = (
    "【SkyLab 範本母機】請勿開機或修改；要更新範本請到平台的範本頁使用更新循環。"
)


def protect_template_guest(
    node: str, vmid: int, resource_type: ResourceType = "qemu"
) -> None:
    """把母機鎖定成平台範本：開 protection（PVE 擋刪除與移除磁碟）、關 onboot，
    並在 PVE 備註最前面加上範本母機標記（原本的備註保留）。

    平台範本在 PVE 端不轉換（厚配置 LVM 等儲存無法放 PVE 範本），母機維持
    一般關機的機器，克隆一律 full clone。PVE 不能用 lock 擋開機：來源帶 lock
    時連複製都會被拒絕。
    """
    description = str(get_config(node, vmid, resource_type).get("description") or "")
    if not description.startswith(TEMPLATE_GUEST_NOTE):
        description = (
            f"{TEMPLATE_GUEST_NOTE}\n\n{description}" if description else TEMPLATE_GUEST_NOTE
        )
    update_config(
        node,
        vmid,
        resource_type,
        protection=1,
        onboot=0,
        description=description,
    )


def _clear_inherited_template_marks(
    node: str, vmid: int, resource_type: ResourceType
) -> None:
    """PVE 複製會把來源設定原樣抄給新機器（protection、備註都在內）。

    從平台範本複製出的機器不能帶著 protection，否則之後刪不掉；範本母機標記
    也要從備註拿掉（標記後面原本的備註保留）。
    """
    config = get_config(node, vmid, resource_type)
    params: dict[str, Any] = {}
    delete: list[str] = []
    if str(config.get("protection", "0")) == "1":
        delete.append("protection")
    description = str(config.get("description") or "")
    if description.startswith(TEMPLATE_GUEST_NOTE):
        rest = description[len(TEMPLATE_GUEST_NOTE) :].lstrip("\n")
        if rest:
            params["description"] = rest
        else:
            delete.append("description")
    if delete:
        params["delete"] = ",".join(delete)
    if params:
        update_config(node, vmid, resource_type, **params)


def unprotect_template_guest(
    node: str, vmid: int, resource_type: ResourceType = "qemu"
) -> None:
    """刪除平台範本的母機前先解除 protection，否則 PVE 會拒絕刪除。"""
    update_config(node, vmid, resource_type, protection=0)


def _db_claimed_vmids() -> set[int]:
    """DB 已登記但 PVE 可能看不到的 VMID（資源列、IP 預留）。

    PVE 端機器被直接刪掉後 resources 列可能還在；併發 plan 也會先在
    ip_allocation 預留 VMID 才去 PVE 建機。nextid 看不到這些，撞到就會在
    PVE 建好機器之後才因主鍵衝突失敗。
    """
    from sqlmodel import Session, select

    from app.core.db import engine
    from app.models import IpAllocation, Resource
    from app.models.trash import with_trashed

    with Session(engine) as session:
        # 資源回收桶裡的機器照樣占著它的 VMID
        claimed = set(session.exec(with_trashed(select(Resource.vmid))).all())
        claimed.update(
            vmid
            for vmid in session.exec(select(IpAllocation.vmid)).all()
            if vmid is not None
        )
    return {int(vmid) for vmid in claimed}


def _db_template_vmids() -> set[int]:
    """DB 登記中、尚未刪除的範本 VMID（範本系統 2.0 的 vm_templates）。"""
    from sqlmodel import Session, select

    from app.core.db import engine
    from app.models import VMTemplate, VMTemplateStatus
    from app.models.trash import with_trashed

    with Session(engine) as session:
        rows = session.exec(
            with_trashed(
                select(VMTemplate.pve_vmid).where(
                    VMTemplate.status != VMTemplateStatus.deleted
                )
            )
        ).all()
    return {int(vmid) for vmid in rows}


def _unlisted_connections_since(
    started_at: float, keys: Iterable[int | None]
) -> set[int | None]:
    """``started_at`` 之後那次重抓清單裡沒答上的連線；期間沒重抓過就回空集合。"""
    with _cluster_resources_lock:
        if _ClusterResourcesCache.refreshed_at < started_at:
            return set()
        answered = {key for key, _vms in _ClusterResourcesCache.listed}
    return {key for key in keys if key not in answered}


def _vmids_on_unreachable_connections(unreachable: set[int | None]) -> set[int]:
    """連不上的連線：避開它上次成功列到的 VMID，以及 DB 登記的範本 VMID。

    範本 VMID 不分連線全部避開（只多跳過幾個號碼），程序重啟後還沒列到
    過這個連線時也至少擋得住範本。
    """
    with _cluster_resources_lock:
        last_seen = {
            key: _LastSeenVmids.by_connection.get(key) for key in unreachable
        }
    avoided = _db_template_vmids()
    for key, seen in last_seen.items():
        if seen is None:
            logger.warning(
                "Proxmox connection %s is unreachable and has never been listed "
                "by this process; allocating a VMID that avoids only DB-known "
                "VMIDs and template VMIDs",
                key,
            )
            continue
        logger.warning(
            "Proxmox connection %s is unreachable; allocating a VMID that also "
            "avoids the %s VMIDs from its last successful listing",
            key,
            len(seen),
        )
        avoided |= seen
    return avoided


def next_vmid() -> int:
    """回傳一個在所有連線上、以及 DB 登記中都未使用的 VMID。

    多連線架構下各入口的 ``cluster.nextid`` 彼此獨立，可能互相碰撞，
    因此取所有連線 nextid 的最大值，再對彙總的既有 VMID 遞增避讓。
    某個連線連不上時照常配號，但另外避開該連線上次列到的 VMID 與範本 VMID。
    """
    keys = _connection_keys()
    candidates: list[int] = []
    unreachable: set[int | None] = set()
    for key in keys:
        try:
            proxmox = get_proxmox_api(key)
            candidates.append(int(proxmox.cluster.nextid.get()))
        except Exception as exc:
            unreachable.add(key)
            logger.warning(
                "Failed to fetch nextid for Proxmox connection %s: %s", key, exc
            )
    if not candidates:
        raise ProxmoxError("All Proxmox connections are unavailable.")

    # nextid 回的是最小空號；被 DB 擋下往上遞增時可能踩到 PVE 已用的 VMID，
    # 所以單連線也要一併避開 PVE 現有機器
    listing_started_at = time.monotonic()
    used = {int(r["vmid"]) for r in _raw_vms(fresh=True)} | _db_claimed_vmids()
    unreachable |= _unlisted_connections_since(listing_started_at, keys)
    if unreachable:
        used |= _vmids_on_unreachable_connections(unreachable)
    candidate = max(candidates)
    while candidate in used:
        candidate += 1
    return candidate


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def get_lxc_templates(node: str) -> list[dict]:
    proxmox = get_proxmox_api_for_node(node)
    iso_storage = get_proxmox_settings_for_node(node).iso_storage
    return proxmox.nodes(node).storage(iso_storage).content.get()


def get_vm_templates() -> list[dict[str, Any]]:
    """Return every template guest (PVE template or platform template) in each pool.

    資源回收桶裡的範本不列（見 ``trashed_template_vmids``）。
    """
    platform_vmids = platform_template_vmids()
    trashed = trashed_template_vmids()
    return [
        vm
        for vm in _pool_vms()
        if _is_template_guest(vm, platform_vmids) and int(vm["vmid"]) not in trashed
    ]


# OS 範本（vztmpl）是管理員在 PVE 上手動放的，很少變動，快取久一點，
# 避免每次開申請表單都逐節點打一輪 PVE。連線設定變更時隨 client 世代失效。
_LXC_TEMPLATE_CACHE_TTL_SECONDS = 15 * 60.0
_lxc_template_cache_lock = threading.Lock()


class _LxcTemplateCache:
    """節點 → 該節點 iso_storage 上的 vztmpl 項目（集中在物件上，避免 global 重新指派）。"""

    def __init__(self) -> None:
        self.contents: dict[str, list[dict[str, Any]]] = {}
        self.refreshed_at = 0.0
        self.generation = -1


_lxc_template_cache = _LxcTemplateCache()


def _copy_template_contents(
    contents: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    return {node: [dict(item) for item in items] for node, items in contents.items()}


def _lxc_template_contents() -> dict[str, list[dict[str, Any]]]:
    """節點 → vztmpl 項目（TTL 快取）。

    個別節點查詢失敗時沿用該節點上一輪的結果並記 warning；從沒查到過的
    節點才視為沒有範本。範本很少變動，暫時連不到不該讓節點從清單上消失
    一整個快取週期。
    """
    generation = client_generation()
    now = time.monotonic()
    with _lxc_template_cache_lock:
        if (
            _lxc_template_cache.generation == generation
            and now - _lxc_template_cache.refreshed_at < _LXC_TEMPLATE_CACHE_TTL_SECONDS
        ):
            return _copy_template_contents(_lxc_template_cache.contents)
        previous = (
            _lxc_template_cache.contents
            if _lxc_template_cache.generation == generation
            else {}
        )

    contents: dict[str, list[dict[str, Any]]] = {}
    for node in get_available_nodes():
        node_name = str(node.get("node") or node.get("name") or "")
        if not node_name:
            continue
        try:
            items = get_lxc_templates(node_name)
        except Exception as exc:
            if node_name in previous:
                logger.warning(
                    "Failed to list LXC templates on node %s; keeping the "
                    "previously listed templates: %s",
                    node_name,
                    exc,
                )
                contents[node_name] = previous[node_name]
            else:
                logger.warning(
                    "Failed to list LXC templates on node %s: %s", node_name, exc
                )
            continue
        contents[node_name] = [
            item for item in items if item.get("content") == "vztmpl"
        ]

    with _lxc_template_cache_lock:
        _lxc_template_cache.contents = contents
        _lxc_template_cache.refreshed_at = time.monotonic()
        _lxc_template_cache.generation = generation
    return _copy_template_contents(contents)


def list_lxc_templates() -> list[dict[str, Any]]:
    """所有節點看得到的 vztmpl 項目（同一 volid 可能出現多次，呼叫端自行去重）。"""
    return [item for items in _lxc_template_contents().values() for item in items]


def get_lxc_template_node_map() -> dict[str, set[str]]:
    """volid → 看得到該 vztmpl 的節點集合（跨連線彙總，與 ``list_lxc_templates`` 共用快取）。

    vztmpl 存在與否是節點層事實（各連線 iso_storage 未必共享到每個節點），
    placement 與模板清單都以此判斷。
    """
    mapping: dict[str, set[str]] = {}
    for node_name, items in _lxc_template_contents().items():
        for item in items:
            volid = item.get("volid")
            if volid:
                mapping.setdefault(str(volid), set()).add(node_name)
    return mapping


# ---------------------------------------------------------------------------
# Session ticket (for WebSocket auth — password-based, not API token)
# ---------------------------------------------------------------------------


def _ws_verify(cfg: ProxmoxSettings) -> ssl.SSLContext | bool:
    """httpx 的 ``verify`` 參數：ticket／vncproxy 請求與後續 WebSocket 同一套 TLS 規則。

    有 CA 時沿用 ``build_ws_ssl_context``（驗鏈也驗主機名，與 WebSocket 連同一個
    active host）；沒有 CA 時直接交 bool 給 httpx（保留它內建的 certifi bundle）。
    """
    if cfg.ca_cert:
        return build_ws_ssl_context(cfg)
    return cfg.verify_ssl


async def get_session_ticket(node: str | None = None) -> tuple[str, str]:
    """Authenticate via password and return (pve_auth_cookie, csrf_token).

    Proxmox WebSocket endpoints (termproxy, vncproxy) require a session
    ticket obtained via password auth; API tokens are not accepted.

    ``node`` 有值時對該節點所屬的連線認證（session ticket 不可跨連線）。
    """

    def prepare() -> tuple:
        connection_id = get_connection_id_for_node(node) if node else None
        cfg = get_proxmox_settings(connection_id)
        return cfg, get_active_host(connection_id), _ws_verify(cfg)

    cfg, host, verify = await asyncio.to_thread(prepare)

    async with httpx.AsyncClient(verify=verify) as client:
        resp = await client.post(
            f"https://{host}:{cfg.port}/api2/json/access/ticket",
            data={
                "username": cfg.user,
                "password": cfg.password,
            },
        )
        if resp.status_code != 200:
            raise ProxmoxError(
                f"Proxmox session authentication failed: HTTP {resp.status_code}"
            )
        data = resp.json()["data"]
        return data["ticket"], data.get("CSRFPreventionToken", "")


async def get_vnc_ticket_with_session(
    node: str,
    vmid: int,
    pve_auth_cookie: str,
    csrf_token: str,
) -> dict:
    """Get a VM VNC proxy ticket using the same PVE session used for websocket auth."""

    def prepare() -> tuple:
        connection_id = get_connection_id_for_node(node) if node else None
        cfg = get_proxmox_settings(connection_id)
        return cfg, get_active_host(connection_id), _ws_verify(cfg)

    cfg, host, verify = await asyncio.to_thread(prepare)

    headers = {"Cookie": f"PVEAuthCookie={pve_auth_cookie}"}
    if csrf_token:
        headers["CSRFPreventionToken"] = csrf_token

    async with httpx.AsyncClient(verify=verify) as client:
        resp = await client.post(
            f"https://{host}:{cfg.port}/api2/json/nodes/{node}/qemu/{vmid}/vncproxy",
            data={"websocket": 1},
            headers=headers,
        )
        if resp.status_code != 200:
            raise ProxmoxError(
                f"Proxmox VNC ticket creation failed: HTTP {resp.status_code}"
            )
        return resp.json()["data"]


# ---------------------------------------------------------------------------
# Console tickets
# ---------------------------------------------------------------------------


def get_terminal_ticket(node: str, vmid: int) -> dict:
    """Get termproxy ticket for an LXC container (port + ticket)."""
    proxmox = get_proxmox_api_for_node(node)
    return proxmox.nodes(node).lxc(vmid).termproxy.post()


# ---------------------------------------------------------------------------
# PCI resource mappings (GPU) — /cluster/mapping/pci 與 mdev 探測
#
# mapping id 只在單一叢集內唯一，呼叫端（gpu_service）要自己決定對哪個連線
# 查詢／刪除，所以這些函式直接收 ``iter_connection_clients`` 給的 client。
# ---------------------------------------------------------------------------


def list_pci_mappings(proxmox: Any) -> list[dict]:
    """GET /cluster/mapping/pci：該連線上所有 PCI mapping。"""
    return proxmox.cluster.mapping.pci.get()


def get_pci_mapping(proxmox: Any, mapping_id: str) -> dict:
    """GET /cluster/mapping/pci/{id}；該連線沒有這個 id 時 PVE 會拋錯。"""
    return proxmox.cluster.mapping.pci(mapping_id).get()


def create_pci_mapping(
    proxmox: Any, *, mapping_id: str, description: str, map_entries: list[str]
) -> None:
    """POST /cluster/mapping/pci。"""
    proxmox.cluster.mapping.pci.post(
        id=mapping_id, description=description, **{"map": map_entries}
    )


def delete_pci_mapping(proxmox: Any, mapping_id: str) -> None:
    """DELETE /cluster/mapping/pci/{id}。"""
    proxmox.cluster.mapping.pci(mapping_id).delete()


def list_pci_mdev_types(node: str, pci_path: str) -> list[dict]:
    """GET /nodes/{node}/hardware/pci/{path}/mdev：該 PCI 裝置目前可建立的 vGPU 型別。"""
    proxmox = get_proxmox_api_for_node(node)
    return proxmox.nodes(node).hardware.pci(pci_path).mdev.get()


def list_cluster_vm_resources(proxmox: Any) -> list[dict]:
    """GET /cluster/resources?type=vm（單一連線、不做 pool 過濾）。"""
    return proxmox.cluster.resources.get(type="vm")


def get_qemu_config_via(proxmox: Any, node: str, vmid: int) -> dict:
    """用指定連線的 client 讀 VM 設定（批次掃描時沿用已取得的 client）。"""
    return proxmox.nodes(node).qemu(vmid).config.get()
