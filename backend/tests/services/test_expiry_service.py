"""無期限的機器：老師送延期申請改成無期限（要審核）、管理員直接調整到期日（不用審核）。

記憶體 SQLite + 假 Proxmox。兩個時鐘各自怎麼動的細節在 test_spec_change_expiry。
"""

from __future__ import annotations

import random
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError, PermissionDeniedError
from app.models import (
    AuditLog,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
    UserRole,
    VMRequest,
    VMRequestStatus,
)
from app.repositories import user as user_repo
from app.schemas import SpecChangeRequestCreate, SpecChangeRequestReview, UserCreate
from app.services.resource import expiry_service
from app.services.vm import spec_change_service

REASON = "研究室長期服務，不再設到期日"
TODAY = datetime.now(timezone.utc).date()


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture(autouse=True)
def fake_pve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        spec_change_service,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid: {
                "node": "node-a",
                "type": "qemu",
                "vmid": vmid,
                "name": "vm-a",
            },
            get_current_specs=lambda *_a, **_k: {"cpu": 2, "memory": 2048, "disk": 20},
            list_all_resources=lambda: [],
        ),
    )


def _user(session: Session, role: UserRole) -> User:
    user = user_repo.create_user(
        session=session,
        user_create=UserCreate(
            email=f"{role.value}-{uuid.uuid4().hex[:8]}@example.com",
            password="strongpass123",
            role=role,
        ),
    )
    session.commit()
    session.refresh(user)
    return user


