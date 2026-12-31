"""GPU service 的 vGPU/SR-IOV 容量計算測試。

H200_MDEV 是 pve205 上 H200 SR-IOV VF 的真實 PVE 回傳格式
（GET /nodes/{node}/hardware/pci/{path}/mdev）。
"""

import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.schemas.gpu import (
    GPUDeviceMap,
    GPUProfileOption,
    GPUSummary,
    GPUUsageInfo,
)
from app.services.proxmox import gpu_service

H200_MDEV = {
    "available": 1,
    "name": "NVIDIA H200-4C",
    "description": (
        "class=Compute\nmax-instances=32\nmax-instances-per-vm=16\n"
        "framebuffer-size=4096MiB\nnum-heads=1\nmax-resolution=4096x2400\n"
        "license=NVIDIA-vComputeServer,9.0"
    ),
    "type": "nvidia-1436",
}


@pytest.fixture(autouse=True)
def _reset_mdev_profile_catalog(monkeypatch):
    """每個測試從空目錄開始：解析會把探測結果記進目錄，不可互相污染。"""
    monkeypatch.setattr(gpu_service, "_mdev_profile_catalog", {})


def _h200_vf_maps(count: int = 32, *, is_mdev: bool = False) -> list[GPUDeviceMap]:
    """同一張卡（bus 0000:15）上的多個 VF。

    真實 PVE 的 map entry 不帶 mdev 旗標，預設 is_mdev=False 模擬實況。
    """
    return [
        GPUDeviceMap(
            node="pve205",
            path=f"0000:15:{i // 8:02d}.{i % 8}",
            id="10de:233b",
            is_mdev=is_mdev,
        )
        for i in range(count)
    ]


def test_mdev_status_of_handles_mixed_fields() -> None:
    from app.schemas.gpu import GPUMappingDetail, mdev_status_of

    unknown = GPUMappingDetail(
        id="gpu0",
        has_mdev=False,
        mdev_status="unknown",
        profiles=[GPUProfileOption(mdev_type="nvidia-4", vram_mb=4096)],
    )
    contradictory = GPUMappingDetail(
        id="gpu1", has_mdev=True, mdev_status="passthrough", profiles=[]
    )

    assert mdev_status_of(unknown) == "unknown"
    assert mdev_status_of(contradictory) == "unknown"


class TestParseMdevEntry:
    def test_h200_keyvalue_description(self) -> None:
        profile = gpu_service._parse_mdev_entry(H200_MDEV)
        assert profile.name == "NVIDIA H200-4C"
        assert profile.vram_mb == 4096
        assert profile.max_instances == 32

    def test_legacy_grid_profile_in_description(self) -> None:
        profile = gpu_service._parse_mdev_entry(
            {"type": "nvidia-1", "name": "", "description": "GRID A100-40C"}
        )
        assert profile.vram_mb == 40 * 1024
        assert profile.max_instances == 0

    def test_profile_name_suffix_fallback(self) -> None:
        profile = gpu_service._parse_mdev_entry(
            {"type": "x", "name": "NVIDIA H200 NVL-16Q", "description": ""}
        )
        assert profile.vram_mb == 16 * 1024

    def test_gib_framebuffer_unit(self) -> None:
        profile = gpu_service._parse_mdev_entry(
            {"type": "x", "name": "", "description": "framebuffer-size=4GiB"}
        )
        assert profile.vram_mb == 4096

    def test_unparseable_returns_zero(self) -> None:
        profile = gpu_service._parse_mdev_entry(
            {"type": "x", "name": "mystery", "description": "no vram info"}
        )
        assert profile.vram_mb == 0
        assert profile.max_instances == 0

    def test_legacy_singular_max_instance_key(self) -> None:
        """舊驅動寫 max_instance=（單數）：規格不可被判成 max_instances 0。"""
        profile = gpu_service._parse_mdev_entry(
            {
                "type": "nvidia-1",
                "name": "NVIDIA T4-4C",
                "description": "class=Compute\nmax_instance=4\nframebuffer-size=4096MiB",
            }
        )
        assert profile.max_instances == 4
        assert profile.vram_mb == 4096


