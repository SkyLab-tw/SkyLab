"""Coverage tests for app.ai.pve_log.collector PveToolContext branches."""

from typing import Any

import pytest

from app.ai.pve_log import collector


class _Api:
    """Minimal proxmoxer stand-in: attribute/call chains resolve to a path key."""

    def __init__(self, handlers: dict[str, Any], path: tuple[str, ...] = ()) -> None:
        self._handlers = handlers
        self._path = path

    def __getattr__(self, name: str) -> "_Api":
        if name.startswith("_"):
            raise AttributeError(name)
        return _Api(self._handlers, self._path + (name,))

    def __call__(self, *args: Any) -> "_Api":
        return _Api(self._handlers, self._path + tuple(str(a) for a in args))

    def get(self, **kwargs: Any) -> Any:
        handler = self._handlers["/".join(self._path)]
        if isinstance(handler, Exception):
            raise handler
        return handler(**kwargs) if callable(handler) else handler


@pytest.fixture(autouse=True)
def _fast_settings(monkeypatch):
    monkeypatch.setattr(collector.settings, "collector_retry_attempts", 1)
    monkeypatch.setattr(collector.settings, "collector_retry_backoff", 0)
    monkeypatch.setattr(collector.settings, "collector_max_workers", 2)
    monkeypatch.setattr(collector.settings, "collector_fetch_config", True)
    monkeypatch.setattr(collector.settings, "collector_fetch_lxc_interfaces", True)


_RESOURCES = [
    {"vmid": 101, "name": "vm", "type": "qemu", "node": "pve", "status": "running"},
    {"vmid": 102, "name": "ct", "type": "lxc", "node": "pve", "status": "running"},
    {"vmid": 103, "name": "ct2", "type": "lxc", "node": "pve2", "status": "stopped"},
]


def _vmids(page: dict[str, Any]) -> list[int]:
    """分頁表格這一頁的 vmid。"""
    column = page["columns"].index("vmid")
    return [row[column] for row in page["rows"]]


def _node_names(page: dict[str, Any]) -> list[str]:
    """分頁表格這一頁的節點名稱。"""
    column = page["columns"].index("node")
    return [row[column] for row in page["rows"]]


def test_retry_sleeps_with_backoff(monkeypatch) -> None:
    monkeypatch.setattr(collector.settings, "collector_retry_attempts", 2)
    monkeypatch.setattr(collector.settings, "collector_retry_backoff", 0.5)
    sleeps: list[float] = []
    monkeypatch.setattr(collector.time, "sleep", sleeps.append)
    calls: list[int] = []

    def flaky() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("once")
        return "ok"

    assert collector._retry(flaky) == "ok"
    assert sleeps == [0.5]


def test_cluster_info_counts_standalone_node() -> None:
    api = _Api({"cluster/status": [{"type": "node"}, {"type": "node"}]})
    info = collector._collect_cluster_info(api)
    assert info.node_count == 1
    assert info.is_cluster is False


def test_resource_status_carries_qmp_status_and_lock() -> None:
    # 暫停中的 VM 在 PVE 仍回 status=running，真正的狀態在 qmpstatus，
    # 設定鎖在 lock；兩者都要帶進 ResourceStatus，否則模型看不到。
    api = _Api(
        {
            "nodes/pve/qemu/101/status/current": {
                "status": "running",
                "qmpstatus": "paused",
                "lock": "backup",
                "cpus": 2,
            }
        }
    )
    status = collector._collect_resource_status(api, "pve", 101, "qemu")
    assert status.status == "running"
    assert status.qmp_status == "paused"
    assert status.lock == "backup"

    lxc_api = _Api(
        {"nodes/pve/lxc/102/status/current": {"status": "running", "cpus": 1}}
    )
    lxc_status = collector._collect_resource_status(lxc_api, "pve", 102, "lxc")
    assert lxc_status.qmp_status is None
    assert lxc_status.lock is None


