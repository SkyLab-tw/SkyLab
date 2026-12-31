"""Web Push 訂閱 API：任何登入使用者管理自己的瀏覽器推播訂閱。"""

import ipaddress
import logging
import socket
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import CurrentUser, SessionDep
from app.api.deps.rate_limit import rate_limit_by_user
from app.core.i18n import get_current_language, t
from app.exceptions import BadRequestError
from app.repositories import push as push_repo
from app.schemas.push import (
    PushSendResult,
    PushSubscriptionCreate,
    PushSubscriptionDelete,
    PushSubscriptionPublic,
    VapidPublicKeyResponse,
)
from app.services.notification import web_push_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/push", tags=["push"])

# 每位使用者最多保留的推播訂閱數：一個帳號塞入大量假 endpoint
# 會讓排程對每筆逐一解析與送出，拖慢其他使用者的推播。
# 超過上限時刪掉 last_seen_at 最舊的（剛存的那筆永遠保留）。
MAX_SUBSCRIPTIONS_PER_USER = 10


def _prune_excess_subscriptions(
    session: SessionDep, *, user_id, keep_id
) -> None:
    """把使用者的訂閱數壓回上限以內，刪最舊的（剛存的那筆除外）。"""
    subscriptions = list(
        push_repo.list_subscriptions_for_user(session=session, user_id=user_id)
    )
    excess = len(subscriptions) - MAX_SUBSCRIPTIONS_PER_USER
    if excess <= 0:
        return
    candidates = [sub for sub in subscriptions if sub.id != keep_id]
    candidates.sort(
        key=lambda sub: sub.last_seen_at
        or datetime.min.replace(tzinfo=timezone.utc)
    )
    for stale in candidates[:excess]:
        push_repo.delete_subscription(session=session, subscription=stale)


def _resolves_to_internal_address(endpoint: str) -> bool:
    """endpoint 的主機名稱「此刻」解析後是否落在非公網位址。

    這只是訂閱當下的提早拒絕：``10.0.0.5.nip.io``、內網 DNS 名稱這類主機名稱
    要實際解析才看得出指向內網，這裡先擋掉明顯的情況，讓使用者立刻看到錯誤。
    它不是 SSRF 的防線——DNS 之後可以改指向內網（DNS rebinding），解析失敗的
    名稱也可能之後才生效，而且舊的訂閱從沒經過這個檢查。真正的防線必須在
    推播實際送出前執行（``app.schemas.push`` 的推播服務網域白名單，由
    ``web_push_service`` 在每次送出前重新套用）。因此解析失敗在這裡放行，
    交給送出前的檢查處理，免得一次 DNS 暫時失敗就讓正常的訂閱失敗。
    """
    host = urlsplit(endpoint).hostname
    if not host:
        return True
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        logger.info("Push endpoint host %s did not resolve at subscribe time", host)
        return False
    for info in infos:
        raw = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return True
        if not addr.is_global or addr.is_multicast:
            return True
    return False


@router.get("/vapid-public-key", response_model=VapidPublicKeyResponse)
def get_vapid_public_key(session: SessionDep, _: CurrentUser) -> VapidPublicKeyResponse:
    """前端訂閱推播所需的 applicationServerKey；後端缺 pywebpush 時回 enabled=false。"""
    if not web_push_service.is_available():
        return VapidPublicKeyResponse(enabled=False, public_key=None)
    config = push_repo.get_web_push_config(session=session)
    return VapidPublicKeyResponse(enabled=True, public_key=config.vapid_public_key)


@router.post(
    "/subscriptions",
    response_model=PushSubscriptionPublic,
    dependencies=[
        Depends(
            rate_limit_by_user(
                scope="push-subscribe", limit=30, window_seconds=60
            )
        )
    ],
)
def save_subscription(
    session: SessionDep, current_user: CurrentUser, body: PushSubscriptionCreate
) -> PushSubscriptionPublic:
    """儲存（或更新）這個瀏覽器的推播訂閱；同一 endpoint 換帳號登入會改歸屬。"""
    if _resolves_to_internal_address(body.endpoint):
        raise BadRequestError(t("push.endpoint_not_allowed"))
    language = web_push_service.normalize_language(
        body.language or get_current_language()
    )
    subscription = push_repo.upsert_subscription(
        session=session,
        user_id=current_user.id,
        endpoint=body.endpoint,
        p256dh=body.keys.p256dh,
        auth=body.keys.auth,
        user_agent=body.user_agent,
        language=language,
    )
    _prune_excess_subscriptions(
        session, user_id=current_user.id, keep_id=subscription.id
    )
    return PushSubscriptionPublic(
        id=subscription.id,
        endpoint=subscription.endpoint,
        language=subscription.language,
    )


@router.delete("/subscriptions", status_code=status.HTTP_204_NO_CONTENT)
def remove_subscription(
    session: SessionDep, current_user: CurrentUser, body: PushSubscriptionDelete
) -> Response:
    """退訂：只能刪自己的；別人的或不存在的 endpoint 一律當作已不存在。"""
    subscription = push_repo.get_subscription_by_endpoint(
        session=session, endpoint=body.endpoint
    )
    if subscription is not None and subscription.user_id == current_user.id:
        push_repo.delete_subscription(session=session, subscription=subscription)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/test",
    response_model=PushSendResult,
    # 每次呼叫都會對外送出真實推播；不節流等於拿自己的訂閱當發信機器
    dependencies=[
        Depends(rate_limit_by_user(scope="push-test", limit=5, window_seconds=60))
    ],
)
def send_test_push(session: SessionDep, current_user: CurrentUser) -> PushSendResult:
    """對目前使用者的所有訂閱發一則測試通知，驗證整條推播鏈。"""
    report = web_push_service.send_test(session=session, user=current_user)
    return PushSendResult(sent=report.sent, removed=report.removed)
