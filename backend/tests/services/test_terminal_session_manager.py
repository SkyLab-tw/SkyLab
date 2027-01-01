"""TerminalSessionManager：每台機器共用一條上游、保留與重播、大小同步、慢速連線、收尾。

不連真實 PVE：把 ``_connect_upstream`` 換成回傳假上游的替身。
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from app.core.config import settings
from app.services.resource import terminal_session_manager as module
from app.services.resource.terminal_session_manager import (
    DetachReason,
    TerminalSessionManager,
    TerminalUpstreamError,
)

VMID = 300


async def eventually(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


class FakeUpstream:
    """已經通過 termproxy 認證的 PVE 上游。"""

    def __init__(self) -> None:
        self.sent: list[str | bytes] = []
        self.closed = False
        self._incoming: asyncio.Queue[bytes | str | None] = asyncio.Queue()

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if item is None:
            raise ConnectionError("upstream closed")
        return item

    async def send(self, data: str | bytes) -> None:
        if self.closed:
            raise ConnectionError("upstream closed")
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)

    # 測試控制面
    def feed(self, data: bytes | str) -> None:
        self._incoming.put_nowait(data)

    def close_from_server(self) -> None:
        self._incoming.put_nowait(None)

    def typed(self) -> list[str | bytes]:
        """瀏覽器那邊來的內容（扣掉後端自己送的心跳）。"""
        return [frame for frame in self.sent if frame != "2"]


class FakeClient:
    """已經 accept 的瀏覽器 WebSocket。"""

    def __init__(self) -> None:
        self.sent: list[bytes | str] = []
        self._incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._send_gate = asyncio.Event()
        self._send_gate.set()

    async def receive(self) -> dict[str, Any]:
        item = await self._incoming.get()
        if item is None:
            return {"type": "websocket.disconnect", "code": 1000}
        return item

    async def send_bytes(self, data: bytes) -> None:
        await self._send_gate.wait()
        self.sent.append(bytes(data))

    async def send_text(self, data: str) -> None:
        await self._send_gate.wait()
        self.sent.append(data)

    # 測試控制面
    def say(self, text: str) -> None:
        self._incoming.put_nowait({"type": "websocket.receive", "text": text})

    def say_bytes(self, data: bytes) -> None:
        self._incoming.put_nowait({"type": "websocket.receive", "bytes": data})

    def leave(self) -> None:
        self._incoming.put_nowait(None)

    def freeze(self) -> None:
        self._send_gate.clear()

    def unfreeze(self) -> None:
        self._send_gate.set()

    @property
    def output(self) -> bytes:
        return b"".join(frame for frame in self.sent if isinstance(frame, bytes))

    @property
    def events(self) -> list[dict[str, Any]]:
        return [json.loads(frame) for frame in self.sent if isinstance(frame, str)]


class Harness:
    def __init__(self) -> None:
        self.manager = TerminalSessionManager()
        self.upstreams: list[FakeUpstream] = []
        self.tasks: list[asyncio.Task[DetachReason]] = []
        self.connect_delay = 0.0
        self.connect_error: Exception | None = None
        self.greeting = b""

    async def connect(self, vmid: int) -> tuple[FakeUpstream, bytes]:
        if self.connect_delay:
            await asyncio.sleep(self.connect_delay)
        if self.connect_error is not None:
            raise self.connect_error
        upstream = FakeUpstream()
        self.upstreams.append(upstream)
        return upstream, self.greeting

    def start(
        self, vmid: int = VMID, *, events: bool = False
    ) -> tuple[FakeClient, asyncio.Task[DetachReason]]:
        client = FakeClient()
        task = asyncio.create_task(self.manager.attach(vmid, client, events=events))
        self.tasks.append(task)
        return client, task

    async def attach(
        self, vmid: int = VMID, *, events: bool = False
    ) -> tuple[FakeClient, asyncio.Task[DetachReason]]:
        client, task = self.start(vmid, events=events)
        await eventually(lambda: client.output.startswith(b"OK"))
        return client, task


@pytest.fixture
async def h(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    harness = Harness()

    async def fake_connect(
        self: TerminalSessionManager, vmid: int
    ) -> tuple[FakeUpstream, bytes]:
        return await harness.connect(vmid)

    monkeypatch.setattr(TerminalSessionManager, "_connect_upstream", fake_connect)
    monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 60.0)
    yield harness
    await harness.manager.shutdown()
    # 關閉後每個 attach 都該結束；設上限是為了讓漏收的連線變成失敗而不是卡住整個測試
    await asyncio.wait_for(asyncio.gather(*harness.tasks, return_exceptions=True), 5)


SIZE_80_24 = {"type": "size", "cols": 80, "rows": 24}


class TestSharedSession:
    async def test_first_client_gets_ok_then_live_output(self, h: Harness) -> None:
        client, task = await h.attach()
        h.upstreams[0].feed(b"hello")
        await eventually(lambda: client.output == b"OKhello")

        client.leave()
        assert await asyncio.wait_for(task, 2) is DetachReason.client_left

    async def test_output_that_came_with_the_handshake_is_shown(
        self, h: Harness
    ) -> None:
        h.greeting = b"login: "
        client, _task = await h.attach()

        assert client.sent == [b"OKlogin: "]

    async def test_text_frames_from_the_upstream_reach_clients_as_bytes(
        self, h: Harness
    ) -> None:
        client, _task = await h.attach()
        h.upstreams[0].feed("héllo")
        await eventually(lambda: len(client.sent) == 2)

        assert client.sent[1] == "héllo".encode()

    async def test_two_clients_share_one_upstream_and_both_can_type(
        self, h: Harness
    ) -> None:
        student, _student_task = await h.attach()
        teacher, _teacher_task = await h.attach()

        student.say("0:2:ls")
        teacher.say("0:3:pwd")
        await eventually(lambda: len(h.upstreams[0].typed()) == 2)
        h.upstreams[0].feed(b"out")
        await eventually(
            lambda: student.output == b"OKout" and teacher.output == b"OKout"
        )

        assert sorted(h.upstreams[0].typed(), key=str) == ["0:2:ls", "0:3:pwd"]
        assert len(h.upstreams) == 1

    async def test_late_joiner_gets_replay_then_live_output_exactly_once(
        self, h: Harness
    ) -> None:
        student, _student_task = await h.attach()
        h.upstreams[0].feed(b"one")
        await eventually(lambda: student.output == b"OKone")

        teacher, _teacher_task = await h.attach()
        h.upstreams[0].feed(b"two")
        await eventually(lambda: teacher.output.endswith(b"two"))

        assert teacher.sent == [b"OKone", b"two"]

    async def test_simultaneous_first_opens_share_one_connection(
        self, h: Harness
    ) -> None:
        h.connect_delay = 0.05
        first, _first_task = h.start()
        second, _second_task = h.start()
        await eventually(
            lambda: first.output.startswith(b"OK") and second.output.startswith(b"OK")
        )

        assert len(h.upstreams) == 1

    async def test_failed_connection_is_reported_and_the_next_open_retries(
        self, h: Harness
    ) -> None:
        h.connect_error = TerminalUpstreamError("Proxmox connection failed")
        with pytest.raises(TerminalUpstreamError):
            await h.manager.attach(VMID, FakeClient())
        assert not h.manager.has_session(VMID)

        h.connect_error = None
        await h.attach()
        assert len(h.upstreams) == 1


class TestHoldAndReplay:
    async def test_reopening_within_the_hold_replays_what_was_on_screen(
        self, h: Harness
    ) -> None:
        first, task = await h.attach()
        h.upstreams[0].feed(b"hello")
        await eventually(lambda: first.output == b"OKhello")
        first.leave()
        await task
        # 沒有瀏覽器接著的期間，輸出照樣收進緩衝
        h.upstreams[0].feed(b" world")
        await asyncio.sleep(0.05)

        second, _task = await h.attach()

        assert second.sent[0] == b"OKhello world"
        assert len(h.upstreams) == 1
        assert not h.upstreams[0].closed

    async def test_session_is_closed_after_the_hold_period(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 0.05)
        client, task = await h.attach()
        client.leave()
        await task
        assert h.manager.has_session(VMID)

        await eventually(lambda: h.upstreams[0].closed)
        assert not h.manager.has_session(VMID)

    async def test_coming_back_cancels_the_pending_close(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 0.15)
        first, task = await h.attach()
        first.leave()
        await task

        await h.attach()
        await asyncio.sleep(0.3)

        assert not h.upstreams[0].closed

    async def test_leaving_again_restarts_the_hold_period(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 0.3)
        first, first_task = await h.attach()
        first.leave()
        await first_task
        second, second_task = await h.attach()
        await asyncio.sleep(0.2)
        second.leave()
        await second_task

        # 第一次離開起算的 0.3 秒已經過了，但保留時間要從第二次離開重新算
        await asyncio.sleep(0.2)
        assert not h.upstreams[0].closed

        await eventually(lambda: h.upstreams[0].closed)

    async def test_hold_disabled_closes_as_soon_as_the_last_client_leaves(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 0)
        client, task = await h.attach()
        client.leave()
        await task

        await eventually(lambda: h.upstreams[0].closed, timeout=0.5)
        assert not h.manager.has_session(VMID)

    async def test_opening_after_the_hold_expired_starts_a_fresh_session(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 0.05)
        first, task = await h.attach()
        h.upstreams[0].feed(b"old")
        await eventually(lambda: first.output == b"OKold")
        first.leave()
        await task
        await eventually(lambda: h.upstreams[0].closed)

        second, _task = await h.attach()

        assert second.sent == [b"OK"]
        assert len(h.upstreams) == 2

    async def test_replay_keeps_only_the_configured_amount(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_REPLAY_BUFFER_BYTES", 4)
        first, task = await h.attach()
        h.upstreams[0].feed(b"abcd")
        h.upstreams[0].feed(b"efgh")
        await eventually(lambda: first.output == b"OKabcdefgh")
        first.leave()
        await task

        second, _task = await h.attach()

        assert second.sent[0] == b"OKefgh"

    async def test_oldest_held_session_is_closed_when_too_many_are_held(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_MAX_DETACHED_SESSIONS", 1)
        first, first_task = await h.attach(301)
        first.leave()
        await first_task
        second, second_task = await h.attach(302)
        second.leave()
        await second_task

        await eventually(lambda: h.upstreams[0].closed)
        assert not h.manager.has_session(301)
        assert h.manager.has_session(302)

    async def test_sessions_in_use_do_not_count_toward_the_held_limit(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_MAX_DETACHED_SESSIONS", 1)
        await h.attach(301)
        leaving, task = await h.attach(302)
        leaving.leave()
        await task
        await asyncio.sleep(0.05)

        assert h.manager.has_session(301)
        assert h.manager.has_session(302)

    async def test_output_is_read_slowly_while_nobody_is_attached(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 每秒 100 位元組：讀完第一塊 100 位元組後要等 1 秒才讀下一塊
        monkeypatch.setattr(module, "_DETACHED_BYTES_PER_SECOND", 100)
        client, task = await h.attach()
        client.leave()
        await task
        h.upstreams[0].feed(b"a" * 100)
        h.upstreams[0].feed(b"b" * 100)
        await asyncio.sleep(0.1)

        viewer, _task = await h.attach()

        assert viewer.sent[0] == b"OK" + b"a" * 100
        # 有人接回來就不再限速：下一塊不必等滿那 1 秒
        await eventually(lambda: viewer.output.endswith(b"b" * 100), timeout=0.4)


class TestUpstreamEnd:
    async def test_clients_are_released_when_the_container_side_closes(
        self, h: Harness
    ) -> None:
        client, task = await h.attach()
        h.upstreams[0].feed(b"bye")
        h.upstreams[0].close_from_server()

        assert await asyncio.wait_for(task, 2) is DetachReason.session_ended
        # 結束前收到的輸出要送完才放人
        assert client.output == b"OKbye"
        assert not h.manager.has_session(VMID)
        assert h.upstreams[0].closed

    async def test_typing_after_the_upstream_died_ends_the_client_cleanly(
        self, h: Harness
    ) -> None:
        client, task = await h.attach()
        h.upstreams[0].closed = True

        client.say("0:1:a")

        assert await asyncio.wait_for(task, 2) is DetachReason.session_ended
        assert not h.manager.has_session(VMID)

    async def test_connection_cancelled_twice_still_releases_the_session(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TERMINAL_SESSION_IDLE_SECONDS", 0.05)
        _client, task = await h.attach()

        # 取消後收尾途中又被取消一次（框架在關閉連線時會這樣做）：收尾不能半途而廢
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        await eventually(lambda: h.upstreams[0].closed)
        assert not h.manager.has_session(VMID)

    async def test_shutdown_closes_every_session(self, h: Harness) -> None:
        _attached, attached_task = await h.attach(301)
        held, held_task = await h.attach(302)
        held.leave()
        await held_task

        await h.manager.shutdown()

        assert all(upstream.closed for upstream in h.upstreams)
        assert await asyncio.wait_for(attached_task, 2) is DetachReason.session_ended
        assert not h.manager.has_session(301)
        assert not h.manager.has_session(302)


class TestInputAndSize:
    async def test_last_resize_wins_and_other_viewers_are_told(
        self, h: Harness
    ) -> None:
        student, _student_task = await h.attach(events=True)
        teacher, _teacher_task = await h.attach(events=True)

        student.say("1:80:24:")
        await eventually(lambda: teacher.events == [SIZE_80_24])
        teacher.say("1:120:40:")
        await eventually(
            lambda: student.events == [{"type": "size", "cols": 120, "rows": 40}]
        )

        assert h.upstreams[0].typed() == ["1:80:24:", "1:120:40:"]
        # 自己調的大小不會再通知自己
        assert teacher.events == [SIZE_80_24]

    async def test_repeating_the_current_size_is_not_sent_again(
        self, h: Harness
    ) -> None:
        client, _task = await h.attach()
        client.say("1:80:24:")
        client.say("1:80:24:")
        client.say("0:1:a")
        await eventually(lambda: h.upstreams[0].typed()[-1:] == ["0:1:a"])

        assert h.upstreams[0].typed() == ["1:80:24:", "0:1:a"]

    async def test_viewers_that_did_not_ask_for_events_get_terminal_output_only(
        self, h: Harness
    ) -> None:
        plain, _plain_task = await h.attach()
        other, _other_task = await h.attach(events=True)
        other.say("1:80:24:")
        await eventually(lambda: h.upstreams[0].typed() == ["1:80:24:"])
        h.upstreams[0].feed(b"x")
        await eventually(lambda: plain.output == b"OKx")

        assert all(isinstance(frame, bytes) for frame in plain.sent)

    async def test_new_viewer_learns_the_current_size_before_the_replay(
        self, h: Harness
    ) -> None:
        student, _student_task = await h.attach(events=True)
        student.say("1:80:24:")
        h.upstreams[0].feed(b"x")
        await eventually(
            lambda: student.output == b"OKx" and h.upstreams[0].typed() != []
        )

        teacher, _teacher_task = await h.attach(events=True)

        assert json.loads(teacher.sent[0]) == SIZE_80_24
        assert teacher.sent[1] == b"OKx"

    async def test_malformed_resize_is_dropped(self, h: Harness) -> None:
        client, _task = await h.attach()
        client.say("1:80:24:")
        for frame in ("1:abc:24:", "1:0:24:", "1:80:99999:", "1:80", "0:1:a"):
            client.say(frame)
        await eventually(lambda: h.upstreams[0].typed()[-1:] == ["0:1:a"])

        # 壞掉的訊框不能蓋掉原本的大小，也不能讓這個連線斷掉
        assert h.upstreams[0].typed() == ["1:80:24:", "0:1:a"]

    async def test_binary_frames_from_the_client_are_understood(
        self, h: Harness
    ) -> None:
        client, _task = await h.attach()
        client.say_bytes(b"1:90:20:")
        client.say_bytes(b"0:1:a")
        await eventually(lambda: len(h.upstreams[0].typed()) == 2)

        assert h.upstreams[0].typed() == ["1:90:20:", b"0:1:a"]

    async def test_client_pings_stay_local(self, h: Harness) -> None:
        client, _task = await h.attach()
        client.say("2")
        client.say("0:1:a")
        await eventually(lambda: h.upstreams[0].sent[-1:] == ["0:1:a"])

        assert h.upstreams[0].sent == ["0:1:a"]

    async def test_backend_keeps_the_upstream_alive_while_nobody_is_attached(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "_KEEPALIVE_SECONDS", 0.02)
        client, task = await h.attach()
        client.leave()
        await task
        before = h.upstreams[0].sent.count("2")

        await eventually(lambda: h.upstreams[0].sent.count("2") >= before + 2)


class TestSlowViewers:
    async def test_stalled_viewer_slows_output_down_instead_of_losing_it(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "_SUBSCRIBER_QUEUE_SIZE", 2)
        client, _task = await h.attach()
        client.freeze()
        for number in range(6):
            h.upstreams[0].feed(b"%d" % number)
        await asyncio.sleep(0.05)

        client.unfreeze()

        await eventually(lambda: client.output == b"OK012345")

    async def test_viewer_that_never_catches_up_is_dropped_and_the_rest_carry_on(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "_SUBSCRIBER_QUEUE_SIZE", 2)
        monkeypatch.setattr(module, "_SLOW_SUBSCRIBER_SECONDS", 0.05)
        stuck, stuck_task = await h.attach()
        healthy, _healthy_task = await h.attach()
        stuck.freeze()
        for number in range(6):
            h.upstreams[0].feed(b"%d" % number)

        assert await asyncio.wait_for(stuck_task, 2) is DetachReason.too_slow
        await eventually(lambda: healthy.output == b"OK012345")
        assert h.manager.has_session(VMID)
        assert not h.upstreams[0].closed

    async def test_resize_while_viewer_queue_is_full_waits_for_it_to_catch_up(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "_SUBSCRIBER_QUEUE_SIZE", 2)
        student, _student_task = await h.attach(events=True)
        teacher, teacher_task = await h.attach(events=True)
        teacher.freeze()
        for number in range(4):
            h.upstreams[0].feed(b"%d" % number)
        # 讓上游把老師的佇列塞滿並停在等它消化；此時調整大小不能把老師踢掉
        await asyncio.sleep(0.05)

        student.say("1:80:24:")
        student.say("1:120:40:")
        await eventually(lambda: h.upstreams[0].typed() == ["1:80:24:", "1:120:40:"])
        await asyncio.sleep(0.05)
        assert not teacher_task.done()

        teacher.unfreeze()
        await eventually(
            lambda: (
                teacher.output == b"OK0123"
                and teacher.events == [{"type": "size", "cols": 120, "rows": 40}]
            )
        )
        assert not teacher_task.done()
        assert h.manager.has_session(VMID)
        assert not h.upstreams[0].closed

    async def test_queued_resize_does_not_overwrite_a_newer_pending_resize(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "_SUBSCRIBER_QUEUE_SIZE", 2)
        student, _student_task = await h.attach(events=True)
        teacher, teacher_task = await h.attach(events=True)
        teacher.freeze()
        # 讓寫入迴圈停在送第一筆輸出的途中，佇列是空的
        h.upstreams[0].feed(b"0")
        await asyncio.sleep(0.05)
        # 佇列還有空間時先送一次調整，之後再塞滿佇列、送較新的調整
        student.say("1:80:24:")
        await eventually(lambda: h.upstreams[0].typed() == ["1:80:24:"])
        await asyncio.sleep(0.05)
        h.upstreams[0].feed(b"1")
        await asyncio.sleep(0.05)
        student.say("1:120:40:")
        await eventually(lambda: h.upstreams[0].typed() == ["1:80:24:", "1:120:40:"])
        await asyncio.sleep(0.05)
        assert not teacher_task.done()

        teacher.unfreeze()
        await eventually(
            lambda: (
                teacher.output == b"OK01"
                and bool(teacher.events)
                and teacher.events[-1] == {"type": "size", "cols": 120, "rows": 40}
            )
        )
        assert not teacher_task.done()
        assert h.manager.has_session(VMID)
        assert not h.upstreams[0].closed
