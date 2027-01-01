"""班級建機還在進行時的重試與狀態重算（SQLite + 假的建機，worker 與 repository 用真的）。

建機工作逐一替學生建機器。第一位失敗時其餘的還沒輪到：這時重試若把工作結案、
節點改指只含失敗學生的新工作，worker 會略過剩下的人，他們永遠拿不到機器。

- worker 還有心跳 → 重試一律拒絕、什麼都不改；班級維持「建立中」
- worker 已停掉 → 沒結束的 task（含還沒輪到的）全部進新工作
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import BadRequestError
from app.models import (
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
)
from app.models.batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from app.repositories import batch_provision as bp_repo
from app.services.teaching import class_provision_service, class_status_service
from app.services.vm import batch_provision_service

JobStatus = BatchProvisionJobStatus
TaskStatus = BatchProvisionTaskStatus

REVIEWER = uuid.uuid4()


def _ago(**delta: float) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(batch_provision_service, "engine", eng)
    return eng


@pytest.fixture()
def db(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    from app.services.resource import reset_service

    monkeypatch.setattr(reset_service, "ensure_init_snapshot", lambda _vmid: None)
    monkeypatch.setattr(
        batch_provision_service, "_class_target_node", lambda **_k: None
    )
    monkeypatch.setattr(
        batch_provision_service, "enqueue_approved_job", lambda **_k: None
    )
    monkeypatch.setattr(
        batch_provision_service.ip_management_service,
        "ensure_subnet_configured",
        lambda _session: None,
    )
    monkeypatch.setattr(
        batch_provision_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 100},
    )
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, **_k: [],
    )
    monkeypatch.setattr(
        class_provision_service.proxmox_service,
        "find_resource",
        lambda _vmid, **_kwargs: {},
    )
    # 重試送出前會補回 IP 預留；這裡的測試只驗證重試流程，不驗證預留本身
    monkeypatch.setattr(
        class_provision_service.ip_management_service,
        "reserve_ips",
        lambda _session, **_kwargs: {},
    )
    with Session(engine) as session:
        yield session


def _class(
    db: Session, *, students: int, status=TeachingClassStatus.provisioning
) -> tuple[TeachingClass, list[uuid.UUID]]:
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(13, 10),
        end_time=time(16, 0),
        status=status,
        locked_at=datetime.now(UTC),
    )
    db.add(item)
    db.commit()
    users = [uuid.uuid4() for _ in range(students)]
    db.add_all(TeachingClassStudent(class_id=item.id, user_id=user) for user in users)
    db.commit()
    return item, users


def _node_with_job(
    db: Session,
    item: TeachingClass,
    users: list[uuid.UUID],
    *,
    status: BatchProvisionJobStatus,
    submitted_at: datetime | None = None,
    key: str = "web",
) -> tuple[TeachingClassMachineNode, BatchProvisionJob]:
    job = bp_repo.create_job(
        session=db,
        teaching_class_id=item.id,
        initiated_by=item.owner_id,
        resource_type="lxc",
        hostname_prefix=f"cls-{key}",
        template_params={"cores": 1, "memory": 512},
        member_user_ids=users,
        initial_status=status,
    )
    job.reviewer_id = REVIEWER
    job.created_at = job.reviewed_at = submitted_at or datetime.now(UTC)
    db.add(job)
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key=key,
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name=key,
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
        sort_order=0,
        batch_job_id=job.id,
    )
    db.add(node)
    db.commit()
    return node, job


def _tasks(db: Session, job_id: uuid.UUID) -> list[BatchProvisionTask]:
    db.expire_all()
    return bp_repo.get_job_tasks(session=db, job_id=job_id)


def _set_tasks(
    db: Session,
    job: BatchProvisionJob,
    states: list[tuple[BatchProvisionTaskStatus, datetime | None, datetime | None]],
) -> None:
    """依序設定 task 的 (狀態, started_at, finished_at)，並重算工作計數。"""
    for task, (status, started_at, finished_at) in zip(
        _tasks(db, job.id), states, strict=True
    ):
        task.status = status
        task.started_at = started_at
        task.finished_at = finished_at
        db.add(task)
    bp_repo.recount_job(session=db, job_id=job.id)
    db.commit()


def _jobs(db: Session, item: TeachingClass) -> list[BatchProvisionJob]:
    db.expire_all()
    return list(
        db.exec(
            select(BatchProvisionJob).where(
                BatchProvisionJob.teaching_class_id == item.id
            )
        ).all()
    )


def _machine_owners(db: Session, item: TeachingClass) -> list[uuid.UUID]:
    db.expire_all()
    return [
        row.user_id
        for row in db.exec(
            select(Resource).where(Resource.teaching_class_id == item.id)
        ).all()
    ]


def _fake_provisioning(
    monkeypatch: pytest.MonkeyPatch,
    engine: Engine,
    *,
    failing: set[uuid.UUID],
    during: Callable[[uuid.UUID], None] = lambda _user: None,
) -> None:
    """把建一台機器換成寫一筆資源列；``during`` 在 clone 途中執行。"""
    vmids = iter(range(700, 900))

    def provision_one(**kwargs: Any) -> int:
        during(kwargs["user_id"])
        if kwargs["user_id"] in failing:
            raise RuntimeError("PVE clone failed")
        vmid = next(vmids)
        with Session(engine) as session:
            session.add(
                Resource(
                    vmid=vmid,
                    user_id=kwargs["user_id"],
                    batch_job_id=kwargs["batch_job_id"],
                    environment_type="batch",
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()
        return vmid

    monkeypatch.setattr(batch_provision_service, "_provision_one", provision_one)


# ---------------------------------------------------------------------------
# worker 還在建
# ---------------------------------------------------------------------------


def test_retry_during_a_build_never_drops_students_waiting_for_their_turn(
    engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第 1 位失敗、第 2 位正在 clone 時老師開著班級頁又按重試；全班最後都有機器。"""
    item, users = _class(db, students=5)
    node, job = _node_with_job(db, item, users, status=JobStatus.approved)
    failing = {users[0]}
    seen: list[TeachingClassStatus] = []

    def teacher_on_the_class_page(user_id: uuid.UUID) -> None:
        if user_id != users[1]:
            return
        with Session(engine) as session:
            row = session.get(TeachingClass, item.id)
            assert row is not None
            class_provision_service.reconcile_class(session, item=row)
            seen.append(row.status)
            with pytest.raises(BadRequestError):
                class_provision_service.retry_failed_class(session, item=row)

    _fake_provisioning(
        monkeypatch, engine, failing=failing, during=teacher_on_the_class_page
    )
    batch_provision_service._run_queue(job.id)

    # 有人失敗、但工作還在跑：維持建立中，不出現重試
    assert seen == [TeachingClassStatus.provisioning]
    assert [row.id for row in _jobs(db, item)] == [job.id]
    assert [task.status for task in _tasks(db, job.id)] == [
        TaskStatus.failed,
        *[TaskStatus.completed] * 4,
    ]
    # 這一輪結束才轉成部分失敗，可以重試
    assert item.status == TeachingClassStatus.partial_failed

    class_provision_service.retry_failed_class(db, item=item)
    assert item.status == TeachingClassStatus.pending_review
    retry_job_id = node.batch_job_id
    assert retry_job_id not in (None, job.id)
    assert [task.user_id for task in _tasks(db, retry_job_id)] == [users[0]]

    failing.clear()
    class_provision_service.review_teaching_class(
        db, item=item, reviewer_id=REVIEWER, decision=JobStatus.approved
    )
    batch_provision_service._run_queue(retry_job_id)

    assert sorted(_machine_owners(db, item)) == sorted(users)
    assert item.status == TeachingClassStatus.active
    assert len(db.exec(select(TeachingClassStudentMachine)).all()) == len(users)


