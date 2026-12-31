"""Split from tests/test_backend_workflows.py: VM request lifecycle (create/review/admin/legacy templates)."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.security import decrypt_value, encrypt_value
from app.exceptions import (
    BadRequestError,
    ProvisioningError,
)
from app.models import (
    User,
    UserRole,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
    VMTemplateVisibility,
)
from app.repositories import user as user_repo
from app.schemas import (
    UserCreate,
    VMRequestCreate,
    VMRequestReview,
)
from app.services.vm import (
    vm_request_service,
)
from tests.utils.login_password import hash_matches


@pytest.fixture()
def db() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture(autouse=True)
def _linux_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    """送單時要先知道範本是不是 Windows（決定密碼存雜湊還是明文）；這裡一律當 Linux。

    未註冊基礎映像的磁碟下限同理固定回 20 GB，避免送單打 PVE 查範本大小。
    """
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.template_is_windows",
        lambda template_id: False,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.template_disk_floor_gb",
        lambda template_id: 20,
    )


def _create_user(
    session: Session,
    *,
    is_superuser: bool = False,
    role: UserRole | None = None,
) -> User:
    user = user_repo.create_user(
        session=session,
        user_create=UserCreate(
            email=f"{'admin' if is_superuser else 'user'}-{datetime.now(timezone.utc).timestamp()}@example.com",
            password="strongpass123",
            role=role or (UserRole.admin if is_superuser else UserRole.student),
        ),
    )
    session.commit()
    session.refresh(user)
    return user


def _seed_lxc_template(
    session: Session,
    *,
    pve_vmid: int = 9100,
    status: VMTemplateStatus = VMTemplateStatus.ready,
) -> VMTemplate:
    template = VMTemplate(
        pve_vmid=pve_vmid,
        name=f"lab-template-{pve_vmid}",
        node="pve-a",
        resource_type="lxc",
        status=status,
        visibility=VMTemplateVisibility.global_,
    )
    session.add(template)
    session.commit()
    return template


def test_vm_request_create_preserves_environment_type(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _create_user(db)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_availability_service.validate_request_window",
        lambda **kwargs: None,
    )
    request_in = VMRequestCreate(
        reason="Need a custom environment for backend testing",
        resource_type="vm",
        hostname="env-check",
        cores=2,
        memory=2048,
        password="strongpass123",
        storage="fast-ssd",
        environment_type="ML Lab",
        template_id=9000,
        disk_size=32,
        username="student",
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
    )

    result = vm_request_service.create(session=db, request_in=request_in, user=user)

    db.expire_all()
    saved = db.exec(select(VMRequest).where(VMRequest.id == result.id)).first()
    assert saved is not None
    assert result.environment_type == "ML Lab"
    assert saved.environment_type == "ML Lab"
    assert saved.storage == "fast-ssd"
    # 申請人自訂的密碼只以雜湊留在申請單上，沒有可還原的副本
    assert saved.password is None
    assert hash_matches("strongpass123", saved.password_hash)


def test_gpu_profile_is_validated_against_placement_target(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.proxmox import gpu_service

    user = _create_user(db)
    admin = _create_user(db, role=UserRole.admin)
    template = VMTemplate(
        pve_vmid=9000,
        name="gpu-template",
        node="a1",
        resource_type="qemu",
        status=VMTemplateStatus.ready,
        visibility=VMTemplateVisibility.global_,
    )
    db.add(template)
    db.commit()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_availability_service.validate_request_window",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        vm_request_service.quota_service, "check_quota", lambda *_args, **_kwargs: None
    )
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu0"
        mapping_calls.append(node)
        profile = "nv-1" if node == "a1" else "nv-2"
        return SimpleNamespace(profiles=[SimpleNamespace(mdev_type=profile)])

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)

    def fake_rebuild(*, session, requests):
        request = requests[-1]
        return {
            request.id: SimpleNamespace(
                node="b1", strategy="test", plan=SimpleNamespace(feasible=True)
            )
        }

    monkeypatch.setattr(
        vm_request_service.vm_request_placement_service,
        "rebuild_reserved_assignments",
        fake_rebuild,
    )
    request_in = VMRequestCreate(
        reason="Need a GPU only available on the placement target",
        resource_type="vm",
        hostname="gpu-target",
        cores=2,
        memory=2048,
        password="strongpass123",
        storage="fast-ssd",
        template_id=template.pve_vmid,
        disk_size=32,
        username="student",
        gpu_mapping_id="gpu0",
        gpu_mdev_profile="nv-2",
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
    )

    created = vm_request_service.create(session=db, request_in=request_in, user=user)
    reviewed = vm_request_service.review(
        session=db,
        request_id=created.id,
        review_data=VMRequestReview(status="approved"),
        reviewer=admin,
    )

    assert reviewed.assigned_node == "b1"
    assert mapping_calls == ["b1"]


def test_windows_vm_request_keeps_the_password_encrypted_until_provisioning(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cloudbase-init 只收明文：Windows 是唯一在建機前暫存可還原密碼的申請單。"""
    user = _create_user(db)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_availability_service.validate_request_window",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.template_is_windows",
        lambda template_id: True,
    )
    request_in = VMRequestCreate(
        reason="Need a Windows machine for the desktop support course",
        resource_type="vm",
        hostname="win-check",
        cores=2,
        memory=4096,
        # Windows 會拒絕不合複雜度的密碼（見 test_windows_login_password）
        password="StrongPass123",
        storage="fast-ssd",
        template_id=9000,
        disk_size=64,
        username="student",
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
    )

    result = vm_request_service.create(session=db, request_in=request_in, user=user)

    db.expire_all()
    saved = db.exec(select(VMRequest).where(VMRequest.id == result.id)).first()
    assert saved is not None
    assert saved.password_hash is None
    assert saved.password is not None
    assert decrypt_value(saved.password) == "StrongPass123"


