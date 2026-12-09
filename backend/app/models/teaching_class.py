"""Persistent teaching-class orchestration models."""

import enum
import uuid
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Optional

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Field, Relationship, SQLModel, UniqueConstraint

from .base import get_datetime_utc
from .trash import Trashable

if TYPE_CHECKING:
    from .batch_provision import BatchProvisionTask


class TeachingClassStatus(str, enum.Enum):
    planning = "planning"
    pending_review = "pending_review"
    provisioning = "provisioning"
    partial_failed = "partial_failed"
    active = "active"
    archived = "archived"


class TeachingClass(SQLModel, table=True):
    __tablename__ = "teaching_classes"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    owner_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("user.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        )
    )
    name: str = Field(max_length=255)
    code: str = Field(max_length=80)
    term: str = Field(max_length=80)
    location: str | None = Field(default=None, max_length=255)
    start_date: date
    end_date: date
    # 每週哪幾天、幾點上課在 teaching_class_schedule_slots（一個班級可以有好幾段）
    timezone: str = Field(default="Asia/Taipei", max_length=64)
    boot_lead_minutes: int = Field(default=10, ge=0, le=120)
    shutdown_grace_minutes: int = Field(default=30, ge=0, le=240)
    course_version_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("course_environment_versions.id", ondelete="RESTRICT"),
            nullable=True,
            index=True,
        ),
    )
    locked_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    status: TeachingClassStatus = Field(
        default=TeachingClassStatus.planning,
        sa_column=Column(sa.Enum(TeachingClassStatus), nullable=False, index=True),
    )
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False, onupdate=get_datetime_utc),
    )
    # 第一次進入「可以上課」的時間。有值之後，名單上的學生就看得到這門課，
    # 之後班級狀態怎麼變（補機器、部分失敗、封存）都不會再清掉。
    first_active_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    archived_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    reclaim_requested_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    resources_reclaimed_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )


