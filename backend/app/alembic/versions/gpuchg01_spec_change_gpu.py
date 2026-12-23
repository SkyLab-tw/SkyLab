"""GPU spec change requests: ``gpu`` change type, target node, direct flag, GPU list.

- ``specchangetype`` 多一個 ``gpu`` 值：換掉機器掛的顯卡也走規格調整申請。
- ``spec_change_requests.target_node``：顯卡調整要搬去的節點（NULL＝不搬）。
- ``spec_change_requests.direct``：管理員直接調整（建單即核准），既有的單補 false。
- ``spec_change_request_gpus``：申請單的顯卡清單，一列一張卡；``side`` 分調整前
  （current）與調整後（requested），``position`` 決定順序，``(request_id, side,
  position)`` 唯一。``side`` 用字串＋CHECK，不另建 PG enum。

Idempotent in both directions because shared dev databases drift from this
chain. Downgrade deletes the ``gpu`` requests first (the old code cannot read
that change type; their GPU rows go with them via ON DELETE CASCADE), then
drops the table and the two columns. The enum value cannot be removed
(PostgreSQL has no DROP VALUE); it is harmless to leave in place.

Revision ID: gpuchg01_spec_change_gpu
Revises: aiq03_ai_unlimited_quota
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "gpuchg01_spec_change_gpu"
down_revision = "aiq03_ai_unlimited_quota"
branch_labels = None
depends_on = None

_SPEC = "spec_change_requests"
_GPUS = "spec_change_request_gpus"
_TYPE_ENUM = "specchangetype"
_REQUEST_INDEX = "ix_spec_change_request_gpus_request_id"


def _has_table(name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return inspector.has_table(name)


def _has_column(table: str, name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == name for col in inspector.get_columns(table))


def _has_index(table: str, name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(index["name"] == name for index in inspector.get_indexes(table))


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TYPE {_TYPE_ENUM} ADD VALUE IF NOT EXISTS 'gpu'")

    if not _has_column(_SPEC, "target_node"):
        op.add_column(
            _SPEC, sa.Column("target_node", sa.String(length=255), nullable=True)
        )
    if not _has_column(_SPEC, "direct"):
        op.add_column(
            _SPEC,
            sa.Column(
                "direct", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
        )

    if not _has_table(_GPUS):
        op.create_table(
            _GPUS,
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("request_id", sa.Uuid(), nullable=False),
            sa.Column("side", sa.String(length=16), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("mapping_id", sa.String(length=128), nullable=False),
            sa.Column("mdev_profile", sa.String(length=64), nullable=True),
            sa.ForeignKeyConstraint(
                ["request_id"], [f"{_SPEC}.id"], ondelete="CASCADE"
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.CheckConstraint(
                "side IN ('current', 'requested')",
                name="ck_spec_change_request_gpus_side",
            ),
            sa.CheckConstraint(
                "position >= 0", name="ck_spec_change_request_gpus_position"
            ),
            sa.UniqueConstraint(
                "request_id",
                "side",
                "position",
                name="uq_spec_change_request_gpus_slot",
            ),
        )
    if not _has_index(_GPUS, _REQUEST_INDEX):
        op.create_index(_REQUEST_INDEX, _GPUS, ["request_id"])


def downgrade() -> None:
    # 比對文字而不是 enum：資料庫若沒有 'gpu' 這個值（從沒升上來過），
    # 直接比 'gpu' 會報 invalid input value for enum
    op.execute(f"DELETE FROM {_SPEC} WHERE change_type::text = 'gpu'")
    if _has_table(_GPUS):
        if _has_index(_GPUS, _REQUEST_INDEX):
            op.drop_index(_REQUEST_INDEX, table_name=_GPUS)
        op.drop_table(_GPUS)
    if _has_column(_SPEC, "direct"):
        op.drop_column(_SPEC, "direct")
    if _has_column(_SPEC, "target_node"):
        op.drop_column(_SPEC, "target_node")