class TestResolveVramForMapping:
    def test_h200_small_profile_capacity_matches_vf_count(self, monkeypatch) -> None:
        """4C profile：max-instances=32 = VF 數，容量不受額外限制。"""
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV)},
        )
        maps = _h200_vf_maps()
        used = [
            GPUUsageInfo(vmid=100 + i, mdev_type="nvidia-1436", status="running")
            for i in range(5)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)

        assert info.has_mdev is True
        assert info.per_instance_vram_mb == 4096
        assert info.instance_capacity == 32
        assert info.total_vram_mb == 4096 * 32   # 128 GB 可切
        assert info.used_vram_mb == 4096 * 5
        assert all(u.allocated_vram_mb == 4096 for u in used)
        assert gpu_service._effective_capacity(len(maps), info) == 32

    def test_large_profile_caps_below_vf_count(self, monkeypatch) -> None:
        """35GB profile：framebuffer 只能切 4 份，32 個 VF 也只能開 4 台。"""
        big = {
            "type": "nvidia-9999",
            "name": "NVIDIA H200-35C",
            "description": "class=Compute\nmax-instances=4\nframebuffer-size=35840MiB",
        }
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-9999": gpu_service._parse_mdev_entry(big)},
        )
        maps = _h200_vf_maps()
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", [])

        assert info.instance_capacity == 4
        assert gpu_service._effective_capacity(len(maps), info) == 4

    def test_reference_prefers_in_use_profile(self, monkeypatch) -> None:
        """已有 VM 掛載時，顯示規格以該 profile 為準；可用數逐規格計算。"""
        small = gpu_service._parse_mdev_entry(H200_MDEV)
        big = gpu_service._parse_mdev_entry(
            {
                "type": "nvidia-9999",
                "name": "NVIDIA H200-35C",
                "description": "max-instances=4\nframebuffer-size=35840MiB",
            }
        )
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": small, "nvidia-9999": big},
        )
        maps = _h200_vf_maps()
        used = [GPUUsageInfo(vmid=100, mdev_type="nvidia-1436")]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)

        assert info.mdev_profile == "NVIDIA H200-4C"
        assert info.instance_capacity == 32
        # 逐規格：4C 可再放 min(31 個空 VF, 32-1, 131072//4096)=31 個，
        # 35C 只有 min(31, 4, 131072//35840)=3 個，取最大值。
        assert info.available_override == 31

    def test_passthrough_unchanged(self, monkeypatch) -> None:
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
        maps = [
            GPUDeviceMap(node="pve", path="0000:85:00.0"),
            GPUDeviceMap(node="pve", path="0000:86:00.0"),
        ]
        used = [GPUUsageInfo(vmid=101, status="running")]
        info = gpu_service._resolve_vram_for_mapping(
            maps, 2, "NVIDIA Tesla M60 8G", "TeslaM60", used
        )
        assert info.has_mdev is False
        assert info.total_vram_mb == 8 * 1024 * 2
        assert info.used_vram_mb == 8 * 1024
        assert info.instance_capacity == 0
        assert gpu_service._effective_capacity(len(maps), info) == 2

    def test_single_address_mdev_card_capacity_is_max_instances(self, monkeypatch) -> None:
        """單一 PCI 位址的 mdev 卡：上限是 max-instances，不是位址數 1。"""
        profile = gpu_service.MdevProfile("NVIDIA T4-4C", 4096, 4)
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-t4-4c": profile},
        )
        maps = [GPUDeviceMap(node="pve1", path="0000:01:00.0")]
        used = [GPUUsageInfo(vmid=100, mdev_type="nvidia-t4-4c", status="running")]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "T4", used)

        assert info.instance_capacity == 4
        assert gpu_service._effective_capacity(len(maps), info, is_sriov=False) == 4
        # 已掛一台後還能再建 3 個，不可用位址數 1 - 1 判滿
        assert info.available_override == 3

        detail = gpu_service._build_mapping_detail(
            mapping_id="t4",
            description="",
            maps=maps,
            used_by=[],
            managed_vmids=set(),
        )
        assert detail.is_sriov is False
        assert detail.capacity_count == 4
        assert detail.available_count == 4

    def test_mdev_without_profile_info_fails_closed(self, monkeypatch) -> None:
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: None)
        maps = _h200_vf_maps(is_mdev=True)
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", [])
        assert info.has_mdev is True
        assert info.mdev_status == "unknown"
        assert info.instance_capacity == 0
        assert gpu_service._effective_capacity(len(maps), info) == 0

    def test_mdev_detected_by_probe_without_entry_flag(self, monkeypatch) -> None:
        """真實 PVE：map entry 沒有 mdev 旗標，靠 mdev endpoint 探測判定 vGPU。"""
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV)},
        )
        maps = _h200_vf_maps()  # is_mdev=False（實況）
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", [])
        assert info.has_mdev is True
        assert info.instance_capacity == 32
        assert info.total_vram_mb == 4096 * 32

    def test_mdev_detected_by_vm_usage_when_probe_fails(self, monkeypatch) -> None:
        """探測失敗時即使已有 mdev 訊號，也不可退回完整 VF 容量。"""
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: None)
        maps = _h200_vf_maps()
        used = [GPUUsageInfo(vmid=100, mdev_type="nvidia-1436")]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)
        assert info.has_mdev is True
        assert info.instance_capacity == 0
        assert gpu_service._effective_capacity(len(maps), info) == 0

    def test_probe_failure_without_mdev_signals_is_unknown_not_passthrough(
        self, monkeypatch
    ) -> None:
        """沒有 map／VM mdev 訊號時，probe 失敗不可偽裝成 bare passthrough。"""
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: None)
        maps = _h200_vf_maps()  # map entry 沒有 mdev 旗標
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", [])

        assert info.has_mdev is True
        assert getattr(info, "mdev_status", None) == "unknown"
        assert info.instance_capacity == 0
        assert gpu_service._effective_capacity(len(maps), info) == 0

    def test_memory_full_when_probe_returns_empty(self, monkeypatch) -> None:
        """查詢成功但無任何 creatable profile：記憶體已滿，不可再指派。"""
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
        maps = _h200_vf_maps()
        used = [
            GPUUsageInfo(vmid=100 + i, mdev_type=f"nvidia-14{40 + i}")
            for i in range(5)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)
        assert info.has_mdev is True
        assert info.instance_capacity == 5
        capacity = gpu_service._effective_capacity(len(maps), info)
        assert capacity == 5
        assert max(0, capacity - len(used)) == 0  # available = 0

    def test_idle_empty_probe_has_zero_assignable_capacity(self, monkeypatch) -> None:
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
        maps = _h200_vf_maps(is_mdev=True)
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", [])

        assert info.instance_capacity == 0
        assert gpu_service._effective_capacity(len(maps), info) == 0

    def test_running_usage_without_profile_marks_vram_unknown(self, monkeypatch) -> None:
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV)},
        )
        maps = _h200_vf_maps()
        used = [GPUUsageInfo(vmid=100, status="running", mdev_type="")]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)

        assert info.used_vram_known is False
        assert gpu_service._effective_capacity(len(maps), info) == 0

    def test_unknown_used_profiles_flagged(self, monkeypatch) -> None:
        """混合 profile：已佔用的型號查不到規格時 used 標為未知（低估）。"""
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV)},
        )
        maps = _h200_vf_maps()
        used = [
            GPUUsageInfo(vmid=100, mdev_type="nvidia-1436", status="running"),
            # 大 profile，查不到規格
            GPUUsageInfo(vmid=101, mdev_type="nvidia-1443", status="running"),
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)
        assert info.used_vram_known is False
        assert info.used_vram_mb == 4096  # 只累計已知部分

    def test_mixed_profiles_memory_based_availability(self, monkeypatch) -> None:
        """混合 profile（實測 H200 情境）：used 只算 running，
        可用數 = min(空 VF, 剩餘 VRAM ÷ 最小可建 profile)。"""
        catalog = {
            "nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV),  # 4C, mi=32
            "nvidia-1440": gpu_service.MdevProfile("NVIDIA H200-17C", 17408, 8),
            "nvidia-1442": gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4),
            "nvidia-1443": gpu_service.MdevProfile("NVIDIA H200-70C", 71680, 2),
        }
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: dict(catalog))
        maps = _h200_vf_maps()
        used = [
            GPUUsageInfo(vmid=377, mdev_type="nvidia-1440", status="running"),
            GPUUsageInfo(vmid=458, mdev_type="nvidia-1442", status="stopped"),
            GPUUsageInfo(vmid=459, mdev_type="nvidia-1443", status="stopped"),
            GPUUsageInfo(vmid=476, mdev_type="nvidia-1442", status="running"),
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)

        # 總量 = max(fb × mi) = 70GB×2 = 140GB
        assert info.total_vram_mb == 71680 * 2
        # used 只算 running：17408 + 35840
        assert info.used_vram_mb == 17408 + 35840
        assert info.used_vram_known is True
        # 混合 profile：不顯示單一規格
        assert info.mdev_profile == ""
        assert info.per_instance_vram_mb == 0
        # 可用 = min(32-4 空 VF, (143360-53248)//4096=22) = 22
        assert info.available_override == 22

    def test_single_large_profile_stopped_vms_do_not_fill_card(
        self, monkeypatch
    ) -> None:
        """只有大規格（70C，max 2）且兩台都關機時，仍可放小規格 4C。"""
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {
                "nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV),
                "nvidia-1443": gpu_service.MdevProfile("NVIDIA H200-70C", 71680, 2),
            },
        )
        maps = _h200_vf_maps()
        used = [
            GPUUsageInfo(vmid=100 + i, mdev_type="nvidia-1443", status="stopped")
            for i in range(2)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)
        # 關機不佔 VRAM；4C 可放 min(30 空 VF, 32, 143360//4096)=30。
        assert info.available_override == 30

        detail = gpu_service._build_mapping_detail(
            mapping_id="H200",
            description="",
            maps=maps,
            used_by=used,
            managed_vmids={100, 101},
        )
        assert detail.used_count == 2
        assert detail.available_count == 30

    def test_mapping_top_level_mdev_flag_with_empty_probe_is_full(
        self, monkeypatch
    ) -> None:
        """mapping 頂層 mdev=True 且探測回空清單：記憶體已滿，不是直通。"""
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
        info = gpu_service._resolve_vram_for_mapping(
            _h200_vf_maps(),
            1,
            "",
            "H200",
            [],
            mapping_is_mdev=True,
        )
        assert info.has_mdev is True
        assert info.mdev_status == "mdev"
        assert info.instance_capacity == 0
        assert gpu_service._effective_capacity(32, info) == 0

    def test_catalog_does_not_mix_other_models_into_mapping(
        self, monkeypatch
    ) -> None:
        """目錄裡有 H200 的規格時，A16 mapping 不可混入、總 VRAM 不可膨脹。"""
        monkeypatch.setattr(
            gpu_service,
            "_mdev_profile_catalog",
            {
                ("10de:233b", None): {
                    "nvidia-1443": gpu_service.MdevProfile(
                        "NVIDIA H200-70C", 71680, 2
                    )
                }
            },
        )
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {
                "nvidia-2236": gpu_service.MdevProfile(
                    "NVIDIA A16-16C", 16384, 8
                )
            },
        )
        maps = [
            GPUDeviceMap(
                node="pve1",
                path=f"0000:15:{i // 8:02d}.{i % 8}",
                id="10de:2236",
            )
            for i in range(8)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "A16", [])

        assert [o.mdev_type for o in info.profiles] == ["nvidia-2236"]
        assert info.total_vram_mb == 16384 * 8
        assert info.instance_capacity == 8

    def test_catalog_remembers_hidden_profiles(self, monkeypatch) -> None:
        """累積目錄：大 profile 從 creatable 清單消失後仍算得出 used。"""
        monkeypatch.setattr(
            gpu_service,
            "_mdev_profile_catalog",
            {
                ("10de:233b", None): {
                    "nvidia-1443": gpu_service.MdevProfile(
                        "NVIDIA H200-70C", 71680, 2
                    )
                }
            },
        )
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV)},
        )
        maps = _h200_vf_maps()
        used = [GPUUsageInfo(vmid=459, mdev_type="nvidia-1443", status="running")]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "H200", used)
        assert info.used_vram_mb == 71680
        assert info.used_vram_known is True

    def test_hidden_profiles_stay_listed_when_only_small_is_creatable(
        self, monkeypatch
    ) -> None:
        """同一裝置先探測到 4C、35C、70C，之後只回 4C：35C、70C 仍要列出
        並標 creatable=False，總 VRAM 不可從 143360 掉到 131072。"""
        all_profiles = {
            "nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV),
            "nvidia-1442": gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4),
            "nvidia-1443": gpu_service.MdevProfile("NVIDIA H200-70C", 71680, 2),
        }
        monkeypatch.setattr(
            gpu_service, "_get_mdev_types", lambda node, path: dict(all_profiles)
        )
        gpu_service._resolve_vram_for_mapping(_h200_vf_maps(), 1, "", "H200", [])
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-1436": all_profiles["nvidia-1436"]},
        )
        used = [GPUUsageInfo(vmid=100, mdev_type="nvidia-1436", status="running")]
        info = gpu_service._resolve_vram_for_mapping(_h200_vf_maps(), 1, "", "H200", used)

        by_type = {option.mdev_type: option for option in info.profiles}
        assert set(by_type) == {"nvidia-1436", "nvidia-1442", "nvidia-1443"}
        assert by_type["nvidia-1436"].creatable is True
        assert by_type["nvidia-1442"].creatable is False
        assert by_type["nvidia-1443"].creatable is False
        assert info.total_vram_mb == 143360

    def test_catalog_is_per_device_model(self, monkeypatch) -> None:
        """先探測 H200（10de:233b）後再解析 A16（10de:2236）：A16 不可
        混入 H200 的規格，總 VRAM 也不可膨脹。"""
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {
                "nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV),
                "nvidia-1442": gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4),
                "nvidia-1443": gpu_service.MdevProfile("NVIDIA H200-70C", 71680, 2),
            },
        )
        gpu_service._resolve_vram_for_mapping(_h200_vf_maps(), 1, "", "H200", [])
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {
                "nvidia-2236": gpu_service.MdevProfile("NVIDIA A16-16C", 16384, 8)
            },
        )
        maps = [
            GPUDeviceMap(
                node="pve1",
                path=f"0000:15:{i // 8:02d}.{i % 8}",
                id="10de:2236",
            )
            for i in range(8)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 1, "", "A16", [])

        assert [o.mdev_type for o in info.profiles] == ["nvidia-2236"]
        assert info.total_vram_mb == 16384 * 8

    def test_first_node_offline_does_not_unknown_whole_mapping(
        self, monkeypatch
    ) -> None:
        """第一個節點探測失敗時，仍探測其他節點；失敗的卡只算 0。"""
        big = gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4)

        def fake_get(node, path):
            return None if node == "pve1" else {"nvidia-9999": big}

        monkeypatch.setattr(gpu_service, "_get_mdev_types", fake_get)
        maps = [
            GPUDeviceMap(node="pve1", path="0000:41:00.0"),
            GPUDeviceMap(node="pve2", path="0000:41:00.0"),
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 2, "", "H200", [])
        assert info.mdev_status == "mdev"
        assert info.instance_capacity == 4
        assert info.total_vram_mb == 35840 * 4

    def test_first_card_full_does_not_cap_whole_mapping(self, monkeypatch) -> None:
        """第一張卡探測回空（已滿）時，其他卡的 profile 仍要合併計算。"""
        big = gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4)

        def fake_get(node, path):
            return {} if node == "pve1" else {"nvidia-9999": big}

        monkeypatch.setattr(gpu_service, "_get_mdev_types", fake_get)
        maps = [
            GPUDeviceMap(node=node, path=f"0000:41:00.{i}")
            for node in ("pve1", "pve2")
            for i in range(4)
        ]
        used = [
            GPUUsageInfo(vmid=100 + i, mdev_type="nvidia-9999", status="running")
            for i in range(4)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 2, "", "H200", used)
        assert info.instance_capacity == 8
        assert gpu_service._effective_capacity(len(maps), info) - len(used) == 4

    def test_probes_each_physical_card(self, monkeypatch) -> None:
        seen = []

        def fake_get(node, path):
            seen.append((node, path))
            return {}

        monkeypatch.setattr(gpu_service, "_get_mdev_types", fake_get)
        maps = [
            GPUDeviceMap(node="pve1", path="0000:41:00.0"),
            GPUDeviceMap(node="pve1", path="0000:41:00.1"),
            GPUDeviceMap(node="pve2", path="0000:41:00.0"),
        ]
        gpu_service._resolve_vram_for_mapping(maps, 2, "RTX 24GB", "RTX", [])
        assert seen == [("pve1", "0000:41:00.0"), ("pve2", "0000:41:00.0")]

    def test_passthrough_first_node_offline_counts_only_successful_card(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: None if node == "pve1" else {},
        )
        maps = [
            GPUDeviceMap(node="pve1", path="0000:01:00.0"),
            GPUDeviceMap(node="pve2", path="0000:01:00.0"),
        ]
        detail = gpu_service._build_mapping_detail(
            mapping_id="gpu0",
            description="RTX 24GB",
            maps=maps,
            used_by=[],
            managed_vmids=set(),
        )
        assert detail.mdev_status == "passthrough"
        assert detail.physical_gpu_count == 2
        assert detail.capacity_count == 1
        assert detail.available_count == 1

    def test_failed_node_usage_does_not_consume_successful_card(
        self, monkeypatch
    ) -> None:
        """探測失敗的節點上已有的機器，不可扣探測成功節點的可用數。

        兩節點各一張 H200（各 32 個 VF、35C max 4）：a 探測失敗且有
        4 台執行中的 35C，b 探測成功且全空，可用數應是 b 的 4，不是 0。
        """
        big = gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4)

        def fake_get(node, path):
            return None if node == "pve-a" else {"nvidia-9999": big}

        monkeypatch.setattr(gpu_service, "_get_mdev_types", fake_get)
        maps = [
            GPUDeviceMap(
                node=node,
                path=f"0000:15:{i // 8:02d}.{i % 8}",
                id="10de:233b",
            )
            for node in ("pve-a", "pve-b")
            for i in range(32)
        ]
        used = [
            GPUUsageInfo(
                vmid=100 + i,
                node="pve-a",
                mdev_type="nvidia-9999",
                status="running",
            )
            for i in range(4)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 2, "", "H200", used)
        assert info.available_override == 4
        assert info.used_vram_mb == 0
        assert info.total_vram_mb == 35840 * 4
        assert info.instance_capacity == 4

        detail = gpu_service._build_mapping_detail(
            mapping_id="gpu0",
            description="",
            maps=maps,
            used_by=used,
            managed_vmids={100, 101, 102, 103},
        )
        assert detail.available_count == 4

    def test_passthrough_failed_node_usage_does_not_consume_successful_card(
        self, monkeypatch
    ) -> None:
        """直通卡：探測失敗節點上掛著的機器，不可扣成功節點的位子。"""
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: None if node == "pve-a" else {},
        )
        maps = [
            GPUDeviceMap(node="pve-a", path="0000:01:00.0"),
            GPUDeviceMap(node="pve-b", path="0000:01:00.0"),
        ]
        used = [GPUUsageInfo(vmid=100, node="pve-a", status="running")]
        info = gpu_service._resolve_vram_for_mapping(
            maps, 2, "RTX 24GB", "RTX", used
        )
        assert info.available_override == 1
        assert info.used_vram_mb == 0
        assert info.total_vram_mb == 24 * 1024

        detail = gpu_service._build_mapping_detail(
            mapping_id="gpu0",
            description="RTX 24GB",
            maps=maps,
            used_by=used,
            managed_vmids={100},
        )
        assert detail.available_count == 1

    def test_partially_failed_node_usage_stays_conservative(
        self, monkeypatch
    ) -> None:
        """同一節點只有部分卡探測失敗時，分不出機器掛在哪張卡，仍全算。"""
        big = gpu_service.MdevProfile("NVIDIA H200-35C", 35840, 4)

        def fake_get(node, path):
            return None if path.startswith("0000:41") else {"nvidia-9999": big}

        monkeypatch.setattr(gpu_service, "_get_mdev_types", fake_get)
        maps = [
            GPUDeviceMap(node="pve-a", path="0000:41:00.0"),
            GPUDeviceMap(node="pve-a", path="0000:81:00.0"),
        ]
        used = [
            GPUUsageInfo(
                vmid=100 + i,
                node="pve-a",
                mdev_type="nvidia-9999",
                status="running",
            )
            for i in range(4)
        ]
        info = gpu_service._resolve_vram_for_mapping(maps, 2, "", "H200", used)
        # 成功卡只剩 4 個實例，4 台機器都算進來：可用 0，不可放行。
        assert info.available_override == 0
        assert info.used_vram_mb == 35840 * 4

    def test_whole_device_path_is_passthrough_not_unknown(self, monkeypatch) -> None:
        """整張裝置直通（path 沒有 function）探測補 .0 後應回 passthrough。"""
        monkeypatch.setattr(gpu_service, "_mdev_types_cache", {})
        monkeypatch.setattr(gpu_service, "list_pci_mdev_types", lambda node, path: [])
        maps = [GPUDeviceMap(node="pve1", path="0000:01:00")]
        info = gpu_service._resolve_vram_for_mapping(
            maps, 1, "RTX 4090 24GB", "RTX4090", []
        )
        assert info.has_mdev is False
        assert info.mdev_status == "passthrough"
        assert gpu_service._effective_capacity(len(maps), info) == 1


