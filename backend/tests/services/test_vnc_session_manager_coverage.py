"""app.services.classroom.vnc_session_manager 的分支覆蓋測試（上游連線、收尾與回呼失敗）。"""

import asyncio
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.infrastructure.vnc.handshake import PIXEL_FORMAT_32BPP, ServerInitInfo
from app.models import TeachingClassStatus
from app.services.classroom import vnc_session_manager as module
from app.services.classroom.vnc_session_manager import (
    ClassroomSession,
    SessionMode,
    VncSessionManager,
    _SessionState,
    _Subscriber,
)

INIT = ServerInitInfo(
    width=640, height=480, pixel_format=PIXEL_FORMAT_32BPP, name=b"vm"
)

# conftest 預設換掉的複查方法：要測複查本身的測試換回來，再換 _class_still_watchable
_REAL_RECHECK = VncSessionManager._recheck_class_still_watchable


class _ScriptedUpstream:
    """依序回傳預先排好的訊框，排完就當上游斷線。"""

    def __init__(self, frames: list[str | bytes] | None = None) -> None:
        self.frames = list(frames or [])
        self.sent: list[bytes] = []
        self.closed = False
        self.close_error: Exception | None = None

    async def recv(self) -> str | bytes:
        if not self.frames:
            raise ConnectionError("upstream closed")
        return self.frames.pop(0)

    async def send(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    async def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class _QuietSocket:
    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None


def _state(
    upstream: Any | None = None, *, mode: SessionMode = SessionMode.monitor
) -> _SessionState:
    return _SessionState(
        session_id=uuid.uuid4().hex,
        vmid=4242,
        mode=mode,
        class_id=uuid.uuid4(),
        started_by=uuid.uuid4(),
        upstream=upstream or _ScriptedUpstream(),
        init=INIT,
    )


async def test_start_session_releases_vmid_when_upstream_fails() -> None:
    manager = VncSessionManager()

    async def fail(_vmid: int) -> Any:
        raise ConnectionError("pve unreachable")

    manager._connect_upstream = fail  # type: ignore[method-assign]

    with pytest.raises(ProxmoxError) as exc_info:
        await manager.start_session(
            vmid=1,
            mode=SessionMode.monitor,
            class_id=uuid.uuid4(),
            started_by=uuid.uuid4(),
        )
    assert exc_info.value.status_code == 502
    assert manager.get_session_for_vmid(1) is None
    assert manager._vmid_index == {}


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("handshake timed out"),
        httpx.ConnectError("node unreachable"),
    ],
)
async def test_start_session_converts_upstream_connect_failures(
    error: Exception,
) -> None:
    manager = VncSessionManager()

    async def fail(_vmid: int) -> Any:
        raise error

    manager._connect_upstream = fail  # type: ignore[method-assign]

    with pytest.raises(ProxmoxError) as exc_info:
        await manager.start_session(
            vmid=2,
            mode=SessionMode.broadcast,
            class_id=uuid.uuid4(),
            started_by=uuid.uuid4(),
        )
    assert exc_info.value.status_code == 502
    assert manager._vmid_index == {}


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("no connection"),
        KeyError("ticket"),
        ValueError("bad json"),
        asyncio.CancelledError(),
    ],
)
async def test_start_session_releases_vmid_on_unexpected_upstream_error(
    error: BaseException,
) -> None:
    manager = VncSessionManager()

    async def fail(_vmid: int) -> Any:
        raise error

    manager._connect_upstream = fail  # type: ignore[method-assign]

    with pytest.raises(type(error)) as exc_info:
        await manager.start_session(
            vmid=3,
            mode=SessionMode.monitor,
            class_id=uuid.uuid4(),
            started_by=uuid.uuid4(),
        )
    assert exc_info.value is error
    assert manager._vmid_index == {}

    async def succeed(_vmid: int) -> Any:
        return _ScriptedUpstream(), INIT

    manager._connect_upstream = succeed  # type: ignore[method-assign]
    session = await manager.start_session(
        vmid=3,
        mode=SessionMode.monitor,
        class_id=uuid.uuid4(),
        started_by=uuid.uuid4(),
    )
    assert session.vmid == 3
    assert manager._vmid_index == {3: session.id}
    await manager.stop_session(session.id)
    assert manager._vmid_index == {}


