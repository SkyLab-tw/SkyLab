"""app.services.vm.vm_request_service 的分支補測（記憶體 SQLite + 假放置／PVE）。"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.models import (
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplateStatus,
    VMTemplateVisibility,
)
from app.schemas import VMRequestCreate, VMRequestReview
from app.services.vm import vm_request_service as svc
from app.services.vm.pending_capacity import CapacityError

ADMIN = SimpleNamespace(id=uuid.uuid4(), role=UserRole.admin, email="admin@example.com")
TEACHER = SimpleNamespace(
    id=uuid.uuid4(), role=UserRole.teacher, email="teacher@example.com"
)
STUDENT = SimpleNamespace(
    id=uuid.uuid4(), role=UserRole.student, email="student@example.com"
)


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture()
def no_audit(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(svc.audit_service, "log_action", lambda **kw: calls.append(kw))
    return calls


def _now() -> datetime:
    return datetime.now(UTC)


def _vm_request(db: Session | None = None, **overrides: Any) -> VMRequest:
    fields: dict[str, Any] = {
        "user_id": STUDENT.id,
        "reason": "Need a machine for coursework",
        "resource_type": "vm",
        "hostname": f"host-{uuid.uuid4().hex[:6]}",
        "template_id": 9000,
        "status": VMRequestStatus.pending,
        "start_at": _now() + timedelta(hours=1),
        "end_at": _now() + timedelta(hours=3),
        "created_at": _now(),
    }
    fields.update(overrides)
    request = VMRequest(**fields)
    if db is not None:
        db.add(request)
        db.commit()
        db.refresh(request)
    return request


def _selection(node: str | None = "pve-a", **plan: Any) -> SimpleNamespace:
    plan_values: dict[str, Any] = {
        "feasible": True,
        "summary": "ok",
        "rationale": [],
        "warnings": [],
    }
    plan_values.update(plan)
    return SimpleNamespace(
        node=node, strategy="dominant_share", plan=SimpleNamespace(**plan_values)
    )


# ---------------------------------------------------------------------------
# 密碼
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _approve_and_place
# ---------------------------------------------------------------------------


def test_approve_without_window_and_quick_template_without_node(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _vm_request(db, start_at=None, end_at=None, request_kind="quick_template")
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node",
        lambda **_k: None,
    )
    with pytest.raises(BadRequestError):
        svc._approve_and_place(session=db, db_request=request, reviewer_id=ADMIN.id)


def test_approve_rebuild_updates_other_requests(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    provisioned = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        vmid=801,
        actual_node="pve-a",
        provisioning_status=VMProvisioningStatus.completed,
    )
    pinned = _vm_request(
        db, status=VMRequestStatus.approved, start_at=start, end_at=end
    )
    running = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        provisioning_status=VMProvisioningStatus.running,
    )
    current = _vm_request(db, start_at=start, end_at=end)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "provisioning_pinned_node",
        lambda request: "pve-z" if request.id == pinned.id else None,
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {
            running.id: _selection("pve-b"),
            current.id: _selection("pve-c"),
        },
    )

    selection = svc._approve_and_place(
        session=db, db_request=current, reviewer_id=ADMIN.id
    )

    assert selection.node == "pve-c"
    assert provisioned.provisioning_status == VMProvisioningStatus.completed
    assert provisioned.assigned_node == "pve-a"
    assert pinned.assigned_node is None
    assert running.provisioning_status == VMProvisioningStatus.running
    assert running.assigned_node == "pve-b"
    assert current.status == VMRequestStatus.approved


def test_approve_rebuild_preserves_pending_start_owed(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有 vmid、狀態 pending 的申請還欠一次開機（retry 設的），核准其他
    時段重疊的申請時只可同步節點，不可改成 completed 或清掉錯誤訊息。"""
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    pending_start = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        vmid=803,
        actual_node="pve-a",
        provisioning_status=VMProvisioningStatus.pending,
        provisioning_error="start failed",
    )
    current = _vm_request(db, start_at=start, end_at=end)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {current.id: _selection("pve-c")},
    )

    svc._approve_and_place(session=db, db_request=current, reviewer_id=ADMIN.id)

    assert pending_start.provisioning_status == VMProvisioningStatus.pending
    assert pending_start.provisioning_error == "start failed"
    assert pending_start.assigned_node == "pve-a"
    assert pending_start.desired_node == "pve-a"
    assert pending_start.actual_node == "pve-a"


def test_approve_rebuild_rejects_provisioned_request_without_node(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    provisioned = _vm_request(
        db, status=VMRequestStatus.approved, start_at=start, end_at=end, vmid=802
    )
    current = _vm_request(db, start_at=start, end_at=end)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {current.id: _selection("pve-c")},
    )
    with pytest.raises(BadRequestError) as exc_info:
        svc._approve_and_place(session=db, db_request=current, reviewer_id=ADMIN.id)
    assert exc_info.value.message == t(
        "vm_request.provisioned_request_no_node", request_id=provisioned.id
    )


