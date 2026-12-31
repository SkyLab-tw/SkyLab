"""資源進階設定 schemas：規格摘要、開機選項、ISO 映像、登入憑證、共享與轉移。"""

import re
import unicodedata
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.i18n import t

ResourceTypeLiteral = Literal["qemu", "lxc"]


def reject_control_characters(value: str | None) -> str | None:
    """拒絕控制字元（Unicode 類別 Cc，含 NUL、Tab、DEL 與 C1 控制碼）。

    自訂登入密碼最終會轉成 SHA-512 crypt 雜湊，含 NUL 時雜湊函式會丟
    ``ValueError``，而 API 沒有把它轉成 4xx 的處理，會變成 500。所以這類
    密碼要在 schema 層就回 422，而不是等算雜湊時才炸。VM 申請、範本克隆
    與機器重設密碼共用這個驗證器。
    """
    if value is None:
        return value
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError(t("validation.no_control_characters"))
    return value


# ===== 規格摘要（給規格分頁用，取代直接讀 Proxmox 原始 config） =====


class ResourceSpecsPublic(BaseModel):
    vmid: int
    resource_type: ResourceTypeLiteral
    cpu_cores: int | None = None
    memory_mb: int | None = None
    disk_gb: int | None = None


# ===== 開機選項 =====


class BootDevicePublic(BaseModel):
    key: str = Field(description="Proxmox 裝置鍵，如 scsi0 / ide2 / net0")
    kind: Literal["disk", "cdrom", "network", "other"]
    description: str | None = None


class IsoImagePublic(BaseModel):
    volid: str
    name: str
    size: int | None = None


class BootOptionsPublic(BaseModel):
    """開機順序與 ISO 掛載。

    ``onboot``（主機開機時自動啟動）不在這裡：它由系統跟著電源動作自動對齊
    （開機→1、關機→0，見 ``infrastructure.proxmox.operations.sync_onboot``），
    不開放使用者設定。
    """

    vmid: int
    resource_type: ResourceTypeLiteral
    supports_boot_order: bool = False
    boot_order: list[str] = Field(default_factory=list)
    boot_devices: list[BootDevicePublic] = Field(default_factory=list)
    supports_cdrom: bool = False
    cdrom_slot: str | None = Field(default=None, description="目前掛載 ISO 的裝置鍵")
    cdrom_iso: str | None = Field(default=None, description="目前掛載的 ISO volid")
    iso_storage: str | None = None
    running: bool = False


_DEVICE_KEY_RE = re.compile(r"^(scsi|virtio|sata|ide|nvme|net)\d{1,2}$")


class BootOptionsUpdate(BaseModel):
    boot_order: list[str] | None = Field(
        default=None, description="開機順序（裝置鍵列表，空列表代表交給 Proxmox 預設）"
    )
    cdrom_iso: str | None = Field(
        default=None, max_length=255, description="要掛載的 ISO volid"
    )
    eject_cdrom: bool = Field(default=False, description="退出目前掛載的 ISO")

    @field_validator("boot_order")
    @classmethod
    def _validate_boot_order(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            key = str(item).strip()
            if not _DEVICE_KEY_RE.match(key):
                raise ValueError(t("resource_settings.invalidBootDeviceKey", device=key))
            if key not in cleaned:
                cleaned.append(key)
        return cleaned

    @model_validator(mode="after")
    def _at_least_one(self) -> "BootOptionsUpdate":
        if (
            self.boot_order is None
            and self.cdrom_iso is None
            and not self.eject_cdrom
        ):
            raise ValueError(t("resource_settings.nothingToUpdate"))
        if self.cdrom_iso and self.eject_cdrom:
            raise ValueError(t("resource_settings.cdromMutuallyExclusive"))
        return self


# ===== 登入憑證 =====


class CredentialsPublic(BaseModel):
    vmid: int
    resource_type: ResourceTypeLiteral
    running: bool = False
    username: str | None = Field(
        default=None, description="cloud-init 設定的使用者；None 代表沿用映像預設"
    )
    has_login_password: bool = Field(
        default=False, description="平台保管著一組系統代發的密碼（總覽頁看得到）"
    )
    has_custom_login_password: bool = Field(
        default=False, description="密碼是使用者自訂的：平台只有雜湊，無法顯示"
    )
    supports_password_reset: bool = False
    supports_ssh_keys: bool = False
    is_windows: bool = Field(
        default=False, description="Windows VM：重設的自訂密碼要符合 Windows 複雜度"
    )
    requires_running: bool = Field(
        default=False, description="LXC 要在執行中才能改密碼／金鑰（pct exec）"
    )
    platform_public_key: str | None = Field(
        default=None, description="平台替這台機器產生的金鑰（公鑰）"
    )
    authorized_keys: list[str] = Field(
        default_factory=list, description="目前授權登入的公鑰（含平台金鑰）"
    )


class PasswordResetRequest(BaseModel):
    password: str | None = Field(
        default=None,
        min_length=8,
        max_length=64,
        description="留空由系統產生",
    )

    @field_validator("password")
    @classmethod
    def _no_whitespace(cls, value: str | None) -> str | None:
        value = reject_control_characters(value)
        if value is not None and any(ch.isspace() for ch in value):
            raise ValueError(t("resource_settings.passwordNoWhitespace"))
        return value


class PasswordResetResponse(BaseModel):
    vmid: int
    password: str
    applied_immediately: bool = Field(
        description="True：已在機器內直接改好；False：重新開機後生效"
    )
    rebooting: bool = Field(
        default=False,
        description="True：已送出重新開機，開機完成後新密碼生效（執行中的 VM）",
    )
    message: str


class SshKeyRegenerateResponse(BaseModel):
    vmid: int
    ssh_public_key: str
    ssh_private_key: str
    applied_immediately: bool
    message: str


_SSH_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|"
    r"ecdsa-sha2-nistp521|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)"
    r"\s+[A-Za-z0-9+/=]+(\s+\S.*)?$"
)


