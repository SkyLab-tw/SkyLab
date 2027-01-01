"""規格調整申請 schemas"""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.i18n import t
from app.models.spec_change_request import SpecChangeRequestStatus, SpecChangeType
from app.schemas.common import require_known_timezone

# 已核准申請的套用進度（由 service 依 applied_at / apply_error /
# apply_started_at 與背景執行器狀態推導，非 DB 欄位）
SpecChangeApplyStatus = Literal[
    "ready",  # 已核准，等申請人按「套用」
    "applying",  # 背景任務進行中（關機 → 改規格 → 開機）
    "applied",  # 規格已寫進 Proxmox
    "failed",  # 最近一次套用失敗，可重試
    "interrupted",  # 標記為套用中但背景任務已不存在（服務重啟），可重試
]

# 一台機器最多掛 16 張（hostpci0..15）
MAX_GPUS_PER_MACHINE = 16

# ===== Request Schemas =====


class GpuSelection(BaseModel):
    """選一張顯卡：PVE resource mapping，vGPU 再帶 mdev 規格。"""

    mapping_id: str = Field(min_length=1, max_length=128)
    mdev_profile: str | None = Field(
        default=None, max_length=64, description="vGPU 的 mdev type；passthrough 不帶"
    )

    @field_validator("mdev_profile", mode="before")
    @classmethod
    def _blank_profile_is_none(cls, value: object) -> object:
        # 既有的 GPUSummary.mdev_profile 用 "" 表示直通卡，選項會原樣帶進來；
        # 一律存成 None，和 PVE 現況比對時才不會被當成有變更
        if isinstance(value, str) and not value.strip():
            return None
        return value


class SpecChangeRequestCreate(BaseModel):
    """建立規格調整申請"""

    vmid: int
    change_type: SpecChangeType
    reason: str = Field(min_length=10, description="調整原因至少10字")
    requested_cpu: int | None = Field(default=None, ge=1, le=32)
    requested_memory: int | None = Field(default=None, ge=512, le=65536)
    requested_disk: int | None = Field(default=None, ge=1, le=1000)
    requested_expiry_date: date | None = Field(
        default=None, description="change_type=expiry：希望延長到的到期日"
    )
    requested_no_expiry: bool = Field(
        default=False, description="change_type=expiry：不延到某一天，改成無期限"
    )
    requested_gpus: list[GpuSelection] | None = Field(
        default=None,
        max_length=MAX_GPUS_PER_MACHINE,
        description="change_type=gpu：調整後要掛的顯卡（空清單＝不要顯卡）",
    )
    timezone: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="申請人瀏覽器的時區：延期申請的日期以他當地那一天計，不帶以 UTC 計",
    )

    check_timezone = field_validator("timezone")(require_known_timezone)

    @model_validator(mode="after")
    def _no_expiry_stands_alone(self) -> "SpecChangeRequestCreate":
        if not self.requested_no_expiry:
            return self
        if self.change_type != SpecChangeType.expiry:
            raise ValueError(t("spec_change.no_expiry_only_expiry"))
        if self.requested_expiry_date is not None:
            raise ValueError(t("spec_change.no_expiry_with_expiry_date"))
        return self

    @model_validator(mode="after")
    def _expiry_stands_alone(self) -> "SpecChangeRequestCreate":
        if self.change_type == SpecChangeType.expiry:
            if (
                self.requested_cpu is not None
                or self.requested_memory is not None
                or self.requested_disk is not None
            ):
                raise ValueError(t("spec_change.expiry_with_spec_fields"))
            return self
        if self.requested_expiry_date is not None or self.requested_no_expiry:
            raise ValueError(t("spec_change.expiry_fields_only_expiry"))
        return self

    @model_validator(mode="after")
    def _gpus_stand_alone(self) -> "SpecChangeRequestCreate":
        if self.change_type != SpecChangeType.gpu:
            if self.requested_gpus is not None:
                raise ValueError(t("spec_change.gpus_only_gpu"))
            return self
        if self.requested_gpus is None:
            raise ValueError(t("spec_change.gpu_list_required"))
        if (
            self.requested_cpu is not None
            or self.requested_memory is not None
            or self.requested_disk is not None
            or self.requested_expiry_date is not None
            or self.requested_no_expiry
        ):
            raise ValueError(t("spec_change.gpu_with_other_fields"))
        return self


class SpecChangeRequestReview(BaseModel):
    """審核規格調整申請：結果只能是核准或駁回。

    ``timezone`` 是核准者瀏覽器的時區：核准延期時，申請的日期以他當地的那一天
    計，核准使用時段迄於當地那天的最後一刻；不帶的舊用戶端以 UTC 計。
    """

    status: SpecChangeRequestStatus
    review_comment: str | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)

    check_timezone = field_validator("timezone")(require_known_timezone)

    @field_validator("status")
    @classmethod
    def _decision_only(
        cls, value: SpecChangeRequestStatus
    ) -> SpecChangeRequestStatus:
        if value not in (
            SpecChangeRequestStatus.approved,
            SpecChangeRequestStatus.rejected,
        ):
            raise ValueError(t("spec_change.decision_only"))
        return value


# ===== Response Schemas =====


class SpecChangeGpuPublic(BaseModel):
    """申請單上的一張顯卡"""

    mapping_id: str
    mdev_profile: str | None = None
    label: str = Field(description="顯示用：型號，有 vGPU 規格時接「 · 規格名稱」")


class SpecChangeRequestPublic(BaseModel):
    """公開的規格調整申請資訊"""

    id: uuid.UUID
    vmid: int
    resource_name: str | None = None
    resource_exists: bool = True
    user_id: uuid.UUID
    user_email: str | None = None
    user_full_name: str | None = None
    change_type: SpecChangeType
    reason: str
    current_cpu: int | None
    current_memory: int | None
    current_disk: int | None
    requested_cpu: int | None
    requested_memory: int | None
    requested_disk: int | None
    current_expiry_date: date | None = None
    requested_expiry_date: date | None = None
    requested_no_expiry: bool = False
    status: SpecChangeRequestStatus
    reviewer_id: uuid.UUID | None
    review_comment: str | None
    reviewed_at: datetime | None
    cancelled_by_id: uuid.UUID | None = None
    cancelled_by_name: str | None = None
    cancelled_at: datetime | None = None
    cancel_comment: str | None = None
    # State eligibility for the current request, including the direct-change
    # admin-only cancellation rule. Other authorization is still enforced by
    # the apply/cancel endpoints; the UI uses these flags to fail closed when
    # a database apply lock is still valid but the local task looks interrupted.
    can_apply: bool | None = None
    can_cancel: bool | None = None
    applied_at: datetime | None
    apply_started_at: datetime | None = None
    apply_error: str | None = None
    apply_status: SpecChangeApplyStatus | None = None
    created_at: datetime
    # 顯卡調整（change_type=gpu）
    current_gpus: list[SpecChangeGpuPublic] = Field(default_factory=list)
    requested_gpus: list[SpecChangeGpuPublic] = Field(default_factory=list)
    current_node: str | None = None
    target_node: str | None = None
    direct: bool = False
    reviewer_name: str | None = None


class SpecChangeRequestsPublic(BaseModel):
    """規格調整申請列表"""

    data: list[SpecChangeRequestPublic]
    count: int


class SpecChangeApplyAccepted(BaseModel):
    """套用已排入背景執行（202）"""

    message: str
    task_id: str
    request: SpecChangeRequestPublic
