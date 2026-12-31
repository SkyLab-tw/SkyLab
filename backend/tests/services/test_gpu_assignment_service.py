"""gpu_assignment_service：機器掛的顯卡、各節點名額、已核准未套用的預留、搬機器的足跡。

PVE 一律用替身（``FakeProxmox`` 換掉模組的 ``proxmox_service``，``gpu_service`` 的
函式用 monkeypatch 換掉）；要資料庫的用記憶體 SQLite。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox.operations import ProxmoxConnectionUnavailableError
from app.models import (
    ProxmoxStorage,
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
)
from app.schemas.gpu import (
    GPUDeviceMap,
    GPUMappingDetail,
    GPUProfileOption,
    GPUSummary,
    GPUUsageInfo,
    VmGpuPublic,
)
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import (
    GpuSpec,
    MachineFootprint,
    PendingGpuChange,
    VmGpu,
)
from app.services.proxmox.gpu_service import MdevProfile

REASON = "Need a GPU for the deep learning course"
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
WINDOW = (NOW, NOW + timedelta(days=30))


class FakeProxmox:
    """``operations`` 的替身：只實作這個模組會呼叫的函式，並記下呼叫。"""

    def __init__(
        self,
        *,
        resources: dict[int, dict] | None = None,
        configs: dict[tuple[str, int], Any] | None = None,
        specs: dict[tuple[str, int], dict] | None = None,
        current_configs: dict[tuple[str, int], Any] | None = None,
        mappings: dict[str, dict] | None = None,
        lookup_errors: dict[int, Exception] | None = None,
    ) -> None:
        self.resources = resources or {}
        self.lookup_errors = lookup_errors or {}
        self.configs = configs or {}
        self.current_configs = current_configs or {}
        self.specs = specs or {}
        self.mappings = mappings or {}
        self.calls: list[tuple[Any, ...]] = []
        self.config_current_calls: list[bool] = []

    def list_all_resources_by_vmid(self) -> dict[int, dict]:
        self.calls.append(("list_all_resources_by_vmid",))
        return {vmid: dict(item) for vmid, item in self.resources.items()}

    def find_resource(self, vmid: int, *, strict: bool = False) -> dict:
        self.calls.append(("find_resource", vmid, strict))
        if vmid in self.lookup_errors:
            raise self.lookup_errors[vmid]
        if vmid not in self.resources:
            raise NotFoundError(f"Resource {vmid} not found")
        return dict(self.resources[vmid])

    def get_config(
        self, node: str, vmid: int, resource_type: str, *, current: bool = False
    ) -> dict:
        self.calls.append(("get_config", node, vmid, resource_type))
        self.config_current_calls.append(current)
        config = (
            self.current_configs.get((node, vmid), self.configs[(node, vmid)])
            if current
            else self.configs[(node, vmid)]
        )
        if isinstance(config, Exception):
            raise config
        return dict(config)

    def get_current_specs(self, node: str, vmid: int, resource_type: str) -> dict:
        self.calls.append(("get_current_specs", node, vmid, resource_type))
        return dict(self.specs[(node, vmid)])

    def get_pci_mapping(self, proxmox: Any, mapping_id: str) -> dict:
        self.calls.append(("get_pci_mapping", proxmox, mapping_id))
        return self.mappings[mapping_id]


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakeProxmox) -> FakeProxmox:
    monkeypatch.setattr(gas, "proxmox_service", fake)
    return fake


def _approved_gpu_request(
    session: Session,
    *,
    vmid: int = 150,
    requested: tuple[tuple[str, str | None], ...] = (),
    target_node: str | None = None,
) -> SpecChangeRequest:
    request = SpecChangeRequest(
        vmid=vmid,
        resource_vmid=vmid,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.gpu,
        reason=REASON,
        status=SpecChangeRequestStatus.approved,
        target_node=target_node,
        created_at=NOW,
    )
    request.gpus = [
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.requested.value,
            position=position,
            mapping_id=mapping_id,
            mdev_profile=mdev_profile,
        )
        for position, (mapping_id, mdev_profile) in enumerate(requested)
    ]
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


# ---------------------------------------------------------------------------
# 純函式
# ---------------------------------------------------------------------------


def test_parse_vm_gpus_skips_raw_host_passthrough() -> None:
    config = {
        "hostpci0": "mapping=gpu0,mdev=nvidia-1436,pcie=1",
        "hostpci1": "0000:01:00.0,pcie=1",
        "hostpci3": "mapping=gpu1",
    }

    gpus = gas.parse_vm_gpus(config)

    assert [gpu.slot for gpu in gpus] == [0, 3]
    assert [(gpu.mapping_id, gpu.mdev_profile) for gpu in gpus] == [
        ("gpu0", "nvidia-1436"),
        ("gpu1", None),
    ]
    assert gpus[0].raw == "mapping=gpu0,mdev=nvidia-1436,pcie=1"
    assert gas.has_foreign_passthrough(config) is True


def test_parse_vm_gpus_sorts_slots_numerically() -> None:
    config = {"hostpci10": "mapping=gpu1", "hostpci2": "mapping=gpu0", "net0": "x"}

    assert [gpu.slot for gpu in gas.parse_vm_gpus(config)] == [2, 10]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"hostpci0": "mapping=gpu0,pcie=1"}, False),
        ({"hostpci0": "host=0000:01:00.0"}, True),
        ({"usb0": "host=1-2"}, True),
        ({"usb0": "058f:6387"}, True),
        ({"usb0": "host=spice"}, False),
        ({"usb0": "spice"}, False),
        ({"usb1": "mapping=usbkey"}, False),
        ({}, False),
    ],
)
def test_has_foreign_passthrough(config: dict, expected: bool) -> None:
    assert gas.has_foreign_passthrough(config) is expected


def test_hostpci_value_adds_pcie_only_on_q35() -> None:
    spec = GpuSpec("gpu0", "nvidia-1")

    assert (
        gas.hostpci_value(spec, machine="pc-q35-9.0+pve1")
        == "mapping=gpu0,mdev=nvidia-1,pcie=1"
    )
    assert gas.hostpci_value(spec, machine=None) == "mapping=gpu0,mdev=nvidia-1"
    assert gas.hostpci_value(GpuSpec("gpu1"), machine="q35") == "mapping=gpu1,pcie=1"


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("q35", True),
        ("pc-q35-9.0+pve1", True),
        ("type=q35,viommu=virtio", True),
        ("viommu=intel", False),
        ("pc-i440fx-9.0", False),
        ("", False),
        (None, False),
    ],
)
def test_is_q35_machine(machine: object, expected: bool) -> None:
    assert gas.is_q35_machine(machine) is expected


def test_first_free_slot_counts_foreign_entries_as_taken() -> None:
    assert (
        gas.first_free_slot({"hostpci0": "mapping=gpu0", "hostpci1": "0000:01:00.0"})
        == 2
    )
    assert gas.first_free_slot({"hostpci0": "mapping=gpu0", "hostpci2": "x"}) == 1
    full = {f"hostpci{slot}": "mapping=gpu0" for slot in range(gas.HOSTPCI_SLOTS)}
    assert gas.first_free_slot(full) is None


def test_same_gpus_ignores_slot_and_order() -> None:
    attached = [
        VmGpu(0, "gpu0", None, "mapping=gpu0"),
        VmGpu(3, "gpu1", None, "mapping=gpu1"),
    ]

    assert gas.same_gpus([GpuSpec("gpu1"), GpuSpec("gpu0")], attached) is True
    assert gas.same_gpus([GpuSpec("gpu0"), GpuSpec("gpu0")], [GpuSpec("gpu0")]) is False
    # 直通卡的 "" 與 None 視為同一個
    assert gas.same_gpus([GpuSpec("gpu0", "")], [GpuSpec("gpu0")]) is True
    assert gas.same_gpus([GpuSpec("gpu0", "nvidia-1")], [GpuSpec("gpu0")]) is False


# ---------------------------------------------------------------------------
# 查 PVE
# ---------------------------------------------------------------------------


def test_list_vm_gpus_reads_config_and_propagates_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install(
        monkeypatch,
        FakeProxmox(
            configs={
                ("pve-a", 150): {"hostpci0": "mapping=gpu0,pcie=1", "cores": 4},
                ("pve-a", 151): ProxmoxError("config unavailable"),
            }
        ),
    )

    assert gas.list_vm_gpus("pve-a", 150) == [
        VmGpu(0, "gpu0", None, "mapping=gpu0,pcie=1")
    ]
    assert ("get_config", "pve-a", 150, "qemu") in fake.calls
    with pytest.raises(ProxmoxError):
        gas.list_vm_gpus("pve-a", 151)


@pytest.mark.real_gpu_attachments
def test_attached_mapping_ids_reads_the_machines_own_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """找到機器所在的節點後直接讀它的設定；同一張卡掛兩次就列兩次。"""
    fake = _install(
        monkeypatch,
        FakeProxmox(
            resources={150: {"vmid": 150, "node": "pve-b", "type": "qemu"}},
            configs={
                ("pve-b", 150): {
                    "hostpci0": "mapping=gpu1,mdev=nvidia-1436",
                    "hostpci1": "0000:01:00.0",
                    "hostpci2": "mapping=gpu0,pcie=1",
                    "hostpci3": "mapping=gpu1",
                }
            },
        ),
    )

    assert gas.attached_mapping_ids(150) == ["gpu1", "gpu0", "gpu1"]
    assert fake.calls == [
        ("find_resource", 150, True),
        ("get_config", "pve-b", 150, "qemu"),
    ]


@pytest.mark.real_gpu_attachments
def test_attached_mapping_ids_lxc_has_no_cards_and_skips_the_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install(
        monkeypatch,
        FakeProxmox(resources={160: {"vmid": 160, "node": "pve-a", "type": "lxc"}}),
    )

    assert gas.attached_mapping_ids(160) == []
    assert fake.calls == [("find_resource", 160, True)]


@pytest.mark.real_gpu_attachments
def test_attached_mapping_ids_propagates_lookup_and_config_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """找不到機器、讀不到設定都往上拋：呼叫端靠它判斷「沒掛卡就放行」，不可當成沒掛卡。"""
    _install(
        monkeypatch,
        FakeProxmox(
            resources={151: {"vmid": 151, "node": "pve-a", "type": "qemu"}},
            configs={("pve-a", 151): ProxmoxError("config unavailable")},
        ),
    )

    with pytest.raises(ProxmoxError):
        gas.attached_mapping_ids(151)
    with pytest.raises(NotFoundError):
        gas.attached_mapping_ids(999)


@pytest.mark.real_gpu_attachments
def test_attached_mapping_ids_unreachable_connection_is_not_reported_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """機器所在的連線連不上：用嚴格查找，拋「連線無法使用」而不是「找不到機器」。"""
    fake = _install(
        monkeypatch,
        FakeProxmox(
            lookup_errors={
                152: ProxmoxConnectionUnavailableError(
                    "Resource 152 not found while Proxmox connection(s) [2] are unavailable"
                )
            }
        ),
    )

    with pytest.raises(ProxmoxConnectionUnavailableError):
        gas.attached_mapping_ids(152)
    assert fake.calls == [("find_resource", 152, True)]


def _vgpu_option(mapping_id: str = "gpu0", **fields: Any) -> GPUSummary:
    values: dict[str, Any] = {
        "mapping_id": mapping_id,
        "model": "NVIDIA H200",
        "has_mdev": True,
        "profiles": [
            GPUProfileOption(mdev_type="nvidia-4", name="NVIDIA H200-4C", vram_mb=4096)
        ],
    }
    values.update(fields)
    return GPUSummary(**values)


def _mapping_detail(
    status: str = "mdev", **fields: Any
) -> GPUMappingDetail:
    values: dict[str, Any] = {
        "id": "gpu0",
        "has_mdev": status == "mdev",
        "mdev_status": status,
    }
    values.update(fields)
    return GPUMappingDetail(**values)


def test_creatable_profiles_probes_the_given_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install(
        monkeypatch,
        FakeProxmox(
            mappings={
                "gpu0": {
                    "id": "gpu0",
                    "map": [
                        "node=pve-a,path=0000:01:00.0,id=10de:2335",
                        "node=pve-b,path=0000:81:00.0,id=10de:2335",
                    ],
                }
            }
        ),
    )
    detail_nodes: list[str | None] = []
    probes: list[tuple[str, str]] = []

    def get_gpu_mapping(mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        detail_nodes.append(node)
        return _mapping_detail("mdev")

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile]:
        probes.append((node, path))
        return {
            "nvidia-8": MdevProfile("NVIDIA H200-8C", 8192, 16),
            "nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32),
        }

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)
    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")

    assert gas.creatable_profiles_on("pve-b", "gpu0") == ["nvidia-4", "nvidia-8"]
    assert probes == [("pve-b", "0000:81:00.0")]
    assert detail_nodes == ["pve-b"]
    assert ("get_pci_mapping", "client-pve-b", "gpu0") in fake.calls


def test_creatable_profiles_none_for_bare_card_empty_for_failed_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        FakeProxmox(
            mappings={"gpu0": {"id": "gpu0", "map": ["node=pve-a,path=0000:01:00.0"]}}
        ),
    )
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    probes: list[tuple[str, str]] = []

    def failed_probe(node: str, path: str) -> None:
        probes.append((node, path))
        return None

    monkeypatch.setattr(gpu_service, "_get_mdev_types", failed_probe)

    # 這個節點的明細是裸直通卡，不必探測
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail("passthrough"),
    )
    assert gas.creatable_profiles_on("pve-a", "gpu0") is None
    assert probes == []

    # 是 vGPU 而探測失敗：當成「現在建不出任何規格」，不可當成裸直通
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail("mdev"),
    )
    assert gas.creatable_profiles_on("pve-a", "gpu0") == []
    assert probes == [("pve-a", "0000:01:00.0")]


def test_creatable_profiles_probes_vgpu_card_even_without_profile_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """後端剛重啟、型錄還是空的，而 mapping 第一個裝置那張卡已滿（明細的
    ``profiles`` 是空的、狀態仍是 mdev）：其他節點仍要照常探測。"""
    _install(
        monkeypatch,
        FakeProxmox(
            mappings={
                "gpu0": {
                    "id": "gpu0",
                    "map": [
                        "node=pve-a,path=0000:01:00.0",
                        "node=pve-b,path=0000:81:00.0",
                    ],
                }
            }
        ),
    )
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail("mdev", profiles=[]),
    )
    probes: list[tuple[str, str]] = []

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile]:
        probes.append((node, path))
        return {"nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32)}

    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)

    assert gas.creatable_profiles_on("pve-b", "gpu0") == ["nvidia-4"]
    assert probes == [("pve-b", "0000:81:00.0")]


def test_creatable_profiles_unknown_status_fails_closed_with_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail(
            "unknown",
            profiles=[GPUProfileOption(mdev_type="nvidia-4", vram_mb=4096)],
        ),
    )

    def unexpected_probe(_node: str, _path: str):
        raise AssertionError("unknown status must not probe or become usable")

    monkeypatch.setattr(gpu_service, "_get_mdev_types", unexpected_probe)

    assert gas.creatable_profiles_on("pve-a", "gpu0") == []


def test_creatable_profiles_state_distinguishes_probe_failure_from_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """探測失敗要和卡真的滿了分開：前者 unknown，後者只是空清單。"""
    _install(
        monkeypatch,
        FakeProxmox(
            mappings={"gpu0": {"id": "gpu0", "map": ["node=pve-a,path=0000:01:00.0"]}}
        ),
    )
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail("mdev"),
    )

    # 探測逾時：unknown，舊介面仍回空清單（不可當成裸直通）
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: None)
    state = gas.creatable_profiles_state("pve-a", "gpu0")
    assert state == gas.CreatableProfilesResult([], unknown=True)
    assert gas.creatable_profiles_on("pve-a", "gpu0") == []

    # 探測成功但沒有可建規格：卡滿了，不是未知
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})
    assert gas.creatable_profiles_state("pve-a", "gpu0") == gas.CreatableProfilesResult(
        [], unknown=False
    )

    # 明細讀不到：unknown
    def failing_detail(_mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        raise ProxmoxError("connection reset")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", failing_detail)
    assert gas.creatable_profiles_state("pve-a", "gpu0").unknown is True
    assert gas.creatable_profiles_on("pve-a", "gpu0") == []


def test_creatable_profiles_uses_given_node_not_first_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mapping 第一個節點探測失敗（unknown），要用的節點仍要照常探測。"""
    _install(
        monkeypatch,
        FakeProxmox(
            mappings={
                "gpu0": {
                    "id": "gpu0",
                    "map": [
                        "node=pve-a,path=0000:01:00.0",
                        "node=pve-b,path=0000:81:00.0",
                    ],
                }
            }
        ),
    )
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")

    def unexpected_options(_node: str | None = None):
        raise AssertionError("must not use the global first-node option")

    monkeypatch.setattr(gpu_service, "list_gpu_options", unexpected_options)
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail("mdev"),
    )
    probes: list[tuple[str, str]] = []

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile]:
        probes.append((node, path))
        return {"nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32)}

    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)

    assert gas.creatable_profiles_on("pve-b", "gpu0") == ["nvidia-4"]
    assert probes == [("pve-b", "0000:81:00.0")]


