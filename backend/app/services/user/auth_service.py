import logging
import secrets
import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any

import jwt
from fastapi.concurrency import run_in_threadpool
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, update

from app.core import security
from app.core.config import settings
from app.core.i18n import t
from app.exceptions import AppError, AuthenticationError, BadRequestError
from app.infrastructure.google.tokeninfo import (
    GoogleTokenInfoNetworkError,
    GoogleTokenInfoRejected,
    fetch_id_token_info,
)
from app.models import AuditAction, User, UserRole
from app.repositories import push as push_repo
from app.repositories import user as user_repo
from app.schemas import Token, TokenPayload, TotpChallenge, UserUpdate
from app.services.user import audit_service, roster_invite_service, totp_service
from app.services.user.password_policy import ensure_password_complexity
from app.services.user.registration_policy_service import get_policy
from app.services.user.tokens import create_token_pair
from app.utils import (
    decode_password_reset_token,
    generate_password_reset_token,
    generate_reset_password_email,
    send_email,
)

logger = logging.getLogger(__name__)


def _google_profile_text(
    data: Mapping[str, object], key: str, max_length: int
) -> str | None:
    value = data.get(key)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:max_length] or None


def _create_google_user(
    *, session: Session, email: str, data: Mapping[str, object], approval_required: bool = False
) -> User:
    """Create a passwordless-by-default student for an eligible Google login.

    A random local password hash keeps password login unusable until the user
    explicitly completes the password-reset flow. The unique-email fallback
    handles two first-login requests racing to create the same account.
    """
    user = User(
        email=email,
        full_name=_google_profile_text(data, "name", 255),
        avatar_url=_google_profile_text(data, "picture", 2048),
        role=UserRole.student,
        is_active=not approval_required,
        registration_status="pending_review" if approval_required else "approved",
        auth_source="google",
        hashed_password=security.get_password_hash(secrets.token_urlsafe(32)),
    )
    session.add(user)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = user_repo.get_user_by_email(session=session, email=email)
        if existing is None:
            raise
        return existing
    return user


def _finish_registration_via_google(
    *,
    session: Session,
    user: User,
    data: Mapping[str, object],
    approval_required: bool,
) -> User:
    """還沒完成註冊的帳號改由 Google 登入完成註冊。

    這種帳號有兩個來源：自己填信箱註冊、還沒點驗證信的，以及老師先加進班級名單、
    替學生留著的（``roster_invite_service``）。Google 已經驗證信箱，等同點了驗證信；
    帳號之後就是 Google 帳號，名下的班級與機器原封不動，還沒點的驗證連結一併作廢。
    """
    result = session.execute(
        update(User)
        .where(
            col(User.id) == user.id,
            col(User.registration_status) == roster_invite_service.UNREGISTERED_STATUS,
            col(User.is_active).is_(False),
            col(User.deleted_at).is_(None),
        )
        .values(
            is_active=not approval_required,
            registration_status="pending_review" if approval_required else "approved",
            auth_source="google",
            # 帳號上的姓名與頭像沒經過信箱驗證（修正前的註冊表單會直接寫進來，
            # 誰都能送）：以 Google 給的為準，Google 沒給才留著
            full_name=_google_profile_text(data, "name", 255) or user.full_name,
            avatar_url=_google_profile_text(data, "picture", 2048) or user.avatar_url,
            token_version=User.token_version + 1,
        )
    )
    # rowcount 不是 1 代表另一個請求剛好先完成了註冊：照那邊的結果走
    if result.rowcount == 1:
        logger.info("Google login finished the registration of %s", user.email)
        # token_version 已 +1，舊驗證連結作廢，推播訂閱一併刪掉。
        push_repo.delete_subscriptions_for_user(session=session, user_id=user.id)
    session.refresh(user)
    return user


