"""vm_requests.password 可空性由 mrg05 收斂，不在本 revision 處理。

這支原本把 password 收緊為 NOT NULL，假設 NULL 不該存在。但
``vmreqpw01`` 已把欄位放寬為可空，且 provision 完成後把申請單上的密碼副本
清成 NULL 是正常資料；model 現在也是 ``password: str | None``。兩支分屬不同
分支、套用順序不保證，vmreqpw02 在 mrg05 之前執行時，任何帶 NULL 列的
資料庫都會因 ``column "password" contains null values`` 升版失敗。

因此 upgrade 與 downgrade 都不做事：乾淨資料庫與已跑過 vmreqpw02 的資料庫
最終都由 mrg05 收斂成可空，``alembic check`` 與 model 相符。
"""

revision = "vmreqpw02_password_not_null"
down_revision = "cepub02_publication_port_forward"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
