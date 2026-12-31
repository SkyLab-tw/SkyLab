import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.deps.proxmox import check_resource_ownership
from app.api.routes import teaching_classes
from app.core.i18n import t
from app.exceptions import BadRequestError, PermissionDeniedError
from app.models import (
    BatchProvisionJob,
    BatchProvisionTaskStatus,
    Resource,
    TeachingClass,
    TeachingClassStatus,
    UserRole,
)
from app.services.resource import quota_service, resource_service
from app.services.resource.access import require_resource_management
from app.services.scheduling.recurrence_scheduler import (
    _class_expired,
    _class_reclaim_retry_due,
    _class_schedule_enabled,
)
from app.services.teaching import (
    class_capacity_service,
    class_lifecycle_service,
    class_provision_service,
)
from app.services.vm import batch_provision_service


class _Result:
    def __init__(self, value):
        self.value = value

    def first(self):
        return self.value

    def all(self):
        return self.value


class _Session:
    def __init__(self, *, reservation=None, teaching_class=None, job=None):
        self.reservation = reservation
        self.teaching_class = teaching_class
        self.job = job

    def exec(self, _statement):
        return _Result(self.reservation)

    def get(self, model, _key):
        if model is TeachingClass:
            return self.teaching_class
        if model is BatchProvisionJob:
            return self.job
        return None

    def add(self, _value):
        return None

    def commit(self):
        return None


def _user(role: UserRole, user_id: uuid.UUID | None = None):
    return SimpleNamespace(
        id=user_id or uuid.uuid4(),
        role=role,
        is_superuser=False,
    )


def test_class_machine_serialization_hides_internal_error_details():
    internal_error = "psycopg traceback at D:\\secret\\service.py password=hidden"
    # vmid / status / error 是 property，model_dump 不帶，要由序列化補上
    machine = SimpleNamespace(
        model_dump=lambda: {"id": uuid.uuid4(), "batch_task_id": None},
        vmid=None,
        status="failed",
        error=internal_error,
    )

    result = teaching_classes._public_machine_dump(machine)

    assert result["error"] == teaching_classes.PUBLIC_PROVISION_ERROR
    assert internal_error not in result["error"]
    assert result["vmid"] is None
    assert result["status"] == "failed"


def test_class_capacity_preview_hides_caught_exception_details(monkeypatch):
    internal_error = "database traceback password=hidden"
    monkeypatch.setattr(
        class_capacity_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 10},
    )
    monkeypatch.setattr(
        class_capacity_service.proxmox_service,
        "get_lxc_template_node_map",
        lambda: {},
    )
    placement_calls = []

    def fail_placement():
        placement_calls.append(True)
        raise RuntimeError(internal_error)

    monkeypatch.setattr(
        class_capacity_service.provisioning_service,
        "get_lxc_target_node",
        fail_placement,
    )
    result = class_capacity_service.preview(
        _Session(),
        nodes=[
            SimpleNamespace(
                network="lab-net",
                cpu=1,
                memory_mb=512,
                disk_gb=10,
                id=uuid.uuid4(),
                name="custom-lab",
                source_type="custom",
                resource_type="lxc",
                custom_image_ref=None,
            )
        ],
        students=[
            SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), status="active")
        ],
        check_cluster=True,
    )

    assert placement_calls == [True]
    assert len(result["issues"]) == 1
    assert "custom-lab" in result["issues"][0]
    assert all(internal_error not in issue for issue in result["issues"])


def test_class_member_cannot_manage_class_resource(monkeypatch):
    teacher_id = uuid.uuid4()
    student = _user(UserRole.student)
    teaching_class = SimpleNamespace(owner_id=teacher_id)
    resource = SimpleNamespace(
        user_id=student.id,
        teaching_class_id=uuid.uuid4(),
    )
    monkeypatch.setattr(
        "app.services.resource.access.resource_repo.get_resource_by_vmid",
        lambda **_kwargs: resource,
    )

    with pytest.raises(PermissionDeniedError, match="只有班級老師或管理員"):
        require_resource_management(
            session=_Session(teaching_class=teaching_class),
            user=student,
            vmid=501,
        )


