"""Coverage tests for app.services.teaching.class_provision_service."""

import uuid
from datetime import date, time, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import authorizers
from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    CourseEnvironment,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    TeachingClassWeek,
    VMTemplate,
)
from app.models.base import get_datetime_utc
from app.services.teaching import class_provision_service as svc
from app.services.teaching import class_status_service
from tests.utils.class_schedule import any_slot_id


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassMachineNode.__table__,  # type: ignore[arg-type]
            TeachingClassStudent.__table__,  # type: ignore[arg-type]
            TeachingClassStudentMachine.__table__,  # type: ignore[arg-type]
            TeachingClassScheduleSlot.__table__,  # type: ignore[arg-type]
            TeachingClassWeek.__table__,  # type: ignore[arg-type]
            BatchProvisionJob.__table__,  # type: ignore[arg-type]
            BatchProvisionTask.__table__,  # type: ignore[arg-type]
            Resource.__table__,  # type: ignore[arg-type]
            CourseEnvironment.__table__,  # type: ignore[arg-type]
            CourseEnvironmentVersion.__table__,  # type: ignore[arg-type]
            CourseEnvironmentNode.__table__,  # type: ignore[arg-type]
            VMTemplate.__table__,  # type: ignore[arg-type]
        ],
    )
    with Session(engine) as s:
        yield s


@pytest.fixture
def capacity(monkeypatch):
    calls: dict[str, list] = {"reserve": [], "release": []}
    monkeypatch.setattr(
        svc.class_capacity_service,
        "reserve",
        lambda _s, **kw: calls["reserve"].append(kw),
    )
    monkeypatch.setattr(
        svc.class_capacity_service,
        "release",
        lambda _s, *, class_id: calls["release"].append(class_id) or 0,
    )
    return calls


@pytest.fixture
def submitted(monkeypatch):
    calls: list[dict] = []

    def fake_submit(**kwargs):
        calls.append(kwargs)
        return uuid.uuid4()

    monkeypatch.setattr(
        svc.batch_provision_service, "submit_batch_job_for_users", fake_submit
    )
    return calls


@pytest.fixture
def retry_reservations(monkeypatch):
    calls: list[dict] = []

    def fake_reserve_ips(session, *, teaching_class_id, reservation_keys):
        calls.append(
            {
                "teaching_class_id": teaching_class_id,
                "reservation_keys": list(reservation_keys),
            }
        )
        return {}

    monkeypatch.setattr(
        svc.ip_management_service, "reserve_ips", fake_reserve_ips
    )
    return calls


def _class(
    session: Session,
    status: TeachingClassStatus = TeachingClassStatus.planning,
    *,
    locked: bool = False,
    course_version_id: uuid.UUID | None = None,
) -> TeachingClass:
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Linux",
        code=f"CLS_{uuid.uuid4().hex[:6]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        weekday=2,
        start_time=time(13, 10),
        end_time=time(16, 0),
        status=status,
        course_version_id=course_version_id,
        locked_at=get_datetime_utc() if locked else None,
    )
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


def _node(
    session: Session,
    item: TeachingClass,
    *,
    job_id: uuid.UUID | None = None,
    sort_order: int = 0,
    source_type: str = "custom",
    source_template_id: uuid.UUID | None = None,
    resource_type: str = "lxc",
) -> TeachingClassMachineNode:
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key=f"n{sort_order}",
        source_type=source_type,
        source_template_id=source_template_id,
        name=f"node{sort_order}",
        role="server",
        resource_type=resource_type,
        cpu=1,
        memory_mb=1024,
        disk_gb=8,
        sort_order=sort_order,
        batch_job_id=job_id,
    )
    session.add(node)
    session.commit()
    session.refresh(node)
    return node