class _BlockingUpstream:
    """一直等訊框的上游：session 開起來後 pump 不會自己收尾。"""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self._released = asyncio.Event()

    async def recv(self) -> str | bytes:
        await self._released.wait()
        raise ConnectionError("upstream closed")

    async def send(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    async def close(self) -> None:
        self.closed = True
        self._released.set()


async def _wait_for_pending(manager: VncSessionManager) -> None:
    for _ in range(100):
        if manager._pending_starts:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("start_session did not register a pending start")


async def test_start_session_discarded_when_class_stopped_while_connecting() -> None:
    """連線期間班級被停掉（封存）：連線完成後不要把 session 放進 _sessions。"""
    manager = VncSessionManager()
    released = asyncio.Event()
    upstream = _ScriptedUpstream()

    async def slow_connect(_vmid: int) -> Any:
        await released.wait()
        return upstream, INIT

    manager._connect_upstream = slow_connect  # type: ignore[method-assign]
    class_id = uuid.uuid4()
    task = asyncio.create_task(
        manager.start_session(
            vmid=11,
            mode=SessionMode.broadcast,
            class_id=class_id,
            started_by=uuid.uuid4(),
        )
    )
    await _wait_for_pending(manager)
    # 這個時間點 _sessions 還沒有這個 session，stop 只能標記 pending
    assert await manager.stop_sessions_for_class(class_id) == []
    released.set()

    with pytest.raises(BadRequestError) as exc_info:
        await task
    assert exc_info.value.status_code == 400
    assert upstream.closed is True
    assert manager.list_sessions() == []
    assert manager._vmid_index == {}
    assert manager._pending_starts == {}
    assert manager._invalidated_starts == set()


async def test_start_session_not_discarded_when_other_class_stopped() -> None:
    """停掉別的班級不影響連線中的開始。"""
    manager = VncSessionManager()
    released = asyncio.Event()

    async def slow_connect(_vmid: int) -> Any:
        await released.wait()
        return _BlockingUpstream(), INIT

    manager._connect_upstream = slow_connect  # type: ignore[method-assign]
    task = asyncio.create_task(
        manager.start_session(
            vmid=12,
            mode=SessionMode.monitor,
            class_id=uuid.uuid4(),
            started_by=uuid.uuid4(),
        )
    )
    await _wait_for_pending(manager)
    assert await manager.stop_sessions_for_class(uuid.uuid4()) == []
    released.set()

    session = await task
    assert manager.get_session(session.id) is not None
    await manager.stop_session(session.id)


async def test_start_session_discards_pending_mark_when_connect_fails() -> None:
    """連線期間被標記、連線又失敗時，pending 與失效標記都要清掉。"""
    manager = VncSessionManager()
    released = asyncio.Event()

    async def slow_fail(_vmid: int) -> Any:
        await released.wait()
        raise ConnectionError("pve unreachable")

    manager._connect_upstream = slow_fail  # type: ignore[method-assign]
    class_id = uuid.uuid4()
    task = asyncio.create_task(
        manager.start_session(
            vmid=13,
            mode=SessionMode.monitor,
            class_id=class_id,
            started_by=uuid.uuid4(),
        )
    )
    await _wait_for_pending(manager)
    await manager.stop_sessions_for_class(class_id)
    released.set()

    with pytest.raises(ProxmoxError):
        await task
    assert manager._pending_starts == {}
    assert manager._invalidated_starts == set()
    assert manager._vmid_index == {}


async def test_start_session_discarded_when_class_recheck_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """連線完成後複查班級已經不是 active：關上游、清佔位並回錯誤。"""
    manager = VncSessionManager()
    upstream = _ScriptedUpstream()

    async def succeed(_vmid: int) -> Any:
        return upstream, INIT

    manager._connect_upstream = succeed  # type: ignore[method-assign]

    def not_watchable(_class_id: uuid.UUID) -> None:
        raise BadRequestError("class no longer available")

    monkeypatch.setattr(
        VncSessionManager, "_recheck_class_still_watchable", _REAL_RECHECK
    )
    monkeypatch.setattr(module, "_class_still_watchable", not_watchable)

    with pytest.raises(BadRequestError):
        await manager.start_session(
            vmid=14,
            mode=SessionMode.monitor,
            class_id=uuid.uuid4(),
            started_by=uuid.uuid4(),
        )
    assert upstream.closed is True
    assert manager.list_sessions() == []
    assert manager._vmid_index == {}


async def test_start_session_propagates_unexpected_recheck_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """複查查詢本身出錯時照樣擋下並往外拋，不要默默當成還能看。"""
    manager = VncSessionManager()
    upstream = _ScriptedUpstream()

    async def succeed(_vmid: int) -> Any:
        return upstream, INIT

    manager._connect_upstream = succeed  # type: ignore[method-assign]

    def broken(_class_id: uuid.UUID) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        VncSessionManager, "_recheck_class_still_watchable", _REAL_RECHECK
    )
    monkeypatch.setattr(module, "_class_still_watchable", broken)

    with caplog.at_level(logging.ERROR, logger=module.__name__):
        with pytest.raises(RuntimeError, match="database unavailable"):
            await manager.start_session(
                vmid=15,
                mode=SessionMode.broadcast,
                class_id=uuid.uuid4(),
                started_by=uuid.uuid4(),
            )
    assert "start revalidation failed" in caplog.text
    assert upstream.closed is True
    assert manager._vmid_index == {}


