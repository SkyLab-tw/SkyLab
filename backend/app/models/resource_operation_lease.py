"""Persistent per-VM operation lease.

A row is the shared, cross-process mutex for operations that can change a
machine's PVE configuration.  The row is deliberately independent of the
caller's transaction: acquire/release are short transactions and the PVE call
is made after the acquire transaction has committed.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Field, SQLModel


class ResourceOperationLease(SQLModel, table=True):
    __tablename__ = "resource_operation_leases"
    __table_args__ = (
        sa.Index("ix_resource_operation_leases_expires_at", "expires_at"),
    )

    # VMIDs are allocated uniquely across the platform's PVE connections.
    vmid: int = Field(primary_key=True, description="VM/Container ID")
    operation: str = Field(
        sa_column=Column(sa.String(length=64), nullable=False),
        description="Operation holding the lease",
    )
    owner: str = Field(
        sa_column=Column(sa.String(length=255), nullable=False),
        description="Unique owner token for this operation attempt",
    )
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        description="Lease expiry; expired rows may be taken by another operation",
    )
    pending_tasks: str = Field(
        default="[]",
        sa_column=Column(sa.Text, nullable=False),
        description="JSON-encoded UPIDs whose PVE tasks still need a durable fence",
    )


class ResourceOperationLeaseMigrationMarker(SQLModel, table=True):
    """Internal marker written by the legacy lease backfill migration."""

    __tablename__ = "resource_operation_lease_migration_markers"

    revision: str = Field(
        sa_column=Column(
            sa.String(length=64), primary_key=True, nullable=False
        )
    )
    payload: str | None = Field(
        default=None,
        sa_column=Column(sa.Text, nullable=True),
    )


__all__ = ["ResourceOperationLease", "ResourceOperationLeaseMigrationMarker"]