def _student(session: Session, item: TeachingClass, user_id=None, *, status="active"):
    row = TeachingClassStudent(
        class_id=item.id, user_id=user_id or uuid.uuid4(), status=status
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _job(session: Session, item: TeachingClass, *, status, total=0, created_at=None):
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="x",
        template_params={},
        status=status,
        total=total,
        created_at=created_at or get_datetime_utc(),
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _task(session: Session, job, user_id, *, status, started_at=None, index=0):
    task = BatchProvisionTask(
        job_id=job.id,
        user_id=user_id,
        member_index=index,
        status=status,
        started_at=started_at,
    )
    session.add(task)
    session.commit()
    session.refresh(task)
    return task


# ---------------------------------------------------------------- params


def test_node_source_params_variants():
    tpl = uuid.uuid4()
    node = TeachingClassMachineNode(
        class_id=uuid.uuid4(),
        node_key="a",
        source_type="template",
        source_template_id=tpl,
        name="a",
        role="r",
        resource_type="qemu",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    assert svc.node_source_params(node) == {"vm_template_id": str(tpl)}

    node.source_type = "custom"
    node.resource_type = "LXC"
    node.custom_image_ref = "local:vztmpl/debian.tar.zst"
    # 舊資料列存的特權設定不帶進建機參數：班級的容器一律非特權
    node.custom_unprivileged = False
    assert svc.node_source_params(node) == {
        "ostemplate": "local:vztmpl/debian.tar.zst",
        "storage": "local-lvm",
    }

    node.resource_type = "qemu"
    node.custom_image_ref = None
    node.custom_username = None
    assert svc.node_source_params(node) == {
        "template_id": 0,
        "storage": "local-lvm",
        "username": "student",
    }


# ------------------------------------------------- recover_existing_task


def _resource(session: Session, *, vmid: int, job_id, user_id):
    res = Resource(
        vmid=vmid,
        user_id=user_id,
        batch_job_id=job_id,
        environment_type="teaching_class",
        created_at=get_datetime_utc(),
    )
    session.add(res)
    session.commit()
    return res


def test_recover_returns_false_without_resource(session):
    item = _class(session)
    node = _node(session, item)
    job = _job(session, item, status=BatchProvisionJobStatus.failed)
    task = _task(session, job, uuid.uuid4(), status=BatchProvisionTaskStatus.failed)
    assert not svc.recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )


def test_recover_deletes_orphan_when_vm_gone(session, monkeypatch):
    item = _class(session)
    node = _node(session, item)
    job = _job(session, item, status=BatchProvisionJobStatus.failed)
    user = uuid.uuid4()
    task = _task(session, job, user, status=BatchProvisionTaskStatus.failed)
    _resource(session, vmid=501, job_id=job.id, user_id=user)

    def missing(vmid, *, strict=False):
        assert strict is True
        raise NotFoundError("gone")

    deleted: list[dict] = []
    monkeypatch.setattr(svc.proxmox_service, "find_resource", missing)
    monkeypatch.setattr(
        svc.resource_service,
        "delete_orphan_db_record",
        lambda **kw: deleted.append(kw),
    )
    assert not svc.recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )
    assert deleted == [{"session": session, "vmid": 501, "user_id": item.owner_id}]


def test_recover_raises_when_pve_check_fails(session, monkeypatch):
    item = _class(session)
    node = _node(session, item)
    job = _job(session, item, status=BatchProvisionJobStatus.failed)
    user = uuid.uuid4()
    task = _task(session, job, user, status=BatchProvisionTaskStatus.failed)
    _resource(session, vmid=502, job_id=job.id, user_id=user)

    def boom(vmid, *, strict=False):
        assert strict is True
        raise RuntimeError("pve down")

    monkeypatch.setattr(svc.proxmox_service, "find_resource", boom)
    with pytest.raises(BadRequestError):
        svc.recover_existing_task_resource(
            session=session, item=item, node=node, task=task
        )


def test_recover_does_not_delete_when_strict_lookup_is_unavailable(
    session, monkeypatch
):
    """嚴格查詢答不出來時不能把機器當成已刪除：不刪資料列，回可重試的錯誤。"""
    item = _class(session)
    node = _node(session, item)
    job = _job(session, item, status=BatchProvisionJobStatus.failed)
    user = uuid.uuid4()
    task = _task(session, job, user, status=BatchProvisionTaskStatus.failed)
    _resource(session, vmid=504, job_id=job.id, user_id=user)
    calls: list[tuple[int, bool]] = []

    def unavailable(vmid, *, strict):
        calls.append((vmid, strict))
        raise RuntimeError("connection down")

    deleted: list[dict] = []
    monkeypatch.setattr(svc.proxmox_service, "find_resource", unavailable)
    monkeypatch.setattr(
        svc.resource_service,
        "delete_orphan_db_record",
        lambda **kw: deleted.append(kw),
    )
    with pytest.raises(BadRequestError):
        svc.recover_existing_task_resource(
            session=session, item=item, node=node, task=task
        )
    assert calls == [(504, True)]
    assert deleted == []


