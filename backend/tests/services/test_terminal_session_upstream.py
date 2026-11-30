"""TerminalSessionManager._connect_upstream：向 PVE 開 termproxy、認證、等 OK，以及各種失敗的回報。"""

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
import websockets

from app.exceptions import NotFoundError, ProxmoxError
from app.services.proxmox import proxmox_service
from app.services.resource import terminal_session_manager as module
from app.services.resource.terminal_session_manager import (
    TerminalSessionManager,
    TerminalUpstreamError,
)

VMID = 202
NODE = "pve2"


class FakePve:
    def __init__(
        self,
        frames: list[Any] | None = None,
        *,
        send_error: Exception | None = None,
    ) -> None:
        self.frames = [b"OK"] if frames is None else list(frames)
        self.send_error = send_error
        self.sent: list[Any] = []
        self.closed = False

    async def recv(self) -> Any:
        if not self.frames:
            await asyncio.sleep(3600)
        frame = self.frames.pop(0)
        if isinstance(frame, Exception):
            raise frame
        return frame

    async def send(self, data: Any) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def pve(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"pve": FakePve(), "open_args": None, "open_kwargs": None}

    async def fake_get_session_ticket(node: str) -> tuple[str, str]:
        return "PVEAuthCookie=xyz", "csrf"

    async def fake_open(*args: Any, **kwargs: Any) -> FakePve:
        state["open_args"] = args
        state["open_kwargs"] = kwargs
        return cast(FakePve, state["pve"])

    monkeypatch.setattr(
        proxmox_service,
        "find_lxc",
        lambda vmid: {"node": NODE, "status": "running"},
    )
    monkeypatch.setattr(proxmox_service, "get_session_ticket", fake_get_session_ticket)
    monkeypatch.setattr(
        proxmox_service,
        "get_terminal_ticket",
        lambda node, vmid: {"port": "5910", "ticket": "term-ticket"},
    )
    monkeypatch.setattr(module, "get_connection_id_for_node", lambda node: "conn-1")
    monkeypatch.setattr(
        module,
        "get_proxmox_settings",
        lambda connection_id: SimpleNamespace(user="root@pam"),
    )
    monkeypatch.setattr(module, "open_vncwebsocket", fake_open)
    return state


async def _connect() -> tuple[Any, bytes]:
    return await asyncio.wait_for(TerminalSessionManager()._connect_upstream(VMID), 5)


async def _failure_reason() -> str:
    with pytest.raises(TerminalUpstreamError) as caught:
        await _connect()
    return caught.value.reason


async def test_opens_termproxy_and_authenticates_as_the_connection_user(
    pve: dict[str, Any],
) -> None:
    upstream, initial = await _connect()

    assert upstream is pve["pve"]
    assert initial == b""
    assert pve["open_args"] == (
        NODE,
        "lxc",
        VMID,
        "5910",
        "term-ticket",
        "PVEAuthCookie=xyz",
    )
    assert pve["open_kwargs"] == {"open_timeout": module._UPSTREAM_TIMEOUT_SECONDS}
    # 結尾的換行不能少，termproxy 靠它判斷認證訊息結束
    assert pve["pve"].sent == ["root@pam:term-ticket\n"]
    assert not pve["pve"].closed


async def test_output_sent_together_with_ok_is_kept(pve: dict[str, Any]) -> None:
    pve["pve"] = FakePve([b"OKlogin: "])

    _upstream, initial = await _connect()

    assert initial == b"login: "


async def test_ok_as_a_text_frame_is_accepted(pve: dict[str, Any]) -> None:
    pve["pve"] = FakePve(["OK"])

    _upstream, initial = await _connect()

    assert initial == b""


async def test_container_not_found(
    monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]
) -> None:
    def not_found(vmid: int) -> Any:
        raise NotFoundError()

    monkeypatch.setattr(proxmox_service, "find_lxc", not_found)

    assert await _failure_reason() == "LXC container not found"


async def test_session_ticket_failure(
    monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]
) -> None:
    async def failing(node: str) -> Any:
        raise ProxmoxError("auth failed")

    monkeypatch.setattr(proxmox_service, "get_session_ticket", failing)

    assert await _failure_reason() == "Authentication failed"


async def test_open_rejected_with_invalid_status(
    monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]
) -> None:
    async def rejected(*args: Any, **kwargs: Any) -> Any:
        raise websockets.exceptions.InvalidStatus(
            cast(Any, SimpleNamespace(status_code=403, headers={"x": "y"}))
        )

    monkeypatch.setattr(module, "open_vncwebsocket", rejected)

    assert await _failure_reason() == "Proxmox connection failed"


async def test_open_fails_with_a_network_error(
    monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]
) -> None:
    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise OSError("no route to host")

    monkeypatch.setattr(module, "open_vncwebsocket", unreachable)

    assert await _failure_reason() == "Proxmox connection failed"


async def test_auth_message_send_failure_closes_the_upstream(
    pve: dict[str, Any],
) -> None:
    pve["pve"] = FakePve(send_error=OSError("broken pipe"))

    assert await _failure_reason() == "Proxmox connection failed"
    assert pve["pve"].closed


async def test_reply_other_than_ok_closes_the_upstream(pve: dict[str, Any]) -> None:
    pve["pve"] = FakePve([b"denied"])

    assert await _failure_reason() == "Proxmox connection failed"
    assert pve["pve"].closed


async def test_upstream_closing_before_ok_is_a_connection_failure(
    pve: dict[str, Any],
) -> None:
    pve["pve"] = FakePve([ConnectionError("closed")])

    assert await _failure_reason() == "Proxmox connection failed"
    assert pve["pve"].closed


async def test_no_reply_within_the_timeout_closes_the_upstream(
    monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]
) -> None:
    monkeypatch.setattr(module, "_UPSTREAM_TIMEOUT_SECONDS", 0.05)
    pve["pve"] = FakePve([])

    assert await _failure_reason() == "Proxmox connection failed"
    assert pve["pve"].closed


async def test_unexpected_errors_are_not_disguised_as_connection_failures(
    monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]
) -> None:
    def broken(node: str, vmid: int) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(proxmox_service, "get_terminal_ticket", broken)

    with pytest.raises(RuntimeError, match="boom"):
        await _connect()