async def test_start_session_discarded_when_class_stopped_during_recheck() -> None:
    """複查 await 期間班級被停掉時，pending 還在才標記得到：不要放進 _sessions。

    複查剛好在封存 commit 前讀到 active 時，第二次確認要擋下，
    並清掉 pending、失效標記與 vmid 佔位、關掉上游。
    """
    manager = VncSessionManager()
    upstream = _ScriptedUpstream()

    async def succeed(_vmid: int) -> Any:
        return upstream, INIT

    manager._connect_upstream = succeed  # type: ignore[method-assign]
    class_id = uuid.uuid4()

    async def stop_during_recheck(*, class_id: uuid.UUID) -> None:
        # 複查 await 期間封存路徑進來：pending 還沒 pop 才標記得到
        await manager.stop_sessions_for_class(class_id)

    manager._recheck_class_still_watchable = stop_during_recheck  # type: ignore[method-assign]

    with pytest.raises(BadRequestError) as exc_info:
        await manager.start_session(
            vmid=16,
            mode=SessionMode.broadcast,
            class_id=class_id,
            started_by=uuid.uuid4(),
        )
    assert exc_info.value.status_code == 400
    assert upstream.closed is True
    assert manager.list_sessions() == []
    assert manager._vmid_index == {}
    assert manager._pending_starts == {}
    assert manager._invalidated_starts == set()


def test_class_still_watchable_rejects_missing_and_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """複查只認存在且 active 的班級：查不到回 404、不是 active 回 400。"""
    found: dict[str, Any] = {}

    class _FakeSession:
        def __init__(self, _engine: Any) -> None:
            pass

        def __enter__(self) -> "_FakeSession":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def get(self, _model: Any, _class_id: uuid.UUID) -> Any:
            return found.get("row")

    monkeypatch.setattr("app.core.db.engine", object())
    monkeypatch.setattr("sqlmodel.Session", _FakeSession)

    class_id = uuid.uuid4()
    with pytest.raises(NotFoundError):
        module._class_still_watchable(class_id)

    found["row"] = SimpleNamespace(status=TeachingClassStatus.archived)
    with pytest.raises(BadRequestError):
        module._class_still_watchable(class_id)

    found["row"] = SimpleNamespace(status=TeachingClassStatus.active)
    module._class_still_watchable(class_id)


async def test_stop_unknown_session_is_noop() -> None:
    manager = VncSessionManager()
    await manager.stop_session("missing")
    assert manager.list_sessions() == []


async def test_idle_check_skips_closed_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_IDLE_GRACE_SECONDS", 0)
    manager = VncSessionManager()
    state = _state()
    state.closed = True
    finalized: list[str] = []

    async def finalize(_state: _SessionState, *, reason: str) -> None:
        finalized.append(reason)

    manager._finalize = finalize  # type: ignore[method-assign]
    await manager._idle_check(state)
    assert finalized == []