def test_recover_requires_enrollment(session, monkeypatch):
    item = _class(session)
    node = _node(session, item)
    job = _job(session, item, status=BatchProvisionJobStatus.failed)
    user = uuid.uuid4()
    task = _task(session, job, user, status=BatchProvisionTaskStatus.failed)
    _resource(session, vmid=503, job_id=job.id, user_id=user)
    def found(vmid, *, strict=False):
        assert strict is True
        return {}

    monkeypatch.setattr(svc.proxmox_service, "find_resource", found)
    with pytest.raises(BadRequestError):
        svc.recover_existing_task_resource(
            session=session, item=item, node=node, task=task
        )


def test_recover_finds_resource_built_by_earlier_job_for_same_node(
    session, monkeypatch
):
    """重試後舊工作晚到成功：機器記在舊工作上，也要認得回來。

    只看目前這份工作 id 會認不回，之後的每一次重試又會撞同一個 IP
    預留而永遠失敗。較早的工作用 ``ip_reservation_prefix`` 反查節點。
    """
    item = _class(session)
    node = _node(session, item)
    user = uuid.uuid4()
    _student(session, item, user)
    old_job = _job(
        session,
        item,
        status=BatchProvisionJobStatus.completed,
        created_at=get_datetime_utc() - timedelta(minutes=40),
    )
    old_job.template_params = {
        "ip_reservation_prefix": f"{item.id}:{node.node_key}"
    }
    session.add(old_job)
    session.commit()
    _task(
        session, old_job, user, status=BatchProvisionTaskStatus.completed
    )
    _resource(session, vmid=505, job_id=old_job.id, user_id=user)
    new_job = _job(session, item, status=BatchProvisionJobStatus.failed)
    node.batch_job_id = new_job.id
    session.add(node)
    session.commit()
    task = _task(session, new_job, user, status=BatchProvisionTaskStatus.failed)

    monkeypatch.setattr(
        svc.proxmox_service, "find_resource", lambda vmid, *, strict=False: {}
    )

    assert svc.recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )
    session.refresh(task)
    assert task.status == BatchProvisionTaskStatus.completed
    assert task.vmid == 505
    mapping = session.exec(
        select(TeachingClassStudentMachine).where(
            TeachingClassStudentMachine.machine_node_id == node.id
        )
    ).first()
    assert mapping is not None
    assert mapping.batch_task_id == task.id


def test_recover_ignores_resource_built_by_earlier_job_for_other_node(
    session, monkeypatch
):
    """較早的工作建的是別個節點的機器，不能認回給這個節點。"""
    item = _class(session)
    node = _node(session, item, sort_order=0)
    other_node = _node(session, item, sort_order=1)
    user = uuid.uuid4()
    _student(session, item, user)
    old_job = _job(
        session,
        item,
        status=BatchProvisionJobStatus.completed,
        created_at=get_datetime_utc() - timedelta(minutes=40),
    )
    old_job.template_params = {
        "ip_reservation_prefix": f"{item.id}:{other_node.node_key}"
    }
    session.add(old_job)
    session.commit()
    _task(session, old_job, user, status=BatchProvisionTaskStatus.completed)
    _resource(session, vmid=506, job_id=old_job.id, user_id=user)
    new_job = _job(session, item, status=BatchProvisionJobStatus.failed)
    node.batch_job_id = new_job.id
    session.add(node)
    session.commit()
    task = _task(session, new_job, user, status=BatchProvisionTaskStatus.failed)

    monkeypatch.setattr(
        svc.proxmox_service, "find_resource", lambda vmid, *, strict=False: {}
    )

    assert not svc.recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )


# ------------------------------------------------------- retry_failed_class


