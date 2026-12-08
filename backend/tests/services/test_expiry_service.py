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
