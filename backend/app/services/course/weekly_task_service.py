"""Student-facing weekly teaching-class tasks and protected task files."""

from __future__ import annotations

import uuid
from pathlib import Path

from sqlmodel import Session, select

from app.core.i18n import t
from app.exceptions import NotFoundError
from app.models import TeachingClassTaskFile, TeachingClassWeek
from app.models.teacher_judge_session import TeacherJudgeSession
from app.models.teaching_class import PUBLISHED_WEEK_STATUSES
from app.schemas.course import (
    CourseAIAssignmentStudent,
    CourseWeeklyCheckpointStudent,
    CourseWeeklySourceDocumentStudent,
    CourseWeeklyTaskFileStudent,
    CourseWeeklyTaskStudent,
)
from app.services.course import ai_assignment_service, course_service
from app.services.teaching import class_schedule_service

TASK_FILE_ROOT = Path(__file__).resolve().parents[3] / "data" / "teaching-class-tasks"
VISIBLE_WEEK_STATUSES = PUBLISHED_WEEK_STATUSES


def _pdf_file(row: TeachingClassTaskFile) -> CourseWeeklyTaskFileStudent | None:
    if not row.filename.lower().endswith(".pdf") or not row.storage_key:
        return None
    return CourseWeeklyTaskFileStudent(id=row.id, filename=row.filename)


def list_student_weekly_tasks(
    session: Session,
    *,
    user_id: uuid.UUID,
    class_id: uuid.UUID,
) -> list[CourseWeeklyTaskStudent]:
    teaching_class = course_service.get_student_class_or_404(
        session,
        user_id=user_id,
        class_id=class_id,
    )

    # 只看老師有沒有發布，不看日期：上課日還沒到、班級已經結束的課次都列出來。
    # 一週可以上好幾次：每次上課各一筆，依上課日、上課時間排
    slot_rows = class_schedule_service.list_slots(session, teaching_class.id)
    slot_by_id = {row.id: row for row in slot_rows}
    weeks = sorted(
        session.exec(
            select(TeachingClassWeek).where(
                TeachingClassWeek.class_id == teaching_class.id,
                *course_service.published_week_filters(),
            )
        ).all(),
        key=lambda week: (
            week.session_date,
            slot_by_id[week.slot_id].start_time,
            week.week_number,
        ),
    )
    if not weeks:
        return []

    week_ids = [week.id for week in weeks]
    files = session.exec(
        select(TeachingClassTaskFile)
        .where(TeachingClassTaskFile.week_id.in_(week_ids))
        .order_by(TeachingClassTaskFile.filename)
    ).all()
    files_by_week: dict[uuid.UUID, list[CourseWeeklyTaskFileStudent]] = {}
    for row in files:
        public_file = _pdf_file(row)
        if public_file is not None:
            files_by_week.setdefault(row.week_id, []).append(public_file)

    assignments = ai_assignment_service.list_student_ai_assignments(
        session,
        user_id=user_id,
        class_id=class_id,
    )
    assignments_by_session = {
        assignment.session_id: assignment
        for assignment in assignments
        if assignment.session_id is not None
    }
    judge_sessions = session.exec(
        select(TeacherJudgeSession).where(
            TeacherJudgeSession.teaching_class_id == teaching_class.id,
            TeacherJudgeSession.teaching_class_week_id.in_(week_ids),
        )
    ).all()
    checkpoints_by_week: dict[uuid.UUID, list[CourseWeeklyCheckpointStudent]] = {}
    source_documents_by_week: dict[
        uuid.UUID, list[CourseWeeklySourceDocumentStudent]
    ] = {}
    reply_by_week: dict[uuid.UUID, CourseAIAssignmentStudent] = {}
    for judge_session in judge_sessions:
        week_id = judge_session.teaching_class_week_id
        if week_id is None:
            continue
        assignment = assignments_by_session.get(judge_session.id)
        # 不得繞過作業可見性檢查，從仍在編修的檢查表補回學生看不到的項目。
        if assignment is None:
            continue
        if assignment.teacher_reply:
            reply_by_week[week_id] = assignment
        if assignment.source_document is not None:
            source_documents_by_week.setdefault(week_id, []).append(
                CourseWeeklySourceDocumentStudent(
                    assignment_id=assignment.id,
                    **assignment.source_document.model_dump(),
                )
            )
        for item in assignment.items:
            checkpoints_by_week.setdefault(week_id, []).append(
                CourseWeeklyCheckpointStudent(
                    id=item.id,
                    task_id=judge_session.id,
                    assignment_id=assignment.id,
                    assignment_title=assignment.title,
                    check_available=assignment.check_available,
                    title=item.title,
                    description=item.description,
                    detectable=item.detectable,
                    order=item.order,
                    machine_node_key=item.machine_node_key,
                    latest_check=assignment.checkpoint_checks.get(item.id),
                )
            )

    return [
        CourseWeeklyTaskStudent(
            id=week.id,
            teaching_class_id=teaching_class.id,
            teaching_class_name=teaching_class.name,
            week_number=week.week_number,
            session_date=week.session_date,
            weekday=slot_by_id[week.slot_id].weekday,
            start_time=slot_by_id[week.slot_id].start_time,
            end_time=slot_by_id[week.slot_id].end_time,
            label_detail=class_schedule_service.meeting_slot(slot_rows, week.slot_id)[
                1
            ],
            title=week.title,
            files=files_by_week.get(week.id, []),
            source_documents=source_documents_by_week.get(week.id, []),
            checkpoints=sorted(
                checkpoints_by_week.get(week.id, []), key=lambda item: item.order
            ),
            teacher_reply=(
                reply_by_week[week.id].teacher_reply if week.id in reply_by_week else ""
            ),
            teacher_reply_at=(
                reply_by_week[week.id].teacher_reply_at
                if week.id in reply_by_week
                else None
            ),
        )
        for week in weeks
    ]


def get_student_weekly_task_pdf(
    session: Session,
    *,
    user_id: uuid.UUID,
    class_id: uuid.UUID,
    week_id: uuid.UUID,
    file_id: uuid.UUID,
) -> tuple[Path, str]:
    teaching_class = course_service.get_student_class_or_404(
        session,
        user_id=user_id,
        class_id=class_id,
    )
    week = session.get(TeachingClassWeek, week_id)
    task_file = session.get(TeachingClassTaskFile, file_id)
    if (
        week is None
        or week.class_id != teaching_class.id
        or week.status not in VISIBLE_WEEK_STATUSES
        # 與 published_week_filters 共用同一份條件：已發布但主題空白的週次
        # 學生看不到，PDF 入口也不能繞過這道檢查直接下載。
        or not week.title
        or task_file is None
        or task_file.week_id != week.id
        or not task_file.storage_key
        or not task_file.filename.lower().endswith(".pdf")
    ):
        raise NotFoundError(t("weekly_task.pdf_not_found"))

    root = TASK_FILE_ROOT.resolve()
    stored_path = (root / task_file.storage_key).resolve()
    if not stored_path.is_relative_to(root) or not stored_path.is_file():
        raise NotFoundError(t("weekly_task.pdf_not_found"))
    return stored_path, task_file.filename


__all__ = [
    "TASK_FILE_ROOT",
    "get_student_weekly_task_pdf",
    "list_student_weekly_tasks",
]
