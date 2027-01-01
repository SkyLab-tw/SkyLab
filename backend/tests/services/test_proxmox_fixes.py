"""回歸測試：Proxmox service／infrastructure 的 bug 與安全修正。"""

from __future__ import annotations

import logging
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from proxmoxer.core import ResourceException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    ProxmoxError,
)
from app.infrastructure.proxmox import operations, router, tls
from app.models import IpAllocation, ProxmoxConnection, ProxmoxNode
from app.services.proxmox import connection_sync_service, gpu_service
from app.services.proxmox import provisioning_service as svc

# ---------------------------------------------------------------------------
# 連線設定的 port 要一路傳到 CA pre-flight、cluster 查詢與節點列
# ---------------------------------------------------------------------------


def test_resolve_verify_preflights_the_configured_port(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def fake_verify(host: str, ca_cert_pem: str, port: int = 8006) -> None:
        seen["args"] = (host, port)

    monkeypatch.setattr(tls, "_verify_server_with_ca", fake_verify)
    monkeypatch.setattr(tls, "ca_bundle_path", lambda pem: "/tmp/ca.pem")

    assert tls.resolve_verify("pve.example", True, "PEM", port=443) == "/tmp/ca.pem"
    assert seen["args"] == ("pve.example", 443)


def test_try_connect_passes_connection_port_to_resolve_verify(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def fake_resolve(host, verify_ssl, ca_cert, port=8006):
        seen["port"] = port
        return True

    monkeypatch.setattr(router, "resolve_verify", fake_resolve)
    monkeypatch.setattr(router, "ProxmoxAPI", MagicMock())
    cfg = SimpleNamespace(
        verify_ssl=True, ca_cert="PEM", port=8443, user="root@pam",
        password="x", api_timeout=5,
    )

    router.try_connect("pve.example", cfg)  # type: ignore[arg-type]

    assert seen["port"] == 8443


def test_fetch_cluster_nodes_uses_configured_port(monkeypatch) -> None:
    api_cls = MagicMock()
    api_cls.return_value.cluster.status.get.return_value = [
        {"type": "cluster", "name": "c1"},
        {"type": "node", "name": "pve1", "ip": "10.0.0.1", "local": 1},
        {"type": "node", "name": "pve2", "ip": "10.0.0.2"},
    ]
    monkeypatch.setattr(router, "ProxmoxAPI", api_cls)

    nodes = router.fetch_cluster_nodes(
        host="pve.example", user="root@pam", password="x",
        verify_ssl=True, timeout=5, port=443,
    )

    assert api_cls.call_args.kwargs["port"] == 443
    assert nodes and all(n["port"] == 443 for n in nodes)


def test_fetch_cluster_nodes_single_node_fallback_keeps_port(monkeypatch) -> None:
    """``/cluster/status`` 失敗時改用 ``/nodes`` 取真節點，不回以 host 偽裝的節點。"""
    api_cls = MagicMock()
    api_cls.return_value.cluster.status.get.side_effect = RuntimeError("no cluster")
    api_cls.return_value.nodes.get.return_value = [
        {"node": "pve1", "status": "online"}
    ]
    monkeypatch.setattr(router, "ProxmoxAPI", api_cls)

    nodes = router.fetch_cluster_nodes(
        host="pve.example", user="root@pam", password="x",
        verify_ssl=True, timeout=5, port=9443,
    )

    assert nodes == [
        {
            "name": "pve1",
            "host": "pve.example",
            "port": 9443,
            "is_primary": True,
            "online": True,
        }
    ]


def test_sync_connection_inventory_stores_connection_port(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def fake_resolve(host, verify_ssl, ca_cert, port=8006):
        seen["verify_port"] = port
        return True

    def fake_fetch(**kwargs):
        seen["fetch_port"] = kwargs.get("port")
        return [
            {"name": "pve1", "host": "10.0.0.1", "port": kwargs.get("port"),
             "is_primary": True}
        ]

    def fake_upsert_nodes(session, node_dicts, connection_id):
        seen["node_dicts"] = node_dicts
        return []

    monkeypatch.setattr(connection_sync_service, "resolve_verify", fake_resolve)
    monkeypatch.setattr(connection_sync_service, "fetch_cluster_nodes", fake_fetch)
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo, "upsert_nodes", fake_upsert_nodes
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", lambda *a, **k: [],
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=443, user="root@pam", verify_ssl=True,
        ca_cert="PEM", api_timeout=5,
    )

    with patch.object(connection_sync_service, "open_client", MagicMock()):
        connection_sync_service.sync_connection_inventory(MagicMock(), conn)  # type: ignore[arg-type]

    assert seen["verify_port"] == 443
    assert seen["fetch_port"] == 443
    assert [n["port"] for n in seen["node_dicts"]] == [443]


def test_sync_connection_inventory_passes_online_to_upsert(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def fake_fetch(**kwargs):
        return [
            {"name": "pve1", "host": "10.0.0.1", "is_primary": True, "online": 1},
            {"name": "pve2", "host": "10.0.0.2", "online": 0},
            {"name": "pve3", "host": "10.0.0.3"},
        ]

    def fake_upsert_nodes(session, node_dicts, connection_id):
        seen["node_dicts"] = node_dicts
        return []

    monkeypatch.setattr(connection_sync_service, "resolve_verify", lambda *a, **k: True)
    monkeypatch.setattr(connection_sync_service, "fetch_cluster_nodes", fake_fetch)
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo, "upsert_nodes", fake_upsert_nodes
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "get_all_nodes", lambda session, connection_id=None: [],
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", lambda *a, **k: [],
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert="PEM", api_timeout=5,
    )

    with patch.object(connection_sync_service, "open_client", MagicMock()):
        connection_sync_service.sync_connection_inventory(MagicMock(), conn)  # type: ignore[arg-type]

    assert [(n["name"], n["online"]) for n in seen["node_dicts"]] == [
        ("pve1", True),
        ("pve2", False),
        ("pve3", True),
    ]


def test_sync_connection_inventory_keeps_storages_of_unreachable_node(
    monkeypatch,
) -> None:
    """某節點讀不到 storage（離線／維護）時不可把它既有的 storage 列刪掉。"""
    seen: dict[str, Any] = {}
    nodes = [SimpleNamespace(name="pve1"), SimpleNamespace(name="pve2")]

    def fake_list_storages(client, node_name):
        if node_name == "pve2":
            raise RuntimeError("595 No route to host")
        return [{"storage": "local-lvm", "content": "images,rootdir"}]

    def fake_upsert_storages(
        session, storages, scope_node_names=None, shared_settings_node_names=None
    ):
        seen["storages"] = storages
        seen["scope"] = scope_node_names
        seen["shared_settings"] = shared_settings_node_names
        return storages

    monkeypatch.setattr(
        connection_sync_service, "resolve_verify", lambda *a, **k: True
    )
    monkeypatch.setattr(
        connection_sync_service, "fetch_cluster_nodes", lambda **k: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "upsert_nodes", lambda *a, **k: nodes,
    )
    monkeypatch.setattr(
        connection_sync_service, "list_node_storages", fake_list_storages
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", fake_upsert_storages,
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert=None, api_timeout=5,
    )

    with patch.object(connection_sync_service, "open_client", MagicMock()):
        _, count = connection_sync_service.sync_connection_inventory(
            MagicMock(), conn  # type: ignore[arg-type]
        )

    assert seen["scope"] == {"pve1"}
    # 沿用共享設定時仍要看得到讀不到的 pve2 既有列，比對範圍不變
    assert seen["shared_settings"] == {"pve1", "pve2"}
    assert [s["node_name"] for s in seen["storages"]] == ["pve1"]
    assert count == 1


def test_sync_connection_inventory_keeps_temporarily_inactive_storage(
    monkeypatch,
) -> None:
    """節點在線但某 storage 暫時 active=0 時，仍要同步（active=False），
    不可把它既有的列連同管理員設定刪掉；PVE 已停用的才排除。"""
    seen: dict[str, Any] = {}
    nodes = [SimpleNamespace(name="pve1")]

    def fake_list_storages(client, node_name):
        return [
            {
                "storage": "nfs-slow",
                "type": "nfs",
                "content": "images,rootdir",
                "active": 0,
                "enabled": 1,
            },
            {
                "storage": "local-lvm",
                "type": "lvmthin",
                "content": "images,rootdir",
                "active": 1,
                "enabled": 1,
            },
            {
                "storage": "disabled-store",
                "type": "dir",
                "content": "images",
                "active": 1,
                "enabled": 0,
            },
        ]

    def fake_upsert_storages(
        session, storages, scope_node_names=None, shared_settings_node_names=None
    ):
        seen["storages"] = storages
        seen["scope"] = scope_node_names
        return storages

    monkeypatch.setattr(
        connection_sync_service, "resolve_verify", lambda *a, **k: True
    )
    monkeypatch.setattr(
        connection_sync_service, "fetch_cluster_nodes", lambda **k: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "upsert_nodes", lambda *a, **k: nodes,
    )
    monkeypatch.setattr(
        connection_sync_service, "list_node_storages", fake_list_storages
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", fake_upsert_storages,
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert=None, api_timeout=5,
    )

    with patch.object(connection_sync_service, "open_client", MagicMock()):
        _, count = connection_sync_service.sync_connection_inventory(
            MagicMock(), conn  # type: ignore[arg-type]
        )

    assert seen["scope"] == {"pve1"}
    assert [s["storage"] for s in seen["storages"]] == [
        "nfs-slow", "local-lvm"
    ]
    assert seen["storages"][0]["active"] is False
    assert seen["storages"][1]["active"] is True
    assert count == 2


def test_sync_connection_inventory_reports_failed_nodes(monkeypatch, caplog) -> None:
    """讀不到 storage 的節點要記在回傳值的 failed_nodes 並以 ERROR（含
    traceback）記錄，不可只記 WARNING 讓呼叫端看不出部分失敗。"""
    nodes = [SimpleNamespace(name="pve1"), SimpleNamespace(name="pve2")]

    def fake_list_storages(client, node_name):
        if node_name == "pve2":
            raise RuntimeError("595 No route to host")
        return [{"storage": "local-lvm", "content": "images,rootdir"}]

    monkeypatch.setattr(
        connection_sync_service, "resolve_verify", lambda *a, **k: True
    )
    monkeypatch.setattr(
        connection_sync_service, "fetch_cluster_nodes", lambda **k: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "upsert_nodes", lambda *a, **k: nodes,
    )
    monkeypatch.setattr(
        connection_sync_service, "list_node_storages", fake_list_storages
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", lambda *a, **k: [],
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert=None, api_timeout=5,
    )

    with caplog.at_level(
        logging.ERROR, logger="app.services.proxmox.connection_sync_service"
    ), patch.object(connection_sync_service, "open_client", MagicMock()):
        result = connection_sync_service.sync_connection_inventory(
            MagicMock(), conn  # type: ignore[arg-type]
        )

    saved_nodes, count = result
    assert [n.name for n in saved_nodes] == ["pve1", "pve2"]
    assert count == 0
    assert result.failed_nodes == {"pve2": "595 No route to host"}
    error_records = [
        record for record in caplog.records
        if record.levelname == "ERROR" and "pve2" in record.getMessage()
    ]
    assert error_records
    assert error_records[0].exc_info is not None


def test_sync_connection_inventory_forgets_host_key_when_node_host_changes(
    monkeypatch,
) -> None:
    """同步發現節點位址變了就清除舊位址釘選的 SSH host key，否則之後
    pct exec 會因舊 key 不符一直失敗；位址沒變時不動釘選的 key。"""
    nodes = [
        SimpleNamespace(name="pve1", host="10.0.0.9"),
        SimpleNamespace(name="pve2", host="10.0.0.2"),
    ]
    forgotten: list[str] = []
    monkeypatch.setattr(
        connection_sync_service, "forget_host_key", forgotten.append
    )
    monkeypatch.setattr(
        connection_sync_service, "resolve_verify", lambda *a, **k: True
    )
    monkeypatch.setattr(
        connection_sync_service, "fetch_cluster_nodes", lambda **k: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "get_all_nodes",
        lambda session, **kw: [
            SimpleNamespace(name="pve1", host="10.0.0.1"),
            SimpleNamespace(name="pve2", host="10.0.0.2"),
        ],
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "upsert_nodes", lambda *a, **k: nodes,
    )
    monkeypatch.setattr(
        connection_sync_service, "list_node_storages", lambda client, name: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", lambda *a, **k: [],
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert=None, api_timeout=5,
    )

    with patch.object(connection_sync_service, "open_client", MagicMock()):
        connection_sync_service.sync_connection_inventory(
            MagicMock(), conn  # type: ignore[arg-type]
        )

    assert forgotten == ["10.0.0.1"]


def test_sync_inventory_result_changed_hosts_defaults_to_empty() -> None:
    result = connection_sync_service.SyncInventoryResult([], 0)
    assert result.failed_nodes == {}
    assert result.changed_hosts == {}
    assert tuple(result) == ([], 0)


def test_sync_connection_inventory_reports_changed_hosts(monkeypatch) -> None:
    """節點位址變動要記在回傳值的 changed_hosts；第一次出現的節點與
    位址沒變的節點不算變動。"""
    nodes = [
        SimpleNamespace(name="pve1", host="10.0.0.9"),
        SimpleNamespace(name="pve2", host="10.0.0.2"),
        SimpleNamespace(name="pve3", host="10.0.0.3"),
    ]
    monkeypatch.setattr(
        connection_sync_service, "forget_host_key", lambda _host: None
    )
    monkeypatch.setattr(
        connection_sync_service, "resolve_verify", lambda *a, **k: True
    )
    monkeypatch.setattr(
        connection_sync_service, "fetch_cluster_nodes", lambda **k: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password", lambda conn: "x",
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "get_all_nodes",
        lambda session, **kw: [
            SimpleNamespace(name="pve1", host="10.0.0.1"),
            SimpleNamespace(name="pve2", host="10.0.0.2"),
        ],
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_node_repo,
        "upsert_nodes", lambda *a, **k: nodes,
    )
    monkeypatch.setattr(
        connection_sync_service, "list_node_storages", lambda client, name: []
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_storage_repo,
        "upsert_storages", lambda *a, **k: [],
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert=None, api_timeout=5,
    )

    with patch.object(connection_sync_service, "open_client", MagicMock()):
        result = connection_sync_service.sync_connection_inventory(
            MagicMock(), conn  # type: ignore[arg-type]
        )

    saved_nodes, count = result
    assert saved_nodes == nodes
    assert count == 0
    assert result.changed_hosts == {"pve1": ("10.0.0.1", "10.0.0.9")}


def test_sync_connection_inventory_keeps_nodes_when_cluster_status_fails(
    monkeypatch,
) -> None:
    """``/cluster/status`` 失敗且 ``/nodes`` 回多台節點時，同步必須回報
    失敗且不可動到既有節點：``/nodes`` 沒有位址欄位，拿節點名稱當
    host 會把既有位址覆寫掉。"""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(
        engine, tables=[ProxmoxConnection.__table__, ProxmoxNode.__table__]
    )

    class _StatusDownClient:
        def __init__(self) -> None:
            self.cluster = SimpleNamespace(
                status=SimpleNamespace(get=self._get_status)
            )
            self.nodes = SimpleNamespace(get=lambda: [{"node": "pve1"}, {"node": "pve2"}])

        def _get_status(self):
            raise RuntimeError("cluster status timeout")

    monkeypatch.setattr(router, "open_client", lambda host, **kwargs: _StatusDownClient())
    monkeypatch.setattr(
        connection_sync_service, "resolve_verify", lambda *a, **k: True
    )
    monkeypatch.setattr(
        connection_sync_service.proxmox_connection_repo,
        "get_decrypted_password",
        lambda conn: "x",
    )
    conn = SimpleNamespace(
        id=1, host="pve.example", port=8006, user="root@pam", verify_ssl=True,
        ca_cert=None, api_timeout=5,
    )

    with Session(engine) as session:
        session.add(
            ProxmoxNode(
                connection_id=1, name="pve1", host="10.0.0.11", priority=3
            )
        )
        session.add(
            ProxmoxNode(
                connection_id=1, name="pve2", host="10.0.0.12", priority=4
            )
        )
        session.commit()

        with pytest.raises(RuntimeError, match="cluster status timeout"):
            connection_sync_service.sync_connection_inventory(session, conn)

        remaining = session.exec(
            select(ProxmoxNode).order_by(ProxmoxNode.name)
        ).all()
        assert [(n.name, n.host, n.priority) for n in remaining] == [
            ("pve1", "10.0.0.11", 3),
            ("pve2", "10.0.0.12", 4),
        ]


# ---------------------------------------------------------------------------
# create_lxc／create_vm 必須避開 DB 已預留但 PVE 還看不到的 VMID
# ---------------------------------------------------------------------------


def test_allocate_free_vmid_skips_vmid_reserved_in_db(
    db: Session, monkeypatch
) -> None:
    base = 990_000 + uuid.uuid4().int % 9_000
    row = IpAllocation(
        ip_address=f"b12-test-{uuid.uuid4().hex[:12]}",
        purpose="vm",
        vmid=base,
    )
    db.add(row)
    db.commit()
    try:
        monkeypatch.setattr(svc.proxmox_service, "next_vmid", lambda: base)
        assert svc.allocate_free_vmid(db) == base + 1
    finally:
        db.delete(row)
        db.commit()


@pytest.fixture
def reserved_vmid_500(monkeypatch) -> dict[str, list[int]]:
    """PVE nextid 回 500，但 500 已被排程在 DB 預留（IP 配發紀錄）。"""
    calls: dict[str, list[int]] = {"allocate_ip": [], "release_ip": []}

    monkeypatch.setattr(svc.proxmox_service, "next_vmid", lambda: 500)
    monkeypatch.setattr(
        svc.proxmox_service, "vmid_allocation_lock", lambda **_: nullcontext()
    )
    monkeypatch.setattr(
        svc.resource_repo,
        "get_allocated_ip_address",
        lambda *, session, vmid: "10.0.0.5" if vmid == 500 else None,
    )
    monkeypatch.setattr(
        svc.resource_repo, "get_resource_by_vmid", lambda *, session, vmid: None
    )
    monkeypatch.setattr(svc, "_resolve_managed_storage", lambda **_: "local-lvm")
    monkeypatch.setattr(
        svc.ip_management_service,
        "get_network_config_for_vm",
        lambda session: {"bridge_name": "vmbr0", "prefix_len": 24, "gateway": "10.0.0.1"},
    )

    def fake_allocate_ip(session, vmid, purpose, reservation_key=None):
        calls["allocate_ip"].append(vmid)
        raise RuntimeError("stop after VMID allocation")

    def fake_release_ip(session, vmid, **_kwargs):
        calls["release_ip"].append(vmid)

    monkeypatch.setattr(svc.ip_management_service, "allocate_ip", fake_allocate_ip)
    monkeypatch.setattr(svc.ip_management_service, "release_ip", fake_release_ip)
    monkeypatch.setattr(svc, "Session", MagicMock())
    return calls


def test_create_lxc_skips_vmid_reserved_by_scheduler(reserved_vmid_500) -> None:
    with pytest.raises(ProxmoxError):
        svc.create_lxc(
            session=MagicMock(),
            lxc_data=SimpleNamespace(storage=None, rootfs_size=8),  # type: ignore[arg-type]
            user_id=uuid.uuid4(),
            target_node="pve1",
        )

    assert reserved_vmid_500["allocate_ip"] == [501]
    # 失敗回滾只能釋放自己的 VMID，不能動到排程預留的 500
    assert 500 not in reserved_vmid_500["release_ip"]


def test_create_vm_skips_vmid_reserved_by_scheduler(
    reserved_vmid_500, monkeypatch
) -> None:
    monkeypatch.setattr(svc, "get_vm_target_node", lambda template_id: "pve1")

    with pytest.raises(ProxmoxError):
        svc.create_vm(
            session=MagicMock(),
            vm_data=SimpleNamespace(  # type: ignore[arg-type]
                template_id=9000,
                storage=None,
                disk_size=20,
                username="student",
                password="Student123",
            ),
            user_id=uuid.uuid4(),
        )

    assert reserved_vmid_500["allocate_ip"] == [501]
    assert 500 not in reserved_vmid_500["release_ip"]


# ---------------------------------------------------------------------------
# 快照名稱 '..' 會被 urllib3 正規化成刪整台機器
# ---------------------------------------------------------------------------


@pytest.fixture
def resource_api(monkeypatch) -> MagicMock:
    api = MagicMock()
    monkeypatch.setattr(operations, "_resource_api", api)
    monkeypatch.setattr(operations, "basic_blocking_task_status", lambda *a, **k: None)
    return api


@pytest.mark.parametrize("snapname", ["..", ".", "../x", "a/b", "x", "", "a,b=1"])
def test_delete_snapshot_rejects_malformed_name(resource_api, snapname) -> None:
    with pytest.raises(BadRequestError):
        operations.delete_snapshot("pve1", 100, "qemu", snapname)
    resource_api.assert_not_called()


@pytest.mark.parametrize("snapname", ["..", "../x"])
def test_rollback_snapshot_rejects_malformed_name(resource_api, snapname) -> None:
    with pytest.raises(BadRequestError):
        operations.rollback_snapshot("pve1", 100, "lxc", snapname)
    resource_api.assert_not_called()


def test_create_snapshot_rejects_malformed_name(resource_api) -> None:
    with pytest.raises(BadRequestError):
        operations.create_snapshot("pve1", 100, "qemu", snapname="..")
    resource_api.assert_not_called()


@pytest.mark.parametrize(
    "snapname", ["skylab-init", "mining-202609271200", "before_upgrade", "s1"]
)
def test_snapshot_ops_accept_valid_names(resource_api, snapname) -> None:
    operations.create_snapshot("pve1", 100, "qemu", snapname=snapname)
    operations.delete_snapshot("pve1", 100, "qemu", snapname)
    operations.rollback_snapshot("pve1", 100, "qemu", snapname)
    assert resource_api.call_count == 3


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"hasFeature": 1, "nodes": ["pve1"]}, True),
        ({"hasFeature": True}, True),
        ({"hasFeature": 0, "nodes": []}, False),
        ({"hasFeature": False}, False),
        ({}, False),
        (None, False),
    ],
)
@pytest.mark.parametrize("rtype", ["qemu", "lxc"])
def test_has_snapshot_feature_reads_pve_feature_api(
    resource_api, payload, expected, rtype
) -> None:
    """VM 與 LXC 都問 PVE 的 feature=snapshot；回應缺欄位一律當不支援。"""
    feature_get = resource_api.return_value.feature.get
    feature_get.return_value = payload

    assert operations.has_snapshot_feature("pve1", 100, rtype) is expected
    resource_api.assert_called_once_with("pve1", 100, rtype)
    feature_get.assert_called_once_with(feature="snapshot")


