"""app.infrastructure.proxmox.guest 的分支覆蓋：QEMU guest agent 與 LXC pct exec。"""

from __future__ import annotations

import logging
from typing import Any

import paramiko
import pytest
import requests
from proxmoxer.core import ResourceException

from app.exceptions import AppError, ProxmoxError
from app.infrastructure.proxmox import guest
from app.infrastructure.proxmox.settings import ProxmoxSettings


class _Agent:
    """假的 ``nodes(node).qemu(vmid).agent(cmd)``。"""

    def __init__(self, api: _QemuApi, cmd: str) -> None:
        self.api = api
        self.cmd = cmd

    def post(self, **kwargs: Any) -> Any:
        self.api.calls.append(("post", self.cmd, kwargs))
        if self.cmd == "ping":
            if self.api.ping_error is not None:
                raise self.api.ping_error
            return None
        if self.cmd == "exec":
            return {"pid": "42"}
        raise AssertionError(self.cmd)

    def get(self, **kwargs: Any) -> Any:
        self.api.calls.append(("get", self.cmd, kwargs))
        if self.cmd == "get-osinfo":
            if isinstance(self.api.osinfo, Exception):
                raise self.api.osinfo
            return self.api.osinfo
        if self.cmd == "exec-status":
            return self.api.statuses.pop(0)
        raise AssertionError(self.cmd)


class _QemuApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.ping_error: Exception | None = None
        self.osinfo: Any = None
        self.statuses: list[dict] = []

    def agent(self, cmd: str) -> _Agent:
        return _Agent(self, cmd)


class _Proxmox:
    def __init__(self, qemu: _QemuApi) -> None:
        self._qemu = qemu
        self.node: str | None = None
        self.vmid: int | None = None

    def nodes(self, node: str) -> _Proxmox:
        self.node = node
        return self

    def qemu(self, vmid: int) -> _QemuApi:
        self.vmid = vmid
        return self._qemu


@pytest.fixture
def qemu(monkeypatch: pytest.MonkeyPatch) -> _QemuApi:
    api = _QemuApi()
    proxmox = _Proxmox(api)
    monkeypatch.setattr(guest, "get_proxmox_api_for_node", lambda _node: proxmox)
    monkeypatch.setattr(guest.time, "sleep", lambda _s: None)
    return api


def test_ping_qemu_agent_true_and_false(qemu: _QemuApi) -> None:
    assert guest.ping_qemu_agent("pve1", 100) is True
    qemu.ping_error = RuntimeError("QEMU guest agent is not running")
    assert guest.ping_qemu_agent("pve1", 100) is False


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.Timeout("timed out"),
        requests.exceptions.ConnectionError("connection refused"),
        ProxmoxError("PVE unavailable"),
        ResourceException(408, "Request Timeout", ""),
        ResourceException(502, "Bad Gateway", ""),
        ResourceException(503, "Service Unavailable", ""),
        ResourceException(504, "Gateway Timeout", ""),
        ResourceException(595, "Node error", ""),
        ResourceException(599, "Node error", ""),
    ],
)
def test_is_transient_agent_ping_error_accepts_transient(exc: Exception) -> None:
    assert guest.is_transient_agent_ping_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        ResourceException(401, "Unauthorized", ""),
        ResourceException(403, "Forbidden", "Permission denied"),
        ResourceException(404, "Not Found", ""),
        ResourceException(500, "Internal Server Error", "backend exploded"),
        RuntimeError("guest agent is not running"),
    ],
)
def test_is_transient_agent_ping_error_rejects_non_transient(
    exc: Exception,
) -> None:
    assert guest.is_transient_agent_ping_error(exc) is False


def test_get_osinfo_accepts_unwrapped_dict(qemu: _QemuApi) -> None:
    qemu.osinfo = {"id": "ubuntu"}
    assert guest.get_osinfo_qemu("pve1", 100) == {"id": "ubuntu"}


