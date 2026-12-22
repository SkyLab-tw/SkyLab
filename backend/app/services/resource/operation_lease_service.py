"""Short-transaction, per-VM leases for operations that touch PVE state.

The lease row, rather than a database transaction or an in-process lock, is
the mutex.  This is important for PgBouncer transaction pooling and for
workers in different processes: acquire and release each commit their own
short transaction, while Proxmox calls happen after acquire has committed.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import ParamSpec, TypeVar

from sqlmodel import Session

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ConflictError
from app.repositories import resource_operation_lease as lease_repo

DEFAULT_TTL_SECONDS = 300
# A migration can legitimately take longer than the ordinary operation TTL.
GPU_APPLY_TTL_SECONDS = max(
    DEFAULT_TTL_SECONDS, int(settings.GPU_MIGRATE_TIMEOUT_SECONDS) + 600
)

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


def _busy() -> ConflictError:
    return ConflictError(t("spec_change.apply_in_progress"))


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
    deactivate_owner: str | None = None,
    owner: str | None = None,
    operation: str | None = None,
) -> bool:
    """Compare-and-swap pending tasks without holding a transaction during PVE I/O."""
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
    deactivate_owner: str | None = None,
    owner: str | None = None,
    operation: str | None = None,
) -> bool:
    lease_session, close = _lease_session(session)
    try:
        return _change_pending_tasks(
            lease_session,
            vmid=vmid,
            add=add,
            remove=remove,
            deactivate_owner=deactivate_owner,
            owner=owner,
            operation=operation,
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
            # Replace either the known or unknown representation of this UPID.
            # New entries carry a fence_id shared by the pre-submission
            # placeholder and its returned UPID; legacy entries are matched by
            # their task/node pair.  Never leave two fences for one submission.
            entry_key = _pending_key(entry)
            items = [
                item
                for item in items
                if _pending_key(item) != entry_key
                and (
                    str(item.get("task_id") or ""),
                    str(item.get("node") or ""),
                )
                != (task_id, node)
            ]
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


def _reconcile_pending_tasks(
    lease_session: Session, *, vmid: int, pending: list[dict]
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
    # Expiry is not proof that the process performing the final poll has exited.
    # Leaving an active context untouched prevents a competitor from replacing
    # the row and then letting the old callback clear a no-op fence and write.
    if any(item.get("context_active", True) for item in pending):
        return False, False

    completed: set[tuple[str, str, bool]] = set()
    for item in pending:
        if item.get("unknown"):
            return False, False
        task_id = str(item.get("task_id") or "")
        node = str(item.get("node") or "")
        if not task_id or not node:
            return False, False
        try:
            data = _task_status(node, task_id)
        except Exception as exc:
            logger.warning(
                "Cannot reconcile PVE task %s for vmid=%s: %s",
                task_id,
                vmid,
                exc,
            )
            return False, False
        if not isinstance(data, dict):
            return False, False
        if data.get("status") == "stopped":
            completed.add(_pending_key(item))

    can_release = len(completed) == len(pending)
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


def acquire(
    session: Session,
    vmid: int,
    operation: str,
    owner: str,
    ttl_seconds: int,
) -> bool:
    """Acquire or renew a lease in a short committed transaction.

    ``False`` means another unexpired operation owns the VM.  An expired row
    is taken over atomically by the repository upsert.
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
                expires_at = existing.expires_at
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=UTC)
                expired = expires_at <= now
                # Do not perturb a lease whose synchronous wait is still in
                # progress.  Once it times out (or the row expires), reconcile
                # with one bounded status request per known UPID.
                wait_in_progress = all(
                    bool(item.get("active_wait", False)) for item in pending
                )
                if expired or not wait_in_progress:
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


def is_held(session: Session, vmid: int) -> bool:
    """Whether a lease or an unresolved PVE task currently blocks this VM."""
    lease_session, close = _lease_session(session)
    try:
        lease = lease_repo.get_lease(lease_session, vmid)
        if lease is None:
            return False
        pending = _decode_pending(getattr(lease, "pending_tasks", "[]"))
        if pending:
            expires_at = lease.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            expired = expires_at <= datetime.now(UTC)
            wait_in_progress = all(
                bool(item.get("active_wait", False)) for item in pending
            )
            if expired or not wait_in_progress:
                lease_session.rollback()
                no_pending, _release_old = _reconcile_pending_tasks(
                    lease_session, vmid=vmid, pending=pending
                )
                if not no_pending:
                    return True
                lease = lease_repo.get_lease(lease_session, vmid)
                if lease is None:
                    return False
                pending = _decode_pending(getattr(lease, "pending_tasks", "[]"))
        if pending:
            # A durable fence outlives both process loss and lease expiry.
            return True
        expires_at = lease.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return expires_at > datetime.now(UTC)
    finally:
        if close:
            lease_session.close()


def ensure_free(session: Session, vmid: int) -> None:
    """Raise 409 when another unexpired operation owns this VM."""
    if is_held(session, vmid):
        raise _busy()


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
            raise _busy()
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
        raise _busy()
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


