import asyncio
import contextlib
import logging
import uuid
from dataclasses import dataclass
from time import monotonic
from typing import Any

import websockets
from fastapi import WebSocket, WebSocketDisconnect
from sqlmodel import Session

from app.api.deps.auth import get_ws_current_user
from app.api.websocket.utils import (
    pump_upstream_to_client,
    run_until_first_done,
)
from app.api.websocket.utils import safe_close_websocket as _safe_close_websocket
from app.core.db import engine, run_db_in_threadpool
from app.core.request_context import (
    RequestContext,
    get_request_context,
    resolve_language,
    set_request_context,
)
from app.exceptions import AppError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import open_vncwebsocket
from app.infrastructure.vnc.messages import ConsoleInputFilter, RfbStreamError
from app.models import User
from app.services.classroom.vnc_session_manager import vnc_session_manager
from app.services.proxmox import proxmox_service
from app.services.resource.access import require_resource_console_access

logger = logging.getLogger(__name__)
# PVE 的 vncproxy 開好 port 後只等第一條連線、最多等 10 秒（qemu-server 的
# API2/Qemu.pm），之後這個 port 可能分給別台機器。舊版 PVE 分不出 port 屬於誰
# （近期所有票證的 VNC 有效密碼都一樣），所以過了這個時間、或已經連過一次，
# 就不可以再用記下的 port 連線。
_VNC_PORT_LIFETIME_SECONDS = 10.0
# 長連線定期重驗證的間隔：帳號停用、token 撤銷或分享被移除後，
# 最多這麼久就會關閉已開著的主控台連線，不用等使用者自己離開。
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
    """定期重驗證；不通過就以 1008 關閉，讓雙向轉發跟著結束。"""
    while True:
        await asyncio.sleep(_REVALIDATION_INTERVAL_SECONDS)
        try:
            authorized = await asyncio.to_thread(
                _console_still_authorized, user_id, token_version, vmid
            )
        except Exception:
            logger.exception("VNC revalidation failed for VM %s", vmid)
            continue
        if not authorized:
            logger.info(
                "VNC connection for VM %s closed: user is no longer authorized", vmid
            )
            await _safe_close_websocket(websocket, code=1008, reason="Permission denied")
            return


@dataclass(frozen=True)
class _VncSession:
    """平台向 PVE 申請到的一次主控台連線；port 只認這裡記下的，不採用瀏覽器帶來的。"""

    port: int | str
    pve_auth_cookie: str
    expires_at: float


# 鍵是（機器、票證、申請的使用者）。舊版 PVE 同一秒內替同一台機器簽的票證完全相同，
# 所以一個鍵可能對到好幾個 port，都屬於同一台機器，依申請順序取用。
_vnc_sessions: dict[tuple[int, str, uuid.UUID], list[_VncSession]] = {}


def register_vnc_session(
    vmid: int,
    vnc_ticket: str,
    *,
    user_id: uuid.UUID,
    port: int | str,
    pve_auth_cookie: str,
    requested_at: float,
) -> None:
    """記下 REST ``/console`` 申請到的 port，供接下來的 WebSocket 使用一次。

    ``requested_at`` 是送出 vncproxy 請求之前的 ``time.monotonic()``：PVE 從那之後
    才開始等待，以它起算不會高估 port 的有效時間。
    """
    _purge_expired_vnc_sessions()
    _vnc_sessions.setdefault((int(vmid), str(vnc_ticket), user_id), []).append(
        _VncSession(
            port=port,
            pve_auth_cookie=pve_auth_cookie,
            expires_at=requested_at + _VNC_PORT_LIFETIME_SECONDS,
        )
    )


def _take_vnc_session(
    vmid: int, vnc_ticket: str, user_id: uuid.UUID
) -> _VncSession | None:
    """取出並移除記下的連線；沒申請過、已用過、已過期或不是本人申請的都回 None。"""
    _purge_expired_vnc_sessions()
    key = (int(vmid), str(vnc_ticket), user_id)
    sessions = _vnc_sessions.get(key)
    if not sessions:
        return None
    session = sessions.pop(0)
    if not sessions:
        del _vnc_sessions[key]
    return session


def _purge_expired_vnc_sessions() -> None:
    now = monotonic()
    for key, sessions in list(_vnc_sessions.items()):
        alive = [session for session in sessions if session.expires_at > now]
        if alive:
            _vnc_sessions[key] = alive
        else:
            del _vnc_sessions[key]