def test_lxc_detail_collects_interfaces_and_tolerates_bad_disk_size() -> None:
    api = _Api(
        {
            "cluster/resources": _RESOURCES,
            "nodes/pve/lxc/102/status/current": {"status": "running", "cpus": 2},
            "nodes/pve/lxc/102/config": {
                "hostname": "ct",
                "rootfs": "local:102/disk.raw,size=abcG",
            },
            "nodes/pve/lxc/102/interfaces": [
                {"name": "eth0", "inet": "10.0.0.2/24"},
                {"inet6": "fe80::1/64"},
            ],
        }
    )
    context = collector.PveToolContext(proxmox=api)
    detail = context.execute("get_resource_detail", {"vmid": "102"})
    assert detail["config"]["disk_size_gb"] is None
    assert detail["config"]["name"] == "ct"
    assert [item["name"] for item in detail["network_interfaces"]] == [
        "eth0",
        "unknown",
    ]
    assert context.errors == []


def test_detail_field_failures_are_recorded(monkeypatch) -> None:
    monkeypatch.setattr(collector.settings, "collector_fetch_config", False)
    api = _Api(
        {
            "cluster/resources": _RESOURCES,
            "nodes/pve/lxc/102/status/current": OSError("status down"),
            "nodes/pve/lxc/102/interfaces": OSError("iface down"),
        }
    )
    context = collector.PveToolContext(proxmox=api)
    detail = context.execute("get_resource_detail", {"vmid": 102})
    assert detail["status"] is None
    assert detail["config"] is None
    assert detail["network_interfaces"] == []
    assert len(context.errors) == 2


def test_resource_filters_and_lookup_errors() -> None:
    context = collector.PveToolContext(proxmox=_Api({"cluster/resources": _RESOURCES}))
    by_node = context.execute("get_resources", {"node": "pve2"})
    assert _vmids(by_node) == [103]
    by_status = context.execute("get_resources", {"status": "running"})
    assert _vmids(by_status) == [101, 102]
    scoped = context.execute("get_resources", {}, allowed_vmids={101})
    assert _vmids(scoped) == [101]
    assert scoped["total"] == 1

    assert "vmid" in context.execute("get_resource_detail", {"vmid": "abc"})["error"]
    assert "vmid" in context.execute("get_resource_detail", {})["error"]
    assert context.execute("get_resource_detail", {"vmid": 101}, allowed_vmids={102})[
        "error"
    ]
    assert context.execute("get_resource_detail", {"vmid": 999})["error"]
    assert context.execute("no_such_tool", {})["error"]


def test_multi_connection_failures_are_partial(monkeypatch) -> None:
    good = _Api(
        {
            "nodes": [{"node": "pve", "status": "online"}],
            "nodes/pve/storage": OSError("storage down"),
            "cluster/resources": OSError("resources down"),
        }
    )
    bad = _Api(
        {
            "nodes": OSError("nodes down"),
            "cluster/resources": OSError("resources down"),
        }
    )
    clients = {1: good, 2: bad}
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [1, 2])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda cid: clients[cid])
    context = collector.PveToolContext()

    nodes = context.execute("get_nodes", {})
    assert _node_names(nodes) == ["pve"]
    assert any("連線 2 節點清單" in item for item in context.errors)

    ghost = context.execute("get_storage", {"node": "ghost"})
    assert (ghost["total"], ghost["rows"]) == (0, [])
    failed = context.execute("get_storage", {"node": "pve"})
    assert (failed["total"], failed["rows"]) == (0, [])
    assert any("節點 pve 儲存空間" in item for item in context.errors)

    detail = context.execute("get_resource_detail", {"vmid": 101})
    assert "無法取得" in detail["error"]
    assert any("連線 1 cluster.resources" in item for item in context.errors)


def test_default_connection_failures_use_generic_labels(monkeypatch) -> None:
    broken = _Api(
        {
            "nodes": OSError("nodes down"),
            "cluster/resources": OSError("resources down"),
        }
    )
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda *_a: broken)
    context = collector.PveToolContext()
    assert _node_names(context.execute("get_nodes", {})) == []
    resources = context.execute("get_resources", {})
    assert (resources["total"], resources["rows"]) == (0, [])
    assert resources["by_status"] == {}
    assert any(item.startswith("節點清單") for item in context.errors)
    assert any(item.startswith("cluster.resources") for item in context.errors)