async def test_controller_released_callback_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(module, "_IDLE_GRACE_SECONDS", 0)
    manager = VncSessionManager()
    state = _state()
    state.controller_user_id = uuid.uuid4()
    state.add_subscriber(
        _Subscriber(
            user_id=uuid.uuid4(),
            websocket=_QuietSocket(),  # type: ignore[arg-type]
            queue=asyncio.Queue(),
        )
    )
    released: list[ClassroomSession] = []

    async def broken(_snapshot: ClassroomSession) -> None:
        raise RuntimeError("push failed")

    async def record(snapshot: ClassroomSession) -> None:
        released.append(snapshot)

    manager.on_controller_released(broken)
    manager.on_controller_released(record)

    with caplog.at_level(logging.ERROR, logger=module.__name__):
        await manager._idle_check(state)

    assert state.controller_user_id is None
    assert [snap.controller_user_id for snap in released] == [None]
    assert "Classroom controller released callback failed" in caplog.text


async def test_pump_ignores_text_frames_then_finalizes() -> None:
    manager = VncSessionManager()
    upstream = _ScriptedUpstream(["text frame"])
    state = _state(upstream, mode=SessionMode.broadcast)
    manager._sessions[state.id] = state
    manager._vmid_index[state.vmid] = state.id
    ended: list[str] = []

    async def on_end(_snapshot: ClassroomSession, reason: str) -> None:
        ended.append(reason)

    manager.on_session_end(on_end)
    await manager._pump(state)

    assert state.closed is True
    assert ended == ["upstream_closed"]
    # 只送過開場的整張畫面請求，文字訊框沒有觸發任何東西
    assert len(upstream.sent) == 1


async def test_record_delta_drops_keyframe_when_byte_limit_exceeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "_KEYFRAME_DELTA_MAX_BYTES", 25, raising=False)
    state = _state()
    state.remember_keyframe(b"k" * 10)
    # keyframe 10 + 補差 15 剛好等於上限，還留得下
    state.record_delta(b"a" * 15)
    assert state.keyframe is not None
    assert state.keyframe_deltas == [b"a" * 15]
    assert state.keyframe_deltas_bytes == 15
    state.record_delta(b"b")
    assert state.keyframe is None
    assert state.keyframe_deltas == []
    assert state.keyframe_deltas_bytes == 0


async def test_record_delta_counts_keyframe_toward_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """補差本身沒超過上限，但加上 keyframe 就超過時也要放棄快取。"""
    monkeypatch.setattr(module, "_KEYFRAME_DELTA_MAX_BYTES", 25, raising=False)
    state = _state()
    state.remember_keyframe(b"k" * 10)
    # 只算補差是 16，未超過 25；加上 keyframe 的 10 就超過了
    state.record_delta(b"a" * 16)
    assert state.keyframe is None
    assert state.keyframe_deltas == []
    assert state.keyframe_deltas_bytes == 0


class _FailingUpstream(_ScriptedUpstream):
    async def recv(self) -> str | bytes:
        raise RuntimeError("parser exploded")


async def test_pump_logs_internal_error_and_uses_internal_error_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = VncSessionManager()
    state = _state(_FailingUpstream(), mode=SessionMode.broadcast)
    manager._sessions[state.id] = state
    manager._vmid_index[state.vmid] = state.id
    ended: list[str] = []

    async def on_end(_snapshot: ClassroomSession, reason: str) -> None:
        ended.append(reason)

    manager.on_session_end(on_end)
    with caplog.at_level(logging.ERROR, logger=module.__name__):
        await manager._pump(state)

    assert state.closed is True
    assert ended == ["internal_error"]
    assert f"Classroom session {state.id} failed" in caplog.text
    assert "RuntimeError: parser exploded" in caplog.text


class _HangingCloseSocket:
    async def close(self, code: int = 1000, reason: str = "") -> None:
        await asyncio.sleep(3600)


