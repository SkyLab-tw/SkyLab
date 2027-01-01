"""班級批次審核與「重設失敗班級」的狀態流轉（class_provision_service）。

審核退回、且一台機器都沒建出來時，要和「重設失敗班級」一樣退回 planning：
解除節點與 job 的關聯、放掉容量、解鎖。兩條路徑共用 revert_class_to_planning。
"""

import uuid
from datetime import date, time
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.api.routes import batch_provision as batch_provision_route
from app.exceptions import BadRequestError, ConflictError
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
)
from app.models.base import get_datetime_utc
from app.services.teaching import class_provision_service
from tests.utils.class_machines import add_student_machine


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassMachineNode.__table__,  # type: ignore[arg-type]
            TeachingClassStudent.__table__,  # type: ignore[arg-type]
            TeachingClassStudentMachine.__table__,  # type: ignore[arg-type]
            BatchProvisionJob.__table__,  # type: ignore[arg-type]
            BatchProvisionTask.__table__,  # type: ignore[arg-type]
            Resource.__table__,  # type: ignore[arg-type]
        ],
    )
    with Session(engine) as session:
        yield session


@pytest.fixture
def released(monkeypatch) -> list[uuid.UUID]:
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(
        class_provision_service.class_capacity_service,
        "release",
        lambda _session, *, class_id: calls.append(class_id) or 0,
    )
    return calls


def _class(db: Session, status: TeachingClassStatus) -> TeachingClass:
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 15),
        weekday=1,
        start_time=time(13, 10),
        end_time=time(16, 0),
        status=status,
        course_version_id=uuid.uuid4(),
        locked_at=get_datetime_utc(),
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _node(db: Session, item: TeachingClass, job_id: uuid.UUID | None, key: str = "web"):
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key=key,
        source_type="custom",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=1024,
        disk_gb=8,
        sort_order=0,
        batch_job_id=job_id,
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def _machine(db: Session, vmid: int, **fields) -> Resource:
    row = Resource(
        vmid=vmid,
        user_id=uuid.uuid4(),
        environment_type="teaching_class",
        created_at=get_datetime_utc(),
        **fields,
    )
    db.add(row)
    db.commit()
    return row


def _fake_jobs(monkeypatch, *, job_id: uuid.UUID, status, task_vmids):
    job = SimpleNamespace(id=job_id, status=status)
    tasks = [SimpleNamespace(vmid=vmid) for vmid in task_vmids]
    monkeypatch.setattr(
        class_provision_service.bp_repo,
        "get_job",
        lambda *, session, job_id: job if job_id == job.id else None,
    )
    monkeypatch.setattr(
        class_provision_service.bp_repo,
        "get_job_tasks",
        lambda *, session, job_id: tasks,
    )
    reviewed: list[dict] = []

    def fake_review(**kwargs):
        reviewed.append(kwargs)
        return [job]

    monkeypatch.setattr(
        class_provision_service.batch_provision_service,
        "review_batch_jobs",
        fake_review,
    )
    return job, reviewed


def test_reject_without_any_machine_reverts_class_to_planning(
    db: Session, monkeypatch, released
) -> None:
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    node = _node(db, item, job_id)
    job, reviewed = _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.pending_review,
        task_vmids=[None, None],
    )

    result = class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.rejected,
        review_comment="規格太大",
    )

    db.refresh(item)
    db.refresh(node)
    assert result == [job]
    assert reviewed[0]["job_ids"] == [job_id]
    assert reviewed[0]["decision"] == BatchProvisionJobStatus.rejected
    assert item.status == TeachingClassStatus.planning
    assert item.locked_at is None
    assert node.batch_job_id is None
    assert released == [item.id]


def test_review_with_stale_job_ids_conflicts_and_reviews_nothing(
    db: Session, monkeypatch, released
) -> None:
    """畫面上的 job 已被換掉：回 409，不審核任何一筆，班級狀態不變。"""
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    _node(db, item, job_id)
    _job, reviewed = _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.pending_review,
        task_vmids=[None],
    )

    with pytest.raises(ConflictError) as excinfo:
        class_provision_service.review_teaching_class(
            db,
            item=item,
            reviewer_id=uuid.uuid4(),
            decision=BatchProvisionJobStatus.approved,
            job_ids=[uuid.uuid4()],
        )

    assert excinfo.value.status_code == 409
    assert reviewed == []
    db.refresh(item)
    assert item.status == TeachingClassStatus.pending_review
    assert released == []


