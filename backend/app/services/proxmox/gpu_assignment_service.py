"""顯卡調整的底層：機器現在掛了哪些顯卡、各節點還剩幾個名額、已核准未套用的
顯卡調整佔了幾個、把機器搬到別的節點要帶多少資源。

這裡只讀 PVE 與資料庫，不改任何東西。挑節點、拔卡、搬移、掛卡在
``services/vm`` 做；這個模組不可反過來匯入 ``services/vm`` 或
``provisioning_service``（它們都會匯入這裡）。

``mdev_profile`` 在這個模組裡一律用 ``None`` 表示直通卡（沒有 vGPU 規格）。
"""

import logging
import math
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlmodel import Session

from app.core.db import engine
from app.domain.placement.window import open_ended_window_end
from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_nodes_for_connection,
    get_proxmox_api_for_node,
)
from app.infrastructure.proxmox import operations as proxmox_service
from app.models import SpecChangeGpuSide, SpecChangeRequest
from app.repositories import proxmox_storage as proxmox_storage_repo
from app.repositories import spec_change_request as spec_change_repo
from app.repositories import vm_request as vm_request_repo
from app.schemas.gpu import (
    GPUMappingDetail,
    GPUProfileOption,
    GPUSummary,
    VmGpuPublic,
    mdev_status_of,
)
from app.services.proxmox import gpu_builds, gpu_service

logger = logging.getLogger(__name__)

# PVE 的 hostpci0..hostpci15
HOSTPCI_SLOTS = 16

# 容量帳本的完整維度。connection_id 可以是 None（尚未建立連線紀錄的舊環境），
# 但 node、mapping、profile 都不能省略；profile=None 代表直通或尚未解析的自動規格。
ReservationKey = tuple[int | None, str, str, str | None]
_ANY_PROFILE = object()

_HOSTPCI_KEY_RE = re.compile(r"hostpci(\d+)")
_USB_KEY_RE = re.compile(r"usb\d+")
# 指向 storage volume 的設定鍵。unused<n> 是卸下但還留在儲存上的磁碟：
# PVE 搬移時一樣會複製，所以也算
_DISK_KEY_RE = re.compile(r"(?:ide|sata|scsi|virtio|unused)\d+|efidisk0|tpmstate0")
# PVE 的 disk-size 格式：數字（可帶小數）加上可省略的 K/M/G/T，沒單位是 bytes
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)([KMGT]?)", re.IGNORECASE)
_SIZE_FACTORS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
_GIB = 1024**3


@dataclass(frozen=True)
class GpuSpec:
    """要掛的一張卡：PVE PCI mapping，vGPU 再帶 mdev type。"""

    mapping_id: str
    mdev_profile: str | None = None


@dataclass(frozen=True)
class VmGpu:
    """機器 ``hostpci<slot>`` 上掛的一張 mapping 卡；``raw`` 是原本的設定值。"""

    slot: int
    mapping_id: str
    mdev_profile: str | None
    raw: str


@dataclass(frozen=True)
class PendingGpuChange:
    """一張已核准、還沒套用的顯卡調整要預留的名額。

    ``node`` 是套用後機器所在的節點（名額扣在這裡），``source_node`` 是機器
    現在所在的節點；``slots`` 是 mapping → 要預留的張數，不必預留的 mapping 不列。

    ``cpu_cores``／``memory_bytes``／``disk_gb`` 是要搬移時整台機器的大小，取自
    PVE cluster/resources 的條目（``maxcpu``、``maxmem``、``maxdisk`` 無條件進位成
    GiB），給共用帳本在目標節點預留用，不逐台讀設定。這是近似值：磁碟只有
    開機碟的大小，也不分本機或共用；條目缺欄位（節點離線）時是 0。不搬移的
    申請不在別的節點佔 CPU／記憶體／磁碟，這三個欄位一律是 0（不讀條目）。
    搬移前的精確檢查由呼叫端用 ``machine_footprint`` 做。
    """

    request_id: uuid.UUID
    vmid: int
    node: str
    source_node: str
    moving: bool
    slots: dict[str, int]
    cpu_cores: float
    memory_bytes: int
    disk_gb: int
    # 實際選定的目標 storage；只有搬移申請有值。
    target_storage: str | None = None
    # slots 保留給既有 pending Capacity 顯示；reservations 是容量帳本使用的
    # 完整 key。compare=False 是為了讓舊呼叫端比較機器足跡時不受影響。
    connection_id: int | None = field(default=None, compare=False)
    reservations: dict[ReservationKey, int] = field(
        default_factory=dict, compare=False
    )


@dataclass(frozen=True)
class MachineFootprint:
    """把整台機器搬到別的節點要帶過去的資源。

    ``local_storages`` 是機器在本機儲存上的所有 volume 所在的儲存（含 cloud-init、
    EFI、``unused<n>``）：非空就要帶 ``with-local-disks``。

    ``local_disk_gb`` 只加總設定裡有 ``size=`` 的本機磁碟。若任何本機
    ``unused<n>`` 或其他磁碟缺少 ``size=``，``local_disk_known`` 是 False；
    精確搬移驗證必須拒絕這種足跡，不可把未知大小當成 0。
    """

    cores: int
    memory_mb: int
    local_disk_gb: int
    local_storages: frozenset[str]
    local_disk_known: bool = True


# ---------------------------------------------------------------------------
# 純函式
# ---------------------------------------------------------------------------


def _options(value: object) -> dict[str, str]:
    """逗號分隔的設定值（``mapping=gpu0,pcie=1``）裡帶 ``=`` 的部分。"""
    parsed: dict[str, str] = {}
    for part in str(value).split(","):
        key, has_value, val = part.partition("=")
        if has_value:
            parsed[key.strip()] = val.strip()
    return parsed


def _hostpci_entries(config: dict) -> list[tuple[int, str]]:
    """設定裡所有 ``hostpciN`` 的 (N, 值)，依 N 由小到大。"""
    entries: list[tuple[int, str]] = []
    for key, value in config.items():
        match = _HOSTPCI_KEY_RE.fullmatch(str(key))
        if match:
            entries.append((int(match.group(1)), str(value)))
    return sorted(entries)


def parse_vm_gpus(config: dict) -> list[VmGpu]:
    """設定裡經 PCI mapping 掛的卡（值帶 ``mapping=``），依 slot 排序。

    直接寫 PCI 位址的直通（``0000:01:00.0``）不是平台管的卡，不列。
    """
    gpus: list[VmGpu] = []
    for slot, value in _hostpci_entries(config):
        options = _options(value)
        mapping_id = options.get("mapping")
        if mapping_id:
            gpus.append(
                VmGpu(
                    slot=slot,
                    mapping_id=mapping_id,
                    mdev_profile=options.get("mdev") or None,
                    raw=value,
                )
            )
    return gpus


def _usb_host_passthrough(value: object) -> bool:
    """判斷 USB 設定是否真的是 host hardware passthrough。

    PVE 也允許直接寫 ``058f:6387`` 或 ``1-2`` 這類預設 host 值；``spice``
    （包含 ``host=spice``）只是 SPICE redirection，不是可搬移的 hardware
    passthrough。mapping形式保留平台既有行為，不當成 foreign device。
    """
    text = str(value or "").strip()
    if not text:
        return False
    first = text.split(",", 1)[0].strip()
    options = _options(text)
    if "host" in options:
        return options["host"].strip().lower() != "spice"
    first_key = first.partition("=")[0].strip().lower()
    if first_key in {"spice", "mapping"}:
        return False
    return first.lower() not in {"", "none"}