def test_client_for_unknown_node_is_resolved_and_cached(monkeypatch) -> None:
    resolved: list[str] = []
    api = _Api({})

    def for_node(node: str) -> _Api:
        resolved.append(node)
        return api

    monkeypatch.setattr(collector, "get_proxmox_api_for_node", for_node)
    context = collector.PveToolContext()
    assert context._client_for_node("pve9") is api
    assert context._client_for_node("pve9") is api
    assert resolved == ["pve9"]


# ── 儲存空間的 enabled 欄位 ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        # PVE 停用儲存時回 enabled=0、active=0，不能誤報為啟用
        ({"enabled": 0, "active": 0}, False),
        ({"enabled": 0, "disable": 0}, False),
        ({"enabled": "0"}, False),
        # 有 enabled 時以它為準，不被 disable 覆蓋
        ({"enabled": 1, "disable": 1}, True),
        ({"enabled": 1}, True),
        # 沒有 enabled 時才退回 disable（設定檔欄位）
        ({"disable": 1}, False),
        ({"disable": 0}, True),
        ({}, True),
    ],
)
def test_storage_enabled_prefers_enabled_over_disable(item, expected) -> None:
    api = _Api(
        {
            "nodes/pve/storage": [
                {
                    "storage": "nfs",
                    "type": "nfs",
                    "content": "",
                    "avail": 0,
                    "used": 0,
                    "total": 1,
                    **item,
                }
            ]
        }
    )
    storages = collector._collect_storages_for_node(api, "pve")
    assert storages[0].enabled is expected


# ── 開機磁碟不一定是 scsi0，容量不一定以 G 為單位 ────────────────────


def _config_for(config: dict[str, Any], resource_type: str = "qemu") -> Any:
    if resource_type == "qemu":
        api = _Api({"nodes/pve/qemu/101/config": config})
        return collector._collect_resource_config(api, "pve", 101, "qemu")
    api = _Api({"nodes/pve/lxc/102/config": config})
    return collector._collect_resource_config(api, "pve", 102, "lxc")


@pytest.mark.parametrize(
    ("config", "expected_disk_info", "expected_size_gb"),
    [
        # 只掛 virtio0
        (
            {"virtio0": "local:101/vm-101-disk-0,size=32G"},
            "local:101/vm-101-disk-0,size=32G",
            32,
        ),
        # bootdisk 指定 virtio0，即使 scsi0 也在
        (
            {
                "bootdisk": "virtio0",
                "scsi0": "local:101/vm-101-disk-0,size=10G",
                "virtio0": "local:101/vm-101-disk-1,size=20G",
            },
            "local:101/vm-101-disk-1,size=20G",
            20,
        ),
        # boot 順序的第一顆磁碟
        (
            {
                "boot": "order=virtio0;net0",
                "scsi0": "local:101/vm-101-disk-0,size=10G",
                "virtio0": "local:101/vm-101-disk-1,size=20G",
            },
            "local:101/vm-101-disk-1,size=20G",
            20,
        ),
        # boot 與 bootdisk 同時存在且不同時以 boot 順序為準
        (
            {
                "boot": "order=scsi0;virtio0",
                "bootdisk": "virtio0",
                "scsi0": "local:101/vm-101-disk-0,size=10G",
                "virtio0": "local:101/vm-101-disk-1,size=20G",
            },
            "local:101/vm-101-disk-0,size=10G",
            10,
        ),
        # scsi0 是光碟機時略過，取後面的實體磁碟
        (
            {
                "scsi0": "local:iso/debian.iso,media=cdrom",
                "virtio0": "local:101/vm-101-disk-0,size=32G",
            },
            "local:101/vm-101-disk-0,size=32G",
            32,
        ),
        # 只有 scsi1
        (
            {"scsi1": "local:101/vm-101-disk-0,size=16G"},
            "local:101/vm-101-disk-0,size=16G",
            16,
        ),
        # T／M／K 單位換算
        (
            {"sata0": "local:101/vm-101-disk-0,size=1T"},
            "local:101/vm-101-disk-0,size=1T",
            1024,
        ),
        (
            {"ide0": "local:101/vm-101-disk-0,size=2048M"},
            "local:101/vm-101-disk-0,size=2048M",
            2,
        ),
        (
            {"scsi0": "local:101/vm-101-disk-0,size=512M"},
            "local:101/vm-101-disk-0,size=512M",
            1,
        ),
        (
            {"scsi0": "local:101/vm-101-disk-0,size=1073741824K"},
            "local:101/vm-101-disk-0,size=1073741824K",
            1024,
        ),
        # 小數 G 向上取整
        (
            {"scsi0": "local:101/vm-101-disk-0,size=1.5G"},
            "local:101/vm-101-disk-0,size=1.5G",
            2,
        ),
        # 沒有 size= 時仍回傳原始設定，容量為 None
        (
            {"virtio0": "local:101/vm-101-disk-0"},
            "local:101/vm-101-disk-0",
            None,
        ),
        # 沒有任何磁碟
        ({"name": "no-disk"}, None, None),
    ],
)
def test_qemu_config_finds_boot_disk_and_parses_size(
    config, expected_disk_info, expected_size_gb
) -> None:
    result = _config_for(config)
    assert result.disk_info == expected_disk_info
    assert result.disk_size_gb == expected_size_gb


