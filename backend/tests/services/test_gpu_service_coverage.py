"""補齊 app/services/proxmox/gpu_service.py 的分支覆蓋（PVE API 一律以假物件替換）。"""

from types import SimpleNamespace

import pytest

from app.exceptions import BadRequestError, ConflictError, NotFoundError, ProxmoxError
from app.schemas.gpu import GPUDeviceMap, GPUUsageInfo
from app.services import proxmox as proxmox_pkg
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_service import MdevProfile


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch):
    monkeypatch.setattr(gpu_service, "_mdev_profile_catalog", {})
    monkeypatch.setattr(gpu_service, "_mdev_types_cache", {})
    monkeypatch.setattr(gpu_service, "_gpu_node_counts_cache", {})
    monkeypatch.setattr(gpu_service._usage_map_cache, "entry", None)


def _clients(*keys):
    return lambda: iter([(k, f"client-{k}") for k in keys])


# ---------------------------------------------------------------------------
# package __getattr__
# ---------------------------------------------------------------------------


def test_package_getattr_unknown_name_raises() -> None:
    with pytest.raises(AttributeError):
        proxmox_pkg.__getattr__("does_not_exist")
    assert proxmox_pkg.__getattr__("gpu_service") is gpu_service


# ---------------------------------------------------------------------------
# _get_managed_vmids
# ---------------------------------------------------------------------------


class _FakeExec:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


def test_get_managed_vmids_db_error_returns_empty(monkeypatch) -> None:
    class _Boom:
        def __init__(self, _engine):
            raise RuntimeError("db down")

    monkeypatch.setattr(gpu_service, "Session", _Boom)
    assert gpu_service._get_managed_vmids() == set()


def test_get_managed_vmids_includes_trashed(monkeypatch) -> None:
    """回收桶裡的機器仍掛著顯卡，managed 集合不可漏掉它們。"""
    captured: dict[str, object] = {}

    class _Session:
        def __init__(self, _engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def exec(self, stmt):
            captured["stmt"] = stmt
            return _FakeExec([101])

    monkeypatch.setattr(gpu_service, "Session", _Session)
    assert gpu_service._get_managed_vmids() == {101}
    assert captured["stmt"]._execution_options.get("include_trashed") is True


# ---------------------------------------------------------------------------
# 純解析函式
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "vram", "vram_mb"),
    [
        ("Tesla 512MB", "512 MB", 512),
        ("Card 8192MB", "8 GB", 8192),
        ("Card 1536MiB", "1.5 GB", 1536),
        ("RTX 24GB", "24 GB", 24 * 1024),
        ("no memory", "", 0),
    ],
)
def test_extract_gpu_info_units(text, vram, vram_mb) -> None:
    model, got_vram, got_mb = gpu_service._extract_gpu_info(text, "id")
    assert model == text
    assert got_vram == vram
    assert got_mb == vram_mb


def test_count_physical_gpus_skips_blank_paths_and_empty_list() -> None:
    assert gpu_service._count_physical_gpus([]) == (0, False)
    maps = [
        GPUDeviceMap(node="n", path="  "),
        GPUDeviceMap(node="n", path="0000:15:00.1"),
        GPUDeviceMap(node="n", path="0000:15:00.2"),
    ]
    assert gpu_service._count_physical_gpus(maps) == (1, True)
    only_blank = [GPUDeviceMap(node="n", path="")]
    assert gpu_service._count_physical_gpus(only_blank) == (1, False)


def test_parse_vram_from_profile_text_gb_fallback() -> None:
    assert gpu_service._parse_vram_from_profile_text("card with 8 GB") == 8 * 1024
    assert gpu_service._parse_vram_from_profile_text("nothing") == 0


def test_parse_mdev_entry_bad_max_instances() -> None:
    profile = gpu_service._parse_mdev_entry(
        {"name": "X-2Q", "description": "max-instances=lots\nframebuffer-size=2048"}
    )
    assert profile.max_instances == 0
    assert profile.vram_mb == 2048


# ---------------------------------------------------------------------------
# mdev 探測
# ---------------------------------------------------------------------------


def test_fetch_mdev_types_success_updates_catalog(monkeypatch) -> None:
    monkeypatch.setattr(
        gpu_service,
        "list_pci_mdev_types",
        lambda node, path: [
            {"type": "nvidia-1", "name": "A-4C", "description": "max-instances=8"},
            {"type": "", "name": "ignored"},
        ],
    )
    result = gpu_service._fetch_mdev_types("pve1", "0000:01:00.0")
    assert set(result) == {"nvidia-1"}
    assert result["nvidia-1"].vram_mb == 4096
    # _fetch 只知道節點與位址，寫入位址鍵的裝置目錄
    assert "nvidia-1" in gpu_service._mdev_profile_catalog[("pve1", "0000:01:00.0")]


