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
from dataclasses import dataclass
from datetime import datetime

from sqlmodel import Session

from app.core.db import engine
from app.exceptions import NotFoundError, ProxmoxError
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
from app.schemas.gpu import GPUSummary, VmGpuPublic
from app.services.proxmox import gpu_service

logger = logging.getLogger(__name__)

# PVE 的 hostpci0..hostpci15
HOSTPCI_SLOTS = 16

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


@dataclass(frozen=True)
class MachineFootprint:
    """把整台機器搬到別的節點要帶過去的資源。

    ``local_storages`` 是機器在本機儲存上的所有 volume 所在的儲存（含 cloud-init、
    EFI、``unused<n>``）：非空就要帶 ``with-local-disks``。

    ``local_disk_gb`` 只加總設定裡有 ``size=`` 的本機磁碟，不含 ``unused<n>``
    （它們沒有 ``size=``），所以目標節點實際需要的空間可能比這個數字大；
    空間不夠時由 PVE 的搬移任務回報失敗。
    """

    cores: int
    memory_mb: int
    local_disk_gb: int
    local_storages: frozenset[str]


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


def has_foreign_passthrough(config: dict) -> bool:
    """機器有沒有平台沒管的直通裝置：不經 mapping 的 hostpci，或直通主機的 USB。"""
    if any(
        not _options(value).get("mapping") for _slot, value in _hostpci_entries(config)
    ):
        return True
    return any(
        _USB_KEY_RE.fullmatch(str(key)) and "host" in _options(value)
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


def _gpu_option(node: str, mapping_id: str) -> GPUSummary:
    """這個節點所在連線上這張卡的選項；連線上沒有這個 mapping 時拋 NotFoundError。"""
    for option in gpu_service.list_gpu_options(node):
        if option.mapping_id == mapping_id:
            return option
    raise NotFoundError(f"GPU mapping '{mapping_id}' not found")


def _device_path_on(node: str, mapping_id: str) -> str | None:
    """mapping 在這個節點上的裝置位址；這個節點沒有這張卡時回 None。"""
    mapping = proxmox_service.get_pci_mapping(
        get_proxmox_api_for_node(node), mapping_id
    )
    return next(
        (
            device.path
            for device in gpu_service._parse_mapping_maps(mapping)
            if device.node == node and device.path
        ),
        None,
    )


def creatable_profiles_on(node: str, mapping_id: str) -> list[str] | None:
    """這個節點上這張卡現在建得出來的 vGPU 規格（mdev type），VRAM 小到大。

    None＝裸直通卡（沒有 vGPU 規格）；清單可能是空的（卡滿了，或探測失敗）。
    是不是 vGPU 以選項的 ``has_mdev`` 為準，不看 ``profiles``：``profiles`` 來自
    行程內累積的型錄加上 mapping 第一個裝置的探測，後端剛重啟而那張卡又滿了時
    會是空的。不帶規格的裸 VF 對 NVIDIA vGPU 不能用，所以探測失敗時回空清單，
    不可當成裸直通。
    """
    if not _gpu_option(node, mapping_id).has_mdev:
        return None
    path = _device_path_on(node, mapping_id)
    if path is None:
        return []
    probed = gpu_service._get_mdev_types(node, path)
    if probed is None:
        # 原始例外在 gpu_service._fetch_mdev_types 只記 debug，這是唯一看得到的紀錄
        logger.error(
            "vGPU profile probe failed for mapping %s (%s on %s); treating as none creatable",
            mapping_id,
            path,
            node,
        )
        return []
    ordered = sorted(probed.items(), key=lambda item: (item[1].vram_mb, item[0]))
    # 規格會被組進 hostpci 的 mdev=…，名稱不合白名單的不給選
    return [
        mdev_type
        for mdev_type, _profile in ordered
        if gpu_service.is_valid_mdev_profile(mdev_type)
    ]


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
    request: SpecChangeRequest, resource: dict, attached: list[str]
) -> PendingGpuChange:
    source_node = str(resource["node"])
    requested = Counter(
        mapping_id
        for mapping_id, _profile in spec_change_repo.gpu_rows(
            request, SpecChangeGpuSide.requested
        )
    )
    moving = bool(request.target_node) and request.target_node != source_node
    if moving:
        slots = dict(requested)
    else:
        # 留在原節點：目前掛的已算在 PVE 用量裡，只預留多出來的
        have = Counter(attached)
        slots = {
            mapping_id: count - have[mapping_id]
            for mapping_id, count in requested.items()
            if count > have[mapping_id]
        }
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
        node=request.target_node or source_node,
        source_node=source_node,
        moving=moving,
        slots=slots,
        cpu_cores=float(size["maxcpu"]),
        memory_bytes=int(size["maxmem"]),
        disk_gb=math.ceil(size["maxdisk"] / _GIB),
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
    # 讀某台設定失敗時 mappings_by_vmid 會漏掉那台：沒出現就當 0 張，
    # 結果是多預留，偏安全
    attached = gpu_service.mappings_by_vmid()
    changes: list[PendingGpuChange] = []
    for request in requests:
        resource = resources.get(request.vmid)
        if resource is None:
            continue
        changes.append(
            _pending_change(request, resource, attached.get(request.vmid, []))
        )
    return changes