def test_review_with_matching_job_ids_reviews(
    db: Session, monkeypatch, released
) -> None:
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    _node(db, item, job_id)
    _job, reviewed = _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.pending_review,
        task_vmids=[None],
    )

    result = class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.approved,
        job_ids=[job_id],
    )

    assert result
    assert reviewed[0]["job_ids"] == [job_id]
    db.refresh(item)
    assert item.status == TeachingClassStatus.provisioning


def test_review_without_job_ids_keeps_legacy_behavior(
    db: Session, monkeypatch, released
) -> None:
    """沒帶 job_ids 時照舊審核當下待審的批次（既有呼叫端相容）。"""
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    _node(db, item, job_id)
    _job, reviewed = _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.pending_review,
        task_vmids=[None],
    )

    class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.approved,
    )

    assert reviewed[0]["job_ids"] == [job_id]


def test_review_does_not_overwrite_class_archived_during_review(
    db: Session, monkeypatch, released
) -> None:
    """審核的 commit 之後班級被封存：不要把 archived 改回 provisioning。"""
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    node = _node(db, item, job_id)
    job = SimpleNamespace(id=job_id, status=BatchProvisionJobStatus.pending_review)

    def archive_during_review(**_kwargs):
        with Session(db.get_bind()) as other:
            theirs = other.get(TeachingClass, item.id)
            theirs.status = TeachingClassStatus.archived
            other.add(theirs)
            other.commit()
        return [job]

    monkeypatch.setattr(
        class_provision_service.bp_repo,
        "get_job",
        lambda *, session, job_id: job if job_id == job.id else None,
    )
    monkeypatch.setattr(
        class_provision_service.batch_provision_service,
        "review_batch_jobs",
        archive_during_review,
    )

    result = class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.approved,
    )

    db.refresh(item)
    db.refresh(node)
    assert result == [job]
    assert item.status == TeachingClassStatus.archived
    assert node.batch_job_id == job_id
    assert released == []


def test_reject_after_some_machines_exist_marks_partial_failed(
    db: Session, released
) -> None:
    """一個節點已建好機器、另一個節點待審被退回：班級不能退回 planning。

    待審的工作還沒建機，task 上不可能有 vmid；已建好的機器只記在
    已完成節點的工作與資源列上，所以用真的 BatchProvisionJob 與 Resource
    驗證，而不是給待審工作的 task 安上不存在的 vmid。
    """
    item = _class(db, TeachingClassStatus.pending_review)
    built_job = _real_job(db, item, BatchProvisionJobStatus.completed)
    pending_job = _real_job(db, item, BatchProvisionJobStatus.pending_review)
    _node(db, item, built_job.id, key="web")
    pending_node = _node(db, item, pending_job.id, key="db")
    _machine(db, 4201, teaching_class_id=item.id)

    class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.rejected,
    )

    db.refresh(item)
    db.refresh(pending_node)
    db.refresh(pending_job)
    assert pending_job.status == BatchProvisionJobStatus.rejected
    assert item.status == TeachingClassStatus.partial_failed
    assert item.locked_at is not None
    assert pending_node.batch_job_id == pending_job.id
    assert released == []


def _retried_class(db: Session):
    """單一節點的班級重試之後：舊工作已結束，節點改指只含失敗學生的待審工作。"""
    item = _class(db, TeachingClassStatus.pending_review)
    jobs = [
        BatchProvisionJob(
            teaching_class_id=item.id,
            resource_type="lxc",
            hostname_prefix="cls-1",
            template_params={},
            status=status,
            total=1,
            created_at=get_datetime_utc(),
        )
        for status in (
            BatchProvisionJobStatus.completed,
            BatchProvisionJobStatus.pending_review,
        )
    ]
    db.add_all(jobs)
    db.commit()
    old_job, retry_job = jobs
    db.add(
        BatchProvisionTask(job_id=retry_job.id, user_id=uuid.uuid4(), member_index=1)
    )
    db.commit()
    node = _node(db, item, retry_job.id)
    return item, node, old_job, retry_job


def _reject(db: Session, item: TeachingClass) -> None:
    class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.rejected,
    )


def test_rejecting_a_retry_keeps_a_class_whose_machines_belong_to_the_old_job(
    db: Session, released
) -> None:
    """29 台記在舊工作上、只有 1 人的重試被退回：班級不能變回可編輯。"""
    item, node, _old_job, retry_job = _retried_class(db)
    _machine(db, 4301, teaching_class_id=item.id)

    _reject(db, item)

    db.refresh(item)
    db.refresh(node)
    db.refresh(retry_job)
    assert retry_job.status == BatchProvisionJobStatus.rejected
    assert item.status == TeachingClassStatus.partial_failed
    assert item.locked_at is not None
    assert node.batch_job_id == retry_job.id
    assert released == []


