"""在資源回收桶裡的備份。

備份本身是 PVE 儲存上的檔案，平台沒有對應的資料列可以標記，所以另外用這張表
記「這台機器的哪一份備份被使用者刪了」：有紀錄的備份不出現在備份清單、不能拿來
還原機器，檔案留在 PVE 上，30 天內可從回收桶放回清單。

機器真的刪掉時，備份檔由刪除流程一併清掉（``purge_backups_for_removed_machine``），
這裡的列跟著外鍵消失。
"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Field, SQLModel

from .base import get_datetime_utc


class TrashedBackup(SQLModel, table=True):
    __tablename__ = "trashed_backups"
    __table_args__ = (
        sa.UniqueConstraint(
            "resource_vmid", "volid", name="uq_trashed_backups_resource_volid"
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    resource_vmid: int = Field(
        sa_column=Column(
            sa.Integer,
            sa.ForeignKey("resources.vmid", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        description="備份所屬的機器",
    )
    volid: str = Field(max_length=500, description="PVE 備份檔的 volume id")
    description: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "使用者建立備份時填的說明（進回收桶當下從 PVE 備註抄下來，回收桶清單用；"
            "備份本身不在資料庫裡，沒有別的地方可以讀）"
        ),
    )
    backup_created_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
        description="備份建立的時間（同上，進回收桶當下抄下來）",
    )
    trashed_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    trashed_by_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        ondelete="SET NULL",
        nullable=True,
        description="按下刪除的人",
    )


__all__ = ["TrashedBackup"]