def test_approve_rebuild_preserves_structured_capacity_error(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = _vm_request(db)
    error = CapacityError("reserved storage pool is full")

    def fail_rebuild(**_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        fail_rebuild,
    )

    with pytest.raises(CapacityError) as exc_info:
        svc._approve_and_place(session=db, db_request=current, reviewer_id=ADMIN.id)

    assert exc_info.value is error


def test_approve_rebuild_requires_selection(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = _vm_request(db, end_at=None)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {},
    )
    with pytest.raises(BadRequestError):
        svc._approve_and_place(session=db, db_request=current, reviewer_id=ADMIN.id)


def test_approve_does_not_validate_other_request_gpu_profile(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R1 落點 pve-a 不支援它的規格，但核准不相干的 N 時不可被 R1 的規格擋住：
    # R1 保留原落點，由它自己建機時的檢查處理。
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    r1 = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        assigned_node="pve-a",
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
    )
    current = _vm_request(
        db,
        start_at=start,
        end_at=end,
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {r1.id: _selection("pve-a"), current.id: _selection("pve-b")},
    )

    def _validate(request, _node):
        if request.id == r1.id:
            raise BadRequestError("other request profile unsupported")

    monkeypatch.setattr(svc, "_validate_gpu_profile_for_request", _validate)

    selection = svc._approve_and_place(
        session=db, db_request=current, reviewer_id=ADMIN.id
    )

    assert selection.node == "pve-b"
    assert r1.assigned_node == "pve-a"


def test_approve_validates_own_gpu_profile_node(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 正在核准的申請自己選到的節點沒有它的規格，仍要回 400。
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    current = _vm_request(
        db,
        start_at=start,
        end_at=end,
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {current.id: _selection("pve-a")},
    )
    monkeypatch.setattr(
        svc,
        "_validate_gpu_profile_for_request",
        lambda request, _node: (_ for _ in ()).throw(
            BadRequestError("profile unsupported on selected node")
        ),
    )

    with pytest.raises(BadRequestError):
        svc._approve_and_place(session=db, db_request=current, reviewer_id=ADMIN.id)


def test_approve_validates_moved_existing_request_gpu_profile(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 既有申請被重排改到新節點時，要對新節點驗證它的 GPU 規格。
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    r1 = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        assigned_node="pve-a",
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
    )
    current = _vm_request(db, start_at=start, end_at=end)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {r1.id: _selection("pve-b"), current.id: _selection("pve-c")},
    )

    def _validate(request, _node):
        if request.id == r1.id:
            raise BadRequestError("moved request profile unsupported")

    monkeypatch.setattr(svc, "_validate_gpu_profile_for_request", _validate)

    with pytest.raises(BadRequestError):
        svc._approve_and_place(session=db, db_request=current, reviewer_id=ADMIN.id)


def test_approve_skips_gpu_mapping_lookup_for_unchanged_existing_request(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 既有申請落點不變時不可再讀 mapping：mapping 所在連線離線也不可擋下
    # 新申請的核准。走真實的 _validate_gpu_profile_for_request。
    from app.services.proxmox import gpu_service

    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    r1 = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        assigned_node="pve-a",
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
    )
    current = _vm_request(db, start_at=start, end_at=end)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {r1.id: _selection("pve-a"), current.id: _selection("pve-b")},
    )

    def _offline_mapping(*_args: Any, **_kwargs: Any) -> None:
        raise ProxmoxError("gpu mapping connection offline")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", _offline_mapping)

    selection = svc._approve_and_place(
        session=db, db_request=current, reviewer_id=ADMIN.id
    )

    assert selection.node == "pve-b"
    assert r1.assigned_node == "pve-a"


# ---------------------------------------------------------------------------
# 範本來源
# ---------------------------------------------------------------------------


def _template(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "resource_type": "qemu",
        "status": VMTemplateStatus.ready,
        "visibility": VMTemplateVisibility.global_,
        "default_disk": None,
        "requires_gpu": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _validate(
    monkeypatch: pytest.MonkeyPatch,
    template: Any,
    *,
    user: Any = STUDENT,
    resource_type: str = "vm",
    visible: bool = True,
    in_recycle_bin: bool = False,
) -> Any:
    monkeypatch.setattr(
        svc.vm_template_repo, "get_template_by_pve_vmid", lambda **_k: template
    )
    monkeypatch.setattr(
        svc.vm_template_repo, "is_pve_vmid_in_trash", lambda **_k: in_recycle_bin
    )
    monkeypatch.setattr(
        svc.vm_template_repo, "is_template_visible_to_user", lambda **_k: visible
    )
    return svc._validate_template_source(
        session=None, template_vmid=100, user=user, resource_type=resource_type
    )


def test_validate_template_source_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(BadRequestError):
        _validate(monkeypatch, None, resource_type="lxc")
    assert _validate(monkeypatch, None) is None
    # 資源回收桶裡的範本查不到，但不是未註冊的基礎映像
    with pytest.raises(BadRequestError):
        _validate(monkeypatch, None, in_recycle_bin=True)
    with pytest.raises(BadRequestError):
        _validate(monkeypatch, _template(resource_type="LXC"))
    with pytest.raises(BadRequestError):
        _validate(monkeypatch, _template(status=VMTemplateStatus.updating))
    admin_template = _template(visibility="private")
    assert _validate(monkeypatch, admin_template, user=ADMIN) is admin_template
    assert _validate(monkeypatch, admin_template, user=TEACHER) is admin_template
    with pytest.raises(BadRequestError):
        _validate(monkeypatch, admin_template, user=TEACHER, visible=False)
    with pytest.raises(BadRequestError):
        _validate(monkeypatch, admin_template)
    open_template = _template()
    assert _validate(monkeypatch, open_template) is open_template


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


@pytest.fixture()
def create_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(svc.quota_service, "check_quota", lambda *_a, **_k: None)
    monkeypatch.setattr(
        svc.vm_template_repo, "get_template_by_pve_vmid", lambda **_k: None
    )
    monkeypatch.setattr(
        svc.vm_template_repo, "is_pve_vmid_in_trash", lambda **_k: False
    )
    # 未註冊基礎映像的磁碟下限（M-558）：create_env 的 template_id 都是
    # 未註冊的，送單前會查下限；固定回 20，讓既有測試不打 PVE。
    monkeypatch.setattr(
        provisioning_service, "template_disk_floor_gb", lambda _tid: 20
    )


def _create_in(**overrides: Any) -> VMRequestCreate:
    values: dict[str, Any] = {
        "reason": "Need a machine for coursework",
        "resource_type": "vm",
        "hostname": "lab-1",
        "cores": 2,
        "memory": 2048,
        "template_id": 9000,
        "username": "student",
        "start_at": _now() + timedelta(hours=1),
        "end_at": _now() + timedelta(hours=3),
    }
    values.update(overrides)
    return VMRequestCreate.model_construct(**values)


def _create(request_in: VMRequestCreate, user: Any = STUDENT) -> Any:
    return svc.create(session=None, request_in=request_in, user=user)


def test_create_rejects_unknown_resource_type() -> None:
    with pytest.raises(BadRequestError):
        _create(_create_in(resource_type="docker"))


def test_create_auto_mode_disabled(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    monkeypatch.setattr(
        svc.governance_repo,
        "get_governance_config",
        lambda **_k: SimpleNamespace(workload_advisor_enabled=False),
    )
    with pytest.raises(BadRequestError):
        _create(_create_in(requested_mode="auto"))


def test_create_auto_mode_records_advice_then_validates(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    monkeypatch.setattr(
        svc.governance_repo,
        "get_governance_config",
        lambda **_k: SimpleNamespace(workload_advisor_enabled=True),
    )
    advised: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.workload_advisor,
        "advise",
        lambda **kw: (
            advised.append(kw)
            or SimpleNamespace(reasons=["light"], resource_type="lxc")
        ),
    )
    with pytest.raises(BadRequestError):
        _create(_create_in(requested_mode="auto", template_id=None))
    assert advised[0]["cores"] == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"resource_type": "lxc", "template_id": None, "ostemplate": None},
        {"template_id": None},
        {"gpu_mdev_profile": "nvidia-1", "gpu_mapping_id": None},
    ],
)
def test_create_rejects_missing_sources(
    create_env: None, overrides: dict[str, Any]
) -> None:
    with pytest.raises(BadRequestError):
        _create(_create_in(**overrides))