def test_admin_scheduled_request_stays_pending(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _create_user(db, role=UserRole.admin)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_availability_service.validate_request_window",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service._approve_and_place",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("should not auto approve")
        ),
    )

    request_in = VMRequestCreate(
        reason="Need a scheduled VM for a reviewed admin request",
        resource_type="vm",
        hostname="admin-scheduled-review",
        cores=2,
        memory=2048,
        password="strongpass123",
        storage="fast-ssd",
        template_id=9000,
        disk_size=32,
        username="labuser",
        mode="scheduled",
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
    )

    result = vm_request_service.create(session=db, request_in=request_in, user=admin)

    db.expire_all()
    saved = db.exec(select(VMRequest).where(VMRequest.id == result.id)).first()
    assert saved is not None
    assert saved.status == VMRequestStatus.pending
    assert saved.reviewer_id is None
    assert saved.assigned_node is None


def test_admin_immediate_request_is_auto_approved(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _create_user(db, role=UserRole.admin)
    calls: list[uuid.UUID] = []

    def fake_approve_and_place(
        *, session: Session, db_request: VMRequest, reviewer_id: uuid.UUID
    ):
        db_request.status = VMRequestStatus.approved
        db_request.reviewer_id = reviewer_id
        db_request.assigned_node = "pve-a"
        db_request.desired_node = "pve-a"
        session.add(db_request)
        session.flush()
        return None

    monkeypatch.setattr(
        "app.services.vm.vm_request_service._approve_and_place",
        fake_approve_and_place,
    )
    monkeypatch.setattr(
        "app.services.scheduling.provision_pool.submit_provision",
        lambda _session, *, request_id, **_kwargs: calls.append(request_id),
    )


    request_in = VMRequestCreate(
        reason="Need an immediate VM for admin maintenance",
        resource_type="vm",
        hostname="admin-immediate",
        cores=2,
        memory=2048,
        password="strongpass123",
        storage="fast-ssd",
        template_id=9000,
        disk_size=32,
        username="labuser",
        mode="immediate",
    )

    result = vm_request_service.create(session=db, request_in=request_in, user=admin)

    db.expire_all()
    saved = db.exec(select(VMRequest).where(VMRequest.id == result.id)).first()
    assert saved is not None
    assert saved.status == VMRequestStatus.approved
    assert saved.reviewer_id == admin.id
    assert saved.start_at is not None
    assert calls == [saved.id]


def test_vm_request_create_rejects_unavailable_window(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _create_user(db)
    now = datetime.now(timezone.utc)
    request_in = VMRequestCreate(
        reason="Need a custom environment for backend testing",
        resource_type="vm",
        hostname="env-check-blocked",
        cores=2,
        memory=2048,
        password="strongpass123",
        storage="fast-ssd",
        environment_type="ML Lab",
        template_id=9000,
        disk_size=32,
        username="student",
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
    )

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_availability_service.validate_request_window",
        lambda **kwargs: (_ for _ in ()).throw(
            BadRequestError("No node is available for the requested time window.")
        ),
    )

    with pytest.raises(BadRequestError):
        vm_request_service.create(session=db, request_in=request_in, user=user)


def test_legacy_quick_template_mode_is_rejected(db: Session) -> None:
    """舊的自助模式會自動核准，已停用；學生只能走快速練習或一般申請。"""
    user = _create_user(db, role=UserRole.student)
    _seed_lxc_template(db, pve_vmid=9100)
    request_in = VMRequestCreate(
        reason="Need a short PostgreSQL lab environment",
        resource_type="lxc",
        hostname="quick-pg",
        cores=2,
        memory=2048,
        password="strongpass123",
        template_id=9100,
        rootfs_size=16,
        mode="quick_template",
    )

    with pytest.raises(BadRequestError, match="已停用"):
        vm_request_service.create(session=db, request_in=request_in, user=user)


def test_legacy_quick_template_mode_is_rejected_without_a_template(
    db: Session,
) -> None:
    """停用後不論帶不帶範本都不接受，錯誤訊息一致。"""
    user = _create_user(db, role=UserRole.student)
    now = datetime.now(timezone.utc)
    request_in = VMRequestCreate(
        reason="Need a short lab without a template",
        resource_type="lxc",
        hostname="quick-bad",
        cores=2,
        memory=2048,
        password="strongpass123",
        ostemplate="local:vztmpl/ubuntu-24.04.tar.zst",
        rootfs_size=16,
        mode="quick_template",
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
    )

    with pytest.raises(BadRequestError, match="已停用"):
        vm_request_service.create(session=db, request_in=request_in, user=user)


def test_unready_template_is_rejected(
    db: Session,
) -> None:
    """未就緒範本在範本驗證階段就被拒，尚未走到模式停用檢查。"""
    user = _create_user(db, role=UserRole.student)
    _seed_lxc_template(db, pve_vmid=9200, status=VMTemplateStatus.creating)
    request_in = VMRequestCreate(
        reason="Need a short lab from an unfinished template",
        resource_type="lxc",
        hostname="quick-bad",
        cores=2,
        memory=2048,
        password="strongpass123",
        template_id=9200,
        rootfs_size=16,
        mode="quick_template",
    )

    with pytest.raises(BadRequestError, match="尚未就緒"):
        vm_request_service.create(session=db, request_in=request_in, user=user)


def test_quick_template_approval_does_not_rebuild_existing_reservations(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    reviewer_id = uuid.uuid4()
    existing = VMRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        reason="research reservation should stay assigned",
        request_kind="research",
        resource_type="lxc",
        hostname="research-reservation",
        cores=4,
        memory=8192,
        password="encrypted",
        storage="local-lvm",
        environment_type="Research",
        status=VMRequestStatus.approved,
        start_at=now - timedelta(minutes=10),
        end_at=now + timedelta(hours=4),
        assigned_node="research-node",
        desired_node="research-node",
        created_at=now - timedelta(hours=1),
    )
    quick = VMRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        reason="quick template",
        request_kind="quick_template",
        resource_type="lxc",
        hostname="quick-template",
        cores=1,
        memory=1024,
        password="encrypted",
        storage="local-lvm",
        environment_type="Quick",
        rootfs_size=8,
        status=VMRequestStatus.pending,
        start_at=now,
        end_at=now + timedelta(hours=3),
        created_at=now,
    )
    db.add(existing)
    db.add(quick)
    db.commit()
    db.refresh(existing)
    db.refresh(quick)

    def _fail_rebuild(**kwargs):
        raise AssertionError("quick templates must not rebuild existing reservations")

    def _fake_select_reserved_target_node(*, db_request, reserved_requests, **kwargs):
        assert db_request.id == quick.id
        assert [item.assigned_node for item in reserved_requests] == ["research-node"]
        return SimpleNamespace(
            node="quick-node",
            strategy="priority_dominant_share",
            plan=SimpleNamespace(feasible=True),
        )

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.rebuild_reserved_assignments",
        _fail_rebuild,
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.select_reserved_target_node",
        _fake_select_reserved_target_node,
    )

    selection = vm_request_service._approve_and_place(
        session=db,
        db_request=quick,
        reviewer_id=reviewer_id,
    )

    assert selection.node == "quick-node"
    assert quick.status == VMRequestStatus.approved
    assert quick.assigned_node == "quick-node"
    assert existing.assigned_node == "research-node"