# ---------------------------------------------------------------------------
# GPU mapping id 不可夾帶 hostpci 選項或路徑片段
# ---------------------------------------------------------------------------


def _forbid(*_args, **_kwargs):
    raise AssertionError("must not reach Proxmox with a malformed mapping id")


def test_build_gpu_hostpci_rejects_mapping_id_smuggling(monkeypatch) -> None:
    # 用會記錄呼叫的替身而非拋 AssertionError 的替身：後者若真的被呼叫，
    # 會被 _build_gpu_hostpci 的 except Exception 包成 ProxmoxError，
    # 測試照樣通過，mapping id 白名單被拿掉也測不出來。
    lookup = MagicMock()
    monkeypatch.setattr(gpu_service, "get_gpu_mapping", lookup)
    bad_id = "gpu0,x-vga=1,romfile=a/../gpu0"

    with pytest.raises(ProxmoxError) as excinfo:
        svc._build_gpu_hostpci(bad_id, None)

    assert bad_id in str(excinfo.value)
    lookup.assert_not_called()


def test_get_gpu_mapping_rejects_path_traversal(monkeypatch) -> None:
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _forbid)

    with pytest.raises(NotFoundError):
        gpu_service.get_gpu_mapping("../../nodes")


def test_get_gpu_node_counts_ignores_malformed_mapping_id(monkeypatch) -> None:
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _forbid)

    assert gpu_service.get_gpu_node_counts(mapping_id="gpu0/../x") == {}


