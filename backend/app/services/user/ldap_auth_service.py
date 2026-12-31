"""LDAP/AD 登入業務邏輯：目錄驗證 → 本地帳號對應/建立 → JWT。

也負責管理員端的 LDAP 連線設定更新與 service bind 測試。
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core import security
from app.core.config import settings
from app.core.db import end_read_transaction
from app.core.i18n import t
from app.exceptions import AppError, AuthenticationError, BadRequestError
from app.infrastructure import ldap as ldap_client
from app.models import AuditAction, LdapConfig, User, UserRole
from app.repositories import push as push_repo
from app.repositories import user as user_repo
from app.repositories.ldap_config import get_ldap_config, update_ldap_config
from app.schemas import Token, TotpChallenge, UserUpdate
from app.schemas.ldap import LdapConfigUpdate, LdapTestResult
from app.services.user import (
    audit_service,
    roster_invite_service,
    totp_service,
    turnstile_service,
    user_service,
)
from app.services.user.tokens import create_token_pair

logger = logging.getLogger(__name__)


# ── 管理員：LDAP 連線設定 ──────────────────────────────────────────────────


def _update_data(config_in: LdapConfigUpdate) -> dict[str, object]:
    data = config_in.model_dump(exclude_unset=True, exclude={"bind_password"})
    if config_in.bind_password:
        data["encrypted_bind_password"] = security.encrypt_value(
            config_in.bind_password
        )
    return data


def _reuses_stored_secret_elsewhere(
    config: LdapConfig, config_in: LdapConfigUpdate
) -> bool:
    """改了連線目標（server_uri／bind_dn）卻沒重新輸入 bind 密碼。

    這時若沿用已存的密碼，後端會把解密後的 service 帳號密碼拿去對新的
    （可能是呼叫者自己架的、未加密的 ldap://）伺服器做 simple bind，等於把
    GET 端點刻意不回傳的密碼送出去；因此一律要求重新輸入。
    """
    if config_in.bind_password or not config.encrypted_bind_password:
        return False
    for field in ("server_uri", "bind_dn"):
        new_value = getattr(config_in, field)
        if new_value is None:
            continue
        if new_value.strip() != (getattr(config, field) or "").strip():
            return True
    return False


def update_config(
    session: Session, config_in: LdapConfigUpdate, actor: User
) -> LdapConfig:
    """更新 LDAP 設定並寫稽核；改了連線目標卻沒給新密碼時拒絕（400）。"""
    current = get_ldap_config(session=session)
    if _reuses_stored_secret_elsewhere(current, config_in):
        raise BadRequestError(t("ldap.bindPasswordRequiredForNewTarget"))
    config = update_ldap_config(session=session, data=_update_data(config_in))
    audit_service.log_action(
        session=session,
        user_id=actor.id,
        action=AuditAction.config_update,
        details="Updated LDAP config",
    )
    return config


def test_config(
    session: Session, config_in: LdapConfigUpdate | None = None
) -> LdapTestResult:
    """測試 service bind。可帶欄位覆寫（不落 DB）測試尚未儲存的設定。"""
    config = get_ldap_config(session=session)
    if config_in is not None:
        if _reuses_stored_secret_elsewhere(config, config_in):
            return LdapTestResult(
                ok=False, message=t("ldap.bindPasswordRequiredForNewTarget")
            )
        # 覆寫測試用複本（不加入 session、不落 DB）
        test_target = LdapConfig(**config.model_dump())
        for key, value in _update_data(config_in).items():
            if hasattr(test_target, key):
                setattr(test_target, key, value)
        config = test_target
    # service bind 是慢速網路 I/O：先歸還讀取交易的連線，之後再查 DB 會重新取用。
    _release_read_transaction(session)
    try:
        ldap_client.test_bind(config)
    except AppError as exc:
        return LdapTestResult(ok=False, message=exc.message)
    return LdapTestResult(ok=True, message=t("ldap.serviceBindSucceeded"))


# pytest 會把模組層級的 test_* 函式當成測試收集；這支是業務函式，不是測試
test_config.__test__ = False  # type: ignore[attr-defined]


# ── 登入 ─────────────────────────────────────────────────────────────────


def _role_from_groups(
    groups: list[str],
    *,
    teacher_group_dn: str | None,
    admin_group_dn: str | None,
) -> UserRole:
    """LDAP 群組 → 角色（完整 DN 比對，不分大小寫）。預設 student。"""
    lowered = {g.casefold() for g in groups}
    if admin_group_dn and admin_group_dn.casefold() in lowered:
        return UserRole.admin
    if teacher_group_dn and teacher_group_dn.casefold() in lowered:
        return UserRole.teacher
    return UserRole.student


def _release_read_transaction(session: Session) -> None:
    """慢速網路 I/O 前歸還讀取交易的 DB 連線（測試用的假 session 不處理）。"""
    if isinstance(session, Session):
        end_read_transaction(session)


def _is_last_active_admin(*, session: Session, user_id: Any) -> bool:
    """是否為最後一位啟用中的管理員。

    計數前先搶 user_service 的交易層級 advisory lock，再用同一支計數函式：
    兩位管理員同時登入或同時被降級時，彼此要等對方提交，計數才不會都看到
    對方還在而把最後一位管理員降掉。
    """
    user_service._lock_last_admin_check(session)
    return (
        user_service._other_active_admin_count(session, exclude_user_id=user_id) == 0
    )


def _sync_role_from_directory(
    *, session: Session, user: User, config: Any, info: Any
) -> None:
    """既有 LDAP 帳號每次登入都依目錄群組重算角色。

    目錄端把老師移出群組後，本地角色若不跟著降回學生，權限就會永遠留著。
    只處理 ``auth_source == "ldap"`` 的帳號。有設定 admin 群組時角色完全以目錄
    為準（移出 admin 群組就降級，撤權才會生效）；沒設定 admin 群組時目錄無法
    表達「管理員」，已是 admin 的帳號（手動指定）不動。teacher 群組同理：
    沒設定 teacher 群組時目錄無法表達「教師」，已是 teacher 的帳號不降級，
    但仍可依管理員群組升級。最後一位啟用中的管理員即使目錄上已不在管理員
    群組也不降級，避免平台失去管理者；角色異動一律寫稽核。
    """
    if user.auth_source != "ldap":
        return
    if user.role == UserRole.admin and not config.admin_group_dn:
        return
    new_role = _role_from_groups(
        info.groups,
        teacher_group_dn=config.teacher_group_dn,
        admin_group_dn=config.admin_group_dn,
    )
    if user.role == UserRole.teacher and not config.teacher_group_dn:
        if new_role != UserRole.admin:
            return
    if new_role == user.role:
        return
    if (
        user.role == UserRole.admin
        and new_role != UserRole.admin
        and getattr(user, "is_active", True)
        and _is_last_active_admin(session=session, user_id=user.id)
    ):
        logger.error(
            "LDAP role sync kept last active admin %s as admin "
            "(directory role would be %s)",
            user.email,
            new_role.value,
        )
        audit_service.log_action(
            session=session,
            user_id=user.id,
            action=AuditAction.user_update,
            details=(
                f"LDAP role sync kept {user.email} as admin "
                f"(last active admin; directory role would be {new_role.value})"
            ),
        )
        return
    previous_role = user.role
    user_repo.update_user(
        session=session, db_user=user, user_in=UserUpdate(role=new_role)
    )
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.user_update,
        details=(
            f"LDAP role sync changed {user.email}: "
            f"{previous_role.value} -> {new_role.value}"
        ),
    )
    session.commit()
    session.refresh(user)
    logger.info(
        "LDAP role sync updated %s: %s -> %s",
        user.email,
        previous_role.value,
        user.role.value,
    )


def _looks_like_email(value: str) -> bool:
    """最低限度的信箱形狀檢查。

    刻意不用 email_validator／EmailStr：它們會拒絕 AD 常見的 ``*.local`` 網域。
    """
    local, sep, domain = value.partition("@")
    return (
        bool(sep)
        and bool(local)
        and bool(domain)
        and "@" not in domain
        and len(value) <= 255
        and not any(c.isspace() for c in value)
    )


def login_ldap(
    *, session: Session, username: str, password: str
) -> Token | TotpChallenge:
    config = get_ldap_config(session=session)
    if not config.enabled:
        raise BadRequestError(t("ldapAuth.notEnabled"))

    def _fail(reason: str) -> None:
        audit_service.log_action(
            session=session,
            user_id=None,
            action=AuditAction.login_ldap_failed,
            details=f"LDAP login failed ({reason}) for username: {username}",
        )

    # 目錄驗證是慢速網路 I/O：先歸還讀取交易的連線，避免等目錄逾時時
    # 抱著一條 idle in transaction 的 DB 連線。config 屬性已載入，之後
    # 查帳號會自動重新取連線。
    _release_read_transaction(session)
    try:
        info = ldap_client.authenticate_user(config, username, password)
    except AuthenticationError:
        _fail("invalid credentials")
        raise
    except AppError:
        _fail("server error")
        raise

    if not _looks_like_email(info.email):
        # 信箱屬性設錯（例如對到 sAMAccountName）時不建立／比對任何本地帳號
        _fail(f"invalid email attribute {info.email!r}")
        raise BadRequestError(t("ldapAuth.invalidEmailAttribute"))

    user = user_repo.get_user_by_email(session=session, email=info.email)
    created = False
    if user is None:
        if not config.auto_create_users:
            _fail(f"no local account for {info.email}")
            raise BadRequestError(t("ldapAuth.accountNotRegistered"))
        role = _role_from_groups(
            info.groups,
            teacher_group_dn=config.teacher_group_dn,
            admin_group_dn=config.admin_group_dn,
        )
        user = User(
            email=info.email,
            full_name=info.full_name,
            role=role,
            is_active=True,
            auth_source="ldap",
            # LDAP 帳號不允許本地密碼登入 — 設不可猜的隨機雜湊。
            hashed_password=security.get_password_hash(secrets.token_urlsafe(32)),
        )
        try:
            session.add(user)
            session.commit()
        except IntegrityError:
            # 兩個首次登入請求同時查無帳號，先到的已建好：重查既有帳號並
            # 走既有帳號分支，不要讓後到的撞唯一索引回 500。
            session.rollback()
            user = user_repo.get_user_by_email(session=session, email=info.email)
            if user is None:
                raise
        else:
            session.refresh(user)
            logger.info(
                "Auto-created LDAP user %s with role %s", info.email, role.value
            )
            created = True
    if not created and roster_invite_service.is_unregistered(user):
        # 還沒完成註冊的帳號（自己註冊到一半，或老師先加進班級名單替學生留的）：
        # 目錄驗證過就是本人，比照首次登入自動建帳，收不收由同一個開關決定。
        # 名下的班級與機器原封不動；角色交給下面的 _sync_role_from_directory。
        if not config.auto_create_users:
            _fail(f"no local account for {info.email}")
            raise BadRequestError(t("ldapAuth.accountNotRegistered"))
        user.is_active = True
        user.registration_status = "approved"
        user.auth_source = "ldap"
        # 帳號上的姓名沒經過信箱驗證（修正前的註冊表單會直接寫進來，誰都能送）：
        # 以目錄的為準，目錄沒給才留著
        user.full_name = info.full_name or user.full_name
        # 還沒點的信箱驗證連結一併作廢
        user.token_version += 1
        session.add(user)
        # 舊驗證連結作廢時也刪推播訂閱，與 token_version 放在同一筆交易。
        push_repo.delete_subscriptions_for_user(session=session, user_id=user.id)
        session.commit()
        session.refresh(user)
        logger.info("LDAP login finished the registration of %s", info.email)
    elif not created:
        if user.auth_source != "ldap":
            # 標記欄位晚於帳號出現（或帳號先由管理員手動建立）：
            # 能用 LDAP 登入成功就代表密碼歸 LDAP 目錄管，自癒標記。
            user.auth_source = "ldap"
            session.add(user)
            session.commit()
            session.refresh(user)

    if not user.is_active:
        _fail(f"inactive user {info.email}")
        raise BadRequestError(t("auth.inactiveUser"))

    # 確定登入會成功才重算角色：被停用的帳號沒必要留下角色異動。
    _sync_role_from_directory(session=session, user=user, config=config, info=info)

    # 已綁定兩步驟驗證：目錄密碼只算第一階段
    if user.totp_enabled:
        return totp_service.issue_challenge(user, method="ldap")

    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.login_ldap_success,
        details=f"User {user.email} logged in via LDAP ({info.dn})",
    )
    return create_token_pair(user)


def get_login_methods(*, session: Session) -> dict[str, Any]:
    """登入頁可用的認證方式與機器人驗證 site key（公開資訊）。"""
    config = get_ldap_config(session=session)
    return {
        "password": True,
        "google": bool(settings.GOOGLE_CLIENT_ID),
        "ldap": bool(config.enabled),
        "turnstile_site_key": turnstile_service.public_site_key(),
    }
