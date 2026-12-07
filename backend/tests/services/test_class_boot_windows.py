"""班級機器的開關機時段直接從班級的每週時段算，不再存在建機工作上。

一週上兩次、兩次時間不同的班級，排程器要輪流排出各自的開機–關機時段；
批次審核頁的預覽與班級到期時間也看同一份時段。
"""

import uuid
from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.routes import batch_provision as batch_routes
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    VMRequest,
)
from app.services.scheduling import recurrence_scheduler as rs

TAIPEI = ZoneInfo("Asia/Taipei")
TUE, THU = 1, 3


def _local(month, day, hour, minute=0):
    return datetime(2026, month, day, hour, minute, tzinfo=TAIPEI).astimezone(UTC)


def _windows_read_back_as_utc(job, *_):
    """SQLite 不存時區，讀回來的時間是 naive；正式環境的 PostgreSQL 會帶 UTC。

    排程器拿存著的時段跟「現在」比，測試要比照正式環境讀到帶時區的值。
    """
    for name in ("next_window_start", "next_window_end"):
        value = job.__dict__.get(name)
        if value is not None and value.tzinfo is None:
            set_committed_value(job, name, value.replace(tzinfo=UTC))


@pytest.fixture
def engine():
    for moment in ("load", "refresh"):
        event.listen(BatchProvisionJob, moment, _windows_read_back_as_utc)
    yield from _sqlite_engine()
    for moment in ("load", "refresh"):
        event.remove(BatchProvisionJob, moment, _windows_read_back_as_utc)


def _sqlite_engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(
        engine,
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassScheduleSlot.__table__,  # type: ignore[arg-type]
            BatchProvisionJob.__table__,  # type: ignore[arg-type]
            VMRequest.__table__,  # type: ignore[arg-type]
        ],
    )
    yield engine


@pytest.fixture
def scheduler(engine, monkeypatch):
    """讓排程器用測試的資料庫，並可以指定「現在」。"""
    monkeypatch.setattr(rs, "Session", lambda _engine: Session(engine))
    monkeypatch.setattr(rs, "_process_expired_class_lifecycle", lambda *, now: None)

    def run(now: datetime) -> None:
        monkeypatch.setattr(rs, "_utc_now", lambda: now)
        rs.process_recurrence_windows()

    return run


def _class(engine, *, slots, status=TeachingClassStatus.active, end=date(2026, 9, 30)):
    # 2026-09-07 是週一；上課前 10 分鐘開機、下課後 30 分鐘關機
    with Session(engine) as session:
        item = TeachingClass(
            owner_id=uuid.uuid4(),
            name="Linux",
            code=f"cls-{uuid.uuid4().hex[:8]}",
            term="115-1",
            start_date=date(2026, 9, 7),
            end_date=end,
            boot_lead_minutes=10,
            shutdown_grace_minutes=30,
            status=status,
        )
        session.add(item)
        session.flush()
        for weekday, start, finish in slots:
            session.add(
                TeachingClassScheduleSlot(
                    class_id=item.id, weekday=weekday, start_time=start, end_time=finish
                )
            )
        session.commit()
        return item.id


def _job(engine, class_id, **fields) -> uuid.UUID:
    fields = {"status": BatchProvisionJobStatus.completed, **fields}
    with Session(engine) as session:
        job = BatchProvisionJob(
            teaching_class_id=class_id,
            resource_type="lxc",
            hostname_prefix="cls",
            created_at=datetime(2026, 9, 1, tzinfo=UTC),
            **fields,
        )
        session.add(job)
        session.commit()
        return job.id


def _window(engine, job_id):
    with Session(engine) as session:
        job = session.get(BatchProvisionJob, job_id)
        if job.next_window_start is None:
            return None
        return (job.next_window_start, job.next_window_end)


TWO_SLOTS = [(TUE, time(13, 10), time(16, 0)), (THU, time(9, 10), time(12, 0))]


