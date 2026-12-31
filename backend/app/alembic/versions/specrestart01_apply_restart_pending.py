"""Record that a spec change apply shut the machine down and still owes a restart.

``spec_change_requests.apply_restart_pending`` is set before the shutdown is
sent and cleared once the machine is started again or it is confirmed that it
should not be started (for example it is in the recycle bin).  A retry after
the background task was interrupted or the restart failed reads the flag
together with the current power state, instead of only trusting the local
``was_running`` variable of the previous attempt.  Existing rows get ``false``.

Revision ID: specrestart01
Revises: oplease03_legacy_backfill
Create Date: 2026-12-31
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision = "specrestart01"
down_revision = "oplease03_legacy_backfill"
branch_labels = None
depends_on = None

_TABLE = "spec_change_requests"
_COLUMN = "apply_restart_pending"


def _has_column(table: str, name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(column["name"] == name for column in inspector.get_columns(table))


def upgrade() -> None:
    if _has_column(_TABLE, _COLUMN):
        return
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN, sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    logger.info(
        "Added %s.%s (NOT NULL, server default false); existing rows default "
        "to false, so no backfill is needed",
        _TABLE,
        _COLUMN,
    )


def downgrade() -> None:
    if _has_column(_TABLE, _COLUMN):
        op.drop_column(_TABLE, _COLUMN)


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
