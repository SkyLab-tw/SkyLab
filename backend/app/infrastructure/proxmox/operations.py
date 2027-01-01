"""Centralized Proxmox VE API operations.

Provides a single place for common PVE interactions (resource lookup, config,
control, resize, specs, session ticket, etc.) so that callers no longer
duplicate the same cluster.resources iteration or qemu/lxc dispatch logic.
"""

import asyncio
import ipaddress
import logging
import math
import re
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from proxmoxer.core import ResourceException
from sqlalchemy import text

from app.core.config import settings
from app.core.i18n import t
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
from app.infrastructure.proxmox.client import PROXMOX_CONNECT_TIMEOUT
from app.infrastructure.proxmox.rejection import task_never_started

logger = logging.getLogger(__name__)

ResourceType = Literal["qemu", "lxc"]


@dataclass(frozen=True)
class GuestCreation:
    """The guest a task creates, as far as it is known before the task runs.

    Recorded in the durable fence, so that whoever settles the fence after the
    caller has given up (or died) can recognize the leftover machine.
    """

    vmid: int
    resource_type: ResourceType
    name: str
    source_vmid: int | None = None


@dataclass(frozen=True)
class TaskFence:
    """The durable fence of one submission.

    ``register`` replaces the pre-submission placeholder with the returned UPID.
    ``discard`` removes the placeholder after PVE refused the request, i.e. when
    it is certain that no task exists.
    """

    register: Callable[[str, str], None]
    discard: Callable[[], None]


@dataclass(frozen=True)
class TaskWaitPolicy:
    """Lease-aware task waiting supplied by the service layer.

    The service records a durable fence before submitting the task and clears
    it only after PVE confirms the UPID stopped.  The optional legacy callback
    remains for compatibility with external callers; the lease service uses the
    pre-submission callback for new task-producing operations.

    ``timeout_seconds`` bounds only short operations (power actions, creating and
    deleting snapshots).  Operations whose duration depends on the disk size pass
    their own limit.

    ``on_task_failed`` is told about a task that PVE ended with a non-OK status,
    ``on_task_complete`` about the others; without the former the latter gets both.
    ``on_guest_deleted`` is told the VMID once a deletion has succeeded.
    """

    renew: Callable[[], float | None]
    on_unresolved: Callable[[str, Callable[[], Any]], None] | None = None
    on_task_start: Callable[[str, str], None] | None = None
    on_task_prepare: Callable[[str, GuestCreation | None, str | None, str | None], TaskFence] | None = None
    on_task_complete: Callable[[str, str], None] | None = None
    on_task_failed: Callable[[str, str], None] | None = None
    on_task_unresolved: Callable[[str, str], None] | None = None
    on_guest_deleted: Callable[[int], None] | None = None
    timeout_seconds: float = 60.0


@dataclass
class _TaskSubmission:
    fence: TaskFence
    # PVE accepted the request: from here on an exception no longer proves that
    # there is no task.
    accepted: bool = False


_task_wait_policy: ContextVar[TaskWaitPolicy | None] = ContextVar(
    "proxmox_task_wait_policy", default=None
)
_task_submission_state: ContextVar[_TaskSubmission | None] = ContextVar(
    "proxmox_task_submission", default=None
)


@contextmanager
def task_wait_policy(policy: TaskWaitPolicy) -> Iterator[None]:
    token = _task_wait_policy.set(policy)
    try:
        yield
    finally:
        _task_wait_policy.reset(token)


# 呼叫端能等的上限；操作自己的上限比它短時不受影響
_task_wait_ceiling: ContextVar[float | None] = ContextVar(
    "proxmox_task_wait_ceiling", default=None
)


@contextmanager
def task_wait_ceiling(seconds: float) -> Iterator[None]:
    """在這個範圍內，每個 PVE 任務最多等 ``seconds`` 秒。

    給不能久等的呼叫端用（排程迴圈逐一執行，一個等待會擋住後面所有任務）。
    只對租約內的等待有效：逾時後圍欄留著，由對帳接手。
    """
    token = _task_wait_ceiling.set(seconds)
    try:
        yield
    finally:
        _task_wait_ceiling.reset(token)


@contextmanager
def task_poll_hook(hook: Callable[[], None]) -> Iterator[None]:
    """Call ``hook`` whenever a wait under the current lease renews that lease.

    That is at every poll of a task, and regularly while a clone queues for its
    source (``clone_source_lock``).  Lets a long wait report that its caller is
    still alive.  Without a lease there is no polling callback to attach to and
    the hook is never called.
    """
    policy = _task_wait_policy.get()
    if policy is None:
        yield
        return
    renew = policy.renew

    def renew_and_report() -> float | None:
        interval = renew()
        hook()
        return interval

    with task_wait_policy(replace(policy, renew=renew_and_report)):
        yield


@contextmanager
def _task_submission(
    node: str,
    *,
    creates: GuestCreation | None = None,
    action: str | None = None,
    resource_type: str | None = None,
) -> Iterator[None]:
    """Durably fence a submission before PVE can return its UPID.

    The prepare callback returns the fence of this exact submission.  Keeping it
    in the context until the wait finishes links the returned UPID to the
    pre-registered unknown fence without a second global task map.

    When the request fails in a way that proves PVE started nothing, the fence
    is removed again; it would otherwise block the VM although there is no task
    to wait for.  Resolve the PVE client before entering this context, so that a
    failure to connect cannot be mistaken for an ambiguous submission.
    """
    policy = _task_wait_policy.get()
    if policy is None or policy.on_task_prepare is None:
        yield
        return
    submission = _TaskSubmission(
        policy.on_task_prepare(node, creates, action, resource_type)
    )
    token = _task_submission_state.set(submission)
    try:
        yield
    except Exception as exc:
        if not submission.accepted and task_never_started(exc):
            submission.fence.discard()
        raise
    finally:
        _task_submission_state.reset(token)


def _long_task_timeout() -> float:
    """租約內等待「時間隨磁碟大小而定、後面還有步驟要接著做」的任務的上限。

    給複製、建立 LXC、回滾、備份還原、擴充磁碟用。建立與刪除快照不在內：做完之後
    沒有要接著做的事，呼叫端又是排程迴圈與同步請求，照租約的短上限放手就好。
    """
    return float(settings.PVE_LONG_TASK_TIMEOUT_SECONDS)


# worker 的刪除任務上限是 30 分鐘，執行超過 30 分鐘的刪除單也會被排程當成可能中斷了
# （``process_pending_deletions``，排程自己執行時等得更短）。扣掉刪除前的關機，要在
# 那之前放手；PVE 端的任務照跑，由對帳解除圍欄。
_DELETE_TIMEOUT_SECONDS = 1200.0


def _delete_timeout() -> float:
    """租約內等待刪除機器的上限。"""
    return min(_DELETE_TIMEOUT_SECONDS, _long_task_timeout())


def _wait_for_task(
    node: str,
    task: str,
    *,
    timeout_seconds: float | None = None,
    lease_timeout_seconds: float | None = None,
    always: bool = False,
) -> dict:
    """Wait for a UPID, with a durable fence while a lease is active.

    ``timeout_seconds`` always applies.  Without it, a wait outside a lease is
    unbounded and a wait inside a lease uses ``lease_timeout_seconds``, or the
    short default of the policy when the operation does not give one either.
    """
    policy = _task_wait_policy.get()
    task_id = str(task).strip() if task is not None else ""
    if policy is not None:
        submission = _task_submission_state.get()
        if submission is not None:
            submission.accepted = True
            # Replace the pre-submission unknown fence with the returned UPID.
            submission.fence.register(task_id, node)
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
        limit = timeout_seconds
        if limit is None:
            limit = lease_timeout_seconds
        if limit is None:
            limit = policy.timeout_seconds
        ceiling = _task_wait_ceiling.get()
        if ceiling is not None:
            limit = min(limit, ceiling)
        try:
            result = basic_blocking_task_status(
                node,
                task_id,
                timeout_seconds=limit,
                wait_callback=policy.renew,
            )
        except PveTaskFailedError:
            # A non-OK exit status still proves that the task stopped.
            on_stopped = policy.on_task_failed or policy.on_task_complete
            if on_stopped is not None:
                on_stopped(task_id, node)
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
    lease_timeout_seconds: float | None = None,
    always: bool = True,
) -> Any:
    """Submit one PVE task with a durable pre-submission fence and bounded wait.

    ``submit`` must only send the request: look up the PVE client beforehand
    (see :func:`_task_submission`).  For the limits see :func:`_wait_for_task`.
    """
    with _task_submission(node):
        task = submit()
        _wait_for_task(
            node,
            task,
            timeout_seconds=timeout_seconds,
            lease_timeout_seconds=lease_timeout_seconds,
            always=always,
        )
    return task


