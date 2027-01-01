"""LXC 終端機的工作階段管理：每台機器一條上游，多人共用，瀏覽器離開後保留一段時間。

一個 vmid 至多一個工作階段，對 PVE 只開一條 termproxy 連線。有權限的人（擁有者、
老師、管理員）接進來看到的是同一個畫面，也都可以打字。最後一個瀏覽器離開後，上游
連線與最近的輸出再保留 ``TERMINAL_SESSION_IDLE_SECONDS`` 秒；期間重新接上會先重播
緩衝裡的輸出，畫面就接得回來。

終端只有一個大小：以最後調整的人為準，並通知其他有要求事件（``events``）的瀏覽器
跟著改，大家看到的排版才會一致。

工作階段存在行程記憶體裡。後端跑多個行程時，同一台機器的連線要導到同一個行程，
否則每個行程各開一條上游，PVE 會把它們接到容器不同的 tty。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Mapping
from enum import Enum
from functools import partial
from typing import Any, Protocol

import websockets

from app.core.config import settings
from app.exceptions import NotFoundError, ProxmoxError
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_proxmox_settings,
    open_vncwebsocket,
)
from app.services.proxmox import proxmox_service
from app.services.resource.terminal_replay import ReplayBuffer

logger = logging.getLogger(__name__)

# termproxy 的訊框以第一個字元分類：0 輸入、1 調整大小、2 心跳
_KEEPALIVE_FRAME = "2"
# 沒有瀏覽器接著時由後端代送心跳，否則 PVE 端可能因閒置把連線收掉
_KEEPALIVE_SECONDS = 30.0
# 開上游連線與等 termproxy 回 OK 的逾時
_UPSTREAM_TIMEOUT_SECONDS = 10.0
# 每個瀏覽器的待送佇列深度；滿了就先停讀上游等它消化
_SUBSCRIBER_QUEUE_SIZE = 256
# 佇列滿了以後最多等這麼久，還是消化不了就斷開那個瀏覽器
_SLOW_SUBSCRIBER_SECONDS = 10.0
# 沒有瀏覽器接著時讀上游的速度上限。有人看的時候是瀏覽器的消化速度在擋，
# 沒人看就得自己擋，否則容器裡一個失控輸出的程式會佔滿事件迴圈
_DETACHED_BYTES_PER_SECOND = 256 * 1024
# 終端大小每一邊的合理上限，超過視為壞掉的訊框
_MAX_TERMINAL_CELLS = 1000


class DetachReason(str, Enum):
    """``attach`` 結束的原因，端點據此決定要不要、用什麼代碼關閉瀏覽器連線。"""

    client_left = "client_left"
    session_ended = "session_ended"
    too_slow = "too_slow"


class TerminalUpstreamError(Exception):
    """接不上機器的終端（找不到容器、PVE 認證或連線失敗）。

    ``reason`` 會原樣成為瀏覽器端 WebSocket 的關閉原因。
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TerminalUpstream(Protocol):
    """上游 PVE websocket 需要的最小介面（websockets ClientConnection 相容）。"""

    async def recv(self) -> str | bytes:
        """接收上游送來的一個訊框。"""

    async def send(self, data: str | bytes, /) -> None:
        """送一個訊框到上游。"""

    async def close(self) -> None:
        """關閉上游連線。"""


class TerminalClientSocket(Protocol):
    """瀏覽器端 websocket 需要的最小介面（FastAPI WebSocket 相容）。"""

    async def receive(self) -> Mapping[str, Any]:
        """接收一則 ASGI websocket 訊息。"""

    async def send_bytes(self, data: bytes) -> None:
        """送出終端輸出。"""

    async def send_text(self, data: str) -> None:
        """送出控制事件（JSON）。"""


class _Wakeup:
    """只叫醒 _write_loop 的佇列標記；大小本身放在 pending_size，不進佇列。"""


_WAKEUP = _Wakeup()


