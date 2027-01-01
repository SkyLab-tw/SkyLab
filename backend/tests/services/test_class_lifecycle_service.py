"""Coverage tests for app.services.teaching.class_lifecycle_service."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from app.domain.class_schedule import Slot
from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.models import (
    BatchProvisionJob,
    TeachingClass,
    TeachingClassScheduleSlot,
)
from app.models.base import get_datetime_utc
from app.services.scheduling import recurrence_scheduler
from app.services.teaching import class_lifecycle_service as svc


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
    confirmed: list[int] = []
    monkeypatch.setattr(
        svc.deletion_service,
        "ensure_vm_absent_everywhere",
        lambda _session, vmid: confirmed.append(vmid),
    )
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
    assert orphans == confirmed == [102]
    assert enqueued == [104, 105]
    assert restored == [105]
    # 兩次盤點都要算進回收桶裡的機器，否則會漏刪、或在它們還在時就標成回收完成
    assert [kw["include_trashed"] for kw in lookup_kwargs] == [True, True]
    assert item.reclaim_requested_at is not None
    assert item.resources_reclaimed_at is not None


def test_queue_reclaim_continues_after_orphan_cleanup_failure(session, monkeypatch):
    """第一台孤兒清理因 Gateway 連不上拋錯時，第二台仍要排入刪除。

    清理失敗時資源列與規則還在，必須回滾後記成 failed、繼續下一台，
    下一輪才能重試第一台；不能讓這一台把同班其他機器一起擋住。
    """
    item = _class()
    session.add(item)
    session.commit()
    resources = [
        SimpleNamespace(vmid=101, trashed_at=None),
        SimpleNamespace(vmid=102, trashed_at=None),
    ]
    # 第二次盤點仍看得到兩台（第一台沒清掉、第二台只排了刪除單）
    lookups = iter([resources, resources])
    monkeypatch.setattr(
        svc.resource_repo,
        "get_resources_by_teaching_class",
        lambda **_kw: next(lookups),
    )
    monkeypatch.setattr(
        svc.deletion_service, "list_active_for_vmids", lambda **_kw: set()
    )

    def find(vmid):
        if vmid == 101:
            raise NotFoundError("gone")
        return {"node": "pve1", "type": "lxc"}

    monkeypatch.setattr(svc.proxmox_service, "find_resource", find)
    monkeypatch.setattr(
        svc.deletion_service,
        "ensure_vm_absent_everywhere",
        lambda _session, _vmid: None,
    )

    def delete_orphan(**_kw):
        raise ProxmoxError("gateway unreachable")

    monkeypatch.setattr(
        svc.resource_service, "delete_orphan_db_record", delete_orphan
    )
    enqueued: list[int] = []
    monkeypatch.setattr(
        svc.deletion_service,
        "create_deletion_request",
        lambda **kw: SimpleNamespace(vmid=kw["vmid"]),
    )
    monkeypatch.setattr(
        svc.deletion_service,
        "enqueue_processing",
        lambda **kw: enqueued.append(kw["req"].vmid),
    )

    result = svc.queue_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=False
    )

    assert result["failed"] == [
        {
            "vmid": 101,
            "error": "Resource reclaim could not be queued; retry later.",
        }
    ]
    assert result["cleaned_vmids"] == []
    assert result["queued_vmids"] == [102]
    assert enqueued == [102]
    assert item.resources_reclaimed_at is None


def test_validate_schedule_span_rejects_a_period_reaching_week_105():
    """週次從第一次上課那週的週一算起：期間不超過 728 天也可能落進第 105 週。

    週一開學、週一三五上課，結束日是第 105 週的週一（開始日加 728 天）時，
    舊的期間上限放行、同步卻以 max_weeks=104 截斷，最後一課會無聲消失。
    第 104 週週日（加 727 天）是邊界，仍要放行。
    """
    slots = [_slot_on(0), _slot_on(2), _slot_on(4)]
    monday = date(2026, 1, 5)  # 週一
    svc.validate_schedule(monday, monday + timedelta(days=727), slots)
    with pytest.raises(BadRequestError):
        svc.validate_schedule(monday, monday + timedelta(days=728), slots)
    with pytest.raises(BadRequestError):
        svc.validate_schedule_span(monday, monday + timedelta(days=728), slots)

    # 週三開學時第 1 週的週一比開始日早兩天：加 726 天就進第 105 週，
    # 期間只有 726 天，舊上限（728）完全擋不住。
    wednesday = date(2026, 1, 7)  # 週三
    svc.validate_schedule(wednesday, wednesday + timedelta(days=725), slots)
    with pytest.raises(BadRequestError):
        svc.validate_schedule(wednesday, wednesday + timedelta(days=726), slots)


def test_queue_reclaim_clears_stale_reclaimed_flag_while_machines_remain(
    session, monkeypatch
):
    """名下還有機器時舊的 resources_reclaimed_at 要清掉，否則回收失敗不重試。

    封存前旗標殘留、這次又有一台查不到 PVE（失敗），迴圈後機器仍在，
    旗標不可保留，否則排程候選查詢與班級頁都不會再給重試機會。
    """
    item = _class()
    item.resources_reclaimed_at = get_datetime_utc()
    session.add(item)
    session.commit()
    resources = [SimpleNamespace(vmid=101, trashed_at=None)]
    lookups = iter([resources, resources])
    monkeypatch.setattr(
        svc.resource_repo,
        "get_resources_by_teaching_class",
        lambda **_kw: next(lookups),
    )
    monkeypatch.setattr(
        svc.deletion_service, "list_active_for_vmids", lambda **_kw: set()
    )

    def find(_vmid):
        raise RuntimeError("pve down")

    monkeypatch.setattr(svc.proxmox_service, "find_resource", find)
    result = svc.queue_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=False
    )
    assert [f["vmid"] for f in result["failed"]] == [101]
    assert item.resources_reclaimed_at is None
    assert item.reclaim_requested_at is not None


def test_queue_reclaim_does_not_mark_reclaimed_while_provisioning_in_flight(
    session, monkeypatch
):
    """名下沒有機器、但建機工作還沒結束時，不可寫入回收旗標。

    封存當下第一台機器可能還在 clone：這一刻的「沒有機器」不是回收完成，
    若寫入旗標，worker 之後把機器建出來又丟棄失敗時就再也沒有重試機會。
    """
    from app.models import BatchProvisionJobStatus

    item = _class()
    session.add(item)
    session.commit()
    session.add(
        BatchProvisionJob(
            teaching_class_id=item.id,
            resource_type="lxc",
            hostname_prefix="x",
            template_params={},
            status=BatchProvisionJobStatus.running,
            created_at=get_datetime_utc(),
        )
    )
    session.commit()
    monkeypatch.setattr(
        svc.resource_repo,
        "get_resources_by_teaching_class",
        lambda **_kw: [],
    )
    monkeypatch.setattr(
        svc.deletion_service, "list_active_for_vmids", lambda **_kw: set()
    )

    result = svc.queue_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=False
    )

    assert result == {
        "queued_vmids": [],
        "in_progress_vmids": [],
        "cleaned_vmids": [],
        "mining_review_vmids": [],
        "failed": [],
    }
    assert item.resources_reclaimed_at is None


def test_archive_and_reclaim_clears_stale_reclaimed_flag(session, monkeypatch):
    """封存開始就清掉殘留的回收旗標，回收失敗後排程還能重試。"""
    from app.services.classroom import vnc_session_manager as vsm_module

    item = _class()
    item.resources_reclaimed_at = get_datetime_utc()
    session.add(item)
    session.commit()
    monkeypatch.setattr(svc, "cancel_jobs", lambda *_a, **_k: None)
    monkeypatch.setattr(svc, "clear_schedule_windows", lambda *_a, **_k: None)
    monkeypatch.setattr(
        svc.class_capacity_service, "release", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        svc, "queue_reclaim", lambda **_kw: {"queued_vmids": []}
    )
    monkeypatch.setattr(
        vsm_module.vnc_session_manager,
        "stop_sessions_for_class_sync",
        lambda class_id, **_k: None,
    )

    svc.archive_and_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=True
    )

    session.refresh(item)
    assert item.resources_reclaimed_at is None


def test_archive_and_reclaim_defers_reclaimed_mark_while_provisioning(
    session, monkeypatch
):
    """封存時建機工作還在進行：queue_reclaim 不可寫入回收旗標。

    cancel_jobs 會把工作標成 cancelled，單看狀態抓不到還在 clone 的
    worker，所以封存要在取消之前判斷，並把結果傳給 queue_reclaim。
    """
    from app.models import BatchProvisionJobStatus
    from app.services.classroom import vnc_session_manager as vsm_module
    from app.services.teaching import class_status_service

    item = _class()
    session.add(item)
    session.commit()
    session.add(
        BatchProvisionJob(
            teaching_class_id=item.id,
            resource_type="lxc",
            hostname_prefix="x",
            template_params={},
            status=BatchProvisionJobStatus.running,
            created_at=get_datetime_utc(),
        )
    )
    session.commit()
    seen: list[dict] = []
    monkeypatch.setattr(svc, "cancel_jobs", lambda *_a, **_k: None)
    monkeypatch.setattr(svc, "clear_schedule_windows", lambda *_a, **_k: None)
    monkeypatch.setattr(
        svc.class_capacity_service, "release", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        svc, "queue_reclaim", lambda **kw: seen.append(kw) or {"queued_vmids": []}
    )
    monkeypatch.setattr(
        class_status_service, "job_in_progress", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        vsm_module.vnc_session_manager,
        "stop_sessions_for_class_sync",
        lambda class_id, **_k: None,
    )

    svc.archive_and_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=True
    )

    assert seen[0]["provision_in_flight"] is True


def test_archive_and_reclaim_stops_classroom_sessions(session, monkeypatch):
    """封存要停掉這個班的直播與監看，停止失敗也不能擋住封存與機器回收。"""
    from app.services.classroom import vnc_session_manager as vsm_module

    item = _class()
    session.add(item)
    session.commit()
    stopped: list[uuid.UUID] = []
    monkeypatch.setattr(svc, "cancel_jobs", lambda *_a, **_k: None)
    monkeypatch.setattr(svc, "clear_schedule_windows", lambda *_a, **_k: None)
    monkeypatch.setattr(
        svc.class_capacity_service, "release", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        svc, "queue_reclaim", lambda **_kw: {"queued_vmids": [101]}
    )
    monkeypatch.setattr(
        vsm_module.vnc_session_manager,
        "stop_sessions_for_class_sync",
        lambda class_id, **_k: stopped.append(class_id),
    )

    result = svc.archive_and_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=True
    )

    assert stopped == [item.id]
    assert result == {"queued_vmids": [101]}
    session.refresh(item)
    assert item.status == "archived" or str(item.status).endswith("archived")


def test_archive_and_reclaim_continues_when_stopping_sessions_fails(
    session, monkeypatch
):
    """停止 session 拋錯時封存仍要完成：記 ERROR 後繼續回收，不要把班級留在 active。"""
    from app.services.classroom import vnc_session_manager as vsm_module

    item = _class()
    session.add(item)
    session.commit()
    monkeypatch.setattr(svc, "cancel_jobs", lambda *_a, **_k: None)
    monkeypatch.setattr(svc, "clear_schedule_windows", lambda *_a, **_k: None)
    monkeypatch.setattr(
        svc.class_capacity_service, "release", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        svc, "queue_reclaim", lambda **_kw: {"queued_vmids": []}
    )

    def boom(*_a, **_k):
        raise RuntimeError("loop busy")

    monkeypatch.setattr(
        vsm_module.vnc_session_manager, "stop_sessions_for_class_sync", boom
    )

    result = svc.archive_and_reclaim(
        session=session, item=item, requested_by=uuid.uuid4(), force=True
    )

    assert result == {"queued_vmids": []}
    session.refresh(item)
    assert str(item.status).endswith("archived")
