"""學生端的課程視圖：學生的「課程」就是他修的班級。

名單上的學生在兩種情況下看得到這門課，成立一種就夠：老師發布了任何一週的
內容，或班級第一次進入「可以上課」（``TeachingClass.first_active_at`` 有值）。
每週內容不看時間：不必等機器建好，班級到期、封存之後也照樣看得到；之後班級
狀態怎麼變（補機器、部分失敗、封存）都不影響可見性。以前另外有一層「學習
路徑」當發布開關與識別碼，2026-11-28 已整套移除。
"""

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy as sa
from sqlmodel import Session, col, select
from sqlmodel.sql.expression import SelectOfScalar

from app.core.i18n import t
from app.domain import class_schedule
from app.exceptions import NotFoundError
from app.models import (
    TeachingClass,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassWeek,
    User,
)
from app.models.teaching_class import PUBLISHED_WEEK_STATUSES
from app.schemas.course import CourseClassStudent, CourseScheduleStudent
from app.services.teaching import class_schedule_service

_SESSION_STATE_LABELS = {
    "available": "可課後練習",
    "later": "今天稍後",
    "now": "正在上課",
    "ended": "今天已結束",
}


def published_week_filters() -> tuple[sa.ColumnElement[bool], ...]:
    """學生看得到的週次：老師發布了，而且填了主題。

    每週任務清單、課堂提醒與「這門課開放給學生了沒」共用這一份條件；各寫各的
    話，會出現課程看得到、點進去卻一週都沒有（或反過來）的落差。這裡沒有任何
    日期條件，是刻意的：上課日還沒到、班級已經結束，發布的內容都看得到。
    """
    return (
        col(TeachingClassWeek.status).in_(PUBLISHED_WEEK_STATUSES),
        col(TeachingClassWeek.title) != "",
    )


def _student_classes(user_id: uuid.UUID) -> SelectOfScalar[TeachingClass]:
    """這位學生看得到的班級：已開放給學生，而且他在名單上有效修課。

    「已開放」＝老師發布過任何一週，或班級曾經可以上課。只看後者的話，在上線
    之前就到期封存的班級（只上一次的課、日期填在過去）學生永遠看不到內容。
    """
    has_published_week = (
        select(TeachingClassWeek.id)
        .where(
            TeachingClassWeek.class_id == TeachingClass.id,
            *published_week_filters(),
        )
        .exists()
    )
    return (
        select(TeachingClass)
        .join(
            TeachingClassStudent,
            col(TeachingClassStudent.class_id) == TeachingClass.id,
        )
        .where(
            sa.or_(
                col(TeachingClass.first_active_at).is_not(None),
                has_published_week,
            ),
            TeachingClassStudent.user_id == user_id,
            TeachingClassStudent.status == "active",
        )
    )


def list_student_classes(
    session: Session, *, user_id: uuid.UUID, now: datetime | None = None
) -> list[CourseClassStudent]:
    """學生修的課程清單，新建立的班級排前面。"""
    current = now or datetime.now(UTC)
    classes = session.exec(
        _student_classes(user_id).order_by(col(TeachingClass.created_at).desc())
    ).all()
    return [_student_class_view(item, now=current) for item in classes]


def has_student_classes(session: Session, *, user_id: uuid.UUID) -> bool:
    """這個人有沒有以學生身分修任何一門看得到的課。

    只看名單，不看帳號角色：老師在別人班上修課也算（自己開的班不算，那不是
    修課）。前端側欄的「課程」與助手的課程頁都靠同一個條件決定要不要出現。
    """
    return session.exec(_student_classes(user_id).limit(1)).first() is not None


