"""規格調整申請 schemas"""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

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

# ===== Request Schemas =====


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

    @model_validator(mode="after")
    def _no_expiry_stands_alone(self) -> "SpecChangeRequestCreate":
        if not self.requested_no_expiry:
            return self
        if self.change_type != SpecChangeType.expiry:
            raise ValueError("只有延期申請（change_type=expiry）可以申請改成無期限")
        if self.requested_expiry_date is not None:
            raise ValueError("改成無期限時不能同時指定到期日")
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
            raise ValueError("審核結果只能是 approved 或 rejected")
        return value


# ===== Response Schemas =====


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
    applied_at: datetime | None
    apply_started_at: datetime | None = None
    apply_error: str | None = None
    apply_status: SpecChangeApplyStatus | None = None
    created_at: datetime


class SpecChangeRequestsPublic(BaseModel):
    """規格調整申請列表"""

    data: list[SpecChangeRequestPublic]
    count: int


class SpecChangeApplyAccepted(BaseModel):
    """套用已排入背景執行（202）"""

    message: str
    task_id: str
    request: SpecChangeRequestPublic
