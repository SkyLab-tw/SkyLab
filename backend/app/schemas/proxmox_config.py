"""Proxmox 設定相關 schemas"""

import ipaddress
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.core.i18n import t
from app.infrastructure.proxmox import DEFAULT_PROXMOX_POOL_NAME
from app.models.proxmox_config import DEFAULT_CPU_OVERCOMMIT_RATIO


def _normalize_gateway_ip(value: object) -> object:
    """gateway_ip 只能是 IPv4 位址；去空白後為空視為清空（存成 None）。

    這個欄位用在發布目標的黑名單：寫進去的 CIDR 或主機名稱解析不了會被
    靜默略過，保護看起來有、實際上沒作用，所以要在存檔前擋下。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return str(ipaddress.IPv4Address(cleaned))
    except (ipaddress.AddressValueError, ValueError) as e:
        raise ValueError(t("ip.invalid_ip", error=str(e))) from e


class ProxmoxConfigPublic(BaseModel):
    """放置／排程策略（PVE 連線本身見 ProxmoxConnectionPublic）"""

    cpu_overcommit_ratio: float = DEFAULT_CPU_OVERCOMMIT_RATIO
    disk_overcommit_ratio: float = 1.0
    memory_overcommit_ratio: float = 1.0
    placement_reassignment_cost: float = 0.15
    placement_peak_cpu_margin: float = 1.1
    placement_peak_memory_margin: float = 1.05
    placement_loadavg_warn_per_core: float = 0.8
    placement_loadavg_max_per_core: float = 1.5
    placement_loadavg_penalty_weight: float = 0.9
    placement_disk_contention_warn_share: float = 0.7
    placement_disk_contention_high_share: float = 0.9
    placement_disk_penalty_weight: float = 0.75
    placement_cpu_peak_warn_share: float = 0.7
    placement_cpu_peak_high_share: float = 1.2
    placement_memory_peak_warn_share: float = 0.8
    placement_memory_peak_high_share: float = 0.85
    placement_resource_weight_cpu: float = 1.0
    placement_resource_weight_memory: float = 1.0
    placement_resource_weight_disk: float = 1.0
    scheduled_boot_batch_size: int = 5
    scheduled_boot_batch_interval_seconds: int = 10
    scheduled_boot_lead_time_minutes: int = 5
    window_grace_period_minutes: int = 30
    practice_session_hours: int = 3
    practice_warning_minutes: int = 30
    expiry_warning_hours: int = 24
    updated_at: datetime | None = None
    is_configured: bool


class ProxmoxConfigUpdate(BaseModel):
    """更新放置／排程策略。

    PUT / 為**部分更新**：route 以 ``model_dump(exclude_unset=True)`` 判斷
    payload 實際帶了哪些欄位，沒出現的欄位維持 DB 現值。欄位預設值僅在
    「初次建立且未帶該欄位」時生效。
    """

    cpu_overcommit_ratio: float = Field(
        default=DEFAULT_CPU_OVERCOMMIT_RATIO, ge=1.0, le=8.0
    )
    disk_overcommit_ratio: float = Field(default=1.0, ge=1.0, le=5.0)
    # RAM 超賣上限刻意壓低：記憶體一擠就是 OOM，不像 CPU 只是變慢
    memory_overcommit_ratio: float = Field(default=1.0, ge=1.0, le=2.0)
    placement_reassignment_cost: float = Field(default=0.15, ge=0.0, le=5.0)
    placement_peak_cpu_margin: float = Field(default=1.1, ge=1.0, le=2.0)
    placement_peak_memory_margin: float = Field(default=1.05, ge=1.0, le=2.0)
    placement_loadavg_warn_per_core: float = Field(default=0.8, ge=0.0, le=4.0)
    placement_loadavg_max_per_core: float = Field(default=1.5, ge=0.1, le=8.0)
    placement_loadavg_penalty_weight: float = Field(default=0.9, ge=0.0, le=5.0)
    placement_disk_contention_warn_share: float = Field(default=0.7, ge=0.0, le=1.5)
    placement_disk_contention_high_share: float = Field(default=0.9, ge=0.1, le=2.0)
    placement_disk_penalty_weight: float = Field(default=0.75, ge=0.0, le=5.0)
    placement_cpu_peak_warn_share: float = Field(default=0.7, ge=0.0, le=2.0)
    placement_cpu_peak_high_share: float = Field(default=1.2, ge=0.1, le=3.0)
    placement_memory_peak_warn_share: float = Field(default=0.8, ge=0.0, le=2.0)
    placement_memory_peak_high_share: float = Field(default=0.85, ge=0.1, le=3.0)
    placement_resource_weight_cpu: float = Field(default=1.0, ge=0.0, le=10.0)
    placement_resource_weight_memory: float = Field(default=1.0, ge=0.0, le=10.0)
    placement_resource_weight_disk: float = Field(default=1.0, ge=0.0, le=10.0)
    scheduled_boot_batch_size: int = Field(default=5, ge=1, le=100)
    scheduled_boot_batch_interval_seconds: int = Field(default=10, ge=0, le=600)
    scheduled_boot_lead_time_minutes: int = Field(default=5, ge=0, le=120)
    window_grace_period_minutes: int = Field(default=30, ge=0, le=240)
    practice_session_hours: int = Field(default=3, ge=1, le=24)
    practice_warning_minutes: int = Field(default=30, ge=1, le=120)
    expiry_warning_hours: int = Field(default=24, ge=1, le=720)


class ProxmoxConnectionPublic(BaseModel):
    """回傳給前端的 PVE 連線資訊（不含密碼與憑證原文）"""

    id: int
    name: str
    host: str
    port: int
    user: str
    verify_ssl: bool
    api_timeout: int
    pool_name: str
    iso_storage: str
    backup_storage: str | None = None
    task_check_interval: int
    gateway_ip: str | None = None
    default_node: str | None = None
    enabled: bool
    is_default: bool
    has_ca_cert: bool
    node_count: int = 0
    updated_at: datetime | None = None


class ProxmoxConnectionCreate(BaseModel):
    """新增 PVE 連線的請求 schema"""

    name: str = Field(min_length=1, max_length=255)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=8006, ge=1, le=65535)
    user: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1)
    verify_ssl: bool = False
    ca_cert: str | None = None
    api_timeout: int = Field(default=30, ge=1, le=300)
    pool_name: str = Field(default=DEFAULT_PROXMOX_POOL_NAME, max_length=255)
    iso_storage: str = Field(default="local", max_length=255)
    backup_storage: str | None = Field(default=None, max_length=255)
    task_check_interval: int = Field(default=2, ge=1, le=60)
    gateway_ip: str | None = Field(default=None)
    default_node: str | None = Field(default=None, max_length=255)
    enabled: bool = True
    is_default: bool = False

    @field_validator("gateway_ip", mode="before")
    @classmethod
    def _validate_gateway_ip(cls, value: object) -> object:
        return _normalize_gateway_ip(value)


class ProxmoxConnectionUpdateIn(BaseModel):
    """更新 PVE 連線的請求 schema。

    PUT /connections/{id} 為**部分更新**：route 以 ``model_dump(exclude_unset=True)``
    判斷 payload 實際帶了哪些欄位，沒出現的欄位維持 DB 現值。這樣呼叫端
    （例如只想切換 ``enabled``）就不必回送整份連線設定，也不會把沒帶到的欄位
    重設成 schema 預設值。

    既有的空值語義保留：``password`` 帶 None 表示不更新密碼；``ca_cert`` 帶 None
    表示不更新、帶空字串表示清除；``gateway_ip``、``backup_storage`` 等選填欄位帶
    None 或空字串表示清空。
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    user: str | None = Field(default=None, min_length=1, max_length=255)
    # None 表示不更新密碼；空字串不是合法密碼，拒絕而不是存成空值
    password: str | None = Field(default=None, min_length=1)
    verify_ssl: bool | None = None
    ca_cert: str | None = None  # None 表示不更新；空字串表示清除
    api_timeout: int | None = Field(default=None, ge=1, le=300)
    pool_name: str | None = Field(default=None, max_length=255)
    iso_storage: str | None = Field(default=None, max_length=255)
    backup_storage: str | None = Field(default=None, max_length=255)
    task_check_interval: int | None = Field(default=None, ge=1, le=60)
    gateway_ip: str | None = Field(default=None)
    default_node: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None
    is_default: bool | None = None

    @field_validator("gateway_ip", mode="before")
    @classmethod
    def _validate_gateway_ip(cls, value: object) -> object:
        return _normalize_gateway_ip(value)