def test_class_teacher_can_manage_class_resource(monkeypatch):
    teacher = _user(UserRole.teacher)
    teaching_class = SimpleNamespace(owner_id=teacher.id)
    resource = SimpleNamespace(
        user_id=uuid.uuid4(),
        teaching_class_id=uuid.uuid4(),
    )
    monkeypatch.setattr(
        "app.services.resource.access.resource_repo.get_resource_by_vmid",
        lambda **_kwargs: resource,
    )

    require_resource_management(
        session=_Session(teaching_class=teaching_class),
        user=teacher,
        vmid=502,
    )


def test_archived_class_member_cannot_use_assigned_resource(monkeypatch):
    student = _user(UserRole.student)
    student.email = "student@example.com"
    resource = SimpleNamespace(
        user_id=student.id,
        teaching_class_id=uuid.uuid4(),
    )
    teaching_class = SimpleNamespace(
        owner_id=uuid.uuid4(),
        status=TeachingClassStatus.archived,
    )
    monkeypatch.setattr(
        "app.services.resource.access.resource_repo.get_resource_by_vmid",
        lambda **_kwargs: resource,
    )

    with pytest.raises(PermissionDeniedError, match="不開放學生使用"):
        check_resource_ownership(
            vmid=503,
            current_user=student,
            session=_Session(teaching_class=teaching_class),
        )


def test_orphaned_class_resource_never_becomes_student_owned(monkeypatch):
    student = _user(UserRole.student)
    student.email = "student@example.com"
    resource = SimpleNamespace(
        user_id=student.id,
        teaching_class_id=None,
        allocation_scope="teaching_class",
    )
    monkeypatch.setattr(
        "app.services.resource.access.resource_repo.get_resource_by_vmid",
        lambda **_kwargs: resource,
    )

    with pytest.raises(PermissionDeniedError, match="需由管理員回收"):
        check_resource_ownership(
            vmid=504,
            current_user=student,
            session=_Session(),
        )


@pytest.mark.parametrize(
    ("resource", "teaching_class", "expected"),
    [
        (None, None, "你沒有權限管理這個資源"),
        (
            SimpleNamespace(user_id=uuid.uuid4(), teaching_class_id=uuid.uuid4()),
            None,
            "這個班級資源已不再指派",
        ),
        (
            SimpleNamespace(
                user_id=uuid.uuid4(),
                teaching_class_id=None,
                allocation_scope="teaching_class",
            ),
            None,
            "這個班級資源已失去班級歸屬，需由管理員回收",
        ),
    ],
)
def test_resource_management_denials_are_translated(
    monkeypatch, resource, teaching_class, expected
):
    monkeypatch.setattr(
        "app.services.resource.access.resource_repo.get_resource_by_vmid",
        lambda **_kwargs: resource,
    )

    with pytest.raises(PermissionDeniedError) as denied:
        require_resource_management(
            session=_Session(teaching_class=teaching_class),
            user=_user(UserRole.teacher),
            vmid=505,
        )
    assert denied.value.message == expected


def test_personal_quota_query_excludes_teaching_class_resources():
    class _CaptureSession:
        statement = None

        def exec(self, statement):
            self.statement = statement
            return _Result([101])

    session = _CaptureSession()
    assert quota_service._owned_vmids(session, uuid.uuid4()) == [101]
    assert "resources.allocation_scope" in str(session.statement)


def test_generic_ttl_query_excludes_teaching_class_resources():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[Resource.__table__])  # type: ignore[arg-type]
    created_at = datetime.now(UTC)
    with Session(engine) as session:
        for vmid, allocation_scope, expiry_date in (
            (201, "personal", date(2026, 12, 31)),
            (202, "teaching_class", date(2026, 12, 31)),
            (203, "personal", None),
        ):
            session.add(
                Resource(
                    vmid=vmid,
                    user_id=uuid.uuid4(),
                    environment_type="vm",
                    allocation_scope=allocation_scope,
                    expiry_date=expiry_date,
                    created_at=created_at,
                )
            )
        session.commit()
        result = resource_service.resource_repo.list_resources_with_expiry(
            session=session
        )
    assert [resource.vmid for resource in result] == [201]