class TestGpuNodeCounts:
    def test_sriov_counts_clamped_by_max_instances(self, monkeypatch) -> None:
        gpu_service._gpu_node_counts_cache.clear()
        big = {
            "type": "nvidia-9999",
            "name": "NVIDIA H200-35C",
            "description": "max-instances=4\nframebuffer-size=35840MiB",
        }
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-9999": gpu_service._parse_mdev_entry(big)},
        )

        # 實況：map entry 不帶 mdev 旗標
        entries = [
            f"id=10de:233b,node=pve205,path=0000:15:{i // 8:02d}.{i % 8}"
            for i in range(32)
        ]

        class _FakePci:
            def get(self):
                return [{"id": "H200", "map": entries}]

        class _FakeMapping:
            pci = _FakePci()

        class _FakeCluster:
            mapping = _FakeMapping()

        class _FakeProxmox:
            cluster = _FakeCluster()

        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, _FakeProxmox())]
        )

        assert gpu_service.get_gpu_node_counts() == {"pve205": 4}
        gpu_service._gpu_node_counts_cache.clear()

    def test_single_address_mdev_card_counts_max_instances(self, monkeypatch) -> None:
        """單一 PCI 位址、max_instance=4 的卡：節點容量是 4，不是位址數 1。"""
        gpu_service._gpu_node_counts_cache.clear()
        t4 = {
            "type": "nvidia-t4-4c",
            "name": "NVIDIA T4-4C",
            "description": "max_instance=4\nframebuffer-size=4096MiB",
        }
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {"nvidia-t4-4c": gpu_service._parse_mdev_entry(t4)},
        )
        entries = ["id=10de:1c82,node=pve1,path=0000:01:00.0"]

        class _FakePci:
            def get(self):
                return [{"id": "T4", "map": entries}]

        class _FakeMapping:
            pci = _FakePci()

        class _FakeCluster:
            mapping = _FakeMapping()

        class _FakeProxmox:
            cluster = _FakeCluster()

        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, _FakeProxmox())]
        )

        assert gpu_service.get_gpu_node_counts() == {"pve1": 4}
        gpu_service._gpu_node_counts_cache.clear()

    def test_probe_failure_gives_zero_node_capacity(self, monkeypatch) -> None:
        gpu_service._gpu_node_counts_cache.clear()
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: None)
        entries = [
            f"id=10de:233b,node=pve205,path=0000:15:{i // 8:02d}.{i % 8}"
            for i in range(32)
        ]

        class _FakePci:
            def get(self):
                return [{"id": "H200", "map": entries}]

        class _FakeMapping:
            pci = _FakePci()

        class _FakeCluster:
            mapping = _FakeMapping()

        class _FakeProxmox:
            cluster = _FakeCluster()

        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, _FakeProxmox())]
        )

        assert gpu_service.get_gpu_node_counts() == {"pve205": 0}
        gpu_service._gpu_node_counts_cache.clear()

    def test_top_level_mdev_flag_empty_probe_gives_zero(self, monkeypatch) -> None:
        """mapping 帶 mdev=True、探測回空清單時，節點容量是 0 不是直通的 32。"""
        gpu_service._gpu_node_counts_cache.clear()
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
        entries = [
            f"id=10de:233b,node=pve205,path=0000:15:{i // 8:02d}.{i % 8}"
            for i in range(32)
        ]

        class _FakePci:
            def get(self):
                return [{"id": "H200", "mdev": True, "map": entries}]

        class _FakeMapping:
            pci = _FakePci()

        class _FakeCluster:
            mapping = _FakeMapping()

        class _FakeProxmox:
            cluster = _FakeCluster()

        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, _FakeProxmox())]
        )

        assert gpu_service.get_gpu_node_counts() == {"pve205": 0}
        gpu_service._gpu_node_counts_cache.clear()

    def test_empty_probe_with_mdev_vm_gives_zero_not_passthrough(self, monkeypatch) -> None:
        """探測回空清單、map 不帶旗標，但有 VM 掛 mdev：容量是 0，不是直通的 32。"""
        gpu_service._gpu_node_counts_cache.clear()
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
        monkeypatch.setattr(
            gpu_service,
            "_build_usage_map",
            lambda: {
                "H200": [
                    GPUUsageInfo(
                        vmid=100,
                        vm_name="vm100",
                        node="pve205",
                        status="running",
                        mdev_type="nvidia-1436",
                    )
                ]
            },
        )
        entries = [
            f"id=10de:233b,node=pve205,path=0000:15:{i // 8:02d}.{i % 8}"
            for i in range(32)
        ]

        class _FakePci:
            def get(self):
                return [{"id": "H200", "map": entries}]

        class _FakeMapping:
            pci = _FakePci()

        class _FakeCluster:
            mapping = _FakeMapping()

        class _FakeProxmox:
            cluster = _FakeCluster()

        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, _FakeProxmox())]
        )

        assert gpu_service.get_gpu_node_counts() == {"pve205": 0}
        gpu_service._gpu_node_counts_cache.clear()

    def test_named_profile_not_creatable_gives_zero(self, monkeypatch) -> None:
        """指定規格但現在建不出來時容量是 0，不可因指定規格就放寬 creatable。"""
        gpu_service._gpu_node_counts_cache.clear()
        monkeypatch.setattr(
            gpu_service,
            "_mdev_profile_catalog",
            {
                ("10de:233b", None): {
                    "nvidia-1443": gpu_service.MdevProfile(
                        "NVIDIA H200-70C", 71680, 2
                    )
                }
            },
        )
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, path: {
                "nvidia-1436": gpu_service._parse_mdev_entry(H200_MDEV)
            },
        )
        entries = [
            f"id=10de:233b,node=pve205,path=0000:15:{i // 8:02d}.{i % 8}"
            for i in range(32)
        ]

        class _FakePci:
            def get(self):
                return [{"id": "H200", "map": entries}]

        class _FakeMapping:
            pci = _FakePci()

        class _FakeCluster:
            mapping = _FakeMapping()

        class _FakeProxmox:
            cluster = _FakeCluster()

        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, _FakeProxmox())]
        )

        assert (
            gpu_service.get_gpu_node_counts(mdev_profile="nvidia-1443")
            == {"pve205": 0}
        )
        gpu_service._gpu_node_counts_cache.clear()


