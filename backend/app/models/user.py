"""使用者相關模型"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from pydantic import EmailStr
from sqlmodel import Column, Enum, Field, Relationship, SQLModel

from .base import get_datetime_utc
from .trash import TrashFields

if TYPE_CHECKING:
    from .ai_api_credential import AIAPICredential
    from .ai_api_request import AIAPIRequest
    from .audit_log import AuditLog
    from .resource import Resource
    from .spec_change_request import SpecChangeRequest
    from .vm_request import VMRequest


# Shared properties
class UserRole(str, enum.Enum):
    student = "student"
    teacher = "teacher"
    admin = "admin"


class UserBase(SQLModel):
    """使用者基礎屬性"""

    email: EmailStr = Field(unique=True, index=True, max_length=255)
    is_active: bool = True
    role: UserRole = Field(
        default=UserRole.student,
        sa_column=Column(Enum(UserRole), nullable=False, default=UserRole.student),
    )
    full_name: str | None = Field(default=None, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=2048)


# Database model, database table inferred from class name
class User(UserBase, TrashFields, table=True):
    """使用者資料庫模型

    回收桶欄位（``trashed_at``／``trashed_by_id``）只代表「還能從資源回收桶還原」：
    帳號刪除本來就是標記刪除（``deleted_at``），保留期滿或永久刪除時只清掉回收桶
    欄位，``deleted_at`` 與資料列照舊留著。不套自動過濾，讀取端仍看 ``deleted_at``。
    """

    __table_args__ = (
        sa.CheckConstraint(
            "auth_source IN ('local', 'google', 'ldap')",
            name="ck_user_auth_source",
        ),
        sa.CheckConstraint(
            "deleted_at IS NULL OR is_active = false",
            name="ck_user_deleted_inactive",
        ),
        # 只有已刪除的帳號才會在資源回收桶裡
        sa.CheckConstraint(
            "trashed_at IS NULL OR deleted_at IS NOT NULL",
            name="ck_user_trashed_deleted",
        ),
        sa.CheckConstraint(
            "registration_status IN ('approved', 'pending_email', 'pending_review', 'rejected')",
            name="ck_user_registration_status",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    hashed_password: str
    # 帳號來源："local"（本地密碼）| "google" | "ldap"（LDAP 管理密碼）。
    # 舊帳號一律 local；LDAP 登入成功時會將 LDAP 設為權威來源。
    auth_source: str = Field(default="local", max_length=20)
    registration_status: str = Field(
        default="approved", max_length=20, sa_column_kwargs={"server_default": "approved"}
    )
    token_version: int = Field(default=0, description="令牌版本，修改密碼時遞增以失效舊令牌")
    deleted_at: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    trash_was_active: bool | None = Field(
        default=None,
        description=(
            "帳號進資源回收桶前是不是啟用中；還原時照這個寫回 is_active"
            "（刪除會把 is_active 改成 false）。不在回收桶時為 NULL"
        ),
    )
    # 兩步驟驗證（TOTP，可綁定 Google Authenticator）：
    # - secret 以 Fernet 加密存放；setup 後、confirm 前處於「待確認」狀態（enabled=False）
    # - last_used_step 記錄最後一次成功驗證的 time step，防止 30 秒內重放同一組驗證碼
    totp_secret_encrypted: str | None = Field(default=None, max_length=512)
    totp_enabled: bool = Field(default=False)
    totp_last_used_step: int | None = Field(default=None)
    # 管理員在新增／編輯使用者時勾選「強制兩步驟驗證」：尚未綁定者登入後只能進
    # 綁定畫面（見 deps/auth.get_current_user），綁定後不可自行停用，只能由管理員重設
    totp_required: bool = Field(default=False)
    # 首次登入引導精靈（語言／外觀／兩步驟驗證）是否已走完或略過：
    # 新帳號一律 False，登入後前端只顯示引導畫面；既有帳號由 migration 標為 True
    onboarding_completed: bool = Field(default=False)
    # AI API 每分鐘點數的個人覆寫（1–1000，0 = 無限）；None = 依角色預設（quota_config）
    ai_rpm_override: int | None = Field(default=None, ge=0, le=1000)
    # AI API 同時進行數的個人覆寫（≥1，0 = 無限）；None = 依全域（quota_config）
    ai_max_in_progress_override: int | None = Field(default=None, ge=0)
    seen_user_guides: list[str] = Field(
        default_factory=list, sa_column=Column(sa.JSON, nullable=False)
    )
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_type=sa.DateTime(timezone=True),
        nullable=False,
    )

    # Relationships
    resources: list["Resource"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={"foreign_keys": "[Resource.user_id]"},
    )
    vm_requests: list["VMRequest"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={
            "foreign_keys": "[VMRequest.user_id]",
            "passive_deletes": True,
        },
    )
    spec_change_requests: list["SpecChangeRequest"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={
            "foreign_keys": "[SpecChangeRequest.user_id]",
            "passive_deletes": True,
        },
    )
    ai_api_requests: list["AIAPIRequest"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={"foreign_keys": "[AIAPIRequest.user_id]"},
    )
    ai_api_credentials: list["AIAPICredential"] = Relationship(
        back_populates="user"
    )
    audit_logs: list["AuditLog"] = Relationship(back_populates="user")

    @property
    def is_superuser(self) -> bool:
        """唯讀：由 role 推導（原 is_superuser 欄位已移除，避免與 role 不一致）。"""
        return self.role == UserRole.admin


__all__ = [
    "UserBase",
    "User",
    "UserRole",
]
