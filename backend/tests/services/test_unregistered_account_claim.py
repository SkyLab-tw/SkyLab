"""還沒完成註冊的帳號由信箱的主人接手。

老師先加進班級名單的學生帳號（以及自己註冊到一半的）處於 ``pending_email``。
學生用同一個信箱走 Google、LDAP 或信箱註冊，接手的是同一個帳號，名下的班級與機器
因此不必搬；註冊開關與審核照平台設定走。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from html import unescape
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from app.core.config import settings
from app.core.security import ALGORITHM
from app.exceptions import BadRequestError
from app.infrastructure.ldap import LdapUserInfo
from app.models import LdapConfig, PushSubscription, User, UserRole
from app.models.registration_policy import RegistrationPolicy
from app.schemas.user import SignupConfirm, UserRegister
from app.services.user import auth_service, ldap_auth_service, user_service

EMAIL = "s1@school.edu.tw"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    # PushSubscription 有外鍵指向 user，必須排在 User 之後建
    for model in (User, PushSubscription, RegistrationPolicy, LdapConfig):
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


def test_google_takeover_prefers_google_profile_over_unverified_one(db):
    """還沒完成註冊的帳號上的姓名與頭像沒驗證過（舊版註冊表單直接寫進來的，
    誰都能送）：Google 驗證過信箱，以它給的為準。"""
    _policy(db)
    reserved = _reserved(
        db, full_name="別人亂填的名字", avatar_url="https://evil.example/x.png"
    )

    auth_service._complete_google_login(
        db, EMAIL, {"name": "王小明", "picture": "https://img.example/a.png"}
    )

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.full_name == "王小明"
    assert user.avatar_url == "https://img.example/a.png"


def test_google_takeover_keeps_existing_profile_when_google_gives_none(db):
    _policy(db)
    reserved = _reserved(db, full_name="王小明", avatar_url="https://img.example/a.png")

    auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.full_name == "王小明"
    assert user.avatar_url == "https://img.example/a.png"


def test_google_takeover_invalidates_the_pending_email_link(db):
    _policy(db)
    reserved = _reserved(db)
    version = reserved.token_version

    auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    assert db.get(User, reserved.id).token_version == version + 1


def _add_subscription(db: Session, user_id) -> None:
    db.add(
        PushSubscription(
            user_id=user_id,
            endpoint=f"https://push.example.com/{uuid.uuid4().hex}",
            p256dh="p256dh",
            auth="auth",
        )
    )
    db.commit()


def test_google_takeover_deletes_push_subscriptions(db):
    """Google 接手完成註冊時 token_version +1，推播訂閱也要刪。"""
    _policy(db)
    reserved = _reserved(db)
    other = _reserved(db, email="other@school.edu.tw")
    _add_subscription(db, reserved.id)
    _add_subscription(db, other.id)

    auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    remaining = db.exec(select(PushSubscription)).all()
    assert [sub.user_id for sub in remaining] == [other.id]


def test_deactivated_account_is_not_reopened_by_google(db):
    """管理員停用的帳號不是「還沒註冊」：不能用 Google 登入把它開回來。"""
    _policy(db)
    user = _reserved(db, registration_status="approved")

    with pytest.raises(BadRequestError):
        auth_service._complete_google_login(db, EMAIL, {})

    db.expire_all()
    assert db.get(User, user.id).is_active is False


# ── LDAP ──────────────────────────────────────────────────────────────────


def _ldap(
    db: Session, monkeypatch, *, auto_create: bool, groups=(), full_name="王小明"
) -> None:
    db.add(LdapConfig(id=1, enabled=True, auto_create_users=auto_create))
    db.commit()
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda _config, _username, _password: LdapUserInfo(
            dn="uid=s1,ou=people,dc=school,dc=edu",
            email=EMAIL,
            full_name=full_name,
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


def test_ldap_takeover_deletes_push_subscriptions(db, monkeypatch):
    """LDAP 接手完成註冊時 token_version +1，推播訂閱也要刪。"""
    _ldap(db, monkeypatch, auto_create=True)
    reserved = _reserved(db)
    other = _reserved(db, email="other@school.edu.tw")
    _add_subscription(db, reserved.id)
    _add_subscription(db, other.id)

    ldap_auth_service.login_ldap(session=db, username="s1", password="pw")

    db.expire_all()
    remaining = db.exec(select(PushSubscription)).all()
    assert [sub.user_id for sub in remaining] == [other.id]


def test_ldap_takeover_prefers_directory_name_over_unverified_one(db, monkeypatch):
    _ldap(db, monkeypatch, auto_create=True)
    reserved = _reserved(db, full_name="別人亂填的名字")

    ldap_auth_service.login_ldap(session=db, username="s1", password="pw")

    db.expire_all()
    assert db.get(User, reserved.id).full_name == "王小明"


def test_ldap_takeover_keeps_existing_name_when_directory_gives_none(db, monkeypatch):
    _ldap(db, monkeypatch, auto_create=True, full_name=None)
    reserved = _reserved(db, full_name="王小明")

    ldap_auth_service.login_ldap(session=db, username="s1", password="pw")

    db.expire_all()
    assert db.get(User, reserved.id).full_name == "王小明"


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


PASSWORD = "StrongPass123!"


def _mailbox(db: Session, monkeypatch) -> list[dict]:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.test")
    mails: list[dict] = []
    monkeypatch.setattr(user_service, "send_email", lambda **mail: mails.append(mail))
    _policy(db, signup_enabled=True)
    return mails


def _link_token(mail: dict) -> str:
    link = unescape(mail["html_content"].split('href="')[1].split('"')[0])
    return parse_qs(urlparse(link).fragment)["token"][0]


def _confirm(db: Session, token: str) -> None:
    # 經過端點的 schema：驗證連結裡的 token 要放得進確認請求
    body = SignupConfirm(token=token, password=PASSWORD)
    user_service.confirm_signup(session=db, token=body.token, password=body.password)


def test_email_signup_reuses_the_reserved_account(db, monkeypatch):
    mails = _mailbox(db, monkeypatch)
    reserved = _reserved(db)

    user = user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="王小明")
    )

    assert user.id == reserved.id
    assert [mail["email_to"] for mail in mails] == [EMAIL]


def test_email_signup_reregister_deletes_push_subscriptions(db, monkeypatch):
    """重複註冊會把 token_version +1 作廢舊驗證連結，推播訂閱也要刪。"""
    _mailbox(db, monkeypatch)
    reserved = _reserved(db)
    other = _reserved(db, email="other@school.edu.tw")
    _add_subscription(db, reserved.id)
    _add_subscription(db, other.id)

    user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="王小明")
    )

    db.expire_all()
    remaining = db.exec(select(PushSubscription)).all()
    assert [sub.user_id for sub in remaining] == [other.id]


def test_email_signup_does_not_name_the_reserved_account_before_verification(
    db, monkeypatch
):
    """註冊不用登入：猜得到學號信箱的人送一次註冊，不能讓班級名單顯示他填的名字。"""
    mails = _mailbox(db, monkeypatch)
    reserved = _reserved(db)

    user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="別人亂填的名字")
    )

    db.expire_all()
    assert db.get(User, reserved.id).full_name is None
    assert len(mails) == 1


def test_email_signup_names_the_account_once_the_link_is_used(db, monkeypatch):
    mails = _mailbox(db, monkeypatch)
    reserved = _reserved(db)

    user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="王小明")
    )
    _confirm(db, _link_token(mails[0]))

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.registration_status == "approved"
    assert user.full_name == "王小明"


def test_new_signup_stores_profile_only_after_verification(db, monkeypatch):
    mails = _mailbox(db, monkeypatch)

    created = user_service.register_user(
        session=db,
        user_in=UserRegister(
            email=EMAIL, full_name="王小明", avatar_url="https://img.example/a.png"
        ),
    )

    db.expire_all()
    user = db.get(User, created.id)
    assert user.registration_status == "pending_email"
    assert user.full_name is None
    assert user.avatar_url is None

    _confirm(db, _link_token(mails[0]))

    db.expire_all()
    user = db.get(User, created.id)
    assert user.full_name == "王小明"
    assert user.avatar_url == "https://img.example/a.png"


def test_only_the_latest_signup_name_takes_effect(db, monkeypatch):
    """每次註冊都讓舊連結作廢：生效的是收得到信的那個人最後填的名字。"""
    mails = _mailbox(db, monkeypatch)
    reserved = _reserved(db)

    user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="第一次的名字")
    )
    user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name="王小明")
    )
    first, second = (_link_token(mail) for mail in mails)

    with pytest.raises(BadRequestError):
        _confirm(db, first)
    _confirm(db, second)

    db.expire_all()
    assert db.get(User, reserved.id).full_name == "王小明"


def test_old_signup_link_without_name_still_verifies_and_keeps_the_name(
    db, monkeypatch
):
    """修正前寄出的連結沒有姓名：照樣能完成註冊，姓名欄位不動。"""
    _mailbox(db, monkeypatch)
    reserved = _reserved(db, full_name="王小明")
    token = jwt.encode(
        {
            "sub": str(reserved.id),
            "type": "signup_verify",
            "email": EMAIL,
            "ver": reserved.token_version,
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        settings.SECRET_KEY,
        algorithm=ALGORITHM,
    )

    _confirm(db, token)

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.registration_status == "approved"
    assert user.full_name == "王小明"


def test_longest_profile_round_trips_through_the_link(db, monkeypatch):
    """欄位允許的最長中文姓名與頭像網址都放得進連結、確認請求收得下。"""
    mails = _mailbox(db, monkeypatch)
    reserved = _reserved(db)
    name = "王" * 255
    avatar = "https://img.example/" + "a" * (2048 - len("https://img.example/"))

    user_service.register_user(
        session=db, user_in=UserRegister(email=EMAIL, full_name=name, avatar_url=avatar)
    )
    _confirm(db, _link_token(mails[0]))

    db.expire_all()
    user = db.get(User, reserved.id)
    assert user.full_name == name
    assert user.avatar_url == avatar
