"""SECRET_KEY must be a fixed value, and init_db must not restore the .env superuser after setup."""

from __future__ import annotations

import uuid
import warnings

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlmodel import Session, select

from app.core import db as core_db
from app.core.config import Settings, settings
from app.models import SystemSetup, User
from app.repositories.system_setup import SYSTEM_SETUP_ID

_REQUIRED = {
    "PROJECT_NAME": "SkyLab",
    "POSTGRES_SERVER": "db",
    "POSTGRES_USER": "postgres",
    "POSTGRES_PASSWORD": "a-real-db-password",
    "FIRST_SUPERUSER": "admin@example.com",
    "FIRST_SUPERUSER_PASSWORD": "a-real-admin-password",
    # 非註冊設定測試不應被公開註冊的 Turnstile 前置條件干擾。
    "ENABLE_SIGNUP": False,
}


@pytest.fixture
def no_secret_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)


def test_missing_secret_key_rejected_outside_local(no_secret_key_env: None) -> None:
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None, ENVIRONMENT="production", **_REQUIRED)  # type: ignore[call-arg]


def test_empty_secret_key_rejected_outside_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # env_ignore_empty turns `SECRET_KEY=` into "unset".
    monkeypatch.setenv("SECRET_KEY", "")
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None, ENVIRONMENT="staging", **_REQUIRED)  # type: ignore[call-arg]


def test_fixed_secret_key_accepted_outside_local(no_secret_key_env: None) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        s = Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="production",
            SECRET_KEY="z" * 43,
            **_REQUIRED,
        )
    assert s.SECRET_KEY == "z" * 43


def test_short_secret_key_only_warns(no_secret_key_env: None) -> None:
    with pytest.warns(UserWarning, match="shorter than 32"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="production",
            SECRET_KEY="short-but-stable",
            **_REQUIRED,
        )


def test_missing_secret_key_only_warns_in_local(no_secret_key_env: None) -> None:
    with pytest.warns(UserWarning, match="SECRET_KEY is not set"):
        Settings(_env_file=None, ENVIRONMENT="local", **_REQUIRED)  # type: ignore[call-arg]


def test_public_signup_requires_complete_turnstile_outside_local() -> None:
    with pytest.raises(ValidationError, match="TURNSTILE_SITE_KEY"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="production",
            SECRET_KEY="z" * 43,
            **{**_REQUIRED, "ENABLE_SIGNUP": True},
        )

    configured = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENVIRONMENT="production",
        SECRET_KEY="z" * 43,
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
        SMTP_HOST="smtp.example.com",
        EMAILS_FROM_EMAIL="noreply@ntub.edu.tw",
        **{**_REQUIRED, "ENABLE_SIGNUP": True},
    )
    assert configured.turnstile_enabled is True


def test_local_signup_can_run_without_turnstile() -> None:
    configured = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENVIRONMENT="local",
        SECRET_KEY="z" * 43,
        **{**_REQUIRED, "ENABLE_SIGNUP": True},
    )
    assert configured.turnstile_enabled is False


def _make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        **_REQUIRED,
        "ENVIRONMENT": "local",
        "SECRET_KEY": "z" * 43,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_missing_environment_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 缺漏 ENVIRONMENT 時不可默默當成 local：local 會放寬預設密鑰檢查、
    # 讓 Redis 連不上時照常啟動，並開放 /docs。
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(ValidationError, match="ENVIRONMENT"):
        Settings(_env_file=None, **{**_REQUIRED, "SECRET_KEY": "z" * 43})  # type: ignore[arg-type]


def test_empty_environment_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # env_ignore_empty 會把空字串當成沒設，必填後應直接失敗而不是退回 local。
    monkeypatch.setenv("ENVIRONMENT", "")
    with pytest.raises(ValidationError, match="ENVIRONMENT"):
        Settings(_env_file=None, **{**_REQUIRED, "SECRET_KEY": "z" * 43})  # type: ignore[arg-type]


def test_smtp_tls_and_ssl_together_is_rejected() -> None:
    # 兩者同開時只走 STARTTLS、465 埠的寄信會全部失敗，啟動時就擋下。
    with pytest.raises(ValidationError, match="SMTP_TLS and SMTP_SSL"):
        _make_settings(SMTP_TLS=True, SMTP_SSL=True)


@pytest.mark.parametrize(
    ("tls", "ssl"),
    [(True, False), (False, True), (False, False)],
)
def test_smtp_tls_or_ssl_alone_is_accepted(tls: bool, ssl: bool) -> None:
    s = _make_settings(SMTP_TLS=tls, SMTP_SSL=ssl)
    assert (s.SMTP_TLS, s.SMTP_SSL) == (tls, ssl)


def test_smtp_ca_cert_file_defaults_to_system_store() -> None:
    assert _make_settings().SMTP_CA_CERT_FILE is None
    s = _make_settings(SMTP_CA_CERT_FILE="/app/certs/smtp-ca.pem")
    assert s.SMTP_CA_CERT_FILE == "/app/certs/smtp-ca.pem"


