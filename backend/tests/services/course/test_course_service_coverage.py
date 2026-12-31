"""Coverage tests for app.services.course.course_service (student class views)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import NotFoundError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassWeek,
    User,
    UserRole,
)
from app.services.course import course_service
from tests.utils.class_schedule import any_slot_id

OPENED_AT = datetime(2026, 8, 1, tzinfo=UTC)


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _user(session: Session, email: str, role: UserRole = UserRole.student) -> User:
    user = User(email=email, role=role, full_name=None, hashed_password="x")
    session.add(user)
    session.commit()
    return user


def _class(
    session: Session,
    *,
    owner_id: uuid.UUID,
    code: str,
    start_date: date,
    end_date: date,
    weekday: int,
    timezone: str = "Asia/Taipei",
    name: str = "Class",
    first_active_at: datetime | None = OPENED_AT,
    status: TeachingClassStatus = TeachingClassStatus.active,
    created_at: datetime | None = None,
) -> TeachingClass:
    item = TeachingClass(
        name=name,
        code=code,
        term="2026-1",
        location="Room A",
        owner_id=owner_id,
        start_date=start_date,
        end_date=end_date,
        timezone=timezone,
        status=status,
        first_active_at=first_active_at,
    )
    if created_at is not None:
        item.created_at = created_at
    session.add(item)
    session.flush()
    _slot(session, item, weekday, time(9), time(11))
    session.commit()
    return item


def _slot(
    session: Session, item: TeachingClass, weekday: int, start: time, end: time
) -> None:
    session.add(
        TeachingClassScheduleSlot(
            class_id=item.id, weekday=weekday, start_time=start, end_time=end
        )
    )


def _enroll(session: Session, teaching_class: TeachingClass, user: User) -> None:
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=user.id))
    session.commit()


def _term_class(session: Session, owner: User, code: str, **kwargs) -> TeachingClass:
    return _class(
        session,
        owner_id=owner.id,
        code=code,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=0,
        **kwargs,
    )


# ── Which classes a student can see ────────────────────────────────────────


def test_list_student_classes_newest_first_and_only_opened(session: Session) -> None:
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    older = _term_class(
        session, teacher, "older", name="Linux", created_at=datetime(2026, 7, 1, tzinfo=UTC)
    )
    newer = _term_class(
        session, teacher, "newer", name="Network", created_at=datetime(2026, 7, 20, tzinfo=UTC)
    )
    not_opened = _term_class(
        session,
        teacher,
        "planning",
        first_active_at=None,
        status=TeachingClassStatus.provisioning,
    )
    not_enrolled = _term_class(session, teacher, "other")
    for item in (older, newer, not_opened):
        _enroll(session, item, student)

    rows = course_service.list_student_classes(session, user_id=student.id)
    assert [(row.id, row.title) for row in rows] == [
        (newer.id, "Network"),
        (older.id, "Linux"),
    ]
    assert not_enrolled.id not in {row.id for row in rows}


def _week(
    session: Session,
    teaching_class: TeachingClass,
    *,
    status: str = "published",
    title: str = "Week one",
    week_number: int = 1,
) -> TeachingClassWeek:
    week = TeachingClassWeek(
        class_id=teaching_class.id,
        # 每次上課都掛在班級的某個時段上；這裡不在意是哪一段
        slot_id=any_slot_id(session, teaching_class.id),
        week_number=week_number,
        session_date=date(2026, 8, 3),
        title=title,
        status=status,
    )
    session.add(week)
    session.commit()
    return week


def test_published_week_opens_the_class_to_students_whatever_its_status(
    session: Session,
) -> None:
    """老師發布任一週之後，名單上的學生就看得到這門課，不必等機器建好。

    班級還在準備、送審中，或在第一次可上課之前就到期封存，都一樣看得到。
    """
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    visible = []
    for index, status in enumerate(
        (
            TeachingClassStatus.planning,
            TeachingClassStatus.provisioning,
            TeachingClassStatus.archived,
        )
    ):
        item = _term_class(
            session, teacher, f"c{index}", first_active_at=None, status=status
        )
        _week(session, item)
        _enroll(session, item, student)
        visible.append(item.id)

    rows = course_service.list_student_classes(session, user_id=student.id)
    assert {row.id for row in rows} == set(visible)
    assert course_service.has_student_classes(session, user_id=student.id) is True
    for class_id in visible:
        found = course_service.get_student_class_or_404(
            session, user_id=student.id, class_id=class_id
        )
        assert found.id == class_id


def test_unpublished_weeks_do_not_open_the_class(session: Session) -> None:
    """草稿週次、沒有主題的週次不算發布：學生端本來就看不到這種週次。"""
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    drafted = _term_class(session, teacher, "draft", first_active_at=None)
    _week(session, drafted, status="draft")
    untitled = _term_class(session, teacher, "untitled", first_active_at=None)
    _week(session, untitled, title="")
    # 別的班級發布的週次不會讓這個班級跟著開放
    other = _term_class(session, teacher, "other", first_active_at=None)
    _week(session, other)
    for item in (drafted, untitled):
        _enroll(session, item, student)

    assert course_service.list_student_classes(session, user_id=student.id) == []
    assert course_service.has_student_classes(session, user_id=student.id) is False
    for item in (drafted, untitled, other):
        with pytest.raises(NotFoundError):
            course_service.get_student_class_or_404(
                session, user_id=student.id, class_id=item.id
            )


def test_has_student_classes_follows_the_roster_not_the_account_role(
    session: Session,
) -> None:
    """有沒有修課只看名單：老師在別人班上修課一樣算，自己開的班不算。"""
    owner = _user(session, "t@example.edu", UserRole.teacher)
    colleague = _user(session, "c@example.edu", UserRole.teacher)
    opened = _term_class(session, owner, "opened")
    not_opened = _term_class(session, owner, "planning", first_active_at=None)

    assert course_service.has_student_classes(session, user_id=colleague.id) is False
    _enroll(session, not_opened, colleague)
    # 還沒開放給學生的班級，課程頁上也看不到
    assert course_service.has_student_classes(session, user_id=colleague.id) is False
    _enroll(session, opened, colleague)
    assert course_service.has_student_classes(session, user_id=colleague.id) is True
    # 開班老師自己那一列（老師也要一套機器）不是修課
    session.add(
        TeachingClassStudent(
            class_id=opened.id, user_id=owner.id, status=INSTRUCTOR_ENROLLMENT_STATUS
        )
    )
    session.commit()
    assert course_service.has_student_classes(session, user_id=owner.id) is False


def test_opened_class_stays_visible_after_its_status_changes(session: Session) -> None:
    """補機器、部分失敗或封存都不會讓學生的課消失。"""
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    for index, status in enumerate(
        (
            TeachingClassStatus.provisioning,
            TeachingClassStatus.partial_failed,
            TeachingClassStatus.archived,
        )
    ):
        _enroll(session, _term_class(session, teacher, f"c{index}", status=status), student)

    assert len(course_service.list_student_classes(session, user_id=student.id)) == 3


def test_list_student_classes_marks_archived_and_expired_as_ended(
    session: Session,
) -> None:
    """封存的班級、結束日已過的班級要標 ended；結束日當天還沒結束。

    到期判斷用班級時區：2026-08-31 16:00 UTC 已是台北時間的 9 月 1 日，
    對結束日 8 月 31 日的班級就算結束；15:59 UTC 還在 8 月 31 日，不算。
    """
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    archived = _term_class(
        session,
        teacher,
        "archived",
        status=TeachingClassStatus.archived,
    )
    expired = _class(
        session,
        owner_id=teacher.id,
        code="expired",
        start_date=date(2026, 8, 1),
        end_date=date(2026, 8, 31),
        weekday=0,
    )
    ending_today = _class(
        session,
        owner_id=teacher.id,
        code="ending-today",
        start_date=date(2026, 8, 1),
        end_date=date(2026, 9, 1),
        weekday=0,
    )
    ongoing = _term_class(session, teacher, "ongoing")
    for item in (archived, expired, ending_today, ongoing):
        _enroll(session, item, student)

    rows = course_service.list_student_classes(
        session,
        user_id=student.id,
        now=datetime(2026, 8, 31, 16, 0, tzinfo=UTC),
    )
    by_class = {row.id: row.ended for row in rows}
    assert by_class[archived.id] is True
    assert by_class[expired.id] is True
    assert by_class[ending_today.id] is False
    assert by_class[ongoing.id] is False

    # 還沒跨過班級時區的午夜時，結束日當天不算已結束
    rows = course_service.list_student_classes(
        session,
        user_id=student.id,
        now=datetime(2026, 8, 31, 15, 59, tzinfo=UTC),
    )
    assert {row.id: row.ended for row in rows}[expired.id] is False

    detail = course_service.get_student_class_detail(
        session,
        user_id=student.id,
        class_id=archived.id,
        now=datetime(2026, 9, 1, tzinfo=UTC),
    )
    assert detail.ended is True
    detail = course_service.get_student_class_detail(
        session,
        user_id=student.id,
        class_id=ongoing.id,
        now=datetime(2026, 9, 1, tzinfo=UTC),
    )
    assert detail.ended is False


def test_get_student_class_guards(session: Session) -> None:
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    outsider = _user(session, "o@example.edu")
    opened = _term_class(session, teacher, "opened", name="Linux")
    not_opened = _term_class(session, teacher, "planning", first_active_at=None)
    _enroll(session, opened, student)
    _enroll(session, not_opened, student)

    found = course_service.get_student_class_or_404(
        session, user_id=student.id, class_id=opened.id
    )
    assert found.id == opened.id
    detail = course_service.get_student_class_detail(
        session, user_id=student.id, class_id=opened.id
    )
    assert (detail.id, detail.title) == (opened.id, "Linux")

    for user_id, class_id in (
        (student.id, uuid.uuid4()),  # 不存在
        (student.id, not_opened.id),  # 還沒開放給學生
        (outsider.id, opened.id),  # 不在名單上
    ):
        with pytest.raises(NotFoundError):
            course_service.get_student_class_or_404(
                session, user_id=user_id, class_id=class_id
            )

    enrollment = session.get(TeachingClassStudent, _enrollment_id(session, opened, student))
    assert enrollment is not None
    enrollment.status = "removed"
    session.add(enrollment)
    session.commit()
    with pytest.raises(NotFoundError):
        course_service.get_student_class_detail(
            session, user_id=student.id, class_id=opened.id
        )


def _enrollment_id(
    session: Session, teaching_class: TeachingClass, user: User
) -> uuid.UUID:
    from sqlmodel import select

    return session.exec(
        select(TeachingClassStudent.id).where(
            TeachingClassStudent.class_id == teaching_class.id,
            TeachingClassStudent.user_id == user.id,
        )
    ).one()


# ── Schedule ───────────────────────────────────────────────────────────────


def test_list_student_schedule_states(session: Session) -> None:
    teacher = _user(session, "t@example.edu", UserRole.teacher)
    student = _user(session, "s@example.edu")
    today = date(2026, 8, 26)
    # 00:00 UTC == 08:00 Asia/Taipei: before a 09:00 session today.
    morning = datetime(2026, 8, 26, 0, 0, tzinfo=UTC)

    later_cls = _class(
        session,
        owner_id=teacher.id,
        code="later",
        start_date=today - timedelta(days=7),
        end_date=today + timedelta(days=30),
        weekday=today.weekday(),
        name="Later",
    )
    # Ends today; its weekday was yesterday, so next session is past end_date
    # and the schedule falls back to the most recent session.
    past_cls = _class(
        session,
        owner_id=teacher.id,
        code="past",
        start_date=today - timedelta(days=30),
        end_date=today,
        weekday=(today.weekday() - 1) % 7,
    )
    # Term has not started yet → skipped.
    future_cls = _class(
        session,
        owner_id=teacher.id,
        code="future",
        start_date=today + timedelta(days=10),
        end_date=today + timedelta(days=60),
        weekday=today.weekday(),
    )
    # Unknown timezone + owner without a user row → teacher fallback text.
    orphan_cls = _class(
        session,
        owner_id=uuid.uuid4(),
        code="orphan",
        start_date=today - timedelta(days=7),
        end_date=today + timedelta(days=30),
        weekday=today.weekday(),
        timezone="Not/AZone",
    )
    # Opened once but no longer active (re-provisioning) → not on the schedule.
    paused_cls = _class(
        session,
        owner_id=teacher.id,
        code="paused",
        start_date=today - timedelta(days=7),
        end_date=today + timedelta(days=30),
        weekday=today.weekday(),
        status=TeachingClassStatus.provisioning,
    )
    # Active but never recorded as opened → students do not see it yet.
    unopened_cls = _class(
        session,
        owner_id=teacher.id,
        code="unopened",
        start_date=today - timedelta(days=7),
        end_date=today + timedelta(days=30),
        weekday=today.weekday(),
        first_active_at=None,
    )
    for cls in (later_cls, past_cls, future_cls, orphan_cls, paused_cls, unopened_cls):
        _enroll(session, cls, student)

    rows = course_service.list_student_schedule(
        session, user_id=student.id, now=morning
    )
    by_class = {row.id: row for row in rows}
    assert set(by_class) == {later_cls.id, orphan_cls.id, past_cls.id}
    assert by_class[later_cls.id].title == "Later"
    assert by_class[later_cls.id].state == "later"
    assert by_class[later_cls.id].location == "Room A"
    assert by_class[orphan_cls.id].state == "later"
    assert by_class[past_cls.id].state == "available"
    assert by_class[past_cls.id].session_date == today - timedelta(days=1)
    assert by_class[later_cls.id].teacher == "t@example.edu"
    assert by_class[orphan_cls.id].teacher not in {"", "t@example.edu"}

    # 04:00 UTC == 12:00 Asia/Taipei: today's session already ended.
    afternoon = datetime(2026, 8, 26, 4, 0, tzinfo=UTC)
    rows = course_service.list_student_schedule(
        session, user_id=student.id, now=afternoon
    )
    states = {row.id: row.state for row in rows}
    assert states[later_cls.id] == "ended"

    # 02:00 UTC == 10:00 Asia/Taipei: in session.
    rows = course_service.list_student_schedule(
        session, user_id=student.id, now=datetime(2026, 8, 26, 2, 0, tzinfo=UTC)
    )
    assert {row.id: row.state for row in rows}[later_cls.id] == "now"
    assert rows[0].state == "now"

    # No enrolled class at all: nothing to look up, empty schedule.
    stranger = _user(session, "x@example.edu")
    assert (
        course_service.list_student_schedule(session, user_id=stranger.id, now=morning)
        == []
    )


def test_list_student_schedule_returns_class_timezone(session: Session) -> None:
    teacher = _user(session, "tz-t@example.edu", UserRole.teacher)
    student = _user(session, "tz-s@example.edu")
    today = date(2026, 8, 26)
    tokyo_cls = _class(
        session,
        owner_id=teacher.id,
        code="tokyo",
        start_date=today - timedelta(days=7),
        end_date=today + timedelta(days=30),
        weekday=today.weekday(),
        timezone="Asia/Tokyo",
    )
    _enroll(session, tokyo_cls, student)

    # 00:00 UTC 是東京 09:00（上課開始）、台北 08:00
    (row,) = course_service.list_student_schedule(
        session, user_id=student.id, now=datetime(2026, 8, 26, 0, 0, tzinfo=UTC)
    )
    assert row.timezone == "Asia/Tokyo"
    assert row.start_at == datetime(2026, 8, 26, 0, 0, tzinfo=UTC)


def test_schedule_of_a_class_meeting_twice_a_week_follows_the_nearest_meeting(
    session: Session,
) -> None:
    """一週上兩次、時間不同：顯示的是離現在最近的那一次，用它自己的時間。"""
    teacher = _user(session, "t2@example.edu", UserRole.teacher)
    student = _user(session, "s2@example.edu")
    wednesday = date(2026, 8, 26)
    # 週三 09:00–11:00（_class 預設）加上週五 14:00–16:00
    twice = _class(
        session,
        owner_id=teacher.id,
        code="twice",
        start_date=wednesday - timedelta(days=7),
        end_date=wednesday + timedelta(days=30),
        weekday=wednesday.weekday(),
    )
    _slot(session, twice, (wednesday.weekday() + 2) % 7, time(14), time(16))
    session.commit()
    _enroll(session, twice, student)

    def at(day: date, hour: int) -> tuple:
        now = datetime.combine(day, time(hour), tzinfo=ZoneInfo("Asia/Taipei"))
        (row,) = course_service.list_student_schedule(
            session, user_id=student.id, now=now.astimezone(UTC)
        )
        taipei = ZoneInfo("Asia/Taipei")
        return (
            row.state,
            row.session_date,
            row.start_at.astimezone(taipei).hour,
            row.end_at.astimezone(taipei).hour,
        )

    friday = wednesday + timedelta(days=2)
    assert at(wednesday, 8) == ("later", wednesday, 9, 11)
    assert at(wednesday, 12) == ("ended", wednesday, 9, 11)
    # 週四沒課：下一次是週五下午那一段
    assert at(wednesday + timedelta(days=1), 10) == ("available", friday, 14, 16)
    assert at(friday, 15) == ("now", friday, 14, 16)