@pytest.mark.parametrize(
    "class_status",
    [TeachingClassStatus.partial_failed, TeachingClassStatus.provisioning],
)
@pytest.mark.parametrize(
    "second_task",
    [
        # 單台 clone 等了好幾個小時，但心跳剛刷新過
        (TaskStatus.running, "fresh", None),
        # 兩台之間：上一台剛失敗，下一台還沒開始
        (TaskStatus.failed, "old", "fresh"),
    ],
)
def test_retry_is_refused_while_the_worker_shows_progress(
    db: Session, monkeypatch: pytest.MonkeyPatch, class_status, second_task
) -> None:
    item, users = _class(db, students=4, status=class_status)
    node, job = _node_with_job(
        db, item, users, status=JobStatus.running, submitted_at=_ago(hours=5)
    )
    stamps = {"fresh": _ago(seconds=50), "old": _ago(hours=4), None: None}
    status, started, finished = second_task
    _set_tasks(
        db,
        job,
        [
            (TaskStatus.failed, _ago(hours=5), _ago(hours=4)),
            (status, stamps[started], stamps[finished]),
            (TaskStatus.pending, None, None),
            (TaskStatus.pending, None, None),
        ],
    )
    before = [task.status for task in _tasks(db, job.id)]

    with pytest.raises(BadRequestError):
        class_provision_service.retry_failed_class(db, item=item)
    db.rollback()

    db.refresh(job)
    db.refresh(node)
    assert job.status == JobStatus.running
    assert node.batch_job_id == job.id
    assert [task.status for task in _tasks(db, job.id)] == before
    assert len(_jobs(db, item)) == 1
    # worker 仍能領下一位
    pending = _tasks(db, job.id)[2]
    assert bp_repo.claim_pending_task(session=db, job_id=job.id, task_id=pending.id)