def test_archived_or_ended_class_schedule_is_disabled():
    active = SimpleNamespace(
        status=TeachingClassStatus.active,
        timezone="Asia/Taipei",
        end_date=date(2026, 8, 25),
    )
    archived = SimpleNamespace(
        status=TeachingClassStatus.archived,
        timezone="Asia/Taipei",
        end_date=date(2026, 12, 31),
    )

    # 台北已經是 8/26 凌晨：結束日過了
    assert _class_schedule_enabled(
        active, datetime(2026, 8, 25, 17, 0, tzinfo=UTC)
    ) is False
    assert _class_schedule_enabled(
        active, datetime(2026, 8, 25, 5, 0, tzinfo=UTC)
    ) is True
    assert _class_schedule_enabled(
        archived, datetime(2026, 8, 25, 5, 0, tzinfo=UTC)
    ) is False


def test_class_expiry_triggers_immediate_reclaim_and_later_retry():
    now = datetime(2026, 8, 25, 16, 30, tzinfo=UTC)
    ended = SimpleNamespace(
        timezone="Asia/Taipei",
        end_date=date(2026, 8, 25),
        shutdown_grace_minutes=30,
    )
    # 結束日是週二；一週兩段，到期看當天最晚下課的那一段（15:00）
    slots = [
        SimpleNamespace(weekday=1, start_time=time(9, 0), end_time=time(12, 0)),
        SimpleNamespace(weekday=1, start_time=time(13, 0), end_time=time(15, 0)),
    ]
    retry = SimpleNamespace(
        status=TeachingClassStatus.archived,
        resources_reclaimed_at=None,
        reclaim_requested_at=now - timedelta(minutes=16),
    )
    in_progress = SimpleNamespace(
        status=TeachingClassStatus.archived,
        resources_reclaimed_at=None,
        reclaim_requested_at=now - timedelta(minutes=5),
    )

    assert _class_expired(
        ended, slots, datetime(2026, 8, 25, 6, 59, tzinfo=UTC)
    ) is False
    assert _class_expired(
        ended, slots, datetime(2026, 8, 25, 7, 0, tzinfo=UTC)
    ) is True
    assert _class_reclaim_retry_due(retry, now) is True
    assert _class_reclaim_retry_due(in_progress, now) is False


def test_class_reclaim_queues_idempotent_deletion_with_retries(monkeypatch):
    item = SimpleNamespace(
        id=uuid.uuid4(),
        reclaim_requested_at=None,
        resources_reclaimed_at=None,
    )
    resource = SimpleNamespace(vmid=801, trashed_at=None)  # 不在資源回收桶裡
    session = _Session()
    requested_by = uuid.uuid4()
    request_id = uuid.uuid4()
    monkeypatch.setattr(
        class_lifecycle_service.resource_repo,
        "get_resources_by_teaching_class",
        lambda **_kwargs: [resource],
    )
    active_calls = []

    def active_for_vmids(**kwargs):
        active_calls.append(kwargs)
        return {} if len(active_calls) == 1 else {801: SimpleNamespace(id=request_id)}

    monkeypatch.setattr(
        class_lifecycle_service.deletion_service,
        "list_active_for_vmids",
        active_for_vmids,
    )
    monkeypatch.setattr(
        class_lifecycle_service.proxmox_service,
        "find_resource",
        lambda _vmid: {"name": "class-vm", "node": "pve1", "type": "qemu"},
    )
    creation_calls = []

    def create_request(**kwargs):
        creation_calls.append(kwargs)
        return SimpleNamespace(id=request_id)

    monkeypatch.setattr(
        class_lifecycle_service.deletion_service,
        "create_deletion_request",
        create_request,
    )
    submitted = []
    monkeypatch.setattr(
        class_lifecycle_service.deletion_service,
        "enqueue_processing",
        lambda *, session, req: submitted.append(req.id),
    )

    result = class_lifecycle_service.queue_reclaim(
        session=session,
        item=item,
        requested_by=requested_by,
        force=True,
    )

    assert result["queued_vmids"] == [801]
    assert submitted == [request_id]
    assert len(creation_calls) == 1
    assert creation_calls[0]["session"] is session
    assert creation_calls[0]["user_id"] == requested_by
    assert creation_calls[0]["vmid"] == 801
    assert creation_calls[0]["resource_info"] == {
        "name": "class-vm",
        "node": "pve1",
        "type": "qemu",
    }
    assert creation_calls[0]["purge"] is True
    assert creation_calls[0]["force"] is True

    second = class_lifecycle_service.queue_reclaim(
        session=session,
        item=item,
        requested_by=requested_by,
        force=True,
    )

    assert second["queued_vmids"] == []
    assert second["in_progress_vmids"] == [801]
    assert submitted == [request_id]
    assert len(creation_calls) == 1



