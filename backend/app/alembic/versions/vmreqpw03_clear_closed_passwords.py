"""清掉已結束申請單上暫存的登入密碼。

申請單進入 rejected、cancelled、expired 後不會再建機，建機前暫存的
``password``（加密後的明文）與 ``password_hash``（SHA-512 crypt 雜湊）
就沒有保留的理由，執行期路徑已在同一個交易把兩欄清成 NULL。修正之前
已經結束的申請單還留著這些值，這支 migration 補清既有資料。

只清三個終態：還在 pending、approved（排程／建置中，或 failed 後還可
重試）的申請單密碼必須留著，拿不準的狀態一律不清。兩欄都是可空的
（``vmreqpw01`` 放寬 password、``pwhash01`` 新增 password_hash 時都是
nullable），所以清掉寫 NULL，和執行期 ``_drop_password_material`` 一致。

downgrade 是單向的資料清理：清掉的密碼無法還原，降版不做任何事。
log 只寫清掉的筆數，不寫任何密碼內容。

Revision ID: vmreqpw03
Revises: tjrec02
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "vmreqpw03"
down_revision = "tjrec02"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# 與 repositories/vm_request.py 的 _TERMINAL_STATUSES 相同的三個終態
_CLOSED_STATUSES = ("rejected", "cancelled", "expired")


def _vm_requests_table() -> sa.Table:
    return sa.table(
        "vm_requests",
        sa.column("status", sa.String()),
        sa.column("password", sa.String()),
        sa.column("password_hash", sa.String()),
    )


def _clear_closed_passwords_statement() -> sa.Update:
    """組出清掉終態申請單密碼兩欄的 UPDATE。

    ``vm_requests.status`` 在 PostgreSQL 是列舉型別 ``vmrequeststatus``，
    直接拿字串比對會產生 ``status = '...'::VARCHAR`` 而被拒絕，所以比對前
    先把狀態轉成文字。兩欄都是可空的字串欄，和模型宣告一致。
    """
    table = _vm_requests_table()
    return (
        sa.update(table)
        .where(sa.cast(table.c.status, sa.String).in_(_CLOSED_STATUSES))
        .where(
            sa.or_(
                table.c.password.is_not(None),
                table.c.password_hash.is_not(None),
            )
        )
        .values(password=None, password_hash=None)
    )


def _clear_closed_passwords() -> int:
    """把終態申請單上還留著的密碼兩欄清成 NULL，回傳清掉的筆數。

    條件同時要求任一欄非 NULL，重跑時不會再動到已清過的列。
    """
    result = op.get_bind().execute(_clear_closed_passwords_statement())
    return result.rowcount if result.rowcount and result.rowcount > 0 else 0


def upgrade() -> None:
    if op.get_context().as_sql:
        op.execute(
            "UPDATE vm_requests SET password = NULL, password_hash = NULL "
            "WHERE status IN ('rejected', 'cancelled', 'expired') "
            "AND (password IS NOT NULL OR password_hash IS NOT NULL)"
        )
        return
    cleared = _clear_closed_passwords()
    logger.info(
        "vmreqpw03: cleared stored login passwords from %s closed vm_requests",
        cleared,
    )


def downgrade() -> None:
    # 單向資料清理：清掉的密碼無法還原，降版不做任何事
    pass
