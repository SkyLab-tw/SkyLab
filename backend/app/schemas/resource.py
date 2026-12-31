"""資源與 Proxmox 相關 schemas"""

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.i18n import t
from app.domain.username_policy import LinuxUsername
from app.schemas.common import require_known_timezone
from app.utils.hostname import UnicodeHostname, validate_unicode_hostname


def validate_hostname_translated(value: object) -> object:
    """``UnicodeHostname`` 的 ``mode="before"`` 驗證：先用翻譯訊息擋下不合法的主機名稱。

    ``UnicodeHostname`` 底層的英文訊息會原樣成為 422 訊息；這裡先驗一次並轉成
    三語訊息，合法的值照常交給後面的 ``AfterValidator`` 再驗一次（結果相同）。
    """
    if not isinstance(value, str):
        return value
    try:
        validate_unicode_hostname(value)
    except ValueError as exc:
        raise ValueError(t("clone.invalidHostname")) from exc
    return value

ResourceStatus = Literal[
    "scheduled",
    "provisioning",
    # PVE 已回報 running，但開機 task（qmstart 等）還在跑、主控台尚不可用
    "starting",
    "running",
    "stopped",
    "paused",
    "deleting",
    "failed",
    "deleted",
    "unknown",
]


# ===== Proxmox Info Schemas =====


class TerminalInfoSchema(BaseModel):
    """LXC Terminal 連線資訊"""

    vmid: int
    ws_url: str
    ticket: str | None = None
    message: str


class VNCInfoSchema(BaseModel):
    """VNC 連線資訊"""

    vmid: int
    ws_url: str
    ticket: str | None = None
    port: str | None = None
    message: str


class TemplateSchema(BaseModel):
    """LXC OS template 資訊"""

    volid: str
    format: str
    size: int
    # 看得到此模板的節點（跨連線彙總）；申請只能落在這些節點上
    nodes: list[str] = []


class VMTemplateSchema(BaseModel):
    """VM template 資訊"""

    vmid: int
    name: str
    node: str
    ostype: str | None = None
    # Windows 範本帳號由 cloudbase-init 設定檔固定，前端不顯示帳號欄位
    is_windows: bool = False
    # 範本自身的規格：前端以此帶入預設值；磁碟為克隆下限（不可縮小）
    cores: int | None = None
    memory_mb: int | None = None
    disk_gb: int | None = None


# ===== Resource Request Schemas =====

# 規格上下界的唯一來源：課程環境節點（EnvironmentNodeIn）、VMRequestCreate
# 與背景建機用的 LXC/VMCreateRequest 都要收得一樣寬，否則已核准的班級機器
# 會在背景任務裡才被內部 schema 擋下（ValidationError）。
SPEC_CORES_MIN = 1
SPEC_CORES_MAX = 64
SPEC_MEMORY_MIN_MB = 128
SPEC_MEMORY_MAX_MB = 131072
SPEC_DISK_MIN_GB = 1
SPEC_DISK_MAX_GB = 2000


class LXCCreateRequest(BaseModel):
    """建立 LXC 容器"""

    hostname: UnicodeHostname = Field(..., min_length=1, max_length=63)

    @field_validator("hostname", mode="before")
    @classmethod
    def _validate_hostname(cls, value: object) -> object:
        return validate_hostname_translated(value)
    ostemplate: str
    cores: int = Field(1, ge=SPEC_CORES_MIN, le=SPEC_CORES_MAX)
    memory: int = Field(512, ge=SPEC_MEMORY_MIN_MB, le=SPEC_MEMORY_MAX_MB)
    rootfs_size: int = Field(8, ge=SPEC_DISK_MIN_GB, le=SPEC_DISK_MAX_GB)
    password: str = Field(..., min_length=6)
    storage: str = "local-lvm"
    environment_type: str
    os_info: str | None = None
    expiry_date: date | None = None
    start: bool = True
    unprivileged: bool = True


class VMCreateRequest(BaseModel):
    """建立 VM（cloud-init template）"""

    hostname: UnicodeHostname = Field(..., min_length=1, max_length=63)

    @field_validator("hostname", mode="before")
    @classmethod
    def _validate_hostname(cls, value: object) -> object:
        return validate_hostname_translated(value)
    template_id: int
    username: LinuxUsername = Field(..., min_length=1, max_length=32)
    password: str = Field(..., min_length=6)
    cores: int = Field(2, ge=SPEC_CORES_MIN, le=SPEC_CORES_MAX)
    memory: int = Field(2048, ge=SPEC_MEMORY_MIN_MB, le=SPEC_MEMORY_MAX_MB)
    # 小於範本磁碟時 provisioning 不會縮小（_resize_clone_disk_if_needed 會略過）
    disk_size: int = Field(20, ge=SPEC_DISK_MIN_GB, le=SPEC_DISK_MAX_GB)
    storage: str = "local-lvm"
    environment_type: str
    os_info: str | None = None
    expiry_date: date | None = None
    start: bool = True


