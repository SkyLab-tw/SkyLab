"""app.services.user.totp_service 的挑戰 token 與狀態防呆分支補測（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import security
from app.core.config import settings
from app.core.i18n import t
from app.exceptions import (
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from app.models import PushSubscription, User, UserRole
from app.services.user import totp_service as svc
from app.utils import totp as totp_util


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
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


def _challenge(**claims: Any) -> str:
    claims.setdefault("exp", datetime.now(timezone.utc) + timedelta(minutes=5))
    claims.setdefault("type", "totp")
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=security.ALGORITHM)


@pytest.mark.parametrize(
    "token",
    [
        "garbage",
        _challenge(sub=str(uuid.uuid4()), type="access"),
        _challenge(sub="not-a-uuid"),
    ],
    # token 內含到期時間，不給名稱的話測試名稱每次都不同
    ids=["garbage", "access_token", "sub_not_a_uuid"],
)
def test_complete_login_rejects_bad_challenges(db: Session, token: str) -> None:
    with pytest.raises(AuthenticationError):
        svc.complete_login(session=db, totp_token=token, code="123456")


def test_complete_login_rejects_access_token_for_real_user(db: Session) -> None:
    """type 不是 totp 時，即使使用者真實、啟用中、版本相符且驗證碼正確也拒絕。

    上面的參數化案例 sub 是隨機 uuid，資料庫沒有該使用者，拿掉 type 檢查
    後仍會在查不到使用者時拋出同一個例外；這個案例讓 type 檢查成為
    唯一會擋下的原因。
    """
    secret = "JBSWY3DPEHPK3PXP"
    user = _user(
        db,
        is_active=True,
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value(secret),
        token_version=2,
    )
    with pytest.raises(AuthenticationError):
        svc.complete_login(
            session=db,
            totp_token=_challenge(
                sub=str(user.id), type="access", ver=user.token_version
            ),
            code=totp_util.totp_code(secret),
        )


def test_complete_login_rejects_inactive_user(db: Session) -> None:
    user = _user(db, is_active=False, totp_enabled=True)
    with pytest.raises(BadRequestError):
        svc.complete_login(
            session=db, totp_token=_challenge(sub=str(user.id)), code="123456"
        )


def test_complete_login_rejects_user_without_totp(db: Session) -> None:
    user = _user(db, totp_enabled=False)
    with pytest.raises(AuthenticationError):
        svc.complete_login(
            session=db, totp_token=_challenge(sub=str(user.id)), code="123456"
        )


def test_complete_login_fails_without_stored_secret(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db, totp_enabled=True, totp_secret_encrypted=None)
    failures: list[dict[str, Any]] = []
    monkeypatch.setattr(
        svc.audit_service, "log_action", lambda **kw: failures.append(kw)
    )
    with pytest.raises(BadRequestError):
        svc.complete_login(
            session=db,
            totp_token=_challenge(sub=str(user.id), method="ldap"),
            code="123456",
        )
    assert "ldap login" in failures[0]["details"]


def test_confirm_setup_guards(db: Session) -> None:
    # 已啟用者給真的加密金鑰與正確驗證碼：拿掉 totp_enabled 檢查後，
    # 後面的金鑰檢查與驗證碼檢查都會通過，必須靠狀態檢查擋下。
    secret = "JBSWY3DPEHPK3PXP"
    enabled = _user(
        db,
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value(secret),
    )
    with pytest.raises(BadRequestError) as enabled_error:
        svc.confirm_setup(
            session=db, user=enabled, code=totp_util.totp_code(secret)
        )
    assert enabled_error.value.message == t("auth.totpAlreadyEnabled")
    assert enabled.totp_enabled is True
    not_started = _user(db)
    with pytest.raises(BadRequestError) as not_started_error:
        svc.confirm_setup(session=db, user=not_started, code="123456")
    assert not_started_error.value.message == t("auth.totpSetupNotStarted")


def test_disable_requires_enabled(db: Session) -> None:
    # 未啟用者也給真的加密金鑰與正確驗證碼：拿掉 totp_enabled 檢查後，
    # 驗證碼檢查會通過並把帳號停用，必須靠狀態檢查擋下。
    secret = "JBSWY3DPEHPK3PXP"
    user = _user(
        db,
        totp_enabled=False,
        totp_secret_encrypted=security.encrypt_value(secret),
    )
    with pytest.raises(BadRequestError) as caught:
        svc.disable(session=db, user=user, code=totp_util.totp_code(secret))
    assert caught.value.message == t("auth.totpNotEnabled")
    db.refresh(user)
    assert user.totp_secret_encrypted is not None


def test_admin_reset_unknown_user(db: Session) -> None:
    actor = _user(db, role=UserRole.admin)
    with pytest.raises(NotFoundError):
        svc.admin_reset(session=db, user_id=uuid.uuid4(), actor=actor)


# --- L-1390：begin／confirm 要鎖列重讀，不能用認證階段載入的舊物件 ---------


@pytest.fixture()
def file_db(tmp_path):
    """檔案型 SQLite：兩個 Session 用不同連線，看得到對方的 commit。"""
    engine = create_engine(
        f"sqlite:///{tmp_path}/totp.db",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session, engine


def test_begin_setup_reloads_enabled_state_from_db(file_db) -> None:
    session, engine = file_db
    user = _user(session)
    session.expunge(user)  # 模擬認證階段載入的舊快照（totp_enabled=False）
    with Session(engine) as other:
        other_user = other.get(User, user.id)
        assert other_user is not None
        other_user.totp_enabled = True
        other.add(other_user)
        other.commit()

    with pytest.raises(BadRequestError):
        svc.begin_setup(session=session, user=user)


def test_confirm_setup_reloads_enabled_state_from_db(file_db) -> None:
    session, engine = file_db
    user = _user(session)
    session.expunge(user)
    with Session(engine) as other:
        other_user = other.get(User, user.id)
        assert other_user is not None
        other_user.totp_enabled = True
        other_user.totp_secret_encrypted = security.encrypt_value(
            "JBSWY3DPEHPK3PXP"
        )
        other.add(other_user)
        other.commit()

    # 舊物件沒看到金鑰，舊程式會先報「尚未開始綁定」；重讀後應先報已啟用
    with pytest.raises(BadRequestError) as caught:
        svc.confirm_setup(session=session, user=user, code="123456")
    assert caught.value.message == t("auth.totpAlreadyEnabled")


def test_confirm_setup_enables_in_one_transaction(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db)
    setup = svc.begin_setup(session=db, user=user)
    real_consume = svc._consume_code
    commits: list[bool] = []

    def spy(*, session, user, code, commit=True):
        commits.append(commit)
        return real_consume(session=session, user=user, code=code, commit=commit)

    monkeypatch.setattr(svc, "_consume_code", spy)
    svc.confirm_setup(
        session=db, user=user, code=totp_util.totp_code(setup.secret)
    )

    assert commits == [False]  # 驗證不先 commit，啟用接在同一個交易裡
    assert user.totp_enabled is True
    assert user.totp_last_used_step is not None
    assert security.decrypt_value(user.totp_secret_encrypted) == setup.secret


# --- L-1391：管理員不可重設自己的兩步驟驗證 ---------------------------------


def test_admin_reset_rejects_self(db: Session) -> None:
    actor = _user(
        db,
        role=UserRole.admin,
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value("JBSWY3DPEHPK3PXP"),
        token_version=3,
    )
    with pytest.raises(PermissionDeniedError):
        svc.admin_reset(session=db, user_id=actor.id, actor=actor)
    db.refresh(actor)
    assert actor.totp_enabled is True
    assert actor.totp_secret_encrypted is not None
    assert actor.token_version == 3


def test_admin_reset_other_user_still_works(db: Session) -> None:
    actor = _user(db, role=UserRole.admin)
    target = _user(
        db,
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value("JBSWY3DPEHPK3PXP"),
        token_version=2,
    )
    svc.admin_reset(session=db, user_id=target.id, actor=actor)
    assert target.totp_enabled is False
    assert target.totp_secret_encrypted is None
    assert target.token_version == 3


def test_admin_reset_deletes_push_subscriptions(db: Session) -> None:
    """管理員重設兩步驟驗證會作廢既有登入，推播訂閱也要刪。"""
    actor = _user(db, role=UserRole.admin)
    target = _user(
        db,
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value("JBSWY3DPEHPK3PXP"),
        token_version=2,
    )
    other = _user(db)
    for owner in (target, other):
        db.add(
            PushSubscription(
                user_id=owner.id,
                endpoint=f"https://push.example.com/{uuid.uuid4().hex}",
                p256dh="p256dh",
                auth="auth",
            )
        )
    db.commit()

    svc.admin_reset(session=db, user_id=target.id, actor=actor)

    remaining = db.exec(select(PushSubscription)).all()
    assert [sub.user_id for sub in remaining] == [other.id]