class ProxmoxConnectionUnavailableError(ProxmoxError):
    """平台操作不到這台機器，也不能說它已經不在 PVE 上。

    有連線列不出資源，或機器還在但位於停用中的連線、pool 之外時都是這個例外。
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
_release_held_vmid_allocation_lock: ContextVar[Callable[[], None] | None] = (
    ContextVar("proxmox_release_vmid_allocation_lock", default=None)
)


@contextmanager
def vmid_allocation_lock(*, db_engine: Any | None = None) -> Iterator[None]:
    """Serialize VMID selection until other allocators can see the chosen VMID.

    PVE's ``nextid`` returns the same number until the mutating PVE request has
    returned, so the lock is needed until then, or until the VMID is committed to
    one of the tables that ``next_vmid()`` skips (see ``_db_claimed_vmids``).

    The body may copy a disk for hours, or queue for hours behind another clone of
    the same source.  A clone therefore ends the lock as soon as its VMID is
    committed (:func:`_end_vmid_allocation`); otherwise one slow clone would stop
    every other creation on the platform.
    """
    with ExitStack() as held:
        held.enter_context(_exclusive_vmid_allocation(db_engine))
        token = _release_held_vmid_allocation_lock.set(held.close)
        try:
            yield
        finally:
            _release_held_vmid_allocation_lock.reset(token)


def _end_vmid_allocation(vmid: int) -> None:
    """Release the allocation lock held by this call stack, if there is one.

    Only when ``vmid`` is already committed in a form ``next_vmid()`` skips.
    Otherwise the lock stays until the caller leaves ``vmid_allocation_lock()``.
    """
    release = _release_held_vmid_allocation_lock.get()
    if release is not None and vmid in _db_claimed_vmids():
        release()


@contextmanager
def _exclusive_vmid_allocation(db_engine: Any | None) -> Iterator[None]:
    """The lock itself: a process lock plus a PostgreSQL advisory lock.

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
_CLONE_SOURCE_LOCK_POLL_SECONDS = 1.0
_clone_source_thread_lock = threading.Lock()


@contextmanager
def clone_source_lock(vmid: int, *, db_engine: Any | None = None) -> Iterator[None]:
    """同一個來源 CT 的複製逐一進行（交易層級 advisory lock，PgBouncer 安全）。

    前面排著的可能要複製好幾個小時，所以拿不到就稍後再試，不停在資料庫裡等：
    排隊時不佔著連線，也照 ``TaskWaitPolicy`` 續租並回報還在進行（見
    ``task_poll_hook``），輪到的時候租約才還有效。租約已經不在手上時 ``renew``
    會拋例外，不再排下去。
    """
    if db_engine is None:
        from app.core.db import engine as resolved_engine
    else:
        resolved_engine = db_engine

    policy = _task_wait_policy.get()
    renew_at = time.monotonic()
    while True:
        with _try_clone_source_lock(resolved_engine, vmid) as acquired:
            if acquired:
                yield
                return
        if policy is not None and time.monotonic() >= renew_at:
            renew_at = time.monotonic() + (policy.renew() or 0.0)
        time.sleep(_CLONE_SOURCE_LOCK_POLL_SECONDS)


@contextmanager
def _try_clone_source_lock(engine: Any, vmid: int) -> Iterator[bool]:
    """試一次來源鎖，不等待；交出有沒有拿到，離開時放開。"""
    if engine.dialect.name != "postgresql":
        acquired = _clone_source_thread_lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                _clone_source_thread_lock.release()
        return

    with engine.connect() as connection:
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_xact_lock(:namespace, :vmid)"),
                {"namespace": _CLONE_SOURCE_LOCK_NAMESPACE, "vmid": int(vmid)},
            ).scalar()
        )
        try:
            yield acquired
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
    """回傳要彙總的連線 key 清單；尚未建立連線資料時退回單連線行為。

    啟用清單為空時要區分兩種情況：有連線資料但全部停用時回空清單，彙總函式
    必須明確回報「沒有啟用中的連線」，不可退回預設連線（預設連線可能是
    已停用的那條）；真的還沒有任何連線資料時才沿用 ``[None]`` 的單連線行為。
    讀不到註冊清單時讓例外往上拋：退回預設連線可能誤用已停用的那條，
    也會把資料庫故障偽裝成「沒有連線資料」。
    """
    connection_ids = list_enabled_connection_ids()
    if connection_ids:
        return list(connection_ids)
    registered = _registered_connection_ids()
    return [] if registered else [None]


def list_connection_keys() -> list[int | None]:
    """``iter_connection_clients`` 會走的所有連線 key，連不上而被它略過的也在內。

    呼叫端拿它和實際交得出 client 的連線比對，找出這次被略過的連線。
    沒有啟用中的連線時回 ``[None]`` 當哨兵（與舊行為一致：呼叫端以
    ``keys == [None]`` 判斷「沒有啟用中的連線」，空清單會讓這種判斷失效）。
    """
    return _connection_keys() or [None]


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
    fetch: Callable[[Any], Iterable[dict]],
    *,
    what: str,
    raise_on_partial: bool = False,
) -> list[tuple[int | None, list[dict]]]:
    """對每個連線呼叫 ``fetch(client)``，回傳 (connection_key, 結果) 清單。

    單一連線失敗只記 ERROR 後略過（寬鬆模式回傳其餘連線的結果，
    呼叫端要自己處理「清單不完整」）；每個連線都失敗時拋 ``ProxmoxError``。
    ``raise_on_partial=True`` 時只要有任何連線失敗就拋錯：呼叫端要的是
    完整清單（例如封鎖網段同步），部分結果看起來像完整結果會讓機器
    憑空消失。對外訊息一律用通用 i18n 句子，底層例外只寫進 log，不可
    把節點名稱、內部 IP 或連線細節回給呼叫端。``what`` 只用於 log 文字。
    """
    keys = _connection_keys()
    if not keys:
        raise ProxmoxError(t("proxmox.no_enabled_connections"))
    results: list[tuple[int | None, list[dict]]] = []
    errors: list[tuple[int | None, Exception]] = []
    for key in keys:
        try:
            results.append((key, list(fetch(get_proxmox_api(key)))))
        except Exception as exc:
            errors.append((key, exc))
            logger.error(
                "Failed to list %s for Proxmox connection %s: %s", what, key, exc
            )
    if errors and not results and len(errors) == len(keys):
        logger.error(
            "All Proxmox connections failed to list %s (first failure: %s)",
            what,
            errors[0][1],
        )
        raise ProxmoxError(t("proxmox.unavailable"))
    if errors and raise_on_partial:
        logger.error(
            "Partial Proxmox failure listing %s: %s connection(s) failed: %s",
            what,
            len(errors),
            ", ".join(f"{key}: {exc}" for key, exc in errors),
        )
        raise ProxmoxError(t("proxmox.unavailable"))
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
    # 快取裡的清單是不是所有連線都答得上來；部分失敗寫進來的快取不能
    # 被嚴格清單（require_complete）當成完整結果用
    complete: bool = False
    # 上一次抓取時沒答上來的連線 key（與 listed 取自同一次抓取）
    unreachable: list[int | None] = []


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
        _ClusterResourcesCache.complete = False
        _ClusterResourcesCache.unreachable = []


def _raw_vms_by_connection_with_unreachable(
    *, fresh: bool = False, require_complete: bool = False
) -> tuple[list[tuple[int | None, list[dict]]], list[int | None]]:
    """Return (connection_key, resources) for every connection, plus unreachable keys.

    ``fresh=True`` 略過快取（需要確定看到最新機器清單的呼叫端用）。回傳的條目
    都是複本，呼叫端可以自由修改。``require_complete=True`` 時只要有連線
    列不出來就拋錯，且只接受完整快取：部分失敗的快取會先重抓，失敗時
    不更新快取。寬鬆模式下 ``unreachable`` 是這次清單沒答上來的連線 key，
    與清單取自同一次抓取（快取命中時取快取裡記下的那份）。
    """
    with _cluster_resources_lock:
        age = time.monotonic() - _ClusterResourcesCache.refreshed_at
        if not fresh and age < _CLUSTER_RESOURCES_TTL_SECONDS:
            if not require_complete or _ClusterResourcesCache.complete:
                listed = _ClusterResourcesCache.listed
                unreachable = (
                    []
                    if _ClusterResourcesCache.complete
                    else list(_ClusterResourcesCache.unreachable)
                )
                return (
                    [(key, [dict(vm) for vm in vms]) for key, vms in listed],
                    unreachable,
                )
        keys_before = _connection_keys()
        listed = _gather_per_connection(
            lambda proxmox: proxmox.cluster.resources.get(type="vm"),
            what="resources",
            raise_on_partial=require_complete,
        )
        unreachable = [
            key for key in keys_before if key not in {listed_key for listed_key, _ in listed}
        ]
        _ClusterResourcesCache.listed = listed
        _ClusterResourcesCache.unreachable = list(unreachable)
        _ClusterResourcesCache.complete = not unreachable
        _ClusterResourcesCache.refreshed_at = time.monotonic()
        _remember_listed_vmids(listed)
    return [(key, [dict(vm) for vm in vms]) for key, vms in listed], unreachable


