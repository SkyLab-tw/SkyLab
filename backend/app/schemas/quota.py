"""配額 API schemas。各上限欄位 0 = 無限制（該欄位不執法）。"""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class ResourceQuotaCreate(BaseModel):
    user_id: uuid.UUID
    max_cpu_cores: int = Field(default=8, ge=0, le=256)
    max_memory_mb: int = Field(default=16384, ge=0, le=1048576)
    max_disk_gb: int = Field(default=100, ge=0, le=65536)
    max_instances: int = Field(default=5, ge=0, le=100)


class ResourceQuotaUpdate(BaseModel):
    max_cpu_cores: int | None = Field(default=None, ge=0, le=256)
    max_memory_mb: int | None = Field(default=None, ge=0, le=1048576)
    max_disk_gb: int | None = Field(default=None, ge=0, le=65536)
    max_instances: int | None = Field(default=None, ge=0, le=100)


class ResourceQuotaPublic(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    user_email: str | None = None
    max_cpu_cores: int
    max_memory_mb: int
    max_disk_gb: int
    max_instances: int
    created_at: datetime


class GlobalQuotaPublic(BaseModel):
    """全域預設配額（未設定個人覆寫者套用）。

    ai_* 是 AI API 依角色的每分鐘額度與同時進行數；管理員不受限，不在這裡。
    """

    max_cpu_cores: int
    max_memory_mb: int
    max_disk_gb: int
    max_instances: int
    ai_rpm_student: int
    ai_rpm_teacher: int
    ai_max_in_progress: int
    updated_at: datetime


class GlobalQuotaUpdate(BaseModel):
    """全域預設配額更新（partial；範圍約束與 model 一致）。"""

    max_cpu_cores: int | None = Field(default=None, ge=0, le=256)
    max_memory_mb: int | None = Field(default=None, ge=0, le=1048576)
    max_disk_gb: int | None = Field(default=None, ge=0, le=65536)
    max_instances: int | None = Field(default=None, ge=0, le=100)
    # AI 額度 0 = 無限（與其他配額欄位相同）
    ai_rpm_student: int | None = Field(default=None, ge=0, le=1000)
    ai_rpm_teacher: int | None = Field(default=None, ge=0, le=1000)
    ai_max_in_progress: int | None = Field(default=None, ge=0, le=2147483647)


class AIModelLimitUpdate(BaseModel):
    """一個模型的每人每分鐘次數；null = 不限（不扣點），0 = 對非管理員下線。"""

    model: str = Field(min_length=1, max_length=100, pattern=r"^\S+$")
    user_rpm: int | None = Field(ge=0, le=1000)


class AIModelLimitPublic(BaseModel):
    """設定頁的一列：LiteLLM 的模型清單合併 DB 設定。

    user_rpm 是生效的每人每分鐘次數：沒有設定為預設 20，None = 不限（不扣點），
    0 = 下線；capacity_rpm 是模型容量（不限速模型與不在 LiteLLM 的模型為 None）；
    online = LiteLLM 目前有這個模型。
    """

    model: str
    user_rpm: int | None = None
    capacity_rpm: int | None = None
    online: bool


class EffectiveQuotaPublic(BaseModel):
    max_cpu_cores: int
    max_memory_mb: int
    max_disk_gb: int
    max_instances: int


class QuotaUsagePublic(BaseModel):
    used_cpu_cores: int
    used_memory_mb: int
    used_disk_gb: int
    used_instances: int
    quota: EffectiveQuotaPublic
