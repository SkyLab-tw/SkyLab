import time
import uuid
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from app.api.deps import (
    AdminUser,
    CurrentUser,
    SessionDep,
    enforce_account_rate_limit,
    get_current_active_superuser,
    rate_limit_by_ip,
    rate_limit_by_network_and_global,
    rate_limit_by_user,
    require_turnstile,
)
from app.api.request_body import limited_json_openapi, parse_limited_json
from app.core.config import settings
from app.core.i18n import t
from app.models import AuditAction, User
from app.schemas import (
    Message,
    TotpCodeRequest,
    TotpSetupPublic,
    TotpStatusPublic,
    UpdatePassword,
    UserCreate,
    UserPublic,
    UserRegister,
    UsersPublic,
    UserUpdate,
    UserUpdateMe,
)
from app.schemas.monitoring import LoginPreflight
from app.schemas.registration import RegistrationPolicyPublic, RegistrationPolicyUpdate
from app.schemas.user import EmailChangeConfirm, EmailChangeRequest, SignupConfirm
from app.services.monitoring import preflight_service
from app.services.user import (
    audit_service,
    avatar_service,
    registration_policy_service,
    totp_service,
    user_service,
)
from app.utils.image_type import IMAGE_EXTENSIONS, sniff_image_content_type

router = APIRouter(prefix="/users", tags=["users"])


@router.get(
    "/registration-policy",
    response_model=RegistrationPolicyPublic,
    dependencies=[Depends(get_current_active_superuser)],
)
def read_registration_policy(session: SessionDep) -> Any:
    return registration_policy_service.get_policy(session)


@router.put(
    "/registration-policy",
    response_model=RegistrationPolicyPublic,
    dependencies=[Depends(get_current_active_superuser)],
)
def write_registration_policy(
    session: SessionDep, body: RegistrationPolicyUpdate, current_user: AdminUser
) -> Any:
    # 先把資料庫存的舊值快照下來：update_policy 會改寫同一列，事後再讀就
    # 拿不到舊值；用 get_policy 會把前提不成立時遮罩成關閉的 signup_enabled
    # 當成舊值，稽核就看不到存檔值與新值的實際差異。
    before = registration_policy_service.get_stored_policy(session)
    before_values = {
        key: getattr(before, key)
        for key in (
            "signup_enabled",
            "approval_required",
            "google_signup_enabled",
            "student_email_domain",
        )
    }
    policy = registration_policy_service.update_policy(
        session,
        signup_enabled=body.signup_enabled,
        approval_required=body.approval_required,
        google_signup_enabled=body.google_signup_enabled,
        student_email_domain=body.student_email_domain,
    )
    changes = ", ".join(
        f"{key}: {before_values[key]} -> {getattr(policy, key)}"
        for key in before_values
        if before_values[key] != getattr(policy, key)
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.config_update,
        details="Updated registration policy" + (f" ({changes})" if changes else ""),
    )
    # 回應要和 GET 一樣是實際生效值：前提不成立時存檔值仍是開啟，
    # get_policy 會遮罩成關閉，前端直接用回應寫快取，否則畫面會顯示錯誤的狀態。
    return registration_policy_service.get_policy(session)


@router.get(
    "/pending-registrations",
    response_model=UsersPublic,
    dependencies=[Depends(get_current_active_superuser)],
)
def read_pending_registrations(session: SessionDep) -> Any:
    return user_service.list_pending_registrations(session=session)


@router.post(
    "/{user_id}/registration/approve",
    response_model=UserPublic,
    dependencies=[Depends(get_current_active_superuser)],
)
def approve_registration(user_id: uuid.UUID, session: SessionDep, current_user: CurrentUser) -> Any:
    return user_service.review_registration(
        session=session, user_id=user_id, actor=current_user, approve=True
    )


@router.post(
    "/{user_id}/registration/reject",
    response_model=UserPublic,
    dependencies=[Depends(get_current_active_superuser)],
)
def reject_registration(user_id: uuid.UUID, session: SessionDep, current_user: CurrentUser) -> Any:
    return user_service.review_registration(
        session=session, user_id=user_id, actor=current_user, approve=False
    )