def has_foreign_passthrough(config: dict) -> bool:
    """機器有沒有平台沒管的直通裝置：不經 mapping 的 hostpci，或直通主機的 USB。"""
    if any(
        not _options(value).get("mapping") for _slot, value in _hostpci_entries(config)
    ):
        return True
    return any(
        _USB_KEY_RE.fullmatch(str(key)) and _usb_host_passthrough(value)
        for key, value in config.items()
    )


def first_free_slot(config: dict) -> int | None:
    """第一個沒被用的 hostpci 編號；任何 hostpciN 都算佔用，16 個都滿時回 None。"""
    taken = {slot for slot, _value in _hostpci_entries(config)}
    return next((slot for slot in range(HOSTPCI_SLOTS) if slot not in taken), None)


def is_q35_machine(machine: object) -> bool:
    """VM config 的 ``machine`` 是不是 q35 機型。

    格式是 ``[type=]<機型>[,viommu=…]``，q35 的機型寫成 ``q35`` 或
    ``pc-q35-9.0+pve1``；沒設定時 PVE 用 i440fx。
    """
    if not machine:
        return False
    for part in str(machine).split(","):
        key, has_value, value = part.strip().partition("=")
        if not has_value:
            return "q35" in key
        if key == "type":
            return "q35" in value
    return False


def hostpci_value(spec: GpuSpec, *, machine: object) -> str:
    """要寫進 ``hostpciN`` 的值；``pcie=1`` 只有 q35 機型能用。不做任何檢查。"""
    value = f"mapping={spec.mapping_id}"
    if spec.mdev_profile:
        value += f",mdev={spec.mdev_profile}"
    if is_q35_machine(machine):
        value += ",pcie=1"
    return value


def _gpu_key(gpu: GpuSpec | VmGpu) -> tuple[str, str | None]:
    return gpu.mapping_id, gpu.mdev_profile or None


def same_gpus(a: Iterable[GpuSpec | VmGpu], b: Iterable[GpuSpec | VmGpu]) -> bool:
    """兩組卡是不是同一組：比 (mapping, 規格) 的多重集合，不看 slot 與順序。"""
    return Counter(map(_gpu_key, a)) == Counter(map(_gpu_key, b))


# ---------------------------------------------------------------------------
# 查 PVE
# ---------------------------------------------------------------------------


def list_vm_gpus(node: str, vmid: int) -> list[VmGpu]:
    """直接讀這台的設定（含尚未生效的變更，與顯卡用量掃描同一個來源）。

    讀不到就讓例外往上拋，不可當成沒掛卡。
    """
    return parse_vm_gpus(proxmox_service.get_config(node, vmid, "qemu"))


def attached_mapping_ids(vmid: int) -> list[str]:
    """這台機器現在掛的顯卡 mapping，依 slot 排序；同一張掛兩次就列兩次。

    顯卡可以事後加、換、拔，開通它的申請單記的已經不準，現況以 PVE 上的設定為準。
    直接讀這台的設定，不用 ``gpu_service.mappings_by_vmid()``：那份全叢集掃描讀某台
    失敗時會漏掉那台，而呼叫端（反挖礦的暫停保護、延期的顯卡預約檢查）都是「沒掛卡
    就放行」。LXC 不會掛顯卡，不讀設定。找不到機器或讀不到設定時例外往上拋。

    用嚴格查找：機器所在的連線連不上時拋 ``ProxmoxConnectionUnavailableError``
    （讀不到），不是 ``NotFoundError``（非嚴格模式會把那些連線上的機器當成不存在）。
    """
    resource = proxmox_service.find_resource(vmid, strict=True)
    if resource["type"] != "qemu":
        return []
    return [gpu.mapping_id for gpu in list_vm_gpus(str(resource["node"]), vmid)]


def _mapping_detail_on_node(mapping_id: str, node: str) -> GPUMappingDetail:
    """這個節點上這張卡的明細，只看這個節點的 maps。

    ``get_gpu_mapping(node=...)`` 的狀態探測的是這個節點的第一個裝置，不會
    受同一個 mapping 在其他節點（例如第一個節點離線）的探測結果影響。
    節點被停用時 ``get_gpu_mapping`` 會因 enabled 檢查拋 BadRequestError；
    停用只是不再放新機器，現有機器仍要能原地調整，所以改用節點所屬連線
    直接讀 mapping 清單、自行篩出這個節點的 maps 重建明細（只讀，不檢查
    enabled）。節點不存在或連線停用時仍拋原本的錯誤。
    """
    try:
        return gpu_service.get_gpu_mapping(mapping_id, node=node)
    except BadRequestError:
        record = next(
            (
                item
                for item in gpu_service._mapping_node_records()
                if getattr(item, "name", None) == node
            ),
            None,
        )
        if record is None or getattr(record, "enabled", True):
            raise
        mappings = gpu_service._read_pci_mappings(get_proxmox_api_for_node(node))
        mapping = next(
            (item for item in mappings if item.get("id") == mapping_id), None
        )
        if mapping is None:
            raise NotFoundError(f"GPU mapping '{mapping_id}' not found")
        maps = [
            device
            for device in gpu_service._parse_mapping_maps(mapping)
            if device.node == node
        ]
        used_by = [
            item
            for item in gpu_service._build_usage_map().get(mapping_id, [])
            if item.node == node
        ]
        return gpu_service._build_mapping_detail(
            mapping_id=mapping_id,
            description=mapping.get("description", ""),
            maps=maps,
            used_by=used_by,
            managed_vmids=gpu_service._get_managed_vmids(),
            mapping_is_mdev=gpu_service._mapping_is_mdev(mapping),
        )


def _device_paths_on(node: str, mapping_id: str) -> list[str]:
    """mapping 在這個節點上每張實體卡的一個裝置位址，依 bus 去重。

    同一張卡的 SR-IOV 多個 VF 共用一個 bus，只需探測其中一個；不同
    bus 是不同實體卡，探測結果不能互相代替（第一張放滿或探測失敗時，
    其他卡仍可能建得出規格）。
    """
    mapping = proxmox_service.get_pci_mapping(
        get_proxmox_api_for_node(node), mapping_id
    )
    paths: list[str] = []
    seen_buses: set[str] = set()
    for device in gpu_service._parse_mapping_maps(mapping):
        if device.node != node or not device.path:
            continue
        bus = gpu_service._bus_key(device.path.strip())
        if bus in seen_buses:
            continue
        seen_buses.add(bus)
        paths.append(device.path)
    return paths


def _device_path_on(node: str, mapping_id: str) -> str | None:
    """mapping 在這個節點上的第一個裝置位址；這個節點沒有這張卡時回 None。"""
    paths = _device_paths_on(node, mapping_id)
    return paths[0] if paths else None


@dataclass(frozen=True)
class CreatableProfilesResult:
    """``creatable_profiles_on`` 的結果，加上探測是否失敗。

    ``profiles`` 的語意和 ``creatable_profiles_on`` 一樣：None＝裸直通卡，
    空清單＝現在建不出任何規格。``unknown`` 為 True 時空清單是因為探測失敗
    （明細狀態 unknown、mapping 讀不到或 mdev 探測逾時），不是卡真的滿了：
    呼叫端不可把這當成放不下而搬到別的節點或回「已滿」。
    """

    profiles: list[str] | None
    unknown: bool = False


