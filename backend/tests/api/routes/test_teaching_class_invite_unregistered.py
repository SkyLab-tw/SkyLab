"""名單可以先加入還沒註冊的學生。

預設行為不變：找不到帳號的信箱照樣退回給老師。老師確認信箱沒打錯、帶
``invite_unregistered`` 再送一次，才替這些信箱留帳號並排進名單，機器照常建；
名單上看得出誰還沒註冊。
"""

import uuid
from datetime import date, time
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes import teaching_classes as routes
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
from app.schemas.teaching_class import StudentAdd

TEACHER = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    # 平台開著 Google 首次登入自動建帳：學生之後有路可以完成註冊
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    with Session(engine) as session:
        session.add(
            RegistrationPolicy(id=1, signup_enabled=False, google_signup_enabled=True)
        )
        session.commit()
        yield session
    engine.dispose()


def _class(db: Session, *, status=TeachingClassStatus.planning) -> TeachingClass:
    item = TeachingClass(
        owner_id=TEACHER.id,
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


def _student(db: Session, email: str, **fields) -> User:
    user = User(email=email, hashed_password="x", **fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _add(db: Session, item: TeachingClass, emails: list[str], *, invite=False):
    return routes.add_students(
        item.id, StudentAdd(emails=emails, invite_unregistered=invite), db, TEACHER
    )


def _roster(db: Session, item: TeachingClass) -> list[TeachingClassStudent]:
    return list(
        db.exec(
            select(TeachingClassStudent).where(TeachingClassStudent.class_id == item.id)
        ).all()
    )


def test_unknown_emails_are_still_returned_by_default(db):
    """打錯的信箱不能默默變成一個帳號和一套機器：先退回，讓老師看過。"""
    item = _class(db)
    _student(db, "known@school.edu.tw")

    result = _add(db, item, ["known@school.edu.tw", "new@school.edu.tw"])

    assert result["added"] == 1
    assert result["not_found"] == ["new@school.edu.tw"]
    assert result["invited"] == []
    assert result["invite_available"] is True
    assert (
        db.exec(select(User).where(User.email == "new@school.edu.tw")).first() is None
    )


def test_confirming_enrolls_students_who_have_not_registered(db):
    item = _class(db)
    _student(db, "known@school.edu.tw")

    result = _add(db, item, ["known@school.edu.tw", "new@school.edu.tw"], invite=True)

    assert result["added"] == 2
    assert result["not_found"] == []
    assert result["invited"] == ["new@school.edu.tw"]
    reserved = db.exec(select(User).where(User.email == "new@school.edu.tw")).one()
    assert reserved.registration_status == "pending_email"
    assert reserved.is_active is False
    # 名單上有他，建機就會替他建一套
    assert reserved.id in {row.user_id for row in _roster(db, item)}


def test_roster_shows_who_has_not_registered(db):
    item = _class(db)
    _student(db, "known@school.edu.tw", full_name="王小明")

    result = _add(db, item, ["known@school.edu.tw", "new@school.edu.tw"], invite=True)

    registered = {
        row["email"]: row["registered"] for row in result["class"]["students"]
    }
    assert registered == {"known@school.edu.tw": True, "new@school.edu.tw": False}


def test_student_who_started_signing_up_counts_as_not_registered(db):
    """自己註冊到一半（還沒點驗證信）的學生本來就加得進名單，名單上一樣要標出來。"""
    item = _class(db)
    _student(
        db, "half@school.edu.tw", is_active=False, registration_status="pending_email"
    )

    result = _add(db, item, ["half@school.edu.tw"])

    assert result["added"] == 1
    assert result["class"]["students"][0]["registered"] is False


def test_values_that_are_not_emails_stay_out_of_the_roster(db):
    item = _class(db)

    result = _add(db, item, ["11056001", "new@school.edu.tw"], invite=True)

    assert result["added"] == 1
    assert result["invalid_email"] == ["11056001"]
    assert len(_roster(db, item)) == 1


def test_adding_the_same_unregistered_student_twice_keeps_one_row(db):
    item = _class(db)

    _add(db, item, ["new@school.edu.tw"], invite=True)
    result = _add(db, item, ["new@school.edu.tw"], invite=True)

    assert result["added"] == 0
    assert len(_roster(db, item)) == 1
    assert len(db.exec(select(User)).all()) == 1


def test_refused_when_the_platform_has_no_open_registration(db):
    """帳號只能由管理員建立的平台：留下來的帳號沒有人能啟用，所以不留。"""
    policy = db.get(RegistrationPolicy, 1)
    policy.google_signup_enabled = False
    db.add(policy)
    db.commit()
    item = _class(db)

    assert _add(db, item, ["new@school.edu.tw"])["invite_available"] is False
    with pytest.raises(BadRequestError):
        _add(db, item, ["new@school.edu.tw"], invite=True)

    db.rollback()
    assert db.exec(select(User)).all() == []
    assert _roster(db, item) == []


def test_accounts_that_cannot_join_are_never_reserved_as_students(db):
    """管理員帳號和開這個班的老師本人不收；帶 invite_unregistered 也不替他們留帳號。"""
    item = _class(db)
    _student(db, "admin1@school.edu.tw", role=UserRole.admin)
    db.add(
        User(
            id=TEACHER.id,
            email="owner@school.edu.tw",
            hashed_password="x",
            role=UserRole.teacher,
        )
    )
    db.commit()

    result = _add(
        db, item, ["admin1@school.edu.tw", "owner@school.edu.tw"], invite=True
    )

    assert result["added"] == 0
    assert result["invalid_role"] == ["admin1@school.edu.tw", "owner@school.edu.tw"]
    assert result["invited"] == []
    assert _roster(db, item) == []
    assert len(db.exec(select(User)).all()) == 2


def test_other_teachers_join_with_their_own_account(db):
    """其他老師可以當這個班的學生：用他原本的帳號加入，不是替信箱留一個待註冊的學生帳號。"""
    item = _class(db)
    teacher = _student(db, "t1@school.edu.tw", role=UserRole.teacher)

    result = _add(db, item, ["t1@school.edu.tw"], invite=True)

    assert result["added"] == 1
    assert result["invalid_role"] == []
    assert result["invited"] == []
    assert [row.user_id for row in _roster(db, item)] == [teacher.id]
    db.refresh(teacher)
    assert teacher.role == UserRole.teacher
    assert teacher.registration_status != "pending_email"
    assert len(db.exec(select(User)).all()) == 1


@pytest.mark.parametrize(
    "status",
    [
        TeachingClassStatus.pending_review,
        TeachingClassStatus.provisioning,
        TeachingClassStatus.active,
    ],
)
def test_roster_stays_locked_once_submitted(db, status):
    item = _class(db, status=status)

    with pytest.raises(BadRequestError):
        _add(db, item, ["new@school.edu.tw"], invite=True)

    assert db.exec(select(User)).all() == []