def reserved_slots(
    session: Session, *, exclude_request_id: uuid.UUID | None = None
) -> dict[tuple[str, str], int]:
    """(mapping_id, node) → 已核准未套用的顯卡調整在那裡預留的張數。"""
    reserved: Counter[tuple[str, str]] = Counter()
    for change in pending_gpu_changes(session, exclude_request_id=exclude_request_id):
        for mapping_id, count in change.slots.items():
            reserved[(mapping_id, change.node)] += count
    return dict(reserved)


def reserved_total(mapping_id: str) -> int:
    """這張卡被已核准未套用的顯卡調整預留了幾張（所有節點加總）。

    給手上沒有 session 的建機流程用，自己開一個。
    """
    with Session(engine) as session:
        reserved = reserved_slots(session)
    return sum(
        count
        for (reserved_id, _node), count in reserved.items()
        if reserved_id == mapping_id
    )


def apply_change_reservations(
    session: Session, options: list[GPUSummary]
) -> list[GPUSummary]:
    """把已核准未套用的顯卡調整預留扣進選項的可用數。

    和 ``gpu_service.apply_reservation_window`` 同一套：``available_count`` 扣掉
    預留（不低於 0），實際扣掉的張數加進 ``used_count``（上限是
    ``capacity_count``，沒有才退回 ``device_count``）。原本的物件不改。
    """
    if not options:
        return []
    per_mapping: Counter[str] = Counter()
    for (mapping_id, _node), count in reserved_slots(session).items():
        per_mapping[mapping_id] += count
    adjusted: list[GPUSummary] = []
    for option in options:
        reserved = per_mapping[option.mapping_id]
        if reserved <= 0:
            adjusted.append(option)
            continue
        available = max(0, option.available_count - reserved)
        taken = max(0, option.available_count - available)
        capacity = option.capacity_count or option.device_count
        adjusted.append(
            option.model_copy(
                update={
                    "used_count": min(capacity, option.used_count + taken),
                    "available_count": available,
                }
            )
        )
    return adjusted


def _used_by_others(
    mapping_id: str, *, node: str, vmid: int
) -> tuple[dict[str, int], frozenset[str]]:
    """PVE 上這張卡各節點已被佔用的數量，扣掉這台機器自己（掛在 ``node`` 上）的；
    以及用量不明的節點：有機器設定讀不到（含節點離線），或這台所在的連線這次
    列不出機器（``node`` 不知道在哪條連線上時見
    ``gpu_service._unlisted_nodes_around``）。

    用嚴格的 ``gpu_service.usage_scan``：整次掃描失敗時例外往上拋，不可當成沒人
    在用（``get_gpu_used_slots_by_node`` 會吞掉錯誤回空的）。
    """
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


def nodes_with_capacity(mapping_id: str) -> frozenset[str]:
    """這張卡在哪些節點上有名額（PVE 的 mapping 有那個節點、容量大於 0）。

    和 ``free_slots_by_node`` 用同一個容量來源；給挑節點判斷「讀不到的節點
    本來有沒有這張卡」用。
    """
    return frozenset(
        name
        for name, count in gpu_service.get_gpu_node_counts(mapping_id).items()
        if count > 0
    )


