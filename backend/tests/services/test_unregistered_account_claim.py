"""還沒完成註冊的帳號由信箱的主人接手。

老師先加進班級名單的學生帳號（以及自己註冊到一半的）處於 ``pending_email``。
學生用同一個信箱走 Google、LDAP 或信箱註冊，接手的是同一個帳號，名下的班級與機器
因此不必搬；註冊開關與審核照平台設定走。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from app.core.config import settings
from app.exceptions import BadRequestError
from app.infrastructure.ldap import LdapUserInfo
from app.models import LdapConfig, User, UserRole
from app.models.registration_policy import RegistrationPolicy
from app.schemas.user import UserRegister
from app.services.user import auth_service, ldap_auth_service, user_service

EMAIL = "s1@school.edu.tw"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    for model in (User, RegistrationPolicy, LdapConfig):
        model.__table__.create(engine)  # type: ignore[attr-defined]
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    for service in (auth_service, ldap_auth_service, user_service):
        monkeypatch.setattr(service.audit_service, "log_action", lambda **kwargs: None)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _policy(db: Session, **fields: bool) -> None:
    values = {"signup_enabled": False, "google_signup_enabled": True, **fields}
    db.add(RegistrationPolicy(id=1, **values))
    db.commit()


def _reserved(db: Session, **fields) -> User:
    """老師先加進名單替學生留的帳號。"""
    values = {
        "email": EMAIL,
        "hashed_password": "x",
        "is_active": False,
        "registration_status": "pending_email",
        **fields,
    }
    user = User(**values)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ── Google ────────────────────────────────────────────────────────────────


def test_google_login_takes_over_the_reserved_account(db):
    _policy(db)
    reserved = _reserved(db)

    token = auth_service._complete_google_login(
        db, EMAIL, {"name": "王小明", "picture": "https://img.example/a.png"}
    )

    assert token.access_token
    db.expire_all()
    user = db.get(User, reserved.id)
    # 同一個帳號（機器掛在它底下），不是另外建一個
    assert user.is_active is True
    assert user.registration_status == "approved"
    assert user.auth_source == "google"
    assert user.full_name == "王小明"
    assert user.avatar_url == "https://img.example/a.png"


def test_google_takeover_waits_for_review_when_approval_is_required(db):
    _policy(db, approval_required=True)
    reserved = _reserved(db)

    with pytest.raises(BadRequestError):
        auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.is_active is False
    # 進了待審核清單，管理員核准後就能登入
    assert user.registration_status == "pending_review"
    assert user.auth_source == "google"


def test_google_takeover_respects_the_first_login_switch(db):
    """管理員關掉 Google 首次登入自動建帳時，留著的帳號也不能從這條路啟用。"""
    _policy(db, google_signup_enabled=False)
    reserved = _reserved(db)

    with pytest.raises(BadRequestError):
        auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.registration_status == "pending_email"
    assert user.auth_source == "local"


def test_google_takeover_keeps_the_name_the_student_typed(db):
    _policy(db)
    reserved = _reserved(db, full_name="註冊時填的名字")

    auth_service._complete_google_login(db, EMAIL, {"name": "Google Name"})

    db.expire_all()
    assert db.get(User, reserved.id).full_name == "註冊時填的名字"


def test_google_takeover_invalidates_the_pending_email_link(db):
    _policy(db)
    reserved = _reserved(db)
    version = reserved.token_version

    auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    assert db.get(User, reserved.id).token_version == version + 1


def test_deactivated_account_is_not_reopened_by_google(db):
    """管理員停用的帳號不是「還沒註冊」：不能用 Google 登入把它開回來。"""
    _policy(db)
    user = _reserved(db, registration_status="approved")

    with pytest.raises(BadRequestError):
        auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    assert db.get(User, user.id).is_active is False


# ── LDAP ──────────────────────────────────────────────────────────────────


def _ldap(db: Session, monkeypatch, *, auto_create: bool, groups=()) -> None:
    db.add(LdapConfig(id=1, enabled=True, auto_create_users=auto_create))
    db.commit()
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda _config, _username, _password: LdapUserInfo(
            dn="uid=s1,ou=people,dc=school,dc=edu",
            email=EMAIL,
            full_name="王小明",
            groups=list(groups),
        ),
    )
    monkeypatch.setattr(
        ldap_auth_service,
        "create_token_pair",
        lambda user: SimpleNamespace(access_token="a", refresh_token="r"),
    )


def test_ldap_login_takes_over_the_reserved_account(db, monkeypatch):
    _ldap(db, monkeypatch, auto_create=True)
    reserved = _reserved(db)

    token = ldap_auth_service.login_ldap(session=db, username="s1", password="pw")

    assert token.access_token == "a"
    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.is_active is True
    assert user.registration_status == "approved"
    assert user.auth_source == "ldap"
    assert user.full_name == "王小明"
    assert user.role == UserRole.student


def test_ldap_takeover_respects_the_auto_create_switch(db, monkeypatch):
    """目錄帳號不自動建帳的平台：留著的帳號維持原狀，學生還能改走信箱註冊。"""
    _ldap(db, monkeypatch, auto_create=False)
    reserved = _reserved(db)

    with pytest.raises(BadRequestError):
        ldap_auth_service.login_ldap(session=db, username="s1", password="pw")

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.is_active is False
    assert user.registration_status == "pending_email"
    # 來源被改成 ldap 的話，信箱註冊會回「信箱已存在」，這個帳號就再也啟用不了
    assert user.auth_source == "local"


# ── 信箱註冊 ───────────────────────────────────────────────────────────────


def test_email_signup_reuses_the_reserved_account_and_keeps_the_name(db, monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.test")
    mails: list[dict] = []
    monkeypatch.setattr(user_service, "send_email", lambda **mail: mails.append(mail))
    _policy(db, signup_enabled=True)
    reserved = _reserved(db)

    user = user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="王小明")
    )

    assert user.id == reserved.id
    assert user.full_name == "王小明"
    assert [mail["email_to"] for mail in mails] == [EMAIL]