class TestReservationWindowProfiles:
    def test_empty_mdev_catalog_is_unavailable(self) -> None:
        option = GPUSummary(
            mapping_id="h200",
            has_mdev=True,
            profiles=[],
            available_count=5,
        )

        (adjusted,) = gpu_service.apply_profile_reservations([option], [])

        assert adjusted.available_count == 0

    def test_connection_unknown_conservatively_includes_reservation(self) -> None:
        option = GPUSummary(
            mapping_id="gpu0",
            node="pve-a",
            physical_gpu_count=1,
            device_count=2,
            capacity_count=2,
            available_count=2,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=4 * 4096,
            profiles=[
                GPUProfileOption(
                    mdev_type="nvidia-4",
                    vram_mb=4096,
                    max_instances=4,
                    creatable=True,
                )
            ],
        )
        reservations = [
            ((1, "pve-a", "gpu0", "nvidia-4"), 1),
            ((2, "pve-a", "gpu0", "nvidia-4"), 1),
        ]

        (same_connection,) = gpu_service.apply_profile_reservations(
            [option], reservations, connection_ids={"pve-a": 1}
        )
        (unknown_connection,) = gpu_service.apply_profile_reservations(
            [option], reservations, connection_ids={"pve-a": None}
        )

        assert same_connection.available_count == 1
        assert unknown_connection.available_count == 0

    def test_mixed_profile_vram_limits_unbuilt_reservations(self, monkeypatch) -> None:
        option = GPUSummary(
            mapping_id="h200",
            node="pve-a",
            physical_gpu_count=1,
            device_count=32,
            capacity_count=32,
            available_count=32,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=140 * 1024,
            profiles=[
                GPUProfileOption(
                    mdev_type="nvidia-4",
                    vram_mb=4 * 1024,
                    max_instances=32,
                    creatable=True,
                ),
                GPUProfileOption(
                    mdev_type="nvidia-35",
                    vram_mb=35 * 1024,
                    max_instances=4,
                    creatable=True,
                ),
            ],
        )
        requests = [
            SimpleNamespace(
                gpu_mapping_id="h200",
                gpu_mdev_profile="nvidia-35",
                assigned_node="pve-a",
                desired_node=None,
                vmid=None,
            )
            for _ in range(4)
        ]
        from app.services.proxmox import gpu_assignment_service as gas

        monkeypatch.setattr(
            gpu_service.vm_request_repo,
            "get_approved_vm_requests_overlapping_window",
            lambda **_kwargs: requests,
        )
        monkeypatch.setattr(gas, "reserved_slots", lambda _session: {})
        monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
        monkeypatch.setattr(
            gpu_service, "get_connection_id_for_node", lambda _node: 1
        )
        start = datetime(2026, 1, 1, tzinfo=UTC)

        (adjusted,) = gas.apply_change_reservations(
            object(), [option], start_at=start, end_at=start + timedelta(hours=1)
        )

        assert adjusted.available_count == 0


    def test_gpu_options_compose_window_and_change_reservations(
        self, monkeypatch
    ) -> None:
        from app.services.proxmox import gpu_assignment_service as gas

        option = GPUSummary(
            mapping_id="gpu0",
            node="pve-a",
            physical_gpu_count=1,
            device_count=32,
            capacity_count=32,
            available_count=32,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=140 * 1024,
            profiles=[
                GPUProfileOption(
                    mdev_type="nvidia-4",
                    vram_mb=4 * 1024,
                    max_instances=32,
                    creatable=True,
                ),
                GPUProfileOption(
                    mdev_type="nvidia-35",
                    vram_mb=35 * 1024,
                    max_instances=4,
                    creatable=True,
                ),
            ],
        )
        window_request = SimpleNamespace(
            gpu_mapping_id="gpu0",
            gpu_mdev_profile="nvidia-35",
            assigned_node="pve-a",
            desired_node=None,
            vmid=None,
        )
        monkeypatch.setattr(
            gpu_service.vm_request_repo,
            "get_approved_vm_requests_overlapping_window",
            lambda **_kwargs: [window_request],
        )
        monkeypatch.setattr(
            gas,
            "reserved_slots",
            lambda _session: {(1, "pve-a", "gpu0", "nvidia-35"): 3},
        )
        monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
        monkeypatch.setattr(gpu_service, "get_connection_id_for_node", lambda _node: 1)
        start = datetime(2026, 1, 1, tzinfo=UTC)

        (adjusted,) = gas.apply_change_reservations(
            object(), [option], start_at=start, end_at=start + timedelta(hours=1)
        )

        # 1 window reservation + 3 spec-change reservations = 140 GB total.
        assert adjusted.available_count == 0

    def test_apply_profile_reservations_multi_node(self, monkeypatch) -> None:
        from app.schemas.gpu import GPUMappingDetail

        profiles = [
            GPUProfileOption(
                mdev_type="nvidia-4",
                vram_mb=4 * 1024,
                max_instances=32,
                creatable=True,
            ),
            GPUProfileOption(
                mdev_type="nvidia-35",
                vram_mb=35 * 1024,
                max_instances=4,
                creatable=True,
            ),
        ]

        def detail(node: str) -> GPUMappingDetail:
            return GPUMappingDetail(
                id="gpu0",
                maps=[
                    GPUDeviceMap(node=node, path=f"0000:15:{i // 8:02d}.{i % 8}")
                    for i in range(32)
                ],
                physical_gpu_count=1,
                device_count=32,
                capacity_count=32,
                available_count=32,
                has_mdev=True,
                mdev_status="mdev",
                total_vram_mb=140 * 1024,
                profiles=profiles,
            )

        monkeypatch.setattr(
            gpu_service, "get_gpu_mapping", lambda _mapping_id, node=None: detail(node)
        )
        monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {"gpu0": []})
        option = GPUSummary(
            mapping_id="gpu0",
            node="pve-a, pve-b",
            physical_gpu_count=2,
            device_count=64,
            capacity_count=64,
            available_count=64,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=280 * 1024,
            profiles=profiles,
        )
        reservations = [((1, "pve-a", "gpu0", "nvidia-35"), 4)]

        (adjusted,) = gpu_service.apply_profile_reservations(
            [option],
            reservations,
            connection_ids={"pve-a": 1, "pve-b": 1},
        )

        # pve-a is exhausted; pve-b still has 32 small-profile instances.
        assert adjusted.available_count == 32

    def test_node_option_logs_expected_error_and_returns_none(
        self, monkeypatch, caplog
    ) -> None:
        import logging

        from app.exceptions import ProxmoxError

        option = GPUSummary(mapping_id="gpu0", node="pve-a")

        def boom(_mapping_id, node=None):
            raise ProxmoxError("connection timeout")

        monkeypatch.setattr(gpu_service, "get_gpu_mapping", boom)
        with caplog.at_level(logging.ERROR, logger=gpu_service.__name__):
            assert gpu_service._node_option_for_reservation(option, "pve-a") is None
        assert any(
            "gpu0" in record.getMessage()
            and "pve-a" in record.getMessage()
            and "timeout" in record.getMessage()
            for record in caplog.records
            if record.levelname == "ERROR"
        )

    def test_node_option_propagates_unexpected_error(self, monkeypatch) -> None:
        import pytest

        option = GPUSummary(mapping_id="gpu0", node="pve-a")

        def boom(_mapping_id, node=None):
            raise RuntimeError("bug")

        monkeypatch.setattr(gpu_service, "get_gpu_mapping", boom)
        with pytest.raises(RuntimeError, match="bug"):
            gpu_service._node_option_for_reservation(option, "pve-a")

    def test_multi_node_preserves_best_node_profile_results(self, monkeypatch) -> None:
        from app.schemas.gpu import GPUMappingDetail

        small = GPUProfileOption(
            mdev_type="nvidia-4", vram_mb=4096, max_instances=32, creatable=True
        )
        big = GPUProfileOption(
            mdev_type="nvidia-35", vram_mb=35840, max_instances=4, creatable=True
        )

        def detail(node: str) -> GPUMappingDetail:
            is_a = node == "pve-a"
            return GPUMappingDetail(
                id="gpu0",
                maps=[
                    GPUDeviceMap(node=node, path=f"0000:15:{i // 8:02d}.{i % 8}")
                    for i in range(32)
                ],
                physical_gpu_count=1,
                device_count=32,
                capacity_count=32 if is_a else 4,
                available_count=32 if is_a else 4,
                has_mdev=True,
                mdev_status="mdev",
                total_vram_mb=140 * 1024,
                profiles=[
                    small.model_copy(update={"creatable": is_a}),
                    big.model_copy(update={"creatable": not is_a}),
                ],
            )

        monkeypatch.setattr(
            gpu_service, "get_gpu_mapping", lambda _mapping_id, node=None: detail(node)
        )
        monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {"gpu0": []})
        option = GPUSummary(
            mapping_id="gpu0",
            node="pve-a, pve-b",
            physical_gpu_count=2,
            device_count=64,
            capacity_count=64,
            available_count=64,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=280 * 1024,
            profiles=[small, big],
        )

        (adjusted,) = gpu_service.apply_profile_reservations(
            [option],
            [((1, "pve-b", "gpu0", "nvidia-4"), 1)],
            connection_ids={"pve-a": 1, "pve-b": 1},
        )

        assert adjusted.node == "pve-a"
        assert adjusted.available_count == 32
        assert {
            profile.mdev_type: profile.creatable for profile in adjusted.profiles
        } == {"nvidia-4": True, "nvidia-35": False}

    def test_multi_node_stopped_raw_mdev_fails_closed(self, monkeypatch) -> None:
        from app.schemas.gpu import GPUMappingDetail

        profile = GPUProfileOption(
            mdev_type="nvidia-4", vram_mb=4096, max_instances=32, creatable=True
        )

        def detail(node: str) -> GPUMappingDetail:
            return GPUMappingDetail(
                id="gpu0",
                maps=[
                    GPUDeviceMap(node=node, path=f"0000:15:{i // 8:02d}.{i % 8}")
                    for i in range(32)
                ],
                physical_gpu_count=1,
                device_count=32,
                capacity_count=32,
                available_count=32,
                has_mdev=True,
                mdev_status="mdev",
                total_vram_mb=140 * 1024,
                profiles=[profile],
            )

        monkeypatch.setattr(
            gpu_service, "get_gpu_mapping", lambda _mapping_id, node=None: detail(node)
        )
        monkeypatch.setattr(
            gpu_service,
            "_build_usage_map",
            lambda: {
                "gpu0": [
                    GPUUsageInfo(vmid=1, node="pve-a", status="stopped", mdev_type=""),
                    GPUUsageInfo(vmid=2, node="pve-b", status="stopped", mdev_type=""),
                ]
            },
        )
        option = GPUSummary(
            mapping_id="gpu0",
            node="pve-a, pve-b",
            physical_gpu_count=2,
            device_count=64,
            capacity_count=64,
            available_count=64,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=280 * 1024,
            profiles=[profile],
        )

        (adjusted,) = gpu_service.apply_profile_reservations(
            [option],
            [((1, "pve-a", "gpu0", "nvidia-4"), 1)],
            connection_ids={"pve-a": 1, "pve-b": 1},
        )

        assert adjusted.available_count == 0