def test_fetch_mdev_types_whole_device_probes_function_zero(monkeypatch) -> None:
    calls = []

    def fake_list(node, path):
        calls.append((node, path))
        return [
            {"type": "nvidia-1", "name": "A-4C", "description": "max-instances=8"}
        ]

    monkeypatch.setattr(gpu_service, "list_pci_mdev_types", fake_list)
    result = gpu_service._fetch_mdev_types("pve1", "0000:01:00")
    assert calls == [("pve1", "0000:01:00.0")]
    assert set(result) == {"nvidia-1"}


def test_fetch_mdev_types_multi_path_does_not_probe(monkeypatch) -> None:
    def boom(node, path):
        raise AssertionError("multi-path devices must not be probed")

    monkeypatch.setattr(gpu_service, "list_pci_mdev_types", boom)
    assert gpu_service._fetch_mdev_types("pve1", "0000:01:00;0000:01:01.0") == {}


def test_prefetch_mdev_types_parallel_and_single(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(
        gpu_service, "_get_mdev_types", lambda node, path: seen.append((node, path))
    )
    # 單一目標直接返回，不送任何請求
    gpu_service._prefetch_mdev_types([[GPUDeviceMap(node="n", path="p1")], []])
    assert seen == []
    gpu_service._prefetch_mdev_types(
        [
            [GPUDeviceMap(node="n", path="p1")],
            [GPUDeviceMap(node="n", path="p2")],
            [GPUDeviceMap(node="", path="p3")],
        ]
    )
    assert sorted(seen) == [("n", "p1"), ("n", "p2")]


# ---------------------------------------------------------------------------
# _resolve_vram_for_mapping 剩餘分支
# ---------------------------------------------------------------------------


def _maps(count=4):
    return [GPUDeviceMap(node="pve1", path=f"0000:15:00.{i}") for i in range(count)]


def test_resolve_single_used_type_without_vram_drops_display(monkeypatch) -> None:
    monkeypatch.setattr(
        gpu_service, "_get_mdev_types", lambda n, p: {"x": MdevProfile("X", 0, 0)}
    )
    used = [GPUUsageInfo(vmid=1, mdev_type="x", status="running")]
    info = gpu_service._resolve_vram_for_mapping(_maps(), 1, "", "gpu", used)
    assert info.mdev_profile == ""
    assert info.used_vram_known is False
    assert info.total_vram_mb == 0
    assert info.instance_capacity == 0


def test_resolve_display_profile_without_max_instances(monkeypatch) -> None:
    monkeypatch.setattr(
        gpu_service, "_get_mdev_types", lambda n, p: {"x": MdevProfile("X", 2048, 0)}
    )
    info = gpu_service._resolve_vram_for_mapping(_maps(), 2, "", "gpu", [])
    assert info.total_vram_mb == 4096
    assert info.per_instance_vram_mb == 2048
    assert info.instance_capacity == 0


# ---------------------------------------------------------------------------
# list_gpu_mappings / _build_mapping_detail
# ---------------------------------------------------------------------------


def test_list_gpu_mappings_builds_details(monkeypatch) -> None:
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a", "b"))
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: [1, 2])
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
            SimpleNamespace(name="pve1", connection_id=1, enabled=True),
            SimpleNamespace(name="pve2", connection_id=1, enabled=True),
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "get_proxmox_api",
        lambda key: "client-a" if key == 1 else "client-b",
        raising=False,
    )

    def list_maps(proxmox):
        if proxmox == "client-b":
            return []
        return [
            {
                "id": "mixed",
                "description": "H200",
                "map": [f"node=pve1,path=0000:15:00.{i}" for i in range(8)],
            },
            {
                "id": "pass",
                "description": "RTX 24GB",
                "map": ["node=pve2,path=0000:01:00.0", "node=pve2,path=0000:02:00.0"],
            },
        ]

    small = MdevProfile("H200-4C", 4096, 32)
    big = MdevProfile("H200-8C", 8192, 16)

    def mdev_types(node, path):
        return {"s": small, "b": big} if node == "pve1" else {}

    monkeypatch.setattr(gpu_service, "list_pci_mappings", list_maps)
    monkeypatch.setattr(gpu_service, "_get_mdev_types", mdev_types)
    monkeypatch.setattr(
        gpu_service,
        "_build_usage_map",
        lambda: {
            "mixed": [
                GPUUsageInfo(vmid=1, mdev_type="s", status="running"),
                GPUUsageInfo(vmid=2, mdev_type="b", status="running"),
            ],
            "pass": [GPUUsageInfo(vmid=3, status="running")],
        },
    )
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: {1, 3})

    details = {d.id: d for d in gpu_service.list_gpu_mappings()}

    mixed = details["mixed"]
    assert mixed.has_mdev is True
    # 混合 profile：available 由剩餘 VRAM ÷ 最小 profile 推得，且受空 VF 數限制
    assert mixed.available_count == 6
    assert mixed.capacity_count == 8
    assert [u.vmid for u in mixed.used_by] == [1]

    passthrough = details["pass"]
    assert passthrough.has_mdev is False
    assert passthrough.capacity_count == 2
    assert passthrough.available_count == 1
    assert passthrough.total_vram_mb == 2 * 24 * 1024


