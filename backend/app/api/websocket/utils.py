import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import UUID

import websockets
from fastapi import WebSocket
from sqlmodel import Session
from starlette.websockets import WebSocketState

from app.core.request_context import (
    RequestContext,
    get_request_context,
    resolve_language,
    set_request_context,
)
from app.exceptions import AppError
from app.models import User

logger = logging.getLogger(__name__)


async def pump_upstream_to_client(
    pve_websocket: Any, websocket: WebSocket, disconnect: asyncio.Event
) -> None:
    """把 Proxmox 端訊息原樣轉給瀏覽器；任一端結束就設 disconnect。"""
    try:
        async for message in pve_websocket:
            if disconnect.is_set():
                break
            try:
                if isinstance(message, bytes):
                    await websocket.send_bytes(message)
                else:
                    await websocket.send_text(message)
            except Exception:
                break
    except websockets.exceptions.ConnectionClosed:
        # PVE 端正常關閉連線
        pass
    except Exception as e:
        logger.error(f"Error forwarding from Proxmox: {e}")
    finally:
        disconnect.set()


async def run_until_first_done(*coroutines: Coroutine[Any, Any, None]) -> None:
    """同時跑雙向轉發；任一方向結束就取消其餘（取消屬預期行為）。"""
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass  # 取消是預期結果，不需記錄


async def safe_close_websocket(
    websocket: WebSocket,
    *,
    code: int,
    reason: str = "",
) -> None:
    """Close a WebSocket without raising if it is already closed/closing."""
    if (
        websocket.application_state == WebSocketState.DISCONNECTED
        or websocket.client_state == WebSocketState.DISCONNECTED
    ):
        return
    try:
        await websocket.close(code=code, reason=reason)
    except RuntimeError as exc:
        # starlette: 'Cannot call "send" once a close message has been sent.'
        # uvicorn: "Unexpected ASGI message 'websocket.close', after sending
        #          'websocket.close' or response already completed."
        message = str(exc)
        if (
            "close message has been sent" not in message
            and "Unexpected ASGI message 'websocket.close'" not in message
        ):
            raise
    except AttributeError as exc:
        # uvicorn + websockets can raise this while closing a failed handshake.
        if "transfer_data_task" not in str(exc):
            raise


def apply_ws_language(websocket: WebSocket) -> None:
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


def fetch_valid_user(
    session: Session, user_id: UUID, token_version: int | None
) -> User | None:
    """重查使用者：被刪除、停用、token 被撤銷（改密碼／重設 2FA）或被要求
    強制 2FA 卻尚未綁定時回 None。

    只做查詢與判定，不處理 ``expire_all``／``rollback``：重用既有 session
    的呼叫端（如 jobs 每輪輪詢）自行負責，開新 session 的呼叫端在
    ``finally`` 關閉交易。``token_version`` 為 None 時不比對版本。
    """
    user = session.get(User, user_id)
    if (
        user is None
        or not user.is_active
        or (token_version is not None and user.token_version != token_version)
        or (user.totp_required and not user.totp_enabled)
    ):
        return None
    return user


def console_still_authorized(
    user_id: Any,
    token_version: int | None,
    vmid: int,
    *,
    session_factory: Callable[..., Any],
    engine: Any,
    require_console_access: Callable[..., Any],
) -> bool:
    """用新的 DB session 重查使用者與主控台權限。

    使用者被刪除、停用、token 被撤銷（改密碼／重設 2FA）、被要求強制 2FA
    卻尚未綁定，或主控台權限檢查不通過時回 False。資料庫等非權限例外
    往外拋，由呼叫端記錄並下一輪再查，不可直接關線。

    ``session_factory``／``engine``／``require_console_access`` 由呼叫端模組
    傳入，讓各模組既有的替換點（測試替換模組裡的 ``Session`` 與權限檢查）
    仍生效。
    """
    with session_factory(engine) as session:
        try:
            user = fetch_valid_user(session, user_id, token_version)
            if user is None:
                return False
            try:
                require_console_access(session=session, user=user, vmid=vmid)
            except AppError:
                return False
            return True
        finally:
            session.rollback()


async def console_revalidation_watchdog(
    websocket: WebSocket,
    *,
    user_id: Any,
    token_version: int | None,
    vmid: int,
    check: Callable[..., bool],
    interval_seconds: float,
    log: logging.Logger,
    failure_message: str,
    closed_message: str,
) -> None:
    """定期重驗證主控台連線；不通過就以 1008 關閉。

    ``check`` 傳入各模組的權限重查函式，``interval_seconds`` 與日誌訊息
    亦由呼叫端模組給定，維持各端點原本的檢查間隔與日誌文字。
    """
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            authorized = await asyncio.to_thread(check, user_id, token_version, vmid)
        except Exception:
            log.exception(failure_message, vmid)
            continue
        if not authorized:
            log.info(closed_message, vmid)
            await safe_close_websocket(websocket, code=1008, reason="Permission denied")
            return
