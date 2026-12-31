"""app.services.vm.batch_provision_service 的分支補測（SQLite + 假 PVE／佇列）。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import BadRequestError
from app.models import (
    ClassCapacityReservation,
    IpAllocation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from app.repositories import batch_provision as bp_repo
from app.services.vm import batch_provision_service as svc
from tests.utils.class_schedule import add_slot

OWNER = uuid.uuid4()
REVIEWER = uuid.uuid4()


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(svc, "engine", eng)
    return eng


@pytest.fixture()
def db(engine: Engine) -> Session:
    with Session(engine) as session:
        yield session


@pytest.fixture()
def no_refresh(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(svc, "_refresh_teaching_class_status", calls.append)
    return calls


def _class(
    db: Session,
    *,
    owner_id: uuid.UUID | None = OWNER,
    status: TeachingClassStatus = TeachingClassStatus.provisioning,
) -> TeachingClass:
    item = TeachingClass(
        owner_id=owner_id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=status,
    )
    db.add(item)
    db.flush()
    add_slot(db, item.id, weekday=1, start=time(13, 10), end=time(16, 0))
    db.commit()
    db.refresh(item)
    return item


def _job(
    db: Session,
    class_id: uuid.UUID,
    *,
    users: list[uuid.UUID],
    status: BatchProvisionJobStatus = BatchProvisionJobStatus.approved,
    initiated_by: uuid.UUID | None = OWNER,
    reviewer_id: uuid.UUID | None = REVIEWER,
    reviewed_at: datetime | None = None,
    params: dict[str, Any] | None = None,
) -> BatchProvisionJob:
    job = bp_repo.create_job(
        session=db,
        teaching_class_id=class_id,
        initiated_by=initiated_by,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params=params or {"cores": 1, "memory": 512},
        member_user_ids=users,
        initial_status=status,
    )
    job.reviewer_id = reviewer_id
    job.reviewed_at = reviewed_at
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _tasks(db: Session, job_id: uuid.UUID) -> list[BatchProvisionTask]:
    db.expire_all()
    return bp_repo.get_job_tasks(session=db, job_id=job_id)


# ---------------------------------------------------------------------------
# submit_batch_job_for_users
# ---------------------------------------------------------------------------


def _submit(db: Session, **overrides: Any) -> uuid.UUID:
    kwargs: dict[str, Any] = {
        "session": db,
        "member_user_ids": [uuid.uuid4(), uuid.uuid4()],
        "initiated_by_id": OWNER,
        "resource_type": "lxc",
        "hostname_prefix": "cls",
        "params": {"cores": 1},
        "teaching_class_id": uuid.uuid4(),
    }
    kwargs.update(overrides)
    return svc.submit_batch_job_for_users(**kwargs)


@pytest.fixture()
def ip_ok(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    stats = {"available": 10}
    monkeypatch.setattr(
        svc.ip_management_service, "ensure_subnet_configured", lambda _s: None
    )
    monkeypatch.setattr(svc.ip_management_service, "get_ip_stats", lambda _s: stats)
    return stats


@pytest.mark.parametrize("template", [None, SimpleNamespace(status="building")])
def test_submit_rejects_missing_or_unready_template(
    db: Session, monkeypatch: pytest.MonkeyPatch, template: Any
) -> None:
    monkeypatch.setattr(svc.vm_template_repo, "get_template", lambda **_k: template)
    with pytest.raises(BadRequestError):
        _submit(db, params={"vm_template_id": str(uuid.uuid4())})


def test_submit_rejects_when_not_enough_ips(db: Session, ip_ok: dict[str, int]) -> None:
    ip_ok["available"] = 1
    with pytest.raises(BadRequestError):
        _submit(db)


# ---------------------------------------------------------------------------
# review
# ---------------------------------------------------------------------------


def test_review_unknown_job(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.review_batch_jobs(
            session=db,
            job_ids=[uuid.uuid4()],
            reviewer_id=REVIEWER,
            decision=BatchProvisionJobStatus.approved,
        )


def test_review_job_no_longer_pending(db: Session) -> None:
    item = _class(db)
    job = _job(db, item.id, users=[uuid.uuid4()])
    with pytest.raises(BadRequestError):
        svc.review_batch_jobs(
            session=db,
            job_ids=[job.id],
            reviewer_id=REVIEWER,
            decision=BatchProvisionJobStatus.approved,
        )


def test_reject_pending_job_then_again(db: Session) -> None:
    item = _class(db)
    job = _job(
        db,
        item.id,
        users=[uuid.uuid4()],
        status=BatchProvisionJobStatus.pending_review,
        reviewer_id=None,
    )
    reviewed = svc.review_batch_jobs(
        session=db,
        job_ids=[job.id],
        reviewer_id=REVIEWER,
        decision=BatchProvisionJobStatus.rejected,
        review_comment="no",
    )
    assert [row.id for row in reviewed] == [job.id]
    db.expire_all()
    stored = db.get(BatchProvisionJob, job.id)
    assert stored.status == BatchProvisionJobStatus.rejected
    assert stored.review_comment == "no"
    with pytest.raises(BadRequestError):
        svc.review_batch_jobs(
            session=db,
            job_ids=[job.id],
            reviewer_id=REVIEWER,
            decision=BatchProvisionJobStatus.rejected,
        )


def test_review_requires_job_ids(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.review_batch_jobs(
            session=db,
            job_ids=[],
            reviewer_id=REVIEWER,
            decision=BatchProvisionJobStatus.rejected,
        )


def test_review_fails_when_not_all_pending(db: Session) -> None:
    item = _class(db)
    job = _job(
        db, item.id, users=[uuid.uuid4()], status=BatchProvisionJobStatus.pending_review
    )
    with pytest.raises(BadRequestError):
        svc.review_batch_jobs(
            session=db,
            job_ids=[job.id, uuid.uuid4()],
            reviewer_id=REVIEWER,
            decision=BatchProvisionJobStatus.rejected,
        )


# ---------------------------------------------------------------------------
# to_public
# ---------------------------------------------------------------------------


def _user(db: Session, user_id: uuid.UUID, name: str) -> User:
    user = User(
        id=user_id,
        email=f"{name}-{user_id.hex[:6]}@example.com",
        hashed_password="x",
        full_name=name,
    )
    db.add(user)
    db.commit()
    return user


def test_to_public_includes_people_class_and_spec(db: Session) -> None:
    item = _class(db)
    student = uuid.uuid4()
    _user(db, OWNER, "owner")
    _user(db, REVIEWER, "reviewer")
    _user(db, student, "student")
    missing_student = uuid.uuid4()
    job = _job(
        db,
        item.id,
        users=[student, missing_student],
        params={"cores": 2, "memory": 1024, "expiry_date": "2026-12-31"},
    )

    public = svc.to_public(db, job)

    assert public.teaching_class_name == "Linux"
    assert public.initiated_by_name == "owner"
    assert public.reviewer_email.startswith("reviewer-")
    assert public.spec.cores == 2
    by_user = {task.user_id: task for task in public.tasks}
    assert by_user[student].user_name == "student"
    assert by_user[missing_student].user_email is None


def test_to_public_carries_the_weekly_slots_of_the_class(db: Session) -> None:
    """審核頁要看得到班級每週哪幾段上課、提前多久開機、延後多久關機。"""
    item = _class(db)
    item.boot_lead_minutes = 15
    item.shutdown_grace_minutes = 45
    db.add(item)
    add_slot(db, item.id, weekday=3, start=time(9, 10), end=time(12, 0))
    db.commit()
    job = _job(db, item.id, users=[uuid.uuid4()])

    public = svc.to_public(db, job)

    assert [
        (slot.weekday, slot.start_time, slot.end_time)
        for slot in public.schedule_slots
    ] == [(1, time(13, 10), time(16, 0)), (3, time(9, 10), time(12, 0))]
    assert (public.boot_lead_minutes, public.shutdown_grace_minutes) == (15, 45)
    assert public.schedule_timezone == "Asia/Taipei"


def test_to_public_of_a_job_whose_class_is_gone_has_no_schedule(db: Session) -> None:
    job = _job(db, uuid.uuid4(), users=[uuid.uuid4()])

    public = svc.to_public(db, job)

    assert public.schedule_slots == []
    assert public.boot_lead_minutes is None
    assert public.schedule_timezone is None


def test_to_public_many_batches_tasks_users_classes_and_slots(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多筆 job 一次轉出時不逐筆查 tasks／users／班級／時段。"""
    item = _class(db)
    other = _class(db)
    other.name = "Math"
    db.add(other)
    db.commit()
    student_a, student_b, student_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    _user(db, OWNER, "owner")
    _user(db, REVIEWER, "reviewer")
    _user(db, student_a, "student-a")
    _user(db, student_b, "student-b")
    _user(db, student_c, "student-c")
    first = _job(
        db, item.id, users=[student_a, student_b], params={"cores": 2, "memory": 1024}
    )
    second = _job(db, other.id, users=[student_c])

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("to_public_many 不該逐筆查詢")

    monkeypatch.setattr(bp_repo, "get_job_tasks", _forbidden)
    monkeypatch.setattr(svc.class_schedule_service, "list_slots", _forbidden)

    publics = svc.to_public_many(db, [second, first])

    assert [public.id for public in publics] == [second.id, first.id]
    assert publics[0].teaching_class_name == "Math"
    assert [(task.user_id, task.user_name) for task in publics[0].tasks] == [
        (student_c, "student-c")
    ]
    assert publics[1].teaching_class_name == "Linux"
    assert [task.user_name for task in publics[1].tasks] == [
        "student-a",
        "student-b",
    ]
    assert publics[1].initiated_by_name == "owner"
    assert publics[1].spec.cores == 2
    assert [(slot.weekday, slot.start_time) for slot in publics[1].schedule_slots] == [
        (1, time(13, 10))
    ]
    assert svc.to_public_many(db, []) == []