def test_class_reclaim_hides_infrastructure_exception(monkeypatch):
    internal_error = "PVE token secret-token rejected at internal-host"
    item = SimpleNamespace(
        id=uuid.uuid4(),
        reclaim_requested_at=None,
        resources_reclaimed_at=None,
    )
    monkeypatch.setattr(
        class_lifecycle_service.resource_repo,
        "get_resources_by_teaching_class",
        lambda **_kwargs: [SimpleNamespace(vmid=802, trashed_at=None)],
    )
    monkeypatch.setattr(
        class_lifecycle_service.deletion_service,
        "list_active_for_vmids",
        lambda **_kwargs: {},
    )

    def fail_lookup(_vmid):
        raise RuntimeError(internal_error)

    monkeypatch.setattr(
        class_lifecycle_service.proxmox_service,
        "find_resource",
        fail_lookup,
    )

    result = class_lifecycle_service.queue_reclaim(
        session=_Session(),
        item=item,
        requested_by=uuid.uuid4(),
        force=True,
    )

    assert result["failed"] == [
        {
            "vmid": 802,
            "error": "Resource reclaim could not be queued; retry later.",
        }
    ]
    assert internal_error not in result["failed"][0]["error"]


def test_retry_recovers_existing_resource_instead_of_cloning(monkeypatch):
    user_id = uuid.uuid4()
    class_id = uuid.uuid4()
    resource = SimpleNamespace(vmid=901)
    enrollment = SimpleNamespace(id=uuid.uuid4())
    results = iter([resource, enrollment, None])

    class _RecoverSession:
        def exec(self, _statement):
            return _Result(next(results))

        def add(self, _value):
            return None

        def flush(self):
            return None

    monkeypatch.setattr(
        class_provision_service.proxmox_service,
        "find_resource",
        lambda _vmid, **_kwargs: {"vmid": 901},
    )
    monkeypatch.setattr(
        class_provision_service.resource_repo,
        "assign_to_teaching_class",
        lambda **_kwargs: resource,
    )
    task = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        user_id=user_id,
        status=BatchProvisionTaskStatus.failed,
        vmid=None,
        error="worker interrupted",
        finished_at=None,
    )
    recovered = class_provision_service.recover_existing_task_resource(
        session=_RecoverSession(),
        item=SimpleNamespace(id=class_id, owner_id=uuid.uuid4()),
        node=SimpleNamespace(id=uuid.uuid4()),
        task=task,
    )

    assert recovered is True
    assert task.status == BatchProvisionTaskStatus.completed
    assert task.vmid == 901


def test_class_provision_uses_reserved_capacity_not_personal_quota(monkeypatch):
    quota_calls = []
    monkeypatch.setattr(
        batch_provision_service.quota_service,
        "check_quota",
        lambda *_args, **_kwargs: quota_calls.append(True),
    )
    monkeypatch.setattr(
        batch_provision_service.clone_service,
        "run_clone_task",
        lambda *_args, **_kwargs: {"vmid": 601},
    )

    vmid = batch_provision_service._provision_one(
        session=_Session(reservation=SimpleNamespace(status="reserved")),
        resource_type="qemu",
        hostname="class-vm",
        user_id=uuid.uuid4(),
        params={"vm_template_id": str(uuid.uuid4())},
        teaching_class_id=uuid.uuid4(),
    )

    assert vmid == 601
    assert quota_calls == []


def test_class_provision_rejects_missing_capacity_reservation():
    with pytest.raises(BadRequestError, match="容量保留"):
        batch_provision_service._provision_one(
            session=_Session(reservation=None),
            resource_type="qemu",
            hostname="class-vm",
            user_id=uuid.uuid4(),
            params={"vm_template_id": str(uuid.uuid4())},
            teaching_class_id=uuid.uuid4(),
        )


