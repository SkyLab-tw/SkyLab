"""Drop the per-request / per-key AI API rate_limit columns.

AI API 的生成額度改由帳號額度（quota_config 的角色預設、user.ai_rpm_override）
決定，申請與金鑰上的 ``rate_limit`` 不再使用。舊值都是寫死的 20（等於學生預設）；
部署前要先確認 DB 裡沒有其他值，有的話先轉成該使用者的 ai_rpm_override。

不能回到舊系統，刪掉的欄位不還原，所以不提供降版。

Revision ID: aiq02_drop_ai_rate_limit
Revises: aiq01_ai_quota
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "aiq02_drop_ai_rate_limit"
down_revision = "aiq01_ai_quota"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("ai_api_requests", "rate_limit")
    op.drop_column("ai_api_credentials", "rate_limit")


def downgrade() -> None:
    raise NotImplementedError(
        "The AI API quota redesign removed the per-key rate_limit columns; "
        "they cannot be restored by downgrade."
    )