# ---------------------------------------------------------------------------
# get_gpu_node_counts
# ---------------------------------------------------------------------------


def test_get_gpu_node_counts_probe_failure_is_zero_and_skips_blank_nodes(monkeypatch) -> None:
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a", "b"))
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: ["a", "b"])

    def list_maps(proxmox):
        if proxmox == "client-a":
            raise RuntimeError("down")
        return [
            {
                "id": "g",
                "map": [
                    "node=pve1,path=0000:01:00.0",
                    "path=0000:02:00.0",
                ],
            }
        ]

    monkeypatch.setattr(gpu_service, "list_pci_mappings", list_maps)
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda n, p: None)
    assert gpu_service.get_gpu_node_counts() == {"pve1": 0}
    # 部分連線失敗時不可把缺一塊的結果寫進快取，下一次要再查一次。
    assert gpu_service._gpu_node_counts_cache == {}


def test_get_gpu_node_counts_all_connections_down_raises_for_mapping(
    monkeypatch, caplog
) -> None:
    """指定 mapping 時全部連線讀不到：無法證明 mapping 不存在，要拋錯而非回空。"""
    import logging

    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a", "b"))
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: ["a", "b"])

    def list_maps(_proxmox):
        raise RuntimeError("timeout")

    monkeypatch.setattr(gpu_service, "list_pci_mappings", list_maps)
    with caplog.at_level(logging.ERROR, logger=gpu_service.__name__):
        with pytest.raises(ProxmoxError, match="timeout"):
            gpu_service.get_gpu_node_counts(mapping_id="g")
    assert any("timeout" in record.getMessage() for record in caplog.records)
    assert gpu_service._gpu_node_counts_cache == {}


def test_get_gpu_node_counts_all_connections_down_returns_empty_without_mapping(
    monkeypatch, caplog
) -> None:
    """不指定 mapping 時全部讀不到仍回空字典供選節點用，但要記 ERROR 並不寫快取。"""
    import logging

    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a"))
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: ["a"])

    def list_maps(_proxmox):
        raise RuntimeError("no quorum")

    monkeypatch.setattr(gpu_service, "list_pci_mappings", list_maps)
    with caplog.at_level(logging.ERROR, logger=gpu_service.__name__):
        assert gpu_service.get_gpu_node_counts() == {}
    assert any("no quorum" in record.getMessage() for record in caplog.records)
    assert gpu_service._gpu_node_counts_cache == {}


def test_get_gpu_node_counts_unyielded_connections_count_as_failures(monkeypatch) -> None:
    """連不上而被 iter_connection_clients 略過的連線，要算成讀取失敗。"""
    from app.infrastructure.proxmox import operations

    monkeypatch.setattr(operations, "_connection_keys", lambda: [1, 2])

    def _down(_key):
        raise ProxmoxError("connection refused")

    monkeypatch.setattr(operations, "get_proxmox_api", _down)

    with pytest.raises(ProxmoxError):
        gpu_service.get_gpu_node_counts(mapping_id="g")
    assert gpu_service._gpu_node_counts_cache == {}


def test_get_gpu_node_counts_partial_unreadable_raises_for_mapping(monkeypatch) -> None:
    """只有一條連線連得上、清單裡又沒有這張卡時，另一條讀不到就不能判不存在。"""
    from app.infrastructure.proxmox import operations

    monkeypatch.setattr(operations, "_connection_keys", lambda: [1, 2])

    def _api(key):
        if key == 2:
            raise ProxmoxError("connection refused")
        return "client-1"

    monkeypatch.setattr(operations, "get_proxmox_api", _api)
    monkeypatch.setattr(
        gpu_service,
        "list_pci_mappings",
        lambda _proxmox: [{"id": "other", "map": ["node=pve1,path=0000:01:00.0"]}],
    )

    with pytest.raises(ProxmoxError):
        gpu_service.get_gpu_node_counts(mapping_id="g")
    assert gpu_service._gpu_node_counts_cache == {}