_SIGNUP_RATE_LIMIT = Depends(
    rate_limit_by_ip(
        scope="signup",
        limit=settings.SIGNUP_RATE_LIMIT_PER_IP,
        window_seconds=60,
    )
)
_SIGNUP_TURNSTILE = Depends(require_turnstile("signup"))
_SIGNUP_CAPACITY_LIMIT = Depends(
    rate_limit_by_network_and_global(
        scope="signup",
        subnet_limit=settings.SIGNUP_RATE_LIMIT_PER_SUBNET,
        global_limit=settings.SIGNUP_RATE_LIMIT_GLOBAL,
        window_seconds=60,
    )
)
# 換信箱要驗目前密碼（已啟用兩步驟驗證還要驗驗證碼）：比照改密碼依帳號
# 每 15 分鐘 5 次，不節流的話拿到登入狀態的人可以暴力猜密碼
_EMAIL_CHANGE_RATE_LIMIT = Depends(
    rate_limit_by_user(scope="email-change", limit=5, window_seconds=15 * 60)
)
_EMAIL_VERIFY_RATE_LIMIT = Depends(
    rate_limit_by_ip(scope="email-verify", limit=30, window_seconds=60)
)
# 停用兩步驟驗證只靠一組 6 位數驗證碼把關；不節流的話，拿到登入狀態的人就能
# 暴力猜碼把 2FA 關掉（登入端的驗證碼另有依帳號的失敗鎖定，見 login.py）
_TOTP_DISABLE_RATE_LIMIT = Depends(
    rate_limit_by_user(scope="totp-disable", limit=5, window_seconds=15 * 60)
)
# 改密碼要先驗目前密碼：不節流的話，拿到登入狀態（例如沒登出的教室電腦）的人
# 就能暴力猜出原密碼。依帳號計次，不受同一個校園 NAT 出口的其他人影響
_PASSWORD_CHANGE_RATE_LIMIT = Depends(
    rate_limit_by_user(scope="password-change", limit=5, window_seconds=15 * 60)
)



@router.get(
    "/",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UsersPublic,
)
def read_users(
    session: SessionDep,
    # 負值會讓 PostgreSQL OFFSET/LIMIT 報錯（500）；上限須 ≥ 前端分頁的 200
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> Any:
    return user_service.list_users(session=session, skip=skip, limit=limit)


@router.post(
    "/", dependencies=[Depends(get_current_active_superuser)], response_model=UserPublic
)
def create_user(
    *, session: SessionDep, current_user: CurrentUser, user_in: UserCreate
) -> Any:
    return user_service.create_user(
        session=session, user_in=user_in, current_user_id=current_user.id
    )


def _avatar_url_points_here(user_id: uuid.UUID, avatar_url: str | None) -> bool:
    """頭像網址是否指向本服務的頭像端點（上傳時寫入的格式，含 ``?v=`` 快取破除）。"""
    if not avatar_url:
        return False
    return (
        avatar_url.split("?", 1)[0]
        == f"{settings.API_V1_STR}/users/{user_id}/avatar"
    )


def _discard_local_avatar_if_detached(user: User) -> None:
    """頭像網址已不再指向本服務頭像端點時，刪掉磁碟上殘留的舊檔。

    service 寫入成功才會呼叫這裡；呼叫端已提交，不必再管交易。
    """
    if not _avatar_url_points_here(user.id, user.avatar_url):
        avatar_service.delete_avatar_files(user.id)


@router.patch("/me", response_model=UserPublic)
def update_user_me(
    *, session: SessionDep, user_in: UserUpdateMe, current_user: CurrentUser
) -> Any:
    updated = user_service.update_me(
        session=session, user_in=user_in, current_user=current_user
    )
    _discard_local_avatar_if_detached(updated)
    return updated


@router.post(
    "/me/email-change", response_model=Message, dependencies=[_EMAIL_CHANGE_RATE_LIMIT]
)
def request_email_change_me(
    *, session: SessionDep, body: EmailChangeRequest, current_user: CurrentUser
) -> Message:
    user_service.request_email_change(
        session=session,
        current_user=current_user,
        email=str(body.email),
        current_password=body.current_password,
        totp_code=body.totp_code,
    )
    return Message(message="Verification link sent")


@router.post(
    "/email-change/confirm",
    response_model=Message,
    dependencies=[_EMAIL_VERIFY_RATE_LIMIT],
)
def confirm_email_change_link(
    *, session: SessionDep, body: EmailChangeConfirm
) -> Message:
    user_service.confirm_email_change_from_link(session=session, token=body.token)
    return Message(message="Email verified")


@router.patch(
    "/me/password",
    response_model=Message,
    dependencies=[_PASSWORD_CHANGE_RATE_LIMIT],
)
def update_password_me(
    *, session: SessionDep, body: UpdatePassword, current_user: CurrentUser
) -> Any:
    user_service.update_password(
        session=session,
        current_password=body.current_password,
        new_password=body.new_password,
        current_user=current_user,
    )
    return Message(message="Password updated successfully")


@router.get("/me", response_model=UserPublic)
def read_user_me(current_user: CurrentUser) -> Any:
    me = UserPublic.model_validate(current_user)
    # 管理員要求此帳號啟用 2FA 但尚未綁定：前端只顯示綁定畫面
    me.totp_setup_required = (
        current_user.totp_required and not current_user.totp_enabled
    )
    return me


@router.post("/me/user-guides/{guide_id}/seen", response_model=UserPublic)
def mark_user_guide_seen_me(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    guide_id: Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,63}$")],
) -> Any:
    return user_service.mark_user_guide_seen(
        session=session,
        current_user=current_user,
        guide_id=guide_id,
    )


