import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

import jwt
from jwt.exceptions import InvalidTokenError
from sqlmodel import Session, col, func, select, update

from app.core import security
from app.core.authorizers import can_manage_users, require_user_manage
from app.core.config import settings
from app.core.i18n import t
from app.core.security import get_password_hash, verify_password
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.models import (
    AIAPICredential,
    TeachingClass,
    User,
    UserRole,
    get_datetime_utc,
)
from app.repositories import resource as resource_repo
from app.repositories import user as user_repo
from app.schemas import (
    UserCreate,
    UserRegister,
    UsersPublic,
    UserUpdate,
    UserUpdateMe,
)
from app.services.user import audit_service
from app.services.user.password_policy import ensure_password_complexity
from app.services.user.registration_policy_service import get_policy
from app.utils import generate_new_account_email, send_email

logger = logging.getLogger(__name__)

_EMAIL_CHANGE_HOURS = 1
_SIGNUP_VERIFICATION_HOURS = 24
# 註冊表單填的個人資料：放在驗證連結裡，信箱驗證通過才寫進帳號
_SIGNUP_PROFILE_CLAIMS = ("full_name", "avatar_url")


def list_users(*, session: Session, skip: int = 0, limit: int = 100) -> UsersPublic:
    count = session.exec(
        select(func.count()).select_from(User).where(col(User.deleted_at).is_(None))
    ).one()
    users = session.exec(
        select(User)
        .where(col(User.deleted_at).is_(None))
        .order_by(User.created_at.desc())
        .offset(skip)
        .limit(limit)
    ).all()
    return UsersPublic(data=users, count=count)


def list_pending_registrations(*, session: Session) -> UsersPublic:
    users = session.exec(
        select(User)
        .where(
            User.registration_status == "pending_review", col(User.deleted_at).is_(None)
        )
        .order_by(User.created_at.asc())
    ).all()
    return UsersPublic(data=users, count=len(users))


def review_registration(
    *, session: Session, user_id: uuid.UUID, actor: User, approve: bool
) -> User:
    user = session.get(User, user_id)
    if (
        user is None
        or user.deleted_at is not None
        or user.registration_status != "pending_review"
    ):
        raise BadRequestError(t("user.registrationNotPending"))
    result = session.execute(
        update(User)
        .where(
            User.id == user_id,
            User.registration_status == "pending_review",
            col(User.deleted_at).is_(None),
        )
        .values(
            registration_status="approved" if approve else "rejected",
            is_active=approve,
            token_version=User.token_version + 1,
        )
    )
    if result.rowcount != 1:
        session.rollback()
        raise BadRequestError(t("user.registrationNotPending"))
    audit_service.log_action(
        session=session,
        user_id=actor.id,
        action="user_update",
        details=f"{'Approved' if approve else 'Rejected'} registration: {user.email}",
        commit=False,
    )
    session.commit()
    session.refresh(user)
    return user


def _commit_and_refresh(session: Session, user: User) -> User:
    session.commit()
    session.refresh(user)
    return user


def _prepare_user_delete(
    *, session: Session, user: User, actor_id: uuid.UUID
) -> None:
    # 資源回收桶裡的機器也算：它們還在 PVE 上、仍歸這個帳號所有
    if resource_repo.get_resources_by_user(
        session=session, user_id=user.id, include_trashed=True
    ):
        raise BadRequestError(t("user.deleteHasResources"))
    teaching_class = session.exec(
        select(TeachingClass).where(TeachingClass.owner_id == user.id).limit(1)
    ).first()
    if teaching_class is not None:
        raise ConflictError(t("user.deleteTeacherHasClasses"))

    # 還在準備中的班級名單一併拿掉，否則老師送出時會替這個帳號建機器。在函式裡
    # 匯入：班級服務牽動建機與 PVE 一整串模組，使用者服務不必在載入時就帶進來。
    from app.services.teaching import class_roster_service

    class_roster_service.remove_from_planning_rosters(session, user.id)

    # 保留 user／credential 主鍵與所有紀錄，供已接受的 AI 呼叫收尾入帳。
    # 回收桶欄位只代表「30 天內還能還原」；期滿或永久刪除時清掉，資料列照舊留著。
    deleted_at = get_datetime_utc()
    user.deleted_at = deleted_at
    user.trashed_at = deleted_at
    user.trashed_by_id = actor_id
    user.trash_was_active = user.is_active
    user.is_active = False
    user.token_version += 1
    session.add(user)
    session.exec(
        update(AIAPICredential)
        .where(col(AIAPICredential.user_id) == user.id)
        .where(col(AIAPICredential.revoked_at).is_(None))
        .values(revoked_at=deleted_at)
    )


