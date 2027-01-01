from __future__ import annotations

import logging
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.exceptions import BadRequestError, ConflictError, UpstreamServiceError
from app.repositories import gateway_config as gw_repo
from app.schemas.gateway import GatewayInstallInterface, GatewayInstallOptions
from app.services.network import gateway_install_service as svc
from app.services.network import gateway_service, ip_management_service

_STATUS_HEAD = """CLIENT=192.168.100.20
ROOT=1
RUNNING=0
EXIT=0
FINISHED=2026-09-27T03:10:00Z
STARTED=2026-09-27T03:05:12Z
HAS_LOG=1
OS=Debian GNU/Linux 13 (trixie)
LINK=eth0
LINK=eth1
LINK=veth9@if5
LINK=wg0
ADDR=lo 127.0.0.1/8
ADDR=eth0 192.168.100.5/24
ADDR=eth1 10.10.0.2/16
ADDR=wg0 10.250.0.1/16
DEFAULT_IFACE=eth0
COMPONENT=nginx 1
COMPONENT=wg 1
COMPONENT=certbot 0
COMPONENT=ufw 1
"""


def _status(head: str, log: str = "") -> str:
    return f"{head}---SKYLAB-LOG---\n{log}"


def test_parse_finished_status_with_interfaces_and_log() -> None:
    parsed = svc.parse_status_output(
        _status(_STATUS_HEAD, "\x1b[0;32m[INFO]\x1b[0m nginx 安裝完成\n")
    )

    assert parsed["state"] == "succeeded"
    assert parsed["root_access"] is True
    assert parsed["client_ip"] == "192.168.100.20"
    assert parsed["exit_code"] == 0
    assert parsed["started_at"].isoformat() == "2026-09-27T03:05:12+00:00"
    assert parsed["os_name"] == "Debian GNU/Linux 13 (trixie)"
    assert parsed["default_interface"] == "eth0"
    names = [iface.name for iface in parsed["interfaces"]]
    # veth 的 @ifN 後綴要去掉、lo 不列
    assert names == ["eth0", "eth1", "veth9", "wg0"]
    assert parsed["interfaces"][1].addresses == ["10.10.0.2/16"]
    # 系統不再簽發憑證，certbot 不算元件（舊輸出裡多出來的行直接忽略）
    assert parsed["components"] == {
        "nginx": True,
        "wireguard": True,
        "ufw": True,
    }
    # ANSI 顏色碼要剝掉
    assert parsed["log"] == "[INFO] nginx 安裝完成\n"


@pytest.mark.parametrize(
    ("replacements", "expected"),
    [
        ({"RUNNING=0": "RUNNING=1"}, "running"),
        ({"EXIT=0": "EXIT=1"}, "failed"),
        ({"EXIT=0\n": "", "FINISHED=2026-09-27T03:10:00Z\n": ""}, "interrupted"),
        (
            {
                "EXIT=0\n": "",
                "FINISHED=2026-09-27T03:10:00Z\n": "",
                "HAS_LOG=1\n": "",
            },
            "idle",
        ),
    ],
)
def test_parse_install_states(replacements: dict[str, str], expected: str) -> None:
    head = _STATUS_HEAD
    for old, new in replacements.items():
        head = head.replace(old, new)
    parsed = svc.parse_status_output(_status(head))
    assert parsed["state"] == expected
    if expected == "running":
        # 還在跑時上一輪的結束碼不算數
        assert parsed["exit_code"] is None
        assert parsed["finished_at"] is None


def _ifaces() -> list[GatewayInstallInterface]:
    return [
        GatewayInstallInterface(name="ens18", addresses=["192.168.100.5/24"]),
        GatewayInstallInterface(name="ens19", addresses=["10.10.0.2/16"]),
    ]


def test_suggest_options_matches_gateway_vm_ip_and_default_route() -> None:
    options = svc.suggest_install_options(
        interfaces=_ifaces(),
        default_interface="ens18",
        client_ip="192.168.100.20",
        gateway_vm_ip="10.10.0.2",
        forward_port_range=(40000, 40999),
    )
    assert options.ingress_interface == "ens18"
    assert options.vm_interface == "ens19"
    assert options.snat_address == "10.10.0.2"
    assert (options.forward_port_start, options.forward_port_end) == (40000, 40999)
    assert options.monitoring_allow_from == ["192.168.100.20"]
    assert options.listen_port == svc.settings.WIREGUARD_ENDPOINT_PORT


