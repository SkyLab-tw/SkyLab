"""Add user_feedback_attachments table.

Revision ID: ufb02_feedback_attachments
Revises: noexp01_spec_change_no_expiry

使用者回饋可以附圖（最多三張）：畫面上的問題常常說不清楚，一張截圖就夠。
圖片內容直接存在資料庫（bytea）：backend 容器沒有持久化的磁碟，多副本也不共用
檔案；放資料庫才會跟著備份走，刪回饋時由 ON DELETE CASCADE 一起刪。
(feedback_id, position) 唯一，同時是「依回饋找附圖」的索引。
"""

from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision = "ufb02_feedback_attachments"
down_revision = "noexp01_spec_change_no_expiry"
branch_labels = None
depends_on = None

_TABLE = "user_feedback_attachments"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("feedback_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column(
            "content_type",
            sqlmodel.sql.sqltypes.AutoString(length=32),
            nullable=False,
        ),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(
            ["feedback_id"], ["user_feedback.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "feedback_id", "position", name="uq_user_feedback_attachments_position"
        ),
    )


def downgrade() -> None:
    # 附圖只存在這張表，降版就是整批丟掉；回饋的文字內容不受影響
    op.drop_table(_TABLE)
