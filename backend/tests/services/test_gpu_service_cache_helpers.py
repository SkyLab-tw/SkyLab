"""gpu_service／placement_support 給顯卡調整用的小工具：快取清除、依 VMID 查掛的 mapping、mdev 名稱白名單。"""

from __future__ import annotations

import time

import pytest

from app.schemas.gpu import GPUUsageInfo
from app.services.proxmox import gpu_service
from app.services.vm import placement_support


def _vm(vmid: int) -> GPUUsageInfo:
    return GPUUsageInfo(vmid=vmid, vm_name=f"vm{vmid}", node="pve1", status="stopped")


def test_mappings_by_vmid_keeps_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    usage = {"gpu0": [_vm(101), _vm(101)], "gpu1": [_vm(101), _vm(102)]}
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: usage)

    assert gpu_service.mappings_by_vmid() == {
        101: ["gpu0", "gpu0", "gpu1"],
        102: ["gpu1"],
    }


def test_mappings_by_vmid_sorts_each_list_by_mapping_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = {"gpu1": [_vm(101)], "gpu0": [_vm(101)]}
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: usage)

    assert gpu_service.mappings_by_vmid() == {101: ["gpu0", "gpu1"]}


def test_invalidate_caches_clears_all_three(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time()
    monkeypatch.setattr(
        gpu_service._usage_map_cache,
        "entry",
        (now, gpu_service.UsageScan({"gpu0": [_vm(101)]}, frozenset({"pve1"}))),
    )
    monkeypatch.setitem(
        gpu_service._gpu_node_counts_cache, "__all__", (now, {"pve1": 2})
    )
    monkeypatch.setitem(
        gpu_service._mdev_types_cache, ("pve1", "0000:01:00.0"), (now, None)
    )

    gpu_service.invalidate_caches()

    assert gpu_service._usage_map_cache.entry is None
    assert gpu_service._gpu_node_counts_cache == {}
    assert gpu_service._mdev_types_cache == {}


def test_invalidate_cluster_cache_drops_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = placement_support._ClusterCacheEntry(
        cached_at=time.monotonic(), nodes=[], resources=[]
    )
    monkeypatch.setattr(placement_support, "_cluster_cache", entry)

    placement_support.invalidate_cluster_cache()

    assert placement_support._cluster_cache is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("nvidia-1436", True),
        ("a,rombar=0", False),
        ("", False),
        (None, False),
    ],
)
def test_is_valid_mdev_profile(value: object, expected: bool) -> None:
    assert gpu_service.is_valid_mdev_profile(value) is expected
