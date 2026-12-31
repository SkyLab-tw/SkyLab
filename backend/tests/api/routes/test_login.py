import re
import time
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pwdlib.hashers.bcrypt import BcryptHasher
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.config import settings
from app.core.security import get_password_hash, verify_password
from app.exceptions import BadRequestError
from app.models import User
from app.repositories.user import create_user, get_user_by_email
from app.schemas import UserCreate
from app.services.user import auth_service
from app.utils import decode_password_reset_token, generate_password_reset_token
from tests.utils.user import user_authentication_headers
from tests.utils.utils import random_email, random_lower_string, random_password


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """背景執行緒寄信是異步的：輪詢等到條件成立或逾時。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _token_from_reset_email(html_content: str) -> str:
    match = re.search(r"#token=([^\s\"'<>]+)", html_content)
    assert match is not None, "重設信沒有重設連結"
    return match.group(1)


def test_get_access_token(client: TestClient, db: Session) -> None:
    login_data = {
        "username": settings.FIRST_SUPERUSER,
        "password": settings.FIRST_SUPERUSER_PASSWORD,
    }
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    tokens = r.json()
    assert r.status_code == 200
    assert "access_token" in tokens
    assert tokens["access_token"]


def test_get_access_token_incorrect_password(client: TestClient, db: Session) -> None:
    login_data = {
        "username": settings.FIRST_SUPERUSER,
        "password": "incorrect",
    }
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    assert r.status_code == 400


def test_recovery_password(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    email = settings.EMAIL_TEST_USER
    with (
        patch("app.services.user.auth_service.send_email") as send_email,
        patch("app.core.config.settings.SMTP_HOST", "smtp.example.com"),
        patch("app.core.config.settings.SMTP_USER", "admin@example.com"),
    ):
        r = client.post(
            f"{settings.API_V1_STR}/password-recovery/{email}",
            headers=normal_user_token_headers,
        )
        assert r.status_code == 200
        assert r.json() == {
            "message": "If that email is registered, we sent a password recovery link"
        }
        # 寄信在背景執行緒，必須等它完成並留在 patch 內檢查，否則
        # 寄信壞掉或根本沒寄，這支測試仍會通過
        assert _wait_for(lambda: send_email.call_count == 1), (
            "啟用中的帳號請求重設密碼應該寄出一封信"
        )
        send_email.assert_called_once()
        kwargs = send_email.call_args.kwargs
        assert kwargs["email_to"] == email
        decoded = decode_password_reset_token(
            _token_from_reset_email(kwargs["html_content"])
        )
        assert decoded is not None
        assert decoded[0] == email


def test_recovery_password_user_not_exits(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    email = random_email()
    with patch("app.services.user.auth_service.send_email") as send_email:
        r = client.post(
            f"{settings.API_V1_STR}/password-recovery/{email}",
            headers=normal_user_token_headers,
        )
    # Should return 200 with generic message to prevent email enumeration attacks
    assert r.status_code == 200
    assert r.json() == {
        "message": "If that email is registered, we sent a password recovery link"
    }
    send_email.assert_not_called()


def test_recover_password_sends_decodable_reset_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """service 層用真的 token 與信件內容驗證成功寄出的收件人與連結。"""
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="active.student@example.com",
        auth_source="local",
        token_version=2,
        deleted_at=None,
        is_active=True,
    )
    sent: list[dict] = []
    monkeypatch.setattr(
        auth_service.user_repo,
        "get_user_by_email",
        lambda *, session, email: user if email == user.email else None,
    )
    monkeypatch.setattr(auth_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(
        auth_service, "send_email", lambda **kwargs: sent.append(kwargs)
    )

    auth_service.recover_password(session=object(), email=user.email)  # type: ignore[arg-type]
    assert _wait_for(lambda: bool(sent)), "啟用中的帳號應該寄出重設信"
    assert len(sent) == 1
    assert sent[0]["email_to"] == user.email
    assert decode_password_reset_token(
        _token_from_reset_email(sent[0]["html_content"])
    ) == (user.email, 2)

    # 不存在的信箱不啟動寄信執行緒，呼叫回來時就確定沒寄
    auth_service.recover_password(session=object(), email="missing@example.com")  # type: ignore[arg-type]
    assert len(sent) == 1


def test_reset_password(client: TestClient, db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    new_password = random_password()

    user_create = UserCreate(
        email=email,
        full_name="Test User",
        password=password,
        is_active=True,
    )
    user = create_user(session=db, user_create=user_create)
    db.commit()
    db.refresh(user)
    token = generate_password_reset_token(email=email)
    headers = user_authentication_headers(client=client, email=email, password=password)
    data = {"new_password": new_password, "token": token}

    r = client.post(
        f"{settings.API_V1_STR}/reset-password/",
        headers=headers,
        json=data,
    )

    assert r.status_code == 200
    assert r.json() == {"message": "Password updated successfully"}

    db.refresh(user)
    verified, _ = verify_password(new_password, user.hashed_password)
    assert verified


def test_reset_password_invalid_token(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    data = {"new_password": "changethis", "token": "invalid"}
    r = client.post(
        f"{settings.API_V1_STR}/reset-password/",
        headers=superuser_token_headers,
        json=data,
    )
    response = r.json()

    assert "detail" in response
    assert r.status_code == 400
    assert response["detail"] == "無效的 token"


def test_login_with_bcrypt_password_upgrades_to_argon2(
    client: TestClient, db: Session
) -> None:
    """Test that logging in with a bcrypt password hash upgrades it to argon2."""
    email = random_email()
    password = random_lower_string()

    # Create a bcrypt hash directly (simulating legacy password)
    bcrypt_hasher = BcryptHasher()
    bcrypt_hash = bcrypt_hasher.hash(password)
    assert bcrypt_hash.startswith("$2")  # bcrypt hashes start with $2

    user = User(email=email, hashed_password=bcrypt_hash, is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)

    assert user.hashed_password.startswith("$2")

    login_data = {"username": email, "password": password}
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    assert r.status_code == 200
    tokens = r.json()
    assert "access_token" in tokens

    db.refresh(user)

    # Verify the hash was upgraded to argon2
    assert user.hashed_password.startswith("$argon2")

    verified, updated_hash = verify_password(password, user.hashed_password)
    assert verified
    # Should not need another update since it's already argon2
    assert updated_hash is None


def test_login_with_argon2_password_keeps_hash(client: TestClient, db: Session) -> None:
    """Test that logging in with an argon2 password hash does not update it."""
    email = random_email()
    password = random_lower_string()

    # Create an argon2 hash (current default)
    argon2_hash = get_password_hash(password)
    assert argon2_hash.startswith("$argon2")

    # Create user with argon2 hash
    user = User(email=email, hashed_password=argon2_hash, is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)

    original_hash = user.hashed_password

    login_data = {"username": email, "password": password}
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    assert r.status_code == 200
    tokens = r.json()
    assert "access_token" in tokens

    db.refresh(user)

    assert user.hashed_password == original_hash
    assert user.hashed_password.startswith("$argon2")


def _mock_google_tokeninfo(monkeypatch, data: dict[str, str]) -> None:
    async def fake_fetch_id_token_info(id_token: str) -> dict[str, str]:
        return data

    monkeypatch.setattr(
        "app.services.user.auth_service.fetch_id_token_info", fake_fetch_id_token_info
    )


@pytest.fixture()
def memory_session(monkeypatch: pytest.MonkeyPatch):
    # 記憶體 SQLite：不需應用程式資料庫也能走完整的 Google 首次登入流程。
    # StaticPool 讓 threadpool 裡的 DB 工作共用同一條連線。
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "google-client")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.test")
    monkeypatch.setattr(settings, "ENVIRONMENT", "local")
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("signup_enabled", [False, True])
async def test_google_first_login_is_decided_by_enable_signup_when_mail_ready(
    memory_session: Session, monkeypatch: pytest.MonkeyPatch, signup_enabled: bool
) -> None:
    # SMTP 與寄信設定都備齊後，是否自動建帳只能由 ENABLE_SIGNUP 決定；
    # 若政策計算不再看這個開關，關閉時也會建帳，這支測試就失敗
    monkeypatch.setattr(settings, "ENABLE_SIGNUP", signup_enabled)
    email = f"{random_lower_string()}@example.com"
    _mock_google_tokeninfo(
        monkeypatch,
        {
            "aud": "google-client",
            "email": email,
            "email_verified": "true",
        },
    )
    if signup_enabled:
        token = await auth_service.google_login(
            session=memory_session, id_token="valid-google-token"
        )
        assert token.access_token
        assert get_user_by_email(session=memory_session, email=email) is not None
    else:
        with pytest.raises(BadRequestError):
            await auth_service.google_login(
                session=memory_session, id_token="valid-google-token"
            )
        assert get_user_by_email(session=memory_session, email=email) is None


def test_google_login_is_case_insensitive_for_existing_user(
    client: TestClient, db: Session, monkeypatch
) -> None:
    # 帶大寫但每次隨機：固定信箱重跑第二次會撞唯一約束，並把共用的
    # db session 拖進 PendingRollbackError
    email = f"Mixed{random_lower_string()}@example.com"
    user_create = UserCreate(
        email=email,
        full_name="Google User",
        password=random_lower_string(),
        is_active=True,
    )
    create_user(session=db, user_create=user_create)
    db.commit()

    with patch("app.services.user.auth_service.settings.GOOGLE_CLIENT_ID", "google-client"):
        _mock_google_tokeninfo(
            monkeypatch,
            {
                "aud": "google-client",
                "email": email.lower(),
                "email_verified": "true",
            },
        )
        r = client.post(
            f"{settings.API_V1_STR}/login/google",
            json={"id_token": "valid-google-token"},
        )

    assert r.status_code == 200
    tokens = r.json()
    assert tokens["access_token"]
    assert tokens["refresh_token"]


def test_google_login_unregistered_email_has_clear_error(
    client: TestClient, db: Session, monkeypatch
) -> None:
    with (
        patch(
            "app.services.user.auth_service.settings.GOOGLE_CLIENT_ID", "google-client"
        ),
        patch("app.services.user.auth_service.settings.ENABLE_SIGNUP", False),
        # SMTP 備齊讓 _signup_ready 成立，ENABLE_SIGNUP 才會是唯一決定
        # 自動建帳與否的變數；沒設 SMTP 時即使開關有作用也一樣被擋
        patch("app.services.user.auth_service.settings.SMTP_HOST", "smtp.example.test"),
        patch(
            "app.services.user.auth_service.settings.EMAILS_FROM_EMAIL",
            "noreply@example.test",
        ),
    ):
        _mock_google_tokeninfo(
            monkeypatch,
            {
                "aud": "google-client",
                "email": "missing-google-user@example.com",
                "email_verified": "true",
            },
        )
        r = client.post(
            f"{settings.API_V1_STR}/login/google",
            json={"id_token": "valid-google-token"},
        )

    assert r.status_code == 400
    assert r.json()["detail"] == "此 Google 帳號尚未註冊"


def test_google_login_auto_registers_any_verified_email(
    client: TestClient, db: Session, monkeypatch
) -> None:
    email = f"{random_lower_string()}@gmail.com"
    with (
        patch(
            "app.services.user.auth_service.settings.GOOGLE_CLIENT_ID", "google-client"
        ),
        patch("app.services.user.auth_service.settings.ENABLE_SIGNUP", True),
        patch("app.services.user.auth_service.settings.SMTP_HOST", "smtp.example.test"),
        patch("app.services.user.auth_service.settings.EMAILS_FROM_EMAIL", "noreply@example.test"),
    ):
        _mock_google_tokeninfo(
            monkeypatch,
            {
                "aud": "google-client",
                "email": email,
                "email_verified": "true",
                "name": "First Login Student",
                "picture": "https://example.com/avatar.png",
            },
        )
        r = client.post(
            f"{settings.API_V1_STR}/login/google",
            json={"id_token": "valid-google-token"},
        )

    assert r.status_code == 200
    assert r.json()["access_token"]
    user = get_user_by_email(session=db, email=email)
    assert user is not None
    assert user.role.value == "student"
    assert user.is_active is True
    assert user.auth_source == "google"
    assert user.full_name == "First Login Student"
    assert user.avatar_url == "https://example.com/avatar.png"


def test_google_login_does_not_auto_register_edu_when_signup_disabled(
    client: TestClient, db: Session, monkeypatch
) -> None:
    email = f"{random_lower_string()}@university.edu"
    with (
        patch(
            "app.services.user.auth_service.settings.GOOGLE_CLIENT_ID", "google-client"
        ),
        patch("app.services.user.auth_service.settings.ENABLE_SIGNUP", False),
        # 同上：SMTP 備齊後關閉才歸 ENABLE_SIGNUP 決定
        patch("app.services.user.auth_service.settings.SMTP_HOST", "smtp.example.test"),
        patch(
            "app.services.user.auth_service.settings.EMAILS_FROM_EMAIL",
            "noreply@example.test",
        ),
    ):
        _mock_google_tokeninfo(
            monkeypatch,
            {
                "aud": "google-client",
                "email": email,
                "email_verified": "true",
            },
        )
        r = client.post(
            f"{settings.API_V1_STR}/login/google",
            json={"id_token": "valid-google-token"},
        )

    assert r.status_code == 400
    assert get_user_by_email(session=db, email=email) is None


def test_google_login_keeps_existing_ldap_account_source(
    client: TestClient, db: Session, monkeypatch
) -> None:
    email = f"{random_lower_string()}@campus.edu.tw"
    user = create_user(
        session=db,
        user_create=UserCreate(
            email=email,
            full_name="LDAP Student",
            password=random_lower_string(),
            is_active=True,
        ),
    )
    user.auth_source = "ldap"
    db.add(user)
    db.commit()

    with patch(
        "app.services.user.auth_service.settings.GOOGLE_CLIENT_ID", "google-client"
    ):
        _mock_google_tokeninfo(
            monkeypatch,
            {
                "aud": "google-client",
                "email": email,
                "email_verified": "true",
            },
        )
        r = client.post(
            f"{settings.API_V1_STR}/login/google",
            json={"id_token": "valid-google-token"},
        )

    assert r.status_code == 200
    db.refresh(user)
    assert user.auth_source == "ldap"
