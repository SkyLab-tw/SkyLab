"""規格調整申請模型"""

import enum
import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING, Optional

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Enum, Field, Relationship, SQLModel

if TYPE_CHECKING:
    from .user import User


class SpecChangeRequestStatus(str, enum.Enum):
    """規格調整申請狀態"""

    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    cancelled = "cancelled"  # 申請人撤銷，或機器已刪除


class SpecChangeType(str, enum.Enum):
    """規格調整類型"""

    cpu = "cpu"
    memory = "memory"
    disk = "disk"
    combined = "combined"  # 同時調整多項
    expiry = "expiry"  # 延長到期日或改成無期限：核准即生效，不需要申請人再套用
    gpu = "gpu"  # 換掉機器掛的顯卡（清單在 spec_change_request_gpus）


class SpecChangeGpuSide(str, enum.Enum):
    """顯卡清單屬於申請單的哪一側"""

    current = "current"  # 調整前掛的（快照）
    requested = "requested"  # 調整後要掛的


class SpecChangeRequest(SQLModel, table=True):
    """規格調整申請表"""

    __tablename__ = "spec_change_requests"
    __table_args__ = (
        # resource_vmid 只能是空的（資源已刪或從未建立）或就是這筆的 vmid
        sa.CheckConstraint(
            "resource_vmid IS NULL OR (vmid IS NOT NULL AND resource_vmid = vmid)",
            name="ck_spec_change_requests_resource_vmid_matches",
        ),
        # 申請人列表（user_id + status，依 created_at 排序）與審核佇列（status）
        sa.Index(
            "ix_spec_change_requests_user_status_created",
            "user_id",
            "status",
            "created_at",
        ),
        sa.Index("ix_spec_change_requests_status_created", "status", "created_at"),
        sa.Index("ix_spec_change_requests_created_at", "created_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    vmid: int = Field(index=True, description="VM/Container ID（申請當時的快照）")
    resource_vmid: int | None = Field(
        default=None,
        sa_column=Column(
            sa.Integer,
            sa.ForeignKey("resources.vmid", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
        description="Linked resource VMID; vmid is kept as request-time snapshot",
    )
    user_id: uuid.UUID = Field(
        foreign_key="user.id", ondelete="CASCADE", description="申請者ID"
    )

    # 調整類型與原因
    change_type: SpecChangeType = Field(
        sa_column=Column(Enum(SpecChangeType), nullable=False), description="調整類型"
    )
    reason: str = Field(description="調整原因")

    # 原始規格
    current_cpu: int | None = Field(default=None, description="當前CPU核心數")
    current_memory: int | None = Field(default=None, description="當前記憶體 (MB)")
    current_disk: int | None = Field(default=None, description="當前磁碟大小 (GB)")

    # 請求的新規格
    requested_cpu: int | None = Field(default=None, description="請求CPU核心數")
    requested_memory: int | None = Field(default=None, description="請求記憶體 (MB)")
    requested_disk: int | None = Field(default=None, description="請求磁碟大小 (GB)")

    # 到期日延長（change_type=expiry）
    current_expiry_date: date | None = Field(
        default=None, description="申請當下的到期日（None 代表原本不限期）"
    )
    requested_expiry_date: date | None = Field(
        default=None, description="希望延長到的到期日"
    )
    # 不是延到某一天，而是申請把到期整個拿掉；此時 requested_expiry_date 為空
    requested_no_expiry: bool = Field(
        default=False,
        sa_column=Column(sa.Boolean, nullable=False, server_default=sa.false()),
        description="申請改成無期限",
    )

    # 審核狀態
    status: SpecChangeRequestStatus = Field(
        default=SpecChangeRequestStatus.pending,
        sa_column=Column(
            Enum(SpecChangeRequestStatus), nullable=False, default="pending"
        ),
        description="審核狀態",
    )
    reviewer_id: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", ondelete="SET NULL", index=True, description="審核者ID"
    )
    review_comment: str | None = Field(default=None, description="審核備註")
    reviewed_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
        description="審核時間",
    )
    # Cancellation is separate from the original review. In particular, an
    # administrator cancelling a direct change must not replace its executor.
    cancelled_by_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        ondelete="SET NULL",
        index=True,
        description="取消者ID",
    )
    cancelled_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
        description="取消時間",
    )
    cancel_comment: str | None = Field(default=None, description="取消備註")
    applied_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
        description="實際調整時間",
    )
    # 核准後不立即套用：申請人自己按「套用」，背景任務關機 → 改規格 → 開機。
    apply_started_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
        description="申請人按下套用、背景任務開始的時間",
    )
    apply_error: str | None = Field(
        default=None, description="最近一次套用失敗的原因（成功後清空）"
    )
    # 平台已把機器關機、套用結束後還要開回來：送出關機前寫入，成功開回來
    # 或確認不該開之後清掉。行程中斷或失敗重試時，區域變數已不見，靠這個
    # 標記加目前電源狀態決定結束後要不要開機。
    apply_restart_pending: bool = Field(
        default=False,
        sa_column=Column(sa.Boolean, nullable=False, server_default=sa.false()),
        description="平台已關機，套用結束後待開機",
    )

    # 顯卡調整（change_type=gpu）：機器要先搬到哪個節點才放得下；None＝不搬
    target_node: str | None = Field(
        default=None,
        sa_column=Column(sa.String(255), nullable=True),
        description="顯卡調整要搬去的節點",
    )
    # 搬移時實際選定的目標 storage；NULL 表示舊資料尚未選定，空字串表示不需要本機磁碟。
    target_storage: str | None = Field(
        default=None,
        sa_column=Column(sa.String(255), nullable=True),
        description="GPU 搬移實際使用的目標 storage",
    )
    # 管理員直接調整：建單時就是已核准，不經申請人送出與審核
    direct: bool = Field(
        default=False,
        sa_column=Column(sa.Boolean, nullable=False, server_default=sa.false()),
        description="管理員直接調整",
    )

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        description="申請時間",
    )

    # Relationships
    user: Optional["User"] = Relationship(
        back_populates="spec_change_requests",
        sa_relationship_kwargs={"foreign_keys": "[SpecChangeRequest.user_id]"},
    )
    reviewer: Optional["User"] = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[SpecChangeRequest.reviewer_id]"}
    )
    cancelled_by: Optional["User"] = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[SpecChangeRequest.cancelled_by_id]"}
    )
    # 顯卡調整的清單（兩側都在這裡，用 side 分）；讀取一律經
    # repositories.spec_change_request.gpu_rows
    gpus: list["SpecChangeRequestGpu"] = Relationship(
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "order_by": "SpecChangeRequestGpu.position",
        }
    )