def test_vm_request_review_rolls_back_and_cleans_up_on_failure(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _create_user(db)
    reviewer = _create_user(db, is_superuser=True)
    now = datetime.now(timezone.utc)
    request = VMRequest(
        user_id=user.id,
        reason="Need a VM for rollback coverage",
        resource_type="vm",
        hostname="rollback-vm",
        cores=2,
        memory=2048,
        password=encrypt_value("strongpass123"),
        storage="local-lvm",
        environment_type="Rollback Test",
        template_id=123,
        disk_size=20,
        username="student",
        status=VMRequestStatus.pending,
        start_at=now + timedelta(hours=2),
        end_at=now + timedelta(hours=4),
        created_at=now,
    )
    db.add(request)
    db.commit()
    db.refresh(request)

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.rebuild_reserved_assignments",
        lambda **kwargs: {
            request.id: SimpleNamespace(
                node="pve-a",
                strategy="priority_dominant_share",
                plan=SimpleNamespace(feasible=True),
            )
        },
    )

    def _raise_audit(*args, **kwargs):
        raise RuntimeError("audit failure")

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.audit_service.log_action",
        _raise_audit,
    )

    with pytest.raises(ProvisioningError):
        vm_request_service.review(
            session=db,
            request_id=request.id,
            review_data=VMRequestReview(status=VMRequestStatus.approved),
            reviewer=reviewer,
        )

    db.expire_all()
    refreshed = db.exec(select(VMRequest).where(VMRequest.id == request.id)).first()
    assert refreshed is not None
    assert refreshed.status == VMRequestStatus.pending
    assert refreshed.vmid is None
    assert refreshed.reviewer_id is None
    assert refreshed.assigned_node is None
    assert refreshed.placement_strategy_used is None


