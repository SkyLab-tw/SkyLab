"""使用者相關 schemas"""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models import UserRole

# ===== Request Schemas =====


class UserCreate(BaseModel):
    """建立使用者"""

    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)
    is_active: bool = True
    role: UserRole = UserRole.student
    full_name: str | None = Field(default=None, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=2048)
    totp_required: bool = False  # 強制此帳號啟用兩步驟驗證


class UserRegister(BaseModel):
    """使用者自行註冊"""

    email: EmailStr = Field(max_length=255)
    full_name: str | None = Field(default=None, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=2048)


class UserUpdate(BaseModel):
    """管理員更新使用者"""

    email: EmailStr | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, min_length=8, max_length=128)
    is_active: bool | None = None
    role: UserRole | None = None
    full_name: str | None = Field(default=None, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=2048)
    totp_required: bool | None = None  # 強制此帳號啟用兩步驟驗證
    # AI API 每分鐘點數的個人覆寫（0 = 無限）；傳 null 清除（回到角色預設）
    ai_rpm_override: int | None = Field(default=None, ge=0, le=1000)
    # AI API 同時進行數的個人覆寫（0 = 無限）；傳 null 清除（回到全域預設）
    ai_max_in_progress_override: int | None = Field(
        default=None, ge=0, le=2147483647
    )


class UserUpdateMe(BaseModel):
    """使用者更新自己資料"""

    full_name: str | None = Field(default=None, max_length=255)
    email: EmailStr | None = Field(default=None, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=2048)


class EmailChangeRequest(BaseModel):
    email: EmailStr = Field(max_length=255)
    # 換信箱等於換登入帳號與密碼重設收件地址：必須驗目前密碼，
    # 已啟用兩步驟驗證的帳號還要驗驗證碼（欄位選填，服務端強制）
    current_password: str | None = Field(default=None, min_length=1, max_length=128)
    totp_code: str | None = Field(default=None, min_length=6, max_length=16)


class EmailChangeConfirm(BaseModel):
    token: str = Field(min_length=1, max_length=2048)


class SignupConfirm(BaseModel):
    # 驗證連結帶著註冊時填的姓名與頭像網址（中文在 JWT 裡跳脫成 \uXXXX），
    # 最長的中文姓名加上最長的網址約 5.4 KB
    token: str = Field(min_length=1, max_length=8192)
    password: str = Field(min_length=8, max_length=128)


class UpdatePassword(BaseModel):
    """更新密碼"""

    # 只拿來比對既有雜湊，不套新密碼的長度規則（.env 預設管理員的密碼可能不足 8 碼）
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class TotpCodeRequest(BaseModel):
    """兩步驟驗證碼（確認綁定／停用時提交）；允許 App 顯示的 ``123 456`` 格式"""

    code: str = Field(min_length=6, max_length=16)


# ===== Response Schemas =====


class UserPublic(BaseModel):
    """API 回傳的使用者資料"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    # 回應不重驗信箱格式：LDAP 帶進來的 alice@school.local 會被 EmailStr 拒絕而整支 500
    email: str
    is_active: bool
    registration_status: str = "approved"
    role: UserRole
    is_superuser: bool  # 由 role 推導，保留給前端相容
    full_name: str | None = None
    avatar_url: str | None = None
    auth_source: str = "local"  # "local" | "google" | "ldap"
    totp_enabled: bool = False  # 已綁定兩步驟驗證（登入需輸入驗證碼）
    totp_required: bool = False  # 管理員要求此帳號啟用兩步驟驗證（已綁定者不可自行停用）
    # 只有 GET /users/me 會算：要求中且本人尚未綁定，前端只能顯示綁定畫面
    totp_setup_required: bool = False
    # 首次登入引導精靈已完成／略過；False 時前端只顯示引導畫面
    onboarding_completed: bool = False
    seen_user_guides: list[str] = Field(default_factory=list)
    # AI API 每分鐘點數的個人覆寫（0 = 無限）；None = 依角色預設
    ai_rpm_override: int | None = None
    # AI API 同時進行數的個人覆寫（0 = 無限）；None = 依全域預設
    ai_max_in_progress_override: int | None = None
    created_at: datetime | None = None


class UsersPublic(BaseModel):
    """使用者列表回應"""

    data: list[UserPublic]
    count: int


class TotpSetupPublic(BaseModel):
    """開始綁定兩步驟驗證：回傳金鑰與 otpauth URI（前端轉成 QR code）"""

    secret: str
    otpauth_uri: str
    issuer: str
    account: str


class TotpStatusPublic(BaseModel):
    """兩步驟驗證狀態"""

    totp_enabled: bool
