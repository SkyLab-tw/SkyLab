"""VM request schemas."""

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.core.i18n import t
from app.domain.username_policy import LinuxUsername
from app.models.user import UserRole
from app.models.vm_request import VMProvisioningStatus, VMRequestStatus
from app.schemas.resource import (
    SPEC_CORES_MAX,
    SPEC_CORES_MIN,
    SPEC_DISK_MAX_GB,
    SPEC_DISK_MIN_GB,
    SPEC_MEMORY_MAX_MB,
    SPEC_MEMORY_MIN_MB,
    validate_hostname_translated,
)
from app.schemas.resource_settings import reject_control_characters
from app.utils.hostname import UnicodeHostname

# 到期日最多可往後多久：與申請時段長度上限同一數字（見
# vm_request_availability_service.MAX_REQUEST_WINDOW_DAYS）。超過這個範圍的
# 日期加寬限期會溢出 datetime 上限，讓 TTL 排程每一輪都在同一台中斷。
MAX_EXPIRY_DAYS = 3650


class VMRequestCreate(BaseModel):
    reason: str = Field(min_length=10)
    resource_type: str
    hostname: UnicodeHostname = Field(min_length=1, max_length=63)
    # 上下界對齊 EnvironmentNodeIn：課程模板與快速練習共用這個 schema，
    # 收得比模板嚴會讓既有課程環境在開課時被自己的 schema 擋下。
    cores: int = Field(default=2, ge=SPEC_CORES_MIN, le=SPEC_CORES_MAX)
    memory: int = Field(
        default=2048, ge=SPEC_MEMORY_MIN_MB, le=SPEC_MEMORY_MAX_MB, description="MB"
    )
    # 留空由系統產生（見 vm_request_service）；Course Lab 明確傳 None 表示
    # 不另發密碼、沿用範本內烘焙的憑證
    password: str | None = Field(default=None, min_length=8, max_length=128)
    storage: str = "local-lvm"

    @field_validator("hostname", mode="before")
    @classmethod
    def _validate_hostname(cls, value: object) -> object:
        return validate_hostname_translated(value)

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str | None) -> str | None:
        return reject_control_characters(value)
    environment_type: str = "Custom"
    os_info: str | None = None
    expiry_date: date | None = None
    mode: Literal["quick_template", "immediate", "scheduled"] = "scheduled"
    start_at: datetime | None = None
    end_at: datetime | None = None

    @field_validator("expiry_date")
    @classmethod
    def _check_expiry_date(cls, value: date | None) -> date | None:
        if value is None:
            return value
        today = datetime.now(timezone.utc).date()
        if value <= today:
            raise ValueError(t("vm_request.expiry_must_be_future"))
        if value > today + timedelta(days=MAX_EXPIRY_DAYS):
            raise ValueError(t("vm_request.expiry_too_far", days=MAX_EXPIRY_DAYS))
        return value

    ostemplate: str | None = Field(default=None, max_length=512)
    rootfs_size: int | None = Field(
        default=None, ge=SPEC_DISK_MIN_GB, le=SPEC_DISK_MAX_GB
    )

    template_id: int | None = Field(default=None, ge=1)
    disk_size: int | None = Field(default=None, ge=SPEC_DISK_MIN_GB, le=SPEC_DISK_MAX_GB)
    # 只有 Linux 範本會寫進 cloud-init ciuser；Windows 範本不送（cloudbase-init 固定帳號）
    username: LinuxUsername | None = None
    gpu_mapping_id: str | None = Field(default=None, max_length=128)
    # vGPU 規格（mdev type，如 'nvidia-1436'）；僅對 has_mdev 的 GPU 有意義
    gpu_mdev_profile: str | None = Field(default=None, max_length=64)

    # manual = 使用者自選 resource_type；auto = 前端依 advise API 帶入，
    # 後端建立時重跑規則引擎記錄判斷理由。
    requested_mode: Literal["manual", "auto"] = "manual"


class WorkloadAdviseRequest(BaseModel):
    """VM vs LXC 自動判斷輸入（申請表單欄位子集）。"""

    environment_type: str | None = None
    os_info: str | None = None
    reason: str | None = None
    cores: int | None = None
    memory: int | None = None
    gpu_mapping_id: str | None = None


class WorkloadAdviceResponse(BaseModel):
    resource_type: Literal["vm", "lxc"]
    confidence: Literal["high", "medium", "low"]
    reasons: list[str]


class VMRequestReview(BaseModel):
    status: Literal["approved", "rejected"]
    review_comment: str | None = None


