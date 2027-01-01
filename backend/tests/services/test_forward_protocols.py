"""對外 port 轉發只接受 tcp／udp、網域只接受 tcp。

以前任何協定名稱都收，``sctp`` 之類的會躲過 Gateway 自用 port 的檢查（那份清單只有
tcp／udp），寫進 stream.conf 卻是 TCP 的 listen。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

import app.infrastructure.ssh as ssh_pkg
import app.repositories.gateway_config as gw_repo
import app.repositories.nat_rule as nat_repo
from app.exceptions import BadRequestError, ProxmoxError
from app.schemas.firewall import (
    ConnectionCreate,
    ConnectionDelete,
    PortSpec,
    PublishedServiceCreate,
    TopologyEdge,
)
from app.services.network import firewall_service as fw
from app.services.network import nat_service
from app.services.network import nginx_gateway_service as nginx

OTHER_PROTOCOLS = ["sctp", "icmp", "udplite", "6", "132", "ipv6-icmp", "tcp-", "any"]


def _nat_rule(**fields: Any) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "id": 1,
            "vmid": 150,
            "vm_ip": "10.0.0.5",
            "external_port": 30022,
            "internal_port": 22,
            "protocol": "tcp",
            **fields,
        }
    )


# ─── schema ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("protocol", OTHER_PROTOCOLS)
def test_schemas_refuse_forwarding_other_protocols(protocol: str) -> None:
    with pytest.raises(ValidationError):
        PublishedServiceCreate(
            port=80, protocol=protocol, mode="port_forward", external_port=9180
        )
    with pytest.raises(ValidationError):
        ConnectionCreate(
            source_vmid=None,
            target_vmid=150,
            ports=[PortSpec(port=80, protocol=protocol, external_port=9180)],
        )


@pytest.mark.parametrize("protocol", ["udp", "sctp"])
def test_schemas_refuse_domains_on_anything_but_tcp(protocol: str) -> None:
    with pytest.raises(ValidationError):
        PublishedServiceCreate(
            port=80, protocol=protocol, mode="domain", domain="a.example.com"
        )
    with pytest.raises(ValidationError):
        ConnectionCreate(
            source_vmid=None,
            target_vmid=150,
            ports=[PortSpec(port=80, protocol=protocol, domain="a.example.com")],
        )


def test_connection_create_refuses_domain_and_external_port_together() -> None:
    """domain 走反向代理、external_port 走 port 轉發，不能同時指定。"""
    with pytest.raises(ValidationError):
        ConnectionCreate(
            source_vmid=None,
            target_vmid=150,
            ports=[
                PortSpec(
                    port=80,
                    protocol="tcp",
                    domain="a.example.com",
                    external_port=9180,
                )
            ],
        )


def test_schemas_still_accept_valid_combinations() -> None:
    for protocol in ("tcp", "UDP"):
        create = PublishedServiceCreate(
            port=80, protocol=protocol, mode="port_forward", external_port=30080
        )
        ConnectionCreate(
            source_vmid=None, target_vmid=150, ports=[create.to_port_spec()]
        )
    # 不經 Gateway 的規則不限協定
    PublishedServiceCreate(port=80, protocol="sctp", mode="firewall_only")
    ConnectionCreate(
        source_vmid=1,
        target_vmid=2,
        ports=[PortSpec(port=0, protocol="icmp"), PortSpec(port=80, protocol="sctp")],
    )


def test_existing_bad_records_can_still_be_shown_and_deleted() -> None:
    """以前留下的 sctp 轉發要看得到、刪得掉，不能因為驗證而卡住。"""
    spec = PortSpec(port=80, protocol="sctp", external_port=9180)
    assert TopologyEdge(target_vmid=150, ports=[spec]).ports[0].external_port == 9180
    assert ConnectionDelete(source_vmid=None, target_vmid=150, ports=[spec]).ports


# ─── service ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("protocol", [*OTHER_PROTOCOLS, "TCP", ""])
def test_nat_service_refuses_other_protocols(
    monkeypatch: pytest.MonkeyPatch, protocol: str
) -> None:
    """每一個入口都擋，包含沒有經過 schema 的呼叫端。"""
    written: list[Any] = []
    monkeypatch.setattr(nat_repo, "is_external_port_taken", lambda *_a: False)
    monkeypatch.setattr(nat_repo, "create_rule", lambda _s, rule: written.append(rule))
    monkeypatch.setattr(
        nat_service, "_sync_nginx_stream", lambda *_a: written.append(1)
    )

    with pytest.raises(BadRequestError):
        nat_service.check_port_available(9180, protocol, object())
    with pytest.raises(BadRequestError):
        nat_service.apply_nat_rule(object(), 150, "10.0.0.5", 9180, 80, protocol)
    with pytest.raises(BadRequestError):
        nat_service.allocate_external_port(object(), protocol)
    with pytest.raises(BadRequestError):
        nat_service.count_free_external_ports(object(), protocol)
    assert written == []


@pytest.mark.parametrize(
    "spec",
    [
        PortSpec(port=80, protocol="sctp", external_port=9180),
        PortSpec(port=80, protocol="udp", domain="a.example.com"),
        PortSpec(port=80, protocol="sctp", domain="a.example.com"),
    ],
)
def test_create_connection_refuses_before_touching_pve(
    monkeypatch: pytest.MonkeyPatch, spec: PortSpec
) -> None:
    def untouched(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("不該碰到 PVE")

    monkeypatch.setattr(fw, "proxmox_service", SimpleNamespace(find_resource=untouched))
    monkeypatch.setattr(fw, "create_rule", untouched)
    with pytest.raises(BadRequestError):
        fw.create_connection(None, 150, [PortSpec(port=22), spec], session=object())


# ─── stream.conf ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("protocol", OTHER_PROTOCOLS)
def test_stream_config_refuses_other_protocols(protocol: str) -> None:
    with pytest.raises(ProxmoxError, match=protocol):
        nginx.build_stream_config(
            [_nat_rule(), _nat_rule(protocol=protocol, external_port=9180)]
        )


def test_sync_leaves_out_old_unsupported_rules_and_logs_an_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """DB 裡留著舊的 sctp 規則：不寫進 Gateway，也不擋住其他人的轉發。"""
    config = SimpleNamespace(
        host="10.0.0.2", ssh_port=22, ssh_user="root", encrypted_private_key="enc"
    )
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: config)
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "PEM")
    monkeypatch.setattr(nginx, "lock_config_writes", lambda _s: None)
    monkeypatch.setattr(
        ssh_pkg, "create_key_client", lambda *_a: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(
        nat_repo,
        "list_rules",
        lambda _s: [_nat_rule(), _nat_rule(protocol="sctp", external_port=9180)],
    )
    written: list[str] = []
    monkeypatch.setattr(
        nginx, "write_validated_config", lambda _c, _p, content: written.append(content)
    )

    with caplog.at_level(logging.ERROR, logger=nat_service.logger.name):
        nat_service.sync_to_gateway(object())

    assert "listen 30022 so_keepalive=on;" in written[0]
    assert "9180" not in written[0]
    assert any("9180" in r.getMessage() for r in caplog.records)