@pytest.mark.parametrize("other", [JobStatus.approved, JobStatus.running])
def test_retry_waits_for_every_machine_node_of_the_class(
    db: Session, other: BatchProvisionJobStatus
) -> None:
    """一個節點已結束且有人失敗、另一個節點還在建（或等 worker）：先不重試。"""
    item, users = _class(db, students=2)
    node, finished = _node_with_job(db, item, users, status=JobStatus.completed)
    _set_tasks(
        db,
        finished,
        [
            (TaskStatus.completed, _ago(minutes=9), _ago(minutes=8)),
            (TaskStatus.failed, _ago(minutes=8), _ago(minutes=7)),
        ],
    )
    _node_with_job(db, item, users, status=other, key="db")

    class_status_service.recompute(session=db, class_id=item.id)
    db.commit()
    assert item.status == TeachingClassStatus.provisioning
    with pytest.raises(BadRequestError):
        class_provision_service.retry_failed_class(db, item=item)

    db.refresh(node)
    assert node.batch_job_id == finished.id
    assert len(_jobs(db, item)) == 2


def test_retry_stops_when_the_worker_resumes_while_waiting_for_the_lock(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先讀到心跳過期，等到鎖時 worker 又有心跳了：不能結案。"""
    item, users = _class(db, students=2, status=TeachingClassStatus.partial_failed)
    _node, job = _node_with_job(
        db, item, users, status=JobStatus.running, submitted_at=_ago(hours=2)
    )
    _set_tasks(
        db,
        job,
        [
            (TaskStatus.running, _ago(hours=1), None),
            (TaskStatus.pending, None, None),
        ],
    )
    real_refresh = db.refresh

    def refresh_after_heartbeat(instance: object, **kwargs: Any) -> None:
        if instance is job and kwargs.get("with_for_update"):
            bp_repo.touch_running_task_heartbeat(session=db, job_id=job.id)
        real_refresh(instance, **kwargs)

    monkeypatch.setattr(db, "refresh", refresh_after_heartbeat)

    with pytest.raises(BadRequestError):
        class_provision_service.retry_failed_class(db, item=item)

    assert [row.status for row in _jobs(db, item)] == [JobStatus.running]
    assert [task.status for task in _tasks(db, job.id)] == [
        TaskStatus.running,
        TaskStatus.pending,
    ]


# ---------------------------------------------------------------------------
# worker 已停掉
# ---------------------------------------------------------------------------


def test_retry_of_a_dead_job_takes_every_unfinished_student(db: Session) -> None:
    item, users = _class(db, students=5)
    node, job = _node_with_job(
        db, item, users, status=JobStatus.running, submitted_at=_ago(hours=3)
    )
    _set_tasks(
        db,
        job,
        [
            (TaskStatus.completed, _ago(hours=3), _ago(hours=2)),
            (TaskStatus.failed, _ago(hours=2), _ago(minutes=90)),
            (TaskStatus.running, _ago(minutes=45), None),
            (TaskStatus.pending, None, None),
            (TaskStatus.pending, None, None),
        ],
    )
    # 有人失敗而 worker 已停掉：老師看得到重試
    class_status_service.recompute(session=db, class_id=item.id)
    db.commit()
    assert item.status == TeachingClassStatus.partial_failed

    class_provision_service.retry_failed_class(db, item=item)

    db.refresh(job)
    db.refresh(node)
    assert item.status == TeachingClassStatus.pending_review
    assert node.batch_job_id != job.id
    assert {task.user_id for task in _tasks(db, node.batch_job_id)} == set(users[1:])
    # 舊工作結案、沒有殘留未結束的 task，已建好的那台仍由排程照課表開機
    assert job.status == JobStatus.completed
    assert (job.done, job.failed_count) == (1, 4)
    assert job.finished_at is not None
    # worker 之後活過來也領不到舊工作的 task，不會重複建機
    for task in _tasks(db, job.id)[2:]:
        assert not bp_repo.claim_pending_task(
            session=db, job_id=job.id, task_id=task.id
        )


def test_machine_recovered_from_a_failed_job_keeps_the_job_schedulable(
    db: Session,
) -> None:
    """「全部失敗」的工作認回一台：工作要改回 completed，排程才會替它開機。"""
    item, users = _class(db, students=2, status=TeachingClassStatus.partial_failed)
    node, job = _node_with_job(db, item, users, status=JobStatus.failed)
    _set_tasks(
        db,
        job,
        [
            (TaskStatus.failed, _ago(hours=3), _ago(hours=1)),
            (TaskStatus.failed, None, _ago(hours=1)),
        ],
    )
    assert job.status == JobStatus.failed
    db.add(
        Resource(
            vmid=811,
            user_id=users[0],
            batch_job_id=job.id,
            environment_type="batch",
            created_at=datetime.now(UTC),
        )
    )
    db.commit()

    class_provision_service.retry_failed_class(db, item=item)

    db.refresh(job)
    assert job.status == JobStatus.completed
    assert (job.done, job.failed_count) == (1, 1)
    assert [task.user_id for task in _tasks(db, node.batch_job_id)] == [users[1]]


# ---------------------------------------------------------------------------
# 重新送出：一個節點只會有一份新工作
# ---------------------------------------------------------------------------


def _failed_class(db: Session):
    item, users = _class(db, students=1, status=TeachingClassStatus.partial_failed)
    node, job = _node_with_job(db, item, users, status=JobStatus.failed)
    _set_tasks(db, job, [(TaskStatus.failed, _ago(hours=2), _ago(hours=1))])
    return item, node, job


def test_concurrent_retry_does_not_submit_the_same_node_twice(
    engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, node, job = _failed_class(db)
    entered: list[bool] = []

    def recover_while_another_request_retries(**_kwargs: Any) -> bool:
        if not entered:
            entered.append(True)
            with Session(engine) as other:
                row = other.get(TeachingClass, item.id)
                assert row is not None
                class_provision_service.retry_failed_class(other, item=row)
        return False

    monkeypatch.setattr(
        class_provision_service,
        "recover_existing_task_resource",
        recover_while_another_request_retries,
    )
    class_provision_service.retry_failed_class(db, item=item)

    jobs = _jobs(db, item)
    assert len(jobs) == 2
    assert node.batch_job_id == next(row.id for row in jobs if row.id != job.id)
    assert item.status == TeachingClassStatus.pending_review


def test_retry_does_not_revive_a_class_archived_meanwhile(
    engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, node, job = _failed_class(db)

    def recover_while_archived(**_kwargs: Any) -> bool:
        with Session(engine) as other:
            row = other.get(TeachingClass, item.id)
            assert row is not None
            row.status = TeachingClassStatus.archived
            other.add(row)
            other.commit()
        return False

    monkeypatch.setattr(
        class_provision_service,
        "recover_existing_task_resource",
        recover_while_archived,
    )
    with pytest.raises(BadRequestError):
        class_provision_service.retry_failed_class(db, item=item)

    assert [row.id for row in _jobs(db, item)] == [job.id]
    assert item.status == TeachingClassStatus.archived
    assert node.batch_job_id == job.id


def test_failed_resubmission_leaves_no_orphan_review_job(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建了新工作、節點還沒改指就出錯：不能留下沒有節點指著的待審工作。"""
    item, node, job = _failed_class(db)
    real_submit = class_provision_service.submit_node_job

    def submit_then_fail(**kwargs: Any) -> uuid.UUID:
        real_submit(**kwargs)
        raise RuntimeError("connection lost")

    monkeypatch.setattr(class_provision_service, "submit_node_job", submit_then_fail)
    with pytest.raises(RuntimeError):
        class_provision_service.retry_failed_class(db, item=item)
    db.rollback()

    assert [row.id for row in _jobs(db, item)] == [job.id]
    assert node.batch_job_id == job.id


# ---------------------------------------------------------------------------
# 退回重試的審核
# ---------------------------------------------------------------------------


def test_rejected_retry_can_be_retried_again(
    engine: Engine, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2 台成功、1 台失敗 → 重試被退回：班級不變回可編輯，仍可再送一次重試。"""
    released: list[uuid.UUID] = []
    monkeypatch.setattr(
        class_provision_service.class_capacity_service,
        "release",
        lambda _session, *, class_id: released.append(class_id) or 0,
    )
    item, users = _class(db, students=3)
    node, job = _node_with_job(db, item, users, status=JobStatus.approved)
    _fake_provisioning(monkeypatch, engine, failing={users[2]})
    batch_provision_service._run_queue(job.id)
    db.expire_all()
    class_provision_service.retry_failed_class(db, item=item)
    rejected_job_id = node.batch_job_id

    class_provision_service.review_teaching_class(
        db, item=item, reviewer_id=REVIEWER, decision=JobStatus.rejected
    )

    assert item.status == TeachingClassStatus.partial_failed
    assert item.locked_at is not None
    assert released == []
    assert sorted(_machine_owners(db, item)) == sorted(users[:2])

    class_provision_service.retry_failed_class(db, item=item)
    assert item.status == TeachingClassStatus.pending_review
    assert node.batch_job_id not in (job.id, rejected_job_id)
    assert [task.user_id for task in _tasks(db, node.batch_job_id)] == [users[2]]


# ---------------------------------------------------------------------------
# 狀態重算
# ---------------------------------------------------------------------------


def test_class_waiting_for_a_retry_review_stays_pending_review(db: Session) -> None:
    """只有失敗的節點重新送審；其他節點早已完成，不代表班級又在建立中。"""
    item, users = _class(db, students=1, status=TeachingClassStatus.pending_review)
    _node, done = _node_with_job(db, item, users, status=JobStatus.completed)
    _set_tasks(db, done, [(TaskStatus.completed, _ago(hours=2), _ago(hours=1))])
    _node_with_job(db, item, users, status=JobStatus.pending_review, key="db")

    class_status_service.recompute(session=db, class_id=item.id)

    assert item.status == TeachingClassStatus.pending_review
