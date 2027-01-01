"""VncSessionManager 測試：fan-out、控制權、佇列滿、上游關閉、session 生命週期。

不連真實 PVE：monkeypatch `VncSessionManager._connect_upstream` 回傳 fake duplex。
"""

import asyncio
import struct
import threading
import time
import uuid
from typing import Any

import pytest

from app.exceptions import AppError, ConflictError, NotFoundError
from app.infrastructure.vnc.handshake import (
    PIXEL_FORMAT_32BPP,
    RFB_VERSION,
    ServerInitInfo,
    full_update_request,
)
from app.services.classroom.vnc_session_manager import (
    ClassroomSession,
    SessionMode,
    VncSessionManager,
)

INIT = ServerInitInfo(
    width=640, height=480, pixel_format=PIXEL_FORMAT_32BPP, name=b"vm"
)

FULL_FBUR = full_update_request(640, 480, incremental=False)
INCREMENTAL_FBUR = full_update_request(640, 480, incremental=True)

HANDSHAKE_CLIENT_FRAMES = [RFB_VERSION, b"\x01", b"\x01"]

EXPECTED_HANDSHAKE_PREFIX = (
    RFB_VERSION
    + b"\x01\x01"
    + b"\x00\x00\x00\x00"
    + struct.pack(">HH", 640, 480)
    + PIXEL_FORMAT_32BPP
    + struct.pack(">I", 2)
    + b"vm"
)


def _fb_update_raw_1x1(fill: bytes) -> bytes:
    return (
        struct.pack(">BBH", 0, 0, 1) + struct.pack(">HHHHi", 0, 0, 1, 1, 0) + fill * 4
    )


FB_MSG_A = _fb_update_raw_1x1(b"\xaa")
FB_MSG_B = _fb_update_raw_1x1(b"\xbb")
BELL_MSG = b"\x02"

KEY_EVENT = struct.pack(">BBxxI", 4, 1, 0x41)
POINTER_EVENT = struct.pack(">BBHH", 5, 1, 10, 20)
CLIENT_FBUR = struct.pack(">BBHHHH", 3, 1, 0, 0, 640, 480)