def test_create_vm_requires_username_unless_windows(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(
        provisioning_service, "template_is_windows", lambda _tid: False
    )
    with pytest.raises(BadRequestError) as exc_info:
        _create(_create_in(username=None))
    assert exc_info.value.message == t("vm_request.vm_requires_username")

    # Windows 範本不需要帳號：往下走到停用的 quick_template 模式才被擋
    monkeypatch.setattr(
        provisioning_service, "template_is_windows", lambda _tid: True
    )
    with pytest.raises(BadRequestError) as exc_info:
        _create(_create_in(username=None, mode="quick_template"))
    assert exc_info.value.message == t("vm_request.quick_template_mode_disabled")


def test_create_vm_username_check_propagates_pve_lookup_failure(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    """查不到範本是不是 Windows 時要讓 PVE 錯誤照實回報，不可當成非
    Windows 而要求填表單上沒有的 username。"""
    from app.exceptions import ProxmoxError
    from app.services.proxmox import provisioning_service

    def unavailable(_tid: int) -> bool:
        raise ProxmoxError("PVE unreachable")

    monkeypatch.setattr(provisioning_service, "template_is_windows", unavailable)
    with pytest.raises(ProxmoxError):
        _create(_create_in(username=None))


@pytest.mark.parametrize(
    "overrides",
    [
        {"gpu_mapping_id": "gpu-a100"},
        {"gpu_mdev_profile": "nvidia-1436"},
    ],
)
def test_create_lxc_rejects_gpu_fields(overrides: dict[str, Any]) -> None:
    with pytest.raises(BadRequestError):
        _create(_create_in(resource_type="lxc", **overrides))


def test_lock_user_quota_uses_user_keyed_advisory_lock() -> None:
    class _FakeBind:
        dialect = SimpleNamespace(name="postgresql")

    class _FakeSession:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, dict[str, Any]]] = []

        def get_bind(self) -> _FakeBind:
            return _FakeBind()

        def execute(self, statement: Any, params: dict[str, Any]) -> None:
            self.calls.append((statement, params))

    user_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    other_id = uuid.UUID("87654321-4321-8765-4321-876543218765")
    session = _FakeSession()
    svc._lock_user_quota(session, user_id)  # type: ignore[arg-type]
    svc._lock_user_quota(session, user_id)  # type: ignore[arg-type]
    svc._lock_user_quota(session, other_id)  # type: ignore[arg-type]

    assert len(session.calls) == 3
    for statement, params in session.calls:
        assert "pg_advisory_xact_lock" in str(statement)
        assert "hashtext" in str(statement)
        assert set(params) == {"namespace", "user_id"}
        # 兩個 int4 參數：命名空間與 hashtext 的結果都要落在 int4 範圍，
        # 否則 PostgreSQL 沒有對應的 pg_advisory_xact_lock overload
        assert isinstance(params["namespace"], int)
        assert -2**31 <= params["namespace"] < 2**31
        assert isinstance(params["user_id"], str)
    assert session.calls[0][1] == {
        "namespace": svc._QUOTA_LOCK_NAMESPACE,
        "user_id": str(user_id),
    }
    # 同一位使用者每次取到同一把鎖
    assert session.calls[0][1] == session.calls[1][1]
    # 不同使用者取到不同的鎖（命名空間相同，使用者參數不同）
    assert session.calls[0][1] != session.calls[2][1]
    assert session.calls[2][1] == {
        "namespace": svc._QUOTA_LOCK_NAMESPACE,
        "user_id": str(other_id),
    }
    assert session.calls[0][1]["namespace"] == session.calls[2][1]["namespace"]


def test_lock_user_quota_is_noop_without_postgres() -> None:
    class _FakeBind:
        dialect = SimpleNamespace(name="sqlite")

    class _FakeSession:
        def get_bind(self) -> _FakeBind:
            return _FakeBind()

        def execute(self, *_args: Any, **_kwargs: Any) -> None:  # pragma: no cover
            raise AssertionError("advisory lock must not run on SQLite")

    svc._lock_user_quota(_FakeSession(), uuid.uuid4())  # type: ignore[arg-type]