class _Subscriber:
    def __init__(self, websocket: TerminalClientSocket, *, events: bool) -> None:
        self.websocket = websocket
        # 這個瀏覽器看不看得懂控制事件；看不懂的只會收到終端輸出
        self.events = events
        # bytes 是終端輸出、_Wakeup 是有新大小要送的通知、None 表示送完前面的就結束
        self.queue: asyncio.Queue[bytes | None | _Wakeup] = asyncio.Queue(
            maxsize=_SUBSCRIBER_QUEUE_SIZE
        )
        # 最新大小；由 _write_loop 在送下一筆之前先送出，舊的直接被新的蓋掉
        self.pending_size: tuple[int, int] | None = None
        self.writer: asyncio.Task[None] | None = None
        self.end_reason = DetachReason.client_left


class _Session:
    def __init__(
        self, vmid: int, upstream: TerminalUpstream, buffer: ReplayBuffer
    ) -> None:
        self.vmid = vmid
        self.upstream = upstream
        self.buffer = buffer
        self.subscribers: set[_Subscriber] = set()
        self.size: tuple[int, int] | None = None
        self.closed = False
        # 上游只有一條連線：多個瀏覽器的輸入、調整大小與心跳都得排隊送
        self.send_lock = asyncio.Lock()
        # 有瀏覽器接著時為 set，讓限速中的 pump 可以馬上恢復
        self.attached = asyncio.Event()
        # 最後一個瀏覽器離開的時間；有人接著、或還沒有人接過時為 None
        self.detached_at: float | None = None
        self.pump_task: asyncio.Task[None] | None = None
        self.keepalive_task: asyncio.Task[None] | None = None
        self.idle_task: asyncio.Task[None] | None = None


def _size_event(size: tuple[int, int]) -> str:
    return json.dumps({"type": "size", "cols": size[0], "rows": size[1]})


def _parse_resize(payload: str | bytes) -> tuple[int, int] | None:
    """解析 ``1:<cols>:<rows>:``；格式或數值不合理回 None。"""
    text = payload.decode("ascii", "replace") if isinstance(payload, bytes) else payload
    parts = text.split(":")
    if len(parts) < 3:
        return None
    try:
        cols, rows = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if not (1 <= cols <= _MAX_TERMINAL_CELLS and 1 <= rows <= _MAX_TERMINAL_CELLS):
        return None
    return cols, rows


