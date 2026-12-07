"""班級每週時段（teaching_class_schedule_slots）的讀取與換算。

課表怎麼算在 ``app.domain.class_schedule``（純函式）；這裡負責把資料列換成那邊
的 ``Slot``，讓課次產生、排程器、學生端都從同一份時段算。時段的寫入只有
``class_lifecycle_service.save_schedule`` 一個入口。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, time
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.domain import class_schedule
from app.domain.class_schedule import LabelDetail, Slot
from app.models import TeachingClass, TeachingClassScheduleSlot, TeachingClassWeek


def _slot_order(row: TeachingClassScheduleSlot) -> tuple[int, time, time]:
    return (row.weekday, row.start_time, row.end_time)


def list_slots(
    session: Session, class_id: uuid.UUID
) -> list[TeachingClassScheduleSlot]:
    """班級的每週時段，依星期、上課時間排序。"""
    rows = session.exec(
        select(TeachingClassScheduleSlot).where(
            TeachingClassScheduleSlot.class_id == class_id
        )
    ).all()
    return sorted(rows, key=_slot_order)


def slots_by_class(
    session: Session, class_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[TeachingClassScheduleSlot]]:
    """一次查好幾個班級的時段（列表頁、學生首頁用），每班依星期、上課時間排序。"""
    ids = list(class_ids)
    grouped: dict[uuid.UUID, list[TeachingClassScheduleSlot]] = {}
    if not ids:
        return grouped
    for row in session.exec(
        select(TeachingClassScheduleSlot).where(
            col(TeachingClassScheduleSlot.class_id).in_(ids)
        )
    ).all():
        grouped.setdefault(row.class_id, []).append(row)
    for rows in grouped.values():
        rows.sort(key=_slot_order)
    return grouped


def to_domain(rows: Sequence[TeachingClassScheduleSlot]) -> list[Slot]:
    return [Slot(row.weekday, row.start_time, row.end_time) for row in rows]


def meeting_slot(
    rows: Sequence[TeachingClassScheduleSlot], slot_id: uuid.UUID
) -> tuple[TeachingClassScheduleSlot, LabelDetail]:
    """課次所屬的時段，以及這個課次要怎麼標示才分得出是哪一次。

    ``rows`` 是班級的全部時段。標示方式見
    ``class_schedule.meeting_label_detail``：一週一次只要第幾週，一週好幾次
    加星期，同一天兩段再加時間。
    """
    slots = to_domain(rows)
    for row, slot in zip(rows, slots, strict=True):
        if row.id == slot_id:
            return row, class_schedule.meeting_label_detail(slots, slot)
    raise LookupError(f"schedule slot {slot_id} does not belong to this class")


def slot_public(row: TeachingClassScheduleSlot) -> dict[str, object]:
    return {
        "id": row.id,
        "weekday": row.weekday,
        "start_time": row.start_time,
        "end_time": row.end_time,
    }


def ordered_weeks(session: Session, class_id: uuid.UUID) -> list[TeachingClassWeek]:
    """班級的課次，依上課日、上課時間排序。

    一週可以有好幾次上課，``week_number`` 不再足以排序；同一天的兩段要看時段的
    上課時間才分得出先後。
    """
    start_times = {row.id: row.start_time for row in list_slots(session, class_id)}
    weeks = session.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == class_id)
    ).all()
    return sorted(
        weeks,
        key=lambda week: (
            week.session_date,
            start_times.get(week.slot_id, time.min),
            week.week_number,
        ),
    )


def class_end_at(
    item: TeachingClass, slots: Sequence[TeachingClassScheduleSlot]
) -> datetime:
    """班級到期的時間（UTC）：結束日當天最晚的下課時間。"""
    return class_schedule.class_end_at(
        item.end_date, to_domain(slots), ZoneInfo(item.timezone)
    )


__all__ = [
    "class_end_at",
    "list_slots",
    "meeting_slot",
    "ordered_weeks",
    "slot_public",
    "slots_by_class",
    "to_domain",
]