class AuthorizedKeyRequest(BaseModel):
    public_key: str = Field(min_length=20, max_length=4096)

    @field_validator("public_key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        cleaned = " ".join(value.strip().split())
        if "\n" in value.strip():
            raise ValueError(t("resource_settings.singlePublicKeyOnly"))
        if not _SSH_KEY_RE.match(cleaned):
            raise ValueError(t("resource_settings.invalidOpenSshPublicKey"))
        return cleaned


class AuthorizedKeyRemoveRequest(BaseModel):
    """移除用：清單上原樣列出的每一行都要能刪，含帶選項前綴、ssh-dss、
    憑證類金鑰與自維護的註解行，所以只檢查長度與單行，不做金鑰格式檢查。
    內部空白保留原樣，讓 service 能以整行內容比對要刪的那一行。"""

    public_key: str = Field(min_length=1, max_length=4096)

    @field_validator("public_key")
    @classmethod
    def _validate_single_line(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(t("resource_settings.publicKeyNotEmpty"))
        if "\n" in cleaned or "\r" in cleaned:
            raise ValueError(t("resource_settings.singlePublicKeyOnly"))
        return cleaned


class AuthorizedKeysResponse(BaseModel):
    vmid: int
    authorized_keys: list[str]
    applied_immediately: bool
    message: str


# ===== 共享與轉移 =====


class ResourceSharePublic(BaseModel):
    id: uuid.UUID
    vmid: int
    user_id: uuid.UUID
    user_email: str | None = None
    user_full_name: str | None = None
    permission: str
    created_at: datetime


def _validate_lookup_email(value: str) -> str:
    """只檢查信箱形狀（用來查既有帳號，不驗證可投遞性）。

    刻意不用 EmailStr：LDAP 帳號常是 ``*.local`` 這類 EmailStr 拒絕的網域，
    共享／轉移只要能查到既有帳號，查不到由 service 回「找不到使用者」。
    檢查比照 ``roster_csv.normalize_email`` 與 ``ldap_auth_service._looks_like_email``：
    恰好一個 ``@``、兩邊都不能空、不能有空白、總長不超過 255。
    """
    cleaned = value.strip()
    local, sep, domain = cleaned.partition("@")
    if (
        not sep
        or not local
        or not domain
        or "@" in domain
        or len(cleaned) > 255
        or any(ch.isspace() for ch in cleaned)
    ):
        raise ValueError(t("resource_settings.invalidEmailAddress"))
    return cleaned


class ResourceShareCreate(BaseModel):
    email: str = Field(max_length=255)

    @field_validator("email")
    @classmethod
    def _check_email_shape(cls, value: str) -> str:
        return _validate_lookup_email(value)


class ResourceTransferRequest(BaseModel):
    email: str = Field(max_length=255)
    keep_access: bool = Field(
        default=False, description="轉移後把自己留在共享名單（仍可開關機）"
    )

    @field_validator("email")
    @classmethod
    def _check_email_shape(cls, value: str) -> str:
        return _validate_lookup_email(value)


class ResourceTransferResponse(BaseModel):
    vmid: int
    new_owner_id: uuid.UUID
    new_owner_email: str
    message: str


__all__ = [
    "AuthorizedKeyRemoveRequest",
    "AuthorizedKeyRequest",
    "AuthorizedKeysResponse",
    "BootDevicePublic",
    "BootOptionsPublic",
    "BootOptionsUpdate",
    "CredentialsPublic",
    "IsoImagePublic",
    "PasswordResetRequest",
    "PasswordResetResponse",
    "ResourceShareCreate",
    "ResourceSharePublic",
    "ResourceSpecsPublic",
    "ResourceTransferRequest",
    "ResourceTransferResponse",
    "SshKeyRegenerateResponse",
]
