"""Short-transaction, per-VM leases for operations that touch PVE state.

The lease row, rather than a database transaction or an in-process lock, is
the mutex.  This is important for PgBouncer transaction pooling and for
workers in different processes: acquire and release each commit their own
short transaction, while Proxmox calls happen after acquire has committed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

from sqlmodel import Session

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ConflictError
from app.models.resource_operation_lease import ResourceOperationLease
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


def new_owner(operation: str) -> str:
    """Return a token that cannot be confused with a later retry."""
    return f"{operation}:{uuid.uuid4()}"


def current_owner() -> str | None:
    """Owner of the synchronous operation currently on this call stack."""
    return _current_owner.get()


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


def _get_lease(session: Session, vmid: int) -> ResourceOperationLease | None:
    lease_session, close = _lease_session(session)
    try:
        return lease_repo.get_lease(lease_session, vmid)
    finally:
        if close:
            lease_session.close()


def is_held(session: Session, vmid: int) -> bool:
    """Whether an unexpired lease currently blocks other operations."""
    lease = _get_lease(session, vmid)
    if lease is None:
        return False
    expires_at = lease.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at > datetime.now(UTC)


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
) -> None:
    """Require and renew the current operation's lease with its original TTL."""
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
    try:
        yield owner
    finally:
        _current_owner.reset(token)
        _current_lease_details.reset(details_token)
        release(session, vmid, operation, owner)


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "GPU_APPLY_TTL_SECONDS",
    "acquire",
    "current_owner",
    "ensure_free",
    "ensure_current_owner",
    "ensure_owner",
    "is_held",
    "lease",
    "new_owner",
    "release",
]
