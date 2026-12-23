"""GPU (PCI resource mapping) service.

Builds GPU availability and usage tracking on top of the /cluster/mapping/pci
and mdev helpers in ``infrastructure/proxmox/operations`` by cross-referencing
VM configurations.
"""

import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, NamedTuple

from sqlmodel import Session, select

from app.core.db import engine
from app.domain.placement.window import open_ended_window_end
from app.exceptions import BadRequestError, ConflictError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_nodes_for_connection,
    get_proxmox_api,
    get_proxmox_api_for_node,
)
from app.infrastructure.proxmox.operations import (
    create_pci_mapping,
    delete_pci_mapping,
    get_pci_mapping,
    get_qemu_config_via,
    iter_connection_clients,
    list_cluster_vm_resources,
    list_connection_keys,
    list_pci_mappings,
    list_pci_mdev_types,
)
from app.models import Resource
from app.repositories import proxmox_connection as connection_repo
from app.repositories import proxmox_node as node_repo
from app.repositories import vm_request as vm_request_repo
from app.schemas.gpu import (
    GPUDeviceMap,
    GPUMappingDetail,
    GPUProfileOption,
    GPUSummary,
    GPUUsageInfo,
    MdevStatus,
    mdev_status_of,
)

logger = logging.getLogger(__name__)
_GPU_NODE_COUNTS_CACHE_TTL_SECONDS = 20
_gpu_node_counts_cache: dict[str, tuple[float, dict[str, int]]] = {}
_gpu_node_counts_cache_lock = threading.Lock()

# PVE 沒有批次讀 VM 設定的 API，只能一台一台問；序列化會讓 GPU 管理頁
# 隨叢集 VM 數線性變慢，因此併發送出並對整份掃描結果做短期快取。
_VM_CONFIG_FETCH_WORKERS = 12
_USAGE_MAP_CACHE_TTL_SECONDS = 15


class UsageScan(NamedTuple):
    """一次顯卡用量掃描的結果。

    ``usage``：mapping id → 掛著它的 VM。``unreadable_nodes``：有 VM 設定讀不到
    的節點（狀態 unknown 的 VM 也照樣去讀，讀得到就照常計入）；那些 VM 掛了什麼
    不知道，``usage`` 裡沒有它們，所以這些節點上的用量可能少算。

    ``listed_connections``：這次有列出機器清單的連線。連不上（被
    ``iter_connection_clients`` 略過）或列清單失敗的連線不在裡面，它們的 VM 整個
    沒掃到；掃描本身不去查那些連線有哪些節點，由嚴格版 ``usage_scan`` 依要調整
    的機器所在的節點補進 ``unreadable_nodes``。
    """

    usage: dict[str, list[GPUUsageInfo]]
    unreadable_nodes: frozenset[str] = frozenset()
    listed_connections: frozenset[int | None] = frozenset()


class _UsageMapCache:
    """模組層快取狀態；用屬性而非 global 重新綁定，測試可直接重置 ``entry``。

    讀不到的節點和用量放在同一筆，同一個時間過期。
    """

    entry: tuple[float, UsageScan] | None = None


_usage_map_cache = _UsageMapCache()
_usage_map_cache_lock = threading.Lock()

# mdev 探測同樣是每個 mapping 一次 HTTP；creatable 旗標會變動，只做短期快取。
_MDEV_TYPES_CACHE_TTL_SECONDS = 15
_mdev_types_cache: dict[tuple[str, str], tuple[float, dict[str, "MdevProfile"] | None]] = {}
_mdev_types_cache_lock = threading.Lock()

# 累積式 vGPU profile 目錄（type → 規格）。NVIDIA 驅動只回報「目前還建立得
# 起來」的 profile：記憶體吃緊時大 profile 會從清單消失，但已佔用 VM 的
# used VRAM 仍需要它們的規格。規格對同一驅動版本是靜態的，process 存活期間
# 看過一次就永久記住。
_mdev_profile_catalog: dict[str, "MdevProfile"] = {}

# PVE PCI mapping id 的格式（pve-configid）。id 會被 proxmoxer 當成 URL 路徑片段
# （'/' 會被拆開、'..' 會被 urllib3 消去），也會被組進 hostpci 的
# ``mapping=<id>`` 逗號分隔字串，所以任何來自使用者的 id 都要先過這個白名單。
_MAPPING_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def is_valid_mapping_id(mapping_id: object) -> bool:
    return isinstance(mapping_id, str) and bool(_MAPPING_ID_RE.fullmatch(mapping_id))


# vGPU（mdev）profile 名稱也會被組進 hostpci 的 ``mdev=<profile>`` 逗號分隔字串，
# 白名單擋掉逗號、等號，避免夾帶其他 hostpci 選項（例如 ``rombar=0``）。
MDEV_PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def is_valid_mdev_profile(value: object) -> bool:
    return isinstance(value, str) and bool(MDEV_PROFILE_RE.fullmatch(value))


def _get_managed_vmids() -> set[int]:
    """Return the set of VMIDs that are tracked in the SkyLab DB."""
    try:
        with Session(engine) as session:
            rows = session.exec(select(Resource.vmid)).all()
            return {int(v) for v in rows if v is not None}
    except Exception as e:
        logger.error("Failed to load managed VMIDs from DB: %s", e)
        return set()


def _parse_map_entry(entry: str) -> GPUDeviceMap:
    """Parse a PVE map entry string like 'node=pve1,path=0000:01:00.0,...'."""
    parts: dict[str, str] = {}
    for segment in entry.split(","):
        if "=" in segment:
            key, _, val = segment.partition("=")
            parts[key.strip()] = val.strip()
    # mdev=1 or mdev=true indicates mediated device (SR-IOV / vGPU)
    is_mdev = parts.get("mdev", "0") in ("1", "true")
    return GPUDeviceMap(
        node=parts.get("node", ""),
        path=parts.get("path", ""),
        id=parts.get("id", ""),
        subsystem_id=parts.get("subsystem-id"),
        iommu_group=int(parts["iommu_group"]) if "iommu_group" in parts else None,
        description=parts.get("description"),
        is_mdev=is_mdev,
    )


def _parse_mapping_maps(mapping: Any) -> list[GPUDeviceMap]:
    """把 PVE mapping 的 ``map`` 欄位（字串或字串清單）解析成裝置清單。"""
    raw_maps = mapping.get("map", []) if isinstance(mapping, dict) else []
    if isinstance(raw_maps, str):
        raw_maps = [raw_maps]
    return [_parse_map_entry(m) for m in raw_maps if isinstance(m, str)]


def _mapping_target_node(map_entries: list[str]) -> str | None:
    """Return the first named node for legacy callers; never select a client."""
    return next(
        (
            item.node
            for item in (_parse_map_entry(str(entry)) for entry in map_entries)
            if item.node
        ),
        None,
    )


def _bus_key(path: str) -> str:
    """PCI 路徑 DDDD:BB:DD.F 的 ``domain:bus`` 部分（同 bus = 同一張實體卡）。"""
    parts = path.split(":")
    return f"{parts[0]}:{parts[1]}" if len(parts) >= 2 else path


def _extract_gpu_info(description: str, mapping_id: str) -> tuple[str, str, int]:
    """Try to extract GPU model and VRAM from the description or mapping ID.

    Returns (model, vram_str, vram_mb).
    """
    text = description or mapping_id
    model = text
    vram = ""
    vram_mb = 0

    # Try to find VRAM pattern like "24GB", "12 GB", "8192MB", "8G"
    # 數字與空白都用有界量詞（而非 \d+、\s*）避免長輸入造成多項式回溯；
    # (?<!\d) 確保不會從長數字中間開始匹配
    vram_match = re.search(
        r"(?<!\d)(\d{1,6})\s{0,8}(GiB|MiB|GB|MB|G|M)(?![A-Za-z])",
        text,
        re.IGNORECASE,
    )
    if vram_match:
        amount = int(vram_match.group(1))
        unit = vram_match.group(2).upper()
        if unit in ("MB", "MIB", "M"):
            vram_mb = amount
            if amount < 1024:
                vram = f"{amount} MB"
            elif amount % 1024 == 0:
                vram = f"{amount // 1024} GB"
            else:
                gb_amount = amount / 1024
                vram = f"{gb_amount:.2f}".rstrip("0").rstrip(".") + " GB"
        else:
            vram = f"{amount} GB"
            vram_mb = amount * 1024

    return model, vram, vram_mb