def _install_two_card_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一節點兩張 H200：bus 0000:41 與 0000:81。"""
    _install(
        monkeypatch,
        FakeProxmox(
            mappings={
                "gpu0": {
                    "id": "gpu0",
                    "map": [
                        "node=pve-a,path=0000:41:00.0",
                        "node=pve-a,path=0000:81:00.0",
                    ],
                }
            }
        ),
    )
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: _mapping_detail("mdev"),
    )


def test_creatable_profiles_merges_second_card_when_first_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一張卡探測回空（已滿）時，第二張卡仍可建的規格要合併進來。"""
    _install_two_card_node(monkeypatch)

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile] | None:
        if path.startswith("0000:41"):
            return {}
        return {"nvidia-9999": MdevProfile("NVIDIA H200-35C", 35840, 4)}

    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)

    state = gas.creatable_profiles_state("pve-a", "gpu0")
    assert "nvidia-9999" in state.profiles
    assert state.unknown is False


def test_creatable_profiles_merges_second_card_when_first_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一張卡探測失敗（None）時，第二張成功就不算 unknown。"""
    _install_two_card_node(monkeypatch)

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile] | None:
        if path.startswith("0000:41"):
            return None
        return {"nvidia-9999": MdevProfile("NVIDIA H200-35C", 35840, 4)}

    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)

    state = gas.creatable_profiles_state("pve-a", "gpu0")
    assert "nvidia-9999" in state.profiles
    assert state.unknown is False


def test_creatable_profiles_unknown_when_success_is_empty_but_another_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功卡合併後是空的、但有卡探測失敗時，仍是 unknown，不是真的滿了。"""
    _install_two_card_node(monkeypatch)

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile] | None:
        if path.startswith("0000:41"):
            return None
        return {}

    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)

    assert gas.creatable_profiles_state("pve-a", "gpu0") == gas.CreatableProfilesResult(
        [], unknown=True
    )


