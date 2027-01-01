"""資源／網路路由整理（去重／搬移）後的行為回歸測試。

直接呼叫路由函式並 monkeypatch service／PVE，確認整理前後的回應與錯誤碼不變。
"""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
from fastapi import HTTPException

from app.api.routes import firewall as firewall_route
from app.api.routes import gateway as gateway_route
from app.api.routes import jobs as jobs_route
from app.api.routes import proxmox_config as proxmox_config_route
from app.exceptions import BadRequestError, NotFoundError
from app.schemas.firewall import FirewallRuleCreate, FirewallRuleUpdate
from app.schemas.jobs import JobKind, JobStatus
from app.services.proxmox import connection_sync_service, tls_helpers
from app.services.user import audit_service


@pytest.fixture(autouse=True)
def _silence_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_service, "log_action", lambda **_kw: None)


def _self_signed_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "b2-test-ca")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(Encoding.PEM).decode()


# ─── 防火牆規則：受管規則判斷與位置查找 ───────────────────────────────────────


_RESOURCE_INFO = {"node": "pve1", "type": "qemu"}


@pytest.fixture()
def firewall_rules(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "rules": [
            {"pos": 0, "type": "in", "action": "ACCEPT", "comment": "SkyLab:1->2:22/tcp"},
            {"pos": 1, "type": "in", "action": "ACCEPT", "comment": "my rule"},
            {"pos": 2, "type": "in", "action": "DROP"},
        ],
        "created": [],
        "updated": [],
        "deleted": [],
    }
    monkeypatch.setattr(
        firewall_route, "check_firewall_access", lambda **_kw: None
    )
    monkeypatch.setattr(
        firewall_route.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *_a: list(state["rules"]),
    )
    monkeypatch.setattr(
        firewall_route.firewall_service,
        "create_rule",
        lambda _n, _v, _t, rule: state["created"].append(rule),
    )
    monkeypatch.setattr(
        firewall_route.firewall_service,
        "update_rule",
        lambda _n, _v, _t, pos, rule: state["updated"].append((pos, rule)),
    )

    def _delete_picked(_n: Any, _v: Any, _t: Any, pick: Any) -> int:
        target = pick(list(state["rules"]))
        if target is None:
            return 0
        state["deleted"].append(target["pos"])
        return 1

    monkeypatch.setattr(
        firewall_route.firewall_service, "delete_picked_rules", _delete_picked
    )
    return state


def _user() -> Any:
    return SimpleNamespace(id=uuid.uuid4())


def test_update_and_delete_reject_managed_rule(firewall_rules: dict[str, Any]) -> None:
    pos = 0
    with pytest.raises(HTTPException) as update_exc:
        firewall_route.update_rule(
            100, pos, FirewallRuleUpdate(action="DROP"), None, _user(), _RESOURCE_INFO
        )
    with pytest.raises(HTTPException) as delete_exc:
        firewall_route.delete_rule(100, pos, None, _user(), _RESOURCE_INFO)
    assert update_exc.value.status_code == 400
    assert delete_exc.value.status_code == 400
    assert update_exc.value.detail != delete_exc.value.detail
    assert firewall_rules["updated"] == []
    assert firewall_rules["deleted"] == []


@pytest.mark.parametrize(
    "comment",
    ["SkyLab:1->2:22/tcp", "SkyLab:anything", "  SkyLab:gateway:default", "\tSkyLab:"],
)
def test_create_and_update_reject_reserved_comment_prefix(
    firewall_rules: dict[str, Any], comment: str
) -> None:
    # 使用者自己寫出 SkyLab: 開頭的備註，那條規則之後改不了也刪不掉
    with pytest.raises(BadRequestError):
        firewall_route.create_rule(
            100,
            FirewallRuleCreate(type="in", action="ACCEPT", comment=comment),
            None,
            _user(),
            _RESOURCE_INFO,
        )
    with pytest.raises(BadRequestError):
        firewall_route.update_rule(
            100, 1, FirewallRuleUpdate(comment=comment), None, _user(), _RESOURCE_INFO
        )
    assert firewall_rules["created"] == []
    assert firewall_rules["updated"] == []


def test_update_and_delete_missing_position_is_not_found(
    firewall_rules: dict[str, Any],
) -> None:
    with pytest.raises(NotFoundError):
        firewall_route.update_rule(
            100, 9, FirewallRuleUpdate(action="DROP"), None, _user(), _RESOURCE_INFO
        )
    with pytest.raises(NotFoundError):
        firewall_route.delete_rule(100, 9, None, _user(), _RESOURCE_INFO)


# ─── Jobs：CSV → 枚舉 ────────────────────────────────────────────────────────


