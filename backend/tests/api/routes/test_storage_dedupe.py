"""共享 Storage 在設定頁的去重邏輯。

共享 Storage 是整個叢集共用同一份實體儲存，PVE 每個節點都會回報一次，
因此列表只保留一筆代表；非共享（local / local-lvm）是各節點獨立的實體儲存，
必須逐一列出。
"""

from __future__ import annotations

from app.api.routes.proxmox_config import (
    _dedupe_shared_storages,
)
from app.models.proxmox_storage import ProxmoxStorage

# pve-a / pve-b 屬同一連線（叢集），pve-c 屬另一連線
CONN_MAP: dict[str, tuple[int | None, str | None]] = {
    "pve-a": (1, "cluster-a"),
    "pve-b": (1, "cluster-a"),
    "pve-c": (2, "cluster-b"),
}


def _storage(
    storage_id: int, node: str, name: str, *, shared: bool
) -> ProxmoxStorage:
    return ProxmoxStorage(
        id=storage_id,
        node_name=node,
        storage=name,
        storage_type="lvm",
        total_gb=100.0,
        used_gb=10.0,
        avail_gb=90.0,
        can_vm=True,
        can_lxc=True,
        can_iso=False,
        can_backup=False,
        is_shared=shared,
        active=True,
        enabled=True,
        speed_tier="unknown",
        user_priority=5,
    )


def test_shared_rows_sort_before_local_rows_within_a_cluster() -> None:
    storages = [
        _storage(1, "pve-a", "local-lvm", shared=False),
        _storage(2, "pve-a", "ceph-pool", shared=True),
        _storage(3, "pve-b", "local-lvm", shared=False),
    ]

    result = _dedupe_shared_storages(storages, CONN_MAP)

    assert [row.storage for row in result] == ["ceph-pool", "local-lvm", "local-lvm"]