def _template(
    db: Session,
    *,
    name: str,
    pve_vmid: int = 9001,
    trashed: bool = False,
) -> VMTemplate:
    row = VMTemplate(
        pve_vmid=pve_vmid,
        name=name,
        node="pve1",
        status=VMTemplateStatus.ready,
    )
    if trashed:
        from datetime import datetime as _dt

        row.trashed_at = _dt.now(UTC)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_to_public_fills_template_name_from_vm_template_id(db: Session) -> None:
    """審核頁的來源欄要看得到平台範本名稱，不能只剩 vm_template_id 的 UUID。"""
    template = _template(db, name="Ubuntu 24.04 教學範本")
    job = _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        params={"cores": 2, "vm_template_id": str(template.id), "os_info": "n8n"},
    )

    public = svc.to_public(db, job)

    assert public.spec.template_name == "Ubuntu 24.04 教學範本"
    assert public.spec.vm_template_id == str(template.id)
    assert public.spec.os_info == "n8n"


def test_to_public_fills_template_name_when_template_is_trashed(db: Session) -> None:
    """範本進回收桶後，舊的待審批次仍要查得到名稱。"""
    template = _template(db, name="已刪除的範本", trashed=True)
    job = _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        params={"vm_template_id": str(template.id)},
    )

    assert svc.to_public(db, job).spec.template_name == "已刪除的範本"