# ---------------------------------------------------------------------------
# create / delete
# ---------------------------------------------------------------------------


def test_create_gpu_mapping_requires_explicit_scope(monkeypatch) -> None:
    with pytest.raises(BadRequestError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu0", map_entries=["path=0000:01:00.0"]
        )


@pytest.mark.parametrize("key", ["iommugroup", "iommu_group"])
def test_create_gpu_mapping_bad_iommu_group_is_bad_request(monkeypatch, key) -> None:
    _deleted, created = _install_mapping_admin_world(monkeypatch, mappings={})
    with pytest.raises(BadRequestError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu0",
            node="pve-a",
            map_entries=[f"node=pve-a,path=0000:01:00.0,{key}=abc"],
        )
    assert created == []


def test_mapping_scope_rejects_disabled_connection_and_node(monkeypatch) -> None:
    _deleted, created = _install_mapping_admin_world(monkeypatch, mappings={})
    connections = [
        SimpleNamespace(id=1, enabled=False, is_default=True, name="disabled"),
        SimpleNamespace(id=2, enabled=True, is_default=False, name="enabled"),
    ]
    nodes = [
        SimpleNamespace(name="pve-a", connection_id=1, enabled=True),
        SimpleNamespace(name="pve-b", connection_id=2, enabled=True),
    ]
    monkeypatch.setattr(
        gpu_service, "_mapping_connection_records", lambda: connections, raising=False
    )
    monkeypatch.setattr(
        gpu_service, "_mapping_node_records", lambda: nodes, raising=False
    )

    with pytest.raises(ProxmoxError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu-new",
            connection_id=1,
            map_entries=["node=pve-a,path=0000:01:00.0"],
        )
    assert created == []


def test_mapping_scope_rejects_disabled_node(monkeypatch) -> None:
    _install_mapping_admin_world(monkeypatch, mappings={})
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
            SimpleNamespace(name="pve-a", connection_id=1, enabled=False),
            SimpleNamespace(name="pve-b", connection_id=2, enabled=True),
        ],
    )

    with pytest.raises(BadRequestError):
        gpu_service.get_gpu_mapping("gpu0", node="pve-a")


def _disable_third_mapping_connection(monkeypatch) -> None:
    monkeypatch.setattr(
        gpu_service,
        "_mapping_connection_records",
        lambda: [
            SimpleNamespace(id=1, enabled=True, is_default=True, name="a"),
            SimpleNamespace(id=2, enabled=True, is_default=False, name="b"),
            SimpleNamespace(id=3, enabled=False, is_default=False, name="c"),
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name="pve-a", connection_id=1, enabled=True),
            SimpleNamespace(name="pve-b", connection_id=2, enabled=True),
            SimpleNamespace(name="pve-c", connection_id=3, enabled=True),
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "get_proxmox_api",
        lambda key: {1: "client-a", 2: "client-b", 3: "client-c"}[key],
        raising=False,
    )


def test_disabled_registered_connection_duplicate_mapping_blocks_delete(
    monkeypatch,
) -> None:
    mapping = {"id": "gpu0", "map": ["node=pve-a,path=0000:01:00.0"]}
    deleted, _created = _install_mapping_admin_world(
        monkeypatch,
        mappings={"client-a": mapping, "client-c": mapping},
    )
    _disable_third_mapping_connection(monkeypatch)

    with pytest.raises(ConflictError):
        gpu_service.delete_gpu_mapping("gpu0", connection_id=1)
    assert deleted == []


def test_disabled_registered_connection_mapping_blocks_create(monkeypatch) -> None:
    mapping = {"id": "gpu0", "map": ["node=pve-c,path=0000:03:00.0"]}
    _deleted, created = _install_mapping_admin_world(
        monkeypatch, mappings={"client-c": mapping}
    )
    _disable_third_mapping_connection(monkeypatch)

    with pytest.raises(ConflictError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu0",
            connection_id=1,
            map_entries=["node=pve-a,path=0000:01:00.0"],
        )
    assert created == []