def test_suggest_options_falls_back_to_wireguard_vm_subnet() -> None:
    options = svc.suggest_install_options(
        interfaces=_ifaces(),
        default_interface=None,
        client_ip="not-an-ip",
        gateway_vm_ip=None,
        forward_port_range=None,
    )
    assert options.vm_interface == "ens19"
    assert options.ingress_interface == "ens18"
    assert (options.forward_port_start, options.forward_port_end) == (30000, 39999)
    assert options.monitoring_allow_from == []


def test_build_env_follows_backend_wireguard_settings() -> None:
    env = svc.build_env(
        GatewayInstallOptions(
            ingress_interface="ens18",
            vm_interface="ens19",
            snat_address="10.10.0.2",
            listen_port=51821,
            forward_port_start=30000,
            forward_port_end=39999,
            monitoring_allow_from=["192.168.100.20", "10.1.0.0/16"],
        )
    )
    settings = svc.settings
    assert env["WG_INTERFACE"] == settings.WIREGUARD_INTERFACE
    assert env["WG_CLIENT_SUBNET"] == settings.WIREGUARD_CLIENT_SUBNET
    assert env["WG_VM_SUBNET"] == settings.WIREGUARD_VM_SUBNET
    assert env["WG_ADDRESS"] == "10.250.0.1/16"
    assert env["FORWARD_PORT_RANGE"] == "30000:39999"
    assert env["MONITORING_ALLOW_FROM"] == "192.168.100.20/32,10.1.0.0/16"
    assert env["WG_INGRESS_INTERFACE"] == "ens18"
    assert env["WG_VM_INTERFACE"] == "ens19"


