"""班級可以上課之後補加學生：加入、工作結束收尾、單人重試、上限摘要。

補加的學生不經審核就拿到和同學一樣的一整套機器；班級要維持「可以上課」，
同學的機器與節點的主工作都不能被動到。容量、佇列、拓樸與範本檢查都換成會
記錄呼叫的替身，這裡只驗補加服務自己的流程與交易邊界。
"""

from __future__ import annotations

import itertools
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from app.exceptions import BadRequestError, ConflictError
from app.models import (
    AuditLog,
    GovernanceConfig,
    IpAllocation,
    SubnetConfig,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
    UserRole,
)
from app.models.batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from app.repositories import batch_provision as bp_repo
from app.services.network import ip_management_service
from app.services.teaching import (
    class_capacity_service,
    class_network_service,
    class_provision_service,
    class_status_service,
)
from app.services.teaching import class_late_join_service as svc
from app.services.teaching.student_machine_mapping import late_join_user_ids
from app.services.vm import batch_provision_service, pending_capacity
from tests.utils.class_schedule import add_slot
from tests.utils.sqlite import sqlite_engine

TEACHER = SimpleNamespace(id=uuid.uuid4(), role="teacher", is_superuser=False)
ADMIN = SimpleNamespace(id=uuid.uuid4(), role="admin", is_superuser=False)
TOPOLOGY_ERROR = "201: firewall configuration failed"

_vmids = itertools.count(201)


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
    eng = sqlite_engine()
    # finish_job_by_id 自己開 Session(engine)：指到測試的 SQLite
    monkeypatch.setattr(svc, "engine", eng)
    return eng


@pytest.fixture()
def db(engine: Engine) -> Session:
    with Session(engine) as session:
        yield session


@pytest.fixture()
def stubs(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """容量、入列、拓樸、範本與 IP 池檢查換成會記錄呼叫的替身。"""
    rec = SimpleNamespace(
        extended=[],
        enqueued=[],
        topology_calls=[],
        topology_errors=[],
    )

    def extend(_session: Session, *, item: Any, nodes: Any, students: Any) -> None:
        rec.extended.append(sorted(str(row.user_id) for row in students))

    def enqueue(*, session: Session, job_id: uuid.UUID, reviewer_id: uuid.UUID) -> None:
        rec.enqueued.append(job_id)

    def topology(
        _session: Session,
        *,
        class_id: uuid.UUID,
        enrollment_ids: set[uuid.UUID] | None = None,
    ) -> list[str]:
        scoped = None if enrollment_ids is None else set(enrollment_ids)
        rec.topology_calls.append({"class_id": class_id, "enrollment_ids": scoped})
        return list(rec.topology_errors)

    monkeypatch.setattr(class_capacity_service, "extend_for_late_join", extend)
    monkeypatch.setattr(batch_provision_service, "enqueue_approved_job", enqueue)
    monkeypatch.setattr(class_network_service, "apply_class_topology", topology)
    monkeypatch.setattr(
        class_provision_service, "require_node_templates_ready", lambda _s, _nodes: None
    )
    monkeypatch.setattr(
        ip_management_service, "ensure_subnet_configured", lambda _s: None
    )
    # 班級的 IP 在預留時就保留好了；可用 IP 是 0 也不該擋下
    monkeypatch.setattr(
        ip_management_service, "get_ip_stats", lambda _s: {"available": 0}
    )
    return rec


def _user(db: Session, name: str, role: UserRole = UserRole.student) -> User:
    user = User(email=f"{name}@example.edu", hashed_password="x", role=role)
    db.add(user)
    db.flush()
    return user


def _job(
    db: Session,
    item: TeachingClass,
    *,
    users: list[uuid.UUID],
    task_status: BatchProvisionTaskStatus = BatchProvisionTaskStatus.completed,
    late_join_node_id: uuid.UUID | None = None,
) -> BatchProvisionJob:
    """一份已經跑過的工作；每位成員的 task 都是 ``task_status``。"""
    job_status = {
        BatchProvisionTaskStatus.completed: BatchProvisionJobStatus.completed,
        BatchProvisionTaskStatus.failed: BatchProvisionJobStatus.failed,
        BatchProvisionTaskStatus.running: BatchProvisionJobStatus.running,
        BatchProvisionTaskStatus.pending: BatchProvisionJobStatus.running,
    }[task_status]
    done = task_status == BatchProvisionTaskStatus.completed
    failed = task_status == BatchProvisionTaskStatus.failed
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        initiated_by=item.owner_id,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params={"cores": 1, "memory": 512},
        status=job_status,
        total=len(users),
        done=len(users) if done else 0,
        failed_count=len(users) if failed else 0,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
        late_join_node_id=late_join_node_id,
    )
    db.add(job)
    db.flush()
    for index, user_id in enumerate(users, start=1):
        db.add(
            BatchProvisionTask(
                job_id=job.id,
                user_id=user_id,
                member_index=index,
                status=task_status,
                vmid=None,
            )
        )
    db.flush()
    return job


