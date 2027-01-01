"""LXC 終端機端點走真實 WebSocket 的整合測試。

端點、工作階段管理器、FastAPI 的 WebSocket 都是真的，只有 PVE 上游換成會把輸入
原樣回音的替身（當作容器裡的 shell 把打的字印回來）。
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, WebSocket
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.websocket import terminal
from app.services.resource.terminal_session_manager import TerminalSessionManager

VMID = 105


class EchoUpstream:
    """輸入（``0:<長度>:<內容>``）原樣印回來；打 ``exit`` 就像容器那一端結束連線。"""

    def __init__(self) -> None:
        self.sent: list[str | bytes] = []
        self._incoming: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def recv(self) -> bytes:
        item = await self._incoming.get()
        if item is None:
            raise ConnectionError("upstream closed")
        return item

    async def send(self, data: str | bytes) -> None:
        self.sent.append(data)
        text = data.decode() if isinstance(data, bytes) else data
        if not text.startswith("0:"):
            return
        typed = text.split(":", 2)[2]
        if typed == "exit":
            self._incoming.put_nowait(None)
        else:
            self._incoming.put_nowait(typed.encode())

    async def close(self) -> None:
        self._incoming.put_nowait(None)


def _receive(read: Callable[[], Any], timeout: float = 5.0) -> Any:
    """TestClient 的 receive 沒有逾時：等不到訊框時要變成失敗，不能卡住整個測試。"""
    box: list[Any] = []

    def run() -> None:
        try:
            box.append(("ok", read()))
        except BaseException as exc:
            box.append(("error", exc))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if not box:
        raise AssertionError("no websocket frame within timeout")
    kind, value = box[0]
    if kind == "error":
        raise value
    return value


@pytest.fixture
def upstreams() -> list[EchoUpstream]:
    return []


@pytest.fixture
def auth_state() -> dict[str, Any]:
    return {"permission_calls": [], "connect_vmids": [], "users": []}


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch,
    upstreams: list[EchoUpstream],
    auth_state: dict[str, Any],
) -> Iterator[TestClient]:
    manager = TerminalSessionManager()

    async def fake_connect(
        self: TerminalSessionManager, vmid: int
    ) -> tuple[EchoUpstream, bytes]:
        auth_state["connect_vmids"].append(vmid)
        upstream = EchoUpstream()
        upstreams.append(upstream)
        return upstream, b""

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        user = SimpleNamespace(id=uuid.uuid4(), email="term@example.com")
        auth_state["users"].append(user)
        return user, SimpleNamespace(close=lambda: None)

    def fake_require_resource_console_access(**kwargs: Any) -> None:
        auth_state["permission_calls"].append(kwargs)

    monkeypatch.setattr(TerminalSessionManager, "_connect_upstream", fake_connect)
    monkeypatch.setattr(terminal, "terminal_session_manager", manager)
    monkeypatch.setattr(terminal, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(
        terminal,
        "require_resource_console_access",
        fake_require_resource_console_access,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)

    @app.websocket("/ws/terminal/{vmid}")
    async def endpoint(
        websocket: WebSocket, vmid: int, token: str = "", events: bool = False
    ) -> None:
        await terminal.terminal_proxy(websocket, vmid, token=token, events=events)

    with TestClient(app) as test_client:
        yield test_client


def _url(*, events: bool = False) -> str:
    return f"/ws/terminal/{VMID}?token=tk" + ("&events=1" if events else "")


def test_closing_and_reopening_brings_the_screen_back(
    client: TestClient, upstreams: list[EchoUpstream]
) -> None:
    with client.websocket_connect(_url()) as first:
        assert _receive(first.receive_bytes) == b"OK"
        first.send_text("0:5:hello")
        assert _receive(first.receive_bytes) == b"hello"

    with client.websocket_connect(_url()) as second:
        assert _receive(second.receive_bytes) == b"OKhello"

    assert len(upstreams) == 1


def test_two_viewers_share_the_screen_the_keyboard_and_the_size(
    client: TestClient, upstreams: list[EchoUpstream]
) -> None:
    with (
        client.websocket_connect(_url(events=True)) as student,
        client.websocket_connect(_url(events=True)) as teacher,
    ):
        assert _receive(student.receive_bytes) == b"OK"
        assert _receive(teacher.receive_bytes) == b"OK"

        student.send_text("1:80:24:")
        assert json.loads(_receive(teacher.receive_text)) == {
            "type": "size",
            "cols": 80,
            "rows": 24,
        }

        teacher.send_text("0:2:hi")
        assert _receive(student.receive_bytes) == b"hi"
        assert _receive(teacher.receive_bytes) == b"hi"

        # 後來才進來的人：先知道目前的大小，再拿到畫面
        with client.websocket_connect(_url(events=True)) as late:
            assert json.loads(_receive(late.receive_text))["cols"] == 80
            assert _receive(late.receive_bytes) == b"OKhi"

    assert len(upstreams) == 1
    assert upstreams[0].sent == ["1:80:24:", "0:2:hi"]


def test_viewer_is_closed_normally_when_the_container_side_ends(
    client: TestClient,
) -> None:
    with client.websocket_connect(_url()) as viewer:
        assert _receive(viewer.receive_bytes) == b"OK"
        viewer.send_text("0:4:exit")

        with pytest.raises(WebSocketDisconnect) as closed:
            _receive(viewer.receive_bytes)

    assert closed.value.code == 1000
    assert closed.value.reason == "Session ended"


def test_permission_check_receives_url_vmid_and_logged_in_user(
    client: TestClient, auth_state: dict[str, Any]
) -> None:
    """真實 WebSocket 連線：權限檢查與上游連線都要用網址上的 vmid 與登入者。"""
    with client.websocket_connect(_url()) as viewer:
        assert _receive(viewer.receive_bytes) == b"OK"

    assert len(auth_state["permission_calls"]) == 1
    call = auth_state["permission_calls"][0]
    assert call["user"] is auth_state["users"][0]
    assert call["vmid"] == VMID
    assert hasattr(call["session"], "close")
    assert auth_state["connect_vmids"] == [VMID]
