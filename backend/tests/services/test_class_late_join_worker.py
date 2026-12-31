"""補加學生的建機工作：由工作找節點、建立已核准的補加工作、worker 收尾分流。

補加工作是同一個班級另開的 BatchProvisionJob，以 ``late_join_node_id`` 指向它要建
的機器節點，不掛在節點的 ``batch_job_id`` 上，班級狀態的重算因此看不到它；worker
收尾時也不重算班級狀態，改交給補加服務替它的學生套網路設定。排程器依工作本身挑
要開機的機器，補加工作不必另外處理
時段（兩個排程器測試是防止日後退化用的）。
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import (
    ClassCapacityReservation,
    IpAllocation,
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
from app.services.network import ip_management_service
from app.services.scheduling import recurrence_scheduler
from app.services.teaching import (
    class_capacity_service,
    class_late_join_service,
    class_network_service,
    class_provision_service,
    student_machine_mapping,
)
from app.services.vm import batch_provision_service as bps
from tests.utils.class_schedule import add_slot

OWNER = uuid.uuid4()
TEACHER_ID = uuid.uuid4()
U1, U2, U3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
# 2026-09-08 是週二；台北時間 10:00，正在上週二 09:00–11:00 的課
NOW = datetime(2026, 9, 8, 2, 0, tzinfo=UTC)


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch) -> Engine:
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(bps, "engine", eng)
    return eng


@pytest.fixture()
def db(engine: Engine) -> Session:
    with Session(engine) as session:
        yield session


def _job(
    db: Session,
    item: TeachingClass,
    *,
    users: list[uuid.UUID],
    status: BatchProvisionJobStatus = BatchProvisionJobStatus.completed,
    late_join_node_id: uuid.UUID | None = None,
) -> BatchProvisionJob:
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        initiated_by=OWNER,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params={"cores": 1, "memory": 512},
        status=status,
        total=len(users),
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
        late_join_node_id=late_join_node_id,
    )
    db.add(job)
    db.flush()
    for index, user_id in enumerate(users, start=1):
        db.add(BatchProvisionTask(job_id=job.id, user_id=user_id, member_index=index))
    db.flush()
    return job


@pytest.fixture()
def world(db: Session) -> SimpleNamespace:
    """一個可以上課的班級、一個機器節點；主工作建 U1、U2，補加工作建 U3。"""
    item = TeachingClass(
        owner_id=OWNER,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=TeachingClassStatus.active,
    )
    db.add(item)
    db.flush()
    add_slot(db, item.id, weekday=1, start=time(9), end=time(11))
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian-12.tar.zst",
        name="web",
        role="web",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    db.add(node)
    db.flush()
    main_job = _job(db, item, users=[U1, U2])
    node.batch_job_id = main_job.id
    db.add(node)
    late_job = _job(db, item, users=[U3], late_join_node_id=node.id)
    orphan_job = _job(db, item, users=[U1])
    enrollments = {
        user_id: TeachingClassStudent(class_id=item.id, user_id=user_id)
        for user_id in (U1, U2, U3)
    }
    db.add_all(enrollments.values())
    db.commit()
    return SimpleNamespace(
        item=item,
        node=node,
        main_job=main_job,
        late_job=late_job,
        orphan_job=orphan_job,
        enrollments=enrollments,
    )


def _task(
    db: Session, job: BatchProvisionJob, user_id: uuid.UUID
) -> BatchProvisionTask:
    return db.exec(
        select(BatchProvisionTask).where(
            BatchProvisionTask.job_id == job.id,
            BatchProvisionTask.user_id == user_id,
        )
    ).one()


def _reserve(db: Session, item: TeachingClass, placements: dict[str, Any]) -> None:
    db.add(
        ClassCapacityReservation(
            class_id=item.id,
            course_version_id=uuid.uuid4(),
            student_count=3,
            machine_count=3,
            cpu_cores=3,
            memory_mb=1536,
            disk_gb=24,
            ip_count=3,
            network_count=1,
            status="consumed",
            student_placements=placements,
        )
    )
    db.commit()


def _late_joiners_machine(db: Session, world: SimpleNamespace) -> Resource:
    resource = Resource(
        vmid=201,
        user_id=U3,
        teaching_class_id=world.item.id,
        allocation_scope="teaching_class",
        batch_job_id=world.late_job.id,
        environment_type="Linux-web",
        created_at=NOW,
    )
    db.add(resource)
    db.commit()
    return resource


@pytest.fixture()
def refreshed(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """班級狀態被重算時記下班級 id（取代真的 recompute）。"""
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(bps, "_refresh_teaching_class_status", calls.append)
    return calls


@pytest.fixture()
def finished(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """補加工作收尾時記下工作 id（取代真的網路設定；它會自己開 DB 連線）。"""
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(class_late_join_service, "finish_job_by_id", calls.append)
    return calls


# ---------------------------------------------------------------------------
# 由工作找節點、誰是補加的學生
# ---------------------------------------------------------------------------


def test_machine_node_for_job_reads_both_directions(
    db: Session, world: SimpleNamespace
) -> None:
    find = student_machine_mapping.machine_node_for_job

    assert find(db, world.main_job).id == world.node.id
    assert find(db, world.late_job).id == world.node.id
    assert find(db, world.orphan_job) is None


def test_machine_node_for_job_falls_back_to_reservation_prefix_after_retry(
    db: Session, world: SimpleNamespace
) -> None:
    """重試把節點改指新工作後，舊工作靠 ip_reservation_prefix 仍找得到節點。

    否則晚到成功的舊工作寫不回對應列，班級頁會一直顯示這位學生失敗。
    """
    old_job = BatchProvisionJob(
        teaching_class_id=world.item.id,
        initiated_by=OWNER,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params={
            "cores": 1,
            "memory": 512,
            "ip_reservation_prefix": f"{world.item.id}:{world.node.node_key}",
        },
        status=BatchProvisionJobStatus.failed,
        total=2,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    new_job = BatchProvisionJob(
        teaching_class_id=world.item.id,
        initiated_by=OWNER,
        resource_type="lxc",
        hostname_prefix="cls-1-r1",
        template_params={"cores": 1, "memory": 512},
        status=BatchProvisionJobStatus.pending_review,
        total=2,
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    db.add_all([old_job, new_job])
    db.flush()
    world.node.batch_job_id = new_job.id  # _retry_node 的改指
    db.add(world.node)
    db.commit()

    assert student_machine_mapping.machine_node_for_job(db, old_job).id == world.node.id
    # 新工作由節點的 batch_job_id 直接對上；沒有前綴也沒人指的工作仍查不到
    assert student_machine_mapping.machine_node_for_job(db, new_job).id == world.node.id
    unlinked = BatchProvisionJob(
        teaching_class_id=world.item.id,
        initiated_by=OWNER,
        resource_type="lxc",
        hostname_prefix="cls-9",
        template_params={"cores": 1},
        status=BatchProvisionJobStatus.pending_review,
        total=1,
        created_at=datetime(2026, 9, 3, tzinfo=UTC),
    )
    db.add(unlinked)
    db.commit()
    assert student_machine_mapping.machine_node_for_job(db, unlinked) is None


def test_late_join_user_ids_lists_only_users_with_late_join_tasks(
    db: Session, world: SimpleNamespace
) -> None:
    assert student_machine_mapping.late_join_user_ids(db, world.item.id) == {U3}


def test_late_join_user_ids_ignores_another_classes_late_join_job(
    db: Session, world: SimpleNamespace
) -> None:
    """U1 是這個班原本的學生，在另一個班是補加的：只算進另一個班。"""
    other = TeachingClass(
        owner_id=OWNER,
        name="Network",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=TeachingClassStatus.active,
    )
    db.add(other)
    db.flush()
    other_node = TeachingClassMachineNode(
        class_id=other.id,
        node_key="router",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian-12.tar.zst",
        name="router",
        role="router",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    db.add(other_node)
    db.flush()
    _job(db, other, users=[U1], late_join_node_id=other_node.id)
    db.commit()

    assert student_machine_mapping.late_join_user_ids(db, world.item.id) == {U3}
    assert student_machine_mapping.late_join_user_ids(db, other.id) == {U1}


# ---------------------------------------------------------------------------
# 建立已核准的補加工作
# ---------------------------------------------------------------------------


def test_create_job_can_be_born_approved_without_committing(
    db: Session, world: SimpleNamespace
) -> None:
    job = bp_repo.create_job(
        session=db,
        teaching_class_id=world.item.id,
        initiated_by=OWNER,
        resource_type="lxc",
        hostname_prefix="cls-1-j0123abcd",
        template_params={"cores": 1, "memory": 512},
        member_user_ids=[U3],
        initial_status=BatchProvisionJobStatus.approved,
        reviewer_id=TEACHER_ID,
        late_join_node_id=world.node.id,
        commit=False,
    )
    job_id = job.id

    assert (job.status, job.reviewer_id, job.late_join_node_id) == (
        BatchProvisionJobStatus.approved,
        TEACHER_ID,
        world.node.id,
    )
    assert job.reviewed_at is not None
    assert [
        task.user_id for task in bp_repo.get_job_tasks(session=db, job_id=job_id)
    ] == [U3]

    db.rollback()

    assert db.get(BatchProvisionJob, job_id) is None


@pytest.fixture()
def ip_pool_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    # 班級的 IP 預留時就保留好了；可用 IP 是 0 也不該擋下班級的工作
    monkeypatch.setattr(
        ip_management_service, "ensure_subnet_configured", lambda _s: None
    )
    monkeypatch.setattr(
        ip_management_service, "get_ip_stats", lambda _s: {"available": 0}
    )


def test_submit_node_job_for_late_join(
    db: Session, world: SimpleNamespace, ip_pool_unchecked: None
) -> None:
    item, node = world.item, world.node

    job_id = class_provision_service.submit_node_job(
        session=db, item=item, node=node, member_user_ids=[U3], late_join_by=TEACHER_ID
    )
    job = db.get(BatchProvisionJob, job_id)

    assert job.status == BatchProvisionJobStatus.approved
    assert (job.reviewer_id, job.late_join_node_id) == (TEACHER_ID, node.id)
    assert job.reviewed_at is not None
    assert re.fullmatch(r".+-\d+-j[0-9a-f]{8}", job.hostname_prefix)

    regular = db.get(
        BatchProvisionJob,
        class_provision_service.submit_node_job(
            session=db, item=item, node=node, member_user_ids=[U3], retry=True
        ),
    )

    assert regular.status == BatchProvisionJobStatus.pending_review
    assert regular.late_join_node_id is None
    assert re.fullmatch(r".+-\d+-r[0-9a-f]{8}", regular.hostname_prefix)
    # 規格、到期日、IP 預留前綴與一般工作完全相同
    assert job.template_params == regular.template_params
    assert job.initiated_by == regular.initiated_by == item.owner_id
    # 不動節點：節點仍指向主工作
    assert db.get(TeachingClassMachineNode, node.id).batch_job_id == world.main_job.id


def test_submit_node_job_for_late_join_leaves_the_commit_to_the_caller(
    db: Session, world: SimpleNamespace, ip_pool_unchecked: None
) -> None:
    job_id = class_provision_service.submit_node_job(
        session=db,
        item=world.item,
        node=world.node,
        member_user_ids=[U3],
        late_join_by=TEACHER_ID,
    )

    db.rollback()

    assert db.get(BatchProvisionJob, job_id) is None


# ---------------------------------------------------------------------------
# 排程器（預期不用改就通過：它依工作本身挑，不經節點）
# ---------------------------------------------------------------------------


def test_scheduler_boots_a_completed_late_join_jobs_machines(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    late_job = world.late_job
    late_job.next_window_start = datetime(2026, 9, 8, 0, 50, tzinfo=UTC)
    late_job.next_window_end = datetime(2026, 9, 8, 3, 30, tzinfo=UTC)
    db.add(late_job)
    task = _task(db, late_job, U3)
    task.status = BatchProvisionTaskStatus.completed
    task.vmid = 201
    db.add(task)
    _late_joiners_machine(db, world)
    monkeypatch.setattr(
        recurrence_scheduler,
        "_resource_info",
        lambda *, vmid: {"status": "stopped", "node": "pve1", "type": "qemu"},
    )

    specs = recurrence_scheduler._batch_boot_specs(session=db, now=NOW)

    assert [spec.vmid for spec in specs] == [201]


def test_scheduler_gives_a_late_join_job_the_same_window_as_the_main_job(
    db: Session,
    world: SimpleNamespace,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        recurrence_scheduler, "Session", lambda _engine: Session(engine)
    )
    monkeypatch.setattr(
        recurrence_scheduler, "_process_expired_class_lifecycle", lambda *, now: None
    )
    monkeypatch.setattr(recurrence_scheduler, "_utc_now", lambda: NOW)

    recurrence_scheduler.process_recurrence_windows()

    db.expire_all()
    late = db.get(BatchProvisionJob, world.late_job.id)
    main = db.get(BatchProvisionJob, world.main_job.id)
    assert late.next_window_start is not None
    assert (late.next_window_start, late.next_window_end) == (
        main.next_window_start,
        main.next_window_end,
    )


# ---------------------------------------------------------------------------
# worker：學生對應、建機節點
# ---------------------------------------------------------------------------


def test_worker_writes_the_mapping_for_a_late_join_job(
    db: Session, world: SimpleNamespace
) -> None:
    task = _task(db, world.late_job, U3)

    bps._sync_class_machine_mapping(
        session=db, job_id=world.late_job.id, task_id=task.id, user_id=U3
    )

    mapping = db.exec(
        select(TeachingClassStudentMachine).where(
            TeachingClassStudentMachine.class_student_id == world.enrollments[U3].id,
            TeachingClassStudentMachine.machine_node_id == world.node.id,
        )
    ).first()
    assert mapping is not None
    assert mapping.batch_task_id == task.id


def test_reserved_node_for_student_returns_only_the_students_own_placement(
    db: Session, world: SimpleNamespace
) -> None:
    find = class_capacity_service.reserved_node_for_student
    node_id = world.node.id

    assert find(db, class_id=world.item.id, machine_node_id=node_id, user_id=U3) is None

    _reserve(db, world.item, {str(node_id): {str(U1): "pve1", str(U2): "pve1"}})

    assert (
        find(db, class_id=world.item.id, machine_node_id=node_id, user_id=U1) == "pve1"
    )
    # 同學都在 pve1 也不代替 U3 選
    assert find(db, class_id=world.item.id, machine_node_id=node_id, user_id=U3) is None


def test_late_join_target_node_is_the_students_own_placement(
    db: Session, world: SimpleNamespace
) -> None:
    _reserve(db, world.item, {str(world.node.id): {str(U1): "pve1", str(U3): "pve2"}})

    assert (
        bps._class_target_node(session=db, job_id=world.late_job.id, user_id=U3)
        == "pve2"
    )


def test_late_join_target_node_without_placement_raises(
    db: Session, world: SimpleNamespace
) -> None:
    _reserve(db, world.item, {str(world.node.id): {str(U1): "pve1", str(U2): "pve1"}})

    with pytest.raises(RuntimeError):
        bps._class_target_node(session=db, job_id=world.late_job.id, user_id=U3)


def test_late_join_target_node_lookup_error_is_not_swallowed(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> str:
        raise ValueError("bad reservation")

    monkeypatch.setattr(class_capacity_service, "reserved_node_for_student", boom)

    with pytest.raises(RuntimeError):
        bps._class_target_node(session=db, job_id=world.late_job.id, user_id=U3)


def test_regular_job_target_node_failure_is_logged_as_error_and_returns_none(
    db: Session,
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("no plan")

    monkeypatch.setattr(class_capacity_service, "target_node_for_machine", boom)

    with caplog.at_level(logging.ERROR, logger=bps.logger.name):
        assert (
            bps._class_target_node(session=db, job_id=world.main_job.id, user_id=U1)
            is None
        )

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [record.name for record in errors] == [bps.logger.name]
    assert errors[0].exc_info is not None


# ---------------------------------------------------------------------------
# worker 收尾：補加工作不重算班級狀態，只替它的學生套網路設定
# ---------------------------------------------------------------------------


def test_settling_a_late_join_job_does_not_recompute_the_class(
    world: SimpleNamespace, refreshed: list[uuid.UUID], finished: list[uuid.UUID]
) -> None:
    bps._settle_class_after_job(world.late_job.id, world.item.id)

    assert refreshed == []
    assert finished == [world.late_job.id]


def test_settling_a_regular_job_recomputes_the_class(
    world: SimpleNamespace, refreshed: list[uuid.UUID], finished: list[uuid.UUID]
) -> None:
    bps._settle_class_after_job(world.main_job.id, world.item.id)

    assert refreshed == [world.item.id]
    assert finished == []


def _set_status(
    db: Session, job: BatchProvisionJob, status: BatchProvisionJobStatus
) -> None:
    job.status = status
    db.add(job)
    db.commit()


@pytest.mark.parametrize(
    ("which", "recomputed"), [("late_job", False), ("main_job", True)]
)
def test_finishing_a_queue_settles_through_the_job_kind(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    which: str,
    recomputed: bool,
) -> None:
    job = getattr(world, which)
    _set_status(db, job, BatchProvisionJobStatus.approved)
    monkeypatch.setattr(bps, "_process_task", lambda **_k: None)

    bps._run_queue(job.id)

    assert refreshed == ([world.item.id] if recomputed else [])
    assert finished == ([] if recomputed else [job.id])


@pytest.mark.parametrize(
    ("which", "recomputed"), [("late_job", False), ("main_job", True)]
)
def test_reaping_a_stale_job_settles_through_the_job_kind(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
    which: str,
    recomputed: bool,
) -> None:
    job = getattr(world, which)
    _set_status(db, job, BatchProvisionJobStatus.running)

    assert bps.reap_stale_batch_jobs() == 1
    assert refreshed == ([world.item.id] if recomputed else [])
    assert finished == ([] if recomputed else [job.id])


# ---------------------------------------------------------------------------
# 補加工作先套網路設定、再標成結束：網路還沒套完之前名單不會顯示就緒
# ---------------------------------------------------------------------------


def _pending(session: Session) -> set[uuid.UUID]:
    return class_late_join_service.pending_enrollment_ids(
        session, list(session.exec(select(TeachingClassStudentMachine)).all())
    )


@pytest.fixture()
def network_setup(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """取代補加收尾的網路設定：記下套用當下工作的狀態與還在等的名單列。"""
    seen: list[dict[str, Any]] = []

    def finish(job_id: uuid.UUID) -> None:
        with Session(bps.engine) as session:
            job = session.get(BatchProvisionJob, job_id)
            seen.append({"status": job.status, "pending": _pending(session)})

    monkeypatch.setattr(class_late_join_service, "finish_job_by_id", finish)
    return seen


def _built_by_the_worker(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """worker 替 U3 建好機器（task 完成、帶 vmid）。"""
    _late_joiners_machine(db, world)

    def build(*, job_id: uuid.UUID, task_id: uuid.UUID) -> None:
        with Session(bps.engine) as session:
            task = session.get(BatchProvisionTask, task_id)
            task.status = BatchProvisionTaskStatus.completed
            task.vmid = 201
            task.finished_at = datetime.now(UTC)
            session.add(task)
            session.commit()

    monkeypatch.setattr(bps, "_process_task", build)


def test_a_late_join_job_sets_up_the_network_before_it_is_marked_finished(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    network_setup: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """機器建好、網路還沒套完的這段期間，名單仍是「在等」，前端不會停止輪詢。"""
    _set_status(db, world.late_job, BatchProvisionJobStatus.approved)
    _roster_row(db, world, U3, world.late_job)
    _built_by_the_worker(db, world, monkeypatch)

    bps._run_queue(world.late_job.id)

    late_joiner = world.enrollments[U3].id
    assert network_setup == [
        {"status": BatchProvisionJobStatus.running, "pending": {late_joiner}}
    ]
    db.expire_all()
    assert db.get(BatchProvisionJob, world.late_job.id).status == (
        BatchProvisionJobStatus.completed
    )
    assert _pending(db) == set()
    assert refreshed == []


def test_a_network_failure_still_finishes_the_job_and_records_the_error(
    db: Session,
    world: SimpleNamespace,
    engine: Engine,
    refreshed: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """網路設定失敗：工作照樣結束，錯誤寫在名單列，不會一直停在「在等」。"""
    monkeypatch.setattr(class_late_join_service, "engine", engine)
    monkeypatch.setattr(
        class_network_service,
        "apply_class_topology",
        lambda _s, **_k: ["201: firewall configuration failed"],
    )
    _set_status(db, world.late_job, BatchProvisionJobStatus.approved)
    _roster_row(db, world, U3, world.late_job)
    _built_by_the_worker(db, world, monkeypatch)

    bps._run_queue(world.late_job.id)

    db.expire_all()
    assert db.get(BatchProvisionJob, world.late_job.id).status == (
        BatchProvisionJobStatus.completed
    )
    assert db.get(TeachingClassStudent, world.enrollments[U3].id).late_join_error == (
        "201: firewall configuration failed"
    )
    assert _pending(db) == set()


def test_reaping_a_late_join_job_sets_up_the_network_before_closing_it(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    network_setup: list[dict[str, Any]],
) -> None:
    """worker 在建好機器之後、工作標成結束之前掛掉（也可能網路已經套過一次）：
    回收時先（再）套一次網路設定，之後才結案；名單在這之前都還在等。"""
    _stalled(db, world.late_job, idle=timedelta(minutes=31))
    task = _task(db, world.late_job, U3)
    task.status = BatchProvisionTaskStatus.completed
    task.vmid = 201
    task.finished_at = datetime.now(UTC) - timedelta(minutes=31)
    db.add(task)
    db.commit()
    _late_joiners_machine(db, world)
    _roster_row(db, world, U3, world.late_job)

    assert bps.reap_stale_batch_jobs() == 1

    assert network_setup == [
        {
            "status": BatchProvisionJobStatus.running,
            "pending": {world.enrollments[U3].id},
        }
    ]
    db.expire_all()
    assert db.get(BatchProvisionJob, world.late_job.id).status == (
        BatchProvisionJobStatus.completed
    )
    assert _pending(db) == set()
    assert refreshed == []


# ---------------------------------------------------------------------------
# 補加工作卡住 30 分鐘就回收（一般工作仍是兩小時）
# ---------------------------------------------------------------------------


def _stalled(
    db: Session,
    job: BatchProvisionJob,
    *,
    running: dict[uuid.UUID, timedelta] | None = None,
    idle: timedelta,
) -> None:
    """工作執行中、從 ``idle`` 之前起沒有動靜；``running`` 裡的 task 正在建，
    最後一次心跳在對應的時間之前，其餘的 task 還沒開始。"""
    now = datetime.now(UTC)
    job.status = BatchProvisionJobStatus.running
    job.reviewed_at = now - idle
    db.add(job)
    for user_id, ago in (running or {}).items():
        task = _task(db, job, user_id)
        task.status = BatchProvisionTaskStatus.running
        task.started_at = now - ago
        db.add(task)
    db.commit()


def _roster_row(
    db: Session, world: SimpleNamespace, user_id: uuid.UUID, job: BatchProvisionJob
) -> TeachingClassStudentMachine:
    row = TeachingClassStudentMachine(
        class_student_id=world.enrollments[user_id].id,
        machine_node_id=world.node.id,
        batch_task_id=_task(db, job, user_id).id,
    )
    db.add(row)
    db.commit()
    return row


def test_a_late_join_job_without_progress_for_30_minutes_is_reaped(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
) -> None:
    _stalled(
        db,
        world.late_job,
        running={U3: timedelta(minutes=31)},
        idle=timedelta(minutes=31),
    )
    row = _roster_row(db, world, U3, world.late_job)

    assert bps.reap_stale_batch_jobs() == 1

    db.expire_all()
    assert _task(db, world.late_job, U3).status == BatchProvisionTaskStatus.failed
    assert world.late_job.status == BatchProvisionJobStatus.failed
    # 名單列跟著 task 變成失敗：老師看到建立失敗與重試
    assert db.get(TeachingClassStudentMachine, row.id).status == "failed"
    # 經補加的收尾，不重算班級：班級維持可以上課
    assert finished == [world.late_job.id]
    assert refreshed == []
    assert db.get(TeachingClass, world.item.id).status == TeachingClassStatus.active


def test_a_late_join_job_with_a_recent_heartbeat_is_not_reaped(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
) -> None:
    # worker 還在等 clone：心跳 5 分鐘前刷新過 started_at
    _stalled(
        db,
        world.late_job,
        running={U3: timedelta(minutes=5)},
        idle=timedelta(minutes=31),
    )

    assert bps.reap_stale_batch_jobs() == 0

    db.expire_all()
    assert _task(db, world.late_job, U3).status == BatchProvisionTaskStatus.running
    assert world.late_job.status == BatchProvisionJobStatus.running
    assert finished == []


def test_a_regular_class_job_still_waits_two_hours(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
) -> None:
    _stalled(
        db,
        world.main_job,
        running={U1: timedelta(minutes=31)},
        idle=timedelta(minutes=31),
    )

    assert bps.reap_stale_batch_jobs() == 0

    db.expire_all()
    assert _task(db, world.main_job, U1).status == BatchProvisionTaskStatus.running
    assert _task(db, world.main_job, U2).status == BatchProvisionTaskStatus.pending
    assert world.main_job.status == BatchProvisionJobStatus.running
    assert refreshed == []


def test_a_late_join_job_whose_worker_died_before_claiming_is_reaped(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
) -> None:
    # worker 把工作轉成執行中之後、接手第一台之前就死了：task 全都還沒開始
    _stalled(db, world.late_job, idle=timedelta(minutes=31))

    assert bps.reap_stale_batch_jobs() == 1

    db.expire_all()
    assert _task(db, world.late_job, U3).status == BatchProvisionTaskStatus.failed
    assert world.late_job.status == BatchProvisionJobStatus.failed
    assert finished == [world.late_job.id]
    assert refreshed == []


@pytest.mark.parametrize(
    ("which", "user_id", "recomputed"),
    [("late_job", U3, False), ("main_job", U1, True)],
)
def test_a_late_success_settles_through_the_job_kind(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    which: str,
    user_id: uuid.UUID,
    recomputed: bool,
) -> None:
    job = getattr(world, which)
    _set_status(db, job, BatchProvisionJobStatus.running)
    task_id = _task(db, job, user_id).id
    monkeypatch.setattr(bps, "_class_target_node", lambda **_k: "pve1")
    monkeypatch.setattr(bps, "_provision_one", lambda **_k: 201)
    monkeypatch.setattr(
        bps.resource_repo,
        "assign_to_teaching_class",
        lambda **kw: SimpleNamespace(vmid=kw["vmid"]),
    )
    monkeypatch.setattr(bps, "_superseded_by_retry", lambda **_k: False)
    # worker 等 clone 的期間 task 被回收：這是晚到的成功
    monkeypatch.setattr(bps, "_record_task_success", lambda **_k: True)
    from app.services.resource import reset_service

    monkeypatch.setattr(reset_service, "ensure_init_snapshot", lambda _vmid: None)

    bps._process_task(job_id=job.id, task_id=task_id)

    assert refreshed == ([world.item.id] if recomputed else [])
    assert finished == ([] if recomputed else [job.id])


# ---------------------------------------------------------------------------
# 被重試取代的舊 task 晚一步失敗：對應留在重試那一台
# ---------------------------------------------------------------------------


@pytest.fixture()
def no_pve(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """建機之後的 PVE／班級掛載換成假的；回傳被收掉的 vmid。"""
    discarded: list[int] = []
    monkeypatch.setattr(bps, "_class_target_node", lambda **_k: "pve1")
    monkeypatch.setattr(
        bps.resource_repo,
        "assign_to_teaching_class",
        lambda **kw: SimpleNamespace(vmid=kw["vmid"]),
    )
    monkeypatch.setattr(
        bps, "_discard_provisioned_machine", lambda **kw: discarded.append(kw["vmid"])
    )
    return discarded


def _reap_and_retry(world: SimpleNamespace, task_id: uuid.UUID, row_id: uuid.UUID):
    """worker 等 clone 的期間：task 被回收標成失敗，老師按重試替 U3 另開一份補加
    工作，名單的對應改指到重試的 task。回傳重試的 task id。"""
    now = datetime.now(UTC)
    with Session(bps.engine) as session:
        task = session.get(BatchProvisionTask, task_id)
        task.status = BatchProvisionTaskStatus.failed
        task.error = "Batch worker stopped responding; task was reaped"
        task.finished_at = now
        session.add(task)
        retry = BatchProvisionJob(
            teaching_class_id=world.item.id,
            initiated_by=OWNER,
            resource_type="lxc",
            hostname_prefix="cls-1-j0123abcd",
            template_params={"cores": 1, "memory": 512},
            status=BatchProvisionJobStatus.approved,
            total=1,
            created_at=now + timedelta(seconds=1),
            late_join_node_id=world.node.id,
        )
        session.add(retry)
        session.flush()
        retry_task = BatchProvisionTask(job_id=retry.id, user_id=U3, member_index=1)
        session.add(retry_task)
        session.flush()
        mapping = session.get(TeachingClassStudentMachine, row_id)
        mapping.batch_task_id = retry_task.id
        session.add(mapping)
        session.commit()
        return retry_task.id


@pytest.mark.parametrize("ending", ["superseded", "clone_failed"])
def test_a_reaped_task_failing_late_keeps_the_mapping_on_the_retry(
    db: Session,
    world: SimpleNamespace,
    refreshed: list[uuid.UUID],
    finished: list[uuid.UUID],
    no_pve: list[int],
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    """建機逾時被回收、老師按了重試之後，舊 worker 才失敗結束。

    補加工作的節點永遠查得到（``late_join_node_id``），失敗分支若照樣寫對應，
    名單就會改指回舊的失敗 task：重試那台明明是好的卻顯示建立失敗，網路設定
    也會把它排除。
    """
    _set_status(db, world.late_job, BatchProvisionJobStatus.running)
    old_task_id = _task(db, world.late_job, U3).id
    row = _roster_row(db, world, U3, world.late_job)
    retry_task_ids: list[uuid.UUID] = []

    def provision_one(**_k: Any) -> int:
        retry_task_ids.append(_reap_and_retry(world, old_task_id, row.id))
        if ending == "clone_failed":
            raise RuntimeError("PVE clone failed")
        return 201

    monkeypatch.setattr(bps, "_provision_one", provision_one)

    bps._process_task(job_id=world.late_job.id, task_id=old_task_id)

    db.expire_all()
    # 舊 worker 確實走到失敗分支（被取代的那台建好了也會收掉）
    assert no_pve == ([201] if ending == "superseded" else [])
    assert _task(db, world.late_job, U3).status == BatchProvisionTaskStatus.failed
    mapping = db.get(TeachingClassStudentMachine, row.id)
    assert mapping.batch_task_id == retry_task_ids[0]
    assert mapping.status == "pending"


def test_a_regular_job_failure_still_records_the_failed_task(
    db: Session,
    world: SimpleNamespace,
    no_pve: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒有更新的工作時照舊：失敗的 task 寫進名單的對應，老師才看得到建立失敗。"""
    _set_status(db, world.main_job, BatchProvisionJobStatus.running)
    task_id = _task(db, world.main_job, U1).id

    def provision_one(**_k: Any) -> int:
        raise RuntimeError("PVE clone failed")

    monkeypatch.setattr(bps, "_provision_one", provision_one)

    bps._process_task(job_id=world.main_job.id, task_id=task_id)

    db.expire_all()
    mapping = db.exec(
        select(TeachingClassStudentMachine).where(
            TeachingClassStudentMachine.class_student_id == world.enrollments[U1].id
        )
    ).one()
    assert (mapping.batch_task_id, mapping.status) == (task_id, "failed")


# ---------------------------------------------------------------------------
# IP 預留：補加學生活著的機器不被當成過期
# ---------------------------------------------------------------------------


def _reserved_ip(world: SimpleNamespace, node_key: str) -> IpAllocation:
    return IpAllocation(
        ip_address="10.0.0.20",
        purpose="lxc",
        vmid=201,
        reservation_key=f"{world.item.id}:{node_key}:{U3}",
        teaching_class_id=world.item.id,
    )


def test_stale_ip_reclaim_keeps_a_late_joiners_live_machine(
    db: Session, world: SimpleNamespace
) -> None:
    _late_joiners_machine(db, world)
    reserved = _reserved_ip(world, world.node.node_key)
    db.add(reserved)
    db.commit()

    assert ip_management_service._reclaim_stale_class_reservation(db, reserved) is False
    assert reserved.vmid == 201


def test_stale_ip_reclaim_frees_another_nodes_reservation_held_by_a_late_join_machine(
    db: Session, world: SimpleNamespace
) -> None:
    _late_joiners_machine(db, world)
    reserved = _reserved_ip(world, "db")
    db.add(reserved)
    db.commit()

    assert ip_management_service._reclaim_stale_class_reservation(db, reserved) is True
    assert reserved.vmid is None
