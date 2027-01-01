"""Email 相關工具函數"""

import logging
import smtplib
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from emails.message import Message
from emails.utils import sanitize_email
from jinja2 import Environment

from app.core.config import settings
from app.core.i18n import t

logger = logging.getLogger(__name__)

# 寄信的連線與讀取逾時（秒）。emails 套件預設只有 5 秒，郵件伺服器收完
# DATA 做掃描、超過 5 秒才回 250 時會被誤判為斷線並重寄；30 秒容得下
# 正常的掃描延遲，又不會讓寄信請求無限期掛住。
SMTP_TIMEOUT_SECONDS: float = 30.0


@dataclass
class EmailData:
    """Email 資料結構"""

    html_content: str
    subject: str


def render_email_template(*, template_name: str, context: dict[str, Any]) -> str:
    """渲染 Email 模板"""
    template_str = (
        Path(__file__).parent.parent / "email-templates" / "build" / template_name
    ).read_text()
    # 開 autoescape：密碼等使用者輸入的值含 < 或 & 時，必須跳脫成實體，
    # 否則會被郵件程式當成標籤或實體解析，收件人看到的密碼就不完整。
    rendered: str = (
        Environment(autoescape=True).from_string(template_str).render(context)
    )
    return rendered


def _smtp_context() -> ssl.SSLContext:
    """驗證伺服器憑證鏈與主機名稱的 SSL context。

    寄信會送出 SMTP 帳密與信件內容（含密碼重設連結與新帳號初始密碼），
    絕不能用不驗證的 context：自簽憑證的偽造伺服器會在握手時就被拒絕。
    設了 SMTP_CA_CERT_FILE 時，把該 CA 加進系統信任庫之後的信任清單
    （公開 CA 仍可用），沒有 keyUsage 擴充的私有 CA 也要接受（比照
    LDAP），驗鏈與主機名稱檢查不因此放寬。檔案讀不到或內容不是憑證時
    直接拋出點名 SMTP_CA_CERT_FILE 的錯誤，不退回只用系統信任庫。
    """
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ca_file = settings.SMTP_CA_CERT_FILE
    if ca_file:
        try:
            context.load_verify_locations(cafile=ca_file)
        except (OSError, ssl.SSLError) as exc:
            raise ValueError(
                f"SMTP_CA_CERT_FILE is set to {ca_file!r} but it cannot be "
                f"read as a CA certificate bundle: {exc}"
            ) from exc
        if hasattr(ssl, "VERIFY_X509_STRICT"):
            context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _deliver_message(*, message: Message, email_to: str, from_email: str) -> None:
    """用標準庫 smtplib 寄出已組好的 MIME 信件，只寄一次。

    不用 emails 套件的 SMTP backend：它不傳 SSL context（STARTTLS／
    SMTP_SSL 都用不驗證的 context），且斷線時會把整封信重送一次，DATA
    已送出後逾時會變成重複寄信。寄送失敗時例外直接往上拋、不重試。
    """
    assert settings.SMTP_HOST, "no provided configuration for email variables"
    if settings.SMTP_SSL:
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.SMTP_HOST,
            settings.SMTP_PORT,
            context=_smtp_context(),
            timeout=SMTP_TIMEOUT_SECONDS,
        )
    else:
        client = smtplib.SMTP(
            settings.SMTP_HOST,
            settings.SMTP_PORT,
            timeout=SMTP_TIMEOUT_SECONDS,
        )
    try:
        client.ehlo()
        if settings.SMTP_TLS:
            client.starttls(context=_smtp_context())
            client.ehlo()
        if settings.SMTP_USER:
            client.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        client.sendmail(
            sanitize_email(from_email),
            [sanitize_email(email_to)],
            message.as_bytes(),
        )
        try:
            client.quit()
        except (smtplib.SMTPException, OSError) as exc:
            # sendmail 已正常返回，伺服器已接受信件；結束連線失敗不代表
            # 寄送失敗，否則呼叫端會誤判並可能重送，造成重複寄信。
            logger.warning(
                "信已被接受，結束連線時失敗：email_to=%s, error=%s",
                email_to,
                exc,
            )
    finally:
        client.close()


def send_email(
    *,
    email_to: str,
    subject: str = "",
    html_content: str = "",
) -> None:
    """發送 Email"""
    from_email = settings.EMAILS_FROM_EMAIL
    assert settings.emails_enabled and from_email, (
        "no provided configuration for email variables"
    )
    if settings.SMTP_TLS and settings.SMTP_SSL:
        raise ValueError(
            "SMTP_TLS and SMTP_SSL are mutually exclusive; enable only one of them."
        )
    message = Message(
        subject=subject,
        html=html_content,
        mail_from=(settings.EMAILS_FROM_NAME, from_email),
        mail_to=email_to,
    )
    _deliver_message(message=message, email_to=email_to, from_email=from_email)
    logger.info("Email sent to %s", email_to)


def generate_reset_password_email(email_to: str, email: str, token: str) -> EmailData:
    """產生密碼重設 Email（內文依目前請求的語言翻譯）"""
    subject = t(
        "user.resetPasswordMailSubject",
        project_name=settings.PROJECT_NAME,
        email=email,
    )
    # token 放 URL 片段（#token=）：片段不會送到伺服器，access log 與
    # Referer 都不會留下 token；前端同時相容舊的 ?token= 連結
    link = f"{settings.FRONTEND_HOST.rstrip('/')}/reset-password#token={token}"
    html_content = render_email_template(
        template_name="reset_password.html",
        context={
            "reset_title": t(
                "user.resetPasswordMailTitle", project_name=settings.PROJECT_NAME
            ),
            "reset_greeting": t("user.resetPasswordMailGreeting", username=email),
            "reset_intro": t("user.resetPasswordMailIntro"),
            "reset_button": t("user.resetPasswordMailButton"),
            "reset_copy_hint": t("user.resetPasswordMailCopyHint"),
            "reset_expiry": t(
                "user.resetPasswordMailExpiry",
                valid_hours=settings.EMAIL_RESET_TOKEN_EXPIRE_HOURS,
            ),
            "reset_ignore": t("user.resetPasswordMailIgnore"),
            "email": email_to,
            "link": link,
        },
    )
    return EmailData(html_content=html_content, subject=subject)


def generate_new_account_email(
    email_to: str, username: str, password: str
) -> EmailData:
    """產生新帳號 Email（內文依目前請求的語言翻譯；帳號建立時收件人
    尚未有語言偏好可查，只能用管理員請求的語言）"""
    subject = t(
        "user.newAccountMailSubject",
        project_name=settings.PROJECT_NAME,
        username=username,
    )
    html_content = render_email_template(
        template_name="new_account.html",
        context={
            "new_account_title": t(
                "user.newAccountMailTitle", project_name=settings.PROJECT_NAME
            ),
            "new_account_welcome": t("user.newAccountMailWelcome"),
            "new_account_details_intro": t("user.newAccountMailDetailsIntro"),
            "new_account_username_label": t("user.newAccountMailUsernameLabel"),
            "new_account_password_label": t("user.newAccountMailPasswordLabel"),
            "new_account_button": t("user.newAccountMailButton"),
            "username": username,
            "password": password,
            "email": email_to,
            "link": settings.FRONTEND_HOST.rstrip("/"),
        },
    )
    return EmailData(html_content=html_content, subject=subject)


__all__ = [
    "EmailData",
    "render_email_template",
    "send_email",
    "generate_reset_password_email",
    "generate_new_account_email",
]
