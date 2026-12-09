"""Teacher Judge managed script artifact model."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlmodel import Column, Field

from .base import get_datetime_utc
from .trash import Trashable


class TeacherJudgeScriptStatus(str, enum.Enum):
    draft = "draft"
    review_failed = "review_failed"
    reviewed = "reviewed"
    approved = "approved"
    archived = "archived"


class TeacherJudgeScriptSource(str, enum.Enum):
    ai_generated = "ai_generated"
    regenerated = "regenerated"


class TeacherJudgeScriptLanguage(str, enum.Enum):
    python = "python"
    shell = "shell"
    bat = "bat"


class TeacherJudgeScriptArtifact(Trashable, table=True):
    """Reusable managed script generated from a rubric analysis snapshot."""

    __tablename__ = "teacher_judge_script_artifacts"
    __table_args__ = (
        # 選填的 session／來源檔案必須屬於同一個班級（複合外鍵；刪除時由單欄外鍵 SET NULL）
        sa.ForeignKeyConstraint(
            ["session_id", "teaching_class_id"],
            ["teacher_judge_sessions.id", "teacher_judge_sessions.teaching_class_id"],
            name="fk_teacher_judge_artifacts_session_same_class",
        ),
        sa.ForeignKeyConstraint(
            ["source_file_id", "teaching_class_id"],
            ["teacher_judge_files.id", "teacher_judge_files.teaching_class_id"],
            name="fk_teacher_judge_artifacts_file_same_class",
        ),
        sa.Index(
            "ix_teacher_judge_script_artifacts_class_status",
            "teaching_class_id",
            "status",
        ),
        sa.Index(
            "ix_teacher_judge_script_artifacts_class_created",
            "teaching_class_id",
            "created_at",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    artifact_set_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(sa.Uuid, nullable=True, index=True),
    )
    target_node_key: str | None = Field(
        default=None,
        sa_column=Column(sa.String(80), nullable=True, index=True),
    )
    source_analysis_revision: int | None = Field(default=None)
    teaching_class_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teaching_classes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    session_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teacher_judge_sessions.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    name: str = Field(max_length=255)
    template_key: str = Field(max_length=50, index=True)
    rubric_snapshot_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(sa.JSON, nullable=False),
    )
    source_file_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("teacher_judge_files.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    source_file_snapshot_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(sa.JSON, nullable=False),
    )
    script_language: TeacherJudgeScriptLanguage = Field(
        default=TeacherJudgeScriptLanguage.python,
        sa_column=Column(
            sa.Enum(TeacherJudgeScriptLanguage),
            nullable=False,
            default=TeacherJudgeScriptLanguage.python,
        ),
    )
    script_content: str = Field(sa_column=Column(sa.Text, nullable=False))
    source: TeacherJudgeScriptSource = Field(
        default=TeacherJudgeScriptSource.ai_generated,
        sa_column=Column(
            sa.Enum(TeacherJudgeScriptSource),
            nullable=False,
            default=TeacherJudgeScriptSource.ai_generated,
        ),
    )
    version: int = Field(default=1)
    status: TeacherJudgeScriptStatus = Field(
        default=TeacherJudgeScriptStatus.draft,
        sa_column=Column(
            sa.Enum(TeacherJudgeScriptStatus),
            nullable=False,
            default=TeacherJudgeScriptStatus.draft,
            index=True,
        ),
    )
    policy_check_result_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(sa.JSON, nullable=False),
    )
    ai_review_result_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(sa.JSON, nullable=False),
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
    approved_by: uuid.UUID | None = Field(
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
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(sa.DateTime(timezone=True), nullable=False, onupdate=get_datetime_utc),
    )
    approved_at: datetime | None = Field(
        default=None,
        sa_column=Column(sa.DateTime(timezone=True), nullable=True),
    )


__all__ = [
    "TeacherJudgeScriptArtifact",
    "TeacherJudgeScriptLanguage",
    "TeacherJudgeScriptSource",
    "TeacherJudgeScriptStatus",
]