def test_to_public_many_fills_each_jobs_template_name_in_one_pass(
    db: Session,
) -> None:
    first_template = _template(db, name="範本 A", pve_vmid=9101)
    second_template = _template(db, name="範本 B", pve_vmid=9102)
    first = _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        params={"vm_template_id": str(first_template.id)},
    )
    second = _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        params={"vm_template_id": str(second_template.id)},
    )
    plain = _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        params={"ostemplate": "local:vztmpl/ubuntu.tar.zst"},
    )

    publics = svc.to_public_many(db, [first, second, plain])

    assert [public.spec.template_name for public in publics] == [
        "範本 A",
        "範本 B",
        None,
    ]


def test_to_public_without_a_valid_template_id_has_no_template_name(
    db: Session,
) -> None:
    job = _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        params={"vm_template_id": "not-a-uuid"},
    )

    assert svc.to_public(db, job).spec.template_name is None


# ---------------------------------------------------------------------------
# requeue_stalled_approved_jobs
# ---------------------------------------------------------------------------


def _old() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=svc.APPROVED_JOB_REQUEUE_MINUTES + 5)


def test_requeue_skips_job_without_anyone_to_enqueue_as(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job(
        db,
        uuid.uuid4(),
        users=[uuid.uuid4()],
        initiated_by=None,
        reviewer_id=None,
        reviewed_at=_old(),
    )
    monkeypatch.setattr(
        svc, "enqueue_task_sync", lambda **_k: pytest.fail("must not enqueue")
    )
    assert svc.requeue_stalled_approved_jobs() == 0


def test_requeue_survives_database_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc, "engine", object())
    assert svc.requeue_stalled_approved_jobs() == 0


def test_reap_survives_database_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc, "engine", object())
    assert svc.reap_stale_batch_jobs() == 0


# ---------------------------------------------------------------------------
# heartbeat / worker handler
# ---------------------------------------------------------------------------