def test_retry_rejects_other_statuses(session):
    item = _class(session, TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        svc.retry_failed_class(session, item=item)


def test_retry_resubmits_stale_and_terminal_tasks(
    session, monkeypatch, submitted, retry_reservations
):
    item = _class(session, TeachingClassStatus.partial_failed)
    _node(session, item, sort_order=0)  # no job -> skipped
    failed_job = _job(session, item, status=BatchProvisionJobStatus.failed, total=3)
    node = _node(session, item, job_id=failed_job.id, sort_order=1)
    done_user, pending_user, failed_user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    _task(session, failed_job, done_user, status=BatchProvisionTaskStatus.completed)
    pending = _task(
        session,
        failed_job,
        pending_user,
        status=BatchProvisionTaskStatus.pending,
        index=1,
    )
    _task(
        session,
        failed_job,
        failed_user,
        status=BatchProvisionTaskStatus.failed,
        index=2,
    )

    long_ago = get_datetime_utc() - timedelta(hours=4)
    running_job = _job(
        session,
        item,
        status=BatchProvisionJobStatus.running,
        total=2,
        created_at=long_ago,
    )
    node2 = _node(session, item, job_id=running_job.id, sort_order=2)
    stale_user = uuid.uuid4()
    stale = _task(
        session,
        running_job,
        stale_user,
        status=BatchProvisionTaskStatus.running,
        started_at=get_datetime_utc() - timedelta(hours=2),
    )
    _task(
        session,
        running_job,
        uuid.uuid4(),
        status=BatchProvisionTaskStatus.completed,
        index=1,
    )

    zero_job = _job(
        session,
        item,
        status=BatchProvisionJobStatus.running,
        total=1,
        created_at=long_ago,
    )
    _node(session, item, job_id=zero_job.id, sort_order=3)
    _task(
        session,
        zero_job,
        uuid.uuid4(),
        status=BatchProvisionTaskStatus.running,
        started_at=get_datetime_utc() - timedelta(hours=3),
    )

    monkeypatch.setattr(svc, "recover_existing_task_resource", lambda **kw: False)
    svc.retry_failed_class(session, item=item)

    assert item.status == TeachingClassStatus.pending_review
    session.refresh(pending)
    assert pending.status == BatchProvisionTaskStatus.failed
    assert pending.error == "Incomplete task superseded by class retry"
    session.refresh(stale)
    assert stale.error == "Stale provisioning task superseded by class retry"
    session.refresh(running_job)
    assert running_job.status == BatchProvisionJobStatus.completed
    session.refresh(zero_job)
    assert zero_job.status == BatchProvisionJobStatus.failed
    assert len(submitted) == 3
    assert set(submitted[0]["member_user_ids"]) == {pending_user, failed_user}
    assert submitted[1]["member_user_ids"] == [stale_user]
    # 送出前要先補回被孤兒清理刪掉的 IP 預留，鍵用班級與節點組成
    assert retry_reservations[0]["teaching_class_id"] == item.id
    assert set(retry_reservations[0]["reservation_keys"]) == {
        f"{item.id}:n1:{pending_user}",
        f"{item.id}:n1:{failed_user}",
    }
    assert retry_reservations[1]["reservation_keys"] == [f"{item.id}:n2:{stale_user}"]
    assert len(retry_reservations) == 3
    session.refresh(node)
    session.refresh(node2)
    assert node.batch_job_id != failed_job.id
    assert node2.batch_job_id != running_job.id


def test_retry_does_not_resubmit_when_ip_reservation_cannot_be_restored(
    session, monkeypatch, submitted
):
    """IP 預留補不回來時不送新工作，避免送出注定找不到預留的工作。"""
    item = _class(session, TeachingClassStatus.partial_failed)
    job = _job(session, item, status=BatchProvisionJobStatus.failed, total=1)
    node = _node(session, item, job_id=job.id)
    _task(session, job, uuid.uuid4(), status=BatchProvisionTaskStatus.failed)
    monkeypatch.setattr(svc, "recover_existing_task_resource", lambda **kw: False)

    def no_ips(_session, **_kwargs):
        raise ConflictError("no ips")

    monkeypatch.setattr(svc.ip_management_service, "reserve_ips", no_ips)
    with pytest.raises(ConflictError):
        svc.retry_failed_class(session, item=item)
    assert submitted == []
    session.refresh(node)
    assert node.batch_job_id == job.id


def test_retry_recovered_tasks_activate_class(session, monkeypatch):
    item = _class(session, TeachingClassStatus.provisioning)
    job = _job(
        session,
        item,
        status=BatchProvisionJobStatus.running,
        total=1,
        created_at=get_datetime_utc() - timedelta(hours=1),
    )
    _node(session, item, job_id=job.id)
    task =_task(session, job, uuid.uuid4(), status=BatchProvisionTaskStatus.failed)

    def recover(**kw):
        kw["task"].status = BatchProvisionTaskStatus.completed
        return True

    monkeypatch.setattr(svc, "recover_existing_task_resource", recover)
    monkeypatch.setattr(class_status_service, "jobs_all_ready", lambda n, j: True)
    activated: list = []
    monkeypatch.setattr(
        class_status_service,
        "activate_class",
        lambda s, i, jobs: activated.append(jobs) or [],
    )
    svc.retry_failed_class(session, item=item)
    session.refresh(job)
    assert job.status == BatchProvisionJobStatus.completed
    assert task.status == BatchProvisionTaskStatus.completed
    assert [j.id for j in activated[0]] == [job.id]


def test_retry_recovered_topology_failure_raises(session, monkeypatch):
    item = _class(session, TeachingClassStatus.partial_failed)
    job = _job(session, item, status=BatchProvisionJobStatus.completed, total=1)
    _node(session, item, job_id=job.id)
    _task(session, job, uuid.uuid4(), status=BatchProvisionTaskStatus.completed)
    monkeypatch.setattr(class_status_service, "jobs_all_ready", lambda n, j: True)
    monkeypatch.setattr(
        class_status_service, "activate_class", lambda s, i, jobs: ["edge a-b"]
    )
    with pytest.raises(BadRequestError):
        svc.retry_failed_class(session, item=item)


def test_retry_partial_not_ready_goes_provisioning(session, monkeypatch):
    item = _class(session, TeachingClassStatus.partial_failed)
    job = _job(session, item, status=BatchProvisionJobStatus.completed, total=1)
    _node(session, item, job_id=job.id)
    _task(session, job, uuid.uuid4(), status=BatchProvisionTaskStatus.completed)
    monkeypatch.setattr(class_status_service, "jobs_all_ready", lambda n, j: False)
    svc.retry_failed_class(session, item=item)
    assert item.status == TeachingClassStatus.provisioning


def test_retry_clears_stale_reclaimed_flag(session, monkeypatch):
    """重試建機成功後殘留的回收旗標要清掉，否則之後封存回收失敗不會重試。"""
    item = _class(session, TeachingClassStatus.partial_failed)
    item.resources_reclaimed_at = get_datetime_utc()
    session.add(item)
    session.commit()
    job = _job(session, item, status=BatchProvisionJobStatus.completed, total=1)
    _node(session, item, job_id=job.id)
    _task(session, job, uuid.uuid4(), status=BatchProvisionTaskStatus.completed)
    monkeypatch.setattr(class_status_service, "jobs_all_ready", lambda n, j: False)
    svc.retry_failed_class(session, item=item)
    session.refresh(item)
    assert item.status == TeachingClassStatus.provisioning
    assert item.resources_reclaimed_at is None


def test_recover_clears_stale_reclaimed_flag(session, monkeypatch):
    """認回一台既有機器時，殘留的回收旗標要清掉。"""
    item = _class(session)
    item.resources_reclaimed_at = get_datetime_utc()
    session.add(item)
    session.commit()
    node = _node(session, item)
    user = uuid.uuid4()
    _student(session, item, user)
    job = _job(session, item, status=BatchProvisionJobStatus.failed)
    task = _task(session, job, user, status=BatchProvisionTaskStatus.failed)
    _resource(session, vmid=507, job_id=job.id, user_id=user)
    monkeypatch.setattr(
        svc.proxmox_service, "find_resource", lambda vmid, *, strict=False: {}
    )

    assert svc.recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )
    session.commit()
    session.refresh(item)
    assert item.resources_reclaimed_at is None