class VMRequestPublic(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    user_email: str | None = None
    user_full_name: str | None = None
    reason: str
    resource_type: str
    request_kind: str = "research"
    hostname: str
    cores: int
    memory: int
    storage: str
    environment_type: str
    os_info: str | None = None
    expiry_date: date | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None

    ostemplate: str | None = None
    rootfs_size: int | None = None

    template_id: int | None = None
    disk_size: int | None = None
    username: str | None = None
    gpu_mapping_id: str | None = None
    gpu_mdev_profile: str | None = None

    requested_mode: str = "manual"
    auto_decision_reason: str | None = None

    status: VMRequestStatus
    reviewer_id: uuid.UUID | None = None
    review_comment: str | None = None
    reviewed_at: datetime | None = None
    vmid: int | None = None
    assigned_node: str | None = None
    desired_node: str | None = None
    actual_node: str | None = None
    placement_strategy_used: str | None = None
    provisioning_status: VMProvisioningStatus = VMProvisioningStatus.idle
    provisioning_error: str | None = None
    resource_warning: str | None = None
    created_at: datetime


class VMRequestsPublic(BaseModel):
    data: list[VMRequestPublic]
    count: int


class VMRequestReviewRuntimeResource(BaseModel):
    vmid: int
    name: str
    node: str
    resource_type: str
    status: str
    linked_request_id: uuid.UUID | None = None
    linked_hostname: str | None = None
    linked_actual_node: str | None = None
    linked_desired_node: str | None = None


class VMRequestReviewOverlapItem(BaseModel):
    request_id: uuid.UUID
    hostname: str
    resource_type: str
    start_at: datetime | None = None
    end_at: datetime | None = None
    vmid: int | None = None
    status: VMRequestStatus
    assigned_node: str | None = None
    desired_node: str | None = None
    actual_node: str | None = None
    projected_node: str | None = None
    projected_strategy: str | None = None
    provisioning_status: VMProvisioningStatus = VMProvisioningStatus.idle
    is_current_request: bool = False
    is_running_now: bool = False
    is_provisioned: bool = False


class VMRequestReviewNodeScore(BaseModel):
    node: str
    balance_score: float = 0.0
    cpu_share: float = 0.0
    memory_share: float = 0.0
    disk_share: float = 0.0
    peak_penalty: float = 0.0
    loadavg_penalty: float = 0.0
    storage_penalty: float = 0.0
    reassignment_cost: float = 0.0
    priority: int = 5
    is_selected: bool = False
    reason: str | None = None


class VMRequestReviewProjectedNode(BaseModel):
    node: str
    request_count: int = Field(default=0, ge=0)
    includes_current_request: bool = False
    hostnames: list[str] = Field(default_factory=list)


class VMRequestReviewContext(BaseModel):
    request: VMRequestPublic
    window_start: datetime
    window_end: datetime
    window_active_now: bool = False
    feasible: bool = False
    placement_strategy: str | None = None
    projected_node: str | None = None
    summary: str
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    resource_warnings: list[str] = Field(default_factory=list)
    cluster_nodes: list[str] = Field(default_factory=list)
    current_running_resources: list[VMRequestReviewRuntimeResource] = Field(
        default_factory=list
    )
    overlapping_approved_requests: list[VMRequestReviewOverlapItem] = Field(
        default_factory=list
    )
    projected_nodes: list[VMRequestReviewProjectedNode] = Field(default_factory=list)
    node_scores: list[VMRequestReviewNodeScore] = Field(default_factory=list)


class VMRequestAvailabilityRequest(BaseModel):
    resource_type: Literal["lxc", "vm"] = "lxc"
    cores: int = Field(default=2, ge=1, le=256)
    memory: int = Field(default=2048, ge=128, le=1048576, description="MB")
    disk_size: int | None = Field(default=None, ge=1, le=65536)
    rootfs_size: int | None = Field(default=None, ge=1, le=65536)
    instance_count: int = Field(default=1, ge=1, le=100)
    gpu_required: int = Field(default=0, ge=0, le=16)
    gpu_mapping_id: str | None = Field(default=None, max_length=128)
    # vGPU 規格（mdev type）；驗證規則與 VMRequestCreate 的同名欄位相同
    gpu_mdev_profile: str | None = Field(default=None, max_length=64)
    # 模板節點約束：LXC 帶 vztmpl volid、VM 帶範本 VMID，
    # 讓可用性行事曆只推薦拿得到模板的節點
    ostemplate: str | None = Field(default=None, max_length=512)
    template_id: int | None = Field(default=None, ge=1)
    days: int = Field(default=7, ge=1, le=90)
    timezone: str = Field(default="Asia/Taipei", min_length=1, max_length=64)
    policy_role: UserRole | None = None
    detail: bool = Field(
        default=True,
        description="When false, return lightweight calendar data without per-node snapshots.",
    )


class VMRequestWindowAvailabilityRequest(BaseModel):
    resource_type: Literal["lxc", "vm"] = "lxc"
    cores: int = Field(default=2, ge=1, le=256)
    memory: int = Field(default=2048, ge=128, le=1048576, description="MB")
    disk_size: int | None = Field(default=None, ge=1, le=65536)
    rootfs_size: int | None = Field(default=None, ge=1, le=65536)
    gpu_required: int = Field(default=0, ge=0, le=16)
    gpu_mapping_id: str | None = Field(default=None, max_length=128)
    # vGPU 規格（mdev type）；驗證規則與 VMRequestCreate 的同名欄位相同
    gpu_mdev_profile: str | None = Field(default=None, max_length=64)
    ostemplate: str | None = Field(default=None, max_length=512)
    template_id: int | None = Field(default=None, ge=1)
    start_at: datetime
    # 不帶＝沒有結束時間（無期限）：從開始時間起一直佔著容量
    end_at: datetime | None = None
    mode: Literal["quick_template", "research", "scheduled"] = "research"


class VMRequestWindowAvailabilityResponse(BaseModel):
    status: Literal["available", "limited", "unavailable"]
    feasible: bool
    start_at: datetime
    end_at: datetime | None = None
    # 無期限的時段沒有長度：end_at 為空、時數與天數都是 0
    open_ended: bool = False
    duration_hours: int = Field(ge=0)
    duration_days: float = Field(ge=0)
    summary: str
    reason: str
    selected_node: str | None = None
    placement_strategy: str | None = None
    checked_checkpoint_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)


