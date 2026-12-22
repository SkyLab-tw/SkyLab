"""Database operations for :mod:`app.models.resource_operation_lease`.

The service layer owns transaction boundaries.  These functions only execute
statements; in particular, they never hold a transaction open while a caller
is talking to Proxmox.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlmodel import Session, col, select

from app.models.resource_operation_lease import ResourceOperationLease


def get_lease(session: Session, vmid: int) -> ResourceOperationLease | None:
    return session.exec(
        select(ResourceOperationLease).where(ResourceOperationLease.vmid == vmid)
    ).first()


def get_active_lease(
    session: Session, vmid: int, *, now: datetime
) -> ResourceOperationLease | None:
    return session.exec(
        select(ResourceOperationLease).where(
            ResourceOperationLease.vmid == vmid,
            col(ResourceOperationLease.expires_at) > now,
        )
    ).first()


def acquire(
    session: Session,
    *,
    vmid: int,
    operation: str,
    owner: str,
    expires_at: datetime,
    now: datetime,
) -> bool:
    """Atomically insert or take over an expired lease.

    An active row can only be renewed by the same operation and owner.  The
    ``WHERE`` clause is part of the upsert, so two concurrent callers cannot
    both acquire a free VM: one inserts/updates and the other affects zero
    rows.  No exception is swallowed and no unlocked fallback is used.
    """
    dialect = session.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise RuntimeError(f"Unsupported lease database dialect: {dialect}")

    insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
    statement = (
        insert(ResourceOperationLease)
        .values(
            vmid=vmid,
            operation=operation,
            owner=owner,
            expires_at=expires_at,
            pending_tasks="[]",
        )
        .on_conflict_do_update(
            index_elements=["vmid"],
            set_={
                "operation": operation,
                "owner": owner,
                "expires_at": expires_at,
            },
            where=sa.or_(
                sa.and_(
                    col(ResourceOperationLease.expires_at) <= now,
                    col(ResourceOperationLease.pending_tasks) == "[]",
                ),
                sa.and_(
                    col(ResourceOperationLease.expires_at) > now,
                    col(ResourceOperationLease.operation) == operation,
                    col(ResourceOperationLease.owner) == owner,
                ),
            ),
        )
    )
    result = session.execute(statement)
    if not isinstance(result, CursorResult):
        raise RuntimeError("Lease upsert did not return a cursor result")
    return result.rowcount == 1


def renew(
    session: Session,
    *,
    vmid: int,
    operation: str | None,
    owner: str,
    expires_at: datetime,
    now: datetime,
) -> bool:
    """Renew only a currently active lease owned by this exact attempt."""
    dialect = session.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise RuntimeError(f"Unsupported lease database dialect: {dialect}")
    conditions = [
        col(ResourceOperationLease.vmid) == vmid,
        col(ResourceOperationLease.owner) == owner,
        col(ResourceOperationLease.expires_at) > now,
    ]
    if operation is not None:
        conditions.append(col(ResourceOperationLease.operation) == operation)
    result = session.execute(
        sa.update(ResourceOperationLease)
        .where(*conditions)
        .values(expires_at=expires_at)
    )
    if not isinstance(result, CursorResult):
        raise RuntimeError("Lease renewal did not return a cursor result")
    return result.rowcount == 1


def release(session: Session, *, vmid: int, operation: str, owner: str) -> None:
    """Delete only the lease owned by this exact operation attempt."""
    session.execute(
        sa.delete(ResourceOperationLease).where(
            col(ResourceOperationLease.vmid) == vmid,
            col(ResourceOperationLease.operation) == operation,
            col(ResourceOperationLease.owner) == owner,
            col(ResourceOperationLease.pending_tasks) == "[]",
        )
    )


def update_pending_tasks(
    session: Session,
    *,
    vmid: int,
    expected: str,
    updated: str,
) -> bool:
    """Compare-and-swap the durable pending-UPID list in one short transaction."""
    result = session.execute(
        sa.update(ResourceOperationLease)
        .where(
            col(ResourceOperationLease.vmid) == vmid,
            col(ResourceOperationLease.pending_tasks) == expected,
        )
        .values(pending_tasks=updated)
    )
    if not isinstance(result, CursorResult):
        raise RuntimeError("Pending-task update did not return a cursor result")
    return result.rowcount == 1


__all__ = [
    "acquire",
    "get_active_lease",
    "get_lease",
    "renew",
    "release",
    "update_pending_tasks",
]
