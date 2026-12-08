"""班級名單上還沒註冊的學生：先替信箱留一個帳號，學生完成註冊後接手。

第一堂課常見的狀況是學生還沒有帳號，老師卻要先把機器建好。機器、IP、防火牆
都掛在使用者底下，所以這裡不另外做「空座位」，而是替信箱建一個還沒完成註冊的
學生帳號：狀態沿用自行註冊寄出驗證信後、還沒點連結的 ``pending_email``（停用、
本地密碼是沒人知道的隨機值）。名單、建機、回收因此全部照舊。

學生之後用同一個信箱走平台開放的任一條註冊途徑，就會接手這個帳號和名下的機器：

- 信箱註冊：``user_service.register_user`` 對 ``pending_email`` 帳號本來就是重寄驗證信
- Google 首次登入：``auth_service._complete_google_login``
- LDAP 首次登入：``ldap_auth_service.login_ldap``

每一條都要先證明信箱是自己的，註冊開關與審核照平台設定走，所以老師先加入名單
不會讓任何人繞過管理員的註冊政策；平台完全沒開放註冊時（帳號只能由管理員建立）
這條路走不通，直接拒絕，不留下沒有人能啟用的帳號。
"""

import secrets
import uuid

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.config import settings
from app.core.i18n import t
from app.core.security import get_password_hash
from app.exceptions import BadRequestError
from app.models import User, UserRole
from app.repositories import user as user_repo
from app.repositories.ldap_config import get_ldap_config
from app.services.user import audit_service, roster_csv
from app.services.user.registration_policy_service import get_policy

# 還沒完成註冊的帳號（自己註冊到一半，或老師先加進名單的）共用這個狀態
UNREGISTERED_STATUS = "pending_email"
# 一次請求最多先加入幾個信箱：擋掉貼錯整份名單時一口氣建出上千個帳號
MAX_INVITES_PER_REQUEST = 500
# 稽核紀錄只列前幾個信箱，其餘記數量
_AUDIT_EMAIL_PREVIEW = 20

_EMAIL = TypeAdapter(EmailStr)


def is_unregistered(user: User) -> bool:
    """帳號還在等信箱的主人完成註冊。"""
    return user.registration_status == UNREGISTERED_STATUS and user.deleted_at is None


def invite_available(session: Session) -> bool:
    """學生之後有沒有辦法自己完成註冊。

    三條途徑都關著時，先加入名單的帳號永遠沒有人能啟用（管理員也不能替還沒
    完成註冊的帳號按啟用），所以不提供。
    """
    policy = get_policy(session)
    if policy.signup_enabled and settings.emails_enabled:
        return True
    if policy.google_signup_enabled and settings.GOOGLE_CLIENT_ID:
        return True
    ldap = get_ldap_config(session=session)
    return bool(ldap.enabled and ldap.auto_create_users)


def can_reserve(email: str) -> bool:
    """這個信箱（``roster_csv.normalize_email`` 讀出來的）能不能拿來留一個新帳號。

    留下的帳號要靠學生用這個信箱完成註冊，所以要是 EmailStr 收的信箱；而且
    EmailStr 整理過之後還要是同一個字串，存進去的才找得回來（找帳號用的就是
    ``normalize_email`` 的結果）。名單找不到帳號時，也用這裡決定那一格算「找
    不到、可以先加入」還是「不是有效的 Email」，兩邊才不會說法不一。
    """
    try:
        return str(_EMAIL.validate_python(email)).lower() == email
    except ValidationError:
        return False


def invite_students(
    *,
    session: Session,
    emails: list[str],
    actor_id: uuid.UUID,
    class_id: uuid.UUID,
) -> tuple[list[User], list[str], list[str]]:
    """替還沒有帳號的信箱各建一個待註冊的學生帳號。

    回傳 ``(新留的帳號, 不是有效 Email 的值, 已經有帳號的信箱)``。信箱的讀法與
    「已經有帳號」的判斷和名單找帳號同一套（``roster_csv.normalize_email``、不分
    大小寫），所以名單那邊查不到、這裡卻已經有帳號，只會是查完之後剛好有人用
    這個信箱註冊（或管理員剛建好、另一位老師也在加同一個人）。那些帳號能不能
    進名單不在這裡決定，交回呼叫端照名單規則判斷。不 commit，由呼叫端和名單
    異動一起送出。
    """
    if not invite_available(session):
        raise BadRequestError(t("teachingClasses.inviteUnavailable"))

    wanted: list[str] = []
    invalid: list[str] = []
    for raw in emails:
        if not raw.strip():
            continue
        email = roster_csv.normalize_email(raw)
        if email is None or not can_reserve(email):
            if raw not in invalid:
                invalid.append(raw)
        elif email not in wanted:
            wanted.append(email)
    if len(wanted) > MAX_INVITES_PER_REQUEST:
        raise BadRequestError(
            t("teachingClasses.inviteTooMany", limit=MAX_INVITES_PER_REQUEST)
        )

    # 唯一索引分大小寫，擋不住只差在大小寫的帳號（LDAP 照目錄原樣存信箱）：
    # 寫入前用同一個不分大小寫的查詢再確認一次
    existing = user_repo.users_by_email_ignoring_case(session=session, emails=wanted)
    taken = [email for email in wanted if email in existing]
    # 這個密碼沒有人知道，帳號也還是停用的；整批共用一個雜湊，免得上百位學生
    # 各算一次 argon2 讓請求卡好幾秒。學生完成註冊時會換成自己的密碼或登入來源。
    unusable_hash = get_password_hash(secrets.token_urlsafe(32))
    users: list[User] = []
    for email in wanted:
        if email in existing:
            continue
        user = User(
            email=email,
            role=UserRole.student,
            is_active=False,
            registration_status=UNREGISTERED_STATUS,
            auth_source="local",
            hashed_password=unusable_hash,
        )
        try:
            with session.begin_nested():
                session.add(user)
        except IntegrityError:
            # 確認和寫入之間，同一個信箱剛好有了帳號
            if not user_repo.users_by_email_ignoring_case(
                session=session, emails=[email]
            ):
                raise
            taken.append(email)
            continue
        users.append(user)

    created = [user.email for user in users]
    if created:
        preview = ", ".join(created[:_AUDIT_EMAIL_PREVIEW])
        rest = len(created) - _AUDIT_EMAIL_PREVIEW
        audit_service.log_action(
            session=session,
            user_id=actor_id,
            action="user_create",
            details=(
                f"Reserved {len(created)} unregistered student account(s) "
                f"from the roster of class {class_id}: {preview}"
                + (f" (+{rest} more)" if rest > 0 else "")
            ),
            commit=False,
        )
    return users, invalid, taken
