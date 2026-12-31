"""Student e-mail domain for roster CSV files, set by the administrator.

Revision ID: regpolicy03_student_domain
Revises: usrgrp01_user_groups
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "regpolicy03_student_domain"
down_revision = "usrgrp01_user_groups"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def _row_count(bind: sa.Connection, table: str) -> int:
    return int(bind.execute(sa.text(f'SELECT count(*) FROM "{table}"')).scalar() or 0)


def upgrade() -> None:
    op.add_column(
        "registration_policy",
        sa.Column("student_email_domain", sa.String(length=253), nullable=True),
    )
    # 升級前名單裡的學號一律補 @ntub.edu.tw（寫死在程式裡）；已存過註冊設定的
    # 部署沿用這個行為，管理員可在註冊設定改掉。沒有這一列不一定是全新安裝：
    # 管理員從沒存過註冊設定的既有部署，這個 UPDATE 會影響 0 列，升級後
    # student_email_domain 仍是 None，只有學號的名單會整份被退回。
    op.execute("UPDATE registration_policy SET student_email_domain = 'ntub.edu.tw'")
    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    if _row_count(bind, "registration_policy"):
        return
    tables = sa.inspect(bind).get_table_names()
    has_existing_data = ("user" in tables and _row_count(bind, "user") > 0) or (
        "teaching_classes" in tables and _row_count(bind, "teaching_classes") > 0
    )
    if has_existing_data:
        logger.warning(
            "registration_policy 沒有已儲存的註冊設定，student_email_domain 未設定；"
            "只有學號的名單會被退回，請管理員到「使用者管理 → 註冊設定」"
            "填入學生信箱網域（例如 ntub.edu.tw）。"
        )


def downgrade() -> None:
    op.drop_column("registration_policy", "student_email_domain")