def test_build_env_omits_forward_port_extras_when_none_or_in_range() -> None:
    options = GatewayInstallOptions(forward_port_start=40000, forward_port_end=49999)
    assert "FORWARD_PORT_EXTRAS" not in svc.build_env(options)
    assert "FORWARD_PORT_EXTRAS" not in svc.build_env(
        options, extra_forward_ports=[(40010, "tcp")]
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_install_script_is_valid_bash() -> None:
    from pathlib import Path

    script = Path(__file__).resolve().parents[3] / "gateway" / "install.sh"
    result = subprocess.run(
        ["bash", "-n"],
        input=script.read_bytes(),
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")


def test_install_script_allows_forward_port_extras() -> None:
    from pathlib import Path

    script = (Path(__file__).resolve().parents[3] / "gateway" / "install.sh").read_text(
        encoding="utf-8"
    )

    assert 'FORWARD_PORT_EXTRAS="${FORWARD_PORT_EXTRAS:-}"' in script
    assert "^([0-9]+)/(tcp|udp)$" in script
    assert (
        'ufw allow "${extra_port}/${extra_proto}" comment "SkyLab port forwarding"'
        in script
    )
    # reserved ports 也要把範圍外仍在用的 port 加進去
    assert "reserved_ports" in script
    assert "FORWARD_PORT_EXTRAS" in script
    assert "net.ipv4.ip_local_reserved_ports = ${reserved_ports}" in script


def test_build_env_uses_configured_platform_subnet() -> None:
    env = svc.build_env(
        GatewayInstallOptions(),
        vm_subnet="192.168.60.0/24",
    )

    assert env["WG_VM_SUBNET"] == "192.168.60.0/24"


@pytest.mark.parametrize(
    "overrides",
    [
        {"vm_interface": "eth1; rm -rf /"},
        {"ingress_interface": "$(reboot)"},
        {"snat_address": "10.10.0.0/16"},
        {"monitoring_allow_from": ["1.2.3.4 && id"]},
        {"forward_port_start": 40000, "forward_port_end": 30000},
        {"listen_port": 30001},
    ],
)
def test_install_options_reject_unsafe_or_invalid_values(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        GatewayInstallOptions(**overrides)


def test_normalize_script_strips_bom_and_crlf() -> None:
    assert svc.normalize_script(b"\xef\xbb\xbf#!/bin/bash\r\necho ok\r\n") == (
        b"#!/bin/bash\necho ok\n"
    )


def test_repository_install_script_is_loadable() -> None:
    script = svc.load_install_script()
    assert script.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r\n" not in script


def test_start_command_runs_install_through_systemd_with_env() -> None:
    command = svc.build_start_command({"WG_VM_INTERFACE": "ens19", "HOME": "/root"})
    assert "systemd-run --unit=skylab-gateway-install --collect" in command
    assert "--setenv=WG_VM_INTERFACE=ens19" in command
    # 上傳檔路徑由外層 shell 展開 $HOME，不能被單引號包成字面值
    assert command.count('skylab-install "$HOME/.skylab-gateway-install.sh"') == 2
    assert "'$HOME" not in command


_ENV = svc.build_env(GatewayInstallOptions())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize(
    "command",
    [
        svc.status_script(),
        svc.build_status_command(),
        svc.start_script(_ENV),
        svc.build_start_command(_ENV),
    ],
)
def test_generated_commands_are_valid_bash(command: str) -> None:
    result = subprocess.run(
        ["bash", "-n", "-c", command], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_start_install_sets_sftp_channel_timeout(monkeypatch) -> None:
    # connect 的 timeout 不管之後的上傳：卡住的主機會讓 putfo 無限等著
    class _Channel:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, seconds: float) -> None:
            self.timeouts.append(seconds)

    channel = _Channel()

    class _Sftp:
        def get_channel(self) -> _Channel:
            return channel

        def putfo(self, _data, _name: str) -> None:
            return None

        def chmod(self, _name: str, _mode: int) -> None:
            return None

        def close(self) -> None:
            return None

    class _Client:
        def open_sftp(self) -> _Sftp:
            return _Sftp()

        def close(self) -> None:
            return None

    sentinel = object()
    monkeypatch.setattr(svc, "_connect", lambda _session: _Client())
    monkeypatch.setattr(svc, "load_install_script", lambda: b"#!/bin/sh\n")
    monkeypatch.setattr(
        svc.ip_management_service, "get_subnet_config", lambda _session: None
    )
    from app.repositories import nat_rule as nat_rule_repo

    monkeypatch.setattr(nat_rule_repo, "list_rules", lambda _session: [])
    monkeypatch.setattr(
        svc.gateway_service,
        "_exec",
        lambda _client, _command: (0, "SKYLAB_INSTALL_STARTED", ""),
    )
    monkeypatch.setattr(svc, "_read_status", lambda *_args: sentinel)

    assert svc.start_install(object(), svc.GatewayInstallOptions()) is sentinel
    assert channel.timeouts == [svc._SFTP_UPLOAD_TIMEOUT_SECONDS]


def test_start_install_passes_out_of_range_nat_ports_as_env(monkeypatch) -> None:
    class _Sftp:
        def get_channel(self):
            return self

        def settimeout(self, _seconds: float) -> None:
            return None

        def putfo(self, _data, _name: str) -> None:
            return None

        def chmod(self, _name: str, _mode: int) -> None:
            return None

        def close(self) -> None:
            return None

    class _Client:
        def open_sftp(self) -> _Sftp:
            return _Sftp()

        def close(self) -> None:
            return None

    from types import SimpleNamespace

    from app.repositories import nat_rule as nat_rule_repo

    commands: list[str] = []

    def fake_exec(_client, command: str, **_kwargs):
        commands.append(command)
        return 0, "SKYLAB_INSTALL_STARTED", ""

    monkeypatch.setattr(svc, "_connect", lambda _session: _Client())
    monkeypatch.setattr(svc, "load_install_script", lambda: b"#!/bin/sh\n")
    monkeypatch.setattr(
        svc.ip_management_service, "get_subnet_config", lambda _session: None
    )
    monkeypatch.setattr(
        nat_rule_repo,
        "list_rules",
        lambda _session: [
            SimpleNamespace(external_port=30000, protocol="tcp"),
            SimpleNamespace(external_port=30001, protocol="udp"),
            SimpleNamespace(external_port=40010, protocol="tcp"),
            SimpleNamespace(external_port=30002, protocol="sctp"),
        ],
    )
    monkeypatch.setattr(svc.gateway_service, "_exec", fake_exec)
    monkeypatch.setattr(svc, "_read_status", lambda *_args: object())

    svc.start_install(
        object(),
        GatewayInstallOptions(forward_port_start=40000, forward_port_end=49999),
    )

    assert commands
    assert "--setenv=FORWARD_PORT_EXTRAS=30000/tcp,30001/udp" in commands[0]


_STATUS_OK = """CLIENT=192.168.100.20
ROOT=1
RUNNING=0
LINK=eth0
ADDR=eth0 192.168.100.5/24
DEFAULT_IFACE=eth0
---SKYLAB-LOG---
done
"""


class _FakeSftp:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.closed = False
        self.uploaded: list[str] = []
        self.timeouts: list[float] = []

    def get_channel(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(settimeout=self.timeouts.append)

    def putfo(self, _fileobj: Any, name: str) -> None:
        if self.fail:
            raise OSError("disk full")
        self.uploaded.append(name)

    def chmod(self, _name: str, _mode: int) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self, sftp: _FakeSftp | None = None) -> None:
        self.sftp = sftp or _FakeSftp()
        self.closed = False

    def open_sftp(self) -> _FakeSftp:
        return self.sftp

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------- pure helpers


def test_load_install_script_requires_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(svc, "install_script_path", lambda: tmp_path / "missing.sh")
    with pytest.raises(BadRequestError):
        svc.load_install_script()


def test_parse_datetime_rejects_garbage() -> None:
    assert svc._parse_datetime("not-a-date") is None


def test_parse_status_skips_noise_and_adds_address_only_interfaces() -> None:
    parsed = svc.parse_status_output(
        "garbage line without separator\nADDR=ens19 10.10.0.2/16\n---SKYLAB-LOG---\n"
    )
    assert [iface.name for iface in parsed["interfaces"]] == ["ens19"]


def test_suggest_options_ignores_unparsable_addresses() -> None:
    options = svc.suggest_install_options(
        interfaces=[GatewayInstallInterface(name="eth0", addresses=["bogus"])],
        default_interface="eth0",
        client_ip=None,
        gateway_vm_ip=None,
        forward_port_range=None,
    )
    assert options.ingress_interface == "eth0"
    assert options.vm_interface == "eth1"


# ---------------------------------------------------------------- connect


def _patch_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gateway_service,
        "_get_config",
        lambda session: SimpleNamespace(
            host="gw.example", ssh_port=22, ssh_user="root"
        ),
    )
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda config: "PEM")


def test_connect_wraps_ssh_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_config(monkeypatch)

    def refuse(*_args: Any) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(gateway_service, "make_client", refuse)

    with pytest.raises(UpstreamServiceError):
        svc._connect(object())


# ---------------------------------------------------------------- status


def test_get_install_status_uses_subnet_config(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    monkeypatch.setattr(svc, "_connect", lambda session: client)
    monkeypatch.setattr(
        gateway_service, "_exec", lambda client, cmd: (0, _STATUS_OK, "")
    )
    subnet = SimpleNamespace(
        cidr="10.10.0.0/16",
        gateway_vm_ip="10.10.0.2",
        forward_port_start=31000,
        forward_port_end=32000,
    )
    monkeypatch.setattr(
        ip_management_service, "get_subnet_config", lambda session: subnet
    )

    status = svc.get_install_status(object())

    assert client.closed is True
    assert status.state == "idle"
    assert status.root_access is True
    assert status.wireguard_vm_subnet == "10.10.0.0/16"
    assert status.defaults.forward_port_start == 31000
    assert status.defaults.monitoring_allow_from == ["192.168.100.20"]
    assert status.log == "done\n"


# ---------------------------------------------------------------- start


@pytest.fixture
def start_env(monkeypatch: pytest.MonkeyPatch):
    client = _FakeClient()
    monkeypatch.setattr(svc, "load_install_script", lambda: b"#!/bin/bash\n")
    monkeypatch.setattr(
        ip_management_service, "get_subnet_config", lambda session: None
    )
    monkeypatch.setattr(svc, "_connect", lambda session: client)
    from app.repositories import nat_rule as nat_rule_repo

    monkeypatch.setattr(nat_rule_repo, "list_rules", lambda _session: [])
    commands: list[str] = []
    state: dict[str, Any] = {"start": (0, "ROOT=1\nSKYLAB_INSTALL_STARTED\n", "")}

    def fake_exec(_client: Any, command: str) -> tuple[int, str, str]:
        commands.append(command)
        if command.startswith("rm -f"):
            return 0, "", ""
        if "SKYLAB_INSTALL_STARTED" in command and len(commands) == 1:
            result = state["start"]
            if isinstance(result, Exception):
                raise result
            return result
        return 0, _STATUS_OK, ""

    monkeypatch.setattr(gateway_service, "_exec", fake_exec)
    return SimpleNamespace(client=client, commands=commands, state=state)


def test_start_install_returns_status_after_launch(start_env) -> None:
    status = svc.start_install(object(), GatewayInstallOptions())

    assert status.state == "idle"
    assert start_env.client.sftp.uploaded == [svc.UPLOAD_NAME]
    assert start_env.client.sftp.closed is True
    assert start_env.client.closed is True
    assert len(start_env.commands) == 2


@pytest.mark.parametrize(
    ("result", "error"),
    [
        ((0, "ROOT=0\n", ""), BadRequestError),
        ((0, "ROOT=1\nSKYLAB_INSTALL_BUSY\n", ""), ConflictError),
        ((0, "ROOT=1\nSKYLAB_INSTALL_NO_SYSTEMD\n", ""), BadRequestError),
        ((1, "ROOT=1\n", "boom"), UpstreamServiceError),
        ((0, "", ""), UpstreamServiceError),
        (RuntimeError("channel closed"), UpstreamServiceError),
    ],
)
def test_start_install_maps_remote_outcomes(start_env, result, error) -> None:
    start_env.state["start"] = result

    with pytest.raises(error):
        svc.start_install(object(), GatewayInstallOptions())

    assert start_env.client.closed is True


@pytest.mark.parametrize("status_failure", ["exception", "nonzero"])
def test_start_install_returns_running_when_status_read_fails_after_start(
    start_env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status_failure,
) -> None:
    """啟動已確認後讀狀態失敗（SSH 斷線或狀態指令非 0）不應回報啟動失敗。

    舊行為會把例外包成 502，呼叫端因此不寫稽核、前端也不進入輪詢。
    修正後要回傳 state=running 的最小狀態，呼叫端才會正常寫稽核。
    """
    options = GatewayInstallOptions(
        ingress_interface="ens18",
        vm_interface="ens19",
        snat_address="10.10.0.2",
        forward_port_start=31000,
        forward_port_end=32000,
        monitoring_allow_from=["192.168.100.20"],
    )
    calls = {"count": 0}

    def fake_exec(_client: Any, _command: str) -> tuple[int, str, str]:
        calls["count"] += 1
        if calls["count"] == 1:
            return 0, "ROOT=1\nSKYLAB_INSTALL_STARTED\n", ""
        if status_failure == "exception":
            raise RuntimeError("channel closed")
        return 1, "", "ssh down"

    monkeypatch.setattr(gateway_service, "_exec", fake_exec)

    with caplog.at_level(
        logging.ERROR, logger="app.services.network.gateway_install_service"
    ):
        status = svc.start_install(object(), options)

    assert status.state == "running"
    assert status.root_access is True
    assert status.started_at is not None
    assert status.finished_at is None
    assert status.exit_code is None
    assert status.defaults == options
    assert status.wireguard_vm_subnet == svc.settings.WIREGUARD_VM_SUBNET
    assert status.interfaces == []
    assert status.components == {}
    assert status.log == ""
    assert start_env.client.closed is True
    assert any(
        record.levelno == logging.ERROR
        and "initial status read failed" in record.getMessage()
        for record in caplog.records
    )