def _raw_vms_by_connection(
    *, fresh: bool = False, raise_on_partial: bool = False
) -> list[tuple[int | None, list[dict]]]:
    """Return (connection_key, resources) for every connection, without pool filtering.

    寬鬆版：部分連線失敗時只回回答得上來的連線（失敗記 ERROR），
    全部失敗才拋錯。需要知道哪些連線沒答上時用
    ``_raw_vms_by_connection_with_unreachable``。
    """
    listed, _unreachable = _raw_vms_by_connection_with_unreachable(
        fresh=fresh, require_complete=raise_on_partial
    )
    return listed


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
    任何一個連線列不出清單、或說不準這個號碼有沒有人用（見 ``_ensure_vmid_unused``）
    都丟 ``ProxmoxError``（訊息含連線 id），因為那條連線上可能還有這台機器；
    vmid 不是整數的條目略過。
    """
    for connection_id in connection_ids:
        try:
            vms = list_connection_vms(connection_id)
        except Exception as exc:
            logger.error(
                "Proxmox connection %s could not be listed: %s", connection_id, exc
            )
            raise ProxmoxError(
                f"Proxmox connection {connection_id} could not be listed"
            ) from exc
        for vm in vms:
            if _has_vmid(vm, vmid):
                return connection_id, vm
        _ensure_vmid_unused(connection_id, vmid)
    return None


def _has_vmid(vm: dict, vmid: int) -> bool:
    try:
        return int(vm["vmid"]) == vmid
    except (KeyError, TypeError, ValueError):
        return False


# ``/cluster/nextid?vmid=`` 先檢查號碼有沒有機器在用，再套資料中心的 next-id 設定；
# 被設定擋下（範圍外、或以前用過）就代表現在沒有機器用它。
_REFUSED_BY_NEXT_ID_SETTINGS = re.compile(r"was used before|next-id range")


def _ensure_vmid_unused(connection_id: int | None, vmid: int) -> None:
    """機器清單裡沒有這個 VMID 時，再向 PVE 確認這個號碼真的沒有機器在用。

    ``/cluster/resources`` 不列帳號沒有 ``VM.Audit`` 權限的機器，也不回報錯誤：
    權限只給在 pool 上時，移出 pool 的機器就從清單消失；權限被拿掉時整份清單是空的。
    ``nextid`` 不看權限。還有人用、問不到、或看不懂回答時都丟 ``ProxmoxError``。
    """
    try:
        get_proxmox_api(connection_id).cluster.nextid.get(vmid=vmid)
    except Exception as exc:
        if (
            isinstance(exc, ResourceException)
            and exc.status_code == 400
            and _REFUSED_BY_NEXT_ID_SETTINGS.search(str(exc))
        ):
            return
        logger.error(
            "Proxmox connection %s does not confirm VMID %s is unused: %s",
            connection_id,
            vmid,
            exc,
        )
        raise ProxmoxError(
            f"Proxmox connection {connection_id} does not list VMID {vmid} "
            "but does not confirm that it is unused either"
        ) from exc


def _raw_vms(*, fresh: bool = False) -> list[dict]:
    """Return all resources of type vm across all connections, without pool filtering."""
    return [vm for _key, vms in _raw_vms_by_connection(fresh=fresh) for vm in vms]


def _in_own_pool(connection_key: int | None, vms: Iterable[dict]) -> list[dict]:
    """只留下該連線自己 pool 內的條目（pool 名稱是每個連線各自的設定）。"""
    pool = get_proxmox_settings(connection_key).pool_name
    return [vm for vm in vms if vm.get("pool") == pool]


def _pool_vms_with_unreachable(
    *, fresh: bool = False, require_complete: bool = False
) -> tuple[list[dict], list[int | None]]:
    """Return (vm resources inside each connection's own pool, unreachable keys).

    pool 名稱是每個連線（叢集）自己的設定，因此比對必須逐連線進行，
    不能用單一 pool 名稱去篩全部連線的資源。寬鬆模式下 unreachable 是
    這次清單沒答上來的連線 key，與清單取自同一次抓取。
    """
    matched: list[dict] = []
    listed, unreachable = _raw_vms_by_connection_with_unreachable(
        fresh=fresh, require_complete=require_complete
    )
    for key, vms in listed:
        matched.extend(_in_own_pool(key, vms))
    return matched, unreachable


def _pool_vms(*, fresh: bool = False, require_complete: bool = False) -> list[dict]:
    """Return vm resources inside each connection's own pool（寬鬆版）。

    部分連線失敗時只回回答得上來的連線；需要知道哪些連線沒答上時用
    ``_pool_vms_with_unreachable``。
    """
    matched, _unreachable = _pool_vms_with_unreachable(
        fresh=fresh, require_complete=require_complete
    )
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
    平台登記的每一個連線（含停用中的）都確認沒有這個 VMID 才回
    ``NotFoundError``。只要有一個連線答不出來（含全部連線都失敗），或機器還在、
    但位於停用中的連線或 pool 之外，就改丟 ``ProxmoxConnectionUnavailableError``。
    同一 VMID 出現在多個連線時兩種模式都丟一般的 ``ProxmoxError``（不是連線
    問題，重試也不會好）。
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
            # _gather_per_connection 的訊息已是通用句子；這裡不再把 str(exc)
            # 往外傳，細節只留 log
            logger.error(
                "Unable to list Proxmox resources for VMID %s: %s", vmid, exc
            )
            raise ProxmoxConnectionUnavailableError(
                t("proxmox.unavailable")
            ) from exc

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
    _ensure_absent_everywhere(vmid, listed_keys)
    raise NotFoundError(f"Resource {vmid} not found")


def _ensure_absent_everywhere(vmid: int, searched: set[int | None]) -> None:
    """``searched`` 這些連線的 pool 裡都沒有這台機器；確認它也不在 PVE 的其他地方。

    停用連線、更改 ``pool_name`` 都是管理員的正常操作，把上面的機器當成已刪除會
    讓排程清掉紀錄並重新建一台。確認不了時丟 ``ProxmoxConnectionUnavailableError``。
    """
    try:
        # 還沒有連線資料時只有預設連線可問，與 _connection_keys 一致
        connection_ids: list[int | None] = [*_registered_connection_ids()] or [None]
        # 停用中的連線先問：機器多半就在那裡，找到就不用再問其他連線
        connection_ids.sort(key=lambda connection_id: connection_id in searched)
        hit = find_vmid_on_connections(vmid, connection_ids)
    except Exception as exc:
        logger.error(
            "Could not confirm VMID %s is absent from Proxmox: %s", vmid, exc
        )
        raise ProxmoxConnectionUnavailableError(
            f"Resource {vmid} not found, but its absence could not be confirmed"
        ) from exc
    if hit is not None:
        raise ProxmoxConnectionUnavailableError(
            f"Resource {vmid} still exists on Proxmox connection {hit[0]}, but the "
            "connection is disabled or the machine is outside the configured pool"
        )


def _registered_connection_ids() -> list[int]:
    """平台登記的所有連線 id，含停用中的。

    不用 ``list_enabled_connection_ids``：它只回啟用中的連線（且有快取）；
    這裡要含停用中的連線，讀不到也要讓例外往外丟，不能變成
    「沒有其他連線」。
    """
    from sqlmodel import Session

    from app.core.db import engine
    from app.repositories.proxmox_connection import get_all_connections

    with Session(engine) as session:
        return [
            connection.id
            for connection in get_all_connections(session)
            if connection.id is not None
        ]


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


def list_all_resources(*, require_complete: bool = False) -> list[dict]:
    """Return all cluster resources of type vm in each connection's pool.

    預設寬鬆：部分連線列不出來時只回回答得上來的連線（失敗記 ERROR），
    只有全部連線都失敗才拋錯。清單頁等呼叫端要自己補上沒列到的機器
    （例如標成 unknown），不能把部分清單誤當完整結果；需要完整清單
    （封鎖網段同步、配額、WireGuard、排程認領）時傳
    ``require_complete=True``，任何一條連線失敗就拋錯。
    """
    return _pool_vms(require_complete=require_complete)


def list_all_resources_with_unreachable(
    *, require_complete: bool = False
) -> tuple[list[dict], list[int | None]]:
    """``list_all_resources`` 加上「這次沒答上來的連線 key」。

    清單與 unreachable 取自同一次抓取（快取命中時取快取裡那份），
    呼叫端據此判斷沒列到的機器是不是「連線斷線」而不是「真的不存在」。
    ``require_complete=True`` 時部分失敗直接拋錯（成功時 unreachable 必為空）。
    """
    return _pool_vms_with_unreachable(require_complete=require_complete)


def _index_by_vmid(resources: list[dict]) -> dict[int, dict]:
    by_vmid: dict[int, dict] = {}
    counts: dict[int, int] = {}
    for resource in resources:
        if resource.get("vmid") is None:
            continue
        try:
            vmid = int(resource["vmid"])
        except (TypeError, ValueError):
            continue
        counts[vmid] = counts.get(vmid, 0) + 1
        by_vmid.setdefault(vmid, resource)
    duplicates = sorted(vmid for vmid, count in counts.items() if count > 1)
    if duplicates:
        logger.error(
            "Duplicate VMIDs across Proxmox connections: %s; "
            "excluding them from the vmid lookup",
            duplicates,
        )
    return {
        vmid: resource for vmid, resource in by_vmid.items() if vmid not in duplicates
    }


def list_all_resources_by_vmid(
    *, require_complete: bool = False
) -> dict[int, dict]:
    """vmid → cluster/resources 條目（單次 PVE 呼叫；治理／反挖礦掃描共用）。

    同一 VMID 出現在多個連線時不能任選一台：呼叫端會用條目的 ``node``
    直接動機器，選錯就可能操作到別的叢集的機器。重複的 VMID 記 ERROR
    並排除（呼叫端以 ``.get`` 查詢，排除後只會略過這一台），不可無聲
    以後列出的蓋掉前面的。vmid 不是整數的條目略過。預設寬鬆，部分
    連線失敗時只回回答得上來的連線；需要完整清單傳 ``require_complete=True``。
    """
    return _index_by_vmid(list_all_resources(require_complete=require_complete))


def list_all_resources_by_vmid_with_unreachable(
    *, require_complete: bool = False
) -> tuple[dict[int, dict], list[int | None]]:
    """``list_all_resources_by_vmid`` 加上「這次沒答上來的連線 key」。

    清單與 unreachable 取自同一次抓取。TTL 排程用它區分「機器真的不在
    PVE 上」與「那條連線沒答上來」：後者這一輪不可寫
    ``scheduled_deletion_at``。
    """
    resources, unreachable = list_all_resources_with_unreachable(
        require_complete=require_complete
    )
    return _index_by_vmid(resources), unreachable


def list_resources_by_vmids(
    vmids: Iterable[int], *, require_complete: bool = False
) -> list[dict]:
    """一次抓取 pool 內資源，只回傳指定 VMID 的條目。

    PVE 的 ``/cluster/resources`` 沒有依 VMID 篩選的參數，且抓取已有
    3 秒快取與 single-flight，所以批次查詢仍只抓一次、再依 VMID 篩；
    呼叫端拿到的是精簡清單，找不到的 VMID 不會出現在結果裡，由呼叫端
    按既有行為處理（例如標 unknown），這裡不補預設值。條目 ``vmid``
    無法轉成整數的略過；結果順序與 ``list_all_resources`` 相同；
    空清單不抓取。``require_complete`` 的語意與 ``list_all_resources``
    相同。
    """
    wanted = set(vmids)
    if not wanted:
        return []
    matched: list[dict] = []
    for resource in list_all_resources(require_complete=require_complete):
        try:
            vmid = int(resource["vmid"])
        except (KeyError, TypeError, ValueError):
            continue
        if vmid in wanted:
            matched.append(resource)
    return matched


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

    每筆節點與資源都複製一份並標記 ``connection_id``（取樣時用的連線 key，
    舊單連線行為為 None）：不同叢集的 VMID 可能重號，監控 issue 要靠
    ``(connection_id, vmid)`` 才分得清是哪一台機器。
    """
    nodes: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    failures: list[Exception] = []
    keys = _connection_keys()
    if not keys:
        raise ProxmoxError(t("proxmox.no_enabled_connections"))

    for key in keys:
        try:
            proxmox = get_proxmox_api(key)
            nodes.extend(
                {**node, "connection_id": key} for node in proxmox.nodes.get()
            )
            raw_resources = list(proxmox.cluster.resources.get(type="vm"))
            pool_name = get_proxmox_settings(key).pool_name
            resources.extend(
                {**resource, "connection_id": key}
                for resource in raw_resources
                if resource.get("pool") == pool_name
            )
        except Exception as exc:
            failures.append(exc)
            logger.warning(
                "Failed to collect monitoring snapshot for Proxmox connection %s: %s",
                key,
                exc,
            )

    if failures and not nodes and not resources and len(failures) == len(keys):
        logger.error(
            "All Proxmox connections failed to collect monitoring snapshot "
            "(first failure: %s)",
            failures[0],
        )
        raise ProxmoxError(t("proxmox.unavailable"))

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


# 節點儲存清單的 TTL 快取：(查詢時間, 原始清單複本)，失敗不寫入。
# resolve_target_storage 與 placement_support 的即時容量
# （_live_storage_capacities）共用同一份原始清單，同一 TTL 內同節點只
# 向 PVE 抓一次；TTL 沿用選點來源快取的 source_cache_ttl_seconds。
_node_storage_cache: dict[str, tuple[float, list[dict]]] = {}
_node_storage_cache_lock = threading.Lock()


def _node_storage_cache_ttl() -> float:
    # 延遲匯入：選點設定檔本身不依賴任何 app 模組，匯入放在函式內避免
    # 基礎設施層在載入時就牽出 domain 設定。
    from app.domain.placement.config import settings as placement_settings

    return float(placement_settings.source_cache_ttl_seconds)


def list_node_storages_cached(node: str) -> list[dict]:
    """``list_node_storages`` 的 TTL 快取版，回傳清單複本（呼叫端不得改動條目）。

    抓取失敗往上拋、不寫入快取；下次呼叫會重新抓，不把失敗記成
    「沒有儲存區」。
    """
    ttl = _node_storage_cache_ttl()
    if ttl > 0:
        with _node_storage_cache_lock:
            cached = _node_storage_cache.get(node)
            if cached and (time.monotonic() - cached[0]) < ttl:
                return list(cached[1])
    entries = list_node_storages(node)
    if ttl > 0:
        with _node_storage_cache_lock:
            _node_storage_cache[node] = (time.monotonic(), list(entries))
    return list(entries)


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


def _managed_enabled_storage_names(
    node: str, *, db_engine: Any | None = None
) -> set[str] | None:
    """受管儲存紀錄（``proxmox_storages``）裡這個節點啟用且 active 的儲存區名稱。

    沒有這個節點的受管紀錄時回 None（未受管部署，退回 PVE 自己的判斷）。
    資料庫讀取失敗往上拋：呼叫端不能在看不到受管設定時照舊退回，
    否則會把機器建到管理員停用的儲存區上。
    """
    from sqlmodel import Session, col, select

    from app.models import ProxmoxStorage

    if db_engine is None:
        from app.core.db import engine as db_engine

    with Session(db_engine) as session:
        rows = session.exec(
            select(ProxmoxStorage).where(col(ProxmoxStorage.node_name) == node)
        ).all()
    if not rows:
        return None
    return {
        str(row.storage)
        for row in rows
        if row.storage and bool(row.enabled) and bool(row.active)
    }


def resolve_target_storage(
    node: str,
    requested_storage: str | None,
    *,
    required_content: Literal["images", "rootdir"],
) -> str:
    """Pick a usable storage on a node, falling back when the requested one is unavailable.

    指定的儲存區可用時直接用它。不可用時退回節點上第一個相容的儲存區，
    但有受管儲存紀錄時退回的候選只限受管紀錄中啟用且 active 的儲存區：
    PVE 自己的 enabled／active 不代表管理員在「儲存管理」開放了它。
    沒有符合的候選就明確失敗，不可用 PVE 清單第一個相容的儲存區頂替。
    """
    storages = list_node_storages_cached(node)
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
        candidates = compatible
        try:
            managed_enabled = _managed_enabled_storage_names(node)
        except Exception:
            # 看不到受管設定時不退回：明確失敗比把機器建到停用的儲存區上安全
            logger.error(
                "Unable to read managed storage settings for node %s; "
                "refusing to fall back",
                node,
                exc_info=True,
            )
            candidates = []
        else:
            if managed_enabled is not None:
                candidates = [
                    storage
                    for storage in compatible
                    if _storage_name(storage) in managed_enabled
                ]
        if candidates:
            fallback = _storage_name(candidates[0])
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


def _platform_template_nodes(
    *, db_engine: Any | None = None
) -> dict[int, set[str]]:
    """平台範本（ready／updating）的 VMID → 登錄時的母機節點。

    身分只看 VMID 時，另一條連線上同號的一般機器也會被當成這台範本，
    所以比對要連「連線」一起看（見 ``_platform_template_connections``）；
    節點名稱只留給節點查不到歸屬連線時的退路。資源回收桶裡的範本也算，
    理由見 ``platform_template_vmids``。
    """
    from sqlmodel import Session, col, select

    from app.models import VMTemplate, VMTemplateStatus
    from app.models.trash import with_trashed

    if db_engine is None:
        from app.core.db import engine as db_engine

    with Session(db_engine) as session:
        rows = session.exec(
            with_trashed(
                select(VMTemplate).where(
                    col(VMTemplate.status).in_(
                        [VMTemplateStatus.ready, VMTemplateStatus.updating]
                    )
                )
            )
        ).all()
    nodes_by_vmid: dict[int, set[str]] = {}
    for row in rows:
        nodes_by_vmid.setdefault(int(row.pve_vmid), set()).add(str(row.node))
    return nodes_by_vmid


def _platform_template_connections(
    nodes_by_vmid: dict[int, set[str]],
) -> dict[int, set[int | None]]:
    """平台範本 VMID → 母機所屬連線 id 集合（登錄節點換算而來）。

    VMID 在同一條連線（叢集）內唯一，母機搬到同叢集的另一台節點後
    身分不變，所以比對以連線為準，不用登錄時的節點名稱。節點查不到
    歸屬連線時放 ``None``，呼叫端改以節點名稱退回比對。
    """
    return {
        vmid: {get_connection_id_for_node(node) for node in nodes}
        for vmid, nodes in nodes_by_vmid.items()
    }


def platform_template_vmids(*, db_engine: Any | None = None) -> set[int]:
    """平台範本（ready／updating）的 VMID。

    平台範本在 PVE 端不轉換，母機維持一般關機的 VM／CT（template=0）；
    範本身分以 DB 為準。先前轉成 PVE 範本的舊範本仍以 template=1 認得。

    資源回收桶裡的範本也算：母機還在 PVE 上，少了這層身分它會被當成一般機器
    列出來，可以開機、可以刪。
    """
    return set(_platform_template_nodes(db_engine=db_engine))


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


def _is_template_guest(
    vm: dict[str, Any],
    connection_key: int | None,
    platform_connections: dict[int, set[int | None]],
    platform_nodes: dict[int, set[str]],
    *,
    single_connection: bool,
) -> bool:
    """這筆是不是範本母機：PVE 的 template 旗標，或平台範本且連線也對得上。

    平台範本以 (vmid, 連線) 認：同號的一般機器在別條連線上不是範本，
    母機搬到同叢集的另一台節點仍是範本。登錄節點都查得到歸屬連線時，
    這條連線不在歸屬集合裡就是確定是別條連線的同號機器，不可再用
    單連線或節點名稱的退路放行；只有登錄節點查不到歸屬（歸屬集合含
    ``None``）時才退回：只有一條連線時視為相符（不會有別條連線的
    同號機器），多條連線時比節點名稱。還沒有連線資料的單連線部署
    （``connection_key`` 為 ``None``）維持視為相符。
    """
    if vm.get("template") == 1:
        return True
    try:
        vmid = int(vm["vmid"])
    except (KeyError, TypeError, ValueError):
        return False
    if vmid not in platform_connections:
        return False
    owners = platform_connections[vmid]
    if connection_key in owners:
        return True
    if connection_key is None:
        return True
    if None not in owners:
        return False
    if single_connection:
        return True
    node = vm.get("node")
    return isinstance(node, str) and node in platform_nodes.get(vmid, set())


def find_vm_template(template_id: int) -> dict[str, Any]:
    """Find a template guest (PVE template or platform template) by VMID in its pool.

    資源回收桶裡的範本找不到：這是所有以 VMID 克隆的路徑共用的入口，擋在這裡
    回收桶裡的範本就不會被拿去建機。

    多個連線有同號的範本母機時用 ``_single_match`` 拒絕猜測，不可回第一筆。
    """
    if template_id in trashed_template_vmids():
        raise NotFoundError(f"VM template {template_id} not found")
    platform_nodes = _platform_template_nodes()
    platform_connections = _platform_template_connections(platform_nodes)
    # 單連線要看設定裡的連線數，不看這次答得上來的連線數：一條連線
    # 斷線時清單只剩一條，不代表平台只有一條連線。
    single_connection = len(_connection_keys()) <= 1

    def _matches(listed: list[tuple[int | None, list[dict]]]) -> list[dict]:
        return [
            vm
            for key, vms in listed
            for vm in _in_own_pool(key, vms)
            if _has_vmid(vm, template_id)
            and _is_template_guest(
                vm,
                key,
                platform_connections,
                platform_nodes,
                single_connection=single_connection,
            )
        ]

    found = _single_match(_matches(_raw_vms_by_connection()), template_id)
    if found is None:
        # 快取裡沒有可能只是剛建立：重抓一次再下結論（與 find_resource 一致）
        found = _single_match(
            _matches(_raw_vms_by_connection(fresh=True)), template_id
        )
    if found is None:
        raise NotFoundError(f"VM template {template_id} not found")
    return found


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
    """PUT /nodes/{node}/{type}/{vmid}/config

    平台的 ``cores`` 一律是總 vCPU 數。PVE 的 ``cores`` 卻是每個 socket 的
    核心數，寫入時若不把 ``sockets`` 正規化成 1，範本母機帶著 sockets=2 的
    機器寫 cores=4 會變成 8 vCPU。呼叫端若同時明確給了 ``sockets`` 就尊重
    它；LXC 沒有 ``sockets`` 欄位，不加。
    """
    if (
        resource_type == "qemu"
        and "cores" in params
        and "sockets" not in params
    ):
        params = {**params, "sockets": 1}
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

# VM 行程還在、但沒有在執行的狀態（qemu-server 的 vm_is_paused）：PVE 對它們不收
# start 與 shutdown，要恢復執行得送 resume
PAUSED_QMP_STATES = frozenset({"paused", "prelaunch", "suspended"})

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
) -> bool:
    """依電源動作把 guest config 的 ``onboot`` 對齊到應有狀態（best-effort）。

    寫入失敗（例如 guest 被 backup/snapshot 鎖住）只記 warning，不能讓
    已成功送出的電源動作跟著報錯；下一次開關機會再對齊一次。

    回傳 ``onboot`` 現在是不是應有的值（這個動作不必改它也算是）。寫不進去的
    後果由呼叫端判斷：一般的開關機不必理會，不能讓機器自己開起來的要看。
    """
    onboot = _ONBOOT_BY_ACTION.get(action)
    if onboot is None:
        return True
    try:
        update_config(node, vmid, resource_type, onboot=onboot)
    except Exception as exc:
        logger.warning(
            "Failed to sync onboot=%s for %s %s on %s after %s: %s",
            onboot, resource_type, vmid, node, action, exc,
        )
        return False
    return True