def test_active_class_resource_can_be_started_for_after_class_practice(monkeypatch):
    class_id = uuid.uuid4()
    job_id = uuid.uuid4()
    resource = SimpleNamespace(
        teaching_class_id=class_id,
        batch_job_id=job_id,
    )
    teaching_class = SimpleNamespace(status=TeachingClassStatus.active)
    job = SimpleNamespace(
        next_window_start=datetime(2026, 8, 25, 5, 0, tzinfo=UTC),
        next_window_end=datetime(2026, 8, 25, 7, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: resource,
    )
    monkeypatch.setattr(
        resource_service,
        "_utc_now",
        lambda: datetime(2026, 8, 27, 12, 30, tzinfo=UTC),
    )

    resource_service._enforce_start_window(
        session=_Session(teaching_class=teaching_class, job=job),
        vmid=701,
    )


def test_inactive_class_resource_cannot_be_started(monkeypatch):
    class_id = uuid.uuid4()
    resource = SimpleNamespace(
        teaching_class_id=class_id,
        batch_job_id=uuid.uuid4(),
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: resource,
    )

    with pytest.raises(BadRequestError) as exc:
        resource_service._enforce_start_window(
            session=_Session(
                teaching_class=SimpleNamespace(
                    status=TeachingClassStatus.archived,
                ),
            ),
            vmid=701,
        )
    assert exc.value.message == t("resource.teaching_class_not_active")


def test_student_can_extend_owned_class_resource(monkeypatch):
    user_id = uuid.uuid4()
    current_stop = datetime(2026, 8, 25, 7, 30, tzinfo=UTC)
    saved = {}
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: SimpleNamespace(
            user_id=user_id,
            teaching_class_id=uuid.uuid4(),
            request_id=None,
            auto_stop_at=current_stop,
            auto_stop_reason="window_grace",
        ),
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "set_auto_stop",
        lambda **kwargs: saved.update(kwargs),
    )
    monkeypatch.setattr(
        resource_service,
        "get_schedule_policy",
        lambda **_kwargs: SimpleNamespace(practice_session_hours=3),
    )
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        resource_service,
        "_utc_now",
        lambda: datetime(2026, 8, 25, 7, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(
        resource_service.audit_service,
        "log_action",
        lambda **_kwargs: None,
    )

    result = resource_service.extend_session(
        session=object(),
        vmid=702,
        user_id=user_id,
    )

    assert result.extended_minutes == 180
    assert result.auto_stop_at == current_stop + timedelta(hours=3)
    assert saved["auto_stop_reason"] == "practice_quota"


def test_quick_practice_session_keeps_fixed_time_limit(monkeypatch):
    user_id = uuid.uuid4()
    request = SimpleNamespace(request_kind="quick_template")

    class SessionWithRequest:
        def get(self, _model, _key):
            return request

    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: SimpleNamespace(
            user_id=user_id,
            teaching_class_id=None,
            request_id=uuid.uuid4(),
            auto_stop_at=datetime(2026, 8, 25, 7, 30, tzinfo=UTC),
            auto_stop_reason="practice_quota",
        ),
    )

    with pytest.raises(BadRequestError, match="fixed time limit"):
        resource_service.extend_session(
            session=SessionWithRequest(),
            vmid=703,
            user_id=user_id,
        )


