"""全域預設資源配額（單列 singleton）。"""

from datetime import datetime

from sqlmodel import Column, DateTime, Field, SQLModel

from .base import get_datetime_utc


class QuotaConfig(SQLModel, table=True):
    """全域預設配額（單列 singleton，id 固定為 1）

    沒有個人覆寫（ResourceQuota）的使用者套用此值。欄位刻意與 ResourceQuota
    同名，讓 quota_policy.resolve_effective_quota 兩種來源共用同一套解析。
    各上限欄位 0 = 無限制（不執法）。

    ai_* 是 AI API 的帳號額度（依角色的每分鐘次數、同時進行數）；沒有「無限」，
    管理員一律豁免，不存在這裡。
    """

    __tablename__ = "quota_config"

    id: int = Field(default=1, primary_key=True)
    max_cpu_cores: int = Field(default=8, ge=0, le=256)
    max_memory_mb: int = Field(default=16384, ge=0, le=1048576)
    max_disk_gb: int = Field(default=100, ge=0, le=65536)
    max_instances: int = Field(default=5, ge=0, le=100)
    ai_rpm_student: int = Field(
        default=20, ge=1, le=1000, sa_column_kwargs={"server_default": "20"}
    )
    ai_rpm_teacher: int = Field(
        default=50, ge=1, le=1000, sa_column_kwargs={"server_default": "50"}
    )
    ai_max_in_progress: int = Field(
        default=3, ge=1, le=50, sa_column_kwargs={"server_default": "3"}
    )
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False, onupdate=get_datetime_utc),
    )


__all__ = ["QuotaConfig"]
