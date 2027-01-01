"""app.api.websocket.classroom 的 presence 信令與 VNC 觀看授權／錯誤分支。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import WebSocket
from starlette.websockets import WebSocketState

from app.api.websocket import classroom as classroom_ws
from app.exceptions import AppError

USER_ID = uuid.uuid4()


class FakeWs:
    def __init__(self) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self.close_calls: list[tuple[int, str]] = []
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))


class FakeDb:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _patch_user(monkeypatch: pytest.MonkeyPatch, *, admin: bool = False) -> FakeDb:
    user = SimpleNamespace(id=USER_ID, email="cls@example.com")
    db = FakeDb()

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return user, db

    monkeypatch.setattr(classroom_ws, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(classroom_ws, "is_admin", lambda u: admin)
    return db


def _patch_session(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: Any = None,
    started_by: uuid.UUID | None = None,
    class_id: uuid.UUID | None = None,
    attach_error: BaseException | None = None,
    missing: bool = False,
) -> list[uuid.UUID]:
    attached: list[uuid.UUID] = []
    session = (
        None
        if missing
        else SimpleNamespace(
            mode=mode or classroom_ws.SessionMode.broadcast,
            started_by=started_by or uuid.uuid4(),
            class_id=class_id or uuid.uuid4(),
            vmid=300,
        )
    )

    async def fake_attach(
        session_id: str, *, user_id: uuid.UUID, websocket: Any
    ) -> None:
        if attach_error is not None:
            raise attach_error
        attached.append(user_id)

    monkeypatch.setattr(
        classroom_ws.vnc_session_manager, "get_session", lambda session_id: session
    )
    monkeypatch.setattr(
        classroom_ws.vnc_session_manager, "attach_subscriber", fake_attach
    )
    return attached


async def _watch(ws: FakeWs) -> None:
    await classroom_ws.classroom_watch_proxy(cast(WebSocket, ws), "sess-x", token="t")


# ── presence ──────────────────────────────────────────────────────


# ── watch 授權 ────────────────────────────────────────────────────


async def test_watch_session_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _patch_user(monkeypatch)
    _patch_session(monkeypatch, missing=True)
    ws = FakeWs()

    await _watch(ws)

    assert ws.close_calls == [(1008, "Session not found")]
    assert not ws.accepted
    assert db.closed


async def test_monitor_non_starter_checks_class_watch_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_user(monkeypatch)
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        classroom_ws, "require_classroom_monitor", lambda u, detail: None
    )
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "require_can_watch_class",
        lambda db, user, class_id, vmid: calls.append((class_id, vmid)),
    )
    class_id = uuid.uuid4()
    attached = _patch_session(
        monkeypatch, mode=classroom_ws.SessionMode.monitor, class_id=class_id
    )
    ws = FakeWs()

    await _watch(ws)

    assert calls == [(class_id, 300)]
    assert attached == [USER_ID]
    assert ws.close_calls == [(1000, "Session ended")]


async def test_broadcast_outsider_is_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_user(monkeypatch)
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "get_class_ids_of_user",
        lambda db, user_id: set(),
    )
    attached = _patch_session(monkeypatch)
    ws = FakeWs()

    await _watch(ws)

    assert attached == []
    assert ws.close_calls == [(1008, "Permission denied")]


# ── attach_subscriber 錯誤分支 ─────────────────────────────────────


@pytest.mark.parametrize(
    ("error", "expected_first_close"),
    [
        pytest.param(
            AppError("session full", 409), (1008, "session full"), id="app-error"
        ),
        pytest.param(TimeoutError(), (1008, "Handshake timeout"), id="timeout"),
        pytest.param(
            RuntimeError("boom"), (1011, "Internal server error"), id="unexpected"
        ),
    ],
)
async def test_attach_errors_close_with_reason(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    expected_first_close: tuple[int, str],
) -> None:
    _patch_user(monkeypatch)
    _patch_session(monkeypatch, started_by=USER_ID, attach_error=error)
    ws = FakeWs()

    await _watch(ws)

    assert ws.accepted
    assert ws.close_calls == [expected_first_close, (1000, "Session ended")]


async def test_revoked_watch_is_disconnected_by_revalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """連線開著時觀看權限被移除（重驗證回 False）：watchdog 以 1008 關線。"""
    import asyncio

    _patch_user(monkeypatch)
    _patch_session(monkeypatch, started_by=USER_ID)

    async def blocking_attach(
        session_id: str, *, user_id: uuid.UUID, websocket: Any
    ) -> None:
        while not websocket.close_calls:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(
        classroom_ws.vnc_session_manager, "attach_subscriber", blocking_attach
    )
    monkeypatch.setattr(classroom_ws, "_REVALIDATION_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(classroom_ws, "_watch_still_authorized", lambda *a, **k: False)
    ws = FakeWs()

    await _watch(ws)

    assert ws.close_calls[0] == (1008, "Permission denied")


async def test_access_change_rechecks_the_watch_without_waiting_for_the_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """權限一有異動就重查，不必等到下一次定期重查；查了還能看就繼續看。"""
    import asyncio

    from app.core import access_changes

    monkeypatch.setattr(classroom_ws, "_REVALIDATION_INTERVAL_SECONDS", 3600.0)
    monkeypatch.setattr(classroom_ws, "_REVALIDATION_SETTLE_SECONDS", 0.0)
    answers = [True, False]
    checked = asyncio.Semaphore(0)
    loop = asyncio.get_running_loop()

    def still_authorized(*_args: Any, **_kwargs: Any) -> bool:
        loop.call_soon_threadsafe(checked.release)
        return answers.pop(0)

    monkeypatch.setattr(classroom_ws, "_watch_still_authorized", still_authorized)
    ws = FakeWs()
    watchdog = asyncio.create_task(
        classroom_ws._watch_watchdog(
            cast(WebSocket, ws),
            user_id=USER_ID,
            token_version=1,
            session_id="s1",
        )
    )
    await asyncio.sleep(0)

    access_changes._waiters.wake_all()
    await asyncio.wait_for(checked.acquire(), 2)
    assert ws.close_calls == []

    access_changes._waiters.wake_all()
    await asyncio.wait_for(watchdog, 2)
    assert ws.close_calls == [(1008, "Permission denied")]


class _FakeDbSession:
    """_watch_still_authorized 的假 DB session。"""

    def __init__(self, user: Any) -> None:
        self._user = user

    def __enter__(self) -> _FakeDbSession:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def get(self, model: Any, key: Any) -> Any:
        return self._user

    def rollback(self) -> None:
        pass


def _db_user(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": USER_ID,
        "is_active": True,
        "token_version": 2,
        "totp_required": False,
        "totp_enabled": False,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def test_watch_still_authorized_rejects_removed_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """握手後被移出班級：重驗證查不到班級身分就回 False。"""
    class_id = uuid.uuid4()
    session = SimpleNamespace(
        mode=classroom_ws.SessionMode.broadcast,
        started_by=uuid.uuid4(),
        class_id=class_id,
        vmid=300,
    )
    monkeypatch.setattr(
        classroom_ws.vnc_session_manager, "get_session", lambda session_id: session
    )
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "get_class_ids_of_user",
        lambda db, user_id: set(),
    )
    monkeypatch.setattr(
        classroom_ws, "Session", lambda engine: _FakeDbSession(_db_user())
    )
    assert classroom_ws._watch_still_authorized(USER_ID, 2, "sess-x") is False


def test_watch_still_authorized_accepts_current_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class_id = uuid.uuid4()
    session = SimpleNamespace(
        mode=classroom_ws.SessionMode.broadcast,
        started_by=uuid.uuid4(),
        class_id=class_id,
        vmid=300,
    )
    monkeypatch.setattr(
        classroom_ws.vnc_session_manager, "get_session", lambda session_id: session
    )
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "get_class_ids_of_user",
        lambda db, user_id: {class_id},
    )
    monkeypatch.setattr(
        classroom_ws, "Session", lambda engine: _FakeDbSession(_db_user())
    )
    assert classroom_ws._watch_still_authorized(USER_ID, 2, "sess-x") is True


def test_refresh_presence_class_ids_requeries_current_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """定期刷新要用新的 DB session 重查目前的班級，而不是沿用登記時的快照。"""
    fresh = {uuid.uuid4()}
    seen: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "get_class_ids_of_user",
        lambda db, user_id: seen.append((db, user_id)) or fresh,
    )
    monkeypatch.setattr(
        classroom_ws, "Session", lambda engine: _FakeDbSession(_db_user())
    )
    assert classroom_ws._refresh_presence_class_ids(USER_ID) == fresh
    assert len(seen) == 1
    assert seen[0][1] == USER_ID


async def test_presence_watchdog_refreshes_class_ids_while_authorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """帳號還有效時，watchdog 應把重查到的班級名單寫回 hub。"""
    import asyncio

    from app.services.classroom.presence import ClassroomPresenceHub

    class PresenceWs:
        def __init__(self) -> None:
            self.application_state = WebSocketState.CONNECTED
            self.client_state = WebSocketState.CONNECTED
            self.close_calls: list[tuple[int, str]] = []
            self._closed = asyncio.Event()

        async def accept(self) -> None:
            pass

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.close_calls.append((code, reason))
            self._closed.set()

        async def receive_text(self) -> str:
            await self._closed.wait()
            raise RuntimeError("client disconnected")

        def disconnect(self) -> None:
            self._closed.set()

    user = SimpleNamespace(id=USER_ID, email="cls@example.com", token_version=1)
    db = FakeDb()

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return user, db

    fresh = {uuid.uuid4()}
    updates: list[tuple[uuid.UUID, set[uuid.UUID]]] = []

    hub = ClassroomPresenceHub()
    original_update = hub.update_class_ids

    def recording_update(user_id: uuid.UUID, class_ids: set[uuid.UUID]) -> int:
        updates.append((user_id, set(class_ids)))
        return original_update(user_id, class_ids)

    monkeypatch.setattr(classroom_ws, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "get_class_ids_of_user",
        lambda db, user_id: {uuid.uuid4()},
    )
    monkeypatch.setattr(classroom_ws, "classroom_presence_hub", hub)
    monkeypatch.setattr(hub, "update_class_ids", recording_update)
    monkeypatch.setattr(classroom_ws, "_REVALIDATION_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(
        classroom_ws, "_presence_still_authorized", lambda *a, **k: True
    )
    monkeypatch.setattr(
        classroom_ws, "_refresh_presence_class_ids", lambda user_id: fresh
    )
    ws = PresenceWs()

    task = asyncio.create_task(
        classroom_ws.classroom_presence_proxy(cast(WebSocket, ws), token="t")
    )
    try:
        for _ in range(200):
            if updates:
                break
            await asyncio.sleep(0.01)
        assert updates and updates[-1] == (USER_ID, fresh)
        assert hub.online_user_ids_for_class(next(iter(fresh))) == {USER_ID}
    finally:
        ws.disconnect()
        await asyncio.wait_for(task, timeout=2)


async def test_presence_revoked_user_is_disconnected_by_revalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """presence 連線開著時帳號被停用：watchdog 以 1008 關線，hub 跟著收掉登記。"""
    import asyncio

    from app.services.classroom.presence import ClassroomPresenceHub

    class PresenceWs:
        def __init__(self) -> None:
            self.application_state = WebSocketState.CONNECTED
            self.client_state = WebSocketState.CONNECTED
            self.close_calls: list[tuple[int, str]] = []
            self._closed = asyncio.Event()

        async def accept(self) -> None:
            pass

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.close_calls.append((code, reason))
            self._closed.set()

        async def receive_text(self) -> str:
            await self._closed.wait()
            raise RuntimeError("client disconnected")

    user = SimpleNamespace(id=USER_ID, email="cls@example.com", token_version=1)
    db = FakeDb()

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return user, db

    monkeypatch.setattr(classroom_ws, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(
        classroom_ws.classroom_service,
        "get_class_ids_of_user",
        lambda db, user_id: {uuid.uuid4()},
    )
    monkeypatch.setattr(classroom_ws, "classroom_presence_hub", ClassroomPresenceHub())
    monkeypatch.setattr(classroom_ws, "_REVALIDATION_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(
        classroom_ws, "_presence_still_authorized", lambda *a, **k: False
    )
    ws = PresenceWs()

    await classroom_ws.classroom_presence_proxy(cast(WebSocket, ws), token="t")

    assert (1008, "Permission denied") in ws.close_calls