async def test_heartbeat_loop_logs_failures_and_keeps_going(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[uuid.UUID] = []

    def flaky(job_id: uuid.UUID) -> int:
        calls.append(job_id)
        if len(calls) == 1:
            raise RuntimeError("db down")
        raise asyncio.CancelledError

    monkeypatch.setattr(svc, "record_heartbeat", flaky)
    job_id = uuid.uuid4()
    with pytest.raises(asyncio.CancelledError):
        await svc.heartbeat_loop(job_id, interval_seconds=0)
    assert calls == [job_id, job_id]


# ---------------------------------------------------------------------------
# _run_queue tail branches
# ---------------------------------------------------------------------------


def test_run_queue_returns_when_job_disappears(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_refresh: list[uuid.UUID]
) -> None:
    item = _class(db)
    job = _job(db, item.id, users=[])
    monkeypatch.setattr(svc.bp_repo, "lock_job", lambda **_k: None)

    svc._run_queue(job.id)

    assert no_refresh == []


def test_run_queue_keeps_cancelled_result(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_refresh: list[uuid.UUID]
) -> None:
    item = _class(db)
    job = _job(db, item.id, users=[uuid.uuid4()])

    def cancel(*, job_id: uuid.UUID, task_id: uuid.UUID) -> None:
        with Session(svc.engine) as session:
            row = session.get(BatchProvisionJob, job_id)
            row.status = BatchProvisionJobStatus.cancelled
            session.add(row)
            session.commit()

    monkeypatch.setattr(svc, "_process_task", cancel)

    svc._run_queue(job.id)

    db.expire_all()
    assert db.get(BatchProvisionJob, job.id).status == BatchProvisionJobStatus.cancelled
    assert no_refresh == []


# ---------------------------------------------------------------------------
# _refresh_teaching_class_status
# ---------------------------------------------------------------------------


def test_refresh_class_status_recomputes(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.teaching import class_status_service

    seen: list[uuid.UUID] = []
    monkeypatch.setattr(
        class_status_service,
        "recompute",
        lambda *, session, class_id: seen.append(class_id),
    )
    class_id = uuid.uuid4()
    svc._refresh_teaching_class_status(class_id)
    assert seen == [class_id]


def test_refresh_class_status_swallows_and_logs_errors(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.services.teaching import class_status_service

    def boom(**_k: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(class_status_service, "recompute", boom)
    svc._refresh_teaching_class_status(uuid.uuid4())
    assert "Failed to refresh teaching class status" in caplog.text


# ---------------------------------------------------------------------------
# _process_task
# ---------------------------------------------------------------------------


def test_process_task_missing_task_or_job(db: Session) -> None:
    svc._process_task(job_id=uuid.uuid4(), task_id=uuid.uuid4())

    orphan = BatchProvisionTask(
        job_id=uuid.uuid4(), user_id=uuid.uuid4(), member_index=1
    )
    db.add(orphan)
    db.commit()
    svc._process_task(job_id=orphan.job_id, task_id=orphan.id)
    db.expire_all()
    assert (
        db.get(BatchProvisionTask, orphan.id).status == BatchProvisionTaskStatus.pending
    )


@pytest.fixture()
def worker_env(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_refresh: list[uuid.UUID]
) -> dict[str, Any]:
    state: dict[str, Any] = {"discarded": [], "snapshots": []}
    # 換掉之前先存一份真函式：要驗證真實掛機路徑的測試可以取回來用
    state["real_assign"] = svc.resource_repo.assign_to_teaching_class
    monkeypatch.setattr(svc, "_class_target_node", lambda **_k: None)
    monkeypatch.setattr(svc, "_provision_one", lambda **_k: 300)
    monkeypatch.setattr(
        svc.resource_repo,
        "assign_to_teaching_class",
        lambda **kw: SimpleNamespace(vmid=kw["vmid"]),
    )
    monkeypatch.setattr(
        svc,
        "_discard_provisioned_machine",
        lambda **kw: state["discarded"].append(kw["reason"]),
    )
    from app.services.resource import reset_service

    monkeypatch.setattr(
        reset_service, "ensure_init_snapshot", state["snapshots"].append
    )
    item = _class(db)
    job = _job(db, item.id, users=[uuid.uuid4()])
    bp_repo.transition_job_to_running(session=db, job_id=job.id)
    state["class"] = item
    state["job"] = job
    state["task"] = _tasks(db, job.id)[0]
    return state


def _run_one(state: dict[str, Any]) -> BatchProvisionTask:
    svc._process_task(job_id=state["job"].id, task_id=state["task"].id)
    with Session(svc.engine) as session:
        return session.get(BatchProvisionTask, state["task"].id)


def test_process_task_discards_machine_without_resource_row(
    worker_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        svc.resource_repo, "assign_to_teaching_class", lambda **_k: None
    )
    task = _run_one(worker_env)
    assert task.status == BatchProvisionTaskStatus.failed
    assert worker_env["discarded"] == ["resource 300 has no database record"]


def test_class_machines_are_built_without_starting_them(
    worker_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """班級機器建好不開機：什麼時候開由排程器照班級課表決定。"""
    seen: list[bool] = []

    def provision(**kwargs: Any) -> int:
        seen.append(kwargs["start"])
        return 300

    monkeypatch.setattr(svc, "_provision_one", provision)
    _run_one(worker_env)

    assert seen == [False]


def test_process_task_discards_machine_when_class_archived_mid_build(
    worker_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def provision(**_k: Any) -> int:
        with Session(svc.engine) as session:
            row = session.get(TeachingClass, worker_env["class"].id)
            row.status = TeachingClassStatus.archived
            session.add(row)
            session.commit()
        return 300

    monkeypatch.setattr(svc, "_provision_one", provision)
    task = _run_one(worker_env)
    assert task.status == BatchProvisionTaskStatus.failed
    assert worker_env["discarded"] == ["teaching class archived during provisioning"]


def test_late_machine_after_reclaim_flag_clears_it_for_retry(
    worker_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """封存後直接回收誤寫旗標、worker 還在 clone：機器掛上來又清不掉時
    旗標要被清掉，下一輪排程重試才會再處理這台。

    用真實的 assign_to_teaching_class（worker_env 預設換成假的），
    丟棄路徑仍是假的只記原因，模擬清不掉的情況：資源列留在 PVE 上、
    但旗標不可留在「已回收」狀態。
    """
    from app.models import Resource
    from app.services.scheduling.recurrence_scheduler import (
        _class_reclaim_retry_due,
    )

    monkeypatch.setattr(
        svc.resource_repo,
        "assign_to_teaching_class",
        worker_env["real_assign"],
    )

    def provision(**_k: Any) -> int:
        with Session(svc.engine) as session:
            session.add(
                Resource(
                    vmid=300,
                    user_id=worker_env["task"].user_id,
                    environment_type="lxc",
                    created_at=datetime.now(UTC),
                )
            )
            row = session.get(TeachingClass, worker_env["class"].id)
            row.status = TeachingClassStatus.archived
            # 封存後直接呼叫 /reclaim 時 worker 還在 clone，誤寫的旗標
            row.resources_reclaimed_at = datetime.now(UTC)
            row.reclaim_requested_at = datetime.now(UTC) - timedelta(minutes=30)
            session.add(row)
            session.commit()
        return 300

    monkeypatch.setattr(svc, "_provision_one", provision)
    task = _run_one(worker_env)

    assert task.status == BatchProvisionTaskStatus.failed
    assert worker_env["discarded"] == ["teaching class archived during provisioning"]
    with Session(svc.engine) as session:
        item = session.get(TeachingClass, worker_env["class"].id)
        assert item.resources_reclaimed_at is None
        # SQLite 讀回來的 reclaim_requested_at 是 naive，now 也用 naive 比
        assert _class_reclaim_retry_due(
            item, datetime.now(UTC).replace(tzinfo=None)
        ) is True
        resource = session.get(Resource, 300)
        assert resource is not None
        assert resource.teaching_class_id == worker_env["class"].id
        assert resource.allocation_scope == "teaching_class"


def test_process_task_snapshot_failure_does_not_fail_task(
    worker_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.resource import reset_service

    def boom(_vmid: int) -> None:
        raise RuntimeError("snapshot failed")

    monkeypatch.setattr(reset_service, "ensure_init_snapshot", boom)
    task = _run_one(worker_env)
    assert task.status == BatchProvisionTaskStatus.completed


def test_process_task_discards_machine_when_grant_cannot_be_recorded(
    worker_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_k: Any) -> bool:
        raise RuntimeError("db write failed")

    monkeypatch.setattr(svc, "_record_task_success", boom)
    task = _run_one(worker_env)
    assert task.status == BatchProvisionTaskStatus.failed
    assert worker_env["discarded"] == [
        f"failed to record class machine grant for task {worker_env['task'].id}"
    ]


# ---------------------------------------------------------------------------
# _superseded_by_retry / _discard_provisioned_machine
# ---------------------------------------------------------------------------


def test_superseded_by_retry_needs_failure_time_and_job(db: Session) -> None:
    task = BatchProvisionTask(
        job_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        member_index=1,
        status=BatchProvisionTaskStatus.failed,
        finished_at=None,
    )
    db.add(task)
    db.commit()
    assert svc._superseded_by_retry(session=db, task_id=task.id) is False


def test_discard_machine_deletes_through_resource_service(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.resource import resource_service

    deleted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.proxmox_service, "find_resource", lambda vmid: {"vmid": vmid}
    )
    monkeypatch.setattr(resource_service, "delete", lambda **kw: deleted.append(kw))
    svc._discard_provisioned_machine(vmid=301, initiated_by_id=OWNER, reason="x")
    assert deleted[0]["vmid"] == 301
    assert deleted[0]["resource_info"] == {"vmid": 301}
    assert deleted[0]["purge"] is True


def test_discard_machine_logs_when_cleanup_fails(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(_vmid: int) -> None:
        raise RuntimeError("pve down")

    monkeypatch.setattr(svc.proxmox_service, "find_resource", boom)
    svc._discard_provisioned_machine(vmid=302, initiated_by_id=OWNER, reason="x")
    assert "manual cleanup required" in caplog.text


# ---------------------------------------------------------------------------
# _class_target_node / _sync_class_machine_mapping
# ---------------------------------------------------------------------------


def _machine_node(
    db: Session, class_id: uuid.UUID, job_id: uuid.UUID
) -> TeachingClassMachineNode:
    node = TeachingClassMachineNode(
        class_id=class_id,
        node_key="web",
        source_type="custom",
        name="web",
        role="web",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
        batch_job_id=job_id,
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def test_class_target_node_without_machine_node(db: Session) -> None:
    assert (
        svc._class_target_node(session=db, job_id=uuid.uuid4(), user_id=uuid.uuid4())
        is None
    )


def test_class_target_node_resolves_and_falls_back(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.teaching import class_capacity_service

    item = _class(db)
    job = _job(db, item.id, users=[])
    _machine_node(db, item.id, job.id)
    monkeypatch.setattr(
        class_capacity_service, "target_node_for_machine", lambda *_a, **_k: "pve2"
    )
    assert svc._class_target_node(session=db, job_id=job.id, user_id=OWNER) == "pve2"

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("no plan")

    monkeypatch.setattr(class_capacity_service, "target_node_for_machine", boom)
    assert svc._class_target_node(session=db, job_id=job.id, user_id=OWNER) is None


def test_sync_mapping_skips_unknown_job(db: Session) -> None:
    svc._sync_class_machine_mapping(
        session=db, job_id=uuid.uuid4(), task_id=uuid.uuid4(), user_id=uuid.uuid4()
    )


def test_sync_mapping_upserts_and_commits(db: Session) -> None:
    item = _class(db)
    student = uuid.uuid4()
    job = _job(db, item.id, users=[student])
    node = _machine_node(db, item.id, job.id)
    enrollment = TeachingClassStudent(class_id=item.id, user_id=student)
    db.add(enrollment)
    db.commit()
    task = _tasks(db, job.id)[0]

    svc._sync_class_machine_mapping(
        session=db, job_id=job.id, task_id=task.id, user_id=student
    )

    with Session(svc.engine) as session:
        mapping = session.exec(
            TeachingClassStudentMachine.__table__.select().where(
                TeachingClassStudentMachine.__table__.c.machine_node_id == node.id
            )
        ).first()
    assert mapping is not None


# ---------------------------------------------------------------------------
# _provision_one
# ---------------------------------------------------------------------------


def test_provision_one_clones_vm_template_with_reservation(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    class_id = uuid.uuid4()
    db.add(
        ClassCapacityReservation(
            class_id=class_id,
            course_version_id=uuid.uuid4(),
            student_count=1,
            machine_count=1,
            cpu_cores=1,
            memory_mb=512,
            disk_gb=8,
            ip_count=1,
            network_count=1,
            status="reserved",
        )
    )
    db.commit()
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.password_policy,
        "find_template",
        lambda _s, *, template_id: SimpleNamespace(password_settable=False),
    )
    monkeypatch.setattr(
        svc.clone_service,
        "run_clone_task",
        lambda _tid, payload: payloads.append(payload) or {"vmid": "321"},
    )
    template_id = uuid.uuid4()
    user_id = uuid.uuid4()
    job_id = uuid.uuid4()

    vmid = svc._provision_one(
        session=db,
        resource_type="qemu",
        hostname="h-1",
        user_id=user_id,
        params={
            "vm_template_id": template_id,
            "cores": 2,
            "ip_reservation_prefix": "cls",
        },
        start=False,
        batch_job_id=job_id,
        teaching_class_id=class_id,
    )

    assert vmid == 321
    payload = payloads[0]
    assert payload["allow_password_reset"] is False
    assert payload["template_id"] == str(template_id)
    assert payload["batch_job_id"] == str(job_id)
    assert payload["ip_reservation_key"] == f"cls:{user_id}"
    assert payload["environment_type"] == "批量建立"


@pytest.fixture()
def quota_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.quota_service,
        "check_quota",
        lambda _s, _uid, **kw: calls.append(kw),
    )
    return calls


def test_provision_one_creates_vm_and_requires_vmid(
    db: Session, monkeypatch: pytest.MonkeyPatch, quota_calls: list[dict[str, Any]]
) -> None:
    results = [SimpleNamespace(vmid=402), SimpleNamespace(vmid=None)]
    created: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.provisioning_service,
        "create_vm",
        lambda **kw: created.append(kw) or results.pop(0),
    )
    params = {
        "template_id": 9000,
        "cores": 2,
        "memory": 2048,
        "password": "Secret123!",
        "expiry_date": "not-a-date",
    }
    assert (
        svc._provision_one(
            session=db,
            resource_type="qemu",
            hostname="h-1",
            user_id=uuid.uuid4(),
            params=params,
        )
        == 402
    )
    req = created[0]["vm_data"]
    assert req.username == "student"
    assert req.password == "Secret123!"
    assert req.expiry_date is None

    with pytest.raises(RuntimeError, match="did not return a vmid"):
        svc._provision_one(
            session=db,
            resource_type="qemu",
            hostname="h-2",
            user_id=uuid.uuid4(),
            params=params,
        )


# ---------------------------------------------------------------------------
# 丟棄機器時保留 IP 預留（M-329）
# ---------------------------------------------------------------------------


def _release_like_resource_service_delete(*, vmid: int, **_kw: Any) -> None:
    """模擬 resource_service.delete 的 IP 收尾：轉成 released、清掉預留鍵。"""
    with Session(svc.engine) as session:
        row = session.exec(
            select(IpAllocation).where(IpAllocation.vmid == vmid)
        ).first()
        if row is not None:
            row.purpose = "released"
            row.vmid = None
            row.resource_vmid = None
            row.reservation_key = None
            row.teaching_class_id = None
            session.add(row)
            session.commit()


def _discard_with_reservation(
    db: Session,
    *,
    status: TeachingClassStatus = TeachingClassStatus.provisioning,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TeachingClass, uuid.UUID, str]:
    from app.services.resource import resource_service

    item = _class(db, status=status)
    student = uuid.uuid4()
    key = f"{item.id}:web:{student}"
    db.add(
        IpAllocation(
            ip_address="10.0.0.20",
            purpose="lxc",
            vmid=301,
            reservation_key=key,
            teaching_class_id=item.id,
        )
    )
    db.commit()
    monkeypatch.setattr(
        svc.proxmox_service, "find_resource", lambda vmid: {"vmid": vmid}
    )
    monkeypatch.setattr(
        resource_service, "delete", _release_like_resource_service_delete
    )
    svc._discard_provisioned_machine(
        vmid=301,
        initiated_by_id=OWNER,
        reason="task was reaped and superseded by a class retry",
        reservation_key=key,
    )
    return item, student, key


def test_discard_restores_the_ip_reservation_for_the_retry(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刪除把預留列轉成 released 後，丟棄要還原成未使用的預留，重試才找得到。"""
    item, _student, key = _discard_with_reservation(db, monkeypatch=monkeypatch)

    db.expire_all()
    row = db.exec(
        select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.20")
    ).one()
    assert row.reservation_key == key
    assert row.teaching_class_id == item.id
    assert (row.purpose, row.vmid, row.resource_vmid) == ("class_reserved", None, None)


def test_discard_of_an_archived_class_does_not_restore_the_reservation(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """班級已封存時預留不再需要，丟棄照舊放掉，不要還原成沒人會刪的預留。"""
    _discard_with_reservation(
        db, status=TeachingClassStatus.archived, monkeypatch=monkeypatch
    )

    db.expire_all()
    row = db.exec(
        select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.20")
    ).one()
    assert (row.purpose, row.reservation_key, row.vmid) == ("released", None, None)


def test_discard_of_a_planning_class_does_not_restore_the_reservation(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """班級退回未鎖定的規劃中時預留已放掉，丟棄不要還原成沒人會刪的預留。"""
    _discard_with_reservation(
        db, status=TeachingClassStatus.planning, monkeypatch=monkeypatch
    )

    db.expire_all()
    row = db.exec(
        select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.20")
    ).one()
    assert (row.purpose, row.reservation_key, row.vmid) == ("released", None, None)


def test_restore_of_a_discarded_reservation_locks_the_class_row(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """還原預留前要鎖住班級列（FOR NO KEY UPDATE），和放掉預留的流程互斥。"""
    seen: list[str] = []
    real_exec = Session.exec

    def spy(self: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(
            " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        )
        return real_exec(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "exec", spy)
    _discard_with_reservation(db, monkeypatch=monkeypatch)

    assert any(
        "FROM teaching_classes" in statement and "FOR NO KEY UPDATE" in statement
        for statement in seen
    )
    db.expire_all()
    row = db.exec(
        select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.20")
    ).one()
    assert row.purpose == "class_reserved"


def test_restore_logs_error_when_released_row_was_deleted(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """保留列在刪除與還原之間被排程刪掉時，必須記 ERROR 說明哪筆沒還原。"""
    item = _class(db)
    key = f"{item.id}:web:{uuid.uuid4()}"

    svc._restore_discarded_reservation(
        vmid=301, reservation_key=key, ip_address="10.0.0.20"
    )

    assert key in caplog.text
    assert "301" in caplog.text
    assert "10.0.0.20" in caplog.text
    assert "missing" in caplog.text
    assert db.exec(
        select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.20")
    ).first() is None


def test_restore_logs_error_when_released_row_was_taken(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """保留列已被別人配走時，必須記 ERROR 且不要把別人的列改成預留。"""
    item = _class(db)
    key = f"{item.id}:web:{uuid.uuid4()}"
    other_key = f"{item.id}:web:{uuid.uuid4()}"
    db.add(
        IpAllocation(
            ip_address="10.0.0.20",
            purpose="released",
            vmid=None,
            reservation_key=other_key,
            teaching_class_id=item.id,
        )
    )
    db.commit()

    svc._restore_discarded_reservation(
        vmid=301, reservation_key=key, ip_address="10.0.0.20"
    )

    assert key in caplog.text
    assert "301" in caplog.text
    assert "10.0.0.20" in caplog.text
    assert "already taken" in caplog.text
    db.expire_all()
    row = db.exec(
        select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.20")
    ).one()
    assert (row.purpose, row.reservation_key) == ("released", other_key)


# ---------------------------------------------------------------------------
# 回收多個卡死工作時，一個出錯不擋住已回收工作的班級收尾（L-666）
# ---------------------------------------------------------------------------


def test_reap_continues_settling_after_a_job_raises(
    db: Session, no_refresh: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    first_item = _class(db)
    first = _job(db, first_item.id, users=[uuid.uuid4()], status=BatchProvisionJobStatus.running)
    second_item = _class(db)
    second = _job(db, second_item.id, users=[uuid.uuid4()], status=BatchProvisionJobStatus.running)
    real_reap_job = svc._reap_job

    def flaky_reap(job_id: uuid.UUID, **kwargs: Any) -> bool:
        if job_id == second.id:
            raise RuntimeError("database connection lost")
        return real_reap_job(job_id, **kwargs)

    monkeypatch.setattr(svc, "_reap_job", flaky_reap)

    assert svc.reap_stale_batch_jobs(max_running_hours=0) == 1

    db.expire_all()
    assert db.get(BatchProvisionJob, first.id).status != BatchProvisionJobStatus.running
    assert db.get(BatchProvisionJob, second.id).status == BatchProvisionJobStatus.running
    assert no_refresh == [first_item.id]


# ---------------------------------------------------------------------------
# 一般工作重試失敗後，舊工作晚到的成功改回學生的機器對應（M-546）
# ---------------------------------------------------------------------------


def _late_success_world(
    db: Session, *, with_prefix: bool
) -> tuple[BatchProvisionJob, BatchProvisionTask, BatchProvisionTask, uuid.UUID]:
    item = _class(db)
    student = uuid.uuid4()
    params = {"cores": 1, "memory": 512}
    if with_prefix:
        params["ip_reservation_prefix"] = f"{item.id}:web"
    old_job = _job(db, item.id, users=[student], params=params)
    node = _machine_node(db, item.id, old_job.id)
    enrollment = TeachingClassStudent(class_id=item.id, user_id=student)
    db.add(enrollment)
    db.commit()
    old_task = _tasks(db, old_job.id)[0]
    old_task.status = BatchProvisionTaskStatus.failed
    old_task.finished_at = datetime.now(UTC) - timedelta(hours=1)
    db.add(old_task)
    new_job = _job(
        db,
        item.id,
        users=[student],
        status=BatchProvisionJobStatus.failed,
        params={"cores": 1, "memory": 512},
    )
    new_task = _tasks(db, new_job.id)[0]
    new_task.status = BatchProvisionTaskStatus.failed
    new_task.finished_at = datetime.now(UTC)
    db.add(new_task)
    node.batch_job_id = new_job.id
    db.add(node)
    db.add(
        TeachingClassStudentMachine(
            class_student_id=enrollment.id,
            machine_node_id=node.id,
            batch_task_id=new_task.id,
        )
    )
    db.commit()
    return old_job, old_task, new_task, student


@pytest.mark.parametrize("with_prefix", [True, False])
def test_late_success_of_a_superseded_regular_job_moves_the_mapping_back(
    db: Session, with_prefix: bool
) -> None:
    """重試已失敗、舊 clone 才完成：真的 _record_task_success 要把對應改指舊 task。

    舊工作靠 ip_reservation_prefix 反查節點（或沒有前綴時用唯一的既有對應），
    不再因為節點改指新工作就直接返回。
    """
    old_job, old_task, _new_task, student = _late_success_world(
        db, with_prefix=with_prefix
    )

    assert svc._record_task_success(
        job_id=old_job.id, task_id=old_task.id, user_id=student, vmid=999
    )

    db.expire_all()
    assert db.get(BatchProvisionTask, old_task.id).status == (
        BatchProvisionTaskStatus.completed
    )
    mapping = db.exec(select(TeachingClassStudentMachine)).one()
    assert mapping.batch_task_id == old_task.id
    # 節點也指回舊工作：班級狀態重算與下次重試的認回才看得到這台
    assert db.exec(select(TeachingClassMachineNode)).one().batch_job_id == old_job.id


def _two_student_late_success_world(
    db: Session, *, retry_b_status: BatchProvisionTaskStatus
) -> dict[str, Any]:
    """舊工作 A、B 都被回收標成 failed；重試 R 裡 A 失敗，B 已完成或還在建。"""
    item = _class(db)
    student_a, student_b = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    old_job = _job(
        db,
        item.id,
        users=[student_a, student_b],
        params={
            "cores": 1,
            "memory": 512,
            "ip_reservation_prefix": f"{item.id}:web",
        },
    )
    node = _machine_node(db, item.id, old_job.id)
    enrollments = {}
    for student in (student_a, student_b):
        enrollment = TeachingClassStudent(class_id=item.id, user_id=student)
        db.add(enrollment)
        db.flush()
        enrollments[student] = enrollment
    old_tasks = {task.user_id: task for task in _tasks(db, old_job.id)}
    for task in old_tasks.values():
        task.status = BatchProvisionTaskStatus.failed
        task.finished_at = now - timedelta(hours=1)
        db.add(task)
    retry_job = _job(
        db,
        item.id,
        users=[student_a, student_b],
        status=(
            BatchProvisionJobStatus.completed
            if retry_b_status == BatchProvisionTaskStatus.completed
            else BatchProvisionJobStatus.running
        ),
        params={"cores": 1, "memory": 512},
    )
    retry_tasks = {task.user_id: task for task in _tasks(db, retry_job.id)}
    retry_tasks[student_a].status = BatchProvisionTaskStatus.failed
    retry_tasks[student_a].finished_at = now
    db.add(retry_tasks[student_a])
    retry_tasks[student_b].status = retry_b_status
    if retry_b_status == BatchProvisionTaskStatus.completed:
        retry_tasks[student_b].vmid = 998
        retry_tasks[student_b].finished_at = now
    else:
        retry_tasks[student_b].started_at = now
    db.add(retry_tasks[student_b])
    old_job.created_at = now - timedelta(hours=2)
    retry_job.created_at = now - timedelta(hours=1)
    db.add(old_job)
    db.add(retry_job)
    node.batch_job_id = retry_job.id
    db.add(node)
    for student in (student_a, student_b):
        db.add(
            TeachingClassStudentMachine(
                class_student_id=enrollments[student].id,
                machine_node_id=node.id,
                batch_task_id=retry_tasks[student].id,
            )
        )
    db.commit()
    return {
        "item": item,
        "old_job": old_job,
        "retry_job": retry_job,
        "node": node,
        "student_a": student_a,
        "student_b": student_b,
        "old_tasks": old_tasks,
        "retry_tasks": retry_tasks,
        "enrollments": enrollments,
    }


@pytest.mark.parametrize(
    "retry_b_status",
    [BatchProvisionTaskStatus.completed, BatchProvisionTaskStatus.running],
)
def test_late_success_keeps_node_on_retry_when_retry_has_live_tasks(
    db: Session, retry_b_status: BatchProvisionTaskStatus
) -> None:
    """重試裡 B 已建好或還在建時，A 的晚到成功只改 A 的對應，不把節點改回舊工作。

    節點改回舊工作會讓 B 看起來失敗：舊工作裡 B 的 task 仍是 failed，
    班級重算成部分失敗、重試與回收也只認得到舊工作。
    """
    world = _two_student_late_success_world(db, retry_b_status=retry_b_status)
    student_a, student_b = world["student_a"], world["student_b"]

    assert svc._record_task_success(
        job_id=world["old_job"].id,
        task_id=world["old_tasks"][student_a].id,
        user_id=student_a,
        vmid=999,
    )

    db.expire_all()
    assert (
        db.get(TeachingClassMachineNode, world["node"].id).batch_job_id
        == world["retry_job"].id
    )
    mappings = {
        row.class_student_id: row
        for row in db.exec(select(TeachingClassStudentMachine)).all()
    }
    assert (
        mappings[world["enrollments"][student_a].id].batch_task_id
        == world["old_tasks"][student_a].id
    )
    assert (
        mappings[world["enrollments"][student_b].id].batch_task_id
        == world["retry_tasks"][student_b].id
    )


def test_retry_recovers_the_late_machine_from_the_earlier_job(
    db: Session,
) -> None:
    """節點留在重試上時，老師按重試仍由較早工作認回 A 的機器，不再重建一台。"""
    from app.models import Resource
    from app.services.teaching import class_provision_service

    world = _two_student_late_success_world(
        db, retry_b_status=BatchProvisionTaskStatus.completed
    )
    student_a = world["student_a"]
    db.add(
        Resource(
            vmid=999,
            user_id=student_a,
            environment_type="lxc",
            created_at=datetime.now(UTC),
            batch_job_id=world["old_job"].id,
            teaching_class_id=world["item"].id,
        )
    )
    db.commit()
    assert svc._record_task_success(
        job_id=world["old_job"].id,
        task_id=world["old_tasks"][student_a].id,
        user_id=student_a,
        vmid=999,
    )

    db.expire_all()
    node = db.get(TeachingClassMachineNode, world["node"].id)
    assert node.batch_job_id == world["retry_job"].id
    retry_task = db.get(BatchProvisionTask, world["retry_tasks"][student_a].id)
    assert retry_task.status == BatchProvisionTaskStatus.failed
    found = class_provision_service._find_existing_resource(
        session=db,
        item=db.get(TeachingClass, world["item"].id),
        node=node,
        task=retry_task,
    )
    assert found is not None
    assert (found.vmid, found.batch_job_id) == (999, world["old_job"].id)
