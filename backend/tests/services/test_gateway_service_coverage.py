"""Coverage tests for app.services.network.gateway_service."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.exceptions import BadRequestError, ProxmoxError, UpstreamServiceError
from app.repositories import gateway_config as gw_repo
from app.repositories import wireguard_peer as peer_repo
from app.services.network import gateway_service, ip_management_service
from app.services.network import nginx_gateway_service as nginx


class _Client:
    def __init__(self, sftp=None) -> None:
        self.closed = False
        self._sftp = sftp

    def close(self) -> None:
        self.closed = True

    def open_sftp(self):
        if isinstance(self._sftp, Exception):
            raise self._sftp
        return self._sftp


class _Handle:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def read(self) -> bytes:
        return self._data


class _Sftp:
    def __init__(self, data: bytes | None = None, missing: bool = False) -> None:
        self._data = data
        self._missing = missing
        self.closed = False
        self.timeouts: list[float] = []

    def get_channel(self):
        return SimpleNamespace(settimeout=self.timeouts.append)

    def open(self, _path: str, _mode: str):
        if self._missing:
            raise FileNotFoundError(_path)
        return _Handle(self._data or b"")

    def close(self) -> None:
        self.closed = True


def _config(**overrides):
    values = {
        "host": "10.0.0.1",
        "ssh_port": 22,
        "ssh_user": "root",
        "public_key": "ssh-ed25519 AAA",
        "encrypted_private_key": "enc",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def configured(monkeypatch):
    config = _config()
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: config)
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "PEM")
    return config


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(gateway_service, "make_client", lambda *a, **k: client)
    return client


# ── 基本 helper ──────────────────────────────────────────────────────────


def test_systemd_unit_rejects_unknown_service() -> None:
    with pytest.raises(BadRequestError):
        gateway_service._systemd_unit("haproxy")


def test_make_client_passes_timeout(monkeypatch) -> None:
    seen = {}

    def fake_create(host, port, user, pem, *, timeout):
        seen.update(host=host, port=port, user=user, pem=pem, timeout=timeout)
        return "client"

    monkeypatch.setattr(gateway_service, "create_key_client", fake_create)
    assert gateway_service.make_client("h", 2222, "u", "pem") == "client"
    assert seen == {"host": "h", "port": 2222, "user": "u", "pem": "pem", "timeout": 10}


def test_exec_checked_raises_on_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        gateway_service, "exec_command", lambda *_a, **_k: (1, "", "boom")
    )
    with pytest.raises(ProxmoxError):
        gateway_service.exec_checked(object(), "false", "failed")

    monkeypatch.setattr(gateway_service, "exec_command", lambda *_a, **_k: (2, "", ""))
    with pytest.raises(ProxmoxError):
        gateway_service.exec_checked(object(), "false", "failed")


# ── 已儲存連線 / host key ────────────────────────────────────────────────


def test_saved_connection_uses_decrypted_key(monkeypatch, configured) -> None:
    seen = {}

    def fake_test(**kwargs):
        seen.update(kwargs)
        return True, "ok"

    monkeypatch.setattr(gateway_service, "test_connection", fake_test)
    assert gateway_service.test_saved_connection(object()) == (True, "ok")
    assert seen["private_key_pem"] == "PEM"
    assert seen["host"] == "10.0.0.1"


def test_reset_host_key(monkeypatch) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(gateway_service, "forget_host_key", forgotten.append)

    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: None)
    with pytest.raises(BadRequestError):
        gateway_service.reset_host_key(object())

    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: _config(host=""))
    with pytest.raises(BadRequestError):
        gateway_service.reset_host_key(object())

    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: _config())
    assert gateway_service.reset_host_key(object()) == "10.0.0.1"
    assert forgotten == ["10.0.0.1"]


def test_get_config_requires_host_and_key(monkeypatch) -> None:
    monkeypatch.setattr(
        gw_repo, "get_gateway_config", lambda _s: _config(encrypted_private_key="")
    )
    with pytest.raises(BadRequestError):
        gateway_service._get_credentials(object())


# ── SSH client context managers ──────────────────────────────────────────


def test_gateway_client_closes_connection(monkeypatch, configured) -> None:
    client = _patch_client(monkeypatch, _Client())
    with gateway_service.gateway_client(object()) as opened:
        assert opened is client
    assert client.closed is True


def test_gateway_client_or_502_success_and_failure(monkeypatch, configured) -> None:
    client = _patch_client(monkeypatch, _Client())
    with gateway_service.gateway_client_or_502(object()) as opened:
        assert opened is client
    assert client.closed is True

    def boom(*_a, **_k):
        raise OSError("unreachable")

    monkeypatch.setattr(gateway_service, "make_client", boom)
    with pytest.raises(UpstreamServiceError):
        with gateway_service.gateway_client_or_502(object()):
            pass


# ── test_connection ──────────────────────────────────────────────────────


def test_connection_ok_and_unexpected(monkeypatch) -> None:
    client = _patch_client(monkeypatch, _Client())
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: (0, "ok\n", ""))
    ok, _ = gateway_service.test_connection("h", 22, "root", "pem")
    assert ok is True
    assert client.closed is True

    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: (0, "nope", ""))
    ok, message = gateway_service.test_connection("h", 22, "root", "pem")
    assert ok is False
    assert "nope" in message


# ── 設定檔讀寫 ───────────────────────────────────────────────────────────


def test_read_service_config_unknown_service(configured) -> None:
    with pytest.raises(BadRequestError):
        gateway_service.read_service_config(object(), "wireguard")


def test_read_service_config_returns_content(monkeypatch, configured) -> None:
    sftp = _Sftp(data=b"worker_processes 1;")
    _patch_client(monkeypatch, _Client(sftp=sftp))
    assert gateway_service.read_service_config(object(), "nginx") == (
        "worker_processes 1;"
    )
    assert sftp.closed is True


def test_read_service_config_missing_file(monkeypatch, configured) -> None:
    sftp = _Sftp(missing=True)
    _patch_client(monkeypatch, _Client(sftp=sftp))
    assert gateway_service.read_service_config(object(), "nginx") == ""
    assert sftp.closed is True


def test_read_service_config_sftp_failure(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client(sftp=OSError("no sftp")))
    with pytest.raises(ProxmoxError):
        gateway_service.read_service_config(object(), "nginx")


def test_write_service_config_unknown_service(configured) -> None:
    with pytest.raises(BadRequestError):
        gateway_service.write_service_config(object(), "wireguard", "x")


def test_write_service_config_paths(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    calls: list[tuple] = []

    def ok(client, path, content, *, reload):
        calls.append((path, content, reload))

    monkeypatch.setattr(nginx, "write_validated_config", ok)
    gateway_service.write_service_config(object(), "nginx", "conf")
    assert calls == [(nginx.NGINX_CONF_PATH, "conf", False)]

    def proxmox_fail(*_a, **_k):
        raise ProxmoxError("nginx -t failed")

    monkeypatch.setattr(nginx, "write_validated_config", proxmox_fail)
    with pytest.raises(ProxmoxError, match="nginx -t failed"):
        gateway_service.write_service_config(object(), "nginx", "conf")

    def other_fail(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(nginx, "write_validated_config", other_fail)
    with pytest.raises(ProxmoxError):
        gateway_service.write_service_config(object(), "nginx", "conf")


# ── 服務控制 / 狀態 / 日誌 ──────────────────────────────────────────────


def test_control_service_invalid_action(configured) -> None:
    with pytest.raises(BadRequestError):
        gateway_service.control_service(object(), "nginx", "explode")


def test_control_service_wireguard_reload_rejected(monkeypatch, configured) -> None:
    def fail(*_a, **_k):
        raise AssertionError("wireguard reload 不應建立 SSH 連線")

    monkeypatch.setattr(gateway_service, "make_client", fail)
    with pytest.raises(BadRequestError):
        gateway_service.control_service(object(), "wireguard", "reload")


def test_control_service_wireguard_restart_still_allowed(
    monkeypatch, configured
) -> None:
    _patch_client(monkeypatch, _Client())
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: (0, "active\n", ""))
    ok, _message = gateway_service.control_service(object(), "wireguard", "restart")
    assert ok is True


def test_control_service_restart_not_active(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: (3, "failed\n", ""))
    ok, message = gateway_service.control_service(object(), "nginx", "restart")
    assert ok is False
    assert "failed" in message


def test_control_service_empty_output_and_connect_error(
    monkeypatch, configured
) -> None:
    _patch_client(monkeypatch, _Client())
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: (0, "", ""))
    ok, message = gateway_service.control_service(object(), "nginx", "reload")
    assert ok is True
    assert message

    def boom(*_a, **_k):
        raise OSError("unreachable")

    monkeypatch.setattr(gateway_service, "make_client", boom)
    assert gateway_service.control_service(object(), "nginx", "start") == (
        False,
        "unreachable",
    )


def test_get_service_logs(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    seen: list[str] = []

    def fake_exec(_client, command, **_k):
        seen.append(command)
        return 0, "line1\n", "line2\n"

    monkeypatch.setattr(gateway_service, "_exec", fake_exec)
    ok, logs = gateway_service.get_service_logs(object(), "nginx", lines=5)
    assert ok is True
    assert logs == "line1\nline2"
    # journalctl 經提權包裝（非 root 帳號用 sudo -n）
    assert any("journalctl -u nginx --no-pager -n 5" in command for command in seen)
    assert any("sudo -n" in command for command in seen)


@pytest.mark.parametrize("lines", [-5, 0, 2001, 10_000_000])
def test_get_service_logs_rejects_out_of_range_lines(monkeypatch, lines) -> None:
    def fail(*_a, **_k):
        raise AssertionError("行數超範圍時不應建立 SSH 連線")

    monkeypatch.setattr(gateway_service, "make_client", fail)
    with pytest.raises(BadRequestError):
        gateway_service.get_service_logs(object(), "nginx", lines=lines)


def test_get_service_logs_accepts_max_lines(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    seen: list[str] = []

    def fake_exec(_client, command, **_k):
        seen.append(command)
        return 0, "log\n", ""

    monkeypatch.setattr(gateway_service, "_exec", fake_exec)
    ok, logs = gateway_service.get_service_logs(object(), "nginx", lines=2000)
    assert ok is True
    assert logs == "log"
    assert any("journalctl -u nginx --no-pager -n 2000" in command for command in seen)


def test_get_service_logs_journalctl_failure_raises(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    monkeypatch.setattr(
        gateway_service,
        "_exec",
        lambda *_a, **_k: (1, "", "Failed to open journal: Permission denied"),
    )
    with pytest.raises(ProxmoxError) as excinfo:
        gateway_service.get_service_logs(object(), "nginx", lines=50)
    assert "Permission denied" in str(excinfo.value)


def test_get_service_status(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    results = iter([(0, "active\n", ""), (0, "ActiveState=active\n", "")])
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: next(results))
    assert gateway_service.get_service_status(object(), "nginx") == (
        True,
        "ActiveState=active",
    )


def test_get_service_status_inactive_returns_false(monkeypatch, configured) -> None:
    _patch_client(monkeypatch, _Client())
    results = iter([(3, "inactive\n", ""), (0, "ActiveState=inactive\n", "")])
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: next(results))
    assert gateway_service.get_service_status(object(), "nginx") == (
        False,
        "ActiveState=inactive",
    )


def test_get_service_status_queries_without_privilege_escalation(
    monkeypatch, configured
) -> None:
    # is-active／show 不需要 root：直接執行，不包 privileged_command，
    # 否則沒有免密碼 sudo 時 exit 3 會和 inactive 混淆，查不到狀態
    # 卻被回報成「已停止」
    _patch_client(monkeypatch, _Client())
    seen: list[str] = []
    results = iter([(0, "active\n", ""), (0, "ActiveState=active\n", "")])

    def fake_exec(_client, command, **_k):
        seen.append(command)
        return next(results)

    monkeypatch.setattr(gateway_service, "_exec", fake_exec)
    assert gateway_service.get_service_status(object(), "nginx") == (
        True,
        "ActiveState=active",
    )
    assert seen == [
        "systemctl is-active nginx",
        "systemctl show nginx --no-page -p ActiveState,SubState,MainPID 2>&1 | head -5",
    ]


def test_get_service_status_unreachable_raises(monkeypatch, configured, caplog) -> None:
    def boom(*_a, **_k):
        raise OSError("down")

    monkeypatch.setattr(gateway_service, "make_client", boom)
    with caplog.at_level("ERROR", logger=gateway_service.__name__):
        with pytest.raises(UpstreamServiceError) as excinfo:
            gateway_service.get_service_status(object(), "wireguard")
    assert excinfo.value.status_code == 502
    assert any(record.levelname == "ERROR" for record in caplog.records)


# ── WireGuard ────────────────────────────────────────────────────────────


def test_parse_wireguard_dump_tolerates_bad_numbers() -> None:
    dump = "priv\tpub\tnotaport\toff\npeer\tpsk\tep\tips\tbad\tx\ty\n"
    metrics = gateway_service._parse_wireguard_dump(dump, now_timestamp=1000)
    assert metrics["listen_port"] is None
    assert metrics["live_peers"] == 1
    assert metrics["recent_handshakes"] == 0
    assert metrics["transfer_rx_bytes"] == 0
    assert metrics["transfer_tx_bytes"] == 0


def _patch_overview_deps(monkeypatch, subnet) -> None:
    monkeypatch.setattr(
        peer_repo, "list_active_unexpired", lambda *, session, now: [1, 2]
    )
    monkeypatch.setattr(peer_repo, "list_expired_active", lambda *, session, now: [3])
    monkeypatch.setattr(ip_management_service, "get_subnet_config", lambda _s: subnet)


def test_wireguard_overview_with_runtime_metrics(monkeypatch, configured) -> None:
    _patch_overview_deps(monkeypatch, SimpleNamespace(cidr="10.20.0.0/24"))
    _patch_client(monkeypatch, _Client())
    dump = "priv\tpub\t51820\toff\npeer\tpsk\tep\tips\t0\t10\t20\n"
    monkeypatch.setattr(gateway_service, "_exec", lambda *_a, **_k: (0, dump, ""))

    overview = gateway_service.get_wireguard_overview(object())

    assert overview.authorized_sessions == 2
    assert overview.expired_sessions == 1
    assert overview.vm_subnet == "10.20.0.0/24"
    assert overview.listen_port == 51820
    assert overview.transfer_rx_bytes == 10


def test_wireguard_overview_ssh_failure_is_logged(
    monkeypatch, configured, caplog
) -> None:
    _patch_overview_deps(monkeypatch, None)

    def boom(*_a, **_k):
        raise OSError("unreachable")

    monkeypatch.setattr(gateway_service, "make_client", boom)

    with caplog.at_level("WARNING", logger=gateway_service.__name__):
        overview = gateway_service.get_wireguard_overview(object())

    assert overview.inspection_available is False
    assert overview.live_peers == 0
    assert any(
        record.levelname == "WARNING"
        and "Unable to inspect WireGuard" in record.getMessage()
        and "unreachable" in record.getMessage()
        for record in caplog.records
    )


# ── UFW 對外 port 放行範圍同步 ───────────────────────────────────────────


def test_sync_forward_port_range_uses_gateway_config(monkeypatch) -> None:
    from app.repositories import gateway_config as gw_repo

    seen: list[object] = []

    def fake_get(_session):
        seen.append(_session)
        return None

    monkeypatch.setattr(gw_repo, "get_gateway_config", fake_get)

    assert gateway_service.sync_forward_port_range(object(), 40000, 49999) is False
    assert len(seen) == 1