def test_retry_provisioning_without_work_raises(session):
    item = _class(session, TeachingClassStatus.provisioning)
    with pytest.raises(BadRequestError):
        svc.retry_failed_class(session, item=item)


# ----------------------------------------------------------- select_course


def _environment(session, *, usage_scope="course"):
    env = CourseEnvironment(
        owner_id=uuid.uuid4(),
        name="env",
        usage_scope=usage_scope,
        created_at=get_datetime_utc(),
        updated_at=get_datetime_utc(),
    )
    session.add(env)
    session.commit()
    session.refresh(env)
    return env


def _version(session, env_id, *, status=CourseEnvironmentVersionStatus.published):
    version = CourseEnvironmentVersion(
        environment_id=env_id,
        version=1,
        status=status,
        created_at=get_datetime_utc(),
    )
    session.add(version)
    session.commit()
    session.refresh(version)
    return version


@pytest.fixture
def allow_teaching(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        authorizers,
        "require_teaching_access",
        lambda user, owner_id: calls.append(owner_id),
    )
    return calls


def _published_version_with_machine(session):
    env = _environment(session)
    version = _version(session, env.id)
    session.add(
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="web",
            source_type="custom",
            custom_image_ref="img",
            name="web",
            role="server",
            resource_type="lxc",
            cpu=1,
            memory_mb=1024,
            disk_gb=8,
            sort_order=0,
        )
    )
    session.commit()
    return version