def test_lxc_config_still_reads_rootfs_size() -> None:
    result = _config_for(
        {"hostname": "ct", "rootfs": "local:102/vm-102-disk-0,size=8G"}, "lxc"
    )
    assert result.disk_info == "local:102/vm-102-disk-0,size=8G"
    assert result.disk_size_gb == 8


# ── QEMU 的 cores 是每個 socket 的核心數，總數要乘 sockets ─────────


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        # sockets=2、cores=4 → 總共 8 核，與 summary／status 的總數一致
        ({"sockets": 2, "cores": 4}, 8),
        ({"sockets": 1, "cores": 4}, 4),
        # 缺 sockets 時視為 1
        ({"cores": 3}, 3),
        # sockets 無效（0）時視為 1，而不是算成 0 核
        ({"sockets": 0, "cores": 2}, 2),
        # 只有 sockets、沒有 cores 時，PVE 的 cores 預設是 1，
        # 總數是 1 × sockets，不能退回 cpus 而算成沒有核心數
        ({"sockets": 4}, 4),
        ({"sockets": 4, "cpus": 6}, 4),
        # 沒有 cores 也沒有 sockets 時退回 cpus
        ({"cpus": 6}, 6),
        ({"name": "no-cpu"}, None),
    ],
)
def test_qemu_config_cpu_cores_multiplies_sockets(config, expected) -> None:
    assert _config_for(config).cpu_cores == expected


def test_lxc_config_cpu_cores_uses_cpus_without_sockets() -> None:
    # LXC 的 cpus 本來就是總數，即使設定檔帶 sockets 也不乘。
    result = _config_for({"hostname": "ct", "cpus": 3, "sockets": 2}, "lxc")
    assert result.cpu_cores == 3


# ── 合併 quorate 只看叢集連線，單機不代表失去 quorum ──────────────


def _cluster_info(*, is_cluster: bool, quorate: bool, node_count: int, name=None):
    return collector.ClusterInfo(
        cluster_name=name,
        is_cluster=is_cluster,
        node_count=node_count,
        quorate=quorate,
        cluster_version=None,
    )


def test_merge_cluster_infos_ignores_standalone_for_quorate() -> None:
    merged = collector._merge_cluster_infos(
        [
            _cluster_info(is_cluster=True, quorate=True, node_count=3, name="prod"),
            _cluster_info(is_cluster=False, quorate=False, node_count=1),
        ]
    )
    assert merged.is_cluster is True
    assert merged.quorate is True
    assert merged.node_count == 4
    assert merged.cluster_name == "prod"


def test_merge_cluster_infos_still_reports_cluster_without_quorum() -> None:
    merged = collector._merge_cluster_infos(
        [
            _cluster_info(is_cluster=True, quorate=False, node_count=3, name="prod"),
            _cluster_info(is_cluster=False, quorate=False, node_count=1),
        ]
    )
    assert merged.quorate is False