def test_describe_gpus_fills_model_and_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    option_nodes: list[str | None] = []

    def list_gpu_options(node: str | None = None) -> list[GPUSummary]:
        option_nodes.append(node)
        return [
            _vgpu_option("gpu0"),
            GPUSummary(mapping_id="gpu1", model="RTX 4090"),
        ]

    monkeypatch.setattr(gpu_service, "list_gpu_options", list_gpu_options)
    gpus = [
        VmGpu(0, "gpu0", "nvidia-4", "mapping=gpu0,mdev=nvidia-4"),
        VmGpu(1, "gpu0", "nvidia-9", "mapping=gpu0,mdev=nvidia-9"),
        VmGpu(2, "gpu1", None, "mapping=gpu1"),
        VmGpu(5, "gone", "nvidia-4", "mapping=gone,mdev=nvidia-4"),
    ]

    assert gas.describe_gpus("pve-a", gpus) == [
        VmGpuPublic(
            slot=0,
            mapping_id="gpu0",
            mdev_profile="nvidia-4",
            model="NVIDIA H200",
            profile_name="NVIDIA H200-4C",
            vram_mb=4096,
        ),
        VmGpuPublic(
            slot=1,
            mapping_id="gpu0",
            mdev_profile="nvidia-9",
            model="NVIDIA H200",
            profile_name="nvidia-9",
            vram_mb=0,
        ),
        VmGpuPublic(
            slot=2,
            mapping_id="gpu1",
            mdev_profile=None,
            model="RTX 4090",
            profile_name="",
            vram_mb=0,
        ),
        VmGpuPublic(
            slot=5,
            mapping_id="gone",
            mdev_profile="nvidia-4",
            model="gone",
            profile_name="nvidia-4",
            vram_mb=0,
        ),
    ]
    assert option_nodes == ["pve-a"]
    # 沒有卡就不必查選項
    assert gas.describe_gpus("pve-a", []) == []
    assert option_nodes == ["pve-a"]


# ---------------------------------------------------------------------------
# 已核准未套用的預留
# ---------------------------------------------------------------------------


_GIB = 1024**3
_MIB = 1024**2


def _entry(vmid: int = 150, node: str = "pve-a", **fields: Any) -> dict[str, Any]:
    """cluster/resources 的一筆 qemu 條目；預設 4 核、8 GB、32 GB 開機碟。"""
    values: dict[str, Any] = {
        "vmid": vmid,
        "node": node,
        "type": "qemu",
        "maxcpu": 4,
        "maxmem": 8192 * _MIB,
        "maxdisk": 32 * _GIB,
    }
    values.update(fields)
    return values