def create_user(
    *, session: Session, user_in: UserCreate, current_user_id: uuid.UUID
) -> User:
    ensure_password_complexity(user_in.password)
    existing = user_repo.get_user_by_email(session=session, email=user_in.email)
    if existing:
        raise ConflictError(t("user.emailExists"))

    user = user_repo.create_user(session=session, user_create=user_in)

    try:
        audit_service.log_action(
            session=session,
            user_id=current_user_id,
            action="user_create",
            details=f"Created user: {user_in.email}, role: {user.role.value}",
            commit=False,
        )
        user = _commit_and_refresh(session, user)
    except Exception:
        session.rollback()
        raise

    if settings.emails_enabled and user_in.email:
        email_data = generate_new_account_email(
            email_to=user_in.email, username=user_in.email, password=user_in.password
        )
        # 帳號已經 commit，歡迎信寄不出去不能把整個請求變成 500：管理員會以為沒建成功、
        # 再按一次變 409。只記 ERROR，帳號照樣回傳。
        try:
            send_email(
                email_to=user_in.email,
                subject=email_data.subject,
                html_content=email_data.html_content,
            )
        except Exception:
            logger.exception(
                "New-account email to %s failed; user %s was created anyway",
                user_in.email,
                user.id,
            )
    return user


def register_user(*, session: Session, user_in: UserRegister) -> User:
    if not get_policy(session).signup_enabled:
        raise BadRequestError(t("user.registrationDisabled"))
    existing = user_repo.get_user_by_email(session=session, email=user_in.email)
    if existing and (
        existing.registration_status != "pending_email"
        or existing.auth_source != "local"
    ):
        raise ConflictError(t("user.emailExists"))
    if not settings.emails_enabled:
        raise BadRequestError(t("user.emailVerificationUnavailable"))
    # 註冊不用登入，填的姓名與頭像在信箱驗證前不能寫進帳號：否則猜得到學號信箱的人
    # 就能讓老師的班級名單顯示他填的名字。改放進只有收信人拿得到的驗證連結，
    # confirm_signup 驗證通過才寫入。
    if existing:
        user = existing
        user.token_version += 1
        session.add(user)
    else:
        user_create = UserCreate(
            email=user_in.email, password=secrets.token_urlsafe(32), is_active=False
        )
        user = user_repo.create_user(session=session, user_create=user_create)
        user.registration_status = "pending_email"
        session.add(user)
    token = jwt.encode(
        {
            "sub": str(user.id),
            "type": "signup_verify",
            "email": str(user.email),
            "ver": user.token_version,
            "exp": datetime.now(timezone.utc)
            + timedelta(hours=_SIGNUP_VERIFICATION_HOURS),
            # 沒填也放 None：有這兩個 claim 才代表是驗證前不寫資料的新版連結
            **{
                field: getattr(user_in, field) or None
                for field in _SIGNUP_PROFILE_CLAIMS
            },
        },
        settings.SECRET_KEY,
        algorithm=security.ALGORITHM,
    )
    link = f"{settings.FRONTEND_HOST.rstrip('/')}/verify-signup#token={quote(token)}"
    try:
        send_email(
            email_to=str(user.email),
            subject=t("user.signupMailSubject", project_name=settings.PROJECT_NAME),
            html_content=(
                f"<p>{escape(t('user.signupMailBody'))}</p>"
                f'<p><a href="{escape(link, quote=True)}">{escape(t("user.signupMailLink"))}</a></p>'
                f"<p>{escape(t('user.signupMailExpiry'))}</p>"
            ),
        )
        return _commit_and_refresh(session, user)
    except Exception:
        session.rollback()
        raise


