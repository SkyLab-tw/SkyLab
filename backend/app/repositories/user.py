from collections.abc import Iterable
from typing import Any

from sqlmodel import Session, col, func, select

from app.core.i18n import t
from app.core.security import get_password_hash, verify_password
from app.exceptions import NotFoundError
from app.models import User, UserRole
from app.repositories import push as push_repo
from app.schemas import UserCreate, UserUpdate

_NON_NULLABLE_UPDATE_FIELDS = ("email", "password", "is_active", "role", "totp_required")
# 一次 IN 查幾個信箱：CSV 名單可能有上萬列，不要一條查詢塞進全部參數
_EMAIL_LOOKUP_CHUNK = 1000


def create_user(*, session: Session, user_create: UserCreate) -> User:
    db_obj = User.model_validate(
        user_create,
        update={"hashed_password": get_password_hash(user_create.password)},
    )
    session.add(db_obj)
    session.flush()
    return db_obj


def update_user(*, session: Session, db_user: User, user_in: UserUpdate) -> Any:
    # 刪除與更新共用 user 列鎖，避免舊的管理員表單重新啟用已刪除帳號。
    # 正式 SQLModel Session 會取得 row lock；只提供寫入介面的 Session-like
    # adapter 則繼續執行其餘更新流程。
    get_user = getattr(session, "get", None)
    if callable(get_user):
        stored = get_user(
            User,
            db_user.id,
            populate_existing=True,
            with_for_update={"key_share": True},
        )
        if stored is None or getattr(stored, "deleted_at", None) is not None:
            raise NotFoundError(t("user.idNotFound"))
        db_user = stored
    elif getattr(db_user, "deleted_at", None) is not None:
        raise NotFoundError(t("user.idNotFound"))
    user_data = user_in.model_dump(exclude_unset=True)
    # 這幾欄在 DB 是 NOT NULL（password 對應 hashed_password）；明確傳 null 視為不變更，
    # 否則 PATCH {"password": null} 會在雜湊時 TypeError、{"is_active": null} 撞 NOT NULL
    for field in _NON_NULLABLE_UPDATE_FIELDS:
        if field in user_data and user_data[field] is None:
            user_data.pop(field)
    extra_data: dict[str, Any] = {}
    if "password" in user_data:
        password = user_data["password"]
        hashed_password = get_password_hash(password)
        extra_data["hashed_password"] = hashed_password
    # 管理員改密碼或停用帳號後，舊的 access／refresh token 必須立刻失效，
    # 否則被停權的人只要不登出就能繼續用到 token 自然過期為止。
    # （使用者自行改密碼走 user_service.update_password，那裡已經 +1。）
    deactivating = user_data.get("is_active") is False and db_user.is_active
    # 管理員權限由 role 推導（is_superuser 已是唯讀 property）；
    # 降掉管理員權限後，帶著舊權限簽出的 token 也要一起作廢。
    new_role = user_data.get("role", db_user.role)
    demoted_from_admin = db_user.role == UserRole.admin and new_role != UserRole.admin
    if "password" in user_data or deactivating or demoted_from_admin:
        extra_data["token_version"] = db_user.token_version + 1
    db_user.sqlmodel_update(user_data, update=extra_data)
    session.add(db_user)
    session.flush()
    if "token_version" in extra_data:
        # 登入已作廢，推播訂閱一併刪掉（不 commit，隨呼叫端交易）。
        push_repo.delete_subscriptions_for_user(session=session, user_id=db_user.id)
    return db_user


def get_user_by_email(*, session: Session, email: str) -> User | None:
    normalized_email = str(email).lower()
    statement = select(User).where(func.lower(User.email) == normalized_email)
    return session.exec(statement).first()


def users_by_email_ignoring_case(
    *, session: Session, emails: Iterable[str]
) -> dict[str, list[User]]:
    """不分大小寫找這些信箱的帳號（含已刪除的），key 是轉小寫的信箱。

    ``ix_user_email`` 分大小寫，LDAP 又照目錄原樣存信箱，同一個信箱可能有只差
    在大小寫的好幾個帳號；``get_user_by_email`` 這時只回其中一個。要知道到底
    有幾個、不能默默挑一個的地方（班級名單）用這支。同一個信箱的帳號依建立
    時間排。
    """
    wanted = list(dict.fromkeys(str(email).lower() for email in emails))
    found: dict[str, list[User]] = {}
    for start in range(0, len(wanted), _EMAIL_LOOKUP_CHUNK):
        statement = (
            select(User)
            .where(
                func.lower(User.email).in_(wanted[start : start + _EMAIL_LOOKUP_CHUNK])
            )
            .order_by(col(User.created_at), col(User.id))
        )
        for user in session.exec(statement):
            found.setdefault(user.email.lower(), []).append(user)
    return found


# Dummy hash for timing attack prevention when user is not found
DUMMY_HASH = "$argon2id$v=19$m=65536,t=3,p=4$MjQyZWE1MzBjYjJlZTI0Yw$YTU4NGM5ZTZmYjE2NzZlZjY0ZWY3ZGRkY2U2OWFjNjk"


def authenticate(*, session: Session, email: str, password: str) -> User | None:
    db_user = get_user_by_email(session=session, email=email)
    if not db_user:
        verify_password(password, DUMMY_HASH)
        return None
    if db_user.auth_source == "ldap":
        # LDAP 帳號的密碼歸目錄管；本地密碼欄位只是隨機雜湊，一律不接受。
        # 仍走一次假比對，讓耗時與一般帳號一致（不洩漏帳號的認證來源）。
        verify_password(password, DUMMY_HASH)
        return None
    verified, updated_password_hash = verify_password(password, db_user.hashed_password)
    if not verified:
        return None
    if updated_password_hash:
        db_user.hashed_password = updated_password_hash
        session.add(db_user)
        session.commit()
        session.refresh(db_user)
    return db_user
