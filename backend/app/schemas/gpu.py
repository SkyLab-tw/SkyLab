"""GPU resource mapping schemas."""

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.spec_change_request import MAX_GPUS_PER_MACHINE, GpuSelection

MdevStatus = Literal["passthrough", "mdev", "unknown"]


def mdev_status_of(value: object) -> MdevStatus:
    """Return one fail-closed status for mixed API producer states."""
    status = getattr(value, "mdev_status", None)
    has_mdev = bool(getattr(value, "has_mdev", False))
    has_profiles = bool(getattr(value, "profiles", None))
    if status == "unknown":
        return "unknown"
    if status == "mdev":
        return "mdev"
    if status == "passthrough":
        # A contradictory boolean/catalog must not make an unknown device usable.
        return "unknown" if has_mdev or has_profiles else "passthrough"
    return "mdev" if has_mdev or has_profiles else "passthrough"


class GPUProfileOption(BaseModel):
    """一種 vGPU profile 選項（供申請表單選擇規格）。"""

    mdev_type: str = Field(description="PVE mdev type，例如 'nvidia-1436'")
    name: str = Field(default="", description="profile 名稱，例如 'NVIDIA H200-4C'")
    vram_mb: int = Field(default=0, description="每 instance framebuffer (MB)")
    max_instances: int = Field(default=0, description="單張實體卡最大 instance 數")
    creatable: bool = Field(default=False, description="目前記憶體是否還放得下這個 profile")
    # 不可建時的逐規格原因（已在地化，例如和目前掛著的規格相同）；可建時為 None
    blocked_reason: str | None = None


class GPUDeviceMap(BaseModel):
    """A single node-level mapping entry for a GPU resource mapping."""

    node: str
    path: str
    id: str = ""
    subsystem_id: str | None = None
    iommu_group: int | None = None
    description: str | None = None
    is_mdev: bool = False


class GPUMappingPublic(BaseModel):
    """Public representation of a PVE PCI resource mapping (GPU)."""

    id: str = Field(description="Mapping logical ID (name)")
    description: str = ""
    maps: list[GPUDeviceMap] = Field(default_factory=list)


class GPUMappingDetail(GPUMappingPublic):
    """Detail view with usage information."""

    physical_gpu_count: int = Field(default=0, description="Estimated physical GPU count (by unique PCI bus)")
    device_count: int = Field(default=0, description="Total device/VF slots (掛載點上限)")
    capacity_count: int = Field(default=0, description="實際可指派上限：SR-IOV vGPU 為 min(VF 數, framebuffer 可切數)，passthrough 同 device_count")
    used_count: int = 0
    available_count: int = 0
    is_sriov: bool = Field(default=False, description="True if SR-IOV detected (multiple devices on same PCI bus)")
    has_mdev: bool = Field(default=False, description="True if any device uses mediated devices; unknown is not passthrough")
    # None is kept only for compatibility with older API producers. New responses
    # always set one of passthrough/mdev/unknown explicitly.
    mdev_status: MdevStatus | None = Field(
        default=None,
        description="passthrough、mdev 或 unknown；unknown 不得指派或寫入",
    )
    total_vram_mb: int = Field(default=0, description="Total usable VRAM in MB (vGPU: framebuffer × max-instances × 卡數)")
    used_vram_mb: int = Field(default=0, description="Allocated VRAM in MB (sum of assigned vGPU/passthrough)")
    used_vram_known: bool = Field(default=True, description="False 表示部分已掛載 profile 規格查不到，used_vram_mb 為低估")
    per_instance_vram_mb: int = Field(default=0, description="每個 vGPU instance 的 framebuffer (MB)，非 vGPU 為 0")
    mdev_profile: str = Field(default="", description="參考 vGPU profile 名稱，例如 'NVIDIA H200-4C'")
    profiles: list[GPUProfileOption] = Field(default_factory=list, description="可選的 vGPU profile 清單（依 VRAM 排序）")
    used_by: list["GPUUsageInfo"] = Field(default_factory=list)


class GPUUsageInfo(BaseModel):
    """Information about a VM using a GPU mapping."""

    vmid: int
    vm_name: str = ""
    node: str = ""
    status: str = ""
    mdev_type: str = ""
    allocated_vram_mb: int = 0


class GPUMappingsPublic(BaseModel):
    """List of GPU mappings."""

    data: list[GPUMappingDetail]
    count: int


class GPUMappingCreate(BaseModel):
    """Create a new PCI resource mapping."""

    id: str = Field(min_length=1, max_length=128, description="Mapping name")
    description: str = ""
    map: list[str] = Field(
        min_length=1,
        description="List of map entries, e.g. 'node=pve1,path=0000:01:00.0'",
    )


class GPUSummary(BaseModel):
    """A simplified GPU option for the application form selector."""

    mapping_id: str
    description: str = ""
    model: str = ""
    vram: str = ""
    node: str = ""
    physical_gpu_count: int = 1
    device_count: int = 1
    capacity_count: int = 1
    used_count: int = 0
    available_count: int = 1
    is_sriov: bool = False
    has_mdev: bool = False
    mdev_status: MdevStatus | None = Field(
        default=None,
        description="passthrough、mdev 或 unknown；unknown 不得指派或寫入",
    )
    total_vram_mb: int = 0
    used_vram_mb: int = 0
    used_vram_known: bool = True
    per_instance_vram_mb: int = 0
    mdev_profile: str = ""
    profiles: list[GPUProfileOption] = Field(default_factory=list)


# ===== 一台機器的顯卡（顯卡調整） =====


class VmGpuPublic(BaseModel):
    """機器目前掛的一張顯卡（hostpci<slot>）。"""

    slot: int = Field(description="hostpci 編號 0..15")
    mapping_id: str
    mdev_profile: str | None = None
    model: str = ""
    profile_name: str = ""
    vram_mb: int = 0


class VmGpusPublic(BaseModel):
    """機器目前掛的顯卡，以及能不能調整。"""

    data: list[VmGpuPublic]
    node: str
    adjustable: bool
    # not_registered：resources 沒有這台的資料列（只在 PVE 上），平台不能調整它的顯卡
    locked_reason: (
        Literal["lxc", "template", "fixed_spec", "not_registered"] | None
    ) = None


class VmGpuOption(GPUSummary):
    """顯卡調整時可選的一張卡（以這台機器的角度）。"""

    selectable: bool = True
    blocked_reason: str | None = None
    needs_move: bool = Field(default=False, description="要搬到 target_node 才放得下")
    target_node: str | None = None
    node_free: int = Field(
        default=0, description="選定節點上這張卡的可用數（不可選時為 0）"
    )


class VmGpuOptionsPublic(BaseModel):
    """顯卡調整的選項清單。"""

    data: list[VmGpuOption]
    current_node: str


class VmGpusUpdate(BaseModel):
    """管理員直接設定機器要掛的顯卡（空清單＝全部拔掉）。

    ``expected`` 是管理員畫面上看到的「目前掛的顯卡」：和 PVE 現況不同就回
    409；不帶（None）就不比對，空清單表示畫面上這台沒掛卡。
    """

    gpus: list[GpuSelection] = Field(max_length=MAX_GPUS_PER_MACHINE)
    expected: list[GpuSelection] | None = Field(
        default=None, max_length=MAX_GPUS_PER_MACHINE
    )