@contextmanager
def lease(
    session: Session,
    vmid: int,
    operation: str,
    *,
    owner: str | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> Iterator[str]:
    """Hold a lease around one high-level operation.

    Nested GPU/restore work joins the current owner and does not release the
    outer lease.  This lets snapshot rollback restore ``hostpci`` without a
    gap in which a GPU apply could overwrite the same setting.
    """
    existing_owner = current_owner()
    if existing_owner is not None:
        if current_lease_vmid() != vmid:
            raise _busy()
        if owner is not None and owner != existing_owner:
            raise _busy()
        ensure_current_owner(session, vmid)
        yield existing_owner
        return

    owner = owner or new_owner(operation)
    if not acquire(session, vmid, operation, owner, ttl_seconds):
        raise _busy()
    token = _current_owner.set(owner)
    details_token = _current_lease_details.set((owner, operation, ttl_seconds))
    vmid_token = _current_lease_vmid.set(vmid)
    unresolved: set[str] = set()
    failed_registrations: dict[str, dict] = {}
    task_submissions: dict[tuple[str, str], str] = {}
    unresolved_lock = threading.Lock()

    def has_unresolved() -> bool:
        with unresolved_lock:
            return bool(unresolved)

    unresolved_token = _current_unresolved_check.set(has_unresolved)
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
        entry = {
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
        raise _busy() from registration_error

    def prepare_task(node: str) -> Callable[[str, str], None]:
        """Write an unknown fence before PVE is allowed to create a task.

        A durable unknown fence must succeed through either the ordinary CAS or
        the owner-scoped fallback before the PVE call is allowed through.  If
        both fail, the operation aborts before submitting PVE.  Thus a
        lost/replaced lease cannot expose an unfenced UPID.
        """
        fence_id = uuid.uuid4().hex
        entry = {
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
                owner=owner,
                operation=operation,
            )
        except Exception as exc:
            registered = False
            registration_error = exc
        if registered:
            with unresolved_lock:
                unresolved.add(fence_id)
            return lambda task_id, node: register_task(task_id, node, fence_id)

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
            with unresolved_lock:
                unresolved.add(fence_id)
            return lambda task_id, node: register_task(task_id, node, fence_id)
        # Neither durable path succeeded, so no PVE call may be made.  If the
        # old row is still empty, context cleanup can release it safely; if it
        # was replaced, owner-scoped release cannot touch the replacement.
        raise _busy() from registration_error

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
            raise _busy()

    def complete_task(task_id: str, node: str) -> None:
        """Clear a fence only after PVE confirms that the UPID stopped."""
        with unresolved_lock:
            fence_id = task_submissions.get((task_id, node))
        remove = {(task_id, node, False)}
        if fence_id:
            # New entries use the submission id as their key; old entries use
            # the task id.  Including both keeps rolling upgrades safe.
            remove.add((fence_id, node, False))
        if not _update_pending_for_vmid(
            session,
            vmid,
            remove=remove,
            owner=owner,
            operation=operation,
        ):
            raise _busy()
        with unresolved_lock:
            unresolved.discard(task_id)
            if fence_id:
                unresolved.discard(fence_id)
            task_submissions.pop((task_id, node), None)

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
            ttl_seconds=ttl_seconds,
        )
        # Poll often enough that the next renewal happens before expiry, even
        # when PVE's configured task interval is longer than the lease TTL.
        return max(0.05, ttl_seconds / 3)

    policy = proxmox_operations.TaskWaitPolicy(
        renew=renew_during_poll,
        on_task_start=mark_task,
        on_task_prepare=prepare_task,
        on_task_complete=complete_task,
        on_task_unresolved=mark_unresolved,
        timeout_seconds=min(float(ttl_seconds), 300.0),
    )
    try:
        with proxmox_operations.task_wait_policy(policy):
            yield owner
    finally:
        pending = has_unresolved()
        with unresolved_lock:
            failed = list(failed_registrations.items())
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
        if pending:
            try:
                _update_pending_for_vmid(
                    session,
                    vmid,
                    deactivate_owner=owner,
                    owner=owner,
                    operation=operation,
                )
            except Exception:
                # The pending rows still prevent release and takeover.
                logger.exception(
                    "Failed to mark lease context inactive for vmid=%s", vmid
                )
        _current_owner.reset(token)
        _current_lease_details.reset(details_token)
        _current_lease_vmid.reset(vmid_token)
        _current_unresolved_check.reset(unresolved_token)
        _current_lease_session_factory.reset(session_factory_token)
        if not pending:
            release(session, vmid, operation, owner)


P = ParamSpec("P")
R = TypeVar("R")


def leased_writer(
    operation: str, *, ttl_seconds: int = DEFAULT_TTL_SECONDS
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
            with lease(session, vmid, operation, ttl_seconds=ttl_seconds):
                return func(*args, **kwargs)

        return wrapped

    return decorator


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "GPU_APPLY_TTL_SECONDS",
    "acquire",
    "current_owner",
    "current_lease_vmid",
    "current_lease_session",
    "ensure_free",
    "ensure_current_owner",
    "ensure_owner",
    "is_held",
    "leased_writer",
    "lease",
    "new_owner",
    "release",
]
