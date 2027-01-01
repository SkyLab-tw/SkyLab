"""使用者回饋 schemas"""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models.user_feedback import (
    USER_FEEDBACK_CONTENT_MAX_LENGTH,
    USER_FEEDBACK_CONTENT_MIN_LENGTH,
    UserFeedbackCategory,
    UserFeedbackStatus,
)

# ===== Request Schemas =====


class UserFeedbackCreate(BaseModel):
    """送出回饋（任何登入者）的文字欄位；附圖另外以 multipart 的檔案欄位送"""

    category: UserFeedbackCategory
    content: str = Field(
        min_length=USER_FEEDBACK_CONTENT_MIN_LENGTH,
        max_length=USER_FEEDBACK_CONTENT_MAX_LENGTH,
        description="回饋內容",
    )
    app_version: str | None = Field(default=None, max_length=64)

    @field_validator("content", mode="before")
    @classmethod
    def _normalize_content(cls, value: Any) -> Any:
        """先把 multipart 編碼產生的 CRLF 還原成 LF、再去掉前後空白。

        欄位上的 min_length 與 max_length 在這個前置驗證之後才套用，
        所以長度是依還原並去空白後的內容計算，不是依原始字串。
        """
        if not isinstance(value, str):
            return value
        return value.replace("\r\n", "\n").strip()


class UserFeedbackStatusUpdate(BaseModel):
    """管理員改處理狀態"""

    status: UserFeedbackStatus


# ===== Response Schemas =====


class UserFeedbackAttachmentPublic(BaseModel):
    """附圖的識別資料；圖片內容從 ``GET /feedback/{id}/attachments/{attachment_id}`` 取"""

    id: uuid.UUID
    content_type: str


class UserFeedbackPublic(BaseModel):
    """回饋內容與送出者（送出者帳號已刪時 user_* 為空）"""

    id: uuid.UUID
    user_id: uuid.UUID | None
    user_email: str | None = None
    user_full_name: str | None = None
    category: UserFeedbackCategory
    content: str
    # 依送出時的順序
    attachments: list[UserFeedbackAttachmentPublic] = []
    app_version: str | None = None
    status: UserFeedbackStatus
    resolved_by_id: uuid.UUID | None = None
    resolved_by_email: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime


class UserFeedbacksPublic(BaseModel):
    """回饋列表"""

    data: list[UserFeedbackPublic]
    count: int