def creatable_profiles_state(
    node: str, mapping_id: str
) -> CreatableProfilesResult:
    """``creatable_profiles_on`` 的狀態版：探測失敗時 ``unknown`` 為 True。"""
    try:
        detail = _mapping_detail_on_node(mapping_id, node)
    except Exception as exc:
        logger.error(
            "Failed to read GPU mapping %s on node %s for creatable profiles: %s",
            mapping_id,
            node,
            exc,
        )
        return CreatableProfilesResult([], unknown=True)
    status = mdev_status_of(detail)
    if status == "passthrough":
        return CreatableProfilesResult(None)
    if status == "unknown":
        return CreatableProfilesResult([], unknown=True)
    try:
        paths = _device_paths_on(node, mapping_id)
    except Exception as exc:
        logger.error(
            "Failed to read device paths for GPU mapping %s on node %s: %s",
            mapping_id,
            node,
            exc,
        )
        return CreatableProfilesResult([], unknown=True)
    if not paths:
        # 這個節點沒有這張卡的裝置：不是探測失敗，是真的沒有可建的規格
        return CreatableProfilesResult([])
    # 每張實體卡各探測一次再合併：只看第一張時，第一張放滿（回空）或
    # 探測失敗（回 None），會把其他卡的規格誤判成建不出來。None 與 {}
    # 不能混為一談：至少一張成功就用合併結果，只有成功卡合併後是空
    # 的、且有卡探測失敗時才算 unknown（全部失敗也一樣）。
    merged: dict[str, Any] = {}
    any_success = False
    any_failed = False
    for path in paths:
        probed = gpu_service._get_mdev_types(node, path)
        if probed is None:
            any_failed = True
            # 原始例外在 gpu_service._fetch_mdev_types 只記 debug，這是唯一看得到的紀錄
            logger.error(
                "vGPU profile probe failed for mapping %s (%s on %s); treating as none creatable",
                mapping_id,
                path,
                node,
            )
            continue
        any_success = True
        merged.update(probed)
    if not any_success or (not merged and any_failed):
        return CreatableProfilesResult([], unknown=True)
    ordered = sorted(merged.items(), key=lambda item: (item[1].vram_mb, item[0]))
    # 規格會被組進 hostpci 的 mdev=…，名稱不合白名單的不給選
    return CreatableProfilesResult(
        [
            mdev_type
            for mdev_type, _profile in ordered
            if gpu_service.is_valid_mdev_profile(mdev_type)
        ]
    )


def creatable_profiles_on(node: str, mapping_id: str) -> list[str] | None:
    """這個節點上這張卡現在建得出來的 vGPU 規格（mdev type），VRAM 小到大。

    None＝裸直通卡（沒有 vGPU 規格）；清單可能是空的（卡滿了，或探測失敗）。
    是不是 vGPU 以這個節點明細的狀態為準，不看 ``profiles``：``profiles``
    來自行程內累積的型錄加上探測，後端剛重啟而那張卡又滿了時會是空的。
    狀態只探這個節點的裝置，不可拿 mapping 第一個節點的探測結果套用到
    其他節點（第一個節點離線時其他節點的卡仍要用）。不帶規格的裸 VF
    對 NVIDIA vGPU 不能用，所以探測失敗時回空清單，不可當成裸直通。
    要區分探測失敗與真的滿了時用 ``creatable_profiles_state``。
    """
    return creatable_profiles_state(node, mapping_id).profiles


def _describe(gpu: VmGpu, option: GPUSummary | None) -> VmGpuPublic:
    profile_name, vram_mb = "", 0
    if gpu.mdev_profile:
        profiles = option.profiles if option else []
        profile = next((p for p in profiles if p.mdev_type == gpu.mdev_profile), None)
        profile_name = (profile.name if profile else "") or gpu.mdev_profile
        vram_mb = profile.vram_mb if profile else 0
    return VmGpuPublic(
        slot=gpu.slot,
        mapping_id=gpu.mapping_id,
        mdev_profile=gpu.mdev_profile,
        model=(option.model if option else "") or gpu.mapping_id,
        profile_name=profile_name,
        vram_mb=vram_mb,
    )


def describe_gpus(node: str, gpus: Sequence[VmGpu]) -> list[VmGpuPublic]:
    """機器掛的卡加上型號與 vGPU 規格名稱（查不到的用 mapping id／mdev type 顯示）。"""
    if not gpus:
        return []
    options: dict[str, GPUSummary] = {}
    for option in gpu_service.list_gpu_options(node):
        options.setdefault(option.mapping_id, option)
    return [_describe(gpu, options.get(gpu.mapping_id)) for gpu in gpus]


# ---------------------------------------------------------------------------
# 已核准未套用的預留與各節點的名額
# ---------------------------------------------------------------------------


def _entry_number(resource: dict, key: str, *, vmid: int, node: str) -> float:
    """cluster/resources 條目裡的數值欄位；缺漏或不是數字時回 0 並記 warning。

    節點離線時 PVE 給的條目會少這些欄位，這是預期會發生的情況，不拋錯。
    """
    value = resource.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    logger.warning(
        "Cluster resource entry of VM %s on %s has no numeric '%s' (%s); "
        "treating it as 0 for the GPU change reservation",
        vmid,
        node,
        key,
        value,
    )
    return 0


def _pending_change(
    request: SpecChangeRequest, resource: dict, attached: list[Any]
) -> PendingGpuChange:
    source_node = str(resource["node"])
    # 帶 profile 的 attached（tuple）可以和 requested 做 multiset 差；
    # 只有 mapping ID 的 attached（字串）不知道保留的是哪種 profile，
    # 只能保守處理，見下方 fallback。
    attached_rows: list[tuple[str, str | None]] = []
    known_attached_rows: list[tuple[str, str | None]] = []
    unknown_attached_by_mapping: Counter[str] = Counter()
    for item in attached:
        if isinstance(item, str):
            unknown_attached_by_mapping[item] += 1
            attached_rows.append((item, None))
        else:
            row = (item[0], item[1] or None)
            known_attached_rows.append(row)
            attached_rows.append(row)
    attached_ids = [mapping_id for mapping_id, _profile in attached_rows]
    requested_rows = [
        (mapping_id, profile or None)
        for mapping_id, profile in spec_change_repo.gpu_rows(
            request, SpecChangeGpuSide.requested
        )
    ]
    requested = Counter(mapping_id for mapping_id, _profile in requested_rows)
    moving = bool(request.target_node) and request.target_node != source_node
    if moving:
        slots = dict(requested)
    else:
        # 留在原節點：目前掛的已算在 PVE 用量裡，只預留多出來的
        have = Counter(attached_ids)
        slots = {
            mapping_id: count - have[mapping_id]
            for mapping_id, count in requested.items()
            if count > have[mapping_id]
        }

    target_node = request.target_node or source_node
    # connection ID 在 reserved_slots 建帳本時才解析，避免單純讀取
    # PendingGpuChange 足跡時觸發不必要的節點／DB 查詢。
    connection_id = None
    reservations: Counter[ReservationKey] = Counter()
    if moving:
        # 搬移後所有 requested 卡都要在目標節點重新建立。
        for mapping_id, profile in requested_rows:
            reservations[(connection_id, target_node, mapping_id, profile)] += 1
    else:
        current_rows = [
            (mapping_id, profile or None)
            for mapping_id, profile in spec_change_repo.gpu_rows(
                request, SpecChangeGpuSide.current
            )
        ]
        snapshot_matches = bool(current_rows) and Counter(current_rows) == Counter(
            attached_rows
        )
        if snapshot_matches:
            # 現況快照含 profile，因此只預留 requested 和 current 的 multiset 差。
            additional_rows = Counter(requested_rows) - Counter(current_rows)
            for (mapping_id, profile), count in additional_rows.items():
                reservations[(connection_id, target_node, mapping_id, profile)] += count
        else:
            # 快照和現況不同時，以現況為準：帶 profile 的 attached 已算在
            # PVE 用量裡，只預留 requested 扣掉現況 multiset 之後的差額
            # （例如部分套用後已掛上的那張同一規格，不可再預留一次）。
            additional_rows = Counter(requested_rows) - Counter(known_attached_rows)
            # 拿不到 profile 的 attached 仍佔一個用量名額，但不知道是哪種
            # profile：只把它扣在未指定規格的 requested 上，指定規格的一律
            # 預留，避免把別種規格的卡盲扣成所要的規格。
            for mapping_id, unknown_count in unknown_attached_by_mapping.items():
                none_key = (mapping_id, None)
                if additional_rows.get(none_key):
                    additional_rows[none_key] -= min(unknown_count, additional_rows[none_key])
                    if additional_rows[none_key] == 0:
                        del additional_rows[none_key]
            for (mapping_id, profile), count in additional_rows.items():
                reservations[(connection_id, target_node, mapping_id, profile)] += count

    # 只有要搬移的才在目標節點佔 CPU／記憶體／磁碟；不搬移的不讀，條目缺欄位
    # 也不必記 warning
    size = {
        key: (
            _entry_number(resource, key, vmid=request.vmid, node=source_node)
            if moving
            else 0
        )
        for key in ("maxcpu", "maxmem", "maxdisk")
    }
    return PendingGpuChange(
        request_id=request.id,
        vmid=request.vmid,
        node=target_node,
        source_node=source_node,
        moving=moving,
        slots=slots,
        cpu_cores=float(size["maxcpu"]),
        memory_bytes=int(size["maxmem"]),
        disk_gb=math.ceil(size["maxdisk"] / _GIB),
        target_storage=(getattr(request, "target_storage", None) if moving else None),
        connection_id=connection_id,
        reservations=dict(reservations),
    )