def get_student_class_or_404(
    session: Session, *, user_id: uuid.UUID, class_id: uuid.UUID
) -> TeachingClass:
    """學生開某一門課時的唯一入口。

    班級不存在、還沒開放給學生（沒發布過任何一週、也還沒上線過）、學生不在
    名單上或已退選，一律當成不存在：
    每週任務、AI 作業、課堂機器都經過這裡，別班或退選的學生拿著 id 也讀不到。
    """
    item = session.exec(
        _student_classes(user_id).where(TeachingClass.id == class_id)
    ).first()
    if item is None:
        raise NotFoundError(t("course.not_found"))
    return item


def get_student_class_detail(
    session: Session,
    *,
    user_id: uuid.UUID,
    class_id: uuid.UUID,
    now: datetime | None = None,
) -> CourseClassStudent:
    item = get_student_class_or_404(session, user_id=user_id, class_id=class_id)
    return _student_class_view(item, now=now or datetime.now(UTC))


def _class_timezone(item: TeachingClass) -> ZoneInfo:
    try:
        return ZoneInfo(item.timezone)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Taipei")


def _class_ended(item: TeachingClass, now: datetime) -> bool:
    """班級是否已經結束：已封存，或班級時區的今天已超過結束日。

    結束日當天還算沒結束（那天還可能有課），所以用「今天 > 結束日」而不是
    拿結束日的下課時間精算；到期後排程會自動封存，這裡只是封存前的空窗
    也能正確標示，不必等狀態追上日期。
    """
    if item.status == TeachingClassStatus.archived:
        return True
    return now.astimezone(_class_timezone(item)).date() > item.end_date


def _student_class_view(item: TeachingClass, *, now: datetime) -> CourseClassStudent:
    return CourseClassStudent(
        id=item.id, title=item.name, ended=_class_ended(item, now)
    )


def list_student_schedule(
    session: Session,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> list[CourseScheduleStudent]:
    """Return every active-term class, highlighting today's real session."""

    current = now or datetime.now(UTC)
    classes = session.exec(
        _student_classes(user_id).where(
            TeachingClass.status == TeachingClassStatus.active
        )
    ).all()

    teacher_ids = {teaching_class.owner_id for teaching_class in classes}
    teachers = (
        {
            teacher.id: teacher
            for teacher in session.exec(
                select(User).where(col(User.id).in_(teacher_ids))
            ).all()
        }
        if teacher_ids
        else {}
    )
    slots_by_class = class_schedule_service.slots_by_class(
        session, [teaching_class.id for teaching_class in classes]
    )
    result: list[CourseScheduleStudent] = []
    for teaching_class in classes:
        timezone = _class_timezone(teaching_class)
        local_now = current.astimezone(timezone)
        local_date = local_now.date()
        if not teaching_class.start_date <= local_date <= teaching_class.end_date:
            continue
        # 一週可以上好幾次、各次時間不同：顯示離現在最近的那一次
        slots = class_schedule_service.to_domain(
            slots_by_class.get(teaching_class.id, [])
        )
        current_session = class_schedule.session_for_now(
            teaching_class.start_date, teaching_class.end_date, slots, local_now
        )
        if current_session is None:
            # 期間內排不出任何一次課，沒有可以顯示的上課時間
            continue
        slot = slots[current_session.slot_index]
        session_date = current_session.session_date
        starts_at = datetime.combine(session_date, slot.start_time, tzinfo=timezone)
        ends_at = datetime.combine(session_date, slot.end_time, tzinfo=timezone)
        state = current_session.state
        label = _SESSION_STATE_LABELS[state]
        teacher = teachers.get(teaching_class.owner_id)
        result.append(
            CourseScheduleStudent(
                id=teaching_class.id,
                title=teaching_class.name,
                session_date=session_date,
                start_at=starts_at,
                end_at=ends_at,
                teacher=(
                    (teacher.full_name or teacher.email)
                    if teacher
                    else t("course.teacher_fallback")
                ),
                location=teaching_class.location,
                state=state,
                label=label,
                timezone=teaching_class.timezone,
            )
        )
    state_order = {"now": 0, "later": 1, "available": 2, "ended": 3}
    return sorted(result, key=lambda row: (state_order[row.state], row.start_at))
