"""app.services.user.auth_service 的錯誤分支補測（假 Google／Redis、記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.infrastructure.redis as redis_module
from app.core import security
from app.core.config import settings
from app.exceptions import AuthenticationError, BadRequestError
from app.infrastructure.google.tokeninfo import (
    GoogleTokenInfoNetworkError,
    GoogleTokenInfoRejected,
)
from app.models import AuditLog, PushSubscription, User
from app.services.user import auth_service as svc
from app.utils import generate_password_reset_token


@pytest.fixture()
def db() -> Session:
    # StaticPool：refresh 的作廢與稽核寫入在 threadpool 執行緒跑，
    # 記憶體 SQLite 必須共用同一條連線，否則新執行緒看到的是空庫。
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _user(db: Session, **overrides: Any) -> User:
    fields: dict[str, Any] = {
        "email": f"u-{uuid.uuid4().hex[:8]}@example.com",
        "hashed_password": "x",
    }
    fields.update(overrides)
    user = User(**fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ---------------------------------------------------------------------------
# Google 帳號建立與登入
# ---------------------------------------------------------------------------


def test_create_google_user_returns_existing_on_race(db: Session) -> None:
    existing = _user(db, email="race@example.com")
    user = svc._create_google_user(session=db, email="race@example.com", data={})
    assert user.id == existing.id


def test_create_google_user_reraises_when_conflict_is_not_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingSession:
        def add(self, _obj: Any) -> None:
            pass

        def flush(self) -> None:
            raise IntegrityError("INSERT", {}, Exception("other constraint"))

        def rollback(self) -> None:
            pass

    monkeypatch.setattr(svc.user_repo, "get_user_by_email", lambda **_k: None)
    with pytest.raises(IntegrityError):
        svc._create_google_user(
            session=FailingSession(), email="x@example.com", data={}
        )


def test_is_email_verified_rejects_other_types() -> None:
    assert svc._is_email_verified({"email_verified": 1}) is False
    assert svc._is_email_verified({}) is False


def test_complete_google_login_with_totp_issues_challenge(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db, totp_enabled=True)
    monkeypatch.setattr(
        svc.totp_service,
        "issue_challenge",
        lambda u, *, method: ("challenge", u.id, method),
    )
    assert svc._complete_google_login(db, user.email, {}) == (
        "challenge",
        user.id,
        "google",
    )


@pytest.fixture()
def google_failures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reasons: list[str] = []
    monkeypatch.setattr(
        svc,
        "_log_google_login_failure",
        lambda _session, reason, *_a: reasons.append(reason),
    )
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-1")
    return reasons


async def test_google_login_not_configured(
    monkeypatch: pytest.MonkeyPatch, google_failures: list[str]
) -> None:
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    with pytest.raises(BadRequestError):
        await svc.google_login(session=None, id_token="t")
    assert google_failures == ["google login not configured"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (GoogleTokenInfoNetworkError("timeout"), "network error"),
        (GoogleTokenInfoRejected(400), "invalid token"),
    ],
)
async def test_google_login_tokeninfo_failures(
    monkeypatch: pytest.MonkeyPatch,
    google_failures: list[str],
    error: Exception,
    reason: str,
) -> None:
    async def fetch(_token: str) -> dict[str, Any]:
        raise error

    monkeypatch.setattr(svc, "fetch_id_token_info", fetch)
    with pytest.raises(BadRequestError):
        await svc.google_login(session=None, id_token="t")
    assert google_failures == [reason]


async def test_google_login_requires_email(
    monkeypatch: pytest.MonkeyPatch, google_failures: list[str]
) -> None:
    async def fetch(_token: str) -> dict[str, Any]:
        return {"aud": "client-1", "email_verified": "true", "email": ""}

    monkeypatch.setattr(svc, "fetch_id_token_info", fetch)
    with pytest.raises(BadRequestError):
        await svc.google_login(session=None, id_token="t")
    assert google_failures == ["missing email"]


# ---------------------------------------------------------------------------
# refresh token
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_redis() -> None:
        return None

    async def is_jti_revoked(_redis: Any, _jti: str) -> bool:
        return False

    monkeypatch.setattr(redis_module, "get_redis", get_redis)
    monkeypatch.setattr(redis_module, "is_jti_revoked", is_jti_revoked)


def _refresh(**claims: Any) -> str:
    claims.setdefault("type", "refresh")
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=security.ALGORITHM)


async def test_refresh_rejects_garbage_token(db: Session) -> None:
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(session=db, refresh_token="garbage")


class _StubSession:
    """session.get 只回固定的 user（PG 可用字串主鍵查詢，SQLite 不行）。"""

    def __init__(self, user: Any) -> None:
        self.user = user

    def get(self, _model: Any, _key: Any) -> Any:
        return self.user


async def test_refresh_rejects_unknown_user(fake_redis: None) -> None:
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(
            session=_StubSession(None),
            refresh_token=_refresh(sub=str(uuid.uuid4()), jti="j1"),
        )


async def test_refresh_rejects_stale_token_version(fake_redis: None) -> None:
    user = User(email="stale@example.com", hashed_password="x", token_version=3)
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(
            session=_StubSession(user), refresh_token=_refresh(sub=str(user.id), ver=2)
        )


class _DbBackedStubSession:
    """``get`` 用固定 user（字串主鍵在 SQLite 查不到），
    ``execute``／``commit`` 交給真實 session，好驗證作廢真的寫進資料庫。"""

    def __init__(self, db: Session, user: Any) -> None:
        self._db = db
        self._user = user

    def get(self, _model: Any, _key: Any) -> Any:
        return self._user

    def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
        return self._db.execute(stmt, *args, **kwargs)

    def add(self, obj: Any) -> None:
        self._db.add(obj)

    def flush(self) -> None:
        self._db.flush()

    def refresh(self, obj: Any) -> None:
        self._db.refresh(obj)

    def commit(self) -> None:
        self._db.commit()

    def rollback(self) -> None:
        self._db.rollback()

    @property
    def no_autoflush(self):
        return self._db.no_autoflush


async def test_refresh_reuse_invalidates_all_user_tokens(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超過寬限期重用同一張 refresh token 時，不只拒絕這一次：把使用者的
    token_version +1，讓攻擊者手上的新 token 也一起失效（重登也要重新驗證）。"""
    user = _user(db, token_version=0)

    async def fake_mark_refresh_token_used(_redis: Any, _jti: str, _exp: int) -> bool:
        return False

    async def fake_get_redis() -> None:
        return None

    async def fake_is_jti_revoked(_redis: Any, _jti: str) -> bool:
        return False

    monkeypatch.setattr(redis_module, "get_redis", fake_get_redis)
    monkeypatch.setattr(redis_module, "is_jti_revoked", fake_is_jti_revoked)
    monkeypatch.setattr(
        redis_module, "mark_refresh_token_used", fake_mark_refresh_token_used
    )

    session = _DbBackedStubSession(db, user)
    refresh_token = _refresh(
        sub=str(user.id),
        ver=0,
        jti="stale-jti",
        exp=datetime.now(timezone.utc) + timedelta(days=1),
    )
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(session=session, refresh_token=refresh_token)

    db.refresh(user)
    assert user.token_version == 1
    # 攻擊者手上的新 token 也是舊 token_version，之後一律被擋
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(session=session, refresh_token=refresh_token)


