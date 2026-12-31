"""班級狀態改由建機 worker 推進，不再只在老師開著班級頁時才前進。"""

import uuid
from types import SimpleNamespace

import pytest

from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    ClassCapacityReservation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
)
from app.services.teaching import class_status_service


class _FakeExec:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, *, teaching_class, nodes, jobs, reservation=None):
        self.teaching_class = teaching_class
        self.nodes = nodes
        self.jobs = {job.id: job for job in jobs}
        self.reservation = reservation
        self.added = []

    def get(self, model, key):
        if model is TeachingClass:
            return self.teaching_class if key == self.teaching_class.id else None
        if model is BatchProvisionJob:
            return self.jobs.get(key)
        raise AssertionError(f"unexpected get({model})")

    def exec(self, statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is TeachingClassMachineNode:
            return _FakeExec(self.nodes)
        if entity is ClassCapacityReservation:
            return _FakeExec([self.reservation] if self.reservation else [])
        if entity is BatchProvisionTask:
            return _FakeExec([])  # late_join_user_ids：沒有補加的學生
        raise AssertionError(f"unexpected exec({entity})")

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        return None


class _RecordingSession(_FakeSession):
    """有 get_bind 的假 session，記錄 refresh 的參數（不真的重讀）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.refresh_calls: list[tuple[object, dict]] = []

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def refresh(self, instance, **kwargs):
        self.refresh_calls.append((instance, kwargs))


def _job(status, *, done=2, total=2, failed=0):
    return SimpleNamespace(
        id=uuid.uuid4(), status=status, done=done, total=total, failed_count=failed
    )


def _session(jobs, *, status=TeachingClassStatus.provisioning, reservation=None):
    item = SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        updated_at=None,
        name="Linux 實務",
        first_active_at=None,
    )
    nodes = [SimpleNamespace(batch_job_id=job.id) for job in jobs]
    return _FakeSession(
        teaching_class=item, nodes=nodes, jobs=jobs, reservation=reservation
    ), item


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch):
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, class_id: [],
    )


def test_topology_is_not_reapplied_while_nothing_changed(monkeypatch):
    """班級已經可上課、建機工作也沒動過時，不要再對 PVE 重下一輪規則。"""
    applied: list[uuid.UUID] = []
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, class_id: applied.append(class_id) or [],
    )
    session, item = _session(
        [_job(BatchProvisionJobStatus.completed)], reservation=None
    )

    class_status_service.recompute(session=session, class_id=item.id)
    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.active
    assert applied == [item.id]


def test_topology_is_reapplied_after_a_retry_changes_the_jobs(monkeypatch):
    applied: list[uuid.UUID] = []
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, class_id: applied.append(class_id) or [],
    )
    job = _job(BatchProvisionJobStatus.completed)
    session, item = _session([job])

    class_status_service.recompute(session=session, class_id=item.id)
    job.done, job.total = 3, 3  # 補了一位學生後重新跑完
    class_status_service.recompute(session=session, class_id=item.id)

    assert applied == [item.id, item.id]


def test_all_jobs_completed_makes_the_class_teachable():
    reservation = SimpleNamespace(status="reserved")
    session, item = _session(
        [_job(BatchProvisionJobStatus.completed), _job(BatchProvisionJobStatus.completed)],
        reservation=reservation,
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.active
    assert reservation.status == "consumed"


def test_topology_failure_after_provisioning_needs_attention(monkeypatch):
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, class_id: ["firewall unreachable"],
    )
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.partial_failed


def test_any_failed_task_needs_attention():
    session, item = _session(
        [
            _job(BatchProvisionJobStatus.completed, done=1, total=2, failed=1),
            _job(BatchProvisionJobStatus.completed),
        ]
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.partial_failed


def test_a_node_still_running_keeps_the_class_building():
    session, item = _session(
        [
            _job(BatchProvisionJobStatus.completed),
            _job(BatchProvisionJobStatus.running, done=0, total=2),
        ],
        status=TeachingClassStatus.pending_review,
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.provisioning


def test_unreviewed_jobs_stay_pending_review():
    session, item = _session(
        [_job(BatchProvisionJobStatus.pending_review, done=0, total=2)],
        status=TeachingClassStatus.provisioning,
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.pending_review


def test_a_node_without_a_job_is_not_ready_yet():
    """只有一半的節點送出過工作時，不能因為那一半完成就宣告可上課。"""
    jobs = [_job(BatchProvisionJobStatus.completed)]
    item = SimpleNamespace(
        id=uuid.uuid4(),
        status=TeachingClassStatus.provisioning,
        updated_at=None,
        name="Linux 實務",
    )
    nodes = [SimpleNamespace(batch_job_id=jobs[0].id), SimpleNamespace(batch_job_id=None)]
    session = _FakeSession(teaching_class=item, nodes=nodes, jobs=jobs)

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.provisioning


def test_archived_classes_are_left_alone():
    session, item = _session(
        [_job(BatchProvisionJobStatus.completed)], status=TeachingClassStatus.archived
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.archived


def test_completed_and_pending_review_stays_pending_review():
    """重試只重送失敗的節點：其他節點早已完成，仍要等審核，不能算成建立中。"""
    session, item = _session(
        [
            _job(BatchProvisionJobStatus.completed),
            _job(BatchProvisionJobStatus.pending_review, done=0, total=2),
        ],
        status=TeachingClassStatus.provisioning,
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.pending_review


def test_archived_during_topology_stays_archived(monkeypatch):
    """套用拓樸期間班級被封存：套完不能把狀態寫回可上課。"""
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    def _apply(_session, class_id, **_kwargs):
        item.status = TeachingClassStatus.archived  # 另一個請求已封存並 commit
        return []

    monkeypatch.setattr(
        class_status_service.class_network_service, "apply_class_topology", _apply
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.archived
    assert item.first_active_at is None


def test_activate_class_skips_topology_when_already_active(monkeypatch):
    """同一組工作已經套好時，第二個行程的 activate 不必再打一輪 PVE。"""
    applied: list[uuid.UUID] = []
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, class_id: applied.append(class_id) or [],
    )
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    jobs = list(session.jobs.values())
    class_status_service.activate_class(session, item, jobs)
    class_status_service.activate_class(session, item, jobs)

    assert applied == [item.id]
    assert item.status == TeachingClassStatus.active


def test_a_class_without_jobs_keeps_its_status():
    item = SimpleNamespace(
        id=uuid.uuid4(),
        status=TeachingClassStatus.planning,
        updated_at=None,
        name="Linux 實務",
    )
    session = _FakeSession(teaching_class=item, nodes=[], jobs=[])

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.planning


def test_topology_error_after_archiving_stays_archived(monkeypatch):
    """套用拓樸回傳錯誤時班級已被封存：不能寫 partial_failed 蓋掉 archived。"""
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    def _apply(_session, class_id, **_kwargs):
        item.status = TeachingClassStatus.archived  # 另一個請求已封存並 commit
        return ["VM 101 not found"]

    monkeypatch.setattr(
        class_status_service.class_network_service, "apply_class_topology", _apply
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.archived
    assert item.updated_at is None


def test_post_topology_refresh_locks_the_row():
    """套完拓樸後的重讀要帶列鎖，鎖持有到呼叫端 commit 才擋得住中間的封存。"""
    job = _job(BatchProvisionJobStatus.completed)
    item = SimpleNamespace(
        id=uuid.uuid4(),
        status=TeachingClassStatus.provisioning,
        updated_at=None,
        name="Linux 實務",
        first_active_at=None,
    )
    session = _RecordingSession(
        teaching_class=item,
        nodes=[SimpleNamespace(batch_job_id=job.id)],
        jobs=[job],
    )

    class_status_service.recompute(session=session, class_id=item.id)

    assert item.status == TeachingClassStatus.active
    assert session.refresh_calls
    assert session.refresh_calls[-1][1] == {"with_for_update": {"key_share": True}}
    # 套用之前的重讀不能帶鎖，否則整段 PVE 呼叫期間班級列一直被鎖住
    assert session.refresh_calls[0][1] == {}
    assert session.refresh_calls[1][1] == {}


def test_topology_lock_uses_a_separate_session_on_postgresql(monkeypatch):
    created: list = []
    executed: list = []

    class FakeLockSession:
        def __init__(self, bind):
            self.bind = bind
            created.append(self)

        def execute(self, statement, params=None):
            executed.append((self, str(statement), params))
            return None

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    monkeypatch.setattr(class_status_service, "Session", FakeLockSession)
    class_id = uuid.uuid4()
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    main = SimpleNamespace(get_bind=lambda: bind)

    lock_session = class_status_service._acquire_topology_lock(main, class_id)

    assert lock_session is created[0]
    assert lock_session.bind is bind
    assert len(executed) == 1
    assert executed[0][0] is lock_session
    assert "pg_advisory_xact_lock(hashtext(:key))" in executed[0][1]
    assert executed[0][2] == {"key": f"class-topology:{class_id}"}
    class_status_service._release_topology_lock(lock_session)
    assert lock_session.rolled_back and lock_session.closed


def test_topology_lock_closes_session_when_acquiring_fails(monkeypatch):
    created: list = []

    class FakeLockSession:
        def __init__(self, bind):
            self.bind = bind
            created.append(self)

        def execute(self, statement, params=None):
            raise RuntimeError("lock unavailable")

        def close(self):
            self.closed = True

    monkeypatch.setattr(class_status_service, "Session", FakeLockSession)
    bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    main = SimpleNamespace(get_bind=lambda: bind)

    with pytest.raises(RuntimeError, match="lock unavailable"):
        class_status_service._acquire_topology_lock(main, uuid.uuid4())

    assert len(created) == 1
    assert created[0].closed


def test_topology_lock_is_skipped_on_non_postgresql():
    main = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    )

    assert class_status_service._acquire_topology_lock(main, uuid.uuid4()) is None
    class_status_service._release_topology_lock(None)  # 不做事也不出錯


def test_activate_class_applies_topology_between_acquire_and_release(monkeypatch):
    """拓樸鎖要在套用全程持有：acquire → apply → release 的順序不能亂。"""
    events: list = []
    sentinel = SimpleNamespace(name="lock-session")

    def acquire(_session, _class_id):
        events.append("acquire")
        return sentinel

    monkeypatch.setattr(class_status_service, "_acquire_topology_lock", acquire)
    monkeypatch.setattr(
        class_status_service,
        "_release_topology_lock",
        lambda lock_session: events.append(("release", lock_session is sentinel)),
    )

    def apply(_session, class_id, **_kwargs):
        events.append("apply")
        return []

    monkeypatch.setattr(
        class_status_service.class_network_service, "apply_class_topology", apply
    )
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    assert class_status_service.activate_class(
        session, item, list(session.jobs.values())
    ) == []
    assert events == ["acquire", "apply", ("release", True)]


def test_activate_class_releases_topology_lock_when_apply_fails(monkeypatch):
    events: list = []
    sentinel = SimpleNamespace(name="lock-session")

    def acquire(_session, _class_id):
        events.append("acquire")
        return sentinel

    monkeypatch.setattr(class_status_service, "_acquire_topology_lock", acquire)
    monkeypatch.setattr(
        class_status_service,
        "_release_topology_lock",
        lambda lock_session: events.append(("release", lock_session is sentinel)),
    )

    def apply(_session, class_id, **_kwargs):
        events.append("apply")
        raise RuntimeError("firewall unreachable")

    monkeypatch.setattr(
        class_status_service.class_network_service, "apply_class_topology", apply
    )
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    with pytest.raises(RuntimeError, match="firewall unreachable"):
        class_status_service.activate_class(session, item, list(session.jobs.values()))

    assert events == ["acquire", "apply", ("release", True)]


def test_activate_class_skips_topology_when_archived_while_waiting_for_lock(
    monkeypatch,
):
    """等鎖期間班級已被封存：取鎖後重讀看到封存就不要套拓樸。"""
    applied: list = []
    sentinel = SimpleNamespace(name="lock-session")
    session, item = _session([_job(BatchProvisionJobStatus.completed)])

    def acquire(_session, _class_id):
        item.status = TeachingClassStatus.archived  # 等鎖期間另一個請求已封存
        return sentinel

    monkeypatch.setattr(class_status_service, "_acquire_topology_lock", acquire)
    monkeypatch.setattr(class_status_service, "_release_topology_lock", lambda _s: None)

    def apply(_session, class_id, **_kwargs):
        applied.append(class_id)
        return []

    monkeypatch.setattr(
        class_status_service.class_network_service, "apply_class_topology", apply
    )

    assert class_status_service.activate_class(
        session, item, list(session.jobs.values())
    ) == []

    assert applied == []
    assert item.status == TeachingClassStatus.archived
