"""PVE 顯卡相關端點的替身：PCI mapping、VM 清單與設定、mdev 規格。

``/cluster/mapping/pci`` 的回應照上游 pve-manager 的
``PVE/API2/Cluster/Mapping/PCI.pm`` 與 pve-guest-common 的 ``PVE/Mapping/PCI.pm``：

- 清單的每一筆帶 ``id``、``type``、``digest`` 與 ``map``。
- 單筆查詢**不帶** ``id``；找不到時是 HTTP 500（``mapping 'gpu0' not found``），
  不是 404，和其他失敗分不開。
- 建立已存在的 id 是 HTTP 500；刪除不存在的 id 照樣成功。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from proxmoxer.core import ResourceException

from app.exceptions import ProxmoxError
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service

_DIGEST = "0c4a6d5b7f2e4c1d9a8b7c6d5e4f3a2b1c0d9e8f"


def pve_500(message: str) -> ResourceException:
    """PVE 的程式 ``die`` 時 proxmoxer 拋的例外。"""
    return ResourceException(500, "Internal Server Error", message)


class FakePciMappings:
    """一條連線的 ``cluster.mapping.pci``，用法和 proxmoxer 一樣。

    ``error`` 有值時這個端點每次讀取都拋它（連線本身是好的）。
    """

    def __init__(
        self, entries: Iterable[dict[str, Any]] = (), *, error: Exception | None = None
    ) -> None:
        self._entries = {
            entry["id"]: {key: value for key, value in entry.items() if key != "id"}
            for entry in entries
        }
        self.error = error
        self.deleted: list[str] = []
        self.created: list[str] = []
        self.list_calls = 0

    def __call__(self, mapping_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            get=lambda: self._get_one(mapping_id),
            delete=lambda: self._delete(mapping_id),
        )

    def get(self) -> list[dict[str, Any]]:
        self.list_calls += 1
        self._check()
        return [
            {"id": mapping_id, "type": "pci", "digest": _DIGEST, **entry}
            for mapping_id, entry in self._entries.items()
        ]

    def post(self, *, id: str, **entry: Any) -> None:
        self._check()
        if id in self._entries:
            raise pve_500(f"pci ID '{id}' already defined")
        self._entries[id] = entry
        self.created.append(id)

    def _get_one(self, mapping_id: str) -> dict[str, Any]:
        self._check()
        if mapping_id not in self._entries:
            raise pve_500(f"mapping '{mapping_id}' not found")
        return {"type": "pci", "digest": _DIGEST, **self._entries[mapping_id]}

    def _delete(self, mapping_id: str) -> None:
        self._check()
        self._entries.pop(mapping_id, None)
        self.deleted.append(mapping_id)

    def _check(self) -> None:
        if self.error is not None:
            raise self.error


@dataclass
class FakeConnection:
    """一筆 ``proxmox_connections``：一個 PVE 叢集。

    ``down`` 是整條連線連不上（``get_proxmox_api`` 就拋錯）；``mappings.error`` 是連得上、
    但讀不到 mapping 清單。``mdev`` 是 (節點, PCI 位址) → 這時還建得出來的規格，
    沒列的裝置是裸直通卡。

    ``unreported`` 是剛建好、節點還沒回報過狀態的機器：上游 ``PVE/API2Tools.pm`` 的
    ``extract_vm_stats`` 這時只給得出 ``status: unknown``、沒有 ``name``，設定照樣讀得到。
    """

    id: int
    nodes: tuple[str, ...]
    mappings: FakePciMappings = field(default_factory=FakePciMappings)
    vms: dict[int, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    mdev: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    enabled: bool = True
    is_default: bool = False
    down: bool = False
    unreported: set[int] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.cluster = SimpleNamespace(
            mapping=SimpleNamespace(pci=self.mappings),
            resources=SimpleNamespace(get=self._list_vms),
        )

    def nodes_api(self, node: str) -> SimpleNamespace:
        return SimpleNamespace(
            qemu=lambda vmid: SimpleNamespace(
                config=SimpleNamespace(get=lambda: dict(self._config(node, vmid)))
            ),
            hardware=SimpleNamespace(
                pci=lambda path: SimpleNamespace(
                    mdev=SimpleNamespace(
                        get=lambda: list(self.mdev.get((node, path), []))
                    )
                )
            ),
        )

    def _list_vms(self, **params: Any) -> list[dict[str, Any]]:
        assert params == {"type": "vm"}
        return [
            {
                "type": "qemu",
                "vmid": vmid,
                "node": node,
                **(
                    {"status": "unknown"}
                    if vmid in self.unreported
                    else {"status": "running", "name": config.get("name", f"VM {vmid}")}
                ),
            }
            for vmid, (node, config) in self.vms.items()
        ]

    def _config(self, node: str, vmid: int) -> dict[str, Any]:
        assert self.vms[vmid][0] == node
        return self.vms[vmid][1]


class _Client:
    """``FakeConnection`` 的 proxmoxer client 外觀（``client.nodes(...)`` 是端點）。"""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.cluster = connection.cluster

    def nodes(self, node: str) -> SimpleNamespace:
        return self.connection.nodes_api(node)


def install_connections(
    monkeypatch: pytest.MonkeyPatch, *connections: FakeConnection
) -> None:
    """只換掉「連到哪個 PVE」與平台自己的連線、節點紀錄；``gpu_service`` 與
    ``gpu_assignment_service`` 的函式、``operations`` 的端點包裝都是真的。"""
    by_id = {connection.id: connection for connection in connections}
    owner = {
        node: connection.id for connection in connections for node in connection.nodes
    }

    def client_of(connection_id: int | None) -> _Client:
        connection = (
            next(item for item in connections if item.is_default)
            if connection_id is None
            else by_id[connection_id]
        )
        if connection.down:
            raise ProxmoxError(
                f"All Proxmox nodes are unavailable for connection {connection.id}"
            )
        return _Client(connection)

    def client_of_node(node: str) -> _Client:
        return client_of(owner.get(node))

    def iter_clients() -> Iterator[tuple[int, _Client]]:
        for connection in connections:
            if connection.enabled and not connection.down:
                yield connection.id, client_of(connection.id)

    def list_mdev_types(node: str, path: str) -> list[dict[str, Any]]:
        return client_of_node(node).nodes(node).hardware.pci(path).mdev.get()

    def nodes_of(connection_id: int | None) -> set[str]:
        return {node for node, key in owner.items() if key == connection_id}

    monkeypatch.setattr(
        gpu_service,
        "_mapping_connection_records",
        lambda: [
            SimpleNamespace(
                id=item.id,
                enabled=item.enabled,
                is_default=item.is_default,
                name=f"cluster-{item.id}",
            )
            for item in connections
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name=node, connection_id=key, enabled=True)
            for node, key in owner.items()
        ],
    )
    monkeypatch.setattr(gpu_service, "get_proxmox_api", client_of)
    monkeypatch.setattr(gpu_service, "get_proxmox_api_for_node", client_of_node)
    monkeypatch.setattr(gpu_service, "iter_connection_clients", iter_clients)
    monkeypatch.setattr(
        gpu_service,
        "list_connection_keys",
        lambda: [item.id for item in connections if item.enabled],
    )
    monkeypatch.setattr(gpu_service, "list_pci_mdev_types", list_mdev_types)
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", set)
    # 累積式的規格目錄不會隨快取清掉，別的測試看過的規格會混進來
    monkeypatch.setattr(gpu_service, "_mdev_profile_catalog", {})
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", client_of_node)
    for module in (gpu_service, gas):
        monkeypatch.setattr(module, "get_connection_id_for_node", owner.get)
        monkeypatch.setattr(module, "get_nodes_for_connection", nodes_of)
    gpu_service.invalidate_caches()
