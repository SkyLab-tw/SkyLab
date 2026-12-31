import asyncio
import contextlib
import logging
from typing import Any

from fastapi import WebSocket
from sqlmodel import Session

from app.api.deps.auth import get_ws_current_user
from app.api.websocket.utils import safe_close_websocket
from app.core.db import engine, run_db_in_threadpool
from app.core.request_context import (
    RequestContext,
    get_request_context,
    resolve_language,
    set_request_context,
)
from app.exceptions import AppError
from app.models import User
from app.services.resource.access import require_resource_console_access
from app.services.resource.terminal_session_manager import (
    DetachReason,
    TerminalUpstreamError,
    terminal_session_manager,
)

logger = logging.getLogger(__name__)

# 長連線定期重驗證的間隔：帳號停用、token 撤銷或分享被移除後，
# 最多這麼久就會關閉已開著的終端機連線，不用等使用者自己離開。
_REVALIDATION_INTERVAL_SECONDS = 30.0


def _apply_ws_language(websocket: WebSocket) -> None:
    """網址帶 ``lang`` 時優先採用前端選的介面語言，而不是瀏覽器的 Accept-Language。

    瀏覽器 WebSocket 不能自訂標頭；前端在連線網址帶上 ``i18n.language``，
    這裡覆寫上下文後，後續的 ``t()``（關閉原因、權限訊息）才會用使用者選的語言。
    沒帶 ``lang``（舊版前端）時維持原本的瀏覽器語言行為。
    """
    params = getattr(websocket, "query_params", None) or {}
    lang = params.get("lang") if hasattr(params, "get") else None
    if not lang:
        return
    current = get_request_context()
    set_request_context(
        RequestContext(
            ip_address=current.ip_address,
            user_agent=current.user_agent,
            language=resolve_language(lang),
            request_id=current.request_id,
        )
    )


def _console_still_authorized(
    user_id: Any, token_version: int | None, vmid: int
) -> bool:
    """用新的 DB session 重查使用者與主控台權限（比照 jobs 的每輪重查）。

    使用者被刪除、停用、token 被撤銷（改密碼／重設 2FA）、被要求強制 2FA
    卻尚未綁定，或 ``require_resource_console_access`` 不通過時回 False。
    資料庫等非權限例外往外拋，由呼叫端記錄並下一輪再查，不可直接關線。
    """
    with Session(engine) as session:
        try:
            user = session.get(User, user_id)
            if (
                user is None
                or not user.is_active
                or (token_version is not None and user.token_version != token_version)
                or (user.totp_required and not user.totp_enabled)
            ):
                return False
            try:
                require_resource_console_access(session=session, user=user, vmid=vmid)
            except AppError:
                return False
            return True
        finally:
            session.rollback()


async def _revalidation_watchdog(
    websocket: WebSocket, *, user_id: Any, token_version: int | None, vmid: int
) -> None:
    """定期重驗證；不通過就以 1008 關閉，讓 ``attach`` 的讀取迴圈跟著結束。"""
    while True:
        await asyncio.sleep(_REVALIDATION_INTERVAL_SECONDS)
        try:
            authorized = await asyncio.to_thread(
                _console_still_authorized, user_id, token_version, vmid
            )
        except Exception:
            logger.exception("Terminal revalidation failed for LXC %s", vmid)
            continue
        if not authorized:
            logger.info(
                "Terminal connection for LXC %s closed: user is no longer authorized",
                vmid,
            )
            await safe_close_websocket(websocket, code=1008, reason="Permission denied")
            return


async def terminal_proxy(
    websocket: WebSocket, vmid: int, token: str, events: bool = False
) -> None:
    """LXC 終端機的 WebSocket 端點。

    驗證權限後把瀏覽器接進那台機器共用的終端工作階段：上游連線、輸出的保留與重播、
    多人同時觀看都由 ``terminal_session_manager`` 處理。``events`` 是用戶端聲明自己
    看得懂文字訊框的控制事件（目前只有終端大小），沒聲明的只會收到終端輸出。
    """
    _apply_ws_language(websocket)
    # Authenticate user and check ownership before accepting
    user, session = await get_ws_current_user(websocket, token=token)

    def authorize() -> None:
        try:
            require_resource_console_access(session=session, user=user, vmid=vmid)
        finally:
            session.close()

    try:
        await run_db_in_threadpool(authorize)
    except Exception as exc:
        # 沒有權限是預期結果；DB 斷線等其他例外一樣拒絕連線，但要留紀錄，
        # 不能讓真正的故障看起來只是「沒有權限」
        if not isinstance(exc, AppError):
            logger.exception("Terminal permission check failed for vmid %s", vmid)
        await safe_close_websocket(websocket, code=1008, reason="Permission denied")
        return

    await websocket.accept()
    logger.info("Terminal connection for LXC %s by user %s", vmid, user.email)

    watchdog = asyncio.create_task(
        _revalidation_watchdog(
            websocket,
            user_id=user.id,
            token_version=getattr(user, "token_version", None),
            vmid=vmid,
        )
    )
    try:
        reason = await terminal_session_manager.attach(vmid, websocket, events=events)
    except TerminalUpstreamError as exc:
        await safe_close_websocket(websocket, code=1008, reason=exc.reason)
        return
    except Exception:
        logger.exception("Terminal session for LXC %s failed", vmid)
        await safe_close_websocket(websocket, code=1011, reason="Internal server error")
        return
    finally:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
        logger.info("Terminal connection closed for LXC %s", vmid)

    if reason is DetachReason.session_ended:
        # 機器那一端結束了（容器關機、保留時間到、後端關閉）
        await safe_close_websocket(websocket, code=1000, reason="Session ended")
    elif reason is DetachReason.too_slow:
        await safe_close_websocket(websocket, code=1013, reason="Client too slow")
