"""Short-transaction, per-VM leases for operations that touch PVE state.

The lease row, rather than a database transaction or an in-process lock, is
the mutex.  This is important for PgBouncer transaction pooling and for
workers in different processes: acquire and release each commit their own
short transaction, while Proxmox calls happen after acquire has committed.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from sqlmodel import Session, col, func, select

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ConflictError
from app.models import ResourceOperationLease
from app.repositories import resource_operation_lease as lease_repo

if TYPE_CHECKING:
    from app.infrastructure.proxmox.operations import GuestCreation, TaskFence

DEFAULT_TTL_SECONDS = 300
# A migration can legitimately take longer than the ordinary operation TTL.
GPU_APPLY_TTL_SECONDS = max(
    DEFAULT_TTL_SECONDS, int(settings.GPU_MIGRATE_TIMEOUT_SECONDS) + 600
)

# How long after expiry a context that never signed off is treated as dead.
#
# A context that is alive keeps its row unexpired: it renews before every
# submission and at least every POLL_RENEW_SECONDS while it waits for a task, and
# a renewal needs a row that has not expired yet.  So once the row has expired,
# that context can neither submit another task nor finish a wait successfully,
# whether its process was killed or only stalled; it can at most still be inside
# the one request it sent right after renewing, whose fence is settled separately
# (by asking PVE).  The grace covers that request, clock skew between replicas and
# a worker restart.  The takeover itself is a compare-and-swap on the row.
#
# What this cannot stop is a process that freezes for longer than the TTL plus the
# grace and then sends a plain config write it had already decided on: PVE has no
# fencing token to reject it with.  That is equally true of a lease without fences.
CONTEXT_GRACE_SECONDS = 600
# The row is never renewed further ahead than this, whatever TTL the
# operation asked for: a killed process must not block the VM for hours.
# Long PVE waits survive because they renew every POLL_RENEW_SECONDS.
POLL_TTL_SECONDS = 900
POLL_RENEW_SECONDS = 60.0

# Bounds of one settle_abandoned_leases() run; it runs ahead of a VM creation.
_SETTLE_BATCH_SIZE = 5
_SETTLE_BUDGET_SECONDS = 15.0

# Operations that commit the IP of a new machine right before they take its lease.
_CREATION_OPERATIONS = ("provision", "provision_lxc", "provision_vm", "template_clone")


@dataclass(frozen=True)
class _CreatedGuest:
    """What the current lease knows about the machine that was created under it."""

    # A creation has ended on PVE and the machine is not confirmed to be gone.
    may_exist: Callable[[], bool]
    confirm_absent: Callable[[], None]


_current_owner: ContextVar[str | None] = ContextVar(
    "resource_operation_lease_owner", default=None
)
_current_lease_details: ContextVar[tuple[str, str, int] | None] = ContextVar(
    "resource_operation_lease_details", default=None
)
_current_lease_vmid: ContextVar[int | None] = ContextVar(
    "resource_operation_lease_vmid", default=None
)
_current_unresolved_check: ContextVar[Callable[[], bool] | None] = ContextVar(
    "resource_operation_lease_unresolved", default=None
)
_current_abandon_guest: ContextVar[Callable[[str, str, str], None] | None] = (
    ContextVar("resource_operation_lease_abandon_guest", default=None)
)
_current_leave_ip: ContextVar[Callable[[str], None] | None] = ContextVar(
    "resource_operation_lease_leave_ip", default=None
)
_current_created_guest: ContextVar[_CreatedGuest | None] = ContextVar(
    "resource_operation_lease_created_guest", default=None
)
_current_lease_session_factory: ContextVar[
    Callable[[], tuple[Session, bool]] | None
] = ContextVar("resource_operation_lease_session_factory", default=None)

logger = logging.getLogger(__name__)


def new_owner(operation: str) -> str:
    """Return a token that cannot be confused with a later retry."""
    return f"{operation}:{uuid.uuid4()}"


def current_owner() -> str | None:
    """Owner of the synchronous operation currently on this call stack."""
    return _current_owner.get()


def current_lease_vmid() -> int | None:
    return _current_lease_vmid.get()


def _lease_session(session: Session) -> tuple[Session, bool]:
    """Return a session for lease I/O and whether the caller must close it.

    Real request/worker sessions get an independent session on the same
    engine.  Thus committing a lease never commits the caller's request,
    allocation lock, or audit work.  Session-like test doubles are used
    directly; production callers always provide a real ``Session``.
    """
    if isinstance(session, Session):
        bind = session.get_bind()
        engine = getattr(bind, "engine", bind)
        return Session(bind=engine), True
    return session, False


def _operation_label(operation: str) -> str | None:
    """使用者看得到的租約操作名稱；沒有對應的語系 key 時回傳 ``None``。"""
    key = f"lease.operation.{operation}"
    label = t(key)
    return None if label == key else label


def _busy(
    *, operation: str | None = None, unconfirmed: bool = False
) -> ConflictError:
    """租約被占用時的 409：說出占用者正在做的事，而不是規格調整的套用。

    ``unconfirmed`` 是占用者已經不在、留下的請求不知道 PVE 有沒有開始做：沒有作業
    正在進行，但也不用人處理，對帳過了沉澱時間會自己解除（見
    ``lease_reconcile_service``）。
    """
    if unconfirmed:
        return ConflictError(t("lease.busy_unconfirmed"))
    label = _operation_label(operation) if operation else None
    if label:
        return ConflictError(t("lease.busy_with_operation", operation=label))
    return ConflictError(t("lease.busy"))


def _holder_state(session: Session, vmid: int) -> tuple[str | None, bool]:
    """占用這台機器的租約操作，與它是不是只剩結果待確認（只讀，不改列）。"""
    lease_session, close = _lease_session(session)
    try:
        row = lease_repo.get_lease(lease_session, vmid)
        if row is None:
            return None, False
        operation = row.operation
        try:
            pending = _decode_pending(getattr(row, "pending_tasks", "[]"))
        except ConflictError:
            # 圍欄寫壞時一樣不能放行；占用者名稱仍可用，是不是待確認看不出來。
            return operation, False
        return operation, _pending_unconfirmed(pending)
    finally:
        if close:
            lease_session.close()


def _busy_for_vmid(
    session: Session, vmid: int, *, fallback_operation: str | None = None
) -> ConflictError:
    """讀占用者後組出 409；讀不到占用者時退回呼叫端自己知道的操作名稱。"""
    operation, unconfirmed = _holder_state(session, vmid)
    return _busy(operation=operation or fallback_operation, unconfirmed=unconfirmed)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _decode_pending(value: object) -> list[dict]:
    """Decode the durable fence list; malformed state always fails closed."""
    if value is None or value == "":
        raise ConflictError("Invalid pending PVE task fence")
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError) as exc:
        raise ConflictError("Invalid pending PVE task fence") from exc
    if not isinstance(parsed, list) or any(
        not isinstance(item, dict) for item in parsed
    ):
        raise ConflictError("Invalid pending PVE task fence")
    return parsed


def _encode_pending(items: list[dict]) -> str:
    return json.dumps(items, separators=(",", ":"), sort_keys=True)


def _ip_fence(node: str, *, owner: str, operation: str, context_active: bool) -> dict:
    """A fence without a task: only the IP of the VMID still has to be released."""
    return {
        "fence_id": f"ip:{owner}",
        "task_id": "",
        "node": node,
        "unknown": True,
        "active_wait": False,
        "owner": owner,
        "operation": operation,
        "context_active": context_active,
        "submitted_at": datetime.now(UTC).isoformat(),
        # Without a name no machine is ever recognized as the one to remove.
        "creates": {"resource_type": "", "name": "", "source_vmid": None},
        "ip_only": True,
    }


def _pending_key(item: dict) -> tuple[str, str, bool]:
    # A pre-submission unknown fence and its returned UPID share a fence_id.
    # The id, rather than the mutable task_id/unknown representation, is what
    # lets the registration CAS replace that exact placeholder.
    fence_id = str(item.get("fence_id") or "")
    if fence_id:
        return (fence_id, str(item.get("node") or ""), False)
    return (
        str(item.get("task_id") or ""),
        str(item.get("node") or ""),
        bool(item.get("unknown")),
    )


def _change_pending_tasks(
    lease_session: Session,
    *,
    vmid: int,
    add: dict | None = None,
    remove: set[tuple[str, str, bool]] | None = None,
    abandon: set[tuple[str, str, bool]] | None = None,
    started: set[tuple[str, str, bool]] | None = None,
    deactivate_owner: str | None = None,
    owner: str | None = None,
    operation: str | None = None,
    expire: bool = False,
) -> bool:
    """Compare-and-swap pending tasks without holding a transaction during PVE I/O.

    ``abandon`` marks fences whose machine nobody will take care of any more.
    ``started`` marks fences whose machine the platform itself is about to power on.
    ``expire`` ends the lease in the same transaction and leaves only its fences.
    """
    for _attempt in range(4):
        lease = lease_repo.get_lease(lease_session, vmid)
        if lease is None:
            return False
        # Checking only in Python is not sufficient for a no-op removal: the
        # repository predicate below also verifies ownership atomically.
        if owner is not None and lease.owner != owner:
            return False
        if operation is not None and lease.operation != operation:
            return False
        raw_expected = getattr(lease, "pending_tasks", "[]")
        items = _decode_pending(raw_expected)
        expected = str(raw_expected)
        if add is not None:
            key = _pending_key(add)
            for index, item in enumerate(items):
                if _pending_key(item) == key:
                    # Preserve owner/context metadata when only wait state
                    # changes (running -> timed out).
                    items[index] = {**item, **add}
                    break
            else:
                items.append(add)
        if remove:
            items = [item for item in items if _pending_key(item) not in remove]
        if abandon:
            for item in items:
                if _pending_key(item) in abandon:
                    item["abandoned"] = True
        if started:
            for item in items:
                if _pending_key(item) in started:
                    item["started"] = True
        if deactivate_owner is not None:
            for item in items:
                if item.get("owner") == deactivate_owner:
                    item["context_active"] = False
        updated = _encode_pending(items)
        owner_scoped = owner is not None or operation is not None
        if updated == expected and not owner_scoped:
            return True
        if not isinstance(lease_session, Session):
            # The repository fixture for session-like test doubles keeps the
            # same model object in memory; production always uses a real Session.
            lease.pending_tasks = updated
            return True
        update_args = {
            "vmid": vmid,
            "expected": expected,
            "updated": updated,
        }
        if operation is not None:
            update_args["operation"] = operation
        if owner is not None:
            update_args["owner"] = owner
        if lease_repo.update_pending_tasks(lease_session, **update_args):
            if expire and owner is not None:
                now = datetime.now(UTC)
                # SQLAlchemy would apply the condition on expires_at to the loaded
                # row as well, and SQLite returns that column without a time zone.
                lease_session.expunge(lease)
                # Changes nothing when the lease has expired already.
                lease_repo.renew(
                    lease_session,
                    vmid=vmid,
                    operation=operation,
                    owner=owner,
                    expires_at=now,
                    now=now,
                )
            lease_session.commit()
            return True
        lease_session.rollback()
    return False


def _update_pending_for_vmid(
    session: Session,
    vmid: int,
    *,
    add: dict | None = None,
    remove: set[tuple[str, str, bool]] | None = None,
    abandon: set[tuple[str, str, bool]] | None = None,
    started: set[tuple[str, str, bool]] | None = None,
    deactivate_owner: str | None = None,
    owner: str | None = None,
    operation: str | None = None,
    expire: bool = False,
) -> bool:
    lease_session, close = _lease_session(session)
    try:
        return _change_pending_tasks(
            lease_session,
            vmid=vmid,
            add=add,
            remove=remove,
            abandon=abandon,
            started=started,
            deactivate_owner=deactivate_owner,
            owner=owner,
            operation=operation,
            expire=expire,
        )
    except Exception:
        lease_session.rollback()
        raise
    finally:
        if close:
            lease_session.close()


def _fail_closed_pending_for_vmid(
    session: Session,
    vmid: int,
    *,
    owner: str,
    operation: str,
    entry: dict,
) -> bool:
    """Persist a task fence after the ordinary registration CAS failed.

    The fallback is owner/operation scoped and uses the repository's separate
    owner-scoped operation.  It never writes a replacement owner's row.  A
    known UPID remains reconcilable; an empty UPID remains an unknown fence.
    """
    lease_session, close = _lease_session(session)
    try:
        for _attempt in range(4):
            lease = lease_repo.get_lease(lease_session, vmid)
            if (
                lease is None
                or lease.owner != owner
                or lease.operation != operation
            ):
                return False
            raw_expected = getattr(lease, "pending_tasks", "[]")
            items = _decode_pending(raw_expected)
            expected = str(raw_expected)
            task_id = str(entry.get("task_id") or "")
            node = str(entry.get("node") or "")
            # New entries carry a fence_id shared by the pre-submission
            # placeholder and its returned UPID.  Remove only that exact
            # identity; a task/node pair is not unique, especially for unknown
            # placeholders whose task_id is empty.  For a known legacy UPID,
            # also remove its old task/node representation for rolling upgrades.
            remove = {_pending_key(entry)}
            if task_id and not entry.get("unknown"):
                remove.add((task_id, node, False))
            items = [item for item in items if _pending_key(item) not in remove]
            items.append({**entry, "active_wait": False})
            updated = _encode_pending(items)
            if not isinstance(lease_session, Session):
                lease.pending_tasks = updated
                return True
            if lease_repo.update_pending_tasks_for_owner(
                lease_session,
                vmid=vmid,
                expected=expected,
                updated=updated,
                operation=operation,
                owner=owner,
            ):
                lease_session.commit()
                return True
            lease_session.rollback()
        return False
    except Exception:
        lease_session.rollback()
        raise
    finally:
        if close:
            lease_session.close()


def _task_status(node: str, task_id: str) -> dict:
    # Lazy import avoids a service/repository -> infrastructure initialization
    # cycle.  This is one bounded status request, never a polling loop.
    from app.infrastructure.proxmox.client import get_proxmox_api_for_node

    return get_proxmox_api_for_node(node).nodes(node).tasks(task_id).status.get()


def _resource_type_from_upid(task_id: str) -> str | None:
    """由 UPID 的任務型別推機器類型：``qm*`` 是 VM、``vz*`` 是容器。"""
    parts = str(task_id).split(":")
    if len(parts) >= 5:
        kind = parts[4]
        if kind.startswith("qm"):
            return "qemu"
        if kind.startswith("vz"):
            return "lxc"
    return None


def _sync_shutdown_onboot_after_settle(*, vmid: int, item: dict, verdict: object) -> None:
    """關機任務成功結束、機器已停下來後補寫 ``onboot=0``。

    只有逾時放手留下的圍欄會走到這裡：任務還在跑就補寫會被設定鎖擋住，
    任務失敗或機器仍在執行就不能假裝已關機。寫不進去只記 ERROR，
    圍欄照常解除，下一次電源動作會再對齊。
    """
    if item.get("power_action") != "shutdown":
        return
    if getattr(verdict, "task_exit_ok", None) is not True:
        return
    node = str(item.get("node") or "")
    task_id = str(item.get("task_id") or "")
    if not node or not task_id:
        return
    resource_type = item.get("resource_type") or _resource_type_from_upid(task_id)
    if resource_type not in ("qemu", "lxc"):
        logger.error(
            "Cannot sync onboot=0 for vmid=%s after a settled shutdown: "
            "resource type unknown (node=%s task=%s)",
            vmid,
            node,
            task_id,
        )
        return
    from app.infrastructure.proxmox import operations as proxmox_operations

    try:
        status = proxmox_operations.get_status(node, vmid, resource_type).get(
            "status"
        )
    except Exception:
        logger.error(
            "Cannot confirm vmid=%s stopped after a settled shutdown; "
            "leaving onboot untouched",
            vmid,
            exc_info=True,
        )
        return
    if status != "stopped":
        return
    try:
        synced = proxmox_operations.sync_onboot(
            node, vmid, resource_type, "shutdown"
        )
    except Exception:
        logger.error(
            "Failed to sync onboot=0 for vmid=%s after a settled shutdown",
            vmid,
            exc_info=True,
        )
        return
    if not synced:
        logger.error(
            "onboot=0 was not written for vmid=%s after a settled shutdown",
            vmid,
        )


def _reconcile_pending_tasks(
    lease_session: Session,
    *,
    vmid: int,
    pending: list[dict],
    run_followups: bool = False,
) -> tuple[bool, bool]:
    """Return ``(no_pending, release_old_lease)`` after bounded reconciliation."""
    lease = lease_repo.get_lease(lease_session, vmid)
    if lease is None or not pending:
        return False, False
    current_pending = _decode_pending(getattr(lease, "pending_tasks", "[]"))
    if current_pending != pending:
        # The caller's snapshot is stale.  Never reconcile or release a row
        # whose pending state changed while PVE I/O was being prepared.
        return False, False
    expected_owner = next(
        (item.get("owner") for item in pending if item.get("owner")), None
    )
    expected_operation = next(
        (item.get("operation") for item in pending if item.get("operation")), None
    )
    if expected_owner is not None and lease.owner != expected_owner:
        return False, False
    if expected_operation is not None and lease.operation != expected_operation:
        return False, False
    owner = lease.owner
    operation = lease.operation
    expected = str(lease.pending_tasks)
    expires_at = _as_utc(lease.expires_at)
    now = datetime.now(UTC)
    # Expiry alone is not proof that the process performing the final poll has
    # exited; see CONTEXT_GRACE_SECONDS for why expiry plus the grace is.
    if any(item.get("context_active", True) for item in pending) and (
        now < expires_at + timedelta(seconds=CONTEXT_GRACE_SECONDS)
    ):
        return False, False
    # PVE is asked below; do not keep a transaction open meanwhile.
    lease_session.rollback()

    # Imported here because the service depends on modules that use leases.
    from app.services.resource import lease_reconcile_service as reconcile

    completed: set[tuple[str, str, bool]] = set()
    never_created: set[tuple[str, str, bool]] = set()
    settled_verdicts: dict[tuple[str, str, bool], object] = {}
    abandoned: list[tuple[dict, dict]] = []
    for item in pending:
        try:
            verdict = reconcile.inspect_fence(
                lease_session,
                item,
                vmid=vmid,
                expires_at=expires_at,
                now=now,
                task_status=_task_status,
            )
        except Exception as exc:
            # Not knowing is not the same as "finished": keep the fence.
            lease_session.rollback()
            logger.warning(
                "Cannot reconcile PVE task %s on %s for vmid=%s: %s",
                item.get("task_id") or "(unknown)",
                item.get("node") or "(unknown node)",
                vmid,
                exc,
            )
            continue
        if verdict.state is reconcile.FenceState.SETTLED:
            completed.add(_pending_key(item))
            settled_verdicts[_pending_key(item)] = verdict
            if verdict.ip_unused:
                never_created.add(_pending_key(item))
        elif verdict.guest is not None:
            abandoned.append((item, verdict.guest))

    # Every entry describes the one machine of this lease, so a single removal
    # answers all of them; it has to wait while any of them is still open.
    if abandoned and len(completed) + len(abandoned) == len(pending):
        # Prefer a record that allows a running machine: the removal keeps only one
        # of them, and the machine may be running again at the next attempt.
        item, guest = max(
            abandoned, key=lambda found: reconcile.may_be_running(found[0])
        )
        _reclaim_abandoned_guest(
            lease_session,
            vmid=vmid,
            owner=owner,
            operation=operation,
            expected=expected,
            item=item,
            guest=guest,
        )
        return False, False

    # 還原等待逾時留下的待收尾狀態：PVE 還原任務結束後才補規格、顯卡、
    # 防火牆、憑證與電源。只由排程的 settle_abandoned_leases 執行
    # （run_followups=True）；其他路徑（取租約、查詢占用）不做收尾，也
    # 不可把圍欄拿掉，否則待收尾資訊會跟著圍欄一起消失。
    if any(item.get("restore_followup") for item in pending) and (
        len(completed) == len(pending)
    ):
        if not run_followups:
            return False, False
        try:
            _run_restore_followups(lease_session=lease_session, vmid=vmid, pending=pending)
        except _RestoreFollowupTakeoverLost:
            # 另一輪對帳先接手了這筆租約：不記嘗試、不動圍欄。
            lease_session.rollback()
            return False, False
        except Exception:
            lease_session.rollback()
            attempts = _record_restore_followup_failure(
                lease_session, vmid=vmid, pending=pending, owner=owner, operation=operation
            )
            if attempts >= _RESTORE_FOLLOWUP_MAX_ATTEMPTS:
                logger.error(
                    "Restore follow-up for vmid=%s failed %s times; giving up "
                    "and releasing its fence",
                    vmid, attempts,
                )
                # 收尾已由 complete_timed_out_restore 寫過失敗稽核：放掉
                # 圍欄與租約，機器留在關機，不要每輪無限重試、一直鎖住機器。
            else:
                logger.exception(
                    "Restore follow-up for vmid=%s failed (attempt %s); keeping "
                    "its fence for the next reconciliation round",
                    vmid, attempts,
                )
                return False, False

    can_release = len(completed) == len(pending)
    if never_created:
        if can_release:
            released = _release_vmid_with_ip(
                lease_session,
                vmid=vmid,
                owner=owner,
                operation=operation,
                expected=expected,
            )
            return released, released
        # The IP goes back together with the VMID.  While another fence still
        # holds the VMID, keep the ones that say the IP has to be released.
        completed -= never_created
    # 關機逾時放手時 control() 還沒走到 sync_onboot：任務確認成功結束、
    # 機器確認已停下來後，在解除圍欄（下一次操作可能就寫 onboot=1）之前
    # 補寫 onboot=0。任務失敗或機器仍在跑時不寫。
    for item in pending:
        if _pending_key(item) in completed:
            _sync_shutdown_onboot_after_settle(
                vmid=vmid, item=item, verdict=settled_verdicts.get(_pending_key(item))
            )
    if completed and not _change_pending_tasks(
        lease_session,
        vmid=vmid,
        remove=completed,
        owner=owner,
        operation=operation,
    ):
        return False, False
    lease = lease_repo.get_lease(lease_session, vmid)
    if (
        lease is None
        or lease.owner != owner
        or lease.operation != operation
        or _decode_pending(getattr(lease, "pending_tasks", "[]"))
    ):
        return False, False
    if can_release:
        lease_repo.release(
            lease_session,
            vmid=vmid,
            operation=operation,
            owner=owner,
        )
        lease_session.commit()
    return True, can_release


# 還原逾時收尾連續失敗這麼多次就放掉圍欄：永久失敗（例如機器設定已不存在、
# get_config 每次都拋錯）不可每輪無限重試、一直鎖住機器。
_RESTORE_FOLLOWUP_MAX_ATTEMPTS = 5


class _RestoreFollowupTakeoverLost(Exception):
    """另一輪對帳先接手了這筆租約，收尾不可再執行。"""


def _take_over_expired_lease_for_followup(
    lease_session: Session,
    *,
    vmid: int,
    owner: str,
    operation: str,
    expected_pending: str,
) -> bool:
    """以比對交換續約已過期的原租約列（owner／operation／pending 全部相符才續）。

    收尾要接手原租約的上下文執行：巢狀的 ``lease()`` 才會加入這筆租約，
    而不是被自己還在列上的圍欄擋下。圍欄本身不動，收尾成功才由呼叫端結清。
    """
    now = datetime.now(UTC)
    if not isinstance(lease_session, Session):
        lease = lease_repo.get_lease(lease_session, vmid)
        if (
            lease is None
            or lease.owner != owner
            or lease.operation != operation
            or str(getattr(lease, "pending_tasks", "[]")) != expected_pending
            or _as_utc(lease.expires_at) > now
        ):
            return False
        lease.expires_at = now + timedelta(seconds=POLL_TTL_SECONDS)
        return True
    from sqlalchemy import update
    from sqlalchemy.engine import CursorResult

    # 已載入的列在 SQLite 上會把 expires_at 讀回 naive 時間：bulk update 的
    # 同步評估會拿它和 aware 的 now 比，必須先 expunge（見 _change_pending_tasks
    # 的 expire 路徑同樣的做法）。
    lease_session.expunge_all()
    result = lease_session.execute(
        update(ResourceOperationLease)
        .where(
            ResourceOperationLease.vmid == vmid,
            ResourceOperationLease.owner == owner,
            ResourceOperationLease.operation == operation,
            ResourceOperationLease.pending_tasks == expected_pending,
            ResourceOperationLease.expires_at <= now,
        )
        .values(expires_at=now + timedelta(seconds=POLL_TTL_SECONDS))
    )
    if not isinstance(result, CursorResult) or result.rowcount != 1:
        lease_session.rollback()
        return False
    lease_session.commit()
    return True


@contextmanager
def _restore_followup_context(
    lease_session: Session,
    *,
    vmid: int,
    owner: str,
    operation: str,
    expected_pending: str,
) -> Iterator[None]:
    """接手原租約並設好上下文，讓收尾裡的巢狀 ``lease()`` 加入同一筆租約。"""
    if not _take_over_expired_lease_for_followup(
        lease_session,
        vmid=vmid,
        owner=owner,
        operation=operation,
        expected_pending=expected_pending,
    ):
        raise _RestoreFollowupTakeoverLost()
    tokens = [
        (_current_owner, _current_owner.set(owner)),
        (
            _current_lease_details,
            _current_lease_details.set((owner, operation, POLL_TTL_SECONDS)),
        ),
        (_current_lease_vmid, _current_lease_vmid.set(vmid)),
        (_current_unresolved_check, _current_unresolved_check.set(lambda: False)),
        (
            _current_lease_session_factory,
            _current_lease_session_factory.set(
                lambda: _lease_session(lease_session)
            ),
        ),
    ]
    try:
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def _record_restore_followup_failure(
    lease_session: Session,
    *,
    vmid: int,
    pending: list[dict],
    owner: str,
    operation: str,
) -> int:
    """在圍欄上記這次收尾失敗的嘗試次數，回傳最高的次數。"""
    attempts = 0
    for item in pending:
        if not isinstance(item.get("restore_followup"), dict):
            continue
        try:
            attempts = max(attempts, int(item.get("restore_followup_attempts") or 0))
        except (TypeError, ValueError):
            pass
    attempts += 1
    for item in pending:
        if not isinstance(item.get("restore_followup"), dict):
            continue
        _change_pending_tasks(
            lease_session,
            vmid=vmid,
            add={
                "fence_id": str(item.get("fence_id") or ""),
                "node": str(item.get("node") or ""),
                "restore_followup_attempts": attempts,
            },
            owner=owner,
            operation=operation,
        )
    return attempts


def _run_restore_followups(
    *, lease_session: Session, vmid: int, pending: list[dict]
) -> None:
    """Run the recorded follow-up for every settled restore fence.

    The fence is still on the row while this runs, so no other operation can
    take the VM; if the follow-up raises, the caller keeps the fence and the
    next reconciliation round retries it.
    """
    # Lazy import: backup_service imports this module at module load.
    from app.services.resource import backup_service

    lease = lease_repo.get_lease(lease_session, vmid)
    if lease is None:
        raise _RestoreFollowupTakeoverLost()
    owner = lease.owner
    operation = lease.operation
    with _restore_followup_context(
        lease_session,
        vmid=vmid,
        owner=owner,
        operation=operation,
        expected_pending=str(lease.pending_tasks),
    ):
        for item in pending:
            followup = item.get("restore_followup")
            if not isinstance(followup, dict):
                continue
            warning = backup_service.complete_timed_out_restore(
                node=str(followup.get("node") or item.get("node") or ""),
                vmid=vmid,
                rtype=str(followup.get("rtype") or "qemu"),
                followup=followup,
                task_id=str(item.get("task_id") or "") or None,
                lease_session=lease_session,
            )
            if warning:
                logger.error(
                    "Restore follow-up for vmid=%s returned a warning: %s",
                    vmid, warning,
                )


def _release_vmid_with_ip(
    lease_session: Session,
    *,
    vmid: int,
    owner: str,
    operation: str,
    expected: str,
) -> bool:
    """Give back a VMID whose machine was never created, together with its IP.

    One transaction, starting with the compare-and-swap.  The IP is found by VMID,
    and once the row is gone that VMID (with a new IP) may belong to another
    machine: a process that asked PVE about the same row more slowly has to lose
    here, before it touches the IP.
    """
    from app.services.resource import lease_reconcile_service as reconcile

    try:
        won = lease_repo.update_pending_tasks(
            lease_session,
            vmid=vmid,
            expected=expected,
            updated="[]",
            operation=operation,
            owner=owner,
        )
        if won:
            reconcile.release_leftover_ip(lease_session, vmid)
            lease_repo.release(
                lease_session, vmid=vmid, operation=operation, owner=owner
            )
            lease_session.commit()
        else:
            lease_session.rollback()
        return won
    except Exception:
        lease_session.rollback()
        raise


def _reclaim_abandoned_guest(
    lease_session: Session,
    *,
    vmid: int,
    owner: str,
    operation: str,
    expected: str,
    item: dict,
    guest: dict,
) -> None:
    """Remove a half-created machine nobody recorded, without waiting for PVE.

    A machine that is still running is only stopped; the next round deletes it.
    The request gets its own unknown fence first.  Writing it is the
    compare-and-swap that picks one winner when several processes reconcile the
    same row, and it keeps ``creates``, so the next reconciliation checks that the
    machine is really gone and retries otherwise.
    """
    from app.infrastructure.proxmox import operations as proxmox_operations

    node = str(guest["node"])
    attempt = int(item.get("reclaim_attempts") or 0) + 1
    fence = {
        **item,
        "fence_id": uuid.uuid4().hex,
        "task_id": "",
        "node": node,
        "unknown": True,
        "active_wait": False,
        "context_active": False,
        "submitted_at": datetime.now(UTC).isoformat(),
        "reclaim_attempts": attempt,
    }
    if not lease_repo.update_pending_tasks(
        lease_session,
        vmid=vmid,
        expected=expected,
        updated=_encode_pending([fence]),
        operation=operation,
        owner=owner,
    ):
        lease_session.rollback()
        return
    lease_session.commit()

    logger.warning(
        "Removing abandoned machine vmid=%s name=%s on %s: its creation was "
        "interrupted and nothing on the platform refers to it (attempt %s)",
        vmid,
        guest.get("name"),
        node,
        attempt,
    )
    try:
        task_id = proxmox_operations.submit_abandoned_guest_removal(
            node, vmid, guest["type"], running=guest.get("status") != "stopped"
        )
    except Exception:
        # The fence stays, so this is retried with a growing delay.
        logger.exception(
            "Failed to remove abandoned machine vmid=%s on %s (attempt %s)",
            vmid,
            node,
            attempt,
        )
        return
    if task_id:
        _change_pending_tasks(
            lease_session,
            vmid=vmid,
            add={
                "fence_id": fence["fence_id"],
                "node": node,
                "task_id": task_id,
                "unknown": False,
            },
            owner=owner,
            operation=operation,
        )


def _fence_leftover_ips(lease_session: Session) -> None:
    """Record the IPs of creations that died before they sent anything to PVE.

    A creation commits its IP, takes the lease and only then writes its first fence.
    When it is killed in between, the expired row without fences is the only trace.
    Nothing is released here: the VMID may just have been given to another creation.
    A fence makes that one fail to get the lease instead of losing its IP, and the
    ordinary reconciliation releases the IP later, after asking PVE.
    """
    from app.services.resource import lease_reconcile_service as reconcile

    dead_since = datetime.now(UTC) - timedelta(seconds=CONTEXT_GRACE_SECONDS)
    rows = lease_session.exec(
        select(
            ResourceOperationLease.vmid,
            ResourceOperationLease.operation,
            ResourceOperationLease.owner,
            ResourceOperationLease.expires_at,
        )
        .where(
            col(ResourceOperationLease.pending_tasks) == "[]",
            col(ResourceOperationLease.expires_at) <= dead_since,
            col(ResourceOperationLease.operation).in_(_CREATION_OPERATIONS),
        )
        .order_by(func.random())
        .limit(_SETTLE_BATCH_SIZE)
    ).all()
    for vmid, operation, owner, expires_at in rows:
        if reconcile.has_leftover_ip(
            lease_session, vmid, allocated_before=_as_utc(expires_at)
        ):
            fence = _ip_fence(
                "", owner=owner, operation=operation, context_active=False
            )
            lease_repo.update_pending_tasks(
                lease_session,
                vmid=vmid,
                expected="[]",
                updated=_encode_pending([fence]),
                operation=operation,
                owner=owner,
            )
        else:
            lease_repo.release(
                lease_session, vmid=vmid, operation=operation, owner=owner
            )
        lease_session.commit()


def settle_abandoned_leases(session: Session) -> None:
    """Settle a few leases whose holder is gone but whose fences remain.

    A machine that somebody still uses is reconciled when it is next operated on.
    A VMID whose creation failed has nobody to do that, so the scheduler does it
    every few minutes and every VM creation settles a few leftovers first.  Call this
    outside the VMID allocation lock: it talks to PVE.
    """
    lease_session, close = _lease_session(session)
    try:
        if not isinstance(lease_session, Session):
            return
        try:
            _fence_leftover_ips(lease_session)
        except Exception:
            lease_session.rollback()
            logger.exception("Failed to look for IPs of interrupted VM creations")
        # Random order: rows that cannot be settled right now (their PVE is down)
        # must not keep the others from ever being looked at.
        rows = lease_session.exec(
            select(ResourceOperationLease.vmid, ResourceOperationLease.pending_tasks)
            .where(
                col(ResourceOperationLease.pending_tasks) != "[]",
                col(ResourceOperationLease.expires_at) <= datetime.now(UTC),
            )
            .order_by(func.random())
            .limit(_SETTLE_BATCH_SIZE)
        ).all()
        lease_session.rollback()
        deadline = time.monotonic() + _SETTLE_BUDGET_SECONDS
        for vmid, raw_pending in rows:
            if time.monotonic() > deadline:
                return
            try:
                _reconcile_pending_tasks(
                    lease_session,
                    vmid=vmid,
                    pending=_decode_pending(raw_pending),
                    run_followups=True,
                )
            except Exception:
                # One broken row must not stop somebody else's VM creation.
                lease_session.rollback()
                logger.exception(
                    "Failed to settle the abandoned lease of vmid=%s", vmid
                )
    finally:
        if close:
            lease_session.close()


def blocks_vmid(session: Session, vmid: int) -> bool:
    """Whether a lease keeps this VMID from being given to a new machine.

    Reads only the row and never asks PVE, so it is safe to call while holding
    the VMID allocation lock.
    """
    lease = lease_repo.get_lease(session, vmid)
    return lease is not None and (
        lease.pending_tasks != "[]" or _as_utc(lease.expires_at) > datetime.now(UTC)
    )


def _superseded_by_stop(pending: list[dict], supersede: str | None) -> bool:
    """既有圍欄是否全是已送出、沒人等、且上下文已結束的優雅關機任務。

    只有這種圍欄可以被強制停止接手：優雅關機的任務仍在 PVE 上跑，
    但強制停止是更強的動作，送出後機器停下來的結果涵蓋了關機的意圖。
    還在等任務的上下文、未知的送出、或任何非關機的任務都不接手。
    """
    if supersede != "shutdown" or not pending:
        return False
    return all(
        item.get("power_action") == "shutdown"
        and bool(item.get("task_id"))
        and not item.get("unknown")
        and not item.get("active_wait")
        and not item.get("context_active", True)
        for item in pending
    )


def acquire(
    session: Session,
    vmid: int,
    operation: str,
    owner: str,
    ttl_seconds: int,
    *,
    supersede: str | None = None,
) -> bool:
    """Acquire or renew a lease in a short committed transaction.

    ``False`` means another unexpired operation owns the VM.  An expired row
    is taken over atomically by the repository upsert.  ``supersede`` lets a
    stronger power action take over a lease whose only fences are finished
    ``shutdown`` submissions nobody is waiting on any more.
    """
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    lease_session, close = _lease_session(session)
    now = datetime.now(UTC)
    try:
        existing = lease_repo.get_lease(lease_session, vmid)
        if existing is not None:
            pending = _decode_pending(getattr(existing, "pending_tasks", "[]"))
            if pending:
                expired = _as_utc(existing.expires_at) <= now
                # Do not perturb a lease whose synchronous wait is still in
                # progress.  Once it times out (or the row expires), reconcile
                # with one bounded status request per known UPID.
                wait_in_progress = all(
                    bool(item.get("active_wait", False)) for item in pending
                )
                if _superseded_by_stop(pending, supersede):
                    # 關機任務已送出且沒人等它了，但它還握著機器的設定鎖：
                    # 先取消舊任務並等它停下來，否則一般的 stop 會等不到鎖
                    # 而失敗。取消失敗就保留圍欄、不接手。清掉圍欄並讓列
                    # 到期後，接下來的 upsert 才能拿到這台。
                    lease_session.rollback()
                    from app.infrastructure.proxmox import (
                        operations as proxmox_operations,
                    )

                    for item in pending:
                        node = str(item.get("node") or "")
                        task_id = str(item.get("task_id") or "")
                        if not node or not task_id:
                            return False
                        try:
                            proxmox_operations.cancel_task(node, task_id)
                        except Exception:
                            logger.error(
                                "Failed to cancel the superseded shutdown task "
                                "%s on %s for vmid=%s; refusing to take over",
                                task_id,
                                node,
                                vmid,
                                exc_info=True,
                            )
                            return False
                    cleared = _change_pending_tasks(
                        lease_session,
                        vmid=vmid,
                        remove={_pending_key(item) for item in pending},
                        owner=existing.owner,
                        operation=existing.operation,
                        expire=True,
                    )
                    if not cleared:
                        return False
                elif expired or not wait_in_progress:
                    lease_session.rollback()
                    no_pending, _release_old = _reconcile_pending_tasks(
                        lease_session, vmid=vmid, pending=pending
                    )
                    if not no_pending:
                        return False
        now = datetime.now(UTC)
        acquired = lease_repo.acquire(
            lease_session,
            vmid=vmid,
            operation=operation,
            owner=owner,
            expires_at=now + timedelta(seconds=ttl_seconds),
            now=now,
        )
        lease_session.commit()
        return acquired
    except Exception:
        lease_session.rollback()
        raise
    finally:
        if close:
            lease_session.close()


def release(session: Session, vmid: int, operation: str, owner: str) -> None:
    """Release only the matching operation/owner lease."""
    lease_session, close = _lease_session(session)
    try:
        lease_repo.release(lease_session, vmid=vmid, operation=operation, owner=owner)
        lease_session.commit()
    except Exception:
        lease_session.rollback()
        raise
    finally:
        if close:
            lease_session.close()


@contextmanager
def current_lease_session() -> Iterator[Session | None]:
    """Open an independent session for the lease on this call stack.

    Cleanup helpers use this to recheck ownership without committing the
    caller's request transaction.  Session-like test doubles retain their
    existing non-closing behavior through ``_lease_session``.
    """
    factory = _current_lease_session_factory.get()
    if factory is None:
        yield None
        return
    session, close = factory()
    try:
        yield session
    finally:
        if close:
            session.close()


def _held_detail(
    session: Session, vmid: int
) -> tuple[bool, str | None, bool]:
    """``(held, holder operation, unconfirmed)``：是否被占用與占用者是誰。"""
    lease_session, close = _lease_session(session)
    try:
        lease = lease_repo.get_lease(lease_session, vmid)
        if lease is None:
            return False, None, False
        operation = lease.operation
        pending = _decode_pending(getattr(lease, "pending_tasks", "[]"))
        if pending:
            expired = _as_utc(lease.expires_at) <= datetime.now(UTC)
            wait_in_progress = all(
                bool(item.get("active_wait", False)) for item in pending
            )
            if expired or not wait_in_progress:
                lease_session.rollback()
                no_pending, _release_old = _reconcile_pending_tasks(
                    lease_session, vmid=vmid, pending=pending
                )
                if not no_pending:
                    return True, operation, _pending_unconfirmed(pending)
                lease = lease_repo.get_lease(lease_session, vmid)
                if lease is None:
                    return False, None, False
                operation = lease.operation
                pending = _decode_pending(getattr(lease, "pending_tasks", "[]"))
        if pending:
            # A durable fence outlives both process loss and lease expiry.
            return True, operation, _pending_unconfirmed(pending)
        if _as_utc(lease.expires_at) > datetime.now(UTC):
            return True, operation, False
        return False, None, False
    finally:
        if close:
            lease_session.close()


def _pending_unconfirmed(pending: list[dict]) -> bool:
    """沒有人在等、又查不到 UPID 的圍欄：要等對帳去問 PVE 才知道結果。"""
    return bool(pending) and any(item.get("unknown") for item in pending) and not any(
        item.get("context_active", True) for item in pending
    )


def is_held(session: Session, vmid: int) -> bool:
    """Whether a lease or an unresolved PVE task currently blocks this VM."""
    return _held_detail(session, vmid)[0]


def ensure_free(session: Session, vmid: int) -> None:
    """Raise 409 when another unexpired operation owns this VM."""
    held, operation, unconfirmed = _held_detail(session, vmid)
    if held:
        raise _busy(operation=operation, unconfirmed=unconfirmed)


def ensure_owner(
    session: Session,
    vmid: int,
    owner: str,
    *,
    operation: str | None = None,
    ttl_seconds: int,
) -> None:
    """Atomically verify and renew an active owner lease.

    The renewal predicate includes owner, optional operation, and expiry.  An
    expired or taken-over lease cannot be resurrected by the old owner.
    """
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    lease_session, close = _lease_session(session)
    now = datetime.now(UTC)
    try:
        renewed = lease_repo.renew(
            lease_session,
            vmid=vmid,
            operation=operation,
            owner=owner,
            expires_at=now + timedelta(seconds=ttl_seconds),
            now=now,
        )
        lease_session.commit()
        if not renewed:
            raise _busy_for_vmid(session, vmid, fallback_operation=operation)
    except Exception:
        lease_session.rollback()
        raise
    finally:
        if close:
            lease_session.close()


def ensure_current_owner(
    session: Session,
    vmid: int,
    *,
    ttl_seconds: int | None = None,
    allow_unresolved: bool = False,
) -> None:
    """Require and renew the current operation's lease with its original TTL.

    ``allow_unresolved`` is reserved for the mining emergency stop: it bypasses
    only the local unresolved-task guard, never owner or expiry validation.
    """
    unresolved_check = _current_unresolved_check.get()
    if (
        not allow_unresolved
        and unresolved_check is not None
        and unresolved_check()
    ):
        details = _current_lease_details.get()
        raise _busy(operation=details[1] if details else None)
    details = _current_lease_details.get()
    if details is None:
        raise _busy()
    owner, operation, context_ttl = details
    ensure_owner(
        session,
        vmid,
        owner,
        operation=operation,
        ttl_seconds=context_ttl if ttl_seconds is None else ttl_seconds,
    )


def has_unresolved_tasks() -> bool:
    """Whether the current lease context lost track of a task it submitted.

    PVE may still be running that task, so its machine must not be cleaned up,
    created again or released by this context; reconciliation takes over later.
    """
    unresolved_check = _current_unresolved_check.get()
    return unresolved_check is not None and unresolved_check()


def record_restore_followup(
    *, session: Session, vmid: int, followup: dict
) -> bool:
    """Attach the follow-up state of a timed-out restore to its fence.

    Called from the restore worker while its lease context is still active,
    after the PVE wait timed out: the durable fence of the restore task is
    the only record that survives the worker, so the pre-restore specs and
    power state needed for the follow-up have to go on it.  Returns False
    when no matching fence exists (the follow-up then cannot be scheduled);
    the caller logs that and still reports the timeout.
    """
    owner = current_owner()
    if owner is None:
        return False
    lease_session, close = _lease_session(session)
    try:
        for _attempt in range(4):
            lease = lease_repo.get_lease(lease_session, vmid)
            if (
                lease is None
                or lease.owner != owner
                or lease.operation != "restore"
            ):
                return False
            raw_expected = getattr(lease, "pending_tasks", "[]")
            items = _decode_pending(raw_expected)
            matched = False
            for item in items:
                if (
                    item.get("owner") == owner
                    and item.get("operation") == "restore"
                    and item.get("task_id")
                ):
                    item["restore_followup"] = dict(followup)
                    matched = True
            if not matched:
                return False
            updated = _encode_pending(items)
            if updated == str(raw_expected):
                return True
            if not isinstance(lease_session, Session):
                lease.pending_tasks = updated
                return True
            if lease_repo.update_pending_tasks(
                lease_session,
                vmid=vmid,
                expected=str(raw_expected),
                updated=updated,
                operation="restore",
                owner=owner,
            ):
                lease_session.commit()
                return True
            lease_session.rollback()
        return False
    except Exception:
        lease_session.rollback()
        raise
    finally:
        if close:
            lease_session.close()


def abandon_created_guest(node: str, *, resource_type: str, name: str) -> None:
    """Record that the leased machine was created but could not be cleaned up.

    For a creation that fails after the machine exists, when removing it is not
    possible now: a task may still be running on it, or the deletion failed.  The
    row stays behind this context and reconciliation removes the machine (running
    or not) once PVE is done with it.  ``name`` guards against deleting a machine
    somebody else put under the same VMID meanwhile.
    """
    abandon = _current_abandon_guest.get()
    if abandon is None:
        raise RuntimeError("abandon_created_guest() requires an operation lease")
    abandon(node, resource_type, name)


def leave_ip_to_reconciliation(node: str) -> None:
    """Record that the IP of the leased VMID still has to be given back.

    For a machine that does not exist while releasing its IP failed.  The VMID
    stays blocked until reconciliation has released the IP.  Such a record never
    leads to the removal of a machine.
    """
    leave_ip = _current_leave_ip.get()
    if leave_ip is None:
        raise RuntimeError("leave_ip_to_reconciliation() requires an operation lease")
    leave_ip(node)


def created_guest_may_exist() -> bool:
    """Whether PVE ended a creation under this lease that nobody has accounted for.

    Also true for a creation that failed: PVE normally removes the remains itself,
    but only a look at PVE tells.  False again once ``delete_resource`` succeeded or
    :func:`confirm_created_guest_absent` was called.
    """
    created_guest = _current_created_guest.get()
    return created_guest is not None and created_guest.may_exist()


def confirm_created_guest_absent() -> None:
    """State that PVE has no machine left from the creations under this lease."""
    created_guest = _current_created_guest.get()
    if created_guest is None:
        raise RuntimeError("confirm_created_guest_absent() requires an operation lease")
    created_guest.confirm_absent()


@contextmanager
def lease(
    session: Session,
    vmid: int,
    operation: str,
    *,
    owner: str | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    supersede: str | None = None,
) -> Iterator[str]:
    """Hold a lease around one high-level operation.

    Nested GPU/restore work joins the current owner and does not release the
    outer lease.  This lets snapshot rollback restore ``hostpci`` without a
    gap in which a GPU apply could overwrite the same setting.

    When an exception ends a lease under which a machine was created, the machine
    stays on record for reconciliation unless its deletion was confirmed, whether or
    not the caller tried to clean up.  Reconciliation leaves it alone if it turns out
    to be registered on the platform.
    """
    existing_owner = current_owner()
    if existing_owner is not None:
        if current_lease_vmid() != vmid or (
            owner is not None and owner != existing_owner
        ):
            details = _current_lease_details.get()
            raise _busy(operation=details[1] if details else None)
        ensure_current_owner(session, vmid)
        yield existing_owner
        return

    # The row never needs to run ahead by more than POLL_TTL_SECONDS: every
    # PVE wait renews through renew_during_poll every POLL_RENEW_SECONDS, and
    # steps between waits renew through ensure_current_owner.  Keeping a
    # caller-requested GPU_APPLY_TTL_SECONDS (7200s + 600s) on the row would
    # lock the VM for over two hours if the process died between two PVE
    # tasks, where the fence is empty and nothing renews the row.
    ttl_seconds = min(ttl_seconds, POLL_TTL_SECONDS)
    # A lease can be taken while the caller handles an exception; only another one
    # means that the leased operation itself failed.
    handled_on_entry = sys.exc_info()[1]
    owner = owner or new_owner(operation)
    if not acquire(session, vmid, operation, owner, ttl_seconds, supersede=supersede):
        raise _busy_for_vmid(session, vmid, fallback_operation=operation)
    token = _current_owner.set(owner)
    details_token = _current_lease_details.set((owner, operation, ttl_seconds))
    vmid_token = _current_lease_vmid.set(vmid)
    unresolved: set[str] = set()
    failed_registrations: dict[str, dict] = {}
    task_submissions: dict[tuple[str, str], str] = {}
    # What reconciliation needs to know about a submission after this context is
    # gone: when it was sent and which machine it creates.
    submission_details: dict[str, dict] = {}
    creating_fences: set[str] = set()
    # Fences of creations that PVE has finished.  They stay on the row until this
    # context ends: whoever holds it still has to register the machine or roll it
    # back, and when the process is killed in between, the fence is the only thing
    # that leads reconciliation to the machine and its IP.
    finished_creations: set[tuple[str, str, bool]] = set()
    # The ones among them that PVE ended with an error, and the ones whose machine is
    # known to be gone.
    failed_creations: set[tuple[str, str, bool]] = set()
    absent_creations: set[tuple[str, str, bool]] = set()
    handed_over = False
    unresolved_lock = threading.Lock()

    def has_unresolved() -> bool:
        with unresolved_lock:
            return bool(unresolved)

    unresolved_token = _current_unresolved_check.set(has_unresolved)
    abandon_token = _current_abandon_guest.set(
        lambda node, resource_type, name: abandon_guest(node, resource_type, name)
    )
    leave_ip_token = _current_leave_ip.set(lambda node: leave_ip(node))
    created_guest_token = _current_created_guest.set(
        _CreatedGuest(
            may_exist=lambda: guest_may_exist(),
            confirm_absent=lambda: guest_deleted(vmid),
        )
    )
    session_factory_token = _current_lease_session_factory.set(
        lambda: _lease_session(session)
    )

    def registration_succeeded(fence_id: str, entry: dict) -> None:
        """Move the local marker from a placeholder to its final fence."""
        task_id = str(entry.get("task_id") or "")
        node = str(entry.get("node") or "")
        with unresolved_lock:
            unresolved.discard(fence_id)
            unresolved.add(task_id or f"unknown:{fence_id}")
            failed_registrations.pop(fence_id, None)
            if task_id:
                task_submissions[(task_id, node)] = fence_id

    def register_task(
        task_id: str, node: str, fence_id: str | None = None
    ) -> None:
        """Register a returned UPID, replacing its pre-submission placeholder."""
        fence_id = fence_id or uuid.uuid4().hex
        unknown = not bool(task_id)
        if task_id:
            with unresolved_lock:
                task_submissions[(task_id, node)] = fence_id
        with unresolved_lock:
            # Once PVE has been called, the local marker must survive even if
            # every durable write fails; the context must not release the row.
            unresolved.add(fence_id)
        with unresolved_lock:
            details = submission_details.get(fence_id, {})
            if "creates" in details:
                creating_fences.add(fence_id)
                finished_creations.discard((fence_id, node, False))
        entry = {
            **details,
            "fence_id": fence_id,
            "task_id": task_id,
            "node": node,
            "unknown": unknown,
            "active_wait": not unknown,
            "owner": owner,
            "operation": operation,
            "context_active": True,
        }
        registration_error: Exception | None = None
        try:
            registered = _update_pending_for_vmid(
                session,
                vmid,
                add=entry,
                owner=owner,
                operation=operation,
            )
        except Exception as exc:
            registered = False
            registration_error = exc
        if registered:
            registration_succeeded(fence_id, entry)
            return

        # A false CAS or an exception must not leave pending_tasks="[]" after
        # PVE has already returned a UPID.  Try an owner-scoped durable fallback,
        # then abort the wait; never continue with only an in-memory fence.
        with unresolved_lock:
            failed_registrations[fence_id] = entry
        try:
            fenced = _fail_closed_pending_for_vmid(
                session,
                vmid,
                owner=owner,
                operation=operation,
                entry=entry,
            )
        except Exception:
            logger.exception(
                "Failed to persist fail-closed PVE task fence for vmid=%s", vmid
            )
            fenced = False
        if fenced:
            registration_succeeded(fence_id, entry)
        raise _busy(operation=operation) from registration_error

    def prepare_task(
        node: str,
        creates: GuestCreation | None,
        action: str | None = None,
        resource_type: str | None = None,
    ) -> TaskFence:
        """Write an unknown fence before PVE is allowed to create a task.

        A durable unknown fence must succeed through either the ordinary CAS or
        the owner-scoped fallback before the PVE call is allowed through.  If
        both fail, the operation aborts before submitting PVE.  Thus a
        lost/replaced lease cannot expose an unfenced UPID.
        """
        # A clone of this machine creates a different VMID; only a machine that
        # comes into being under its own lease can be reclaimed through it.
        creates_leased_vmid = creates is not None and creates.vmid == vmid
        if creates_leased_vmid:
            with unresolved_lock:
                previous_unsettled = bool(creating_fences)
            if previous_unsettled:
                # The earlier attempt may still be running on PVE; a second one
                # with the same VMID would collide with it or adopt its leftovers.
                raise ConflictError(
                    t("provisioning.previous_attempt_unsettled", vmid=vmid)
                )
        # An expired context may already have been declared dead.  Renewing here
        # also gives the request below the whole TTL.
        ensure_owner(
            session, vmid, owner, operation=operation, ttl_seconds=ttl_seconds
        )
        fence_id = uuid.uuid4().hex
        details: dict = {"submitted_at": datetime.now(UTC).isoformat()}
        if action:
            # 記住這筆圍欄是電源動作的哪一種：之後的強制停止要能分辨
            # 「還在優雅關機的任務」與其他不可打斷的操作。
            details["power_action"] = action
            if resource_type:
                # 對帳補寫 onboot 時要知道機器類型，UPID 推不出來就不能寫。
                details["resource_type"] = resource_type
        if creates_leased_vmid:
            details["creates"] = {
                "resource_type": creates.resource_type,
                "name": creates.name,
                "source_vmid": creates.source_vmid,
            }
        started: set[tuple[str, str, bool]] = set()
        if action == "start":
            # When the process is killed before it registers the machine, this is
            # what tells reconciliation that the running machine is the one created
            # here, and not somebody else's under the same VMID.
            with unresolved_lock:
                started = finished_creations - failed_creations - absent_creations

        def fence_ready() -> TaskFence:
            with unresolved_lock:
                unresolved.add(fence_id)
                submission_details[fence_id] = details
                if "creates" in details:
                    creating_fences.add(fence_id)
            return proxmox_operations.TaskFence(
                register=lambda task_id, task_node: register_task(
                    task_id, task_node, fence_id
                ),
                discard=lambda: discard_fence(fence_id, node),
            )

        entry = {
            **details,
            "fence_id": fence_id,
            "task_id": "",
            "node": node,
            "unknown": True,
            "active_wait": False,
            "owner": owner,
            "operation": operation,
            "context_active": True,
        }
        registration_error: Exception | None = None
        try:
            registered = _update_pending_for_vmid(
                session,
                vmid,
                add=entry,
                started=started,
                owner=owner,
                operation=operation,
            )
        except Exception as exc:
            registered = False
            registration_error = exc
        if registered:
            return fence_ready()

        try:
            fenced = _fail_closed_pending_for_vmid(
                session,
                vmid,
                owner=owner,
                operation=operation,
                entry=entry,
            )
        except Exception:
            logger.exception(
                "Failed to pre-register PVE task fence for vmid=%s", vmid
            )
            fenced = False
        if fenced:
            # The fallback durable unknown fence is sufficient to fence the
            # upcoming PVE call.  Keep the local marker until its UPID arrives.
            return fence_ready()
        # Neither durable path succeeded, so no PVE call may be made.  If the
        # old row is still empty, context cleanup can release it safely; if it
        # was replaced, owner-scoped release cannot touch the replacement.
        raise _busy(operation=operation) from registration_error

    def discard_fence(fence_id: str, node: str) -> None:
        """Remove the placeholder of a submission that PVE refused.

        Never raises: the caller is about to propagate the refusal itself.  When
        the row cannot be updated the fence simply stays and is settled later.
        """
        try:
            discarded = _update_pending_for_vmid(
                session,
                vmid,
                remove={(fence_id, node, False)},
                owner=owner,
                operation=operation,
            )
        except Exception:
            logger.exception(
                "Failed to remove the fence of a refused PVE task for vmid=%s", vmid
            )
            return
        if not discarded:
            logger.error(
                "The lease of vmid=%s changed before the fence of a refused PVE "
                "task could be removed; it will be settled later",
                vmid,
            )
            return
        with unresolved_lock:
            unresolved.discard(fence_id)
            creating_fences.discard(fence_id)
            submission_details.pop(fence_id, None)

    def mark_task(task_id: str, node: str) -> None:
        """Compatibility callback for policies without pre-submission fencing."""
        register_task(task_id, node)

    def mark_unresolved(task_id: str, node: str) -> None:
        """Mark a timed-out wait as reconcilable without dropping its fence."""
        with unresolved_lock:
            fence_id = task_submissions.get((task_id, node))
        entry = {
            "task_id": task_id,
            "node": node,
            "unknown": False,
            "active_wait": False,
        }
        if fence_id:
            entry["fence_id"] = fence_id
        if not _update_pending_for_vmid(
            session,
            vmid,
            add=entry,
            owner=owner,
            operation=operation,
        ):
            raise _busy(operation=operation)

    def complete_task(task_id: str, node: str, *, failed: bool = False) -> None:
        """Settle a fence only after PVE confirms that the UPID stopped."""
        # The wait renewed the row only POLL_TTL_SECONDS ahead; completion
        # renews it to the same bound, not to a caller-requested long TTL.
        # When the lease was lost meanwhile this raises with the fence still
        # in place, so what the task did is not lost.
        ensure_owner(
            session, vmid, owner, operation=operation, ttl_seconds=ttl_seconds
        )
        with unresolved_lock:
            fence_id = task_submissions.get((task_id, node))
            is_creation = fence_id in creating_fences
        remove = {(task_id, node, False)}
        if fence_id:
            # New entries use the submission id as their key; old entries use
            # the task id.  Including both keeps rolling upgrades safe.
            remove.add((fence_id, node, False))
        # The fence of a creation outlives its task, see finished_creations.
        if not is_creation and not _update_pending_for_vmid(
            session,
            vmid,
            remove=remove,
            owner=owner,
            operation=operation,
        ):
            raise _busy(operation=operation)
        with unresolved_lock:
            unresolved.discard(task_id)
            if fence_id:
                unresolved.discard(fence_id)
                creating_fences.discard(fence_id)
                if is_creation:
                    finished_creations.add((fence_id, node, False))
                    if failed:
                        failed_creations.add((fence_id, node, False))
            task_submissions.pop((task_id, node), None)

    def guest_may_exist() -> bool:
        with unresolved_lock:
            return bool(finished_creations - absent_creations)

    def guest_deleted(deleted_vmid: int) -> None:
        """PVE has no machine of the creations that have finished so far."""
        if int(deleted_vmid) == vmid:
            with unresolved_lock:
                absent_creations.update(finished_creations)

    def leave_record(entry: dict) -> None:
        """Add a fence that has no task and only reconciliation can settle."""
        with unresolved_lock:
            # The row has to outlive this context for the record to be found.
            unresolved.add(entry["fence_id"])
            # A fallback that clones again under this VMID would produce a machine
            # that this record later gets deleted.
            creating_fences.add(entry["fence_id"])
        if not _update_pending_for_vmid(
            session, vmid, add=entry, owner=owner, operation=operation
        ):
            raise _busy(operation=operation)

    def abandon_guest(node: str, resource_type: str, name: str) -> None:
        """Hand the leased machine over to reconciliation for removal."""
        nonlocal handed_over
        leave_record(
            {
                # One record per context, however many cleanup steps report the failure.
                "fence_id": f"abandoned:{owner}",
                "task_id": "",
                "node": node,
                "unknown": True,
                "active_wait": False,
                "owner": owner,
                "operation": operation,
                "context_active": True,
                "submitted_at": datetime.now(UTC).isoformat(),
                "creates": {
                    "resource_type": resource_type,
                    "name": name,
                    "source_vmid": None,
                },
                "abandoned": True,
            }
        )
        handed_over = True

    def leave_ip(node: str) -> None:
        """Keep the VMID blocked until reconciliation has released its IP."""
        leave_record(
            _ip_fence(node, owner=owner, operation=operation, context_active=True)
        )

    # Import lazily to keep the lease repository independent of Proxmox client
    # initialization.  The callback uses short independent transactions just
    # like the initial acquire and the final release.
    from app.infrastructure.proxmox import operations as proxmox_operations

    def renew_during_poll() -> float:
        ensure_owner(
            session,
            vmid,
            owner,
            operation=operation,
            ttl_seconds=min(ttl_seconds, POLL_TTL_SECONDS),
        )
        # Poll often enough that the next renewal happens before expiry, even
        # when PVE's configured task interval is longer than the lease TTL.
        return max(0.05, min(ttl_seconds / 3, POLL_RENEW_SECONDS))

    policy = proxmox_operations.TaskWaitPolicy(
        renew=renew_during_poll,
        on_task_start=mark_task,
        on_task_prepare=prepare_task,
        on_task_complete=complete_task,
        on_task_failed=lambda task_id, node: complete_task(task_id, node, failed=True),
        on_task_unresolved=mark_unresolved,
        on_guest_deleted=guest_deleted,
        timeout_seconds=min(float(ttl_seconds), 300.0),
    )
    try:
        with proxmox_operations.task_wait_policy(policy):
            yield owner
    finally:
        # Several callers end the lease with ExitStack.close() in a ``finally``.
        # That passes no exception to this context manager, but the one on its way
        # out is still the one being handled here.
        error = sys.exc_info()[1]
        interrupted = error is not None and error is not handled_on_entry
        with unresolved_lock:
            failed = list(failed_registrations.items())
            finished = set(finished_creations)
            # A caller that got to the end has registered the machine or dealt with
            # it.  One that failed may have been cut off from PVE, which is also the
            # most likely reason why its cleanup did not work: do not rely on it.
            left_behind: set[tuple[str, str, bool]] = set()
            if interrupted and not handed_over:
                left_behind = finished - absent_creations
            finished -= left_behind
            leaves_creation = bool(left_behind) or bool(creating_fences)
            # A creation that failed on PVE never got as far as being started, so a
            # running machine under its VMID is not the one this lease created.
            abandoned = left_behind - failed_creations
            pending = bool(unresolved) or bool(left_behind)
        for fence_id, entry in failed:
            try:
                fenced = _fail_closed_pending_for_vmid(
                    session,
                    vmid,
                    owner=owner,
                    operation=operation,
                    entry=entry,
                )
            except Exception:
                logger.exception(
                    "Failed to retry PVE task fence registration for vmid=%s",
                    vmid,
                )
            else:
                if fenced:
                    with unresolved_lock:
                        failed_registrations.pop(fence_id, None)
        if left_behind:
            logger.error(
                "The operation %s on vmid=%s failed after a machine was created; "
                "leaving the machine to reconciliation",
                operation,
                vmid,
            )
        if pending:
            try:
                marked = _update_pending_for_vmid(
                    session,
                    vmid,
                    remove=finished,
                    abandon=abandoned,
                    deactivate_owner=owner,
                    owner=owner,
                    operation=operation,
                    # Nobody will operate on a machine that was never registered.
                    # Once the lease has expired, settle_abandoned_leases() finds it.
                    expire=leaves_creation,
                )
            except Exception:
                # The pending rows still prevent release and takeover.
                logger.exception(
                    "Failed to mark lease context inactive for vmid=%s", vmid
                )
            else:
                if not marked:
                    logger.error(
                        "The lease of vmid=%s changed hands before its fences could "
                        "be marked inactive",
                        vmid,
                    )
        _current_owner.reset(token)
        _current_lease_details.reset(details_token)
        _current_lease_vmid.reset(vmid_token)
        _current_unresolved_check.reset(unresolved_token)
        _current_abandon_guest.reset(abandon_token)
        _current_leave_ip.reset(leave_ip_token)
        _current_created_guest.reset(created_guest_token)
        _current_lease_session_factory.reset(session_factory_token)
        if not pending:
            if finished:
                # release() only deletes a row without fences.
                _update_pending_for_vmid(
                    session, vmid, remove=finished, owner=owner, operation=operation
                )
            release(session, vmid, operation, owner)


P = ParamSpec("P")
R = TypeVar("R")


def leased_writer(
    operation: str,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    supersede_shutdown_on_stop: bool = False,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Run a keyword-called resource writer under the shared per-VM lease.

    The decorator deliberately requires ``session`` and ``vmid`` keyword
    arguments.  Resource writer entry points already use that calling
    convention; failing loudly here is safer than silently skipping the mutex
    for a compatibility caller.
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        @wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            if "session" not in kwargs or "vmid" not in kwargs:
                raise ValueError(
                    f"{func.__name__} must be called with session and vmid keywords"
                )
            session = kwargs["session"]
            vmid = int(kwargs["vmid"])
            # 租約的取得與續約另開連線：呼叫端若還抱著讀取交易，兩條連線
            # 同時佔用。先結束純讀取交易（有未送出的寫入時 end_read_transaction
            # 什麼都不做）；持有 advisory lock 的路徑必須在呼叫端自己放掉鎖
            # 之後才用這個裝飾器（見 direct_update_spec 的裝飾器）。
            if isinstance(session, Session):
                from app.core.db import end_read_transaction

                end_read_transaction(session)
            # 強制停止可以接手一筆已送出、沒人等了的優雅關機；其他動作照舊
            # 等圍欄結清。只看呼叫端的 action，不猜別的寫入函式。
            supersede = (
                "shutdown"
                if supersede_shutdown_on_stop and kwargs.get("action") == "stop"
                else None
            )
            with lease(
                session, vmid, operation, ttl_seconds=ttl_seconds, supersede=supersede
            ):
                return func(*args, **kwargs)

        return wrapped

    return decorator


__all__ = [
    "CONTEXT_GRACE_SECONDS",
    "DEFAULT_TTL_SECONDS",
    "GPU_APPLY_TTL_SECONDS",
    "abandon_created_guest",
    "acquire",
    "blocks_vmid",
    "confirm_created_guest_absent",
    "created_guest_may_exist",
    "current_owner",
    "current_lease_vmid",
    "current_lease_session",
    "ensure_free",
    "ensure_current_owner",
    "ensure_owner",
    "has_unresolved_tasks",
    "is_held",
    "leased_writer",
    "lease",
    "leave_ip_to_reconciliation",
    "new_owner",
    "record_restore_followup",
    "release",
    "settle_abandoned_leases",
]