def test_job_gets_the_next_meeting_of_the_class(engine, scheduler):
    job_id = _job(engine, _class(engine, slots=TWO_SLOTS))

    scheduler(_local(9, 7, 8))

    assert _window(engine, job_id) == (_local(9, 8, 13, 0), _local(9, 8, 16, 30))


def test_after_a_meeting_the_window_moves_to_the_other_slot_and_its_own_time(
    engine, scheduler
):
    job_id = _job(
        engine,
        _class(engine, slots=TWO_SLOTS),
        next_window_start=_local(9, 8, 13, 0),
        next_window_end=_local(9, 8, 16, 30),
    )

    scheduler(_local(9, 8, 17))

    assert _window(engine, job_id) == (_local(9, 10, 9, 0), _local(9, 10, 12, 30))


def test_window_still_open_is_left_alone(engine, scheduler):
    job_id = _job(
        engine,
        _class(engine, slots=TWO_SLOTS),
        next_window_start=_local(9, 8, 13, 0),
        next_window_end=_local(9, 8, 16, 30),
    )

    scheduler(_local(9, 8, 14))

    assert _window(engine, job_id) == (_local(9, 8, 13, 0), _local(9, 8, 16, 30))


def test_every_job_of_the_class_gets_the_same_window(engine, scheduler):
    class_id = _class(engine, slots=TWO_SLOTS)
    first, second = _job(engine, class_id), _job(engine, class_id)

    scheduler(_local(9, 9, 8))

    expected = (_local(9, 10, 9, 0), _local(9, 10, 12, 30))
    assert _window(engine, first) == expected
    assert _window(engine, second) == expected


def test_no_window_after_the_last_meeting(engine, scheduler):
    # 9/30 是週三，最後一次上課是 9/29（週二）
    job_id = _job(
        engine,
        _class(engine, slots=TWO_SLOTS),
        next_window_start=_local(9, 29, 13, 0),
        next_window_end=_local(9, 29, 16, 30),
    )

    scheduler(_local(9, 30, 8))

    assert _window(engine, job_id) is None


def test_archived_class_has_its_window_cleared(engine, scheduler):
    job_id = _job(
        engine,
        _class(engine, slots=TWO_SLOTS, status=TeachingClassStatus.archived),
        next_window_start=_local(9, 8, 13, 0),
        next_window_end=_local(9, 8, 16, 30),
    )

    scheduler(_local(9, 8, 14))

    assert _window(engine, job_id) is None


def test_unfinished_jobs_are_not_scheduled(engine, scheduler):
    job_id = _job(
        engine,
        _class(engine, slots=TWO_SLOTS),
        status=BatchProvisionJobStatus.running,
    )

    scheduler(_local(9, 7, 8))

    assert _window(engine, job_id) is None


def test_class_expires_at_the_latest_end_time_on_its_end_date(engine):
    class_id = _class(engine, slots=TWO_SLOTS)
    with Session(engine) as session:
        item = session.get(TeachingClass, class_id)
        slots = rs.class_schedule_service.slots_by_class(session, [class_id])[class_id]

        assert not rs._class_expired(item, slots, _local(9, 30, 15, 59))
        assert rs._class_expired(item, slots, _local(9, 30, 16, 0))


def test_review_preview_lists_the_next_windows_of_both_slots(engine, monkeypatch):
    job_id = _job(engine, _class(engine, slots=TWO_SLOTS))
    monkeypatch.setattr(batch_routes, "_utc_now", lambda: _local(9, 8, 14))

    with Session(engine) as session:
        preview = batch_routes.get_recurrence_preview(
            job_id, session, SimpleNamespace(), count=3
        )

    assert preview.windows == [
        (_local(9, 8, 13, 0), _local(9, 8, 16, 30)),
        (_local(9, 10, 9, 0), _local(9, 10, 12, 30)),
        (_local(9, 15, 13, 0), _local(9, 15, 16, 30)),
    ]