# ---------------------------------------------------------------------------
# 刪除 GPU mapping 不可連帶刪掉其他連線同名的 mapping
# ---------------------------------------------------------------------------


def _client_with_mapping(has_mapping: bool) -> MagicMock:
    """回應照上游的形狀：清單的項目有 id；單筆查詢沒有，找不到時是 HTTP 500。"""
    client = MagicMock()
    pci = client.cluster.mapping.pci
    entry = {"type": "pci", "digest": "0c4a6d5b7f2e", "map": []}
    if has_mapping:
        pci.get.return_value = [{"id": "gpu0", **entry}]
        pci.return_value.get.return_value = entry
    else:
        pci.get.return_value = []
        pci.return_value.get.side_effect = ResourceException(
            500, "Internal Server Error", "mapping 'gpu0' not found"
        )
    return client


def _explicit_mapping_scope(monkeypatch, c1, c2, node: str) -> None:
    key = 1 if node == "pve-a" else 2
    clients = {1: c1, 2: c2}
    nodes = {1: {"pve-a"}, 2: {"pve-b"}}
    monkeypatch.setattr(
        gpu_service,
        "_mapping_connection_records",
        lambda: [
            SimpleNamespace(id=1, enabled=True, is_default=True, name="a"),
            SimpleNamespace(id=2, enabled=True, is_default=False, name="b"),
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name="pve-a", connection_id=1, enabled=True),
            SimpleNamespace(name="pve-b", connection_id=2, enabled=True),
        ],
    )
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: [1, 2])
    monkeypatch.setattr(
        gpu_service, "get_proxmox_api", lambda selected: clients[selected], raising=False
    )
    monkeypatch.setattr(
        gpu_service, "get_proxmox_api_for_node", lambda selected: clients[key]
    )
    monkeypatch.setattr(
        gpu_service,
        "get_connection_id_for_node",
        lambda selected: 1 if selected == "pve-a" else 2,
    )
    monkeypatch.setattr(
        gpu_service, "get_nodes_for_connection", lambda selected: nodes[selected]
    )