class TeachingClassScheduleSlot(SQLModel, table=True):
    """班級每週固定的一個上課時段：星期幾、幾點到幾點。

    一週上兩三次的班級就有兩三列，各段的時間可以不同。時段沒有先後順序，
    顯示時依星期與上課時間排。「同一天的兩段不能重疊」「至少要有一段」資料庫
    表達不了，由唯一的寫入者 ``class_lifecycle_service.save_schedule`` 檢查。
    """

    __tablename__ = "teaching_class_schedule_slots"
    __table_args__ = (
        # 課次以 (slot_id, class_id) 指過來，確保時段和課次屬於同一個班級
        UniqueConstraint(
            "id", "class_id", name="uq_teaching_class_schedule_slots_id_class"
        ),
        sa.CheckConstraint(
            "weekday BETWEEN 0 AND 6",
            name="ck_teaching_class_schedule_slots_weekday",
        ),
        sa.CheckConstraint(
            "end_time > start_time",
            name="ck_teaching_class_schedule_slots_time_order",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    weekday: int = Field(ge=0, le=6, description="Monday=0")
    start_time: time
    end_time: time


class TeachingClassMachineNode(SQLModel, table=True):
    __tablename__ = "teaching_class_machine_nodes"
    __table_args__ = (
        sa.CheckConstraint(
            "source_type IN ('template', 'custom')",
            name="ck_teaching_class_machine_nodes_source_type",
        ),
        UniqueConstraint("class_id", "node_key", name="uq_teaching_class_machine_node"),
        # 補加工作以 (late_join_node_id, teaching_class_id) 指過來，確保節點和
        # 工作屬於同一個班級
        UniqueConstraint(
            "id", "class_id", name="uq_teaching_class_machine_nodes_id_class"
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    node_key: str = Field(max_length=80)
    source_type: str = Field(default="template", max_length=16)
    source_template_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.ForeignKey("vm_templates.id", ondelete="RESTRICT"), nullable=True, index=True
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
    network: str | None = Field(default=None, max_length=255)
    sort_order: int = Field(default=0)
    batch_job_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.ForeignKey("batch_provision_jobs.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )


# 老師發布這週內容後，學生才看得到這週的作業，老師也才能執行檢查
PUBLISHED_WEEK_STATUSES = frozenset({"published", "completed"})


class TeachingClassWeek(SQLModel, table=True):
    """一次上課（課次）：第幾週的哪一個時段。

    一週上兩次的班級每週有兩列。表名與 ``week_number`` 沿用舊名：以前一週
    只有一次，一列就是一週。上課時間不存在這裡，從時段讀；``session_date``
    由 ``class_lifecycle_service.generate_weeks`` 依課表算出來寫入。
    """

    __tablename__ = "teaching_class_weeks"
    __table_args__ = (
        UniqueConstraint("id", "class_id", name="uq_teaching_class_weeks_id_class"),
        sa.CheckConstraint(
            "status IN ('draft', 'published', 'completed')",
            name="ck_teaching_class_weeks_status",
        ),
        UniqueConstraint(
            "class_id", "week_number", "slot_id", name="uq_teaching_class_week_slot"
        ),
        # 時段必須屬於同一個班級（複合外鍵）。不設 ondelete：時段底下還有課次就
        # 刪不掉；整個班級刪除時兩邊一起連帶刪除，NO ACTION 在語句結束才檢查
        sa.ForeignKeyConstraint(
            ["slot_id", "class_id"],
            ["teaching_class_schedule_slots.id", "teaching_class_schedule_slots.class_id"],
            name="fk_teaching_class_weeks_slot_same_class",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    slot_id: uuid.UUID = Field(sa_column=Column(sa.Uuid, nullable=False, index=True))
    week_number: int = Field(ge=1)
    session_date: date
    title: str = Field(default="", max_length=255)
    target_node_key: str | None = Field(default=None, max_length=80)
    status: str = Field(default="draft", max_length=24)


class TeachingClassTaskFile(Trashable, table=True):
    __tablename__ = "teaching_class_task_files"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    week_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_class_weeks.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    filename: str = Field(max_length=255)
    storage_key: str | None = Field(default=None, max_length=500)
    target_path: str | None = Field(default=None, max_length=500)


# 班級擁有者自己的那一列：跟學生一樣佔容量、拿一整套機器、套同一份拓樸，
# 但學生端的課程、提醒、評分都只看 status == "active"，不會把老師算進去。
INSTRUCTOR_ENROLLMENT_STATUS = "instructor"


class TeachingClassStudent(SQLModel, table=True):
    __tablename__ = "teaching_class_students"
    __table_args__ = (
        UniqueConstraint("class_id", "user_id", name="uq_teaching_class_student"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    user_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
        )
    )
    status: str = Field(default="active", max_length=24)
    joined_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    # 補加後網路設定（防火牆等拓樸）失敗時的內部訊息，只給重試判斷與排查用，
    # 不出現在任何 API 回應；成功後清空
    late_join_error: str | None = Field(
        default=None,
        sa_column=Column(sa.String(500), nullable=True),
    )


class TeachingClassStudentMachine(SQLModel, table=True):
    """Which batch task built a student's machine for one class machine node.

    The machine's vmid / status / error belong to that task and are read through
    it; the task's vmid is cleared by its FK when the resource is deleted.
    """

    __tablename__ = "teaching_class_student_machines"
    __table_args__ = (
        UniqueConstraint(
            "class_student_id",
            "machine_node_id",
            name="uq_teaching_class_student_machine",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    class_student_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_class_students.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    machine_node_id: uuid.UUID = Field(
        sa_column=Column(
            sa.ForeignKey("teaching_class_machine_nodes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    batch_task_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.ForeignKey("batch_provision_tasks.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )

    batch_task: Optional["BatchProvisionTask"] = Relationship(
        sa_relationship_kwargs={"lazy": "joined"}
    )

    @property
    def vmid(self) -> int | None:
        return self.batch_task.vmid if self.batch_task is not None else None

    @property
    def status(self) -> str:
        """pending / running / completed / failed, or reclaimed once deleted.

        A completed task whose vmid has been cleared (the resource was deleted)
        is a reclaimed machine.
        """
        if self.batch_task is None:
            return "pending"
        status = str(getattr(self.batch_task.status, "value", self.batch_task.status))
        if status == "completed" and self.batch_task.vmid is None:
            return "reclaimed"
        return status

    @property
    def error(self) -> str | None:
        return self.batch_task.error if self.batch_task is not None else None


__all__ = [
    "INSTRUCTOR_ENROLLMENT_STATUS",
    "PUBLISHED_WEEK_STATUSES",
    "TeachingClass",
    "TeachingClassStatus",
    "TeachingClassMachineNode",
    "TeachingClassScheduleSlot",
    "TeachingClassWeek",
    "TeachingClassTaskFile",
    "TeachingClassStudent",
    "TeachingClassStudentMachine",
]