def _unbuilt_by_node(
    session: Session,
    mapping_id: str,
    window: tuple[datetime, datetime],
    nodes: Sequence[str],
) -> Counter[str]:
    """時段內已核准、還沒建機的新機申請要用掉的這張卡（依節點）。"""
    start, end = window
    taken: Counter[str] = Counter()
    for request in vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window(
        session=session, gpu_mapping_id=mapping_id, window_start=start, window_end=end
    ):
        target = request.assigned_node or request.desired_node
        # 還沒排到節點的申請可能落在任何一個節點，每個都先扣 1
        taken.update([target] if target else nodes)
    return taken


def free_slots_by_node(
    mapping_id: str,
    *,
    session: Session,
    node: str,
    vmid: int,
    window: tuple[datetime, datetime],
    exclude_request_id: uuid.UUID | None = None,
) -> dict[str, int]:
    """機器（在 ``node`` 上）所在連線的每個節點，這張卡還能再給它幾張。

    容量 − PVE 已用（不含這台自己的）− 時段內未建機的新機申請 − 已核准未套用
    的顯卡調整預留（``exclude_request_id`` 那張不算），不低於 0。

    用量不明的節點不知道還剩多少，一律回 0（不可當成那些機器沒掛卡）：有機器
    設定讀不到的（含節點離線），以及這台所在的連線這次列不出機器（連不上或列
    清單失敗）時那條連線的每個節點；``node`` 不在平台的節點紀錄裡、或紀錄沒有
    歸屬的連線，而有任何連線列不出機器時，``node`` 和沒有歸屬連線的節點也算。
    別的連線列不出機器不影響這台。用量掃描整次失敗時例外往上拋。
    """
    nodes = sorted(get_nodes_for_connection(get_connection_id_for_node(node)) | {node})
    capacity = gpu_service.get_gpu_node_counts(mapping_id)
    used, unreadable = _used_by_others(mapping_id, node=node, vmid=vmid)
    unbuilt = _unbuilt_by_node(session, mapping_id, window, nodes)
    reserved = reserved_slots(session, exclude_request_id=exclude_request_id)
    return {
        name: 0
        if name in unreadable
        else max(
            0,
            capacity.get(name, 0)
            - used.get(name, 0)
            - unbuilt[name]
            - reserved.get((mapping_id, name), 0),
        )
        for name in nodes
    }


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


def _volume(value: object) -> tuple[str, int] | None:
    """磁碟設定值 → (儲存, 要複製的 GB)。

    不是 ``storage:volume`` 的（光碟機的 ``none``／``cdrom``、實體磁碟路徑）回
    None。光碟（cloud-init、ISO）不必複製大小，但它的儲存仍算進來。
    """
    first = str(value).split(",", 1)[0].strip()
    options = _options(value)
    volume = options.get("file", "") if "=" in first else first
    storage, has_volume, name = volume.partition(":")
    storage = storage.strip()
    if not has_volume or not storage or not name or storage.startswith("/"):
        return None
    if options.get("media") == "cdrom":
        return storage, 0
    return storage, _size_gb(options.get("size"))


def _shared_storages(session: Session, node: str) -> set[str]:
    return {
        storage.storage
        for storage in proxmox_storage_repo.get_all_storages(session)
        if storage.node_name == node and storage.is_shared
    }


def _required_spec(specs: dict, key: str, *, node: str, vmid: int) -> int:
    value = specs.get(key)
    if value is None:
        raise ProxmoxError(f"VM {vmid} on {node} has no '{key}' in its config")
    return int(value)


def machine_footprint(node: str, vmid: int, *, session: Session) -> MachineFootprint:
    """把這台（在 ``node`` 上）整台搬走要帶的 CPU、記憶體與本機磁碟。

    儲存在 ``proxmox_storages`` 裡這個節點標成共用的不算本機；查不到的儲存當成
    本機（寧可多帶）。
    """
    specs = proxmox_service.get_current_specs(node, vmid, "qemu")
    config = proxmox_service.get_config(node, vmid, "qemu")
    shared = _shared_storages(session, node)
    local_gb = 0
    local_storages: set[str] = set()
    for key, value in config.items():
        volume = _volume(value) if _DISK_KEY_RE.fullmatch(str(key)) else None
        if volume is None or volume[0] in shared:
            continue
        local_storages.add(volume[0])
        local_gb += volume[1]
    return MachineFootprint(
        cores=_required_spec(specs, "cpu", node=node, vmid=vmid),
        memory_mb=_required_spec(specs, "memory", node=node, vmid=vmid),
        local_disk_gb=local_gb,
        local_storages=frozenset(local_storages),
    )