def test_legacy_null_node_uses_default_connection_scope(monkeypatch) -> None:
    mapping = {
        "id": "gpu0",
        "map": ["node=legacy,path=0000:01:00.0"],
    }
    _install_mapping_admin_world(monkeypatch, mappings={"client-a": mapping})
    connections = [
        SimpleNamespace(id=1, enabled=True, is_default=True, name="default"),
        SimpleNamespace(id=2, enabled=True, is_default=False, name="other"),
    ]
    nodes = [
        SimpleNamespace(name="legacy", connection_id=None, enabled=True),
        SimpleNamespace(name="pve-b", connection_id=2, enabled=True),
    ]
    monkeypatch.setattr(
        gpu_service, "_mapping_connection_records", lambda: connections, raising=False
    )
    monkeypatch.setattr(
        gpu_service, "_mapping_node_records", lambda: nodes, raising=False
    )
    monkeypatch.setattr(
        gpu_service, "get_connection_id_for_node", lambda node: None
    )
    monkeypatch.setattr(
        gpu_service,
        "get_nodes_for_connection",
        lambda key: {"legacy"} if key is None else {"pve-b"},
    )
    monkeypatch.setattr(
        gpu_service, "get_proxmox_api_for_node", lambda _node: "client-a"
    )

    detail = gpu_service.get_gpu_mapping("gpu0", node="legacy")
    assert detail.id == "gpu0"


def test_create_gpu_mapping_failure_wrapped(monkeypatch) -> None:
    _install_mapping_admin_world(monkeypatch, mappings={})

    def boom(proxmox, **kw):
        raise RuntimeError("pve says no")

    monkeypatch.setattr(gpu_service, "create_pci_mapping", boom)
    with pytest.raises(ProxmoxError, match="pve says no"):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu0",
            node="pve-a",
            map_entries=["node=pve-a,path=0000:01:00.0"],
        )


def test_delete_gpu_mapping_invalid_id() -> None:
    with pytest.raises(NotFoundError):
        gpu_service.delete_gpu_mapping("bad/id")


def test_delete_gpu_mapping_success_and_failure(monkeypatch) -> None:
    deleted, _created = _install_mapping_admin_world(
        monkeypatch, mappings={"client-b": {"id": "gpu0"}}
    )
    gpu_service.delete_gpu_mapping("gpu0", node="pve-b")
    assert deleted == ["client-b"]

    def boom(proxmox, mid):
        raise RuntimeError("locked")

    monkeypatch.setattr(gpu_service, "delete_pci_mapping", boom)
    with pytest.raises(ProxmoxError, match="locked"):
        gpu_service.delete_gpu_mapping("gpu0", node="pve-b")


# ---------------------------------------------------------------------------
# _scan_usage_map / _build_usage_map
# ---------------------------------------------------------------------------


def _install_mapping_admin_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mappings: dict[str, dict],
    unavailable: set[str] | None = None,
):
    unavailable = unavailable or set()
    clients = {"client-a": "client-a", "client-b": "client-b"}
    connection_by_node = {"pve-a": 1, "pve-b": 2}
    nodes_by_connection = {1: {"pve-a"}, 2: {"pve-b"}}
    client_by_connection = {1: "client-a", 2: "client-b"}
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
    deleted: list[str] = []
    created: list[str] = []

    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: [1, 2])
    monkeypatch.setattr(
        gpu_service, "get_proxmox_api", lambda key: client_by_connection[key], raising=False
    )
    monkeypatch.setattr(
        gpu_service,
        "get_proxmox_api_for_node",
        lambda node: client_by_connection[connection_by_node[node]],
    )
    monkeypatch.setattr(
        gpu_service, "get_connection_id_for_node", lambda node: connection_by_node[node]
    )
    monkeypatch.setattr(
        gpu_service, "get_nodes_for_connection", lambda key: nodes_by_connection[key]
    )
    monkeypatch.setattr(
        gpu_service,
        "iter_connection_clients",
        lambda: iter([(1, "client-a"), (2, "client-b")]),
    )

    def list_mappings(client):
        # GET /cluster/mapping/pci: every entry has its id, type and digest
        if client in unavailable:
            raise RuntimeError("connection down")
        mapping = mappings.get(client)
        if mapping is None:
            return []
        return [{"type": "pci", "digest": "0c4a6d5b7f2e", **mapping}]

    monkeypatch.setattr(gpu_service, "list_pci_mappings", list_mappings)
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {})
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(
        gpu_service,
        "_build_mapping_detail",
        lambda **kwargs: SimpleNamespace(id=kwargs["mapping_id"]),
    )
    monkeypatch.setattr(
        gpu_service,
        "create_pci_mapping",
        lambda _client, **_kwargs: created.append("created"),
    )
    monkeypatch.setattr(
        gpu_service,
        "delete_pci_mapping",
        lambda client, _mapping_id: deleted.append(client),
    )
    return deleted, created