def _assert_select_course_rejected_as_locked(
    session, *, item, version, original, allow_teaching
):
    with pytest.raises(BadRequestError) as exc_info:
        svc.select_course(
            session, item=item, course_version_id=version.id, current_user=None
        )
    assert exc_info.value.message == t("teachingClasses.courseLockedCannotChange")
    assert allow_teaching == []
    nodes = session.exec(
        select(TeachingClassMachineNode).where(
            TeachingClassMachineNode.class_id == item.id
        )
    ).all()
    assert [(node.id, node.batch_job_id) for node in nodes] == [
        (original.id, original.batch_job_id)
    ]
    session.refresh(item)
    assert item.course_version_id is None


def test_select_course_rejects_locked_class(session, allow_teaching):
    item = _class(session, locked=True)
    original = _node(session, item, job_id=uuid.uuid4())
    version = _published_version_with_machine(session)
    _assert_select_course_rejected_as_locked(
        session,
        item=item,
        version=version,
        original=original,
        allow_teaching=allow_teaching,
    )


def test_select_course_rejects_non_planning_class(session, allow_teaching):
    item = _class(session, TeachingClassStatus.active)
    original = _node(session, item, job_id=uuid.uuid4())
    version = _published_version_with_machine(session)
    _assert_select_course_rejected_as_locked(
        session,
        item=item,
        version=version,
        original=original,
        allow_teaching=allow_teaching,
    )


def test_select_course_requires_published_version(session):
    item = _class(session)
    env = _environment(session)
    draft = _version(session, env.id, status=CourseEnvironmentVersionStatus.draft)
    for version_id in (uuid.uuid4(), draft.id):
        with pytest.raises(BadRequestError):
            svc.select_course(
                session, item=item, course_version_id=version_id, current_user=None
            )


def test_select_course_requires_environment(session):
    item = _class(session)
    version = _version(session, uuid.uuid4())
    with pytest.raises(NotFoundError):
        svc.select_course(
            session, item=item, course_version_id=version.id, current_user=None
        )


def test_select_course_rejects_practice_only_environment(session):
    item = _class(session)
    env = _environment(session, usage_scope="quick_practice")
    version = _version(session, env.id)
    with pytest.raises(BadRequestError):
        svc.select_course(
            session, item=item, course_version_id=version.id, current_user=None
        )


def test_select_course_requires_machines(session, allow_teaching):
    item = _class(session)
    env = _environment(session)
    version = _version(session, env.id)
    with pytest.raises(BadRequestError):
        svc.select_course(
            session, item=item, course_version_id=version.id, current_user=None
        )
    assert allow_teaching == [env.owner_id]


def test_select_course_rebuilds_nodes_and_weeks(session, allow_teaching, monkeypatch):
    item = _class(session)
    _node(session, item, sort_order=5)
    env = _environment(session, usage_scope="both")
    version = _version(session, env.id)
    session.add(
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="web",
            source_type="custom",
            custom_image_ref="img",
            name="web",
            role="server",
            resource_type="lxc",
            cpu=2,
            memory_mb=2048,
            disk_gb=10,
            sort_order=0,
        )
    )
    keep = TeachingClassWeek(
        class_id=item.id,
        slot_id=any_slot_id(session, item.id),
        week_number=1,
        session_date=date(2026, 9, 2),
        target_node_key="web",
    )
    drop = TeachingClassWeek(
        class_id=item.id,
        slot_id=any_slot_id(session, item.id),
        week_number=2,
        session_date=date(2026, 9, 9),
        target_node_key="db",
    )
    session.add(keep)
    session.add(drop)
    session.commit()
    monkeypatch.setattr(
        svc.provisioning_service, "clone_source_disk_gb", lambda s, node: 20
    )
    svc.select_course(
        session, item=item, course_version_id=version.id, current_user=None
    )
    nodes = session.exec(
        select(TeachingClassMachineNode).where(
            TeachingClassMachineNode.class_id == item.id
        )
    ).all()
    assert [(n.node_key, n.disk_gb) for n in nodes] == [("web", 20)]
    session.refresh(keep)
    session.refresh(drop)
    assert keep.target_node_key == "web"
    assert drop.target_node_key is None
    assert item.course_version_id == version.id


# ----------------------------------------------------------- provision_class


def test_provision_class_guards(session):
    item = _class(session)
    node = _node(session, item)
    student = _student(session, item)
    with pytest.raises(BadRequestError):
        svc.provision_class(session, item=item, nodes=[], students=[student])
    locked = _class(session, locked=True, course_version_id=uuid.uuid4())
    with pytest.raises(BadRequestError):
        svc.provision_class(session, item=locked, nodes=[node], students=[student])
    with pytest.raises(BadRequestError):
        svc.provision_class(session, item=item, nodes=[node], students=[student])


