"""教室信令 hub 與 vnc_proxy 輸入攔截（ConsoleInputFilter）測試。"""

import asyncio
import struct
import time
import uuid
from typing import Any

import pytest

from app.infrastructure.vnc.messages import (
    MAX_CLIENT_BUFFER,
    ClientMessageSplitter,
    ConsoleInputFilter,
    RfbStreamError,
)
from app.services.classroom.presence import ClassroomPresenceHub

U1 = uuid.uuid4()
U2 = uuid.uuid4()
C1 = uuid.uuid4()
C2 = uuid.uuid4()

KEY_EVENT = struct.pack(">BBxxI", 4, 1, 0x41)
POINTER_EVENT = struct.pack(">BBHH", 5, 1, 10, 20)
CUT_TEXT = struct.pack(">BxxxI", 6, 2) + b"hi"
FBUR = struct.pack(">BBHHHH", 3, 1, 0, 0, 800, 600)
SET_ENCODINGS = struct.pack(">BxH", 2, 1) + struct.pack(">i", 0)
# QEMU Client Message (255) / Extended Key Event (submessage 0)：共 12 bytes
QEMU_EXT_KEY = struct.pack(">BBHII", 255, 0, 1, 0x41, 30)


async def eventually(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


# ---------------------------------------------------------------------------
# ConsoleInputFilter（vnc_proxy 接管攔截核心），一律從握手的第一個 byte 開始餵
# ---------------------------------------------------------------------------

VNC_AUTH_HANDSHAKE = (
    b"RFB 003.008\n"
    + b"\x02"  # 安全類型：VNC auth
    + bytes([4, 5, 6, 255] * 4)  # 驗證回應的內容可能是任何值，包含輸入訊息的型別
    + b"\x01"  # ClientInit
)
NONE_HANDSHAKE = b"RFB 003.007\n" + b"\x01" + b"\x01"


def _connected_filter() -> ConsoleInputFilter:
    """握手已完成的過濾器。"""
    input_filter = ConsoleInputFilter()
    assert input_filter.feed(VNC_AUTH_HANDSHAKE, blocked=False) == [VNC_AUTH_HANDSHAKE]
    return input_filter


class TestConsoleInputFilter:
    @pytest.mark.parametrize("handshake", [VNC_AUTH_HANDSHAKE, NONE_HANDSHAKE])
    @pytest.mark.parametrize("chunk", [1, 5, 13, 4096])
    @pytest.mark.parametrize("blocked", [True, False])
    def test_full_stream_from_handshake(
        self, handshake: bytes, chunk: int, blocked: bool
    ) -> None:
        """任意分片都要認得握手長度；攔截時只有輸入被丟掉，其餘一個 byte 都不少。"""
        input_filter = ConsoleInputFilter()
        stream = (
            handshake
            + SET_ENCODINGS
            + KEY_EVENT
            + FBUR
            + QEMU_EXT_KEY
            + POINTER_EVENT
            + CUT_TEXT
            + FBUR
        )
        out = b"".join(
            frame
            for i in range(0, len(stream), chunk)
            for frame in input_filter.feed(stream[i : i + chunk], blocked=blocked)
        )
        assert not input_filter.out_of_sync
        assert out == (handshake + SET_ENCODINGS + FBUR + FBUR if blocked else stream)

    def test_handshake_bytes_are_forwarded_immediately(self) -> None:
        """伺服器要收到這一步才會送下一步，握手資料不能留在緩衝區。"""
        input_filter = ConsoleInputFilter()
        for byte in VNC_AUTH_HANDSHAKE:
            assert input_filter.feed(bytes([byte]), blocked=True) == [bytes([byte])]

    def test_boundary_sync_maintained_across_toggle(self) -> None:
        """未攔截時也持續切框，之後開啟攔截仍在正確邊界。"""
        input_filter = _connected_filter()
        # 先餵半個 KeyEvent（未攔截）
        assert input_filter.feed(KEY_EVENT[:5], blocked=False) == []
        # 補完 + 一個 FBUR（此時已被攔截）
        assert input_filter.feed(KEY_EVENT[5:] + FBUR, blocked=True) == [FBUR]
        # 釋放後恢復
        assert input_filter.feed(KEY_EVENT, blocked=False) == [KEY_EVENT]

    def test_held_input_is_released_once_when_block_starts(self) -> None:
        """接管那一刻按著的鍵與滑鼠按鈕要代為放開；已放開的不再送。"""
        input_filter = _connected_filter()
        released_key = struct.pack(">BBxxI", 4, 1, 0x42) + struct.pack(
            ">BBxxI", 4, 0, 0x42
        )
        input_filter.feed(
            released_key + KEY_EVENT + QEMU_EXT_KEY + POINTER_EVENT, blocked=False
        )

        out = b"".join(input_filter.feed(KEY_EVENT + FBUR, blocked=True))

        assert out == (
            struct.pack(">BBxxI", 4, 0, 0x41)
            + struct.pack(">BBHII", 255, 0, 0, 0x41, 30)
            + struct.pack(">BBHH", 5, 0, 10, 20)
            + FBUR
        )
        assert input_filter.feed(FBUR, blocked=True) == [FBUR]

    def test_lost_sync_passes_raw_until_blocked(self) -> None:
        """不認得的訊息：平常原樣轉發（一個 byte 都不能少），攔截中一律拋錯。"""
        input_filter = _connected_filter()
        assert input_filter.feed(KEY_EVENT[:3], blocked=False) == []
        bad = b"\x63junk"

        out = input_filter.feed(KEY_EVENT[3:] + FBUR + bad, blocked=False)

        assert b"".join(out) == KEY_EVENT + FBUR + bad
        assert input_filter.out_of_sync
        assert input_filter.feed(KEY_EVENT, blocked=False) == [KEY_EVENT]
        with pytest.raises(RfbStreamError):
            input_filter.feed(KEY_EVENT, blocked=True)

    def test_unknown_message_while_blocked_raises(self) -> None:
        input_filter = _connected_filter()
        with pytest.raises(RfbStreamError):
            input_filter.feed(b"\x63junk" + KEY_EVENT, blocked=True)

    @pytest.mark.parametrize(
        "handshake",
        [
            # 3.3 由伺服器決定安全類型，照 3.8 的長度算會差一個 byte
            b"RFB 003.003\n",
            b"RFB  +3. +8\n",
            b"RFB 003.008\n" + b"\x13",  # VeNCrypt：後續長度不固定
        ],
    )
    def test_unsupported_handshake(self, handshake: bytes) -> None:
        with pytest.raises(RfbStreamError):
            ConsoleInputFilter().feed(handshake, blocked=True)

        input_filter = ConsoleInputFilter()
        assert input_filter.feed(handshake, blocked=False) == [handshake]
        with pytest.raises(RfbStreamError):
            input_filter.feed(b"\x01" + KEY_EVENT, blocked=True)

    def test_oversized_buffer_never_forwards_a_gap(self) -> None:
        """超過緩衝上限時資料已被清掉，沒攔截也不能從中間接著送。"""
        input_filter = _connected_filter()
        input_filter.feed(CUT_TEXT[:9], blocked=False)
        with pytest.raises(RfbStreamError):
            input_filter.feed(
                FBUR * (MAX_CLIENT_BUFFER // len(FBUR) + 1), blocked=False
            )

    def test_large_message_is_split_for_pveproxy(self) -> None:
        """pveproxy 拒收超過 128 KiB 的訊框；大段剪貼簿要拆開送。"""
        input_filter = _connected_filter()
        text = struct.pack(">BxxxI", 6, 300_000) + b"x" * 300_000
        out = input_filter.feed(text, blocked=False)
        assert b"".join(out) == text
        assert max(len(frame) for frame in out) <= 128 * 1024

    def test_qemu_unknown_submessage_raises(self) -> None:
        splitter = ClientMessageSplitter()
        with pytest.raises(RfbStreamError):
            splitter.feed(b"\xff\x01" + b"\x00" * 10)


# ---------------------------------------------------------------------------
# ClassroomPresenceHub
# ---------------------------------------------------------------------------


class FakePresenceWs:
    def __init__(self, *, broken_send: bool = False) -> None:
        self.events: list[dict[str, Any]] = []
        self.broken_send = broken_send
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def receive_text(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise RuntimeError("client disconnected")
        return item

    async def send_json(self, data: dict[str, Any]) -> None:
        if self.broken_send:
            raise RuntimeError("dead connection")
        self.events.append(data)

    def disconnect(self) -> None:
        self._incoming.put_nowait(None)


async def _register(
    hub: ClassroomPresenceHub,
    user_id: uuid.UUID,
    class_ids: set[uuid.UUID],
    *,
    broken_send: bool = False,
) -> tuple[FakePresenceWs, "asyncio.Task[None]"]:
    ws = FakePresenceWs(broken_send=broken_send)
    task = asyncio.create_task(
        hub.register(user_id=user_id, class_ids=class_ids, websocket=ws)
    )
    await eventually(
        lambda: user_id in hub.online_user_ids_for_class(next(iter(class_ids)))
    )
    return ws, task


class TestClassroomPresenceHub:
    async def test_online_and_disconnect_cleanup(self) -> None:
        hub = ClassroomPresenceHub()
        ws1, t1 = await _register(hub, U1, {C1})
        ws2, t2 = await _register(hub, U2, {C1, C2})
        assert hub.online_user_ids_for_class(C1) == {U1, U2}
        assert hub.online_user_ids_for_class(C2) == {U2}

        ws1.disconnect()
        await eventually(lambda: hub.online_user_ids_for_class(C1) == {U2})
        ws2.disconnect()
        await eventually(lambda: hub.online_user_ids_for_class(C1) == set())
        await eventually(t1.done)
        await eventually(t2.done)

    async def test_broadcast_only_to_class(self) -> None:
        hub = ClassroomPresenceHub()
        ws1, t1 = await _register(hub, U1, {C1})
        ws2, t2 = await _register(hub, U2, {C2})
        event = {"type": "live_started", "session_id": "s1"}
        await hub.broadcast_to_class(C1, event)
        assert ws1.events == [event]
        assert ws2.events == []
        ws1.disconnect()
        ws2.disconnect()
        await eventually(t1.done)
        await eventually(t2.done)

    async def test_update_class_ids_refreshes_broadcast_and_online_filters(
        self,
    ) -> None:
        """登記後班級變動（轉 active、加入、移出）：更新快照後推播與
        上線名單要跟著新名單走，而不是登記時的舊名單。"""
        hub = ClassroomPresenceHub()
        ws1, t1 = await _register(hub, U1, {C1})
        ws2, t2 = await _register(hub, U2, {C1})
        assert hub.online_user_ids_for_class(C2) == set()

        # U1 的班級稍後才轉成 active（登記時還沒有），或被加入新班
        assert hub.update_class_ids(U1, {C2}) == 1
        assert hub.online_user_ids_for_class(C1) == {U2}
        assert hub.online_user_ids_for_class(C2) == {U1}

        event = {"type": "live_started", "session_id": "s1"}
        await hub.broadcast_to_class(C2, event)
        assert ws1.events == [event]
        assert ws2.events == []

        # 被移出後（名單變空）也不該再收到舊班級的事件
        assert hub.update_class_ids(U1, set()) == 1
        await hub.broadcast_to_class(C1, event)
        assert ws1.events == [event]
        assert ws2.events == [event]
        assert hub.online_user_ids_for_class(C1) == {U2}
        assert hub.update_class_ids(U1, {C1}) == 1

        ws1.disconnect()
        ws2.disconnect()
        await eventually(t1.done)
        await eventually(t2.done)

    async def test_send_to_user(self) -> None:
        hub = ClassroomPresenceHub()
        ws1, t1 = await _register(hub, U1, {C1})
        ws1b, t1b = await _register(hub, U1, {C1})  # 同一使用者兩個分頁
        ws2, t2 = await _register(hub, U2, {C1})
        event = {"type": "takeover_started"}
        await hub.send_to_user(U1, event)
        assert ws1.events == [event]
        assert ws1b.events == [event]
        assert ws2.events == []
        for ws in (ws1, ws1b, ws2):
            ws.disconnect()
        for task in (t1, t1b, t2):
            await eventually(task.done)

    async def test_stuck_connection_does_not_hold_up_the_class(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """一條送不出去的連線只能拖自己：逾時就被淘汰，其他人照收。"""
        from app.services.classroom import presence as presence_module

        monkeypatch.setattr(presence_module, "SEND_TIMEOUT_SECONDS", 0.05)

        class StuckWs(FakePresenceWs):
            async def send_json(self, data: dict[str, Any]) -> None:
                await asyncio.Event().wait()  # 永遠送不出去

        hub = ClassroomPresenceHub()
        stuck = StuckWs()
        stuck_task = asyncio.create_task(
            hub.register(user_id=U1, class_ids={C1}, websocket=stuck)
        )
        await eventually(lambda: U1 in hub.online_user_ids_for_class(C1))
        healthy, healthy_task = await _register(hub, U2, {C1})

        await hub.broadcast_to_class(C1, {"type": "live_started"})

        assert healthy.events == [{"type": "live_started"}]
        assert hub.online_user_ids_for_class(C1) == {U2}
        stuck.disconnect()
        healthy.disconnect()
        await eventually(stuck_task.done)
        await eventually(healthy_task.done)

    async def test_dead_connection_cleaned_on_broadcast(self) -> None:
        hub = ClassroomPresenceHub()
        ws1, t1 = await _register(hub, U1, {C1}, broken_send=True)
        ws2, t2 = await _register(hub, U2, {C1})
        await hub.broadcast_to_class(C1, {"type": "live_started"})
        # 死連線送不出去 → 自動移出線上名單；健康連線照收
        assert hub.online_user_ids_for_class(C1) == {U2}
        assert ws2.events == [{"type": "live_started"}]
        ws1.disconnect()
        ws2.disconnect()
        await eventually(t1.done)
        await eventually(t2.done)