def test_pending_change_counts_only_increase_when_staying(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _install(monkeypatch, FakeProxmox(resources={150: _entry()}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {150: ["gpu0"]})
    request = _approved_gpu_request(session, requested=(("gpu0", None), ("gpu0", None)))

    # 不搬移的不在別的節點佔 CPU／記憶體／磁碟，大小一律 0
    assert gas.pending_gpu_changes(session) == [
        PendingGpuChange(
            request_id=request.id,
            vmid=150,
            node="pve-a",
            source_node="pve-a",
            moving=False,
            slots={"gpu0": 1},
            cpu_cores=0.0,
            memory_bytes=0,
            disk_gb=0,
        )
    ]

    request.target_node = "pve-b"
    session.add(request)
    session.commit()

    assert gas.pending_gpu_changes(session) == [
        PendingGpuChange(
            request_id=request.id,
            vmid=150,
            node="pve-b",
            source_node="pve-a",
            moving=True,
            slots={"gpu0": 2},
            cpu_cores=4.0,
            memory_bytes=8192 * _MIB,
            disk_gb=32,
        )
    ]


def test_pending_change_carries_machine_size_from_cluster_entry(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    # 開機碟多 1 byte 就進位成下一個 GiB
    _install(
        monkeypatch,
        FakeProxmox(
            resources={150: _entry(maxcpu=6, maxmem=12 * _GIB, maxdisk=40 * _GIB + 1)}
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    _approved_gpu_request(session, requested=(("gpu0", None),), target_node="pve-b")

    [change] = gas.pending_gpu_changes(session)

    assert (change.cpu_cores, change.memory_bytes, change.disk_gb) == (
        6.0,
        12 * _GIB,
        41,
    )


def test_pending_change_missing_size_fields_are_zero(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """節點離線時 PVE 給的條目會少這些欄位：填 0、記 warning，不拋錯。"""
    entry = _entry(maxcpu="n/a")
    del entry["maxmem"], entry["maxdisk"]
    _install(monkeypatch, FakeProxmox(resources={150: entry}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    _approved_gpu_request(session, requested=(("gpu0", None),), target_node="pve-b")

    with caplog.at_level("WARNING", logger=gas.__name__):
        [change] = gas.pending_gpu_changes(session)

    assert (change.cpu_cores, change.memory_bytes, change.disk_gb) == (0.0, 0, 0)
    warned = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    for field in ("maxcpu", "maxmem", "maxdisk"):
        assert any(
            field in text and "150" in text and "pve-a" in text for text in warned
        ), field


@pytest.mark.parametrize("target_node", [None, "pve-a"], ids=["no-target", "same-node"])
def test_pending_change_not_moving_does_not_read_sizes(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    caplog: pytest.LogCaptureFixture,
    target_node: str | None,
) -> None:
    """不搬移的申請不讀大小：條目缺欄位也不記 warning。"""
    entry = _entry(maxcpu="n/a")
    del entry["maxmem"], entry["maxdisk"]
    _install(monkeypatch, FakeProxmox(resources={150: entry}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    _approved_gpu_request(session, requested=(("gpu0", None),), target_node=target_node)

    with caplog.at_level("WARNING", logger=gas.__name__):
        [change] = gas.pending_gpu_changes(session)

    assert change.moving is False
    assert change.slots == {"gpu0": 1}
    assert (change.cpu_cores, change.memory_bytes, change.disk_gb) == (0.0, 0, 0)
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_pending_change_skips_machine_gone_from_pve(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _install(monkeypatch, FakeProxmox(resources={}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    _approved_gpu_request(session, requested=(("gpu0", None),))

    assert gas.pending_gpu_changes(session) == []


def test_pending_change_skips_machine_on_unreachable_connection(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """另一條連線斷線時，寬鬆清單只回 A 的機器：B 的申請略過，A 照常算預留。"""
    _install(monkeypatch, FakeProxmox(resources={150: _entry()}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {150: ["gpu0"]})
    _approved_gpu_request(session, vmid=150, requested=(("gpu0", None),))
    _approved_gpu_request(session, vmid=151, requested=(("gpu0", None),))

    changes = gas.pending_gpu_changes(session)

    assert [change.vmid for change in changes] == [150]


def test_pending_changes_without_requests_do_not_ask_pve(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    fake = _install(monkeypatch, FakeProxmox())

    def unexpected() -> dict:
        raise AssertionError("PVE should not be asked")

    monkeypatch.setattr(gpu_service, "mappings_by_vmid", unexpected)

    assert gas.pending_gpu_changes(session) == []
    assert gas.reserved_slots(session) == {}
    assert fake.calls == []


def test_reserved_slots_groups_by_mapping_and_node(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _install(
        monkeypatch,
        FakeProxmox(
            resources={
                150: {"vmid": 150, "node": "pve-a"},
                151: {"vmid": 151, "node": "pve-a"},
                152: {"vmid": 152, "node": "pve-b"},
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {152: ["gpu0"]})
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 7)
    first = _approved_gpu_request(
        session, vmid=150, requested=(("gpu0", None), ("gpu1", None))
    )
    _approved_gpu_request(
        session, vmid=151, requested=(("gpu0", "nvidia-4"),), target_node="pve-b"
    )
    # 152 已經掛著 gpu0、留在原節點：不必再預留
    _approved_gpu_request(session, vmid=152, requested=(("gpu0", None),))
    # 153 已不在 PVE
    _approved_gpu_request(session, vmid=153, requested=(("gpu0", None),))

    assert gas.reserved_slots(session) == {
        (7, "pve-a", "gpu0", None): 1,
        (7, "pve-a", "gpu1", None): 1,
        (7, "pve-b", "gpu0", "nvidia-4"): 1,
    }
    assert gas.reserved_slots(session, exclude_request_id=first.id) == {
        (7, "pve-b", "gpu0", "nvidia-4"): 1
    }


def test_reserved_slots_use_connection_node_and_profile_keys(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _install(
        monkeypatch,
        FakeProxmox(
            resources={
                150: _entry(vmid=150, node="pve-a"),
                151: _entry(vmid=151, node="pve-a"),
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas,
        "get_connection_id_for_node",
        lambda node: {"pve-a": 1, "pve-b": 1, "pve-c": 2}.get(node),
    )
    _approved_gpu_request(
        session,
        vmid=150,
        requested=(("gpu0", "nvidia-35"),),
        target_node="pve-b",
    )
    _approved_gpu_request(
        session,
        vmid=151,
        requested=(("gpu0", "nvidia-4"),),
        target_node="pve-b",
    )

    assert gas.reserved_slots(session) == {
        (1, "pve-b", "gpu0", "nvidia-35"): 1,
        (1, "pve-b", "gpu0", "nvidia-4"): 1,
    }


def test_pending_change_does_not_reserve_retained_profile(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _install(monkeypatch, FakeProxmox(resources={150: _entry()}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {150: ["gpu0"]})
    monkeypatch.setattr(
        gpu_service,
        "gpu_rows_by_vmid",
        lambda: {150: [("gpu0", "nvidia-4")]},
        raising=False,
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    request = _approved_gpu_request(
        session,
        vmid=150,
        requested=(("gpu0", "nvidia-4"), ("gpu1", "nvidia-35")),
    )
    request.gpus.append(
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.current.value,
            position=0,
            mapping_id="gpu0",
            mdev_profile="nvidia-4",
        )
    )
    session.add(request)
    session.commit()

    assert gas.reserved_slots(session) == {
        (1, "pve-a", "gpu1", "nvidia-35"): 1,
    }


def test_pending_change_profile_drift_falls_back_conservatively(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _install(monkeypatch, FakeProxmox(resources={150: _entry()}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {150: ["gpu0"]})
    monkeypatch.setattr(
        gpu_service,
        "gpu_rows_by_vmid",
        lambda: {150: [("gpu0", "nvidia-35")]},
        raising=False,
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    request = _approved_gpu_request(
        session,
        vmid=150,
        requested=(("gpu0", "nvidia-4"), ("gpu1", "nvidia-35")),
    )
    request.gpus.append(
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.current.value,
            position=0,
            mapping_id="gpu0",
            mdev_profile="nvidia-4",
        )
    )
    session.add(request)
    session.commit()

    reserved = gas.reserved_slots(session)

    # PVE currently has nvidia-35, so the nvidia-4 snapshot cannot be trusted.
    # The fallback must still reserve the profile required by the request.
    assert (1, "pve-a", "gpu0", "nvidia-4") in reserved


def test_pending_change_partially_applied_does_not_double_reserve(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """部分套用後已掛上所要規格的那張，已算在用量裡，不可再預留一次。"""
    _install(monkeypatch, FakeProxmox(resources={150: _entry()}))
    monkeypatch.setattr(
        gpu_service,
        "gpu_rows_by_vmid",
        lambda: {150: [("gpu0", "nvidia-4")]},
        raising=False,
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    request = _approved_gpu_request(
        session,
        vmid=150,
        requested=(("gpu0", "nvidia-4"), ("gpu1", "nvidia-35")),
    )
    # current 快照是搬移前的舊卡，和現況不同，走 fallback 路徑
    request.gpus.append(
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.current.value,
            position=0,
            mapping_id="gpu0",
            mdev_profile="nvidia-35",
        )
    )
    session.add(request)
    session.commit()

    assert gas.reserved_slots(session) == {
        (1, "pve-a", "gpu1", "nvidia-35"): 1,
    }


def test_pending_change_unknown_profile_attached_still_reserves_explicit(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """沒有 current 快照時 attached 只有 mapping ID：指定規格仍要預留，
    不可假設掛著的就是所要的規格。"""
    _install(monkeypatch, FakeProxmox(resources={150: _entry()}))
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {150: ["gpu0"]})
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    _approved_gpu_request(
        session, vmid=150, requested=(("gpu0", "nvidia-4"),)
    )

    assert gas.reserved_slots(session) == {
        (1, "pve-a", "gpu0", "nvidia-4"): 1,
    }


@pytest.mark.real_gpu_reservations
def test_reserved_total_sums_every_node(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    sessions: list[Any] = []

    def reserved_slots(
        session: Session, *, exclude_request_id: uuid.UUID | None = None
    ) -> dict[tuple[str, str], int]:
        sessions.append((session, exclude_request_id))
        return {("gpu0", "pve-a"): 1, ("gpu0", "pve-b"): 2, ("gpu1", "pve-a"): 5}

    monkeypatch.setattr(gas, "engine", engine)
    monkeypatch.setattr(gas, "reserved_slots", reserved_slots)

    assert gas.reserved_total("gpu0") == 3
    assert gas.reserved_total("gpu9") == 0
    assert all(isinstance(s, Session) and excluded is None for s, excluded in sessions)


@pytest.mark.real_gpu_reservations
def test_reserved_total_filters_connection_node_and_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gas,
        "reserved_slots",
        lambda _session: {
            (1, "pve-a", "gpu0", "nvidia-35"): 2,
            (1, "pve-b", "gpu0", "nvidia-35"): 3,
            (2, "pve-a", "gpu0", "nvidia-35"): 5,
            (1, "pve-a", "gpu0", "nvidia-4"): 7,
        },
    )

    assert gas.reserved_total(
        "gpu0", node="pve-a", connection_id=1, mdev_profile="nvidia-35"
    ) == 2
    assert gas.reserved_total(
        "gpu0", node="pve-b", connection_id=1, mdev_profile="nvidia-35"
    ) == 3
    assert gas.reserved_total(
        "gpu0", node="pve-a", connection_id=2, mdev_profile="nvidia-35"
    ) == 5
    assert gas.reserved_total(
        "gpu0", node="pve-a", connection_id=1, mdev_profile="nvidia-4"
    ) == 7


@pytest.mark.real_gpu_reservations
def test_reserved_total_includes_unknown_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gas,
        "reserved_slots",
        lambda _session: {
            (None, "pve-a", "gpu0", "nvidia-35"): 2,
            (1, "pve-b", "gpu0", "nvidia-35"): 3,
        },
    )

    assert gas.reserved_total(
        "gpu0", node="pve-a", connection_id=1, mdev_profile="nvidia-35"
    ) == 2


def test_apply_change_reservations_never_negative(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    monkeypatch.setattr(
        gas,
        "reserved_slots",
        lambda session, *, exclude_request_id=None: {
            ("gpu0", "pve-a"): 1,
            ("gpu0", "pve-b"): 1,
        },
    )
    options = [
        GPUSummary(mapping_id="gpu0", available_count=1, used_count=1),
        GPUSummary(mapping_id="gpu1", available_count=3),
    ]

    adjusted = gas.apply_change_reservations(session, options)

    assert [(o.mapping_id, o.available_count) for o in adjusted] == [
        ("gpu0", 0),
        ("gpu1", 3),
    ]
    # 預留 2 張但只剩 1 張可扣：已用只加實際扣掉的 1 張，也不超過容量
    assert [o.used_count for o in adjusted] == [1, 0]
    assert options[0].available_count == 1  # 原本的物件不被改
    assert options[0].used_count == 1


def test_apply_change_reservations_moves_slots_into_used(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """已用與可用一起調整，不會出現「已用 0、可用 1、容量 2」這種對不上的數字。"""
    monkeypatch.setattr(
        gas,
        "reserved_slots",
        lambda session, *, exclude_request_id=None: {("gpu0", "pve-a"): 1},
    )
    option = GPUSummary(
        mapping_id="gpu0",
        device_count=2,
        capacity_count=2,
        used_count=0,
        available_count=2,
    )

    [adjusted] = gas.apply_change_reservations(session, [option])

    assert (adjusted.used_count, adjusted.available_count) == (1, 1)


def test_apply_change_reservations_used_falls_back_to_device_count(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    # capacity_count 是 0 時上限退回 device_count
    monkeypatch.setattr(
        gas,
        "reserved_slots",
        lambda session, *, exclude_request_id=None: {("gpu0", "pve-a"): 3},
    )
    option = GPUSummary(
        mapping_id="gpu0",
        device_count=2,
        capacity_count=0,
        used_count=1,
        available_count=3,
    )

    [adjusted] = gas.apply_change_reservations(session, [option])

    assert (adjusted.used_count, adjusted.available_count) == (2, 0)


# ---------------------------------------------------------------------------
# 各節點的名額
# ---------------------------------------------------------------------------


def _slots_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    capacity: dict[str, int],
    used: dict[str, int],
    attached: dict[int, list[str]] | None = None,
    unbuilt: list[Any] | None = None,
    reserved: dict[tuple[Any, ...], int] | None = None,
    nodes: set[str] | None = None,
    unreadable: set[str] | None = None,
) -> dict[str, Any]:
    """假的名額來源；回傳的 dict 記下呼叫時帶的參數。

    ``used``：PVE 上 gpu0 在各節點被佔用的張數（含 VMID 150 自己的）；
    ``attached``：VMID → 掛的 mapping，只用來決定 pve-a 上那幾張裡有幾張是
    150 自己的。兩者組成一次假的用量掃描。
    """
    seen: dict[str, Any] = {}
    cluster_nodes = {"pve-a", "pve-b"} if nodes is None else nodes

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_node_counts",
        lambda mapping_id=None: dict(capacity) if mapping_id == "gpu0" else {},
    )
    own = (attached or {}).get(150, []).count("gpu0")
    usage: dict[str, list[GPUUsageInfo]] = {}
    other = 9000
    for node_name, count in used.items():
        for index in range(count):
            other += 1
            mine = node_name == "pve-a" and index < own
            usage.setdefault("gpu0", []).append(
                GPUUsageInfo(vmid=150 if mine else other, node=node_name)
            )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda node: gpu_service.UsageScan(usage, frozenset(unreadable or ())),
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda node: 7)
    monkeypatch.setattr(
        gas,
        "get_nodes_for_connection",
        lambda connection_id: set(cluster_nodes) if connection_id == 7 else set(),
    )

    def unbuilt_requests(
        *,
        session: Session,
        gpu_mapping_id: str,
        window_start: datetime,
        window_end: datetime,
        exclude_request_id: uuid.UUID | None = None,
    ) -> list[Any]:
        seen["unbuilt"] = (gpu_mapping_id, window_start, window_end, exclude_request_id)
        return list(unbuilt or [])

    def reserved_slots(
        session: Session, *, exclude_request_id: uuid.UUID | None = None
    ) -> dict[tuple[str, str], int]:
        seen["reserved_exclude"] = exclude_request_id
        return dict(reserved or {})

    monkeypatch.setattr(
        gas.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        unbuilt_requests,
    )
    monkeypatch.setattr(gas, "reserved_slots", reserved_slots)

    def passthrough_detail(node: str | None = None) -> GPUMappingDetail:
        names = (node,) if node else tuple(capacity)
        maps = [
            GPUDeviceMap(node=name, path=f"0000:15:{index:02d}.0")
            for name in names
            for index in range(capacity.get(name, 0))
        ]
        count = len(maps)
        return GPUMappingDetail(
            id="gpu0",
            maps=maps,
            physical_gpu_count=count,
            device_count=count,
            capacity_count=count,
            available_count=count,
            has_mdev=False,
            mdev_status="passthrough",
            total_vram_mb=count * 1024,
            used_vram_known=True,
        )

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: passthrough_detail(node),
    )
    return seen


def _free(session: Session, **fields: Any) -> dict[str, int]:
    return gas.free_slots_by_node(
        "gpu0", session=session, node="pve-a", vmid=150, window=WINDOW, **fields
    )


def _patch_mixed_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """140 GB card with 4 GB/32-instance and 35 GB/4-instance profiles."""
    profiles = [
        GPUProfileOption(
            mdev_type="nvidia-4",
            name="NVIDIA H200-4C",
            vram_mb=4 * 1024,
            max_instances=32,
            creatable=True,
        ),
        GPUProfileOption(
            mdev_type="nvidia-35",
            name="NVIDIA H200-35C",
            vram_mb=35 * 1024,
            max_instances=4,
            creatable=True,
        ),
    ]

    def detail(node: str | None = None) -> GPUMappingDetail:
        maps = [
            GPUDeviceMap(
                node=name,
                path=f"0000:{15 if name == 'pve-a' else 81}:{i // 8:02d}.{i % 8}",
            )
            for name in ((node,) if node else ("pve-a", "pve-b"))
            for i in range(32)
        ]
        return GPUMappingDetail(
            id="gpu0",
            maps=maps,
            physical_gpu_count=1 if node else 2,
            device_count=32 if node else 64,
            capacity_count=32 if node else 64,
            available_count=32 if node else 64,
            has_mdev=True,
            mdev_status="mdev",
            total_vram_mb=140 * 1024 if node else 280 * 1024,
            used_vram_mb=0,
            used_vram_known=True,
            profiles=profiles,
        )

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: detail(node),
    )


@pytest.mark.parametrize(
    ("creatable", "waiting", "attaching_now"),
    [
        ({"nvidia-4", "nvidia-35"}, "nvidia-4", "nvidia-4"),
        # 卡上已經有 35 GB 的機器，驅動只再給同一種
        ({"nvidia-35"}, "nvidia-35", "nvidia-35"),
        # 卡滿了：等得到的之後會拿最小的，現在就要掛的沒有東西可以給
        (set(), "nvidia-4", None),
    ],
    ids=["empty-card", "only-big-left", "full-card"],
)
def test_unspecified_profile_counts_as_the_one_it_will_get(
    creatable: set[str], waiting: str, attaching_now: str | None
) -> None:
    detail = GPUMappingDetail(
        id="gpu0",
        has_mdev=True,
        mdev_status="mdev",
        profiles=[
            # 規格不明的不能拿來算名額
            GPUProfileOption(mdev_type="nvidia-0", creatable=True),
            GPUProfileOption(
                mdev_type="nvidia-35",
                vram_mb=35840,
                max_instances=4,
                creatable="nvidia-35" in creatable,
            ),
            GPUProfileOption(
                mdev_type="nvidia-4",
                vram_mb=4096,
                max_instances=32,
                creatable="nvidia-4" in creatable,
            ),
        ],
    )

    profile, _spec, ok = gas._resolve_demand_profile(detail, None, allow_auto=True)
    assert (profile, ok) == (waiting, True)
    profile, _spec, ok = gas._resolve_demand_profile(
        detail, None, allow_auto=True, auto_for_new=True
    )
    assert (profile, ok) == (attaching_now, attaching_now is not None)


def test_free_slots_uses_passed_unbuilt_requests_without_querying(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    # 傳入 unbuilt_requests 時不查資料庫：repo 假資料有預留，傳空清單
    # 仍要回傳完整名額。
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 32, "pve-b": 32},
        used={},
        unbuilt=[
            SimpleNamespace(
                assigned_node="pve-a", desired_node="pve-a", gpu_mdev_profile=None
            )
        ],
    )
    assert _free(session, unbuilt_requests=[]) == {"pve-a": 32, "pve-b": 32}
    assert _free(session) == {"pve-a": 31, "pve-b": 32}


def test_free_slots_reserve_only_what_an_unspecified_request_will_get(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """沒指定規格、還沒建機的申請不可以把整張空卡都算掉。容量帳（班級預留、顯卡調整
    搬移）把同樣的申請當成 reservation 傳進來，算法要一樣。"""
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 32, "pve-b": 32},
        used={},
        unbuilt=[
            SimpleNamespace(
                assigned_node="pve-a", desired_node="pve-a", gpu_mdev_profile=None
            )
        ],
    )
    _patch_mixed_profiles(monkeypatch)
    assert _free(session) == {"pve-a": 31, "pve-b": 32}

    combined = gpu_service.get_gpu_mapping("gpu0", node="pve-a")
    monkeypatch.setattr(gpu_service, "list_gpu_mappings", lambda: [combined])
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(
        gpu_service,
        "_get_mdev_types",
        lambda _node, _path: {
            "nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32),
            "nvidia-35": MdevProfile("NVIDIA H200-35C", 35 * 1024, 4),
        },
    )
    assert gas.get_gpu_free_slots_by_node([((7, "pve-a", "gpu0", None), 1)]) == {
        "pve-a": 31
    }


def test_free_slots_non_sriov_mdev_card_allows_multiple_instances(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """單一 PCI 位址的 mdev 卡：一個位址能建多個實例，不可用位址數當上限。"""
    _slots_env(monkeypatch, capacity={"pve-a": 1, "pve-b": 1}, used={})

    def detail(node: str | None = None) -> GPUMappingDetail:
        name = node or "pve-a"
        return GPUMappingDetail(
            id="gpu0",
            maps=[GPUDeviceMap(node=name, path="0000:01:00.0")],
            physical_gpu_count=1,
            device_count=1,
            capacity_count=4,
            has_mdev=True,
            mdev_status="mdev",
            is_sriov=False,
            total_vram_mb=16 * 1024,
            used_vram_mb=0,
            used_vram_known=True,
            profiles=[
                GPUProfileOption(
                    mdev_type="nvidia-4",
                    name="NVIDIA T4-4C",
                    vram_mb=4096,
                    max_instances=4,
                    creatable=True,
                )
            ],
        )

    monkeypatch.setattr(
        gpu_service, "get_gpu_mapping", lambda _mapping_id, node=None: detail(node)
    )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda _node: gpu_service.UsageScan(
            {
                "gpu0": [
                    GPUUsageInfo(
                        vmid=9001, node="pve-a", status="running", mdev_type="nvidia-4"
                    )
                ]
            },
            frozenset(),
        ),
    )

    # 已掛一張，還能再建 3 個（不是位址數 1 - 1 = 0）
    assert _free(session) == {"pve-a": 3, "pve-b": 4}


def test_free_slots_by_node_raw_mdev_usage_fails_closed(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 32, "pve-b": 32},
        used={"pve-a": 1},
    )
    _patch_mixed_profiles(monkeypatch)

    # The sole attached VM has raw mapping= with no mdev type. A valid profile
    # catalog does not make that usage safe to ignore.
    assert _free(session) == {"pve-a": 0, "pve-b": 32}


def test_shared_free_slots_honor_unreadable_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_mixed_profiles(monkeypatch)
    detail_a = gpu_service.get_gpu_mapping("gpu0", node="pve-a")
    detail_b = gpu_service.get_gpu_mapping("gpu0", node="pve-b")
    combined = detail_a.model_copy(
        update={"maps": [*detail_a.maps, *detail_b.maps]}
    )
    monkeypatch.setattr(gpu_service, "list_gpu_mappings", lambda: [combined])
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {"gpu0": []})
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(
        gpu_service,
        "_get_mdev_types",
        lambda _node, _path: {
            "nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32),
            "nvidia-35": MdevProfile("NVIDIA H200-35C", 35 * 1024, 4),
        },
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", lambda _node: 1)

    def scan(node: str) -> gpu_service.UsageScan:
        return gpu_service.UsageScan(
            usage={"gpu0": []},
            unreadable_nodes=frozenset({"pve-a"} if node == "pve-a" else set()),
        )

    monkeypatch.setattr(gpu_service, "usage_scan", scan)

    assert gas.get_gpu_free_slots_by_node() == {"pve-a": 0, "pve-b": 32}


def test_get_gpu_free_slots_by_node_reuses_listing_without_refetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逐節點明細要從 list_gpu_mappings 已取得的 maps 重建，不可逐節點
    重新向 PVE 讀 mapping 清單。"""
    _patch_mixed_profiles(monkeypatch)
    detail_a = gpu_service.get_gpu_mapping("gpu0", node="pve-a")
    detail_b = gpu_service.get_gpu_mapping("gpu0", node="pve-b")
    combined = detail_a.model_copy(
        update={"maps": [*detail_a.maps, *detail_b.maps]}
    )
    monkeypatch.setattr(gpu_service, "list_gpu_mappings", lambda: [combined])
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(
        gpu_service,
        "_get_mdev_types",
        lambda _node, _path: {
            "nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32),
            "nvidia-35": MdevProfile("NVIDIA H200-35C", 35 * 1024, 4),
        },
    )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda _node: gpu_service.UsageScan({"gpu0": []}, frozenset()),
    )

    def unexpected(_mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        raise AssertionError("get_gpu_mapping must not be called per node")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", unexpected)

    assert gas.get_gpu_free_slots_by_node() == {"pve-a": 32, "pve-b": 32}


def test_get_gpu_free_slots_by_node_keeps_top_level_mdev_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逐節點重建明細時要保留清單已算好的 mdev 旗標：頂層帶 mdev、但探不到
    可建規格的卡不可被當成裸直通卡、把 VF 數算成空位；沒有旗標的真直通卡
    仍照 VF 數算。走真的 ``list_gpu_mappings``，只換 PVE 的 mapping 清單。"""

    def install(mapping: dict) -> None:
        monkeypatch.setattr(gpu_service, "_mapping_connection_records", lambda: [])
        monkeypatch.setattr(gpu_service, "_mapping_node_records", lambda: [])
        monkeypatch.setattr(
            gpu_service, "get_proxmox_api", lambda _connection_id=None: "client"
        )
        monkeypatch.setattr(
            gpu_service, "_read_pci_mappings", lambda _client: [mapping]
        )
        monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {})
        monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
        monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})
        monkeypatch.setattr(
            gpu_service,
            "usage_scan",
            lambda _node: gpu_service.UsageScan({"a40": []}, frozenset()),
        )
        monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)

    maps = [
        "node=pve1,path=0000:41:00.4",
        "node=pve1,path=0000:41:00.5",
    ]
    install({"id": "a40", "description": "", "mdev": 1, "map": maps})
    assert gas.get_gpu_free_slots_by_node() == {"pve1": 0}
    install({"id": "a40", "description": "", "map": maps})
    assert gas.get_gpu_free_slots_by_node() == {"pve1": 2}


def test_get_gpu_free_slots_by_node_unknown_listing_refetches_per_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一張 mapping 橫跨多個節點、其中一個節點探測失敗時，清單明細的
    狀態是 unknown，頂層 mdev 旗標就遺失了：探測成功但回空清單的另一個
    節點不可被當成裸直通卡、把 VF 數算成空位。走真的
    ``list_gpu_mappings`` 與逐節點重讀，只換 PVE 的 mapping 清單與探測。"""

    def install(mapping: dict) -> None:
        monkeypatch.setattr(gpu_service, "_mapping_connection_records", lambda: [])
        monkeypatch.setattr(
            gpu_service,
            "_mapping_node_records",
            lambda: [
                SimpleNamespace(name="pve1", enabled=True, connection_id=None),
                SimpleNamespace(name="pve2", enabled=True, connection_id=None),
            ],
        )
        monkeypatch.setattr(
            gpu_service, "get_proxmox_api", lambda _connection_id=None: "client"
        )
        monkeypatch.setattr(
            gpu_service, "get_proxmox_api_for_node", lambda _node: "client"
        )
        monkeypatch.setattr(
            gas, "get_proxmox_api_for_node", lambda _node: "client"
        )
        monkeypatch.setattr(
            gpu_service, "_read_pci_mappings", lambda _client: [mapping]
        )
        monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {})
        monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
        monkeypatch.setattr(
            gpu_service,
            "_get_mdev_types",
            lambda node, _path: None if node == "pve1" else {},
        )
        monkeypatch.setattr(
            gpu_service,
            "usage_scan",
            lambda _node: gpu_service.UsageScan({"a40": []}, frozenset()),
        )
        monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)

    maps = [
        "node=pve1,path=0000:41:00.4",
        "node=pve2,path=0000:41:00.4",
        "node=pve2,path=0000:41:00.5",
    ]
    install({"id": "a40", "description": "", "mdev": 1, "map": maps})
    assert gas.get_gpu_free_slots_by_node() == {"pve1": 0, "pve2": 0}
    install({"id": "a40", "description": "", "map": maps})
    assert gas.get_gpu_free_slots_by_node() == {"pve1": 0, "pve2": 2}


def test_free_slots_running_big_profiles_leave_small_profile_capacity(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 32, "pve-b": 32},
        used={},
    )
    _patch_mixed_profiles(monkeypatch)
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda _node: gpu_service.UsageScan(
            {
                "gpu0": [
                    GPUUsageInfo(
                        vmid=9000 + index,
                        node="pve-a",
                        status="running",
                        mdev_type="nvidia-35",
                    )
                    for index in range(2)
                ]
            },
            frozenset(),
        )
    )

    assert _free(session) == {"pve-a": 17, "pve-b": 32}


def test_free_slots_accounts_used_and_reserved_mixed_profile_vram(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 32, "pve-b": 32},
        used={},
        reserved={(7, "pve-a", "gpu0", "nvidia-35"): 2},
    )
    _patch_mixed_profiles(monkeypatch)
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda _node: gpu_service.UsageScan(
            {
                "gpu0": [
                    GPUUsageInfo(
                        vmid=9000 + index,
                        node="pve-a",
                        status="running",
                        mdev_type="nvidia-35",
                    )
                    for index in range(2)
                ]
            },
            frozenset(),
        )
    )

    # 2 used + 2 reserved 35 GB instances consume all 140 GB and all four
    # big-profile slots; counting only four VF slots would incorrectly leave 28.
    assert _free(session) == {"pve-a": 0, "pve-b": 32}


def test_free_slots_accounts_unbuilt_mixed_profile_vram(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 32, "pve-b": 32},
        used={},
        unbuilt=[
            SimpleNamespace(
                assigned_node="pve-a",
                desired_node="pve-a",
                gpu_mdev_profile="nvidia-35",
            )
            for _ in range(4)
        ],
    )
    _patch_mixed_profiles(monkeypatch)

    # Four unbuilt 35 GB requests reserve the whole card, not four of 32 VFs.
    assert _free(session) == {"pve-a": 0, "pve-b": 32}


def test_free_slots_detailed_marks_probe_unknown_node(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """目前節點 mdev 探測失敗（狀態 unknown）時要標成未知，不可說成已滿。"""
    _slots_env(monkeypatch, capacity={"pve-a": 32, "pve-b": 32}, used={})
    _patch_mixed_profiles(monkeypatch)
    good_detail = gpu_service.get_gpu_mapping("gpu0", node="pve-b")

    def detail(node: str | None = None) -> GPUMappingDetail:
        if node == "pve-a":
            return good_detail.model_copy(update={"mdev_status": "unknown"})
        return good_detail

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", lambda _id, node=None: detail(node))

    result = gas.free_slots_by_node_detailed(
        "gpu0",
        session=session,
        node="pve-a",
        vmid=150,
        window=WINDOW,
        requested=[GpuSpec("gpu0", "nvidia-4")],
    )
    assert result.values["pve-a"] == -1
    assert result.unknown_nodes == frozenset({"pve-a"})
    assert result.values["pve-b"] >= 0


def test_free_slots_detailed_node_without_device_is_not_unknown(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """節點沒有這張卡的裝置時狀態也是 unknown，但那是真的沒有，不是探測失敗。"""
    _slots_env(monkeypatch, capacity={"pve-a": 32, "pve-b": 32}, used={})
    _patch_mixed_profiles(monkeypatch)
    good_detail = gpu_service.get_gpu_mapping("gpu0", node="pve-b")

    def detail(node: str | None = None) -> GPUMappingDetail:
        if node == "pve-a":
            return good_detail.model_copy(update={"maps": [], "mdev_status": "unknown"})
        return good_detail

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", lambda _id, node=None: detail(node))

    result = gas.free_slots_by_node_detailed(
        "gpu0",
        session=session,
        node="pve-a",
        vmid=150,
        window=WINDOW,
        requested=[GpuSpec("gpu0", "nvidia-4")],
    )
    assert result.unknown_nodes == frozenset()


def test_free_slots_for_requested_groups_reads_detail_once_per_node(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """多組 requested 共用一次用量掃描、預留帳本與逐節點明細。"""
    _slots_env(monkeypatch, capacity={"pve-a": 32, "pve-b": 32}, used={})
    _patch_mixed_profiles(monkeypatch)
    detail_calls: list[str | None] = []
    real_detail = gpu_service.get_gpu_mapping

    def counting_detail(_mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        detail_calls.append(node)
        return real_detail(_mapping_id, node=node)

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", counting_detail)

    results = gas.free_slots_for_requested_groups(
        "gpu0",
        session=session,
        node="pve-a",
        vmid=150,
        window=WINDOW,
        groups=[
            [GpuSpec("gpu0")],
            [GpuSpec("gpu0", "nvidia-4")],
            [GpuSpec("gpu0", "nvidia-35")],
        ],
    )

    assert len(results) == 3
    assert all(result.values["pve-a"] >= 0 for result in results)
    # 兩節點的明細各讀一次，不是每組都重讀
    assert detail_calls == ["pve-a", "pve-b"]


def test_free_slots_by_node_is_scoped_to_machines_connection(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    seen = _slots_env(
        monkeypatch,
        capacity={"pve-a": 1, "pve-b": 2, "other-x": 4},
        used={"pve-a": 1, "pve-b": 1},
    )

    assert _free(session) == {"pve-a": 0, "pve-b": 1}
    assert seen["unbuilt"] == ("gpu0", WINDOW[0], WINDOW[1], None)


def test_free_slots_ignores_this_vms_own_cards(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 1, "pve-b": 2, "other-x": 4},
        used={"pve-a": 1, "pve-b": 1},
        attached={150: ["gpu0", "gpu1"], 151: ["gpu0"]},
    )

    assert _free(session) == {"pve-a": 1, "pve-b": 1}


def test_free_slots_subtracts_unbuilt_requests_and_pending_changes(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    excluded = uuid.uuid4()
    seen = _slots_env(
        monkeypatch,
        capacity={"pve-a": 2, "pve-b": 2},
        used={},
        unbuilt=[
            SimpleNamespace(
                assigned_node="pve-b",
                desired_node="pve-a",
                gpu_mdev_profile=None,
            )
        ],
        reserved={(7, "pve-b", "gpu0", None): 1, (7, "pve-a", "gpu1", None): 5},
    )

    assert _free(session, exclude_request_id=excluded) == {"pve-a": 2, "pve-b": 0}
    assert seen["reserved_exclude"] == excluded


def test_free_slots_unbuilt_request_without_node_counts_everywhere(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 2, "pve-b": 2},
        used={},
        unbuilt=[
            SimpleNamespace(
                assigned_node=None, desired_node=None, gpu_mdev_profile=None
            )
        ],
    )

    assert _free(session) == {"pve-a": 1, "pve-b": 1}


def test_free_slots_zero_on_nodes_with_unreadable_machines(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """有機器設定讀不到的節點不知道還剩多少：每張卡在那裡都算 0。"""
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 2, "pve-b": 2},
        used={},
        unreadable={"pve-b"},
    )

    assert _free(session) == {"pve-a": 2, "pve-b": 0}


def test_free_slots_on_disabled_current_node_uses_real_capacity(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """機器所在的節點被停用：容量仍要照實算，不可因 enabled 檢查變成 -1。"""
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 1, "pve-b": 2},
        used={},
    )

    def get_gpu_mapping(mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        if node == "pve-a":
            raise BadRequestError(f"Unknown or disabled Proxmox node '{node}'")
        return GPUMappingDetail(
            id="gpu0",
            maps=[
                GPUDeviceMap(node="pve-b", path="0000:01:00.0"),
                GPUDeviceMap(node="pve-b", path="0000:02:00.0"),
            ],
            physical_gpu_count=2,
            device_count=2,
            has_mdev=False,
            mdev_status="passthrough",
            total_vram_mb=2048,
            used_vram_known=True,
        )

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name="pve-a", enabled=False, connection_id=7),
            SimpleNamespace(name="pve-b", enabled=True, connection_id=7),
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "_read_pci_mappings",
        lambda _client: [
            {
                "id": "gpu0",
                "description": "",
                "map": ["node=pve-a,path=0000:01:00.0"],
            }
        ],
    )
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {})
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})

    # 帶 requested 走逐節點明細路徑：pve-a 放得下一張，餘數 0 而不是 -1
    assert _free(session, requested=[GpuSpec("gpu0")]) == {"pve-a": 0, "pve-b": 1}


def test_mapping_detail_on_disabled_node_keeps_mdev_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停用節點的退路要保留 mapping 頂層的 mdev 旗標：探不到可建規格的
    vGPU 卡不可被當成裸直通卡，否則 creatable 會回 None 而不是空清單。"""
    mapping = {
        "id": "a40",
        "description": "",
        "mdev": 1,
        "map": [
            "node=pve1,path=0000:41:00.4",
            "node=pve1,path=0000:41:00.5",
        ],
    }
    _install(monkeypatch, FakeProxmox(mappings={"a40": mapping}))

    def get_gpu_mapping(mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        raise BadRequestError(f"Unknown or disabled Proxmox node '{node}'")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name="pve1", enabled=False, connection_id=1),
        ],
    )
    monkeypatch.setattr(
        gpu_service, "_read_pci_mappings", lambda _client: [mapping]
    )
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {})
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})

    detail = gas._mapping_detail_on_node("a40", "pve1")
    assert detail.mdev_status == "mdev"
    assert gas.creatable_profiles_on("pve1", "a40") == []


def test_node_detail_from_listing_keeps_mdev_status_with_32_vfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逐節點重建明細時要以清單明細的 mdev 狀態傳旗標：32 個 VF、探測回
    空清單、沒有用量時，仍是 mdev 且可用 0，不可變成直通的 32。"""
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})
    mapping = GPUMappingDetail(
        id="h200",
        maps=[
            GPUDeviceMap(
                node="pve1",
                path=f"0000:15:{i // 8:02d}.{i % 8}",
                id="10de:233b",
            )
            for i in range(32)
        ],
        has_mdev=False,
        mdev_status="mdev",
    )
    scan = gpu_service.UsageScan({"h200": []}, frozenset())

    detail = gas._node_detail_from_listing(mapping, "pve1", scan, set())

    assert detail.mdev_status == "mdev"
    assert detail.available_count == 0


def test_mapping_detail_on_disabled_node_32_vfs_empty_probe_is_mdev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停用節點退路：mapping 帶 mdev=True、32 個 VF、探測回空清單、沒有
    用量時，明細是 mdev 且可用 0，不可變成直通的 32。"""
    mapping = {
        "id": "h200",
        "description": "",
        "mdev": True,
        "map": [
            f"node=pve1,path=0000:15:{i // 8:02d}.{i % 8}" for i in range(32)
        ],
    }
    _install(monkeypatch, FakeProxmox(mappings={"h200": mapping}))

    def get_gpu_mapping(mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        raise BadRequestError(f"Unknown or disabled Proxmox node '{node}'")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name="pve1", enabled=False, connection_id=1),
        ],
    )
    monkeypatch.setattr(
        gpu_service, "_read_pci_mappings", lambda _client: [mapping]
    )
    monkeypatch.setattr(gpu_service, "_build_usage_map", lambda: {})
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})

    detail = gas._mapping_detail_on_node("h200", "pve1")

    assert detail.mdev_status == "mdev"
    assert detail.available_count == 0


def test_mapping_detail_on_unknown_node_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """節點不存在不是停用：不可用繞道把它當成可讀的節點。"""

    def get_gpu_mapping(mapping_id: str, node: str | None = None) -> GPUMappingDetail:
        raise BadRequestError(f"Unknown or disabled Proxmox node '{node}'")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", get_gpu_mapping)
    monkeypatch.setattr(gpu_service, "_mapping_node_records", lambda: [])

    with pytest.raises(BadRequestError):
        gas._mapping_detail_on_node("gpu0", "pve-missing")


def test_free_slots_raise_when_whole_scan_fails(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """整次用量掃描失敗時例外往上拋，不當成沒人在用。"""
    _slots_env(monkeypatch, capacity={"pve-a": 2, "pve-b": 2}, used={})

    def boom(node: str) -> gpu_service.UsageScan:
        raise ProxmoxError("cluster unreachable")

    monkeypatch.setattr(gpu_service, "usage_scan", boom)

    with pytest.raises(ProxmoxError):
        _free(session)


_REAL_USAGE_SCAN = gpu_service.usage_scan
_REAL_GET_GPU_MAPPING = gpu_service.get_gpu_mapping


def _scan_two_connections(
    monkeypatch: pytest.MonkeyPatch, *, reachable: tuple[int, ...], failing: int | None
) -> None:
    """用真的 ``gpu_service.usage_scan``：連線 7（pve-a、pve-b，機器在 pve-a）與
    連線 8（pve-x）各列一台掛 gpu0 的 VM。"""
    monkeypatch.setattr(gpu_service, "usage_scan", _REAL_USAGE_SCAN)
    monkeypatch.setattr(gpu_service._usage_map_cache, "entry", None)
    monkeypatch.setattr(
        gpu_service,
        "iter_connection_clients",
        lambda: iter([(key, key) for key in reachable]),
    )
    monkeypatch.setattr(gpu_service, "list_connection_keys", lambda: [7, 8])
    nodes = {7: {"pve-a", "pve-b"}, 8: {"pve-x"}}
    monkeypatch.setattr(
        gpu_service, "get_nodes_for_connection", lambda key: set(nodes.get(key, ()))
    )
    owner = {name: key for key, names in nodes.items() for name in names}
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", owner.get)
    machines = {
        7: [{"type": "qemu", "vmid": 9001, "node": "pve-b", "status": "running"}],
        8: [{"type": "qemu", "vmid": 9002, "node": "pve-x", "status": "running"}],
    }

    def list_vms(key: int) -> list[dict[str, Any]]:
        if key == failing:
            raise RuntimeError("596 connection timed out")
        return machines[key]

    monkeypatch.setattr(gpu_service, "list_cluster_vm_resources", list_vms)
    monkeypatch.setattr(
        gpu_service,
        "get_qemu_config_via",
        lambda _client, _node, _vmid: {"hostpci0": "mapping=gpu0"},
    )


def _use_real_gpu_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """還原真 ``get_gpu_mapping``，只在 client 層放替身。

    連線 7（pve-a、pve-b）上的 ``gpu0`` 有兩張直通卡；連線 8 一律取不到
    client。讀 pve-a／pve-b 的 mapping 只該問連線 7，問到連線 8 就會拋錯，
    讓「別的連線連不上不影響這台」的規則真的被驗證到。
    """
    monkeypatch.setattr(gpu_service, "get_gpu_mapping", _REAL_GET_GPU_MAPPING)
    monkeypatch.setattr(
        gpu_service,
        "_mapping_connection_records",
        lambda: [
            SimpleNamespace(id=7, enabled=True, is_default=True),
            SimpleNamespace(id=8, enabled=True, is_default=False),
        ],
    )
    monkeypatch.setattr(
        gpu_service,
        "_mapping_node_records",
        lambda: [
            SimpleNamespace(name="pve-a", enabled=True, connection_id=7),
            SimpleNamespace(name="pve-b", enabled=True, connection_id=7),
            SimpleNamespace(name="pve-x", enabled=True, connection_id=8),
        ],
    )

    def get_proxmox_api(connection_id: int | None = None) -> str:
        if connection_id == 8:
            raise ProxmoxError("connection 8 unreachable")
        return f"client-{connection_id}"

    monkeypatch.setattr(gpu_service, "get_proxmox_api", get_proxmox_api)

    def read_pci_mappings(proxmox: Any) -> list[dict[str, Any]]:
        if proxmox == "client-8":
            raise ProxmoxError("connection 8 unreachable")
        return [
            {
                "id": "gpu0",
                "description": "",
                "map": [
                    "node=pve-a,path=0000:15:00.0",
                    "node=pve-a,path=0000:16:00.0",
                    "node=pve-b,path=0000:81:00.0",
                    "node=pve-b,path=0000:82:00.0",
                ],
            }
        ]

    monkeypatch.setattr(gpu_service, "_read_pci_mappings", read_pci_mappings)
    # 直通卡：探測一律成功但沒有可建立的 profile
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda _node, _path: {})
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())


@pytest.mark.parametrize(
    ("reachable", "failing", "expected"),
    [
        # 機器所在的連線列不出機器：那個連線的每個節點都算 0
        ((7, 8), 7, {"pve-a": 0, "pve-b": 0}),
        ((8,), None, {"pve-a": 0, "pve-b": 0}),
        # 別的連線列不出機器：這台的連線照常算
        ((7, 8), 8, {"pve-a": 2, "pve-b": 1}),
        ((7,), None, {"pve-a": 2, "pve-b": 1}),
    ],
    ids=[
        "own-listing-failed",
        "own-skipped",
        "other-listing-failed",
        "other-skipped",
    ],
)
def test_free_slots_zero_on_every_node_of_a_connection_that_listed_nothing(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    reachable: tuple[int, ...],
    failing: int | None,
    expected: dict[str, int],
) -> None:
    _slots_env(monkeypatch, capacity={"pve-a": 2, "pve-b": 2}, used={})
    _scan_two_connections(monkeypatch, reachable=reachable, failing=failing)
    _use_real_gpu_mapping(monkeypatch)

    assert _free(session) == expected


def test_free_slots_unaffected_by_unlisted_connection_without_node_records(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """別的連線列不出機器、平台上也還沒有它的節點紀錄（剛新增、連不上）：這台的
    連線照常算，不拋錯。"""
    _slots_env(monkeypatch, capacity={"pve-a": 2, "pve-b": 2}, used={})
    _scan_two_connections(monkeypatch, reachable=(7, 8), failing=8)
    monkeypatch.setattr(
        gpu_service,
        "get_nodes_for_connection",
        lambda key: {"pve-a", "pve-b"} if key == 7 else set(),
    )
    _use_real_gpu_mapping(monkeypatch)

    assert _free(session) == {"pve-a": 2, "pve-b": 1}


@pytest.mark.parametrize(
    ("unassigned", "expected"),
    [
        (set(), {"pve-a": 0}),
        ({"pve-old"}, {"pve-a": 0, "pve-old": 0}),
    ],
    ids=["alone", "with-unassigned-nodes"],
)
def test_free_slots_zero_on_unrecorded_node_when_a_connection_listed_nothing(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    unassigned: set[str],
    expected: dict[str, int],
) -> None:
    """機器的節點不在平台的節點紀錄裡（剛加進叢集）而有連線列不出機器：不知道
    它屬於哪條連線，它和沒有歸屬連線的舊節點（同一組候選）都算 0。"""
    _slots_env(monkeypatch, capacity={"pve-a": 2, "pve-b": 2, "pve-old": 2}, used={})
    _scan_two_connections(monkeypatch, reachable=(7, 8), failing=8)

    # 兩個模組讀的是同一份節點紀錄：pve-a 不在裡面
    def connection_of(node: str) -> int | None:
        return 7 if node == "pve-b" else None

    def nodes_of(key: int | None) -> set[str]:
        return {"pve-b"} if key == 7 else set(unassigned) if key is None else set()

    for module in (gas, gpu_service):
        monkeypatch.setattr(module, "get_connection_id_for_node", connection_of)
        monkeypatch.setattr(module, "get_nodes_for_connection", nodes_of)

    assert _free(session) == expected


def test_nodes_with_capacity_lists_nodes_that_have_the_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_node_counts",
        lambda mapping_id=None: (
            {"pve-a": 2, "pve-b": 0} if mapping_id == "gpu0" else {}
        ),
    )
    assert gas.nodes_with_capacity("gpu0") == frozenset({"pve-a"})
    assert gas.nodes_with_capacity("gpu9") == frozenset()


def test_free_slots_never_negative(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _slots_env(
        monkeypatch,
        capacity={"pve-a": 1, "pve-b": 1},
        used={"pve-b": 1},
        unbuilt=[SimpleNamespace(assigned_node=None, desired_node="pve-b")],
        reserved={("gpu0", "pve-a"): 3},
    )

    assert _free(session) == {"pve-a": 0, "pve-b": 0}


# ---------------------------------------------------------------------------
# 搬機器的足跡
# ---------------------------------------------------------------------------


def _storage(node: str, name: str, *, shared: bool) -> ProxmoxStorage:
    return ProxmoxStorage(node_name=node, storage=name, is_shared=shared)


def _footprint_env(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    config: dict,
    storages: list[ProxmoxStorage],
) -> FakeProxmox:
    session.add_all(storages)
    session.commit()
    return _install(
        monkeypatch,
        FakeProxmox(
            configs={("pve-a", 150): config},
            specs={("pve-a", 150): {"cpu": 4, "memory": 8192, "disk": 32}},
        ),
    )


def test_machine_footprint_sums_only_local_disks(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    config = {
        "cores": 4,
        "memory": 8192,
        "scsi0": "local-lvm:vm-150-disk-0,iothread=1,size=32G",
        "scsi1": "ceph:vm-150-disk-1,size=100G",
        "ide2": "local-lvm:vm-150-cloudinit,media=cdrom",
        "efidisk0": "local-lvm:vm-150-disk-2,efitype=4m,size=4M",
        "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0",
        "hostpci0": "mapping=gpu0",
    }
    _footprint_env(
        monkeypatch,
        session,
        config,
        [
            _storage("pve-a", "ceph", shared=True),
            _storage("pve-a", "local-lvm", shared=False),
            # 別的節點的紀錄不影響這個節點的判斷
            _storage("pve-b", "local-lvm", shared=True),
        ],
    )

    footprint = gas.machine_footprint("pve-a", 150, session=session)

    assert footprint == MachineFootprint(
        cores=4,
        memory_mb=8192,
        local_disk_gb=32,
        local_storages=frozenset({"local-lvm"}),
    )


def test_machine_footprint_counts_all_sockets(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    _footprint_env(
        monkeypatch,
        session,
        {"cores": 4, "sockets": 2, "memory": 8192},
        [],
    )

    footprint = gas.machine_footprint("pve-a", 150, session=session)

    assert footprint.cores == 8


def test_machine_footprint_uses_effective_cpu_topology(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    fake = _install(
        monkeypatch,
        FakeProxmox(
            configs={
                ("pve-a", 150): {"cores": 4, "sockets": 1, "memory": 8192}
            },
            current_configs={
                ("pve-a", 150): {"cores": 4, "sockets": 2, "memory": 8192}
            },
            specs={("pve-a", 150): {"cpu": 4, "memory": 8192, "disk": 32}},
        ),
    )

    footprint = gas.machine_footprint("pve-a", 150, session=session)

    assert footprint.cores == 8
    assert fake.config_current_calls == [True]


def test_machine_footprint_uses_pve_defaults_when_cores_and_memory_missing(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """設定讀得到但沒寫 cores／memory（PVE 預設 1 核、512 MiB）：不可拋錯。"""
    _install(
        monkeypatch,
        FakeProxmox(
            configs={("pve-a", 150): {"scsi0": "ceph:vm-150-disk-0,size=32G"}},
            specs={("pve-a", 150): {"cpu": None, "memory": None, "disk": 32}},
        ),
    )

    footprint = gas.machine_footprint("pve-a", 150, session=session)

    assert (footprint.cores, footprint.memory_mb) == (1, 512)


def test_machine_footprint_all_shared_has_no_local_storages(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    config = {
        "scsi0": "ceph:vm-150-disk-0,size=32G",
        "ide2": "none,media=cdrom",
        "tpmstate0": "ceph:vm-150-disk-1,size=4M,version=v2.0",
    }
    _footprint_env(
        monkeypatch, session, config, [_storage("pve-a", "ceph", shared=True)]
    )

    footprint = gas.machine_footprint("pve-a", 150, session=session)

    assert footprint.local_storages == frozenset()
    assert footprint.local_disk_gb == 0
    assert (footprint.cores, footprint.memory_mb) == (4, 8192)


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ("32G", 32),
        ("4M", 0),
        ("1536M", 1),
        ("1.5G", 1),
        ("2T", 2048),
        ("34359738368", 32),
        (None, 0),
    ],
)
def test_size_gb_rounds_down_and_drops_sub_gigabyte(
    size: str | None, expected: int
) -> None:
    assert gas._size_gb(size) == expected


def test_size_gb_rejects_unknown_format() -> None:
    with pytest.raises(ProxmoxError):
        gas._size_gb("32X")


def test_machine_footprint_unknown_storage_counts_as_local(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    config = {
        "virtio0": "nfs-x:150/vm-150-disk-0.qcow2,size=1T",
        "sata1": "ceph:vm-150-disk-1,size=8G",
        "unused0": "local-zfs:vm-150-disk-2",
        "scsi2": "/dev/disk/by-id/ata-SAMSUNG_X,size=500G",
    }
    _footprint_env(
        monkeypatch, session, config, [_storage("pve-a", "ceph", shared=True)]
    )

    footprint = gas.machine_footprint("pve-a", 150, session=session)

    assert footprint.local_disk_gb == 1024
    assert footprint.local_storages == frozenset({"nfs-x", "local-zfs"})
    assert getattr(footprint, "local_disk_known", True) is False