def confirm_signup(*, session: Session, token: str, password: str) -> str:
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])
        if claims.get("type") != "signup_verify":
            raise ValueError("wrong token type")
        user_id = uuid.UUID(claims["sub"])
    except (InvalidTokenError, KeyError, TypeError, ValueError) as exc:
        raise BadRequestError(t("user.emailVerificationInvalid")) from exc
    user = session.get(User, user_id)
    if (
        user is None
        or user.deleted_at is not None
        or user.registration_status != "pending_email"
        or user.auth_source != "local"
        or str(user.email) != claims.get("email")
        or user.token_version != claims.get("ver")
    ):
        raise BadRequestError(t("user.emailVerificationInvalid"))
    ensure_password_complexity(password)
    approval_required = get_policy(session).approval_required
    # 註冊時填的姓名與頭像到這裡才寫入；修正前寄出的連結沒有這些 claim，欄位不動。
    # 每次註冊都會讓舊連結作廢，所以生效的是收得到信的人最後一次填的。
    profile = {
        field: claims[field] for field in _SIGNUP_PROFILE_CLAIMS if field in claims
    }
    result = session.execute(
        update(User)
        .where(
            User.id == user.id,
            col(User.deleted_at).is_(None),
            User.email == user.email,
            User.auth_source == "local",
            User.is_active.is_(False),
            User.registration_status == "pending_email",
            User.token_version == claims["ver"],
        )
        .values(
            hashed_password=get_password_hash(password),
            is_active=not approval_required,
            registration_status=("pending_review" if approval_required else "approved"),
            token_version=user.token_version + 1,
            **profile,
        )
    )
    if result.rowcount != 1:
        session.rollback()
        raise BadRequestError(t("user.emailVerificationInvalid"))
    session.commit()
    return "pending_review" if approval_required else "approved"


def get_user_by_id(*, session: Session, user_id: uuid.UUID, current_user: User) -> User:
    user = session.get(User, user_id)
    if user == current_user:
        return user
    require_user_manage(current_user)
    if not user or user.deleted_at is not None:
        raise NotFoundError(t("user.notFound"))
    return user


def _ensure_not_removing_last_admin(
    *, session: Session, db_user: User, deactivating: bool, role_changed: bool
) -> None:
    """拒絕拿掉「最後一位啟用中的管理員」的管理權限，避免平台失去管理者。"""
    if not (db_user.role == UserRole.admin and db_user.is_active):
        return
    if not (deactivating or role_changed):
        return
    other_active_admins = session.exec(
        select(func.count())
        .select_from(User)
        .where(
            User.role == UserRole.admin,
            User.is_active == True,  # noqa: E712
            User.id != db_user.id,
        )
    ).one()
    if not other_active_admins:
        raise BadRequestError(t("user.lastAdminLocked"))


def update_user(
    *,
    session: Session,
    user_id: uuid.UUID,
    user_in: UserUpdate,
    current_user_id: uuid.UUID,
) -> User:
    db_user = session.get(
        User, user_id, populate_existing=True, with_for_update={"key_share": True}
    )
    if not db_user or db_user.deleted_at is not None:
        raise NotFoundError(t("user.idNotFound"))
    if user_in.is_active is True and db_user.registration_status != "approved":
        raise BadRequestError(t("user.registrationApprovalRequired"))
    # LDAP 帳號的密碼歸目錄管：設本地密碼登不進去，只會造成困惑（稽核 #9）
    if user_in.password and db_user.auth_source == "ldap":
        raise BadRequestError(t("user.ldapPasswordLocked"))
    if user_in.password:
        ensure_password_complexity(user_in.password)
    role_changed = user_in.role is not None and user_in.role != db_user.role
    # 管理員不可變更自己的角色或停用自己（與 delete_user 的 selfDeleteForbidden 對稱），
    # 否則一個按鍵就能把自己鎖在管理介面外。
    if db_user.id == current_user_id and (user_in.is_active is False or role_changed):
        raise PermissionDeniedError(t("user.selfEditLocked"))
    _ensure_not_removing_last_admin(
        session=session,
        db_user=db_user,
        deactivating=user_in.is_active is False,
        role_changed=role_changed,
    )
    if user_in.email:
        if db_user.registration_status != "approved" and user_in.email != db_user.email:
            raise BadRequestError(t("user.registrationApprovalRequired"))
        existing = user_repo.get_user_by_email(session=session, email=user_in.email)
        if existing and existing.id != user_id:
            raise ConflictError(t("user.emailExistsShort"))

    previous_ai_rpm_override = db_user.ai_rpm_override
    previous_ai_max_in_progress_override = db_user.ai_max_in_progress_override
    db_user = user_repo.update_user(session=session, db_user=db_user, user_in=user_in)

    # 稽核紀錄絕不可寫入明文密碼；只記錄「密碼已變更」
    changed_fields = user_in.model_dump(exclude_unset=True)
    if "password" in changed_fields:
        changed_fields["password"] = "<changed>"
    if "ai_rpm_override" in changed_fields:
        changed_fields["ai_rpm_override"] = (
            f"{previous_ai_rpm_override}->{changed_fields['ai_rpm_override']}"
        )
    if "ai_max_in_progress_override" in changed_fields:
        changed_fields["ai_max_in_progress_override"] = (
            f"{previous_ai_max_in_progress_override}"
            f"->{changed_fields['ai_max_in_progress_override']}"
        )
    changes = ", ".join(f"{k}={v}" for k, v in changed_fields.items())
    try:
        audit_service.log_action(
            session=session,
            user_id=current_user_id,
            action="user_update",
            details=f"Updated user {db_user.email}: {changes}",
            commit=False,
        )
        db_user = _commit_and_refresh(session, db_user)
    except Exception:
        session.rollback()
        raise
    return db_user