class SpecChangeRequestGpu(SQLModel, table=True):
    """顯卡調整申請的顯卡清單（一列一張卡，position 決定順序）。

    ``current`` 是調整前掛的（核准與開始套用時用 PVE 現況重寫），``requested``
    是申請人要的；一台機器最多 16 張（hostpci0..15）。
    """

    __tablename__ = "spec_change_request_gpus"
    __table_args__ = (
        sa.CheckConstraint(
            "side IN ('current', 'requested')",
            name="ck_spec_change_request_gpus_side",
        ),
        sa.CheckConstraint(
            "position >= 0", name="ck_spec_change_request_gpus_position"
        ),
        sa.UniqueConstraint(
            "request_id", "side", "position", name="uq_spec_change_request_gpus_slot"
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    request_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("spec_change_requests.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    # 值是 SpecChangeGpuSide；資料庫用字串＋CHECK，不另建 PG enum
    side: str = Field(sa_column=Column(sa.String(16), nullable=False))
    position: int = Field(sa_column=Column(sa.Integer, nullable=False))
    mapping_id: str = Field(
        sa_column=Column(sa.String(128), nullable=False),
        description="PVE PCI resource mapping 名稱",
    )
    mdev_profile: str | None = Field(
        default=None,
        sa_column=Column(sa.String(64), nullable=True),
        description="vGPU 的 mdev type；passthrough 為空",
    )


__all__ = [
    "SpecChangeGpuSide",
    "SpecChangeRequestStatus",
    "SpecChangeType",
    "SpecChangeRequest",
    "SpecChangeRequestGpu",
]
