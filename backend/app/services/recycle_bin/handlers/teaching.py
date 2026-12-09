"""回收桶：教學環境、環境文件、班級的課程教材。"""

from __future__ import annotations

import uuid

from sqlmodel import Session

from app.models import (
    CourseEnvironment,
    CourseEnvironmentFile,
    TeachingClass,
    TeachingClassTaskFile,
    TeachingClassWeek,
)
from app.models.trash import get_with_trashed
from app.services.course_environment import environment_service
from app.services.recycle_bin.core import TrashKind
from app.services.recycle_bin.rows import RowTrashHandler
from app.services.teaching import class_lifecycle_service


class CourseEnvironmentHandler(RowTrashHandler[CourseEnvironment]):
    kind = TrashKind.course_environment
    model = CourseEnvironment

    def describe(
        self, session: Session, row: CourseEnvironment
    ) -> tuple[str, str | None]:
        return row.name, None

    def hard_delete(
        self, session: Session, row: CourseEnvironment, *, actor_id: uuid.UUID | None
    ) -> None:
        environment_service.purge_environment(session, row)


class CourseEnvironmentFileHandler(RowTrashHandler[CourseEnvironmentFile]):
    kind = TrashKind.course_environment_file
    model = CourseEnvironmentFile

    def describe(
        self, session: Session, row: CourseEnvironmentFile
    ) -> tuple[str, str | None]:
        # 環境本身也可能在回收桶裡
        environment = get_with_trashed(session, CourseEnvironment, row.environment_id)
        return row.filename, environment.name if environment is not None else None

    def hard_delete(
        self,
        session: Session,
        row: CourseEnvironmentFile,
        *,
        actor_id: uuid.UUID | None,
    ) -> None:
        environment_service.purge_file(session, row)


class ClassWeekFileHandler(RowTrashHandler[TeachingClassTaskFile]):
    """老師放在課次底下的教材；補充說明是「班級名稱 · 上課日期」。"""

    kind = TrashKind.class_week_file
    model = TeachingClassTaskFile

    def describe(
        self, session: Session, row: TeachingClassTaskFile
    ) -> tuple[str, str | None]:
        week = session.get(TeachingClassWeek, row.week_id)
        if week is None:
            return row.filename, None
        teaching_class = session.get(TeachingClass, week.class_id)
        day = week.session_date.isoformat()
        if teaching_class is None:
            return row.filename, day
        return row.filename, f"{teaching_class.name} · {day}"

    def hard_delete(
        self,
        session: Session,
        row: TeachingClassTaskFile,
        *,
        actor_id: uuid.UUID | None,
    ) -> None:
        class_lifecycle_service.purge_task_file(session, row)


__all__ = [
    "ClassWeekFileHandler",
    "CourseEnvironmentFileHandler",
    "CourseEnvironmentHandler",
]
