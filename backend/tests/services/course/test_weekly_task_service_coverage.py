"""Coverage tests for app.services.course.weekly_task_service guard branches."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import NotFoundError
from app.models import (
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassTaskFile,
    TeachingClassWeek,
)
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_session import TeacherJudgeSession
from app.services.course import ai_assignment_service, weekly_task_service


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _linked(
    session: Session, *, enrolled: bool = True
) -> tuple[uuid.UUID, TeachingClass]:
    """一個已開放給學生的班級，以及（預設）在名單上的學生。"""
    student_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux A",
        code=f"c-{uuid.uuid4().hex[:6]}",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    session.add(teaching_class)
    _slot(session, teaching_class, 1, time(9), time(11))
    if enrolled:
        session.add(
            TeachingClassStudent(class_id=teaching_class.id, user_id=student_id)
        )
    session.commit()
    return student_id, teaching_class


def _slot(
    session: Session, teaching_class: TeachingClass, weekday: int, start: time, end: time
) -> TeachingClassScheduleSlot:
    slot = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=weekday, start_time=start, end_time=end
    )
    session.add(slot)
    session.flush()
    return slot


def _week(
    session: Session, teaching_class: TeachingClass, **kwargs: Any
) -> TeachingClassWeek:
    """一次上課；沒指定 ``slot_id`` 就掛在班級的第一個時段（週二上午）。"""
    values: dict[str, Any] = {
        "class_id": teaching_class.id,
        "slot_id": session.exec(
            select(TeachingClassScheduleSlot.id)
            .where(TeachingClassScheduleSlot.class_id == teaching_class.id)
            .order_by(TeachingClassScheduleSlot.weekday)
        ).first(),
        "week_number": 1,
        "session_date": date(2026, 8, 25),
        "title": "Week one",
        "status": "published",
    }
    values.update(kwargs)
    week = TeachingClassWeek(**values)
    session.add(week)
    session.commit()
    return week


def test_list_hides_the_class_without_enrollment_and_skips_draft_weeks(
    session: Session,
) -> None:
    student_id, teaching_class = _linked(session, enrolled=False)
    with pytest.raises(NotFoundError):
        weekly_task_service.list_student_weekly_tasks(
            session, user_id=student_id, class_id=teaching_class.id
        )

    student_id, teaching_class = _linked(session)
    _week(session, teaching_class, status="draft")
    assert (
        weekly_task_service.list_student_weekly_tasks(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )


def test_published_week_is_readable_whenever_the_class_runs(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每週內容不看時間：班級還沒上線過、甚至已經到期封存，發布的那一週照樣看得到。"""
    monkeypatch.setattr(weekly_task_service, "TASK_FILE_ROOT", tmp_path)
    student_id, teaching_class = _linked(session)
    teaching_class.first_active_at = None
    teaching_class.status = TeachingClassStatus.archived
    # 上課日期早就過了
    teaching_class.start_date = date(2025, 3, 3)
    teaching_class.end_date = date(2025, 3, 7)
    session.add(teaching_class)
    week = _week(session, teaching_class, session_date=date(2025, 3, 4))
    handout = TeachingClassTaskFile(
        week_id=week.id, filename="handout.pdf", storage_key="handout.task"
    )
    session.add(handout)
    session.commit()
    (tmp_path / "handout.task").write_bytes(b"%PDF-1.4")

    rows = weekly_task_service.list_student_weekly_tasks(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert [(row.id, row.title) for row in rows] == [(week.id, "Week one")]
    assert [f.filename for f in rows[0].files] == ["handout.pdf"]
    stored, filename = weekly_task_service.get_student_weekly_task_pdf(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        week_id=week.id,
        file_id=handout.id,
    )
    assert (stored, filename) == ((tmp_path / "handout.task").resolve(), "handout.pdf")


def test_published_week_without_title_is_hidden_and_its_pdf_is_unreachable(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已發布但主題空白的週次學生看不到：清單不列，PDF 入口也不能直接下載。"""
    monkeypatch.setattr(weekly_task_service, "TASK_FILE_ROOT", tmp_path)
    student_id, teaching_class = _linked(session)
    week = _week(session, teaching_class, title="")
    handout = TeachingClassTaskFile(
        week_id=week.id, filename="handout.pdf", storage_key="handout.task"
    )
    session.add(handout)
    session.commit()
    (tmp_path / "handout.task").write_bytes(b"%PDF-1.4")

    assert (
        weekly_task_service.list_student_weekly_tasks(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )
    with pytest.raises(NotFoundError):
        weekly_task_service.get_student_weekly_task_pdf(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            week_id=week.id,
            file_id=handout.id,
        )


def test_list_filters_files_and_handles_bare_judge_sessions(session: Session) -> None:
    student_id, teaching_class = _linked(session)
    week = _week(session, teaching_class)
    session.add(
        TeachingClassTaskFile(week_id=week.id, filename="notes.docx", storage_key="a")
    )
    session.add(
        TeachingClassTaskFile(week_id=week.id, filename="draft.pdf", storage_key=None)
    )
    session.add(
        TeachingClassTaskFile(week_id=week.id, filename="Guide.PDF", storage_key="g")
    )
    # Judge session with no selected file and no approved assignment → no checkpoints.
    session.add(
        TeacherJudgeSession(
            teaching_class_id=teaching_class.id,
            teaching_class_week_id=week.id,
            title="Bare",
        )
    )
    # 沒有綁週次、但腳本已核准且已生效的對話：真的寫進資料庫，學生端仍看不到。
    weekless = TeacherJudgeSession(
        teaching_class_id=teaching_class.id,
        teaching_class_week_id=None,
        title="Weekless",
        active_artifact_set_id=uuid.uuid4(),
    )
    session.add(weekless)
    session.flush()
    session.add(
        TeacherJudgeScriptArtifact(
            teaching_class_id=teaching_class.id,
            session_id=weekless.id,
            artifact_set_id=weekless.active_artifact_set_id,
            target_node_key="web",
            name="Weekless task",
            template_key="linux",
            rubric_snapshot_json={
                "items": [{"id": "service", "title": "服務", "detectable": "auto"}]
            },
            script_content="print('{}')",
            status=TeacherJudgeScriptStatus.approved,
        )
    )
    session.commit()

    assert (
        ai_assignment_service.list_student_ai_assignments(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )
    rows = weekly_task_service.list_student_weekly_tasks(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )
    assert len(rows) == 1
    assert [f.filename for f in rows[0].files] == ["Guide.PDF"]
    assert rows[0].checkpoints == []


def test_get_pdf_guards_and_success(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weekly_task_service, "TASK_FILE_ROOT", tmp_path)
    student_id, teaching_class = _linked(session)
    week = _week(session, teaching_class)
    good = TeachingClassTaskFile(
        week_id=week.id, filename="guide.pdf", storage_key="guide.task"
    )
    missing_on_disk = TeachingClassTaskFile(
        week_id=week.id, filename="gone.pdf", storage_key="gone.task"
    )
    traversal = TeachingClassTaskFile(
        week_id=week.id, filename="evil.pdf", storage_key="../evil.task"
    )
    for row in (good, missing_on_disk, traversal):
        session.add(row)
    session.commit()
    (tmp_path / "guide.task").write_bytes(b"%PDF-1.4")
    (tmp_path.parent / "evil.task").write_bytes(b"%PDF-1.4")

    stored, filename = weekly_task_service.get_student_weekly_task_pdf(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        week_id=week.id,
        file_id=good.id,
    )
    assert stored == (tmp_path / "guide.task").resolve()
    assert filename == "guide.pdf"

    # Metadata guard: unknown week.
    with pytest.raises(NotFoundError):
        weekly_task_service.get_student_weekly_task_pdf(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            week_id=uuid.uuid4(),
            file_id=good.id,
        )
    # Filesystem guards: missing file and path traversal.
    for row in (missing_on_disk, traversal):
        with pytest.raises(NotFoundError):
            weekly_task_service.get_student_weekly_task_pdf(
                session,
                user_id=student_id,
                class_id=teaching_class.id,
                week_id=week.id,
                file_id=row.id,
            )

    # Authorization guards: files exist on disk, but belong to another class,
    # a draft week, or a different week of the same class.
    _other_student_id, other_class = _linked(session)
    other_week = _week(session, other_class, week_number=2, title="Other class week")
    other_file = TeachingClassTaskFile(
        week_id=other_week.id, filename="other.pdf", storage_key="other.task"
    )
    session.add(other_file)
    draft_week = _week(
        session,
        teaching_class,
        week_number=2,
        session_date=date(2026, 9, 1),
        title="Draft week",
        status="draft",
    )
    draft_file = TeachingClassTaskFile(
        week_id=draft_week.id, filename="draft.pdf", storage_key="draft.task"
    )
    session.add(draft_file)
    other_own_week = _week(
        session,
        teaching_class,
        week_number=3,
        session_date=date(2026, 9, 8),
        title="Second week",
    )
    other_own_file = TeachingClassTaskFile(
        week_id=other_own_week.id,
        filename="second.pdf",
        storage_key="second.task",
    )
    session.add(other_own_file)
    session.commit()
    for storage_key in ("other.task", "draft.task", "second.task"):
        (tmp_path / storage_key).write_bytes(b"%PDF-1.4")

    with pytest.raises(NotFoundError):
        weekly_task_service.get_student_weekly_task_pdf(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            week_id=other_week.id,
            file_id=other_file.id,
        )
    with pytest.raises(NotFoundError):
        weekly_task_service.get_student_weekly_task_pdf(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            week_id=draft_week.id,
            file_id=draft_file.id,
        )
    with pytest.raises(NotFoundError):
        weekly_task_service.get_student_weekly_task_pdf(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            week_id=week.id,
            file_id=other_own_file.id,
        )


def test_tasks_of_a_class_meeting_twice_a_week_come_in_meeting_order(
    session: Session,
) -> None:
    """一週上兩次：同一週的兩次各一筆，依上課日排，並帶著自己的星期與時間。"""
    student_id, teaching_class = _linked(session)
    thursday = _slot(session, teaching_class, 3, time(14), time(16))
    # 2026-08-25 是週二、08-27 是週四，同屬第 1 週；故意先建週四那一次
    _week(
        session,
        teaching_class,
        slot_id=thursday.id,
        session_date=date(2026, 8, 27),
        title="Thursday lab",
    )
    _week(session, teaching_class, title="Tuesday lecture")

    tasks = weekly_task_service.list_student_weekly_tasks(
        session, user_id=student_id, class_id=teaching_class.id
    )

    assert [
        (task.title, task.week_number, task.weekday, task.start_time, task.label_detail)
        for task in tasks
    ] == [
        ("Tuesday lecture", 1, 1, time(9), "weekday"),
        ("Thursday lab", 1, 3, time(14), "weekday"),
    ]
    assert tasks[1].end_time == time(16)


def test_tasks_of_a_once_a_week_class_are_labelled_by_week_only(
    session: Session,
) -> None:
    student_id, teaching_class = _linked(session)
    _week(session, teaching_class)

    (task,) = weekly_task_service.list_student_weekly_tasks(
        session, user_id=student_id, class_id=teaching_class.id
    )

    assert task.label_detail == "week"


def test_two_meetings_on_the_same_day_are_ordered_by_start_time(
    session: Session,
) -> None:
    student_id, teaching_class = _linked(session)
    afternoon = _slot(session, teaching_class, 1, time(14), time(16))
    _week(session, teaching_class, slot_id=afternoon.id, title="Afternoon")
    _week(session, teaching_class, title="Morning")

    tasks = weekly_task_service.list_student_weekly_tasks(
        session, user_id=student_id, class_id=teaching_class.id
    )

    assert [(task.title, task.label_detail) for task in tasks] == [
        ("Morning", "weekday_time"),
        ("Afternoon", "weekday_time"),
    ]