def login(*, session: Session, email: str, password: str) -> Token | TotpChallenge:
    user = user_repo.authenticate(session=session, email=email, password=password)
    if not user:
        audit_service.log_action(
            session=session,
            user_id=None,
            action=AuditAction.login_failed,
            details=f"Failed login attempt for email: {email}",
        )
        raise BadRequestError(t("auth.incorrectCredentials"))
    if not user.is_active:
        audit_service.log_action(
            session=session,
            user_id=user.id,
            action=AuditAction.login_failed,
            details=f"Login blocked: inactive user {email}",
        )
        raise BadRequestError(t("auth.inactiveUser"))
    # 已綁定兩步驟驗證：密碼只算第一階段，成功稽核留到驗證碼通過後再寫
    if user.totp_enabled:
        return totp_service.issue_challenge(user, method="password")
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.login_success,
        details=f"User {user.email} logged in via password",
    )
    return create_token_pair(user)


def _log_google_login_failure(
    session: Session,
    reason: str,
    email: str | None = None,
    user_id: uuid.UUID | None = None,
) -> None:
    audit_service.log_action(
        session=session,
        user_id=user_id,
        action=AuditAction.login_google_failed,
        details=f"Google login failed ({reason})" + (f" for {email}" if email else ""),
    )


def _is_email_verified(data: dict[str, Any]) -> bool:
    raw = data.get("email_verified")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.lower() == "true"
    return False


def _complete_google_login(
    session: Session, email: str, data: Mapping[str, object]
) -> Token | TotpChallenge:
    """Google ID token 已驗過之後的同步 DB 流程（查帳號或自動註冊、稽核、發 token）。"""
    user = user_repo.get_user_by_email(session=session, email=email)
    # 還沒完成註冊的帳號（含老師先加進班級名單的）跟沒有帳號一樣，算首次登入
    if not user or roster_invite_service.is_unregistered(user):
        # Google 首次登入自動建帳有自己的開關（與信箱註冊分開）；
        # 是否進待審核沿用共同的 approval_required。
        policy = get_policy(session)
        if not policy.google_signup_enabled:
            _log_google_login_failure(session, "google signup disabled", email)
            raise BadRequestError(t("auth.googleAccountNotRegistered"))
        if user:
            user = _finish_registration_via_google(
                session=session,
                user=user,
                data=data,
                approval_required=policy.approval_required,
            )
        else:
            user = _create_google_user(
                session=session,
                email=email,
                data=data,
                approval_required=policy.approval_required,
            )
        if user.registration_status == "pending_review":
            session.commit()
    # Keep the source of an existing account unchanged. In particular, LDAP
    # remains authoritative for password management even when the same email
    # also uses Google login.
    if not user.is_active:
        _log_google_login_failure(session, "inactive user", email, user.id)
        raise BadRequestError(
            t("user.registrationPendingReview")
            if user.registration_status == "pending_review"
            else t("auth.inactiveUser")
        )
    if user.totp_enabled:
        return totp_service.issue_challenge(user, method="google")
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.login_google_success,
        details=f"User {user.email} logged in via Google",
    )
    return create_token_pair(user)


async def google_login(*, session: Session, id_token: str) -> Token | TotpChallenge:
    # 稽核寫入與帳號查詢都是同步 DB 操作（會 commit），一律丟到 worker thread，
    # 不佔住 event loop；event loop 上只留 Google tokeninfo 呼叫與純資料檢查。
    async def _fail(
        reason: str, email: str | None = None, user_id: uuid.UUID | None = None
    ) -> None:
        await run_in_threadpool(
            _log_google_login_failure, session, reason, email, user_id
        )

    # aud 必須永遠驗證：未設定 GOOGLE_CLIENT_ID 時不得接受任何 Google ID token，
    # 否則使用者交給其他 OAuth 應用的 ID token 也能登入本系統。
    if not settings.GOOGLE_CLIENT_ID:
        await _fail("google login not configured")
        raise BadRequestError(t("auth.googleNotConfigured"))

    try:
        data = await fetch_id_token_info(id_token)
    except GoogleTokenInfoNetworkError as exc:
        await _fail("network error")
        raise BadRequestError(t("auth.googleTokenVerifyFailed")) from exc
    except GoogleTokenInfoRejected:
        await _fail("invalid token")
        raise BadRequestError(t("auth.googleTokenInvalid"))
    if data.get("aud") != settings.GOOGLE_CLIENT_ID:
        await _fail("invalid audience")
        raise BadRequestError(t("auth.googleTokenAudienceInvalid"))
    if not _is_email_verified(data):
        await _fail("email not verified", data.get("email"))
        raise BadRequestError(t("auth.googleEmailNotVerified"))
    email = data.get("email")
    if not isinstance(email, str) or not email:
        await _fail("missing email")
        raise BadRequestError(t("auth.googleEmailMissing"))
    return await run_in_threadpool(_complete_google_login, session, email, data)