def test_parse_enum_csv_keeps_none_vs_empty_semantics() -> None:
    assert jobs_route._parse_enum_csv(None, JobKind) is None
    assert jobs_route._parse_enum_csv(" , ", JobKind) is None
    assert jobs_route._parse_enum_csv("bogus", JobKind) == []
    assert jobs_route._parse_enum_csv("template, bogus,batch_provision", JobKind) == [
        JobKind.template,
        JobKind.batch_provision,
    ]
    assert jobs_route._parse_enum_csv("failed", JobStatus) == [JobStatus.failed]


def test_kinds_description_lists_every_job_kind() -> None:
    description = jobs_route._enum_values(JobKind)
    for kind in JobKind.__members__.values():
        assert kind.value in description


# ─── Gateway：公開設定組裝 ────────────────────────────────────────────────────


def test_gateway_to_public_requires_host_and_key() -> None:
    base = {"host": "10.0.0.1", "ssh_port": 22, "ssh_user": "root", "public_key": "ssh-ed25519 AAA"}
    configured = gateway_route._to_public(
        SimpleNamespace(**base, encrypted_private_key="enc")
    )
    missing_key = gateway_route._to_public(
        SimpleNamespace(**base, encrypted_private_key=None)
    )
    assert configured.is_configured is True
    assert missing_key.is_configured is False
    assert configured.host == "10.0.0.1"


# ─── PVE 設定：CA 憑證、指紋、預設值、節點探測、閾值 ─────────────────────────


def test_validate_ca_cert_pem() -> None:
    tls_helpers.validate_ca_cert_pem(None)
    tls_helpers.validate_ca_cert_pem("")
    tls_helpers.validate_ca_cert_pem(_self_signed_pem())
    with pytest.raises(BadRequestError):
        tls_helpers.validate_ca_cert_pem("not a certificate")


class _FakeClient:
    calls: list[tuple[str, dict[str, Any]]] = []

    def __init__(self, host: str, **kwargs: Any) -> None:
        type(self).calls.append((host, kwargs))
        self.nodes = SimpleNamespace(get=lambda: [{"node": "pve1"}, {"node": "pve2"}])


def test_probe_node_names_defaults_to_pve_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeClient.calls = []
    monkeypatch.setattr(connection_sync_service, "open_client", _FakeClient)
    common = {"user": "root@pam", "password": "pw", "verify_ssl": False, "timeout": 5}
    assert connection_sync_service.probe_node_names("h1", **common) == ["pve1", "pve2"]
    connection_sync_service.probe_node_names("h2", port=8007, **common)
    assert _FakeClient.calls[0][1]["port"] == 8006
    assert _FakeClient.calls[1][1]["port"] == 8007


def test_connection_test_endpoint_uses_connection_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeClient.calls = []
    verify_ports: list[int] = []

    def _fake_resolve_verify(
        _host: str, verify: bool, _ca: str | None, port: int = 8006
    ) -> bool:
        verify_ports.append(port)
        return verify

    monkeypatch.setattr(connection_sync_service, "open_client", _FakeClient)
    monkeypatch.setattr(proxmox_config_route, "resolve_verify", _fake_resolve_verify)
    conn = SimpleNamespace(
        host="pve.example", port=443, user="root@pam", verify_ssl=False,
        ca_cert=None, api_timeout=10,
    )
    monkeypatch.setattr(
        proxmox_config_route.proxmox_connection_repo, "get_connection", lambda *_a: conn
    )
    monkeypatch.setattr(
        proxmox_config_route.proxmox_connection_repo,
        "get_decrypted_password",
        lambda _c: "pw",
    )
    by_id = proxmox_config_route.test_connection_by_id(1, None, _user())
    assert by_id.success is True
    assert "pve1, pve2" in by_id.message
    assert verify_ports == [443]
    assert _FakeClient.calls[0][1]["port"] == 443


def test_to_preview_nodes_maps_nodes() -> None:
    raw = [
        {"name": "pve1", "host": "10.0.0.1", "is_primary": True},
        {"name": "pve2", "host": "10.0.0.2", "port": 8007},
    ]
    assert [
        (n.name, n.port, n.is_primary, n.is_online)
        for n in connection_sync_service.to_preview_nodes(raw)
    ] == [("pve1", 8006, True, True), ("pve2", 8007, False, True)]
    assert [
        n.port for n in connection_sync_service.to_preview_nodes(raw, default_port=443)
    ] == [443, 8007]


def test_to_preview_nodes_uses_online_field() -> None:
    raw = [
        {"name": "pve1", "host": "10.0.0.1", "online": 1},
        {"name": "pve2", "host": "10.0.0.2", "online": 0},
        {"name": "pve3", "host": "10.0.0.3"},
    ]
    assert [
        (n.name, n.is_online)
        for n in connection_sync_service.to_preview_nodes(raw)
    ] == [("pve1", True), ("pve2", False), ("pve3", True)]
