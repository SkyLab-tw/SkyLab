"""依路徑限制 HTTP 請求內容的大小。

FastAPI 會先把整份 body 收完並解析，才執行登入檢查、限流與 Turnstile，所以上限
一定要在讀取當下就擋，不能靠路由的 dependencies。各路由自己的檔案大小檢查照舊，
這裡只擋「還沒輪到路由檢查就已經收進來」的量。

本檔是各路徑上限的單一來源；``nginx/default.conf.template`` 的
``client_max_body_size`` 要跟這裡一致（``tests/test_request_body_limit.py`` 會比對）。
新增上傳檔案的端點時兩邊都要加，否則大檔會被預設上限擋下。
"""

import re
from typing import NamedTuple

import jwt
from fastapi import HTTPException, status
from fastapi.security.utils import get_authorization_scheme_param
from jwt.exceptions import InvalidTokenError
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core import security
from app.core.config import settings
from app.core.i18n import t

_KIB = 1024
_MIB = 1024 * _KIB

# 沒帶登入 token 的請求：免登入的端點（登入、註冊、重設密碼、安裝精靈）都只收幾 KB
ANONYMOUS_MAX_BYTES = 64 * _KIB
# 一般 JSON，以及 1 MiB 以內的名單 CSV
DEFAULT_MAX_BYTES = 2 * _MIB
# multipart 的分隔線、標頭與檔名
_MULTIPART_OVERHEAD = 1 * _MIB


class _PathLimit(NamedTuple):
    path: re.Pattern[str]
    max_bytes: int
    # True：上傳檔案的端點，只對登入者送的 multipart/form-data 放寬。
    # False：路由通過驗證之後才自己讀 body（read_limited_body），不分內容類型。
    upload: bool


def _path(pattern: str) -> re.Pattern[str]:
    return re.compile(re.escape(settings.API_V1_STR) + pattern)


_PATH_LIMITS = (
    # 頭像 2 MB
    _PathLimit(_path(r"/users/me/avatar"), 2 * _MIB + _MULTIPART_OVERHEAD, True),
    # 範本附件 50 MB
    _PathLimit(
        _path(r"/templates/[^/]+/attachments"), 50 * _MIB + _MULTIPART_OVERHEAD, True
    ),
    # 教學環境文件 50 MB
    _PathLimit(
        _path(r"/course-environments/[^/]+/files"),
        50 * _MIB + _MULTIPART_OVERHEAD,
        True,
    ),
    # 班級每週教材 100 MB
    _PathLimit(
        _path(r"/teaching-classes/[^/]+/weeks/[^/]+/files"),
        100 * _MIB + _MULTIPART_OVERHEAD,
        True,
    ),
    # AI 導師附件：system-ai.json 的 teacher_judge.max_upload_size_mb（10 MB），調大時要一起改
    _PathLimit(
        _path(r"/teaching-classes/[^/]+/judge/sessions/[^/]+/attachments"),
        10 * _MIB + _MULTIPART_OVERHEAD,
        True,
    ),
    # 使用者回饋：3 張附圖、每張 5 MB
    _PathLimit(_path(r"/feedback(/.*)?"), 15 * _MIB + _MULTIPART_OVERHEAD, True),
    # AI API 轉送：可能帶 base64 圖片或長對話。這裡是天花板，實際上限是
    # AI_API_MAX_REQUEST_BODY_BYTES（驗證金鑰後才讀，超過時回 OpenAI 格式的 413）
    _PathLimit(_path(r"/ai-proxy(/.*)?"), 16 * _MIB, False),
    # AI API 金鑰申請與管理（request_body.CONTROL_PLANE_JSON_MAX_BYTES）
    _PathLimit(_path(r"/ai-api(/.*)?"), 16 * _KIB, False),
)


def body_limit(path: str, content_type: str | None) -> tuple[int, bool]:
    """回傳（位元組上限，超過 ``ANONYMOUS_MAX_BYTES`` 時要不要先有登入 token）。"""
    for rule in _PATH_LIMITS:
        if not rule.path.fullmatch(path):
            continue
        if not rule.upload:
            return rule.max_bytes, False
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        if media_type == "multipart/form-data":
            return rule.max_bytes, True
        break
    return DEFAULT_MAX_BYTES, True


def _has_platform_token(headers: Headers) -> bool:
    """是不是平台簽發的 access token。

    只決定能不能送大的內容，不代替路由的身分驗證（停用、撤銷、權限仍由 deps 檢查）。
    過期的也算：上傳途中過期要照常走到 deps 回 401，前端才會續期後重送。
    """
    scheme, token = get_authorization_scheme_param(headers.get("authorization"))
    if scheme.lower() != "bearer":
        return False
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[security.ALGORITHM],
            options={"verify_exp": False},
        )
    except InvalidTokenError:
        return False
    return payload.get("type") == "access"


def _declared_length(headers: Headers) -> int | None:
    value = headers.get("content-length", "")
    # 不是數字就不採信，交給逐塊累計把關
    return int(value) if value.isascii() and value.isdigit() else None


class RequestBodyLimitMiddleware:
    """超過上限時讓讀取 body 的那一步直接失敗，不再往下收。

    只換掉 ``receive``：在路由讀 body 時丟 HTTPException，由 app 的例外處理器回應，
    所以錯誤格式、語言、CORS 都和其他錯誤一致，先驗證再讀 body 的路由也照原本的
    順序回 401。WebSocket 不經過這裡；回應開始之後不再檢查，不影響 SSE 串流。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        max_bytes, needs_token = body_limit(scope["path"], headers.get("content-type"))
        declared = _declared_length(headers)
        allowed = max_bytes
        # 宣告的長度本來就在免登入的上限內時，不必花時間驗 token
        if needs_token and (
            (declared is not None and declared <= ANONYMOUS_MAX_BYTES)
            or not _has_platform_token(headers)
        ):
            allowed = ANONYMOUS_MAX_BYTES
        # 宣告的長度已經超過就一個 byte 都不收；沒超過也不能只信宣告，照樣累計
        size = declared if declared is not None and declared > allowed else 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal size
            if response_started:
                # 串流回應用 receive 等斷線，這時收到的內容會直接丟掉
                return await receive()
            if size <= allowed:
                message = await receive()
                size += len(message.get("body", b""))
                if size <= allowed:
                    return message
            if size <= max_bytes and "authorization" in headers:
                # 帶了 token 但不是有效的：回 401 讓前端走續期／重新登入，不是檔案太大
                raise HTTPException(
                    status.HTTP_401_UNAUTHORIZED, detail=t("auth.invalid_credentials")
                )
            raise HTTPException(413, detail=t("error.request_body_too_large"))

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            response_started = True
            await send(message)

        await self.app(scope, limited_receive, tracking_send)


__all__ = [
    "ANONYMOUS_MAX_BYTES",
    "DEFAULT_MAX_BYTES",
    "RequestBodyLimitMiddleware",
    "body_limit",
]