def test_provision_class_submits_missing_jobs(session, capacity, submitted):
    item = _class(session, course_version_id=uuid.uuid4())
    existing = uuid.uuid4()
    done = _node(session, item, sort_order=0, job_id=existing)
    todo = _node(session, item, sort_order=1)
    student = _student(session, item)
    svc.provision_class(session, item=item, nodes=[done, todo], students=[student])
    assert item.status == TeachingClassStatus.pending_review
    assert item.locked_at is not None
    assert done.batch_job_id == existing
    assert todo.batch_job_id is not None
    assert len(submitted) == 1
    assert capacity["reserve"][0]["class_id"] == item.id


def test_provision_class_needs_a_student_besides_the_instructor(
    session, capacity, submitted
):
    """老師那一列是建班時預設加的，不能拿它當成「名單已完成」。"""
    item = _class(session, course_version_id=uuid.uuid4())
    node = _node(session, item)
    instructor = _student(
        session, item, item.owner_id, status=INSTRUCTOR_ENROLLMENT_STATUS
    )

    with pytest.raises(BadRequestError):
        svc.provision_class(session, item=item, nodes=[node], students=[instructor])

    assert item.status == TeachingClassStatus.planning
    assert item.locked_at is None
    assert capacity["reserve"] == []
    assert submitted == []


def test_provision_class_builds_the_instructor_set_with_the_students(
    session, capacity, submitted
):
    item = _class(session, course_version_id=uuid.uuid4())
    node = _node(session, item)
    student = _student(session, item)
    instructor = _student(
        session, item, item.owner_id, status=INSTRUCTOR_ENROLLMENT_STATUS
    )

    svc.provision_class(
        session, item=item, nodes=[node], students=[student, instructor]
    )

    assert item.status == TeachingClassStatus.pending_review
    assert capacity["reserve"][0]["students"] == [student, instructor]
    assert submitted[0]["member_user_ids"] == [student.user_id, item.owner_id]


@pytest.mark.parametrize("meanwhile", ["submitted", "archived"])
def test_provision_class_looks_at_the_class_again_once_it_holds_the_lock(
    session, monkeypatch, submitted, meanwhile
):
    """等班級列鎖的期間，同一班被另一個請求送出了，或被老師封存了。

    送出前的檢查看的是等鎖之前讀到的狀態。拿到鎖之後不再看一次的話，同一班會送出
    兩批建機工作，或已封存的班級被改回待審核。另一個請求用自己的 session（同一個
    SQLite 連線）commit。
    """
    item = _class(session, course_version_id=uuid.uuid4())
    node = _node(session, item)
    student = _student(session, item)
    class_id = item.id
    their_lock = get_datetime_utc() - timedelta(seconds=5)

    def reserve_after_the_other_request(_session, *, class_id, **_kw):
        # reserve() 回來時班級那一列已經鎖住，在那之前提交的交易都看得到
        with Session(session.get_bind()) as other:
            theirs = other.get(TeachingClass, class_id)
            if meanwhile == "submitted":
                theirs.locked_at = their_lock
            else:
                theirs.status = TeachingClassStatus.archived
            other.add(theirs)
            other.commit()

    monkeypatch.setattr(
        svc.class_capacity_service, "reserve", reserve_after_the_other_request
    )

    with pytest.raises(BadRequestError):
        svc.provision_class(session, item=item, nodes=[node], students=[student])

    assert submitted == []
    session.expire_all()
    stored = session.get(TeachingClass, class_id)
    if meanwhile == "submitted":
        # 對方寫下的鎖定時間沒有被蓋掉
        assert stored.status == TeachingClassStatus.planning
        assert stored.locked_at.replace(tzinfo=None) == their_lock.replace(tzinfo=None)
    else:
        assert (stored.status, stored.locked_at) == (TeachingClassStatus.archived, None)
    assert session.get(TeachingClassMachineNode, node.id).batch_job_id is None


def test_provision_class_uses_the_roster_read_after_the_lock(
    session, capacity, submitted
):
    """呼叫端傳進來的名單是等鎖前的快照：鎖後重讀到的新學生也要一起預留與送出。"""
    item = _class(session, course_version_id=uuid.uuid4())
    node = _node(session, item)
    student = _student(session, item)
    # 鎖之前就已加入、但呼叫端快照裡沒有的學生
    late = _student(session, item)

    svc.provision_class(session, item=item, nodes=[node], students=[student])

    assert item.status == TeachingClassStatus.pending_review
    assert [row.user_id for row in capacity["reserve"][0]["students"]] == [
        student.user_id,
        late.user_id,
    ]
    assert submitted[0]["member_user_ids"] == [student.user_id, late.user_id]


