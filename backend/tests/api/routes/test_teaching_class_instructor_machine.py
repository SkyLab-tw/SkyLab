"""班級擁有者也能拿一套和學生相同的機器。

老師的那一列是 status=instructor 的成員：建機、容量、拓樸都照學生的流程走，
但它永遠屬於班級擁有者（管理員代操作也一樣），而且和名單一樣在送出後鎖定。
建立班級時預設就有這一列，不想要的老師再自己取消。
"""

import uuid
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes import teaching_classes as routes
from app.exceptions import BadRequestError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassWeek,
)
from app.schemas.teaching_class import ScheduleSlotIn
from tests.utils.class_schedule import add_slot

TEACHER = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")
ADMIN = SimpleNamespace(id=uuid.uuid4(), is_superuser=True, role="admin")


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassStudent.__table__,  # type: ignore[arg-type]
            TeachingClassScheduleSlot.__table__,  # type: ignore[arg-type]
            TeachingClassWeek.__table__,  # type: ignore[arg-type]
        ],
    )
    with Session(engine) as session:
        yield session


@pytest.fixture(autouse=True)
def _skip_serialize(monkeypatch):
    monkeypatch.setattr(
        routes, "_serialize", lambda _session, item: {"id": str(item.id)}
    )


def _class(db: Session, *, status=TeachingClassStatus.planning) -> TeachingClass:
    item = TeachingClass(
        owner_id=TEACHER.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 29),
        end_date=date(2026, 9, 29),
        status=status,
    )
    db.add(item)
    add_slot(db, item.id, weekday=1, start=time(0, 0), end=time(23, 59))
    db.commit()
    db.refresh(item)
    return item


def _rows(db: Session, item: TeachingClass) -> list[TeachingClassStudent]:
    return list(
        db.exec(
            select(TeachingClassStudent).where(TeachingClassStudent.class_id == item.id)
        ).all()
    )


def _set(db: Session, item: TeachingClass, enabled: bool, user=TEACHER):
    return routes.set_instructor_machine(
        item.id, routes.InstructorMachineIn(enabled=enabled), db, user
    )


def _create(db: Session, user=TEACHER) -> TeachingClass:
    """走建立班級的端點（精靈第一步與班級對話框都打這支）。

    課表從今天往後推：建班端點不收已經結束的課表，寫死日期的話過了就會開始紅。
    """
    start = date.today() + timedelta(days=7)
    body = routes.ClassCreate(
        name="Linux",
        term="115-1",
        start_date=start,
        end_date=start + timedelta(days=28),
        slots=[
            ScheduleSlotIn(
                weekday=start.weekday(), start_time=time(13, 10), end_time=time(16, 0)
            )
        ],
    )
    data = routes.create_class(body, db, user)
    item = db.get(TeachingClass, uuid.UUID(data["id"]))
    assert item is not None
    return item


def test_creating_a_class_enrolls_its_owner_as_instructor(db):
    """只有 CI 的建班腳本會打 instructor-machine 端點時，從介面建的班級老師都沒有機器。"""
    item = _create(db)

    (row,) = _rows(db, item)
    assert row.user_id == TEACHER.id
    assert row.status == INSTRUCTOR_ENROLLMENT_STATUS


def test_owner_can_opt_out_of_the_default_machine(db):
    item = _create(db)

    _set(db, item, False)

    assert _rows(db, item) == []


def test_enabling_enrolls_the_owner_as_instructor(db):
    item = _class(db)

    _set(db, item, True)

    (row,) = _rows(db, item)
    assert row.user_id == TEACHER.id
    assert row.status == INSTRUCTOR_ENROLLMENT_STATUS


def test_enabling_twice_keeps_a_single_row(db):
    item = _class(db)

    _set(db, item, True)
    _set(db, item, True)

    assert len(_rows(db, item)) == 1


def test_disabling_removes_only_the_instructor_row(db):
    item = _class(db)
    db.add(TeachingClassStudent(class_id=item.id, user_id=uuid.uuid4()))
    db.commit()
    _set(db, item, True)

    _set(db, item, False)

    (row,) = _rows(db, item)
    assert row.user_id != TEACHER.id
    assert row.status == "active"


def test_admin_enrolls_the_class_owner_not_themselves(db):
    item = _class(db)

    _set(db, item, True, user=ADMIN)

    (row,) = _rows(db, item)
    assert row.user_id == TEACHER.id


@pytest.mark.parametrize(
    "status",
    [
        TeachingClassStatus.pending_review,
        TeachingClassStatus.provisioning,
        TeachingClassStatus.active,
    ],
)
def test_locked_once_the_class_is_submitted(db, status):
    item = _class(db, status=status)

    with pytest.raises(BadRequestError):
        _set(db, item, True)

    assert _rows(db, item) == []
