"""Expiry requests can ask for no expiry at all.

Revision ID: noexp01_spec_change_no_expiry
Revises: cpathrm01_drop_learning_paths

延期申請（``spec_change_requests.change_type = 'expiry'``）原本只能申請延到某一天。
``requested_no_expiry`` 表示這張單申請的是把到期整個拿掉（改成無期限），此時
``requested_expiry_date`` 為空。既有的申請單都是延到某一天，補 false。
"""

import sqlalchemy as sa
from alembic import op

revision = "noexp01_spec_change_no_expiry"
down_revision = "cpathrm01_drop_learning_paths"
branch_labels = None
depends_on = None

_TABLE = "spec_change_requests"
_COLUMN = "requested_no_expiry"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    # 申請改成無期限、還沒審的單在舊版看起來會是「沒填日期的延期申請」，核准不了；
    # 降版前先結掉，免得留在審核佇列裡
    op.execute(
        sa.text(
            "UPDATE spec_change_requests SET status = 'cancelled', "
            "review_comment = 'Cancelled: no-expiry requests are not supported "
            "by this version' "
            "WHERE requested_no_expiry AND status = 'pending'"
        )
    )
    op.drop_column(_TABLE, _COLUMN)