async def vnc_proxy(
    websocket: WebSocket,
    vmid: int,
    token: str,
    vnc_ticket: str = "",
):
    """WebSocket proxy for VM VNC console access.

    When *vnc_ticket* is supplied (from the REST ``/console`` endpoint) the
    proxy connects to the port PVE returned together with that ticket, so the
    noVNC client can authenticate with the **same** ticket it already has. A
    ticket the platform did not issue to this user is rejected.
    Without a ticket the proxy creates a fresh one (fallback).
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
            logger.exception("VNC permission check failed for vmid %s", vmid)
        await _safe_close_websocket(websocket, code=1008, reason="Permission denied")
        return

    await websocket.accept()
    logger.info(f"VNC proxy connection for VM {vmid} by user {user.email}")

    pve_websocket = None

    try:
        # Find VM in cluster resources（先取得 node，後續認證與連線都要跟著
        # 該節點所屬的連線走）
        try:
            vm_info = await asyncio.to_thread(proxmox_service.find_resource, vmid)
        except NotFoundError:
            logger.error(f"VM {vmid} not found in cluster")
            await _safe_close_websocket(websocket, code=1008, reason="VM not found")
            return

        node = vm_info["node"]

        # Re-use the session opened by the REST endpoint when a ticket is given,
        # so the noVNC client authenticates with the same ticket. Either path
        # authenticates to PVE at most once.
        if vnc_ticket:
            vnc_session = _take_vnc_session(vmid, vnc_ticket, user.id)
            if vnc_session is None:
                logger.warning(
                    "VNC ticket for VM %s rejected for user %s: "
                    "unknown, expired or already used",
                    vmid,
                    user.id,
                )
                await _safe_close_websocket(
                    websocket, code=1008, reason="Console ticket expired"
                )
                return
        else:
            try:
                pve_auth_cookie, csrf_token = await proxmox_service.get_session_ticket(
                    node
                )
            except ProxmoxError as exc:
                # 例外訊息帶 HTTP 狀態碼（401 密碼錯、5xx PVE 故障），
                # 連同 vmid 與節點一起記，否則多連線環境無法定位是哪個 PVE
                logger.error(
                    "Proxmox session authentication failed for VM %s on node %s: %s",
                    vmid,
                    node,
                    exc,
                )
                await _safe_close_websocket(
                    websocket, code=1008, reason="Authentication failed"
                )
                return
            requested_at = monotonic()
            console_data = await proxmox_service.get_vnc_ticket_with_session(
                node,
                vmid,
                pve_auth_cookie,
                csrf_token,
            )
            vnc_ticket = console_data["ticket"]
            vnc_session = _VncSession(
                port=console_data["port"],
                pve_auth_cookie=pve_auth_cookie,
                expires_at=requested_at + _VNC_PORT_LIFETIME_SECONDS,
            )

        try:
            # pveproxy 連上 port 之後才回應升級，所以期限內開好就保證不是連到
            # 已經讓給別台機器的 port
            async with asyncio.timeout(vnc_session.expires_at - monotonic()):
                pve_websocket = await open_vncwebsocket(
                    node,
                    "qemu",
                    vmid,
                    vnc_session.port,
                    vnc_ticket,
                    vnc_session.pve_auth_cookie,
                )
        except websockets.exceptions.InvalidStatus as e:
            logger.error(f"Proxmox WebSocket rejected: HTTP {e.response.status_code}")
            await _safe_close_websocket(
                websocket, code=1008, reason="Proxmox connection failed"
            )
            return
        except Exception as e:
            logger.error(
                f"Proxmox WebSocket connection failed ({type(e).__name__}): {e}"
            )
            await _safe_close_websocket(
                websocket, code=1008, reason="Proxmox connection failed"
            )
            return

        logger.info(f"WebSocket proxy established for VM {vmid}")

        disconnect = asyncio.Event()

        async def forward_to_proxmox():
            # 教室接管攔截：整條連線的每個 byte 都要經過過濾器，才能維持訊息邊界同步
            input_filter = ConsoleInputFilter()
            try:
                while not disconnect.is_set():
                    data = await websocket.receive()
                    if data.get("type") == "websocket.disconnect":
                        break
                    if disconnect.is_set():
                        break
                    # pveproxy 把文字框的內容一樣寫進 VNC 連線，所以文字框也要走過濾器，
                    # 否則改送文字框就能繞過攔截
                    payload = data.get("bytes")
                    if payload is None:
                        payload = (data.get("text") or "").encode()
                    was_in_sync = not input_filter.out_of_sync
                    try:
                        frames = input_filter.feed(
                            payload, blocked=vnc_session_manager.is_input_blocked(vmid)
                        )
                    except RfbStreamError as exc:
                        # 分不出哪些是輸入就不能放行；重新連線會從握手重新對齊
                        logger.warning(
                            "VM %s console closed: input can no longer be filtered (%s)",
                            vmid,
                            exc,
                        )
                        await _safe_close_websocket(
                            websocket, code=1008, reason="Input stream out of sync"
                        )
                        break
                    if was_in_sync and input_filter.out_of_sync:
                        logger.warning(
                            "VM %s console input filter lost sync; the connection will "
                            "be closed if a teacher takes over",
                            vmid,
                        )
                    for frame in frames:
                        await pve_websocket.send(frame)
            except WebSocketDisconnect:
                # 客戶端斷線屬正常結束
                pass
            except Exception as e:
                logger.error(f"Error forwarding to Proxmox: {e}")
            finally:
                disconnect.set()

        watchdog = asyncio.create_task(
            _revalidation_watchdog(
                websocket,
                user_id=user.id,
                token_version=getattr(user, "token_version", None),
                vmid=vmid,
            )
        )
        try:
            await run_until_first_done(
                pump_upstream_to_client(pve_websocket, websocket, disconnect),
                forward_to_proxmox(),
            )
        finally:
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog

    except Exception as e:
        logger.error(f"Failed to establish WebSocket proxy: {e}", exc_info=True)
        await _safe_close_websocket(
            websocket, code=1011, reason="Internal server error"
        )
    finally:
        if pve_websocket:
            await pve_websocket.close()
        logger.info(f"VNC proxy disconnected for VM {vmid}")