@pytest.mark.parametrize(
    "osinfo", [RuntimeError("unsupported"), ["x"], {"result": "x"}]
)
def test_get_osinfo_returns_none_for_errors_and_odd_payloads(
    qemu: _QemuApi, osinfo: Any
) -> None:
    qemu.osinfo = osinfo
    assert guest.get_osinfo_qemu("pve1", 100) is None


@pytest.mark.parametrize(
    "ping_error",
    [
        ResourceException(403, "Forbidden", "Permission denied"),
        ResourceException(
            500, "Internal Server Error", "QEMU guest agent is not running"
        ),
        requests.exceptions.ConnectionError("connection refused"),
        requests.exceptions.Timeout("timed out"),
    ],
)
def test_ping_qemu_agent_distinguishes_agent_errors_from_upstream(
    qemu: _QemuApi, ping_error: Exception
) -> None:
    qemu.ping_error = ping_error
    if isinstance(ping_error, ResourceException) and ping_error.status_code == 500:
        # agent 未回應是 500，仍回 False（開機輪詢用）
        assert guest.ping_qemu_agent("pve1", 100) is False
    else:
        with pytest.raises(type(ping_error)):
            guest.ping_qemu_agent("pve1", 100)


@pytest.mark.parametrize(
    "osinfo",
    [
        ResourceException(403, "Forbidden", "Permission denied"),
        ResourceException(500, "Internal Server Error", "backend exploded"),
        requests.exceptions.ConnectionError("connection refused"),
        requests.exceptions.Timeout("timed out"),
    ],
)
def test_get_osinfo_raises_for_upstream_errors(
    qemu: _QemuApi, osinfo: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    qemu.osinfo = osinfo
    with caplog.at_level(logging.ERROR, logger="app.infrastructure.proxmox.guest"):
        with pytest.raises(type(osinfo)):
            guest.get_osinfo_qemu("pve1", 100)
    assert "get-osinfo" in caplog.text


@pytest.mark.parametrize(
    "osinfo",
    [
        ResourceException(501, "Not Implemented", "command not supported"),
        ResourceException(
            500, "Internal Server Error", "QEMU guest agent is not running"
        ),
        ResourceException(500, "No QEMU guest agent configured", ""),
        ResourceException(
            500,
            "Internal Server Error",
            "The command guest-get-osinfo has not been found",
        ),
        ResourceException(
            500, "Internal Server Error", "Command guest-get-osinfo has been disabled"
        ),
    ],
)
def test_get_osinfo_returns_none_when_agent_does_not_support_it(
    qemu: _QemuApi, osinfo: Exception
) -> None:
    qemu.osinfo = osinfo
    assert guest.get_osinfo_qemu("pve1", 100) is None


def test_exec_qemu_does_not_mask_upstream_ping_errors_as_agent_down(
    qemu: _QemuApi,
) -> None:
    qemu.ping_error = ResourceException(403, "Forbidden", "Permission denied")

    with pytest.raises(ResourceException):
        guest.exec_qemu("pve1", 100, ["true"])


def test_exec_qemu_polls_until_exited(qemu: _QemuApi) -> None:
    qemu.statuses = [
        {"exited": 0},
        {"exited": 1, "exitcode": 3, "out-data": "hello", "err-data": None},
    ]

    result = guest.exec_qemu("pve1", 100, ["echo", "hello"], poll_interval=0)

    assert result == (3, "hello", "")
    assert ("post", "exec", {"command": ["echo", "hello"]}) in qemu.calls
    assert ("get", "exec-status", {"pid": 42}) in qemu.calls


def test_exec_qemu_without_agent_is_400(qemu: _QemuApi) -> None:
    qemu.ping_error = RuntimeError("not running")

    with pytest.raises(AppError) as excinfo:
        guest.exec_qemu("pve1", 100, ["true"])

    assert excinfo.value.status_code == 400


def test_exec_qemu_timeout_is_504(
    qemu: _QemuApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = [0.0, 0.5]
    monkeypatch.setattr(guest.time, "monotonic", lambda: ticks.pop(0) if ticks else 5.0)
    qemu.statuses = [{"exited": 0}]

    with pytest.raises(AppError) as excinfo:
        guest.exec_qemu("pve1", 100, ["sleep", "9"], timeout=1.0)

    assert excinfo.value.status_code == 504


class _SshClient:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _settings(user: str) -> ProxmoxSettings:
    return ProxmoxSettings(
        host="10.0.0.1",
        user=user,
        password="secret",
        verify_ssl=False,
        iso_storage="local",
        api_timeout=10,
        task_check_interval=1,
        pool_name="SkyLab",
    )


@pytest.mark.parametrize(
    ("user", "node_host", "expected_user", "expected_host"),
    [
        ("root@pam", "10.0.0.21", "root", "10.0.0.21"),
        ("admin", None, "admin", "10.0.0.1"),
    ],
)
def test_exec_lxc_runs_pct_exec_on_node_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
    user: str,
    node_host: str | None,
    expected_user: str,
    expected_host: str,
) -> None:
    ssh = _SshClient()
    seen: dict[str, Any] = {}

    def _create(host: str, port: int, ssh_user: str, password: str, **kwargs: Any):
        seen["create"] = (host, port, ssh_user, password, kwargs)
        return ssh

    def _exec(client: Any, command: str, **kwargs: Any) -> tuple[int, str, str]:
        seen["exec"] = (client, command, kwargs)
        return 0, "ok", ""

    monkeypatch.setattr(guest, "get_connection_id_for_node", lambda _n: 3)
    monkeypatch.setattr(guest, "get_proxmox_settings", lambda _cid: _settings(user))
    monkeypatch.setattr(guest, "get_node_host", lambda _n: node_host)
    monkeypatch.setattr(guest, "get_active_host", lambda _cid: "10.0.0.1")
    monkeypatch.setattr(guest, "create_password_client", _create)
    monkeypatch.setattr(guest, "exec_command", _exec)

    result = guest.exec_lxc("pve1", 101, "echo 'hi'", timeout=5, stdin="pw")

    assert result == (0, "ok", "")
    assert seen["create"] == (
        expected_host,
        22,
        expected_user,
        "secret",
        {"timeout": 30},
    )
    assert seen["exec"][1] == "pct exec 101 -- /bin/sh -c 'echo '\"'\"'hi'\"'\"''"
    assert seen["exec"][2] == {"timeout": 5, "stdin": "pw"}
    assert ssh.closed is True


def test_exec_lxc_bad_host_key_becomes_readable_502(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeKey:
        def get_base64(self) -> str:
            return "AAAAB3NzaC1yc2E="

    def _bad_key(*_args: Any, **_kwargs: Any) -> Any:
        raise paramiko.BadHostKeyException("10.0.0.21", _FakeKey(), _FakeKey())

    monkeypatch.setattr(guest, "get_connection_id_for_node", lambda _n: 3)
    monkeypatch.setattr(
        guest, "get_proxmox_settings", lambda _cid: _settings("root@pam")
    )
    monkeypatch.setattr(guest, "get_node_host", lambda _n: "10.0.0.21")
    monkeypatch.setattr(guest, "get_active_host", lambda _cid: "10.0.0.1")
    monkeypatch.setattr(guest, "create_password_client", _bad_key)

    def _exec_should_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("exec_command must not run after a bad host key")

    monkeypatch.setattr(guest, "exec_command", _exec_should_not_run)

    with pytest.raises(ProxmoxError) as excinfo:
        guest.exec_lxc("pve1", 101, "echo 'hi'")

    assert excinfo.value.status_code == 502
    # 訊息會回給一般使用者，只留節點名稱，不帶節點的內網位址
    assert "10.0.0.21" not in str(excinfo.value)
    assert "10.0.0.21" not in excinfo.value.message