class ProxmoxConnectionTestResult(BaseModel):
    """連線測試結果"""

    success: bool
    message: str


class ProxmoxNodePublic(BaseModel):
    """回傳給前端的節點資訊"""

    id: int | None = None
    name: str
    host: str
    port: int
    is_primary: bool
    is_online: bool
    last_checked: datetime | None = None
    priority: int = 5
    enabled: bool = True


class ProxmoxNodeUpdate(BaseModel):
    """更新單一節點設定的請求 schema。

    **部分更新**：route 以 ``model_dump(exclude_unset=True)`` 判斷 payload 實際
    帶了哪些欄位，沒出現的欄位維持 DB 現值。只想改優先度或啟用狀態時不必
    回送整份節點資料，也不會把沒帶到的欄位重設成預設值（例如 enabled）。
    位址（host／port）仍只能由同步寫入，送出與現值不同的位址會被 route 擋下。
    """

    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    priority: int | None = Field(default=None, ge=1, le=10)
    enabled: bool | None = None


class ConnectionSyncResult(BaseModel):
    """單一連線同步節點與 Storage 的結果"""

    success: bool
    connection_id: int
    nodes: list[ProxmoxNodePublic]
    storage_count: int
    error: str | None = None
    # 部分失敗的節點（讀不到 Storage）：主同步成功時也帶回，讓管理員知道
    # 哪些節點還沒有 Storage 紀錄，而不是只看到「同步完成」
    warnings: list[str] = []