class VMRequestAvailabilitySlot(BaseModel):
    start_at: datetime
    end_at: datetime
    date: date
    hour: int = Field(ge=0, le=23)
    within_policy: bool
    feasible: bool
    status: Literal["available", "limited", "unavailable", "policy_blocked"]
    label: str
    summary: str
    reasons: list[str] = Field(default_factory=list)
    recommended_nodes: list[str] = Field(default_factory=list)
    target_node: str | None = None
    placement_strategy: str | None = None
    node_snapshots: list["VMRequestAvailabilityNodeSnapshot"] = Field(default_factory=list)


class VMRequestAvailabilityStackItem(BaseModel):
    name: str
    count: int = Field(default=0, ge=0)
    pending: bool = False


class VMRequestAvailabilityNodeSnapshot(BaseModel):
    node: str
    status: str
    candidate: bool
    priority: int = Field(default=5, ge=1, le=10)
    is_target: bool = False
    placement_count: int = Field(default=0, ge=0)
    running_resources: int = Field(default=0, ge=0)
    projected_running_resources: int = Field(default=0, ge=0)
    dominant_share: float = Field(default=0.0, ge=0.0)
    average_share: float = Field(default=0.0, ge=0.0)
    cpu_share: float = Field(default=0.0, ge=0.0)
    memory_share: float = Field(default=0.0, ge=0.0)
    disk_share: float = Field(default=0.0, ge=0.0)
    remaining_cpu_cores: float = Field(default=0.0, ge=0.0)
    remaining_memory_gb: float = Field(default=0.0, ge=0.0)
    remaining_disk_gb: float = Field(default=0.0, ge=0.0)
    vm_stack: list[VMRequestAvailabilityStackItem] = Field(default_factory=list)


class VMRequestAvailabilityDay(BaseModel):
    date: date
    available_hours: list[int] = Field(default_factory=list)
    limited_hours: list[int] = Field(default_factory=list)
    blocked_hours: list[int] = Field(default_factory=list)
    unavailable_hours: list[int] = Field(default_factory=list)
    best_hours: list[int] = Field(default_factory=list)
    slots: list[VMRequestAvailabilitySlot] = Field(default_factory=list)


class VMRequestAvailabilitySummary(BaseModel):
    timezone: str
    role: str
    role_label: str
    policy_window: str
    checked_days: int = Field(ge=1, le=90)
    feasible_slot_count: int = Field(default=0, ge=0)
    recommended_slot_count: int = Field(default=0, ge=0)
    current_status: str


class VMRequestAvailabilityResponse(BaseModel):
    summary: VMRequestAvailabilitySummary
    recommended_slots: list[VMRequestAvailabilitySlot] = Field(default_factory=list)
    days: list[VMRequestAvailabilityDay] = Field(default_factory=list)


VMRequestAvailabilitySlot.model_rebuild()
