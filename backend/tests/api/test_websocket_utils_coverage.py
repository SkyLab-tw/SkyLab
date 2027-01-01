"""app.api.websocket.utils 的上游轉發 pump、run_until_first_done 與 safe_close_websocket。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
import websockets
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.api.websocket import utils
from app.core.request_context import (
    RequestContext,
    get_request_context,
    set_request_context,
)
from app.exceptions import AppError


class FakeClientWs:
    def __init__(
        self,
        script: list[Any] | None = None,
        *,
        send_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self.script = list(script or [])
        self.sent: list[Any] = []
        self.send_error = send_error
        self.close_error = close_error
        self.close_calls: list[tuple[int, str]] = []

    async def receive(self) -> dict[str, Any]:
        if not self.script:
            await asyncio.sleep(3600)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item

    async def send_bytes(self, data: bytes) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)

    async def send_text(self, data: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))
        if self.close_error is not None:
            raise self.close_error


class FakePve:
    def __init__(
        self,
        messages: list[Any] | None = None,
        *,
        end_error: BaseException | None = None,
        send_error: Exception | None = None,
    ) -> None:
        self.messages = list(messages or [])
        self.end_error = end_error
        self.send_error = send_error
        self.sent: list[Any] = []

    def __aiter__(self) -> Any:
        return self._iter()

    async def _iter(self) -> Any:
        for message in self.messages:
            yield message
        if self.end_error is not None:
            raise self.end_error

    async def send(self, data: Any) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)


# ── pump_upstream_to_client ───────────────────────────────────────


async def test_upstream_forwards_bytes_and_text() -> None:
    ws = FakeClientWs()
    disconnect = asyncio.Event()
    await utils.pump_upstream_to_client(
        FakePve([b"\x01", "hello"]), cast(WebSocket, ws), disconnect
    )

    assert ws.sent == [b"\x01", "hello"]
    assert disconnect.is_set()


async def test_upstream_stops_when_already_disconnected() -> None:
    ws = FakeClientWs()
    disconnect = asyncio.Event()
    disconnect.set()
    await utils.pump_upstream_to_client(
        FakePve([b"x"]), cast(WebSocket, ws), disconnect
    )

    assert ws.sent == []


async def test_upstream_stops_when_client_send_fails() -> None:
    ws = FakeClientWs(send_error=RuntimeError("client gone"))
    disconnect = asyncio.Event()
    await utils.pump_upstream_to_client(
        FakePve([b"x", b"y"]), cast(WebSocket, ws), disconnect
    )

    assert disconnect.is_set()


async def test_upstream_connection_closed_is_normal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ws = FakeClientWs()
    disconnect = asyncio.Event()
    closed = websockets.exceptions.ConnectionClosed(None, None)
    with caplog.at_level(logging.ERROR, logger=utils.logger.name):
        await utils.pump_upstream_to_client(
            FakePve([b"a"], end_error=closed), cast(WebSocket, ws), disconnect
        )

    assert ws.sent == [b"a"]
    assert disconnect.is_set()
    assert not caplog.records


async def test_upstream_unexpected_error_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ws = FakeClientWs()
    disconnect = asyncio.Event()
    with caplog.at_level(logging.ERROR, logger=utils.logger.name):
        await utils.pump_upstream_to_client(
            FakePve(end_error=ValueError("bad frame")), cast(WebSocket, ws), disconnect
        )

    assert disconnect.is_set()
    assert any(
        "Error forwarding from Proxmox" in r.getMessage() for r in caplog.records
    )


# ── run_until_first_done ──────────────────────────────────────────


# ── safe_close_websocket ──────────────────────────────────────────


async def test_safe_close_reraises_unrelated_attribute_error() -> None:
    ws = FakeClientWs(close_error=AttributeError("something else"))
    with pytest.raises(AttributeError, match="something else"):
        await utils.safe_close_websocket(cast(WebSocket, ws), code=1000)


# ── apply_ws_language ─────────────────────────────────────────────


def test_apply_ws_language_uses_lang_query_param() -> None:
    set_request_context(
        RequestContext(
            ip_address="1.2.3.4", user_agent="ua", language="en", request_id="rid"
        )
    )
    try:
        utils.apply_ws_language(SimpleNamespace(query_params={"lang": "ja"}))
        current = get_request_context()
        assert current.language == "ja"
        assert current.ip_address == "1.2.3.4"
        assert current.user_agent == "ua"
        assert current.request_id == "rid"
    finally:
        set_request_context(RequestContext())


def test_apply_ws_language_without_param_keeps_language() -> None:
    set_request_context(RequestContext(language="en"))
    try:
        utils.apply_ws_language(SimpleNamespace(query_params={}))
        assert get_request_context().language == "en"
    finally:
        set_request_context(RequestContext())


# ── fetch_valid_user / console_still_authorized ───────────────────


class _ValidUserSession:
    def __init__(self, user: Any) -> None:
        self._user = user
        self.rolled_back = False

    def __enter__(self) -> _ValidUserSession:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def get(self, model: Any, key: Any) -> Any:
        return self._user

    def rollback(self) -> None:
        self.rolled_back = True


def _valid_user(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "is_active": True,
        "token_version": 2,
        "totp_required": False,
        "totp_enabled": False,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.mark.parametrize(
    "user,token_version",
    [
        (None, 2),
        (_valid_user(is_active=False), 2),
        (_valid_user(token_version=3), 2),
        (_valid_user(totp_required=True), 2),
    ],
)
def test_fetch_valid_user_rejects_invalid_users(user: Any, token_version: int) -> None:
    assert (
        utils.fetch_valid_user(_ValidUserSession(user), uuid.uuid4(), token_version)
        is None
    )


def test_fetch_valid_user_accepts_valid_user_and_ignores_none_version() -> None:
    user = _valid_user()
    assert utils.fetch_valid_user(_ValidUserSession(user), uuid.uuid4(), 2) is user
    assert utils.fetch_valid_user(_ValidUserSession(user), uuid.uuid4(), None) is user


def test_console_still_authorized_accepts_and_rejects() -> None:
    user = _valid_user()
    session = _ValidUserSession(user)
    seen: list[dict[str, Any]] = []

    def allowed(**kwargs: Any) -> None:
        seen.append(kwargs)

    assert (
        utils.console_still_authorized(
            uuid.uuid4(),
            2,
            101,
            session_factory=lambda engine: session,
            engine=object(),
            require_console_access=allowed,
        )
        is True
    )
    assert session.rolled_back
    assert seen[0]["user"] is user
    assert seen[0]["vmid"] == 101

    def denied(**kwargs: Any) -> None:
        raise AppError("denied", 403)

    assert (
        utils.console_still_authorized(
            uuid.uuid4(),
            2,
            101,
            session_factory=lambda engine: _ValidUserSession(_valid_user()),
            engine=object(),
            require_console_access=denied,
        )
        is False
    )


def test_console_still_authorized_propagates_non_permission_errors() -> None:
    def broken(**kwargs: Any) -> None:
        raise RuntimeError("db down")

    with pytest.raises(RuntimeError, match="db down"):
        utils.console_still_authorized(
            uuid.uuid4(),
            2,
            101,
            session_factory=lambda engine: _ValidUserSession(_valid_user()),
            engine=object(),
            require_console_access=broken,
        )


# ── console_revalidation_watchdog ──────────────────────────────────


async def test_console_revalidation_watchdog_closes_when_check_fails() -> None:
    ws = FakeClientWs()
    await utils.console_revalidation_watchdog(
        cast(WebSocket, ws),
        user_id=uuid.uuid4(),
        token_version=2,
        vmid=101,
        check=lambda *args: False,
        interval_seconds=0.001,
        log=logging.getLogger("test.console_revalidation_watchdog"),
        failure_message="revalidation failed for VM %s",
        closed_message="connection for VM %s closed: user is no longer authorized",
    )
    assert ws.close_calls == [(1008, "Permission denied")]


async def test_console_revalidation_watchdog_retries_after_check_error() -> None:
    calls = 0

    def flaky(*args: Any) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient")
        return False

    ws = FakeClientWs()
    await utils.console_revalidation_watchdog(
        cast(WebSocket, ws),
        user_id=uuid.uuid4(),
        token_version=2,
        vmid=101,
        check=flaky,
        interval_seconds=0.001,
        log=logging.getLogger("test.console_revalidation_watchdog"),
        failure_message="revalidation failed for VM %s",
        closed_message="connection for VM %s closed: user is no longer authorized",
    )
    assert calls == 2
    assert ws.close_calls == [(1008, "Permission denied")]