def test_mapping_detail_needs_only_its_own_connection(monkeypatch) -> None:
    mapping = {"id": "gpu0", "map": ["node=pve-a,path=0000:01:00.0"]}
    _install_mapping_admin_world(
        monkeypatch,
        mappings={"client-a": mapping},
        unavailable={"client-b"},
    )

    assert gpu_service.get_gpu_mapping("gpu0", node="pve-a").id == "gpu0"
    with pytest.raises(ProxmoxError):
        gpu_service.get_gpu_mapping("gpu0", node="pve-b")


def test_mapping_create_rejects_cross_connection_entries(monkeypatch) -> None:
    _deleted, created = _install_mapping_admin_world(monkeypatch, mappings={})

    with pytest.raises(BadRequestError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu-new",
            node="pve-a",
            map_entries=[
                "node=pve-a,path=0000:01:00.0",
                "node=pve-b,path=0000:02:00.0",
            ],
        )
    assert created == []


def test_mapping_delete_rejects_duplicate_ownership(monkeypatch) -> None:
    mapping = {"id": "gpu0", "map": ["node=pve-a,path=0000:01:00.0"]}
    deleted, _created = _install_mapping_admin_world(
        monkeypatch, mappings={"client-a": mapping, "client-b": mapping}
    )

    with pytest.raises(ConflictError):
        gpu_service.delete_gpu_mapping("gpu0", node="pve-a")
    assert deleted == []


def test_mapping_delete_uses_the_explicit_owner_scope(monkeypatch) -> None:
    mapping = {"id": "gpu0", "map": ["node=pve-b,path=0000:02:00.0"]}
    deleted, _created = _install_mapping_admin_world(
        monkeypatch, mappings={"client-b": mapping}
    )

    gpu_service.delete_gpu_mapping("gpu0", node="pve-b")
    assert deleted == ["client-b"]


def test_scan_usage_map_no_qemu_targets(monkeypatch) -> None:
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a"))
    monkeypatch.setattr(
        gpu_service,
        "list_cluster_vm_resources",
        lambda proxmox: [
            {"type": "lxc", "vmid": 1, "node": "pve1"},
            {"type": "qemu", "vmid": 2, "node": ""},
            {"type": "qemu", "vmid": None, "node": "pve1"},
        ],
    )
    assert gpu_service._scan_usage_map() == gpu_service.UsageScan(
        {}, frozenset(), frozenset({"a"})
    )


def test_scan_usage_map_collects_hostpci(monkeypatch, caplog) -> None:
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a"))
    monkeypatch.setattr(
        gpu_service,
        "list_cluster_vm_resources",
        lambda proxmox: [
            {
                "type": "qemu",
                "vmid": 100,
                "node": "pve1",
                "name": "vm100",
                "status": "running",
            },
            {"type": "qemu", "vmid": 101, "node": "pve1"},
            {"type": "qemu", "vmid": 102, "node": "pve1"},
        ],
    )

    def config(proxmox, node, vmid):
        if vmid == 101:
            raise RuntimeError("config unavailable")
        if vmid == 102:
            return {}
        return {
            "hostpci0": "mapping=gpu0,mdev=nvidia-1436,pcie=1",
            "hostpci1": "0000:01:00.0",
            "hostpci2": "mapping=gpu1",
        }

    monkeypatch.setattr(gpu_service, "get_qemu_config_via", config)
    with caplog.at_level("ERROR", logger=gpu_service.__name__):
        scan = gpu_service._scan_usage_map()
    usage = scan.usage
    assert set(usage) == {"gpu0", "gpu1"}
    assert usage["gpu0"][0].mdev_type == "nvidia-1436"
    assert usage["gpu0"][0].vm_name == "vm100"
    assert usage["gpu1"][0].mdev_type == ""
    # 101 讀不到：它的節點記下來，整次掃描只記一則 ERROR（含 VMID 與節點）
    assert scan.unreadable_nodes == frozenset({"pve1"})
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "101@pve1" in errors[0]

    # _build_usage_map 走快取並回傳複本
    monkeypatch.setattr(gpu_service, "_scan_usage_map", lambda: scan)
    first = gpu_service._build_usage_map()
    first["gpu0"][0].allocated_vram_mb = 999
    second = gpu_service._build_usage_map()
    assert second["gpu0"][0].allocated_vram_mb == 0
    # 讀不到的節點和用量在同一份快取；唯一的連線 a 有列出機器，不另外加節點
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: ["a"])
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", lambda node: "a")
    monkeypatch.setattr(
        gpu_service, "get_nodes_for_connection", lambda key: {"pve1", "pve2"}
    )
    assert gpu_service.usage_unreadable_nodes("pve1") == frozenset({"pve1"})
    assert gpu_service.usage_scan("pve1").unreadable_nodes == frozenset({"pve1"})