def test_vm_request_review_locks_overlapping_requests(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _create_user(db)
    reviewer = _create_user(db, is_superuser=True)
    now = datetime.now(timezone.utc)
    request = VMRequest(
        user_id=user.id,
        reason="Need a VM for scheduled class usage",
        resource_type="vm",
        hostname="lock-window-vm",
        cores=2,
        memory=2048,
        password=encrypt_value("strongpass123"),
        storage="local-lvm",
        environment_type="Lock Window Test",
        template_id=123,
        disk_size=20,
        username="student",
        status=VMRequestStatus.pending,
        start_at=now + timedelta(hours=2),
        end_at=now + timedelta(hours=4),
        created_at=now,
    )
    db.add(request)
    db.commit()
    db.refresh(request)

    captured: dict[str, datetime] = {}

    def _lock_window(**kwargs):
        captured["start_at"] = kwargs["window_start"]
        captured["end_at"] = kwargs["window_end"]
        return [request]

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_repo.lock_overlapping_vm_requests_for_window",
        _lock_window,
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.audit_service.log_action",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.rebuild_reserved_assignments",
        lambda **kwargs: {
            request.id: SimpleNamespace(
                node="pve-a",
                strategy="priority_dominant_share",
                plan=SimpleNamespace(feasible=True),
            )
        },
    )

    vm_request_service.review(
        session=db,
        request_id=request.id,
        review_data=VMRequestReview(status=VMRequestStatus.approved),
        reviewer=reviewer,
    )

    assert captured["start_at"] == request.start_at.replace(tzinfo=timezone.utc)
    assert captured["end_at"] == request.end_at.replace(tzinfo=timezone.utc)