@pytest.fixture()
def world(db: Session) -> SimpleNamespace:
    """可以上課的班級：兩個機器節點各掛一份已完成的主工作，名單上有兩位學生。"""
    owner = _user(db, "owner", UserRole.teacher)
    item = TeachingClass(
        owner_id=owner.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=TeachingClassStatus.active,
        first_active_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    db.add(item)
    db.flush()
    add_slot(db, item.id)
    classmates = [_user(db, "amy"), _user(db, "ben")]
    enrollments = {}
    for user in classmates:
        row = TeachingClassStudent(class_id=item.id, user_id=user.id)
        db.add(row)
        enrollments[user.id] = row
    nodes = []
    for index, key in enumerate(("web", "db")):
        node = TeachingClassMachineNode(
            class_id=item.id,
            node_key=key,
            source_type="custom",
            custom_image_ref="local:vztmpl/debian-12.tar.zst",
            name=key,
            role=key,
            resource_type="lxc",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
            sort_order=index,
        )
        db.add(node)
        db.flush()
        node.batch_job_id = _job(db, item, users=[u.id for u in classmates]).id
        db.add(node)
        nodes.append(node)
    db.add(GovernanceConfig(id=1))
    # 重試補回被刪掉的 IP 預留時用到的網段
    db.add(
        SubnetConfig(
            id=1,
            cidr="10.20.0.0/24",
            gateway="10.20.0.1",
            bridge_name="vmbr1",
            gateway_vm_ip="10.20.0.2",
        )
    )
    student = _user(db, "cara")
    db.commit()
    return SimpleNamespace(
        item=item,
        nodes=nodes,
        main_job_ids=[node.batch_job_id for node in nodes],
        classmates=classmates,
        enrollments=enrollments,
        student=student,
    )


def _set_limit(db: Session, limit: int) -> None:
    config = db.get(GovernanceConfig, 1)
    config.class_late_join_limit = limit
    db.add(config)
    db.commit()


def _late_joined(
    db: Session,
    world: SimpleNamespace,
    user: User,
    *,
    statuses: tuple[BatchProvisionTaskStatus, ...] = (
        BatchProvisionTaskStatus.completed,
        BatchProvisionTaskStatus.completed,
    ),
    error: str | None = None,
) -> SimpleNamespace:
    """一位已經補加的學生：每個節點一份補加工作，task 狀態依 ``statuses``。"""
    enrollment = TeachingClassStudent(
        class_id=world.item.id, user_id=user.id, late_join_error=error
    )
    db.add(enrollment)
    db.flush()
    jobs = {}
    for node, status in zip(world.nodes, statuses, strict=True):
        job = _job(
            db,
            world.item,
            users=[user.id],
            task_status=status,
            late_join_node_id=node.id,
        )
        task = _task(db, job, user.id)
        if status == BatchProvisionTaskStatus.completed:
            task.vmid = next(_vmids)
            db.add(task)
        db.add(
            TeachingClassStudentMachine(
                class_student_id=enrollment.id,
                machine_node_id=node.id,
                batch_task_id=task.id,
            )
        )
        jobs[node.id] = job
    db.commit()
    return SimpleNamespace(enrollment=enrollment, user=user, jobs=jobs)


def _task(
    db: Session, job: BatchProvisionJob, user_id: uuid.UUID
) -> BatchProvisionTask:
    return db.exec(
        select(BatchProvisionTask).where(
            BatchProvisionTask.job_id == job.id,
            BatchProvisionTask.user_id == user_id,
        )
    ).one()


def _tasks(db: Session, job: BatchProvisionJob) -> list[BatchProvisionTask]:
    return list(
        db.exec(
            select(BatchProvisionTask).where(BatchProvisionTask.job_id == job.id)
        ).all()
    )


def late_jobs(db: Session, item: TeachingClass) -> list[BatchProvisionJob]:
    return list(
        db.exec(
            select(BatchProvisionJob).where(
                BatchProvisionJob.teaching_class_id == item.id,
                col(BatchProvisionJob.late_join_node_id).is_not(None),
            )
        ).all()
    )


def enrollment_of(
    db: Session, item: TeachingClass, user: User
) -> TeachingClassStudent | None:
    return db.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == item.id,
            TeachingClassStudent.user_id == user.id,
        )
    ).first()


def mappings_of(
    db: Session, item: TeachingClass, user: User
) -> list[TeachingClassStudentMachine]:
    enrollment = enrollment_of(db, item, user)
    assert enrollment is not None
    return list(
        db.exec(
            select(TeachingClassStudentMachine).where(
                TeachingClassStudentMachine.class_student_id == enrollment.id
            )
        ).all()
    )


def mapping_for(
    db: Session, enrollment: TeachingClassStudent, node: TeachingClassMachineNode
) -> TeachingClassStudentMachine:
    return db.exec(
        select(TeachingClassStudentMachine).where(
            TeachingClassStudentMachine.class_student_id == enrollment.id,
            TeachingClassStudentMachine.machine_node_id == node.id,
        )
    ).one()


def audit_actions(db: Session) -> list[str]:
    return [row.action for row in db.exec(select(AuditLog)).all()]


# ---------------------------------------------------------------------------
# 加入
# ---------------------------------------------------------------------------