# ===== Resource Response Schemas =====


class LXCCreateResponse(BaseModel):
    """provisioning_service.create_lxc 的同步內部結果（非 API 回應）。

    建立完成才回傳，vmid 與 upid 都已填入。
    """

    vmid: int | None = None
    upid: str | None = None
    message: str


class VMCreateResponse(LXCCreateResponse):
    """provisioning_service.create_vm 的同步內部結果（欄位同 LXCCreateResponse）。"""


class ResourcePublic(BaseModel):
    """公開的資源資訊（合併 Proxmox + DB）"""

    vmid: int | None
    request_id: uuid.UUID | None = None
    teaching_class_id: uuid.UUID | None = None
    allocation_scope: Literal["personal", "teaching_class"] = "personal"
    control_policy: Literal["owner", "class_member"] = "owner"
    name: str
    status: ResourceStatus
    node: str
    type: str
    is_placeholder: bool = False
    can_control: bool = True
    can_delete: bool = True
    can_request_spec_change: bool = True
    can_extend: bool = True
    environment_type: str | None = None
    os_info: str | None = None
    guest_os: dict[str, Any] | None = Field(
        default=None,
        description=(
            "結構化 Guest OS 身份（os_detection 契約：family/id/version/"
            "pretty_name/source/confidence/detected_at）"
        ),
    )
    expiry_date: date | None = None
    created_at: datetime | None = Field(
        default=None,
        description="機器建立時間（佔位列是申請時間）；我的資源清單依此新到舊排",
    )
    ip_address: str | None = None
    ssh_public_key: str | None = None
    has_login_password: bool = False
    cpu: float | None = None
    maxcpu: int | None = None
    mem: int | None = None
    maxmem: int | None = None
    uptime: int | None = None
    auto_stop_at: datetime | None = None
    auto_stop_reason: str | None = None
    idle_since: datetime | None = None
    scheduled_deletion_at: datetime | None = None
    mining_exempt: bool = False
    access_role: Literal[
        "owner", "shared", "class_member", "class_teacher", "admin"
    ] = Field(default="owner", description="目前使用者對這台機器的關係")
    can_manage: bool = Field(
        default=True, description="能否做擁有者層級的設定（憑證、快照、對外服務…）"
    )
    owner_email: str | None = Field(
        default=None, description="共享給我的機器：擁有者信箱"
    )
    # ── 機器來源標示（UI 徽章用）──
    machine_kind: Literal[
        "personal", "shared", "teaching_class", "quick_practice", "course"
    ] = Field(
        default="personal",
        description="個人申請／共享給我／班級機器／快速練習／課程實驗",
    )
    # ── 不能開機的原因（班級非 active、到期、時段尚未開始／已結束）；可以開機為 None ──
    start_blocked_reason: Literal[
        "class_inactive", "expired", "window_not_started", "window_ended"
    ] | None = Field(
        default=None,
        description="目前不能開機的原因：班級非 active／已到期／時段尚未開始／時段已結束；可以開機為 None",
    )
    window_start_at: datetime | None = Field(default=None, description="核准使用時段起")
    window_end_at: datetime | None = Field(default=None, description="核准使用時段迄")
    class_relation: Literal["student", "teacher"] | None = Field(
        default=None,
        description="班級機：我是這班的學生（機器分給我）或這班的老師（機器是學生的）",
    )
    owner_name: str | None = Field(
        default=None, description="機器不是自己的時：擁有者姓名（沒有姓名用信箱）"
    )
    teaching_class_name: str | None = Field(
        default=None, description="班級機所屬班級名稱"
    )
    course_environment_name: str | None = Field(
        default=None,
        description="班級機、快速練習機依據的課程環境名稱（學生首頁機器卡的標題）",
    )
    public_urls: list[str] = Field(
        default_factory=list,
        description="這台機器的對外網址（反向代理規則組出的 URL），可能有多個",
    )


# 資料表 ck_resources_auto_stop_reason 允許的四種原因；governance 會寫入
# ttl_expired／idle，session-status 必須原樣接受，否則建構時會拋 ValidationError
AutoStopReason = Literal["ttl_expired", "idle", "window_grace", "practice_quota"]