class TestBuildGpuHostpci:
    """provisioning 的 GPU 掛載字串：vGPU 未指定規格時自動配最小可建者。"""

    @staticmethod
    def _detail(
        profiles,
        available=5,
        *,
        node="pve1",
        has_mdev=None,
        mdev_status=None,
        total_vram_mb=None,
        physical_gpu_count=1,
        device_count=32,
        capacity_count=32,
        used_count=None,
        is_sriov=True,
    ):
        from app.schemas.gpu import (
            GPUDeviceMap,
            GPUMappingDetail,
            GPUProfileOption,
        )

        options = []
        for profile in profiles:
            data = dict(profile)
            data.setdefault("max_instances", 32)
            options.append(GPUProfileOption(**data))
        if total_vram_mb is None:
            total_vram_mb = max(
                (option.vram_mb * option.max_instances for option in options),
                default=0,
            )
        if has_mdev is None:
            has_mdev = bool(options)
        if mdev_status is None:
            mdev_status = "mdev" if has_mdev or options else "passthrough"
        maps = [
            GPUDeviceMap(node=node, path=f"0000:15:{i // 8:02d}.{i % 8}")
            for i in range(device_count if is_sriov else 1)
        ]
        return GPUMappingDetail(
            id="H200",
            available_count=available,
            capacity_count=capacity_count,
            used_count=(
                max(0, capacity_count - available) if used_count is None else used_count
            ),
            physical_gpu_count=physical_gpu_count,
            device_count=device_count,
            is_sriov=is_sriov,
            has_mdev=has_mdev,
            mdev_status=mdev_status,
            total_vram_mb=total_vram_mb,
            profiles=options,
            maps=maps,
        )

    def _patch(self, monkeypatch, detail):
        from app.exceptions import BadRequestError
        from app.services.proxmox import gpu_service

        def fake_get_gpu_mapping(_mapping_id, *, node=None, connection_id=None):
            # 比照真函式：不帶 node 或 connection_id 時不猜叢集，直接拒絕。
            if node is None and connection_id is None:
                raise BadRequestError(
                    "GPU mapping administration requires node or connection_id"
                )
            return detail

        monkeypatch.setattr(gpu_service, "get_gpu_mapping", fake_get_gpu_mapping)

    def _patch_real_free_slots(
        self, monkeypatch, *, node, usage, unbuilt_requests
    ):
        """用真的 free_slots_by_node：隔離 SQLite、假用量掃描與未建機申請清單。

        只換掉它讀取資料的邊界（節點登記、用量掃描、未建機申請查詢），
        容量計算本身走正式程式；``unbuilt_requests`` 的替身會依
        ``exclude_request_id`` 排除，驗得到正在建的申請不會被算兩次。
        """
        from sqlalchemy.pool import StaticPool
        from sqlmodel import SQLModel, create_engine

        import app.models  # noqa: F401  (註冊所有資料表給 create_all)
        from app.repositories import vm_request as vm_request_repo
        from app.services.proxmox import gpu_assignment_service, gpu_service

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        monkeypatch.setattr(gpu_assignment_service, "engine", engine)
        monkeypatch.setattr(
            gpu_assignment_service, "get_connection_id_for_node", lambda _node: 1
        )
        monkeypatch.setattr(
            gpu_assignment_service,
            "get_nodes_for_connection",
            lambda _connection_id: {node},
        )

        def fake_usage_scan(_node, *, fresh=False):
            return gpu_service.UsageScan(
                usage=usage,
                unreadable_nodes=frozenset(),
                listed_connections=frozenset({1}),
            )

        monkeypatch.setattr(gpu_service, "usage_scan", fake_usage_scan)

        def fake_unbuilt(
            *, session, gpu_mapping_id, window_start, window_end, exclude_request_id=None
        ):
            return [
                request
                for request in unbuilt_requests
                if request.gpu_mapping_id == gpu_mapping_id
                and request.id != exclude_request_id
            ]

        monkeypatch.setattr(
            vm_request_repo,
            "get_unprovisioned_gpu_requests_overlapping_window",
            fake_unbuilt,
        )
        return engine

    @staticmethod
    def _unbuilt_request(request_id, *, profile, node="pve1"):
        from app.models import VMProvisioningStatus

        return SimpleNamespace(
            id=request_id,
            gpu_mapping_id="H200",
            gpu_mdev_profile=profile,
            assigned_node=node,
            desired_node=None,
            provisioning_status=VMProvisioningStatus.idle,
            hostname="vm-gpu",
            vmid=None,
        )

    def test_mapping_double_rejects_unscoped_lookup(self, monkeypatch) -> None:
        import pytest

        from app.exceptions import BadRequestError
        from app.services.proxmox import gpu_service

        self._patch(monkeypatch, self._detail([], available=1))
        with pytest.raises(BadRequestError):
            gpu_service.get_gpu_mapping("H200")

    def test_auto_picks_smallest_creatable(self, monkeypatch) -> None:
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail([
            {"mdev_type": "nvidia-1443", "name": "NVIDIA H200-70C", "vram_mb": 71680, "creatable": False},
            {"mdev_type": "nvidia-1437", "name": "NVIDIA H200-7C", "vram_mb": 7168, "creatable": True},
            {"mdev_type": "nvidia-1436", "name": "NVIDIA H200-4C", "vram_mb": 4096, "creatable": True},
        ])
        self._patch(monkeypatch, detail)
        self._patch_real_free_slots(
            monkeypatch, node="pve1", usage={}, unbuilt_requests=[]
        )
        assert _build_gpu_hostpci("H200", None, node="pve1") == (
            "mapping=H200,mdev=nvidia-1436"
        )

    def test_explicit_profile_kept(self, monkeypatch) -> None:
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail([
            {"mdev_type": "nvidia-1442", "name": "NVIDIA H200-35C", "vram_mb": 35840, "creatable": True},
        ])
        self._patch(monkeypatch, detail)
        self._patch_real_free_slots(
            monkeypatch, node="pve1", usage={}, unbuilt_requests=[]
        )
        assert _build_gpu_hostpci("H200", "nvidia-1442", node="pve1") == (
            "mapping=H200,mdev=nvidia-1442"
        )

    def test_uncreatable_profile_rejected(self, monkeypatch) -> None:
        import pytest

        from app.exceptions import ProxmoxError
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail([
            {"mdev_type": "nvidia-1443", "name": "NVIDIA H200-70C", "vram_mb": 71680, "creatable": False},
        ])
        self._patch(monkeypatch, detail)
        self._patch_real_free_slots(
            monkeypatch, node="pve1", usage={}, unbuilt_requests=[]
        )
        with pytest.raises(ProxmoxError, match="記憶體不足"):
            _build_gpu_hostpci("H200", "nvidia-1443", node="pve1")

    def test_vgpu_full_without_profile_rejected(self, monkeypatch) -> None:
        import pytest

        from app.exceptions import ProxmoxError
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail([
            {"mdev_type": "nvidia-1443", "name": "NVIDIA H200-70C", "vram_mb": 71680, "creatable": False},
        ])
        self._patch(monkeypatch, detail)
        self._patch_real_free_slots(
            monkeypatch, node="pve1", usage={}, unbuilt_requests=[]
        )
        with pytest.raises(ProxmoxError, match="記憶體已滿"):
            _build_gpu_hostpci("H200", None, node="pve1")

    def test_passthrough_without_profiles_unchanged(self, monkeypatch) -> None:
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        self._patch(monkeypatch, self._detail([], available=1))
        assert _build_gpu_hostpci("TeslaM60", None, node="pve1") == "mapping=TeslaM60"

    def test_mdev_with_empty_profiles_cannot_fall_back_to_raw_mapping(
        self, monkeypatch
    ) -> None:
        import pytest

        from app.exceptions import ProxmoxError
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail([], available=1, has_mdev=True, mdev_status="mdev")
        self._patch(monkeypatch, detail)

        with pytest.raises(ProxmoxError):
            _build_gpu_hostpci("H200", None, node="pve1")

    def test_passthrough_status_with_mdev_signal_fails_closed(self, monkeypatch) -> None:
        import pytest

        from app.exceptions import ProxmoxError
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail(
            [], available=1, has_mdev=True, mdev_status="passthrough"
        )
        self._patch(monkeypatch, detail)

        with pytest.raises(ProxmoxError):
            _build_gpu_hostpci("H200", None, node="pve1")

    def test_node_scoped_passthrough_uses_scoped_reservation_total(
        self, monkeypatch
    ) -> None:
        from app.services.proxmox import gpu_assignment_service, provisioning_service

        detail = self._detail([], available=2)
        detail.has_mdev = False
        detail.mdev_status = "passthrough"
        self._patch(monkeypatch, detail)
        calls = []

        def reserved_total(mapping_id, **kwargs):
            calls.append((mapping_id, kwargs))
            return 0

        monkeypatch.setattr(gpu_assignment_service, "reserved_total", reserved_total)
        monkeypatch.setattr(
            provisioning_service, "get_connection_id_for_node", lambda _node: 7
        )

        assert provisioning_service._build_gpu_hostpci(
            "TeslaM60", None, node="pve1"
        ) == "mapping=TeslaM60"
        assert calls == [
            ("TeslaM60", {"node": "pve1", "connection_id": 7})
        ]

    def test_legacy_mdev_uses_profile_aware_validation(self, monkeypatch) -> None:
        import pytest

        from app.exceptions import ProxmoxError
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail(
            [
                {
                    "mdev_type": "nvidia-4",
                    "name": "H200-4C",
                    "vram_mb": 4096,
                    "max_instances": 32,
                    "creatable": True,
                }
            ],
            available=0,
        )
        self._patch(monkeypatch, detail)
        # 32 個 VF 全部被佔用：真實 free_slots_by_node 算出 -1，建機被擋下。
        usage = {
            "H200": [
                GPUUsageInfo(
                    vmid=100 + i, node="pve1", status="running", mdev_type="nvidia-4"
                )
                for i in range(32)
            ]
        }
        self._patch_real_free_slots(
            monkeypatch, node="pve1", usage=usage, unbuilt_requests=[]
        )

        with pytest.raises(ProxmoxError):
            _build_gpu_hostpci("H200", "nvidia-4", node="pve1")

    def test_legacy_passthrough_uses_scoped_reservation_total(self, monkeypatch) -> None:
        from app.services.proxmox import gpu_assignment_service, provisioning_service

        detail = SimpleNamespace(
            available_count=2,
            used_count=0,
            capacity_count=2,
            profiles=[],
            has_mdev=False,
            maps=[],
        )
        self._patch(monkeypatch, detail)
        calls = []

        def reserved_total(mapping_id, **kwargs):
            calls.append((mapping_id, kwargs))
            return 0

        monkeypatch.setattr(gpu_assignment_service, "reserved_total", reserved_total)
        monkeypatch.setattr(
            provisioning_service, "get_connection_id_for_node", lambda _node: 7
        )

        assert provisioning_service._build_gpu_hostpci(
            "TeslaM60", None, node="pve1"
        ) == "mapping=TeslaM60"
        assert calls == [("TeslaM60", {"node": "pve1", "connection_id": 7})]

    def test_node_scoped_provisioning_uses_profile_aware_capacity(
        self, monkeypatch
    ) -> None:
        import pytest

        from app.exceptions import ProxmoxError
        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        detail = self._detail(
            [
                {
                    "mdev_type": "nvidia-9999",
                    "name": "NVIDIA H200-35C",
                    "vram_mb": 35840,
                    "max_instances": 4,
                    "creatable": True,
                }
            ],
            available=0,
            node="pve205",
            device_count=1,
            capacity_count=4,
            is_sriov=False,
        )
        self._patch(monkeypatch, detail)
        # 單一 PCI 位址的卡已建滿 4 個 35C 實例：真實計算剩餘 -1，建機被擋下。
        usage = {
            "H200": [
                GPUUsageInfo(
                    vmid=100 + i,
                    node="pve205",
                    status="running",
                    mdev_type="nvidia-9999",
                )
                for i in range(4)
            ]
        }
        self._patch_real_free_slots(
            monkeypatch, node="pve205", usage=usage, unbuilt_requests=[]
        )

        with pytest.raises(ProxmoxError):
            _build_gpu_hostpci("H200", "nvidia-9999", node="pve205")

    def test_vgpu_last_slot_succeeds_when_own_request_is_excluded(
        self, monkeypatch
    ) -> None:
        """自己的申請已核准、剛好只剩最後一個名額時建機要成功。

        容量 4：PVE 已用 2 個、另有一張未建機申請佔 1 個，本次申請自己
        也佔 1 個。把自己排除後 2 + 1 + 1 = 4 剛好放得下；若把自己的
        申請也算進未建機名額，或把條件寫成 remaining <= 0，就會被誤擋。
        """
        import uuid

        from app.services.proxmox.provisioning_service import _build_gpu_hostpci

        own_id = uuid.uuid4()
        other_id = uuid.uuid4()
        detail = self._detail(
            [
                {
                    "mdev_type": "nvidia-1436",
                    "name": "NVIDIA H200-4C",
                    "vram_mb": 4096,
                    "max_instances": 4,
                    "creatable": True,
                }
            ],
            available=1,
            device_count=1,
            capacity_count=4,
            used_count=2,
            is_sriov=False,
        )
        self._patch(monkeypatch, detail)
        usage = {
            "H200": [
                GPUUsageInfo(
                    vmid=100 + i, node="pve1", status="running", mdev_type="nvidia-1436"
                )
                for i in range(2)
            ]
        }
        unbuilt = [
            self._unbuilt_request(own_id, profile="nvidia-1436"),
            self._unbuilt_request(other_id, profile="nvidia-1436"),
        ]
        self._patch_real_free_slots(
            monkeypatch, node="pve1", usage=usage, unbuilt_requests=unbuilt
        )

        assert _build_gpu_hostpci(
            "H200", "nvidia-1436", node="pve1", vm_request_id=own_id
        ) == "mapping=H200,mdev=nvidia-1436"


