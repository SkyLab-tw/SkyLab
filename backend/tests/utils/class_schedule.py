"""建立班級每週時段的測試資料。

每次上課（``TeachingClassWeek``）都要掛在班級的某個時段上；測試不在意時段時
也得先有一段。
"""

from __future__ import annotations

import uuid
from datetime import date, time

from sqlmodel import Session, select

from app.models import TeachingClassScheduleSlot
from app.models.teaching_class import TeachingClassWeek


def add_slot(
    session: Session,
    class_id: uuid.UUID,
    *,
    weekday: int = 1,
    start: time = time(9),
    end: time = time(11),
) -> TeachingClassScheduleSlot:
    """替班級加一個每週時段（預設週二 09:00–11:00）。只 flush。"""
    slot = TeachingClassScheduleSlot(
        class_id=class_id, weekday=weekday, start_time=start, end_time=end
    )
    session.add(slot)
    session.flush()
    return slot


def any_slot_id(session: Session, class_id: uuid.UUID) -> uuid.UUID:
    """班級的一個時段 id，還沒有就先補一段。

    給不在意時段、只是需要一列課次的測試用。
    """
    existing = session.exec(
        select(TeachingClassScheduleSlot.id).where(
            TeachingClassScheduleSlot.class_id == class_id
        )
    ).first()
    return existing if existing is not None else add_slot(session, class_id).id


def published_week(
    session: Session, teaching_class_id: uuid.UUID
) -> TeachingClassWeek:
    """作業跟著每週內容發布：測試裡的對話都綁在已發布的週次上。"""
    number = (
        len(
            session.exec(
                select(TeachingClassWeek).where(
                    TeachingClassWeek.class_id == teaching_class_id
                )
            ).all()
        )
        + 1
    )
    week = TeachingClassWeek(
        class_id=teaching_class_id,
        slot_id=any_slot_id(session, teaching_class_id),
        week_number=number,
        session_date=date(2026, 9, number),
        title=f"第 {number} 週",
        status="published",
    )
    session.add(week)
    session.flush()
    return week
