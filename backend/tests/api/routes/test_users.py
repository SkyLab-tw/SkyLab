import uuid
from html import unescape
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.config import settings
from app.core.security import get_password_hash, verify_password
from app.models import User
from app.repositories import user as user_repo
from app.schemas import UserCreate
from tests.utils.user import create_random_user, user_authentication_headers
from tests.utils.utils import random_email, random_lower_string, random_password


def _refresh_superuser_token(
    client: TestClient, headers: dict[str, str], password: str
) -> None:
    """Re-login as FIRST_SUPERUSER and mutate `headers` in place.

    Needed after any operation that bumps the superuser's ``token_version``
    (e.g. password change), so module-scoped fixtures keep a valid token.
    """
    r = client.post(
        f"{settings.API_V1_STR}/login/access-token",
        data={"username": settings.FIRST_SUPERUSER, "password": password},
    )
    headers["Authorization"] = f"Bearer {r.json()['access_token']}"


def test_get_users_superuser_me(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    r = client.get(f"{settings.API_V1_STR}/users/me", headers=superuser_token_headers)
    current_user = r.json()
    assert current_user
    assert current_user["is_active"] is True
    assert current_user["is_superuser"]
    assert current_user["email"] == settings.FIRST_SUPERUSER


def test_get_users_normal_user_me(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    r = client.get(f"{settings.API_V1_STR}/users/me", headers=normal_user_token_headers)
    current_user = r.json()
    assert current_user
    assert current_user["is_active"] is True
    assert current_user["is_superuser"] is False
    assert current_user["email"] == settings.EMAIL_TEST_USER


def test_create_user_new_email(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    with (
        patch("app.services.user.user_service.send_email", return_value=None),
        patch("app.core.config.settings.SMTP_HOST", "smtp.example.com"),
        patch("app.core.config.settings.SMTP_USER", "admin@example.com"),
    ):
        username = random_email()
        password = random_password()
        data = {"email": username, "password": password}
        r = client.post(
            f"{settings.API_V1_STR}/users/",
            headers=superuser_token_headers,
            json=data,
        )
        assert 200 <= r.status_code < 300
        created_user = r.json()
        user = user_repo.get_user_by_email(session=db, email=username)
        assert user
        assert user.email == created_user["email"]


def test_get_existing_user_as_superuser(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    db.refresh(user)
    user_id = user.id
    r = client.get(
        f"{settings.API_V1_STR}/users/{user_id}",
        headers=superuser_token_headers,
    )
    assert 200 <= r.status_code < 300
    api_user = r.json()
    existing_user = user_repo.get_user_by_email(session=db, email=username)
    assert existing_user
    assert existing_user.email == api_user["email"]


def test_get_non_existing_user_as_superuser(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    r = client.get(
        f"{settings.API_V1_STR}/users/{uuid.uuid4()}",
        headers=superuser_token_headers,
    )
    assert r.status_code == 404
    assert r.json() == {"detail": "找不到使用者"}


def test_get_existing_user_current_user(client: TestClient, db: Session) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    db.refresh(user)
    user_id = user.id

    login_data = {
        "username": username,
        "password": password,
    }
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    tokens = r.json()
    a_token = tokens["access_token"]
    headers = {"Authorization": f"Bearer {a_token}"}

    r = client.get(
        f"{settings.API_V1_STR}/users/{user_id}",
        headers=headers,
    )
    assert 200 <= r.status_code < 300
    api_user = r.json()
    existing_user = user_repo.get_user_by_email(session=db, email=username)
    assert existing_user
    assert existing_user.email == api_user["email"]


def test_get_existing_user_permissions_error(
    db: Session,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
) -> None:
    user = create_random_user(db)

    r = client.get(
        f"{settings.API_V1_STR}/users/{user.id}",
        headers=normal_user_token_headers,
    )
    assert r.status_code == 403
    assert r.json() == {"detail": "你的權限不足，無法執行這項操作"}


def test_get_non_existing_user_permissions_error(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
) -> None:
    user_id = uuid.uuid4()

    r = client.get(
        f"{settings.API_V1_STR}/users/{user_id}",
        headers=normal_user_token_headers,
    )
    assert r.status_code == 403
    assert r.json() == {"detail": "你的權限不足，無法執行這項操作"}


def test_create_user_existing_username(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    # username = email
    password = random_password()
    user_in = UserCreate(email=username, password=password)
    user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    data = {"email": username, "password": password}
    r = client.post(
        f"{settings.API_V1_STR}/users/",
        headers=superuser_token_headers,
        json=data,
    )
    created_user = r.json()
    assert r.status_code == 409
    assert "_id" not in created_user


def test_create_user_by_normal_user(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    username = random_email()
    password = random_lower_string()
    data = {"email": username, "password": password}
    r = client.post(
        f"{settings.API_V1_STR}/users/",
        headers=normal_user_token_headers,
        json=data,
    )
    assert r.status_code == 403


def test_retrieve_users(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user_repo.create_user(session=db, user_create=user_in)

    username2 = random_email()
    password2 = random_lower_string()
    user_in2 = UserCreate(email=username2, password=password2)
    user_repo.create_user(session=db, user_create=user_in2)
    db.commit()

    r = client.get(f"{settings.API_V1_STR}/users/", headers=superuser_token_headers)
    all_users = r.json()

    assert len(all_users["data"]) > 1
    assert "count" in all_users
    for item in all_users["data"]:
        assert "email" in item


def test_update_user_me(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    full_name = "Updated Name"
    avatar_url = "https://example.com/avatar.png"
    data = {"full_name": full_name, "avatar_url": avatar_url}
    r = client.patch(
        f"{settings.API_V1_STR}/users/me",
        headers=normal_user_token_headers,
        json=data,
    )
    assert r.status_code == 200
    updated_user = r.json()
    assert updated_user["email"] == settings.EMAIL_TEST_USER
    assert updated_user["full_name"] == full_name
    assert updated_user["avatar_url"] == avatar_url

    user_query = select(User).where(User.email == settings.EMAIL_TEST_USER)
    user_db = db.exec(user_query).first()
    assert user_db
    assert user_db.email == settings.EMAIL_TEST_USER
    assert user_db.full_name == full_name
    assert user_db.avatar_url == avatar_url


def test_email_change_requires_new_mailbox_verification(
    client: TestClient, db: Session
) -> None:
    old_email = random_email()
    password = random_password()
    account = user_repo.create_user(
        session=db, user_create=UserCreate(email=old_email, password=password)
    )
    db.commit()
    db.refresh(account)
    headers = user_authentication_headers(
        client=client, email=old_email, password=password
    )
    new_email = random_email()
    direct = client.patch(
        f"{settings.API_V1_STR}/users/me",
        headers=headers,
        json={"email": new_email},
    )
    assert direct.status_code == 400
    assert db.exec(select(User).where(User.email == old_email)).first()

    sent: list[dict[str, str]] = []
    with (
        patch(
            "app.services.user.user_service.send_email",
            side_effect=lambda **kw: sent.append(kw),
        ),
        patch("app.core.config.settings.SMTP_HOST", "smtp.example.com"),
        patch("app.core.config.settings.EMAILS_FROM_EMAIL", "sender@example.com"),
    ):
        request = client.post(
            f"{settings.API_V1_STR}/users/me/email-change",
            headers=headers,
            json={"email": new_email, "current_password": password},
        )
    assert request.status_code == 200
    # 先寄舊信箱的申請通知、再寄新信箱的驗證連結
    assert sent[0]["email_to"] == old_email
    assert sent[1]["email_to"] == new_email
    assert db.exec(select(User).where(User.email == old_email)).first()

    link = unescape(sent[1]["html_content"].split('href="')[1].split('"')[0])
    assert urlparse(link).path == "/verify-email-change"
    # token 放 # 後面不會送到伺服器，查詢字串必須是空的
    assert urlparse(link).query == ""
    token = parse_qs(urlparse(link).fragment)["token"][0]
    confirmed = client.post(
        f"{settings.API_V1_STR}/users/email-change/confirm",
        json={"token": token},
    )
    assert confirmed.status_code == 200
    assert db.exec(select(User).where(User.email == new_email)).first()

    replay = client.post(
        f"{settings.API_V1_STR}/users/email-change/confirm",
        json={"token": token},
    )
    assert replay.status_code == 400


def test_update_password_me(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    new_password = random_password()
    data = {
        "current_password": settings.FIRST_SUPERUSER_PASSWORD,
        "new_password": new_password,
    }
    r = client.patch(
        f"{settings.API_V1_STR}/users/me/password",
        headers=superuser_token_headers,
        json=data,
    )
    assert r.status_code == 200
    updated_user = r.json()
    assert updated_user["message"] == "Password updated successfully"

    user_query = select(User).where(User.email == settings.FIRST_SUPERUSER)
    user_db = db.exec(user_query).first()
    assert user_db
    assert user_db.email == settings.FIRST_SUPERUSER
    verified, _ = verify_password(new_password, user_db.hashed_password)
    assert verified

    # Password change bumps token_version to invalidate old tokens — the
    # module-scoped fixture's token is now stale. Re-login and mutate the
    # fixture dict in place so downstream tests sharing the fixture keep a
    # valid token.
    _refresh_superuser_token(client, superuser_token_headers, new_password)

    # Revert to the old password to keep consistency in test. The .env
    # password need not satisfy the complexity rule, so it cannot be set back
    # through the API — restore the hash directly instead.
    user_db.hashed_password = get_password_hash(settings.FIRST_SUPERUSER_PASSWORD)
    db.add(user_db)
    db.commit()


def test_update_password_me_incorrect_password(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    new_password = random_lower_string()
    data = {"current_password": new_password, "new_password": new_password}
    r = client.patch(
        f"{settings.API_V1_STR}/users/me/password",
        headers=superuser_token_headers,
        json=data,
    )
    assert r.status_code == 400
    updated_user = r.json()
    assert updated_user["detail"] == "密碼錯誤"


def test_email_change_to_existing_email_conflict() -> None:
    """換到已被佔用的信箱要在 email-change 端點回 409（不是 PATCH /users/me
    的「需要驗證」400：那個端點不查重複）。用隔離 SQLite 直接呼叫路由函式，
    重複檢查真的對資料表執行。"""
    from sqlmodel import SQLModel, create_engine

    from app.api.routes import users as users_route
    from app.exceptions import ConflictError
    from app.schemas.user import EmailChangeRequest

    password = "Str0ng!Passw0rd"
    me = User(email=random_email(), hashed_password=get_password_hash(password))
    other = User(email=random_email(), hashed_password="x")
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine, tables=[User.__table__])
    try:
        with Session(engine) as session:
            session.add_all([me, other])
            session.commit()
            with pytest.raises(ConflictError) as exc_info:
                users_route.request_email_change_me(
                    session=session,
                    body=EmailChangeRequest(
                        email=other.email, current_password=password
                    ),
                    current_user=me,
                )
    finally:
        engine.dispose()
    assert exc_info.value.status_code == 409
    assert exc_info.value.message != "user.emailExistsShort"


def test_update_password_me_same_password_error(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    data = {
        "current_password": settings.FIRST_SUPERUSER_PASSWORD,
        "new_password": settings.FIRST_SUPERUSER_PASSWORD,
    }
    r = client.patch(
        f"{settings.API_V1_STR}/users/me/password",
        headers=superuser_token_headers,
        json=data,
    )
    assert r.status_code == 400
    updated_user = r.json()
    assert updated_user["detail"] == "新密碼不可與目前密碼相同"


def test_register_user(client: TestClient, db: Session) -> None:
    username = random_email()
    password = random_password()
    full_name = random_lower_string()
    avatar_url = "https://example.com/register-avatar.png"
    data = {
        "email": username,
        "full_name": full_name,
        "avatar_url": avatar_url,
    }
    sent = []
    with (
        patch("app.services.user.user_service.settings.ENABLE_SIGNUP", True),
        patch("app.services.user.user_service.settings.SMTP_HOST", "smtp.example.test"),
        patch(
            "app.services.user.user_service.settings.EMAILS_FROM_EMAIL",
            "noreply@example.test",
        ),
        patch(
            "app.services.user.user_service.send_email",
            side_effect=lambda **mail: sent.append(mail),
        ),
    ):
        r = client.post(
            f"{settings.API_V1_STR}/users/signup",
            json=data,
        )
    assert r.status_code == 200
    created_user = r.json()
    assert created_user["email"] == username
    # 姓名與頭像等信箱驗證通過才寫進帳號
    assert created_user["full_name"] is None
    assert created_user["avatar_url"] is None

    user_query = select(User).where(User.email == username)
    user_db = db.exec(user_query).first()
    assert user_db
    assert user_db.email == username
    assert user_db.full_name is None
    assert user_db.avatar_url is None
    assert user_db.is_active is False
    assert verify_password(password, user_db.hashed_password)[0] is False
    link = unescape(sent[0]["html_content"].split('href="')[1].split('"')[0])
    token = parse_qs(urlparse(link).fragment)["token"][0]
    confirmed = client.post(
        f"{settings.API_V1_STR}/users/signup/confirm",
        json={"token": token, "password": password},
    )
    assert confirmed.status_code == 200
    db.refresh(user_db)
    assert user_db.is_active is True
    assert verify_password(password, user_db.hashed_password)[0] is True
    assert user_db.full_name == full_name
    assert user_db.avatar_url == avatar_url


def test_register_user_already_exists_error(
    client: TestClient, db: Session
) -> None:
    password = random_password()
    full_name = random_lower_string()
    data = {
        "email": settings.FIRST_SUPERUSER,
        "password": password,
        "full_name": full_name,
    }
    with (
        patch("app.services.user.user_service.settings.ENABLE_SIGNUP", True),
        patch("app.core.config.settings.SMTP_HOST", "smtp.example.test"),
        patch("app.core.config.settings.EMAILS_FROM_EMAIL", "noreply@example.test"),
    ):
        r = client.post(
            f"{settings.API_V1_STR}/users/signup",
            json=data,
        )
    assert r.status_code == 409
    assert r.json()["detail"] == "此電子郵件已經有使用者存在於系統中。"


def test_register_user_disabled(client: TestClient, db: Session) -> None:
    data = {
        "email": random_email(),
        "password": random_lower_string(),
        "full_name": random_lower_string(),
    }
    # 讓 SMTP 就緒（local 環境下 _signup_ready 只看信箱可用），
    # 這樣回 400 的唯一原因就是 ENABLE_SIGNUP=False，而不是環境沒設定。
    with (
        patch("app.services.user.user_service.settings.ENABLE_SIGNUP", False),
        patch("app.services.user.user_service.settings.SMTP_HOST", "smtp.example.test"),
        patch(
            "app.services.user.user_service.settings.EMAILS_FROM_EMAIL",
            "noreply@example.test",
        ),
    ):
        r = client.post(
            f"{settings.API_V1_STR}/users/signup",
            json=data,
        )
    assert r.status_code == 400
    assert r.json()["detail"] == "使用者註冊功能目前已停用"


def test_update_user(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    db.refresh(user)

    data = {"full_name": "Updated_full_name"}
    r = client.patch(
        f"{settings.API_V1_STR}/users/{user.id}",
        headers=superuser_token_headers,
        json=data,
    )
    assert r.status_code == 200
    updated_user = r.json()

    assert updated_user["full_name"] == "Updated_full_name"

    user_query = select(User).where(User.email == username)
    user_db = db.exec(user_query).first()
    db.refresh(user_db)
    assert user_db
    assert user_db.full_name == "Updated_full_name"


def test_update_user_not_exists(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    data = {"full_name": "Updated_full_name"}
    r = client.patch(
        f"{settings.API_V1_STR}/users/{uuid.uuid4()}",
        headers=superuser_token_headers,
        json=data,
    )
    assert r.status_code == 404
    assert r.json()["detail"] == "系統中不存在此 ID 的使用者"


def test_update_user_email_exists(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)

    username2 = random_email()
    password2 = random_lower_string()
    user_in2 = UserCreate(email=username2, password=password2)
    user2 = user_repo.create_user(session=db, user_create=user_in2)
    db.commit()
    db.refresh(user)
    db.refresh(user2)

    data = {"email": user2.email}
    r = client.patch(
        f"{settings.API_V1_STR}/users/{user.id}",
        headers=superuser_token_headers,
        json=data,
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "此電子郵件的使用者已存在"


def test_delete_user_me(client: TestClient, db: Session) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    db.refresh(user)
    user_id = user.id

    login_data = {
        "username": username,
        "password": password,
    }
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    tokens = r.json()
    a_token = tokens["access_token"]
    headers = {"Authorization": f"Bearer {a_token}"}

    r = client.delete(
        f"{settings.API_V1_STR}/users/me",
        headers=headers,
    )
    assert r.status_code == 200
    deleted_user = r.json()
    assert deleted_user["message"] == "User deleted successfully"
    db.expire_all()
    result = db.exec(select(User).where(User.id == user_id)).first()
    assert result is not None
    assert result.deleted_at is not None
    assert result.is_active is False
    assert client.get(f"{settings.API_V1_STR}/users/me", headers=headers).status_code == 401


def test_delete_user_me_as_superuser(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    r = client.delete(
        f"{settings.API_V1_STR}/users/me",
        headers=superuser_token_headers,
    )
    assert r.status_code == 403
    response = r.json()
    assert response["detail"] == "管理員不可刪除自己的帳號"


def test_delete_user_super_user(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    db.refresh(user)
    user_id = user.id
    r = client.delete(
        f"{settings.API_V1_STR}/users/{user_id}",
        headers=superuser_token_headers,
    )
    assert r.status_code == 200
    deleted_user = r.json()
    assert deleted_user["message"] == "User deleted successfully"
    db.expire_all()
    result = db.exec(select(User).where(User.id == user_id)).first()
    assert result is not None
    assert result.deleted_at is not None
    assert result.is_active is False


def test_delete_user_not_found(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    r = client.delete(
        f"{settings.API_V1_STR}/users/{uuid.uuid4()}",
        headers=superuser_token_headers,
    )
    assert r.status_code == 404
    assert r.json()["detail"] == "找不到使用者"


def test_delete_user_current_super_user_error(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    super_user = user_repo.get_user_by_email(session=db, email=settings.FIRST_SUPERUSER)
    assert super_user
    user_id = super_user.id

    r = client.delete(
        f"{settings.API_V1_STR}/users/{user_id}",
        headers=superuser_token_headers,
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "管理員不可刪除自己的帳號"


def test_delete_user_without_privileges(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    db.commit()
    db.refresh(user)

    r = client.delete(
        f"{settings.API_V1_STR}/users/{user.id}",
        headers=normal_user_token_headers,
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "你的權限不足，無法執行這項操作"


def test_onboarding_defaults_and_complete(client: TestClient, db: Session) -> None:
    """新帳號的引導精靈旗標預設 False；呼叫完成端點後為 True，且重複呼叫無副作用。"""
    email = random_email()
    password = random_lower_string()
    user = user_repo.create_user(
        session=db, user_create=UserCreate(email=email, password=password)
    )
    db.commit()
    db.refresh(user)
    headers = user_authentication_headers(client=client, email=email, password=password)

    r = client.get(f"{settings.API_V1_STR}/users/me", headers=headers)
    assert r.status_code == 200
    assert r.json()["onboarding_completed"] is False

    r = client.post(
        f"{settings.API_V1_STR}/users/me/onboarding/complete", headers=headers
    )
    assert r.status_code == 200
    assert r.json()["onboarding_completed"] is True
    assert r.json()["email"] == email

    db.refresh(user)
    assert user.onboarding_completed is True

    r = client.post(
        f"{settings.API_V1_STR}/users/me/onboarding/complete", headers=headers
    )
    assert r.status_code == 200
    assert r.json()["onboarding_completed"] is True

    r = client.get(f"{settings.API_V1_STR}/users/me", headers=headers)
    assert r.json()["onboarding_completed"] is True


def test_onboarding_complete_requires_login(client: TestClient) -> None:
    r = client.post(f"{settings.API_V1_STR}/users/me/onboarding/complete")
    assert r.status_code == 401


_PREFLIGHT_CHECKS = [
    {
        "key": "database",
        "status": "ok",
        "components": [
            {"label": "PostgreSQL", "status": "ok", "latency_ms": 1.0, "detail": None}
        ],
    },
    {
        "key": "pve",
        "status": "fail",
        "components": [
            {
                "label": "Proxmox VE · lab",
                "status": "down",
                "latency_ms": None,
                "detail": "timeout",
            }
        ],
    },
    {"key": "gateway", "status": "skipped", "components": []},
]


def test_login_preflight_requires_login(client: TestClient) -> None:
    r = client.get(f"{settings.API_V1_STR}/users/me/preflight")
    assert r.status_code == 401


def test_login_preflight_hides_details_from_non_admin(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    with patch(
        "app.services.monitoring.preflight_service.run_checks",
        return_value=[dict(c) for c in _PREFLIGHT_CHECKS],
    ) as run_checks:
        r = client.get(
            f"{settings.API_V1_STR}/users/me/preflight?refresh=true",
            headers=normal_user_token_headers,
        )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["detailed"] is False
    assert all(check["components"] is None for check in body["checks"])
    assert "timeout" not in r.text
    # 非管理員不能略過快取
    run_checks.assert_called_once_with(use_cache=True)


def test_login_preflight_admin_gets_details(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with patch(
        "app.services.monitoring.preflight_service.run_checks",
        return_value=[dict(c) for c in _PREFLIGHT_CHECKS],
    ) as run_checks:
        r = client.get(
            f"{settings.API_V1_STR}/users/me/preflight?refresh=true",
            headers=superuser_token_headers,
        )
    assert r.status_code == 200
    body = r.json()
    assert body["detailed"] is True
    pve = next(check for check in body["checks"] if check["key"] == "pve")
    assert pve["components"][0]["detail"] == "timeout"
    run_checks.assert_called_once_with(use_cache=False)


def test_login_preflight_allowed_before_forced_totp_enrollment(
    client: TestClient, db: Session
) -> None:
    """強制兩步驟驗證但尚未綁定的帳號也要能先跑登入檢查（其他端點會 403）。"""
    email = random_email()
    password = random_lower_string()
    user = user_repo.create_user(
        session=db, user_create=UserCreate(email=email, password=password)
    )
    user.totp_required = True
    db.add(user)
    db.commit()
    headers = user_authentication_headers(client=client, email=email, password=password)

    with patch(
        "app.services.monitoring.preflight_service.run_checks",
        return_value=[dict(c) for c in _PREFLIGHT_CHECKS],
    ):
        r = client.get(f"{settings.API_V1_STR}/users/me/preflight", headers=headers)
    assert r.status_code == 200


# --- 註冊政策稽核與更換信箱限流（直接呼叫路由／相依，不需資料庫） ---------------


def test_write_registration_policy_writes_audit_with_old_and_new_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route
    from app.models import AuditAction
    from app.schemas.registration import RegistrationPolicyUpdate
    from app.services.user import audit_service, registration_policy_service

    before = SimpleNamespace(
        signup_enabled=True,
        approval_required=True,
        google_signup_enabled=True,
        student_email_domain="school.edu.tw",
    )
    after = SimpleNamespace(
        signup_enabled=False,
        approval_required=False,
        google_signup_enabled=True,
        student_email_domain="school.edu.tw",
    )
    monkeypatch.setattr(
        registration_policy_service, "get_stored_policy", lambda _session: before
    )
    monkeypatch.setattr(
        registration_policy_service,
        "update_policy",
        lambda _session, **_kw: after,
    )
    # 路由回傳的是 get_policy 的生效值，測試替換成與存檔值相同的 after。
    monkeypatch.setattr(
        registration_policy_service, "get_policy", lambda _session: after
    )
    audited: list[dict[str, Any]] = []
    monkeypatch.setattr(
        audit_service,
        "log_action",
        lambda **kw: audited.append(kw),
    )
    actor = SimpleNamespace(id=uuid.uuid4())

    result = users_route.write_registration_policy(
        session=object(),
        body=RegistrationPolicyUpdate(
            signup_enabled=False,
            approval_required=False,
            google_signup_enabled=True,
            student_email_domain="school.edu.tw",
        ),
        current_user=actor,
    )

    assert result is after
    assert len(audited) == 1
    assert audited[0]["user_id"] == actor.id
    assert audited[0]["action"] == AuditAction.config_update
    assert "signup_enabled: True -> False" in audited[0]["details"]
    assert "approval_required: True -> False" in audited[0]["details"]
    assert "google_signup_enabled" not in audited[0]["details"]
    assert "student_email_domain" not in audited[0]["details"]


def test_write_registration_policy_audit_uses_stored_value_not_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前提不成立時 get_policy 會把存檔的開啟遮罩成關閉，稽核舊值仍要用存檔值。"""
    from app.api.routes import users as users_route
    from app.schemas.registration import RegistrationPolicyUpdate
    from app.services.user import audit_service, registration_policy_service

    stored_before = SimpleNamespace(
        signup_enabled=True,
        approval_required=False,
        google_signup_enabled=True,
        student_email_domain=None,
    )
    masked_before = SimpleNamespace(
        signup_enabled=False,
        approval_required=False,
        google_signup_enabled=True,
        student_email_domain=None,
    )
    after = SimpleNamespace(
        signup_enabled=False,
        approval_required=False,
        google_signup_enabled=True,
        student_email_domain=None,
    )
    monkeypatch.setattr(
        registration_policy_service,
        "get_stored_policy",
        lambda _session: stored_before,
    )
    monkeypatch.setattr(
        registration_policy_service, "get_policy", lambda _session: masked_before
    )
    monkeypatch.setattr(
        registration_policy_service,
        "update_policy",
        lambda _session, **_kw: after,
    )
    audited: list[dict[str, Any]] = []
    monkeypatch.setattr(
        audit_service,
        "log_action",
        lambda **kw: audited.append(kw),
    )

    users_route.write_registration_policy(
        session=object(),
        body=RegistrationPolicyUpdate(
            signup_enabled=False,
            approval_required=False,
            google_signup_enabled=True,
            student_email_domain=None,
        ),
        current_user=SimpleNamespace(id=uuid.uuid4()),
    )

    assert len(audited) == 1
    assert "signup_enabled: True -> False" in audited[0]["details"]


def test_write_registration_policy_returns_effective_value_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存檔值是開啟但前提不成立時，回應要和 GET 一樣是遮罩後的關閉，稽核不記變動。"""
    from app.api.routes import users as users_route
    from app.schemas.registration import RegistrationPolicyUpdate
    from app.services.user import audit_service, registration_policy_service

    stored = SimpleNamespace(
        signup_enabled=True,
        approval_required=False,
        google_signup_enabled=True,
        student_email_domain="school.edu.tw",
    )
    effective = SimpleNamespace(
        signup_enabled=False,
        approval_required=False,
        google_signup_enabled=True,
        student_email_domain="school.edu.tw",
    )
    monkeypatch.setattr(
        registration_policy_service, "get_stored_policy", lambda _session: stored
    )
    monkeypatch.setattr(
        registration_policy_service, "get_policy", lambda _session: effective
    )
    monkeypatch.setattr(
        registration_policy_service,
        "update_policy",
        lambda _session, **_kw: stored,
    )
    audited: list[dict[str, Any]] = []
    monkeypatch.setattr(
        audit_service,
        "log_action",
        lambda **kw: audited.append(kw),
    )

    result = users_route.write_registration_policy(
        session=object(),
        body=RegistrationPolicyUpdate(
            signup_enabled=False,
            approval_required=False,
            google_signup_enabled=True,
            student_email_domain="school.edu.tw",
        ),
        current_user=SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.signup_enabled is False
    assert len(audited) == 1
    assert "signup_enabled" not in audited[0]["details"]


async def test_email_change_rate_limit_is_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.deps import rate_limit as rate_limit_deps
    from app.api.routes import users as users_route

    calls: list[tuple[str, int, int]] = []
    counts: dict[str, int] = {}

    async def check(_redis: Any, *, key: str, limit: int, window_seconds: int, scope: str = ""):
        calls.append((key, limit, window_seconds))
        current = counts.get(key, 0)
        if current >= limit:
            return False, {"current": current, "window_seconds": window_seconds}
        counts[key] = current + 1
        return True, {"current": current + 1, "window_seconds": window_seconds}

    async def get_redis() -> object:
        return object()

    monkeypatch.setattr(rate_limit_deps, "get_redis", get_redis)
    monkeypatch.setattr(rate_limit_deps, "check_rate_limit_by_key", check)

    dep = users_route._EMAIL_CHANGE_RATE_LIMIT.dependency
    first = SimpleNamespace(id=uuid.uuid4())
    second = SimpleNamespace(id=uuid.uuid4())

    for _ in range(5):
        await dep(current_user=first)
    with pytest.raises(HTTPException) as caught:
        await dep(current_user=first)
    assert caught.value.status_code == 429
    # 另一位使用者不受同一出口的前一位影響
    await dep(current_user=second)

    assert {key for key, _limit, _window in calls} == {
        f"user:email-change:{first.id}",
        f"user:email-change:{second.id}",
    }
    # 比照改密碼：依帳號每 15 分鐘 5 次
    assert {(limit, window) for _key, limit, window in calls} == {(5, 900)}