def test_whole_scan_failure_strict_raises(monkeypatch) -> None:
    """整次掃描失敗：嚴格版往上拋，不可當成沒人在用。"""

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(gpu_service, "iter_connection_clients", broken)
    with pytest.raises(RuntimeError):
        gpu_service.usage_scan("pve1")
    with pytest.raises(RuntimeError):
        gpu_service.usage_unreadable_nodes("pve1")


# ---------------------------------------------------------------------------
# 列不出機器的連線、離線節點
# ---------------------------------------------------------------------------

_CONNECTION_NODES = {"a": {"pve1", "pve2"}, "b": {"pve3", "pve4"}}


def _two_connections(
    monkeypatch,
    *,
    reachable=("a", "b"),
    failing=(),
    nodes=None,
) -> list[tuple[str, int]]:
    """連線 a（pve1、pve2）與 b（pve3、pve4）；a 的 VM 100 在 pve1 掛 gpu0，
    b 的 VM 200 在 pve3 掛 gpu1。``reachable`` 是 ``iter_connection_clients``
    交得出 client 的連線，``failing`` 是列機器清單會失敗的連線。回傳讀過的設定。"""
    known = _CONNECTION_NODES if nodes is None else nodes
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients(*reachable))
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: ["a", "b"])
    monkeypatch.setattr(
        gpu_service, "get_nodes_for_connection", lambda key: set(known.get(key, ()))
    )
    # 節點 → 所屬連線；節點紀錄裡沒有的節點查不到，回 None（和真的一樣）
    owner = {name: key for key, names in known.items() for name in names}
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", owner.get)
    machines = {
        "client-a": [
            {"type": "qemu", "vmid": 100, "node": "pve1", "status": "running"}
        ],
        "client-b": [
            {"type": "qemu", "vmid": 200, "node": "pve3", "status": "running"}
        ],
    }

    def list_vms(proxmox):
        if proxmox.removeprefix("client-") in failing:
            raise RuntimeError("596 connection timed out")
        return machines[proxmox]

    read: list[tuple[str, int]] = []

    def config(proxmox, node, vmid):
        read.append((node, vmid))
        return {"hostpci0": "mapping=gpu0" if vmid == 100 else "mapping=gpu1"}

    monkeypatch.setattr(gpu_service, "list_cluster_vm_resources", list_vms)
    monkeypatch.setattr(gpu_service, "get_qemu_config_via", config)
    return read


@pytest.mark.parametrize(
    ("reachable", "failing"),
    [(("a", "b"), ("b",)), (("a",), ())],
    ids=["listing-failed", "skipped-as-unreachable"],
)
def test_strict_scan_counts_every_node_of_a_connection_that_listed_nothing(
    monkeypatch, reachable, failing
) -> None:
    """連線 b 列不出機器（列清單失敗，或連不上被 ``iter_connection_clients``
    略過）：機器在 b 上時，嚴格版把 b 的每個節點都算成讀不到；機器在 a 上時
    不受影響。"""
    _two_connections(monkeypatch, reachable=reachable, failing=failing)

    scan = gpu_service.usage_scan("pve3")

    assert scan.unreadable_nodes == frozenset({"pve3", "pve4"})
    assert gpu_service.usage_unreadable_nodes("pve4") == frozenset({"pve3", "pve4"})
    assert gpu_service.usage_unreadable_nodes("pve1") == frozenset()
    assert [item.vmid for item in scan.usage["gpu0"]] == [100]
    assert "gpu1" not in scan.usage


def test_strict_scan_unlisted_connection_without_node_records_spares_other_connections(
    monkeypatch,
) -> None:
    """列不出機器的連線 b 在平台上還沒有節點紀錄（剛新增、連不上）：a 上的機器
    不受影響、不拋錯。不在節點紀錄裡的節點不知道屬於哪條連線，算成讀不到。"""
    _two_connections(monkeypatch, failing=("b",), nodes={"a": {"pve1", "pve2"}})

    assert gpu_service.usage_unreadable_nodes("pve1") == frozenset()
    assert gpu_service.usage_scan("pve2").unreadable_nodes == frozenset()
    assert gpu_service.usage_unreadable_nodes("pve9") == frozenset({"pve9"})


_WITH_UNASSIGNED = {**_CONNECTION_NODES, None: {"old1", "old2"}}