class TerminalSessionManager:
    """管理所有 LXC 終端機工作階段的單例。"""

    def __init__(self) -> None:
        self._sessions: dict[int, _Session] = {}
        # 正在開上游的 vmid：同時進來的人等同一個結果，不會各開一條
        self._connecting: dict[int, asyncio.Task[_Session]] = {}
        # 在背景收尾中的工作階段
        self._closing: set[asyncio.Task[None]] = set()

    def has_session(self, vmid: int) -> bool:
        return vmid in self._sessions

    # ------------------------------------------------------------------
    # 瀏覽器接入
    # ------------------------------------------------------------------

    async def attach(
        self, vmid: int, websocket: TerminalClientSocket, *, events: bool = False
    ) -> DetachReason:
        """把瀏覽器接進該機器的工作階段，常駐轉發到它離開或工作階段結束。

        瀏覽器收到的第一個二進位訊框是 ``OK`` 加上緩衝裡的輸出（沿用 termproxy 的
        開場，舊的用戶端不必改）。``events`` 為真時另外會收到文字訊框的控制事件。
        接不上機器時拋 ``TerminalUpstreamError``。
        """
        session = await self._session_for(vmid)
        if session.closed:
            return DetachReason.session_ended

        subscriber = _Subscriber(websocket, events=events)
        # 從取快照到登記訂閱者之間不能讓出執行權：之後的輸出只會排進佇列，
        # 重播與即時輸出之間才不會漏掉或重複
        if events and session.size is not None:
            # 重播的內容是照這個大小印出來的，瀏覽器要先調成一樣再畫：
            # _write_loop 會在取佇列裡的開場訊框之前先送 pending_size
            subscriber.pending_size = session.size
        subscriber.queue.put_nowait(b"OK" + session.buffer.snapshot())
        writer = asyncio.create_task(self._write_loop(subscriber))
        reader = asyncio.create_task(self._read_loop(session, subscriber))
        subscriber.writer = writer
        self._add_subscriber(session, subscriber)
        try:
            await asyncio.wait({writer, reader}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # 收尾全部同步做完、不 await：這個連線在收尾途中被取消（後端關閉）時，
            # 後面的步驟才不會被跳過。漏掉移除訂閱者或排保留計時，工作階段就收不掉
            for task in (writer, reader):
                task.add_done_callback(partial(self._client_task_done, vmid))
                task.cancel()
            session.subscribers.discard(subscriber)
            self._after_detach(session)
        return subscriber.end_reason

    @staticmethod
    def _client_task_done(vmid: int, task: asyncio.Task[None]) -> None:
        """取走讀寫 task 的結果：瀏覽器斷線造成的例外記一筆，不留下「例外沒人取」的警告。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.info("Terminal client of LXC %s detached: %r", vmid, exc)

    @staticmethod
    async def _write_loop(subscriber: _Subscriber) -> None:
        async def _send_pending_size() -> None:
            if subscriber.pending_size is not None:
                size = subscriber.pending_size
                subscriber.pending_size = None
                await subscriber.websocket.send_text(_size_event(size))

        while True:
            # 記下的大小先送：這筆輸出之後到的，瀏覽器要先調好大小再畫
            await _send_pending_size()
            item = await subscriber.queue.get()
            if item is None:
                return
            # 等佇列的期間有人調整大小時，也先送最新大小再送這一筆
            await _send_pending_size()
            if isinstance(item, _Wakeup):
                # 叫醒標記本身不送；pending_size 已經在上面送過
                continue
            await subscriber.websocket.send_bytes(item)

    async def _read_loop(self, session: _Session, subscriber: _Subscriber) -> None:
        while True:
            message = await subscriber.websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            payload: str | bytes | None = message.get("bytes")
            if payload is None:
                payload = message.get("text")
            if not payload:
                continue
            if payload in (_KEEPALIVE_FRAME, _KEEPALIVE_FRAME.encode()):
                # 上游的心跳由後端自己送，瀏覽器的不必轉
                continue
            if payload[:2] in ("1:", b"1:"):
                size = _parse_resize(payload)
                if size is None:
                    logger.warning(
                        "Dropped malformed terminal resize for LXC %s: %r",
                        session.vmid,
                        payload[:40],
                    )
                    continue
                await self._resize(session, subscriber, size)
                continue
            await self._send_upstream(session, payload)

    async def _resize(
        self, session: _Session, subscriber: _Subscriber, size: tuple[int, int]
    ) -> None:
        if size == session.size:
            return
        session.size = size
        await self._send_upstream(session, f"1:{size[0]}:{size[1]}:")
        if session.size != size:
            # 等上游的期間又有人調了：以後來的為準，由那一次去通知
            return
        for other in list(session.subscribers):
            if other is subscriber or not other.events:
                continue
            # 大小一律只記 pending_size，不放進佇列：放進佇列的舊大小會在較新的
            # pending_size 送出之後又被送一次，觀看者會停在舊的大小。佇列滿不代表
            # 要斷線：慢速連線只由 _fan_out 的逾時決定，_write_loop 消化佇列時會
            # 在送下一筆之前先送最新大小；多次調整只保留最後一次
            other.pending_size = size
            try:
                other.queue.put_nowait(_WAKEUP)
            except asyncio.QueueFull:
                # 佇列不空時 _write_loop 本來就會在取下一筆之前送 pending_size，
                # 不必另外叫醒
                pass

    # ------------------------------------------------------------------
    # 訂閱者進出
    # ------------------------------------------------------------------

    @staticmethod
    def _add_subscriber(session: _Session, subscriber: _Subscriber) -> None:
        session.subscribers.add(subscriber)
        session.attached.set()
        session.detached_at = None
        if session.idle_task is not None:
            session.idle_task.cancel()
            session.idle_task = None

    def _after_detach(self, session: _Session) -> None:
        if session.closed or session.subscribers:
            return
        session.attached.clear()
        session.detached_at = asyncio.get_running_loop().time()
        # 保留時間設成 0 就是不保留：計時馬上到，下一輪事件迴圈就收掉
        self._schedule_idle_close(
            session, max(settings.TERMINAL_SESSION_IDLE_SECONDS, 0)
        )
        self._enforce_held_limit()

    def _close_soon(self, session: _Session, *, reason: str) -> None:
        """收掉工作階段，呼叫端不能 await 時用：狀態當下就改，關上游連線放到背景。"""
        if not self._mark_closed(session, reason=reason):
            return
        task = asyncio.create_task(self._close_upstream(session))
        # 只有事件迴圈持有參考的 task 可能被回收，要自己留著
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _schedule_idle_close(self, session: _Session, delay: float) -> None:
        if session.idle_task is not None:
            session.idle_task.cancel()
        session.idle_task = asyncio.create_task(self._close_when_idle(session, delay))

    async def _close_when_idle(self, session: _Session, delay: float) -> None:
        await asyncio.sleep(delay)
        # 已經開始收尾，之後不要再被當成「還在等」的 task 取消
        if session.idle_task is asyncio.current_task():
            session.idle_task = None
        if not session.subscribers:
            await self._finalize(session, reason="idle")

    def _enforce_held_limit(self) -> None:
        """保留中（沒有瀏覽器接著）的工作階段超過上限時，先收最久沒人接的。"""
        held = sorted(
            (
                (session.detached_at, session)
                for session in self._sessions.values()
                if session.detached_at is not None
            ),
            key=lambda item: item[0],
        )
        excess = len(held) - settings.TERMINAL_MAX_DETACHED_SESSIONS
        for _detached_at, session in held[: max(excess, 0)]:
            self._close_soon(session, reason="held_limit")

    @staticmethod
    def _dismiss(subscriber: _Subscriber, reason: DetachReason) -> None:
        """請一個訂閱者結束：先把排著的輸出送完；佇列滿到排不進去就直接停。"""
        subscriber.end_reason = reason
        try:
            subscriber.queue.put_nowait(None)
        except asyncio.QueueFull:
            if subscriber.writer is not None:
                subscriber.writer.cancel()

    @staticmethod
    def _drop_slow(session: _Session, subscriber: _Subscriber) -> None:
        session.subscribers.discard(subscriber)
        subscriber.end_reason = DetachReason.too_slow
        if subscriber.writer is not None:
            subscriber.writer.cancel()
        logger.info("Dropped a slow terminal client of LXC %s", session.vmid)

    # ------------------------------------------------------------------
    # 工作階段的建立
    # ------------------------------------------------------------------

    async def _session_for(self, vmid: int) -> _Session:
        session = self._sessions.get(vmid)
        if session is not None:
            return session
        task = self._connecting.get(vmid)
        if task is None:
            task = asyncio.create_task(self._create(vmid))
            self._connecting[vmid] = task
            task.add_done_callback(lambda done: self._connect_finished(vmid, done))
        # shield：其中一個等的人離開，不能把大家共用的連線動作取消掉
        return await asyncio.shield(task)

    def _connect_finished(self, vmid: int, task: asyncio.Task[_Session]) -> None:
        if self._connecting.get(vmid) is task:
            del self._connecting[vmid]
        if not task.cancelled():
            # 等的人全走了也要把例外取走，否則事件迴圈會抱怨沒人處理
            task.exception()

    async def _create(self, vmid: int) -> _Session:
        upstream, initial = await self._connect_upstream(vmid)
        session = _Session(
            vmid, upstream, ReplayBuffer(settings.TERMINAL_REPLAY_BUFFER_BYTES)
        )
        if initial:
            session.buffer.append(initial)
        self._sessions[vmid] = session
        session.pump_task = asyncio.create_task(self._pump(session))
        session.keepalive_task = asyncio.create_task(self._keepalive(session))
        # 開了卻沒人接上來（瀏覽器在連線途中就離開）也要能自己收掉
        self._schedule_idle_close(
            session,
            max(settings.TERMINAL_SESSION_IDLE_SECONDS, _UPSTREAM_TIMEOUT_SECONDS),
        )
        logger.info("Terminal session for LXC %s opened", vmid)
        return session

    # ------------------------------------------------------------------
    # 上游
    # ------------------------------------------------------------------

    async def _send_upstream(self, session: _Session, data: str | bytes) -> None:
        """排隊送往上游；送不出去代表上游沒了，收掉工作階段後把例外往上拋。"""
        try:
            async with session.send_lock:
                await session.upstream.send(data)
        except Exception as exc:
            if not session.closed:
                logger.info(
                    "Terminal session for LXC %s lost its upstream: %s",
                    session.vmid,
                    exc,
                )
            await self._finalize(session, reason="upstream_closed")
            raise

    async def _keepalive(self, session: _Session) -> None:
        while not session.closed:
            await asyncio.sleep(_KEEPALIVE_SECONDS)
            try:
                await self._send_upstream(session, _KEEPALIVE_FRAME)
            except Exception:
                # _send_upstream 已經記錄並收掉工作階段
                return

    async def _pump(self, session: _Session) -> None:
        try:
            while True:
                frame = await session.upstream.recv()
                data = frame.encode() if isinstance(frame, str) else bytes(frame)
                if not data:
                    continue
                session.buffer.append(data)
                await self._fan_out(session, data)
                if not session.subscribers:
                    delay = len(data) / _DETACHED_BYTES_PER_SECOND
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(delay):
                            await session.attached.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not session.closed:
                logger.info(
                    "Terminal session for LXC %s upstream closed: %s",
                    session.vmid,
                    exc,
                )
        finally:
            if not session.closed:
                await self._finalize(session, reason="upstream_closed")

    async def _fan_out(self, session: _Session, data: bytes) -> None:
        stalled: list[_Subscriber] = []
        for subscriber in list(session.subscribers):
            try:
                subscriber.queue.put_nowait(data)
            except asyncio.QueueFull:
                stalled.append(subscriber)
        # 消化不了的瀏覽器：停下來等它，上游自然跟著慢下來（終端輸出不能掉字）；
        # 等太久才放棄它，不讓一個壞掉的連線拖住其他人
        for subscriber in stalled:
            writer = subscriber.writer
            put = asyncio.ensure_future(subscriber.queue.put(data))
            try:
                await asyncio.wait(
                    {put} if writer is None else {put, writer},
                    timeout=_SLOW_SUBSCRIBER_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                delivered = put.done() and not put.cancelled()
                if not delivered:
                    put.cancel()
            if not delivered and subscriber in session.subscribers:
                if writer is None or not writer.done():
                    self._drop_slow(session, subscriber)

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------

    async def shutdown(self) -> None:
        """後端關閉時收掉所有工作階段與還在進行的連線動作。"""
        for task in list(self._connecting.values()):
            task.cancel()
        for session in list(self._sessions.values()):
            await self._finalize(session, reason="shutdown")
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)

    async def _finalize(self, session: _Session, *, reason: str) -> None:
        if self._mark_closed(session, reason=reason):
            await self._close_upstream(session)

    def _mark_closed(self, session: _Session, *, reason: str) -> bool:
        """把工作階段標成結束並請所有人離開；已經結束過回 False。

        這一段不讓出執行權：標成結束與從表上拿掉是同一步，之後進來的人一定開新的
        工作階段，不會接到一個正在收尾的。
        """
        if session.closed:
            return False
        session.closed = True
        if self._sessions.get(session.vmid) is session:
            del self._sessions[session.vmid]

        current = asyncio.current_task()
        for task in (session.pump_task, session.keepalive_task, session.idle_task):
            if task is not None and task is not current:
                task.cancel()
        for subscriber in list(session.subscribers):
            self._dismiss(subscriber, DetachReason.session_ended)
        logger.info("Terminal session for LXC %s closed (%s)", session.vmid, reason)
        return True

    @staticmethod
    async def _close_upstream(session: _Session) -> None:
        with contextlib.suppress(Exception):
            await session.upstream.close()

    # ------------------------------------------------------------------
    # 上游連線（真實 PVE；測試會換掉這個方法）
    # ------------------------------------------------------------------

    async def _connect_upstream(self, vmid: int) -> tuple[TerminalUpstream, bytes]:
        """開一條通過認證的 termproxy 連線；回傳連線與跟著 OK 一起到的輸出。"""
        try:
            container = await asyncio.to_thread(proxmox_service.find_lxc, vmid)
        except NotFoundError as exc:
            logger.error("LXC container %s not found in cluster", vmid)
            raise TerminalUpstreamError("LXC container not found") from exc
        # 認證與連線都要跟著容器所在節點所屬的 PVE 連線走
        node = container["node"]

        try:
            pve_auth_cookie, _csrf = await proxmox_service.get_session_ticket(node)
        except ProxmoxError as exc:
            logger.error("Proxmox session authentication failed for node %s", node)
            raise TerminalUpstreamError("Authentication failed") from exc

        console = await asyncio.to_thread(
            proxmox_service.get_terminal_ticket, node, vmid
        )
        ticket = console["ticket"]
        cfg = await asyncio.to_thread(
            lambda: get_proxmox_settings(get_connection_id_for_node(node))
        )

        try:
            upstream = await open_vncwebsocket(
                node,
                "lxc",
                vmid,
                console["port"],
                ticket,
                pve_auth_cookie,
                open_timeout=_UPSTREAM_TIMEOUT_SECONDS,
            )
        except websockets.exceptions.InvalidStatus as exc:
            logger.error(
                "Proxmox terminal WebSocket for LXC %s rejected: HTTP %s",
                vmid,
                exc.response.status_code,
            )
            raise TerminalUpstreamError("Proxmox connection failed") from exc
        except Exception as exc:
            logger.error(
                "Proxmox terminal WebSocket for LXC %s failed (%s): %s",
                vmid,
                type(exc).__name__,
                exc,
            )
            raise TerminalUpstreamError("Proxmox connection failed") from exc

        try:
            # termproxy 的認證訊息：``username:ticket\n``，帳號是該連線的 PVE 帳號，
            # 結尾的換行不能少
            await upstream.send(f"{cfg.user}:{ticket}\n")
            async with asyncio.timeout(_UPSTREAM_TIMEOUT_SECONDS):
                first = await upstream.recv()
        except Exception as exc:
            with contextlib.suppress(Exception):
                await upstream.close()
            logger.error(
                "termproxy handshake for LXC %s failed (%s): %s",
                vmid,
                type(exc).__name__,
                exc,
            )
            raise TerminalUpstreamError("Proxmox connection failed") from exc
        except BaseException:
            # 連線途中被取消（後端關閉）：剛開的上游不能留著
            with contextlib.suppress(Exception):
                await upstream.close()
            raise

        data = first.encode() if isinstance(first, str) else bytes(first)
        if not data.startswith(b"OK"):
            with contextlib.suppress(Exception):
                await upstream.close()
            logger.error("termproxy refused the terminal ticket for LXC %s", vmid)
            raise TerminalUpstreamError("Proxmox connection failed")
        return upstream, data[2:]


terminal_session_manager = TerminalSessionManager()