class SessionStatusResponse(BaseModel):
    """Live status of a VM's auto-stop / expiry warnings, polled by the
    student UI. ``warn_reason`` distinguishes the two cases so the dialog can
    show appropriate copy and actions.
    """

    vmid: int
    # 學生在清單上看得到的機器名稱與類型；沒有 PVE 資訊時為 None，
    # 前端退回只用 VMID 顯示。名稱一律取自既有的 PVE 清單／查詢結果。
    name: str | None = None
    resource_type: Literal["qemu", "lxc"] | None = None
    running: bool
    auto_stop_at: datetime | None = None
    auto_stop_reason: AutoStopReason | None = None
    minutes_until_stop: int | None = None
    expiry_at: datetime | None = None
    hours_until_expiry: int | None = None
    should_warn: bool = False
    warn_reason: Literal["auto_stop", "expiry"] | None = None
    can_extend: bool = False


class ExtendSessionResponse(BaseModel):
    """Returned after a successful session extension."""

    vmid: int
    auto_stop_at: datetime
    extended_minutes: int


class SSHKeyResponse(BaseModel):
    """SSH 金鑰與登入密碼回應"""

    vmid: int
    # 登入帳號：VM 是 cloud-init 設定的使用者，容器是 root；
    # None 代表由範本／映像決定（Windows 範本、沿用範本帳密的機器）
    login_username: str | None = None
    ssh_public_key: str | None = None
    ssh_private_key: str | None = None
    # 只有系統代發的密碼會回傳；使用者自訂的密碼平台沒有可還原的副本
    login_password: str | None = None
    # 沒有 login_password 時的原因，讓前端如實說明而不是一律顯示「未記錄」
    login_password_custom: bool = False  # 使用者自訂，平台不保存，忘記只能重設
    login_password_pending: bool = False  # 下次開機後才會寫進機器
    uses_template_credentials: bool = False  # 範本的密碼平台設不了，沿用範本內的密碼


# ===== Monitoring Schemas =====


class CurrentStatsResponse(BaseModel):
    """資源即時狀態"""

    cpu: float | None = Field(None, description="CPU usage (0-1)")
    maxcpu: int | None = Field(None, description="CPU cores")
    mem: int | None = Field(None, description="Memory usage (bytes)")
    maxmem: int | None = Field(None, description="Max memory (bytes)")
    disk: int | None = Field(None, description="Disk usage (bytes)")
    maxdisk: int | None = Field(None, description="Max disk (bytes)")
    netin: int | None = Field(None, description="Network in (bytes)")
    netout: int | None = Field(None, description="Network out (bytes)")
    uptime: int | None = Field(None, description="Uptime (seconds)")
    status: str = Field(..., description="Status")


class RRDDataPoint(BaseModel):
    """RRD 數據點"""

    time: int = Field(..., description="Timestamp")
    cpu: float | None = None
    # RRD 以 AVERAGE 彙整時，核心數在取樣區間內改變的那一點是加權平均（小數）
    maxcpu: float | None = None
    mem: float | None = None
    maxmem: float | None = None
    disk: float | None = None
    maxdisk: float | None = None
    netin: float | None = None
    netout: float | None = None


class RRDDataResponse(BaseModel):
    """RRD 歷史數據"""

    timeframe: str = Field(..., description="Time range")
    data: list[RRDDataPoint] = Field(..., description="Data points")


# ===== Snapshot Schemas =====


class SnapshotInfo(BaseModel):
    """快照資訊"""

    name: str = Field(..., description="Snapshot name")
    description: str | None = Field(None, description="Snapshot description")
    snaptime: int | None = Field(None, description="Creation timestamp")
    vmstate: int | None = Field(None, description="Includes VM state (0/1)")


class SnapshotCreateRequest(BaseModel):
    """建立快照"""

    snapname: str = Field(..., min_length=1, max_length=40, description="Snapshot name")
    description: str | None = Field(
        None, max_length=255, description="Snapshot description"
    )
    vmstate: bool = Field(False, description="Include RAM state (VM only)")


class SnapshotResponse(BaseModel):
    """快照操作回應"""

    message: str
    task_id: str | None = None
    trash_id: str | None = Field(
        default=None,
        description="刪除備份時：這份備份在資源回收桶的項目 id（前端「復原」用）",
    )
    warning: str | None = Field(
        default=None,
        description="快照回滾成功、但顯卡沒有恢復成最近一次已套用的顯卡調整時的說明",
    )


class SnapshotCapability(BaseModel):
    """這台機器當下能否使用快照（含一鍵重置、初始快照）"""

    available: bool = Field(..., description="Whether snapshots can be used now")
    reason: Literal["unsupported", "unknown"] | None = Field(
        None,
        description=(
            "Why snapshots are unavailable: 'unsupported' = PVE reports the "
            "machine's disks/storage cannot snapshot; 'unknown' = the check "
            "itself failed"
        ),
    )