def test_strict_scan_unassigned_nodes_are_unknown_when_any_connection_listed_nothing(
    monkeypatch,
) -> None:
    """節點紀錄沒有歸屬連線的舊節點（``connection_id`` 是 NULL）不知道在哪條連線
    上：有連線列不出機器時，這些節點全部算讀不到；不在紀錄裡的節點連同它們
    一起算（``free_slots_by_node`` 的候選就是這一組）。"""
    _two_connections(monkeypatch, failing=("a",), nodes=_WITH_UNASSIGNED)

    assert gpu_service.usage_unreadable_nodes("old1") == frozenset({"old1", "old2"})
    assert gpu_service.usage_unreadable_nodes("pve9") == frozenset(
        {"pve9", "old1", "old2"}
    )
    assert gpu_service.usage_unreadable_nodes("pve3") == frozenset()


def test_strict_scan_unassigned_nodes_are_fine_when_every_connection_listed(
    monkeypatch,
) -> None:
    _two_connections(monkeypatch, nodes=_WITH_UNASSIGNED)

    assert gpu_service.usage_unreadable_nodes("old1") == frozenset()


def _unknown_status_scan(monkeypatch, config) -> None:
    """VM 100 在 pve1 執行中；300、301 在 pve2，``/cluster/resources`` 說狀態 unknown
    （節點離線，或只是節點的狀態回報卡住、設定其實讀得到）。"""
    monkeypatch.setattr(gpu_service, "iter_connection_clients", _clients("a"))
    monkeypatch.setattr(
        gpu_service,
        "list_cluster_vm_resources",
        lambda proxmox: [
            {"type": "qemu", "vmid": 100, "node": "pve1", "status": "running"},
            {"type": "qemu", "vmid": 300, "node": "pve2", "status": "unknown"},
            {"type": "qemu", "vmid": 301, "node": "pve2", "status": "unknown"},
        ],
    )
    monkeypatch.setattr(gpu_service, "get_qemu_config_via", config)


def _logged(caplog, level: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == level]


def test_scan_reads_config_of_unknown_status_vms(monkeypatch, caplog) -> None:
    """狀態 unknown 的 VM 照樣讀設定：讀得到就計入用量，節點不算讀不到，也不記
    日誌（非嚴格呼叫端的用量和以前一樣）。"""
    read: list[int] = []

    def config(proxmox, node, vmid):
        read.append(vmid)
        return {"hostpci0": "mapping=gpu0"}

    _unknown_status_scan(monkeypatch, config)
    with caplog.at_level("WARNING", logger=gpu_service.__name__):
        scan = gpu_service._scan_usage_map()

    assert sorted(read) == [100, 300, 301]
    assert sorted(item.vmid for item in scan.usage["gpu0"]) == [100, 300, 301]
    assert scan.unreadable_nodes == frozenset()
    assert _logged(caplog, "WARNING") == []
    assert _logged(caplog, "ERROR") == []


def test_scan_unknown_status_read_failure_warns_without_error(
    monkeypatch, caplog
) -> None:
    """狀態 unknown 又讀不到設定（多半是節點離線）：節點算讀不到，整次掃描合併
    成一則 WARNING，沒有 ERROR。"""

    def config(proxmox, node, vmid):
        if vmid == 100:
            return {"hostpci0": "mapping=gpu0"}
        raise RuntimeError("595 no route to host")

    _unknown_status_scan(monkeypatch, config)
    with caplog.at_level("WARNING", logger=gpu_service.__name__):
        scan = gpu_service._scan_usage_map()

    assert scan.unreadable_nodes == frozenset({"pve2"})
    assert [item.vmid for item in scan.usage["gpu0"]] == [100]
    warnings = _logged(caplog, "WARNING")
    assert len(warnings) == 1
    assert "300@pve2" in warnings[0] and "301@pve2" in warnings[0]
    assert _logged(caplog, "ERROR") == []


def test_scan_read_failures_log_warning_and_error_by_status(
    monkeypatch, caplog
) -> None:
    """同一次掃描裡兩種都有：狀態 unknown 的合併一則 WARNING，其他狀態的合併一則
    ERROR。"""

    def config(proxmox, node, vmid):
        raise RuntimeError("500 config read failed")

    _unknown_status_scan(monkeypatch, config)
    with caplog.at_level("WARNING", logger=gpu_service.__name__):
        scan = gpu_service._scan_usage_map()

    assert scan.unreadable_nodes == frozenset({"pve1", "pve2"})
    errors = _logged(caplog, "ERROR")
    warnings = _logged(caplog, "WARNING")
    assert len(errors) == 1 and "100@pve1" in errors[0]
    assert "300@pve2" not in errors[0]
    assert len(warnings) == 1 and "300@pve2" in warnings[0]
    assert "100@pve1" not in warnings[0]