async def test_refresh_preserves_family_and_caps_expiry(fake_redis: None) -> None:
    """輪替時沿用同一條登入工作階段的 family 與絕對到期時間，且新 refresh
    token 的效期不得超過絕對到期。"""
    user = User(email="family@example.com", hashed_password="x", token_version=0)
    family_exp = int(datetime.now(timezone.utc).timestamp()) + 3600
    refresh_token = security.create_refresh_token(
        user.id,
        expires_delta=timedelta(days=1),
        token_version=0,
        family_id="fam-1",
        family_exp=family_exp,
    )

    token = await svc.refresh_access_token(
        session=_StubSession(user), refresh_token=refresh_token
    )

    payload = jwt.decode(
        token.refresh_token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
    )
    assert payload["fam"] == "fam-1"
    assert payload["fam_exp"] == family_exp
    assert payload["exp"] <= family_exp
    assert payload["exp"] > int(datetime.now(timezone.utc).timestamp())


async def test_refresh_rejects_expired_family(fake_redis: None) -> None:
    """絕對到期到了的 family 不能再輪替：否則偷到 token 的人靠輪替就能
    把工作階段無限往後延。"""
    user = User(email="expired-fam@example.com", hashed_password="x", token_version=0)
    refresh_token = security.create_refresh_token(
        user.id,
        expires_delta=timedelta(days=1),
        token_version=0,
        family_id="fam-1",
        family_exp=int(datetime.now(timezone.utc).timestamp()) - 60,
    )

    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(
            session=_StubSession(user), refresh_token=refresh_token
        )


