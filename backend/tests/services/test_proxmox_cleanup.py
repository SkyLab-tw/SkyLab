"""Proxmox service 整理後的行為回歸：共用 helper 取代重複實作後，結果必須與原本一致。"""

from __future__ import annotations

import datetime as dt
import ssl
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.core.i18n import t
from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import operations
from app.infrastructure.proxmox.os_detection import normalize_qemu_ostype
from app.services.proxmox import gpu_service
from app.services.proxmox import provisioning_service as svc


def _self_signed_ca_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "b12 test CA")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


# ---------------------------------------------------------------------------
# PVE CA context 只有一份實作，ticket 請求也驗主機名
# ---------------------------------------------------------------------------


def test_ticket_verify_uses_ws_context_when_ca_is_configured() -> None:
    cfg = SimpleNamespace(ca_cert=_self_signed_ca_pem(), verify_ssl=False)

    verify = operations._ws_verify(cfg)  # type: ignore[arg-type]

    assert isinstance(verify, ssl.SSLContext)
    assert verify.check_hostname is True


# ---------------------------------------------------------------------------
# PVE 真正的 Vista ostype 是 wvista
# ---------------------------------------------------------------------------


def test_qemu_ostype_wvista_is_windows() -> None:
    assert normalize_qemu_ostype("wvista")["family"] == "windows"


# ---------------------------------------------------------------------------
# 逐連線彙總只有在全部連線都失敗時才報錯
# ---------------------------------------------------------------------------


class _Client:
    def __init__(self, nodes: list[dict] | None) -> None:
        self._nodes = nodes

    @property
    def nodes(self) -> Any:
        outer = self

        class _Nodes:
            @staticmethod
            def get() -> list[dict]:
                if outer._nodes is None:
                    raise RuntimeError("connection down")
                return outer._nodes

        return _Nodes()


def _patch_connections(monkeypatch, clients: dict[int, _Client]) -> None:
    monkeypatch.setattr(operations, "_connection_keys", lambda: list(clients))
    monkeypatch.setattr(operations, "get_proxmox_api", lambda key: clients[key])


def test_list_nodes_skips_failed_connection(monkeypatch) -> None:
    _patch_connections(
        monkeypatch, {1: _Client(None), 2: _Client([{"node": "pve2"}])}
    )

    assert operations.list_nodes() == [{"node": "pve2"}]


def test_list_nodes_raises_when_every_connection_fails(monkeypatch) -> None:
    _patch_connections(monkeypatch, {1: _Client(None), 2: _Client(None)})

    with pytest.raises(ProxmoxError) as exc:
        operations.list_nodes()

    # 對外訊息走 i18n 的通用句子，底層連線細節只進 log
    assert exc.value.message == t("proxmox.unavailable")
    assert exc.value.status_code == 502


# ---------------------------------------------------------------------------
# 建機失敗回滾先刪防火牆規則（由後往前），再刪半成品
# ---------------------------------------------------------------------------


def test_rollback_created_resource_still_cleans_up_when_rule_listing_fails(
    monkeypatch,
) -> None:
    cleaned: list[int] = []

    def _boom(*_args):
        raise RuntimeError("firewall api down")

    monkeypatch.setattr(svc.firewall_service, "get_vm_firewall_rules", _boom)
    monkeypatch.setattr(
        svc, "cleanup_failed_resource", lambda node, vmid, rtype: cleaned.append(vmid)
    )

    svc._rollback_created_resource("pve1", 102, "qemu")

    assert cleaned == [102]


# ---------------------------------------------------------------------------
# GPU mapping 的 map 解析與 bus 分組共用 helper
# ---------------------------------------------------------------------------


def test_bus_key_groups_by_domain_and_bus() -> None:
    assert gpu_service._bus_key("0000:15:01.3") == "0000:15"
    assert gpu_service._bus_key("weird") == "weird"
