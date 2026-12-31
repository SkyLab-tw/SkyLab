"""gpu_service／placement_support 給顯卡調整用的小工具：快取清除、依 VMID 查掛的 mapping、mdev 名稱白名單。"""

from __future__ import annotations

import threading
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


def test_invalidate_cluster_cache_is_a_noop() -> None:
    # load_cluster_state 已不快取，下一次呼叫本來就重讀；保留函式給
    # 機器換節點後的呼叫端，呼叫它不可有副作用。
    assert placement_support.invalidate_cluster_cache() is None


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


def test_cached_usage_scan_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """快取過期時同時進來的請求只掃一次，其他請求共用同一份結果。"""
    monkeypatch.setattr(gpu_service._usage_map_cache, "entry", None)
    calls = 0
    calls_lock = threading.Lock()

    def slow_scan() -> gpu_service.UsageScan:
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.05)
        return gpu_service.UsageScan({"gpu0": [_vm(101)]}, frozenset())

    monkeypatch.setattr(gpu_service, "_scan_usage_map", slow_scan)
    results: list[dict] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(gpu_service._cached_usage_scan().usage)
        )
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == 1
    assert len(results) == 8
    assert all(len(result["gpu0"]) == 1 for result in results)


def test_cached_usage_scan_invalidate_during_scan_is_not_written_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """掃描進行中清過快取時，舊掃描的結果不可再寫回。"""
    monkeypatch.setattr(gpu_service._usage_map_cache, "entry", None)
    started = threading.Event()
    release = threading.Event()

    def blocking_scan() -> gpu_service.UsageScan:
        started.set()
        release.wait(timeout=5)
        return gpu_service.UsageScan({"gpu0": [_vm(101)]}, frozenset())

    monkeypatch.setattr(gpu_service, "_scan_usage_map", blocking_scan)
    thread = threading.Thread(target=gpu_service._cached_usage_scan)
    thread.start()
    assert started.wait(timeout=5)
    gpu_service.invalidate_caches()
    release.set()
    thread.join(timeout=5)

    assert gpu_service._usage_map_cache.entry is None


def test_cached_usage_scan_fresh_rejects_scan_started_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fresh 呼叫不可共用在自己進來之前就開始的掃描，即使它之後才完成。"""
    monkeypatch.setattr(gpu_service._usage_map_cache, "entry", None)
    available: list[GPUUsageInfo] = [_vm(101)]
    calls = 0
    calls_lock = threading.Lock()
    started = threading.Event()
    release = threading.Event()

    def scan() -> gpu_service.UsageScan:
        nonlocal calls
        with calls_lock:
            calls += 1
            first = calls == 1
        # 在停住之前先取快照：放行之後才加進來的 VM 不該出現在這次掃描裡。
        snapshot = list(available)
        if first:
            started.set()
            release.wait(timeout=5)
        return gpu_service.UsageScan({"gpu0": snapshot}, frozenset())

    monkeypatch.setattr(gpu_service, "_scan_usage_map", scan)
    first_result: list[dict] = []
    first_thread = threading.Thread(
        target=lambda: first_result.append(gpu_service._cached_usage_scan().usage)
    )
    first_thread.start()
    assert started.wait(timeout=5)
    available.append(_vm(7))
    fresh_result: list[dict] = []
    fresh_thread = threading.Thread(
        target=lambda: fresh_result.append(
            gpu_service._cached_usage_scan(fresh=True).usage
        )
    )
    fresh_thread.start()
    time.sleep(0.3)
    release.set()
    first_thread.join(timeout=5)
    fresh_thread.join(timeout=5)

    assert calls == 2
    assert [item.vmid for item in first_result[0]["gpu0"]] == [101]
    assert {item.vmid for item in fresh_result[0]["gpu0"]} == {101, 7}


def test_cached_usage_scan_fresh_shares_scan_started_after_both_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兩個 fresh 呼叫都在等鎖時，之後開始的那次掃描可被第二個共用。"""
    monkeypatch.setattr(gpu_service._usage_map_cache, "entry", None)
    available: list[GPUUsageInfo] = [_vm(101)]
    calls = 0
    calls_lock = threading.Lock()
    started = threading.Event()
    release = threading.Event()

    def scan() -> gpu_service.UsageScan:
        nonlocal calls
        with calls_lock:
            calls += 1
            first = calls == 1
        snapshot = list(available)
        if first:
            started.set()
            release.wait(timeout=5)
        return gpu_service.UsageScan({"gpu0": snapshot}, frozenset())

    monkeypatch.setattr(gpu_service, "_scan_usage_map", scan)
    initial_thread = threading.Thread(target=gpu_service._cached_usage_scan)
    initial_thread.start()
    assert started.wait(timeout=5)
    available.append(_vm(7))
    results: list[dict] = []
    fresh_threads = [
        threading.Thread(
            target=lambda: results.append(
                gpu_service._cached_usage_scan(fresh=True).usage
            )
        )
        for _ in range(2)
    ]
    for thread in fresh_threads:
        thread.start()
    time.sleep(0.3)
    release.set()
    initial_thread.join(timeout=5)
    for thread in fresh_threads:
        thread.join(timeout=5)

    assert calls == 2
    assert len(results) == 2
    assert all(
        {item.vmid for item in result["gpu0"]} == {101, 7} for result in results
    )


def test_get_mdev_types_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一裝置快取過期時同時探測只打一次 PVE。"""
    monkeypatch.setattr(gpu_service, "_mdev_types_cache", {})
    calls = 0
    calls_lock = threading.Lock()
    profile = gpu_service.MdevProfile("NVIDIA H200-4C", 4096, 32)

    def slow_fetch(node: str, path: str) -> dict:
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.05)
        return {"nvidia-1436": profile}

    monkeypatch.setattr(gpu_service, "_fetch_mdev_types", slow_fetch)
    results: list[dict] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                gpu_service._get_mdev_types("pve1", "0000:01:00.0") or {}
            )
        )
        for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == 1
    assert all(result == {"nvidia-1436": profile} for result in results)