def test_add_enrolls_builds_jobs_and_keeps_the_class_active(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    item, nodes, student = world.item, world.nodes, world.student

    assert svc.add_students(db, item=item, users=[student], actor=TEACHER) == 1

    db.refresh(item)
    assert item.status == TeachingClassStatus.active
    jobs = late_jobs(db, item)
    assert {job.late_join_node_id for job in jobs} == {node.id for node in nodes}
    assert all(
        job.status == BatchProvisionJobStatus.approved and job.reviewer_id == TEACHER.id
        for job in jobs
    )
    assert all(
        [task.user_id for task in _tasks(db, job)] == [student.id] for job in jobs
    )
    # 對應列在建工作時就寫好，指向新工作的 task
    mappings = mappings_of(db, item, student)
    assert sorted(mapping.status for mapping in mappings) == ["pending", "pending"]
    job_ids = {job.id for job in jobs}
    assert {mapping.batch_task.job_id for mapping in mappings} == job_ids
    assert sorted(stubs.enqueued) == sorted(job_ids)
    assert stubs.extended == [[str(student.id)]]
    # 節點沒被換掉
    node_job_ids = [
        db.get(TeachingClassMachineNode, node.id).batch_job_id for node in nodes
    ]
    assert node_job_ids == world.main_job_ids
    assert audit_actions(db) == ["teaching_class_late_join"]
    assert late_join_user_ids(db, item.id) == {student.id}


def _distinct_reviewed_ats(monkeypatch: pytest.MonkeyPatch) -> None:
    """讓每次建工作都寫一個不同的審核時間，模擬各節點各取一次現在時間。"""
    real_create = bp_repo.create_job
    counter = itertools.count()

    def create_with_distinct_reviewed_at(
        *args: Any, **kwargs: Any
    ) -> BatchProvisionJob:
        job = real_create(*args, **kwargs)
        job.reviewed_at = datetime(2026, 9, 1, tzinfo=UTC) + timedelta(
            seconds=next(counter)
        )
        kwargs["session"].add(job)
        return job

    monkeypatch.setattr(bp_repo, "create_job", create_with_distinct_reviewed_at)


def test_add_gives_every_node_the_same_reviewed_at(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一次補加是同一個核准動作：各節點的工作共用同一個審核時間。"""
    _distinct_reviewed_ats(monkeypatch)

    svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    jobs = late_jobs(db, world.item)
    assert len(jobs) == len(world.nodes)
    assert all(job.reviewed_at is not None for job in jobs)
    assert len({job.reviewed_at for job in jobs}) == 1


def test_retry_gives_every_resubmitted_node_the_same_reviewed_at(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重試重新送出多台時，這次送出也共用同一個審核時間。"""
    joined = _late_joined(db, world, world.student, statuses=(FAILED, FAILED))
    old_job_ids = {job.id for job in late_jobs(db, world.item)}
    monkeypatch.setattr(
        class_provision_service, "recover_existing_task_resource", lambda **_k: False
    )
    _distinct_reviewed_ats(monkeypatch)

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    new = [job for job in late_jobs(db, world.item) if job.id not in old_job_ids]
    assert len(new) == len(world.nodes)
    assert all(job.reviewed_at is not None for job in new)
    assert len({job.reviewed_at for job in new}) == 1


def test_teacher_is_stopped_at_the_limit(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    _set_limit(db, 1)
    _late_joined(db, world, _user(db, "dan"))

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    assert enrollment_of(db, world.item, world.student) is None
    assert stubs.extended == []


def test_admin_is_not_limited(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    _set_limit(db, 0)

    added = svc.add_students(db, item=world.item, users=[world.student], actor=ADMIN)

    assert added == 1


def test_students_added_by_an_admin_count_toward_the_limit(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    _set_limit(db, 1)
    s2 = _user(db, "eve")
    db.commit()
    svc.add_students(db, item=world.item, users=[world.student], actor=ADMIN)

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[s2], actor=TEACHER)

    assert enrollment_of(db, world.item, s2) is None


def test_capacity_failure_leaves_no_enrollment_or_job(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_room(*_a: Any, **_k: Any) -> None:
        raise BadRequestError("no room")

    monkeypatch.setattr(class_capacity_service, "extend_for_late_join", no_room)

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    assert enrollment_of(db, world.item, world.student) is None
    assert late_jobs(db, world.item) == []
    assert audit_actions(db) == []


def test_a_failure_after_the_first_job_leaves_nothing(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_submit = class_provision_service.submit_node_job
    calls: list[uuid.UUID] = []

    def submit_then_fail(session: Session, **kwargs: Any) -> uuid.UUID:
        if calls:
            raise BadRequestError("template is updating")
        calls.append(real_submit(session, **kwargs))
        return calls[-1]

    monkeypatch.setattr(class_provision_service, "submit_node_job", submit_then_fail)

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    assert len(calls) == 1
    assert db.get(BatchProvisionJob, calls[0]) is None
    assert enrollment_of(db, world.item, world.student) is None
    assert db.exec(select(TeachingClassStudentMachine)).all() == []
    assert audit_actions(db) == [] and stubs.enqueued == []


def test_add_rejects_when_a_template_is_not_ready(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_ready(*_a: Any, **_k: Any) -> None:
        raise BadRequestError("template not ready")

    monkeypatch.setattr(
        class_provision_service, "require_node_templates_ready", not_ready
    )

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    assert enrollment_of(db, world.item, world.student) is None
    assert stubs.extended == []


def test_enqueue_failure_still_succeeds_and_leaves_jobs_approved(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken_queue(**_k: Any) -> None:
        raise RuntimeError("redis down")

    monkeypatch.setattr(batch_provision_service, "enqueue_approved_job", broken_queue)

    with caplog.at_level(logging.ERROR, logger=svc.logger.name):
        assert (
            svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)
            == 1
        )

    jobs = late_jobs(db, world.item)
    assert len(jobs) == len(world.nodes)
    assert all(job.status == BatchProvisionJobStatus.approved for job in jobs)
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == len(jobs)


def test_adding_an_enrolled_student_again_creates_nothing(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    again = svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)
    classmate = world.classmates[0]
    original = svc.add_students(db, item=world.item, users=[classmate], actor=TEACHER)

    assert (again, original) == (0, 0)
    assert len(late_jobs(db, world.item)) == len(world.nodes)


def test_duplicate_users_in_one_request_are_added_once(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    assert (
        svc.add_students(
            db, item=world.item, users=[world.student, world.student], actor=TEACHER
        )
        == 1
    )
    assert len(late_jobs(db, world.item)) == len(world.nodes)


@pytest.mark.parametrize(
    "status",
    [
        TeachingClassStatus.planning,
        TeachingClassStatus.pending_review,
        TeachingClassStatus.provisioning,
        TeachingClassStatus.partial_failed,
        TeachingClassStatus.archived,
    ],
)
def test_add_rejects_a_class_that_is_not_active(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    status: TeachingClassStatus,
) -> None:
    world.item.status = status
    db.add(world.item)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=ADMIN)

    assert enrollment_of(db, world.item, world.student) is None
    assert late_jobs(db, world.item) == [] and stubs.extended == []


# ---------------------------------------------------------------------------
# 工作結束收尾
# ---------------------------------------------------------------------------


@pytest.fixture()
def joined(db: Session, world: SimpleNamespace) -> SimpleNamespace:
    """補加的學生，兩台機器都建好了。"""
    return _late_joined(db, world, world.student)


def test_finish_job_truncates_a_long_error(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace, joined: SimpleNamespace
) -> None:
    stubs.topology_errors = [TOPOLOGY_ERROR] * 40

    svc.finish_job(db, job=joined.jobs[world.nodes[0].id])

    db.refresh(joined.enrollment)
    assert len(joined.enrollment.late_join_error) == 500


def test_finish_job_skips_an_archived_class(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace, joined: SimpleNamespace
) -> None:
    world.item.status = TeachingClassStatus.archived
    db.add(world.item)
    db.commit()

    assert svc.finish_job(db, job=joined.jobs[world.nodes[0].id]) == []
    assert stubs.topology_calls == []


def test_finish_job_by_id_sets_up_the_jobs_students(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace, joined: SimpleNamespace
) -> None:
    svc.finish_job_by_id(joined.jobs[world.nodes[0].id].id)

    assert stubs.topology_calls == [
        {"class_id": world.item.id, "enrollment_ids": {joined.enrollment.id}}
    ]


def test_finish_job_by_id_records_an_unexpected_exception(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    joined: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*_a: Any, **_k: Any) -> list[str]:
        raise RuntimeError("pve exploded")

    monkeypatch.setattr(class_network_service, "apply_class_topology", boom)

    with caplog.at_level(logging.ERROR, logger=svc.logger.name):
        svc.finish_job_by_id(joined.jobs[world.nodes[0].id].id)  # 不往外拋

    db.expire_all()
    enrollment = enrollment_of(db, world.item, world.student)
    assert enrollment.late_join_error == "network setup raised an unexpected error"
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert errors and errors[0].exc_info is not None


# ---------------------------------------------------------------------------
# 單人重試
# ---------------------------------------------------------------------------


FAILED = BatchProvisionTaskStatus.failed
COMPLETED = BatchProvisionTaskStatus.completed
RUNNING = BatchProvisionTaskStatus.running


# ---------------------------------------------------------------------------
# 網路設定還沒套完的補加學生（班級回應的 late_join_pending）
# ---------------------------------------------------------------------------


def _all_mappings(db: Session) -> list[TeachingClassStudentMachine]:
    return list(db.exec(select(TeachingClassStudentMachine)).all())


def _job_status(
    db: Session, job: BatchProvisionJob, status: BatchProvisionJobStatus
) -> None:
    job.status = status
    db.add(job)
    db.commit()


def test_a_regular_job_still_running_is_not_a_late_join_wait(
    db: Session, world: SimpleNamespace
) -> None:
    """班級原本的工作（不是補加的）還在跑，不算補加學生在等網路設定。"""
    classmate = world.enrollments[world.classmates[0].id]
    main_job = db.get(BatchProvisionJob, world.main_job_ids[0])
    db.add(
        TeachingClassStudentMachine(
            class_student_id=classmate.id,
            machine_node_id=world.nodes[0].id,
            batch_task_id=_task(db, main_job, world.classmates[0].id).id,
        )
    )
    _job_status(db, main_job, BatchProvisionJobStatus.running)

    assert svc.pending_enrollment_ids(db, _all_mappings(db)) == set()


def test_a_retry_waits_until_its_new_job_finishes(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
) -> None:
    """只重試失敗的那台：送出後先是在等，新工作結束（網路也套完）才不等。"""
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    assert svc.pending_enrollment_ids(db, _all_mappings(db)) == set()

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    assert svc.pending_enrollment_ids(db, _all_mappings(db)) == {joined.enrollment.id}
    (retry_job,) = [
        job for job in late_jobs(db, world.item) if job.id in stubs.enqueued
    ]
    _job_status(db, retry_job, BatchProvisionJobStatus.completed)
    assert svc.pending_enrollment_ids(db, _all_mappings(db)) == set()


@pytest.fixture()
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """真的送出補加工作，並記下替哪些節點送出。"""
    calls: list[uuid.UUID] = []
    real_submit = class_provision_service.submit_node_job

    def submit(session: Session, **kwargs: Any) -> uuid.UUID:
        calls.append(kwargs["node"].id)
        return real_submit(session, **kwargs)

    monkeypatch.setattr(class_provision_service, "submit_node_job", submit)
    return calls


def test_retry_rereads_a_mapping_without_a_task_after_the_lock(
    db: Session,
    engine: Engine,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    submitted: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """對應列在、但 batch_task_id 為空時不經認回、也不 commit。

    這條路徑沒有 _recover 的 commit 把舊對應列過期，持鎖後重讀若沿用
    session 裡第一次讀到的舊值（batch_task 仍為 None），會誤判還要送出。
    另一個請求在等鎖期間把對應列指到 pending 的 task，這邊重讀後應視為
    正在建、不再送出。
    """
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    class_id, node_a_id = world.item.id, world.nodes[0].id
    enrollment_id, student_id = joined.enrollment.id, world.student.id
    node_a_mapping = mapping_for(db, joined.enrollment, world.nodes[0])
    node_a_mapping.batch_task_id = None
    db.add(node_a_mapping)
    db.commit()
    theirs: list[uuid.UUID] = []

    def other_request_resubmits(_session: Session, _key: str) -> None:
        with Session(engine) as other:
            item = other.get(TeachingClass, class_id)
            job = _job(
                other,
                item,
                users=[student_id],
                task_status=BatchProvisionTaskStatus.pending,
                late_join_node_id=node_a_id,
            )
            job.status = BatchProvisionJobStatus.approved
            other.add(job)
            mapping = other.exec(
                select(TeachingClassStudentMachine).where(
                    TeachingClassStudentMachine.class_student_id == enrollment_id,
                    TeachingClassStudentMachine.machine_node_id == node_a_id,
                )
            ).one()
            mapping.batch_task_id = _task(other, job, student_id).id
            other.add(mapping)
            other.commit()
            theirs.append(job.id)

    monkeypatch.setattr(svc, "_xact_lock", other_request_resubmits)

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    assert submitted == []
    db.expire_all()
    mapping = mapping_for(db, joined.enrollment, world.nodes[0])
    assert mapping.batch_task.job_id == theirs[0]
    assert stubs.enqueued == []


def test_retry_takes_the_students_retry_lock_before_submitting(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    events: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        svc, "_xact_lock", lambda _session, key: events.append(("lock", key))
    )
    monkeypatch.setattr(
        class_provision_service,
        "recover_existing_task_resource",
        lambda **_k: events.append(("recover", None)) or False,
    )
    real_reread = svc._nodes_still_to_submit

    def reread(session: Session, **kwargs: Any) -> Any:
        events.append(("reread", None))
        return real_reread(session, **kwargs)

    monkeypatch.setattr(svc, "_nodes_still_to_submit", reread)
    real_submit = class_provision_service.submit_node_job

    def submit(session: Session, **kwargs: Any) -> uuid.UUID:
        events.append(("submit", kwargs["node"].id))
        return real_submit(session, **kwargs)

    monkeypatch.setattr(class_provision_service, "submit_node_job", submit)

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    assert events == [
        ("recover", None),
        ("lock", f"late-join-retry:{joined.enrollment.id}"),
        ("reread", None),
        ("submit", world.nodes[0].id),
    ]


def test_xact_lock_uses_a_hashed_transaction_lock_on_postgresql() -> None:
    executed: list[tuple[str, dict[str, str]]] = []
    session = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        execute=lambda statement, params: executed.append((str(statement), params)),
    )

    svc._xact_lock(session, "late-join-retry:abc")

    assert executed == [
        (
            "SELECT pg_advisory_xact_lock(hashtext(:key))",
            {"key": "late-join-retry:abc"},
        )
    ]


def test_retry_keeps_a_recovery_while_another_machine_is_still_building(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, RUNNING))
    recovered_job_id = joined.jobs[world.nodes[0].id].id

    def recover(*, session: Session, item: Any, node: Any, task: Any) -> bool:
        task.status = BatchProvisionTaskStatus.completed
        task.vmid = 299
        session.add(task)
        session.flush()
        return True

    monkeypatch.setattr(
        class_provision_service, "recover_existing_task_resource", recover
    )

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    db.expire_all()
    assert db.get(BatchProvisionJob, recovered_job_id).status == (
        BatchProvisionJobStatus.completed
    )
    # 還在建的那份工作結束時會替這位學生套網路設定
    assert stubs.topology_calls == [] and stubs.enqueued == []


def test_retry_reports_a_network_failure(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    joined = _late_joined(db, world, world.student, error="old error")
    stubs.topology_errors = [TOPOLOGY_ERROR]

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.refresh(joined.enrollment)
    assert joined.enrollment.late_join_error == TOPOLOGY_ERROR


def test_retry_has_nothing_to_do_when_everything_is_fine(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace, joined: SimpleNamespace
) -> None:
    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    assert stubs.topology_calls == [] and stubs.enqueued == []


def test_retry_rejects_a_student_who_was_not_late_joined(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    classmate = world.enrollments[world.classmates[0].id]

    with pytest.raises(BadRequestError):
        svc.retry_student(db, item=world.item, enrollment=classmate, actor=TEACHER)

    assert stubs.enqueued == [] and stubs.topology_calls == []


def test_retry_rejects_a_class_that_is_not_active(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    world.item.status = TeachingClassStatus.archived
    db.add(world.item)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    assert stubs.enqueued == []


# ---------------------------------------------------------------------------
# 重試／補加時帳號已不能登入
# ---------------------------------------------------------------------------


def test_add_rejects_a_student_whose_account_is_disabled(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    world.student.is_active = False
    db.add(world.student)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    assert enrollment_of(db, world.item, world.student) is None
    assert late_jobs(db, world.item) == []


@pytest.mark.parametrize(
    "registration_status", ["pending_review", "rejected", "pending_email"]
)
def test_retry_rejects_a_student_whose_registration_is_not_approved(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    registration_status: str,
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    student = db.get(User, world.student.id)
    student.registration_status = registration_status
    db.add(student)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    assert len(late_jobs(db, world.item)) == 2
    assert stubs.enqueued == [] and stubs.topology_calls == []


def test_retry_rejects_a_student_whose_account_was_disabled(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    student = db.get(User, world.student.id)
    student.is_active = False
    db.add(student)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    assert len(late_jobs(db, world.item)) == 2
    assert stubs.enqueued == [] and stubs.topology_calls == []


def test_retry_rejects_a_student_whose_account_was_deleted(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    student = db.get(User, world.student.id)
    student.deleted_at = datetime(2026, 9, 2, tzinfo=UTC)
    student.is_active = False
    db.add(student)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    assert len(late_jobs(db, world.item)) == 2
    assert stubs.enqueued == [] and stubs.topology_calls == []


def test_retry_rechecks_the_account_after_taking_the_lock(
    db: Session,
    engine: Engine,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次檢查通過、取鎖之前帳號被停用：持鎖後重查要擋下重新送出。"""
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    student_id = world.student.id

    def deactivate(_session: Session) -> None:
        with Session(engine) as other:
            user = other.get(User, student_id)
            user.is_active = False
            other.add(user)
            other.commit()

    monkeypatch.setattr(pending_capacity, "lock_allocation", deactivate)
    monkeypatch.setattr(
        class_provision_service,
        "recover_existing_task_resource",
        lambda **_k: False,
    )

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    assert len(late_jobs(db, world.item)) == 2
    assert stubs.enqueued == []


# ---------------------------------------------------------------------------
# 拓樸鎖與錯誤寫入不能被下游 commit／rollback 影響
# ---------------------------------------------------------------------------


def test_apply_topology_holds_its_lock_across_a_downstream_commit(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    joined: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """下游發布 commit 主 session 時，班級拓樸鎖還要持有到結果寫完才釋放。"""
    events: list[Any] = []
    sentinel = SimpleNamespace(name="lock-session")

    def acquire(_session: Session, _class_id: uuid.UUID) -> Any:
        events.append("acquire")
        return sentinel

    monkeypatch.setattr(svc, "_acquire_topology_lock", acquire)
    monkeypatch.setattr(
        svc,
        "_release_topology_lock",
        lambda lock_session: events.append(("release", lock_session is sentinel)),
    )

    def topology(
        session: Session, *, class_id: uuid.UUID, enrollment_ids: set[uuid.UUID]
    ) -> list[str]:
        events.append("apply")
        session.commit()  # 下游規則建立直接 commit 主 session
        return []

    monkeypatch.setattr(class_network_service, "apply_class_topology", topology)

    assert (
        svc._apply_topology(db, class_id=world.item.id, enrollments=[joined.enrollment])
        == []
    )
    assert events == ["acquire", "apply", ("release", True)]
    db.expire_all()
    assert db.get(TeachingClassStudent, joined.enrollment.id).late_join_error is None


def test_topology_lock_uses_a_separate_session_on_postgresql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[Any] = []

    class FakeLockSession:
        def __init__(self, bind: Any) -> None:
            self.bind = bind
            created.append(self)

        def rollback(self) -> None:
            self.rolled_back = True

        def close(self) -> None:
            self.closed = True

    locked: list[tuple[Any, str]] = []
    monkeypatch.setattr(svc, "Session", FakeLockSession)
    monkeypatch.setattr(
        svc, "_xact_lock", lambda session, key: locked.append((session, key))
    )
    class_id = uuid.uuid4()
    main = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    )

    lock_session = svc._acquire_topology_lock(main, class_id)

    assert lock_session is created[0]
    assert locked == [(lock_session, f"class-topology:{class_id}")]
    svc._release_topology_lock(lock_session)
    assert lock_session.rolled_back and lock_session.closed


def test_topology_lock_closes_session_when_acquiring_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[Any] = []

    class FakeLockSession:
        def __init__(self, bind: Any) -> None:
            self.bind = bind
            created.append(self)

        def close(self) -> None:
            self.closed = True

    def fail_lock(_session: Any, _key: str) -> None:
        raise RuntimeError("lock unavailable")

    monkeypatch.setattr(svc, "Session", FakeLockSession)
    monkeypatch.setattr(svc, "_xact_lock", fail_lock)
    main = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    )

    with pytest.raises(RuntimeError, match="lock unavailable"):
        svc._acquire_topology_lock(main, uuid.uuid4())

    assert len(created) == 1
    assert created[0].closed


def test_topology_lock_is_skipped_on_non_postgresql(
    db: Session, world: SimpleNamespace
) -> None:
    assert svc._acquire_topology_lock(db, world.item.id) is None
    svc._release_topology_lock(None)  # 不做事也不出錯


# ---------------------------------------------------------------------------
# 重試補回被刪掉的 IP 預留
# ---------------------------------------------------------------------------


def _ip_key(world: SimpleNamespace, node: TeachingClassMachineNode) -> str:
    """建機 worker 取用的鍵：工作的 ``ip_reservation_prefix``（班級:節點）接學生 id。"""
    return f"{world.item.id}:{node.node_key}:{world.student.id}"


def _ip_row(db: Session, key: str) -> IpAllocation | None:
    return db.exec(
        select(IpAllocation).where(IpAllocation.reservation_key == key)
    ).first()


def test_retry_restores_an_ip_reservation_that_cleanup_removed(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    submitted: list[uuid.UUID],
) -> None:
    """機器被刪掉（手動刪除或孤兒清理）時 IP 連同預留列一起被刪：重試要補回，
    否則建機 worker 拿不到預留的 IP，這台永遠重試失敗。"""
    node_a = world.nodes[0]
    joined = _late_joined(db, world, world.student)
    reclaimed = _task(db, joined.jobs[node_a.id], world.student.id)
    reclaimed.vmid = None
    db.add(reclaimed)
    db.commit()
    key = _ip_key(world, node_a)
    # 前提：這台顯示「已回收」，預留列已經不在
    assert mapping_for(db, joined.enrollment, node_a).status == "reclaimed"
    assert _ip_row(db, key) is None

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    assert submitted == [node_a.id]
    db.expire_all()
    row = _ip_row(db, key)
    assert row is not None
    assert (row.teaching_class_id, row.vmid, row.purpose) == (
        world.item.id,
        None,
        "class_reserved",
    )
    # 只補這一台；預留的計數與落點不動
    assert [r.reservation_key for r in db.exec(select(IpAllocation)).all()] == [key]
    assert stubs.extended == []


def test_retry_with_no_free_ip_submits_and_keeps_nothing(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    submitted: list[uuid.UUID],
) -> None:
    node_a = world.nodes[0]
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    failed_task_id = mapping_for(db, joined.enrollment, node_a).batch_task_id
    old_job_ids = {job.id for job in late_jobs(db, world.item)}
    # /30 只有兩個可用位址，兩個都已經配出去
    db.get(SubnetConfig, 1).cidr = "10.30.0.0/30"
    db.add(IpAllocation(ip_address="10.30.0.1", purpose="subnet_gateway"))
    db.add(IpAllocation(ip_address="10.30.0.2", purpose="gateway_vm"))
    db.commit()

    with pytest.raises(ConflictError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    assert submitted == []
    assert {job.id for job in late_jobs(db, world.item)} == old_job_ids
    assert mapping_for(db, joined.enrollment, node_a).batch_task_id == failed_task_id
    assert _ip_row(db, _ip_key(world, node_a)) is None
    assert stubs.enqueued == []


# ---------------------------------------------------------------------------
# 封存與補加／重試一前一後，不交錯
# ---------------------------------------------------------------------------


def _archived_by_another_request(engine: Engine, class_id: uuid.UUID) -> Any:
    """取代容量分配鎖：另一個請求在這邊第一次讀狀態之後、取鎖之前封存了班級。"""

    def archive(_session: Session) -> None:
        with Session(engine) as other:
            item = other.get(TeachingClass, class_id)
            item.status = TeachingClassStatus.archived
            other.add(item)
            other.commit()

    return archive


def test_add_rechecks_the_status_under_the_class_lock(
    db: Session,
    engine: Engine,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pending_capacity,
        "lock_allocation",
        _archived_by_another_request(engine, world.item.id),
    )

    with pytest.raises(BadRequestError):
        svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    db.expire_all()
    assert enrollment_of(db, world.item, world.student) is None
    assert late_jobs(db, world.item) == []
    assert stubs.extended == [] and stubs.enqueued == []
    assert audit_actions(db) == []


def test_retry_rechecks_the_status_under_the_class_lock(
    db: Session,
    engine: Engine,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    submitted: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    old_job_ids = {job.id for job in late_jobs(db, world.item)}
    monkeypatch.setattr(
        pending_capacity,
        "lock_allocation",
        _archived_by_another_request(engine, world.item.id),
    )

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    assert submitted == []
    assert {job.id for job in late_jobs(db, world.item)} == old_job_ids
    assert db.exec(select(IpAllocation)).all() == []
    assert stubs.enqueued == []


def _record_class_lock(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
    real = svc._lock_active_class

    def lock_class(session: Session, item: TeachingClass) -> None:
        events.append("class row")
        real(session, item)

    monkeypatch.setattr(svc, "_lock_active_class", lock_class)


def test_add_locks_the_class_row_after_the_allocation_lock(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        pending_capacity, "lock_allocation", lambda _s: events.append("allocation")
    )
    _record_class_lock(monkeypatch, events)
    monkeypatch.setattr(
        class_capacity_service,
        "extend_for_late_join",
        lambda _s, **_k: events.append("extend"),
    )

    svc.add_students(db, item=world.item, users=[world.student], actor=TEACHER)

    assert events == ["allocation", "class row", "extend"]


def test_retry_takes_its_locks_in_order_after_the_recoveries_commit(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """認回各自 commit 之後才取鎖：重試鎖 → 容量分配鎖 → 班級列，手上不帶列鎖。"""
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    events: list[str] = []
    real_commit = db.commit

    def commit() -> None:
        events.append("commit")
        real_commit()

    monkeypatch.setattr(db, "commit", commit)
    monkeypatch.setattr(
        class_provision_service,
        "recover_existing_task_resource",
        lambda **_k: events.append("recover") or False,
    )
    monkeypatch.setattr(svc, "_xact_lock", lambda _s, _key: events.append("retry"))
    monkeypatch.setattr(
        pending_capacity, "lock_allocation", lambda _s: events.append("allocation")
    )
    _record_class_lock(monkeypatch, events)
    real_reserve = ip_management_service.reserve_ips

    def reserve(session: Session, **kwargs: Any) -> dict[str, str]:
        events.append("reserve ips")
        return real_reserve(session, **kwargs)

    monkeypatch.setattr(ip_management_service, "reserve_ips", reserve)
    real_submit = class_provision_service.submit_node_job

    def submit(session: Session, **kwargs: Any) -> uuid.UUID:
        events.append("submit")
        return real_submit(session, **kwargs)

    monkeypatch.setattr(class_provision_service, "submit_node_job", submit)

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    assert events == [
        "recover",
        "commit",
        "retry",
        "allocation",
        "class row",
        "reserve ips",
        "submit",
        "commit",
    ]


# ---------------------------------------------------------------------------
# 認回後立刻重算工作
# ---------------------------------------------------------------------------


def _complete(session: Session, task: Any) -> None:
    """和真的 recover_existing_task_resource 一樣：task 記成完成並帶上 vmid。"""
    task.status = BatchProvisionTaskStatus.completed
    task.vmid = next(_vmids)
    task.error = None
    session.add(task)
    session.flush()


def test_a_recovery_keeps_its_recount_when_a_later_step_fails(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 認回後，B 查不到機器（孤兒清理會自己 commit），接著 B 送出失敗：
    A 的工作仍要是 completed，排程器才會替它開機。"""
    node_a, node_b = world.nodes
    joined = _late_joined(db, world, world.student, statuses=(FAILED, FAILED))
    job_a_id = joined.jobs[node_a.id].id

    def recover(*, session: Session, item: Any, node: Any, task: Any) -> bool:
        if node.id == node_a.id:
            _complete(session, task)
            return True
        session.commit()  # 孤兒清理在認回裡自己 commit
        return False

    def submit_fails(_session: Session, **_k: Any) -> uuid.UUID:
        raise BadRequestError("template is updating")

    monkeypatch.setattr(
        class_provision_service, "recover_existing_task_resource", recover
    )
    monkeypatch.setattr(class_provision_service, "submit_node_job", submit_fails)

    with pytest.raises(BadRequestError):
        svc.retry_student(
            db, item=world.item, enrollment=joined.enrollment, actor=TEACHER
        )

    db.expire_all()
    job_a = db.get(BatchProvisionJob, job_a_id)
    assert job_a.status == BatchProvisionJobStatus.completed
    assert (job_a.done, job_a.failed_count) == (1, 0)
    assert mapping_for(db, joined.enrollment, node_b).status == "failed"


def test_retry_locks_the_job_before_recovering_its_task(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bp_repo.lock_job`` 規定一律先鎖工作再動 task；重算緊接在認回之後。"""
    node_a = world.nodes[0]
    joined = _late_joined(db, world, world.student, statuses=(FAILED, COMPLETED))
    job_a_id = joined.jobs[node_a.id].id
    events: list[tuple[str, uuid.UUID]] = []
    real_lock, real_recount = bp_repo.lock_job, bp_repo.recount_job

    def lock_job(*, session: Session, job_id: uuid.UUID) -> Any:
        events.append(("lock job", job_id))
        return real_lock(session=session, job_id=job_id)

    def recount_job(*, session: Session, job_id: uuid.UUID) -> Any:
        events.append(("recount", job_id))
        return real_recount(session=session, job_id=job_id)

    def recover(*, session: Session, item: Any, node: Any, task: Any) -> bool:
        events.append(("recover", task.job_id))
        _complete(session, task)
        return True

    monkeypatch.setattr(bp_repo, "lock_job", lock_job)
    monkeypatch.setattr(bp_repo, "recount_job", recount_job)
    monkeypatch.setattr(
        class_provision_service, "recover_existing_task_resource", recover
    )

    svc.retry_student(db, item=world.item, enrollment=joined.enrollment, actor=TEACHER)

    assert events == [
        ("lock job", job_a_id),
        ("recover", job_a_id),
        ("recount", job_a_id),
    ]


# ---------------------------------------------------------------------------
# 全班重套拓樸排除補加學生
# ---------------------------------------------------------------------------


def _recompute_after_restart(db: Session, item: TeachingClass) -> None:
    """程序重啟後快取是空的，可上課的班級再被 recompute 時會重套全班拓樸。"""
    class_status_service._APPLIED_TOPOLOGY.pop(item.id, None)
    class_status_service.recompute(session=db, class_id=item.id)
    db.commit()


def test_reactivation_skips_late_joiners(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace, joined: SimpleNamespace
) -> None:
    _recompute_after_restart(db, world.item)

    others = {row.id for row in world.enrollments.values()}
    assert stubs.topology_calls == [
        {"class_id": world.item.id, "enrollment_ids": others}
    ]
    db.refresh(world.item)
    assert world.item.status == TeachingClassStatus.active


def test_a_late_joiners_topology_error_cannot_fail_the_class(
    db: Session,
    world: SimpleNamespace,
    stubs: SimpleNamespace,
    joined: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late_id = joined.enrollment.id

    def fails_for_the_late_joiner(
        _session: Session,
        *,
        class_id: uuid.UUID,
        enrollment_ids: set[uuid.UUID] | None = None,
    ) -> list[str]:
        if enrollment_ids is None or late_id in enrollment_ids:
            return [TOPOLOGY_ERROR]
        return []

    monkeypatch.setattr(
        class_network_service, "apply_class_topology", fails_for_the_late_joiner
    )

    _recompute_after_restart(db, world.item)

    db.refresh(world.item)
    assert world.item.status == TeachingClassStatus.active


# ---------------------------------------------------------------------------
# 退回準備中時忘掉補加的標記
# ---------------------------------------------------------------------------


def test_reverting_to_planning_forgets_late_joiners(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace
) -> None:
    joined = _late_joined(db, world, world.student, error=TOPOLOGY_ERROR)
    job_ids = {job.id for job in joined.jobs.values()}

    class_provision_service.revert_class_to_planning(db, world.item, world.nodes)
    db.commit()

    assert late_join_user_ids(db, world.item.id) == set()
    assert svc.summary(db, world.item.id)["used"] == 0
    db.refresh(joined.enrollment)
    assert joined.enrollment.late_join_error is None
    jobs = [db.get(BatchProvisionJob, job_id) for job_id in job_ids]
    assert all(job is not None and job.late_join_node_id is None for job in jobs)


def test_clear_late_join_markers_counts_the_jobs(
    db: Session, world: SimpleNamespace, stubs: SimpleNamespace, joined: SimpleNamespace
) -> None:
    from app.services.teaching import student_machine_mapping

    assert student_machine_mapping.clear_late_join_markers(db, world.item.id) == 2
    assert student_machine_mapping.clear_late_join_markers(db, world.item.id) == 0