def _count_physical_gpus(maps: list[GPUDeviceMap]) -> tuple[int, bool]:
    """Estimate physical GPU count by grouping PCI paths by bus number.

    PCI path format: DDDD:BB:DD.F  (domain:bus:device.function)
    - Different bus numbers → different physical GPUs
    - Same bus, different device/function → SR-IOV VFs of the same GPU

    Returns (physical_gpu_count, is_sriov).
    """
    buses: set[str] = set()
    for m in maps:
        path = m.path.strip()
        if not path:
            continue
        # Extract domain:bus portion (e.g. "0000:15" from "0000:15:01.3")
        buses.add(_bus_key(path))

    physical = max(len(buses), 1) if maps else 0
    is_sriov = len(maps) > len(buses) if buses else False
    return physical, is_sriov


class MdevProfile(NamedTuple):
    """A vGPU (mdev) profile exposed by PVE for a PCI device."""

    name: str            # e.g. "NVIDIA H200-4C"
    vram_mb: int         # framebuffer per instance
    max_instances: int   # max instances per physical GPU (0 = unknown)


def _parse_vram_from_profile_text(text: str) -> int:
    """Extract VRAM in MB from a profile name or free-form description.

    Examples:
      "GRID H200 NVL-16Q" → 16384 (16 GB)
      "GRID A100-40C"     → 40960 (40 GB)
      "NVIDIA A100-1-5C"  → 5120  (5 GB)
    """
    # Match the last number before a Q/C/A/B suffix at end-of-string
    match = re.search(r"[\-](\d+)[QCAB]\s*$", text.strip(), re.IGNORECASE)
    if match:
        return int(match.group(1)) * 1024
    # Fallback: generic "XX GB" pattern
    match = re.search(r"(\d+)\s*(GB|GiB)", text, re.IGNORECASE)
    if match:
        return int(match.group(1)) * 1024
    return 0


def _parse_mdev_entry(mdev: dict) -> MdevProfile:
    """Parse one entry of PVE's /nodes/{node}/hardware/pci/{path}/mdev.

    Modern NVIDIA SR-IOV vGPU (Ampere/Hopper) returns a key=value description:
      name: "NVIDIA H200-4C"
      description: "class=Compute\\nmax-instances=32\\n...\\nframebuffer-size=4096MiB\\n..."
    Legacy GRID drivers put the profile name in the description instead.
    """
    name = str(mdev.get("name", "") or "")
    description = str(mdev.get("description", "") or "")

    props: dict[str, str] = {}
    for line in re.split(r"[\n,]", description):
        key, _, val = line.partition("=")
        if val:
            props[key.strip().lower()] = val.strip()

    vram_mb = 0
    fb = props.get("framebuffer-size", "")
    fb_match = re.match(r"(\d+)\s*(MiB|MB|GiB|GB)?", fb, re.IGNORECASE)
    if fb_match and fb_match.group(1):
        amount = int(fb_match.group(1))
        unit = (fb_match.group(2) or "MiB").upper()
        vram_mb = amount * 1024 if unit in ("GB", "GIB") else amount
    if vram_mb <= 0:
        vram_mb = _parse_vram_from_profile_text(name) or _parse_vram_from_profile_text(
            description
        )

    try:
        max_instances = int(props.get("max-instances", "0"))
    except ValueError:
        max_instances = 0

    return MdevProfile(name=name, vram_mb=vram_mb, max_instances=max_instances)


def _fetch_mdev_types(node: str, pci_path: str) -> dict[str, MdevProfile] | None:
    """Query available mdev types for a PCI device from PVE (uncached)."""
    try:
        mdev_list = list_pci_mdev_types(node, pci_path)
    except Exception as e:
        logger.error("Cannot get mdev types for %s on %s: %s", pci_path, node, e)
        return None

    result: dict[str, MdevProfile] = {}
    for mdev in mdev_list:
        mdev_type = mdev.get("type", "")
        if mdev_type:
            result[mdev_type] = _parse_mdev_entry(mdev)
    _mdev_profile_catalog.update(result)
    return result


def _get_mdev_types(node: str, pci_path: str) -> dict[str, MdevProfile] | None:
    """Query available mdev types for a PCI device, with a short TTL cache.

    Returns dict of mdev_type (e.g. "nvidia-1436") → MdevProfile.
    注意語意：NVIDIA 驅動只回報「目前還建立得起來」的 profile——
    空 dict 代表查詢成功但已無法再建立任何 vGPU（記憶體已滿或非 vGPU 裝置）；
    None 代表查詢失敗（無法連線等），呼叫端應退回保守估計。

    每個 mapping 都要探測一次，列表頁一次就是數個 HTTP round trip；
    creatable 旗標會變動，所以只快取數秒，足以讓同一次列表與緊接著的
    自動刷新共用結果。
    """
    key = (node, pci_path)
    now = time.time()
    with _mdev_types_cache_lock:
        cached = _mdev_types_cache.get(key)
        if cached and now - cached[0] < _MDEV_TYPES_CACHE_TTL_SECONDS:
            return dict(cached[1]) if cached[1] is not None else None

    result = _fetch_mdev_types(node, pci_path)
    with _mdev_types_cache_lock:
        _mdev_types_cache[key] = (time.time(), result)
    return dict(result) if result is not None else None


def _prefetch_mdev_types(maps_per_mapping: list[list[GPUDeviceMap]]) -> None:
    """並行預熱 mdev 探測快取，讓後續逐 mapping 的解析不再各自等待 HTTP。"""
    targets = {
        (maps[0].node, maps[0].path)
        for maps in maps_per_mapping
        if maps and maps[0].node and maps[0].path
    }
    if len(targets) <= 1:
        return
    with ThreadPoolExecutor(max_workers=min(len(targets), _VM_CONFIG_FETCH_WORKERS)) as pool:
        list(pool.map(lambda t: _get_mdev_types(*t), targets))


class MappingVramInfo(NamedTuple):
    """VRAM / capacity accounting for a PCI resource mapping."""

    total_vram_mb: int
    used_vram_mb: int
    used_vram_known: bool       # False 表示部分 running profile 規格未知，used 為低估
    instance_capacity: int      # max assignable vGPU instances (0 = unknown / N/A)
    per_instance_vram_mb: int   # framebuffer per vGPU instance (0 = unknown / 混合)
    mdev_profile: str           # 顯示用 profile 名稱；混合 profile 時為空字串
    has_mdev: bool              # True if this mapping operates in vGPU/mdev mode; unknown is not passthrough
    available_override: int | None  # 混合 profile 時以剩餘 VRAM 推得的可用數
    profiles: list[GPUProfileOption]  # 可選 profile 清單（creatable 標記即時性）
    # None 與成功空 dict 必須分開：None 代表探測失敗，unknown 一律 fail closed。
    # default 是為了舊呼叫端安全；新建立的結果都會明確指定。
    mdev_status: MdevStatus = "unknown"


def _unknown_vram_info(total_vram_mb: int = 0) -> MappingVramInfo:
    """探測不明時的保守結果：容量為 0，也不接受寫入。

    description 可能仍知道實體卡大小，保留給顯示，但不推論可指派容量。
    """
    return MappingVramInfo(
        total_vram_mb=total_vram_mb,
        used_vram_mb=0,
        used_vram_known=False,
        instance_capacity=0,
        per_instance_vram_mb=0,
        mdev_profile="",
        has_mdev=True,
        available_override=None,
        profiles=[],
        mdev_status="unknown",
    )


