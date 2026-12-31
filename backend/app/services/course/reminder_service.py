"""Student home reminders derived from existing platform records."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlmodel import Session, select

from app.core.i18n import t
from app.domain import class_schedule
from app.models import (
    Resource,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStudent,
    TeachingClassWeek,
    VMRequest,
    VMRequestStatus,
)
from app.schemas.course import CourseReminderStudent
from app.services.course import course_service
from app.services.governance.lifecycle_policy import expiry_datetime
from app.services.teaching import class_schedule_service
from app.utils.hostname import from_punycode_hostname

logger = logging.getLogger(__name__)

_TAIPEI = ZoneInfo("Asia/Taipei")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _date_label(value: date, today: date) -> str:
    if value == today:
        return t("course_reminder.today")
    if value == today + timedelta(days=1):
        return t("course_reminder.tomorrow")
    return f"{value.month}/{value.day}"


def _class_zone(name: str | None) -> ZoneInfo:
    """班級自己的時區；舊資料裡的無效時區退回台北並記 ERROR，不讓整份提醒中斷。"""
    try:
        return ZoneInfo(name or "Asia/Taipei")
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        logger.error(
            "Invalid class timezone %s; falling back to Asia/Taipei", name
        )
        return _TAIPEI


def _class_end_at(session: Session, teaching_class: TeachingClass) -> datetime:
    """班級的結束時間（UTC）：結束日當天最晚的下課時間，沒有時段則是結束日過完。

    課堂機器不受 TTL 的 00:00 UTC 界線管，提醒的結束判斷與排序時間都要用
    班級自己的結束時間，不能用到期日的 00:00 UTC。
    """
    slots = class_schedule_service.to_domain(
        class_schedule_service.list_slots(session, teaching_class.id)
    )
    return class_schedule.class_end_at(
        teaching_class.end_date, slots, _class_zone(teaching_class.timezone)
    )


def _display_hostname(hostname: str | None) -> str:
    """資料庫存的是 Punycode 主機名稱，顯示前還原成 Unicode。"""
    return from_punycode_hostname(hostname) if hostname else ""


def list_student_reminders(
    session: Session,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> list[CourseReminderStudent]:
    """Return actionable, non-persistent reminders for one student."""

    current = _aware(now or datetime.now(UTC))
    local_now = current.astimezone(_TAIPEI)
    today = local_now.date()
    reminders: list[CourseReminderStudent] = []

    resource_rows = session.exec(
        select(Resource, VMRequest, TeachingClass)
        .outerjoin(VMRequest, Resource.request_id == VMRequest.id)
        .outerjoin(TeachingClass, Resource.teaching_class_id == TeachingClass.id)
        .where(
            Resource.user_id == user_id,
            Resource.expiry_date.is_not(None),
            Resource.expiry_date >= today,
            Resource.expiry_date <= today + timedelta(days=7),
        )
        .order_by(Resource.expiry_date)
    ).all()
    # 課堂機器期限跟著班級走、不能個別延期：同一班級同一到期日只提醒一次，
    # 不用「申請延長」的文案；快速練習機器使用時間也是固定的，排除在外。
    seen_class_expiries: set[tuple[uuid.UUID | int, date]] = set()
    for resource, request, teaching_class in resource_rows:
        expiry = resource.expiry_date
        if expiry is None:
            continue
        if request is not None and request.request_kind == "quick_template":
            continue
        # 生命週期的界線是到期日 00:00 UTC（台北 08:00），不是當天 23:59。
        cutoff = expiry_datetime(expiry)
        expired = current >= cutoff
        if (
            resource.allocation_scope == "teaching_class"
            or resource.teaching_class_id is not None
        ):
            class_key: uuid.UUID | int = (
                teaching_class.id if teaching_class is not None else resource.vmid
            )
            dedup_key = (class_key, expiry)
            if dedup_key in seen_class_expiries:
                continue
            seen_class_expiries.add(dedup_key)
            class_today = current.astimezone(
                _class_zone(teaching_class.timezone if teaching_class else None)
            ).date()
            class_days = (expiry - class_today).days
            if teaching_class is not None:
                # 課堂機器跟著班級走：結束判斷與排序時間用班級最晚的下課時間，
                # 不是到期日的 00:00 UTC（台北 08:00）；結束日當天還在上課時
                # 不能先寫「班級已結束」。
                class_cutoff = _class_end_at(session, teaching_class)
                class_expired = current >= class_cutoff
            else:
                class_cutoff = cutoff
                class_expired = expired
            if class_expired:
                class_description = t("course_reminder.class_machine_expired")
            elif class_days == 0:
                class_description = t(
                    "course_reminder.class_machine_expires_today"
                )
            else:
                class_description = t(
                    "course_reminder.class_machine_expires_in_days", days=class_days
                )
            reminders.append(
                CourseReminderStudent(
                    id=f"class-machine-expiry:{class_key}:{expiry.isoformat()}",
                    kind="resource_expiry",
                    tone="danger" if class_expired or class_days <= 1 else "warning",
                    icon="schedule",
                    title=t(
                        "course_reminder.class_machine_expiring_title",
                        class_name=(
                            teaching_class.name
                            if teaching_class is not None
                            else t(
                                "course_reminder.resource_fallback_name",
                                vmid=resource.vmid,
                            )
                        ),
                    ),
                    description=class_description,
                    time_label=_date_label(expiry, class_today),
                    target=(
                        f"/dashboard/course/{teaching_class.id}"
                        if teaching_class is not None
                        else "/my-resources"
                    ),
                    occurred_at=class_cutoff,
                )
            )
            continue
        days = (expiry - today).days
        resource_name = (
            _display_hostname(request.hostname)
            if request
            else t("course_reminder.resource_fallback_name", vmid=resource.vmid)
        )
        if expired:
            description = t("course_reminder.resource_expired")
        elif days == 0:
            description = t(
                "course_reminder.resource_expires_today_at",
                cutoff=cutoff.astimezone(_TAIPEI).strftime("%H:%M"),
            )
        else:
            description = t("course_reminder.resource_expires_in_days", days=days)
        reminders.append(
            CourseReminderStudent(
                id=f"resource-expiry:{resource.vmid}:{expiry.isoformat()}",
                kind="resource_expiry",
                tone="danger" if expired or days <= 1 else "warning",
                icon="schedule",
                title=t("course_reminder.resource_expiring_title", name=resource_name),
                description=description,
                time_label=_date_label(expiry, today),
                target="/my-resources",
                occurred_at=cutoff,
            )
        )

    review_cutoff = current - timedelta(days=14)
    request_rows = session.exec(
        select(VMRequest)
        .where(
            VMRequest.user_id == user_id,
            VMRequest.reviewed_at.is_not(None),
            VMRequest.reviewed_at >= review_cutoff,
            VMRequest.status.in_(
                [VMRequestStatus.approved, VMRequestStatus.rejected]
            ),
        )
        .order_by(VMRequest.reviewed_at.desc())
    ).all()
    for request in request_rows:
        reviewed_at = _aware(request.reviewed_at or current)
        approved = request.status == VMRequestStatus.approved
        reminders.append(
            CourseReminderStudent(
                id=f"request-review:{request.id}:{request.status.value}",
                kind="request_review",
                tone="success" if approved else "danger",
                icon="check_circle" if approved else "cancel",
                title=t(
                    "course_reminder.request_approved_title"
                    if approved
                    else "course_reminder.request_rejected_title"
                ),
                description=t(
                    "course_reminder.request_approved_description"
                    if approved
                    else "course_reminder.request_rejected_description",
                    hostname=_display_hostname(request.hostname),
                ),
                time_label=_date_label(
                    reviewed_at.astimezone(_TAIPEI).date(), today
                ),
                target="/my-requests",
                occurred_at=reviewed_at,
            )
        )

    task_rows = session.exec(
        select(TeachingClassWeek, TeachingClass, TeachingClassScheduleSlot)
        .join(TeachingClass, TeachingClassWeek.class_id == TeachingClass.id)
        # 每次上課的時間看它自己的時段：一週可以上好幾次、各次時間不同
        .join(
            TeachingClassScheduleSlot,
            TeachingClassWeek.slot_id == TeachingClassScheduleSlot.id,
        )
        .join(
            TeachingClassStudent,
            TeachingClassStudent.class_id == TeachingClass.id,
        )
        .where(
            TeachingClassStudent.user_id == user_id,
            TeachingClassStudent.status == "active",
            # 發布的週次學生就看得到（班級也因此開放給學生），不必等班級上線
            *course_service.published_week_filters(),
            # 班級各自的時區可能比台北早一天：先放寬一天，逐班用班級時區的今天篩
            TeachingClassWeek.session_date >= today - timedelta(days=1),
            TeachingClassWeek.session_date <= today + timedelta(days=3),
        )
        .order_by(
            TeachingClassWeek.session_date, TeachingClassScheduleSlot.start_time
        )
    ).all()
    for week, teaching_class, slot in task_rows:
        zone = _class_zone(teaching_class.timezone)
        class_today = current.astimezone(zone).date()
        if (
            week.session_date < class_today
            or week.session_date > class_today + timedelta(days=2)
        ):
            continue
        reminders.append(
            CourseReminderStudent(
                id=f"class-task:{week.id}",
                kind="class_task",
                tone="info" if week.session_date > class_today else "warning",
                icon="assignment",
                title=t(
                    "course_reminder.class_task_title",
                    class_name=teaching_class.name,
                    title=week.title,
                ),
                description=t(
                    "course_reminder.class_task_description",
                    week=week.week_number,
                ),
                time_label=_date_label(week.session_date, class_today),
                target=f"/dashboard/course/{teaching_class.id}",
                occurred_at=datetime.combine(
                    week.session_date,
                    slot.start_time,
                    tzinfo=zone,
                ),
            )
        )

    # 即將到來的提醒先依時間由近到遠，再接審核結果（由新到舊），最後才截斷；
    # 審核結果是過去的事，不能排在今天到期或明天上課之前。
    upcoming = [
        item for item in reminders if item.kind in ("resource_expiry", "class_task")
    ]
    reviews = [item for item in reminders if item.kind == "request_review"]
    upcoming.sort(key=lambda item: item.occurred_at)
    reviews.sort(key=lambda item: item.occurred_at, reverse=True)
    return (upcoming + reviews)[:12]


__all__ = ["list_student_reminders"]