def pending_gpu_changes(
    session: Session, *, exclude_request_id: uuid.UUID | None = None
) -> list[PendingGpuChange]:
    """每張已核准、還沒套用的顯卡調整一筆；機器已不在 PVE 的略過。"""
    requests = spec_change_repo.get_approved_unapplied_gpu_requests(
        session=session, exclude_request_id=exclude_request_id
    )
    if not requests:
        return []
    # 連不上的連線上的機器不會出現在這裡，它們的申請這一輪不預留
    # （那條連線本來也排不進新東西）
    resources = proxmox_service.list_all_resources_by_vmid()
    attached_ids = None
    attached_rows = None
    changes: list[PendingGpuChange] = []
    for request in requests:
        resource = resources.get(request.vmid)
        if resource is None:
            continue
        current_rows = spec_change_repo.gpu_rows(request, SpecChangeGpuSide.current)
        attached: list[Any]
        if current_rows:
            if attached_rows is None:
                attached_rows = gpu_service.gpu_rows_by_vmid()
            attached = attached_rows.get(request.vmid, [])
        else:
            if attached_ids is None:
                attached_ids = gpu_service.mappings_by_vmid()
            attached = attached_ids.get(request.vmid, [])
        changes.append(_pending_change(request, resource, attached))
    return changes


def _coerce_reservation_key(key: tuple[Any, ...]) -> ReservationKey:
    """接受新 four-part key，也接受舊的 (mapping, node) 測試／呼叫端資料。"""
    if len(key) == 4:
        connection_id, node, mapping_id, profile = key
        return connection_id, str(node), str(mapping_id), profile or None
    if len(key) == 2:
        mapping_id, node = key
        return None, str(node), str(mapping_id), None
    if len(key) == 3:
        node, mapping_id, profile = key
        return None, str(node), str(mapping_id), profile or None
    raise ValueError(f"Invalid GPU reservation key: {key!r}")


def reserved_slots(
    session: Session, *, exclude_request_id: uuid.UUID | None = None
) -> dict[ReservationKey, int]:
    """(connection_id, node, mapping_id, mdev_profile) → 預留張數。"""
    reserved: Counter[ReservationKey] = Counter()
    for change in pending_gpu_changes(session, exclude_request_id=exclude_request_id):
        resolved_connection = None
        if not change.reservations or any(
            _coerce_reservation_key(key)[0] is None for key in change.reservations
        ):
            resolved_connection = get_connection_id_for_node(change.node)
        if change.reservations:
            for key, count in change.reservations.items():
                old_connection, node, mapping_id, profile = _coerce_reservation_key(key)
                connection_id = (
                    old_connection if old_connection is not None else resolved_connection
                )
                reserved[(connection_id, node, mapping_id, profile)] += count
        else:
            # 相容舊的 PendingGpuChange 構造者；新資料永遠走 reservations。
            connection_id = (
                change.connection_id
                if change.connection_id is not None
                else resolved_connection
            )
            for mapping_id, count in change.slots.items():
                reserved[(connection_id, change.node, mapping_id, None)] += count
    return dict(reserved)


def reserved_total(
    mapping_id: str,
    *,
    node: str | None = None,
    connection_id: int | None = None,
    mdev_profile: str | None | object = _ANY_PROFILE,
) -> int:
    """依 connection／node／profile 過濾已核准未套用的預留張數。"""
    with Session(engine) as session:
        reserved = reserved_slots(session)
    total = 0
    for key, count in reserved.items():
        reserved_connection, reserved_node, reserved_mapping, profile = (
            _coerce_reservation_key(key)
        )
        if reserved_mapping != mapping_id:
            continue
        if node is not None and reserved_node != node:
            continue
        if (
            connection_id is not None
            and reserved_connection is not None
            and reserved_connection != connection_id
        ):
            continue
        if mdev_profile is not _ANY_PROFILE and profile != mdev_profile:
            continue
        total += count
    return total


def apply_change_reservations(
    session: Session,
    options: list[GPUSummary],
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    open_ended: bool = False,
) -> list[GPUSummary]:
    """一次性扣掉 window 與 spec-change 的完整 profile reservation。"""
    if not options:
        return []
    reservations = list(reserved_slots(session).items())
    if start_at is not None and (end_at is not None or open_ended):
        window_end = end_at or open_ended_window_end(start_at)
        reservations.extend(
            gpu_service.reservation_window_reservations(
                session, start_at=start_at, end_at=window_end
            )
        )
    if not reservations:
        return options
    connection_ids = {
        name.strip(): get_connection_id_for_node(name.strip())
        for option in options
        for name in option.node.split(",")
        if name.strip()
    }
    return gpu_service.apply_profile_reservations(
        options,
        reservations,
        connection_ids=connection_ids,
    )


def _used_by_others(
    mapping_id: str, *, node: str, vmid: int, scan=None
) -> tuple[dict[str, int], frozenset[str]]:
    """PVE 上這張卡各節點已被佔用的數量，扣掉這台機器自己（掛在 ``node`` 上）的；
    以及用量不明的節點：有機器設定讀不到（含節點離線），或這台所在的連線這次
    列不出機器（``node`` 不知道在哪條連線上時見
    ``gpu_service._unlisted_nodes_around``）。

    用嚴格的 ``gpu_service.usage_scan``：整次掃描失敗時例外往上拋，不可當成沒人
    在用。
    """
    if scan is None:
        scan = gpu_service.usage_scan(node)
    used: Counter[str] = Counter()
    own = 0
    for info in scan.usage.get(mapping_id, []):
        if int(info.vmid) == vmid:
            own += 1
        name = str(info.node or "").strip()
        if name:
            used[name] += 1
    used[node] = max(0, used[node] - own)
    return dict(used), scan.unreadable_nodes