def control(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    action: str,
    *,
    wait_timeout_seconds: float | None = None,
) -> bool:
    """Execute a power action on a resource.

    ``wait_timeout_seconds`` 有值時阻塞等待 PVE 任務結束：任務失敗拋
    ``ProxmoxError``（訊息含 task log tail，可辨識 vGPU 開機失敗等原因），
    逾時拋 ``TimeoutError``（任務在 PVE 端照跑）。預設 fire-and-forget。

    電源動作送出成功後會順手把 ``onboot`` 對齊（start/resume/reboot/reset → 1，
    stop/shutdown/suspend → 0），見 :func:`sync_onboot`。回傳的是它的結果：False
    代表電源動作做了、``onboot`` 卻沒寫進去。
    """
    policy = _task_wait_policy.get()
    power_action = getattr(_resource_api(node, vmid, resource_type).status, action)
    with _task_submission(node, action=action, resource_type=resource_type):
        upid = power_action.post()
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
    return sync_onboot(node, vmid, resource_type, action)


# 取消舊關機任務後最多等這麼久：舊任務握著機器的設定鎖，強制停止送出前
# 必須等它停下來，否則 PVE 會以逾時鎖拒絕 stop。
_CANCEL_TASK_TIMEOUT_SECONDS = 10.0


def cancel_task(node: str, task_id: str, *, timeout_seconds: float = _CANCEL_TASK_TIMEOUT_SECONDS) -> bool:
    """取消一筆還在跑的 PVE 任務，並等它停下來。

    任務已結束（或 PVE 已清掉紀錄）時不送取消，直接回 ``True``。取消後只看
    任務是否停下來，不看 ``exitstatus``：被取消的任務以失敗結束是預期的，
    只要它不再握著設定鎖就能送下一個動作。逾時或送取消失敗時拋例外，
    呼叫端不可假裝已取消。
    """
    task_api = get_proxmox_api_for_node(node).nodes(node).tasks(task_id)
    try:
        status = task_api.status.get()
    except ResourceException as exc:
        if exc.status_code == 400 and "no such task" in str(exc):
            return True
        raise
    if isinstance(status, dict) and status.get("status") == "stopped":
        return True
    try:
        task_api.delete()
    except ResourceException as exc:
        if exc.status_code == 400 and "no such task" in str(exc):
            return True
        raise
    try:
        basic_blocking_task_status(node, task_id, timeout_seconds=timeout_seconds)
    except PveTaskFailedError:
        # 任務停下來了，只是以失敗結束：取消的目的已達成
        return True
    return True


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
_QEMU_DISK_KEY_RE = re.compile(r"^(scsi|virtio|sata|ide|nvme)\d{1,2}$")


