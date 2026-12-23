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

from app.exceptions import NotFoundError, ProxmoxError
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
    option_nodes: list[str | None] = []
    probes: list[tuple[str, str]] = []

    def list_gpu_options(node: str | None = None) -> list[GPUSummary]:
        option_nodes.append(node)
        return [_vgpu_option()]

    def get_mdev_types(node: str, path: str) -> dict[str, MdevProfile]:
        probes.append((node, path))
        return {
            "nvidia-8": MdevProfile("NVIDIA H200-8C", 8192, 16),
            "nvidia-4": MdevProfile("NVIDIA H200-4C", 4096, 32),
        }

    monkeypatch.setattr(gpu_service, "list_gpu_options", list_gpu_options)
    monkeypatch.setattr(gpu_service, "_get_mdev_types", get_mdev_types)
    monkeypatch.setattr(gas, "get_proxmox_api_for_node", lambda node: f"client-{node}")

    assert gas.creatable_profiles_on("pve-b", "gpu0") == ["nvidia-4", "nvidia-8"]
    assert probes == [("pve-b", "0000:81:00.0")]
    assert option_nodes == ["pve-b"]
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

    # 選項沒有任何 vGPU 規格＝裸直通卡，不必探測
    monkeypatch.setattr(
        gpu_service,
        "list_gpu_options",
        lambda node=None: [_vgpu_option(has_mdev=False, profiles=[])],
    )
    assert gas.creatable_profiles_on("pve-a", "gpu0") is None
    assert probes == []

    # 是 vGPU 而探測失敗：當成「現在建不出任何規格」，不可當成裸直通
    monkeypatch.setattr(
        gpu_service, "list_gpu_options", lambda node=None: [_vgpu_option()]
    )
    assert gas.creatable_profiles_on("pve-a", "gpu0") == []
    assert probes == [("pve-a", "0000:01:00.0")]


def test_creatable_profiles_probes_vgpu_card_even_without_profile_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """後端剛重啟、型錄還是空的，而 mapping 第一個裝置那張卡已滿（選項的
    ``profiles`` 是空的、``has_mdev`` 是 True）：其他節點仍要照常探測。"""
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
        gpu_service, "list_gpu_options", lambda node=None: [_vgpu_option(profiles=[])]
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
        "list_gpu_options",
        lambda node=None: [
            _vgpu_option(
                has_mdev=False,
                mdev_status="unknown",
                profiles=[GPUProfileOption(mdev_type="nvidia-4", vram_mb=4096)],
            )
        ],
    )

    def unexpected_probe(_node: str, _path: str):
        raise AssertionError("unknown status must not probe or become usable")

    monkeypatch.setattr(gpu_service, "_get_mdev_types", unexpected_probe)

    assert gas.creatable_profiles_on("pve-a", "gpu0") == []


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
    # capacity_count 是 0 時上限退回 device_count（和 apply_reservation_window 同一套）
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
    reserved: dict[tuple[str, str], int] | None = None,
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


def test_auto_profile_resolution_is_conservative_for_existing_requests() -> None:
    detail = GPUMappingDetail(
        id="gpu0",
        has_mdev=True,
        mdev_status="mdev",
        profiles=[
            GPUProfileOption(
                mdev_type="nvidia-4", vram_mb=4096, max_instances=32, creatable=True
            ),
            GPUProfileOption(
                mdev_type="nvidia-35", vram_mb=35840, max_instances=4, creatable=False
            ),
        ],
    )

    assert gas._resolve_demand_profile(detail, None, allow_auto=True)[0] == "nvidia-35"
    assert gas._resolve_demand_profile(
        detail, None, allow_auto=True, auto_for_new=True
    )[0] == "nvidia-4"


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
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", lambda _node: 1)

    def scan(node: str) -> gpu_service.UsageScan:
        return gpu_service.UsageScan(
            usage={"gpu0": []},
            unreadable_nodes=frozenset({"pve-a"} if node == "pve-a" else set()),
        )

    monkeypatch.setattr(gpu_service, "usage_scan", scan)

    assert gas.get_gpu_free_slots_by_node() == {"pve-a": 0, "pve-b": 32}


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
        unbuilt=[SimpleNamespace(assigned_node="pve-b", desired_node="pve-a")],
        reserved={("gpu0", "pve-b"): 1, ("gpu1", "pve-a"): 5},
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
        unbuilt=[SimpleNamespace(assigned_node=None, desired_node=None)],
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