def delete_user(*, session: Session, user_id: uuid.UUID, current_user: User) -> None:
    # NO KEY UPDATE 與更新／核發金鑰互斥，但不擋住晚到 usage 的外鍵檢查。
    user = session.get(
        User, user_id, populate_existing=True, with_for_update={"key_share": True}
    )
    if not user:
        raise NotFoundError(t("user.notFound"))
    if user.id == current_user.id:
        raise PermissionDeniedError(t("user.selfDeleteForbidden"))

    if user.deleted_at is not None:
        return

    try:
        _prepare_user_delete(session=session, user=user, actor_id=current_user.id)
        audit_service.log_action(
            session=session,
            user_id=current_user.id,
            action="user_delete",
            details=(
                "Deleted user (records retained, restorable from the recycle "
                f"bin): {user.email}"
            ),
            commit=False,
        )
        session.commit()
    except Exception:
        session.rollback()
        raise


def restore_deleted_user(*, session: Session, user: User) -> None:
    """從資源回收桶還原帳號（不 commit）。

    還原的是帳號本身：刪除前啟用中的帳號恢復啟用，可以再登入。刪除時作廢的
    AI API 金鑰、被拿掉的準備中班級名單不會回來，要重新申請／加入。
    """
    user.deleted_at = None
    user.trashed_at = None
    user.trashed_by_id = None
    # 刪除前就被停用（停權、註冊未核准）的帳號，還原後仍然是停用的
    user.is_active = bool(user.trash_was_active)
    user.trash_was_active = None
    session.add(user)


def forget_deleted_user(*, session: Session, user: User) -> None:
    """帳號離開資源回收桶、不能再還原（不 commit）。

    資料列與 ``deleted_at`` 留著：稽核紀錄與 AI 用量還要對得到人。
    """
    user.trashed_at = None
    user.trashed_by_id = None
    user.trash_was_active = None
    session.add(user)


def update_me(*, session: Session, user_in: UserUpdateMe, current_user: User) -> User:
    if "email" in user_in.model_fields_set and user_in.email != current_user.email:
        raise BadRequestError(t("user.emailChangeRequiresVerification"))

    user_data = user_in.model_dump(exclude_unset=True, exclude={"email"})
    current_user.sqlmodel_update(user_data)
    session.add(current_user)

    changes = ", ".join(f"{k}={v}" for k, v in user_data.items())
    try:
        audit_service.log_action(
            session=session,
            user_id=current_user.id,
            action="user_update",
            details=f"Updated own profile: {changes}",
            commit=False,
        )
        current_user = _commit_and_refresh(session, current_user)
    except Exception:
        session.rollback()
        raise
    return current_user


def request_email_change(*, session: Session, current_user: User, email: str) -> None:
    if current_user.auth_source != "local":
        raise BadRequestError(t("user.emailManaged"))
    if email.lower() == current_user.email.lower():
        raise BadRequestError(t("user.emailUnchanged"))
    if user_repo.get_user_by_email(session=session, email=email):
        raise ConflictError(t("user.emailExistsShort"))
    if not settings.emails_enabled:
        raise BadRequestError(t("user.emailVerificationUnavailable"))

    token = jwt.encode(
        {
            "sub": str(current_user.id),
            "type": "email_change",
            "old_email": current_user.email,
            "new_email": email,
            "ver": current_user.token_version,
            "exp": datetime.now(timezone.utc) + timedelta(hours=_EMAIL_CHANGE_HOURS),
            "jti": uuid.uuid4().hex,
        },
        settings.SECRET_KEY,
        algorithm=security.ALGORITHM,
    )
    link = (
        f"{settings.FRONTEND_HOST.rstrip('/')}/verify-email-change?token={quote(token)}"
    )
    safe_link = escape(link, quote=True)
    send_email(
        email_to=email,
        subject=t("user.emailChangeMailSubject", project_name=settings.PROJECT_NAME),
        html_content=(
            f"<p>{escape(t('user.emailChangeMailBody', project_name=settings.PROJECT_NAME))}</p>"
            f'<p><a href="{safe_link}">{escape(t("user.emailChangeMailLink"))}</a></p>'
            f"<p>{escape(t('user.emailChangeMailExpiry'))}</p>"
        ),
    )


