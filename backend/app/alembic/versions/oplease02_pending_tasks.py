"""Durable pending PVE task fences for per-VM operation leases.

Revision ID: oplease02_pending_tasks
Revises: cancel01_spec_change
Create Date: 2026-12-22
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "oplease02_pending_tasks"
down_revision = "cancel01_spec_change"
branch_labels = None
depends_on = None

_TABLE = "resource_operation_leases"
_COLUMN = "pending_tasks"
# The previous release kept an in-flight UPID only in process memory.  There
# is no way to prove which legacy rows had one, so every pre-existing row gets
# an explicit unknown fence.  It can be cleared only after operator reconciliation.
_LEGACY_PENDING = json.dumps(
    [
        {
            "task_id": "",
            "node": "",
            "unknown": True,
            "active_wait": False,
            "context_active": False,
            "legacy": True,
        }
    ],
    separators=(",", ":"),
    sort_keys=True,
)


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
        # The column default is for newly inserted rows only.  Backfill the
        # rows that existed before this migration with a fail-closed marker.
        op.get_bind().execute(
            sa.text(f"UPDATE {_TABLE} SET {_COLUMN} = :pending"),
            {"pending": _LEGACY_PENDING},
        )


def downgrade() -> None:
    if _has_column():
        op.drop_column(_TABLE, _COLUMN)


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
