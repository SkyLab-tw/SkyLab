"""Public AI ingress and DB capacity, separate from normal authentication."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core import metrics
from app.core.config import settings
from app.services.llm_gateway.relay_service import AI_INGRESS_RELEASE_KEY

# 排隊前（認證＋額度檢查）的同時請求數；進入佇列後不再佔用（整體上限見
# relay_service.AI_PROXY_MAX_IN_PROGRESS）
MAX_INGRESS = 64
# 同一把金鑰在入口階段（認證＋收本文）同時最多佔用的名額。認證完成前中介層
# 認不出帳號，只能用 Authorization 標頭的雜湊當憑證身分；沒有這個上限，一把
# 金鑰開 64 條慢速上傳的連線就能佔滿全站名額，讓其他帳號的請求都收到 503。
# 取全站上限的一半：單一憑證最多佔一半。正常帳號預設同時進行數只有 3，本文
# 收完就歸還名額，管理員把同時進行數調高或設為無限的帳號在入口階段也有足夠
# 餘裕，不會在認證與額度檢查期間就被這個上限擋下。
# 這層只認憑證：同一帳號可以有多把有效金鑰，各開上限條慢速上傳仍能合起來
# 佔滿全站，所以認證之後還需要以帳號為單位的第二層（見
# MAX_INGRESS_PER_ACCOUNT），不能只靠這一層保證「仍留一半給其他帳號」。
MAX_INGRESS_PER_CREDENTIAL = 32
# 同一帳號在收本文階段同時最多佔用的名額（認證之後、讀完本文之前）。以
# user_key 為單位，與持有幾把金鑰無關：帳號用多把金鑰開慢速上傳，合起來也
# 只能佔一半的全站入口名額，另一半留給其他帳號。只算收本文這段，本文讀完
# 或失敗就歸還，後續的驗證、扣點、排隊與生成有各自的帳號上限。
MAX_INGRESS_PER_ACCOUNT = 32
MAX_DB_ACTIVE = 8
T = TypeVar("T")
logger = logging.getLogger(__name__)
_executor: ThreadPoolExecutor | None = None
_pending: set[Future[Any]] = set()
_lock = threading.RLock()
_closed = False


class AIIngressBusy(Exception):
    pass


# 帳號 → 目前正在收本文的生成請求數。只存 user_key（帳號 id 的字串），
# 不留金鑰原文。檢查與遞增之間沒有 await，事件迴圈單執行緒下不會被插隊。
_per_account_ingress: dict[str, int] = {}


def try_acquire_account_ingress(user_key: str) -> bool:
    """取得一個收本文名額；帳號已達上限時回 False，呼叫端應回 503 而非等待。"""
    if _per_account_ingress.get(user_key, 0) >= MAX_INGRESS_PER_ACCOUNT:
        return False
    _per_account_ingress[user_key] = _per_account_ingress.get(user_key, 0) + 1
    return True


def release_account_ingress(user_key: str) -> None:
    """歸還一個收本文名額；呼叫端要在本文讀完或失敗時都呼叫（finally）。"""
    remaining = _per_account_ingress.get(user_key, 0) - 1
    if remaining > 0:
        _per_account_ingress[user_key] = remaining
    else:
        _per_account_ingress.pop(user_key, None)


def start_ai_capacity() -> None:
    global _executor, _closed
    with _lock:
        if _closed:
            if _pending:
                raise RuntimeError("Previous public AI DB workers have not drained")
            _executor = None
            _closed = False


async def close_ai_capacity() -> None:
    global _closed
    with _lock:
        _closed = True
        pending = list(_pending)
        executor = _executor
    try:
        if pending:
            await asyncio.wait([asyncio.wrap_future(f) for f in pending], timeout=2.0)
    finally:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        with _lock:
            if _pending:
                logger.warning(
                    "Public AI shutdown has %d running DB operations", len(_pending)
                )


async def run_ai_db(operation: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    global _executor
    started = time.monotonic()
    context = contextvars.copy_context()
    cancelled = threading.Event()

    def run() -> T:
        # Keep cancelled queue entries counted until the executor removes them.
        # Future.cancel() alone leaves their WorkItems in its unbounded queue.
        if cancelled.is_set():
            raise asyncio.CancelledError
        metrics.AUTH_SECONDS.labels(transport="ai", stage="queue").observe(
            time.monotonic() - started
        )
        before = time.monotonic()
        try:
            return context.run(operation, *args, **kwargs)
        finally:
            metrics.AUTH_SECONDS.labels(transport="ai", stage="db").observe(
                time.monotonic() - before
            )

    with _lock:
        if _closed or len(_pending) >= MAX_INGRESS:
            raise AIIngressBusy
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=MAX_DB_ACTIVE, thread_name_prefix="ai-auth"
            )
        future = _executor.submit(run)
        _pending.add(future)

        def done(completed: Future[Any]) -> None:
            with _lock:
                _pending.discard(completed)

        future.add_done_callback(done)
    wrapped = asyncio.wrap_future(future)

    def consume_exception(completed: asyncio.Future[Any]) -> None:
        if not completed.cancelled():
            completed.exception()

    wrapped.add_done_callback(consume_exception)
    try:
        return await asyncio.shield(wrapped)
    except asyncio.CancelledError:
        cancelled.set()
        raise


class AIIngressMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.active = 0
        self.prefix = f"{settings.API_V1_STR}/ai-proxy"
        # 憑證雜湊 → 目前在入口階段的請求數；只存雜湊，不留金鑰原文。
        self._per_credential: dict[str, int] = {}

    @staticmethod
    def _credential_key(scope: Scope) -> str | None:
        # 取第一個 authorization 標頭（與 FastAPI 的 Header 行為一致），並用與
        # 認證相同的正規化再雜湊：只切掉開頭一個 "Bearer " 後 strip，否則用
        # strip 後的原值。以 latin-1 解碼後再 strip，才能把尾端的 \xa0 等
        # Unicode 空白也去掉；否則同一把金鑰換個空白寫法就會被算成另一份名額。
        for name, value in scope.get("headers") or []:
            if name.lower() == b"authorization":
                text = value.decode("latin-1")
                if text.startswith("Bearer "):
                    text = text.removeprefix("Bearer ").strip()
                else:
                    text = text.strip()
                if not text:
                    return None
                return hashlib.sha256(text.encode("latin-1")).hexdigest()
        return None

    @staticmethod
    async def _send_busy(
        scope: Scope, receive: Receive, send: Send, message: str
    ) -> None:
        metrics.AI_INGRESS_REJECTED.inc()
        await JSONResponse(
            {
                "error": {
                    "message": message,
                    "type": "server_error",
                    "code": "server_busy",
                }
            },
            status_code=503,
            headers={"Retry-After": "1"},
        )(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if (
            scope["type"] != "http"
            or scope.get("method") == "OPTIONS"
            or not (path == self.prefix or path.startswith(self.prefix + "/"))
        ):
            await self.app(scope, receive, send)
            return
        if self.active >= MAX_INGRESS:
            await self._send_busy(scope, receive, send, "Public AI ingress is busy")
            return
        credential_key = self._credential_key(scope)
        if (
            credential_key is not None
            and self._per_credential.get(credential_key, 0)
            >= MAX_INGRESS_PER_CREDENTIAL
        ):
            await self._send_busy(
                scope,
                receive,
                send,
                "Public AI ingress is busy for this credential",
            )
            return
        self.active += 1
        if credential_key is not None:
            self._per_credential[credential_key] = (
                self._per_credential.get(credential_key, 0) + 1
            )
        metrics.AI_INGRESS_ACTIVE.set(self.active)
        left = False

        def leave() -> None:
            # 只計排隊前（認證與額度檢查）；生成請求進入佇列時由 relay 提早歸還
            nonlocal left
            if left:
                return
            left = True
            self.active -= 1
            if credential_key is not None:
                remaining = self._per_credential.get(credential_key, 0) - 1
                if remaining > 0:
                    self._per_credential[credential_key] = remaining
                else:
                    self._per_credential.pop(credential_key, None)
            metrics.AI_INGRESS_ACTIVE.set(self.active)

        scope[AI_INGRESS_RELEASE_KEY] = leave

        async def receive_tracked() -> dict[str, Any]:
            message = await receive()
            # 本文收完就歸還：慢速上傳是最久的階段，收完之後的驗證、扣點與
            # 排隊有各自的上限，不需要繼續佔著全站入口名額。
            if message.get("type") == "http.request" and not message.get(
                "more_body", False
            ):
                leave()
            return message

        try:
            await self.app(scope, receive_tracked, send)
        except AIIngressBusy:
            await self._send_busy(
                scope, receive, send, "Public AI authentication is busy"
            )
        finally:
            leave()