def _decode_token_ignoring_expiry(raw: str) -> TokenPayload | None:
    """驗簽但不驗效期地解出 token；不合法回 None。"""
    try:
        payload = jwt.decode(
            raw,
            settings.SECRET_KEY,
            algorithms=[security.ALGORITHM],
            # Allow logging out an already-expired token (no-op effect,
            # but avoids confusing 401s during clock skew).
            options={"verify_exp": False},
        )
        return TokenPayload(**payload)
    except (InvalidTokenError, ValidationError):
        return None


async def logout(access_token: str, refresh_token: str | None) -> None:
    """依 JTI 撤銷目前的 access token（以及選填的 refresh token）。

    黑名單項目會在 token 原本的到期時間自動過期，不佔長期儲存。未過期的
    token 撤銷寫不進去時，非 local 環境要回 503——回 200 等於跟呼叫端說
    「已登出」，但 Redis 恢復後這些 token 還能繼續用。已過期的 token
    不必撤銷，``revoke_jti`` 回 False 是正常結果。每個 token 都要試著
    撤銷，全部試完後有任何一個失敗才回 503。
    """
    # 在呼叫時才從 app.infrastructure.redis 取（測試會 monkeypatch 該模組）
    from app.infrastructure.redis import (
        get_redis,
        redis_failures_are_fatal,
        revoke_jti,
    )

    targets: list[TokenPayload] = []
    if (access := _decode_token_ignoring_expiry(access_token)) is not None:
        targets.append(access)
    if refresh_token and (refresh := _decode_token_ignoring_expiry(refresh_token)):
        targets.append(refresh)

    redis = await get_redis()
    revocation_failed = False
    for data in targets:
        if data.jti and data.exp:
            revoked = await revoke_jti(redis, data.jti, data.exp)
            if (
                not revoked
                and data.exp > int(time.time())
                and redis_failures_are_fatal()
            ):
                revocation_failed = True
    if revocation_failed:
        raise AppError(t("auth.revocationUnavailable"), 503)


