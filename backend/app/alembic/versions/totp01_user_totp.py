"""兩步驟驗證（TOTP）：user 表新增金鑰／啟用／防重放欄位、auth_policy 政策表、auditaction 補標籤。

- ``totp_secret_encrypted``：Fernet 加密後的 Base32 金鑰（setup 後即寫入，confirm 前為待確認）
- ``totp_enabled``：確認綁定成功後才為 True，登入時據此要求驗證碼
- ``totp_last_used_step``：最後一次成功驗證的 time step，同一 step 不可重複使用
- ``auth_policy``（singleton）：``totp_required`` 管理員強制全站啟用 2FA

PostgreSQL 無法移除 enum 值，downgrade 只回收欄位與表。

冪等：autocommit_block 會先提交外層交易，所以放在 upgrade() 最前面，
後面的 DDL 與版本號落在同一個交易；建表、種子列與加欄位再逐項檢查
存在，中斷後重跑不會撞「已存在」。

Revision ID: totp01_user_totp
Revises: setup01_system_setup
Create Date: 2026-09-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "totp01_user_totp"
down_revision = "setup01_system_setup"
branch_labels = None
depends_on = None

_ENUM = "auditaction"

AUDIT_VALUES = (
    "login_totp_failed",
    "totp_enable",
    "totp_disable",
    "totp_admin_reset",
    "auth_policy_update",
)


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _has_column(table: str, name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == name for col in inspector.get_columns(table))


def upgrade() -> None:
    # autocommit_block 進入時會先提交外層交易，放在最前面才能讓後面的
    # DDL 與版本號落在同一個交易；中斷時兩者一起回滾，重跑不會撞已存在。
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for value in AUDIT_VALUES:
                op.execute(f"ALTER TYPE {_ENUM} ADD VALUE IF NOT EXISTS '{value}'")

    if not _has_table("auth_policy"):
        op.create_table(
            "auth_policy",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column(
                "totp_required",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    op.execute(
        sa.text(
            "INSERT INTO auth_policy (id, totp_required, updated_at) "
            "VALUES (1, false, NOW()) ON CONFLICT (id) DO NOTHING"
        )
    )

    if not _has_column("user", "totp_secret_encrypted"):
        op.add_column(
            "user",
            sa.Column("totp_secret_encrypted", sa.String(length=512), nullable=True),
        )
    if not _has_column("user", "totp_enabled"):
        op.add_column(
            "user",
            sa.Column(
                "totp_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
    if not _has_column("user", "totp_last_used_step"):
        op.add_column(
            "user",
            sa.Column("totp_last_used_step", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    if _has_column("user", "totp_last_used_step"):
        op.drop_column("user", "totp_last_used_step")
    if _has_column("user", "totp_enabled"):
        op.drop_column("user", "totp_enabled")
    if _has_column("user", "totp_secret_encrypted"):
        op.drop_column("user", "totp_secret_encrypted")
    if _has_table("auth_policy"):
        op.drop_table("auth_policy")
    # PostgreSQL has no DROP VALUE; leaving the enum labels in place is harmless.
