import logging

from fastapi import WebSocket

from app.api.deps.auth import get_ws_current_user
from app.api.websocket.utils import safe_close_websocket
from app.core.db import run_db_in_threadpool
from app.exceptions import AppError
from app.services.resource.access import require_resource_console_access
from app.services.resource.terminal_session_manager import (
    DetachReason,
    TerminalUpstreamError,
    terminal_session_manager,
)

logger = logging.getLogger(__name__)


async def terminal_proxy(
    websocket: WebSocket, vmid: int, token: str, events: bool = False
) -> None:
    """LXC 終端機的 WebSocket 端點。

    驗證權限後把瀏覽器接進那台機器共用的終端工作階段：上游連線、輸出的保留與重播、
    多人同時觀看都由 ``terminal_session_manager`` 處理。``events`` 是用戶端聲明自己
    看得懂文字訊框的控制事件（目前只有終端大小），沒聲明的只會收到終端輸出。
    """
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
        logger.info("Terminal connection closed for LXC %s", vmid)

    if reason is DetachReason.session_ended:
        # 機器那一端結束了（容器關機、保留時間到、後端關閉）
        await safe_close_websocket(websocket, code=1000, reason="Session ended")
    elif reason is DetachReason.too_slow:
        await safe_close_websocket(websocket, code=1013, reason="Client too slow")
