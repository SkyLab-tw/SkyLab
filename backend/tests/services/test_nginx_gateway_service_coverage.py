"""Coverage tests for app.services.network.nginx_gateway_service (SSH readers)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from app.services.network import nginx_gateway_service as nginx


@dataclass
class _NatRule:
    vmid: int
    external_port: int
    internal_port: int
    protocol: str
    vm_ip: str


def test_parse_certificate_inspection_skips_lines_without_values() -> None:
    result = nginx.parse_certificate_inspection(
        "openssl noise\ncert_readable=1\ncert_valid=1\nkey_valid=1\nkey_match=1\n"
        "cert_end=Jan  1 00:00:00 2030 GMT\nsan=Example.EDU\n"
    )
    assert result.cert_readable is True
    assert result.key_matches is True
    assert result.dns_names == ("example.edu",)
    assert result.expires_at is not None and result.expires_at.year == 2030


def test_parse_certificate_listing_skips_blank_lines() -> None:
    items = nginx.parse_certificate_listing(
        "\n/etc/ssl/a.pem\tJan  1 00:00:00 2030 GMT\n   \n"
    )
    assert [item["name"] for item in items] == ["/etc/ssl/a.pem"]


def test_list_certificates_runs_listing_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[str] = []

    def fake_exec(client: Any, command: str, *, timeout: int | None = None):
        commands.append(command)
        return 0, "/etc/ssl/b.pem\tFeb  2 00:00:00 2031 GMT\n", ""

    monkeypatch.setattr(nginx, "_exec", fake_exec)

    items = nginx.list_certificates(object())

    assert items[0]["name"] == "/etc/ssl/b.pem"
    assert commands == [nginx._privileged_command(nginx._CERT_LISTING_COMMAND)]


def test_collect_runtime_reads_everything_over_one_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_conf = nginx.build_stream_config(
        [
            _NatRule(
                vmid=101,
                external_port=30022,
                internal_port=22,
                protocol="tcp",
                vm_ip="10.0.0.5",
            )
        ]
    )

    def fake_exec(client: Any, command: str, *, timeout: int | None = None):
        # 每條指令都經 _privileged_command 包裝，外面多了 id/sudo 判斷，
        # 所以用內層指令的特徵字串比對，而不是檢查開頭。
        if "nginx -v" in command:
            return 0, "", "nginx version: nginx/1.26.3\n"
        if "systemctl is-active" in command:
            return 0, "active\n", ""
        if "nginx -t" in command:
            return 0, "", ""
        if nginx.NGINX_STREAM_CONF_PATH in command:
            return 0, stream_conf, ""
        if "openssl x509" in command:
            return 0, "/etc/ssl/c.pem\tMar  3 00:00:00 2032 GMT\n", ""
        if "cat " in command:
            return 0, "", ""
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(nginx, "_exec", fake_exec)

    runtime = nginx.collect_runtime(object())

    assert runtime["version"] == "1.26.3"
    assert runtime["active"] is True
    assert runtime["config_valid"] is True
    assert runtime["http_servers"] == []
    assert runtime["stream_servers"][0]["vmid"] == 101
    assert runtime["stream_servers"][0]["upstream"] == "10.0.0.5:22"
    assert runtime["certificates"][0]["name"] == "/etc/ssl/c.pem"