def usage_unreadable_nodes(node: str) -> frozenset[str]:
    """最近一次顯卡用量掃描裡，對 ``node`` 上的機器來說用量不明的節點（有機器
    設定讀不到（含節點離線），或 ``node`` 所在的連線這次列不出機器；``node``
    不知道在哪條連線上時，只要有連線列不出機器也算。``free_slots_by_node`` 在
    這些節點一律回 0）；給挑節點與套用流程說明原因用。"""
    return gpu_service.usage_unreadable_nodes(node)


def nodes_with_capacity(
    mapping_id: str, *, mdev_profile: str | None = None
) -> frozenset[str]:
    """這張卡（可選指定 profile）在哪些節點上有名額。"""
    counts = (
        gpu_service.get_gpu_node_counts(mapping_id)
        if mdev_profile is None
        else gpu_service.get_gpu_node_counts(
            mapping_id, mdev_profile=mdev_profile
        )
    )
    return frozenset(name for name, count in counts.items() if count > 0)


def _unbuilt_by_node(
    session: Session,
    mapping_id: str,
    window: tuple[datetime, datetime],
    nodes: Sequence[str],
    requests: Sequence[Any] | None = None,
) -> Counter[str]:
    """時段內已核准、還沒建機的新機申請要用掉的這張卡（依節點）。"""
    start, end = window
    taken: Counter[str] = Counter()
    if requests is None:
        requests = vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window(
            session=session, gpu_mapping_id=mapping_id, window_start=start, window_end=end
        )
    for request in requests:
        target = request.assigned_node or request.desired_node
        # 還沒排到節點的申請可能落在任何一個節點，每個都先扣 1
        taken.update([target] if target else nodes)
    return taken


def _mdev_status(detail: GPUMappingDetail) -> str:
    return mdev_status_of(detail)


def _valid_profile(profile: GPUProfileOption) -> bool:
    return profile.vram_mb > 0 and profile.max_instances > 0


def _resolve_demand_profile(
    detail: GPUMappingDetail,
    profile: str | None,
    *,
    allow_auto: bool,
    auto_for_new: bool = False,
) -> tuple[str | None, GPUProfileOption | None, bool]:
    """Resolve a demand to a known profile; False means capacity is unknown.

    A demand without a profile counts as the one it will be given
    (``gpu_service.auto_profile``).  ``auto_for_new`` is for a card about to be
    attached: it needs a profile that can be created right now.
    """
    profile = profile or None
    status = _mdev_status(detail)
    if status == "unknown":
        return None, None, False
    if status == "passthrough":
        return None, None, profile is None
    specs = {item.mdev_type: item for item in detail.profiles}
    if profile is not None:
        spec = specs.get(profile)
        return profile, spec, spec is not None and _valid_profile(spec)
    if not allow_auto:
        return None, None, False
    chosen = gpu_service.auto_profile(detail.profiles, creatable_only=auto_for_new)
    if chosen is None:
        return None, None, False
    return chosen.mdev_type, chosen, True


@dataclass(frozen=True)
class FreeSlotsResult:
    """空位查詢的結果，加上探測失敗的節點。

    ``values`` 的語意和 ``free_slots_by_node`` 一樣（帶 ``requested`` 時負數
    代表放不下）。``unknown_nodes`` 是 mapping 明細讀不到、mdev 探測失敗
    （狀態 unknown 但節點確實有這張卡的裝置）、或用量／預留的規格無法解析
    而無法判斷空位的節點：這些節點的 ``values`` 只是保守的失敗值，不代表
    真的滿了，呼叫端不可據此搬到別的節點或回「已滿」。用量掃描裡用量不明的
    節點不在這裡（呼叫端用 ``usage_unreadable_nodes`` 判斷，那裡的空位也是
    保守的 0／-1，但要先確認節點確實有這張卡才算）。
    """

    values: dict[str, int]
    unknown_nodes: frozenset[str] = frozenset()


