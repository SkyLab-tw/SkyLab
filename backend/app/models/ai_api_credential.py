import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlmodel import Field, Relationship, SQLModel

from .base import get_datetime_utc

if TYPE_CHECKING:
    from .ai_api_request import AIAPIRequest
    from .user import User

# 金鑰查詢用的前綴長度。``api_key_prefix`` 帶唯一索引，8 字元只剩 ``ccai_`` 後
# 3 個 base64url 字元（約 26 萬種），核發幾百把就可能撞上而讓新增直接失敗；
# 16 字元保留 11 個字元，碰撞機率可忽略。
API_KEY_PREFIX_LENGTH = 16
# 2026-09 之前核發的金鑰只存了 8 字元前綴，驗證時仍要能撈到這些舊資料。
LEGACY_API_KEY_PREFIX_LENGTH = 8


class AIAPICredential(SQLModel, table=True):
    __tablename__ = "ai_api_credentials"
    __table_args__ = (
        sa.UniqueConstraint("id", "user_id", name="uq_ai_api_credentials_id_user"),
        sa.CheckConstraint(
            "deleted_at IS NULL OR revoked_at IS NOT NULL",
            name="ck_ai_api_credentials_deleted_revoked",
        ),
        sa.Index("ix_ai_api_credentials_user_id", "user_id"),
        sa.Index("ix_ai_api_credentials_request_id", "request_id"),
        sa.Index("ix_ai_api_credentials_user_revoked", "user_id", "revoked_at"),
        # 輪替保留歷史列，但同一核准 request 在任何時間只能有一把未撤銷金鑰。
        sa.Index(
            "uq_ai_api_credentials_active_request",
            "request_id",
            unique=True,
            postgresql_where=sa.text("revoked_at IS NULL"),
            sqlite_where=sa.text("revoked_at IS NULL"),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE")
    request_id: uuid.UUID = Field(foreign_key="ai_api_requests.id")
    base_url: str = Field(max_length=2048)
    api_key_encrypted: str = Field(max_length=4096)
    api_key_prefix: str = Field(max_length=32, unique=True, index=True)
    api_key_name: str = Field(default="test", min_length=1, max_length=20)
    expires_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    revoked_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    # 使用者刪除後保留主鍵與管理紀錄，讓已接受的呼叫仍能完成入帳；
    # 一般使用者端點會排除這些列。
    deleted_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_type=sa.DateTime(timezone=True),
    )

    user: "User" = Relationship(back_populates="ai_api_credentials")
    request: "AIAPIRequest" = Relationship(back_populates="credentials")


__all__ = [
    "API_KEY_PREFIX_LENGTH",
    "LEGACY_API_KEY_PREFIX_LENGTH",
    "AIAPICredential",
]
