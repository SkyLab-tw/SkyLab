"""Split from tests/test_backend_workflows.py: spec-change requests & resource deletion.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""

import random
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlmodel import Session, select

from app.exceptions import (
    BadRequestError,
    ConflictError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.models import (
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
)
from app.schemas import (
    SpecChangeRequestCreate,
    SpecChangeRequestReview,
    VMCreateRequest,
)
from app.services.proxmox import provisioning_service
from app.services.vm import (
    spec_change_service,
)
from tests.utils.backend_workflows import create_workflow_user, seed_subnet_config
from tests.utils.sqlite import sqlite_engine


@pytest.fixture()
def db() -> Session:
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session


def _fresh_vmid() -> int:
    """共用測試 DB 不清資料；同一 vmid 只能有一張處理中的規格申請，所以每次換號。"""
    return random.randint(700_000, 999_999)


def _owned_resource(db: Session, *, user: User, vmid: int) -> Resource:
    resource = Resource(
        vmid=vmid,
        user_id=user.id,
        environment_type="Owned VM",
        created_at=datetime.now(timezone.utc),
    )
    db.add(resource)
    db.commit()
    return resource


def _spec_request(
    db: Session,
    *,
    user: User,
    vmid: int,
    status: SpecChangeRequestStatus = SpecChangeRequestStatus.pending,
    **overrides,
) -> SpecChangeRequest:
    fields = {
        "vmid": vmid,
        "resource_vmid": vmid if db.get(Resource, vmid) is not None else None,
        "user_id": user.id,
        "change_type": SpecChangeType.cpu,
        "reason": "Need more CPU for workload spikes",
        "current_cpu": 2,
        "requested_cpu": 4,
        "status": status,
        "created_at": datetime.now(timezone.utc),
    }
    fields.update(overrides)
    request = SpecChangeRequest(**fields)
    db.add(request)
    db.commit()
    db.refresh(request)
    return request


def _fake_spec_proxmox(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: str = "stopped",
    specs: dict | None = None,
    fail_update: bool = False,
) -> SimpleNamespace:
    calls: list[str] = []

    def update_config(*_args, **_kwargs):
        calls.append("update_config")
        if fail_update:
            raise ProxmoxError("apply failed")

    fake = SimpleNamespace(
        calls=calls,
        find_resource=lambda vmid: {
            "node": "node-a",
            "type": "qemu",
            "vmid": vmid,
            "name": "vm-a",
        },
        get_current_specs=lambda *_a, **_k: (
            specs or {"cpu": 2, "memory": 2048, "disk": 20}
        ),
        get_status=lambda *_a, **_k: {"status": status},
        control=lambda *_a, **_k: calls.append("control"),
        update_config=update_config,
        resize_disk=lambda *_a, **_k: calls.append("resize_disk"),
        list_all_resources=lambda: [],
    )
    monkeypatch.setattr(spec_change_service, "proxmox_service", fake)
    # 節點容量另有 tests/services/test_spec_change_node_capacity.py 測；這裡假設放得下
    monkeypatch.setattr(
        spec_change_service, "_node_capacity_issues", lambda *_a, **_k: []
    )
    # 配額另有專測；這裡假設配額放得下，免得 get_usage 打到未替身的 PVE 清單
    monkeypatch.setattr(
        spec_change_service.quota_service, "check_quota", lambda *_a, **_k: None
    )
    return fake


def _reload_spec_request(db: Session, request_id: uuid.UUID) -> SpecChangeRequest:
    db.expire_all()
    refreshed = db.exec(
        select(SpecChangeRequest).where(SpecChangeRequest.id == request_id)
    ).first()
    assert refreshed is not None
    return refreshed


def test_spec_change_review_refuses_approval_when_resource_is_gone(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resource_vmid 已 SET NULL（機器刪掉）就不能核准：VMID 會被新機器回收。"""
    user = create_workflow_user(db)
    reviewer = create_workflow_user(db, is_superuser=True)
    request = _spec_request(db, user=user, vmid=_fresh_vmid())  # no Resource row
    assert request.resource_vmid is None
    _fake_spec_proxmox(monkeypatch)

    with pytest.raises(BadRequestError):
        spec_change_service.review(
            session=db,
            request_id=request.id,
            review_data=SpecChangeRequestReview(
                status=SpecChangeRequestStatus.approved
            ),
            reviewer=reviewer,
        )

    refreshed = _reload_spec_request(db, request.id)
    assert refreshed.status == SpecChangeRequestStatus.pending
    assert refreshed.reviewer_id is None


def test_spec_change_review_schema_only_accepts_a_decision() -> None:
    with pytest.raises(ValidationError):
        SpecChangeRequestReview(status=SpecChangeRequestStatus.pending)
    with pytest.raises(ValidationError):
        SpecChangeRequestReview(status=SpecChangeRequestStatus.cancelled)