@router.post("/me/onboarding/complete", response_model=UserPublic)
def complete_onboarding_me(*, session: SessionDep, current_user: CurrentUser) -> Any:
    """首次登入引導精靈走完或略過：之後登入不再顯示引導畫面。"""
    return user_service.complete_onboarding(session=session, current_user=current_user)


@router.get("/me/preflight", response_model=LoginPreflight)
async def read_login_preflight_me(
    current_user: CurrentUser, refresh: bool = False
) -> Any:
    """登入後的服務檢查：DB、Redis、worker、PVE、Gateway、AI 是否正常。

    學生／老師只拿到每項成敗（前端顯示包裝過的文案），管理員才有元件名稱與錯誤
    細節；``refresh`` 只對管理員有效。結果全站共用快取數秒，避免一整班同時登入時
    每人各打一次 PVE／Gateway。
    """
    return await preflight_service.preflight_for_async(current_user, refresh=refresh)


# ── 兩步驟驗證（TOTP，可綁定 Google Authenticator） ──


@router.post("/me/totp/setup", response_model=TotpSetupPublic)
def setup_totp_me(*, session: SessionDep, current_user: CurrentUser) -> Any:
    """產生金鑰與 otpauth URI（待確認狀態；確認前登入不會要求驗證碼）。"""
    return totp_service.begin_setup(session=session, user=current_user)


@router.post("/me/totp/confirm", response_model=TotpStatusPublic)
def confirm_totp_me(
    *, session: SessionDep, body: TotpCodeRequest, current_user: CurrentUser
) -> Any:
    """用 Authenticator 產生的驗證碼確認綁定，正式啟用。"""
    totp_service.confirm_setup(session=session, user=current_user, code=body.code)
    return TotpStatusPublic(totp_enabled=True)


@router.post(
    "/me/totp/disable",
    response_model=TotpStatusPublic,
    dependencies=[_TOTP_DISABLE_RATE_LIMIT],
)
def disable_totp_me(
    *, session: SessionDep, body: TotpCodeRequest, current_user: CurrentUser
) -> Any:
    """停用兩步驟驗證（需一組目前有效的驗證碼）。"""
    totp_service.disable(session=session, user=current_user, code=body.code)
    return TotpStatusPublic(totp_enabled=False)


@router.post("/me/avatar", response_model=UserPublic)
async def upload_avatar_me(
    session: SessionDep, current_user: CurrentUser, file: UploadFile = File(...)
) -> Any:
    """上傳頭像圖片，存檔後把 avatar_url 指向本服務的頭像端點。"""
    # 邊讀邊檢查大小，超過上限立即中止，避免先把整個檔案讀進記憶體
    buffer = bytearray()
    while chunk := await file.read(64 * 1024):
        buffer.extend(chunk)
        if len(buffer) > avatar_service.AVATAR_MAX_BYTES:
            raise HTTPException(status_code=400, detail=t("users.avatarTooLarge"))
    data = bytes(buffer)
    # 不相信上傳端自稱的 Content-Type：依檔頭判斷，副檔名也用判定出來的類型
    sniffed = sniff_image_content_type(data)
    if sniffed is None:
        raise HTTPException(status_code=400, detail=t("users.avatarUnsupportedFormat"))
    ext = IMAGE_EXTENSIONS[sniffed]

    # 檔案 I/O 與同步 DB commit 都丟到 worker thread，不佔住 event loop
    await run_in_threadpool(avatar_service.store_avatar, current_user.id, ext, data)

    # v= 時間戳讓 <img> 換圖時不吃瀏覽器快取
    avatar_url = (
        f"{settings.API_V1_STR}/users/{current_user.id}/avatar?v={int(time.time())}"
    )
    return await run_in_threadpool(
        user_service.update_me,
        session=session,
        user_in=UserUpdateMe(avatar_url=avatar_url),
        current_user=current_user,
    )


