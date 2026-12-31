"""教室 WebSocket：信令（presence）與 VNC 觀看資料面。"""

import asyncio
import contextlib
import logging
from typing import Any, cast
from uuid import UUID

from fastapi import WebSocket, WebSocketDisconnect
from sqlmodel import Session

from app.api.deps.auth import get_ws_current_user
from app.api.websocket.utils import safe_close_websocket
from app.core.authorizers import require_classroom_monitor
from app.core.db import engine, run_db_in_threadpool
from app.core.i18n import t
from app.core.permissions import is_admin
from app.core.request_context import (
    RequestContext,
    get_request_context,
    resolve_language,
    set_request_context,
)
from app.exceptions import AppError
from app.models import User
from app.services.classroom import classroom_service
from app.services.classroom.presence import classroom_presence_hub
from app.services.classroom.vnc_session_manager import (
    SessionMode,
    vnc_session_manager,
)

logger = logging.getLogger(__name__)

# 長連線定期重驗證的間隔：帳號停用、token 撤銷或觀看權限被移除後，
# 最多這麼久就會關閉已開著的教室連線，不用等使用者自己離開。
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


def _user_still_valid(
    session: Session, user_id: UUID, token_version: int | None
) -> User | None:
    """用新的 DB session 重查使用者：被刪除、停用、token 被撤銷（改密碼／
    重設 2FA）或被要求強制 2FA 卻尚未綁定時回 None。"""
    user = session.get(User, user_id)
    if (
        user is None
        or not user.is_active
        or (token_version is not None and user.token_version != token_version)
        or (user.totp_required and not user.totp_enabled)
    ):
        return None
    return user


def _presence_still_authorized(user_id: UUID, token_version: int | None) -> bool:
    with Session(engine) as session:
        try:
            return _user_still_valid(session, user_id, token_version) is not None
        finally:
            session.rollback()


def _refresh_presence_class_ids(user_id: UUID) -> set[UUID]:
    """用新的 DB session 重查這位使用者目前的班級（只含 active 班級）。"""
    with Session(engine) as session:
        try:
            return cast(
                set[UUID], classroom_service.get_class_ids_of_user(session, user_id)
            )
        finally:
            session.rollback()


async def _presence_watchdog(
    websocket: WebSocket, *, user_id: UUID, token_version: int | None
) -> None:
    while True:
        await asyncio.sleep(_REVALIDATION_INTERVAL_SECONDS)
        try:
            authorized = await asyncio.to_thread(
                _presence_still_authorized, user_id, token_version
            )
        except Exception:
            logger.exception("Classroom presence revalidation failed for user %s", user_id)
            continue
        if not authorized:
            logger.info(
                "Classroom presence connection for user %s closed: "
                "user is no longer authorized",
                user_id,
            )
            await safe_close_websocket(websocket, code=1008, reason="Permission denied")
            return
        # 帳號還有效時順便刷新班級快照：班級稍後轉成 active、學生加入或
        # 移出時，登記時的快照不會自己更新，推播與上線名單會一直用舊名單
        try:
            fresh_class_ids = await asyncio.to_thread(
                _refresh_presence_class_ids, user_id
            )
        except Exception:
            logger.exception(
                "Classroom presence class refresh failed for user %s", user_id
            )
            continue
        classroom_presence_hub.update_class_ids(user_id, fresh_class_ids)


def _watch_access_reason(session: Any, user: User, db: Session) -> str | None:
    """觀看授權檢查：通過回 None，不通過回關閉原因（與握手時的檢查同一份邏輯）。"""
    try:
        if session is None:
            return "Session not found"
        if session.mode is SessionMode.monitor:
            if not is_admin(user):
                require_classroom_monitor(
                    user, detail=t("classroom.monitor_forbidden")
                )
            if session.started_by != user.id and not is_admin(user):
                classroom_service.require_can_watch_class(
                    db, user, session.class_id, session.vmid
                )
        elif not (
            session.started_by == user.id
            or is_admin(user)
            or session.class_id in classroom_service.get_class_ids_of_user(db, user.id)
        ):
            return "Permission denied"
        return None
    except AppError as exc:
        return str(exc.message)