async def refresh_access_token(*, session: Session, refresh_token: str) -> Token:
    """Validate a refresh token and return a new access + refresh token pair."""
    # 在呼叫時才從 app.infrastructure.redis 取（測試會 monkeypatch 該模組）
    from app.infrastructure.redis import (
        get_redis,
        is_jti_revoked,
        mark_refresh_token_used,
    )

    # Refresh token failures must return 401 (not 400) so clients can treat
    # them uniformly as "session expired, please log in again".
    try:
        payload = jwt.decode(
            refresh_token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
        token_data = TokenPayload(**payload)
    except (InvalidTokenError, ValidationError):
        raise AuthenticationError(t("auth.refreshTokenInvalid"))

    if token_data.type != "refresh":
        raise AuthenticationError(t("auth.tokenTypeInvalid"))

    # 登入工作階段（family）從原始 payload 讀：TokenPayload schema 沒有這兩個
    # claim，Pydantic 會把多餘欄位丟掉。只認型別正確的帶法，舊版沒帶
    # family 的 token 照舊輪替（下一次發的新 token 會補上 family）。
    family_id = payload.get("fam")
    if not isinstance(family_id, str) or not family_id:
        family_id = None
    family_exp = payload.get("fam_exp")
    if not isinstance(family_exp, int) or isinstance(family_exp, bool):
        family_exp = None
    # 絕對到期到了就不能再輪替：否則偷到 token 的人只要每幾天換一次，
    # 就能把一條登入工作階段無限往後延。
    if family_exp is not None and family_exp <= int(time.time()):
        raise AuthenticationError(t("auth.tokenRevoked"))

    # Logout revokes the refresh token's jti — honour that here, otherwise a
    # logged-out refresh token could still mint new token pairs.
    if token_data.jti:
        redis = await get_redis()
        if await is_jti_revoked(redis, token_data.jti):
            raise AuthenticationError(t("auth.tokenRevoked"))

    # 同步 DB 查詢丟到 worker thread，不佔住 event loop（同 deps.get_current_user）
    user = await run_in_threadpool(session.get, User, token_data.sub)
    if not user:
        raise AuthenticationError(t("auth.refreshTokenInvalid"))
    if not user.is_active:
        raise AuthenticationError(t("auth.inactiveUser"))
    if user.token_version != token_data.ver:
        raise AuthenticationError(t("auth.tokenRevoked"))

    # Refresh-token rotation: a refresh token may only be exchanged once
    # (plus a short grace window for concurrent tabs). Without this a leaked
    # refresh token stays usable for its full lifetime even after the
    # legitimate client has already rotated past it.
    if token_data.jti and token_data.exp:
        redis = await get_redis()
        # 作廢的 commit 會讓 user 的屬性過期；稽核寫入失敗時 session 又
        # 停在需要 rollback 的狀態，這時再存取 user.id 會重新查資料庫並
        # 拋出 PendingRollbackError。先把 id 記下來，兩處日誌都用它，
        # 也不必在 event loop 上同步查資料庫。
        reuse_user_id = user.id
        if not await mark_refresh_token_used(redis, token_data.jti, token_data.exp):
            # 超過寬限期仍重用同一張 refresh token：外洩的 token 被搶先換發、
            # 正主後來才用到舊 token 的典型徵兆。只拒絕這一次不夠——
            # 攻擊者手上的新 token 還能繼續輪替，所以把使用者的
            # token_version +1，讓這條鏈（與所有舊 token）全部失效。
            await run_in_threadpool(_invalidate_user_tokens, session, user)
            # 稽核寫入分開做：作廢已先 commit，稽核寫不進去也不影響作廢，
            # 只記 ERROR，不要把這次 401 變成 500。目前以 login_failed
            # 記錄，並在 details 寫明是重用偵測；重用事件會算進稽核頁的
            # 登入失敗次數。
            try:
                await run_in_threadpool(
                    _record_refresh_token_reuse,
                    session,
                    user,
                    token_data.jti,
                    family_id,
                )
            except Exception:
                await run_in_threadpool(session.rollback)
                logger.exception(
                    "Failed to write refresh token reuse audit log for user %s",
                    reuse_user_id,
                )
            logger.warning(
                "Refresh token reuse detected for user %s (jti=%s, family=%s); "
                "invalidated all tokens for this user",
                reuse_user_id,
                token_data.jti,
                family_id,
            )
            raise AuthenticationError(t("auth.tokenRevoked"))

    # 輪替時沿用同一條登入工作階段的 family 與絕對到期時間。
    return create_token_pair(user, family_id=family_id, family_exp=family_exp)


def _invalidate_user_tokens(session: Session, user: User) -> None:
    """把使用者的 token_version +1，讓簽發在當下的所有 token 全部失效。"""
    session.execute(
        update(User)
        .where(col(User.id) == user.id)
        .values(token_version=User.token_version + 1)
    )
    # 登入全部作廢，推播訂閱一併刪掉，與 token_version 放在同一筆交易。
    push_repo.delete_subscriptions_for_user(session=session, user_id=user.id)
    session.commit()


def _record_refresh_token_reuse(
    session: Session, user: User, jti: str | None, family_id: str | None
) -> None:
    """把超過寬限期的 refresh token 重用記進稽核日誌。

    目前以 ``login_failed`` 記錄，並在 details 寫明 jti／family 與作廢結果；
    重用事件會算進稽核頁的登入失敗次數。
    """
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.login_failed,
        details=(
            f"Refresh token reuse detected (jti={jti}, family={family_id}); "
            f"all tokens invalidated for user {user.email}"
        ),
    )