def test_rejecting_a_retry_counts_machines_in_the_recycle_bin(
    db: Session, released
) -> None:
    item, _node_row, _old_job, _retry_job = _retried_class(db)
    _machine(
        db,
        4302,
        teaching_class_id=item.id,
        trashed_at=get_datetime_utc(),
        trashed_by_id=uuid.uuid4(),
    )

    _reject(db, item)

    db.refresh(item)
    assert item.status == TeachingClassStatus.partial_failed
    assert released == []


def test_rejecting_a_retry_counts_machines_not_attached_to_the_class_yet(
    db: Session, released
) -> None:
    """worker 建好機器、還沒掛上班級就中斷：只有工作 id 對得回這個班級。"""
    item, _node_row, old_job, _retry_job = _retried_class(db)
    _machine(db, 4303, batch_job_id=old_job.id)

    _reject(db, item)

    db.refresh(item)
    assert item.status == TeachingClassStatus.partial_failed
    assert released == []


def test_rejecting_a_retry_reverts_when_only_other_classes_have_machines(
    db: Session, released
) -> None:
    item, node, _old_job, _retry_job = _retried_class(db)
    other = _class(db, TeachingClassStatus.active)
    _machine(db, 4304, teaching_class_id=other.id)

    _reject(db, item)

    db.refresh(item)
    db.refresh(node)
    assert item.status == TeachingClassStatus.planning
    assert item.locked_at is None
    assert node.batch_job_id is None
    assert released == [item.id]


def test_rejecting_while_another_node_is_still_building_does_not_unlock(
    db: Session, released
) -> None:
    """另一個節點的工作還在跑、還沒有任何機器：退回編輯會留下沒人管的機器。"""
    item, _node_row, old_job, _retry_job = _retried_class(db)
    old_job.status = BatchProvisionJobStatus.running
    db.add(old_job)
    db.commit()
    building = _node(db, item, old_job.id, key="db")

    _reject(db, item)

    db.refresh(item)
    db.refresh(building)
    assert item.status == TeachingClassStatus.partial_failed
    assert building.batch_job_id == old_job.id
    assert released == []


def _real_job(db: Session, item: TeachingClass, status) -> BatchProvisionJob:
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params={},
        status=status,
        total=1,
        created_at=get_datetime_utc(),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _real_task(db: Session, job: BatchProvisionJob, status) -> BatchProvisionTask:
    task = BatchProvisionTask(
        job_id=job.id, user_id=uuid.uuid4(), member_index=1, status=status
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def test_reset_refuses_while_a_task_is_still_running(db: Session, released) -> None:
    """第一位失敗、第二位還在 clone：重設不能解除關聯，舊工作仍要繼續建。"""
    item = _class(db, TeachingClassStatus.partial_failed)
    job = _real_job(db, item, BatchProvisionJobStatus.running)
    _real_task(db, job, BatchProvisionTaskStatus.failed)
    _real_task(db, job, BatchProvisionTaskStatus.running)
    node = _node(db, item, job.id)

    with pytest.raises(BadRequestError):
        class_provision_service.reset_failed_class(db, item=item)

    db.refresh(job)
    db.refresh(node)
    assert job.status == BatchProvisionJobStatus.running
    assert node.batch_job_id == job.id
    assert item.status == TeachingClassStatus.partial_failed
    assert released == []


@pytest.mark.parametrize(
    "job_status",
    [
        BatchProvisionJobStatus.pending_review,
        BatchProvisionJobStatus.approved,
        BatchProvisionJobStatus.running,
    ],
)
def test_reset_cancels_unfinished_jobs_and_pending_tasks(
    db: Session, released, job_status
) -> None:
    """沒有 task 在跑但工作還沒結束：退回 planning 時工作與 pending task 要一併取消。"""
    item = _class(db, TeachingClassStatus.partial_failed)
    job = _real_job(db, item, job_status)
    task = _real_task(db, job, BatchProvisionTaskStatus.pending)
    node = _node(db, item, job.id)

    class_provision_service.reset_failed_class(db, item=item)

    db.refresh(item)
    db.refresh(node)
    db.refresh(job)
    db.refresh(task)
    assert item.status == TeachingClassStatus.planning
    assert item.locked_at is None
    assert node.batch_job_id is None
    assert job.status == BatchProvisionJobStatus.cancelled
    assert job.finished_at is not None
    assert task.status == BatchProvisionTaskStatus.failed
    assert released == [item.id]


def test_approve_is_blocked_when_a_node_has_no_job(
    db: Session, monkeypatch, released
) -> None:
    """兩個節點只送出一份工作：核准會讓班級永遠停在建立中，只能退回。"""
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    _node(db, item, job_id)
    _node(db, item, None, key="db")
    _, reviewed = _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.pending_review,
        task_vmids=[None],
    )

    with pytest.raises(BadRequestError):
        class_provision_service.review_teaching_class(
            db,
            item=item,
            reviewer_id=uuid.uuid4(),
            decision=BatchProvisionJobStatus.approved,
        )

    db.refresh(item)
    assert reviewed == []
    assert item.status == TeachingClassStatus.pending_review
    assert released == []