def _watch_still_authorized(
    user_id: UUID, token_version: int | None, session_id: str
) -> bool:
    """定期重驗證觀看連線：使用者仍有效，且 session 還在、權限仍成立。"""
    with Session(engine) as db:
        try:
            user = _user_still_valid(db, user_id, token_version)
            if user is None:
                return False
            session = vnc_session_manager.get_session(session_id)
            if session is None:
                return False
            return _watch_access_reason(session, user, db) is None
        finally:
            db.rollback()


async def _watch_watchdog(
    websocket: WebSocket, *, user_id: UUID, token_version: int | None, session_id: str
) -> None:
    while True:
        await asyncio.sleep(_REVALIDATION_INTERVAL_SECONDS)
        try:
            authorized = await asyncio.to_thread(
                _watch_still_authorized, user_id, token_version, session_id
            )
        except Exception:
            logger.exception(
                "Classroom watch revalidation failed for session %s", session_id
            )
            continue
        if not authorized:
            logger.info(
                "Classroom watch connection for session %s closed: "
                "user is no longer authorized",
                session_id,
            )
            await safe_close_websocket(websocket, code=1008, reason="Permission denied")
            return


async def classroom_presence_proxy(websocket: WebSocket, token: str) -> None:
    """信令連線：常駐直到斷線，接收 live/takeover 事件並回報 online 狀態。"""
    _apply_ws_language(websocket)
    user, db = await get_ws_current_user(websocket, token=token)

    def prepare() -> set[UUID]:
        try:
            return cast(set[UUID], classroom_service.get_class_ids_of_user(db, user.id))
        finally:
            db.close()

    class_ids = await run_db_in_threadpool(prepare)

    await websocket.accept()
    logger.info(f"Classroom presence connected for user {user.email}")
    watchdog = asyncio.create_task(
        _presence_watchdog(
            websocket,
            user_id=user.id,
            token_version=getattr(user, "token_version", None),
        )
    )
    try:
        await classroom_presence_hub.register(
            user_id=user.id,
            class_ids=class_ids,
            websocket=websocket,
        )
    finally:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
    logger.info(f"Classroom presence disconnected for user {user.email}")


async def classroom_watch_proxy(
    websocket: WebSocket, session_id: str, token: str
) -> None:
    """VNC 資料面：驗證權限後把訂閱者掛進 session fan-out。"""
    _apply_ws_language(websocket)
    user, db = await get_ws_current_user(websocket, token=token)
    session = vnc_session_manager.get_session(session_id)

    def authorize() -> str | None:
        try:
            return _watch_access_reason(session, user, db)
        finally:
            db.close()

    reason = await run_db_in_threadpool(authorize)
    if reason:
        await safe_close_websocket(websocket, code=1008, reason=reason)
        return

    await websocket.accept()
    watchdog = asyncio.create_task(
        _watch_watchdog(
            websocket,
            user_id=user.id,
            token_version=getattr(user, "token_version", None),
            session_id=session_id,
        )
    )
    try:
        try:
            await vnc_session_manager.attach_subscriber(
                session_id, user_id=user.id, websocket=websocket
            )
        except AppError as exc:
            await safe_close_websocket(websocket, code=1008, reason=exc.message)
        except WebSocketDisconnect:
            # 客戶端斷線（含握手途中）屬正常結束
            pass
        except TimeoutError:
            # RFB 握手逾時：不是伺服器故障，名額已在 attach_subscriber 釋放
            logger.info(f"Classroom watch handshake timed out for session {session_id}")
            await safe_close_websocket(websocket, code=1008, reason="Handshake timeout")
        except Exception:
            logger.exception(f"Classroom watch failed for session {session_id}")
            await safe_close_websocket(
                websocket, code=1011, reason="Internal server error"
            )
        finally:
            await safe_close_websocket(websocket, code=1000, reason="Session ended")
    finally:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
