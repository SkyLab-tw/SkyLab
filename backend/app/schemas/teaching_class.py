"""Request/response schemas for the teacher-facing teaching-class API."""

import uuid
from datetime import date, datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.i18n import t
from app.domain.class_schedule import MAX_SLOTS


def _require_known_timezone(value: str | None) -> str | None:
    """時區必須是 IANA 名稱。

    排程器每一輪都會對每個班級做 ``ZoneInfo(teaching_class.timezone)``；
    存進一個 "Taipei" 或 "UTC+8" 這種值，整輪的到期回收與週期開機視窗
    都會跟著中斷，影響的是所有班級，不只這一班。
    """
    if value is None:
        return value
    try:
        ZoneInfo(value)
    except (KeyError, ValueError, OSError) as exc:
        # ZoneInfoNotFoundError 是 KeyError；空字串、路徑字元是 ValueError；
        # 部分平台對目錄名稱（例如 "America"）會丟 OSError
        raise ValueError(t("availability.invalid_timezone")) from exc
    return value


class ScheduleSlotIn(BaseModel):
    """每週的一個上課時段。

    帶 ``id`` 是修改既有的時段：它各週的主題、教材與 AI 導師檢查都留著，只是
    日期跟著搬。沒帶 ``id`` 是新增的時段。清單裡沒出現的既有時段視為移除。
    """

    id: uuid.UUID | None = None
    weekday: int = Field(ge=0, le=6, description="Monday=0")
    start_time: time
    end_time: time


class ClassCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    term: str = Field(min_length=1, max_length=80)
    location: str | None = Field(default=None, max_length=255)
    start_date: date
    end_date: date
    # 一週上幾次就幾段，各段的時間可以不同
    slots: list[ScheduleSlotIn] = Field(min_length=1, max_length=MAX_SLOTS)
    timezone: str = Field(default="Asia/Taipei", min_length=1, max_length=64)
    boot_lead_minutes: int = Field(default=10, ge=0, le=120)
    shutdown_grace_minutes: int = Field(default=30, ge=0, le=240)

    check_timezone = field_validator("timezone")(_require_known_timezone)


class ClassPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    term: str | None = Field(default=None, min_length=1, max_length=80)
    location: str | None = Field(default=None, max_length=255)
    start_date: date | None = None
    end_date: date | None = None
    # 沒送表示時段不動；有送就是完整的新清單
    slots: list[ScheduleSlotIn] | None = Field(
        default=None, min_length=1, max_length=MAX_SLOTS
    )
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    boot_lead_minutes: int | None = Field(default=None, ge=0, le=120)
    shutdown_grace_minutes: int | None = Field(default=None, ge=0, le=240)

    check_timezone = field_validator("timezone")(_require_known_timezone)


class ClassExtend(BaseModel):
    end_date: date


class ClassArchive(BaseModel):
    """封存／回收班級。

    封存一律回收學生機器（排程器之後也會刪除）。舊版用戶端可能還會帶
    ``reclaim_resources``：``true`` 照常接受，``false`` 直接拒絕，免得呼叫端
    以為機器會保留；要讓學生繼續使用機器請改用「延長」。
    """

    force: bool = False

    @model_validator(mode="before")
    @classmethod
    def _reject_keep_resources(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("reclaim_resources", True) is not True:
            raise ValueError(t("teachingClasses.archiveAlwaysReclaims"))
        return data


class StudentAdd(BaseModel):
    emails: list[str]
    # 找不到帳號的信箱也先加入名單：替它留一個待註冊的學生帳號，機器照常建，
    # 學生之後用同一個信箱完成註冊就接手（見 roster_invite_service）
    invite_unregistered: bool = False


class StudentGroupImport(BaseModel):
    group_id: uuid.UUID


class InstructorMachineIn(BaseModel):
    enabled: bool


class MachineNodeIn(BaseModel):
    node_key: str
    source_type: str = "template"
    source_template_id: uuid.UUID | None = None
    custom_image_ref: str | None = None
    custom_storage: str | None = None
    custom_username: str | None = None
    custom_unprivileged: bool = True
    name: str
    role: str
    resource_type: str
    cpu: int
    memory_mb: int
    disk_gb: int
    network: str | None = None


class CourseSelect(BaseModel):
    course_version_id: uuid.UUID


class WeekFileIn(BaseModel):
    """週次教材只以既有檔案的 id 指定。

    storage_key 是上傳時由伺服器產生的磁碟位置，不能讓 client 指定：
    收下客戶端送來的值，等於任何老師都可以把別的班級的檔案（或任何
    猜得到的儲存路徑）掛進自己的週次，再用學生端的下載端點取回。
    """

    id: uuid.UUID
    target_path: str | None = Field(default=None, max_length=500)


class WeekIn(BaseModel):
    """一個課次的內容。第幾週、哪個時段、哪一天由課表決定，這裡改不了，
    所以只用課次的 id 指定是哪一列。"""

    id: uuid.UUID
    title: str = ""
    # None = 全部機器；否則必須是班級機器節點的 node_key（replace_weeks 檢查）
    target_node_key: str | None = None
    status: Literal["draft", "published", "completed"] = "draft"
    files: list[WeekFileIn] = Field(default_factory=list)

    @field_validator("target_node_key")
    @classmethod
    def _blank_target_is_all_machines(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        return value or None


class ClassResourceUsageItem(BaseModel):
    vmid: int
    status: str
    cpu_usage_pct: float | None = None
    ram_usage_pct: float | None = None
    mem_used_bytes: int | None = None
    mem_total_bytes: int | None = None


class ClassResourceUsageResponse(BaseModel):
    collected_at: datetime
    items: list[ClassResourceUsageItem]


__all__ = [
    "ClassArchive",
    "ClassCreate",
    "ClassExtend",
    "ClassPatch",
    "ClassResourceUsageItem",
    "ClassResourceUsageResponse",
    "CourseSelect",
    "MachineNodeIn",
    "ScheduleSlotIn",
    "StudentAdd",
    "WeekFileIn",
    "WeekIn",
]
