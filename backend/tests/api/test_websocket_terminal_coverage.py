"""app.api.websocket.terminal 的 LXC 終端機 WebSocket 端點：權限、交給工作階段管理器、結束時的關閉碼。"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import WebSocket
from starlette.websockets import WebSocketState

from app.api.websocket import terminal
from app.exceptions import PermissionDeniedError
from app.services.resource.terminal_session_manager import (
    DetachReason,
    TerminalUpstreamError,
)

VMID = 202


class FakeClientWs:
    def __init__(self) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self.accepted = False
        self.close_calls: list[tuple[int, str]] = []

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))


class FakeManager:
    def __init__(self) -> None:
        self.result: DetachReason = DetachReason.client_left
        self.error: Exception | None = None
        self.calls: list[tuple[int, Any, bool]] = []

    async def attach(
        self, vmid: int, websocket: Any, *, events: bool = False
    ) -> DetachReason:
        self.calls.append((vmid, websocket, events))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    st: dict[str, Any] = {
        "session_closed": False,
        "manager": FakeManager(),
        "permission_calls": [],
    }
    user = SimpleNamespace(id=uuid.uuid4(), email="term@example.com")

    def close_session() -> None:
        st["session_closed"] = True

    session = SimpleNamespace(close=close_session)
    st["user"] = user
    st["session"] = session

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return user, session

    def fake_require_resource_console_access(**kwargs: Any) -> None:
        st["permission_calls"].append(kwargs)

    monkeypatch.setattr(terminal, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(
        terminal, "require_resource_console_access", fake_require_resource_console_access
    )
    monkeypatch.setattr(terminal, "terminal_session_manager", st["manager"])
    return st


async def _run(ws: FakeClientWs, *, events: bool = False) -> None:
    await terminal.terminal_proxy(cast(WebSocket, ws), VMID, token="tok", events=events)


async def test_permission_denied_is_refused_before_accepting(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    seen: list[dict[str, Any]] = []

    def denied(**kwargs: Any) -> None:
        seen.append(kwargs)
        raise PermissionDeniedError("no")

    monkeypatch.setattr(terminal, "require_resource_console_access", denied)
    ws = FakeClientWs()
    await _run(ws)

    assert not ws.accepted
    assert ws.close_calls == [(1008, "Permission denied")]
    assert state["session_closed"]
    assert state["manager"].calls == []
    assert seen == [
        {"session": state["session"], "user": state["user"], "vmid": VMID}
    ]


async def test_permission_check_unexpected_error_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    state: dict[str, Any],
) -> None:
    seen: list[dict[str, Any]] = []

    def broken(**kwargs: Any) -> None:
        seen.append(kwargs)
        raise RuntimeError("db down")

    monkeypatch.setattr(terminal, "require_resource_console_access", broken)
    ws = FakeClientWs()
    with caplog.at_level(logging.ERROR, logger=terminal.logger.name):
        await _run(ws)

    assert ws.close_calls == [(1008, "Permission denied")]
    assert state["session_closed"]
    assert seen == [
        {"session": state["session"], "user": state["user"], "vmid": VMID}
    ]
    assert any("permission check failed" in r.getMessage() for r in caplog.records)


async def test_authorized_client_is_handed_to_the_session_manager(
    state: dict[str, Any],
) -> None:
    ws = FakeClientWs()
    await _run(ws)

    assert ws.accepted
    # 權限檢查用的資料庫連線在轉發開始前就要還回去
    assert state["session_closed"]
    assert state["permission_calls"] == [
        {"session": state["session"], "user": state["user"], "vmid": VMID}
    ]
    assert state["manager"].calls == [(VMID, ws, False)]
    # 瀏覽器自己離開：沒有東西要關
    assert ws.close_calls == []


async def test_events_flag_is_passed_through(state: dict[str, Any]) -> None:
    ws = FakeClientWs()
    await _run(ws, events=True)

    assert state["manager"].calls == [(VMID, ws, True)]


async def test_session_end_closes_the_client_normally(state: dict[str, Any]) -> None:
    state["manager"].result = DetachReason.session_ended
    ws = FakeClientWs()
    await _run(ws)

    assert ws.close_calls == [(1000, "Session ended")]


async def test_slow_client_is_told_to_try_again(state: dict[str, Any]) -> None:
    state["manager"].result = DetachReason.too_slow
    ws = FakeClientWs()
    await _run(ws)

    assert ws.close_calls == [(1013, "Client too slow")]


async def test_upstream_failure_reason_reaches_the_client(
    state: dict[str, Any],
) -> None:
    state["manager"].error = TerminalUpstreamError("LXC container not found")
    ws = FakeClientWs()
    await _run(ws)

    assert ws.accepted
    assert ws.close_calls == [(1008, "LXC container not found")]


async def test_unexpected_error_closes_with_1011_and_is_logged(
    caplog: pytest.LogCaptureFixture, state: dict[str, Any]
) -> None:
    state["manager"].error = RuntimeError("boom")
    ws = FakeClientWs()
    with caplog.at_level(logging.ERROR, logger=terminal.logger.name):
        await _run(ws)

    assert ws.close_calls == [(1011, "Internal server error")]
    assert any(r.exc_info and "boom" in str(r.exc_info[1]) for r in caplog.records)


async def test_revoked_user_is_disconnected_by_revalidation(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    """連線開著時分享被移除（重驗證回 False）：watchdog 以 1008 關線，attach 跟著結束。"""
    import asyncio

    class BlockingManager(FakeManager):
        async def attach(
            self, vmid: int, websocket: Any, *, events: bool = False
        ) -> DetachReason:
            self.calls.append((vmid, websocket, events))
            while not websocket.close_calls:
                await asyncio.sleep(0.01)
            return DetachReason.client_left

    manager = BlockingManager()
    monkeypatch.setattr(terminal, "terminal_session_manager", manager)
    monkeypatch.setattr(terminal, "_REVALIDATION_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(terminal, "_console_still_authorized", lambda *a, **k: False)
    ws = FakeClientWs()

    await _run(ws)

    assert (1008, "Permission denied") in ws.close_calls


class _FakeDbSession:
    """_console_still_authorized 的假 DB session。"""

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
        "is_active": True,
        "token_version": 2,
        "totp_required": False,
        "totp_enabled": False,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def test_console_still_authorized_rejects_invalid_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(terminal, "require_resource_console_access", lambda **kw: None)
    for user, token_version in [
        (_db_user(is_active=False), 2),
        (_db_user(token_version=3), 2),
        (_db_user(totp_required=True), 2),
        (None, 2),
    ]:
        monkeypatch.setattr(
            terminal, "Session", lambda engine, user=user: _FakeDbSession(user)
        )
        assert (
            terminal._console_still_authorized(uuid.uuid4(), token_version, VMID)
            is False
        )


def test_console_still_authorized_rejects_lost_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def denied(**kwargs: Any) -> None:
        seen.append(kwargs)
        raise PermissionDeniedError("no")

    user = _db_user()
    monkeypatch.setattr(terminal, "require_resource_console_access", denied)
    monkeypatch.setattr(terminal, "Session", lambda engine: _FakeDbSession(user))
    assert terminal._console_still_authorized(uuid.uuid4(), 2, VMID) is False

    assert len(seen) == 1
    assert seen[0]["user"] is user
    assert seen[0]["vmid"] == VMID
    assert isinstance(seen[0]["session"], _FakeDbSession)


def test_console_still_authorized_accepts_valid_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def allowed(**kwargs: Any) -> None:
        seen.append(kwargs)

    user = _db_user()
    monkeypatch.setattr(terminal, "require_resource_console_access", allowed)
    monkeypatch.setattr(terminal, "Session", lambda engine: _FakeDbSession(user))
    assert terminal._console_still_authorized(uuid.uuid4(), 2, VMID) is True

    assert len(seen) == 1
    assert seen[0]["user"] is user
    assert seen[0]["vmid"] == VMID
    assert isinstance(seen[0]["session"], _FakeDbSession)