def test_provision_class_aborts_when_roster_changes_during_reserve(
    session, monkeypatch, submitted
):
    """預留查 PVE 的期間有人加入學生：不能用舊名單送出，要回滾預留並拒絕。"""
    item = _class(session, course_version_id=uuid.uuid4())
    node = _node(session, item)
    student = _student(session, item)

    def reserve_while_roster_changes(_session, *, class_id, **_kw):
        with Session(session.get_bind()) as other:
            other.add(
                TeachingClassStudent(class_id=class_id, user_id=uuid.uuid4())
            )
            other.commit()

    monkeypatch.setattr(
        svc.class_capacity_service, "reserve", reserve_while_roster_changes
    )

    with pytest.raises(BadRequestError):
        svc.provision_class(session, item=item, nodes=[node], students=[student])

    assert submitted == []
    session.expire_all()
    stored = session.get(TeachingClass, item.id)
    assert stored.status == TeachingClassStatus.planning
    assert stored.locked_at is None
    assert session.get(TeachingClassMachineNode, node.id).batch_job_id is None


def test_provision_class_does_not_overwrite_class_archived_during_submit(
    session, capacity, monkeypatch
):
    """逐節點送工作期間班級被封存：結尾不要把 archived 改回 pending_review。"""
    item = _class(session, course_version_id=uuid.uuid4())
    node = _node(session, item)
    student = _student(session, item)

    def submit_and_archive(**kwargs):
        with Session(session.get_bind()) as other:
            theirs = other.get(TeachingClass, item.id)
            theirs.status = TeachingClassStatus.archived
            other.add(theirs)
            other.commit()
        return uuid.uuid4()

    monkeypatch.setattr(
        svc.batch_provision_service, "submit_batch_job_for_users", submit_and_archive
    )

    svc.provision_class(session, item=item, nodes=[node], students=[student])

    session.expire_all()
    stored = session.get(TeachingClass, item.id)
    assert stored.status == TeachingClassStatus.archived


def test_retry_resubmits_node_that_never_got_a_job(
    session, submitted, retry_reservations
):
    """送出中途失敗、節點完全沒有工作：重試要替全班補送一份，而不是回沒得重試。"""
    item = _class(session, TeachingClassStatus.partial_failed)
    node = _node(session, item)
    student = _student(session, item)

    svc.retry_failed_class(session, item=item)

    assert item.status == TeachingClassStatus.pending_review
    session.refresh(node)
    assert node.batch_job_id is not None
    assert submitted[0]["member_user_ids"] == [student.user_id]
    assert retry_reservations[0]["reservation_keys"] == [
        f"{item.id}:{node.node_key}:{student.user_id}"
    ]


# ---------------------------------------------------------- reset / reconcile


def test_reset_failed_class_requires_partial_failed(session):
    item = _class(session, TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        svc.reset_failed_class(session, item=item)


def test_reconcile_skips_archived(session, monkeypatch):
    item = _class(session, TeachingClassStatus.archived)
    called: list = []
    monkeypatch.setattr(
        class_status_service, "recompute", lambda **kw: called.append(kw)
    )
    svc.reconcile_class(session, item=item)
    assert called == []


def test_reconcile_writes_mappings_and_recomputes(session, monkeypatch):
    item = _class(session, TeachingClassStatus.provisioning)
    _node(session, item, sort_order=0)  # no job
    _node(session, item, sort_order=1, job_id=uuid.uuid4())  # job missing
    job = _job(session, item, status=BatchProvisionJobStatus.completed, total=2)
    node = _node(session, item, sort_order=2, job_id=job.id)
    enrollment = _student(session, item)
    task = _task(
        session, job, enrollment.user_id, status=BatchProvisionTaskStatus.completed
    )
    _task(
        session,
        job,
        uuid.uuid4(),
        status=BatchProvisionTaskStatus.completed,
        index=1,
    )
    called: list = []
    monkeypatch.setattr(
        class_status_service, "recompute", lambda **kw: called.append(kw)
    )
    svc.reconcile_class(session, item=item)
    assert called == [{"session": session, "class_id": item.id}]
    mapping = session.exec(select(TeachingClassStudentMachine)).one()
    assert (mapping.machine_node_id, mapping.batch_task_id) == (node.id, task.id)