def test_create_locks_user_quota_before_quota_check(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    events: list[str] = []

    class _QuotaBlocked(Exception):
        pass

    def lock_quota(_session: Any, _user_id: Any) -> None:
        events.append("lock")

    def check_quota(*_a: Any, **_k: Any) -> None:
        events.append("quota")
        raise _QuotaBlocked

    monkeypatch.setattr(svc, "_lock_user_quota", lock_quota)
    monkeypatch.setattr(svc.quota_service, "check_quota", check_quota)
    with pytest.raises(_QuotaBlocked):
        _create(_create_in())

    assert events == ["lock", "quota"]


def test_describe_request_status_translates_all_statuses() -> None:
    from app.core.i18n import translate

    expected_zh = {
        VMRequestStatus.pending: "待審核",
        VMRequestStatus.approved: "已核准",
        VMRequestStatus.rejected: "已駁回",
        VMRequestStatus.cancelled: "已取消",
        VMRequestStatus.expired: "已過期",
    }
    for status, expected in expected_zh.items():
        assert svc._describe_request_status(status) == expected
        assert svc._describe_request_status(status) != status.value
    keys = {
        VMRequestStatus.pending: "vm_request.status_pending",
        VMRequestStatus.approved: "vm_request.status_approved",
        VMRequestStatus.rejected: "vm_request.status_rejected",
        VMRequestStatus.cancelled: "vm_request.status_cancelled",
        VMRequestStatus.expired: "vm_request.status_expired",
    }
    for lang in ("zh-TW", "en", "ja"):
        for status, key in keys.items():
            translated = translate(key, lang)
            assert translated != key
            if lang != "en":
                assert translated != status.value


def test_cancel_error_uses_translated_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=STUDENT.id,
        status=VMRequestStatus.rejected,
        request_kind=None,
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_vm_request_by_id",
        lambda **_kw: fake,
    )
    monkeypatch.setattr(svc, "require_vm_request_cancel", lambda *_a, **_k: None)
    with pytest.raises(BadRequestError) as excinfo:
        svc.cancel(session=None, request_id=fake.id, current_user=ADMIN)  # type: ignore[arg-type]
    assert "已駁回" in excinfo.value.message
    assert "rejected" not in excinfo.value.message


def test_retry_error_uses_translated_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=STUDENT.id,
        status=VMRequestStatus.pending,
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_vm_request_by_id",
        lambda **_kw: fake,
    )
    monkeypatch.setattr(svc, "require_vm_request_cancel", lambda *_a, **_k: None)
    with pytest.raises(BadRequestError) as excinfo:
        svc.retry(session=None, request_id=fake.id, current_user=ADMIN)  # type: ignore[arg-type]
    assert "待審核" in excinfo.value.message
    assert "pending" not in excinfo.value.message


def test_create_vgpu_profile_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.proxmox import gpu_service

    request = SimpleNamespace(
        vmid=None, gpu_mapping_id="gpu-a", gpu_mdev_profile="nv-1"
    )

    def unavailable(_mapping: str, node: str | None = None) -> Any:
        raise RuntimeError("pve down")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", unavailable)
    with pytest.raises(RuntimeError, match="pve down"):
        svc._validate_gpu_profile_for_request(request, "pve-a")

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _m, node=None: SimpleNamespace(
            profiles=[SimpleNamespace(mdev_type="nv-2")]
        ),
    )
    with pytest.raises(BadRequestError) as exc_info:
        svc._validate_gpu_profile_for_request(request, "pve-a")
    assert "nv-1" in str(exc_info.value.message)


def test_gpu_profile_validation_uses_selected_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.proxmox import gpu_service

    request = SimpleNamespace(
        vmid=None, gpu_mapping_id="gpu-a", gpu_mdev_profile="nv-2"
    )
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu-a"
        mapping_calls.append(node)
        if node is None:
            raise AssertionError("node-blind vGPU validation")
        return SimpleNamespace(
            profiles=[SimpleNamespace(mdev_type="nv-2")]
        )

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)

    svc._validate_gpu_profile_for_request(request, "pve-b")

    assert mapping_calls == ["pve-b"]


def test_create_immediate_window_checks(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    with pytest.raises(BadRequestError):
        _create(
            _create_in(mode="immediate", end_at=_now() - timedelta(hours=1)),
            user=ADMIN,
        )

    bounds: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.vm_request_availability_service,
        "ensure_window_bounds",
        lambda **kw: bounds.append(kw),
    )

    class Stop(Exception):
        pass

    def stop(**_k: Any) -> None:
        raise Stop

    monkeypatch.setattr(
        svc.vm_request_availability_service, "validate_request_window", stop
    )
    with pytest.raises(Stop):
        _create(_create_in(mode="immediate"), user=ADMIN)
    assert len(bounds) == 1


def test_create_scheduled_window_checks(create_env: None) -> None:
    with pytest.raises(BadRequestError):
        _create(_create_in(start_at=None))
    start = _now() + timedelta(hours=2)
    with pytest.raises(BadRequestError):
        _create(_create_in(start_at=start, end_at=start - timedelta(hours=1)))


def test_create_scheduled_open_ended_is_for_teachers_and_admins(
    monkeypatch: pytest.MonkeyPatch, create_env: None
) -> None:
    """預約模式不設結束時間（無期限）：學生不行；老師與管理員可以，時段照樣要驗。"""
    with pytest.raises(BadRequestError) as exc_info:
        _create(_create_in(end_at=None))
    assert exc_info.value.message == t("vm_request.scheduled_requires_window")

    validated: list[dict[str, Any]] = []

    class Stop(Exception):
        pass

    def stop(**kw: Any) -> None:
        validated.append(kw)
        raise Stop

    monkeypatch.setattr(
        svc.vm_request_availability_service, "validate_request_window", stop
    )
    for user in (TEACHER, ADMIN):
        with pytest.raises(Stop):
            _create(_create_in(end_at=None), user=user)
    assert [call["allow_open_ended"] for call in validated] == [True, True]

    # 有結束時間的申請不放寬
    with pytest.raises(Stop):
        _create(_create_in(), user=TEACHER)
    assert validated[-1]["allow_open_ended"] is False


