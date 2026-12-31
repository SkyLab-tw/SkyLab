"""Reusable, versioned per-student course environments."""

import enum
import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlmodel import (
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    Field,
    SQLModel,
    UniqueConstraint,
)

from .base import get_datetime_utc
from .trash import Trashable


class CourseEnvironmentVersionStatus(str, enum.Enum):
    draft = "draft"
    published = "published"


class CourseEnvironment(Trashable, table=True):
    """Stable identity for a reusable course environment."""

    __tablename__ = "course_environments"
    __table_args__ = (
        sa.CheckConstraint(
            "usage_scope IN ('course', 'quick_practice', 'both')",
            name="ck_course_environments_usage_scope",
        ),
        # 前端重送同一份草稿時帶的請求識別：只有未進回收桶的列佔用，
        # 刪掉的草稿可以馬上用同一個識別碼建新的（還原時若已被新列用掉
        # 由回收桶還原的唯一約束處理），NULL 代表沒有識別碼、不佔用。
        sa.Index(
            "uq_course_environments_owner_draft_request",
            "owner_id",
            "draft_request_id",
            unique=True,
            postgresql_where=sa.text(
                "draft_request_id IS NOT NULL AND trashed_at IS NULL"
            ),
            sqlite_where=sa.text(
                "draft_request_id IS NOT NULL AND trashed_at IS NULL"
            ),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    owner_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    # 前端產生的草稿請求識別（不是主鍵）：重送時以（擁有者、這個值）續寫
    # 同一份草稿。主鍵仍由伺服器產生；沒有帶識別碼時為 NULL。
    draft_request_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(sa.Uuid, nullable=True),
    )
    name: str = Field(max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    usage_scope: str = Field(
        default="course",
        max_length=24,
        description="course, quick_practice, or both",
    )
    max_concurrent_sessions: int | None = Field(
        default=None,
        description=(
            "Quick-practice sessions this environment may run at once across "
            "all students; None means only the per-student limits apply"
        ),
    )
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, onupdate=get_datetime_utc
        ),
    )


class CourseEnvironmentFile(Trashable, table=True):
    """老師掛在環境上的說明文件。

    綁在環境身分而不是版本上：換版本是機器設定改了，講義不該跟著消失。
    """

    __tablename__ = "course_environment_files"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    environment_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environments.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    filename: str = Field(max_length=255)
    storage_key: str = Field(max_length=255, unique=True)
    size_bytes: int = Field(default=0, ge=0)
    uploaded_by: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