def test_approve_moves_class_to_provisioning(
    db: Session, monkeypatch, released
) -> None:
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    _node(db, item, job_id)
    _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.pending_review,
        task_vmids=[None],
    )

    class_provision_service.review_teaching_class(
        db,
        item=item,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.approved,
    )

    db.refresh(item)
    assert item.status == TeachingClassStatus.provisioning
    assert released == []


def test_review_without_pending_jobs_is_rejected_before_any_change(
    db: Session, monkeypatch, released
) -> None:
    item = _class(db, TeachingClassStatus.pending_review)
    job_id = uuid.uuid4()
    _node(db, item, job_id)
    _, reviewed = _fake_jobs(
        monkeypatch,
        job_id=job_id,
        status=BatchProvisionJobStatus.approved,
        task_vmids=[None],
    )

    with pytest.raises(BadRequestError):
        class_provision_service.review_teaching_class(
            db,
            item=item,
            reviewer_id=uuid.uuid4(),
            decision=BatchProvisionJobStatus.rejected,
        )

    db.refresh(item)
    assert reviewed == []
    assert item.status == TeachingClassStatus.pending_review


def test_reset_failed_class_shares_the_planning_revert(db: Session, released) -> None:
    item = _class(db, TeachingClassStatus.partial_failed)
    node = _node(db, item, uuid.uuid4())
    enrollment = TeachingClassStudent(class_id=item.id, user_id=uuid.uuid4())
    db.add(enrollment)
    db.commit()
    add_student_machine(db, enrollment=enrollment, node=node, status="failed")
    db.commit()

    class_provision_service.reset_failed_class(db, item=item)

    db.refresh(item)
    db.refresh(node)
    assert item.status == TeachingClassStatus.planning
    assert item.locked_at is None
    assert node.batch_job_id is None
    assert released == [item.id]
    assert (
        db.exec(
            TeachingClassStudentMachine.__table__.select()  # type: ignore[attr-defined]
        ).all()
        == []
    )


def test_reset_failed_class_refuses_when_a_machine_was_built(
    db: Session, released
) -> None:
    item = _class(db, TeachingClassStatus.partial_failed)
    node = _node(db, item, uuid.uuid4())
    enrollment = TeachingClassStudent(class_id=item.id, user_id=uuid.uuid4())
    db.add(enrollment)
    db.commit()
    add_student_machine(
        db, enrollment=enrollment, node=node, vmid=4300, status="completed"
    )
    db.commit()

    with pytest.raises(BadRequestError):
        class_provision_service.reset_failed_class(db, item=item)

    assert released == []


def test_class_review_route_serialises_the_reviewed_jobs(monkeypatch) -> None:
    item = SimpleNamespace(id=uuid.uuid4())
    job = SimpleNamespace(id=uuid.uuid4())
    calls: dict = {}

    def fake_review(session, **kwargs):
        calls.update(kwargs)
        return [job]

    monkeypatch.setattr(
        batch_provision_route.class_provision_service,
        "review_teaching_class",
        fake_review,
    )
    serialized: list[list] = []

    def fake_to_public_many(_session, jobs):
        serialized.append(list(jobs))
        return [{"id": str(reviewed_job.id)} for reviewed_job in jobs]

    monkeypatch.setattr(
        batch_provision_route.batch_provision_service,
        "to_public_many",
        fake_to_public_many,
    )
    session = SimpleNamespace(get=lambda _model, _key: item)
    admin = SimpleNamespace(id=uuid.uuid4())

    result = batch_provision_route.review_teaching_class_jobs(
        item.id,
        batch_provision_route.BatchProvisionReviewRequest(decision="rejected"),
        session,  # type: ignore[arg-type]
        admin,  # type: ignore[arg-type]
    )

    assert result == [{"id": str(job.id)}]
    assert serialized == [[job]]
    assert calls["item"] is item
    assert calls["reviewer_id"] == admin.id
    assert calls["decision"] == BatchProvisionJobStatus.rejected
