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
    st: dict[str, Any] = {"session_closed": False, "manager": FakeManager()}
    user = SimpleNamespace(id=uuid.uuid4(), email="term@example.com")

    def close_session() -> None:
        st["session_closed"] = True

    session = SimpleNamespace(close=close_session)

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return user, session

    monkeypatch.setattr(terminal, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(
        terminal, "require_resource_console_access", lambda **kwargs: None
    )
    monkeypatch.setattr(terminal, "terminal_session_manager", st["manager"])
    return st


async def _run(ws: FakeClientWs, *, events: bool = False) -> None:
    await terminal.terminal_proxy(cast(WebSocket, ws), VMID, token="tok", events=events)


async def test_permission_denied_is_refused_before_accepting(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    def denied(**kwargs: Any) -> None:
        raise PermissionDeniedError("no")

    monkeypatch.setattr(terminal, "require_resource_console_access", denied)
    ws = FakeClientWs()
    await _run(ws)

    assert not ws.accepted
    assert ws.close_calls == [(1008, "Permission denied")]
    assert state["session_closed"]
    assert state["manager"].calls == []


async def test_permission_check_unexpected_error_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    state: dict[str, Any],
) -> None:
    def broken(**kwargs: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(terminal, "require_resource_console_access", broken)
    ws = FakeClientWs()
    with caplog.at_level(logging.ERROR, logger=terminal.logger.name):
        await _run(ws)

    assert ws.close_calls == [(1008, "Permission denied")]
    assert state["session_closed"]
    assert any("permission check failed" in r.getMessage() for r in caplog.records)


async def test_authorized_client_is_handed_to_the_session_manager(
    state: dict[str, Any],
) -> None:
    ws = FakeClientWs()
    await _run(ws)

    assert ws.accepted
    # 權限檢查用的資料庫連線在轉發開始前就要還回去
    assert state["session_closed"]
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
