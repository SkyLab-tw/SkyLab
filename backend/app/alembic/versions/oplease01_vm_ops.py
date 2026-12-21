"""Per-VM operation leases for serialized PVE operations.

Revision ID: oplease01_vm_ops
Revises: gpuchg01_spec_change_gpu
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "oplease01_vm_ops"
down_revision = "gpuchg01_spec_change_gpu"
branch_labels = None
depends_on = None

_TABLE = "resource_operation_leases"
_EXPIRES_INDEX = "ix_resource_operation_leases_expires_at"


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _has_index(table: str, name: str) -> bool:
    return any(
        index["name"] == name for index in sa.inspect(op.get_bind()).get_indexes(table)
    )


def upgrade() -> None:
    if not _has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("vmid", sa.Integer(), nullable=False),
            sa.Column("operation", sa.String(length=64), nullable=False),
            sa.Column("owner", sa.String(length=255), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("vmid"),
        )
    if not _has_index(_TABLE, _EXPIRES_INDEX):
        op.create_index(_EXPIRES_INDEX, _TABLE, ["expires_at"])


def downgrade() -> None:
    if _has_table(_TABLE):
        if _has_index(_TABLE, _EXPIRES_INDEX):
            op.drop_index(_EXPIRES_INDEX, table_name=_TABLE)
        op.drop_table(_TABLE)


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
