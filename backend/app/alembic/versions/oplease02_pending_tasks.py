"""Durable pending PVE task fences for per-VM operation leases.

Revision ID: oplease02_pending_tasks
Revises: cancel01_spec_change
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "oplease02_pending_tasks"
down_revision = "cancel01_spec_change"
branch_labels = None
depends_on = None

_TABLE = "resource_operation_leases"
_COLUMN = "pending_tasks"


def _has_column() -> bool:
    return any(
        column["name"] == _COLUMN
        for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    )


def upgrade() -> None:
    if not _has_column():
        op.add_column(
            _TABLE,
            sa.Column(
                _COLUMN,
                sa.Text(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
        )


def downgrade() -> None:
    if _has_column():
        op.drop_column(_TABLE, _COLUMN)


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
