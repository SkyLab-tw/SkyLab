"""Coverage tests for app.services.teaching.class_lifecycle_service."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.domain.class_schedule import Slot
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    BatchProvisionJob,
    TeachingClass,
    TeachingClassScheduleSlot,
)
from app.models.base import get_datetime_utc
from app.services.scheduling import recurrence_scheduler
from app.services.teaching import class_lifecycle_service as svc


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _class(**overrides) -> TeachingClass:
    values = {
        "owner_id": uuid.uuid4(),
        "name": "Linux",
        "code": "LNX",
        "term": "115-1",
        "start_date": date(2026, 9, 1),
        "end_date": date(2026, 9, 30),
    }
    values.update(overrides)
    return TeachingClass(**values)


def test_validate_schedule_accepts_and_rejects():
    # 存課表的完整規則見 tests/services/test_class_schedule_save.py
    tuesday = Slot(weekday=1, start_time=time(9, 0), end_time=time(12, 0))
    svc.validate_schedule(date(2026, 9, 1), date(2026, 9, 30), [tuesday])
    with pytest.raises(BadRequestError):
        svc.validate_schedule(date(2026, 9, 1), date(2026, 8, 1), [tuesday])
    with pytest.raises(BadRequestError):
        svc.validate_schedule(
            date(2026, 9, 1),
            date(2026, 9, 30),
            [Slot(weekday=1, start_time=time(9, 0), end_time=time(9, 0))],
        )


def _slot_on(weekday: int, start: time = time(9, 0), end: time = time(12, 0)) -> Slot:
    return Slot(weekday=weekday, start_time=start, end_time=end)


def test_validate_schedule_rejects_a_period_without_any_session_day():
    """期間內沒有上課日就一次課都排不出來：老師沒有地方放每週內容，學生也看不到東西。"""
    # 2026-12-05 是週六；每週一上課、期間只有週末 → 排不出任何一次上課
    weekend = (date(2026, 12, 5), date(2026, 12, 6))
    saturday_only = (date(2026, 12, 5), date(2026, 12, 5))
    with pytest.raises(BadRequestError):
        svc.validate_schedule(*weekend, [_slot_on(0)])
    with pytest.raises(BadRequestError):
        svc.validate_schedule(*saturday_only, [_slot_on(0)])
    # 上課日落在期間內就可以，只有一次也行
    svc.validate_schedule(*weekend, [_slot_on(5)])
    svc.validate_schedule(*saturday_only, [_slot_on(5)])
    # 一週好幾個時段：有一個排得出課就可以
    svc.validate_schedule(*weekend, [_slot_on(0), _slot_on(5)])


def test_ensure_schedule_not_ended_rejects_a_class_that_is_already_over():
    """結束時間已過的班級，排程器下一輪就會封存：名單與機器都來不及設定，直接擋下。"""
    # 預設時區 Asia/Taipei：2026-09-30 12:00 下課 == 04:00 UTC
    item = _class()
    slots = [_slot_on(2)]
    svc.ensure_schedule_not_ended(
        item, slots, now=datetime(2026, 9, 30, 3, 59, tzinfo=UTC)
    )
    with pytest.raises(BadRequestError):
        svc.ensure_schedule_not_ended(
            item, slots, now=datetime(2026, 9, 30, 4, 0, tzinfo=UTC)
        )
    with pytest.raises(BadRequestError):
        svc.ensure_schedule_not_ended(item, slots, now=datetime(2026, 12, 6, tzinfo=UTC))
    # 沒給時間就用現在：結束在未來的課表會過
    upcoming = _class(
        start_date=date.today(), end_date=date.today() + timedelta(days=30)
    )
    svc.ensure_schedule_not_ended(upcoming, slots)


def test_ensure_schedule_not_ended_waits_for_the_latest_slot_of_the_week():
    """一週好幾個時段：看結束日當天最晚的下課時間，和排程器封存班級是同一個時間點。"""
    item = _class()
    slots = [_slot_on(1), _slot_on(3, time(13, 10), time(16, 0))]
    # 早上那段 12:00 下課已經過了，下午那段 16:00（08:00 UTC）還沒到：班級還沒結束
    svc.ensure_schedule_not_ended(
        item, slots, now=datetime(2026, 9, 30, 7, 59, tzinfo=UTC)
    )
    with pytest.raises(BadRequestError):
        svc.ensure_schedule_not_ended(
            item, slots, now=datetime(2026, 9, 30, 8, 0, tzinfo=UTC)
        )
    assert recurrence_scheduler._class_expired(
        item, _slot_rows(item, slots), datetime(2026, 9, 30, 8, 0, tzinfo=UTC)
    )
    assert not recurrence_scheduler._class_expired(
        item, _slot_rows(item, slots), datetime(2026, 9, 30, 7, 59, tzinfo=UTC)
    )


def _slot_rows(item: TeachingClass, slots: list[Slot]) -> list[TeachingClassScheduleSlot]:
    return [
        TeachingClassScheduleSlot(
            class_id=item.id,
            weekday=slot.weekday,
            start_time=slot.start_time,
            end_time=slot.end_time,
        )
        for slot in slots
    ]


def test_clear_schedule_windows(session):
    item = _class()
    session.add(item)
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="x",
        template_params={},
        created_at=get_datetime_utc(),
        next_window_start=get_datetime_utc(),
        next_window_end=get_datetime_utc(),
    )
    session.add(job)
    session.commit()
    svc.clear_schedule_windows(session, item.id)
    assert job.next_window_start is None
    assert job.next_window_end is None


def test_queue_reclaim_handles_each_resource_state(session, monkeypatch):
    item = _class()
    session.add(item)
    session.commit()
    resources = [SimpleNamespace(vmid=v, trashed_at=None) for v in (101, 102, 103, 104)]
    # 老師之前刪掉、還在資源回收桶裡的班級機：回收班級是系統刪除，不等 30 天，
    # 先移出回收桶再和其他機器一起排進刪除佇列
    resources.append(SimpleNamespace(vmid=105, trashed_at=get_datetime_utc()))
    lookups = iter([resources, []])
    lookup_kwargs: list[dict] = []

    def lookup(**kw):
        lookup_kwargs.append(kw)
        return next(lookups)

    monkeypatch.setattr(svc.resource_repo, "get_resources_by_teaching_class", lookup)
    restored: list[int] = []
    monkeypatch.setattr(
        svc.machine_trash,
        "restore_machine",
        lambda *, session, resource: restored.append(resource.vmid),
    )
    monkeypatch.setattr(
        svc.deletion_service, "list_active_for_vmids", lambda **kw: {101}
    )

    def find(vmid):
        if vmid == 102:
            raise NotFoundError("gone")
        if vmid == 103:
            raise RuntimeError("pve down")
        return {"node": "pve1", "type": "lxc"}

    monkeypatch.setattr(svc.proxmox_service, "find_resource", find)
    orphans: list[int] = []
    monkeypatch.setattr(
        svc.resource_service,
        "delete_orphan_db_record",
        lambda **kw: orphans.append(kw["vmid"]),
    )
    monkeypatch.setattr(
        svc.deletion_service,
        "create_deletion_request",
        lambda **kw: SimpleNamespace(vmid=kw["vmid"], force=kw["force"]),
    )
    enqueued: list = []
    monkeypatch.setattr(
        svc.deletion_service,
        "enqueue_processing",
        lambda **kw: enqueued.append(kw["req"].vmid),
    )
    requester = uuid.uuid4()
    result = svc.queue_reclaim(
        session=session, item=item, requested_by=requester, force=False
    )
    assert result["in_progress_vmids"] == [101]
    assert result["cleaned_vmids"] == [102]
    assert [f["vmid"] for f in result["failed"]] == [103]
    assert result["queued_vmids"] == [104, 105]
    assert orphans == [102]
    assert enqueued == [104, 105]
    assert restored == [105]
    # 兩次盤點都要算進回收桶裡的機器，否則會漏刪、或在它們還在時就標成回收完成
    assert [kw["include_trashed"] for kw in lookup_kwargs] == [True, True]
    assert item.reclaim_requested_at is not None
    assert item.resources_reclaimed_at is not None
