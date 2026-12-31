"""app.services.scheduling.recurrence_scheduler 的分支覆蓋測試（假 session／monkeypatch）。"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import NotFoundError, ProxmoxError, PveTaskFailedError
from app.models import (
    BatchProvisionJob,
    BatchProvisionTask,
    TeachingClass,
    TeachingClassStatus,
    VMRequest,
)
from app.services.scheduling import recurrence_scheduler as rs
from app.services.scheduling import support as scheduling_support
from app.services.scheduling.recurrence import SchedulePolicy

NOW = datetime(2026, 10, 14, 8, 0, tzinfo=UTC)


class _FakeSession:
    """依 select 的主體 model 回傳固定資料；``get`` 依 id 查表。"""

    def __init__(
        self,
        rows: dict[type, list] | None = None,
        objects: dict[Any, Any] | None = None,
    ) -> None:
        self.rows = rows or {}
        self.objects = objects or {}
        self.added: list = []
        self.commits = 0

    def exec(self, statement):
        entity = statement.column_descriptions[0]["entity"]
        rows = list(self.rows.get(entity, []))
        return SimpleNamespace(
            all=lambda: rows,
            first=lambda: rows[0] if rows else None,
        )

    def get(self, _model, key):
        return self.objects.get(key)

    def refresh(self, _obj, **_kwargs):
        # 假 session 不鎖列；重讀時直接沿用 objects 裡的最新物件
        return None

    def add(self, obj) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _use_session(monkeypatch, session: _FakeSession) -> _FakeSession:
    monkeypatch.setattr(rs, "Session", lambda engine: session)
    return session


def _class(**overrides) -> SimpleNamespace:
    defaults: dict = {
        "id": uuid.uuid4(),
        "owner_id": uuid.uuid4(),
        "status": TeachingClassStatus.active,
        "timezone": "Asia/Taipei",
        "start_date": date(2026, 9, 1),
        "end_date": date(2027, 1, 31),
        "resources_reclaimed_at": None,
        "reclaim_requested_at": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _job(**overrides) -> SimpleNamespace:
    defaults: dict = {
        "id": uuid.uuid4(),
        "teaching_class_id": uuid.uuid4(),
        "next_window_start": None,
        "next_window_end": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


# ---------------------------------------------------------------------------
# process_recurrence_windows
# ---------------------------------------------------------------------------


def test_recurrence_windows_refresh_requests(monkeypatch) -> None:
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    monkeypatch.setattr(rs, "_process_expired_class_lifecycle", lambda *, now: None)
    window = (NOW + timedelta(days=1), NOW + timedelta(days=1, hours=2))
    valid = SimpleNamespace(
        id=1, recurrence_rule="valid", next_window_end=NOW + timedelta(hours=1)
    )
    exhausted = SimpleNamespace(
        id=2,
        recurrence_rule="exhausted",
        recurrence_duration_minutes=60,
        schedule_timezone=None,
        next_window_start=NOW - timedelta(days=1),
        next_window_end=NOW - timedelta(hours=1),
    )
    broken = SimpleNamespace(
        id=3,
        recurrence_rule="broken",
        recurrence_duration_minutes=60,
        schedule_timezone="Bad/Zone",
        next_window_end=None,
    )
    fresh = SimpleNamespace(
        id=4,
        recurrence_rule="fresh",
        recurrence_duration_minutes=None,
        schedule_timezone=None,
        next_window_start=None,
        next_window_end=None,
    )

    def _next(*, rule, duration_minutes, timezone, after):
        assert after == NOW
        if rule == "broken":
            raise ValueError("bad rrule")
        return None if rule == "exhausted" else window

    monkeypatch.setattr(rs, "compute_next_window", _next)
    session = _use_session(
        monkeypatch,
        _FakeSession({VMRequest: [valid, exhausted, broken, fresh]}),
    )

    rs.process_recurrence_windows()

    assert exhausted.next_window_start is None
    assert exhausted.next_window_end is None
    assert (fresh.next_window_start, fresh.next_window_end) == window
    assert session.added == [exhausted, fresh]
    assert session.commits == 1


def test_recurrence_windows_refresh_batch_jobs(monkeypatch) -> None:
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    monkeypatch.setattr(rs, "_process_expired_class_lifecycle", lambda *, now: None)
    window = (NOW + timedelta(hours=2), NOW + timedelta(hours=4))
    active_class = _class()
    archived_class = _class(status=TeachingClassStatus.archived)
    # 課表資料壞掉、算不出時段的班級；以及之後都沒課了的班級
    broken_class = _class()
    finished_class = _class()

    no_class_with_window = _job(
        next_window_start=NOW - timedelta(hours=2),
        next_window_end=NOW - timedelta(hours=1),
    )
    archived_no_window = _job(teaching_class_id=archived_class.id)
    still_valid = _job(
        teaching_class_id=active_class.id,
        next_window_end=NOW + timedelta(minutes=30),
    )
    broken = _job(teaching_class_id=broken_class.id)
    broken_sibling = _job(teaching_class_id=broken_class.id)
    fresh = _job(teaching_class_id=active_class.id)
    fresh_sibling = _job(teaching_class_id=active_class.id)
    exhausted = _job(
        teaching_class_id=finished_class.id,
        next_window_start=NOW - timedelta(days=7),
        next_window_end=NOW - timedelta(days=7),
    )
    computed: list[tuple[uuid.UUID, datetime]] = []

    def _window(_session, teaching_class, now):
        computed.append((teaching_class.id, now))
        if teaching_class is broken_class:
            raise ValueError("bad slots")
        return None if teaching_class is finished_class else window

    monkeypatch.setattr(rs, "_class_boot_window", _window)
    session = _use_session(
        monkeypatch,
        _FakeSession(
            {
                BatchProvisionJob: [
                    no_class_with_window,
                    archived_no_window,
                    still_valid,
                    broken,
                    broken_sibling,
                    fresh,
                    fresh_sibling,
                    exhausted,
                ]
            },
            {
                item.id: item
                for item in (active_class, archived_class, broken_class, finished_class)
            },
        ),
    )

    rs.process_recurrence_windows()

    assert no_class_with_window.next_window_start is None
    assert no_class_with_window.next_window_end is None
    assert (fresh.next_window_start, fresh.next_window_end) == window
    assert (fresh_sibling.next_window_start, fresh_sibling.next_window_end) == window
    assert (broken.next_window_start, broken_sibling.next_window_start) == (None, None)
    assert (exhausted.next_window_start, exhausted.next_window_end) == (None, None)
    assert session.added == [no_class_with_window, fresh, fresh_sibling, exhausted]
    assert session.commits == 1
    # 開機時段每個班級一輪只算一次，算不出來的班級也只試一次
    assert computed == [
        (broken_class.id, NOW),
        (active_class.id, NOW),
        (finished_class.id, NOW),
    ]


# ---------------------------------------------------------------------------
# process_scheduled_boot
# ---------------------------------------------------------------------------


def _policy(**overrides) -> SchedulePolicy:
    values = {
        "boot_batch_size": 1,
        "boot_batch_interval_seconds": 7,
        "boot_lead_time_minutes": 5,
        "window_grace_minutes": 30,
        "practice_session_hours": 3,
        "practice_warning_minutes": 30,
        "expiry_warning_hours": 24,
    }
    values.update(overrides)
    return SchedulePolicy(**values)


def _session_policy(*, session: Any) -> SchedulePolicy:
    return _policy()


def test_scheduled_boot_batches_and_survives_failures(monkeypatch) -> None:
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    monkeypatch.setattr(rs, "get_schedule_policy", _session_policy)
    end = NOW + timedelta(hours=1)
    first = SimpleNamespace(
        id=uuid.uuid4(),
        vmid=101,
        actual_node=None,
        assigned_node="pve1",
        next_window_end=end,
        resource_type="lxc",
    )
    no_vmid = SimpleNamespace(id=uuid.uuid4(), vmid=None)
    batch_spec = rs._BootSpec(
        request_id=uuid.uuid4(),
        vmid=202,
        node="pve2",
        window_end=end,
        resource_type="qemu",
        grace_already_in_window=True,
    )
    _use_session(monkeypatch, _FakeSession({VMRequest: [first, no_vmid]}))
    monkeypatch.setattr(
        rs,
        "_filter_due_for_boot",
        lambda *, session, requests, grace_minutes: requests,
    )
    monkeypatch.setattr(rs, "_batch_boot_specs", lambda *, session, now: [batch_spec])
    booted: list[rs._BootSpec] = []

    def _boot(*, spec, grace):
        booted.append(spec)
        assert grace == timedelta(minutes=30)
        if spec.vmid == 101:
            raise RuntimeError("pve refused")

    monkeypatch.setattr(rs, "_boot_one", _boot)
    sleeps: list[float] = []
    monkeypatch.setattr(rs.time, "sleep", sleeps.append)

    rs.process_scheduled_boot()

    assert [s.vmid for s in booted] == [101, 202]
    assert booted[0].node == "pve1"
    assert booted[0].resource_type == "lxc"
    assert sleeps == [7]


# ---------------------------------------------------------------------------
# process_auto_stops
# ---------------------------------------------------------------------------


def test_auto_stops_prunes_stale_keys_and_logs_failures(monkeypatch) -> None:
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    _use_session(monkeypatch, _FakeSession())
    resource = SimpleNamespace(
        vmid=5, auto_stop_at=NOW - timedelta(minutes=1), auto_stop_reason="x"
    )
    tracked = {(99, None): 1.0, (5, resource.auto_stop_at): 2.0}
    monkeypatch.setattr(rs, "_shutdown_requested_at", tracked)
    monkeypatch.setattr(
        rs.resource_repo, "list_due_auto_stops", lambda *, session, now: [resource]
    )
    stopped: list = []

    def _stop(*, resource):
        stopped.append(resource.vmid)
        raise RuntimeError("pve down")

    monkeypatch.setattr(rs, "_stop_one", _stop)

    rs.process_auto_stops()

    assert stopped == [5]
    assert tracked == {(5, resource.auto_stop_at): 2.0}


# ---------------------------------------------------------------------------
# _process_expired_class_lifecycle
# ---------------------------------------------------------------------------


def test_expired_class_lifecycle_archives_and_retries(monkeypatch) -> None:
    past = date(2026, 10, 1)
    expired_ok = _class(end_date=past)
    expired_gone = _class(end_date=past)
    expired_already_archived = _class(end_date=past)
    expired_boom = _class(end_date=past)
    broken = _class(end_date=None)
    not_expired = _class()
    retry_ok = _class(status=TeachingClassStatus.archived, end_date=past)
    retry_gone = _class(status=TeachingClassStatus.archived, end_date=past)
    retry_boom = _class(
        status=TeachingClassStatus.archived,
        end_date=past,
        reclaim_requested_at=NOW - timedelta(hours=1),
    )
    retry_recent = _class(
        status=TeachingClassStatus.archived,
        end_date=past,
        reclaim_requested_at=NOW - timedelta(minutes=1),
    )
    retry_now_done = _class(status=TeachingClassStatus.archived, end_date=past)
    reclaimed = _class(
        status=TeachingClassStatus.archived,
        end_date=past,
        resources_reclaimed_at=NOW - timedelta(days=1),
    )
    candidates = [
        expired_ok,
        expired_gone,
        expired_already_archived,
        expired_boom,
        broken,
        not_expired,
        retry_ok,
        retry_gone,
        retry_boom,
        retry_recent,
        retry_now_done,
        reclaimed,
    ]
    # 第二階段重讀時：gone 已不存在、already_archived 已封存、now_done 已回收完
    objects = {
        expired_ok.id: expired_ok,
        expired_already_archived.id: _class(
            id=expired_already_archived.id, status=TeachingClassStatus.archived
        ),
        expired_boom.id: expired_boom,
        retry_ok.id: retry_ok,
        retry_boom.id: retry_boom,
        retry_now_done.id: _class(
            id=retry_now_done.id,
            status=TeachingClassStatus.archived,
            resources_reclaimed_at=NOW,
        ),
    }
    _use_session(monkeypatch, _FakeSession({TeachingClass: candidates}, objects))
    archived: list = []
    retried: list = []

    def _archive(*, session, item, requested_by, force):
        assert force is True
        assert requested_by == item.owner_id
        if item is expired_boom:
            raise RuntimeError("archive failed")
        archived.append(item.id)
        return {"queued_vmids": [1, 2], "failed": []}

    def _queue(*, session, item, requested_by, force):
        if item is retry_boom:
            raise RuntimeError("queue failed")
        retried.append(item.id)
        return {"queued_vmids": [3], "in_progress_vmids": [], "failed": [4]}

    monkeypatch.setattr(rs.class_lifecycle_service, "archive_and_reclaim", _archive)
    monkeypatch.setattr(rs.class_lifecycle_service, "queue_reclaim", _queue)

    rs._process_expired_class_lifecycle(now=NOW)

    assert archived == [expired_ok.id]
    assert retried == [retry_ok.id]


def test_expired_class_lifecycle_skips_class_extended_before_its_turn(
    monkeypatch,
) -> None:
    """第一班封存期間第二班被延長：輪到第二班時要重讀並重新判斷到期。"""
    past = date(2026, 10, 1)
    first = _class(end_date=past)
    extended = _class(end_date=past)
    candidates = [first, extended]
    objects = {first.id: first, extended.id: extended}
    _use_session(monkeypatch, _FakeSession({TeachingClass: candidates}, objects))

    def _archive(*, session, item, requested_by, force):
        # 封存第一班花了很久，這段期間老師把第二班延長到 2027 年
        extended.end_date = date(2027, 1, 31)
        return {"queued_vmids": [], "failed": []}

    monkeypatch.setattr(rs.class_lifecycle_service, "archive_and_reclaim", _archive)
    monkeypatch.setattr(
        rs.class_lifecycle_service,
        "queue_reclaim",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("should not retry")),
    )

    rs._process_expired_class_lifecycle(now=NOW)

    # 只有第一班被封存，延長後的第二班沒有被處理
    assert extended.status == TeachingClassStatus.active


# ---------------------------------------------------------------------------
# _batch_boot_specs
# ---------------------------------------------------------------------------


def test_batch_boot_specs_filters_tasks(monkeypatch) -> None:
    window_end = NOW + timedelta(hours=1)
    teaching_class = _class()
    disabled_job = _job()  # 找不到班級 → 不排程
    job = _job(
        teaching_class_id=teaching_class.id,
        next_window_start=NOW - timedelta(minutes=5),
        next_window_end=window_end,
    )
    tasks = [SimpleNamespace(vmid=v) for v in (None, 1, 2, 3, 4, 5, 6, 7, 8)]
    resources = {
        2: SimpleNamespace(teaching_class_id=uuid.uuid4(), auto_stop_at=None),
        3: SimpleNamespace(
            teaching_class_id=teaching_class.id,
            auto_stop_at=window_end + timedelta(minutes=1),
            auto_stop_reason="window_grace",
        ),
    }
    own = SimpleNamespace(teaching_class_id=teaching_class.id, auto_stop_at=None)
    for vmid in (4, 5, 6, 7, 8):
        resources[vmid] = own
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: resources.get(vmid),
    )

    def _info(*, vmid):
        if vmid == 4:
            raise ProxmoxError("connection down")
        return {
            5: None,
            6: {"status": "running", "node": "pve1", "type": "qemu"},
            7: {"status": "stopped", "node": "pve2", "type": "lxc"},
            8: {"status": "stopped", "node": "pve3", "type": "qemu"},
        }[vmid]

    monkeypatch.setattr(rs, "_resource_info", _info)
    grace_stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: grace_stops.append(kw)
    )
    session = _FakeSession(
        {BatchProvisionJob: [disabled_job, job], BatchProvisionTask: tasks},
        {teaching_class.id: teaching_class},
    )

    specs = rs._batch_boot_specs(session=session, now=NOW)

    assert [(s.vmid, s.node, s.resource_type) for s in specs] == [
        (7, "pve2", "lxc"),
        (8, "pve3", "qemu"),
    ]
    assert all(s.grace_already_in_window for s in specs)
    assert all(s.request_id == job.id for s in specs)
    assert [(g["vmid"], g["auto_stop_at"]) for g in grace_stops] == [(6, window_end)]


def test_batch_boot_specs_boots_stopped_machine_with_later_practice_quota(
    monkeypatch,
) -> None:
    """課前練習留下的較晚 auto_stop_at（practice_quota）不是「已開過機」的證明。

    機器從 guest 內部關掉後仍要照時段開機，開機後也要保留較晚的關機時間。
    """
    window_end = NOW + timedelta(hours=1)
    teaching_class = _class()
    job = _job(
        teaching_class_id=teaching_class.id,
        next_window_start=NOW - timedelta(minutes=5),
        next_window_end=window_end,
    )
    later = window_end + timedelta(hours=1)
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            teaching_class_id=teaching_class.id,
            auto_stop_at=later,
            auto_stop_reason="practice_quota",
        ),
    )
    monkeypatch.setattr(
        rs,
        "_resource_info",
        lambda *, vmid: {"status": "stopped", "node": "pve1", "type": "qemu"},
    )
    session = _FakeSession(
        {BatchProvisionJob: [job], BatchProvisionTask: [SimpleNamespace(vmid=7)]},
        {teaching_class.id: teaching_class},
    )

    specs = rs._batch_boot_specs(session=session, now=NOW)

    assert [(s.vmid, s.preserve_auto_stop_at) for s in specs] == [(7, later)]


def test_batch_boot_specs_keeps_later_stop_for_running_machine(monkeypatch) -> None:
    """已在跑且已有較晚關機時間的機器，不要用時段結束覆寫它。"""
    window_end = NOW + timedelta(hours=1)
    teaching_class = _class()
    job = _job(
        teaching_class_id=teaching_class.id,
        next_window_start=NOW - timedelta(minutes=5),
        next_window_end=window_end,
    )
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            teaching_class_id=teaching_class.id,
            auto_stop_at=window_end + timedelta(hours=2),
            auto_stop_reason="practice_quota",
        ),
    )
    monkeypatch.setattr(
        rs,
        "_resource_info",
        lambda *, vmid: {"status": "running", "node": "pve1", "type": "qemu"},
    )
    grace_stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: grace_stops.append(kw)
    )
    session = _FakeSession(
        {BatchProvisionJob: [job], BatchProvisionTask: [SimpleNamespace(vmid=7)]},
        {teaching_class.id: teaching_class},
    )

    assert rs._batch_boot_specs(session=session, now=NOW) == []
    assert grace_stops == []


# ---------------------------------------------------------------------------
# _filter_due_for_boot
# ---------------------------------------------------------------------------


def test_filter_due_for_boot(monkeypatch) -> None:
    window_end = NOW + timedelta(hours=1)

    def _req(vmid):
        return SimpleNamespace(
            vmid=vmid,
            actual_node=None,
            assigned_node="pve1" if vmid != 6 else None,
            next_window_end=window_end,
            resource_type="vm",
        )

    reqs = {v: _req(v) for v in (None, 1, 2, 3, 4, 5, 6)}
    resources = {
        2: SimpleNamespace(auto_stop_at=window_end, auto_stop_reason="window_grace"),
        3: SimpleNamespace(auto_stop_at=None),
        4: SimpleNamespace(auto_stop_at=NOW - timedelta(days=1)),
        5: SimpleNamespace(auto_stop_at=None),
        6: SimpleNamespace(auto_stop_at=None),
    }
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: resources.get(vmid),
    )

    def _status(node, vmid, rtype):
        assert rtype == "qemu"
        if vmid == 4:
            raise ProxmoxError("status failed")
        if vmid == 6:
            assert node == ""
        return {"status": "running" if vmid == 3 else "stopped"}

    monkeypatch.setattr(rs.proxmox_service, "get_status", _status)
    grace_stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: grace_stops.append(kw)
    )

    due = rs._filter_due_for_boot(
        session=_FakeSession(), requests=list(reqs.values()), grace_minutes=10
    )

    assert [r.vmid for r in due] == [4, 5, 6]
    assert [(g["vmid"], g["auto_stop_at"]) for g in grace_stops] == [
        (3, window_end + timedelta(minutes=10))
    ]


def test_filter_due_for_boot_treats_practice_quota_stop_as_not_booted(
    monkeypatch,
) -> None:
    """auto_stop_reason 不是 window_grace 時，較晚的 auto_stop_at 不跳過開機。"""
    window_end = NOW + timedelta(hours=1)
    req = SimpleNamespace(
        vmid=7,
        actual_node=None,
        assigned_node="pve1",
        next_window_end=window_end,
        resource_type="vm",
    )
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            auto_stop_at=window_end + timedelta(hours=1),
            auto_stop_reason="practice_quota",
        ),
    )
    monkeypatch.setattr(
        rs.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )
    grace_stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: grace_stops.append(kw)
    )

    due = rs._filter_due_for_boot(
        session=_FakeSession(), requests=[req], grace_minutes=10
    )

    assert [r.vmid for r in due] == [7]
    assert grace_stops == []


# ---------------------------------------------------------------------------
# _boot_one / _write_window_grace_stop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("in_window", [False, True])
def test_boot_one_qemu_sets_auto_stop(monkeypatch, in_window: bool) -> None:
    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(
        rs.proxmox_service, "find_resource", lambda vmid: {"vmid": vmid, "node": "pve1"}
    )
    monkeypatch.setattr(rs.proxmox_service, "control", lambda *a: None)
    stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: stops.append(kw)
    )
    end = NOW + timedelta(hours=1)
    rs._boot_one(
        spec=rs._BootSpec(
            request_id=uuid.uuid4(),
            vmid=3,
            node="pve1",
            window_end=end,
            resource_type="qemu",
            grace_already_in_window=in_window,
        ),
        grace=timedelta(minutes=5),
    )
    expected = end if in_window else end + timedelta(minutes=5)
    assert stops[0]["auto_stop_at"] == expected
    assert stops[0]["auto_stop_reason"] == "window_grace"


def test_boot_one_preserves_later_auto_stop(monkeypatch) -> None:
    """開機後寫關機時間時，較晚的既有時間（練習／延長）不能被時段結束縮短。"""
    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(
        rs.proxmox_service, "find_resource", lambda vmid: {"vmid": vmid, "node": "pve1"}
    )
    monkeypatch.setattr(rs.proxmox_service, "control", lambda *a: None)
    stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: stops.append(kw)
    )
    end = NOW + timedelta(hours=1)
    later = end + timedelta(hours=2)
    rs._boot_one(
        spec=rs._BootSpec(
            request_id=uuid.uuid4(),
            vmid=3,
            node="pve1",
            window_end=end,
            resource_type="qemu",
            preserve_auto_stop_at=later,
        ),
        grace=timedelta(minutes=5),
    )
    assert stops[0]["auto_stop_at"] == later


def test_boot_one_skips_machine_being_converted_to_template(
    monkeypatch, caplog
) -> None:
    """轉換任務入列後、worker 撿起前範本列已是 creating：定期開機要跳過，
    不送開機、不寫自動關機；轉換完成後下一輪仍能照常開。"""
    from app.services.resource import resource_service

    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(
        rs.proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1"},
    )
    controls: list[tuple] = []
    monkeypatch.setattr(
        rs.proxmox_service, "control", lambda *args: controls.append(args)
    )
    stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: stops.append(kw)
    )
    converting = {"value": True}
    monkeypatch.setattr(
        resource_service,
        "_is_converting_to_template",
        lambda session, vmid: converting["value"],
    )
    spec = rs._BootSpec(
        request_id=uuid.uuid4(),
        vmid=3,
        node="pve1",
        window_end=NOW + timedelta(hours=1),
        resource_type="qemu",
    )

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        rs._boot_one(spec=spec, grace=timedelta(minutes=5))

    assert controls == []
    assert stops == []
    assert "Skip scheduled boot: converting to template vmid=3" in caplog.text

    # 轉換完成後下一輪照常開機，跳過不影響這台之後的排程
    converting["value"] = False
    rs._boot_one(spec=spec, grace=timedelta(minutes=5))

    assert controls == [("pve1", 3, "qemu", "start")]
    assert len(stops) == 1


def test_boot_one_propagates_converting_lookup_failure(monkeypatch) -> None:
    """查不到有沒有在轉換時不可當成「沒有」照常開機：例外往外拋。"""
    from app.services.resource import resource_service

    _use_session(monkeypatch, _FakeSession())
    controls: list[tuple] = []
    monkeypatch.setattr(
        rs.proxmox_service, "control", lambda *args: controls.append(args)
    )

    def lookup_failed(session, vmid: int) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        resource_service, "_is_converting_to_template", lookup_failed
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        rs._boot_one(
            spec=rs._BootSpec(
                request_id=uuid.uuid4(),
                vmid=3,
                node="pve1",
                window_end=NOW + timedelta(hours=1),
                resource_type="qemu",
            ),
            grace=timedelta(minutes=5),
        )

    assert controls == []


def test_write_window_grace_stop_without_window_is_noop(monkeypatch) -> None:
    monkeypatch.setattr(
        rs.resource_repo,
        "set_auto_stop",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no write")),
    )
    rs._write_window_grace_stop(
        session=_FakeSession(), vmid=1, window_end=None, grace_minutes=5
    )


# ---------------------------------------------------------------------------
# _stop_one / _resource_info / _chunk
# ---------------------------------------------------------------------------


@pytest.fixture
def stop_env(monkeypatch) -> dict[str, Any]:
    env: dict[str, Any] = {
        "info": None,
        "actions": [],
        "cleared": [],
        "fail": set(),
        "timeout": set(),
    }
    monkeypatch.setattr(rs, "_shutdown_requested_at", {})
    monkeypatch.setattr(rs, "_resource_info", lambda *, vmid: env["info"])
    _use_session(monkeypatch, _FakeSession())

    def _control(node, vmid, rtype, action):
        env["actions"].append(action)
        if action in env["timeout"]:
            raise TimeoutError(f"{action} still running")
        if action in env["fail"]:
            raise ProxmoxError(f"{action} failed")

    monkeypatch.setattr(rs.proxmox_service, "control", _control)
    # _stop_one_unlocked 與 _clear_auto_stop 取得租約後都要重讀現值；
    # 假 session 讀不到列，固定回傳和 _resource() 相同的 auto_stop_at。
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            vmid=vmid, auto_stop_at=NOW, auto_stop_reason="window_grace"
        ),
    )
    monkeypatch.setattr(rs.mining_repo, "has_open_incident", lambda **kw: False)
    monkeypatch.setattr(
        rs.resource_repo,
        "set_auto_stop",
        lambda **kw: env["cleared"].append(kw["vmid"]),
    )
    monkeypatch.setattr(rs.time, "monotonic", lambda: 500.0)
    return env


def _resource(vmid: int = 9) -> SimpleNamespace:
    return SimpleNamespace(vmid=vmid, auto_stop_at=NOW, auto_stop_reason="window_grace")


def test_stop_one_clears_schedule_when_machine_gone(stop_env) -> None:
    rs._stop_one(resource=_resource())
    assert stop_env["cleared"] == [9]
    assert stop_env["actions"] == []


def test_stop_one_gives_up_when_hard_stop_also_fails(stop_env) -> None:
    stop_env["info"] = {"node": "pve1", "type": "lxc", "status": "running"}
    stop_env["fail"] = {"shutdown", "stop"}
    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown", "stop"]
    assert rs._shutdown_requested_at == {}


def test_stop_one_shutdown_timeout_is_tracked_not_forced(stop_env, monkeypatch) -> None:
    """等待上限到了不代表沒送出：登記送出時間，300 秒內不強制斷電。"""
    stop_env["info"] = {"node": "pve1", "type": "lxc", "status": "running"}
    stop_env["timeout"] = {"shutdown"}

    rs._stop_one(resource=_resource())

    assert stop_env["actions"] == ["shutdown"]
    assert stop_env["cleared"] == []
    assert rs._shutdown_requested_at

    # 寬限期內下一輪只等，不再送一次關機、更不強制斷電
    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown"]

    # 滿 300 秒還在跑才升級成強制斷電
    monkeypatch.setattr(
        rs.time, "monotonic", lambda: 500.0 + rs.FORCE_STOP_AFTER_SECONDS
    )
    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown", "stop"]


def test_resource_info_returns_none_for_missing_or_empty(monkeypatch) -> None:
    monkeypatch.setattr(scheduling_support, "find_resource_strict", lambda vmid: {})
    assert rs._resource_info(vmid=1) is None

    def _gone(_vmid):
        raise NotFoundError("gone")

    monkeypatch.setattr(scheduling_support, "find_resource_strict", _gone)
    assert rs._resource_info(vmid=1) is None

    monkeypatch.setattr(
        scheduling_support, "find_resource_strict", lambda vmid: {"node": "pve1"}
    )
    assert rs._resource_info(vmid=1) == {"node": "pve1"}


def test_chunk_sizes() -> None:
    assert rs._chunk([1, 2, 3], 0) == [[1, 2, 3]]
    assert rs._chunk([1, 2, 3], 2) == [[1, 2], [3]]


# ---------------------------------------------------------------------------
# 回歸：L-631 / M-284 / M-285 / M-286 / M-287
# ---------------------------------------------------------------------------


class _RollbackSession(_FakeSession):
    def __init__(self) -> None:
        super().__init__()
        self.rollbacks = 0

    def rollback(self) -> None:
        self.rollbacks += 1


def test_filter_due_for_boot_write_failure_rolls_back_and_skips(
    monkeypatch, caplog
) -> None:
    """執行中的機器寫入自動關機時間失敗時要 rollback、記 ERROR、這一筆
    不算待開機，且不能讓同一輪後面的申請跟著出錯。"""
    window_end = NOW + timedelta(hours=1)

    def _req(vmid: int) -> SimpleNamespace:
        return SimpleNamespace(
            vmid=vmid,
            actual_node=None,
            assigned_node="pve1",
            next_window_end=window_end,
            resource_type="vm",
        )

    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(auto_stop_at=None),
    )
    monkeypatch.setattr(
        rs.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: (
            {"status": "running"} if vmid == 3 else {"status": "stopped"}
        ),
    )

    def _set_auto_stop(**kw):
        if kw["vmid"] == 3:
            raise RuntimeError("commit failed")
        return None

    monkeypatch.setattr(rs.resource_repo, "set_auto_stop", _set_auto_stop)
    session = _RollbackSession()

    with caplog.at_level(logging.ERROR, logger=rs.logger.name):
        due = rs._filter_due_for_boot(
            session=session, requests=[_req(3), _req(5)], grace_minutes=10
        )

    assert [r.vmid for r in due] == [5]
    assert session.rollbacks == 1
    assert "Failed to write auto-stop for running vmid=3" in caplog.text


def test_filter_due_for_boot_status_failure_logs_warning(monkeypatch, caplog) -> None:
    """查不到狀態仍視為需要啟動，但要記下 vmid 與例外。"""
    req = SimpleNamespace(
        vmid=4,
        actual_node=None,
        assigned_node="pve1",
        next_window_end=NOW + timedelta(hours=1),
        resource_type="vm",
    )
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(auto_stop_at=None),
    )

    def _status(node, vmid, rtype):
        raise ProxmoxError("status failed")

    monkeypatch.setattr(rs.proxmox_service, "get_status", _status)

    with caplog.at_level(logging.WARNING, logger=rs.logger.name):
        due = rs._filter_due_for_boot(
            session=_FakeSession(), requests=[req], grace_minutes=10
        )

    assert [r.vmid for r in due] == [4]
    assert "cannot look up status for vmid=4" in caplog.text


def test_stop_one_skips_when_reread_shows_extended_stop(
    stop_env, monkeypatch
) -> None:
    """清單查出到處理之間使用者已延長，重讀看到較晚的 auto_stop_at
    就不能用舊值關機。"""
    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "running"}
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            vmid=vmid,
            auto_stop_at=NOW + timedelta(hours=3),
            auto_stop_reason="window_grace",
        ),
    )

    rs._stop_one(resource=_resource())

    assert stop_env["actions"] == []
    assert stop_env["cleared"] == []


def test_stop_one_skips_when_reread_shows_no_row_or_cleared_stop(
    stop_env, monkeypatch
) -> None:
    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "running"}

    monkeypatch.setattr(
        rs.resource_repo, "get_resource_by_vmid", lambda *, session, vmid: None
    )
    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == []

    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            vmid=vmid, auto_stop_at=None, auto_stop_reason=None
        ),
    )
    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == []
    assert stop_env["cleared"] == []


def test_clear_auto_stop_keeps_rescheduled_stop(stop_env, monkeypatch) -> None:
    """清除前現值已改期時不要把新的關機時間寫成 None。"""
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(
            vmid=vmid,
            auto_stop_at=NOW + timedelta(hours=3),
            auto_stop_reason="window_grace",
        ),
    )

    rs._clear_auto_stop(_resource())

    assert stop_env["cleared"] == []


def test_stop_one_skips_open_mining_incident(stop_env, monkeypatch) -> None:
    """未結案挖礦事件的機器可能是暫停中（仍回報 running），自動關機
    不能送 shutdown、更不能升級成強制斷電。"""
    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "running"}
    monkeypatch.setattr(rs.mining_repo, "has_open_incident", lambda **kw: True)

    rs._stop_one(resource=_resource())

    assert stop_env["actions"] == []
    assert stop_env["cleared"] == []


def test_stop_one_shutdown_task_failure_is_tracked_not_forced(
    stop_env, monkeypatch
) -> None:
    """關機任務以失敗結束代表已送出、guest 還在關：只登記送出時間，
    寬限期內不重送、滿 300 秒才升級成 stop。"""
    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "running"}

    def _control(node, vmid, rtype, action):
        stop_env["actions"].append(action)
        if action == "shutdown":
            raise PveTaskFailedError("powerdown failed")

    monkeypatch.setattr(rs.proxmox_service, "control", _control)

    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown"]
    assert stop_env["cleared"] == []
    assert rs._shutdown_requested_at

    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown"]

    monkeypatch.setattr(
        rs.time, "monotonic", lambda: 500.0 + rs.FORCE_STOP_AFTER_SECONDS
    )
    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown", "stop"]


# ---------------------------------------------------------------------------
# 逾時後的收尾：onboot 補寫、開機待補、租約衝突與每輪總時間上限
# ---------------------------------------------------------------------------


def test_stop_one_timeout_then_stopped_syncs_onboot_and_clears(
    stop_env, monkeypatch
) -> None:
    """shutdown 逾時後下一輪機器已停：先把 onboot 寫成 0 再清排程。"""
    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "running"}
    stop_env["timeout"] = {"shutdown"}
    sync_calls: list[tuple] = []
    monkeypatch.setattr(
        rs.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: sync_calls.append(
            (node, vmid, rtype, action)
        )
        or True,
    )

    rs._stop_one(resource=_resource())
    assert stop_env["actions"] == ["shutdown"]
    assert sync_calls == []
    assert stop_env["cleared"] == []

    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "stopped"}
    rs._stop_one(resource=_resource())

    assert sync_calls == [("pve1", 9, "qemu", "stop")]
    assert stop_env["cleared"] == [9]


def test_stop_one_stopped_sync_onboot_failure_logs_error(
    stop_env, monkeypatch, caplog
) -> None:
    """onboot 寫不進去要記 ERROR，不可默默略過（排程仍清掉，避免死循環）。"""
    stop_env["info"] = {"node": "pve1", "type": "qemu", "status": "stopped"}
    monkeypatch.setattr(rs.proxmox_service, "sync_onboot", lambda *args: False)

    with caplog.at_level(logging.ERROR, logger=rs.logger.name):
        rs._stop_one(resource=_resource())

    assert "onboot=0 not written" in caplog.text
    assert "vmid=9" in caplog.text
    assert stop_env["cleared"] == [9]


def test_boot_one_lxc_start_timeout_is_finalized_next_round(
    monkeypatch, caplog
) -> None:
    """LXC 開機逾時代表已送出：記 WARNING、留待補記錄，下一輪機器在
    執行時補做金鑰、密碼與 onboot=1，補完才移除記錄。"""
    from app.services.resource import resource_service

    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    monkeypatch.setattr(rs, "_pending_boot_finalize", {})
    monkeypatch.setattr(rs, "_pending_boot_next_vmid", None)
    monkeypatch.setattr(
        rs.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(auto_stop_at=None),
    )
    monkeypatch.setattr(
        rs.proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "lxc"},
    )

    def _control(node, vmid, rtype, action):
        raise TimeoutError("start still running")

    monkeypatch.setattr(rs.proxmox_service, "control", _control)
    lxc_calls: list[tuple] = []
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_platform_key",
        lambda **kw: lxc_calls.append(("key", kw["node"], kw["vmid"])) or True,
    )
    # 沒有待套用的密碼是第一次開機之後的正常狀態：回 False 也不能
    # 擋住收尾，否則記錄會永遠留著、onboot 與自動關機都寫不進去。
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_login_password",
        lambda **kw: lxc_calls.append(("password", kw["node"], kw["vmid"]))
        or False,
    )
    sync_calls: list[tuple] = []
    monkeypatch.setattr(
        rs.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: sync_calls.append(
            (node, vmid, rtype, action)
        )
        or True,
    )
    stops: list[dict] = []
    monkeypatch.setattr(
        rs.resource_repo, "set_auto_stop", lambda **kw: stops.append(kw)
    )
    end = NOW + timedelta(hours=1)
    spec = rs._BootSpec(
        request_id=uuid.uuid4(),
        vmid=77,
        node="pve1",
        window_end=end,
        resource_type="lxc",
    )

    with caplog.at_level(logging.WARNING, logger=rs.logger.name):
        rs._boot_one(spec=spec, grace=timedelta(minutes=5))

    # 逾時不是開機失敗：沒有補做收尾，也沒有寫自動關機
    assert lxc_calls == []
    assert sync_calls == []
    assert stops == []
    assert 77 in rs._pending_boot_finalize
    assert "still running" in caplog.text

    monkeypatch.setattr(
        rs,
        "_resource_info",
        lambda *, vmid: {"node": "pve1", "type": "lxc", "status": "running"},
    )
    rs._finalize_pending_boots()

    assert lxc_calls == [("key", "pve1", 77), ("password", "pve1", 77)]
    assert sync_calls == [("pve1", 77, "lxc", "start")]
    assert stops[0]["auto_stop_at"] == end + timedelta(minutes=5)
    assert rs._pending_boot_finalize == {}


def _finalize_setup(
    monkeypatch,
    *,
    key_ok: bool = True,
    password_ok: bool = True,
    held: bool = False,
    applying: bool = False,
    current_auto_stop=None,
    current_exists: bool = True,
    status: str = "running",
) -> dict[str, Any]:
    """待補開機收尾的假環境：記錄金鑰／密碼、sync_onboot 與 set_auto_stop。"""
    from app.services.resource import resource_service

    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    monkeypatch.setattr(rs, "_pending_boot_finalize", {})
    monkeypatch.setattr(rs, "_pending_boot_next_vmid", None)
    env: dict[str, Any] = {
        "key_calls": [],
        "password_calls": [],
        "sync_calls": [],
        "stops": [],
    }

    def _get_resource(*, session, vmid):
        if not current_exists:
            return None
        return SimpleNamespace(auto_stop_at=current_auto_stop)

    monkeypatch.setattr(rs.resource_repo, "get_resource_by_vmid", _get_resource)
    monkeypatch.setattr(
        rs.mining_guard, "is_held", lambda session, vmid: held
    )
    monkeypatch.setattr(
        rs.gpu_change_guard, "is_applying", lambda session, vmid: applying
    )
    monkeypatch.setattr(
        rs,
        "_resource_info",
        lambda *, vmid: {"node": "pve1", "type": "lxc", "status": status},
    )
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_platform_key",
        lambda **kw: env["key_calls"].append((kw["node"], kw["vmid"]))
        or key_ok,
    )
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_login_password",
        lambda **kw: env["password_calls"].append((kw["node"], kw["vmid"]))
        or password_ok,
    )
    monkeypatch.setattr(
        rs.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: env["sync_calls"].append(
            (node, vmid, rtype, action)
        )
        or True,
    )
    monkeypatch.setattr(
        rs.resource_repo,
        "set_auto_stop",
        lambda **kw: env["stops"].append(kw),
    )
    return env


def _pending_lxc(
    vmid: int, *, window_end, pending_since=NOW, grace_minutes: int = 5
) -> tuple:
    spec = rs._BootSpec(
        request_id=uuid.uuid4(),
        vmid=vmid,
        node="pve1",
        window_end=window_end,
        resource_type="lxc",
    )
    return spec, "pve1", timedelta(minutes=grace_minutes), pending_since


def test_finalize_lxc_password_false_still_completes(monkeypatch) -> None:
    """沒有待套用的密碼（回 False）是正常狀態：收尾照樣補 onboot 與
    自動關機並移除記錄，下一輪不再呼叫金鑰寫入。"""
    env = _finalize_setup(monkeypatch, password_ok=False)
    end = NOW + timedelta(hours=1)
    rs._pending_boot_finalize[77] = _pending_lxc(77, window_end=end)

    rs._finalize_pending_boots()

    assert env["sync_calls"] == [("pve1", 77, "lxc", "start")]
    assert env["stops"][0]["auto_stop_at"] == end + timedelta(minutes=5)
    assert env["stops"][0]["auto_stop_reason"] == "window_grace"
    assert rs._pending_boot_finalize == {}

    rs._finalize_pending_boots()
    assert env["key_calls"] == [("pve1", 77)]
    assert env["password_calls"] == [("pve1", 77)]


def test_finalize_lxc_key_false_still_completes(monkeypatch) -> None:
    """資料庫沒有平台公鑰（回 False）同樣不能擋住收尾。"""
    env = _finalize_setup(monkeypatch, key_ok=False)
    end = NOW + timedelta(hours=1)
    rs._pending_boot_finalize[78] = _pending_lxc(78, window_end=end)

    rs._finalize_pending_boots()

    assert env["sync_calls"] == [("pve1", 78, "lxc", "start")]
    assert env["stops"][0]["auto_stop_at"] == end + timedelta(minutes=5)
    assert rs._pending_boot_finalize == {}


def test_finalize_drops_expired_pending_boot_without_touching_machine(
    monkeypatch,
) -> None:
    """時段已過的記錄：不寫自動關機、不寫 onboot，直接移除記錄。"""
    env = _finalize_setup(monkeypatch)
    yesterday = NOW - timedelta(days=1)
    rs._pending_boot_finalize[79] = _pending_lxc(79, window_end=yesterday)

    rs._finalize_pending_boots()

    assert env["sync_calls"] == []
    assert env["stops"] == []
    assert env["key_calls"] == []
    assert rs._pending_boot_finalize == {}


def test_finalize_keeps_later_existing_auto_stop(monkeypatch) -> None:
    """現有自動關機時間比時段結束晚時保留現值，不用時段結束縮短它。"""
    env = _finalize_setup(monkeypatch, current_auto_stop=NOW + timedelta(hours=3))
    end = NOW + timedelta(hours=1)
    rs._pending_boot_finalize[80] = _pending_lxc(80, window_end=end)

    rs._finalize_pending_boots()

    assert env["sync_calls"] == [("pve1", 80, "lxc", "start")]
    assert env["stops"] == []
    assert rs._pending_boot_finalize == {}


def test_finalize_drops_held_machine_without_sync_onboot(monkeypatch) -> None:
    """被挖礦事件扣住的機器：不寫 onboot=1，記錄直接丟掉。"""
    env = _finalize_setup(monkeypatch, held=True)
    rs._pending_boot_finalize[81] = _pending_lxc(
        81, window_end=NOW + timedelta(hours=1)
    )

    rs._finalize_pending_boots()

    assert env["sync_calls"] == []
    assert env["stops"] == []
    assert env["key_calls"] == []
    assert rs._pending_boot_finalize == {}


def test_finalize_defers_while_gpu_change_applying(monkeypatch) -> None:
    """顯卡調整套用中：這一輪不動機器，記錄留到下一輪。"""
    env = _finalize_setup(monkeypatch, applying=True)
    rs._pending_boot_finalize[82] = _pending_lxc(
        82, window_end=NOW + timedelta(hours=1)
    )

    rs._finalize_pending_boots()

    assert env["sync_calls"] == []
    assert env["stops"] == []
    assert 82 in rs._pending_boot_finalize


def test_finalize_drops_record_when_resource_row_is_gone(monkeypatch) -> None:
    """資源列已不在（含進了資源回收桶）：不寫 onboot，記錄直接丟掉。"""
    env = _finalize_setup(monkeypatch, current_exists=False)
    rs._pending_boot_finalize[83] = _pending_lxc(
        83, window_end=NOW + timedelta(hours=1)
    )

    rs._finalize_pending_boots()

    assert env["sync_calls"] == []
    assert env["stops"] == []
    assert rs._pending_boot_finalize == {}


def test_finalize_drops_stale_pending_boot_without_window_end(
    monkeypatch,
) -> None:
    """沒有時段結束可判斷過期時，逾時 10 分鐘以上的記錄直接丟掉。"""
    env = _finalize_setup(monkeypatch)
    rs._pending_boot_finalize[84] = _pending_lxc(
        84,
        window_end=None,
        pending_since=NOW - timedelta(minutes=11),
    )

    rs._finalize_pending_boots()

    assert env["sync_calls"] == []
    assert rs._pending_boot_finalize == {}


def test_finalize_pending_boots_round_budget_rotates(monkeypatch) -> None:
    """每台收尾都耗時間時，一輪有總時間上限：處理不完的留給下一輪，
    下一輪從第一台沒處理到的開始。"""
    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(rs, "_utc_now", lambda: NOW)
    monkeypatch.setattr(rs, "_pending_boot_finalize", {})
    monkeypatch.setattr(rs, "_pending_boot_next_vmid", None)
    end = NOW + timedelta(hours=1)
    for vmid in (201, 202, 203, 204, 205):
        rs._pending_boot_finalize[vmid] = _pending_lxc(vmid, window_end=end)
    clock = [0.0]
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock[0])
    attempted: list[int] = []

    def _finalize_one(*, vmid, spec, node, grace, pending_since):
        # 全部回 False（還沒在執行等）：記錄都留著，輪轉要靠起點記號
        attempted.append(vmid)
        clock[0] += 10.0
        return False

    monkeypatch.setattr(rs, "_finalize_one_pending_boot", _finalize_one)

    rs._finalize_pending_boots()
    # 每台假設耗 10 秒，上限 30 秒：只處理前三台
    assert attempted == [201, 202, 203]
    assert rs._pending_boot_next_vmid == 204

    clock[0] = 0.0
    attempted.clear()
    rs._finalize_pending_boots()
    # 下一輪從 204 開始，不會再讓 201、202 先耗光時間
    assert attempted == [204, 205, 201]
    assert rs._pending_boot_next_vmid == 202


def test_stop_one_lease_conflict_before_entering_is_info_not_error(
    stop_env, monkeypatch, caplog
) -> None:
    """取得租約前的 ConflictError 只記 INFO 略過，不記帶堆疊的 ERROR。"""
    from app.exceptions import ConflictError

    def _held_lease(*args, **kwargs):
        raise ConflictError("lease held by another operation")

    monkeypatch.setattr(rs.operation_lease_service, "lease", _held_lease)

    with caplog.at_level(logging.INFO, logger=rs.logger.name):
        rs._stop_one(resource=_resource())

    assert "Skip auto-stop: operation lease held vmid=9" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_auto_stops_round_budget_defers_remaining_and_rotates(
    monkeypatch,
) -> None:
    """每台都逾時時，一輪的總等待時間有上限：處理不完的留給下一輪，
    下一輪從第一台沒處理到的開始。"""
    _use_session(monkeypatch, _FakeSession())
    monkeypatch.setattr(rs, "_shutdown_requested_at", {})
    monkeypatch.setattr(rs, "_auto_stop_next_vmid", None)
    assert rs.SCHEDULED_POWER_WAIT_SECONDS <= 2.0
    resources = [
        SimpleNamespace(
            vmid=vmid,
            auto_stop_at=NOW,
            auto_stop_reason="window_grace",
        )
        for vmid in (101, 102, 103, 104, 105)
    ]
    monkeypatch.setattr(
        rs.resource_repo,
        "list_due_auto_stops",
        lambda *, session, now: resources,
    )
    clock = [0.0]
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock[0])
    attempted: list[int] = []

    def _stop(*, resource):
        attempted.append(resource.vmid)
        clock[0] += 10.0

    monkeypatch.setattr(rs, "_stop_one", _stop)

    rs.process_auto_stops()
    # 每台假設耗 10 秒，上限 30 秒：只處理前三台
    assert attempted == [101, 102, 103]
    assert rs._auto_stop_next_vmid == 104

    clock[0] = 0.0
    attempted.clear()
    rs.process_auto_stops()
    # 下一輪從 104 開始，不會再讓 101、102 先耗光時間
    assert attempted == [104, 105, 101]
    assert rs._auto_stop_next_vmid == 102
