"""Deletion request API schemas."""

import uuid

from pydantic import BaseModel, Field

from app.models.deletion_request import DeletionRequestStatus


class DeletionRequestCreated(BaseModel):
    """Response when accepting a delete request (HTTP 202)."""

    id: uuid.UUID
    vmid: int
    status: DeletionRequestStatus
    message: str = Field(default="Deletion request queued")
    trashed: bool = Field(
        default=False,
        description=(
            "True：機器移到資源回收桶（留在 PVE 上、30 天內可還原），沒有排進刪除佇列；"
            "False：排進刪除佇列或只清掉孤兒紀錄"
        ),
    )
