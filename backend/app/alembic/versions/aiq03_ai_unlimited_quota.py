"""AI API quota: unlimited per-model limits and a per-user in-progress override.

- ``ai_model_limits.user_rpm`` 可為 NULL：模型每人上限「不限」（不扣點）；0 仍是下線。
  沒有這筆 = 預設 20（由程式決定）。
- ``user.ai_max_in_progress_override``：個人同時進行數覆寫，NULL = 依全域、0 = 無限。

帳號層的「無限」沿用 quota_config 既有慣例 0 = 無限（角色點數、全域同時數、
``user.ai_rpm_override``），DB 沒有 CHECK constraint，不需要改欄位。

降版：``user_rpm`` 為 NULL 的列刪除（回到「沒有這筆」）後恢復 NOT NULL；
帳號層值為 0（無限）的還原成舊版允許的最大值（點數 1000、同時數 50）；刪除新欄位。

Revision ID: aiq03_ai_unlimited_quota
Revises: aiq02_drop_ai_rate_limit
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "aiq03_ai_unlimited_quota"
down_revision = "aiq02_drop_ai_rate_limit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "ai_model_limits", "user_rpm", existing_type=sa.Integer(), nullable=True
    )
    op.add_column(
        "user", sa.Column("ai_max_in_progress_override", sa.Integer(), nullable=True)
    )


def downgrade() -> None:
    op.execute("DELETE FROM ai_model_limits WHERE user_rpm IS NULL")
    op.alter_column(
        "ai_model_limits", "user_rpm", existing_type=sa.Integer(), nullable=False
    )
    op.execute("UPDATE quota_config SET ai_rpm_student = 1000 WHERE ai_rpm_student = 0")
    op.execute("UPDATE quota_config SET ai_rpm_teacher = 1000 WHERE ai_rpm_teacher = 0")
    op.execute(
        "UPDATE quota_config SET ai_max_in_progress = 50 WHERE ai_max_in_progress = 0"
    )
    op.execute('UPDATE "user" SET ai_rpm_override = 1000 WHERE ai_rpm_override = 0')
    op.drop_column("user", "ai_max_in_progress_override")