async def eventually(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


class FakeUpstream:
    """模擬已完成握手的 PVE 上游 duplex。"""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self._incoming: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if item is None:
            raise ConnectionError("upstream closed")
        return item

    async def send(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)

    # 測試控制面
    def feed_server(self, data: bytes) -> None:
        self._incoming.put_nowait(data)

    def close_from_server(self) -> None:
        self._incoming.put_nowait(None)


class FakeSubscriberWs:
    """模擬已 accept 的 FastAPI WebSocket 訂閱者。"""

    def __init__(self, frames: list[bytes] | None = None) -> None:
        self.sent: list[bytes] = []
        self.closed_code: int | None = None
        self._send_gate = asyncio.Event()
        self._send_gate.set()
        self._incoming: asyncio.Queue[bytes | None] = asyncio.Queue()
        for frame in frames or []:
            self._incoming.put_nowait(frame)

    async def receive_bytes(self) -> bytes:
        item = await self._incoming.get()
        if item is None:
            raise RuntimeError("client disconnected")
        return item

    async def send_bytes(self, data: bytes) -> None:
        await self._send_gate.wait()
        if self.closed_code is not None:
            raise RuntimeError("websocket closed")
        self.sent.append(bytes(data))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_code = code
        self._send_gate.set()
        self._incoming.put_nowait(None)

    # 測試控制面
    def freeze_send(self) -> None:
        self._send_gate.clear()

    def client_send(self, data: bytes) -> None:
        self._incoming.put_nowait(data)

    def disconnect(self) -> None:
        self._incoming.put_nowait(None)

    def payload_after_handshake(self) -> bytes:
        joined = b"".join(self.sent)
        assert joined.startswith(EXPECTED_HANDSHAKE_PREFIX)
        return joined[len(EXPECTED_HANDSHAKE_PREFIX) :]


@pytest.fixture
def upstream() -> FakeUpstream:
    return FakeUpstream()


@pytest.fixture
def manager(
    upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> VncSessionManager:
    async def fake_connect(
        self: VncSessionManager, vmid: int
    ) -> tuple[FakeUpstream, ServerInitInfo]:
        return upstream, INIT

    monkeypatch.setattr(VncSessionManager, "_connect_upstream", fake_connect)
    return VncSessionManager()


USER_A = uuid.uuid4()
USER_B = uuid.uuid4()
TEACHER = uuid.uuid4()
CLASS = uuid.uuid4()


async def _start(
    manager: VncSessionManager,
    *,
    mode: SessionMode = SessionMode.monitor,
    vmid: int = 100,
    class_id: uuid.UUID = CLASS,
) -> ClassroomSession:
    return await manager.start_session(
        vmid=vmid, mode=mode, class_id=class_id, started_by=TEACHER
    )


async def _attach(
    manager: VncSessionManager, session_id: str, user_id: uuid.UUID
) -> tuple[FakeSubscriberWs, asyncio.Task[None]]:
    ws = FakeSubscriberWs(frames=list(HANDSHAKE_CLIENT_FRAMES))
    task = asyncio.create_task(
        manager.attach_subscriber(session_id, user_id=user_id, websocket=ws)
    )
    await eventually(lambda: b"".join(ws.sent).startswith(EXPECTED_HANDSHAKE_PREFIX))
    return ws, task


class TestSessionLifecycle:
    async def test_duplicate_vmid_conflicts(self, manager: VncSessionManager) -> None:
        await _start(manager)
        with pytest.raises(ConflictError):
            await _start(manager)
        await manager.stop_session(manager.list_sessions()[0].id)

    async def test_initial_full_fbur_sent(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        session = await _start(manager)
        await eventually(lambda: FULL_FBUR in upstream.sent)
        await manager.stop_session(session.id)

    async def test_get_and_list_sessions(self, manager: VncSessionManager) -> None:
        session = await _start(manager, mode=SessionMode.broadcast, class_id=CLASS)
        assert manager.get_session(session.id) is not None
        assert manager.get_session("nope") is None
        assert [s.id for s in manager.list_sessions()] == [session.id]
        found = manager.find_broadcast_for_classes({CLASS})
        assert found is not None and found.id == session.id
        assert manager.find_broadcast_for_classes({uuid.uuid4()}) is None
        await manager.stop_session(session.id)
        assert manager.list_sessions() == []

    async def test_stop_session_closes_subscribers_and_fires_callback(
        self, manager: VncSessionManager
    ) -> None:
        ended: list[tuple[str, str]] = []

        async def on_end(session: ClassroomSession, reason: str) -> None:
            ended.append((session.id, reason))

        manager.on_session_end(on_end)
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        await manager.stop_session(session.id)
        await eventually(lambda: ws.closed_code is not None)
        await eventually(task.done)
        assert ended == [(session.id, "ended")]

    async def test_upstream_close_ends_session(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        ended: list[tuple[str, str]] = []

        async def on_end(session: ClassroomSession, reason: str) -> None:
            ended.append((session.id, reason))

        manager.on_session_end(on_end)
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        upstream.close_from_server()
        await eventually(lambda: manager.get_session(session.id) is None)
        await eventually(lambda: ws.closed_code is not None)
        await eventually(task.done)
        assert ended == [(session.id, "upstream_closed")]

    async def test_snapshot_lists_subscriber_user_ids_once_each(
        self, manager: VncSessionManager
    ) -> None:
        """快照的訂閱者使用者 id 依人去重：同一人兩條連線只算一次，斷線後移除。"""
        session = await _start(manager)
        _ws1, t1 = await _attach(manager, session.id, USER_A)
        _ws2, t2 = await _attach(manager, session.id, USER_A)
        ws_b, t_b = await _attach(manager, session.id, USER_B)
        snapshot = manager.get_session(session.id)
        assert snapshot is not None
        assert snapshot.subscriber_count == 3
        assert snapshot.subscriber_user_ids == frozenset({USER_A, USER_B})

        ws_b.disconnect()
        await eventually(
            lambda: (
                manager.get_session(session.id).subscriber_user_ids  # type: ignore[union-attr]
                == frozenset({USER_A})
            )
        )
        await eventually(t_b.done)
        await manager.stop_session(session.id)
        await asyncio.gather(t1, t2)

    async def test_attach_to_unknown_session_raises(
        self, manager: VncSessionManager
    ) -> None:
        ws = FakeSubscriberWs()
        with pytest.raises(NotFoundError):
            await manager.attach_subscriber("nope", user_id=USER_A, websocket=ws)


class TestStopSessionsForClass:
    async def test_stops_only_that_class_and_frees_vmids(
        self, manager: VncSessionManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """封存一個班級要把它的直播與監看都收掉，別班的 session 不受影響。"""

        # 每台各接一條上游：共用同一條的話，關掉第一台會連帶弄斷其他台，
        # 結束原因就變成「上游斷線」
        async def connect_own_upstream(
            self: VncSessionManager,  # noqa: ARG001
            vmid: int,  # noqa: ARG001
        ) -> tuple[FakeUpstream, ServerInitInfo]:
            return FakeUpstream(), INIT

        monkeypatch.setattr(
            VncSessionManager, "_connect_upstream", connect_own_upstream
        )
        other_class = uuid.uuid4()
        ended: list[tuple[str, str]] = []

        async def on_end(session: ClassroomSession, reason: str) -> None:
            ended.append((session.id, reason))

        manager.on_session_end(on_end)
        broadcast = await _start(
            manager, mode=SessionMode.broadcast, vmid=100, class_id=CLASS
        )
        monitor = await _start(manager, vmid=101, class_id=CLASS)
        other = await _start(
            manager, mode=SessionMode.broadcast, vmid=102, class_id=other_class
        )

        stopped = await manager.stop_sessions_for_class(CLASS)

        assert {session.id for session in stopped} == {broadcast.id, monitor.id}
        assert [session.id for session in manager.list_sessions()] == [other.id]
        assert manager.get_session_for_vmid(100) is None
        assert manager.get_session_for_vmid(101) is None
        assert manager.get_session_for_vmid(102) is not None
        assert sorted(ended) == sorted(
            [(broadcast.id, "class_archived"), (monitor.id, "class_archived")]
        )
        # 示範機停掉後可以再開新的直播
        await _start(
            manager, mode=SessionMode.broadcast, vmid=100, class_id=other_class
        )
        await manager.stop_session(other.id)

    async def test_stop_sessions_for_class_with_none_returns_empty(
        self, manager: VncSessionManager
    ) -> None:
        assert await manager.stop_sessions_for_class(uuid.uuid4()) == []
        assert manager.list_sessions() == []

    async def test_sync_variant_rejects_event_loop_thread(
        self, manager: VncSessionManager
    ) -> None:
        with pytest.raises(RuntimeError, match="await stop_sessions_for_class"):
            manager.stop_sessions_for_class_sync(uuid.uuid4())

    def test_sync_variant_stops_session_created_on_another_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同步封存路徑要把停止工作丟回 session 所在的 loop，不能開新 loop 關連線。"""

        async def fake_connect(
            self: VncSessionManager, vmid: int
        ) -> tuple[FakeUpstream, ServerInitInfo]:
            return FakeUpstream(), INIT

        monkeypatch.setattr(VncSessionManager, "_connect_upstream", fake_connect)
        manager = VncSessionManager()
        loop_ready = threading.Event()
        loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

        def run_loop() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop_holder["loop"] = loop
            loop_ready.set()
            loop.run_forever()
            loop.close()

        thread = threading.Thread(target=run_loop, daemon=True)
        thread.start()
        try:
            assert loop_ready.wait(timeout=5)
            loop = loop_holder["loop"]
            future = asyncio.run_coroutine_threadsafe(
                manager.start_session(
                    vmid=100,
                    mode=SessionMode.broadcast,
                    class_id=CLASS,
                    started_by=TEACHER,
                ),
                loop,
            )
            started = future.result(timeout=5)
            assert manager.get_session(started.id) is not None

            stopped = manager.stop_sessions_for_class_sync(CLASS)

            assert [session.id for session in stopped] == [started.id]
            assert manager.list_sessions() == []
            assert manager.get_session_for_vmid(100) is None
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=5)


class TestFanOut:
    async def test_fanout_order_consistent(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        session = await _start(manager)
        ws1, t1 = await _attach(manager, session.id, USER_A)
        ws2, t2 = await _attach(manager, session.id, USER_B)
        assert manager.get_session(session.id).subscriber_count == 2  # type: ignore[union-attr]

        # 跨分片餵入：兩個 FramebufferUpdate + Bell
        stream = FB_MSG_A + FB_MSG_B + BELL_MSG
        upstream.feed_server(stream[:10])
        upstream.feed_server(stream[10:])

        expected = FB_MSG_A + FB_MSG_B + BELL_MSG
        await eventually(lambda: ws1.payload_after_handshake() == expected)
        await eventually(lambda: ws2.payload_after_handshake() == expected)
        await manager.stop_session(session.id)
        await asyncio.gather(t1, t2)

    async def test_subscriber_waits_for_the_in_flight_keyframe_request(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        """開場就要過一張全畫面，進場的人跟著那一張，不必再要一次。"""
        session = await _start(manager)
        await eventually(lambda: upstream.sent.count(FULL_FBUR) == 1)
        ws, task = await _attach(manager, session.id, USER_A)
        await asyncio.sleep(0.05)
        assert upstream.sent.count(FULL_FBUR) == 1
        await manager.stop_session(session.id)
        await asyncio.wait_for(task, timeout=5)

    async def test_new_subscriber_gets_the_cached_keyframe(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        """已經有快取的整張畫面時，新訂閱者直接拿快取，不吵上游也不打擾全班。"""
        session = await _start(manager)
        await eventually(lambda: upstream.sent.count(FULL_FBUR) == 1)
        upstream.feed_server(FB_MSG_A)
        # pump 收滿一張後會立刻要增量更新，以此確認 keyframe 已經進快取
        await eventually(lambda: INCREMENTAL_FBUR in upstream.sent)
        ws1, t1 = await _attach(manager, session.id, USER_A)
        await eventually(lambda: ws1.payload_after_handshake() == FB_MSG_A)

        ws2, t2 = await _attach(manager, session.id, USER_B)
        await eventually(lambda: ws2.payload_after_handshake() == FB_MSG_A)
        assert upstream.sent.count(FULL_FBUR) == 1
        await manager.stop_session(session.id)
        await asyncio.gather(t1, t2)

    async def test_framebuffer_update_triggers_incremental_fbur(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        session = await _start(manager)
        upstream.feed_server(FB_MSG_A)
        await eventually(lambda: INCREMENTAL_FBUR in upstream.sent)
        # Bell 不觸發 FBUR
        count_before = upstream.sent.count(INCREMENTAL_FBUR)
        upstream.feed_server(BELL_MSG)
        await asyncio.sleep(0.05)
        assert upstream.sent.count(INCREMENTAL_FBUR) == count_before
        await manager.stop_session(session.id)

    async def test_queue_full_disconnects_subscriber(
        self,
        manager: VncSessionManager,
        upstream: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.core.config import settings

        monkeypatch.setattr(
            settings, "CLASSROOM_SUBSCRIBER_QUEUE_SIZE", 2, raising=False
        )
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        ws.freeze_send()
        # consumer 卡住：1 則在 send 中，2 則佔滿 queue，第 4 則觸發 QueueFull
        for _ in range(6):
            upstream.feed_server(FB_MSG_A)
        await eventually(lambda: ws.closed_code == 1013)
        await eventually(
            lambda: manager.get_session(session.id).subscriber_count == 0  # type: ignore[union-attr]
        )
        await eventually(task.done)
        await manager.stop_session(session.id)

    async def test_handshake_timeout_releases_the_slot(
        self,
        manager: VncSessionManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """握不完手就放掉名額，否則卡住的 client 會把訂閱名額佔光。"""
        from app.core.config import settings

        monkeypatch.setattr(
            settings, "CLASSROOM_HANDSHAKE_TIMEOUT_SECONDS", 0.05, raising=False
        )
        session = await _start(manager)
        ws = FakeSubscriberWs()  # 不送任何握手訊框
        with pytest.raises(TimeoutError):
            await manager.attach_subscriber(session.id, user_id=USER_A, websocket=ws)
        assert manager.get_session(session.id).subscriber_count == 0  # type: ignore[union-attr]
        await manager.stop_session(session.id)

    async def test_max_subscribers_limit(
        self,
        manager: VncSessionManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "CLASSROOM_MAX_SUBSCRIBERS", 1, raising=False)
        session = await _start(manager)
        ws1, t1 = await _attach(manager, session.id, USER_A)
        ws2 = FakeSubscriberWs(frames=list(HANDSHAKE_CLIENT_FRAMES))
        with pytest.raises(AppError):
            await manager.attach_subscriber(session.id, user_id=USER_B, websocket=ws2)
        await manager.stop_session(session.id)
        await asyncio.wait_for(t1, timeout=5)

    async def test_per_user_subscriber_limit(
        self,
        manager: VncSessionManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.services.classroom import vnc_session_manager as module

        monkeypatch.setattr(module, "_MAX_SUBSCRIBERS_PER_USER", 2, raising=False)
        session = await _start(manager)
        _ws1, t1 = await _attach(manager, session.id, USER_A)
        _ws2, t2 = await _attach(manager, session.id, USER_A)
        ws3 = FakeSubscriberWs(frames=list(HANDSHAKE_CLIENT_FRAMES))
        with pytest.raises(AppError) as exc_info:
            await manager.attach_subscriber(session.id, user_id=USER_A, websocket=ws3)
        assert exc_info.value.status_code == 429
        assert manager.get_session(session.id).subscriber_count == 2  # type: ignore[union-attr]
        await manager.stop_session(session.id)
        await asyncio.gather(t1, t2)

    async def test_subscriber_queue_byte_limit_disconnects_slow_consumer(
        self,
        manager: VncSessionManager,
        upstream: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.services.classroom import vnc_session_manager as module

        monkeypatch.setattr(
            module, "_SUBSCRIBER_QUEUE_MAX_BYTES", len(FB_MSG_A), raising=False
        )
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        ws.freeze_send()
        # 第一則被 consumer 拿去送出並卡住，第二則佔住佇列，
        # 第三則讓佇列位元組數超過上限，應直接斷開這位訂閱者
        for _ in range(3):
            upstream.feed_server(FB_MSG_A)
        await eventually(lambda: ws.closed_code == 1013)
        await eventually(
            lambda: manager.get_session(session.id).subscriber_count == 0  # type: ignore[union-attr]
        )
        await eventually(task.done)
        await manager.stop_session(session.id)


class TestControl:
    async def test_input_dropped_without_control(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        sent_before = list(upstream.sent)
        ws.client_send(KEY_EVENT)
        ws.client_send(POINTER_EVENT)
        ws.client_send(CLIENT_FBUR)  # 非輸入訊息也一律吞掉
        await asyncio.sleep(0.05)
        assert upstream.sent == sent_before
        await manager.stop_session(session.id)
        await asyncio.wait_for(task, timeout=5)

    async def test_controller_input_forwarded(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        await manager.set_controller(session.id, USER_A)
        ws.client_send(KEY_EVENT + POINTER_EVENT)
        await eventually(lambda: KEY_EVENT in upstream.sent)
        await eventually(lambda: POINTER_EVENT in upstream.sent)
        # FBUR 即使有控制權也吞掉
        sent_before = list(upstream.sent)
        ws.client_send(CLIENT_FBUR)
        await asyncio.sleep(0.05)
        assert upstream.sent == sent_before
        await manager.stop_session(session.id)
        await asyncio.wait_for(task, timeout=5)

    async def test_release_control_stops_forwarding(
        self, manager: VncSessionManager, upstream: FakeUpstream
    ) -> None:
        session = await _start(manager)
        ws, task = await _attach(manager, session.id, USER_A)
        await manager.set_controller(session.id, USER_A)
        await manager.set_controller(session.id, None)
        sent_before = list(upstream.sent)
        ws.client_send(KEY_EVENT)
        await asyncio.sleep(0.05)
        assert upstream.sent == sent_before
        await manager.stop_session(session.id)
        await asyncio.wait_for(task, timeout=5)

    async def test_is_input_blocked(self, manager: VncSessionManager) -> None:
        session = await _start(manager, vmid=100)
        assert manager.is_input_blocked(100) is False
        await manager.set_controller(session.id, TEACHER)
        assert manager.is_input_blocked(100) is True
        await manager.set_controller(session.id, None)
        assert manager.is_input_blocked(100) is False
        assert manager.is_input_blocked(999) is False
        await manager.stop_session(session.id)

    async def test_broadcast_mode_never_blocks_input(
        self, manager: VncSessionManager
    ) -> None:
        session = await _start(
            manager, mode=SessionMode.broadcast, vmid=200, class_id=CLASS
        )
        await manager.set_controller(session.id, TEACHER)
        assert manager.is_input_blocked(200) is False
        await manager.stop_session(session.id)

    async def test_set_controller_unknown_session_raises(
        self, manager: VncSessionManager
    ) -> None:
        with pytest.raises(NotFoundError):
            await manager.set_controller("nope", USER_A)
