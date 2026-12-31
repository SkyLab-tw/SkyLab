import uuid
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.models import (
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    IpAllocation,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    SubnetConfig,
    TeachingClass,
    TeachingClassStudent,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.services import quick_practice
from app.services.network import ip_management_service


@pytest.fixture
def quick_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _environment() -> CourseEnvironment:
    return CourseEnvironment(
        owner_id=uuid.uuid4(),
        name="資料庫練習",
        usage_scope="quick_practice",
    )


def test_lxc_machine_request_uses_fixed_environment_configuration() -> None:
    now = datetime.now(UTC)
    node = CourseEnvironmentNode(
        version_id=uuid.uuid4(),
        node_key="mysql",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="MySQL",
        role="資料庫",
        resource_type="lxc",
        cpu=2,
        memory_mb=3072,
        disk_gb=20,
        sort_order=0,
    )

    request = quick_practice._machine_request(
        session=Mock(),
        node=node,
        environment=_environment(),
        practice_session_id=uuid.uuid4(),
        now=now,
        expires_at=now + timedelta(hours=3),
    )

    assert request.mode == "immediate"
    assert request.resource_type == "lxc"
    assert request.cores == 2
    assert request.memory == 3072
    assert request.rootfs_size == 20
    assert request.ostemplate == "local:vztmpl/debian.tar.zst"


def test_qemu_machine_request_uses_environment_template_and_time_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 範本大小查不到時 _machine_request 現在會失敗，不再退回節點填的值；
    # 這裡只驗證申請欄位，範本下限用替身固定在節點值以下
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.template_disk_floor_gb",
        lambda _template_id: 32,
    )
    now = datetime.now(UTC)
    expires_at = now + timedelta(hours=3)
    node = CourseEnvironmentNode(
        version_id=uuid.uuid4(),
        node_key="windows",
        source_type="custom",
        custom_image_ref="9000",
        custom_username="student",
        name="Windows",
        role="操作主機",
        resource_type="qemu",
        cpu=2,
        memory_mb=4096,
        disk_gb=32,
        sort_order=1,
    )

    request = quick_practice._machine_request(
        session=Mock(),
        node=node,
        environment=_environment(),
        practice_session_id=uuid.uuid4(),
        now=now,
        expires_at=expires_at,
    )

    assert request.resource_type == "vm"
    assert request.template_id == 9000
    assert request.username == "student"
    assert request.disk_size == 32
    assert request.start_at == now
    assert request.end_at == expires_at


def _session_graph(
    db: Session, *, with_edge: bool = True, peer_policy: str = "explicit"
) -> tuple[QuickPracticeSession, list[VMRequest]]:
    now = datetime.now(UTC)
    teacher = User(
        email=f"teacher-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.teacher,
    )
    student = User(
        email=f"student-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.student,
    )
    db.add_all([teacher, student])
    db.flush()
    environment = CourseEnvironment(
        owner_id=teacher.id,
        name="Web 與資料庫",
        usage_scope="quick_practice",
    )
    version = CourseEnvironmentVersion(
        environment_id=environment.id,
        version=1,
        status=CourseEnvironmentVersionStatus.published,
        published_at=now,
        peer_policy=peer_policy,
    )
    db.add_all([environment, version])
    db.flush()
    nodes = [
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="web",
            source_type="custom",
            custom_image_ref="9000",
            name="Web",
            role="網站",
            resource_type="qemu",
            cpu=1,
            memory_mb=1024,
            disk_gb=10,
            network="lab-net",
            sort_order=0,
        ),
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="db",
            source_type="custom",
            custom_image_ref="9001",
            name="DB",
            role="資料庫",
            resource_type="qemu",
            cpu=1,
            memory_mb=1024,
            disk_gb=10,
            network="lab-net",
            sort_order=1,
        ),
    ]
    edge = CourseEnvironmentEdge(
        version_id=version.id,
        source_node_key="web",
        target_node_key="db",
        direction="one_way",
        protocol="tcp",
        port=3306,
    )
    practice = QuickPracticeSession(
        user_id=student.id,
        environment_version_id=version.id,
        expires_at=now + timedelta(hours=3),
        status="creating",
    )
    db.add_all([*nodes, *([edge] if with_edge else []), practice])
    db.flush()
    requests: list[VMRequest] = []
    for index, node in enumerate(nodes):
        request = VMRequest(
            user_id=student.id,
            reason="quick practice",
            resource_type="vm",
            request_kind="quick_template",
            hostname=f"practice-{index}",
            password="encrypted",
            status=VMRequestStatus.approved,
            vmid=9100 + index,
            actual_node="pve1",
            provisioning_status=VMProvisioningStatus.completed,
            created_at=now,
        )
        db.add(request)
        db.flush()
        db.add(
            QuickPracticeSessionMachine(
                session_id=practice.id,
                vm_request_id=request.id,
                node_key=node.node_key,
            )
        )
        db.add(
            IpAllocation(
                ip_address=f"10.20.0.{10 + index}",
                purpose="quick_practice",
                vmid=request.vmid,
            )
        )
        requests.append(request)
    db.commit()
    return practice, requests