def test_merge_cluster_infos_all_standalone_is_not_a_cluster() -> None:
    merged = collector._merge_cluster_infos(
        [
            _cluster_info(is_cluster=False, quorate=False, node_count=1),
            _cluster_info(is_cluster=False, quorate=False, node_count=1),
        ]
    )
    assert merged.is_cluster is False
    assert merged.quorate is False
    assert merged.node_count == 2


def test_get_cluster_lists_each_connection_and_marks_standalone_quorate(
    monkeypatch,
) -> None:
    cluster_api = _Api(
        {
            "cluster/status": [
                {"type": "cluster", "name": "prod", "nodes": 3, "quorate": 1},
                {"type": "node"},
            ]
        }
    )
    standalone_api = _Api({"cluster/status": [{"type": "node"}]})
    clients = {1: cluster_api, 2: standalone_api}
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [1, 2])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda cid: clients[cid])

    context = collector.PveToolContext()
    result = context.execute("get_cluster", {})
    assert result["is_cluster"] is True
    assert result["quorate"] is True
    assert result["node_count"] == 4
    connections = {item["connection_id"]: item for item in result["connections"]}
    assert connections[1]["cluster_name"] == "prod"
    assert connections[1]["quorate"] is True
    assert connections[1]["node_count"] == 3
    # 單機沒有 quorum 概念，逐連線明細以 null 表示，不可讀成失去 quorum。
    assert connections[2]["is_cluster"] is False
    assert connections[2]["quorate"] is None


# ── 跨連線同號 VMID 不可取第一筆，明細快取要分節點 ─────────────────


def _duplicate_vmid_api(node: str, status: str, cores: int) -> _Api:
    return _Api(
        {
            "cluster/resources": [
                {
                    "vmid": 100,
                    "name": f"vm-{node}",
                    "type": "qemu",
                    "node": node,
                    "status": status,
                }
            ],
            f"nodes/{node}/qemu/100/status/current": {"status": status, "cpus": 2},
            f"nodes/{node}/qemu/100/config": {
                "name": f"vm-{node}",
                "cores": cores,
                "sockets": 1,
            },
        }
    )


def test_duplicate_vmid_across_connections_is_not_guessed(monkeypatch) -> None:
    clients = {
        1: _duplicate_vmid_api("pve-a", "stopped", 2),
        2: _duplicate_vmid_api("pve-b", "running", 4),
    }
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [1, 2])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda cid: clients[cid])
    context = collector.PveToolContext()

    ambiguous = context.execute("get_resource_detail", {"vmid": 100})
    assert "error" in ambiguous
    assert "pve-a" in ambiguous["error"]
    assert "pve-b" in ambiguous["error"]
    assert "summary" not in ambiguous
    # 機器可讀的同號標記與候選清單，供 Guest 診斷判斷並說明原因
    assert ambiguous["error_code"] == "vmidAmbiguous"
    assert [item["node"] for item in ambiguous["candidates"]] == [
        "pve-a",
        "pve-b",
    ]

    # 用 node 指定後，各自取回自己的狀態與設定，不互相蓋掉。
    first = context.execute("get_resource_detail", {"vmid": 100, "node": "pve-a"})
    assert first["summary"]["node"] == "pve-a"
    assert first["status"]["status"] == "stopped"
    assert first["config"]["name"] == "vm-pve-a"
    assert first["config"]["cpu_cores"] == 2

    second = context.execute("get_resource_detail", {"vmid": 100, "node": "pve-b"})
    assert second["summary"]["node"] == "pve-b"
    assert second["status"]["status"] == "running"
    assert second["config"]["name"] == "vm-pve-b"
    assert second["config"]["cpu_cores"] == 4

    # 快取分節點：再查第一台仍是第一台的資料。
    again = context.execute("get_resource_detail", {"vmid": 100, "node": "pve-a"})
    assert again["status"]["status"] == "stopped"
    assert again["config"]["name"] == "vm-pve-a"
    assert context.errors == []