def test_vm_request_review_assigns_reserved_node(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _create_user(db)
    reviewer = _create_user(db, is_superuser=True)
    now = datetime.now(timezone.utc)
    request = VMRequest(
        user_id=user.id,
        reason="Need a VM for scheduled class usage",
        resource_type="vm",
        hostname="reserved-node-vm",
        cores=2,
        memory=2048,
        password=encrypt_value("strongpass123"),
        storage="local-lvm",
        environment_type="Reserved Node Test",
        template_id=123,
        disk_size=20,
        username="student",
        status=VMRequestStatus.pending,
        start_at=now + timedelta(hours=2),
        end_at=now + timedelta(hours=4),
        created_at=now,
    )
    db.add(request)
    db.commit()
    db.refresh(request)

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.audit_service.log_action",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.rebuild_reserved_assignments",
        lambda **kwargs: {
            request.id: SimpleNamespace(
                node="pve-a",
                strategy="priority_dominant_share",
                plan=SimpleNamespace(feasible=True),
            )
        },
    )

    result = vm_request_service.review(
        session=db,
        request_id=request.id,
        review_data=VMRequestReview(status=VMRequestStatus.approved),
        reviewer=reviewer,
    )

    db.expire_all()
    refreshed = db.exec(select(VMRequest).where(VMRequest.id == request.id)).first()
    assert refreshed is not None
    assert result.status == VMRequestStatus.approved
    assert result.assigned_node == "pve-a"
    assert result.placement_strategy_used == "priority_dominant_share"
    assert refreshed.status == VMRequestStatus.approved
    assert refreshed.assigned_node == "pve-a"
    assert refreshed.placement_strategy_used == "priority_dominant_share"


