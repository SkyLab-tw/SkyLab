"""Backfill legacy empty lease fences, including existing-column databases.

Revision ID: oplease03_legacy_backfill
Revises: oplease02_pending_tasks
Create Date: 2026-12-22
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "oplease03_legacy_backfill"
down_revision = "oplease02_pending_tasks"
branch_labels = None
depends_on = None

_TABLE = "resource_operation_leases"
_COLUMN = "pending_tasks"
_MARKER_TABLE = "resource_operation_lease_migration_markers"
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


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _backfill_empty_rows() -> None:
    op.get_bind().execute(
        sa.text(
            f"UPDATE {_TABLE} SET {_COLUMN} = :pending "
            f"WHERE {_COLUMN} = '[]'"
        ),
        {"pending": _LEGACY_PENDING},
    )


def upgrade() -> None:
    # oplease02 normally creates the column.  Keeping this guard makes the
    # forward migration safe to invoke directly as well, without relying on a
    # database that happens to have the column already.
    added_column = not _has_column()
    if added_column:
        op.add_column(
            _TABLE,
            sa.Column(
                _COLUMN,
                sa.Text(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
        )

    if not _has_table(_MARKER_TABLE):
        op.create_table(
            _MARKER_TABLE,
            sa.Column("revision", sa.String(length=64), primary_key=True),
        )

    bind = op.get_bind()
    marker = bind.execute(
        sa.text(f"SELECT revision FROM {_MARKER_TABLE} WHERE revision = :revision"),
        {"revision": revision},
    ).first()
    if marker is not None and not added_column:
        # The marker is what distinguishes an already reconciled/new empty row
        # from a legacy row on a repeated upgrade.  In particular, do not
        # overwrite a reconciled row merely because its value is again [].
        return

    # Rows still at the vulnerable oplease02 default are indistinguishable from
    # legacy in-flight rows without a creation timestamp.  Fence them all
    # conservatively; non-empty known/unknown fences are never overwritten.
    _backfill_empty_rows()
    if marker is None:
        bind.execute(
            sa.text(f"INSERT INTO {_MARKER_TABLE} (revision) VALUES (:revision)"),
            {"revision": revision},
        )


def downgrade() -> None:
    # This is an irreversible data backfill.  Keep the marker and all fences so
    # a downgrade/re-upgrade cannot make a legacy or reconciled row takeover-
    # eligible again.  The marker table is internal and harmless to older code.
    return


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
