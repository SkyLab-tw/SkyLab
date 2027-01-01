"""app.api.websocket.vnc 的 VNC WebSocket 代理：權限、票證、連線失敗與雙向轉發。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
import websockets
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.api.routes import vm as vm_route
from app.api.websocket import vnc
from app.exceptions import NotFoundError, ProxmoxError
from app.infrastructure.vnc.handshake import ServerInitInfo
from app.services.classroom.vnc_session_manager import SessionMode, VncSessionManager

VMID = 101
NODE = "pve1"
USER_ID = uuid.uuid4()


class FakeClientWs:
    """瀏覽器端：receive 依腳本回傳；腳本項目可為 dict、例外或回呼。"""

    def __init__(self, script: list[Any] | None = None) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self.accepted = False
        self.close_calls: list[tuple[int, str]] = []
        self.script = list(script or [])
        self.disconnect: asyncio.Event | None = None

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))

    async def receive(self) -> dict[str, Any]:
        if not self.script:
            await asyncio.sleep(3600)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(self)
        return item


class FakePve:
    def __init__(self, send_error: Exception | None = None) -> None:
        self.sent: list[Any] = []
        self.closed = False
        self.send_error = send_error

    async def send(self, data: Any) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """預設替換外部依賴為成功路徑；個別測試再覆寫。"""
    state: dict[str, Any] = {
        "session_closed": False,
        "session_ticket_calls": 0,
        "pve": FakePve(),
        "open_args": None,
        "now": 1000.0,
        "permission_calls": [],
        "find_resource_calls": [],
        "ticket_calls": [],
    }
    monkeypatch.setattr(vnc, "_vnc_sessions", {})
    monkeypatch.setattr(vnc, "monotonic", lambda: state["now"])

    user = SimpleNamespace(id=USER_ID, email="vnc@example.com")

    def close_session() -> None:
        state["session_closed"] = True

    session = SimpleNamespace(close=close_session)
    state["user"] = user
    state["session"] = session

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return user, session

    def fake_require_resource_console_access(**kwargs: Any) -> None:
        state["permission_calls"].append(kwargs)

    def fake_find_resource(vmid: int) -> dict[str, Any]:
        state["find_resource_calls"].append(vmid)
        return {"node": NODE}

    async def fake_get_session_ticket(node: str) -> tuple[str, str]:
        state["session_ticket_calls"] += 1
        return "PVEAuthCookie=abc", "csrf"

    async def fake_get_vnc_ticket_with_session(
        node: str, vmid: int, cookie: str, csrf: str
    ) -> dict[str, Any]:
        state["ticket_calls"].append((node, vmid, cookie, csrf))
        return {"port": "5900", "ticket": "fresh-ticket"}

    async def fake_open(*args: Any) -> FakePve:
        state["open_args"] = args
        return state["pve"]

    async def fake_pump(pve: Any, websocket: Any, disconnect: asyncio.Event) -> None:
        websocket.disconnect = disconnect
        await asyncio.sleep(3600)

    monkeypatch.setattr(vnc, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(
        vnc, "require_resource_console_access", fake_require_resource_console_access
    )
    monkeypatch.setattr(vnc.proxmox_service, "find_resource", fake_find_resource)
    monkeypatch.setattr(
        vnc.proxmox_service, "get_session_ticket", fake_get_session_ticket
    )
    monkeypatch.setattr(
        vnc.proxmox_service,
        "get_vnc_ticket_with_session",
        fake_get_vnc_ticket_with_session,
    )
    monkeypatch.setattr(vnc, "open_vncwebsocket", fake_open)
    monkeypatch.setattr(vnc, "pump_upstream_to_client", fake_pump)
    return state


async def _run(ws: FakeClientWs, **kwargs: Any) -> None:
    await asyncio.wait_for(
        vnc.vnc_proxy(cast(WebSocket, ws), VMID, token="tok", **kwargs), timeout=5
    )


def _disconnect_msg() -> dict[str, Any]:
    return {"type": "websocket.disconnect", "code": 1000}


# ── 票證綁定伺服器記下的 port ──────────────────────────────────────


def _register(
    port: int | str = 5901,
    *,
    vmid: int = VMID,
    ticket: str = "t1",
    user_id: uuid.UUID = USER_ID,
) -> None:
    vnc.register_vnc_session(
        vmid,
        ticket,
        user_id=user_id,
        port=port,
        pve_auth_cookie=f"cookie-{port}",
        requested_at=vnc.monotonic(),
    )


async def _connect(ticket: str = "t1") -> FakeClientWs:
    ws = FakeClientWs([_disconnect_msg()])
    await _run(ws, vnc_ticket=ticket)
    return ws


def _assert_rejected(ws: FakeClientWs, state: dict[str, Any]) -> None:
    assert ws.close_calls == [(1008, "Console ticket expired")]
    assert state["open_args"] is None
    # 不可退回重新登入後繼續連
    assert state["session_ticket_calls"] == 0


async def test_ticket_connects_to_the_port_recorded_by_the_server(
    _isolate: dict[str, Any],
) -> None:
    _register(5901)
    ws = await _connect()

    assert _isolate["open_args"] == (NODE, "qemu", VMID, 5901, "t1", "cookie-5901")
    assert _isolate["session_ticket_calls"] == 0
    assert _isolate["permission_calls"] == [
        {"session": _isolate["session"], "user": _isolate["user"], "vmid": VMID}
    ]
    assert _isolate["find_resource_calls"] == [VMID]
    assert ws.close_calls == []


def test_port_in_the_url_is_ignored(_isolate: dict[str, Any]) -> None:
    """網址帶別台機器的 port：仍連到這張票證自己的 port。"""
    from app.main import app

    _register(5901)
    with TestClient(app).websocket_connect(
        f"/ws/vnc/{VMID}?token=tok&vnc_ticket=t1&vnc_port=5950"
    ) as ws:
        ws.close()

    assert _isolate["open_args"] == (NODE, "qemu", VMID, 5901, "t1", "cookie-5901")
    assert _isolate["session_ticket_calls"] == 0
    assert _isolate["permission_calls"] == [
        {"session": _isolate["session"], "user": _isolate["user"], "vmid": VMID}
    ]


async def test_unknown_ticket_is_rejected(_isolate: dict[str, Any]) -> None:
    _assert_rejected(await _connect("never-issued"), _isolate)


async def test_ticket_of_another_vm_is_rejected(_isolate: dict[str, Any]) -> None:
    _register(vmid=VMID + 1)
    _assert_rejected(await _connect(), _isolate)


async def test_ticket_of_another_user_is_rejected_and_kept(
    _isolate: dict[str, Any],
) -> None:
    owner = uuid.uuid4()
    _register(user_id=owner)
    _assert_rejected(await _connect(), _isolate)
    # 別人拿來試不會把申請人的那一次用掉
    assert vnc._take_vnc_session(VMID, "t1", owner) is not None


async def test_ticket_works_only_once(_isolate: dict[str, Any]) -> None:
    """連過之後 PVE 就放掉這個 port，可能已經是別台機器的主控台。"""
    _register()
    await _connect()
    _isolate["open_args"] = None
    _assert_rejected(await _connect(), _isolate)


async def test_ticket_expires_with_the_pve_listener(_isolate: dict[str, Any]) -> None:
    """PVE 只等 10 秒，沒連上的 port 會讓給別台機器。"""
    _register()
    _isolate["now"] += 10
    _assert_rejected(await _connect(), _isolate)
    assert vnc._vnc_sessions == {}


async def test_connect_does_not_outlive_the_pve_listener(
    monkeypatch: pytest.MonkeyPatch, _isolate: dict[str, Any]
) -> None:
    """快到期才開始連：到期還沒連上就放棄，不會慢慢連到已換人的 port。"""

    async def slow_open(*args: Any) -> Any:
        await asyncio.sleep(3600)

    monkeypatch.setattr(vnc, "open_vncwebsocket", slow_open)
    _register()
    _isolate["now"] += 9.95
    ws = await _connect()

    assert ws.close_calls == [(1008, "Proxmox connection failed")]


async def test_identical_tickets_keep_their_own_ports(
    _isolate: dict[str, Any],
) -> None:
    """舊版 PVE 同一秒簽的票證相同：兩個分頁、兩個人各自用到自己的 port。"""
    other = uuid.uuid4()
    _register(5901)
    _register(5902)
    _register(5903, user_id=other)

    ports = []
    for _ in range(2):
        await _connect()
        ports.append(_isolate["open_args"][3])

    assert ports == [5901, 5902]
    remaining = vnc._take_vnc_session(VMID, "t1", other)
    assert remaining is not None and remaining.port == 5903


async def test_console_route_binds_port_to_the_requesting_user(
    monkeypatch: pytest.MonkeyPatch, _isolate: dict[str, Any]
) -> None:
    """REST 申請的票證接到 WebSocket：有效期從送出 vncproxy 請求前算起。"""

    async def slow_vncproxy(*args: Any) -> dict[str, Any]:
        _isolate["now"] += 4
        return {"port": 5907, "ticket": "t-rest"}

    monkeypatch.setattr(vm_route.time, "monotonic", lambda: _isolate["now"])
    monkeypatch.setattr(
        vm_route.proxmox_service, "list_booting_vmids", lambda nodes: set()
    )
    monkeypatch.setattr(
        vm_route.proxmox_service, "get_vnc_ticket_with_session", slow_vncproxy
    )

    result = await vm_route.get_vm_console(
        VMID,
        {"type": "qemu", "node": NODE},
        cast(Any, SimpleNamespace(id=USER_ID)),
    )
    assert (result["ticket"], result["port"]) == ("t-rest", "5907")

    _isolate["now"] += 5.9
    await _connect("t-rest")
    assert _isolate["open_args"] == (
        NODE,
        "qemu",
        VMID,
        5907,
        "t-rest",
        "PVEAuthCookie=abc",
    )
    assert _isolate["permission_calls"] == [
        {"session": _isolate["session"], "user": _isolate["user"], "vmid": VMID}
    ]

    await vm_route.get_vm_console(
        VMID,
        {"type": "qemu", "node": NODE},
        cast(Any, SimpleNamespace(id=USER_ID)),
    )
    _isolate["now"] += 6
    assert vnc._take_vnc_session(VMID, "t-rest", USER_ID) is None


# ── 權限檢查 ───────────────────────────────────────────────────────


async def test_permission_check_unexpected_error_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _isolate: dict[str, Any],
) -> None:
    seen: list[dict[str, Any]] = []

    def broken(**kwargs: Any) -> None:
        seen.append(kwargs)
        raise RuntimeError("db down")

    monkeypatch.setattr(vnc, "require_resource_console_access", broken)
    ws = FakeClientWs()
    with caplog.at_level(logging.ERROR, logger=vnc.logger.name):
        await _run(ws)

    assert ws.close_calls == [(1008, "Permission denied")]
    assert _isolate["session_closed"]
    assert seen == [
        {"session": _isolate["session"], "user": _isolate["user"], "vmid": VMID}
    ]
    assert any("permission check failed" in r.getMessage() for r in caplog.records)


async def test_authorize_receives_url_vmid_and_logged_in_user(
    _isolate: dict[str, Any],
) -> None:
    """不帶票證的備援路徑：權限檢查、查機器與取票都要用網址上的 vmid 與登入者。"""
    ws = FakeClientWs([_disconnect_msg()])
    await _run(ws)

    assert _isolate["permission_calls"] == [
        {"session": _isolate["session"], "user": _isolate["user"], "vmid": VMID}
    ]
    assert _isolate["find_resource_calls"] == [VMID]
    assert _isolate["ticket_calls"] == [(NODE, VMID, "PVEAuthCookie=abc", "csrf")]
    assert _isolate["open_args"] == (
        NODE,
        "qemu",
        VMID,
        "5900",
        "fresh-ticket",
        "PVEAuthCookie=abc",
    )
    assert ws.close_calls == []


# ── 找不到 VM／認證失敗 ────────────────────────────────────────────


async def test_vm_not_found_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_found(vmid: int) -> Any:
        raise NotFoundError()

    monkeypatch.setattr(vnc.proxmox_service, "find_resource", not_found)
    ws = FakeClientWs()
    await _run(ws)

    assert ws.accepted
    assert ws.close_calls == [(1008, "VM not found")]


async def test_fresh_ticket_auth_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing_ticket(node: str) -> Any:
        raise ProxmoxError(f"HTTP 401: bad password for node {node}")

    monkeypatch.setattr(vnc.proxmox_service, "get_session_ticket", failing_ticket)
    ws = FakeClientWs()
    with caplog.at_level(logging.ERROR, logger=vnc.logger.name):
        await _run(ws)

    assert ws.close_calls == [(1008, "Authentication failed")]
    # 日誌要帶 vmid、節點與例外內容（含 HTTP 狀態碼），否則多連線環境無法定位
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        f"VM {VMID}" in message and NODE in message and "HTTP 401" in message
        for message in messages
    )


# ── 連 PVE WebSocket 失敗 ──────────────────────────────────────────


async def test_open_rejected_with_invalid_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def rejected(*args: Any) -> Any:
        raise websockets.exceptions.InvalidStatus(
            cast(Any, SimpleNamespace(status_code=401, headers={}))
        )

    monkeypatch.setattr(vnc, "open_vncwebsocket", rejected)
    ws = FakeClientWs()
    await _run(ws)

    assert ws.close_calls == [(1008, "Proxmox connection failed")]


async def test_open_generic_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*args: Any) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr(vnc, "open_vncwebsocket", broken)
    ws = FakeClientWs()
    await _run(ws)

    assert ws.close_calls == [(1008, "Proxmox connection failed")]


async def test_unexpected_error_closes_with_1011(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_vnc_ticket(*args: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(
        vnc.proxmox_service, "get_vnc_ticket_with_session", broken_vnc_ticket
    )
    ws = FakeClientWs()
    await _run(ws)

    assert ws.close_calls == [(1011, "Internal server error")]


# ── 成功連線與轉發 ─────────────────────────────────────────────────


# 真的 noVNC 一條連線送出的資料：每一步握手各一個訊框，之後才是一般訊息
HANDSHAKE_FRAMES = [b"RFB 003.008\n", b"\x02", bytes(range(16)), b"\x01"]
HANDSHAKE = b"".join(HANDSHAKE_FRAMES)
KEY_A = bytes([4, 1, 0, 0, 0, 0, 0, 0x41])
KEY_A_UP = bytes([4, 0, 0, 0, 0, 0, 0, 0x41])
EXT_KEY = bytes([255, 0, 0, 1, 0, 0, 0, 0x41, 0, 0, 0, 30])
POINTER = bytes([5, 0, 0, 10, 0, 20])
UPDATE_REQUEST = bytes([3, 1, 0, 0, 0, 0, 4, 0, 3, 0])


def _frame(data: bytes) -> dict[str, Any]:
    return {"type": "websocket.receive", "bytes": data}


class _IdleUpstream:
    """教室 session 的上游：一直沒有畫面更新。"""

    async def recv(self) -> bytes:
        await asyncio.sleep(3600)
        return b""

    async def send(self, data: bytes, /) -> None:
        """丟棄。"""

    async def close(self) -> None:
        """不需要收尾。"""


@pytest.fixture
async def takeover(monkeypatch: pytest.MonkeyPatch) -> Any:
    """真的教室 session；回傳切換接管狀態的函式。"""
    manager = VncSessionManager()

    async def connect(vmid: int) -> Any:
        return _IdleUpstream(), ServerInitInfo(
            width=1024, height=768, pixel_format=b"\x00" * 16, name=b"vm"
        )

    monkeypatch.setattr(manager, "_connect_upstream", connect)
    monkeypatch.setattr(vnc, "vnc_session_manager", manager)
    session = await manager.start_session(
        vmid=VMID,
        mode=SessionMode.monitor,
        class_id=uuid.uuid4(),
        started_by=uuid.uuid4(),
    )

    def switch(active: bool) -> None:
        manager._sessions[session.id].controller_user_id = (
            uuid.uuid4() if active else None
        )

    yield switch
    await manager.stop_session(session.id)


async def test_student_input_is_dropped_only_during_takeover(
    takeover: Any, _isolate: dict[str, Any]
) -> None:
    """學生開著主控台、老師接管再釋放：從握手開始走完整條連線。"""

    def then(active: bool, data: bytes) -> Callable[[FakeClientWs], dict[str, Any]]:
        def item(_ws: FakeClientWs) -> dict[str, Any]:
            takeover(active)
            return _frame(data)

        return item

    ws = FakeClientWs(
        [
            *[_frame(data) for data in HANDSHAKE_FRAMES],
            _frame(UPDATE_REQUEST + KEY_A + KEY_A_UP),
            then(True, KEY_A + EXT_KEY),
            _frame(POINTER + UPDATE_REQUEST),
            # pveproxy 對文字框一視同仁，不能拿來繞過
            {"type": "websocket.receive", "text": KEY_A.decode(), "bytes": None},
            then(False, KEY_A),
            _disconnect_msg(),
        ]
    )
    await _run(ws)

    assert _isolate["open_args"] == (
        NODE,
        "qemu",
        VMID,
        "5900",
        "fresh-ticket",
        "PVEAuthCookie=abc",
    )
    assert _isolate["permission_calls"] == [
        {"session": _isolate["session"], "user": _isolate["user"], "vmid": VMID}
    ]
    assert _isolate["find_resource_calls"] == [VMID]
    assert _isolate["ticket_calls"] == [(NODE, VMID, "PVEAuthCookie=abc", "csrf")]
    sent = b"".join(_isolate["pve"].sent)
    assert sent == (
        HANDSHAKE + UPDATE_REQUEST + KEY_A + KEY_A_UP + UPDATE_REQUEST + KEY_A
    )
    assert all(isinstance(frame, bytes) for frame in _isolate["pve"].sent)
    assert ws.close_calls == []
    assert _isolate["pve"].closed


async def test_connection_opened_during_takeover_still_shows_the_screen(
    takeover: Any, _isolate: dict[str, Any]
) -> None:
    """接管中才打開主控台：握手照常完成、看得到畫面，但不能操作。"""
    takeover(True)
    ws = FakeClientWs(
        [
            _frame(HANDSHAKE + UPDATE_REQUEST + KEY_A),
            _frame(POINTER + UPDATE_REQUEST),
            _disconnect_msg(),
        ]
    )
    await _run(ws)

    assert b"".join(_isolate["pve"].sent) == HANDSHAKE + UPDATE_REQUEST * 2
    assert ws.close_calls == []


async def test_out_of_sync_stream_is_closed_when_taken_over(
    takeover: Any, _isolate: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """先故意送不認得的訊息弄亂切框，接管後也不能靠這條連線操作。"""
    junk = b"\x63junk"

    def taken_over(_ws: FakeClientWs) -> dict[str, Any]:
        takeover(True)
        return _frame(KEY_A)

    ws = FakeClientWs(
        [
            _frame(HANDSHAKE),
            _frame(junk),
            _frame(KEY_A),
            taken_over,
            _frame(KEY_A),
        ]
    )
    with caplog.at_level(logging.WARNING, logger=vnc.logger.name):
        await _run(ws)

    # 接管前照常轉發，接管後第一筆資料就斷線
    assert b"".join(_isolate["pve"].sent) == HANDSHAKE + junk + KEY_A
    assert ws.close_calls == [(1008, "Input stream out of sync")]
    assert _isolate["pve"].closed
    assert "lost sync" in caplog.text


async def test_disconnect_set_while_waiting_for_client(
    _isolate: dict[str, Any],
) -> None:
    def upstream_closed(ws: FakeClientWs) -> dict[str, Any]:
        # 等待 client 訊息期間上游已斷線
        assert ws.disconnect is not None
        ws.disconnect.set()
        return {"type": "websocket.receive", "text": "late"}

    ws = FakeClientWs([cast(Callable[..., Any], upstream_closed)])
    await _run(ws)

    assert _isolate["pve"].sent == []
    assert _isolate["pve"].closed


async def test_client_disconnect_exception_is_normal_end(
    _isolate: dict[str, Any],
) -> None:
    ws = FakeClientWs([WebSocketDisconnect(1006)])
    await _run(ws)

    assert ws.close_calls == []
    assert _isolate["pve"].closed


async def test_forwarding_error_is_logged(
    caplog: pytest.LogCaptureFixture, _isolate: dict[str, Any]
) -> None:
    _isolate["pve"] = FakePve(send_error=RuntimeError("pipe broken"))
    ws = FakeClientWs([{"type": "websocket.receive", "text": "x"}])
    with caplog.at_level(logging.ERROR, logger=vnc.logger.name):
        await _run(ws)

    assert any("Error forwarding to Proxmox" in r.getMessage() for r in caplog.records)
    assert _isolate["pve"].closed


# ── 定期重驗證 ──────────────────────────────────────────────────────


class _CloseAwareWs(FakeClientWs):
    """close() 會讓等待中的 receive() 回傳斷線，模擬真實 WebSocket。"""

    def __init__(self) -> None:
        super().__init__([_frame(HANDSHAKE)])
        self._closed = asyncio.Event()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))
        self._closed.set()

    async def receive(self) -> dict[str, Any]:
        if self.script:
            return await super().receive()
        await self._closed.wait()
        return _disconnect_msg()


async def test_revoked_user_is_disconnected_by_revalidation(
    monkeypatch: pytest.MonkeyPatch, _isolate: dict[str, Any]
) -> None:
    """連線開著時分享被移除（重驗證回 False）：watchdog 以 1008 關線。"""
    monkeypatch.setattr(vnc, "_REVALIDATION_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(vnc, "_console_still_authorized", lambda *a, **k: False)
    ws = _CloseAwareWs()

    await _run(ws)

    assert (1008, "Permission denied") in ws.close_calls
    assert _isolate["pve"].closed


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
    monkeypatch.setattr(vnc, "require_resource_console_access", lambda **kw: None)
    for user, token_version in [
        (_db_user(is_active=False), 2),
        (_db_user(token_version=3), 2),
        (_db_user(totp_required=True), 2),
        (None, 2),
    ]:
        monkeypatch.setattr(
            vnc, "Session", lambda engine, user=user: _FakeDbSession(user)
        )
        assert vnc._console_still_authorized(USER_ID, token_version, VMID) is False


def test_console_still_authorized_rejects_lost_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.exceptions import PermissionDeniedError

    seen: list[dict[str, Any]] = []

    def denied(**kwargs: Any) -> None:
        seen.append(kwargs)
        raise PermissionDeniedError("no")

    user = _db_user()
    monkeypatch.setattr(vnc, "require_resource_console_access", denied)
    monkeypatch.setattr(vnc, "Session", lambda engine: _FakeDbSession(user))
    assert vnc._console_still_authorized(USER_ID, 2, VMID) is False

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
    monkeypatch.setattr(vnc, "require_resource_console_access", allowed)
    monkeypatch.setattr(vnc, "Session", lambda engine: _FakeDbSession(user))
    assert vnc._console_still_authorized(USER_ID, 2, VMID) is True

    assert len(seen) == 1
    assert seen[0]["user"] is user
    assert seen[0]["vmid"] == VMID
    assert isinstance(seen[0]["session"], _FakeDbSession)