def test_reconcile_session_applies_topology_before_ready(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    practice, requests = _session_graph(quick_db)
    calls: list[dict] = []
    from app.services.teaching import class_network_service

    monkeypatch.setattr(
        class_network_service,
        "plan_one_way",
        lambda session, **kwargs: (calls.append(kwargs) or []),
    )
    synced: list[dict] = []
    monkeypatch.setattr(
        class_network_service,
        "sync_scope_rules",
        lambda **kwargs: (synced.append(kwargs) or []),
    )

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None
    assert result.status == "ready"
    assert result.topology_applied_at is not None
    assert result.last_error is None
    assert calls == [
        {
            "scope_id": practice.id,
            "comment_prefix": quick_practice.QUICK_NETWORK_COMMENT_PREFIX,
            "source_vmid": requests[0].vmid,
            "target_vmid": requests[1].vmid,
            "protocol": "tcp",
            "port": 3306,
        }
    ]
    # 規則是同步的，不是只建立：整組機器都要交給 sync 才會清掉舊 vmid 留下的孤兒
    assert len(synced) == 1
    assert synced[0]["comment_prefix"] == quick_practice.QUICK_NETWORK_COMMENT_PREFIX
    assert synced[0]["scope_vmids"] == {requests[0].vmid, requests[1].vmid}


def test_reconcile_session_protects_vmids_whose_topology_plan_failed(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """規劃某個方向失敗時，這兩台既有的規則不可被同步當孤兒刪掉。

    規劃失敗只代表這次沒算出來，不代表規則不該存在；同步要收到受保護
    的 vmid 清單，等下次規劃成功再清理。
    """
    practice, requests = _session_graph(quick_db)
    from app.services.teaching import class_network_service

    def fail_plan(session, **_kwargs):
        raise RuntimeError("pve timeout")

    monkeypatch.setattr(class_network_service, "plan_one_way", fail_plan)
    synced: list[dict] = []
    monkeypatch.setattr(
        class_network_service,
        "sync_scope_rules",
        lambda **kwargs: (synced.append(kwargs) or []),
    )

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None
    assert result.status == "partial_failed"
    assert len(synced) == 1
    assert synced[0]["planned"] == []
    assert synced[0]["delete_protected_vmids"] == {
        requests[0].vmid,
        requests[1].vmid,
    }


def _capture_topology(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    from app.services.teaching import class_network_service

    calls: list[dict] = []
    monkeypatch.setattr(
        class_network_service,
        "plan_one_way",
        lambda session, **kwargs: (calls.append(kwargs) or []),
    )
    monkeypatch.setattr(class_network_service, "sync_scope_rules", lambda **_kwargs: [])
    return calls


def test_an_environment_without_edges_keeps_the_machines_isolated(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """沒畫線就是隔離：以前會退回「同網段全通」，老師以為沒連線其實是全開。"""
    practice, _requests = _session_graph(quick_db, with_edge=False)
    calls = _capture_topology(monkeypatch)

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None and result.status == "ready"
    assert calls == []


def test_segment_policy_opens_every_port_between_segment_peers(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """舊行為留給明確選擇它的版本：共用網段的機器雙向全協定互通。"""
    practice, requests = _session_graph(quick_db, with_edge=False, peer_policy="segment")
    calls = _capture_topology(monkeypatch)

    quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    pairs = {(call["source_vmid"], call["target_vmid"]) for call in calls}
    assert pairs == {
        (requests[0].vmid, requests[1].vmid),
        (requests[1].vmid, requests[0].vmid),
    }
    assert all(call["protocol"] == "any" and call["port"] is None for call in calls)


def test_segment_policy_ignores_drawn_edges(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """segment 模式有畫線也要展開雙向全協定，不能只靠畫線的單向 tcp 3306。"""
    practice, requests = _session_graph(quick_db, with_edge=True, peer_policy="segment")
    calls = _capture_topology(monkeypatch)

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None and result.status == "ready"
    pairs = {(call["source_vmid"], call["target_vmid"]) for call in calls}
    assert pairs == {
        (requests[0].vmid, requests[1].vmid),
        (requests[1].vmid, requests[0].vmid),
    }
    assert all(call["protocol"] == "any" and call["port"] is None for call in calls)


def test_reconcile_session_keeps_topology_failure_retryable(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    practice, _requests = _session_graph(quick_db)
    from app.services.teaching import class_network_service

    def fail_topology(*_args, **_kwargs):
        raise RuntimeError("firewall unavailable")

    monkeypatch.setattr(class_network_service, "plan_one_way", fail_topology)

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None
    assert result.status == "partial_failed"
    assert result.topology_applied_at is None
    assert "topology failed" in (result.last_error or "")


def test_queue_session_reclaim_uses_idempotent_deletion_queue(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    practice, requests = _session_graph(quick_db)
    now = datetime.now(UTC)
    for request in requests:
        quick_db.add(
            Resource(
                vmid=request.vmid,
                request_id=request.id,
                user_id=request.user_id,
                environment_type="快速練習",
                created_at=now,
            )
        )
    quick_db.commit()

    from app.services.proxmox import proxmox_service
    from app.services.resource import deletion_service

    monkeypatch.setattr(
        deletion_service,
        "list_active_for_vmids",
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        proxmox_service,
        "find_resource",
        lambda vmid, **_kwargs: {"vmid": vmid, "node": "pve1", "type": "qemu", "name": str(vmid)},
    )
    deletions: list[int] = []

    def create_deletion(**kwargs):
        deletions.append(kwargs["vmid"])
        return SimpleNamespace(id=uuid.uuid4())

    submitted: list[uuid.UUID] = []
    monkeypatch.setattr(deletion_service, "create_deletion_request", create_deletion)
    monkeypatch.setattr(
        deletion_service,
        "enqueue_processing",
        lambda *, session, req: submitted.append(req.id),
    )


    queued = quick_practice._queue_session_reclaim(quick_db, practice=practice)

    assert queued == 2
    assert sorted(deletions) == sorted(request.vmid for request in requests)
    assert len(submitted) == 2
    quick_db.refresh(practice)
    assert practice.status == "reclaiming"
    assert practice.reclaim_started_at is not None


def test_queue_session_reclaim_continues_after_orphan_cleanup_failure(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一台孤兒清理因 Gateway 連不上拋錯時，第二台仍要排入刪除。

    清理失敗時資源列與規則還在，必須回滾後記進 last_error、繼續下一台，
    下一輪才能重試第一台；不能讓這一台把同一次練習其他機器一起擋住。
    """
    practice, requests = _session_graph(quick_db)
    now = datetime.now(UTC)
    for request in requests:
        quick_db.add(
            Resource(
                vmid=request.vmid,
                request_id=request.id,
                user_id=request.user_id,
                environment_type="快速練習",
                created_at=now,
            )
        )
    quick_db.commit()

    from app.services.proxmox import proxmox_service
    from app.services.resource import deletion_service, resource_service

    monkeypatch.setattr(
        deletion_service,
        "list_active_for_vmids",
        lambda **_kwargs: {},
    )

    def find_resource(vmid, **_kwargs):
        if vmid == requests[0].vmid:
            raise NotFoundError("gone")
        return {
            "vmid": vmid,
            "node": "pve1",
            "type": "qemu",
            "name": str(vmid),
        }

    monkeypatch.setattr(proxmox_service, "find_resource", find_resource)
    monkeypatch.setattr(
        deletion_service,
        "ensure_vm_absent_everywhere",
        lambda _session, _vmid: None,
    )

    def delete_orphan(**_kwargs):
        raise ProxmoxError("gateway unreachable")

    monkeypatch.setattr(
        resource_service, "delete_orphan_db_record", delete_orphan
    )
    deletions: list[int] = []

    def create_deletion(**kwargs):
        deletions.append(kwargs["vmid"])
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(deletion_service, "create_deletion_request", create_deletion)
    monkeypatch.setattr(
        deletion_service,
        "enqueue_processing",
        lambda *, session, req: None,
    )

    queued = quick_practice._queue_session_reclaim(quick_db, practice=practice)

    assert queued == 1
    assert deletions == [requests[1].vmid]
    quick_db.refresh(practice)
    assert practice.status == "reclaiming"
    assert f"VMID {requests[0].vmid} 無法排入回收" in (practice.last_error or "")
    assert quick_db.get(Resource, requests[0].vmid) is not None


def test_failed_session_reclaim_preserves_error_for_quota_accounting(
    quick_db: Session,
) -> None:
    practice, _requests = _session_graph(quick_db)
    practice.status = "partial_failed"
    practice.last_error = "機器建立失敗：DB"
    quick_db.add(practice)
    quick_db.commit()

    queued = quick_practice._queue_session_reclaim(
        quick_db,
        practice=practice,
    )

    assert queued == 0
    quick_db.refresh(practice)
    assert practice.status == "reclaimed"
    assert practice.reclaimed_at is not None
    assert practice.last_error == "機器建立失敗：DB"


def test_quick_practice_ip_reservation_is_atomic_and_idempotent(
    quick_db: Session,
) -> None:
    quick_db.add(
        SubnetConfig(
            id=1,
            cidr="10.30.0.0/29",
            gateway="10.30.0.1",
            bridge_name="vmbr0",
            gateway_vm_ip="10.30.0.2",
        )
    )
    quick_db.add_all(
        [
            IpAllocation(
                ip_address="10.30.0.1",
                purpose="subnet_gateway",
            ),
            IpAllocation(
                ip_address="10.30.0.2",
                purpose="gateway_vm",
            ),
        ]
    )
    quick_db.commit()
    practice_id = uuid.uuid4()
    keys = [
        quick_practice._ip_reservation_key(practice_id, "web"),
        quick_practice._ip_reservation_key(practice_id, "db"),
    ]

    first = ip_management_service.reserve_ips(
        quick_db,
        teaching_class_id=None,
        reservation_keys=keys,
    )
    second = ip_management_service.reserve_ips(
        quick_db,
        teaching_class_id=None,
        reservation_keys=keys,
    )
    quick_db.commit()

    assert first == second
    assert set(first) == set(keys)
    assert len(set(first.values())) == 2
    released = ip_management_service.release_reservations_by_prefix(
        quick_db,
        quick_practice._ip_reservation_prefix(practice_id),
    )
    assert released == 2


def _practice_fixture(db: Session) -> tuple[CourseEnvironment, User, User]:
    teacher = User(
        email=f"teacher-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.teacher,
    )
    student = User(
        email=f"student-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.student,
    )
    db.add_all([teacher, student])
    db.flush()
    environment = CourseEnvironment(
        owner_id=teacher.id,
        name="防火牆練習",
        usage_scope="quick_practice",
    )
    db.add(environment)
    db.flush()
    return environment, teacher, student


def _enrol(db: Session, *, teacher: User, student: User, status: str = "active") -> uuid.UUID:
    today = datetime.now(UTC).date()
    teaching_class = TeachingClass(
        owner_id=teacher.id,
        name="資訊安全",
        code="SEC-1141",
        term="114-1",
        start_date=today,
        end_date=today + timedelta(days=90),
        weekday=0,
        start_time=time(9, 0),
        end_time=time(12, 0),
    )
    db.add(teaching_class)
    db.flush()
    db.add(
        TeachingClassStudent(
            class_id=teaching_class.id, user_id=student.id, status=status
        )
    )
    db.flush()
    return teaching_class.id


def _publish(db: Session, environment: CourseEnvironment) -> None:
    db.add(
        CourseEnvironmentVersion(
            environment_id=environment.id,
            version=1,
            status=CourseEnvironmentVersionStatus.published,
        )
    )
    db.commit()


def test_a_practice_environment_reaches_every_signed_in_user(quick_db: Session) -> None:
    # 開放對象已經沒有介面，套用方式是唯一的閘門：提供為快速練習就是誰都看得到。
    environment, _teacher, _student = _practice_fixture(quick_db)
    _publish(quick_db, environment)

    listed = quick_practice.list_published_templates(quick_db)

    assert [item[0].id for item in listed] == [environment.id]


def test_a_course_only_environment_never_reaches_the_practice_list(
    quick_db: Session,
) -> None:
    environment, _teacher, _student = _practice_fixture(quick_db)
    environment.usage_scope = "course"
    _publish(quick_db, environment)

    assert quick_practice.list_published_templates(quick_db) == []
    with pytest.raises(NotFoundError):
        quick_practice.get_published_template(
            quick_db, environment_id=environment.id
        )


def test_environment_cap_blocks_a_launch_when_it_is_full(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, _teacher, student = _practice_fixture(quick_db)
    environment.max_concurrent_sessions = 1
    version = CourseEnvironmentVersion(
        environment_id=environment.id,
        version=1,
        status=CourseEnvironmentVersionStatus.published,
        published_at=datetime.now(UTC),
    )
    quick_db.add(version)
    quick_db.flush()
    quick_db.add(
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="web",
            source_type="custom",
            custom_image_ref="9000",
            name="Web",
            role="網站",
            resource_type="qemu",
            cpu=1,
            memory_mb=1024,
            disk_gb=10,
            network="lab-net",
            sort_order=0,
        )
    )
    other = User(
        email=f"other-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.student,
    )
    quick_db.add(other)
    quick_db.flush()
    # 另一位學生已經佔用唯一的名額
    running = QuickPracticeSession(
        user_id=other.id,
        environment_version_id=version.id,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        status="ready",
    )
    quick_db.add(running)
    quick_db.commit()
    monkeypatch.setattr(
        quick_practice, "_session_has_live_request", lambda session, item: True
    )

    with pytest.raises(BadRequestError, match="額滿"):
        quick_practice.launch(quick_db, user=student, environment_id=environment.id)


def test_ending_a_session_early_reclaims_it(quick_db: Session) -> None:
    environment, _teacher, student = _practice_fixture(quick_db)
    version = CourseEnvironmentVersion(
        environment_id=environment.id,
        version=1,
        status=CourseEnvironmentVersionStatus.published,
        published_at=datetime.now(UTC),
    )
    quick_db.add(version)
    quick_db.flush()
    practice = QuickPracticeSession(
        user_id=student.id,
        environment_version_id=version.id,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        status="ready",
    )
    quick_db.add(practice)
    quick_db.commit()

    # 沒有任何機器時，回收直接完成
    ended = quick_practice.end_session(
        quick_db, user=student, practice_id=practice.id
    )

    assert ended.status == "reclaimed"
    assert ended.reclaimed_at is not None


def test_lifecycle_finishes_an_early_ended_session_before_it_expires(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提前結束後機器已刪完，但 session 還沒到期。

    lifecycle 必須把它收成 reclaimed；卡在 reclaiming 的話申請單仍是
    approved + vmid，會被當成進行中的練習，學生要等到期 + 緩衝才能重開
    （2026-09-21 實機驗證時發現）。
    """
    practice, _requests = _session_graph(quick_db)
    practice.status = "reclaiming"
    practice.reclaim_started_at = datetime.now(UTC)
    quick_db.add(practice)
    quick_db.commit()
    practice_id = practice.id
    assert quick_practice._ensure_utc(practice.expires_at) > datetime.now(UTC)
    monkeypatch.setattr("app.core.db.engine", quick_db.get_bind())

    quick_practice.process_lifecycle()

    quick_db.expire_all()
    refreshed = quick_db.get(QuickPracticeSession, practice_id)
    assert refreshed is not None
    assert refreshed.status == "reclaimed"
    assert refreshed.reclaimed_at is not None


def test_another_student_cannot_end_someone_elses_session(quick_db: Session) -> None:
    environment, _teacher, student = _practice_fixture(quick_db)
    version = CourseEnvironmentVersion(
        environment_id=environment.id,
        version=1,
        status=CourseEnvironmentVersionStatus.published,
        published_at=datetime.now(UTC),
    )
    quick_db.add(version)
    quick_db.flush()
    practice = QuickPracticeSession(
        user_id=student.id,
        environment_version_id=version.id,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        status="ready",
    )
    intruder = User(
        email=f"intruder-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.student,
    )
    quick_db.add_all([practice, intruder])
    quick_db.commit()

    with pytest.raises(NotFoundError):
        quick_practice.end_session(
            quick_db, user=intruder, practice_id=practice.id
        )


def test_hostname_carries_the_machine_name_so_students_can_tell_them_apart() -> None:
    """流水號分不出哪台是哪台，多機環境互連時學生要打的正是這個名字。"""
    label = quick_practice._hostname_label

    assert label(CourseEnvironmentNode(
        version_id=uuid.uuid4(), node_key="node-1", name="n8n", role="server",
        resource_type="lxc", cpu=1, memory_mb=1024, disk_gb=8, sort_order=0,
    )) == "n8n"
    assert label(CourseEnvironmentNode(
        version_id=uuid.uuid4(), node_key="node-2", name="Web Server", role="server",
        resource_type="lxc", cpu=1, memory_mb=1024, disk_gb=8, sort_order=1,
    )) == "web-server"


def test_hostname_label_stays_valid_when_the_name_cannot_be_used() -> None:
    label = quick_practice._hostname_label

    # 截斷不能斷在連字號上，否則是不合法的主機名
    long_name = label(CourseEnvironmentNode(
        version_id=uuid.uuid4(), node_key="node-3",
        name="debian-11-standard_11.7-1_amd64.tar.zst", role="server",
        resource_type="lxc", cpu=1, memory_mb=1024, disk_gb=8, sort_order=2,
    ))
    assert len(long_name) <= 24
    assert not long_name.endswith("-")

    # 純中文名清空後退回流水號，不會產生空字串主機名
    assert label(CourseEnvironmentNode(
        version_id=uuid.uuid4(), node_key="node-4", name="資料庫", role="server",
        resource_type="lxc", cpu=1, memory_mb=1024, disk_gb=8, sort_order=4,
    )) == "m5"


def _db_status_to(db: Session, practice_id: uuid.UUID, status: str) -> None:
    """繞過 ORM 身分映射直接改資料庫列，模擬另一個交易已 commit 的狀態。

    SQLite 上 Uuid 型別存的是去掉連字號的 hex，所以 WHERE 用 ``.hex``。
    """
    db.execute(
        text(
            "UPDATE quick_practice_sessions SET status = :status WHERE id = :id"
        ),
        {"status": status, "id": practice_id.hex},
    )


def test_reconcile_sees_reclaiming_committed_by_another_transaction(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排程先載入 creating，學生結束的交易在取鎖前已把狀態改成 reclaiming。

    鎖後的查詢要看到資料庫最新值，已在回收就不能再套拓撲、把狀態寫回 ready。
    """
    practice, _requests = _session_graph(quick_db)
    assert quick_db.get(QuickPracticeSession, practice.id).status == "creating"
    _db_status_to(quick_db, practice.id, "reclaiming")
    applied: list[uuid.UUID] = []
    monkeypatch.setattr(
        quick_practice,
        "_apply_session_topology",
        lambda session, *, practice: applied.append(practice.id) or ([], []),
    )

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert applied == []
    assert result is not None and result.status == "reclaiming"
    assert result.topology_applied_at is None


def test_reconcile_does_not_overwrite_reclaiming_after_topology_commit(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """套拓撲途中發布對外服務會 commit 釋放列鎖，學生此時按結束。

    套完拓撲要重新上鎖重看狀態，reclaiming 不能被寫成 ready。
    """
    practice, _requests = _session_graph(quick_db)

    def apply_then_end(session, *, practice):
        _db_status_to(session, practice.id, "reclaiming")
        session.commit()
        return [], []

    monkeypatch.setattr(quick_practice, "_apply_session_topology", apply_then_end)

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None and result.status == "reclaiming"
    assert result.topology_applied_at is None
    quick_db.refresh(result)
    assert result.status == "reclaiming"


def test_reconcile_error_branch_does_not_overwrite_reclaiming(
    quick_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """套拓撲拋例外、rollback 放掉鎖之後，同樣不能把 reclaiming 改成 partial_failed。"""
    practice, _requests = _session_graph(quick_db)

    def apply_then_end_and_fail(session, *, practice):
        _db_status_to(session, practice.id, "reclaiming")
        session.commit()
        raise RuntimeError("pve exploded")

    monkeypatch.setattr(
        quick_practice, "_apply_session_topology", apply_then_end_and_fail
    )

    result = quick_practice.reconcile_session(quick_db, practice_id=practice.id)
    quick_db.commit()

    assert result is not None and result.status == "reclaiming"
    assert result.topology_applied_at is None
