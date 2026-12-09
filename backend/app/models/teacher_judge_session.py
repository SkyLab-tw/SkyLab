"""Persistent Teacher Judge session and message models."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlmodel import Column, Field, SQLModel

from .base import get_datetime_utc
from .trash import Trashable


class TeacherJudgeSessionStatus(str, enum.Enum):
    active = "active"
    archived = "archived"


class TeacherJudgeMessageRole(str, enum.Enum):
    user = "user"
    assistant = "assistant"


class TeacherJudgeMessageType(str, enum.Enum):
    chat = "chat"
    rubric_proposal = "rubric_proposal"
    system_notice = "system_notice"


class TeacherJudgeSession(Trashable, table=True):
    __tablename__ = "teacher_judge_sessions"
    __table_args__ = (
        sa.UniqueConstraint(
            "id", "teaching_class_id", name="uq_teacher_judge_sessions_id_class"
        ),
        # 週次／選定檔案必須屬於同一個班級（複合外鍵）
        sa.ForeignKeyConstraint(
            ["teaching_class_week_id", "teaching_class_id"],
            ["teaching_class_weeks.id", "teaching_class_weeks.class_id"],
            name="fk_teacher_judge_sessions_week_same_class",
        ),
        sa.ForeignKeyConstraint(
            ["selected_file_id", "teaching_class_id"],
            ["teacher_judge_files.id", "teacher_judge_files.teaching_class_id"],
            name="fk_teacher_judge_sessions_file_same_class",
        ),
        sa.Index(
            "ix_teacher_judge_sessions_class_activity",
            "teaching_class_id",
            "last_activity_at",
        ),
        sa.Index(
            "ix_teacher_judge_sessions_class_pinned_activity",
            "teaching_class_id",
            "pinned_at",
            "last_activity_at",
        ),
        # A rubric source is session-owned.  Keep NULL available for legacy
        # chat-first sessions, but never allow two sessions to point at the
        # same active source.
        # 回收桶裡的對話仍握著自己的評分來源（還原時要原樣回來），所以這條不排除
        # 回收桶：別的對話不能接手它的來源檔。
        sa.Index(
            "uq_teacher_judge_sessions_selected_file",
            "selected_file_id",
            unique=True,
            postgresql_where=sa.text("selected_file_id IS NOT NULL"),
            sqlite_where=sa.text("selected_file_id IS NOT NULL"),
        ),
        # 一週一個對話。欄位仍可為空只是相容舊資料：建立／移動／複製都要求週次
        # （見 teacher_judge_sessions 路由），週次本身也刪不掉。
        # 回收桶裡的對話不佔週次：那一週可以開新對話，還原時若已被佔用由服務層拒絕。
        sa.Index(
            "uq_teacher_judge_sessions_week",
            "teaching_class_week_id",
            unique=True,
            postgresql_where=sa.text(
                "teaching_class_week_id IS NOT NULL AND trashed_at IS NULL"
            ),
            sqlite_where=sa.text(
                "teaching_class_week_id IS NOT NULL AND trashed_at IS NULL"
            ),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    teaching_class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    teaching_class_week_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            # 不設 ondelete：週次有對話就刪不掉（NO ACTION 在語句結束才檢查，
            # 整個班級刪除時週次與對話會一起連帶刪除，不受影響）
            sa.ForeignKey(
                "teaching_class_weeks.id",
                name="fk_teacher_judge_sessions_week_id",
            ),
            nullable=True,
        ),
    )
    title: str = Field(max_length=255)
    # The sole authority for accepting new executions; old approved scripts
    # remain available to already accepted runs and historical queries.
    active_artifact_set_id: uuid.UUID | None = Field(default=None, sa_type=sa.Uuid)
    status: TeacherJudgeSessionStatus = Field(
        default=TeacherJudgeSessionStatus.active,
        sa_column=Column(
            sa.Enum(TeacherJudgeSessionStatus), nullable=False, index=True
        ),
    )
    selected_file_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teacher_judge_files.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    summary: str = Field(default="", sa_column=Column(sa.Text, nullable=False))
    # The boundary is persisted so a completed background summary is not
    # scheduled repeatedly, and a later boundary can never be overwritten by
    # an older worker that finishes out of order.
    summary_through_message_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(sa.Uuid, nullable=True),
    )
    summary_through_assistant_count: int = Field(
        default=0,
        sa_column=Column(sa.Integer, nullable=False, server_default="0"),
    )
    created_by: uuid.UUID | None = Field(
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
        sa_column=Column(sa.DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(sa.DateTime(timezone=True), nullable=False, onupdate=get_datetime_utc),
    )
    last_activity_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(sa.DateTime(timezone=True), nullable=False, index=True),
    )
    pinned_at: datetime | None = Field(
        default=None,
        sa_column=Column(sa.DateTime(timezone=True), nullable=True, index=True),
    )


class TeacherJudgeSessionMessage(SQLModel, table=True):
    __tablename__ = "teacher_judge_session_messages"
    __table_args__ = (
        sa.Index(
            "ix_teacher_judge_session_messages_session_created",
            "session_id",
            "created_at",
            "id",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    session_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teacher_judge_sessions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    role: TeacherJudgeMessageRole = Field(
        sa_column=Column(sa.Enum(TeacherJudgeMessageRole), nullable=False)
    )
    content: str = Field(sa_column=Column(sa.Text, nullable=False))
    message_type: TeacherJudgeMessageType = Field(
        default=TeacherJudgeMessageType.chat,
        sa_column=Column(sa.Enum(TeacherJudgeMessageType), nullable=False),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(sa.JSON, nullable=False)
    )
    created_by: uuid.UUID | None = Field(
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
        sa_column=Column(sa.DateTime(timezone=True), nullable=False, index=True),
    )


__all__ = [
    "TeacherJudgeMessageRole",
    "TeacherJudgeMessageType",
    "TeacherJudgeSession",
    "TeacherJudgeSessionMessage",
    "TeacherJudgeSessionStatus",
]