def _resolve_vram_for_mapping(
    maps: list[GPUDeviceMap],
    physical_gpu_count: int,
    description: str,
    mapping_id: str,
    used_by: list[GPUUsageInfo],
) -> MappingVramInfo:
    """Calculate VRAM totals and vGPU instance capacity for a mapping.

    For passthrough: total = physical_count × per_card_vram, used = used_count × per_card_vram
    For vGPU/mdev:   capacity 以 framebuffer 為準——
                     total = 參考 profile 的 framebuffer × max-instances × physical_count,
                     used  = sum of each VM's mdev profile VRAM。
                     參考 profile 優先取「已掛載 VM 正在用的 profile」（NVIDIA 同一張
                     實體卡上 profile 必須一致），沒有已掛載 VM 時取 framebuffer 最大者。
    Also sets allocated_vram_mb on each used_by entry.

    mdev 模式判定：PVE 的 map entry 通常**不帶** mdev 旗標，必須實際查詢
    mdev endpoint，或看 map／已掛載 VM 是否帶 mdev type。probe 失敗回 unknown，
    成功空清單且沒有其他訊號才視為 passthrough。
    """
    _, _, per_card_vram_mb = _extract_gpu_info(description, mapping_id)

    # Query mdev types from the first available device on the first node.
    # None（探測失敗）與 {}（查詢成功但沒有可建立 profile）不能混為一談。
    probed: dict[str, MdevProfile] | None = None
    if maps:
        first_map = maps[0]
        probed = _get_mdev_types(first_map.node, first_map.path)
    if probed is None or not maps:
        return _unknown_vram_info(per_card_vram_mb * physical_gpu_count)
    profiles = probed

    mdev_signal = (
        bool(profiles)
        or any(m.is_mdev for m in maps)
        or any(u.mdev_type for u in used_by)
    )
    # 成功空 dict 且沒有其他 mdev 訊號時，代表非 vGPU 裝置，才是 passthrough。
    # 有 map／VM 訊號時則是 mdev，即使目前沒有可建立的 profile。
    has_mdev = mdev_signal

    if has_mdev:
        # 累積目錄補足規格：creatable 清單可能已隱藏被佔滿的大 profile
        catalog = {**_mdev_profile_catalog, **profiles}

        # 逐 VM 標記配置量；used VRAM 只累計 running（關機設定不佔 framebuffer）
        used_vram_mb = 0
        used_vram_known = True
        for u in used_by:
            profile = catalog.get(u.mdev_type) if u.mdev_type else None
            if profile and profile.vram_mb > 0:
                u.allocated_vram_mb = profile.vram_mb
            if u.status == "running":
                if not u.mdev_type or u.allocated_vram_mb <= 0:
                    used_vram_known = False
                used_vram_mb += u.allocated_vram_mb

        # 顯示用 profile：所有已掛載 VM 同一種 → 用它；沒掛載且目錄唯一 → 用它；
        # 混合 profile → 不顯示單一規格
        used_types = {u.mdev_type for u in used_by if u.mdev_type}
        display: MdevProfile | None = None
        if len(used_types) == 1:
            display = catalog.get(next(iter(used_types)))
            if display is not None and display.vram_mb <= 0:
                display = None
        elif not used_types and len(catalog) == 1:
            display = next(iter(catalog.values()))

        # 總可切 VRAM：目錄中最大的 framebuffer × max-instances（≈ 卡的可用量，
        # 例如 H200 141GB 標稱 → 140GB 可切）
        sized = [p for p in catalog.values() if p.vram_mb > 0 and p.max_instances > 0]
        if sized:
            total_vram_mb = (
                max(p.vram_mb * p.max_instances for p in sized) * physical_gpu_count
            )
        elif display and display.vram_mb > 0:
            total_vram_mb = display.vram_mb * physical_gpu_count
        elif per_card_vram_mb:
            total_vram_mb = per_card_vram_mb * physical_gpu_count
        else:
            total_vram_mb = 0

        # 實例數上限：同 profile 情境用該 profile 的 max-instances；
        # 未掛載時用目錄中最寬鬆者（最小 profile）當樂觀上限
        capacity_profile = display if display and display.max_instances > 0 else None
        if capacity_profile is None and sized:
            capacity_profile = max(sized, key=lambda p: p.max_instances)

        if probed is not None and not probed:
            # 查詢成功但驅動回報無任何可建立的 profile：
            # 記憶體已滿（NVIDIA 只列出「還放得下」的 profile），不可再指派
            instance_capacity = len(used_by)
        elif capacity_profile is not None:
            instance_capacity = capacity_profile.max_instances * physical_gpu_count
        else:
            instance_capacity = 0

        # 混合 profile：實例上限無單一答案，改以剩餘 VRAM ÷ 最小可建 profile 估可用數
        available_override: int | None = None
        if len(used_types) > 1 and used_vram_known and total_vram_mb > 0:
            creatable_sizes = [p.vram_mb for p in profiles.values() if p.vram_mb > 0]
            if creatable_sizes:
                smallest = min(creatable_sizes)
                remaining = max(0, total_vram_mb - used_vram_mb)
                free_vf = max(0, len(maps) - len(used_by))
                available_override = min(free_vf, remaining // smallest)

        # 可選 profile 清單：目錄全集，creatable 以本次探測結果即時標記
        profile_options = sorted(
            (
                GPUProfileOption(
                    mdev_type=t,
                    name=p.name,
                    vram_mb=p.vram_mb,
                    max_instances=p.max_instances,
                    creatable=t in profiles,
                )
                for t, p in catalog.items()
            ),
            key=lambda o: (o.vram_mb, o.mdev_type),
        )

        return MappingVramInfo(
            total_vram_mb=total_vram_mb,
            used_vram_mb=used_vram_mb,
            used_vram_known=used_vram_known,
            instance_capacity=instance_capacity,
            per_instance_vram_mb=display.vram_mb if display else 0,
            mdev_profile=display.name if display else "",
            has_mdev=True,
            available_override=available_override,
            profiles=profile_options,
            mdev_status="mdev",
        )

    # Passthrough: each used device consumes the full card VRAM
    total_vram_mb = per_card_vram_mb * physical_gpu_count
    used_vram_mb = per_card_vram_mb * len(used_by)
    for u in used_by:
        u.allocated_vram_mb = per_card_vram_mb
    return MappingVramInfo(
        total_vram_mb=total_vram_mb,
        used_vram_mb=used_vram_mb,
        used_vram_known=True,
        instance_capacity=0,
        per_instance_vram_mb=0,
        mdev_profile="",
        has_mdev=False,
        available_override=None,
        profiles=[],
        mdev_status="passthrough",
    )


def _mapping_connection_records() -> list[Any]:
    """Read connection state without the legacy empty-list fallback."""
    with Session(engine) as session:
        return connection_repo.get_all_connections(session)


def _mapping_node_records() -> list[Any]:
    with Session(engine) as session:
        return node_repo.get_all_nodes(session)


_DISABLED_MAPPING_SCOPE = object()


def _default_mapping_connection_id(records: list[Any]) -> int | None:
    if not records:
        return None
    default = next((record for record in records if record.is_default), None)
    if default is not None:
        if not default.enabled:
            raise ProxmoxError("The default Proxmox connection is disabled")
        if default.id is None:
            raise ProxmoxError("The default Proxmox connection has no ID")
        return default.id
    enabled = [record for record in records if record.enabled]
    if not enabled:
        raise ProxmoxError("No enabled Proxmox connections to inspect")
    if enabled[0].id is None:
        raise ProxmoxError("An enabled Proxmox connection has no ID")
    return enabled[0].id


def _mapping_node_connection_id(
    node: Any, records: list[Any], *, strict: bool
) -> int | None | object:
    connection_id = node.connection_id
    if connection_id is None:
        if not records:
            return None
        try:
            return _default_mapping_connection_id(records)
        except ProxmoxError:
            if strict:
                raise
            return _DISABLED_MAPPING_SCOPE
    connection = next(
        (record for record in records if record.id == connection_id), None
    )
    if connection is None or not connection.enabled:
        if strict:
            raise ProxmoxError(
                f"Proxmox connection {connection_id} is disabled or missing"
            )
        return _DISABLED_MAPPING_SCOPE
    return connection_id


def _mapping_scope_nodes(
    records: list[Any], nodes: list[Any], scope_id: int | None
) -> set[str]:
    result: set[str] = set()
    for node in nodes:
        # Disabled nodes still have existing VMs and GPU usage.  They are not
        # valid creation targets (validated separately), but must not disappear
        # from a read-side usage scope.
        owner = _mapping_node_connection_id(node, records, strict=False)
        if owner == scope_id:
            result.add(node.name)
    return result


def _all_mapping_clients() -> list[tuple[int | None, Any]]:
    """Return clients for every registered connection, or fail closed.

    Disabled connections are still owners of existing PCI mappings.  They must
    be probed too: skipping one could hide a duplicate and allow a write on an
    enabled scope.  An unreachable registered connection is an error, not an
    instruction to continue with a partial ownership list.
    """
    records = _mapping_connection_records()
    if records:
        if not any(record.enabled for record in records):
            raise ProxmoxError("No enabled Proxmox connections to inspect")
        keys: list[int] = []
        for record in records:
            if record.id is None:
                raise ProxmoxError("A registered Proxmox connection has no ID")
            keys.append(record.id)
    else:
        # Pre-connection-table legacy installation: the default client is the
        # only possible owner, and legacy nodes have connection_id NULL.
        keys = [None]
    clients: list[tuple[int | None, Any]] = []
    errors: list[str] = []
    for key in keys:
        try:
            clients.append((key, get_proxmox_api(key)))
        except Exception as exc:
            errors.append(f"connection {key}: {exc}")
    if errors:
        raise ProxmoxError(
            "Cannot inspect every Proxmox connection; " + "; ".join(errors)
        )
    return clients


def _is_mapping_not_found(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status) == 404
    except (TypeError, ValueError):
        # Error text is not evidence of absence: transport errors can contain
        # arbitrary PVE output, including "404" and "no such".
        return False


def _mapping_owners(mapping_id: str) -> list[tuple[int | None, Any, dict]]:
    """Find mapping owners without hiding an unavailable or duplicate cluster."""
    owners: list[tuple[int | None, Any, dict]] = []
    errors: list[str] = []
    for key, proxmox in _all_mapping_clients():
        try:
            mapping = get_pci_mapping(proxmox, mapping_id)
        except Exception as exc:
            if _is_mapping_not_found(exc):
                continue
            errors.append(f"connection {key}: {exc}")
            continue
        if not isinstance(mapping, dict) or mapping.get("id") != mapping_id:
            errors.append(f"connection {key}: invalid mapping response")
            continue
        owners.append((key, proxmox, mapping))
    if errors:
        raise ProxmoxError(
            f"Cannot determine every owner of GPU mapping '{mapping_id}'; "
            + "; ".join(errors)
        )
    if len(owners) > 1:
        raise ConflictError(
            f"GPU mapping '{mapping_id}' exists on {len(owners)} Proxmox connections"
        )
    return owners


def _resolve_mapping_scope(
    *, node: str | None, connection_id: int | None
) -> tuple[int | None, Any, set[str]]:
    if node is not None and connection_id is not None:
        raise BadRequestError("Specify only one of node or connection_id")
    if node is None and connection_id is None:
        raise BadRequestError("GPU mapping administration requires node or connection_id")

    records = _mapping_connection_records()
    node_records = _mapping_node_records()
    if connection_id is not None:
        connection = next(
            (record for record in records if record.id == connection_id), None
        )
        if connection is None or not connection.enabled:
            raise ProxmoxError(
                f"Proxmox connection {connection_id} is disabled or missing"
            )
        # Read/delete scopes may legitimately have no registered nodes yet.
        return (
            connection_id,
            get_proxmox_api(connection_id),
            _mapping_scope_nodes(records, node_records, connection_id),
        )

    assert node is not None
    node_record = next((record for record in node_records if record.name == node), None)
    if node_record is None or not node_record.enabled:
        raise BadRequestError(f"Unknown or disabled Proxmox node '{node}'")
    scope_id = _mapping_node_connection_id(node_record, records, strict=True)
    if scope_id is _DISABLED_MAPPING_SCOPE:  # defensive; strict mode never returns it
        raise ProxmoxError(f"Proxmox node '{node}' has no enabled connection")
    scope_nodes = _mapping_scope_nodes(records, node_records, scope_id)
    client = (
        get_proxmox_api_for_node(node)
        if scope_id is None
        else get_proxmox_api(scope_id)
    )
    return scope_id, client, scope_nodes


def _ensure_mapping_scope_enabled(scope_id: int | None) -> None:
    """Recheck a write scope after the ownership scan."""
    records = _mapping_connection_records()
    if scope_id is None:
        if records:
            raise ProxmoxError("Legacy mapping scope no longer has a default connection")
        return
    connection = next((record for record in records if record.id == scope_id), None)
    if connection is None or not connection.enabled:
        raise ProxmoxError(
            f"Proxmox connection {scope_id} is disabled or missing"
        )


def _validate_mapping_entries(
    map_entries: list[str],
    *,
    connection_id: int | None,
    nodes: set[str],
    records: list[Any] | None = None,
    node_records: list[Any] | None = None,
) -> list[GPUDeviceMap]:
    if not map_entries:
        raise BadRequestError("GPU mapping requires at least one map entry")
    if records is None:
        records = _mapping_connection_records()
    if node_records is None:
        node_records = _mapping_node_records()
    by_name = {record.name: record for record in node_records}
    parsed = [_parse_map_entry(str(entry)) for entry in map_entries]
    for entry in parsed:
        record = by_name.get(entry.node)
        if (
            not entry.node
            or record is None
            or not record.enabled
            or entry.node not in nodes
        ):
            raise BadRequestError(
                f"GPU map entry node '{entry.node}' is outside the selected connection"
            )
        owner = _mapping_node_connection_id(record, records, strict=True)
        if owner != connection_id:
            raise BadRequestError(
                f"GPU map entry node '{entry.node}' belongs to another connection"
            )
    return parsed


def list_gpu_mappings() -> list[GPUMappingDetail]:
    """List all PCI hardware mappings across all Proxmox connections."""
    raw_mappings: list[dict] = []
    errors: list[str] = []
    owners: dict[str, int | None] = {}
    for key, proxmox in _all_mapping_clients():
        try:
            mappings = list_pci_mappings(proxmox)
        except Exception as exc:
            errors.append(f"connection {key}: {exc}")
            continue
        for mapping in mappings:
            mapping_id = str(mapping.get("id", ""))
            if mapping_id in owners:
                raise ConflictError(
                    f"GPU mapping '{mapping_id}' exists on multiple Proxmox connections"
                )
            owners[mapping_id] = key
            raw_mappings.append(mapping)
    if errors:
        raise ProxmoxError(
            "Failed to list GPU mappings from every Proxmox connection; "
            + "; ".join(errors)
        )

    # Get all VM configs to find GPU usage
    usage_map = _build_usage_map()
    managed_vmids = _get_managed_vmids()

    parsed = [(mapping, _parse_mapping_maps(mapping)) for mapping in raw_mappings]

    # 逐 mapping 探測 mdev 會串成一長串 HTTP，先併發預熱共用快取。
    _prefetch_mdev_types([maps for _mapping, maps in parsed])

    return [
        _build_mapping_detail(
            mapping_id=mapping.get("id", ""),
            description=mapping.get("description", ""),
            maps=maps,
            used_by=usage_map.get(mapping.get("id", ""), []),
            managed_vmids=managed_vmids,
        )
        for mapping, maps in parsed
    ]


def _build_mapping_detail(
    *,
    mapping_id: str,
    description: str,
    maps: list[GPUDeviceMap],
    used_by: list,
    managed_vmids: set[int],
) -> GPUMappingDetail:
    """把一個 PCI mapping 的原始資料算成 API 回傳的容量／VRAM 明細。"""
    physical_gpu_count, is_sriov = _count_physical_gpus(maps)
    device_count = len(maps)
    used_count = len(used_by)

    # Compute VRAM totals based on the FULL usage list (so counts stay correct
    # regardless of whether VMs are SkyLab-managed or external).
    vram_info = _resolve_vram_for_mapping(
        maps, physical_gpu_count, description, mapping_id, used_by,
    )
    if vram_info.available_override is not None:
        available_count = vram_info.available_override
        capacity_count = used_count + available_count
    else:
        capacity_count = _effective_capacity(device_count, vram_info)
        available_count = max(0, capacity_count - used_count)
    if vram_info.has_mdev and not vram_info.used_vram_known:
        available_count = 0

    return GPUMappingDetail(
        id=mapping_id,
        description=description,
        maps=maps,
        physical_gpu_count=physical_gpu_count,
        device_count=device_count,
        capacity_count=capacity_count,
        used_count=used_count,
        available_count=available_count,
        is_sriov=is_sriov,
        has_mdev=vram_info.has_mdev,
        mdev_status=vram_info.mdev_status,
        total_vram_mb=vram_info.total_vram_mb,
        used_vram_mb=vram_info.used_vram_mb,
        used_vram_known=vram_info.used_vram_known,
        per_instance_vram_mb=vram_info.per_instance_vram_mb,
        mdev_profile=vram_info.mdev_profile,
        profiles=vram_info.profiles,
        # Only expose SkyLab-managed VMs in the UI list.
        used_by=[u for u in used_by if u.vmid in managed_vmids],
    )


def _effective_capacity(device_count: int, vram_info: MappingVramInfo) -> int:
    """實際可指派上限：SR-IOV vGPU 受 framebuffer（max-instances）限制。

    VF 插槽數只是掛載點上限；vGPU 實例數同時受 profile 的 max-instances
    （= 卡上 framebuffer ÷ profile 大小）限制，取兩者較小值。
    unknown 或 used VRAM 不明時回 0，不可退回 VF 數。
    """
    if vram_info.mdev_status == "unknown":
        return 0
    if vram_info.has_mdev and not vram_info.used_vram_known:
        return 0
    if vram_info.has_mdev:
        # mdev 但沒有可計算的 profile 上限時，不可退回完整 VF 數。
        return min(device_count, vram_info.instance_capacity) if vram_info.instance_capacity > 0 else 0
    return device_count


def get_gpu_node_counts(
    mapping_id: str | None = None, *, mdev_profile: str | None = None
) -> dict[str, int]:
    """Return assignable GPU capacity by node, optionally for one mdev profile.

    Each node is probed independently. For mdev, VF slots, physical-card
    ``max_instances`` and aggregate VRAM are all upper bounds; an unknown probe
    returns zero instead of treating every VF as assignable.
    """
    if mapping_id and not is_valid_mapping_id(mapping_id):
        logger.warning("Rejected malformed GPU mapping id: %r", mapping_id)
        return {}
    cache_key = f"{mapping_id or ''}\\0{mdev_profile or ''}"
    now = time.monotonic()
    with _gpu_node_counts_cache_lock:
        cached = _gpu_node_counts_cache.get(cache_key)
        if cached and now - cached[0] <= _GPU_NODE_COUNTS_CACHE_TTL_SECONDS:
            return dict(cached[1])

    raw_mappings = []
    for _key, proxmox in iter_connection_clients():
        try:
            if mapping_id:
                raw_mappings.append(get_pci_mapping(proxmox, str(mapping_id)))
            else:
                raw_mappings.extend(list_pci_mappings(proxmox))
        except Exception as e:
            logger.debug(
                "GPU mapping node counts unavailable on connection %s: %s", _key, e
            )
    if not raw_mappings:
        logger.warning("Failed to load GPU mapping node counts: no data")
        return {}

    counts: dict[str, int] = {}
    for mapping in raw_mappings:
        node_maps: dict[str, list[GPUDeviceMap]] = {}
        node_buses: dict[str, set[str]] = {}
        for parsed in _parse_mapping_maps(mapping):
            node = str(parsed.node or "").strip()
            if not node:
                continue
            node_maps.setdefault(node, []).append(parsed)
            node_buses.setdefault(node, set()).add(_bus_key(parsed.path))

        for node, maps in node_maps.items():
            physical_count = len(node_buses[node])
            info = _resolve_vram_for_mapping(
                maps,
                physical_count,
                mapping.get("description", ""),
                str(mapping.get("id", mapping_id or "")),
                [],
            )
            if info.mdev_status == "unknown":
                capacity = 0
            elif info.mdev_status == "passthrough":
                capacity = 0 if mdev_profile is not None else len(maps)
            else:
                candidates = [
                    profile
                    for profile in info.profiles
                    if profile.vram_mb > 0
                    and profile.max_instances > 0
                    and (mdev_profile is None or profile.mdev_type == mdev_profile)
                    and (mdev_profile is not None or profile.creatable)
                ]
                capacities = [
                    min(
                        len(maps),
                        physical_count * profile.max_instances,
                        info.total_vram_mb // profile.vram_mb,
                    )
                    for profile in candidates
                    if info.total_vram_mb > 0
                ]
                capacity = max(capacities, default=0)
            counts[node] = counts.get(node, 0) + capacity

    with _gpu_node_counts_cache_lock:
        _gpu_node_counts_cache[cache_key] = (now, dict(counts))

    return counts


def get_gpu_used_slots_by_node(mapping_id: str | None = None) -> dict[str, int]:
    """已被 VM 佔用的 GPU mapping 插槽數（依節點）。

    PVE 沒有「這張卡還剩幾個位子」的 API，唯一可靠的來源是掃 VM config 的
    hostpci（``_build_usage_map`` 已做並快取數秒）。DB 端拿不到完整答案 ——
    克隆路徑掛的 GPU 不會留在任何申請單上 —— 所以一律以 PVE 現況為準。

    placement 用它把 ``allocatable_gpu_slots`` 扣成真正可分配的數量，
    否則 GPU 容量會一直顯示成全新的，直到建機當下才失敗。
    """
    used: dict[str, int] = {}
    try:
        usage = _build_usage_map()
    except Exception as exc:
        logger.warning("Failed to load GPU usage for placement: %s", exc)
        return used
    for mid, items in usage.items():
        if mapping_id and mid != mapping_id:
            continue
        for item in items:
            node = str(item.node or "").strip()
            if not node:
                continue
            used[node] = used.get(node, 0) + 1
    return used


def get_gpu_mapping(
    mapping_id: str,
    *,
    node: str | None = None,
    connection_id: int | None = None,
) -> GPUMappingDetail:
    """Get a mapping only within an explicit, fully checked connection scope."""
    if not is_valid_mapping_id(mapping_id):
        raise NotFoundError(f"GPU mapping '{mapping_id}' not found")
    scope_id, _scoped_client, _scope_nodes = _resolve_mapping_scope(
        node=node, connection_id=connection_id
    )
    owners = _mapping_owners(mapping_id)
    if not owners or owners[0][0] != scope_id:
        raise NotFoundError(
            f"GPU mapping '{mapping_id}' not found in the selected connection"
        )
    _owner_id, _owner_client, mapping = owners[0]
    maps = _parse_mapping_maps(mapping)
    if node is not None:
        maps = [item for item in maps if item.node == node]
    used_by = _build_usage_map().get(mapping_id, [])
    if node is not None:
        used_by = [item for item in used_by if item.node == node]
    # A connection-wide mapping has one owner after the complete ownership
    # scan.  Do not discard usage merely because node inventory is incomplete
    # or a node is disabled: counting it is conservative, while dropping it
    # would inflate available capacity.  Stale cross-connection references can
    # only make this view more conservative; a real duplicate is rejected above.
    return _build_mapping_detail(
        mapping_id=mapping_id,
        description=mapping.get("description", ""),
        maps=maps,
        used_by=used_by,
        managed_vmids=_get_managed_vmids(),
    )


def create_gpu_mapping(
    *,
    mapping_id: str,
    description: str = "",
    map_entries: list[str],
    node: str | None = None,
    connection_id: int | None = None,
) -> None:
    """Create a mapping after validating its complete connection scope."""
    if not is_valid_mapping_id(mapping_id):
        raise BadRequestError(f"Invalid GPU mapping id '{mapping_id}'")
    scope_id, proxmox, scope_nodes = _resolve_mapping_scope(
        node=node, connection_id=connection_id
    )
    _validate_mapping_entries(
        map_entries, connection_id=scope_id, nodes=scope_nodes
    )
    if _mapping_owners(mapping_id):
        raise ConflictError(f"GPU mapping '{mapping_id}' already exists")
    _ensure_mapping_scope_enabled(scope_id)
    try:
        create_pci_mapping(
            proxmox,
            mapping_id=mapping_id,
            description=description,
            map_entries=map_entries,
        )
    except Exception as e:
        logger.error("Failed to create PCI mapping '%s': %s", mapping_id, e)
        raise ProxmoxError(f"Failed to create GPU mapping: {e}")


def delete_gpu_mapping(
    mapping_id: str,
    *,
    node: str | None = None,
    connection_id: int | None = None,
) -> None:
    """Delete only the explicitly scoped owner after a complete ownership scan."""
    if not is_valid_mapping_id(mapping_id):
        raise NotFoundError(f"GPU mapping '{mapping_id}' not found")
    scope_id, _scoped_client, _scope_nodes = _resolve_mapping_scope(
        node=node, connection_id=connection_id
    )
    owners = _mapping_owners(mapping_id)
    if not owners or owners[0][0] != scope_id:
        raise NotFoundError(
            f"GPU mapping '{mapping_id}' not found in the selected connection"
        )
    _ensure_mapping_scope_enabled(scope_id)
    owner_key, proxmox, _mapping = owners[0]
    try:
        delete_pci_mapping(proxmox, mapping_id)
    except Exception as e:
        logger.error(
            "Failed to delete PCI mapping '%s' on connection %s: %s",
            mapping_id,
            owner_key,
            e,
        )
        raise ProxmoxError(f"Failed to delete GPU mapping: {e}")


def _cluster_nodes_for_node(node: str | None) -> set[str] | None:
    """回傳指定節點所屬連線（叢集）的節點集合；無法判定時回 None（不過濾）。

    clone 不可跨連線：範本在哪個連線，GPU 也必須掛在同連線的節點上。
    節點未登錄在 proxmox_nodes（例如舊版單連線環境未同步）時保守地
    不過濾，避免把所有 GPU 藏起來。
    """
    node = str(node or "").strip()
    if not node:
        return None
    cluster_nodes = get_nodes_for_connection(get_connection_id_for_node(node))
    # 節點不在自己連線的節點集合裡代表映射資料不可用/未登錄 → 不過濾
    if node not in cluster_nodes:
        return None
    return cluster_nodes


def list_gpu_options(node: str | None = None) -> list[GPUSummary]:
    """Return a simplified list of available GPUs for form selection.

    Cross-references mappings with current VM assignments to determine
    availability.  ``node`` 指定範本所在節點時，只回傳同一個 PVE
    連線（叢集）上的 GPU mapping。
    """
    mappings = list_gpu_mappings()
    allowed_nodes = _cluster_nodes_for_node(node)
    options: list[GPUSummary] = []

    for mapping in mappings:
        # Build node list from maps
        nodes = list({m.node for m in mapping.maps if m.node})
        if allowed_nodes is not None and nodes and not (set(nodes) & allowed_nodes):
            continue

        model, vram, _ = _extract_gpu_info(mapping.description, mapping.id)
        node_str = ", ".join(sorted(nodes))

        options.append(
            GPUSummary(
                mapping_id=mapping.id,
                description=mapping.description,
                model=model,
                vram=vram,
                node=node_str,
                physical_gpu_count=mapping.physical_gpu_count,
                device_count=mapping.device_count,
                capacity_count=mapping.capacity_count,
                used_count=mapping.used_count,
                available_count=mapping.available_count,
                is_sriov=mapping.is_sriov,
                has_mdev=mapping.has_mdev,
                mdev_status=mapping.mdev_status,
                total_vram_mb=mapping.total_vram_mb,
                used_vram_mb=mapping.used_vram_mb,
                used_vram_known=mapping.used_vram_known,
                per_instance_vram_mb=mapping.per_instance_vram_mb,
                mdev_profile=mapping.mdev_profile,
                profiles=mapping.profiles,
            )
        )

    return options


def _reservation_parts(key: tuple[Any, ...]) -> tuple[int | None, str, str, str | None]:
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


def _without_gpu_availability(option: GPUSummary) -> GPUSummary:
    return option.model_copy(
        update={
            "available_count": 0,
            "profiles": [
                profile.model_copy(update={"creatable": False})
                for profile in option.profiles
            ],
        }
    )


def _node_option_for_reservation(option: GPUSummary, node: str) -> GPUSummary | None:
    """Build one node's option from PVE data and the full usage scan."""
    try:
        detail = get_gpu_mapping(option.mapping_id, node=node)
    except Exception:
        return None
    usage = [
        item
        for item in _build_usage_map().get(option.mapping_id, [])
        if item.node == node
    ]
    status = mdev_status_of(detail)
    profiles = {profile.mdev_type: profile for profile in detail.profiles}
    used_vram = 0
    used_vram_known = True
    for item in usage:
        profile = profiles.get(item.mdev_type)
        if profile is not None and profile.vram_mb > 0:
            item.allocated_vram_mb = profile.vram_mb
        if status == "mdev" and not item.mdev_type:
            used_vram_known = False
        if status == "mdev" and item.status == "running":
            if item.allocated_vram_mb <= 0:
                used_vram_known = False
            used_vram += item.allocated_vram_mb
        elif status == "passthrough":
            per_card = (
                detail.total_vram_mb / detail.physical_gpu_count
                if detail.physical_gpu_count
                else 0
            )
            used_vram += int(per_card)
    device_count = len(detail.maps) or detail.device_count
    used_count = len(usage)
    capacity = detail.capacity_count
    available = max(0, capacity - used_count)
    if status == "unknown" or (status == "mdev" and not used_vram_known):
        available = 0
        used_vram_known = False
    return option.model_copy(
        update={
            "node": node,
            "physical_gpu_count": detail.physical_gpu_count,
            "device_count": device_count,
            "capacity_count": capacity,
            "used_count": used_count,
            "available_count": available,
            "has_mdev": status != "passthrough",
            "mdev_status": status,
            "total_vram_mb": detail.total_vram_mb,
            "used_vram_mb": used_vram,
            "used_vram_known": used_vram_known,
            "per_instance_vram_mb": detail.per_instance_vram_mb,
            "mdev_profile": detail.mdev_profile,
            "profiles": detail.profiles,
        }
    )


def _apply_profile_reservations_multi_node(
    option: GPUSummary,
    reservations: list[tuple[tuple[Any, ...], int]],
    connection_ids: dict[str, int | None] | None,
) -> GPUSummary:
    """Calculate each node independently, then expose the best usable node."""
    nodes = sorted({part.strip() for part in option.node.split(",") if part.strip()})
    adjusted: list[GPUSummary] = []
    for node in nodes:
        node_option = _node_option_for_reservation(option, node)
        if node_option is None:
            node_option = _without_gpu_availability(option.model_copy(update={"node": node}))
            node_option = node_option.model_copy(update={"used_vram_known": False})
        (changed,) = apply_profile_reservations(
            [node_option], reservations, connection_ids=connection_ids
        )
        adjusted.append(changed)

    best = adjusted[0] if adjusted else _without_gpu_availability(option)
    for candidate in adjusted[1:]:
        if candidate.available_count > best.available_count:
            best = candidate
    if hasattr(best, "node_free"):
        return best.model_copy(update={"node_free": best.available_count})
    return best


def apply_profile_reservations(
    options: list[GPUSummary],
    reservations: Iterable[tuple[tuple[Any, ...], int]],
    *,
    connection_ids: dict[str, int | None] | None = None,
) -> list[GPUSummary]:
    """Apply reservation counts with profile/VRAM-aware capacity accounting."""
    reservation_list = [(_reservation_parts(key), count) for key, count in reservations]
    adjusted: list[GPUSummary] = []
    for option in options:
        option_nodes = {
            part.strip() for part in option.node.split(",") if part.strip()
        }
        matching = [
            (key, count)
            for key, count in reservation_list
            if key[2] == option.mapping_id
            and (not key[1] or not option_nodes or key[1] in option_nodes)
            and (
                not key[1]
                or not option_nodes
                or connection_ids is None
                or key[0] is None
                or key[1] not in connection_ids
                or connection_ids[key[1]] is None
                or connection_ids[key[1]] == key[0]
            )
        ]
        status = mdev_status_of(option)
        if status == "unknown" or (
            (status == "mdev" or (status is None and option.has_mdev))
            and not option.profiles
        ):
            adjusted.append(_without_gpu_availability(option))
            continue
        if (
            status == "mdev"
            or (status is None and option.has_mdev)
        ) and not option.used_vram_known:
            adjusted.append(_without_gpu_availability(option))
            continue

        if not option.profiles:
            # Older producers could omit mdev_status and profiles. Keep their
            # original slot-based behavior; new mdev responses set the status.
            reserved = sum(count for _key, count in matching)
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
            continue

        if not matching:
            adjusted.append(option)
            continue
        if len(option_nodes) > 1 and option.profiles:
            adjusted.append(
                _apply_profile_reservations_multi_node(
                    option, reservation_list, connection_ids
                )
            )
            continue

        specs = {
            profile.mdev_type: profile
            for profile in option.profiles
            if profile.vram_mb > 0 and profile.max_instances > 0
        }
        profile_counts: Counter[str] = Counter()
        reserved_vram = 0
        valid = True
        for (_connection, _node, _mapping, reserved_profile), count in matching:
            if reserved_profile is not None:
                spec = specs.get(reserved_profile)
                if spec is None:
                    valid = False
                    break
            else:
                if not specs:
                    valid = False
                    break
                # Existing auto reservations did not store a profile; use the
                # largest known framebuffer rather than under-reserving VRAM.
                spec = max(specs.values(), key=lambda item: (item.vram_mb, item.mdev_type))
                reserved_profile = spec.mdev_type
            profile_counts[reserved_profile] += count
            reserved_vram += spec.vram_mb * count
        if not valid:
            adjusted.append(_without_gpu_availability(option))
            continue

        remaining_slots = option.available_count - sum(profile_counts.values())
        remaining_vram = (
            option.total_vram_mb - option.used_vram_mb
            if option.used_vram_known
            else 0
        ) - reserved_vram
        free_by_profile: dict[str, int] = {}
        new_profiles: list[GPUProfileOption] = []
        for profile in option.profiles:
            spec = specs.get(profile.mdev_type)
            if spec is None:
                free = 0
            else:
                # GPUSummary does not carry per-VM profile usage. Counting all
                # used instances against each profile is deliberately conservative
                # and never overstates the remaining profile capacity.
                profile_used = option.used_count + profile_counts[profile.mdev_type]
                free = min(
                    remaining_slots,
                    profile.max_instances * option.physical_gpu_count - profile_used,
                    remaining_vram // spec.vram_mb,
                )
            free = max(0, free)
            free_by_profile[profile.mdev_type] = free
            new_profiles.append(
                profile.model_copy(
                    update={"creatable": profile.creatable and free > 0}
                )
            )
        available = max(free_by_profile.values(), default=0)
        taken = max(0, option.available_count - available)
        capacity = option.capacity_count or option.device_count
        adjusted.append(
            option.model_copy(
                update={
                    "used_count": min(capacity, option.used_count + taken),
                    "used_vram_mb": option.used_vram_mb + reserved_vram,
                    "available_count": available,
                    "profiles": new_profiles,
                }
            )
        )
    return adjusted


def reservation_window_reservations(
    session: Session,
    *,
    start_at: datetime,
    end_at: datetime | None,
) -> list[tuple[tuple[Any, ...], int]]:
    """回傳時段內未建機申請的完整 reservation key 清單。"""
    if end_at is None:
        end_at = open_ended_window_end(start_at)
    if end_at <= start_at:
        return []
    overlapping = vm_request_repo.get_approved_vm_requests_overlapping_window(
        session=session,
        window_start=start_at,
        window_end=end_at,
    )
    reservations: list[tuple[tuple[Any, ...], int]] = []
    for item in overlapping:
        if not item.gpu_mapping_id or item.vmid is not None:
            continue
        target = getattr(item, "assigned_node", None) or getattr(
            item, "desired_node", None
        )
        connection_id = get_connection_id_for_node(target) if target else None
        reservations.append(
            (
                (
                    connection_id,
                    str(target or ""),
                    str(item.gpu_mapping_id),
                    getattr(item, "gpu_mdev_profile", None) or None,
                ),
                1,
            )
        )
    return reservations


def apply_reservation_window(
    session: Session,
    options: list[GPUSummary],
    *,
    start_at: datetime,
    end_at: datetime | None,
) -> list[GPUSummary]:
    """把時段內「已核准但尚未開機」的申請預留扣進 GPU 可用量。"""
    if end_at is not None and end_at <= start_at:
        return options
    reservations = reservation_window_reservations(
        session, start_at=start_at, end_at=end_at
    )
    connection_ids = (
        {
            name.strip(): get_connection_id_for_node(name.strip())
            for option in options
            for name in option.node.split(",")
            if name.strip()
        }
        if reservations
        else None
    )
    return apply_profile_reservations(
        options, reservations, connection_ids=connection_ids
    )


def _describe_failures(failures: list[tuple[dict[str, Any], Exception]]) -> str:
    return ", ".join(
        f"{resource['vmid']}@{resource['node']} ({error})"
        for resource, error in failures
    )


def _scan_usage_map() -> UsageScan:
    """Scan all VMs to find which ones are using PCI resource mappings.

    Returns mapping_id → list of GPUUsageInfo, the nodes whose GPU usage is
    unknown (some VM's config could not be read), and the connections that
    listed their VMs this time. Every listed VM's config is read, including
    VMs whose status is ``unknown``. Read failures are logged once per scan:
    one WARNING for VMs with status ``unknown`` (node probably offline) and
    one ERROR for the rest.
    """
    usage: dict[str, list[GPUUsageInfo]] = {}

    # (resource, 所屬連線 client)：VM 設定必須用資源所在連線查詢，
    # 不能沿用迴圈跑完後殘留的最後一個 client
    all_resources: list[tuple[dict[str, Any], Any]] = []
    listed: set[int | None] = set()
    for _key, proxmox in iter_connection_clients():
        try:
            all_resources.extend(
                (r, proxmox) for r in list_cluster_vm_resources(proxmox)
            )
        except Exception as e:
            logger.warning(
                "Failed to scan VM resources for GPU usage on connection %s: %s",
                _key, e,
            )
            continue
        listed.add(_key)
    listed_connections = frozenset(listed)

    targets: list[tuple[dict[str, Any], Any]] = []
    for resource, proxmox in all_resources:
        if resource.get("type") != "qemu":
            continue
        if not resource.get("vmid") or not resource.get("node"):
            continue
        targets.append((resource, proxmox))
    if not targets:
        return UsageScan(usage, frozenset(), listed_connections)

    def fetch(
        item: tuple[dict[str, Any], Any],
    ) -> tuple[dict[str, Any], dict | None, Exception | None]:
        resource, proxmox = item
        try:
            config = get_qemu_config_via(proxmox, resource["node"], resource["vmid"])
        except Exception as exc:
            return resource, None, exc
        return resource, config, None

    # 每台 VM 各一次 HTTP，序列跑會讓整頁隨叢集規模線性變慢，改為併發送出。
    workers = min(len(targets), _VM_CONFIG_FETCH_WORKERS)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = list(pool.map(fetch, targets))

    # 讀不到設定的 VM 不知道掛了什麼，節點交給呼叫端決定怎麼處理（顯卡調整把那些
    # 節點當成沒有空位，見 usage_scan）。狀態 unknown 的多半是節點離線，讀不到是
    # 預料中的，合併記一則 WARNING；其他狀態的讀不到合併記一則 ERROR。狀態
    # unknown 不一定是離線（節點的狀態回報卡住時設定照樣讀得到），所以照樣去讀。
    failures = [
        (resource, error) for resource, _config, error in fetched if error is not None
    ]
    unknown_status = [item for item in failures if item[0].get("status") == "unknown"]
    other_status = [item for item in failures if item[0].get("status") != "unknown"]
    if unknown_status:
        logger.warning(
            "Failed to read the config of %s VM(s) with unknown status (node "
            "probably offline) while scanning GPU usage; their GPUs are unknown: %s",
            len(unknown_status),
            _describe_failures(unknown_status),
        )
    if other_status:
        logger.error(
            "Failed to read the config of %s VM(s) while scanning GPU usage; "
            "their GPUs are unknown: %s",
            len(other_status),
            _describe_failures(other_status),
        )
    unreadable = frozenset(str(resource["node"]) for resource, _error in failures)

    for resource, config, _error in fetched:
        if not config:
            continue

        vmid = resource["vmid"]
        node = resource["node"]
        vm_name = resource.get("name", "")
        status = resource.get("status", "")

        # Check hostpci0..hostpci15 for mapping= references
        for i in range(16):
            key = f"hostpci{i}"
            val = config.get(key)
            if not val:
                continue

            val_str = str(val)
            # Format: mapping=<mapping_id>,... or raw PCI address
            mapping_match = re.search(r"mapping=([^,\s]+)", val_str)
            if mapping_match:
                mid = mapping_match.group(1)
                # Extract mdev type if present (e.g. mdev=nvidia-1028)
                mdev_match = re.search(r"mdev=([^,\s]+)", val_str)
                mdev_type = mdev_match.group(1) if mdev_match else ""
                usage.setdefault(mid, []).append(
                    GPUUsageInfo(
                        vmid=vmid,
                        vm_name=vm_name,
                        node=node,
                        status=status,
                        mdev_type=mdev_type,
                    )
                )

    return UsageScan(usage, unreadable, listed_connections)


def _cached_usage_scan() -> UsageScan:
    """TTL 快取版的 ``_scan_usage_map``；整次掃描失敗時例外往上拋。

    掃描成本正比於叢集 VM 數，而列表頁與 /gpu/options 會在短時間內重複要同
    一份資料（自動刷新、申請表單），因此快取數秒。回傳深拷貝，避免呼叫端
    在 ``_resolve_vram_for_mapping`` 內寫入 allocated_vram_mb 污染快取。
    """
    now = time.time()
    with _usage_map_cache_lock:
        cached = _usage_map_cache.entry
    if cached and now - cached[0] < _USAGE_MAP_CACHE_TTL_SECONDS:
        scan = cached[1]
    else:
        scan = _scan_usage_map()
        with _usage_map_cache_lock:
            _usage_map_cache.entry = (time.time(), scan)
    return scan._replace(
        usage={
            mid: [u.model_copy() for u in items] for mid, items in scan.usage.items()
        }
    )


def _build_usage_map() -> dict[str, list[GPUUsageInfo]]:
    """TTL 快取版的 VM → mapping 使用狀況掃描（只有用量，回傳深拷貝）。"""
    return _cached_usage_scan().usage


def _unlisted_nodes_around(node: str, listed: frozenset[int | None]) -> frozenset[str]:
    """對 ``node`` 上的機器來說，哪些節點因為「機器清單沒列出來」而用量不明。

    ``listed`` 是掃描當下真的列出過機器的連線。節點屬於哪條連線讀平台自己的
    節點紀錄（``get_connection_id_for_node``、``get_nodes_for_connection``），
    不問 PVE。

    - ``node`` 在紀錄裡、有歸屬的連線：那條連線有列出過就回空的，沒有（連不上
      被略過、列清單失敗、或連線已停用所以根本沒掃）就回它的每個節點。要有
      「列出過」的證據才算讀得到，不看它在不在事後另外查的連線清單裡。別的
      連線列不出機器不影響這台：顯卡的空位只算機器自己那條連線的節點。
    - 其餘的不知道在哪條連線上（``node`` 不在紀錄裡：剛加進叢集還沒同步；或
      紀錄沒有歸屬連線的舊節點）：每條連線都列出過就回空的，否則回 ``node``
      加上所有沒有歸屬連線的節點（``free_slots_by_node`` 這時的候選就是這
      一組），不可當成那裡沒人在用。
    """
    connection_id = get_connection_id_for_node(node)
    members = get_nodes_for_connection(connection_id)
    if connection_id is not None and node in members:
        return frozenset() if connection_id in listed else frozenset(members)
    if all(key in listed for key in list_connection_keys()):
        return frozenset()
    return frozenset(members | {node})


def usage_scan(node: str) -> UsageScan:
    """顯卡調整算空位用的嚴格版：用量，加上用量不明的節點。``node`` 是要調整的
    機器所在的節點。

    ``unreadable_nodes`` 含：有 VM 設定讀不到的節點（節點離線時上面的 VM 都讀
    不到），以及 ``node`` 所在的連線這次沒列出機器（連不上或列清單失敗）時那條
    連線的每個節點（別的連線列不出機器不算；``node`` 不知道在哪條連線上時的
    算法見 ``_unlisted_nodes_around``）。
    整次掃描失敗時例外往上拋，不像 ``get_gpu_used_slots_by_node`` 那樣當成沒人
    在用。呼叫端要把 ``unreadable_nodes`` 上的空位當成 0。

    用量和 ``_build_usage_map`` 同一份快取；哪些連線沒列出機器、``node`` 屬於
    哪條連線每次呼叫時另外查（連線清單與節點紀錄各有自己的短期快取）。
    """
    scan = _cached_usage_scan()
    unlisted = _unlisted_nodes_around(node, scan.listed_connections)
    if not unlisted:
        return scan
    return scan._replace(unreadable_nodes=scan.unreadable_nodes | unlisted)


def usage_unreadable_nodes(node: str) -> frozenset[str]:
    """嚴格版 ``usage_scan`` 的 ``unreadable_nodes``（同一份快取、同樣會拋錯）。"""
    return usage_scan(node).unreadable_nodes


def invalidate_caches() -> None:
    """清掉顯卡用量、各節點顯卡數與 mdev 探測的短期快取。

    掛上或拔掉顯卡、把機器搬到別的節點之後呼叫，下一次讀取就重新向 PVE 查。
    累積式的 profile 目錄 ``_mdev_profile_catalog`` 是驅動的靜態規格，不清。
    """
    with _usage_map_cache_lock:
        _usage_map_cache.entry = None
    with _gpu_node_counts_cache_lock:
        _gpu_node_counts_cache.clear()
    with _mdev_types_cache_lock:
        _mdev_types_cache.clear()


def gpu_rows_by_vmid() -> dict[int, list[tuple[str, str | None]]]:
    """每台 VM 目前掛的 ``(mapping_id, mdev_profile)`` 全行。

    與 ``mappings_by_vmid`` 不同，這裡保留 profile，供申請單快照與 PVE 現況
    做完整比對；找不到的 VM 或讀不到的設定會缺席，呼叫端必須保守處理。
    """
    by_vmid: dict[int, list[tuple[str, str | None]]] = {}
    for mapping_id, users in _build_usage_map().items():
        for info in users:
            by_vmid.setdefault(int(info.vmid), []).append(
                (mapping_id, info.mdev_type or None)
            )
    return {
        vmid: sorted(rows, key=lambda row: (row[0], row[1] or ""))
        for vmid, rows in by_vmid.items()
    }


def mappings_by_vmid() -> dict[int, list[str]]:
    """每台 VM 目前在 hostpci 掛了哪些 PCI mapping（來源同 ``_build_usage_map``）。

    同一台掛兩張同一個 mapping 時，那個 id 在它的清單裡出現兩次；每份清單依
    mapping id 排序。沒掛任何 mapping 的機器不會出現在結果裡。
    """
    by_vmid: dict[int, list[str]] = {}
    for mapping_id, users in _build_usage_map().items():
        for info in users:
            by_vmid.setdefault(int(info.vmid), []).append(mapping_id)
    return {vmid: sorted(ids) for vmid, ids in by_vmid.items()}