def confirm_email_change(*, session: Session, current_user: User, token: str) -> User:
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])
    except InvalidTokenError as exc:
        raise BadRequestError(t("user.emailVerificationInvalid")) from exc
    new_email = claims.get("new_email")
    if (
        claims.get("type") != "email_change"
        or claims.get("sub") != str(current_user.id)
        or claims.get("old_email") != current_user.email
        or claims.get("ver") != current_user.token_version
        or not isinstance(new_email, str)
        or current_user.auth_source != "local"
    ):
        raise BadRequestError(t("user.emailVerificationInvalid"))
    if user_repo.get_user_by_email(session=session, email=new_email):
        raise ConflictError(t("user.emailExistsShort"))
    current_user.email = new_email
    session.add(current_user)
    try:
        audit_service.log_action(
            session=session,
            user_id=current_user.id,
            action="user_update",
            details=f"Changed own email to {new_email}",
            commit=False,
        )
        return _commit_and_refresh(session, current_user)
    except Exception:
        session.rollback()
        raise


def confirm_email_change_from_link(*, session: Session, token: str) -> None:
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])
        if claims.get("type") != "email_change":
            raise ValueError("wrong token type")
        user_id = uuid.UUID(claims["sub"])
    except (InvalidTokenError, KeyError, TypeError, ValueError) as exc:
        raise BadRequestError(t("user.emailVerificationInvalid")) from exc
    current_user = session.get(User, user_id)
    if current_user is None or not current_user.is_active:
        raise BadRequestError(t("user.emailVerificationInvalid"))
    confirm_email_change(session=session, current_user=current_user, token=token)


def mark_user_guide_seen(
    *, session: Session, current_user: User, guide_id: str
) -> User:
    # Lock and refresh so simultaneous tabs cannot overwrite each other's guides.
    user = session.exec(
        select(User)
        .where(User.id == current_user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    if guide_id not in user.seen_user_guides:
        user.seen_user_guides = [*user.seen_user_guides, guide_id]
        session.add(user)
        return _commit_and_refresh(session, user)
    return user


def complete_onboarding(*, session: Session, current_user: User) -> User:
    """標記首次登入引導精靈已完成（略過也算完成）；重複呼叫無副作用。"""
    if current_user.onboarding_completed:
        return current_user
    current_user.onboarding_completed = True
    session.add(current_user)
    return _commit_and_refresh(session, current_user)


def update_password(
    *, session: Session, current_password: str, new_password: str, current_user: User
) -> None:
    verified, _ = verify_password(current_password, current_user.hashed_password)
    if not verified:
        raise BadRequestError(t("user.incorrectPassword"))
    if current_password == new_password:
        raise BadRequestError(t("user.samePassword"))
    ensure_password_complexity(new_password)
    current_user.hashed_password = get_password_hash(new_password)
    current_user.token_version += 1  # Invalidate all existing tokens
    session.add(current_user)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action="password_change",
        details=f"User {current_user.email} changed their password",
        commit=False,
    )
    session.commit()


def delete_me(*, session: Session, current_user: User) -> None:
    if can_manage_users(current_user):
        raise PermissionDeniedError(t("user.selfDeleteForbidden"))

    user = session.get(
        User,
        current_user.id,
        populate_existing=True,
        with_for_update={"key_share": True},
    )
    if user is None:
        raise NotFoundError(t("user.notFound"))
    if user.deleted_at is not None:
        return

    try:
        _prepare_user_delete(session=session, user=user, actor_id=user.id)
        audit_service.log_action(
            session=session,
            user_id=user.id,
            action="user_delete",
            details=(
                "Deleted own account (records retained, restorable from the "
                f"recycle bin): {user.email}"
            ),
            commit=False,
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