def _end_at(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(
        hours=15, minutes=59, seconds=59
    )


def _machine(
    session: Session,
    *,
    owner: User,
    window_end: date | None = None,
    with_request: bool = True,
    **resource_fields: Any,
) -> tuple[Resource, VMRequest | None]:
    """一台自己申請的機器：來源申請的 end_at 就是它的到期（None＝沒有結束時間）。"""
    vmid = random.randint(700_000, 999_999)
    request: VMRequest | None = None
    if with_request:
        request = VMRequest(
            user_id=owner.id,
            reason="coverage",
            resource_type="vm",
            hostname=f"vm-{vmid}",
            status=VMRequestStatus.approved,
            vmid=vmid,
            start_at=datetime.now(timezone.utc) - timedelta(days=30),
            end_at=_end_at(window_end) if window_end else None,
            created_at=datetime.now(timezone.utc) - timedelta(days=31),
        )
        session.add(request)
        session.flush()
    resource = Resource(
        vmid=vmid,
        user_id=owner.id,
        request_id=request.id if request else None,
        environment_type="Owned VM",
        created_at=datetime.now(timezone.utc),
        **resource_fields,
    )
    session.add(resource)
    session.commit()
    return resource, request


def _no_expiry(vmid: int) -> SpecChangeRequestCreate:
    return SpecChangeRequestCreate(
        vmid=vmid,
        change_type=SpecChangeType.expiry,
        reason=REASON,
        requested_no_expiry=True,
    )


def _window_end(session: Session, request: VMRequest) -> datetime | None:
    session.expire_all()
    row = session.get(VMRequest, request.id)
    assert row is not None
    return row.end_at


# ---------------------------------------------------------------------------
# 老師申請改成無期限 → 管理員核准
# ---------------------------------------------------------------------------


def test_teacher_requests_no_expiry_and_admin_approves(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    window_end = TODAY + timedelta(days=10)
    resource, request = _machine(db, owner=teacher, window_end=window_end)
    assert request is not None

    created = spec_change_service.create(
        session=db, request_in=_no_expiry(resource.vmid), user=teacher
    )

    assert created.status == SpecChangeRequestStatus.pending
    assert created.requested_no_expiry is True
    assert created.requested_expiry_date is None
    assert created.current_expiry_date == window_end
    # 還沒核准：機器的到期不動
    assert _window_end(db, request) is not None

    reviewed = spec_change_service.review(
        session=db,
        request_id=created.id,
        review_data=SpecChangeRequestReview(status=SpecChangeRequestStatus.approved),
        reviewer=admin,
    )

    assert reviewed.status == SpecChangeRequestStatus.approved
    assert reviewed.applied_at is not None
    assert reviewed.requested_no_expiry is True
    assert _window_end(db, request) is None
    assert db.get(Resource, resource.vmid).expiry_date is None


def test_student_cannot_request_no_expiry(db: Session) -> None:
    student = _user(db, UserRole.student)
    resource, _request = _machine(
        db, owner=student, window_end=TODAY + timedelta(days=10)
    )

    with pytest.raises(PermissionDeniedError) as raised:
        spec_change_service.create(
            session=db, request_in=_no_expiry(resource.vmid), user=student
        )

    assert raised.value.message == t("resource_access.open_ended_forbidden")
    assert db.exec(select(SpecChangeRequest)).all() == []


def test_no_expiry_request_for_a_machine_without_expiry_is_refused(
    db: Session,
) -> None:
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(db, owner=teacher, window_end=None)

    with pytest.raises(BadRequestError) as raised:
        spec_change_service.create(
            session=db, request_in=_no_expiry(resource.vmid), user=teacher
        )

    assert raised.value.message == t("spec_change.already_no_expiry")


# ---------------------------------------------------------------------------
# 管理員直接調整（不用審核）
# ---------------------------------------------------------------------------


def test_admin_removes_the_expiry_of_a_students_machine(db: Session) -> None:
    student = _user(db, UserRole.student)
    admin = _user(db, UserRole.admin)
    window_end = TODAY + timedelta(days=3)
    resource, request = _machine(
        db,
        owner=student,
        window_end=window_end,
        expiry_date=TODAY + timedelta(days=20),
    )
    assert request is not None

    result = expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=None, admin=admin
    )

    assert result.expiry_date is None
    assert _window_end(db, request) is None
    assert db.get(Resource, resource.vmid).expiry_date is None
    # 不經審核：沒有產生申請單，只留稽核紀錄
    assert db.exec(select(SpecChangeRequest)).all() == []
    [log] = db.exec(
        select(AuditLog).where(AuditLog.action == "expiry_direct_update")
    ).all()
    assert log.user_id == admin.id
    assert log.vmid == resource.vmid
    assert log.details == f"Direct expiry update: {window_end.isoformat()} -> unlimited"


def test_admin_sets_a_date_on_the_window_and_on_an_existing_expiry_date(
    db: Session,
) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(
        db,
        owner=teacher,
        window_end=TODAY + timedelta(days=30),
        expiry_date=TODAY + timedelta(days=60),
    )
    assert request is not None
    # 可以提前，也不受延期申請的一年上限限制
    for target in (TODAY + timedelta(days=7), TODAY + timedelta(days=800)):
        result = expiry_service.set_by_admin(
            session=db, vmid=resource.vmid, expiry_date=target, admin=admin
        )
        assert result.expiry_date == target
        end_at = _window_end(db, request)
        assert end_at is not None
        assert end_at.date() == target
        assert (end_at.hour, end_at.minute) == (23, 59)
        assert db.get(Resource, resource.vmid).expiry_date == target


def test_admin_gives_an_open_ended_machine_an_expiry(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(db, owner=teacher, window_end=None)
    assert request is not None
    target = TODAY + timedelta(days=90)

    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )

    end_at = _window_end(db, request)
    assert end_at is not None and end_at.date() == target
    # 有核准時段的機器靠時段到期，不補 TTL 到期日（那會把它拉進寬限刪除流程）
    assert db.get(Resource, resource.vmid).expiry_date is None


def test_admin_sets_expiry_date_on_a_machine_without_request(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(db, owner=teacher, with_request=False)
    target = TODAY + timedelta(days=14)

    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )

    db.expire_all()
    assert db.get(Resource, resource.vmid).expiry_date == target


def test_admin_change_supersedes_the_pending_expiry_request(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    pending = spec_change_service.create(
        session=db, request_in=_no_expiry(resource.vmid), user=teacher
    )

    expiry_service.set_by_admin(
        session=db,
        vmid=resource.vmid,
        expiry_date=TODAY + timedelta(days=120),
        admin=admin,
    )

    db.expire_all()
    row = db.get(SpecChangeRequest, pending.id)
    assert row.status == SpecChangeRequestStatus.cancelled
    assert row.review_comment == "Superseded: an admin changed the expiry directly"


def test_admin_change_leaves_other_spec_requests_alone(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    cpu_request = SpecChangeRequest(
        vmid=resource.vmid,
        resource_vmid=resource.vmid,
        user_id=teacher.id,
        change_type=SpecChangeType.cpu,
        reason=REASON,
        current_cpu=2,
        requested_cpu=4,
        status=SpecChangeRequestStatus.pending,
        created_at=datetime.now(timezone.utc),
    )
    db.add(cpu_request)
    db.commit()

    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=None, admin=admin
    )

    db.expire_all()
    assert (
        db.get(SpecChangeRequest, cpu_request.id).status
        == SpecChangeRequestStatus.pending
    )


def test_admin_change_rejects_bad_targets(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    class_machine, _ = _machine(
        db, owner=teacher, with_request=False, allocation_scope="teaching_class"
    )

    with pytest.raises(BadRequestError) as past:
        expiry_service.set_by_admin(
            session=db, vmid=resource.vmid, expiry_date=TODAY, admin=admin
        )
    assert past.value.message == t("spec_change.expiry_must_be_future")
    assert _window_end(db, request).date() == TODAY + timedelta(days=10)

    with pytest.raises(BadRequestError) as fixed:
        expiry_service.set_by_admin(
            session=db, vmid=class_machine.vmid, expiry_date=None, admin=admin
        )
    assert fixed.value.message == t("resource_expiry.class_machine_fixed")

    with pytest.raises(NotFoundError):
        expiry_service.set_by_admin(
            session=db, vmid=1, expiry_date=None, admin=admin
        )


def test_admin_change_respects_gpu_reservations(db: Session) -> None:
    """管理員也不能把時段延進別人已核准、尚未開機的同一張 GPU 預約。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    request.gpu_mapping_id = "gpu-h200-0"
    other_start = datetime.now(timezone.utc) + timedelta(days=40)
    db.add(request)
    db.add(
        VMRequest(
            user_id=teacher.id,
            reason="coverage",
            resource_type="vm",
            hostname="later-gpu",
            status=VMRequestStatus.approved,
            gpu_mapping_id="gpu-h200-0",
            start_at=other_start,
            end_at=other_start + timedelta(days=5),
            created_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db, vmid=resource.vmid, expiry_date=None, admin=admin
        )
    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved", date=other_start.date().isoformat()
    )
    assert _window_end(db, request) is not None

    # 延到那筆預約開始之前沒問題
    expiry_service.set_by_admin(
        session=db,
        vmid=resource.vmid,
        expiry_date=TODAY + timedelta(days=20),
        admin=admin,
    )
    assert _window_end(db, request).date() == TODAY + timedelta(days=20)