def _deliver_password_recovery_email(
    *, email_to: str, subject: str, html_content: str
) -> None:
    """背景執行緒寄出重設密碼信。

    寄信失敗只記 ERROR，不影響已回應的請求：回應本來就是「若信箱存在就已
    寄出」的通用訊息，500 會把「這個信箱有帳號」洩漏出去，也讓使用者以為
    系統壞了。
    """
    try:
        send_email(email_to=email_to, subject=subject, html_content=html_content)
    except Exception:
        logger.exception("Password recovery email to %s failed", email_to)


def recover_password(*, session: Session, email: str) -> None:
    user = user_repo.get_user_by_email(session=session, email=email)
    # LDAP 帳號的密碼歸目錄管：寄出重設信只會讓使用者設出一個永遠登不進來的
    # 本地密碼。一律不寄，但回應與稽核維持相同形狀，避免變成帳號枚舉管道。
    is_ldap = bool(user and user.auth_source == "ldap")
    # 只有啟用中的帳號才寄重設連結：待註冊（pending_email）、待審核與停用
    # 的帳號點連結只會被 reset_password 擋下（auth.inactiveUser），寄出
    # 只會讓人誤以為帳號被停用、不知道要走註冊。
    sendable = bool(
        user
        and getattr(user, "deleted_at", None) is None
        and not is_ldap
        and getattr(user, "is_active", False)
    )
    if is_ldap:
        details_suffix = " (LDAP-managed account; no email sent)"
    elif not user:
        details_suffix = " (no matching account)"
    elif not sendable:
        details_suffix = " (account not active; no email sent)"
    else:
        details_suffix = ""
    audit_service.log_action(
        session=session,
        user_id=user.id if user else None,
        action=AuditAction.password_recovery_request,
        details=f"Password recovery requested for {email}" + details_suffix,
    )
    if sendable:
        token = generate_password_reset_token(
            email=email, token_version=user.token_version
        )
        email_data = generate_reset_password_email(
            email_to=user.email, email=email, token=token
        )
        # 寄信丟到背景執行緒：回應時間不能隨 SMTP 連線與寄送耗時而變，
        # 否則未登入者可以依回應時間判斷信箱是否有啟用中的帳號（帳號枚舉）。
        threading.Thread(
            target=_deliver_password_recovery_email,
            kwargs={
                "email_to": user.email,
                "subject": email_data.subject,
                "html_content": email_data.html_content,
            },
            daemon=True,
        ).start()


def reset_password(*, session: Session, token: str, new_password: str) -> None:
    decoded = decode_password_reset_token(token=token)
    if not decoded:
        raise BadRequestError(t("auth.tokenInvalid"))
    email, token_version = decoded
    user = user_repo.get_user_by_email(session=session, email=email)
    if not user:
        raise BadRequestError(t("auth.tokenInvalid"))
    if not user.is_active:
        raise BadRequestError(t("auth.inactiveUser"))
    # LDAP 帳號不得用重設連結設本地密碼（正常流程不會寄出，但管理用的
    # 預覽端點仍能產生 token，這裡是最後防線）。
    if user.auth_source == "ldap":
        raise BadRequestError(t("user.ldapPasswordLocked"))
    # 重設連結綁定簽發當下的 token_version；成功重設會 +1（由
    # user_repo.update_user 負責，並刪掉推播訂閱），所以同一封信裡的
    # 連結只能用一次，之後（即使仍在 48 小時內）一律失效。
    if token_version != user.token_version:
        raise BadRequestError(t("auth.tokenInvalid"))
    ensure_password_complexity(new_password)
    user_repo.update_user(
        session=session, db_user=user, user_in=UserUpdate(password=new_password)
    )
    session.add(user)
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.password_reset,
        details=f"Password reset completed for {user.email}",
        commit=False,
    )
    session.commit()