class CourseEnvironmentVersion(SQLModel, table=True):
    """Immutable after publication; a class pins exactly one published version."""

    __tablename__ = "course_environment_versions"
    __table_args__ = (
        sa.CheckConstraint(
            "peer_policy IN ('explicit', 'segment')",
            name="ck_course_environment_versions_peer_policy",
        ),
        UniqueConstraint(
            "environment_id",
            "version",
            name="uq_course_environment_version",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    environment_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environments.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    version: int = Field(ge=1)
    status: CourseEnvironmentVersionStatus = Field(
        default=CourseEnvironmentVersionStatus.draft,
        sa_column=Column(
            Enum(CourseEnvironmentVersionStatus),
            nullable=False,
            default=CourseEnvironmentVersionStatus.draft,
            index=True,
        ),
    )
    configuration_hash: str | None = Field(default=None, max_length=64)
    # 機器之間怎麼互通：
    # - explicit：只開老師在拓撲圖上畫的連線；一條都沒畫就是完全隔離。
    # - segment：舊行為，共用邏輯網段的機器全協定全埠互通，畫的線視為多餘。
    # 以前是「沒畫線就全通、畫了第一條就變白名單」，老師以為沒連線等於隔離，
    # 實際上是全開；改成顯式欄位讓兩種意圖分開表達。
    peer_policy: str = Field(default="explicit", max_length=16)
    # Unfinished editor content is kept apart from deployable configuration.
    draft_data: dict[str, Any] | None = Field(
        # none_as_null：None 存成 SQL NULL，不是 JSON 'null'
        default=None,
        sa_column=Column(sa.JSON(none_as_null=True), nullable=True),
    )
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    published_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )


class CourseEnvironmentNode(SQLModel, table=True):
    """One machine in the environment issued to every enrolled student."""

    __tablename__ = "course_environment_nodes"
    __table_args__ = (
        sa.CheckConstraint(
            "resource_type IN ('qemu', 'lxc')",
            name="ck_course_environment_nodes_resource_type",
        ),
        UniqueConstraint(
            "version_id",
            "node_key",
            name="uq_course_environment_version_node",
        ),
        CheckConstraint(
            "("
            "source_type = 'template' AND source_template_id IS NOT NULL "
            "AND custom_image_ref IS NULL"
            ") OR ("
            "source_type = 'custom' AND source_template_id IS NULL "
            "AND custom_image_ref IS NOT NULL"
            ")",
            name="ck_course_environment_node_source",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    version_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environment_versions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    node_key: str = Field(max_length=80)
    source_type: str = Field(default="template", max_length=16)
    source_template_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("vm_templates.id", ondelete="RESTRICT"),
            nullable=True,
            index=True,
        ),
    )
    custom_image_ref: str | None = Field(default=None, max_length=500)
    custom_storage: str | None = Field(default=None, max_length=120)
    custom_username: str | None = Field(default=None, max_length=32)
    custom_unprivileged: bool = Field(default=True)
    name: str = Field(max_length=255)
    role: str = Field(max_length=120)
    resource_type: str = Field(max_length=10)
    cpu: int = Field(ge=1, le=64)
    memory_mb: int = Field(ge=128, le=131072)
    disk_gb: int = Field(ge=1, le=2000)
    # Comma-separated logical segments. Students get independent instances of
    # segments with the same name; it is not a raw PVE bridge name.
    network: str = Field(default="lab-net", max_length=255)
    position_x: float = Field(default=80.0, ge=-5000, le=5000)
    position_y: float = Field(default=120.0, ge=-5000, le=5000)
    sort_order: int = Field(default=0)


class CourseEnvironmentPublication(SQLModel, table=True):
    """一條「外網 → 機器」的宣告。

    每位學生都會拿到一份自己的環境，所以網址不能寫死在模板上：老師只填
    網址前綴，實際網域在開課／開練習時逐人在前綴後面接 16 碼亂碼組出來。
    """

    __tablename__ = "course_environment_publications"
    __table_args__ = (
        sa.CheckConstraint(
            "mode IN ('domain', 'port_forward')",
            name="ck_course_environment_publications_mode",
        ),
        sa.CheckConstraint(
            "protocol IN ('tcp', 'udp')",
            name="ck_course_environment_publications_protocol",
        ),
        UniqueConstraint(
            "version_id",
            "node_key",
            "port",
            "protocol",
            name="uq_course_environment_publication",
        ),
        # 延遲到 commit 才檢查：environment_service.replace_nodes 在同一個 flush 新增節點與發布，
        # 沒有 relationship() 時 SQLAlchemy 不保證先 INSERT 節點
        sa.ForeignKeyConstraint(
            ["version_id", "node_key"],
            [
                "course_environment_nodes.version_id",
                "course_environment_nodes.node_key",
            ],
            name="fk_course_environment_publications_node",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    version_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environment_versions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    node_key: str = Field(max_length=80)
    # domain = 給每位學生一個對外網址；port_forward = 開課時逐人從池子配一個
    # 對外 port（見 nat_service.allocate_external_port）。
    # 以前還有 firewall_only（只開入站規則）：那條規則沒有 source 限制，等於對
    # 整個實驗室子網敞開，而 Gateway VM 本來就有全埠 ACCEPT，正當用途已被涵蓋，
    # 所以拿掉了；舊資料由 migration 轉成 port_forward。
    mode: str = Field(default="domain", max_length=16)
    port: int = Field(ge=1, le=65535, description="機器內部 port")
    protocol: str = Field(default="tcp", max_length=16)
    # 網址前綴，例如 "n8n"（學生拿到 n8n-<16 碼亂碼>）；僅 mode=domain 有意義
    hostname_prefix: str | None = Field(default=None, max_length=120)
    zone_id: str | None = Field(default=None, max_length=64)
    enable_https: bool = Field(default=True)
    sort_order: int = Field(default=0)


class CourseEnvironmentEdge(SQLModel, table=True):
    """A firewall-style connection between two nodes in one course version."""

    __tablename__ = "course_environment_edges"
    __table_args__ = (
        sa.CheckConstraint(
            "direction IN ('one_way', 'bidirectional')",
            name="ck_course_environment_edges_direction",
        ),
        sa.CheckConstraint(
            "protocol IN ('any', 'tcp', 'udp', 'icmp', 'icmpv6', 'sctp')",
            name="ck_course_environment_edges_protocol",
        ),
        UniqueConstraint(
            "version_id",
            "source_node_key",
            "target_node_key",
            "direction",
            "protocol",
            "port",
            name="uq_course_environment_edge",
        ),
        CheckConstraint(
            "source_node_key <> target_node_key",
            name="ck_course_environment_edge_distinct_nodes",
        ),
        # 延遲檢查的理由同 CourseEnvironmentPublication
        sa.ForeignKeyConstraint(
            ["version_id", "source_node_key"],
            [
                "course_environment_nodes.version_id",
                "course_environment_nodes.node_key",
            ],
            name="fk_course_environment_edges_source_node",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.ForeignKeyConstraint(
            ["version_id", "target_node_key"],
            [
                "course_environment_nodes.version_id",
                "course_environment_nodes.node_key",
            ],
            name="fk_course_environment_edges_target_node",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    version_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environment_versions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    source_node_key: str = Field(max_length=80)
    target_node_key: str = Field(max_length=80)
    direction: str = Field(default="one_way", max_length=16)
    protocol: str = Field(default="tcp", max_length=8)
    port: int | None = Field(default=22, ge=1, le=65535)


class ClassCapacityReservation(SQLModel, table=True):
    """Atomic whole-class capacity snapshot created before batch jobs."""

    __tablename__ = "class_capacity_reservations"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('reserved', 'consumed', 'released')",
            name="ck_class_capacity_reservations_status",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
            index=True,
        )
    )
    course_version_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environment_versions.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        )
    )
    student_count: int = Field(ge=1)
    machine_count: int = Field(ge=1)
    cpu_cores: int = Field(ge=1)
    memory_mb: int = Field(ge=1)
    disk_gb: int = Field(ge=1)
    ip_count: int = Field(ge=1)
    network_count: int = Field(ge=1)
    placement_plan: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(sa.JSON, nullable=False),
    )
    # {machine_node_id: {user_id: 節點名}} —— 整班固定在同一個叢集，但叢集內
    # 依容量把學生分散到不同節點（同一個叢集不代表同一台 server）。預留時
    # 定案並存下，建機時查表，避免兩個時間點各自重算而與預留不一致。
    student_placements: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        sa_column=Column(sa.JSON, nullable=False, server_default=sa.text("'{}'")),
    )
    status: str = Field(default="reserved", max_length=24)
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


__all__ = [
    "ClassCapacityReservation",
    "CourseEnvironment",
    "CourseEnvironmentEdge",
    "CourseEnvironmentFile",
    "CourseEnvironmentNode",
    "CourseEnvironmentPublication",
    "CourseEnvironmentVersion",
    "CourseEnvironmentVersionStatus",
]