async def test_refresh_reuse_writes_audit_log(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重用偵測除了作廢 token_version，也要留下稽核紀錄。"""
    user = _user(db, token_version=0)

    async def fake_mark_refresh_token_used(_redis: Any, _jti: str, _exp: int) -> bool:
        return False

    async def fake_get_redis() -> None:
        return None

    async def fake_is_jti_revoked(_redis: Any, _jti: str) -> bool:
        return False

    monkeypatch.setattr(redis_module, "get_redis", fake_get_redis)
    monkeypatch.setattr(redis_module, "is_jti_revoked", fake_is_jti_revoked)
    monkeypatch.setattr(
        redis_module, "mark_refresh_token_used", fake_mark_refresh_token_used
    )

    session = _DbBackedStubSession(db, user)
    refresh_token = security.create_refresh_token(
        user.id,
        expires_delta=timedelta(days=1),
        token_version=0,
        family_id="fam-audit",
        family_exp=int(datetime.now(timezone.utc).timestamp()) + 86400,
    )
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(session=session, refresh_token=refresh_token)

    logs = db.exec(select(AuditLog).where(AuditLog.user_id == user.id)).all()
    reuse_logs = [log for log in logs if "Refresh token reuse detected" in log.details]
    assert len(reuse_logs) == 1
    assert "family=fam-audit" in reuse_logs[0].details
    assert reuse_logs[0].action == "login_failed"


async def test_refresh_reuse_audit_failure_still_rejects_and_invalidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """稽核寫不進去時仍要回 401 且作廢已生效：稽核 commit 失敗後 session
    停在需要 rollback 的狀態，再存取已過期的 user.id 會拋出
    PendingRollbackError，把這次 401 變成 500。用不建 audit_logs 表的
    SQLite 重現稽核寫入失敗。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(
        engine,
        tables=[
            table
            for table in SQLModel.metadata.sorted_tables
            if table is not AuditLog.__table__
        ],
    )
    with Session(engine) as db:
        user = _user(db, token_version=0)
        user_id = user.id

        async def fake_mark_refresh_token_used(
            _redis: Any, _jti: str, _exp: int
        ) -> bool:
            return False

        async def fake_get_redis() -> None:
            return None

        async def fake_is_jti_revoked(_redis: Any, _jti: str) -> bool:
            return False

        monkeypatch.setattr(redis_module, "get_redis", fake_get_redis)
        monkeypatch.setattr(redis_module, "is_jti_revoked", fake_is_jti_revoked)
        monkeypatch.setattr(
            redis_module, "mark_refresh_token_used", fake_mark_refresh_token_used
        )

        session = _DbBackedStubSession(db, user)
        refresh_token = _refresh(
            sub=str(user_id),
            ver=0,
            jti="audit-failure-jti",
            exp=datetime.now(timezone.utc) + timedelta(days=1),
        )
        with pytest.raises(AuthenticationError):
            await svc.refresh_access_token(session=session, refresh_token=refresh_token)

        stored = db.exec(select(User).where(User.id == user_id)).one()
        assert stored.token_version == 1


def _add_subscription(db: Session, user_id: Any) -> None:
    db.add(
        PushSubscription(
            user_id=user_id,
            endpoint=f"https://push.example.com/{uuid.uuid4().hex}",
            p256dh="p256dh",
            auth="auth",
        )
    )
    db.commit()


async def test_refresh_reuse_deletes_push_subscriptions(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重用偵測作廢全部登入時，推播訂閱也要刪，免得共用電腦還收到通知。"""
    user = _user(db, token_version=0)
    other = _user(db)
    _add_subscription(db, user.id)
    _add_subscription(db, other.id)

    async def fake_mark_refresh_token_used(_redis: Any, _jti: str, _exp: int) -> bool:
        return False

    async def fake_get_redis() -> None:
        return None

    async def fake_is_jti_revoked(_redis: Any, _jti: str) -> bool:
        return False

    monkeypatch.setattr(redis_module, "get_redis", fake_get_redis)
    monkeypatch.setattr(redis_module, "is_jti_revoked", fake_is_jti_revoked)
    monkeypatch.setattr(
        redis_module, "mark_refresh_token_used", fake_mark_refresh_token_used
    )

    session = _DbBackedStubSession(db, user)
    refresh_token = _refresh(
        sub=str(user.id),
        ver=0,
        jti="reuse-jti",
        exp=datetime.now(timezone.utc) + timedelta(days=1),
    )
    with pytest.raises(AuthenticationError):
        await svc.refresh_access_token(session=session, refresh_token=refresh_token)

    assert (
        db.exec(
            select(PushSubscription).where(PushSubscription.user_id == user.id)
        ).all()
        == []
    )
    assert (
        len(
            db.exec(
                select(PushSubscription).where(PushSubscription.user_id == other.id)
            ).all()
        )
        == 1
    )


# ---------------------------------------------------------------------------
# reset password
# ---------------------------------------------------------------------------


def test_reset_password_unknown_or_inactive_user(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    inactive = _user(db, is_active=False)
    decoded: list[Any] = [("missing@example.com", 0), (inactive.email, 0)]
    monkeypatch.setattr(
        svc, "decode_password_reset_token", lambda *, token: decoded.pop(0)
    )
    with pytest.raises(BadRequestError):
        svc.reset_password(session=db, token="t", new_password="Str0ng!Passw0rd")
    with pytest.raises(BadRequestError):
        svc.reset_password(session=db, token="t", new_password="Str0ng!Passw0rd")
    assert decoded == []


def test_reset_password_deletes_push_subscriptions(db: Session) -> None:
    """忘記密碼重設成功會把 token_version +1，推播訂閱也要刪。"""
    user = _user(db, is_active=True, token_version=0)
    _add_subscription(db, user.id)
    token = generate_password_reset_token(email=user.email, token_version=0)

    svc.reset_password(session=db, token=token, new_password="Str0ng!Passw0rd")

    db.refresh(user)
    assert user.token_version == 1
    assert (
        db.exec(
            select(PushSubscription).where(PushSubscription.user_id == user.id)
        ).all()
        == []
    )