def test_create_scheduled_open_ended_rejects_start_far_in_the_past(
    create_env: None,
) -> None:
    with pytest.raises(BadRequestError) as exc_info:
        _create(
            _create_in(start_at=_now() - timedelta(days=3), end_at=None), user=TEACHER
        )
    assert exc_info.value.message == t("availability.start_too_far_in_past")


def test_teacher_scheduled_open_ended_request_waits_for_review(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    create_env: None,
    no_audit: list[dict[str, Any]],
) -> None:
    """老師在預約模式申請無期限的機器：照樣送管理員審核，不自動核准。"""
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(provisioning_service, "template_is_windows", lambda _tid: False)
    monkeypatch.setattr(
        svc.vm_request_availability_service, "validate_request_window", lambda **_k: None
    )
    placed: list[Any] = []
    monkeypatch.setattr(svc, "_approve_and_place", lambda **kw: placed.append(kw))
    teacher = SimpleNamespace(
        id=uuid.uuid4(),
        role=UserRole.teacher,
        email="teacher@example.com",
        full_name="Teacher",
    )
    request_in = VMRequestCreate(
        reason="Long-running service for the research group",
        resource_type="vm",
        hostname="lab-forever",
        template_id=9000,
        username="labuser",
        password="Strongpass123",
        disk_size=32,
        mode="scheduled",
        start_at=_now() + timedelta(days=1),
    )

    result = svc.create(session=db, request_in=request_in, user=teacher)

    assert result.status == VMRequestStatus.pending
    assert result.start_at is not None
    assert result.end_at is None
    assert placed == []
    assert no_audit[0]["action"] == "vm_request_submit"


# ---------------------------------------------------------------------------
# quick practice / 查詢
# ---------------------------------------------------------------------------


def test_create_quick_practice_request(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_audit: list[dict[str, Any]]
) -> None:
    placed: list[Any] = []
    monkeypatch.setattr(
        svc, "_approve_and_place", lambda **kw: placed.append(kw["db_request"])
    )
    request_in = VMRequestCreate(
        reason="Quick practice machine",
        resource_type="lxc",
        hostname="qp-1",
        ostemplate="local:vztmpl/debian.tar.zst",
        password="Secret123",
    )
    group = uuid.uuid4()
    db_request = svc.create_quick_practice_request(
        session=db, request_in=request_in, user=STUDENT, placement_group_id=group
    )
    assert placed == [db_request]
    assert db_request.request_kind == "quick_template"
    assert db_request.password not in (None, "Secret123")
    assert no_audit[0]["action"] == "quick_practice_machine_create"


def test_create_quick_practice_request_docstring_describes_current_limits() -> None:
    doc = " ".join((svc.create_quick_practice_request.__doc__ or "").split())
    assert "aggregate quota" not in doc
    assert "the quota it enforces" not in doc
    assert "one-active-session" in doc
    assert "rolling 24-hour (three sessions)" in doc
    assert "cluster can hold the whole environment" in doc
    assert "does not count against the user's personal quota" in doc
    assert "capacity check and the request written here use the same value" in doc


def test_list_get_and_not_found(db: Session) -> None:
    request = _vm_request(db)
    other = _vm_request(db, user_id=uuid.uuid4())

    mine = svc.list_by_user(session=db, user_id=STUDENT.id)
    assert [item.id for item in mine.data] == [request.id]
    everyone = svc.list_all(session=db)
    assert everyone.count == 2

    assert svc.get(session=db, request_id=other.id, current_user=ADMIN).id == other.id
    with pytest.raises(NotFoundError):
        svc.get(session=db, request_id=uuid.uuid4(), current_user=ADMIN)


def test_to_public_masks_provisioning_error_for_non_admin() -> None:
    request = _vm_request(
        provisioning_error=(
            "Failed to execute provisioning: Failed to create VM: "
            "pve1.example.edu storage local-lvm is full"
        )
    )
    assert svc._to_public(request).provisioning_error is None
    assert svc._to_public(request, is_admin_viewer=True).provisioning_error == (
        "Failed to execute provisioning: Failed to create VM: "
        "pve1.example.edu storage local-lvm is full"
    )


def test_list_by_user_masks_provisioning_error_unless_admin_viewer(db: Session) -> None:
    raw_error = "Failed to execute provisioning: storage full"
    request = _vm_request(db, provisioning_error=raw_error)

    admin_view = svc.list_by_user(
        session=db, user_id=STUDENT.id, is_admin_viewer=True
    )
    assert [item.id for item in admin_view.data] == [request.id]
    assert admin_view.data[0].provisioning_error == raw_error

    student_view = svc.list_by_user(session=db, user_id=STUDENT.id)
    assert student_view.data[0].provisioning_error is None

    teacher_view = svc.list_by_user(
        session=db, user_id=STUDENT.id, is_admin_viewer=False
    )
    assert teacher_view.data[0].provisioning_error is None


def test_to_public_translates_gpu_wait_marker_and_legacy_text() -> None:
    from app.core.request_context import RequestContext, set_request_context
    from app.domain.resource_markers import (
        GPU_WAIT_LEGACY_WARNING,
        GPU_WAIT_MARKER,
    )

    expected_zh = "GPU 記憶體不足，機器暫時無法開機；系統會自動重試，等待 GPU 資源釋出"
    assert (
        svc._to_public(_vm_request(resource_warning=GPU_WAIT_MARKER)).resource_warning
        == expected_zh
    )
    # 舊資料存的是中文原文：同樣要轉換，不要原樣回傳
    assert (
        svc._to_public(
            _vm_request(resource_warning=GPU_WAIT_LEGACY_WARNING)
        ).resource_warning
        == expected_zh
    )
    # 其他警示原樣回傳
    assert (
        svc._to_public(_vm_request(resource_warning="capacity full")).resource_warning
        == "capacity full"
    )
    from app.core.request_context import get_request_context

    previous = get_request_context()
    set_request_context(RequestContext(language="en"))
    try:
        translated = svc._to_public(
            _vm_request(resource_warning=GPU_WAIT_MARKER)
        ).resource_warning
        assert translated is not None
        assert "GPU" in translated
        assert "記憶體" not in translated
    finally:
        set_request_context(previous)


