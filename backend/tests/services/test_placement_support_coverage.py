"""Coverage tests for app.services.vm.placement_support (pure unit, no DB/PVE)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.domain.placement import advisor as placement_advisor
from app.domain.placement import scorer as placement_scorer
from app.domain.placement.models import PlacementTuning
from app.domain.placement.schemas import (
    NodeCapacity,
    NodeSnapshot,
    PlacementRequest,
    ResourceSnapshot,
)
from app.domain.placement.storage import select_best_storage_for_request
from app.exceptions import NotFoundError, ProxmoxError
from app.services.vm import placement_support

GIB = 1024**3
T0 = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)

TUNING = PlacementTuning(
    reassignment_cost=0.15,
    peak_cpu_margin=1.1,
    peak_memory_margin=1.05,
    loadavg_warn_per_core=0.8,
    loadavg_max_per_core=1.5,
    loadavg_penalty_weight=0.9,
    disk_contention_warn_share=0.7,
    disk_contention_high_share=0.9,
    disk_penalty_weight=0.75,
)


def _node(name: str, **overrides) -> NodeCapacity:
    defaults = dict(
        node=name,
        status="online",
        gpu_count=0,
        running_resources=0,
        guest_soft_limit=100,
        total_cpu_cores=32.0,
        allocatable_cpu_cores=16.0,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=32 * GIB,
        total_disk_bytes=2048 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )
    defaults.update(overrides)
    return NodeCapacity(**defaults)


@pytest.fixture(autouse=True)
def _isolate_module_caches(monkeypatch):
    monkeypatch.setattr(placement_support, "_template_nodes_cache", {})
    monkeypatch.setattr(placement_support, "_live_storage_cache", {})


# ---------------------------------------------------------------------------
# GPU slots / cluster state cache
# ---------------------------------------------------------------------------


def test_allowed_gpu_nodes_stay_in_template_connection(monkeypatch) -> None:
    request = PlacementRequest(
        resource_type="vm", template_vmid=100, gpu_mapping_id="gpu0"
    )
    monkeypatch.setattr(
        placement_support,
        "allowed_template_nodes_for_request",
        lambda _request: {"a1", "a2"},
    )
    monkeypatch.setattr(
        placement_support.gpu_service,
        "get_gpu_node_counts",
        lambda mapping_id=None, *, mdev_profile=None: {"a1": 1, "a2": 1, "b1": 5},
    )

    assert placement_support.allowed_gpu_nodes_for_request(request) == {"a1", "a2"}


def test_gpu_used_slots_propagates_failure(monkeypatch) -> None:
    def _boom():
        raise RuntimeError("pve down")

    monkeypatch.setattr(
        placement_support.gpu_assignment_service, "get_gpu_free_slots_by_node", _boom
    )
    monkeypatch.setattr(placement_support.gpu_service, "get_gpu_node_counts", lambda: {})
    with pytest.raises(RuntimeError, match="pve down"):
        placement_support.gpu_used_slots()


def test_gpu_used_slots_uses_profile_free_capacity(monkeypatch) -> None:
    monkeypatch.setattr(
        placement_support.gpu_service, "get_gpu_node_counts", lambda: {"pve-a": 32}
    )
    monkeypatch.setattr(
        placement_support.gpu_assignment_service,
        "get_gpu_free_slots_by_node",
        lambda: {"pve-a": 17},
    )

    used = placement_support.gpu_used_slots()

    assert used == {"pve-a": 15}
    (capacity,) = placement_advisor.build_node_capacities(
        nodes=[NodeSnapshot(node="pve-a", status="online", gpu_count=32)],
        resources=[],
        gpu_used=used,
    )
    assert capacity.allocatable_gpu_slots == 17


class _ClusterClient:
    """假 PVE client：``nodes.get()`` 與 ``cluster.resources.get()`` 各回一份資料。"""

    def __init__(self, nodes_data, resources_data, *, nodes_error=None, resources_error=None):
        self._nodes_data = nodes_data
        self._resources_data = resources_data
        self._nodes_error = nodes_error
        self._resources_error = resources_error

        def _nodes_get():
            if self._nodes_error is not None:
                raise self._nodes_error
            return self._nodes_data

        def _resources_get(type=None):  # noqa: A002 - proxmoxer 簽名
            if self._resources_error is not None:
                raise self._resources_error
            return self._resources_data

        self.nodes = SimpleNamespace(get=_nodes_get)
        self.cluster = SimpleNamespace(
            resources=SimpleNamespace(get=_resources_get)
        )


class _StatusClient:
    """假 PVE client：只服務 ``nodes(node).status.get()``。"""

    def __init__(self, status_by_node):
        self._status_by_node = status_by_node

    def nodes(self, node):
        data = self._status_by_node[node]
        if isinstance(data, Exception):
            raise data
        return SimpleNamespace(status=SimpleNamespace(get=lambda: data))


def _patch_cluster(
    monkeypatch,
    clients,
    *,
    status_by_node=None,
) -> None:
    """``clients`` 為 (connection_key, _ClusterClient) 清單。"""
    monkeypatch.setattr(
        placement_support.proxmox_service,
        "iter_connection_clients",
        lambda: iter(clients),
    )
    monkeypatch.setattr(
        placement_support.proxmox_service,
        "list_connection_keys",
        lambda: [key for key, _client in clients],
    )
    monkeypatch.setattr(
        placement_support.proxmox_service, "admin_disabled_node_names", set
    )
    monkeypatch.setattr(
        placement_support.gpu_service, "get_gpu_node_counts", lambda: {}
    )
    monkeypatch.setattr(
        placement_support,
        "get_proxmox_api_for_node",
        lambda node: _StatusClient(status_by_node or {}),
    )


def test_load_cluster_state_fetches_fresh_every_call(monkeypatch) -> None:
    fetch_count = 0

    def _nodes_get():
        nonlocal fetch_count
        fetch_count += 1
        return [{"node": "pve1", "status": "online", "maxcpu": 8}]

    client = _ClusterClient([], [])
    client.nodes = SimpleNamespace(get=_nodes_get)
    client.cluster = SimpleNamespace(
        resources=SimpleNamespace(
            get=lambda type=None: [  # noqa: A002
                {"vmid": 201, "node": "pve1", "type": "qemu", "status": "stopped"}
            ]
        )
    )
    _patch_cluster(monkeypatch, [(None, client)])

    first = placement_support.load_cluster_state()
    second = placement_support.load_cluster_state()

    assert fetch_count == 2
    assert [node.node for node in first[0]] == ["pve1"]
    assert [guest.vmid for guest in first[1]] == [201]
    assert first == second


def test_load_cluster_state_excludes_connection_whose_resources_fail(
    monkeypatch, caplog
) -> None:
    good = _ClusterClient(
        [{"node": "pve-good", "status": "online", "maxcpu": 4}],
        [{"vmid": 201, "node": "pve-good", "type": "qemu", "status": "running"}],
    )
    bad = _ClusterClient(
        [{"node": "pve-bad", "status": "online", "maxcpu": 4}],
        [],
        resources_error=RuntimeError("cluster/resources timeout"),
    )
    _patch_cluster(monkeypatch, [(1, good), (2, bad)])

    nodes, resources = placement_support.load_cluster_state()

    assert [node.node for node in nodes] == ["pve-good"]
    assert [guest.vmid for guest in resources] == [201]
    assert "Proxmox connection 2" in caplog.text


def test_load_cluster_state_raises_when_every_connection_fails(monkeypatch) -> None:
    bad = _ClusterClient([], [], nodes_error=RuntimeError("pve down"))
    _patch_cluster(monkeypatch, [(1, bad)])

    with pytest.raises(ProxmoxError):
        placement_support.load_cluster_state()


def test_load_cluster_state_fills_loadavg_from_node_status(monkeypatch) -> None:
    client = _ClusterClient(
        [
            {"node": "pve1", "status": "online", "maxcpu": 8},
            {"node": "pve2", "status": "offline", "maxcpu": 8},
        ],
        [],
    )
    _patch_cluster(
        monkeypatch,
        [(None, client)],
        status_by_node={"pve1": {"loadavg": [9.6, 2.0, 1.0]}},
    )

    nodes, _resources = placement_support.load_cluster_state()

    by_name = {node.node: node for node in nodes}
    assert by_name["pve1"].current_loadavg_1 == 9.6
    assert by_name["pve2"].current_loadavg_1 is None


def test_load_cluster_state_keeps_other_nodes_when_one_status_fails(
    monkeypatch, caplog
) -> None:
    client = _ClusterClient(
        [
            {"node": "pve1", "status": "online", "maxcpu": 8},
            {"node": "pve2", "status": "online", "maxcpu": 8},
        ],
        [],
    )
    _patch_cluster(
        monkeypatch,
        [(None, client)],
        status_by_node={
            "pve1": RuntimeError("node status timeout"),
            "pve2": {"loadavg": [6.4, 2.0, 1.0]},
        },
    )

    nodes, _resources = placement_support.load_cluster_state()

    by_name = {node.node: node for node in nodes}
    assert by_name["pve1"].current_loadavg_1 is None
    assert by_name["pve2"].current_loadavg_1 == 6.4
    assert "Failed to read node status for pve1" in caplog.text


def test_loadavg_from_node_status_feeds_loadavg_penalty(monkeypatch) -> None:
    client = _ClusterClient(
        [
            {
                "node": "pve1",
                "status": "online",
                "cpu": 0.1,
                "maxcpu": 8,
                "mem": 1024,
                "maxmem": 64 * GIB,
                "disk": 1024,
                "maxdisk": 1024 * GIB,
            }
        ],
        [],
    )
    _patch_cluster(
        monkeypatch,
        [(None, client)],
        status_by_node={"pve1": {"loadavg": [24.0, 12.0, 6.0]}},
    )

    nodes, resources = placement_support.load_cluster_state()
    capacities = placement_advisor.build_node_capacities(
        nodes=nodes, resources=resources, gpu_used={}
    )

    # 每核 loadavg 24.0 / 8 核 = 3.0，高於 TUNING 的上限 1.5，懲罰應為滿分
    assert placement_scorer.reference_loadavg_per_core(capacities[0]) == 3.0
    assert (
        placement_scorer.loadavg_penalty(
            placement_scorer.reference_loadavg_per_core(capacities[0]),
            tuning=TUNING,
        )
        == 1.0
    )


def test_load_cluster_state_includes_resources_outside_pool(monkeypatch) -> None:
    client = _ClusterClient(
        [{"node": "pve1", "status": "online", "maxcpu": 8}],
        [
            {"vmid": 201, "node": "pve1", "type": "qemu", "status": "running", "pool": "skylab"},
            {"vmid": 202, "node": "pve1", "type": "qemu", "status": "stopped", "pool": "school"},
        ],
    )
    _patch_cluster(monkeypatch, [(None, client)])

    _nodes, resources = placement_support.load_cluster_state()

    assert {guest.vmid for guest in resources} == {201, 202}


# ---------------------------------------------------------------------------
# storage pool state / current node / preview request
# ---------------------------------------------------------------------------


def test_build_storage_pool_state_skips_unrequested_nodes(monkeypatch) -> None:
    storages = [
        SimpleNamespace(
            node_name="other",
            storage="local",
            total_gb=10,
            avail_gb=5,
            active=True,
            enabled=True,
            can_vm=True,
            can_lxc=True,
            is_shared=False,
            speed_tier=None,
            user_priority=None,
        ),
        SimpleNamespace(
            node_name="pve1",
            storage="local",
            total_gb=None,
            avail_gb=None,
            active=True,
            enabled=True,
            can_vm=True,
            can_lxc=True,
            is_shared=False,
            speed_tier=None,
            user_priority=None,
        ),
    ]
    monkeypatch.setattr(
        placement_support.proxmox_storage_repo,
        "get_all_storages",
        lambda session: storages,
    )
    monkeypatch.setattr(
        placement_support.proxmox_node_repo,
        "get_node_connection_map",
        lambda session: {"pve1": (1, "c1")},
    )

    def _live_unavailable(node):
        raise RuntimeError("pve down")

    monkeypatch.setattr(
        placement_support.proxmox_service, "list_node_storages", _live_unavailable
    )

    by_node, managed = placement_support.build_storage_pool_state(
        session=None, node_names=["pve1"]
    )

    assert managed is True
    assert list(by_node) == ["pve1"]
    [pool] = by_node["pve1"]
    assert pool.speed_tier == "unknown"
    assert pool.user_priority == 5
    assert pool.total_gb == 0.0


def _storage_row(**overrides):
    values = dict(
        node_name="pve1",
        storage="local-lvm",
        total_gb=1000.0,
        avail_gb=500.0,
        active=True,
        enabled=True,
        can_vm=True,
        can_lxc=True,
        is_shared=False,
        speed_tier="ssd",
        user_priority=5,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _patch_storage_sources(monkeypatch, storages, live) -> None:
    monkeypatch.setattr(
        placement_support.proxmox_storage_repo,
        "get_all_storages",
        lambda session: storages,
    )
    monkeypatch.setattr(
        placement_support.proxmox_node_repo,
        "get_node_connection_map",
        lambda session: {"pve1": (1, "c1")},
    )
    monkeypatch.setattr(
        placement_support.proxmox_service, "list_node_storages", lambda node: live
    )


def test_build_storage_pool_state_overrides_capacity_from_live_pve(monkeypatch) -> None:
    _patch_storage_sources(
        monkeypatch,
        [_storage_row()],
        [
            {
                "storage": "local-lvm",
                "total": 1000 * GIB,
                "avail": 12 * GIB,
            }
        ],
    )

    by_node, managed = placement_support.build_storage_pool_state(
        session=None, node_names=["pve1"]
    )

    assert managed is True
    [pool] = by_node["pve1"]
    assert pool.total_gb == 1000.0
    assert pool.avail_gb == 12.0


def test_build_storage_pool_state_keeps_db_capacity_when_live_unavailable(
    monkeypatch, caplog
) -> None:
    _patch_storage_sources(monkeypatch, [_storage_row()], [])

    def _boom(node):
        raise RuntimeError("storage read failed")

    monkeypatch.setattr(
        placement_support.proxmox_service, "list_node_storages", _boom
    )

    by_node, _managed = placement_support.build_storage_pool_state(
        session=None, node_names=["pve1"]
    )

    [pool] = by_node["pve1"]
    assert pool.avail_gb == 500.0
    assert "Failed to read live storage capacities for node pve1" in caplog.text


def _patch_two_node_storage(monkeypatch, storages, live_by_node) -> None:
    monkeypatch.setattr(
        placement_support.proxmox_storage_repo,
        "get_all_storages",
        lambda session: storages,
    )
    monkeypatch.setattr(
        placement_support.proxmox_node_repo,
        "get_node_connection_map",
        lambda session: {"pve1": (1, "c1"), "pve2": (1, "c1")},
    )
    monkeypatch.setattr(
        placement_support.proxmox_service,
        "list_node_storages",
        lambda node: live_by_node[node],
    )


@pytest.mark.parametrize(
    "node_names",
    [["pve1", "pve2"], ["pve2", "pve1"]],
)
def test_shared_storage_ignores_unmounted_node_capacity(monkeypatch, node_names) -> None:
    # 共享儲存在 pve2 未掛載（active=0、total/avail 都是 0）：不該把
    # pve1 報的真實容量蓋成 0，兩個節點順序都要得到同一份容量。
    _patch_two_node_storage(
        monkeypatch,
        [
            _storage_row(
                node_name="pve1",
                storage="nfs",
                is_shared=True,
                total_gb=1000.0,
                avail_gb=500.0,
            ),
            _storage_row(
                node_name="pve2",
                storage="nfs",
                is_shared=True,
                total_gb=1000.0,
                avail_gb=500.0,
            ),
        ],
        {
            "pve1": [
                {
                    "storage": "nfs",
                    "active": 1,
                    "total": 1000 * GIB,
                    "avail": 400 * GIB,
                }
            ],
            "pve2": [{"storage": "nfs", "active": 0, "total": 0, "avail": 0}],
        },
    )

    by_node, managed = placement_support.build_storage_pool_state(
        session=None, node_names=node_names
    )

    assert managed is True
    assert by_node["pve1"][0] is by_node["pve2"][0]
    pool = by_node[node_names[0]][0]
    assert pool.total_gb == 1000.0
    assert pool.avail_gb == 400.0
    assert pool.active is True


@pytest.mark.parametrize("active_value", [0, "0", False])
def test_non_shared_storage_inactive_live_is_unavailable(monkeypatch, active_value) -> None:
    _patch_two_node_storage(
        monkeypatch,
        [_storage_row()],
        {
            "pve1": [
                {
                    "storage": "local-lvm",
                    "active": active_value,
                    "total": 0,
                    "avail": 0,
                }
            ]
        },
    )

    by_node, _managed = placement_support.build_storage_pool_state(
        session=None, node_names=["pve1"]
    )

    [pool] = by_node["pve1"]
    assert pool.active is False
    assert pool.avail_gb == 500.0  # 舊值保留，但 active 已擋住選點
    assert (
        select_best_storage_for_request(
            storage_pools=by_node["pve1"],
            resource_type="vm",
            disk_gb=10,
            disk_overcommit_ratio=1.0,
            tuning=TUNING,
        )
        is None
    )


def test_cluster_state_scope_reuses_one_fetch(monkeypatch) -> None:
    fetch_count = 0

    def _nodes_get():
        nonlocal fetch_count
        fetch_count += 1
        return [{"node": "pve1", "status": "online", "maxcpu": 8}]

    client = _ClusterClient([], [])
    client.nodes = SimpleNamespace(get=_nodes_get)
    client.cluster = SimpleNamespace(
        resources=SimpleNamespace(
            get=lambda type=None: [  # noqa: A002
                {"vmid": 201, "node": "pve1", "type": "qemu", "status": "stopped"}
            ]
        )
    )
    _patch_cluster(monkeypatch, [(None, client)])

    with placement_support.cluster_state_scope():
        # 進入範圍時不讀取 PVE，第一次呼叫 load_cluster_state 才讀
        assert fetch_count == 0
        first = placement_support.load_cluster_state()
        second = placement_support.load_cluster_state()
        with placement_support.cluster_state_scope():
            third = placement_support.load_cluster_state()
    assert fetch_count == 1
    assert first == second == third
    # 範圍外又重讀
    placement_support.load_cluster_state()
    assert fetch_count == 2


def test_cluster_state_scope_does_not_fetch_without_load(monkeypatch) -> None:
    # 範圍內沒有呼叫 load_cluster_state 時一次都不讀：全部申請已建好
    # 的重排不會呼叫它，PVE 讀取會拋錯也能完成。
    fetch_count = 0

    def _nodes_get():
        nonlocal fetch_count
        fetch_count += 1
        raise RuntimeError("pve down")

    client = _ClusterClient([], [])
    client.nodes = SimpleNamespace(get=_nodes_get)
    _patch_cluster(monkeypatch, [(None, client)])

    with placement_support.cluster_state_scope():
        pass

    assert fetch_count == 0


def test_cluster_state_scope_retries_after_failed_fetch(monkeypatch) -> None:
    attempts = 0

    def _nodes_get():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("pve down")
        return [{"node": "pve1", "status": "online", "maxcpu": 8}]

    client = _ClusterClient([], [])
    client.nodes = SimpleNamespace(get=_nodes_get)
    client.cluster = SimpleNamespace(
        resources=SimpleNamespace(
            get=lambda type=None: []  # noqa: A002
        )
    )
    _patch_cluster(monkeypatch, [(None, client)])

    with placement_support.cluster_state_scope():
        # 第一次讀取失敗不記成快照，下一次呼叫要重讀
        with pytest.raises(ProxmoxError):
            placement_support.load_cluster_state()
        nodes, _resources = placement_support.load_cluster_state()
        assert [node.node for node in nodes] == ["pve1"]
        placement_support.load_cluster_state()

    assert attempts == 2


def test_cluster_state_scope_refetches_after_exception(monkeypatch) -> None:
    fetch_count = 0

    def _nodes_get():
        nonlocal fetch_count
        fetch_count += 1
        return [{"node": "pve1", "status": "online", "maxcpu": 8}]

    client = _ClusterClient([], [])
    client.nodes = SimpleNamespace(get=_nodes_get)
    client.cluster = SimpleNamespace(
        resources=SimpleNamespace(get=lambda type=None: [])  # noqa: A002
    )
    _patch_cluster(monkeypatch, [(None, client)])

    with pytest.raises(ValueError, match="boom"):
        with placement_support.cluster_state_scope():
            placement_support.load_cluster_state()
            raise ValueError("boom")

    # 中途拋出例外離開範圍後，下一次呼叫仍要重讀
    placement_support.load_cluster_state()
    assert fetch_count == 2


def test_cluster_state_scope_returned_copies_do_not_pollute_cache(
    monkeypatch,
) -> None:
    client = _ClusterClient(
        [{"node": "pve1", "status": "online", "maxcpu": 8}],
        [{"vmid": 201, "node": "pve1", "type": "qemu", "status": "stopped"}],
    )
    _patch_cluster(monkeypatch, [(None, client)])

    with placement_support.cluster_state_scope():
        first_nodes, first_resources = placement_support.load_cluster_state()
        first_nodes.clear()
        first_resources.clear()
        second_nodes, second_resources = placement_support.load_cluster_state()

    assert [node.node for node in second_nodes] == ["pve1"]
    assert [guest.vmid for guest in second_resources] == [201]


def test_load_cluster_state_with_pool_keys_filters_by_connection_pool(
    monkeypatch,
) -> None:
    client = _ClusterClient(
        [{"node": "pve1", "status": "online", "maxcpu": 8}],
        [
            {"vmid": 201, "node": "pve1", "type": "qemu", "status": "running", "pool": "skylab"},
            {"vmid": 202, "node": "pve1", "type": "qemu", "status": "running", "pool": "school"},
            {
                "vmid": 203,
                "node": "pve1",
                "type": "qemu",
                "status": "stopped",
                "pool": "skylab",
                "template": 1,
            },
        ],
    )
    _patch_cluster(monkeypatch, [(None, client)])
    monkeypatch.setattr(
        placement_support.proxmox_service,
        "get_proxmox_settings",
        lambda key: SimpleNamespace(pool_name="skylab"),
    )

    _nodes, resources, pool_keys = (
        placement_support.load_cluster_state_with_pool_keys()
    )

    assert {guest.vmid for guest in resources} == {201, 202}
    assert pool_keys == {(201, "pve1")}


def test_apply_committed_allocations_keys_exclude_only_template_node() -> None:
    # 同號 100：pve1 是範本母機、pve2 是一般機器，兩邊都要分開算。
    nodes = [
        NodeSnapshot(node="pve1", status="online", maxcpu=32, maxmem_bytes=64 * GIB),
        NodeSnapshot(node="pve2", status="online", maxcpu=32, maxmem_bytes=64 * GIB),
    ]
    resources = [
        ResourceSnapshot(vmid=100, node="pve1", maxcpu=4, maxmem_bytes=4 * GIB),
        ResourceSnapshot(vmid=100, node="pve2", maxcpu=4, maxmem_bytes=4 * GIB),
        ResourceSnapshot(vmid=101, node="pve2", maxcpu=4, maxmem_bytes=4 * GIB),
    ]

    capacities = {
        "pve1": _node("pve1", allocatable_cpu_cores=30.0),
        "pve2": _node("pve2", allocatable_cpu_cores=30.0),
    }
    placement_support.apply_committed_allocations(
        capacities,
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=1.0,
        excluded_vmids=set(),
        excluded_guest_keys={(100, "pve1")},
    )
    # pve1 只扣 10% 餘裕（32 - 3.2），pve2 扣兩台共 8 核（32 - 8 - 3.2）
    assert capacities["pve1"].allocatable_cpu_cores == pytest.approx(28.8)
    assert capacities["pve2"].allocatable_cpu_cores == pytest.approx(20.8)

    # 只看 vmid 的舊行為會把 pve2 的同號機器也排除，只剩 101 的 4 核
    # （32 - 4 - 3.2 = 24.8），比照鍵排除的 20.8 還寬鬆
    capacities = {
        "pve1": _node("pve1", allocatable_cpu_cores=30.0),
        "pve2": _node("pve2", allocatable_cpu_cores=30.0),
    }
    placement_support.apply_committed_allocations(
        capacities,
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=1.0,
        excluded_vmids={100},
    )
    assert capacities["pve2"].allocatable_cpu_cores == pytest.approx(24.8)


@pytest.mark.parametrize(
    ("request_obj", "expected"),
    [
        (SimpleNamespace(vmid=None, actual_node="a", assigned_node="b"), None),
        (SimpleNamespace(vmid=101, actual_node=" pve-a ", assigned_node="b"), "pve-a"),
        (SimpleNamespace(vmid=101, actual_node=None, assigned_node=" pve-b "), "pve-b"),
        (SimpleNamespace(vmid=101, actual_node="", assigned_node=None), None),
    ],
)
def test_provisioned_current_node(request_obj, expected) -> None:
    assert placement_support.provisioned_current_node(request_obj) == expected


# ---------------------------------------------------------------------------
# node_can_host_request GPU count
# ---------------------------------------------------------------------------


def test_node_can_host_request_rejects_insufficient_gpu_count() -> None:
    assert (
        placement_support.node_can_host_request(
            _node("pve1", gpu_count=0),
            cores=1.0,
            memory_bytes=GIB,
            disk_bytes=GIB,
            gpu_required=1,
            has_managed_storage=False,
        )
        is False
    )


# ---------------------------------------------------------------------------
# allowed_template_nodes_for_request: lxc clone / vm without node / gpu failure
# ---------------------------------------------------------------------------


def test_lxc_clone_template_missing_returns_empty(monkeypatch) -> None:
    def _missing(vmid):
        raise NotFoundError(f"{vmid} missing")

    monkeypatch.setattr(placement_support.proxmox_service, "find_resource", _missing)
    request = PlacementRequest(resource_type="lxc", template_vmid=9001)
    assert placement_support.allowed_template_nodes_for_request(request) == set()


def test_lxc_clone_gpu_template_keeps_node_when_gpu_lookup_fails(
    monkeypatch, caplog
) -> None:
    monkeypatch.setattr(
        placement_support.proxmox_service,
        "find_resource",
        lambda vmid: {"node": "pve1", "name": "ubuntu-GPU"},
    )

    def _boom():
        raise RuntimeError("gpu lookup failed")

    monkeypatch.setattr(placement_support, "_gpu_capable_nodes", _boom)
    request = PlacementRequest(resource_type="lxc", template_vmid=9003)

    assert placement_support.allowed_template_nodes_for_request(request) == {"pve1"}
    assert "Unable to resolve GPU-capable nodes" in caplog.text


def test_vm_template_without_node_is_unconstrained(monkeypatch) -> None:
    monkeypatch.setattr(
        placement_support.proxmox_service,
        "find_vm_template",
        lambda vmid: {"node": None, "name": "win"},
    )
    request = PlacementRequest(resource_type="vm", template_vmid=9004)
    assert placement_support.allowed_template_nodes_for_request(request) is None


# ---------------------------------------------------------------------------
# reservations / checkpoints
# ---------------------------------------------------------------------------


def test_reserve_request_on_capacities_rejects_unknown_node() -> None:
    with pytest.raises(ValueError, match="not found in capacity list"):
        placement_support.reserve_request_on_capacities(
            node_capacities=[_node("pve1")],
            db_request=SimpleNamespace(),
            node_name="ghost",
            request_capacity_tuple_fn=lambda r: (1.0, GIB, GIB),
            refresh_node_candidate_fn=lambda n: None,
        )


def test_window_checkpoints_degenerate_and_open_start() -> None:
    assert placement_support.window_checkpoints(
        start_at=T0,
        end_at=T0,
        reserved_requests=[],
        normalize_datetime_fn=lambda v: v,
    ) == [T0]

    inside = T0 + timedelta(minutes=30)
    points = placement_support.window_checkpoints(
        start_at=T0,
        end_at=T0 + timedelta(hours=1),
        reserved_requests=[
            SimpleNamespace(start_at=None),
            SimpleNamespace(start_at=inside),
        ],
        normalize_datetime_fn=lambda v: v,
    )
    assert points == [T0, inside]


def test_apply_reserved_requests_skips_incomplete_and_unknown_nodes() -> None:
    window_end = T0 + timedelta(hours=1)
    reserved = [
        # 沒有 assigned_node
        SimpleNamespace(vmid=None, start_at=T0, end_at=window_end, assigned_node=None),
        # 落在不在 baseline 裡的節點
        SimpleNamespace(
            vmid=None, start_at=T0, end_at=window_end, assigned_node="ghost"
        ),
        # 正常扣容量
        SimpleNamespace(
            vmid=None,
            start_at=T0,
            end_at=window_end,
            assigned_node="pve1",
            gpu_mapping_id=None,
        ),
    ]

    adjusted = placement_support.apply_reserved_requests_to_capacities(
        baseline_capacities=[_node("pve1")],
        reserved_requests=reserved,
        at_time=T0,
        normalize_datetime_fn=lambda v: v,
        request_capacity_tuple_fn=lambda r: (2.0, 2 * GIB, 0),
    )

    assert adjusted[0].allocatable_cpu_cores == 14.0
    assert adjusted[0].allocatable_memory_bytes == 30 * GIB


def test_build_live_node_capacities_uses_gpu_slots(monkeypatch) -> None:
    monkeypatch.setattr(placement_support, "gpu_used_slots", lambda: {"pve1": 1})
    seen: dict = {}

    def _fake_build(**kwargs):
        seen.update(kwargs)
        return [SimpleNamespace(node="pve1")]

    monkeypatch.setattr(
        placement_support.placement_advisor, "build_node_capacities", _fake_build
    )
    assert [
        item.node
        for item in placement_support.build_live_node_capacities(nodes=[], resources=[])
    ] == ["pve1"]
    assert seen["gpu_used"] == {"pve1": 1}


# ---------------------------------------------------------------------------
# M-338 / M-554：逐 mapping 與 vGPU 規格選點
# ---------------------------------------------------------------------------


def _db_request_with_gpu(**overrides):
    values = dict(
        id=__import__("uuid").uuid4(),
        resource_type="vm",
        cores=1,
        memory=1024,
        disk_size=20,
        rootfs_size=None,
        ostemplate=None,
        template_id=None,
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
        placement_group_id=None,
        start_at=T0,
        end_at=T0 + timedelta(hours=2),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_to_placement_request_carries_gpu_profile_and_window() -> None:
    request = placement_support.to_placement_request(_db_request_with_gpu())
    # 規格與時段是 PlacementRequest 的正式欄位，不靠子類別攜帶
    assert type(request) is PlacementRequest
    assert request.gpu_mapping_id == "gpu-a"
    assert request.gpu_mdev_profile == "nvidia-1436"
    assert request.window_start == T0
    assert request.window_end == T0 + timedelta(hours=2)
    assert request.vm_request_id is not None


def test_allowed_gpu_nodes_filters_by_mdev_profile(monkeypatch) -> None:
    def _counts(mapping_id=None, *, mdev_profile=None):
        if mdev_profile == "nvidia-1436":
            return {"pve-a": 0, "pve-b": 1}
        return {"pve-a": 1, "pve-b": 1}

    monkeypatch.setattr(placement_support.gpu_service, "get_gpu_node_counts", _counts)
    monkeypatch.setattr(
        placement_support, "allowed_template_nodes_for_request", lambda _r: None
    )
    request = placement_support.to_placement_request(_db_request_with_gpu())
    # pve-a 只支援 nvidia-35，指定 nvidia-1436 時不可選
    assert placement_support.allowed_gpu_nodes_for_request(request) == {"pve-b"}
    # 沒指定規格時兩個節點都有容量
    plain = PlacementRequest(resource_type="vm", gpu_mapping_id="gpu-a")
    assert placement_support.allowed_gpu_nodes_for_request(plain) == {"pve-a", "pve-b"}


def _gpu_build_plan(monkeypatch, free_by_node, nodes, *, request=None, free_calls=None):
    # free_by_node 由呼叫端算好傳入（見 placement_service 的逐檢查點計算）；
    # free_calls 保留參數以相容舊呼叫點，不再驗證內部查詢。
    monkeypatch.setattr(
        placement_support.gpu_service,
        "get_gpu_node_counts",
        lambda mapping_id=None, *, mdev_profile=None: {"pve1": 2, "pve2": 1},
    )
    monkeypatch.setattr(
        placement_support, "allowed_template_nodes_for_request", lambda _r: None
    )
    monkeypatch.setattr(
        placement_support, "allowed_affinity_nodes_for_request", lambda **_kw: None
    )
    if request is None:
        request = placement_support.to_placement_request(_db_request_with_gpu())
    tuning = PlacementTuning(
        reassignment_cost=0.15,
        peak_cpu_margin=1.1,
        peak_memory_margin=1.05,
        loadavg_warn_per_core=0.8,
        loadavg_max_per_core=1.5,
        loadavg_penalty_weight=0.9,
        disk_contention_warn_share=0.7,
        disk_contention_high_share=0.9,
        disk_penalty_weight=0.75,
    )
    return placement_support.build_plan(
        session=object(),
        request=request,
        node_capacities=nodes,
        effective_resource_type="vm",
        resource_type_reason="test",
        build_storage_pool_state_fn=lambda *, session, node_names: (
            {name: [] for name in node_names},
            False,
        ),
        get_placement_tuning_fn=lambda *, session: tuning,
        get_overcommit_ratios_fn=lambda session: (1.0, 1.0),
        get_node_priorities_fn=lambda session: {},
        placement_sort_key_fn=placement_support.placement_sort_key,
        gpu_free_by_node=free_by_node,
    )


def test_build_plan_rejects_node_when_specific_mapping_exhausted(monkeypatch) -> None:
    # pve1 總共有 2 個 GPU 槽（gpu-a 與 gpu-b 各一），但 gpu-a 已被佔滿：
    # 只看總量會選 pve1，逐 mapping 檢查要改選 pve2
    nodes = [
        _node("pve1", gpu_count=2, allocatable_gpu_slots=2),
        _node("pve2", gpu_count=1, allocatable_gpu_slots=1),
    ]
    plan = _gpu_build_plan(monkeypatch, {"pve1": 0, "pve2": 1}, nodes)
    assert plan.recommended_node == "pve2"
    assert plan.feasible is True


def test_build_plan_uses_node_with_free_specific_mapping(monkeypatch) -> None:
    nodes = [
        _node("pve1", gpu_count=2, allocatable_gpu_slots=2),
        _node("pve2", gpu_count=1, allocatable_gpu_slots=1),
    ]
    plan = _gpu_build_plan(monkeypatch, {"pve1": 1, "pve2": 0}, nodes)
    assert plan.recommended_node == "pve1"


def test_build_plan_direct_request_with_window_uses_per_mapping_free_slots(
    monkeypatch,
) -> None:
    # 直接組裝的 PlacementRequest 也要帶規格與時段：逐 mapping 檢查不能只
    # 靠申請單轉換的請求，送出檢查與可用時段檢查走的也是直接組裝。
    # 呼叫端把算好的逐節點名額傳入，build_plan 直接用它判斷。
    request = PlacementRequest(
        resource_type="vm",
        cpu_cores=1,
        memory_mb=1024,
        disk_gb=20,
        instance_count=1,
        gpu_required=1,
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
        window_start=T0,
        window_end=T0 + timedelta(hours=2),
    )
    nodes = [
        _node("pve1", gpu_count=2, allocatable_gpu_slots=2),
        _node("pve2", gpu_count=1, allocatable_gpu_slots=1),
    ]
    plan = _gpu_build_plan(
        monkeypatch, {"pve1": 0, "pve2": 1}, nodes, request=request
    )
    assert plan.recommended_node == "pve2"


# ---------------------------------------------------------------------------
# M-555 / L-675：預約扣抵不扣節點 root fs 磁碟、要算 guest 數量
# ---------------------------------------------------------------------------


def test_apply_reserved_requests_counts_guests() -> None:
    baseline = [
        _node(
            "pve1",
            total_cpu_cores=8.0,
            allocatable_cpu_cores=8.0,
            total_memory_bytes=64 * GIB,
            allocatable_memory_bytes=32 * GIB,
            total_disk_bytes=94 * GIB,
            allocatable_disk_bytes=64 * GIB,
            running_resources=15,
            guest_soft_limit=16,
        )
    ]
    reserved = [
        SimpleNamespace(
            vmid=None,
            start_at=T0,
            end_at=T0 + timedelta(hours=1),
            assigned_node="pve1",
            resource_type="vm",
            cores=1,
            memory=1024,
            disk_size=40,
            rootfs_size=None,
            gpu_mapping_id=None,
        )
    ]
    adjusted = placement_support.apply_reserved_requests_to_capacities(
        baseline_capacities=baseline,
        reserved_requests=reserved,
        at_time=T0,
        normalize_datetime_fn=lambda v: v,
        request_capacity_tuple_fn=placement_support.request_capacity_tuple,
    )
    # 這筆預約是一台將來的機器，guest 數量要 +1，達到上限後不可再放
    assert adjusted[0].running_resources == 16
    assert adjusted[0].candidate is False
    assert (
        placement_support.node_can_host_request(
            adjusted[0],
            cores=1.0,
            memory_bytes=GIB,
            disk_bytes=GIB,
            gpu_required=0,
            has_managed_storage=False,
        )
        is False
    )


def test_apply_reserved_requests_keeps_node_disk() -> None:
    # 預約磁碟大於節點 root fs 可用量時，節點層磁碟不能被扣成 0：
    # 客體磁碟只記在受管儲存區，節點層扣磁碟會讓磁碟占比衝到 1.0
    baseline = [
        _node(
            "pve1",
            total_disk_bytes=94 * GIB,
            allocatable_disk_bytes=64 * GIB,
            running_resources=0,
            guest_soft_limit=100,
        )
    ]
    reserved = [
        SimpleNamespace(
            vmid=None,
            start_at=T0,
            end_at=T0 + timedelta(hours=1),
            assigned_node="pve1",
            resource_type="vm",
            cores=1,
            memory=1024,
            disk_size=200,
            rootfs_size=None,
            gpu_mapping_id=None,
        )
    ]
    adjusted = placement_support.apply_reserved_requests_to_capacities(
        baseline_capacities=baseline,
        reserved_requests=reserved,
        at_time=T0,
        normalize_datetime_fn=lambda v: v,
        request_capacity_tuple_fn=placement_support.request_capacity_tuple,
    )
    assert adjusted[0].allocatable_disk_bytes == 64 * GIB
    assert adjusted[0].running_resources == 1


def test_reserve_request_on_capacities_keeps_node_disk() -> None:
    nodes = [_node("pve1", allocatable_disk_bytes=64 * GIB, running_resources=3)]
    placement_support.reserve_request_on_capacities(
        node_capacities=nodes,
        db_request=SimpleNamespace(
            resource_type="vm", cores=1, memory=1024, disk_size=40,
            rootfs_size=None, gpu_mapping_id=None,
        ),
        node_name="pve1",
        request_capacity_tuple_fn=placement_support.request_capacity_tuple,
        refresh_node_candidate_fn=placement_support.refresh_node_candidate,
    )
    assert nodes[0].allocatable_disk_bytes == 64 * GIB
    assert nodes[0].running_resources == 4