def test_retry_of_dead_running_job_keeps_completed_machines_scheduled(monkeypatch):
    """worker 死掉的 running 工作被重試取代時，已建好的機器仍要能被排程自動開機。

    排程器只認 completed 的工作；舊工作有建好的機器卻被標 failed，這些學生
    整學期都不會再自動開機（與 worker「全部失敗才標 failed」的規則一致）。
    """
    from sqlmodel import Session, SQLModel, create_engine

    from app.models import (
        BatchProvisionJobStatus,
        BatchProvisionTask,
        TeachingClassMachineNode,
    )

    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    done_user, stuck_user = uuid.uuid4(), uuid.uuid4()
    new_job_id = uuid.uuid4()
    submitted = []

    def fake_submit(**kwargs):
        submitted.append(kwargs["member_user_ids"])
        return new_job_id

    monkeypatch.setattr(class_provision_service, "submit_node_job", fake_submit)
    monkeypatch.setattr(
        class_provision_service.ip_management_service,
        "reserve_ips",
        lambda _session, **_kwargs: {},
    )

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        item = TeachingClass(
            owner_id=uuid.uuid4(),
            name="Linux",
            code="cls-dead-worker",
            term="115-1",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 31),
            weekday=1,
            start_time=time(13, 10),
            end_time=time(16, 0),
            status=TeachingClassStatus.partial_failed,
        )
        session.add(item)
        session.flush()
        job = BatchProvisionJob(
            teaching_class_id=item.id,
            resource_type="lxc",
            hostname_prefix="x",
            template_params={},
            status=BatchProvisionJobStatus.running,
            total=2,
            created_at=an_hour_ago,
        )
        session.add(job)
        session.flush()
        node = TeachingClassMachineNode(
            class_id=item.id,
            node_key="web",
            source_type="custom",
            name="web",
            role="server",
            resource_type="lxc",
            cpu=1,
            memory_mb=1024,
            disk_gb=8,
            sort_order=0,
            batch_job_id=job.id,
        )
        session.add(node)
        session.add(
            BatchProvisionTask(
                job_id=job.id,
                user_id=done_user,
                member_index=1,
                status=BatchProvisionTaskStatus.completed,
                started_at=an_hour_ago,
            )
        )
        session.add(
            BatchProvisionTask(
                job_id=job.id,
                user_id=stuck_user,
                member_index=2,
                status=BatchProvisionTaskStatus.running,
                started_at=an_hour_ago,
            )
        )
        session.commit()

        class_provision_service.retry_failed_class(session, item=item)

        session.refresh(node)
        session.refresh(job)
        assert submitted == [[stuck_user]]
        assert node.batch_job_id == new_job_id
        assert job.done == 1 and job.failed_count == 1
        assert job.status == BatchProvisionJobStatus.completed


def test_reaped_stale_job_keeps_completed_machines_scheduled(monkeypatch):
    """worker 卡死被回收的 running 工作，只要有建好的機器就標 completed。

    與 worker 收尾、班級重試同一條規則：全部失敗才標 failed，否則排程器只認
    completed，已建好的機器整學期都不會再自動開機。
    """
    from app.models import BatchProvisionJobStatus

    long_ago = datetime.now(UTC) - timedelta(days=2)

    def stale_job(task_statuses):
        job = SimpleNamespace(
            id=uuid.uuid4(),
            teaching_class_id=None,
            late_join_node_id=None,
            status=BatchProvisionJobStatus.running,
            done=0,
            total=len(task_statuses),
            failed_count=0,
            finished_at=None,
            reviewed_at=None,
            created_at=long_ago,
        )
        tasks = [
            SimpleNamespace(
                status=status,
                started_at=long_ago,
                finished_at=None,
                error=None,
            )
            for status in task_statuses
        ]
        return job, tasks

    partial_job, partial_tasks = stale_job(
        [BatchProvisionTaskStatus.completed, BatchProvisionTaskStatus.running]
    )
    empty_job, empty_tasks = stale_job(
        [BatchProvisionTaskStatus.pending, BatchProvisionTaskStatus.running]
    )
    tasks_by_job = {partial_job.id: partial_tasks, empty_job.id: empty_tasks}

    class _ReapSession:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def exec(self, _statement):
            return _Result([partial_job, empty_job])

        def add(self, _value):
            return None

        def commit(self):
            return None

        def rollback(self):
            return None

    jobs_by_id = {partial_job.id: partial_job, empty_job.id: empty_job}
    monkeypatch.setattr(batch_provision_service, "Session", lambda _engine: _ReapSession())
    monkeypatch.setattr(
        batch_provision_service.bp_repo,
        "get_job_tasks",
        lambda *, session, job_id: tasks_by_job[job_id],
    )
    # 結案前鎖住工作再確認一次仍然卡住
    monkeypatch.setattr(
        batch_provision_service.bp_repo,
        "lock_job",
        lambda *, session, job_id: jobs_by_id[job_id],
    )

    assert batch_provision_service.reap_stale_batch_jobs() == 2

    assert (partial_job.done, partial_job.failed_count) == (1, 1)
    assert partial_job.status == BatchProvisionJobStatus.completed
    assert (empty_job.done, empty_job.failed_count) == (0, 2)
    assert empty_job.status == BatchProvisionJobStatus.failed