def _profile_free_slots_detailed(
    mapping_id: str,
    *,
    node: str,
    vmid: int,
    nodes: Sequence[str],
    unreadable: frozenset[str],
    scan: gpu_service.UsageScan,
    unbuilt_requests: Sequence[Any],
    reserved: dict[ReservationKey, int],
    mdev_profile: str | None,
    requested: Sequence[GpuSpec] | None = None,
    building_vmids: frozenset[int] = frozenset(),
    detail_by_node: dict[str, GPUMappingDetail] | None = None,
    detail_failures: frozenset[str] = frozenset(),
) -> FreeSlotsResult:
    """Profile-aware free slots, including aggregate VRAM and max-instances.

    ``building_vmids``：替申請單正在建、卡已經掛上的機器。它們的申請不在
    ``unbuilt_requests`` 裡，馬上就會開機，所以還沒開機也要算顯存。
    ``detail_by_node``：呼叫端已用 ``list_gpu_mappings`` 的結果算好的
    逐節點明細；給了就直接用，不再逐節點重新讀 mapping。
    ``detail_failures``：呼叫端已試過、讀不到明細的節點，不再重讀，直接標
    成未知。
    """
    connection_id = get_connection_id_for_node(node)
    result: dict[str, int] = {}
    unknown: set[str] = set()
    for name in nodes:
        failure_value = -1 if requested is not None else 0
        if name in unreadable:
            result[name] = failure_value
            continue
        if detail_by_node is not None and name in detail_by_node:
            detail = detail_by_node[name]
        elif name in detail_failures:
            unknown.add(name)
            result[name] = failure_value
            continue
        else:
            try:
                detail = _mapping_detail_on_node(mapping_id, name)
            except Exception as exc:
                logger.error(
                    "Failed to read GPU mapping %s on node %s for profile capacity: %s",
                    mapping_id,
                    name,
                    exc,
                )
                unknown.add(name)
                result[name] = failure_value
                continue
        status = _mdev_status(detail)
        if status == "unknown":
            # 沒有裝置的節點是真的沒有這張卡，不是探測失敗
            if detail.maps:
                unknown.add(name)
            result[name] = failure_value
            continue

        specs = {
            item.mdev_type: item for item in detail.profiles if _valid_profile(item)
        }
        used: Counter[str | None] = Counter()
        unbuilt: Counter[str | None] = Counter()
        reserved_counts: Counter[str | None] = Counter()
        used_vram = 0
        other_vram = 0
        valid = True

        for info in scan.usage.get(mapping_id, []):
            if info.node != name or (name == node and int(info.vmid) == vmid):
                continue
            profile, spec, ok = _resolve_demand_profile(
                detail, info.mdev_type, allow_auto=False
            )
            if not ok:
                valid = False
                break
            used[profile] += 1
            if status == "mdev" and (
                info.status == "running" or int(info.vmid) in building_vmids
            ):
                if spec is None:
                    valid = False
                    break
                used_vram += spec.vram_mb
        if not valid:
            # 用量／未建機／預留有規格無法解析：空位不明，不可當成真的滿了
            unknown.add(name)
            result[name] = failure_value
            continue

        for request in unbuilt_requests:
            target = getattr(request, "assigned_node", None) or getattr(
                request, "desired_node", None
            )
            if target and target != name:
                continue
            if target:
                target_connection = get_connection_id_for_node(str(target))
                if (
                    target_connection is not None
                    and connection_id is not None
                    and target_connection != connection_id
                ):
                    continue
            profile, spec, ok = _resolve_demand_profile(
                detail, getattr(request, "gpu_mdev_profile", None), allow_auto=True
            )
            if not ok:
                valid = False
                break
            unbuilt[profile] += 1
            if status == "mdev":
                if spec is None:
                    valid = False
                    break
                other_vram += spec.vram_mb
        if not valid:
            # 用量／未建機／預留有規格無法解析：空位不明，不可當成真的滿了
            unknown.add(name)
            result[name] = failure_value
            continue

        for key, count in reserved.items():
            reserved_connection, reserved_node, reserved_mapping, profile = (
                _coerce_reservation_key(key)
            )
            if reserved_mapping != mapping_id or reserved_node != name:
                continue
            if (
                reserved_connection is not None
                and connection_id is not None
                and reserved_connection != connection_id
            ):
                continue
            profile, spec, ok = _resolve_demand_profile(
                detail, profile, allow_auto=True
            )
            if not ok:
                valid = False
                break
            reserved_counts[profile] += count
            if status == "mdev":
                if spec is None:
                    valid = False
                    break
                other_vram += spec.vram_mb * count
        if not valid:
            # 用量／未建機／預留有規格無法解析：空位不明，不可當成真的滿了
            unknown.add(name)
            result[name] = failure_value
            continue

        additional: Counter[str | None] = Counter()
        additional_vram = 0
        if requested is not None:
            for requested_spec in requested:
                if requested_spec.mapping_id != mapping_id:
                    continue
                profile, profile_spec, ok = _resolve_demand_profile(
                    detail, requested_spec.mdev_profile, allow_auto=True, auto_for_new=True
                )
                if not ok:
                    valid = False
                    break
                additional[profile] += 1
                if status == "mdev":
                    if profile_spec is None:
                        valid = False
                        break
                    additional_vram += profile_spec.vram_mb
            if not valid:
                result[name] = failure_value
                continue

        device_count = len(detail.maps) or detail.device_count
        if status == "passthrough":
            if mdev_profile is not None:
                result[name] = failure_value
            else:
                remaining = (
                    device_count
                    - sum(used.values())
                    - sum(unbuilt.values())
                    - sum(reserved_counts.values())
                    - sum(additional.values())
                )
                result[name] = remaining if requested is not None else max(0, remaining)
            continue
        if not detail.used_vram_known or detail.total_vram_mb <= 0:
            # 已用顯存或總顯存不明：空位無法判斷，不可當成真的滿了
            if detail.maps:
                unknown.add(name)
            result[name] = failure_value
            continue

        if mdev_profile is not None:
            profile, spec, ok = _resolve_demand_profile(
                detail, mdev_profile, allow_auto=False
            )
            candidates = [(profile, spec)] if ok and spec is not None else []
        else:
            candidates = list(specs.items())
        if requested is not None and additional and mdev_profile is None:
            candidates = [
                (profile, specs[profile])
                for profile in dict.fromkeys(additional)
                if profile in specs
            ]
        if not candidates:
            result[name] = failure_value
            continue

        if detail.is_sriov:
            # SR-IOV：每個 VF 是一個掛載點，位址數是總上限。
            remaining_slots = (
                device_count
                - sum(used.values())
                - sum(unbuilt.values())
                - sum(reserved_counts.values())
                - sum(additional.values())
            )
        else:
            # 非 SR-IOV 的 mdev 卡只有一個 PCI 位址，卻能同時建立多個
            # mdev 實例，位址數不是上限：由各規格的 max_instances ×
            # 實體卡數與 VRAM 決定（下方 free_values 的另外兩項）。
            remaining_slots = sum(
                detail.physical_gpu_count * spec.max_instances
                for _profile, spec in candidates
                if spec is not None
            )
        remaining_vram = (
            detail.total_vram_mb - used_vram - other_vram - additional_vram
        )
        free_values: list[int] = []
        for profile, spec in candidates:
            if spec is None:
                continue
            profile_used = (
                used[profile]
                + unbuilt[profile]
                + reserved_counts[profile]
                + additional[profile]
            )
            profile_capacity = detail.physical_gpu_count * spec.max_instances
            value = min(
                remaining_slots,
                profile_capacity - profile_used,
                remaining_vram // spec.vram_mb,
            )
            free_values.append(value if requested is not None else max(0, value))
        result[name] = (
            min(free_values, default=0)
            if requested is not None
            else max(free_values, default=0)
        )
    return FreeSlotsResult(values=result, unknown_nodes=frozenset(unknown))


def _profile_free_slots(
    mapping_id: str,
    *,
    node: str,
    vmid: int,
    nodes: Sequence[str],
    unreadable: frozenset[str],
    scan: gpu_service.UsageScan,
    unbuilt_requests: Sequence[Any],
    reserved: dict[ReservationKey, int],
    mdev_profile: str | None,
    requested: Sequence[GpuSpec] | None = None,
    building_vmids: frozenset[int] = frozenset(),
    detail_by_node: dict[str, GPUMappingDetail] | None = None,
    detail_failures: frozenset[str] = frozenset(),
) -> dict[str, int]:
    """``_profile_free_slots_detailed`` 的舊介面，只回空位數字。"""
    return _profile_free_slots_detailed(
        mapping_id,
        node=node,
        vmid=vmid,
        nodes=nodes,
        unreadable=unreadable,
        scan=scan,
        unbuilt_requests=unbuilt_requests,
        reserved=reserved,
        mdev_profile=mdev_profile,
        requested=requested,
        building_vmids=building_vmids,
        detail_by_node=detail_by_node,
        detail_failures=detail_failures,
    ).values


def _node_detail_from_listing(
    mapping: GPUMappingDetail,
    node: str,
    scan: gpu_service.UsageScan,
    managed_vmids: set[int],
) -> GPUMappingDetail:
    """從 ``list_gpu_mappings`` 已取得的 maps 重建這個節點的明細。

    只篩出這個節點的 maps 與用量再走 ``_build_mapping_detail``，探測的
    是這個節點的第一個裝置；不再為每個 (mapping, 節點) 重新向 PVE 讀
    mapping 清單與查節點歸屬。
    """
    maps = [item for item in mapping.maps if item.node == node]
    used_by = [
        item for item in scan.usage.get(mapping.id, []) if item.node == node
    ]
    return gpu_service._build_mapping_detail(
        mapping_id=mapping.id,
        description=mapping.description,
        maps=maps,
        used_by=used_by,
        managed_vmids=managed_vmids,
        mapping_is_mdev=mapping.mdev_status == "mdev",
    )


