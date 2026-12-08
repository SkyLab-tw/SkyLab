"""Add AI API account quota columns and the ai_model_limits table.

AI API 的生成額度改以帳號為單位：

- ``quota_config`` 加上依角色的每分鐘額度（學生 20、導師 50）與同時進行數（3）；
  既有那一列由 server_default 直接帶入預設值。
- ``user.ai_rpm_override``：個人總額度覆寫，NULL = 依角色預設。
- 新表 ``ai_model_limits``：管理員對各模型設定的每人每分鐘上限，0 = 下線。

舊的 ``rate_limit`` 欄位在切換程式的 aiq02 才刪除。新設計取代舊的限流，
不能回到舊系統，所以不提供降版。

Revision ID: aiq01_ai_quota
Revises: cpathrm01_drop_learning_paths
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision = "aiq01_ai_quota"
down_revision = "cpathrm01_drop_learning_paths"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "quota_config",
        sa.Column("ai_rpm_student", sa.Integer(), nullable=False, server_default="20"),
    )
    op.add_column(
        "quota_config",
        sa.Column("ai_rpm_teacher", sa.Integer(), nullable=False, server_default="50"),
    )
    op.add_column(
        "quota_config",
        sa.Column(
            "ai_max_in_progress", sa.Integer(), nullable=False, server_default="3"
        ),
    )
    op.add_column("user", sa.Column("ai_rpm_override", sa.Integer(), nullable=True))
    op.create_table(
        "ai_model_limits",
        sa.Column(
            "model", sqlmodel.sql.sqltypes.AutoString(length=100), nullable=False
        ),
        sa.Column("user_rpm", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["updated_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("model"),
    )


def downgrade() -> None:
    raise NotImplementedError(
        "The AI API quota redesign replaces the per-key rate limit and cannot "
        "be downgraded."
    )
