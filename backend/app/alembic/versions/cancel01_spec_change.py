"""Separate spec-change cancellation metadata from the original review.

Revision ID: cancel01_spec_change
Revises: gpustor01_gpu_move_storage
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "cancel01_spec_change"
down_revision = "gpustor01_gpu_move_storage"
branch_labels = None
depends_on = None

_TABLE = "spec_change_requests"
_INDEX = "ix_spec_change_requests_cancelled_by_id"
_FK = "fk_spec_change_requests_cancelled_by_id_user"


def _has_column(name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(column["name"] == name for column in inspector.get_columns(_TABLE))


def _has_index() -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(index["name"] == _INDEX for index in inspector.get_indexes(_TABLE))


def _has_foreign_key() -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(
        constraint["name"] == _FK for constraint in inspector.get_foreign_keys(_TABLE)
    )


def upgrade() -> None:
    if not _has_column("cancelled_by_id"):
        op.add_column(_TABLE, sa.Column("cancelled_by_id", sa.Uuid(), nullable=True))
    if not _has_column("cancelled_at"):
        op.add_column(
            _TABLE,
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not _has_column("cancel_comment"):
        op.add_column(_TABLE, sa.Column("cancel_comment", sa.String(), nullable=True))
    if not _has_foreign_key():
        op.create_foreign_key(
            _FK,
            _TABLE,
            "user",
            ["cancelled_by_id"],
            ["id"],
            ondelete="SET NULL",
        )
    if not _has_index():
        op.create_index(_INDEX, _TABLE, ["cancelled_by_id"])


def downgrade() -> None:
    if _has_foreign_key():
        op.drop_constraint(_FK, _TABLE, type_="foreignkey")
    if _has_index():
        op.drop_index(_INDEX, table_name=_TABLE)
    for name in ("cancel_comment", "cancelled_at", "cancelled_by_id"):
        if _has_column(name):
            op.drop_column(_TABLE, name)


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