class ProxmoxStoragePublic(BaseModel):
    """回傳給前端的 Storage 資訊。

    共享 Storage（``is_shared``）是整個叢集共用同一份實體儲存，
    列表中只保留一筆代表記錄，涵蓋的節點列在 ``node_names``。
    """

    id: int
    node_name: str            # 代表記錄所在的節點
    node_names: list[str] = []  # 這筆代表的所有節點（非共享時僅一個）
    connection_id: int | None = None
    connection_name: str | None = None
    storage: str
    storage_type: str | None = None
    total_gb: float
    used_gb: float
    avail_gb: float
    can_vm: bool
    can_lxc: bool
    can_iso: bool
    can_backup: bool
    is_shared: bool
    active: bool
    enabled: bool
    speed_tier: str   # "nvme"|"ssd"|"hdd"|"unknown"
    user_priority: int


class ProxmoxStorageUpdate(BaseModel):
    """更新 Storage 使用者設定的請求 schema。

    **部分更新**：route 以 ``model_dump(exclude_unset=True)`` 判斷 payload 實際
    帶了哪些欄位，沒出現的欄位維持現值。只想改其中一欄時不必回送整份三欄，
    避免用畫面上舊的值把其他管理員剛改好的設定蓋回去。
    """

    enabled: bool | None = None
    speed_tier: str | None = Field(
        default=None, pattern=r"^(nvme|ssd|hdd|unknown)$"
    )
    user_priority: int | None = Field(default=None, ge=1, le=10)


class SyncNowResult(BaseModel):
    """同步節點與 Storage 結果"""

    success: bool
    nodes: list[ProxmoxNodePublic]
    storage_count: int
    error: str | None = None
    # 部分失敗的節點（讀不到 Storage）：主同步成功時也帶回，語意同
    # ConnectionSyncResult.warnings
    warnings: list[str] = []


__all__ = [
    "ConnectionSyncResult",
    "ProxmoxConfigPublic",
    "ProxmoxConfigUpdate",
    "ProxmoxConnectionCreate",
    "ProxmoxConnectionPublic",
    "ProxmoxConnectionTestResult",
    "ProxmoxConnectionUpdateIn",
    "ProxmoxNodePublic",
    "ProxmoxNodeUpdate",
    "ProxmoxStoragePublic",
    "ProxmoxStorageUpdate",
    "SyncNowResult",
]
