"""手動 WireGuard 設定檔記下發檔當時內容的指紋。

Revision ID: wgcfgfp01_peer_config_fp
Revises: latejoin01_class_late_join

- ``wireguard_peers.config_fingerprint``（選填，64 字）：使用者產生設定檔時，
  寫進 ``.conf`` 的那些參數（介面位址、Gateway 公鑰、端點、允許的網段、
  keepalive）的 SHA-256。之後啟用時用當下的參數再算一次，不一樣就提示使用者
  重新下載。只有手動設定檔會寫；桌面端每次連線都拿到最新設定，不需要。
  既有列不回填：當時發出去的檔案內容已經不知道，空值代表「不知道、不提示」。

降版拿掉這個欄位；之後啟用不再提示舊檔過期，其他行為不變。
"""

import sqlalchemy as sa
from alembic import op

revision = "wgcfgfp01_peer_config_fp"
down_revision = "latejoin01_class_late_join"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wireguard_peers",
        sa.Column("config_fingerprint", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("wireguard_peers", "config_fingerprint")