def test_desktop_download_url_local_sentinel_serves_local_file() -> None:
    # env_ignore_empty 讓 DESKTOP_CLIENT_DOWNLOAD_URL= 無效，改用 "local" 錨點。
    assert (
        _make_settings(DESKTOP_CLIENT_DOWNLOAD_URL="local").DESKTOP_CLIENT_DOWNLOAD_URL
        == ""
    )
    assert (
        _make_settings(
            DESKTOP_CLIENT_DOWNLOAD_URL=" LOCAL "
        ).DESKTOP_CLIENT_DOWNLOAD_URL
        == ""
    )
    assert (
        _make_settings(
            DESKTOP_CLIENT_MAC_DOWNLOAD_URL="local"
        ).DESKTOP_CLIENT_MAC_DOWNLOAD_URL
        == ""
    )


def test_desktop_download_url_from_env_local_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESKTOP_CLIENT_DOWNLOAD_URL", "local")
    monkeypatch.setenv("DESKTOP_CLIENT_MAC_DOWNLOAD_URL", "local")
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENVIRONMENT="local",
        SECRET_KEY="z" * 43,
        **_REQUIRED,
    )
    assert s.DESKTOP_CLIENT_DOWNLOAD_URL == ""
    assert s.DESKTOP_CLIENT_MAC_DOWNLOAD_URL == ""


def test_desktop_download_url_regular_value_preserved() -> None:
    s = _make_settings(
        DESKTOP_CLIENT_DOWNLOAD_URL="https://downloads.example.org/client.exe"
    )
    assert s.DESKTOP_CLIENT_DOWNLOAD_URL == "https://downloads.example.org/client.exe"


@pytest.mark.parametrize(
    "password",
    [
        "ab/cd#1",
        "a%41b",
        "p@ss:word x",
        "a/b?c#d%e@f:g h",
        "a-real-db-password",
    ],
)
def test_database_uri_round_trips_special_characters(password: str) -> None:
    s = _make_settings(
        POSTGRES_SERVER="db",
        POSTGRES_PORT=5432,
        POSTGRES_USER="postgres",
        POSTGRES_PASSWORD=password,
        POSTGRES_DB="app",
    )
    parsed = make_url(str(s.SQLALCHEMY_DATABASE_URI))
    assert parsed.password == password
    assert parsed.username == "postgres"
    assert parsed.host == "db"
    assert parsed.port == 5432
    assert parsed.database == "app"


def _set_setup_completed(db: Session, completed: bool | None) -> None:
    state = db.get(SystemSetup, SYSTEM_SETUP_ID)
    if completed is None:
        if state is not None:
            db.delete(state)
    else:
        if state is None:
            state = SystemSetup(id=SYSTEM_SETUP_ID)
        state.completed = completed
        db.add(state)
    db.commit()


@pytest.mark.parametrize(
    ("completed", "expect_created"),
    [(True, False), (False, True), (None, True)],
)
def test_init_db_respects_finished_setup(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    completed: bool | None,
    expect_created: bool,
) -> None:
    email = f"setup-first-{uuid.uuid4().hex[:8]}@example.com"
    monkeypatch.setattr(settings, "FIRST_SUPERUSER", email)
    original = db.get(SystemSetup, SYSTEM_SETUP_ID)
    snapshot = None if original is None else original.model_dump()
    try:
        _set_setup_completed(db, completed)

        core_db.init_db(db)

        user = db.exec(select(User).where(User.email == email)).first()
        assert (user is not None) is expect_created
    finally:
        db.expire_all()
        user = db.exec(select(User).where(User.email == email)).first()
        if user is not None:
            db.delete(user)
            db.commit()
        state = db.get(SystemSetup, SYSTEM_SETUP_ID)
        if snapshot is None:
            if state is not None:
                db.delete(state)
        else:
            if state is None:
                state = SystemSetup(**snapshot)
            else:
                for key, value in snapshot.items():
                    setattr(state, key, value)
            db.add(state)
        db.commit()


def test_ensure_first_superuser_ignores_finished_setup(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test fixtures rely on this to seed the superuser even on a DB whose
    # setup wizard is already marked completed.
    email = f"setup-ensure-{uuid.uuid4().hex[:8]}@example.com"
    monkeypatch.setattr(settings, "FIRST_SUPERUSER", email)
    original = db.get(SystemSetup, SYSTEM_SETUP_ID)
    snapshot = None if original is None else original.model_dump()
    try:
        _set_setup_completed(db, True)

        core_db.ensure_first_superuser(db)

        user = db.exec(select(User).where(User.email == email)).first()
        assert user is not None
        assert user.is_superuser
    finally:
        db.expire_all()
        user = db.exec(select(User).where(User.email == email)).first()
        if user is not None:
            db.delete(user)
            db.commit()
        state = db.get(SystemSetup, SYSTEM_SETUP_ID)
        if snapshot is None:
            if state is not None:
                db.delete(state)
        else:
            if state is None:
                state = SystemSetup(**snapshot)
            else:
                for key, value in snapshot.items():
                    setattr(state, key, value)
            db.add(state)
        db.commit()