class TestListGpuOptionsNodeFilter:
    """list_gpu_options(node=...)：GPU 不可跨 PVE 連線，只回範本同叢集的 GPU。"""

    @staticmethod
    def _mapping(mapping_id: str, node: str):
        from app.schemas.gpu import GPUMappingDetail

        return GPUMappingDetail(
            id=mapping_id,
            description="",
            maps=[GPUDeviceMap(node=node, path="0000:15:00.0")],
        )

    def _patch(self, monkeypatch) -> None:
        node_to_conn = {"pve1": 1, "pve2": 1, "pve9": 2}
        conn_to_nodes = {1: {"pve1", "pve2"}, 2: {"pve9"}}

        def list_gpu_mappings(*, node: str | None = None):
            """帶節點時只問它那條連線。"""
            listed = {
                1: [self._mapping("gpu-a", "pve2")],
                2: [self._mapping("gpu-b", "pve9")],
            }
            if node is not None:
                return listed[node_to_conn[node]]
            return [*listed[1], *listed[2]]

        monkeypatch.setattr(gpu_service, "list_gpu_mappings", list_gpu_mappings)
        monkeypatch.setattr(
            gpu_service, "get_connection_id_for_node", node_to_conn.get
        )
        monkeypatch.setattr(
            gpu_service,
            "get_nodes_for_connection",
            lambda cid: set(conn_to_nodes.get(cid, set())),
        )

    def test_filters_to_template_connection(self, monkeypatch) -> None:
        self._patch(monkeypatch)
        options = gpu_service.list_gpu_options(node="pve1")
        assert [o.mapping_id for o in options] == ["gpu-a"]

    def test_no_node_returns_all(self, monkeypatch) -> None:
        self._patch(monkeypatch)
        options = gpu_service.list_gpu_options()
        assert [o.mapping_id for o in options] == ["gpu-a", "gpu-b"]

    def test_unregistered_node_fails_open(self, monkeypatch) -> None:
        """節點沒登錄在 proxmox_nodes（舊環境）時不過濾，避免藏光所有 GPU。"""
        self._patch(monkeypatch)
        options = gpu_service.list_gpu_options(node="unknown-node")
        assert [o.mapping_id for o in options] == ["gpu-a", "gpu-b"]


