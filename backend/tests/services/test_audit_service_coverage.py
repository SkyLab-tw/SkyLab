"""app.services.user.audit_service 的查詢與統計函式補測（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import AuditAction, AuditLog, User, UserRole
from app.services.user import audit_service as svc


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _user(
    db: Session,
    email: str,
    full_name: str | None = None,
    role: UserRole = UserRole.student,
) -> User:
    user = User(email=email, hashed_password="x", full_name=full_name, role=role)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _resource_log(
    db: Session,
    *,
    user_id: uuid.UUID | None,
    action: AuditAction,
    created_at: datetime,
    ip_address: str = "203.0.113.7",
    user_agent: str = "Browser/1.0",
    details: str = "did something",
) -> AuditLog:
    row = AuditLog(
        user_id=user_id,
        vmid=101,
        resource_vmid=101,
        action=action.value,
        details=details,
        ip_address=ip_address,
        user_agent=user_agent,
        created_at=created_at,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_get_stats_wraps_repository_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def fake_stats(**kwargs: Any) -> dict[str, int]:
        seen.append(kwargs)
        return {"total": 5, "danger": 1, "login_failed": 2, "active_users": 3}

    monkeypatch.setattr(svc.audit_repo, "get_audit_stats", fake_stats)
    stats = svc.get_stats(session=None)
    assert (stats.total, stats.danger, stats.login_failed, stats.active_users) == (
        5,
        1,
        2,
        3,
    )
    assert seen == [{"session": None, "start_time": None, "end_time": None}]


def test_list_action_metas_covers_every_action() -> None:
    metas = {meta.value: meta.category for meta in svc.list_action_metas()}
    assert set(metas) == {action.value for action in AuditAction}
    assert metas[AuditAction.login_success.value] == "auth"
    # 每個動作都必須有明確分類：漏分類會在稽核頁顯示成 [other]，
    # 還沒分類的動作要直接讓測試變紅，不能用預設值放行。
    assert all(action in svc.ACTION_CATEGORY for action in AuditAction)
    assert "other" not in metas.values()
    assert metas[AuditAction.login_ldap_failed.value] == "auth"
    assert metas[AuditAction.totp_admin_reset.value] == "auth"
    assert metas[AuditAction.resource_transfer.value] == "resource"
    assert metas[AuditAction.credential_update.value] == "resource"
    assert metas[AuditAction.ai_ssh_exec.value] == "ai"
    assert metas[AuditAction.ai_ssh_exec_blocked.value] == "ai"
    assert metas[AuditAction.ai_guest_diagnostic.value] == "ai"
    assert metas[AuditAction.mining_ban.value] == "security"


def test_list_audit_users_and_get_all(db: Session) -> None:
    actor = _user(db, "b-actor@example.com", "Actor")
    _user(db, "a-silent@example.com")
    svc.log_action(
        session=db,
        user_id=actor.id,
        action=AuditAction.user_update,
        details="changed something",
        ip_address="10.0.0.1",
        user_agent="pytest",
    )
    svc.log_action(
        session=db,
        user_id=None,
        action=AuditAction.login_failed,
        details="anonymous failure",
        ip_address="10.0.0.2",
        user_agent="pytest",
    )

    options = svc.list_audit_users(session=db)
    assert [(o.id, o.email, o.full_name) for o in options] == [
        (actor.id, actor.email, "Actor")
    ]

    logs = svc.get_all(session=db)
    assert logs.count == 2
    by_details = {log.details: log for log in logs.data}
    assert by_details["changed something"].user_email == actor.email
    assert by_details["anonymous failure"].user_email is None
    assert isinstance(by_details["anonymous failure"].id, uuid.UUID)


def _seed_transfer(db: Session) -> tuple[User, User, User, datetime]:
    """前任擁有者把機器轉給新擁有者；回傳（前任、新任、老師、轉移時間）。"""
    previous = _user(db, "previous@example.com")
    new_owner = _user(db, "new-owner@example.com")
    teacher = _user(db, "teacher@example.com", role=UserRole.teacher)
    transfer_at = datetime(2099, 2, 1, tzinfo=timezone.utc)
    _resource_log(
        db,
        user_id=previous.id,
        action=AuditAction.resource_start,
        created_at=transfer_at - timedelta(hours=1),
    )
    _resource_log(
        db,
        user_id=previous.id,
        action=AuditAction.resource_transfer,
        created_at=transfer_at,
    )
    _resource_log(
        db,
        user_id=new_owner.id,
        action=AuditAction.resource_start,
        created_at=transfer_at + timedelta(minutes=5),
        ip_address="198.51.100.2",
    )
    _resource_log(
        db,
        user_id=teacher.id,
        action=AuditAction.resource_stop,
        created_at=transfer_at + timedelta(minutes=10),
        ip_address="203.0.113.7",
        user_agent="TeacherBrowser/1.0",
    )
    return previous, new_owner, teacher, transfer_at


def test_get_resource_logs_hides_pre_transfer_and_masks_other_actors(
    db: Session,
) -> None:
    _, new_owner, _, _ = _seed_transfer(db)

    result = svc.get_resource_logs(
        session=db, viewer=new_owner, vmid=101, skip=0, limit=100
    )

    # 轉移當下與之前的紀錄不回；總數就是看得到的筆數
    assert result.count == 2
    assert [log.action for log in result.data] == [
        AuditAction.resource_stop.value,
        AuditAction.resource_start.value,
    ]
    other, own = result.data
    # 別人的來源 IP／User-Agent 遮掉，本人保留
    assert other.ip_address is None
    assert other.user_agent is None
    assert own.ip_address == "198.51.100.2"
    assert own.user_agent == "Browser/1.0"


def test_get_resource_logs_admin_sees_all_records_unmasked(db: Session) -> None:
    admin = _user(db, "admin@example.com", role=UserRole.admin)
    _seed_transfer(db)

    result = svc.get_resource_logs(
        session=db, viewer=admin, vmid=101, skip=0, limit=100
    )

    assert result.count == 4
    assert all(log.ip_address is not None for log in result.data)
    assert all(log.user_agent is not None for log in result.data)


def test_get_resource_logs_without_transfer_returns_all_masked_for_others(
    db: Session,
) -> None:
    owner = _user(db, "owner@example.com")
    other = _user(db, "other@example.com")
    now = datetime(2099, 2, 1, tzinfo=timezone.utc)
    _resource_log(
        db,
        user_id=owner.id,
        action=AuditAction.resource_start,
        created_at=now,
        ip_address="198.51.100.2",
    )
    _resource_log(
        db,
        user_id=other.id,
        action=AuditAction.resource_stop,
        created_at=now + timedelta(minutes=1),
    )

    result = svc.get_resource_logs(session=db, viewer=owner, vmid=101)

    assert result.count == 2
    by_ip = {log.ip_address: log for log in result.data}
    assert by_ip["198.51.100.2"].user_id == owner.id
    assert result.data[0].user_id == other.id
    assert result.data[0].ip_address is None
    assert result.data[0].user_agent is None


def test_get_resource_logs_paginates_same_timestamp_records_without_gaps(
    db: Session,
) -> None:
    owner = _user(db, "owner@example.com")
    transfer_at = datetime(2099, 2, 1, tzinfo=timezone.utc)
    _resource_log(
        db,
        user_id=owner.id,
        action=AuditAction.resource_transfer,
        created_at=transfer_at,
    )
    same_time = transfer_at + timedelta(hours=1)
    seeded = [
        _resource_log(
            db,
            user_id=owner.id,
            action=AuditAction.resource_start,
            created_at=same_time,
            details=f"record-{i}",
        )
        for i in range(5)
    ]

    pages = [
        svc.get_resource_logs(
            session=db, viewer=owner, vmid=101, skip=skip, limit=2
        )
        for skip in (0, 2, 4)
    ]

    assert [len(page.data) for page in pages] == [2, 2, 1]
    assert all(page.count == 5 for page in pages)
    seen = [log.id for page in pages for log in page.data]
    # 同一時間的紀錄依 id 降序，跨頁不重不漏
    assert seen == sorted((row.id for row in seeded), key=lambda row_id: row_id.int, reverse=True)
    assert set(seen) == {row.id for row in seeded}