def get_gpu_free_slots_by_node(
    reservations: Iterable[tuple[tuple[Any, ...], int]] | None = None,
) -> dict[str, int]:
    """各節點目前可用的 GPU 實例數，可再扣掉指定的 profile reservation。

    用完整 usage scan 與 mapping 的 profile catalog，逐節點、逐 profile 計算；
    回傳值是所有 mapping 在該節點可指派實例數的總和。

    選節點算每個節點的容量時都會呼叫這裡，不管那台機器需不需要顯卡，所以 PVE 上的
    顯卡資料讀不到時不拋錯，只當成沒有空位並記 ERROR：不需要顯卡的機器照樣依 CPU
    與記憶體選節點，需要顯卡的選不到那些節點。沒列在結果裡的節點就是 0 個（沒有
    顯卡，或它的連線讀不到 mapping），呼叫端不可當成「不知道」而放行。
    """
    reserved: Counter[ReservationKey] = Counter()
    for key, count in reservations or []:
        reserved[_coerce_reservation_key(key)] += count
    result: dict[str, int] = {}
    try:
        mappings = gpu_service.list_gpu_mappings()
    except Exception as exc:
        # 連線讀不到（ProxmoxError）時各連線的原因已經逐條記過，不必再附 traceback
        logger.error(
            "Failed to list GPU mappings; treating every node as having no free "
            "GPU slot: %s",
            exc,
            exc_info=not isinstance(exc, ProxmoxError),
        )
        return result
    try:
        managed_vmids = gpu_service._get_managed_vmids()
    except Exception as exc:
        logger.error("Failed to read managed VM ids for GPU capacity: %s", exc)
        managed_vmids = set()
    for mapping in mappings:
        nodes = sorted({item.node for item in mapping.maps if item.node})
        for node in nodes:
            try:
                scan = gpu_service.usage_scan(node)
            except Exception:
                logger.error(
                    "Failed to scan GPU usage for node %s; treating it as having "
                    "no free GPU slot",
                    node,
                    exc_info=True,
                )
                result[node] = 0
                continue
            try:
                if mapping.mdev_status == "unknown":
                    # 清單明細的狀態 unknown 時，頂層的 mdev 旗標已經
                    # 遺失（例如同一個 mapping 橫跨多個節點、其中一個節點
                    # 探測失敗）：沿用清單重建會把探測成功但回空清單的節點
                    # 誤判成裸直通卡。只對這種 mapping 逐節點重讀明細，
                    # 讀到原始的頂層旗標；其他 mapping 照舊沿用清單。
                    detail = _mapping_detail_on_node(mapping.id, node)
                else:
                    detail = _node_detail_from_listing(mapping, node, scan, managed_vmids)
            except Exception as exc:
                logger.error(
                    "Failed to build GPU mapping %s detail on node %s: %s",
                    mapping.id,
                    node,
                    exc,
                )
                result[node] = 0
                continue
            free = _profile_free_slots(
                mapping.id,
                node=node,
                vmid=-1,
                nodes=[node],
                unreadable=scan.unreadable_nodes,
                scan=scan,
                unbuilt_requests=[],
                reserved=dict(reserved),
                mdev_profile=None,
                detail_by_node={node: detail},
            )
            result[node] = result.get(node, 0) + free.get(node, 0)
    return result


def free_slots_by_node_detailed(
    mapping_id: str,
    *,
    session: Session,
    node: str,
    vmid: int,
    window: tuple[datetime, datetime],
    exclude_request_id: uuid.UUID | None = None,
    exclude_vm_request_id: uuid.UUID | None = None,
    mdev_profile: str | None = None,
    requested: Sequence[GpuSpec] | None = None,
    fresh_usage: bool = False,
    unbuilt_requests: Sequence[Any] | None = None,
) -> FreeSlotsResult:
    """機器（在 ``node`` 上）所在連線的每個節點，這張卡還能再給它幾張。

    傳入 ``unbuilt_requests`` 時用呼叫端已篩好的未建機申請（例如選點在某個
    檢查點當下生效的預留），不查資料庫；沒傳時照舊查 ``window`` 內重疊的
    未建機申請。傳入的清單呼叫端要保證已依 mapping 與檢查點篩好，空清單
    代表沒有未建機申請。

    容量 − PVE 已用（不含這台自己的）− 時段內未建機的新機申請
    （``exclude_vm_request_id`` 那張不算）− 已核准未套用的顯卡調整預留
    （``exclude_request_id`` 那張不算），不低於 0。帶 ``requested`` 時回傳再扣掉
    這些卡之後的餘數，負的代表放不下。

    兩個排除參數是不同資料表的 id，不可混用：``exclude_request_id`` 是規格調整
    申請（``SpecChangeRequest``），``exclude_vm_request_id`` 是新機申請
    （``VMRequest``）。替一張新機申請掛卡時一定要帶後者：那張申請這時還沒記下
    VMID，不排除的話它要的卡會被算兩次（未建機一次、``requested`` 一次）。

    同時在建的別台，卡已經掛上、申請單還沒記下 VMID 的，只算 PVE 用量那一份
    （``gpu_builds``）。

    還沒建機的申請沒指定規格時，照它建機時會拿到的規格預留
    （``gpu_service.auto_profile``）。

    用量平常讀 ``gpu_service`` 的短期快取。真的要掛卡之前的最後一次檢查帶
    ``fresh_usage``，讀完申請單才重新掃描：別的行程在上一次掃描之後掛上卡、又記下
    VMID 的那台，申請單裡已經沒有它，舊的用量裡也還沒有。

    用量不明的節點不知道還剩多少，一律回 0（不可當成那些機器沒掛卡）：有機器
    設定讀不到的（含節點離線），以及這台所在的連線這次列不出機器（連不上或列
    清單失敗）時那條連線的每個節點；``node`` 不在平台的節點紀錄裡、或紀錄沒有
    歸屬的連線，而有任何連線列不出機器時，``node`` 和沒有歸屬連線的節點也算。
    別的連線列不出機器不影響這台。用量掃描整次失敗時例外往上拋。
    """
    nodes = sorted(get_nodes_for_connection(get_connection_id_for_node(node)) | {node})
    start, end = window
    if unbuilt_requests is None:
        # 先讀申請單、再讀用量。反過來的話，中間剛好掛好卡、記下 VMID 的那一張兩邊都
        # 看不到，它的名額會被當成空的。用量可能來自快取：同一個行程掛卡後會清掉它，
        # 別的行程不會，所以掛卡前的檢查要帶 fresh_usage
        unbuilt_requests = vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window(
            session=session,
            gpu_mapping_id=mapping_id,
            window_start=start,
            window_end=end,
            exclude_request_id=exclude_vm_request_id,
        )
    elif exclude_vm_request_id is not None:
        # 呼叫端傳入的清單可能還含自己，排除參數仍要生效
        unbuilt_requests = [
            item
            for item in unbuilt_requests
            if getattr(item, "id", None) != exclude_vm_request_id
        ]
    unbuilt_requests = list(unbuilt_requests)
    scan = (
        gpu_service.usage_scan(node, fresh=True)
        if fresh_usage
        else gpu_service.usage_scan(node)
    )
    unbuilt_requests, building_vmids = gpu_builds.split_attached_requests(
        session, unbuilt_requests, scan.usage.get(mapping_id, [])
    )
    reserved = reserved_slots(session, exclude_request_id=exclude_request_id)
    has_profile_dimension = (
        requested is not None
        or mdev_profile is not None
        or bool(scan.usage.get(mapping_id))
        or any(hasattr(request, "gpu_mdev_profile") for request in unbuilt_requests)
        or any(
            isinstance(key, tuple)
            and len(key) == 4
            and _coerce_reservation_key(key)[2] == mapping_id
            for key in reserved
        )
    )
    if has_profile_dimension:
        return _profile_free_slots_detailed(
            mapping_id,
            node=node,
            vmid=vmid,
            nodes=nodes,
            unreadable=scan.unreadable_nodes,
            scan=scan,
            unbuilt_requests=unbuilt_requests,
            reserved=reserved,
            mdev_profile=mdev_profile,
            requested=requested,
            building_vmids=building_vmids,
        )

    capacity = gpu_service.get_gpu_node_counts(mapping_id)
    used, unreadable = _used_by_others(
        mapping_id, node=node, vmid=vmid, scan=scan
    )
    unbuilt = _unbuilt_by_node(
        session, mapping_id, window, nodes, requests=unbuilt_requests
    )
    reserved_by_mapping_node: Counter[tuple[str, str]] = Counter()
    for key, count in reserved.items():
        _connection_id, reserved_node, reserved_mapping, _profile = _coerce_reservation_key(key)
        if reserved_mapping == mapping_id:
            reserved_by_mapping_node[(reserved_mapping, reserved_node)] += count
    return FreeSlotsResult(
        values={
            name: 0
            if name in unreadable
            else max(
                0,
                capacity.get(name, 0)
                - used.get(name, 0)
                - unbuilt[name]
                - reserved_by_mapping_node[(mapping_id, name)],
            )
            for name in nodes
        }
    )