def test_delete_gpu_mapping_refuses_when_id_exists_on_several_connections(
    monkeypatch,
) -> None:
    c1, c2 = _client_with_mapping(True), _client_with_mapping(True)
    monkeypatch.setattr(
        gpu_service, "iter_connection_clients", lambda: [(1, c1), (2, c2)]
    )
    _explicit_mapping_scope(monkeypatch, c1, c2, "pve-a")

    with pytest.raises(ConflictError):
        gpu_service.delete_gpu_mapping("gpu0", node="pve-a")

    c1.cluster.mapping.pci.return_value.delete.assert_not_called()
    c2.cluster.mapping.pci.return_value.delete.assert_not_called()


def test_delete_gpu_mapping_only_deletes_on_owning_connection(monkeypatch) -> None:
    c1, c2 = _client_with_mapping(False), _client_with_mapping(True)
    monkeypatch.setattr(
        gpu_service, "iter_connection_clients", lambda: [(1, c1), (2, c2)]
    )
    _explicit_mapping_scope(monkeypatch, c1, c2, "pve-b")

    gpu_service.delete_gpu_mapping("gpu0", node="pve-b")

    c1.cluster.mapping.pci.return_value.delete.assert_not_called()
    c2.cluster.mapping.pci.return_value.delete.assert_called_once()


def test_delete_gpu_mapping_missing_everywhere_raises(monkeypatch) -> None:
    c1 = _client_with_mapping(False)
    monkeypatch.setattr(gpu_service, "iter_connection_clients", lambda: [(1, c1)])
    _explicit_mapping_scope(monkeypatch, c1, _client_with_mapping(False), "pve-a")

    with pytest.raises(NotFoundError):
        gpu_service.delete_gpu_mapping("gpu0", node="pve-a")
    c1.cluster.mapping.pci.return_value.delete.assert_not_called()
