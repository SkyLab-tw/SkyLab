"""無期限的機器：老師送延期申請改成無期限（要審核）、管理員直接調整到期日（不用審核）。

記憶體 SQLite + 假 Proxmox。兩個時鐘各自怎麼動的細節在 test_spec_change_expiry。
"""

from __future__ import annotations

import logging
import random
import uuid
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.models import (
    AuditLog,
    DeletionRequest,
    DeletionRequestStatus,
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
from app.schemas.resource import DirectExpiryUpdateRequest
from app.services.proxmox import gpu_assignment_service
from app.services.resource import deletion_service, expiry_service
from app.services.vm import spec_change_service
from app.utils.timeutil import normalize_datetime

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


def _taipei_midnight_as_utc(day_offset: int) -> datetime:
    """台灣 ``day_offset`` 天後 00:00，在 UTC 是前一天 16:00（表單選當地 00:00 的寫法）。"""
    utc_day = TODAY + timedelta(days=day_offset - 1)
    return datetime(utc_day.year, utc_day.month, utc_day.day, 16, tzinfo=timezone.utc)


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


def _no_expiry(vmid: int, timezone: str | None = None) -> SpecChangeRequestCreate:
    return SpecChangeRequestCreate(
        vmid=vmid,
        change_type=SpecChangeType.expiry,
        reason=REASON,
        requested_no_expiry=True,
        timezone=timezone,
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
    assert row.cancelled_by_id == admin.id
    assert row.cancelled_at is not None
    assert row.cancel_comment == "Superseded: an admin changed the expiry directly"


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


def test_admin_change_rejects_expiry_too_far_in_future(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(db, owner=teacher, with_request=False)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=TODAY + timedelta(days=3651),
            admin=admin,
        )
    assert raised.value.message == t("resource_expiry.too_far", days=3650)
    assert db.get(Resource, resource.vmid).expiry_date is None


def test_admin_change_respects_gpu_reservations(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理員也不能把時段延進別人已核准、尚未開機的同一張 GPU 預約。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    _attached(monkeypatch, {resource.vmid: ["gpu-h200-0"]})
    other_start = _taipei_midnight_as_utc(40)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu-h200-0", start_at=other_start)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=None,
            admin=admin,
            tz="Asia/Taipei",
        )
    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved",
        date=(TODAY + timedelta(days=40)).isoformat(),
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


# ---------------------------------------------------------------------------
# 有沒有顯卡看 PVE 上實際掛的（顯卡可以事後加、換、拔，申請單上記的不準）
# ---------------------------------------------------------------------------


def _attached(
    monkeypatch: pytest.MonkeyPatch, by_vmid: dict[int, list[str]]
) -> list[int]:
    """PVE 上各台實際掛的顯卡；回傳被查過的 vmid。

    預設容量檢查回「放不下」（free_slots_by_node 回負數），讓既有的衝突
    測試照舊被擋；要測有剩餘名額時在測試裡再換 free_slots_by_node。
    """
    asked: list[int] = []

    def attached_mapping_ids(vmid: int) -> list[str]:
        asked.append(vmid)
        return list(by_vmid.get(vmid, []))

    monkeypatch.setattr(
        gpu_assignment_service, "attached_mapping_ids", attached_mapping_ids
    )
    monkeypatch.setattr(
        gpu_assignment_service,
        "list_vm_gpus",
        lambda node, vmid: [
            gpu_assignment_service.VmGpu(
                slot=slot, mapping_id=mapping_id, mdev_profile=None, raw=""
            )
            for slot, mapping_id in enumerate(by_vmid.get(vmid, []))
        ],
    )
    monkeypatch.setattr(
        gpu_assignment_service,
        "free_slots_by_node",
        lambda mapping_id, **_kwargs: {"node-a": -1},
    )
    monkeypatch.setattr(
        gpu_assignment_service, "usage_unreadable_nodes", lambda _node: frozenset()
    )
    from app.services.proxmox import proxmox_service as _proxmox_service

    monkeypatch.setattr(
        _proxmox_service,
        "find_resource",
        lambda vmid, **_kw: {"node": "node-a", "type": "qemu", "vmid": vmid},
    )
    return asked


def _gpu_reservation(
    session: Session,
    *,
    owner: User,
    mapping_id: str,
    start_at: datetime,
    end_at: datetime | None = None,
) -> VMRequest:
    """別人已核准、還沒開機的顯卡預約（預設用 5 天）。"""
    reservation = VMRequest(
        user_id=owner.id,
        reason="coverage",
        resource_type="vm",
        hostname=f"later-{mapping_id}",
        status=VMRequestStatus.approved,
        gpu_mapping_id=mapping_id,
        start_at=start_at,
        end_at=end_at or start_at + timedelta(days=5),
        created_at=datetime.now(timezone.utc),
    )
    session.add(reservation)
    session.commit()
    return reservation


def _expiry_date(session: Session, resource: Resource) -> date | None:
    session.expire_all()
    row = session.get(Resource, resource.vmid)
    assert row is not None
    return row.expiry_date


def test_extend_checks_every_attached_mapping(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    teacher = _user(db, UserRole.teacher)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    _attached(monkeypatch, {resource.vmid: ["gpu0", "gpu1"]})
    other_start = _taipei_midnight_as_utc(20)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu1", start_at=other_start)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(db, resource, TODAY + timedelta(days=30), tz="Asia/Taipei")

    assert raised.value.message == t(
        "spec_change.expiry_gpu_reserved", date=(TODAY + timedelta(days=20)).isoformat()
    )
    assert _window_end(db, request).date() == TODAY + timedelta(days=10)


def test_extend_allows_reservation_when_mapping_has_spare_capacity(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mapping 有 4 個名額、只用 1 個，另有一筆未建機預約：還有空位就放行。"""
    teacher = _user(db, UserRole.teacher)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime.now(timezone.utc) + timedelta(days=20),
    )
    seen: dict[str, Any] = {}

    def free_slots(mapping_id, **kwargs):
        seen.update(mapping_id=mapping_id, **kwargs)
        return {"node-a": 2}

    monkeypatch.setattr(gpu_assignment_service, "free_slots_by_node", free_slots)

    expiry_service.extend(db, resource, TODAY + timedelta(days=30))
    db.commit()

    assert _window_end(db, request).date() == TODAY + timedelta(days=30)
    # 容量檢查帶的是這台掛的卡（扣掉自己之後的剩餘量不為負才放行）
    assert seen["mapping_id"] == "gpu0"
    assert seen["node"] == "node-a"
    assert seen["requested"] == [
        gpu_assignment_service.GpuSpec("gpu0", None)
    ]
    assert seen["exclude_vm_request_id"] == request.id


def test_extend_keeps_mdev_profile_in_capacity_check(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vGPU 卡要帶 mdev 規格去算名額，別把直通卡的容量套到它身上。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    monkeypatch.setattr(
        gpu_assignment_service,
        "list_vm_gpus",
        lambda node, vmid: [
            gpu_assignment_service.VmGpu(
                slot=0,
                mapping_id="gpu0",
                mdev_profile="nvidia-4",
                raw="mapping=gpu0,mdev=nvidia-4",
            )
        ],
    )
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc),
    )
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        gpu_assignment_service,
        "free_slots_by_node",
        lambda mapping_id, **kwargs: seen.update(mapping_id=mapping_id, **kwargs)
        or {"node-a": 1},
    )

    expiry_service.extend(db, resource, date(2027, 2, 10))

    assert seen["requested"] == [
        gpu_assignment_service.GpuSpec("gpu0", "nvidia-4")
    ]


def test_extend_reports_unreadable_usage_instead_of_reservation(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用量讀不到時不說成顯卡已被預約，說讀不到、請稍後再試。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    monkeypatch.setattr(
        gpu_assignment_service,
        "usage_unreadable_nodes",
        lambda _node: frozenset({"node-a"}),
    )
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(db, resource, date(2027, 2, 10))

    assert raised.value.message == t(
        "gpu_change.usage_unreadable", node="node-a"
    )


def test_gpu_conflict_date_is_the_operators_local_date(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """對方從台灣 2027-01-25 00:00（UTC 1/24 16:00）開始：訊息要報 1/25。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 24, 16, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(
            db, resource, date(2027, 2, 10), tz="Asia/Taipei"
        )

    assert raised.value.message == t(
        "spec_change.expiry_gpu_reserved", date="2027-01-25"
    )


def test_window_end_date_uses_the_operators_timezone() -> None:
    request = SimpleNamespace(
        end_at=datetime(2026, 11, 7, 19, 0, tzinfo=timezone.utc)
    )
    # 不帶時區照舊以 UTC 計；台灣 11/08 03:00 應報 11/08
    assert expiry_service.window_end_date(request) == date(2026, 11, 7)
    assert (
        expiry_service.window_end_date(request, "Asia/Taipei")
        == date(2026, 11, 8)
    )


def test_extend_ignores_request_gpu_when_card_detached(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """開通時申請過 gpu0、之後拔掉了：別人在 gpu0 的預約不再擋這台延期。"""
    teacher = _user(db, UserRole.teacher)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    request.gpu_mapping_id = "gpu0"
    db.add(request)
    db.commit()
    _attached(monkeypatch, {})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime.now(timezone.utc) + timedelta(days=20),
    )

    expiry_service.extend(db, resource, TODAY + timedelta(days=30))
    db.commit()

    assert _window_end(db, request).date() == TODAY + timedelta(days=30)


def test_extend_ttl_only_machine_with_card_is_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """沒有核准時段、只有到期日的機器：往後延的那段一樣不能撞到別人的顯卡預約。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(db, resource, date(2027, 2, 10))

    assert raised.value.message == t("spec_change.expiry_gpu_reserved", date="2027-01-25")
    assert _expiry_date(db, resource) == date(2027, 1, 10)


def test_remove_ttl_only_machine_with_card_is_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.remove(db, resource)

    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved", date="2027-01-25"
    )
    assert _expiry_date(db, resource) == date(2027, 1, 10)


def test_ttl_only_check_starts_at_the_end_of_the_old_expiry_day(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起點是舊到期日那天的最後一刻（UTC 23:59:59）：早一秒結束的預約不算衝突，
    晚一秒結束的算。沒有往後延就不必去讀 PVE。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    asked = _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    old_end = datetime(2027, 1, 10, 23, 59, 59, tzinfo=timezone.utc)
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 10, 8, 0, tzinfo=timezone.utc),
        end_at=old_end - timedelta(seconds=1),
    )

    expiry_service.extend(db, resource, date(2027, 1, 5))
    assert asked == []

    expiry_service.extend(db, resource, date(2027, 2, 10))
    db.commit()
    assert asked == [resource.vmid]
    assert _expiry_date(db, resource) == date(2027, 2, 10)

    # 換一台一樣的機器，這次預約晚一秒才結束：跨進延期多出來的時間
    other, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {other.vmid: ["gpu1"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu1",
        start_at=datetime(2027, 1, 10, 8, 0, tzinfo=timezone.utc),
        end_at=old_end + timedelta(seconds=1),
    )
    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(db, other, date(2027, 2, 10))
    assert raised.value.message == t("spec_change.expiry_gpu_reserved", date="2027-01-10")


def test_several_conflicting_cards_report_the_earliest_reservation(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兩張卡都撞到、對方開始的日子不同：報最早那天（不是第一張卡的）。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0", "gpu1"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 28, 8, 0, tzinfo=timezone.utc),
    )
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu1",
        start_at=datetime(2027, 1, 20, 8, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(db, resource, date(2027, 2, 10))

    assert raised.value.message == t("spec_change.expiry_gpu_reserved", date="2027-01-20")


# 時段結束得晚、到期日早：事後加的卡只佔到較早的到期日（occupancy_window），之後到
# 時段迄點之間別人可以預約；到期日在時段內往後延也要查


def _late_window_early_expiry(
    session: Session, monkeypatch: pytest.MonkeyPatch, *, owner: User
) -> tuple[Resource, VMRequest]:
    resource, request = _machine(
        session,
        owner=owner,
        window_end=TODAY + timedelta(days=60),
        expiry_date=TODAY + timedelta(days=10),
    )
    assert request is not None
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    return resource, request


def _extend_through(
    entry: str,
    session: Session,
    resource: Resource,
    owner: User,
    admin: User,
    target: date,
    tz: str | None = None,
) -> None:
    """同一個延期從三個入口走：核准套用（extend）、管理員直接調整、送單。"""
    if entry == "extend":
        expiry_service.extend(session, resource, target, tz=tz)
        session.commit()
    elif entry == "set_date":
        expiry_service.set_by_admin(
            session=session, vmid=resource.vmid, expiry_date=target, admin=admin, tz=tz
        )
    else:
        spec_change_service.create(
            session=session,
            request_in=SpecChangeRequestCreate(
                vmid=resource.vmid,
                change_type=SpecChangeType.expiry,
                reason=REASON,
                requested_expiry_date=target,
                timezone=tz,
            ),
            user=owner,
        )


@pytest.mark.parametrize("entry", ["extend", "set_date", "submit"])
def test_moving_an_early_expiry_within_a_later_window_is_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _late_window_early_expiry(db, monkeypatch, owner=teacher)
    other_start = _taipei_midnight_as_utc(20)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu0", start_at=other_start)

    with pytest.raises(BadRequestError) as raised:
        _extend_through(
            entry,
            db,
            resource,
            teacher,
            admin,
            TODAY + timedelta(days=30),
            tz="Asia/Taipei",
        )

    assert raised.value.message == t(
        "spec_change.expiry_gpu_reserved", date=(TODAY + timedelta(days=20)).isoformat()
    )
    assert _expiry_date(db, resource) == TODAY + timedelta(days=10)
    assert db.exec(select(SpecChangeRequest)).all() == []


@pytest.mark.parametrize("entry", ["extend", "set_date", "submit"])
def test_moving_an_early_expiry_within_a_later_window_passes_when_free(
    db: Session, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _late_window_early_expiry(db, monkeypatch, owner=teacher)

    _extend_through(entry, db, resource, teacher, admin, TODAY + timedelta(days=30))

    if entry == "submit":
        [created] = db.exec(select(SpecChangeRequest)).all()
        assert created.requested_expiry_date == TODAY + timedelta(days=30)
    else:
        assert _expiry_date(db, resource) == TODAY + timedelta(days=30)


def test_admin_moving_the_expiry_of_an_open_ended_window_later_is_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """時段沒有結束時間、靠到期日結束：管理員往後延一樣要查（extend 本來就查）。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    original = TODAY + timedelta(days=10)
    resource, request = _machine(
        db, owner=teacher, window_end=None, expiry_date=original
    )
    assert request is not None
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    other_start = _taipei_midnight_as_utc(20)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu0", start_at=other_start)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=TODAY + timedelta(days=30),
            admin=admin,
            tz="Asia/Taipei",
        )

    assert raised.value.message == t(
        "spec_change.expiry_gpu_reserved", date=(TODAY + timedelta(days=20)).isoformat()
    )
    assert _expiry_date(db, resource) == original
    assert _window_end(db, request) is None


def test_removing_the_expiry_checks_from_the_earlier_clock(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改成無期限：從目前實際生效的結束（較早的到期日）開始查，不是從時段迄點。"""
    teacher = _user(db, UserRole.teacher)
    resource, request = _late_window_early_expiry(db, monkeypatch, owner=teacher)
    other_start = _taipei_midnight_as_utc(20)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu0", start_at=other_start)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.remove(db, resource, tz="Asia/Taipei")

    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved", date=(TODAY + timedelta(days=20)).isoformat()
    )
    assert _expiry_date(db, resource) == TODAY + timedelta(days=10)
    assert _window_end(db, request).date() == TODAY + timedelta(days=60)


def test_ttl_only_start_is_never_later_than_the_utc_end_of_the_expiry_day(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """操作者在 UTC 以西：他當地 1/10 的最後一刻是 UTC 1/11 早上，但卡的佔用
    （occupancy_window）只算到 UTC 1/10 23:59:59。起點取兩者較早的，中間那幾個小時
    才不會沒人查。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    # UTC 1/11 01:00–06:00：洛杉磯當地還是 1/10
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 1, 11, 1, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 11, 6, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(
            db, resource, date(2027, 1, 20), tz="America/Los_Angeles"
        )

    # 訊息日期按操作者當地換算：UTC 1/11 01:00 是洛杉磯 1/10 17:00
    assert raised.value.message == t("spec_change.expiry_gpu_reserved", date="2027-01-10")


def test_ttl_only_end_is_never_earlier_than_the_utc_end_of_the_new_day(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """操作者在 UTC 以東：他當地 2/10 的最後一刻是 UTC 2/10 15:59:59，但延期後卡的
    佔用會算到 UTC 2/10 23:59:59。終點取兩者較晚的。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=date(2027, 1, 10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    _gpu_reservation(
        db,
        owner=teacher,
        mapping_id="gpu0",
        start_at=datetime(2027, 2, 10, 20, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(BadRequestError) as raised:
        expiry_service.extend(db, resource, date(2027, 2, 10), tz="Asia/Taipei")

    # 訊息日期按操作者當地換算：UTC 2/10 20:00 是台灣 2/11 04:00
    assert raised.value.message == t("spec_change.expiry_gpu_reserved", date="2027-02-11")


def test_extension_refuses_when_the_cards_cannot_be_read(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """讀不到 PVE 上掛了哪些卡：例外往上，不可當成沒掛卡而放行，到期也不動。"""
    teacher = _user(db, UserRole.teacher)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None

    def unreadable(vmid: int) -> list[str]:
        raise ProxmoxError("config unavailable")

    monkeypatch.setattr(gpu_assignment_service, "attached_mapping_ids", unreadable)

    with pytest.raises(ProxmoxError):
        expiry_service.extend(db, resource, TODAY + timedelta(days=30))
    assert _window_end(db, request).date() == TODAY + timedelta(days=10)


@pytest.mark.parametrize("no_expiry", [False, True])
def test_submitting_an_extension_for_a_ttl_only_machine_with_a_card_is_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_expiry: bool
) -> None:
    """只有到期日、掛著卡的機器：送延期或改成無期限的申請時就擋，不等到核准。"""
    teacher = _user(db, UserRole.teacher)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=TODAY + timedelta(days=10)
    )
    _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    other_start = _taipei_midnight_as_utc(20)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu0", start_at=other_start)
    request_in = (
        _no_expiry(resource.vmid, timezone="Asia/Taipei")
        if no_expiry
        else SpecChangeRequestCreate(
            vmid=resource.vmid,
            change_type=SpecChangeType.expiry,
            reason=REASON,
            requested_expiry_date=TODAY + timedelta(days=40),
            timezone="Asia/Taipei",
        )
    )

    with pytest.raises(BadRequestError) as raised:
        spec_change_service.create(session=db, request_in=request_in, user=teacher)

    key = (
        "spec_change.no_expiry_gpu_reserved"
        if no_expiry
        else "spec_change.expiry_gpu_reserved"
    )
    assert raised.value.message == t(key, date=(TODAY + timedelta(days=20)).isoformat())
    assert db.exec(select(SpecChangeRequest)).all() == []


def test_admin_moving_a_ttl_only_machine_later_is_checked(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理員直接改到期日，沒有核准時段的機器往後延時也要檢查顯卡預約。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    original = TODAY + timedelta(days=10)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=original
    )
    asked = _attached(monkeypatch, {resource.vmid: ["gpu0"]})
    other_start = _taipei_midnight_as_utc(20)
    _gpu_reservation(db, owner=teacher, mapping_id="gpu0", start_at=other_start)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=TODAY + timedelta(days=30),
            admin=admin,
            tz="Asia/Taipei",
        )
    assert raised.value.message == t(
        "spec_change.expiry_gpu_reserved", date=(TODAY + timedelta(days=20)).isoformat()
    )
    assert _expiry_date(db, resource) == original
    assert asked == [resource.vmid]

    # 提前不用查；延到那筆預約開始之前沒問題
    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=TODAY + timedelta(days=5), admin=admin
    )
    assert asked == [resource.vmid]
    expiry_service.set_by_admin(
        session=db,
        vmid=resource.vmid,
        expiry_date=TODAY + timedelta(days=15),
        admin=admin,
    )
    assert _expiry_date(db, resource) == TODAY + timedelta(days=15)


# ---------------------------------------------------------------------------
# 選的日期是操作者當地的那一天
# ---------------------------------------------------------------------------


def _local_end(day: date, zone: str) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=ZoneInfo(zone))


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ("Asia/Taipei", datetime(2026, 12, 20, 15, 59, 59, tzinfo=timezone.utc)),
        (
            "America/Los_Angeles",
            datetime(2026, 12, 21, 7, 59, 59, tzinfo=timezone.utc),
        ),
        (None, datetime(2026, 12, 20, 23, 59, 59, tzinfo=timezone.utc)),
    ],
)
def test_end_of_day_is_the_last_moment_of_that_day_where_the_operator_is(
    zone: str | None, expected: datetime
) -> None:
    end_at = expiry_service.end_of_day(date(2026, 12, 20), zone)

    assert end_at == expected
    assert end_at.utcoffset() == timedelta(0)


def test_admin_date_ends_at_the_end_of_that_day_where_the_admin_is(
    db: Session,
) -> None:
    """台灣的管理員選 12/20：機器用到台灣 12/20 23:59:59，不是隔天早上 07:59。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    target = TODAY + timedelta(days=30)

    expiry_service.set_by_admin(
        session=db,
        vmid=resource.vmid,
        expiry_date=target,
        admin=admin,
        tz="Asia/Taipei",
    )

    assert normalize_datetime(_window_end(db, request)) == _local_end(
        target, "Asia/Taipei"
    )


def test_unknown_time_zones_are_refused_and_nothing_changes(db: Session) -> None:
    """不認得的時區不能默默當成 UTC：API 在 schema 就回 422，服務層也拒絕。"""
    with pytest.raises(ValidationError):
        DirectExpiryUpdateRequest(
            expiry_date=TODAY + timedelta(days=30), timezone="Mars/Olympus"
        )
    with pytest.raises(ValidationError):
        SpecChangeRequestReview(
            status=SpecChangeRequestStatus.approved, timezone="UTC+8"
        )

    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    window_end = TODAY + timedelta(days=10)
    resource, request = _machine(db, owner=teacher, window_end=window_end)
    assert request is not None
    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=TODAY + timedelta(days=30),
            admin=admin,
            tz="Mars/Olympus",
        )
    assert raised.value.message == t("availability.invalid_timezone")
    assert normalize_datetime(_window_end(db, request)) == normalize_datetime(
        _end_at(window_end)
    )


def test_admin_cannot_pick_the_day_that_is_already_today_where_they_are(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """台灣 12/20 凌晨三點時 UTC 還是 12/19：帶時區就以台灣的今天比較。"""
    monkeypatch.setattr(
        expiry_service,
        "_utc_now",
        lambda: datetime(2026, 12, 19, 19, 0, tzinfo=timezone.utc),
    )
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(db, owner=teacher, with_request=False)

    with pytest.raises(BadRequestError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=date(2026, 12, 20),
            admin=admin,
            tz="Asia/Taipei",
        )
    assert raised.value.message == t("spec_change.expiry_must_be_future")

    # 舊的用戶端不帶時區：照舊以 UTC 的今天比較
    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=date(2026, 12, 20), admin=admin
    )
    db.expire_all()
    assert db.get(Resource, resource.vmid).expiry_date == date(2026, 12, 20)


def test_approving_an_extension_ends_the_window_where_the_reviewer_is(
    db: Session,
) -> None:
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, request = _machine(
        db, owner=teacher, window_end=TODAY + timedelta(days=10)
    )
    assert request is not None
    target = TODAY + timedelta(days=30)
    created = spec_change_service.create(
        session=db,
        request_in=SpecChangeRequestCreate(
            vmid=resource.vmid,
            change_type=SpecChangeType.expiry,
            reason=REASON,
            requested_expiry_date=target,
        ),
        user=teacher,
    )

    spec_change_service.review(
        session=db,
        request_id=created.id,
        review_data=SpecChangeRequestReview(
            status=SpecChangeRequestStatus.approved, timezone="America/Los_Angeles"
        ),
        reviewer=admin,
    )

    assert normalize_datetime(_window_end(db, request)) == _local_end(
        target, "America/Los_Angeles"
    )


# ---------------------------------------------------------------------------
# TTL 寬限期滿、已經排進刪除佇列的機器
# ---------------------------------------------------------------------------

EXPIRED_ON = TODAY - timedelta(days=30)


@pytest.fixture()
def pve_deletes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """真的去 PVE 刪機器的那一步：只記下被刪的 vmid。"""
    deleted: list[int] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda *, session, vmid, **_kwargs: deleted.append(vmid),
    )
    monkeypatch.setattr(
        deletion_service.proxmox_service,
        "get_status",
        lambda *_a, **_k: {"status": "stopped"},
    )
    return deleted


def _ttl_queued(
    session: Session,
    *,
    owner: User,
    status: DeletionRequestStatus = DeletionRequestStatus.pending,
    queued_before_ttl: bool = False,
) -> tuple[Resource, DeletionRequest]:
    """到期日過了、寬限期也滿了，TTL 把它排進刪除佇列（lifecycle_service._apply_ttl_delete）。

    TTL 先記下這一輪的時間，再建刪除單，所以它排的單一定不早於
    ``scheduled_deletion_at``。``queued_before_ttl``：單是使用者自己先送的，TTL 那一輪
    只是撿到它（create_deletion_request 回傳既有的單）。
    """
    ttl_ran_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    resource, _request = _machine(
        session,
        owner=owner,
        with_request=False,
        expiry_date=EXPIRED_ON,
        scheduled_deletion_at=ttl_ran_at,
    )
    queued = DeletionRequest(
        user_id=owner.id,
        vmid=resource.vmid,
        resource_vmid=resource.vmid,
        name=f"vm-{resource.vmid}",
        node="node-a",
        resource_type="qemu",
        purge=True,
        force=True,
        status=status,
        created_at=ttl_ran_at + timedelta(seconds=-60 if queued_before_ttl else 1),
        started_at=(
            ttl_ran_at + timedelta(minutes=1)
            if status == DeletionRequestStatus.running
            else None
        ),
    )
    session.add(queued)
    session.commit()
    return resource, queued


def _deletion_status(
    session: Session, queued: DeletionRequest
) -> DeletionRequestStatus:
    session.expire_all()
    row = session.get(DeletionRequest, queued.id)
    assert row is not None
    return row.status


@pytest.mark.parametrize("target", [None, TODAY + timedelta(days=30)])
def test_admin_change_takes_the_machine_out_of_the_ttl_deletion_queue(
    db: Session, pve_deletes: list[int], target: date | None
) -> None:
    """TTL 排了刪除、排程還沒輪到它：調整到期要把那張刪除單收回來，
    否則畫面說調整成功，下一輪排程還是把機器刪掉。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, queued = _ttl_queued(db, owner=teacher)
    # 排程那一輪先撈了 pending 的單，還沒輪到執行這張
    scheduler = Session(db.get_bind())
    stale = scheduler.get(DeletionRequest, queued.id)
    assert stale is not None and stale.status == DeletionRequestStatus.pending

    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )

    assert _deletion_status(db, queued) == DeletionRequestStatus.cancelled
    assert db.get(DeletionRequest, queued.id).completed_at is not None
    machine = db.get(Resource, resource.vmid)
    assert machine.expiry_date == target
    assert machine.scheduled_deletion_at is None

    # 手上拿著舊快照的執行端認領不到，之後的排程輪次也不會再撈到
    deletion_service._execute_deletion(scheduler, stale)
    scheduler.close()
    deletion_service.process_pending_deletions(db)
    assert pve_deletes == []
    assert _deletion_status(db, queued) == DeletionRequestStatus.cancelled


def test_admin_change_is_refused_once_the_ttl_deletion_is_running(
    db: Session,
) -> None:
    """已經在刪了就收不回來：拒絕這次調整，到期日不能顯示成改好了。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, queued = _ttl_queued(
        db, owner=teacher, status=DeletionRequestStatus.running
    )

    with pytest.raises(ConflictError) as raised:
        expiry_service.set_by_admin(
            session=db,
            vmid=resource.vmid,
            expiry_date=TODAY + timedelta(days=30),
            admin=admin,
        )

    assert raised.value.message == t("resource_expiry.deletion_in_progress")
    assert _deletion_status(db, queued) == DeletionRequestStatus.running
    machine = db.get(Resource, resource.vmid)
    assert machine.expiry_date == EXPIRED_ON
    assert machine.scheduled_deletion_at is not None
    assert (
        db.exec(select(AuditLog).where(AuditLog.action == "expiry_direct_update")).all()
        == []
    )


def test_withdraw_reloads_scheduled_deletion_at_instead_of_trusting_stale_value(
    db: Session,
) -> None:
    """延期載入資源之後、TTL 才把刪除排程提交的那段時間：記憶體裡的
    ``scheduled_deletion_at`` 還是 None，收回時要鎖列重讀，看到已建好的
    刪除單並收回，不能直接回 True。"""
    teacher = _user(db, UserRole.teacher)
    resource, queued = _ttl_queued(db, owner=teacher)
    stale = SimpleNamespace(vmid=resource.vmid, scheduled_deletion_at=None)

    assert expiry_service._withdraw_ttl_deletion(db, stale) is True  # type: ignore[arg-type]
    assert _deletion_status(db, queued) == DeletionRequestStatus.cancelled


def _write_expired_markers_behind(
    session: Session, vmid: int, **values: Any
) -> None:
    """另開一個 Session 把到期標記直接寫進資料庫，模擬 TTL 在延期
    載入資源之後才提交的那一輪；原 Session 裡的物件保持舊值。"""
    other = Session(session.get_bind())
    try:
        other.execute(
            Resource.__table__.update().where(Resource.vmid == vmid).values(**values)
        )
        other.commit()
    finally:
        other.close()


def test_admin_change_clears_expired_markers_written_after_load(
    db: Session,
) -> None:
    """TTL 在延期載入資源之後才寫四欄的那段時間：記憶體裡還是 None，
    鎖列重讀要把資料庫的值寫回物件，收回刪除單並清掉四欄。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=EXPIRED_ON
    )
    ttl_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    queued = DeletionRequest(
        user_id=teacher.id,
        vmid=resource.vmid,
        resource_vmid=resource.vmid,
        name=f"vm-{resource.vmid}",
        node="node-a",
        resource_type="qemu",
        purge=True,
        force=True,
        status=DeletionRequestStatus.pending,
        created_at=ttl_at + timedelta(seconds=1),
    )
    db.add(queued)
    db.commit()

    loaded = db.get(Resource, resource.vmid)
    assert loaded is not None
    assert loaded.scheduled_deletion_at is None
    assert loaded.auto_stop_reason is None

    _write_expired_markers_behind(
        db,
        resource.vmid,
        scheduled_deletion_at=ttl_at,
        expiry_notified_at=ttl_at,
        auto_stop_at=ttl_at,
        auto_stop_reason="ttl_expired",
    )

    target = TODAY + timedelta(days=30)
    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )

    fresh = Session(db.get_bind())
    try:
        row = fresh.get(Resource, resource.vmid)
        assert row is not None
        assert row.expiry_date == target
        assert row.scheduled_deletion_at is None
        assert row.expiry_notified_at is None
        assert row.auto_stop_at is None
        assert row.auto_stop_reason is None
        deletion = fresh.get(DeletionRequest, queued.id)
        assert deletion is not None
        assert deletion.status == DeletionRequestStatus.cancelled
    finally:
        fresh.close()


def test_admin_change_clears_ttl_auto_stop_written_after_load_without_deletion(
    db: Session,
) -> None:
    """沒有刪除單時鎖列重讀也要做完：TTL 才排的 ttl_expired 關機，
    延期後不能留著把機器關掉。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=EXPIRED_ON
    )
    loaded = db.get(Resource, resource.vmid)
    assert loaded is not None
    assert loaded.auto_stop_reason is None

    ttl_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    _write_expired_markers_behind(
        db,
        resource.vmid,
        expiry_notified_at=ttl_at,
        auto_stop_at=ttl_at,
        auto_stop_reason="ttl_expired",
    )

    target = TODAY + timedelta(days=30)
    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )

    fresh = Session(db.get_bind())
    try:
        row = fresh.get(Resource, resource.vmid)
        assert row is not None
        assert row.expiry_date == target
        assert row.scheduled_deletion_at is None
        assert row.expiry_notified_at is None
        assert row.auto_stop_at is None
        assert row.auto_stop_reason is None
    finally:
        fresh.close()


def test_admin_change_leaves_a_deletion_the_owner_asked_for_alone(
    db: Session,
) -> None:
    """使用者自己按的刪除不歸到期管：這條路只收回 TTL 排的單。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    target = TODAY + timedelta(days=30)

    # 自己按刪除不會設 scheduled_deletion_at
    resource, _request = _machine(
        db, owner=teacher, with_request=False, expiry_date=TODAY + timedelta(days=5)
    )
    own = DeletionRequest(
        user_id=teacher.id,
        vmid=resource.vmid,
        resource_vmid=resource.vmid,
        node="node-a",
        resource_type="qemu",
        status=DeletionRequestStatus.pending,
        created_at=datetime.now(timezone.utc),
    )
    db.add(own)
    db.commit()
    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )
    assert _deletion_status(db, own) == DeletionRequestStatus.pending

    # TTL 那一輪撿到使用者先送的單：單比 TTL 記下的時間早建立，也不收回
    resource, adopted = _ttl_queued(db, owner=teacher, queued_before_ttl=True)
    expiry_service.set_by_admin(
        session=db, vmid=resource.vmid, expiry_date=target, admin=admin
    )
    assert _deletion_status(db, adopted) == DeletionRequestStatus.pending


def test_approving_an_extension_also_takes_the_machine_out_of_the_ttl_queue(
    db: Session,
) -> None:
    """延期申請核准也是把到期往後推，走同一段收回。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    resource, queued = _ttl_queued(db, owner=teacher)
    target = TODAY + timedelta(days=30)
    created = spec_change_service.create(
        session=db,
        request_in=SpecChangeRequestCreate(
            vmid=resource.vmid,
            change_type=SpecChangeType.expiry,
            reason=REASON,
            requested_expiry_date=target,
        ),
        user=teacher,
    )

    spec_change_service.review(
        session=db,
        request_id=created.id,
        review_data=SpecChangeRequestReview(status=SpecChangeRequestStatus.approved),
        reviewer=admin,
    )

    assert _deletion_status(db, queued) == DeletionRequestStatus.cancelled
    machine = db.get(Resource, resource.vmid)
    assert machine.expiry_date == target
    assert machine.scheduled_deletion_at is None


def test_class_extension_takes_its_machines_out_of_the_ttl_queue(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """班級延長：TTL 排的刪除單收回來；已經在刪的那台收不回來，維持原狀並記下，
    其他台照常延長，整個班級不會因為它延長失敗。"""
    teacher = _user(db, UserRole.teacher)
    waiting, waiting_deletion = _ttl_queued(db, owner=teacher)
    deleting, deleting_deletion = _ttl_queued(
        db, owner=teacher, status=DeletionRequestStatus.running
    )
    stopped_at = datetime.now(timezone.utc) - timedelta(days=20)
    stopped, _request = _machine(
        db,
        owner=teacher,
        with_request=False,
        expiry_date=EXPIRED_ON,
        expiry_notified_at=stopped_at,
        auto_stop_at=stopped_at,
        auto_stop_reason="ttl_expired",
    )
    new_end = TODAY + timedelta(days=60)

    with caplog.at_level(logging.WARNING, logger=expiry_service.__name__):
        expiry_service.extend_class_machines(db, [waiting, deleting, stopped], new_end)
    db.commit()

    assert _deletion_status(db, waiting_deletion) == DeletionRequestStatus.cancelled
    assert _deletion_status(db, deleting_deletion) == DeletionRequestStatus.running
    for machine in (waiting, stopped):
        row = db.get(Resource, machine.vmid)
        assert row.expiry_date == new_end
        assert row.expiry_notified_at is None
        assert row.scheduled_deletion_at is None
        assert row.auto_stop_at is None and row.auto_stop_reason is None
    untouched = db.get(Resource, deleting.vmid)
    assert untouched.expiry_date == EXPIRED_ON
    assert untouched.scheduled_deletion_at is not None
    assert str(deleting.vmid) in caplog.text


# ---------------------------------------------------------------------------
# 迄點改了，夾在舊迄點上的 practice_quota 期限也要跟著往後推
# ---------------------------------------------------------------------------


def test_move_window_end_pushes_practice_quota_stop_past_the_old_end(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """手動開機把練習時段夾到舊迄點，延期後期限要往後推到新的練習時數，
    不能留著舊迄點讓機器提前被關；理由仍是 practice_quota，不清成 None。"""
    teacher = _user(db, UserRole.teacher)
    old_day = TODAY + timedelta(days=3)
    resource, request = _machine(
        db,
        owner=teacher,
        window_end=old_day,
        auto_stop_at=_end_at(old_day),
        auto_stop_reason="practice_quota",
    )
    assert request is not None
    fixed_now = datetime.now(timezone.utc)
    monkeypatch.setattr(expiry_service, "_utc_now", lambda: fixed_now)

    new_end = _end_at(TODAY + timedelta(days=30))
    expiry_service._move_window_end(db, resource, request, new_end)

    assert request.end_at == new_end
    assert resource.auto_stop_reason == "practice_quota"
    assert resource.auto_stop_at == fixed_now + timedelta(hours=3)


def test_move_window_end_caps_practice_quota_stop_at_the_new_end(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新迄點比新的練習時數還近時，期限只能排到新迄點。"""
    teacher = _user(db, UserRole.teacher)
    old_day = TODAY + timedelta(days=3)
    resource, request = _machine(
        db,
        owner=teacher,
        window_end=old_day,
        auto_stop_at=_end_at(old_day),
        auto_stop_reason="practice_quota",
    )
    assert request is not None
    old_end = _end_at(old_day)
    fixed_now = old_end - timedelta(minutes=30)
    monkeypatch.setattr(expiry_service, "_utc_now", lambda: fixed_now)

    new_end = old_end + timedelta(hours=1)
    expiry_service._move_window_end(db, resource, request, new_end)

    assert resource.auto_stop_reason == "practice_quota"
    assert resource.auto_stop_at == new_end


def test_move_window_end_pushes_practice_quota_stop_when_window_becomes_open(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改成無期限（新迄點 None）時，夾在舊迄點上的期限同樣要往後推。"""
    teacher = _user(db, UserRole.teacher)
    old_day = TODAY + timedelta(days=3)
    resource, request = _machine(
        db,
        owner=teacher,
        window_end=old_day,
        auto_stop_at=_end_at(old_day),
        auto_stop_reason="practice_quota",
    )
    assert request is not None
    fixed_now = datetime.now(timezone.utc)
    monkeypatch.setattr(expiry_service, "_utc_now", lambda: fixed_now)

    expiry_service._move_window_end(db, resource, request, None)

    assert request.end_at is None
    assert resource.auto_stop_reason == "practice_quota"
    assert resource.auto_stop_at == fixed_now + timedelta(hours=3)


def test_move_window_end_leaves_practice_quota_stop_not_pinned_to_the_old_end(
    db: Session,
) -> None:
    """期限不是舊迄點（自己排的練習時數）時，改迄點不動它。"""
    teacher = _user(db, UserRole.teacher)
    old_day = TODAY + timedelta(days=3)
    stop = _end_at(old_day) - timedelta(hours=2)
    resource, request = _machine(
        db,
        owner=teacher,
        window_end=old_day,
        auto_stop_at=stop,
        auto_stop_reason="practice_quota",
    )
    assert request is not None

    expiry_service._move_window_end(
        db, resource, request, _end_at(TODAY + timedelta(days=30))
    )

    # SQLite 往返會去掉 tzinfo，比較時正規化
    assert normalize_datetime(resource.auto_stop_at) == stop
    assert resource.auto_stop_reason == "practice_quota"


def test_move_window_end_leaves_practice_quota_stop_when_end_moves_earlier(
    db: Session,
) -> None:
    """迄點往前移時不重排：期限仍是舊迄點，往後推才有意義。"""
    teacher = _user(db, UserRole.teacher)
    old_day = TODAY + timedelta(days=10)
    resource, request = _machine(
        db,
        owner=teacher,
        window_end=old_day,
        auto_stop_at=_end_at(old_day),
        auto_stop_reason="practice_quota",
    )
    assert request is not None

    expiry_service._move_window_end(
        db, resource, request, _end_at(TODAY + timedelta(days=3))
    )

    assert normalize_datetime(resource.auto_stop_at) == _end_at(old_day)
    assert resource.auto_stop_reason == "practice_quota"