def free_slots_by_node(
    mapping_id: str,
    *,
    session: Session,
    node: str,
    vmid: int,
    window: tuple[datetime, datetime],
    exclude_request_id: uuid.UUID | None = None,
    exclude_vm_request_id: uuid.UUID | None = None,
    mdev_profile: str | None = None,
    requested: Sequence[GpuSpec] | None = None,
    fresh_usage: bool = False,
    unbuilt_requests: Sequence[Any] | None = None,
) -> dict[str, int]:
    """``free_slots_by_node_detailed`` 的舊介面，只回空位數字。"""
    return free_slots_by_node_detailed(
        mapping_id,
        session=session,
        node=node,
        vmid=vmid,
        window=window,
        exclude_request_id=exclude_request_id,
        exclude_vm_request_id=exclude_vm_request_id,
        mdev_profile=mdev_profile,
        requested=requested,
        fresh_usage=fresh_usage,
        unbuilt_requests=unbuilt_requests,
    ).values


def free_slots_for_requested_groups(
    mapping_id: str,
    *,
    session: Session,
    node: str,
    vmid: int,
    window: tuple[datetime, datetime],
    exclude_request_id: uuid.UUID | None = None,
    exclude_vm_request_id: uuid.UUID | None = None,
    groups: Sequence[Sequence[GpuSpec]],
) -> list[FreeSlotsResult]:
    """一次算出同一張卡多組 ``requested``（例如空白預設加每個 vGPU 規格）的空位。

    用量掃描、未建機申請單、預留帳本與逐節點 mapping 明細只讀一次，
    各組只在記憶體裡用同一份明細與帳本算剩餘量，回傳順序和 ``groups`` 一致。
    逐組呼叫 ``free_slots_by_node`` 時每組都要重讀這些資料，規格一多就
    變成對 PVE 的大量循序請求。
    """
    if not groups:
        return []
    nodes = sorted(get_nodes_for_connection(get_connection_id_for_node(node)) | {node})
    start, end = window
    unbuilt_requests = vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window(
        session=session,
        gpu_mapping_id=mapping_id,
        window_start=start,
        window_end=end,
        exclude_request_id=exclude_vm_request_id,
    )
    scan = gpu_service.usage_scan(node)
    unbuilt_requests, building_vmids = gpu_builds.split_attached_requests(
        session, unbuilt_requests, scan.usage.get(mapping_id, [])
    )
    reserved = reserved_slots(session, exclude_request_id=exclude_request_id)
    detail_by_node: dict[str, GPUMappingDetail] = {}
    detail_failures: set[str] = set()
    for name in nodes:
        try:
            detail_by_node[name] = _mapping_detail_on_node(mapping_id, name)
        except Exception as exc:
            logger.error(
                "Failed to read GPU mapping %s on node %s for profile capacity: %s",
                mapping_id,
                name,
                exc,
            )
            detail_failures.add(name)
    return [
        _profile_free_slots_detailed(
            mapping_id,
            node=node,
            vmid=vmid,
            nodes=nodes,
            unreadable=scan.unreadable_nodes,
            scan=scan,
            unbuilt_requests=unbuilt_requests,
            reserved=reserved,
            mdev_profile=None,
            requested=list(group),
            building_vmids=building_vmids,
            detail_by_node=detail_by_node,
            detail_failures=frozenset(detail_failures),
        )
        for group in groups
    ]


# ---------------------------------------------------------------------------
# 搬機器的足跡
# ---------------------------------------------------------------------------


def _size_gb(size: str | None) -> int:
    """``size=`` 的值換成 GB（無條件捨去，不足 1 GB 的是 0）。"""
    if not size:
        return 0
    match = _SIZE_RE.fullmatch(size.strip())
    if match is None:
        raise ProxmoxError(f"Unrecognised disk size '{size}' in VM config")
    size_bytes = int(float(match.group(1)) * _SIZE_FACTORS[match.group(2).upper()])
    return size_bytes // _GIB


def _volume(value: object) -> tuple[str, int, bool] | None:
    """磁碟設定值 → (儲存, 要複製的 GB, 大小是否已知)。

    不是 ``storage:volume`` 的（光碟機的 ``none``／``cdrom``、實體磁碟路徑）回
    None。光碟（cloud-init、ISO）不必複製大小，但它的儲存仍算進來；一般磁碟
    缺少 ``size=`` 時大小標記為未知，不得當成 0。
    """
    first = str(value).split(",", 1)[0].strip()
    options = _options(value)
    volume = options.get("file", "") if "=" in first else first
    storage, has_volume, name = volume.partition(":")
    storage = storage.strip()
    if not has_volume or not storage or not name or storage.startswith("/"):
        return None
    if options.get("media") == "cdrom":
        return storage, 0, True
    size = options.get("size")
    return storage, _size_gb(size), bool(size)


def _shared_storages(session: Session, node: str) -> set[str]:
    return {
        storage.storage
        for storage in proxmox_storage_repo.get_all_storages(session)
        if storage.node_name == node and storage.is_shared
    }


# PVE 設定沒寫 cores／memory 時的預設值（QemuServer.pm：cores 預設 1、
# memory 預設 512 MiB）；GET config 不會列出沒設定的鍵，不可當成讀不到。
_DEFAULT_CORES = 1
_DEFAULT_MEMORY_MB = 512


def machine_footprint(node: str, vmid: int, *, session: Session) -> MachineFootprint:
    """把這台（在 ``node`` 上）整台搬走要帶的 CPU、記憶體與本機磁碟。

    儲存在 ``proxmox_storages`` 裡這個節點標成共用的不算本機；查不到的儲存當成
    本機（寧可多帶）。設定讀得到但沒寫 cores／memory 時用 PVE 預設值；
    讀設定本身失敗時例外照常往上拋。
    """
    specs = proxmox_service.get_current_specs(node, vmid, "qemu")
    config = proxmox_service.get_config(node, vmid, "qemu", current=True)
    # QEMU 的 cores 是每個 socket 的核心數；total vCPU 必須乘上 sockets。
    # 舊的測試／producer 可能只提供 get_current_specs 的 cpu，保留該相容來源。
    cores_value = config.get("cores", config.get("cpus"))
    if cores_value is None:
        cores_value = specs.get("cpu")
    if cores_value is None:
        cores_value = _DEFAULT_CORES
    cores = int(cores_value) * int(config.get("sockets") or 1)
    memory_value = specs.get("memory")
    if memory_value is None:
        memory_value = config.get("memory")
    if memory_value is None:
        memory_value = _DEFAULT_MEMORY_MB
    shared = _shared_storages(session, node)
    local_gb = 0
    local_disk_known = True
    local_storages: set[str] = set()
    for key, value in config.items():
        volume = _volume(value) if _DISK_KEY_RE.fullmatch(str(key)) else None
        if volume is None or volume[0] in shared:
            continue
        local_storages.add(volume[0])
        local_gb += volume[1]
        local_disk_known = local_disk_known and volume[2]
    return MachineFootprint(
        cores=cores,
        memory_mb=int(memory_value),
        local_disk_gb=local_gb,
        local_storages=frozenset(local_storages),
        local_disk_known=local_disk_known,
    )
