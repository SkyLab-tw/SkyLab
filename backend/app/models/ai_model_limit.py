"""AI 模型每人上限（全域系統設定，一個模型一筆）。"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Field, SQLModel

from .base import get_datetime_utc


class AIModelLimit(SQLModel, table=True):
    """每個帳號對某個模型每分鐘能送幾次（換算成扣點，見 quota_policy.ai_call_cost）。

    ``model`` 是公開 alias，一律存小寫；沒有這筆 = 預設 20 次；``user_rpm`` 為 NULL =
    不限（不扣點）；``user_rpm = 0`` = 這個模型對非管理員下線。管理員不受此限制。
    """

    __tablename__ = "ai_model_limits"

    model: str = Field(primary_key=True, max_length=100)
    user_rpm: int | None = Field(default=None, ge=0, le=1000)
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_type=sa.DateTime(timezone=True),
        nullable=False,
    )
    updated_by: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", ondelete="SET NULL"
    )


__all__ = ["AIModelLimit"]
