"""資源回收桶的回應格式。"""

from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.common import Message


class RecycleBinItem(BaseModel):
    kind: str = Field(
        description=(
            "從哪個功能刪除的：resource、template、template_attachment、backup、"
            "course_environment、course_environment_file、class_week_file、"
            "user_group、user、feedback、judge_session、judge_script"
        )
    )
    id: str = Field(description="項目 id；和 kind 一起放進還原／永久刪除的網址")
    name: str
    detail: str | None = Field(
        default=None, description="補充說明：VMID、所屬班級或範本…"
    )
    trashed_at: datetime
    expires_at: datetime = Field(description="到這個時間會自動永久刪除")
    trashed_by_name: str | None = Field(
        default=None, description="刪除者姓名；只有看得到全部的人（管理員）才有值"
    )
    trashed_by_email: str | None = Field(
        default=None, description="刪除者信箱；只有看得到全部的人（管理員）才有值"
    )


class RecycleBinPublic(BaseModel):
    items: list[RecycleBinItem]
    retention_days: int = Field(description="保留天數（固定值）")
    can_see_all: bool = Field(
        description="True：看到的是所有人刪的（管理員）；False：只有自己刪的"
    )


class RecycleBinRestored(Message):
    notice: str | None = Field(
        default=None,
        description=(
            "已還原，但使用者還有事要處理時的提示（例如機器已到期或快到期、"
            "要申請延期才不會被永久刪除）；沒有就是 null"
        ),
    )


__all__ = ["RecycleBinItem", "RecycleBinPublic", "RecycleBinRestored"]
