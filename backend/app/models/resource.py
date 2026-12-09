"""Provisioned resource metadata."""

import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Optional

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Field, Relationship

from .trash import Trashable

if TYPE_CHECKING:
    from .user import User
    from .vm_request import VMRequest


class Resource(Trashable, table=True):
    """SkyLab managed VM/LXC metadata.

    在資源回收桶裡的機器（``trashed_at`` 有值）仍在 PVE 上、IP 與對外服務照舊保留，
    只是關機並對平台其他功能隱形；配額照算，永久刪除才釋放。
    """

    __tablename__ = "resources"
    __table_args__ = (
        sa.CheckConstraint(
            "allocation_scope IN ('personal', 'teaching_class')",
            name="ck_resources_allocation_scope",
        ),
        sa.CheckConstraint(
            "control_policy IN ('owner', 'class_member')",
            name="ck_resources_control_policy",
        ),
        sa.CheckConstraint(
            "auto_stop_reason IN ('ttl_expired', 'idle', 'window_grace', 'practice_quota')",
            name="ck_resources_auto_stop_reason",
        ),
        sa.Index("ix_resources_user_id", "user_id"),
        sa.Index("ix_resources_user_created", "user_id", "created_at"),
        sa.Index("ix_resources_auto_stop_at", "auto_stop_at"),
    )

    vmid: int = Field(primary_key=True, description="VM/Container ID")
    request_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("vm_requests.id", ondelete="SET NULL"),
            nullable=True,
            unique=True,
            index=True,
        ),
        description="VM request that provisioned this resource",
    )
    user_id: uuid.UUID = Field(
        # 仍持有資源的帳號不可刪除（user_service 也會先擋並回友善訊息）
        foreign_key="user.id",
        ondelete="RESTRICT",
        description="Assigned user ID; ownership is governed by allocation_scope",
    )
    teaching_class_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teaching_classes.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
        description="Teaching class that governs this resource",
    )
    allocation_scope: str = Field(
        default="personal",
        max_length=24,
        description="personal or teaching_class",
    )
    control_policy: str = Field(
        default="owner",
        max_length=32,
        description="owner or class_member",
    )
    environment_type: str = Field(description="Environment type")
    os_info: str | None = Field(default=None, description="Operating system info")
    guest_os: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(sa.JSON, nullable=True),
        description=(
            "結構化 Guest OS 身份（os_detection 契約：family/id/version/"
            "pretty_name/source/confidence/detected_at）；偵測一次後保存，"
            " Teacher Judge 與資源頁一律讀此欄位"
        ),
    )
    expiry_date: date | None = Field(default=None, description="Expiration date")
    template_id: int | None = Field(default=None, description="Proxmox template ID")
    ssh_private_key_encrypted: str | None = Field(
        default=None,
        description="Encrypted private SSH key",
    )
    ssh_public_key: str | None = Field(
        default=None,
        description="OpenSSH public key",
    )
    login_password_encrypted: str | None = Field(
        default=None,
        description=(
            "Encrypted platform-generated login password (shown to the owner); "
            "never holds a password the user chose"
        ),
    )
    login_password_pending_encrypted: str | None = Field(
        default=None,
        description=(
            "Generated login password not yet written into the guest (LXC clone "
            "created while stopped); applied on the next managed start"
        ),
    )
    login_password_hash: str | None = Field(
        default=None,
        description=(
            "SHA-512 crypt hash of the login password the user chose; kept only "
            "to re-apply it after an LXC reset, never shown"
        ),
    )
    login_password_pending_hash: str | None = Field(
        default=None,
        description=(
            "Hash of a user-chosen login password not yet written into the "
            "guest; applied on the next managed start"
        ),
    )
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
        description="Created time",
    )

    batch_job_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("batch_provision_jobs.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )

    # 建立時所在的 PVE 連線（叢集）。vmid 是 PVE 的 VMID，多連線下只有
    # 搭配 connection 才能確定是哪台；舊資料或無法判定時為 NULL。
    # RESTRICT：還有資源掛著的連線不可刪除。
    connection_id: int | None = Field(
        default=None,
        sa_column=Column(
            sa.Integer,
            sa.ForeignKey("proxmox_connections.id", ondelete="RESTRICT"),
            nullable=True,
            index=True,
        ),
    )

    auto_stop_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    auto_stop_reason: str | None = Field(default=None, max_length=32)

    # ── TTL / 閒置生命週期（模組C）────────────────────────────────────────
    expiry_notified_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    idle_since: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    idle_notified_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    idle_checked_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    scheduled_deletion_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )

    # ── 反挖礦（模組D）────────────────────────────────────────────────────
    mining_exempt: bool = Field(default=False)
    mining_checked_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    trash_snapshot: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(sa.JSON(none_as_null=True), nullable=True),
        description=(
            "進資源回收桶當下記下來的東西，不在回收桶時為 NULL："
            "name／resource_type 是機器在 PVE 上的名稱與類型（回收桶清單用，"
            "機器在回收桶期間改不了）；request 是連結的申請單被標成已消耗之前的"
            "欄位值（provisioning_status／provisioning_error／resource_warning／"
            "review_comment），還原時照這份寫回"
        ),
    )

    # 指向 user 的外鍵有兩條（擁有者、把它丟進回收桶的人）：關聯只認擁有者
    user: Optional["User"] = Relationship(
        back_populates="resources",
        sa_relationship_kwargs={"foreign_keys": "[Resource.user_id]"},
    )
    request: Optional["VMRequest"] = Relationship()


__all__ = ["Resource"]
