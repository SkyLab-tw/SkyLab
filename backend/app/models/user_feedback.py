"""使用者回饋模型

帳號設定「關於」分頁的「使用者回饋」區塊送進來的問題回報與建議；
管理員在「使用者回饋」頁查看、標記已處理或刪除。不公開、不需要 GitHub 帳號。
"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Enum, Field, Relationship, SQLModel

from .trash import Trashable

if TYPE_CHECKING:
    from .user import User


class UserFeedbackCategory(str, enum.Enum):
    """回饋類型"""

    bug = "bug"  # 問題回報
    suggestion = "suggestion"  # 功能建議
    other = "other"  # 其他


class UserFeedbackStatus(str, enum.Enum):
    """處理狀態：管理員看過並處理後標記 resolved，可再改回 open"""

    open = "open"
    resolved = "resolved"


USER_FEEDBACK_CONTENT_MIN_LENGTH = 5
USER_FEEDBACK_CONTENT_MAX_LENGTH = 2000
# 附圖：說不清楚的畫面問題用截圖補。前端 services/feedback.js 有同一組數字，改一邊要改另一邊
USER_FEEDBACK_MAX_ATTACHMENTS = 3
USER_FEEDBACK_ATTACHMENT_MAX_BYTES = 5 * 1024 * 1024
# 附圖的儲存量上限（只有後端用）：圖存在主資料庫，送出端點的 Redis 節流在 Redis 連不上或
# REDIS_ENABLED=false 時會放行，所以儲存量由這兩個上限以資料庫為準把關。
# 每人滾動 24 小時：至少夠送三則滿額（3 張 × 5 MB）的回報，一般截圖可以附幾十張
USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES = 50 * 1024 * 1024
# 全站已存的附圖總量：滿了就只能送純文字，等管理員刪掉舊回饋（附圖一起刪）騰出空間
USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES = 2 * 1024 * 1024 * 1024


class UserFeedback(Trashable, table=True):
    """使用者回饋表"""

    __tablename__ = "user_feedback"
    __table_args__ = (
        # 管理員清單：依狀態篩選、新到舊
        sa.Index("ix_user_feedback_status_created", "status", "created_at"),
        sa.Index("ix_user_feedback_created_at", "created_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # 帳號刪除後保留回饋內容本身，只是不再知道是誰送的
    user_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        ondelete="SET NULL",
        index=True,
        nullable=True,
        description="送出者；帳號刪除後為空",
    )
    category: UserFeedbackCategory = Field(
        sa_column=Column(Enum(UserFeedbackCategory), nullable=False),
        description="回饋類型",
    )
    content: str = Field(
        sa_column=Column(sa.Text, nullable=False), description="回饋內容"
    )
    app_version: str | None = Field(
        default=None, max_length=64, description="送出當時前端顯示的版本（建置資訊）"
    )

    status: UserFeedbackStatus = Field(
        default=UserFeedbackStatus.open,
        sa_column=Column(Enum(UserFeedbackStatus), nullable=False, default="open"),
        description="處理狀態",
    )
    resolved_by_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        ondelete="SET NULL",
        nullable=True,
        description="標記已處理的管理員",
    )
    resolved_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
        description="標記已處理的時間",
    )
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        description="送出時間",
    )

    user: Optional["User"] = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[UserFeedback.user_id]"}
    )
    resolved_by: Optional["User"] = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[UserFeedback.resolved_by_id]"}
    )


class UserFeedbackAttachment(SQLModel, table=True):
    """回饋的附圖（一列一張，position 決定順序）。

    圖片內容直接存在資料庫：backend 容器沒有持久化的磁碟、多副本也不共用檔案，
    放這裡才會跟著資料庫備份走，刪回饋時也一起刪（ON DELETE CASCADE）。

    刻意不在 ``UserFeedback`` 上掛 relationship：清單只要 id 與類型，掛了關聯
    很容易在列清單時把每張圖的內容整個載進記憶體。要圖片內容時用
    ``repositories.user_feedback.get_attachment`` 單張讀。
    """

    __tablename__ = "user_feedback_attachments"
    __table_args__ = (
        # 同時是「依回饋找附圖」的索引
        sa.UniqueConstraint(
            "feedback_id", "position", name="uq_user_feedback_attachments_position"
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    feedback_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("user_feedback.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    position: int = Field(sa_column=Column(sa.SmallInteger, nullable=False))
    # 由伺服器依檔頭判定（utils/image_type），不採用上傳端自稱的類型
    content_type: str = Field(max_length=32, description="圖片的 MIME 類型")
    data: bytes = Field(
        sa_column=Column(sa.LargeBinary, nullable=False), description="圖片內容"
    )


__all__ = [
    "USER_FEEDBACK_ATTACHMENT_MAX_BYTES",
    "USER_FEEDBACK_CONTENT_MAX_LENGTH",
    "USER_FEEDBACK_CONTENT_MIN_LENGTH",
    "USER_FEEDBACK_MAX_ATTACHMENTS",
    "USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES",
    "USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES",
    "UserFeedback",
    "UserFeedbackAttachment",
    "UserFeedbackCategory",
    "UserFeedbackStatus",
]