def _parse_boot_order(raw: Any) -> list[str]:
    """``boot`` 的 ``order=`` 順序；舊格式（``cdn`` 等）沒有 order= 就回空。"""
    if not raw:
        return []
    for part in str(raw).split(","):
        part = part.strip()
        if part.startswith("order="):
            return [p.strip() for p in part[len("order=") :].split(";") if p.strip()]
    return []


def _is_bootable_disk_value(value: Any) -> bool:
    """磁碟設定是不是能開機的實體磁碟（不是光碟槽、也不是 cloud-init 磁碟）。"""
    if not value:
        return False
    text = str(value).lower()
    return "media=cdrom" not in text and "cloudinit" not in text and "cloud-init" not in text


def qemu_boot_disk(config: dict[str, Any]) -> tuple[str, str] | None:
    """qemu config 的開機磁碟 (key, 原始設定字串)；找不到回 None。

    PVE 現在以 ``boot: order=...`` 記開機順序，``bootdisk`` 是舊欄位，新建的
    VM 通常沒有。先依 order= 取第一個有設定、能開機的磁碟；沒有 order= 才
    看 ``bootdisk``，最後才依 scsi0 → virtio0 → sata0 → ide0 取第一顆能開機
    的磁碟。轉範本偵測磁碟大小、克隆後調整磁碟與規格調整都用同一套判斷。
    """
    for key in _parse_boot_order(config.get("boot")):
        if _QEMU_DISK_KEY_RE.match(key) and _is_bootable_disk_value(config.get(key)):
            return key, str(config[key])
    bootdisk = str(config.get("bootdisk") or "")
    if bootdisk and _is_bootable_disk_value(config.get(bootdisk)):
        return bootdisk, str(config[bootdisk])
    for key in _QEMU_BOOT_DISK_KEYS:
        if _is_bootable_disk_value(config.get(key)):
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
    guest = _resource_api(node, vmid, resource_type)
    task = _submit_and_wait(
        node,
        lambda: guest.resize.put(disk=disk, size=size),
        lease_timeout_seconds=_long_task_timeout(),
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
    guest = _resource_api(node, vmid, resource_type)
    return _submit_and_wait(
        node,
        lambda: guest.snapshot.post(**params),
        timeout_seconds=wait_timeout_seconds,
    )


def delete_snapshot(
    node: str, vmid: int, resource_type: ResourceType, snapname: str
) -> str:
    _validate_snapname(snapname)
    guest = _resource_api(node, vmid, resource_type)
    return _submit_and_wait(node, lambda: guest.snapshot(snapname).delete())


def rollback_snapshot(
    node: str, vmid: int, resource_type: ResourceType, snapname: str
) -> str:
    _validate_snapname(snapname)
    guest = _resource_api(node, vmid, resource_type)
    # 回滾之後還要恢復顯卡、重新開機，提早放手會把這些步驟一起丟掉
    return _submit_and_wait(
        node,
        lambda: guest.snapshot(snapname).rollback.post(),
        lease_timeout_seconds=_long_task_timeout(),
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
    vzdump = get_proxmox_api_for_node(node).nodes(node).vzdump
    return _submit_and_wait(
        node,
        lambda: vzdump.post(**params),
        timeout_seconds=wait_timeout_seconds,
        lease_timeout_seconds=_long_task_timeout(),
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
            node,
            submit,
            timeout_seconds=wait_timeout_seconds,
            lease_timeout_seconds=_long_task_timeout(),
            always=True,
        )
    finally:
        # 還原會重建機器：成功或半途失敗，快取的叢集清單都不可信
        invalidate_cluster_resources_cache()
    return task


def _restore_backup_protection(volume: Any, volid: str) -> None:
    """把刪除前解除的保護設回來；設不回去記 ERROR，原來的刪除錯誤仍要往上拋。"""
    try:
        volume.put(protected=1)
    except Exception:
        logger.error(
            "Failed to restore protection on backup %s after a failed deletion; "
            "the backup is currently unprotected",
            volid,
            exc_info=True,
        )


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

    刪除失敗時若能確定任務已經結束（或根本沒開始），把保護設回來，備份還在
    時才不會被共用儲存上的排程 prune 清掉。任務結果不明時不可貿然設回
    （任務可能還在刪），只記 ERROR 標明這份備份目前沒有保護。
    """
    volume = get_proxmox_api_for_node(node).nodes(node).storage(storage).content(volid)
    protection_cleared = False
    try:
        volume.put(protected=0)
        protection_cleared = True
    except Exception:
        # 本來就沒保護、或 storage 不支援保護旗標：直接往下刪，刪不掉再報錯
        logger.debug("Could not clear protection on backup %s", volid, exc_info=True)
    try:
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
    except PveTaskFailedError:
        # 任務已停下且非 OK：刪除沒成功，備份還在
        if protection_cleared:
            _restore_backup_protection(volume, volid)
        raise
    except Exception as exc:
        if protection_cleared and task_never_started(exc):
            # PVE 明確拒絕、任務沒開始：備份還在，可以把保護設回來
            _restore_backup_protection(volume, volid)
        elif protection_cleared:
            logger.error(
                "Backup %s deletion outcome is unknown after the protection "
                "was cleared; the backup is currently unprotected: %s",
                volid,
                exc,
            )
        raise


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
    guest = _resource_api(node, vmid, "qemu")
    try:
        with _task_submission(node):
            task = guest.migrate.post(**params)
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
    guest = _resource_api(node, vmid, resource_type)
    with _task_submission(node):
        task = guest.delete(**params)
        try:
            _wait_for_task(
                node, task, always=True, lease_timeout_seconds=_delete_timeout()
            )
        finally:
            invalidate_cluster_resources_cache()
    policy = _task_wait_policy.get()
    if policy is not None and policy.on_guest_deleted is not None:
        policy.on_guest_deleted(vmid)
    return task


def submit_abandoned_guest_removal(
    node: str, vmid: int, resource_type: ResourceType, *, running: bool
) -> str:
    """刪除一台建到一半就沒人接手的機器：只送出，不等它做完，回傳 UPID。

    PVE 不刪執行中的機器，``running`` 時這一次只送停止，由呼叫端之後再來一次。
    複製出來的機器會帶著範本母機的 ``protection``，不先解除 PVE 會拒絕刪除。
    圍欄由呼叫端（租約對帳）自己寫，這裡不經過 ``_task_submission``。
    """
    if running:
        task = _resource_api(node, vmid, resource_type).status.stop.post()
        return str(task).strip() if task is not None else ""
    update_config(node, vmid, resource_type, protection=0)
    params: dict[str, Any] = {"purge": 1}
    if resource_type == "qemu":
        params["destroy-unreferenced-disks"] = 1
    try:
        task = _resource_api(node, vmid, resource_type).delete(**params)
    finally:
        invalidate_cluster_resources_cache()
    return str(task).strip() if task is not None else ""


# PVE 不帶 limit 只回 50 筆；進行中的任務加上還沒歸檔的不會到這個數量
_ACTIVE_TASK_LIST_LIMIT = 1000


def list_running_tasks(node: str) -> list[dict]:
    """GET /nodes/{node}/tasks?source=active：這個節點上還在跑的任務。

    這份清單也含剛結束、還沒歸檔的任務（有 ``endtime``），要排除。任務是平台自己
    的帳號開的，不需要 Sys.Audit 就看得到。
    """
    tasks = get_proxmox_api_for_node(node).nodes(node).tasks.get(
        source="active", limit=_ACTIVE_TASK_LIST_LIMIT
    )
    return [
        task
        for task in tasks or []
        if not task.get("endtime")
        and str(task.get("status") or "RUNNING") == "RUNNING"
    ]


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


def _is_expected_no_ip_error(exc: Exception) -> bool:
    """例外是不是「機器／agent 沒在跑所以沒有 IP」這種預期中的情況。

    權限不足、逾時與代理層錯誤不是：那些要往上拋，由呼叫端記 warning
    並退回快取。狀態碼要先判斷再看訊息，否則帶著 agent 字樣的 403
    會被誤當成「沒有 IP」。訊息比照 ``guest.py`` 的 agent 不可用字樣。
    """
    if isinstance(exc, ResourceException):
        try:
            status = int(exc.status_code)
        except (TypeError, ValueError):
            return False
        if status in (401, 403, 408, 502, 503, 504) or 595 <= status < 600:
            return False
        if status == 501:
            return True
    from app.infrastructure.proxmox.guest import AGENT_UNAVAILABLE_MARKERS

    text = str(exc).lower()
    return any(marker in text for marker in AGENT_UNAVAILABLE_MARKERS)


def get_ip_address(node: str, vmid: int, resource_type: ResourceType) -> str | None:
    """取得 VM 的 IP 位址，掃描全部網卡（跳過 loopback / link-local）。

    只有機器／guest agent 沒在跑才回 None；其他錯誤（權限、逾時、回傳
    格式異常）記 ERROR 後往上拋，不可和「真的沒有 IP」混在一起。
    """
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
    except Exception as exc:
        if _is_expected_no_ip_error(exc):
            logger.debug("No IP for VMID %s on %s: %s", vmid, node, exc)
            return None
        logger.error(
            "Failed to get IP for VMID %s on %s: %s", vmid, node, exc, exc_info=True
        )
        raise
    return None


# ---------------------------------------------------------------------------
# Current specs (parsed from config)
# ---------------------------------------------------------------------------


def _config_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# PVE 以能整除的最大單位輸出 size：1024G 會變成 1T，不是整數 GiB 的
# 磁碟（例如雲端映像檔的 3584M）會以 M 輸出。換算與 template_service 的
# _parse_disk_size_gb 相同：T 乘 1024、M／K 無條件進位成 GB，真的解析不了才回 None。
_DISK_SIZE_GB_FACTORS = {"": 1.0, "K": 1 / 1024**2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}


def _parse_disk_size_gb(disk_value: str) -> int | None:
    """從磁碟設定字串的 ``size=`` 解析容量（GB，整數）。"""
    match = re.search(
        r"size=(\d+(?:\.\d+)?)([KMGT]?)(?:[,\)]|$)",
        disk_value,
        re.IGNORECASE,
    )
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    gib = value * _DISK_SIZE_GB_FACTORS[match.group(2).upper()]
    if gib <= 0:
        return 0
    return max(1, math.ceil(gib - 1e-9))


def get_current_specs(node: str, vmid: int, resource_type: ResourceType) -> dict:
    """Returns {"cpu": int|None, "memory": int|None, "disk": int|None}.

    讀實際生效值（current=1），規格調整申請的「目前規格」才不會抄到
    尚未生效的 pending 設定。

    ``cpu`` 是總 vCPU 數：QEMU 的 ``cores`` 是每個 socket 的核心數，
    要乘上 ``sockets``（沒有時預設 1）；LXC 的 ``cpus`` 本來就是總數。
    """
    config = get_config(node, vmid, resource_type, current=True)

    if resource_type == "qemu":
        cores = _config_int(config.get("cores"))
        if cores is not None:
            sockets = _config_int(config.get("sockets")) or 1
            if sockets <= 0:
                sockets = 1
            current_cpu: int | None = cores * sockets
        else:
            current_cpu = _config_int(config.get("cpus"))
    else:
        current_cpu = _config_int(config.get("cpus") or config.get("cores"))
    current_memory = config.get("memory")
    current_disk = None

    disk = main_disk(config, resource_type)
    if disk is not None:
        current_disk = _parse_disk_size_gb(disk[1])

    return {"cpu": current_cpu, "memory": current_memory, "disk": current_disk}


# ---------------------------------------------------------------------------
# LXC creation
# ---------------------------------------------------------------------------


def create_lxc(node: str, **config) -> str:
    """Create an LXC container and wait for the task to finish. Returns UPID."""
    proxmox = get_proxmox_api_for_node(node)
    creates = GuestCreation(
        vmid=int(config["vmid"]),
        resource_type="lxc",
        name=str(config.get("hostname") or ""),
    )
    with _task_submission(node, creates=creates):
        task = proxmox.nodes(node).lxc.create(**config)
        try:
            _wait_for_task(
                node, task, always=True, lease_timeout_seconds=_long_task_timeout()
            )
        finally:
            invalidate_cluster_resources_cache()
    return task


# ---------------------------------------------------------------------------
# VM clone + configure
# ---------------------------------------------------------------------------


def clone_vm(node: str, template_id: int, **clone_config) -> str:
    """Clone a VM template and wait. Returns UPID."""
    proxmox = get_proxmox_api_for_node(node)
    creates = _cloned_guest(template_id, "qemu", clone_config)
    _end_vmid_allocation(creates.vmid)
    with _task_submission(node, creates=creates):
        task = proxmox.nodes(node).qemu(template_id).clone.post(**clone_config)
        try:
            _wait_for_task(
                node, task, always=True, lease_timeout_seconds=_long_task_timeout()
            )
            _finish_clone(node, task, creates, clone_config)
        finally:
            invalidate_cluster_resources_cache()
    return task


def clone_lxc(node: str, template_id: int, **clone_config) -> str:
    """Clone an LXC container and wait. Returns UPID.

    來源可能是一般 CT（平台範本），同一個來源的複製以 ``clone_source_lock`` 排隊。
    VMID 配發鎖要在排隊之前放開，不然全平台的建機都得等前面那一台複製完。
    """
    creates = _cloned_guest(template_id, "lxc", clone_config)
    _end_vmid_allocation(creates.vmid)
    with clone_source_lock(template_id):
        # 排完隊才取 client：等待可能比 PVE 的登入 ticket 還久
        proxmox = get_proxmox_api_for_node(node)
        with _task_submission(node, creates=creates):
            task = proxmox.nodes(node).lxc(template_id).clone.post(**clone_config)
            try:
                _wait_for_task(
                    node,
                    task,
                    always=True,
                    lease_timeout_seconds=_long_task_timeout(),
                )
                _finish_clone(node, task, creates, clone_config)
            finally:
                invalidate_cluster_resources_cache()
    return task


def _cloned_guest(
    template_id: int, resource_type: ResourceType, clone_config: dict[str, Any]
) -> GuestCreation:
    name_key = "hostname" if resource_type == "lxc" else "name"
    return GuestCreation(
        vmid=int(clone_config["newid"]),
        resource_type=resource_type,
        name=str(clone_config.get(name_key) or ""),
        source_vmid=template_id,
    )


def _finish_clone(
    node: str, task: str, creates: GuestCreation, clone_config: dict[str, Any]
) -> None:
    """清掉從範本抄來的標記；清不掉時讓這台已經建好的機器留下回收紀錄。

    到這裡 PVE 上已經有新機器，呼叫端卻只會看到「複製失敗」，不會回滾一台它
    以為沒建出來的機器。把圍欄重新登記回去，租約結束後就由對帳把機器刪掉。
    """
    try:
        _clear_inherited_template_marks(
            str(clone_config.get("target") or node),
            creates.vmid,
            creates.resource_type,
        )
    except Exception:
        policy = _task_wait_policy.get()
        submission = _task_submission_state.get()
        if policy is not None and submission is not None:
            task_id = str(task).strip()
            submission.fence.register(task_id, node)
            if policy.on_task_unresolved is not None:
                policy.on_task_unresolved(task_id, node)
        raise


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
    """DB 已登記但 PVE 可能看不到的 VMID（資源列、IP 預留、操作租約、未結案挖礦事件）。

    PVE 端機器被直接刪掉後 resources 列可能還在；併發 plan 也會先在
    ip_allocation 預留 VMID 才去 PVE 建機。nextid 看不到這些，撞到就會在
    PVE 建好機器之後才因主鍵衝突失敗。

    租約還有效（未過期，或留著沒解決的圍欄）的 VMID 也算：PVE 上可能還有任務
    要動這個號碼，配出去的機器也拿不到租約，每次建機都會撞在同一個號碼上。
    """
    from sqlmodel import Session, col, or_, select

    from app.core.db import engine
    from app.models import (
        IpAllocation,
        MiningIncident,
        MiningIncidentStatus,
        Resource,
        ResourceOperationLease,
    )
    from app.models.trash import with_trashed

    with Session(engine) as session:
        # 資源回收桶裡的機器照樣占著它的 VMID
        claimed = set(session.exec(with_trashed(select(Resource.vmid))).all())
        claimed.update(
            vmid
            for vmid in session.exec(select(IpAllocation.vmid)).all()
            if vmid is not None
        )
        # 未結案挖礦事件的 VMID 不可配給新機器：事件只以 vmid 關聯，配出去
        # 後新機器會被前一台的事件擋住偵測、TTL 與搬移。事件結案前號碼
        # 留著，管理員審核完才會釋放。
        claimed.update(
            session.exec(
                select(MiningIncident.vmid).where(
                    col(MiningIncident.status).in_(
                        (
                            MiningIncidentStatus.detected,
                            MiningIncidentStatus.suspended,
                        )
                    )
                )
            ).all()
        )
        claimed.update(
            session.exec(
                select(ResourceOperationLease.vmid).where(
                    or_(
                        col(ResourceOperationLease.pending_tasks) != "[]",
                        col(ResourceOperationLease.expires_at) > datetime.now(UTC),
                    )
                )
            ).all()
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


def _disabled_connection_keys(enabled_keys: Iterable[int | None]) -> list[int]:
    """已登記但停用中的連線 id（``enabled_keys`` 以外）。

    讀不到註冊清單時讓例外往外拋，不可回空清單繼續配號：停用連線不會
    被列出避讓，上次列到的 VMID 也不會套用，停用連線上未登記機器的
    號碼可能被配出去。與 ``_db_claimed_vmids``、``_db_template_vmids``
    一樣，資料庫讀不到就不能配號。
    """
    registered = _registered_connection_ids()
    enabled = set(enabled_keys)
    return [connection_id for connection_id in registered if connection_id not in enabled]


def _remember_vmids_for_connection(
    connection_id: int | None, vms: Iterable[dict]
) -> set[int]:
    """記下這條連線剛列到的 VMID，回傳可讀到的 VMID 集合。"""
    vmids: set[int] = set()
    for vm in vms:
        try:
            vmids.add(int(vm["vmid"]))
        except (KeyError, TypeError, ValueError):
            continue
    with _cluster_resources_lock:
        _LastSeenVmids.by_connection[connection_id] = frozenset(vmids)
    return vmids


def next_vmid() -> int:
    """回傳一個在所有連線上、以及 DB 登記中都未使用的 VMID。

    多連線架構下各入口的 ``cluster.nextid`` 彼此獨立，可能互相碰撞，
    因此取所有連線 nextid 的最大值，再對彙總的既有 VMID 遞增避讓。
    某個連線連不上時照常配號，但另外避開該連線上次列到的 VMID 與範本 VMID。
    停用中的連線不參與 nextid，但要盡量列出它的 VMID 避開；列不到時
    視為連不上，套用上次列到的 VMID 與範本 VMID。DB 登記的範本 VMID
    一律避開：母機可能被人直接從 PVE 刪掉，PVE 清單看不到、DB 資源列
    也已移除，配到同號的新機器會被誤認成範本母機。
    """
    keys = _connection_keys()
    if not keys:
        raise ProxmoxError(t("proxmox.no_enabled_connections"))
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
        raise ProxmoxError(t("proxmox.unavailable"))

    # nextid 回的是最小空號；被 DB 擋下往上遞增時可能踩到 PVE 已用的 VMID，
    # 所以單連線也要一併避開 PVE 現有機器
    listing_started_at = time.monotonic()
    used = (
        {int(r["vmid"]) for r in _raw_vms(fresh=True)}
        | _db_claimed_vmids()
        | _db_template_vmids()
    )
    for disabled_key in _disabled_connection_keys(keys):
        try:
            used |= _remember_vmids_for_connection(
                disabled_key, list_connection_vms(disabled_key)
            )
        except Exception as exc:
            unreachable.add(disabled_key)
            logger.warning(
                "Failed to list disabled Proxmox connection %s for VMID allocation: %s",
                disabled_key,
                exc,
            )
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

    資源回收桶裡的範本不列（見 ``trashed_template_vmids``）。平台範本的身分
    以連線比對，同號的一般機器不會被誤認。同一 VMID 出現多個範本母機時
    呼叫端以 vmid 當鍵，無法分辨就排除並記 ERROR，不可任選一台。
    """
    platform_nodes = _platform_template_nodes()
    platform_connections = _platform_template_connections(platform_nodes)
    trashed = trashed_template_vmids()
    listed = _raw_vms_by_connection()
    # 單連線要看設定裡的連線數，不看這次答得上來的連線數（一條連線
    # 斷線時清單只剩一條，不代表平台只有一條連線）。
    single_connection = len(_connection_keys()) <= 1
    candidates: list[dict[str, Any]] = []
    for key, vms in listed:
        for vm in _in_own_pool(key, vms):
            try:
                vmid = int(vm["vmid"])
            except (KeyError, TypeError, ValueError):
                continue
            if vmid not in trashed and _is_template_guest(
                vm,
                key,
                platform_connections,
                platform_nodes,
                single_connection=single_connection,
            ):
                candidates.append(vm)
    counts: dict[int, int] = {}
    for vm in candidates:
        vmid = int(vm["vmid"])
        counts[vmid] = counts.get(vmid, 0) + 1
    duplicates = sorted(vmid for vmid, count in counts.items() if count > 1)
    if duplicates:
        logger.error(
            "Duplicate template VMIDs across Proxmox connections: %s; "
            "excluding them from the template list",
            duplicates,
        )
    return [vm for vm in candidates if int(vm["vmid"]) not in duplicates]


# OS 範本（vztmpl）是管理員在 PVE 上手動放的，很少變動，快取久一點，
# 避免每次開申請表單都逐節點打一輪 PVE。連線設定變更時隨 client 世代失效。
_LXC_TEMPLATE_CACHE_TTL_SECONDS = 15 * 60.0
# 這輪有節點查詢失敗、沿用上一輪結果，或有登記且啟用的節點沒列到時
# 只快取這麼久，下一次呼叫就重抓，免得暫時斷線把節點的範本從清單上
# 消失一整個快取週期（第一輪就缺節點、沒有上一輪可沿用時也一樣）。
_LXC_TEMPLATE_RETRY_TTL_SECONDS = 30.0
_lxc_template_cache_lock = threading.Lock()


class _LxcTemplateCache:
    """節點 → 該節點 iso_storage 上的 vztmpl 項目（集中在物件上，避免 global 重新指派）。"""

    def __init__(self) -> None:
        self.contents: dict[str, list[dict[str, Any]]] = {}
        self.refreshed_at = 0.0
        self.generation = -1
        self.ttl_seconds = _LXC_TEMPLATE_CACHE_TTL_SECONDS


_lxc_template_cache = _LxcTemplateCache()


def _copy_template_contents(
    contents: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    return {node: [dict(item) for item in items] for node, items in contents.items()}


def _registered_enabled_node_names() -> set[str] | None:
    """平台登記中、且未被管理員停用的節點名稱；DB 讀不到時回 None。"""
    try:
        from sqlmodel import Session

        from app.core.db import engine
        from app.repositories.proxmox_node import get_all_nodes

        with Session(engine) as session:
            return {
                node.name for node in get_all_nodes(session) if node.enabled
            }
    except Exception:
        logger.error(
            "Unable to read registered Proxmox nodes; keeping previously "
            "listed LXC templates for nodes missing from this listing",
            exc_info=True,
        )
        return None


def _lxc_template_contents() -> dict[str, list[dict[str, Any]]]:
    """節點 → vztmpl 項目（TTL 快取）。

    個別節點查詢失敗時沿用該節點上一輪的結果並記 warning；從沒查到過的
    節點才視為沒有範本。節點沒出現在這輪 ``get_available_nodes()``（連線
    斷線或節點暫時離線）但仍登記在平台時，也沿用上一輪結果：不然節點
    會從清單上消失一整個快取週期，建置時還會以為它沒有範本。這輪有
    節點查詢失敗、或有登記且啟用的節點沒列到時，快取只用短 TTL，
    下一次呼叫就重抓；第一輪就缺節點、沒有上一輪可沿用時也一樣。
    """
    generation = client_generation()
    now = time.monotonic()
    with _lxc_template_cache_lock:
        if (
            _lxc_template_cache.generation == generation
            and now - _lxc_template_cache.refreshed_at < _lxc_template_cache.ttl_seconds
        ):
            return _copy_template_contents(_lxc_template_cache.contents)
        previous = (
            _lxc_template_cache.contents
            if _lxc_template_cache.generation == generation
            else {}
        )

    contents: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    needs_retry = False
    for node in get_available_nodes():
        node_name = str(node.get("node") or node.get("name") or "")
        if not node_name:
            continue
        seen.add(node_name)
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
            # 有沒有上一輪可沿用都一樣：缺了這個節點的結果不可快取
            # 一整個長 TTL，免得暫時斷線把節點的範本從清單上消失太久。
            needs_retry = True
            continue
        contents[node_name] = [
            item for item in items if item.get("content") == "vztmpl"
        ]

    # 登記節點清單要無論上一輪有沒有資料都查：第一輪 previous 為空時，
    # 沒列到的登記節點沒有上一輪可沿用，但仍要用短 TTL 儘早重抓，
    # 不能因為沒有舊資料就把缺失快取一整個長 TTL。
    registered = _registered_enabled_node_names()
    missing = [name for name in previous if name not in seen]
    for node_name in missing:
        if registered is None or node_name in registered:
            logger.warning(
                "Node %s is missing from this listing; keeping its "
                "previously listed LXC templates",
                node_name,
            )
            contents[node_name] = previous[node_name]
            needs_retry = True
    if registered is not None:
        for node_name in registered:
            if node_name in seen or node_name in previous:
                continue
            logger.warning(
                "Registered node %s is missing from this listing; "
                "its LXC templates were not listed this round",
                node_name,
            )
            needs_retry = True

    with _lxc_template_cache_lock:
        _lxc_template_cache.contents = contents
        _lxc_template_cache.refreshed_at = time.monotonic()
        _lxc_template_cache.generation = generation
        _lxc_template_cache.ttl_seconds = (
            _LXC_TEMPLATE_RETRY_TTL_SECONDS
            if needs_retry
            else _LXC_TEMPLATE_CACHE_TTL_SECONDS
        )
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


def _ticket_timeout(cfg: ProxmoxSettings) -> httpx.Timeout:
    """ticket／vncproxy 請求的逾時：讀取用連線的 ``api_timeout``，連線階段
    沿用其他 PVE 請求的 ``PROXMOX_CONNECT_TIMEOUT``，不可用 httpx 預設的 5 秒。"""
    return httpx.Timeout(
        float(cfg.api_timeout),
        connect=min(PROXMOX_CONNECT_TIMEOUT, float(cfg.api_timeout)),
    )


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

    async with httpx.AsyncClient(verify=verify, timeout=_ticket_timeout(cfg)) as client:
        try:
            resp = await client.post(
                f"https://{host}:{cfg.port}/api2/json/access/ticket",
                data={
                    "username": cfg.user,
                    "password": cfg.password,
                },
            )
        except httpx.HTTPError as exc:
            raise ProxmoxError(
                f"Proxmox session authentication failed: {exc}"
            ) from exc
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

    async with httpx.AsyncClient(verify=verify, timeout=_ticket_timeout(cfg)) as client:
        try:
            resp = await client.post(
                f"https://{host}:{cfg.port}/api2/json/nodes/{node}/qemu/{vmid}/vncproxy",
                data={"websocket": 1},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ProxmoxError(
                f"Proxmox VNC ticket creation failed: {exc}"
            ) from exc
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