def test_spec_change_create_blocks_second_open_request_for_same_vmid(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = create_workflow_user(db, is_superuser=True)
    vmid = _fresh_vmid()
    _owned_resource(db, user=admin, vmid=vmid)
    _fake_spec_proxmox(monkeypatch)
    payload = SpecChangeRequestCreate(
        vmid=vmid,
        change_type=SpecChangeType.combined,
        reason="Need more CPU for workload spikes",
        requested_cpu=4,
    )

    first = spec_change_service.create(session=db, request_in=payload, user=admin)
    assert first.status == SpecChangeRequestStatus.pending

    with pytest.raises(ConflictError):
        spec_change_service.create(session=db, request_in=payload, user=admin)

    # once the first one is cancelled a new request is allowed again
    spec_change_service.cancel(session=db, request_id=first.id, user=admin)
    second = spec_change_service.create(session=db, request_in=payload, user=admin)
    assert second.id != first.id


def test_spec_change_apply_submits_background_task(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = create_workflow_user(db)
    vmid = _fresh_vmid()
    _owned_resource(db, user=user, vmid=vmid)
    request = _spec_request(
        db, user=user, vmid=vmid, status=SpecChangeRequestStatus.approved
    )
    _fake_spec_proxmox(monkeypatch)
    submitted: list[dict] = []

    def fake_submit_sync(func, *args, **kwargs):
        submitted.append({"func": func, "args": args, "task_id": kwargs.get("task_id")})
        return kwargs["task_id"]

    monkeypatch.setattr(
        spec_change_service.background_tasks, "submit_sync", fake_submit_sync
    )
    monkeypatch.setattr(
        spec_change_service.background_tasks, "is_active", lambda _tid: bool(submitted)
    )

    accepted = spec_change_service.apply(session=db, request_id=request.id, user=user)

    assert submitted and submitted[0]["func"] is spec_change_service._run_apply
    assert accepted.task_id == f"spec-apply-{request.id}"
    assert accepted.request.apply_status == "applying"
    refreshed = _reload_spec_request(db, request.id)
    assert refreshed.apply_started_at is not None
    assert refreshed.applied_at is None

    # a second click while the task is active is refused
    with pytest.raises(ConflictError):
        spec_change_service.apply(session=db, request_id=request.id, user=user)


def test_spec_change_apply_refuses_non_owner(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = create_workflow_user(db)
    stranger = create_workflow_user(db)
    vmid = _fresh_vmid()
    _owned_resource(db, user=owner, vmid=vmid)
    request = _spec_request(
        db, user=owner, vmid=vmid, status=SpecChangeRequestStatus.approved
    )
    _fake_spec_proxmox(monkeypatch)

    with pytest.raises(PermissionDeniedError):
        spec_change_service.apply(session=db, request_id=request.id, user=stranger)


def test_spec_change_cancel_by_requester(db: Session) -> None:
    user = create_workflow_user(db)
    request = _spec_request(db, user=user, vmid=_fresh_vmid())

    result = spec_change_service.cancel(session=db, request_id=request.id, user=user)

    assert result.status == SpecChangeRequestStatus.cancelled
    assert result.review_comment == "Cancelled by requester"

    applied = _spec_request(
        db,
        user=user,
        vmid=_fresh_vmid(),
        status=SpecChangeRequestStatus.approved,
        applied_at=datetime.now(timezone.utc),
    )
    with pytest.raises(BadRequestError):
        spec_change_service.cancel(session=db, request_id=applied.id, user=user)


def test_create_vm_uses_template_node_and_normalizes_disk_size(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = create_workflow_user(db)
    seed_subnet_config(db)
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.next_vmid",
        lambda: 900,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.find_vm_template",
        lambda template_id: {"vmid": template_id, "node": "node-b"},
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.template_is_windows",
        lambda template_id: False,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.get_config",
        lambda node, vmid, resource_type, **_kw: {"balloon": 1024},
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.resolve_target_storage",
        lambda node, requested_storage, required_content: requested_storage,
    )

    def _clone_vm(node, template_id, **clone_config):
        captured["clone"] = (node, template_id, clone_config)
        return "UPID:clone"

    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.clone_vm",
        _clone_vm,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.update_config",
        lambda node, vmid, resource_type, **config: captured.setdefault(
            "update", (node, vmid, resource_type, config)
        ),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.resize_disk",
        lambda node, vmid, resource_type, disk, size: captured.setdefault(
            "resize", (node, vmid, resource_type, disk, size)
        ),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.control",
        lambda node, vmid, resource_type, action: captured.setdefault(
            "control", (node, vmid, resource_type, action)
        ),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.firewall_service.setup_default_rules",
        lambda node, vmid, resource_type, **_kw: captured.setdefault(
            "firewall", (node, vmid, resource_type)
        ),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.audit_service.log_action",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="SkyLab"),
    )

    result = provisioning_service.create_vm(
        session=db,
        user_id=user.id,
        vm_data=VMCreateRequest(
            hostname="template-node-check",
            template_id=777,
            username="student",
            password="strongpass123",
            cores=4,
            memory=4096,
            disk_size=40,
            storage="fast-ssd",
            environment_type="Node Aware",
            start=True,
        ),
    )

    db.expire_all()
    saved = db.exec(select(Resource).where(Resource.vmid == 900)).first()
    assert saved is not None
    assert captured["clone"] == (
        "node-b",
        777,
        {
            "newid": 900,
            "name": "template-node-check",
            "full": 1,
            "storage": "fast-ssd",
            "pool": "SkyLab",
        },
    )
    assert captured["resize"] == ("node-b", 900, "qemu", "scsi0", "40G")
    assert captured["control"] == ("node-b", 900, "qemu", "start")
    assert saved.environment_type == "Node Aware"
    assert result.vmid == 900
