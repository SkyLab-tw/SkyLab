"""Read and update the site-wide self-registration policy."""

import re

from sqlmodel import Session

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models.registration_policy import RegistrationPolicy

# 至少兩段的主機名稱（school.edu.tw）；國際化網域請填 punycode
_DOMAIN_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_DOMAIN_RE = re.compile(rf"^(?=.{{1,253}}$){_DOMAIN_LABEL}(\.{_DOMAIN_LABEL})+$")


def _normalize_student_email_domain(value: str | None) -> str | None:
    """「@School.edu.tw 」→ school.edu.tw；空白代表不設定。"""
    domain = (value or "").strip().lstrip("@").lower()
    if not domain:
        return None
    if not _DOMAIN_RE.match(domain):
        raise BadRequestError(t("user.studentEmailDomainInvalid"))
    return domain


def _signup_ready() -> bool:
    return bool(
        settings.emails_enabled
        and (
            settings.ENVIRONMENT == "local"
            or (settings.turnstile_enabled and settings.SMTP_HOST != "mailcatcher")
        )
    )


def get_policy(session: Session) -> RegistrationPolicy:
    policy = session.get(RegistrationPolicy, 1)
    if policy is not None:
        if policy.signup_enabled and not _signup_ready():
            # 存檔時的前置條件（寄信可用、非 local 需 Turnstile 且 SMTP 不是
            # mailcatcher）之後可能被部署端改掉：執行期重驗，不再原樣回傳
            # 開啟。回傳分離的複本，不改寫已存的列——前提恢復後設定仍生效，
            # 且後續 commit 不會把臨時狀態寫回資料庫。
            return RegistrationPolicy(
                id=policy.id,
                signup_enabled=False,
                approval_required=policy.approval_required,
                google_signup_enabled=policy.google_signup_enabled,
                student_email_domain=policy.student_email_domain,
            )
        return policy
    # 後台還沒存過設定：Google 自動建帳沿用原本行為，跟著信箱註冊的預設值走。
    signup_enabled = bool(settings.ENABLE_SIGNUP and _signup_ready())
    return RegistrationPolicy(
        signup_enabled=signup_enabled, google_signup_enabled=signup_enabled
    )


def update_policy(
    session: Session,
    *,
    signup_enabled: bool,
    approval_required: bool,
    google_signup_enabled: bool,
    student_email_domain: str | None = None,
) -> RegistrationPolicy:
    domain = _normalize_student_email_domain(student_email_domain)
    # 只有信箱註冊要寄驗證信與過 Turnstile；Google 自動建帳的信箱由 Google 驗證，不受此限。
    if signup_enabled and not _signup_ready():
        raise BadRequestError(
            t("user.emailVerificationUnavailable")
            if not settings.emails_enabled
            else t("user.registrationRequirementsUnavailable")
        )
    policy = session.get(RegistrationPolicy, 1)
    if policy is None:
        policy = RegistrationPolicy(id=1)
    policy.signup_enabled = signup_enabled
    policy.approval_required = approval_required
    policy.google_signup_enabled = google_signup_enabled
    policy.student_email_domain = domain
    session.add(policy)
    session.commit()
    session.refresh(policy)
    return policy