def test_get_masks_provisioning_error_for_owner_but_not_admin(db: Session) -> None:
    request = _vm_request(
        db, provisioning_error="Failed to execute provisioning: storage full"
    )
    assert (
        svc.get(session=db, request_id=request.id, current_user=STUDENT)
        .provisioning_error
        is None
    )
    assert (
        svc.get(session=db, request_id=request.id, current_user=ADMIN)
        .provisioning_error
        == "Failed to execute provisioning: storage full"
    )


# ---------------------------------------------------------------------------
# get_review_context
# ---------------------------------------------------------------------------


@pytest.fixture()
def pve_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc.proxmox_service, "list_nodes", lambda: [{"node": "pve-a"}])
    monkeypatch.setattr(
        svc.proxmox_service,
        "list_all_resources",
        lambda: [
            {"vmid": 900, "status": "stopped", "node": "pve-a"},
            {"vmid": 901, "status": "running", "node": "pve-a", "type": "qemu"},
        ],
    )


def test_review_context_errors(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(NotFoundError):
        svc.get_review_context(session=db, request_id=uuid.uuid4(), current_user=ADMIN)
    no_window = _vm_request(db, start_at=None)
    with pytest.raises(BadRequestError):
        svc.get_review_context(session=db, request_id=no_window.id, current_user=ADMIN)
    unplaceable = _vm_request(db)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "rebuild_reserved_assignments",
        lambda **_k: {},
    )
    with pytest.raises(BadRequestError):
        svc.get_review_context(
            session=db, request_id=unplaceable.id, current_user=ADMIN
        )


def test_review_context_open_ended_infeasible_with_warnings(
    db: Session, monkeypatch: pytest.MonkeyPatch, pve_listing: None
) -> None:
    request = _vm_request(db, end_at=None, resource_warning="storage almost full")
    selections: dict[uuid.UUID, Any] = {}

    def rebuild(**kwargs: Any) -> dict[uuid.UUID, Any]:
        projected = kwargs["requests"][-1]
        selections[projected.id] = _selection(
            "pve-a", feasible=False, warnings=["cpu tight"]
        )
        return selections

    monkeypatch.setattr(
        svc.vm_request_placement_service, "rebuild_reserved_assignments", rebuild
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_preview_node_scores", lambda **_k: []
    )

    context = svc.get_review_context(
        session=db, request_id=request.id, current_user=ADMIN
    )

    assert context.feasible is False
    assert context.node_scores == []
    assert t("vm_request.node_scores_unavailable") not in context.warnings
    assert context.resource_warnings[1:] == ["cpu tight", "storage almost full"]
    assert [item.vmid for item in context.current_running_resources] == [901]
    assert context.window_end > _now() + timedelta(days=3000)
    # placement advisor 的英文診斷字串不給審核者看：原因一律走 i18n
    assert context.summary == t("vm_request.review_infeasible_summary")
    assert context.reasons == [
        t("vm_request.review_infeasible_checked"),
        t("vm_request.review_infeasible_next"),
    ]
    assert context.resource_warnings[0] == context.summary


def test_review_context_open_ended_window_end_uses_start_at(
    db: Session, monkeypatch: pytest.MonkeyPatch, pve_listing: None
) -> None:
    # 無期限的迄點要從開始時間起算：開始時間比現在晚 3650 天以上時，
    # 用現在起算的迄點會早於開始時間，重疊查詢範圍就縮短了。
    start_at = _now() + timedelta(days=3650 + 30)
    request = _vm_request(db, start_at=start_at, end_at=None)
    selections: dict[uuid.UUID, Any] = {}

    def rebuild(**kwargs: Any) -> dict[uuid.UUID, Any]:
        projected = kwargs["requests"][-1]
        selections[projected.id] = _selection("pve-a")
        return selections

    monkeypatch.setattr(
        svc.vm_request_placement_service, "rebuild_reserved_assignments", rebuild
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_preview_node_scores",
        lambda **_k: [],
    )

    context = svc.get_review_context(
        session=db, request_id=request.id, current_user=ADMIN
    )

    assert context.window_start == start_at
    assert context.window_end == start_at + timedelta(days=3650)
    assert context.window_end > context.window_start


def test_review_context_node_score_failure_logs_error_and_warns(
    db: Session, monkeypatch: pytest.MonkeyPatch, pve_listing: None, caplog
) -> None:
    """節點評分算不出來要記 ERROR 並在 warnings 提示，不能只記 DEBUG
    就讓回應看起來像本來就沒有評分。"""
    request = _vm_request(db, end_at=None)
    selections: dict[uuid.UUID, Any] = {}

    def rebuild(**kwargs: Any) -> dict[uuid.UUID, Any]:
        projected = kwargs["requests"][-1]
        selections[projected.id] = _selection("pve-a", feasible=False)
        return selections

    def broken_scores(**_k: Any) -> list[Any]:
        raise RuntimeError("no metrics")

    monkeypatch.setattr(
        svc.vm_request_placement_service, "rebuild_reserved_assignments", rebuild
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_preview_node_scores", broken_scores
    )

    with caplog.at_level(logging.ERROR, logger="app.services.vm.vm_request_service"):
        context = svc.get_review_context(
            session=db, request_id=request.id, current_user=ADMIN
        )

    assert context.node_scores == []
    assert t("vm_request.node_scores_unavailable") in context.warnings
    assert any(
        record.levelno == logging.ERROR
        and "Could not compute node score breakdown" in record.getMessage()
        for record in caplog.records
    )