async def test_finalize_does_not_wait_for_a_hanging_subscriber_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "_CLOSE_TIMEOUT_SECONDS", 0.05, raising=False)
    manager = VncSessionManager()
    state = _state()
    state.add_subscriber(
        _Subscriber(
            user_id=uuid.uuid4(),
            websocket=_HangingCloseSocket(),  # type: ignore[arg-type]
            queue=asyncio.Queue(),
        )
    )
    state.add_subscriber(
        _Subscriber(
            user_id=uuid.uuid4(),
            websocket=_QuietSocket(),  # type: ignore[arg-type]
            queue=asyncio.Queue(),
        )
    )
    calls: list[str] = []

    async def record(_snapshot: ClassroomSession, reason: str) -> None:
        calls.append(reason)

    manager.on_session_end(record)
    await asyncio.wait_for(manager._finalize(state, reason="ended"), timeout=1.0)
    assert calls == ["ended"]
    assert state.subscribers == {}


async def test_finalize_twice_and_end_callback_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = VncSessionManager()
    upstream = _ScriptedUpstream()
    upstream.close_error = RuntimeError("already gone")
    state = _state(upstream)
    calls: list[str] = []

    async def broken(_snapshot: ClassroomSession, _reason: str) -> None:
        raise RuntimeError("callback failed")

    async def record(_snapshot: ClassroomSession, reason: str) -> None:
        calls.append(reason)

    manager.on_session_end(broken)
    manager.on_session_end(record)

    with caplog.at_level(logging.ERROR, logger=module.__name__):
        await manager._finalize(state, reason="ended")
        await manager._finalize(state, reason="again")

    assert calls == ["ended"]
    assert "Classroom session end callback failed" in caplog.text


class _FakeWs:
    def __init__(self, *, close_error: Exception | None = None) -> None:
        self.closed = False
        self.close_error = close_error

    async def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def fake_pve(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {}

    def find_resource(vmid: int) -> dict[str, Any]:
        calls["find"] = vmid
        return {"node": "pve1"}

    async def get_session_ticket(node: str) -> tuple[str, str]:
        calls["ticket_node"] = node
        return "cookie", "csrf"

    async def get_vnc_ticket_with_session(
        node: str, vmid: int, cookie: str, csrf: str
    ) -> dict[str, Any]:
        calls["vnc"] = (node, vmid, cookie, csrf)
        return {"ticket": 12345, "port": 5900}

    monkeypatch.setattr(module.proxmox_service, "find_resource", find_resource)
    monkeypatch.setattr(
        module.proxmox_service, "get_session_ticket", get_session_ticket
    )
    monkeypatch.setattr(
        module.proxmox_service,
        "get_vnc_ticket_with_session",
        get_vnc_ticket_with_session,
    )
    return calls


async def test_connect_upstream_opens_websocket_and_handshakes(
    fake_pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _FakeWs()
    opened: list[tuple[Any, ...]] = []

    async def open_ws(*args: Any, **kwargs: Any) -> _FakeWs:
        opened.append((*args, kwargs))
        return ws

    async def handshake(conn: Any, ticket: str, *, timeout: float) -> ServerInitInfo:
        assert conn is ws
        assert ticket == "12345"
        return INIT

    monkeypatch.setattr(module, "open_vncwebsocket", open_ws)
    monkeypatch.setattr(module, "upstream_handshake", handshake)

    upstream, init = await VncSessionManager()._connect_upstream(77)

    assert upstream is ws and init is INIT
    assert fake_pve["find"] == 77
    assert fake_pve["vnc"] == ("pve1", 77, "cookie", "csrf")
    assert opened[0][:6] == ("pve1", "qemu", 77, 5900, "12345", "cookie")
    assert ws.closed is False


async def test_connect_upstream_closes_websocket_when_handshake_fails(
    fake_pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _FakeWs(close_error=RuntimeError("close failed"))

    async def open_ws(*_args: Any, **_kwargs: Any) -> _FakeWs:
        return ws

    async def handshake(*_args: Any, **_kwargs: Any) -> ServerInitInfo:
        raise TimeoutError("handshake timed out")

    monkeypatch.setattr(module, "open_vncwebsocket", open_ws)
    monkeypatch.setattr(module, "upstream_handshake", handshake)

    with pytest.raises(TimeoutError):
        await VncSessionManager()._connect_upstream(78)
    assert ws.closed is True
