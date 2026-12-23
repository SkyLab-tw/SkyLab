"""Persist the selected target storage for GPU move reservations.

Revision ID: gpustor01_gpu_move_storage
Revises: oplease01_vm_ops
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "gpustor01_gpu_move_storage"
down_revision = "oplease01_vm_ops"
branch_labels = None
depends_on = None

_TABLE = "spec_change_requests"


def _has_column(table: str, name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(column["name"] == name for column in inspector.get_columns(table))


def upgrade() -> None:
    if not _has_column(_TABLE, "target_storage"):
        op.add_column(
            _TABLE,
            sa.Column("target_storage", sa.String(length=255), nullable=True),
        )


def downgrade() -> None:
    if _has_column(_TABLE, "target_storage"):
        op.drop_column(_TABLE, "target_storage")


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