def test_review_context_trial_replan_does_not_change_stored_nodes(
    db: Session, monkeypatch: pytest.MonkeyPatch, pve_listing: None
) -> None:
    """重排試算改到 pve-b 時，overlapping 的回應仍要顯示資料庫裡的
    pve-a，試算值也不能被 autoflush 寫回資料庫。"""
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    overlapping = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        hostname="overlap-host",
        assigned_node="pve-a",
        desired_node="pve-a",
    )
    request = _vm_request(db, start_at=start, end_at=end)

    def rebuild(**kwargs: Any) -> dict[uuid.UUID, Any]:
        for item in kwargs["requests"]:
            item.assigned_node = "pve-b"
            item.desired_node = "pve-b"
            item.placement_strategy_used = "trial"
        return {item.id: _selection("pve-b") for item in kwargs["requests"]}

    monkeypatch.setattr(
        svc.vm_request_placement_service, "rebuild_reserved_assignments", rebuild
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_preview_node_scores", lambda **_k: []
    )

    context = svc.get_review_context(
        session=db, request_id=request.id, current_user=ADMIN
    )

    by_id = {item.request_id: item for item in context.overlapping_approved_requests}
    assert by_id[overlapping.id].assigned_node == "pve-a"
    assert by_id[overlapping.id].desired_node == "pve-a"
    assert by_id[overlapping.id].projected_node == "pve-b"
    db.refresh(overlapping)
    assert overlapping.assigned_node == "pve-a"
    assert overlapping.desired_node == "pve-a"


def test_review_context_explains_why_the_request_cannot_be_placed(
    db: Session, monkeypatch: pytest.MonkeyPatch, pve_listing: None
) -> None:
    """放不下不是錯誤：回 feasible=False 與原因，不能讓端點丟 500。"""
    request = _vm_request(db)

    def rebuild(**kwargs: Any) -> dict[uuid.UUID, Any]:
        raise svc.vm_request_placement_service.NoFeasibleReservationError(
            kwargs["requests"][-1].id
        )

    monkeypatch.setattr(
        svc.vm_request_placement_service, "rebuild_reserved_assignments", rebuild
    )

    context = svc.get_review_context(
        session=db, request_id=request.id, current_user=ADMIN
    )

    assert context.feasible is False
    assert context.projected_node is None
    assert context.placement_strategy is None
    assert context.node_scores == []
    assert context.summary == t("vm_request.review_infeasible_summary")
    assert context.reasons == [
        t("vm_request.review_infeasible_checked"),
        t("vm_request.review_infeasible_next"),
    ]
    assert context.resource_warnings == [context.summary]
    assert [item.vmid for item in context.current_running_resources] == [901]
    assert [item.request_id for item in context.overlapping_approved_requests] == [
        request.id
    ]
    assert context.projected_nodes == []


def test_review_context_names_the_approved_request_that_blocks_placement(
    db: Session, monkeypatch: pytest.MonkeyPatch, pve_listing: None
) -> None:
    """排不進去的是另一張已核准的申請時，要說出是哪一張，不能賴給正在審的這張。"""
    start = _now() + timedelta(hours=1)
    end = start + timedelta(hours=2)
    blocker = _vm_request(
        db,
        status=VMRequestStatus.approved,
        start_at=start,
        end_at=end,
        hostname="blocker-host",
        desired_node="pve-a",
    )
    request = _vm_request(db, start_at=start, end_at=end)

    def rebuild(**_kwargs: Any) -> dict[uuid.UUID, Any]:
        raise svc.vm_request_placement_service.NoFeasibleReservationError(blocker.id)

    monkeypatch.setattr(
        svc.vm_request_placement_service, "rebuild_reserved_assignments", rebuild
    )

    context = svc.get_review_context(
        session=db, request_id=request.id, current_user=ADMIN
    )

    assert context.feasible is False
    assert context.summary == t(
        "vm_request.review_blocked_summary", hostname="blocker-host"
    )
    assert context.reasons == [
        t("vm_request.review_blocked_reason", hostname="blocker-host")
    ]
    assert "blocker-host" in context.summary


# ---------------------------------------------------------------------------
# review
# ---------------------------------------------------------------------------


def _review(
    db: Session, request_id: uuid.UUID, status: str, comment: str | None = None
) -> Any:
    return svc.review(
        session=db,
        request_id=request_id,
        review_data=VMRequestReview(status=status, review_comment=comment),
        reviewer=ADMIN,
    )