# ===== Backup Schemas =====


class BackupCapability(BaseModel):
    """這台機器能否使用備份（快照不能用時的還原點替代方案）"""

    available: bool = Field(..., description="Whether backups can be used now")
    reason: Literal["not_configured", "storage_unavailable", "unknown"] | None = Field(
        None,
        description=(
            "Why backups are unavailable: 'not_configured' = the cluster has no "
            "backup storage set; 'storage_unavailable' = the storage is offline "
            "or cannot hold backups; 'unknown' = the check itself failed"
        ),
    )
    requires_shutdown: bool = Field(
        False, description="The guest is stopped while it is being backed up"
    )
    max_count: int | None = Field(
        None, description="Backup limit for this user; null = unlimited (admin)"
    )


class BackupInfo(BaseModel):
    """一份由 SkyLab 建立的備份"""

    volid: str = Field(..., description="PVE volume id of the backup")
    created_at: int | None = Field(None, description="Creation timestamp")
    size: int | None = Field(None, description="Size in bytes")
    description: str | None = Field(None, description="User description")


class BackupCreateRequest(BaseModel):
    """建立備份"""

    description: str | None = Field(
        None, max_length=120, description="Optional description"
    )


class BackupRestoreRequest(BaseModel):
    """以備份還原"""

    volid: str = Field(..., min_length=1, max_length=500, description="Backup volume id")


# ===== Admin Spec Update Schema =====


class DirectSpecUpdateRequest(BaseModel):
    """管理員直接調整規格"""

    cores: int | None = Field(None, ge=1, le=32, description="CPU cores")
    memory: int | None = Field(None, ge=512, le=65536, description="Memory (MB)")
    disk_size: str | None = Field(
        None,
        pattern=r"^\+\d+G$",
        description="Deprecated relative increment; rejected. Use requested_disk for an absolute target",
    )
    requested_disk: int | None = Field(
        None,
        ge=1,
        le=1000,
        description="Absolute target disk size in GB; the backend calculates the increment",
    )

    @model_validator(mode="after")
    def at_least_one_field(self):
        if self.disk_size is not None:
            raise ValueError(t("resource.direct_spec_disk_size_deprecated"))
        if self.cores is None and self.memory is None and self.requested_disk is None:
            raise ValueError(t("resource.direct_spec_requires_field"))
        return self


# ===== Admin Expiry Update Schema =====


class DirectExpiryUpdateRequest(BaseModel):
    """管理員直接調整到期日。

    ``expiry_date`` 一定要帶：給日期就定在那天，明確送 null 才是改成無期限
    （漏帶欄位不該被當成無期限）。``timezone`` 是管理員瀏覽器的時區：選的日期是
    他當地的那一天，核准使用時段就迄於當地那天的最後一刻；不帶的舊用戶端以 UTC 計。
    """

    expiry_date: date | None = Field(description="新的到期日；null 代表無期限")
    timezone: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="管理員所在的 IANA 時區；不帶以 UTC 計",
    )

    check_timezone = field_validator("timezone")(require_known_timezone)


class ResourceExpiryPublic(BaseModel):
    """調整後的到期日（null＝無期限）"""

    vmid: int
    expiry_date: date | None = None


# ===== Batch Operation Schemas =====


class BatchActionRequest(BaseModel):
    """批次操作請求"""

    vmids: list[int] = Field(
        ..., min_length=1, max_length=100, description="VM IDs to operate on"
    )
    action: str = Field(
        ...,
        description="Action: start, stop, shutdown, reboot, reset, delete",
    )

    @model_validator(mode="after")
    def validate_action(self):
        valid = {"start", "stop", "shutdown", "reboot", "reset", "delete"}
        if self.action not in valid:
            raise ValueError(
                t(
                    "resource.batch_invalid_action",
                    action=self.action,
                    valid=", ".join(sorted(valid)),
                )
            )
        return self


class BatchActionResultItem(BaseModel):
    """單一 VM 的批次操作結果"""

    vmid: int
    success: bool
    message: str
    trashed: bool = Field(
        default=False,
        description="批次刪除時：這台移到了資源回收桶（可以還原）；false 是直接刪除的",
    )


class BatchActionResponse(BaseModel):
    """批次操作回應"""

    total: int
    succeeded: int
    failed: int
    results: list[BatchActionResultItem]


# ===== Teaching Experience (Module E) Schemas =====


class ResetAcceptedResponse(BaseModel):
    """一鍵重置接受回應（背景任務）"""

    message: str
    task_id: str
