"""Publishing must stay independent of VM outbound firewall isolation."""

from types import SimpleNamespace
from typing import Any

import pytest

import app.repositories.resource as resource_repo
from app.exceptions import BadRequestError
from app.services.network import ip_management_service, publish_target_policy
from app.services.network.publish_target_policy import assert_publishable_vm_ip
from tests.utils.sqlite import sqlite_engine


@pytest.fixture
def publish_config(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    config = SimpleNamespace(
        cidr="10.10.0.0/16",
        gateway="10.10.0.1",
        gateway_vm_ip="10.10.0.2",
        blocked_subnet_list=["10.10.0.0/16"],
    )
    monkeypatch.setattr(ip_management_service, "get_subnet_config", lambda _: config)
    return config


def _session() -> SimpleNamespace:
    connections = [
        SimpleNamespace(host="10.10.0.3", gateway_ip="10.10.0.4"),
        SimpleNamespace(host="10.10.0.5", gateway_ip="10.10.0.6"),
    ]
    return SimpleNamespace(exec=lambda _: SimpleNamespace(all=lambda: connections))


@pytest.mark.parametrize("outbound_block", ["10.10.0.0/16", "10.0.0.0/8", "10.10.0.11"])
def test_vm_can_be_published_with_outbound_isolation(
    publish_config: SimpleNamespace, outbound_block: str,
) -> None:
    publish_config.blocked_subnet_list = [outbound_block]

    assert_publishable_vm_ip(_session(), "10.10.0.11")

    # Publishing does not remove or rewrite the outbound firewall configuration.
    assert ip_management_service.get_extra_blocked_subnets(publish_config) == [outbound_block]


@pytest.mark.parametrize("ip", [f"10.10.0.{i}" for i in range(1, 7)])
def test_infrastructure_in_vm_subnet_cannot_be_published(
    publish_config: SimpleNamespace, ip: str,
) -> None:
    with pytest.raises(BadRequestError):
        assert_publishable_vm_ip(_session(), ip)


@pytest.mark.parametrize("ip", ["192.168.100.125", "10.11.0.11"])
def test_targets_outside_vm_subnet_cannot_be_published(
    publish_config: SimpleNamespace, ip: str,
) -> None:
    with pytest.raises(BadRequestError):
        assert_publishable_vm_ip(_session(), ip)


# ── 沒有配發紀錄的機器：不可把規則指到配給別台或被預留的 IP ─────────────────


@pytest.fixture
def no_own_allocation(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> dict[str, SimpleNamespace]:
    from app.repositories import resource as resource_repo

    holders: dict[str, SimpleNamespace] = {}
    monkeypatch.setattr(
        resource_repo, "get_allocated_ip_address", lambda *, session, vmid: None
    )
    monkeypatch.setattr(
        ip_management_service,
        "get_allocation_by_ip",
        lambda session, ip: holders.get(ip),
    )
    return holders


def test_unallocated_vm_cannot_target_ip_allocated_to_another_vmid(
    no_own_allocation: dict[str, SimpleNamespace],
) -> None:
    no_own_allocation["10.10.1.102"] = SimpleNamespace(vmid=102, purpose="vm")

    with pytest.raises(BadRequestError) as excinfo:
        assert_publishable_vm_ip(_session(), "10.10.1.102", vmid=999)

    assert "102" in str(excinfo.value)


@pytest.mark.parametrize("purpose", ["class_reserved", "quick_practice_reserved"])
def test_unallocated_vm_cannot_target_reserved_ip(
    no_own_allocation: dict[str, SimpleNamespace], purpose: str
) -> None:
    no_own_allocation["10.10.1.50"] = SimpleNamespace(vmid=None, purpose=purpose)

    with pytest.raises(BadRequestError):
        assert_publishable_vm_ip(_session(), "10.10.1.50", vmid=999)


def test_unallocated_vm_can_target_free_ip_in_subnet(
    no_own_allocation: dict[str, SimpleNamespace],
) -> None:
    no_own_allocation["10.10.1.102"] = SimpleNamespace(vmid=102, purpose="vm")

    assert_publishable_vm_ip(_session(), "10.10.9.9", vmid=999)


def test_allocated_vm_still_checked_against_its_own_allocation(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    """有配發紀錄的機器維持原本的規則：只能是配給它的那個 IP。"""
    from app.repositories import resource as resource_repo

    monkeypatch.setattr(
        resource_repo,
        "get_allocated_ip_address",
        lambda *, session, vmid: "10.10.1.101",
    )

    def _must_not_be_called(session, ip):
        raise AssertionError("allocated VMs are checked against their own IP only")

    monkeypatch.setattr(ip_management_service, "get_allocation_by_ip", _must_not_be_called)

    assert_publishable_vm_ip(_session(), "10.10.1.101", vmid=101)
    with pytest.raises(BadRequestError):
        assert_publishable_vm_ip(_session(), "10.10.1.102", vmid=101)


def _pve_session(monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace) -> Any:
    """真的用 SQLite 寫入 PVE 連線與節點，讓查詢路徑走 SQLModel 而非假 session。"""
    from sqlmodel import Session

    from app.models import ProxmoxConnection, ProxmoxNode

    engine = sqlite_engine()
    session = Session(engine)
    session.add(
        ProxmoxConnection(
            name="cluster",
            host="10.10.0.3",
            user="root@pam",
            encrypted_password="x",
        )
    )
    session.add(ProxmoxNode(name="pve1", host="10.10.0.3", connection_id=1))
    session.add(ProxmoxNode(name="pve2", host="10.10.0.7", connection_id=1))
    session.commit()
    return session


def test_cluster_node_not_in_connection_entry_cannot_be_published(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    session = _pve_session(monkeypatch, publish_config)
    try:
        # 第二台節點的位址不在連線入口清單裡，也要擋
        with pytest.raises(BadRequestError):
            assert_publishable_vm_ip(session, "10.10.0.7")
        assert_publishable_vm_ip(session, "10.10.0.11")
    finally:
        session.close()


def test_hostname_node_is_resolved_before_blocking(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    session = _pve_session(monkeypatch, publish_config)
    try:
        # 節點以 hostname 記錄時，先解析成 IP 再比對
        from sqlmodel import select

        from app.models import ProxmoxNode

        node = session.exec(select(ProxmoxNode).where(ProxmoxNode.name == "pve2")).first()
        assert node is not None
        node.host = "pve2.lab.local"
        session.add(node)
        session.commit()
        monkeypatch.setattr(
            publish_target_policy, "_resolve_hostname", lambda host: "10.10.0.7"
        )
        with pytest.raises(BadRequestError):
            assert_publishable_vm_ip(session, "10.10.0.7")
    finally:
        session.close()


def test_unresolvable_infrastructure_hostname_fails_closed(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    session = _pve_session(monkeypatch, publish_config)
    try:
        def _unresolvable(host: str) -> str:
            raise OSError("name or service not known")

        monkeypatch.setattr(publish_target_policy, "_resolve_hostname", _unresolvable)
        # 節點改成 hostname 後解析失敗，連合法的 VM 位址也要擋下，不能放行
        from sqlmodel import select

        from app.models import ProxmoxNode

        node = session.exec(select(ProxmoxNode)).first()
        assert node is not None
        node.host = "pve2.lab.local"
        session.add(node)
        session.commit()
        with pytest.raises(BadRequestError):
            assert_publishable_vm_ip(session, "10.10.0.11")
    finally:
        session.close()


def _unresolvable_node_session(monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace) -> Any:
    """把第二台節點的 host 改成後端容器解析不到的主機名稱。"""
    from sqlmodel import select

    from app.models import ProxmoxNode

    session = _pve_session(monkeypatch, publish_config)
    node = session.exec(select(ProxmoxNode).where(ProxmoxNode.name == "pve2")).first()
    assert node is not None
    node.host = "pve2.lab.local"
    session.add(node)
    session.commit()

    def _unresolvable(host: str) -> str:
        raise OSError("name or service not known")

    monkeypatch.setattr(publish_target_policy, "_resolve_hostname", _unresolvable)
    return session


def test_unresolvable_node_hostname_does_not_block_own_allocated_ip(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    """目標等於這台 VMID 的配發 IP 時，節點 host 解析不到只記 ERROR、不擋。"""
    from app.repositories import resource as resource_repo

    session = _unresolvable_node_session(monkeypatch, publish_config)
    try:
        monkeypatch.setattr(
            resource_repo,
            "get_allocated_ip_address",
            lambda *, session, vmid: "10.10.0.11",
        )
        assert_publishable_vm_ip(session, "10.10.0.11", vmid=101)
    finally:
        session.close()


def test_unresolvable_node_hostname_blocks_vm_without_allocation(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    """沒有配發紀錄的機器，節點 host 解析不到時維持拒絕發布。"""
    from app.repositories import resource as resource_repo

    session = _unresolvable_node_session(monkeypatch, publish_config)
    try:
        monkeypatch.setattr(
            resource_repo, "get_allocated_ip_address", lambda *, session, vmid: None
        )
        monkeypatch.setattr(
            ip_management_service, "get_allocation_by_ip", lambda session, ip: None
        )
        with pytest.raises(BadRequestError):
            assert_publishable_vm_ip(session, "10.10.0.11", vmid=999)
    finally:
        session.close()


def test_subnet_config_lookup_failure_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_session: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(ip_management_service, "get_subnet_config", broken)
    with pytest.raises(RuntimeError, match="db down"):
        assert_publishable_vm_ip(_session(), "10.10.0.11")


def test_pve_connection_lookup_failure_propagates(
    monkeypatch: pytest.MonkeyPatch, publish_config: SimpleNamespace
) -> None:
    def _broken_exec(_stmt: object) -> Any:
        raise RuntimeError("db down")

    session = SimpleNamespace(exec=_broken_exec)
    with pytest.raises(RuntimeError, match="db down"):
        assert_publishable_vm_ip(session, "10.10.0.11")


def test_get_allocation_by_ip_reads_the_allocation_row() -> None:
    from sqlmodel import Session

    from app.models import IpAllocation

    engine = sqlite_engine()
    try:
        with Session(engine) as session:
            session.add(IpAllocation(ip_address="10.10.1.102", purpose="vm", vmid=102))
            session.commit()

            row = ip_management_service.get_allocation_by_ip(session, "10.10.1.102")
            assert row is not None and row.vmid == 102
            assert ip_management_service.get_allocation_by_ip(session, "10.10.1.103") is None
    finally:
        engine.dispose()


def test_parse_helpers_skip_empty_and_invalid_values() -> None:
    assert publish_target_policy._parse_ipv4(None) is None
    assert publish_target_policy._parse_ipv4("") is None
    networks = publish_target_policy._parse_networks(
        ["", "not-a-network", "10.0.0.0/24", "fd00::/64"]
    )
    assert [str(n) for n in networks] == ["10.0.0.0/24"]


def test_allocation_lookup_failure_propagates_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(resource_repo, "get_allocated_ip_address", broken)

    # 配發紀錄查詢失敗就擋下，不能退回只檢查「不可是別人的位址」
    with pytest.raises(RuntimeError, match="db down"):
        publish_target_policy.assert_publishable_vm_ip(object(), "10.0.0.5", vmid=101)


def test_invalid_target_skips_holder_check_and_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        resource_repo, "get_allocated_ip_address", lambda **_kwargs: None
    )
    monkeypatch.setattr(ip_management_service, "get_subnet_config", lambda _s: None)
    lookups: list[str] = []
    monkeypatch.setattr(
        ip_management_service,
        "get_allocation_by_ip",
        lambda session, ip: lookups.append(ip),
    )
    # PVE 連線／節點查詢回空清單，讓檢查走到格式驗證
    session = SimpleNamespace(exec=lambda _stmt: SimpleNamespace(all=lambda: []))

    with pytest.raises(BadRequestError):
        publish_target_policy.assert_publishable_vm_ip(session, "garbage", vmid=101)
    assert lookups == []


def test_holder_matching_the_same_vmid_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ip_management_service,
        "get_allocation_by_ip",
        lambda session, ip: SimpleNamespace(vmid=101),
    )

    publish_target_policy._assert_not_held_by_others(object(), "10.0.0.5", vmid=101)