@router.get("/{user_id}/avatar")
def get_user_avatar(user_id: uuid.UUID, session: SessionDep) -> FileResponse:
    """頭像檔案。<img> 標籤無法帶 Authorization header，因此不做驗證；
    user_id 由路由強制為 UUID，不會有路徑穿越問題。帳號已刪除時一律 404
    （涵蓋刪除前殘留的舊檔）。"""
    path = avatar_service.find_avatar(user_id)
    user = session.get(User, user_id)
    # 頭像網址已改成外部網址或清空時，殘留的舊檔也不再提供下載
    if (
        path is None
        or user is None
        or user.deleted_at is not None
        or not _avatar_url_points_here(user_id, user.avatar_url)
    ):
        raise HTTPException(status_code=404, detail="Avatar not found")
    return FileResponse(path)


@router.delete("/me", response_model=Message)
def delete_user_me(session: SessionDep, current_user: CurrentUser) -> Any:
    # 頭像檔留到帳號離開資源回收桶才刪（30 天內還原要拿得回來）；
    # 這段期間頭像端點對已刪除的帳號一律回 404
    user_service.delete_me(session=session, current_user=current_user)
    return Message(message="User deleted successfully")


@router.post(
    "/signup",
    response_model=UserPublic,
    # 先限流再呼叫 Turnstile；超額請求不應繼續消耗外部驗證資源。
    # 全站 budget 放在 Turnstile 後，無效 token 不能惡意用完全校額度。
    dependencies=[
        _SIGNUP_RATE_LIMIT,
        _SIGNUP_TURNSTILE,
        _SIGNUP_CAPACITY_LIMIT,
    ],
    openapi_extra=limited_json_openapi(UserRegister),
)
async def register_user(request: Request, session: SessionDep) -> Any:
    user_in = await parse_limited_json(request, UserRegister)
    await enforce_account_rate_limit(
        scope="signup-mail",
        account=str(user_in.email),
        limit=3,
        window_seconds=3600,
    )
    # Argon2 與同步 DB transaction 留在 worker thread，不阻塞 event loop。
    return await run_in_threadpool(
        user_service.register_user, session=session, user_in=user_in
    )


@router.post(
    "/signup/confirm", response_model=Message, dependencies=[_EMAIL_VERIFY_RATE_LIMIT]
)
def confirm_signup(*, session: SessionDep, body: SignupConfirm) -> Message:
    status = user_service.confirm_signup(
        session=session, token=body.token, password=body.password
    )
    return Message(message=status)


@router.get("/{user_id}", response_model=UserPublic)
def read_user_by_id(
    user_id: uuid.UUID, session: SessionDep, current_user: CurrentUser
) -> Any:
    return user_service.get_user_by_id(
        session=session, user_id=user_id, current_user=current_user
    )


@router.patch(
    "/{user_id}",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UserPublic,
)
def update_user(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    user_id: uuid.UUID,
    user_in: UserUpdate,
) -> Any:
    updated = user_service.update_user(
        session=session,
        user_id=user_id,
        user_in=user_in,
        current_user_id=current_user.id,
    )
    _discard_local_avatar_if_detached(updated)
    return updated


@router.delete("/{user_id}", dependencies=[Depends(get_current_active_superuser)])
def delete_user(
    session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID
) -> Message:
    user_service.delete_user(
        session=session, user_id=user_id, current_user=current_user
    )
    return Message(message="User deleted successfully")


@router.delete(
    "/{user_id}/totp",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=TotpStatusPublic,
)
def reset_user_totp(
    session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID
) -> Any:
    """管理員解除某使用者的兩步驟驗證（手機遺失救援；對方需重新登入）。"""
    totp_service.admin_reset(session=session, user_id=user_id, actor=current_user)
    return TotpStatusPublic(totp_enabled=False)
