"""app.services.user.user_service 的錯誤與回滾分支補測（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import security
from app.core.config import settings
from app.core.i18n import t
from app.core.security import get_password_hash, verify_password
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.models import (
    PushSubscription,
    Resource,
    TeachingClass,
    TeachingClassStatus,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.schemas import UserCreate, UserRegister, UserUpdate, UserUpdateMe
from app.services.user import user_service as svc

STRONG = "Str0ng!Passw0rd"


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture()
def broken_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**_k: Any) -> None:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(svc.audit_service, "log_action", boom)


@pytest.fixture()
def emails(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setattr(svc, "send_email", lambda **kw: sent.append(kw))
    return sent


@pytest.fixture()
def no_emails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)


def _user(db: Session, **overrides: Any) -> User:
    fields: dict[str, Any] = {
        "email": f"u-{uuid.uuid4().hex[:8]}@example.com",
        "hashed_password": "x",
        "role": UserRole.student,
    }
    fields.update(overrides)
    user = User(**fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _token(**claims: Any) -> str:
    claims.setdefault("exp", datetime.now(timezone.utc) + timedelta(hours=1))
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=security.ALGORITHM)


# ---------------------------------------------------------------------------
# 註冊審核 / 註冊
# ---------------------------------------------------------------------------


def test_review_registration_loses_race(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _user(db, role=UserRole.admin)
    pending = _user(db, registration_status="pending_review", is_active=False)
    monkeypatch.setattr(db, "execute", lambda *_a, **_k: SimpleNamespace(rowcount=0))
    with pytest.raises(BadRequestError):
        svc.review_registration(
            session=db, user_id=pending.id, actor=admin, approve=True
        )


def test_rejected_registration_can_be_reapproved(db: Session) -> None:
    admin = _user(db, role=UserRole.admin)
    rejected = _user(db, registration_status="rejected", is_active=False)
    approved = svc.review_registration(
        session=db, user_id=rejected.id, actor=admin, approve=True
    )
    assert approved.registration_status == "approved"
    assert approved.is_active is True
    with pytest.raises(BadRequestError):
        svc.review_registration(
            session=db, user_id=rejected.id, actor=admin, approve=False
        )


def test_create_user_rolls_back_when_audit_fails(
    db: Session, broken_audit: None
) -> None:
    with pytest.raises(RuntimeError, match="audit write failed"):
        svc.create_user(
            session=db,
            user_in=UserCreate(email="new@example.com", password=STRONG),
            current_user_id=uuid.uuid4(),
        )
    # 稽核失敗時交易必須回滾：例外傳出不代表建立沒有落地
    db.expire_all()
    assert (
        db.exec(select(User).where(User.email == "new@example.com")).first() is None
    )


def test_register_user_requires_email_delivery(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_emails: None
) -> None:
    monkeypatch.setattr(
        svc, "get_policy", lambda _s: SimpleNamespace(signup_enabled=True)
    )
    with pytest.raises(BadRequestError):
        svc.register_user(
            session=db,
            user_in=UserRegister(email="signup@example.com", password=STRONG),
        )


def test_confirm_signup_rejects_wrong_token_type(db: Session) -> None:
    # 其餘欄位都正確、只有 token 類型不對：拿掉類型檢查時這支會真的
    # 把 pending_email 帳號確認掉，而不是被「查無使用者」擋下
    user = _user(db, registration_status="pending_email", is_active=False)
    original_version = user.token_version
    token = _token(
        sub=str(user.id),
        type="email_change",
        email=user.email,
        ver=original_version,
    )
    with pytest.raises(BadRequestError):
        svc.confirm_signup(session=db, token=token, password=STRONG)
    db.expire_all()
    stored = db.get(User, user.id)
    assert stored.registration_status == "pending_email"
    assert stored.is_active is False
    assert stored.hashed_password == "x"
    assert stored.token_version == original_version


def test_confirm_signup_loses_race(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db, registration_status="pending_email", is_active=False)
    monkeypatch.setattr(
        svc, "get_policy", lambda _s: SimpleNamespace(approval_required=False)
    )
    monkeypatch.setattr(db, "execute", lambda *_a, **_k: SimpleNamespace(rowcount=0))
    token = _token(
        sub=str(user.id),
        type="signup_verify",
        email=user.email,
        ver=user.token_version,
    )
    with pytest.raises(BadRequestError):
        svc.confirm_signup(session=db, token=token, password=STRONG)


# ---------------------------------------------------------------------------
# update_user
# ---------------------------------------------------------------------------


def test_update_user_refuses_self_password_change(db: Session) -> None:
    me = _user(db, hashed_password=get_password_hash(STRONG))
    with pytest.raises(PermissionDeniedError):
        svc.update_user(
            session=db,
            user_id=me.id,
            user_in=UserUpdate(password="N3w!Passw0rd"),
            current_user_id=me.id,
        )
    db.refresh(me)
    assert verify_password(STRONG, me.hashed_password)[0] is True


def test_update_user_refuses_self_email_change(db: Session) -> None:
    # 信箱是登入帳號與密碼重設收件地址：管理員改自己的 Email 必須走
    # 帳號設定的驗證流程，不可從使用者管理直接改
    me = _user(db, hashed_password=get_password_hash(STRONG))
    original_email = str(me.email)
    with pytest.raises(PermissionDeniedError):
        svc.update_user(
            session=db,
            user_id=me.id,
            user_in=UserUpdate(email="attacker@example.com"),
            current_user_id=me.id,
        )
    db.refresh(me)
    assert str(me.email) == original_email
    # 送同一個信箱（只有大小寫不同）不是變更，不擋
    updated = svc.update_user(
        session=db,
        user_id=me.id,
        user_in=UserUpdate(email=original_email.upper()),
        current_user_id=me.id,
    )
    assert str(updated.email).lower() == original_email.lower()


def test_update_user_allows_admin_to_change_other_local_email(db: Session) -> None:
    target = _user(db)
    updated = svc.update_user(
        session=db,
        user_id=target.id,
        user_in=UserUpdate(email="other-local-moved@example.com"),
        current_user_id=uuid.uuid4(),
    )
    assert str(updated.email) == "other-local-moved@example.com"


def test_update_user_refuses_password_for_ldap_account(db: Session) -> None:
    target = _user(db, auth_source="ldap")
    with pytest.raises(BadRequestError):
        svc.update_user(
            session=db,
            user_id=target.id,
            user_in=UserUpdate(password=STRONG),
            current_user_id=uuid.uuid4(),
        )


def test_update_user_refuses_email_change_before_approval(db: Session) -> None:
    target = _user(db, registration_status="pending_review", is_active=False)
    with pytest.raises(BadRequestError):
        svc.update_user(
            session=db,
            user_id=target.id,
            user_in=UserUpdate(email="other@example.com"),
            current_user_id=uuid.uuid4(),
        )


def test_update_user_refuses_email_change_for_managed_auth_source(
    db: Session,
) -> None:
    # LDAP／Google 登入以目錄或 Google 給的信箱找帳號，管理員改信箱會讓
    # 對方下次登入查無此帳號（L-663）；local 帳號不受此限。
    for auth_source in ("ldap", "google"):
        target = _user(db, auth_source=auth_source)
        original_email = target.email
        with pytest.raises(BadRequestError):
            svc.update_user(
                session=db,
                user_id=target.id,
                user_in=UserUpdate(email="other@example.com"),
                current_user_id=uuid.uuid4(),
            )
        db.refresh(target)
        assert str(target.email) == str(original_email)

    local = _user(db)
    updated = svc.update_user(
        session=db,
        user_id=local.id,
        user_in=UserUpdate(email="local-moved@example.com"),
        current_user_id=uuid.uuid4(),
    )
    assert str(updated.email) == "local-moved@example.com"


def test_update_user_rolls_back_when_audit_fails(
    db: Session, broken_audit: None
) -> None:
    target = _user(db, full_name="Original Name")
    with pytest.raises(RuntimeError):
        svc.update_user(
            session=db,
            user_id=target.id,
            user_in=UserUpdate(full_name="New Name"),
            current_user_id=uuid.uuid4(),
        )
    # 稽核失敗時交易必須回滾：姓名不能留下未稽核的變更
    db.expire_all()
    assert db.get(User, target.id).full_name == "Original Name"


def test_update_me_rolls_back_when_audit_fails(db: Session, broken_audit: None) -> None:
    me = _user(db, full_name="Original Name")
    with pytest.raises(RuntimeError):
        svc.update_me(session=db, user_in=UserUpdateMe(full_name="Me"), current_user=me)
    # 稽核失敗時交易必須回滾：姓名不能留下未稽核的變更。
    # update_me 在寫稽核之前沒有 flush，姓名只是 session 裡未寫出的修改；
    # 先 commit 再 expire_all 才能抓到拿掉 rollback 的情況：有 rollback 時
    # 沒有東西可提交；沒有 rollback 時殘留的姓名修改會被提交，下面的斷言
    # 就會失敗。
    db.commit()
    db.expire_all()
    assert db.get(User, me.id).full_name == "Original Name"


# ---------------------------------------------------------------------------
# email 變更
# ---------------------------------------------------------------------------


def test_request_email_change_guards(
    db: Session, monkeypatch: pytest.MonkeyPatch, no_emails: None
) -> None:
    me = _user(db, hashed_password=get_password_hash(STRONG))
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email=me.email.upper(),
            current_password=STRONG,
        )
    taken = _user(db)
    with pytest.raises(ConflictError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email=taken.email,
            current_password=STRONG,
        )
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email="fresh@example.com",
            current_password=STRONG,
        )


def test_request_email_change_refuses_managed_auth_source(
    db: Session, emails: list[dict[str, Any]]
) -> None:
    # 寄信功能開啟、密碼也正確，只有 auth_source 會擋下：拿掉這個檢查時
    # 流程會真的寄出驗證信，而不是被後面的檢查誤擋
    for auth_source in ("ldap", "google"):
        managed = _user(
            db, auth_source=auth_source, hashed_password=get_password_hash(STRONG)
        )
        with pytest.raises(BadRequestError) as excinfo:
            svc.request_email_change(
                session=db,
                current_user=managed,
                email="fresh-managed@example.com",
                current_password=STRONG,
            )
        assert excinfo.value.message == t("user.emailManaged")
    assert emails == []


def test_request_email_change_requires_current_password(
    db: Session, emails: list[dict[str, Any]]
) -> None:
    me = _user(db, hashed_password=get_password_hash(STRONG))
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db, current_user=me, email="fresh@example.com"
        )
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email="fresh@example.com",
            current_password="Wrong!Passw0rd",
        )
    assert emails == []


def test_request_email_change_requires_totp_code_when_enabled(
    db: Session, monkeypatch: pytest.MonkeyPatch, emails: list[dict[str, Any]]
) -> None:
    me = _user(
        db,
        hashed_password=get_password_hash(STRONG),
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value("JBSWY3DPEHPK3PXP"),
    )
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email="fresh@example.com",
            current_password=STRONG,
        )
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email="fresh@example.com",
            current_password=STRONG,
            totp_code="000000",
        )
    assert emails == []


def test_request_email_change_with_valid_totp_code_sends_and_consumes_code(
    db: Session, emails: list[dict[str, Any]]
) -> None:
    # 已啟用兩步驟驗證時，正確的驗證碼會放行並寄出兩封信；
    # 同一組碼驗證成功後即被消耗，不可再用來申請第二次變更
    from app.utils import totp as totp_util

    secret = "JBSWY3DPEHPK3PXP"
    me = _user(
        db,
        hashed_password=get_password_hash(STRONG),
        totp_enabled=True,
        totp_secret_encrypted=security.encrypt_value(secret),
    )
    code = totp_util.totp_code(secret)
    svc.request_email_change(
        session=db,
        current_user=me,
        email="fresh-totp@example.com",
        current_password=STRONG,
        totp_code=code,
    )
    assert [mail["email_to"] for mail in emails] == [str(me.email), "fresh-totp@example.com"]
    with pytest.raises(BadRequestError):
        svc.request_email_change(
            session=db,
            current_user=me,
            email="another-totp@example.com",
            current_password=STRONG,
            totp_code=code,
        )
    assert len(emails) == 2


def test_confirm_email_change_guards(db: Session, broken_audit: None) -> None:
    me = _user(db)
    with pytest.raises(BadRequestError):
        svc.confirm_email_change(session=db, current_user=me, token="not-a-jwt")

    taken = _user(db)
    conflict = _token(
        sub=str(me.id),
        type="email_change",
        old_email=me.email,
        new_email=taken.email,
        ver=me.token_version,
    )
    with pytest.raises(ConflictError):
        svc.confirm_email_change(session=db, current_user=me, token=conflict)

    ok = _token(
        sub=str(me.id),
        type="email_change",
        old_email=me.email,
        new_email="moved@example.com",
        ver=me.token_version,
    )
    with pytest.raises(RuntimeError):
        svc.confirm_email_change(session=db, current_user=me, token=ok)


def test_confirm_email_change_concurrent_taken_email_is_409(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """預查與寫入之間別人剛改到同一個信箱：撞唯一索引應回 409 而不是 500。"""
    from sqlalchemy.exc import IntegrityError

    me = _user(db)
    taken = _user(db)
    calls = {"count": 0}
    real_lookup = svc.user_repo.get_user_by_email

    def lookup(session: Session, email: str) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_lookup(session=session, email=email)

    monkeypatch.setattr(svc.user_repo, "get_user_by_email", lookup)

    def boom(_session: Session, _user: User) -> User:
        raise IntegrityError("UPDATE", {}, Exception("duplicate key"))

    monkeypatch.setattr(svc, "_commit_and_refresh", boom)
    token = _token(
        sub=str(me.id),
        type="email_change",
        old_email=me.email,
        new_email=taken.email,
        ver=me.token_version,
    )
    with pytest.raises(ConflictError):
        svc.confirm_email_change(session=db, current_user=me, token=token)
    assert me.email != taken.email


def test_confirm_email_change_other_integrity_error_is_reraised(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """沒有人搶到這個信箱時，別的完整性錯誤不應被誤報成 409。"""
    from sqlalchemy.exc import IntegrityError

    me = _user(db)
    monkeypatch.setattr(
        svc.user_repo, "get_user_by_email", lambda **_kw: None
    )

    def boom(_session: Session, _user: User) -> User:
        raise IntegrityError("UPDATE", {}, Exception("other constraint"))

    monkeypatch.setattr(svc, "_commit_and_refresh", boom)
    token = _token(
        sub=str(me.id),
        type="email_change",
        old_email=me.email,
        new_email="fresh@example.com",
        ver=me.token_version,
    )
    with pytest.raises(IntegrityError):
        svc.confirm_email_change(session=db, current_user=me, token=token)


def test_confirm_email_change_from_link_guards(
    db: Session, emails: list[dict[str, Any]]
) -> None:
    # 其餘欄位都正確、只有 token 類型不對：拿掉類型檢查時不會被
    # 「查無使用者」誤擋，信箱也必須保持不變
    active = _user(db)
    active_email = str(active.email)
    active_version = active.token_version
    wrong_type = _token(
        sub=str(active.id),
        type="signup_verify",
        old_email=active.email,
        new_email="moved-wrong-type@example.com",
        ver=active_version,
    )
    with pytest.raises(BadRequestError):
        svc.confirm_email_change_from_link(session=db, token=wrong_type)
    db.expire_all()
    stored_active = db.get(User, active.id)
    assert str(stored_active.email) == active_email
    assert stored_active.token_version == active_version

    with pytest.raises(BadRequestError):
        svc.confirm_email_change_from_link(session=db, token="garbage")

    # 其餘欄位都正確、只有帳號停用：拿掉 is_active 檢查時這支會真的
    # 把信箱改掉，而不是被欄位不符誤擋
    inactive = _user(db, is_active=False)
    inactive_email = str(inactive.email)
    inactive_version = inactive.token_version
    with pytest.raises(BadRequestError):
        svc.confirm_email_change_from_link(
            session=db,
            token=_token(
                sub=str(inactive.id),
                type="email_change",
                old_email=inactive.email,
                new_email="moved-inactive@example.com",
                ver=inactive_version,
            ),
        )
    db.expire_all()
    stored_inactive = db.get(User, inactive.id)
    assert str(stored_inactive.email) == inactive_email
    assert stored_inactive.token_version == inactive_version
    assert emails == []


# ---------------------------------------------------------------------------
# 刪除
# ---------------------------------------------------------------------------


def test_delete_user_refuses_teacher_with_classes(db: Session) -> None:
    admin = _user(db, role=UserRole.admin)
    teacher = _user(db, role=UserRole.teacher)
    db.add(
        TeachingClass(
            owner_id=teacher.id,
            name="Linux",
            code="cls-1",
            term="115-1",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 12, 31),
            weekday=1,
            start_time=time(13, 0),
            end_time=time(15, 0),
            status=TeachingClassStatus.active,
        )
    )
    db.commit()
    with pytest.raises(ConflictError):
        svc.delete_user(session=db, user_id=teacher.id, current_user=admin)


def test_delete_me_missing_or_already_deleted(db: Session) -> None:
    ghost = User(id=uuid.uuid4(), email="ghost@example.com", hashed_password="x")
    with pytest.raises(NotFoundError):
        svc.delete_me(session=db, current_user=ghost)

    gone = _user(db, is_active=False, deleted_at=datetime.now(timezone.utc))
    assert svc.delete_me(session=db, current_user=gone) is None


def test_delete_me_rolls_back_when_audit_fails(db: Session, broken_audit: None) -> None:
    me = _user(db)
    with pytest.raises(RuntimeError):
        svc.delete_me(session=db, current_user=me)
    db.expire_all()
    assert db.get(User, me.id).deleted_at is None


def _vm_request(
    user_id: uuid.UUID,
    *,
    status: VMRequestStatus = VMRequestStatus.pending,
    provisioning_status: VMProvisioningStatus = VMProvisioningStatus.idle,
    provisioning_started_at: datetime | None = None,
    vmid: int | None = None,
    request_kind: str = "research",
    resource_warning: str | None = None,
) -> VMRequest:
    return VMRequest(
        user_id=user_id,
        reason="delete guard test",
        resource_type="lxc",
        hostname=f"del-{uuid.uuid4().hex[:8]}",
        password="encrypted-placeholder",
        status=status,
        provisioning_status=provisioning_status,
        provisioning_started_at=provisioning_started_at,
        vmid=vmid,
        request_kind=request_kind,
        resource_warning=resource_warning,
        created_at=datetime.now(timezone.utc),
    )


def test_delete_user_cancels_unprovisioned_vm_requests(db: Session) -> None:
    admin = _user(db, role=UserRole.admin)
    owner = _user(db)
    pending = _vm_request(owner.id)
    approved = _vm_request(
        owner.id,
        status=VMRequestStatus.approved,
        provisioning_status=VMProvisioningStatus.pending,
    )
    db.add_all([pending, approved])
    db.commit()

    svc.delete_user(session=db, user_id=owner.id, current_user=admin)

    db.expire_all()
    assert db.get(User, owner.id).deleted_at is not None
    for request in (pending, approved):
        stored = db.get(VMRequest, request.id)
        assert stored.status == VMRequestStatus.cancelled
        assert stored.provisioning_status == VMProvisioningStatus.idle
        assert stored.password is None
        assert stored.password_hash is None


def test_delete_user_refuses_provisioning_in_flight(db: Session) -> None:
    admin = _user(db, role=UserRole.admin)
    owner = _user(db)
    db.add(
        _vm_request(
            owner.id,
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.running,
            provisioning_started_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    with pytest.raises(BadRequestError):
        svc.delete_user(session=db, user_id=owner.id, current_user=admin)
    db.expire_all()
    assert db.get(User, owner.id).deleted_at is None


def test_delete_user_refuses_approved_request_with_vmid(db: Session) -> None:
    admin = _user(db, role=UserRole.admin)
    owner = _user(db)
    db.add(
        _vm_request(owner.id, status=VMRequestStatus.approved, vmid=12345)
    )
    db.commit()

    with pytest.raises(BadRequestError):
        svc.delete_user(session=db, user_id=owner.id, current_user=admin)
    db.expire_all()
    assert db.get(User, owner.id).deleted_at is None


def test_delete_user_allows_consumed_approved_request(db: Session) -> None:
    # 機器已刪除的申請仍是 approved 且保留 vmid，但已結案：
    # 帳號可以刪除，申請單也要原封不動留著當稽核紀錄。
    admin = _user(db, role=UserRole.admin)
    owner = _user(db)
    request = _vm_request(
        owner.id,
        status=VMRequestStatus.approved,
        vmid=123,
        resource_warning=RESOURCE_DELETED_BY_USER_MARKER,
    )
    db.add(request)
    db.commit()

    svc.delete_user(session=db, user_id=owner.id, current_user=admin)

    db.expire_all()
    assert db.get(User, owner.id).deleted_at is not None
    stored = db.get(VMRequest, request.id)
    assert stored.status == VMRequestStatus.approved
    assert stored.vmid == 123
    assert stored.resource_warning == RESOURCE_DELETED_BY_USER_MARKER


def test_delete_user_allows_transferred_resource_request(db: Session) -> None:
    # 機器已轉移給別人：原申請單的 user_id／vmid 不變，但名下
    # 已經沒有這台機器，不該擋刪除，也不改申請單。
    admin = _user(db, role=UserRole.admin)
    owner = _user(db)
    other = _user(db)
    request = _vm_request(owner.id, status=VMRequestStatus.approved, vmid=456)
    db.add(request)
    db.add(
        Resource(
            vmid=456,
            user_id=other.id,
            environment_type="Custom",
            created_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    svc.delete_user(session=db, user_id=owner.id, current_user=admin)

    db.expire_all()
    assert db.get(User, owner.id).deleted_at is not None
    assert db.get(VMRequest, request.id).status == VMRequestStatus.approved


def test_delete_user_refuses_stale_running_request(db: Session) -> None:
    # 建機逾時後直接標 cancelled 會讓 PVE 殘留機器與 IP 無人收；
    # 必須先走取消申請的清理流程，刪除帳號要拒絕。
    admin = _user(db, role=UserRole.admin)
    owner = _user(db)
    request = _vm_request(
        owner.id,
        status=VMRequestStatus.approved,
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    db.add(request)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.delete_user(session=db, user_id=owner.id, current_user=admin)
    db.expire_all()
    assert db.get(User, owner.id).deleted_at is None
    stored = db.get(VMRequest, request.id)
    assert stored.status == VMRequestStatus.approved
    assert stored.provisioning_status == VMProvisioningStatus.running


def test_delete_user_refuses_group_managed_request(db: Session) -> None:
    # 快速練習與課程實驗是整組建立，單獨取消其中一張會讓整組
    # 卡在建立中，刪帳號時要請管理員先結束整組。
    for kind in ("quick_template", "course"):
        admin = _user(db, role=UserRole.admin)
        owner = _user(db)
        db.add(_vm_request(owner.id, request_kind=kind))
        db.commit()

        with pytest.raises(BadRequestError):
            svc.delete_user(session=db, user_id=owner.id, current_user=admin)
        db.expire_all()
        assert db.get(User, owner.id).deleted_at is None


def test_create_user_race_on_unique_email_becomes_conflict(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = _user(db, email="race@example.com")
    # 模擬兩個請求同時通過先查後建：查不到既有帳號，INSERT 才撞唯一索引
    monkeypatch.setattr(
        svc.user_repo, "get_user_by_email", lambda *, session, email: None
    )
    with pytest.raises(ConflictError):
        svc.create_user(
            session=db,
            user_in=UserCreate(email=existing.email, password=STRONG),
            current_user_id=uuid.uuid4(),
        )
    # rollback 後 session 仍可用，既有帳號原封不動
    db.expire_all()
    assert db.get(User, existing.id).email == existing.email


def test_register_user_race_on_unique_email_becomes_conflict(
    db: Session, monkeypatch: pytest.MonkeyPatch, emails: list[dict[str, Any]]
) -> None:
    existing = _user(
        db, email="race-reg@example.com", registration_status="pending_email"
    )
    monkeypatch.setattr(
        svc, "get_policy", lambda _s: SimpleNamespace(signup_enabled=True)
    )
    monkeypatch.setattr(
        svc.user_repo, "get_user_by_email", lambda *, session, email: None
    )
    with pytest.raises(ConflictError):
        svc.register_user(
            session=db,
            user_in=UserRegister(email=existing.email, password=STRONG),
        )
    assert emails == []


def test_register_user_rejects_deleted_pending_email_account(
    db: Session, monkeypatch: pytest.MonkeyPatch, emails: list[dict[str, Any]]
) -> None:
    _user(
        db,
        email="gone@example.com",
        registration_status="pending_email",
        is_active=False,
        deleted_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        svc, "get_policy", lambda _s: SimpleNamespace(signup_enabled=True)
    )
    with pytest.raises(ConflictError):
        svc.register_user(
            session=db,
            user_in=UserRegister(email="gone@example.com", password=STRONG),
        )
    assert emails == []


def test_register_user_commits_account_before_sending_mail(
    db: Session, monkeypatch: pytest.MonkeyPatch, emails: list[dict[str, Any]]
) -> None:
    monkeypatch.setattr(
        svc, "get_policy", lambda _s: SimpleNamespace(signup_enabled=True)
    )

    def failing_send(**_kw: Any) -> None:
        raise ConnectionRefusedError("smtp down")

    monkeypatch.setattr(svc, "send_email", failing_send)
    with pytest.raises(ConnectionRefusedError):
        svc.register_user(
            session=db,
            user_in=UserRegister(email="kept@example.com", password=STRONG),
        )
    # 寄信失敗不該把已提交的 pending_email 帳號一起 rollback 掉
    db.expire_all()
    stored = db.exec(
        select(User).where(User.email == "kept@example.com")
    ).first()
    assert stored is not None
    assert stored.registration_status == "pending_email"


def test_request_email_change_ends_read_transaction_before_sending(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    me = _user(db, hashed_password=get_password_hash(STRONG))
    calls: list[str] = []
    monkeypatch.setattr(
        svc, "end_read_transaction", lambda session: calls.append("end")
    )
    monkeypatch.setattr(
        svc.user_repo, "get_user_by_email", lambda *, session, email: None
    )
    monkeypatch.setattr(
        svc, "send_email", lambda **kw: calls.append("send")
    )
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.com")

    svc.request_email_change(
        session=db,
        current_user=me,
        email="fresh-change@example.com",
        current_password=STRONG,
    )
    # 驗證信寄給新信箱、申請通知寄給舊信箱，讀取交易都要在寄信前結束
    assert calls == ["end", "send", "send"]


def test_register_user_ends_transaction_before_sending_mail(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 用真的 end_read_transaction：寄信當下交易必須已結束，
    # 否則 _commit_and_refresh 的 refresh 又會抱住連線等 SMTP。
    monkeypatch.setattr(
        svc, "get_policy", lambda _s: SimpleNamespace(signup_enabled=True)
    )
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.com")
    states: list[bool] = []
    monkeypatch.setattr(
        svc, "send_email", lambda **_kw: states.append(db.in_transaction())
    )

    svc.register_user(
        session=db,
        user_in=UserRegister(email="no-txn@example.com", password=STRONG),
    )
    assert states == [False]


def test_confirm_email_change_ends_transaction_before_sending_mail(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    me = _user(db)
    states: list[bool] = []
    monkeypatch.setattr(
        svc, "send_email", lambda **_kw: states.append(db.in_transaction())
    )
    token = _token(
        sub=str(me.id),
        type="email_change",
        old_email=me.email,
        new_email="moved-no-txn@example.com",
        ver=me.token_version,
    )

    svc.confirm_email_change(session=db, current_user=me, token=token)
    assert states == [False]
    db.expire_all()
    assert db.get(User, me.id).email == "moved-no-txn@example.com"


def test_create_user_ends_transaction_before_sending_welcome_mail(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.com")
    states: list[bool] = []
    monkeypatch.setattr(
        svc, "send_email", lambda **_kw: states.append(db.in_transaction())
    )

    svc.create_user(
        session=db,
        user_in=UserCreate(email="welcome-no-txn@example.com", password=STRONG),
        current_user_id=uuid.uuid4(),
    )
    assert states == [False]


def test_last_admin_lock_is_taken_before_counting_on_postgresql() -> None:
    from unittest.mock import MagicMock

    session = MagicMock()
    session.get_bind.return_value.dialect.name = "postgresql"
    session.exec.return_value.one.return_value = 0

    admin = User(
        id=uuid.uuid4(),
        email="last-admin@example.com",
        hashed_password="x",
        role=UserRole.admin,
        is_active=True,
    )
    with pytest.raises(BadRequestError):
        svc._ensure_not_removing_last_admin(
            session=session,
            db_user=admin,
            deactivating=True,
            role_changed=False,
        )
    assert session.execute.call_count == 1
    assert "pg_advisory_xact_lock" in str(session.execute.call_args.args[0])
    # advisory lock 必須在計數之前取得
    call_names = [call[0] for call in session.mock_calls]
    assert call_names.index("execute") < call_names.index("exec")


def test_delete_user_refuses_to_delete_last_active_admin(db: Session) -> None:
    sole_admin = _user(db, role=UserRole.admin)
    actor = _user(db, role=UserRole.student)

    with pytest.raises(BadRequestError):
        svc.delete_user(session=db, user_id=sole_admin.id, current_user=actor)
    db.expire_all()
    assert db.get(User, sole_admin.id).deleted_at is None


# ---------------------------------------------------------------------------
# 登入作廢時清推播訂閱
# ---------------------------------------------------------------------------


def _subscription(db: Session, user_id: uuid.UUID) -> PushSubscription:
    subscription = PushSubscription(
        user_id=user_id,
        endpoint=f"https://push.example.com/{uuid.uuid4().hex}",
        p256dh="p256dh",
        auth="auth",
    )
    db.add(subscription)
    db.commit()
    return subscription


def _subscriptions_of(db: Session, user_id: uuid.UUID) -> list[PushSubscription]:
    return db.exec(
        select(PushSubscription).where(PushSubscription.user_id == user_id)
    ).all()


def test_update_password_rejects_ldap_account_without_touching_credentials() -> None:
    """LDAP 帳號的密碼歸目錄管：改密碼要直接拒絕，不動雜湊與 token_version。"""
    user = User(
        email="ldap@example.com",
        hashed_password=get_password_hash("OldPassw0rd!"),
        auth_source="ldap",
        token_version=3,
    )
    with pytest.raises(BadRequestError):
        svc.update_password(
            session=None,  # type: ignore[arg-type]  # 檢查在開頭就擋下，不用到 session
            current_password="OldPassw0rd!",
            new_password=STRONG,
            current_user=user,
        )
    assert verify_password("OldPassw0rd!", user.hashed_password)[0]
    assert user.token_version == 3


def test_update_password_deletes_push_subscriptions(db: Session) -> None:
    """改密碼後舊登入全部失效，訂閱也要刪，免得共用電腦還收到通知。"""
    me = _user(db, hashed_password=get_password_hash("OldPassw0rd!"))
    other = _user(db)
    _subscription(db, me.id)
    _subscription(db, me.id)
    _subscription(db, other.id)

    svc.update_password(
        session=db,
        current_password="OldPassw0rd!",
        new_password=STRONG,
        current_user=me,
    )

    assert _subscriptions_of(db, me.id) == []
    assert len(_subscriptions_of(db, other.id)) == 1


def test_update_user_deactivation_deletes_push_subscriptions(db: Session) -> None:
    """管理員停用帳號（token_version +1）時，訂閱一併刪掉。"""
    target = _user(db, is_active=True)
    _subscription(db, target.id)

    svc.update_user(
        session=db,
        user_id=target.id,
        user_in=UserUpdate(is_active=False),
        current_user_id=uuid.uuid4(),
    )

    assert _subscriptions_of(db, target.id) == []


def test_update_user_profile_only_keeps_push_subscriptions(db: Session) -> None:
    """沒作廢登入的一般修改（token_version 不變）不該刪訂閱。"""
    target = _user(db)
    _subscription(db, target.id)

    svc.update_user(
        session=db,
        user_id=target.id,
        user_in=UserUpdate(full_name="New Name"),
        current_user_id=uuid.uuid4(),
    )

    assert len(_subscriptions_of(db, target.id)) == 1
