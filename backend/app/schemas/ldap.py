"""LDAP 登入與設定 schemas。"""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.core.i18n import t


class LdapLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=255)


class LoginMethodsPublic(BaseModel):
    password: bool
    google: bool
    ldap: bool
    signup_enabled: bool = True
    # Cloudflare Turnstile site key（公開值）；None＝未啟用機器人驗證
    turnstile_site_key: str | None = None


class LdapConfigPublic(BaseModel):
    """LDAP 設定（不含 bind 密碼本體，只回報是否已設定）。"""

    enabled: bool
    server_uri: str
    use_starttls: bool
    bind_dn: str
    bind_password_set: bool
    user_search_base: str
    user_filter_template: str
    email_attribute: str
    name_attribute: str
    teacher_group_dn: str | None = None
    admin_group_dn: str | None = None
    auto_create_users: bool
    connect_timeout_seconds: int
    updated_at: datetime


class LdapConfigUpdate(BaseModel):
    """LDAP 設定更新（partial；bind_password 有值才覆寫）。"""

    enabled: bool | None = None
    server_uri: str | None = Field(default=None, max_length=255)
    use_starttls: bool | None = None
    bind_dn: str | None = Field(default=None, max_length=512)
    bind_password: str | None = Field(default=None, max_length=1024)
    user_search_base: str | None = Field(default=None, max_length=512)
    user_filter_template: str | None = Field(default=None, max_length=512)
    email_attribute: str | None = Field(default=None, max_length=64)
    name_attribute: str | None = Field(default=None, max_length=64)
    teacher_group_dn: str | None = Field(default=None, max_length=512)
    admin_group_dn: str | None = Field(default=None, max_length=512)
    auto_create_users: bool | None = None
    connect_timeout_seconds: int | None = Field(default=None, ge=1, le=60)

    @field_validator("user_filter_template")
    @classmethod
    def _check_user_filter_template(cls, value: str | None) -> str | None:
        if value is None:
            return value
        # 儲存時就擋下不合法的範本：登入時才發現（見
        # infrastructure/ldap/client.py 的 _build_search_filter）時，
        # 設定早就存進去了。規則與登入路徑一致：必須包含
        # ``{username}``，且不可有其他大括號。讀取既有設定走
        # LdapConfigPublic，不經這裡，舊的不合法設定仍讀得到。
        remainder = value.replace("{username}", "")
        if "{username}" not in value or "{" in remainder or "}" in remainder:
            raise ValueError(
                t(
                    "ldap.userFilterTemplateMustUseUsernamePlaceholder",
                    placeholder="{username}",
                )
            )
        return value


class LdapTestResult(BaseModel):
    ok: bool
    message: str
