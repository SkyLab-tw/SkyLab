import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

import jwt
from jwt.exceptions import InvalidTokenError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, func, select, update

from app.core import security
from app.core.authorizers import can_manage_users, require_user_manage
from app.core.config import settings
from app.core.db import end_read_transaction
from app.core.i18n import t
from app.core.security import get_password_hash, verify_password
from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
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
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    get_datetime_utc,
)
from app.repositories import push as push_repo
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
from app.services.user.registration_policy_service import (
    get_policy,
    get_stored_policy,
)
from app.utils import generate_new_account_email, send_email

logger = logging.getLogger(__name__)

_EMAIL_CHANGE_HOURS = 1
_SIGNUP_VERIFICATION_HOURS = 24
# 已看過的導覽清單上限：避免任意 guide_id 把帳號列撐大（每個請求都會讀整份 JSON）
MAX_SEEN_USER_GUIDES = 200
# 註冊表單填的個人資料：放在驗證連結裡，信箱驗證通過才寫進帳號
_SIGNUP_PROFILE_CLAIMS = ("full_name", "avatar_url")
# 「最後一位啟用中管理員」檢查的 advisory lock key：兩個請求同時改不同
# 管理員列時，列鎖彼此不等待，計數前先搶這把交易層級的鎖才互斥。
_LAST_ADMIN_LOCK_KEY = 0x5C1A_B0C0_0002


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
    # 被拒的帳號誤按一次就不能復原是管理員的災難：允許把 rejected
    # 帳號重新核准（拒絕已拒絕的帳號沒有意義，仍回錯誤）
    allowed = ("pending_review", "rejected") if approve else ("pending_review",)
    if (
        user is None
        or user.deleted_at is not None
        or user.registration_status not in allowed
    ):
        raise BadRequestError(t("user.registrationNotPending"))
    result = session.execute(
        update(User)
        .where(
            User.id == user_id,
            User.registration_status.in_(allowed),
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
    # token_version 已 +1（上面的 update），舊登入一併作廢，訂閱也刪掉。
    push_repo.delete_subscriptions_for_user(session=session, user_id=user_id)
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


def _lock_last_admin_check(session: Session) -> None:
    """計數啟用中管理員之前搶一把交易層級的 advisory lock。

    兩位管理員同時改對方的請求只鎖各自那一列，彼此不會等待；先搶這把
    全站共用的鎖，計數才看得到對方還沒提交的變更。非 PostgreSQL（測試用
    SQLite）沒有 advisory lock，直接略過。
    """
    get_bind = getattr(session, "get_bind", None)
    if not callable(get_bind):
        return
    dialect = getattr(get_bind(), "dialect", None)
    if dialect is None or getattr(dialect, "name", None) != "postgresql":
        return
    session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": _LAST_ADMIN_LOCK_KEY},
    )


def _other_active_admin_count(session: Session, *, exclude_user_id: uuid.UUID) -> int:
    return session.exec(
        select(func.count())
        .select_from(User)
        .where(
            User.role == UserRole.admin,
            User.is_active == True,  # noqa: E712
            User.id != exclude_user_id,
        )
    ).one()


def _cancel_unprovisioned_vm_requests(
    *, session: Session, user: User, actor_id: uuid.UUID
) -> None:
    """刪除帳號時取消名下還沒建機的 VM 申請，免得排程之後替已刪除的帳號建機。

    已結案（機器刪除或轉範本的標記）或機器已轉移給別人的申請不擋刪除，
    也不改成 cancelled，保留稽核紀錄。正在建機的申請拒絕刪除：未逾時時
    clone 還在跑，逾時時則可能在 PVE 上留下殘留機器與 IP，必須先走取消
    申請的清理流程。快速練習與課程實驗是整組建立的，單獨取消其中一張
    會讓整組卡在建立中，拒絕刪除並請管理員先結束整組。

    查詢加列鎖並重讀最新狀態，避免讀到 pending 後排程剛好認領並開始
    clone，又被這裡蓋回 cancelled／idle。未逾時的判斷與
    ``vm_request_service.cancel`` 共用同一套 stale 門檻。
    """
    from app.services.scheduling import policy as scheduling_policy

    requests = session.exec(
        select(VMRequest)
        .where(
            VMRequest.user_id == user.id,
            VMRequest.status.in_(
                [VMRequestStatus.pending, VMRequestStatus.approved]
            ),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if not requests:
        return
    now = datetime.now(timezone.utc)
    to_cancel: list[VMRequest] = []
    for request in requests:
        # 機器已刪除或轉成範本：申請單仍是 approved、vmid 也刻意保留，
        # 但已結案，不擋刪除也不改狀態。
        if request.resource_warning in RESOURCE_DELETED_MARKERS:
            continue
        if request.vmid is not None:
            resource = resource_repo.get_resource_with_trashed(
                session=session, vmid=request.vmid
            )
            if resource is not None and resource.user_id != user.id:
                # 機器已轉移給別人，原申請單的 user_id／vmid 不變；
                # 名下已經沒有這台機器，不擋刪除也不改申請單。
                continue
            # 查不到 Resource 列（或仍歸這個使用者），代表機器還存在
            # 或狀態未定，取消申請單只會留下孤兒機器。
            raise BadRequestError(t("user.deleteHasResources"))
        if request.request_kind in {"quick_template", "course"}:
            raise BadRequestError(t("user.deleteGroupManagedRequest"))
        if request.provisioning_status == VMProvisioningStatus.running:
            if not scheduling_policy.is_provisioning_stale(
                request.provisioning_started_at, now=now
            ):
                raise BadRequestError(t("user.deleteProvisioningInProgress"))
            # 已逾時：worker 可能在 clone 完成、vmid 寫回之前就中斷，
            # 直接標 cancelled 會讓殘留機器與 IP 沒有流程收。
            raise BadRequestError(t("user.deleteProvisioningCleanupRequired"))
        to_cancel.append(request)
    for request in to_cancel:
        request.status = VMRequestStatus.cancelled
        request.provisioning_status = VMProvisioningStatus.idle
        request.provisioning_error = None
        request.assigned_node = None
        request.desired_node = None
        request.actual_node = None
        request.placement_strategy_used = None
        request.password = None
        request.password_hash = None
        request.reviewer_id = actor_id
        request.review_comment = "Cancelled because the account was deleted"
        request.reviewed_at = get_datetime_utc()
        session.add(request)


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

    if user.role == UserRole.admin and user.is_active:
        # 刪除管理員和降級／停用一樣不能拿掉最後一位啟用中的管理員；兩位
        # 管理員同時互刪時，計數前先搶同一把 advisory lock 才互斥。
        _lock_last_admin_check(session)
        if _other_active_admin_count(session, exclude_user_id=user.id) == 0:
            raise BadRequestError(t("user.lastAdminLocked"))

    # 名下還沒建機的 VM 申請一併取消，否則排程／核准之後會替已刪除的帳號建機。
    _cancel_unprovisioned_vm_requests(session=session, user=user, actor_id=actor_id)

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
    # 帳號已停用且 token_version +1，推播訂閱一併刪掉，免得舊瀏覽器
    # 繼續收到這個帳號的通知。
    push_repo.delete_subscriptions_for_user(session=session, user_id=user.id)


def create_user(
    *, session: Session, user_in: UserCreate, current_user_id: uuid.UUID
) -> User:
    ensure_password_complexity(user_in.password)
    existing = user_repo.get_user_by_email(session=session, email=user_in.email)
    if existing:
        raise ConflictError(t("user.emailExists"))

    try:
        user = user_repo.create_user(session=session, user_create=user_in)
    except IntegrityError as exc:
        # 兩個請求同時建立同一個信箱時，先查後建擋不住：後到的在 flush
        # 撞上唯一索引，轉成 409 而不是未處理的 500。
        session.rollback()
        raise ConflictError(t("user.emailExists")) from exc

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
        # _commit_and_refresh 的 refresh 又開了一段交易：寄信前先結束，
        # SMTP 慢時不佔著 PgBouncer 的連線。
        end_read_transaction(session)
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
        if get_stored_policy(session).signup_enabled:
            # 存檔是開啟、執行期卻被遮罩成關閉：不是管理員關掉的，是寄信
            # 或 Turnstile 前提之後不成立。記 ERROR 指出缺哪個前提，否則
            # 註冊設定只看到開關變成關閉、找不到原因。
            missing = []
            if not settings.emails_enabled:
                missing.append("email delivery")
            if settings.ENVIRONMENT != "local" and not settings.turnstile_enabled:
                missing.append("Turnstile")
            logger.error(
                "Registration rejected although signup is enabled in the stored "
                "policy: prerequisite(s) not met: %s",
                ", ".join(missing) if missing else "unknown prerequisite",
            )
        raise BadRequestError(t("user.registrationDisabled"))
    existing = user_repo.get_user_by_email(session=session, email=user_in.email)
    if existing and (
        existing.deleted_at is not None
        or existing.registration_status != "pending_email"
        or existing.auth_source != "local"
    ):
        # 已刪除的帳號不能再註冊：confirm_signup 對 deleted_at 不為空一律拒絕，
        # 走重寄路徑只會寄出永遠無效的驗證信。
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
        # 舊驗證連結作廢時也刪推播訂閱，免得先前歸到這個帳號的訂閱繼續推播。
        push_repo.delete_subscriptions_for_user(session=session, user_id=user.id)
    else:
        user_create = UserCreate(
            email=user_in.email, password=secrets.token_urlsafe(32), is_active=False
        )
        try:
            user = user_repo.create_user(session=session, user_create=user_create)
        except IntegrityError as exc:
            # 同一信箱的兩個註冊同時通過上面的檢查時，後到的在 flush
            # 撞上唯一索引：轉成 409 而不是未處理的 500。
            session.rollback()
            raise ConflictError(t("user.emailExists")) from exc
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
    # 先把帳號提交，寄信時交易已結束、不再佔住 PgBouncer 的連線。帳號本來
    # 就是 pending_email，寄信失敗時錯誤照樣往上拋，使用者重新註冊即可補寄。
    # _commit_and_refresh 的 refresh 會自動開一段新交易，所以 commit 之後
    # 還要再呼叫一次 end_read_transaction，寄信期間才真的沒有交易。
    user = _commit_and_refresh(session, user)
    end_read_transaction(session)
    send_email(
        email_to=str(user.email),
        subject=t("user.signupMailSubject", project_name=settings.PROJECT_NAME),
        html_content=(
            f"<p>{escape(t('user.signupMailBody'))}</p>"
            f'<p><a href="{escape(link, quote=True)}">{escape(t("user.signupMailLink"))}</a></p>'
            f"<p>{escape(t('user.signupMailExpiry'))}</p>"
        ),
    )
    return user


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
    # token_version 已 +1，舊的驗證連結一併作廢；訂閱一併清掉，免得
    # 註冊完成前以別的帳號留下的訂閱歸到這個帳號名下繼續推播。
    push_repo.delete_subscriptions_for_user(session=session, user_id=user.id)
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
    # 計數前先搶全站共用的 advisory lock：兩個請求改不同管理員列時列鎖
    # 彼此不等待，沒這把鎖雙方都會看到對方仍是啟用中的管理員而通過。
    _lock_last_admin_check(session)
    if _other_active_admin_count(session, exclude_user_id=db_user.id) == 0:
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
    # 不可透過管理端點變更自己的密碼：拿到管理員登入狀態的人（例如沒登出的
    # 教室電腦）不該繞過原密碼檢查把自己鎖在帳號外；請走 PATCH /users/me/password
    if db_user.id == current_user_id and user_in.password:
        raise PermissionDeniedError(t("user.selfPasswordChangeForbidden"))
    # 不可透過管理端點變更自己的 Email：信箱是登入帳號與密碼重設收件地址，
    # 拿到管理員登入狀態的人不該繞過目前密碼檢查把帳號搬到自己的信箱；請走帳號設定的驗證流程
    if (
        db_user.id == current_user_id
        and user_in.email
        and user_in.email.lower() != str(db_user.email).lower()
    ):
        raise PermissionDeniedError(t("user.selfEmailChangeForbidden"))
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
        # LDAP／Google 登入都以目錄或 Google 給的信箱找帳號：管理員改掉平台上的
        # 信箱，對方下次登入就查無此帳號（與自助改信箱 request_email_change 的
        # 限制一致）。只有 local 帳號的信箱可由管理員變更。
        if db_user.auth_source != "local" and user_in.email.lower() != str(
            db_user.email
        ).lower():
            raise BadRequestError(t("user.emailManaged"))
        if db_user.registration_status != "approved" and user_in.email != db_user.email:
            raise BadRequestError(t("user.registrationApprovalRequired"))
        existing = user_repo.get_user_by_email(session=session, email=user_in.email)
        if existing and existing.id != user_id:
            raise ConflictError(t("user.emailExistsShort"))

    previous_ai_rpm_override = db_user.ai_rpm_override
    previous_ai_max_in_progress_override = db_user.ai_max_in_progress_override
    # 改密碼、停用或降級管理員時 repo 會把 token_version +1 並刪推播訂閱。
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


def forget_deleted_user(
    *, session: Session, user: User, actor_id: uuid.UUID | None = None
) -> None:
    """帳號離開資源回收桶、不能再還原（不 commit）。

    資料列與 ``deleted_at`` 留著：稽核紀錄與 AI 用量還要對得到人。帳號不能
    再還原時，名下還在待審的 AI API 申請一併駁回，免得永遠留在審核清單；
    只是移進回收桶時不做這件事，申請要等還原機會結束才結案。
    """
    user.trashed_at = None
    user.trashed_by_id = None
    user.trash_was_active = None
    session.add(user)
    # 在函式裡匯入：AI API 服務牽動額度與金鑰一整串模組，使用者服務不必在
    # 載入時就帶進來（與 _prepare_user_delete 匯入班級服務的做法一致）。
    from app.services.llm_gateway import ai_gateway_service

    ai_gateway_service.reject_pending_requests_for_permanently_deleted_account(
        session=session, user_id=user.id, actor_id=actor_id
    )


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


def request_email_change(
    *,
    session: Session,
    current_user: User,
    email: str,
    current_password: str | None = None,
    totp_code: str | None = None,
) -> None:
    if current_user.auth_source != "local":
        raise BadRequestError(t("user.emailManaged"))
    # 換信箱等於換登入帳號與密碼重設收件地址：必須先驗目前密碼，
    # 已啟用兩步驟驗證的帳號還要驗驗證碼，否則拿到登入狀態的人
    # （例如沒登出的教室電腦）就能把帳號搬到自己的信箱再重設密碼
    if not current_password or not verify_password(
        current_password, current_user.hashed_password
    )[0]:
        raise BadRequestError(t("user.incorrectPassword"))
    if current_user.totp_enabled:
        from app.services.user import totp_service

        if not totp_code or not totp_service.verify_and_consume_code(
            session=session, user=current_user, code=totp_code
        ):
            raise BadRequestError(t("auth.totpCodeInvalid"))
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
        f"{settings.FRONTEND_HOST.rstrip('/')}/verify-email-change#token={quote(token)}"
    )
    safe_link = escape(link, quote=True)
    old_email = current_user.email
    # 查重的讀取交易先結束再寄信：SMTP 慢時不佔著 PgBouncer 的連線。
    end_read_transaction(session)
    # 先寄舊信箱的申請通知、再寄驗證連結：通知寄不出去就不要發出連結，
    # 保證主人一定被通知後才讓新信箱有機會完成變更
    send_email(
        email_to=old_email,
        subject=t(
            "user.emailChangeRequestedSubject", project_name=settings.PROJECT_NAME
        ),
        html_content=(
            f"<p>{escape(t('user.emailChangeRequestedBody', project_name=settings.PROJECT_NAME, new_email=email))}</p>"
        ),
    )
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
    old_email = current_user.email
    current_user.email = new_email
    # 遞增 token_version 使這張連結的 ver 立即作廢：信箱事後改回原值時
    # old_email 會再次相符，舊連結仍因 ver 不符而無法重放（一次性的保證）。
    current_user.token_version += 1
    session.add(current_user)
    # token_version +1 後既有登入全部失效，推播訂閱一併刪掉。
    push_repo.delete_subscriptions_for_user(session=session, user_id=current_user.id)
    try:
        audit_service.log_action(
            session=session,
            user_id=current_user.id,
            action="user_update",
            details=f"Changed own email to {new_email}",
            commit=False,
        )
        updated = _commit_and_refresh(session, current_user)
    except IntegrityError as exc:
        # 預查和寫入之間，別人剛好把同一個信箱註冊／改過來：撞上信箱唯一
        # 索引時回 409，不是伺服器錯誤。
        session.rollback()
        if user_repo.get_user_by_email(session=session, email=new_email) is not None:
            raise ConflictError(t("user.emailExistsShort")) from exc
        raise
    except Exception:
        session.rollback()
        raise
    # 變更已提交：通知舊信箱，帳號被換走時主人至少知道新信箱是什麼。
    # _commit_and_refresh 的 refresh 又開了一段交易，寄信前先結束。
    end_read_transaction(session)
    # 信箱已經 commit，通知寄不出去不能把整個請求變成 500：前端會以為沒換成功、
    # 重試又因 token_version 已加一而回驗證連結無效。只記 ERROR，變更照樣回傳成功。
    try:
        send_email(
            email_to=old_email,
            subject=t(
                "user.emailChangeCompletedSubject", project_name=settings.PROJECT_NAME
            ),
            html_content=(
                f"<p>{escape(t('user.emailChangeCompletedBody', project_name=settings.PROJECT_NAME, new_email=new_email))}</p>"
            ),
        )
    except Exception:
        logger.exception(
            "Email-change completion notice to %s failed; email %s was changed anyway",
            old_email,
            new_email,
        )
    return updated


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
        if len(user.seen_user_guides) >= MAX_SEEN_USER_GUIDES:
            raise BadRequestError(t("user.seenGuidesLimit"))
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
    # LDAP 帳號的密碼歸目錄管，寫入本地雜湊登不進去卻會作廢既有登入
    if current_user.auth_source == "ldap":
        raise BadRequestError(t("user.ldapPasswordLocked"))
    verified, _ = verify_password(current_password, current_user.hashed_password)
    if not verified:
        raise BadRequestError(t("user.incorrectPassword"))
    if current_password == new_password:
        raise BadRequestError(t("user.samePassword"))
    ensure_password_complexity(new_password)
    current_user.hashed_password = get_password_hash(new_password)
    current_user.token_version += 1  # Invalidate all existing tokens
    session.add(current_user)
    # 舊登入全部失效時，推播訂閱也要刪：改密碼的人可能在別台裝置改，
    # 這台共用電腦的瀏覽器不該繼續收到這個帳號的通知。
    push_repo.delete_subscriptions_for_user(session=session, user_id=current_user.id)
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