def test_review_errors(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(NotFoundError):
        _review(db, uuid.uuid4(), "approved")
    done = _vm_request(db, status=VMRequestStatus.rejected)
    with pytest.raises(BadRequestError):
        _review(db, done.id, "approved")
    no_window = _vm_request(db, start_at=None)
    with pytest.raises(BadRequestError):
        _review(db, no_window.id, "approved")
    ended = _vm_request(
        db,
        start_at=_now() - timedelta(hours=3),
        end_at=_now() - timedelta(hours=1),
    )
    with pytest.raises(BadRequestError):
        _review(db, ended.id, "approved")

    def value_error(**_k: Any) -> None:
        raise ValueError("cannot place")

    monkeypatch.setattr(svc, "_approve_and_place", value_error)
    pending = _vm_request(db)
    with pytest.raises(BadRequestError, match="cannot place"):
        _review(db, pending.id, "approved")


def test_review_approve_with_comment_submits_open_window(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_audit: list[dict[str, Any]]
) -> None:
    request = _vm_request(db, start_at=_now() - timedelta(minutes=5))

    def place(*, session: Session, db_request: VMRequest, reviewer_id: uuid.UUID):
        db_request.status = VMRequestStatus.approved
        session.add(db_request)
        return _selection("pve-b")

    submitted: list[uuid.UUID] = []
    monkeypatch.setattr(svc, "_approve_and_place", place)
    monkeypatch.setattr(
        svc, "_submit_provision", lambda _s, req: submitted.append(req.id)
    )

    result = _review(db, request.id, "approved", comment="enjoy")

    assert result.review_comment == "enjoy"
    assert submitted == [request.id]
    assert "reserved node pve-b" in no_audit[0]["details"]
    assert "Comment: enjoy" in no_audit[0]["details"]


def test_review_approve_returns_despite_enqueue_failure(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_audit: list[dict[str, Any]], caplog
) -> None:
    """核准已 commit 後入列失敗只記 ERROR：管理員照常看到核准成功，
    不能回 500 讓他重按核准得到「已審核」。"""
    request = _vm_request(db, start_at=_now() - timedelta(minutes=5))

    def place(*, session: Session, db_request: VMRequest, reviewer_id: uuid.UUID):
        db_request.status = VMRequestStatus.approved
        session.add(db_request)
        return _selection("pve-b")

    def fail_submit(_session: Session, _request: VMRequest) -> None:
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(svc, "_approve_and_place", place)
    monkeypatch.setattr(svc, "_submit_provision", fail_submit)

    with caplog.at_level(logging.ERROR, logger="app.services.vm.vm_request_service"):
        result = _review(db, request.id, "approved")

    assert result.status == VMRequestStatus.approved
    assert any(
        record.levelno == logging.ERROR
        and "Failed to enqueue provisioning" in record.getMessage()
        for record in caplog.records
    )


# ---------------------------------------------------------------------------
# cancel / retry
# ---------------------------------------------------------------------------


def test_cancel_errors(db: Session) -> None:
    with pytest.raises(NotFoundError):
        svc.cancel(session=db, request_id=uuid.uuid4(), current_user=ADMIN)
    rejected = _vm_request(db, status=VMRequestStatus.rejected)
    with pytest.raises(BadRequestError):
        svc.cancel(session=db, request_id=rejected.id, current_user=ADMIN)


def _stale_running_request(db: Session, **overrides: Any) -> VMRequest:
    return _vm_request(
        db,
        status=VMRequestStatus.approved,
        vmid=None,
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=_now() - timedelta(hours=2),
        password="sealed",
        password_hash="$6$hash",
        **overrides,
    )


def test_cancel_stale_running_cleans_leftover_before_cancelling(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_audit: list[dict[str, Any]]
) -> None:
    """worker 中斷、vmid 沒寫回的 stale running：取消前先清 PVE 殘留與 IP。"""
    from app.services.network import ip_management_service
    from app.services.proxmox import provisioning_service
    from app.services.scheduling import support as scheduling_support

    request = _stale_running_request(db)
    cleaned: list[Any] = []
    released: list[int] = []
    monkeypatch.setattr(
        scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": 4242, "node": "pve1", "type": "qemu"},
    )
    monkeypatch.setattr(
        provisioning_service,
        "cleanup_failed_resource",
        lambda node, vmid, rtype, **kw: cleaned.append((node, vmid, rtype)) or True,
    )
    monkeypatch.setattr(
        ip_management_service,
        "release_ip",
        lambda session, vmid, **kw: released.append(vmid),
    )

    result = svc.cancel(session=db, request_id=request.id, current_user=ADMIN)

    assert result.status == VMRequestStatus.cancelled
    assert cleaned == [("pve1", 4242, "qemu")]
    assert released == [4242]
    db.refresh(request)
    assert request.password is None
    assert request.password_hash is None


def test_cancel_stale_running_defers_when_pve_cannot_be_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.scheduling import support as scheduling_support

    request = _stale_running_request(db)

    def _unavailable(**_kw: Any) -> None:
        raise ProxmoxError("connection down")

    monkeypatch.setattr(
        scheduling_support, "find_existing_resource_for_request", _unavailable
    )

    with pytest.raises(BadRequestError):
        svc.cancel(session=db, request_id=request.id, current_user=ADMIN)
    db.refresh(request)
    # 查不到 PVE 就不能把單標成 cancelled，殘留機器會再也沒人收
    assert request.status == VMRequestStatus.approved


def test_cancel_stale_running_defers_when_leftover_cannot_be_removed(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.network import ip_management_service
    from app.services.proxmox import provisioning_service
    from app.services.scheduling import support as scheduling_support

    request = _stale_running_request(db)
    released: list[int] = []
    monkeypatch.setattr(
        scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": 4242, "node": "pve1", "type": "qemu"},
    )
    monkeypatch.setattr(
        provisioning_service, "cleanup_failed_resource", lambda *args, **kw: False
    )
    monkeypatch.setattr(
        ip_management_service,
        "release_ip",
        lambda session, vmid, **kw: released.append(vmid),
    )

    with pytest.raises(BadRequestError):
        svc.cancel(session=db, request_id=request.id, current_user=ADMIN)
    db.refresh(request)
    assert request.status == VMRequestStatus.approved
    assert released == []


def test_retry_errors(db: Session) -> None:
    with pytest.raises(NotFoundError):
        svc.retry(session=db, request_id=uuid.uuid4(), current_user=ADMIN)
    # expired 仍帶 failed：若拿掉「必須已核准」檢查，下一個 failed 檢查會放行，
    # 所以必須用這組合並比對訊息，分得出是哪個檢查擋下。
    expired = _vm_request(
        db,
        status=VMRequestStatus.expired,
        provisioning_status=VMProvisioningStatus.failed,
    )
    with pytest.raises(BadRequestError) as exc_info:
        svc.retry(session=db, request_id=expired.id, current_user=ADMIN)
    assert exc_info.value.message == t(
        "vm_request.retry_requires_approved",
        status=t("vm_request.status_expired"),
    )


def test_review_reject(db: Session, no_audit: list[dict[str, Any]]) -> None:
    request = _vm_request(db)
    result = _review(db, request.id, "rejected", comment="no capacity")
    assert result.status == VMRequestStatus.rejected
    assert result.review_comment == "no capacity"
    assert no_audit[0]["details"].endswith("rejected. Comment: no capacity")