def test_approve_keeps_running_status_of_request_being_cloned(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """核准新申請會重排同時段的其他申請；正在 clone 的那張不能被改回 idle。"""
    from app.models import VMProvisioningStatus

    user = _create_user(db)
    reviewer = _create_user(db, is_superuser=True)
    now = datetime.now(timezone.utc)

    def _request(hostname: str, **fields) -> VMRequest:
        return VMRequest(
            user_id=user.id,
            reason="clone in flight",
            resource_type="vm",
            hostname=hostname,
            cores=2,
            memory=2048,
            password=encrypt_value("strongpass123"),
            storage="local-lvm",
            environment_type="Clone In Flight",
            template_id=123,
            disk_size=20,
            username="student",
            start_at=now + timedelta(hours=2),
            end_at=now + timedelta(hours=4),
            created_at=now,
            **fields,
        )

    cloning = _request(
        "cloning-vm",
        status=VMRequestStatus.approved,
        assigned_node="pve-a",
        desired_node="pve-a",
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=now,
    )
    pending = _request("new-vm", status=VMRequestStatus.pending)
    db.add(cloning)
    db.add(pending)
    db.commit()
    db.refresh(cloning)
    db.refresh(pending)

    selection = SimpleNamespace(
        node="pve-a",
        strategy="priority_dominant_share",
        plan=SimpleNamespace(feasible=True),
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.rebuild_reserved_assignments",
        lambda **kwargs: {cloning.id: selection, pending.id: selection},
    )

    vm_request_service._approve_and_place(
        session=db, db_request=pending, reviewer_id=reviewer.id
    )

    assert cloning.provisioning_status == VMProvisioningStatus.running
    assert pending.provisioning_status == VMProvisioningStatus.idle


def test_vm_request_review_context_includes_runtime_and_projection(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _create_user(db)
    reviewer = _create_user(db, is_superuser=True)
    now = datetime.now(timezone.utc)
    approved = VMRequest(
        user_id=user.id,
        reason="Approved overlap request",
        resource_type="vm",
        hostname="approved-overlap",
        cores=2,
        memory=2048,
        password=encrypt_value("strongpass123"),
        storage="local-lvm",
        environment_type="Review Context",
        template_id=200,
        disk_size=20,
        username="student",
        status=VMRequestStatus.approved,
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
        vmid=801,
        assigned_node="pve-a",
        desired_node="pve-a",
        actual_node="pve-a",
        created_at=now - timedelta(minutes=5),
    )
    pending = VMRequest(
        user_id=user.id,
        reason="Pending request for review context",
        resource_type="vm",
        hostname="pending-review",
        cores=2,
        memory=2048,
        password=encrypt_value("strongpass123"),
        storage="local-lvm",
        environment_type="Review Context",
        template_id=201,
        disk_size=20,
        username="student",
        status=VMRequestStatus.pending,
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=3),
        created_at=now,
    )
    db.add(approved)
    db.add(pending)
    db.commit()
    db.refresh(approved)
    db.refresh(pending)

    monkeypatch.setattr(
        "app.services.vm.vm_request_service.proxmox_service.list_nodes",
        lambda: [
            {"node": "pve-a"},
            {"node": "pve-b"},
            {"node": "pve-c"},
            {"node": "pve-d"},
        ],
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.proxmox_service.list_all_resources",
        lambda: [
            {
                "vmid": 801,
                "name": "approved-overlap",
                "node": "pve-a",
                "type": "qemu",
                "status": "running",
                "pool": "SkyLab",
            }
        ],
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_repo.list_active_approved_vm_requests",
        lambda **kwargs: [],
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.get_preview_node_scores",
        lambda **kwargs: [],
    )
    monkeypatch.setattr(
        "app.services.vm.vm_request_service.vm_request_placement_service.rebuild_reserved_assignments",
        lambda **kwargs: {
            # 已建好的機器（有 vmid）重排時不重新選點，不會有 selection；
            # 只有待審的申請會拿到落點。
            pending.id: SimpleNamespace(
                node="pve-b",
                strategy="priority_dominant_share",
                plan=SimpleNamespace(
                    feasible=True,
                    summary="pending summary",
                    rationale=["因為可降低 pve-a 的整體負載尖峰風險。"],
                    warnings=["rebalance warning"],
                ),
            ),
        },
    )

    context = vm_request_service.get_review_context(
        session=db,
        request_id=pending.id,
        current_user=reviewer,
    )

    assert context.projected_node == "pve-b"
    assert context.placement_strategy == "priority_dominant_share"
    assert context.summary == "pending summary"
    assert context.reasons == ["因為可降低 pve-a 的整體負載尖峰風險。"]
    assert context.warnings == ["rebalance warning"]
    assert context.cluster_nodes == ["pve-a", "pve-b", "pve-c", "pve-d"]
    assert len(context.current_running_resources) == 1
    assert context.current_running_resources[0].vmid == 801
    assert context.current_running_resources[0].linked_request_id is None
    assert context.overlapping_approved_requests[0].is_current_request is True
    assert context.overlapping_approved_requests[0].projected_node == "pve-b"
    assert context.overlapping_approved_requests[1].hostname == "approved-overlap"
    # 已建好的機器不重新投影：沒有落點，也不會出現在 projected_nodes。
    assert context.overlapping_approved_requests[1].projected_node is None
    assert {item.node for item in context.projected_nodes} == {"pve-b"}