class _FakeConfig:
    """模擬 proxmox.nodes(node).qemu(vmid).config.get()，可記錄併發數。"""

    def __init__(self, tracker, config):
        self._tracker = tracker
        self._config = config

    def get(self):
        self._tracker.enter()
        try:
            time.sleep(0.02)
            return self._config
        finally:
            self._tracker.leave()


class _Tracker:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.calls = 0

    def enter(self) -> None:
        with self.lock:
            self.calls += 1
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)

    def leave(self) -> None:
        with self.lock:
            self.inflight -= 1


class _FakeProxmoxVms:
    def __init__(self, tracker, configs) -> None:
        self._tracker = tracker
        self._configs = configs

        outer = self

        class _Cluster:
            class resources:
                @staticmethod
                def get(type=None):
                    return [
                        {"type": "qemu", "vmid": vmid, "node": "pve1",
                         "name": f"vm{vmid}", "status": "running"}
                        for vmid in outer._configs
                    ]

        self.cluster = _Cluster()

    def nodes(self, _node):
        outer = self

        class _Node:
            @staticmethod
            def qemu(vmid):
                class _Qemu:
                    config = _FakeConfig(outer._tracker, outer._configs[vmid])

                return _Qemu()

        return _Node()


class TestBuildUsageMap:
    """掃描每台 VM 的設定是 GPU 管理頁最大的成本：必須併發且短期共用結果。"""

    @staticmethod
    def _patch(monkeypatch, vm_count: int):
        gpu_service._usage_map_cache.entry = None
        tracker = _Tracker()
        configs = {
            1000 + i: {"hostpci0": "mapping=H200,mdev=nvidia-1436,pcie=1"}
            for i in range(vm_count)
        }
        proxmox = _FakeProxmoxVms(tracker, configs)
        monkeypatch.setattr(
            gpu_service, "iter_connection_clients", lambda: [(None, proxmox)]
        )
        return tracker

    def test_configs_are_fetched_concurrently(self, monkeypatch) -> None:
        tracker = self._patch(monkeypatch, 8)
        usage = gpu_service._build_usage_map()
        assert len(usage["H200"]) == 8
        assert tracker.calls == 8
        assert tracker.max_inflight > 1
        gpu_service._usage_map_cache.entry = None

    def test_repeated_calls_reuse_cached_scan(self, monkeypatch) -> None:
        tracker = self._patch(monkeypatch, 4)
        gpu_service._build_usage_map()
        gpu_service._build_usage_map()
        assert tracker.calls == 4
        gpu_service._usage_map_cache.entry = None

    def test_cached_entries_are_not_mutated_by_callers(self, monkeypatch) -> None:
        """_resolve_vram_for_mapping 會寫入 allocated_vram_mb，不可污染快取。"""
        self._patch(monkeypatch, 2)
        first = gpu_service._build_usage_map()
        for entry in first["H200"]:
            entry.allocated_vram_mb = 4096

        second = gpu_service._build_usage_map()
        assert all(entry.allocated_vram_mb == 0 for entry in second["H200"])
        gpu_service._usage_map_cache.entry = None
