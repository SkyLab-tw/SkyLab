"""老師替學生先加入名單（留了帳號）之後，管理員把註冊途徑全關了。

學生再也無法自己完成註冊（信箱註冊、Google、LDAP 都靠開關），這些帳號要有人收得掉：

- 管理員在使用者管理看得到它們；不能替它們按啟用（沒完成註冊的帳號沒有本人設的密碼）
- 管理員可以刪除。還在準備中的班級名單上那一列要一起拿掉，否則老師送出時會替已刪除、
  沒有人能登入的帳號建一套機器
- 名下已經有班級機器時照一般規則不能刪，等機器走正常的回收（班級結束封存）
"""

import uuid
from collections.abc import Iterator
from datetime import date, time
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import settings
from app.exceptions import BadRequestError
from app.models import (
    TeachingClass,
    TeachingClassStatus,
    TeachingClassStudent,
    User,
    UserRole,
)
from app.models.registration_policy import RegistrationPolicy
from app.repositories import resource as resource_repo
from app.schemas import UserUpdate
from app.services.user import roster_invite_service, user_service


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _record) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    # 老師先加入名單時平台開著 Google 首次登入自動建帳（_reserve 之後關掉）
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    with Session(engine) as session:
        session.add(
            RegistrationPolicy(id=1, signup_enabled=False, google_signup_enabled=True)
        )
        session.commit()
        yield session
    engine.dispose()


def _user(db: Session, email: str, role: UserRole) -> User:
    user = User(email=email, hashed_password="x", role=role)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _class(db: Session, owner: User, status: TeachingClassStatus) -> TeachingClass:
    item = TeachingClass(
        owner_id=owner.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 7),
        weekday=0,
        start_time=time(13, 10),
        end_time=time(16, 0),
        status=status,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _reserve(db: Session, item: TeachingClass, teacher: User, email: str) -> User:
    """老師在準備中的班級替還沒註冊的信箱先加入名單，之後管理員把註冊途徑全關了。"""
    created, invalid, taken = roster_invite_service.invite_students(
        session=db, emails=[email], actor_id=teacher.id, class_id=item.id
    )
    assert (invalid, taken) == ([], [])
    [user] = created
    db.add(TeachingClassStudent(class_id=item.id, user_id=user.id))
    policy = db.get(RegistrationPolicy, 1)
    policy.google_signup_enabled = False
    db.add(policy)
    db.commit()
    db.refresh(user)
    assert roster_invite_service.is_unregistered(user)
    assert not roster_invite_service.invite_available(db)
    return user


def _roster_user_ids(db: Session, item: TeachingClass) -> set[uuid.UUID]:
    return set(
        db.exec(
            select(TeachingClassStudent.user_id).where(
                TeachingClassStudent.class_id == item.id
            )
        ).all()
    )


@pytest.fixture
def people(db: Session) -> SimpleNamespace:
    return SimpleNamespace(
        admin=_user(db, "admin@school.edu", UserRole.admin),
        teacher=_user(db, "teacher@school.edu", UserRole.teacher),
    )


def test_admin_still_sees_reserved_accounts(db: Session, people) -> None:
    item = _class(db, people.teacher, TeachingClassStatus.planning)
    reserved = _reserve(db, item, people.teacher, "s1@school.edu")

    listed = user_service.list_users(session=db)

    assert reserved.id in {user.id for user in listed.data}


def test_admin_cannot_activate_a_reserved_account(db: Session, people) -> None:
    item = _class(db, people.teacher, TeachingClassStatus.planning)
    reserved = _reserve(db, item, people.teacher, "s1@school.edu")

    with pytest.raises(BadRequestError):
        user_service.update_user(
            session=db,
            user_id=reserved.id,
            user_in=UserUpdate(is_active=True),
            current_user_id=people.admin.id,
        )


def test_deleting_a_reserved_account_takes_it_off_planning_rosters(
    db: Session, people
) -> None:
    item = _class(db, people.teacher, TeachingClassStatus.planning)
    reserved = _reserve(db, item, people.teacher, "s1@school.edu")
    classmate = _user(db, "s2@school.edu", UserRole.student)
    db.add(TeachingClassStudent(class_id=item.id, user_id=classmate.id))
    db.commit()

    user_service.delete_user(session=db, user_id=reserved.id, current_user=people.admin)

    db.refresh(reserved)
    assert reserved.deleted_at is not None
    # 送出班級時建機的對象就是名單列：已刪除的帳號不能還在上面
    assert _roster_user_ids(db, item) == {classmate.id}


def test_deleting_keeps_rows_of_classes_that_already_ran(db: Session, people) -> None:
    """封存的班級名單是上課紀錄，不改；帳號能刪就代表他名下已經沒有機器。"""
    planning = _class(db, people.teacher, TeachingClassStatus.planning)
    reserved = _reserve(db, planning, people.teacher, "s1@school.edu")
    archived = _class(db, people.teacher, TeachingClassStatus.archived)
    db.add(TeachingClassStudent(class_id=archived.id, user_id=reserved.id))
    db.commit()

    user_service.delete_user(session=db, user_id=reserved.id, current_user=people.admin)

    assert reserved.id not in _roster_user_ids(db, planning)
    assert reserved.id in _roster_user_ids(db, archived)


def test_reserved_account_with_class_machines_waits_for_normal_reclaim(
    db: Session, people, monkeypatch
) -> None:
    item = _class(db, people.teacher, TeachingClassStatus.planning)
    reserved = _reserve(db, item, people.teacher, "s1@school.edu")
    monkeypatch.setattr(
        resource_repo,
        "get_resources_by_user",
        lambda *, session, user_id, include_trashed=False: [SimpleNamespace(vmid=101)],
    )

    with pytest.raises(BadRequestError):
        user_service.delete_user(
            session=db, user_id=reserved.id, current_user=people.admin
        )

    db.refresh(reserved)
    assert reserved.deleted_at is None
    assert reserved.id in _roster_user_ids(db, item)
