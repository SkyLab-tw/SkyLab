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
from app.core.i18n import t
from app.domain.placement.window import open_ended_window_end
from app.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    ProxmoxError,
)
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_nodes_for_connection,
    get_proxmox_api,
    get_proxmox_api_for_node,
)
from app.infrastructure.proxmox.operations import (
    create_pci_mapping,
    delete_pci_mapping,
    get_qemu_config_via,
    iter_connection_clients,
    list_cluster_vm_resources,
    list_connection_keys,
    list_pci_mappings,
    list_pci_mdev_types,
)
from app.models import Resource
from app.models.trash import with_trashed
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

    讀不到的節點和用量放在同一筆，同一個時間過期。``generation`` 每清一次快取加
    一：掃描要好幾秒，中間被清過的結果可能是掛卡前讀的，不可再存進來。
    ``started_at`` 是產生 ``entry`` 那次掃描開始時的 ``time.monotonic()``：
    ``fresh`` 的呼叫者只能共用開始時間不早於自己進入函式的掃描，否則那次
    掃描可能在別台掛上顯卡之前就讀過 VM 設定。
    """

    entry: tuple[float, UsageScan] | None = None
    generation: int = 0
    started_at: float | None = None


_usage_map_cache = _UsageMapCache()
_usage_map_cache_lock = threading.Lock()
# 掃描本身不在快取鎖內（掃描要好幾秒）；single-flight 用這把鎖串行化
# 「過期時的掃描」，等在鎖外的人進來後重新檢查快取，共用同一份結果。
_usage_scan_lock = threading.Lock()

# mdev 探測同樣是每個 mapping 一次 HTTP；creatable 旗標會變動，只做短期快取。
_MDEV_TYPES_CACHE_TTL_SECONDS = 15
_mdev_types_cache: dict[tuple[str, str], tuple[float, dict[str, "MdevProfile"] | None]] = {}
_mdev_types_cache_lock = threading.Lock()
# 每個 (node, path) 一把鎖：快取過期時同一裝置只探測一次，其他請求
# 等待後共用結果；不同裝置仍可並行探測。
_mdev_types_fetch_locks: dict[tuple[str, str], threading.Lock] = {}
_MDEV_TYPES_MISS = object()

# 累積式 vGPU profile 目錄，依裝置分開記（裝置鍵 → type → 規格）。
# NVIDIA 驅動只回報「目前還建立得起來」的 profile：記憶體吃緊時大
# profile 會從清單消失，但已佔用 VM 的 used VRAM 仍需要它們的規格。
# 規格對同一驅動版本是靜態的，process 存活期間看過一次就永久記住；
# 依裝置分開是為了不把別種卡的規格混進這張卡的總 VRAM 與可選清單。
# 裝置鍵是 map entry 的 (vendor:device id, subsystem-id)；沒有 id 時
# 退回 (node, 正規化後的 path)。
_mdev_profile_catalog: dict[tuple[str, str | None], dict[str, "MdevProfile"]] = {}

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
            rows = session.exec(with_trashed(select(Resource.vmid))).all()
            return {int(v) for v in rows if v is not None}
    except Exception as e:
        logger.error("Failed to load managed VMIDs from DB: %s", e)
        return set()


def _parse_iommu_group(raw: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"Invalid iommu group '{raw}'") from None


def _parse_map_entry(entry: str) -> GPUDeviceMap:
    """Parse a PVE map entry string like 'node=pve1,path=0000:01:00.0,...'."""
    parts: dict[str, str] = {}
    for segment in entry.split(","):
        if "=" in segment:
            key, _, val = segment.partition("=")
            parts[key.strip()] = val.strip()
    # mdev=1 or mdev=true indicates mediated device (SR-IOV / vGPU)
    is_mdev = parts.get("mdev", "0") in ("1", "true")
    # PVE 的 map 字串用 iommugroup；建立路徑歷史上也接受 iommu_group，兩者都要
    # 驗證成整數，否則建立路徑的呼叫端會把 ValueError 轉成 BadRequestError。
    raw_iommu = (
        parts["iommugroup"]
        if "iommugroup" in parts
        else parts.get("iommu_group")
    )
    return GPUDeviceMap(
        node=parts.get("node", ""),
        path=parts.get("path", ""),
        id=parts.get("id", ""),
        subsystem_id=parts.get("subsystem-id"),
        iommu_group=_parse_iommu_group(raw_iommu) if raw_iommu is not None else None,
        description=parts.get("description"),
        is_mdev=is_mdev,
    )


def _parse_mapping_maps(mapping: Any) -> list[GPUDeviceMap]:
    """把 PVE mapping 的 ``map`` 欄位（字串或字串清單）解析成裝置清單。"""
    raw_maps = mapping.get("map", []) if isinstance(mapping, dict) else []
    if isinstance(raw_maps, str):
        raw_maps = [raw_maps]
    return [_parse_map_entry(m) for m in raw_maps if isinstance(m, str)]


def _mapping_is_mdev(mapping: Any) -> bool:
    """PVE mapping 頂層的 ``mdev`` 旗標（布林屬性，不在 map 的每一筆裡）。"""
    if not isinstance(mapping, dict):
        return False
    value = mapping.get("mdev")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return False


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
    # 同一 PCI 位址在不同節點是不同的實體卡，鍵必須帶節點。
    buses: set[tuple[str, str]] = set()
    for m in maps:
        path = m.path.strip()
        if not path:
            continue
        # Extract domain:bus portion (e.g. "0000:15" from "0000:15:01.3")
        buses.add((m.node, _bus_key(path)))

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
    Legacy GRID drivers put the profile name in the description instead, and
    older drivers spell the instance limit ``max_instance`` (singular).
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

    max_instances = 0
    for key in ("max-instances", "max_instance"):
        if key not in props:
            continue
        try:
            max_instances = int(props[key])
        except ValueError:
            continue
        break

    return MdevProfile(name=name, vram_mb=vram_mb, max_instances=max_instances)


def _normalize_mdev_probe_path(path: str) -> str | None:
    """把 map 的 path 正規化成 mdev 端點接受的位址。

    PVE 的 ``/nodes/{node}/hardware/pci/{pci-id-or-mapping}/mdev`` 只接受帶
    function 的完整位址或 mapping 名稱；map 省略 function（整張裝置直通，
    例如 ``0000:01:00``）時補上 ``.0``。分號列出的多路徑裝置 PVE 不支援
    mdev，回傳 None 表示不要探測、直接視為沒有 mdev（空 dict）。
    """
    stripped = path.strip()
    if not stripped or ";" in stripped:
        return None
    parts = stripped.split(":")
    if len(parts) < 3 or "." in parts[-1]:
        return stripped
    return f"{stripped}.0"


def _mdev_catalog_keys(item: GPUDeviceMap) -> tuple[tuple[str, str | None], ...]:
    """這個 map entry 要查／寫目錄的裝置鍵：裝置 id 鍵與位址鍵。

    有裝置 id 時裝置鍵是 (id, subsystem-id)；位址鍵 (node, 正規化後的
    path) 是 ``_fetch_mdev_types`` 只知道節點與位址時寫入的鍵。兩個鍵
    都查，寫入探測結果時裝置 id 鍵優先（見 ``_remember_mdev_probe``）。
    """
    keys: list[tuple[str, str | None]] = []
    if item.id:
        keys.append((item.id, item.subsystem_id))
    normalized = _normalize_mdev_probe_path(item.path) if item.path.strip() else None
    if normalized is not None:
        keys.append((item.node, normalized))
    return tuple(dict.fromkeys(keys))


def _remember_mdev_probe(item: GPUDeviceMap, probe: dict[str, MdevProfile]) -> None:
    """把一次成功的 mdev 探測寫進該裝置的目錄（只有裝置 id 鍵）。

    位址鍵只由 ``_fetch_mdev_types`` 寫；這裡只寫裝置 id 鍵，避免
    沒有裝置 id 的 mapping 在不同測試／呼叫之間藉由位址鍵互相污染。
    """
    if not item.id or not probe:
        return
    _mdev_profile_catalog.setdefault((item.id, item.subsystem_id), {}).update(probe)


def _fetch_mdev_types(node: str, pci_path: str) -> dict[str, MdevProfile] | None:
    """Query available mdev types for a PCI device from PVE (uncached)."""
    normalized = _normalize_mdev_probe_path(pci_path)
    if normalized is None:
        return {}
    try:
        mdev_list = list_pci_mdev_types(node, normalized)
    except Exception as e:
        logger.error("Cannot get mdev types for %s on %s: %s", normalized, node, e)
        return None

    result: dict[str, MdevProfile] = {}
    for mdev in mdev_list:
        mdev_type = mdev.get("type", "")
        if mdev_type:
            result[mdev_type] = _parse_mdev_entry(mdev)
    if result:
        # 這裡只知道節點與位址，寫位址鍵；知道裝置 id 時由
        # _resolve_vram_for_mapping 另外寫裝置 id 鍵。
        _mdev_profile_catalog.setdefault((node, normalized), {}).update(result)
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
    normalized = _normalize_mdev_probe_path(pci_path)
    if normalized is None:
        return {}
    key = (node, normalized)

    def cached_result() -> dict[str, MdevProfile] | None | object:
        with _mdev_types_cache_lock:
            cached = _mdev_types_cache.get(key)
        if cached and time.time() - cached[0] < _MDEV_TYPES_CACHE_TTL_SECONDS:
            return dict(cached[1]) if cached[1] is not None else None
        return _MDEV_TYPES_MISS

    hit = cached_result()
    if hit is not _MDEV_TYPES_MISS:
        return hit  # type: ignore[return-value]

    with _mdev_types_cache_lock:
        fetch_lock = _mdev_types_fetch_locks.setdefault(key, threading.Lock())
    with fetch_lock:
        # 等在鎖外的人進來後重新檢查：先到的那個已經探測完並寫回快取時
        # 共用同一份結果，不可各自再探測一次。
        hit = cached_result()
        if hit is not _MDEV_TYPES_MISS:
            return hit  # type: ignore[return-value]
        result = _fetch_mdev_types(node, normalized)
        with _mdev_types_cache_lock:
            _mdev_types_cache[key] = (time.time(), result)
    return dict(result) if result is not None else None


def _prefetch_mdev_types(maps_per_mapping: list[list[GPUDeviceMap]]) -> None:
    """並行預熱 mdev 探測快取，讓後續逐 mapping 的解析不再各自等待 HTTP。"""
    targets: set[tuple[str, str]] = set()
    for maps in maps_per_mapping:
        seen: set[tuple[str, str]] = set()
        for item in maps:
            if not item.node or not item.path.strip():
                continue
            physical_key = (item.node, _bus_key(item.path.strip()))
            if physical_key in seen:
                continue
            seen.add(physical_key)
            targets.add((item.node, item.path))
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
    *,
    mapping_is_mdev: bool = False,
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
    mdev endpoint，或看 mapping 頂層的 ``mdev`` 旗標、map／已掛載 VM 是否
    帶 mdev type。probe 失敗回 unknown，成功空清單且沒有其他訊號才視為
    passthrough。
    """
    _, _, per_card_vram_mb = _extract_gpu_info(description, mapping_id)

    # 每張實體卡（node, bus）至少探測一個裝置再合併：只看第一張時，第一個
    # 節點離線或第一張卡已滿，會把其他卡的狀態誤判成 unknown／滿載。
    # None（探測失敗）與 {}（查詢成功但沒有可建立 profile）不能混為一談。
    if not maps:
        return _unknown_vram_info(per_card_vram_mb * physical_gpu_count)
    representatives: dict[tuple[str, str], GPUDeviceMap] = {}
    for item in maps:
        if not item.node or not item.path.strip():
            continue
        representatives.setdefault((item.node, _bus_key(item.path.strip())), item)
    if not representatives:
        return _unknown_vram_info(per_card_vram_mb * physical_gpu_count)
    probes = {
        key: _get_mdev_types(rep.node, rep.path)
        for key, rep in representatives.items()
    }
    successful = {key: probe for key, probe in probes.items() if probe is not None}
    if not successful:
        return _unknown_vram_info(per_card_vram_mb * physical_gpu_count)
    for key, probe in successful.items():
        _remember_mdev_probe(representatives[key], probe)
    failed_keys = [key for key, probe in probes.items() if probe is None]
    # 有卡探測失敗時只算探測成功的卡；失敗的卡算 0，不可假設它也放得下。
    effective_physical = (
        physical_gpu_count if not failed_keys else len(successful)
    )
    # 某節點所有實體卡都探測失敗時，那節點上的機器不計入成功卡的帳：
    # total／used VRAM、已用插槽與規格實例數都要用同一批卡。同一節點
    # 只有部分卡失敗時分不出機器掛在哪張卡，維持保守地全算。
    _probe_ok_by_node: dict[str, list[bool]] = {}
    for (probe_node, _bus), probe in probes.items():
        _probe_ok_by_node.setdefault(probe_node, []).append(probe is not None)
    fully_failed_nodes = {
        probe_node
        for probe_node, oks in _probe_ok_by_node.items()
        if not any(oks)
    }
    counted_used_by = [
        u for u in used_by if (u.node or "") not in fully_failed_nodes
    ]
    profiles: dict[str, MdevProfile] = {}
    for probe in successful.values():
        profiles.update(probe)

    mdev_signal = (
        bool(profiles)
        or mapping_is_mdev
        or any(m.is_mdev for m in maps)
        or any(u.mdev_type for u in used_by)
    )
    if not profiles and failed_keys and mdev_signal:
        # 有 map／VM 的 mdev 訊號但沒有任何 profile 可用時，失敗的卡使容量不可知。
        return _unknown_vram_info(per_card_vram_mb * effective_physical)
    # 成功空 dict 且沒有其他 mdev 訊號時，代表非 vGPU 裝置，才是 passthrough。
    # 有 map／VM 訊號時則是 mdev，即使目前沒有可建立的 profile。
    has_mdev = mdev_signal

    if has_mdev:
        # 只併入這個 mapping 各張卡自己裝置的目錄：creatable 清單可能已
        # 隱藏被佔滿的大 profile，但別種卡的規格不可混進總 VRAM、容量
        # 上限與可選清單。已掛載 VM 正在用的規格若先前探測過，也在這些
        # 裝置目錄裡。本次探測結果優先（覆寫目錄裡的舊值）。
        catalog: dict[str, MdevProfile] = {}
        for item in maps:
            for key in _mdev_catalog_keys(item):
                catalog.update(_mdev_profile_catalog.get(key, {}))
        catalog.update(profiles)

        # 逐 VM 標記配置量；used VRAM 只累計 running（關機設定不佔 framebuffer）
        used_vram_mb = 0
        used_vram_known = True
        for u in counted_used_by:
            profile = catalog.get(u.mdev_type) if u.mdev_type else None
            if profile and profile.vram_mb > 0:
                u.allocated_vram_mb = profile.vram_mb
            if u.status == "running":
                if not u.mdev_type or u.allocated_vram_mb <= 0:
                    used_vram_known = False
                used_vram_mb += u.allocated_vram_mb

        # 顯示用 profile：所有已掛載 VM 同一種 → 用它；沒掛載且目錄唯一 → 用它；
        # 混合 profile → 不顯示單一規格
        used_types = {u.mdev_type for u in counted_used_by if u.mdev_type}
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
                max(p.vram_mb * p.max_instances for p in sized) * effective_physical
            )
        elif display and display.vram_mb > 0:
            total_vram_mb = display.vram_mb * effective_physical
        elif per_card_vram_mb:
            total_vram_mb = per_card_vram_mb * effective_physical
        else:
            total_vram_mb = 0

        # 實例數上限：同 profile 情境用該 profile 的 max-instances；
        # 未掛載時用目錄中最寬鬆者（最小 profile）當樂觀上限
        capacity_profile = display if display and display.max_instances > 0 else None
        if capacity_profile is None and sized:
            capacity_profile = max(sized, key=lambda p: p.max_instances)

        if not profiles:
            # 全部探測成功但驅動回報無任何可建立的 profile：
            # 記憶體已滿（NVIDIA 只列出「還放得下」的 profile），不可再指派
            instance_capacity = len(counted_used_by)
        elif capacity_profile is not None:
            instance_capacity = capacity_profile.max_instances * effective_physical
        else:
            instance_capacity = 0

        # 有已掛載 VM 時不論規格是一種還是多種，都逐規格算可用數取最大值：
        # 單一規格時若直接用該規格的 max-instances 減全部 used_by（含關機的
        # VM），會把已關機的大規格 VM 當成佔滿整張卡，連其他可建規格也
        # 顯示已滿。逐規格算法與 gpu_assignment_service._profile_free_slots
        # 一致：只把 running 的 VM 算進 used VRAM（關機不佔 framebuffer），
        # 但掛載點與該規格的 instance 上限仍算全部已掛載 VM。
        available_override: int | None = None
        # 有探測失敗的卡時即使成功卡上沒人用，也要算 override：否則
        # _build_mapping_detail 會用全部 device_count 與全部 used_by
        # 扣成功卡的容量，把成功卡的空位算沒了。
        if (counted_used_by or failed_keys) and used_vram_known and total_vram_mb > 0:
            sized_profiles = [
                p for p in profiles.values() if p.vram_mb > 0 and p.max_instances > 0
            ]
            if sized_profiles:
                if failed_keys:
                    successful_map_count = sum(
                        1
                        for item in maps
                        if (item.node, _bus_key(item.path.strip())) in successful
                    )
                else:
                    successful_map_count = len(maps)
                # 只有同一實體卡有多個 PCI 位址（SR-IOV）時，位址數才是
                # 掛載點上限；單一位址的 mdev 卡能同時建多個實例，不可用
                # 位址數扣已掛載數，否則第一台掛上後就顯示已滿。
                is_sriov = successful_map_count > len(successful)
                remaining = max(0, total_vram_mb - used_vram_mb)
                used_by_type: dict[str, int] = {}
                for u in counted_used_by:
                    if u.mdev_type:
                        used_by_type[u.mdev_type] = used_by_type.get(u.mdev_type, 0) + 1
                available_override = max(
                    0,
                    max(
                        min(
                            *(
                                (max(0, successful_map_count - len(counted_used_by)),)
                                if is_sriov
                                else ()
                            ),
                            p.max_instances * effective_physical
                            - used_by_type.get(type_name, 0),
                            remaining // p.vram_mb,
                        )
                        for type_name, p in profiles.items()
                        if p.vram_mb > 0 and p.max_instances > 0
                    ),
                )

        # 可選 profile 清單：本卡相關的規格，creatable 以本次探測結果即時標記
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
    total_vram_mb = per_card_vram_mb * effective_physical
    used_vram_mb = per_card_vram_mb * len(counted_used_by)
    for u in counted_used_by:
        u.allocated_vram_mb = per_card_vram_mb
    passthrough_override: int | None = None
    if failed_keys:
        # 探測失敗的卡算 0：用 available_override 讓 _build_mapping_detail 只
        # 算探測成功卡的位子，否則 device_count 會把失敗的卡也算進去。
        # 整節點探測失敗的機器不扣成功卡的位子（見 counted_used_by）。
        successful_map_count = sum(
            1
            for item in maps
            if (item.node, _bus_key(item.path.strip())) in successful
        )
        passthrough_override = max(0, successful_map_count - len(counted_used_by))
    return MappingVramInfo(
        total_vram_mb=total_vram_mb,
        used_vram_mb=used_vram_mb,
        used_vram_known=True,
        instance_capacity=0,
        per_instance_vram_mb=0,
        mdev_profile="",
        has_mdev=False,
        available_override=passthrough_override,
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


def _foreign_mapping_nodes(
    records: list[Any], nodes: list[Any], scope_id: int | None
) -> set[str]:
    """Nodes known to belong to another connection than ``scope_id``.

    A mapping id is unique only within one cluster, so a VM on these nodes uses
    its own cluster's mapping of that name.  Nodes without a known owner (not
    registered, or on a disabled connection) are left out: their usage keeps
    counting, which can only make a mapping look fuller than it is.
    """
    return {
        node.name
        for node in nodes
        if _mapping_node_connection_id(node, records, strict=False)
        not in (scope_id, _DISABLED_MAPPING_SCOPE)
    }


def _mapping_read_scopes(
    records: list[Any], node_records: list[Any], node: str | None
) -> list[int | None]:
    """Connections a read has to ask: the one ``node`` is on, or every enabled one.

    Usage comes from enabled connections only, so mappings are read from the
    same set.  A ``node`` without a node record could be anywhere.
    """
    if node is not None:
        record = next((item for item in node_records if item.name == node), None)
        if record is not None:
            return [_mapping_node_connection_id(record, records, strict=True)]
    if not records:
        return [None]
    scopes = [record.id for record in records if record.enabled]
    if not scopes:
        raise ProxmoxError("No enabled Proxmox connections to inspect")
    return scopes


def _read_pci_mappings(proxmox: Any) -> list[dict]:
    """Every PCI mapping of one connection, each entry with its ``id``.

    Only ``GET /cluster/mapping/pci`` can tell which mappings a cluster has.
    ``GET /cluster/mapping/pci/{id}`` returns the entry without an ``id``, and a
    missing mapping is a plain HTTP 500, the same as any other failure.
    """
    mappings = list_pci_mappings(proxmox)
    if not isinstance(mappings, list) or not all(
        isinstance(mapping, dict) and mapping.get("id") for mapping in mappings
    ):
        raise ProxmoxError("Invalid PCI mapping list response")
    return mappings


def _all_mapping_clients() -> list[tuple[int | None, Any]]:
    """Return clients for every registered connection, or fail closed.

    For creating and deleting mappings only; reads go through
    ``_mapping_read_scopes`` and must not depend on unrelated connections.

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


def _mapping_owners(mapping_id: str) -> list[tuple[int | None, Any, dict]]:
    """Find mapping owners without hiding an unavailable or duplicate cluster.

    Required before creating or deleting a mapping.  Absence is proven by a
    connection's complete list; a list that cannot be read is an error, never
    "not found".
    """
    owners: list[tuple[int | None, Any, dict]] = []
    errors: list[str] = []
    for key, proxmox in _all_mapping_clients():
        try:
            mappings = _read_pci_mappings(proxmox)
        except Exception as exc:
            errors.append(f"connection {key}: {exc}")
            continue
        owners.extend(
            (key, proxmox, mapping)
            for mapping in mappings
            if mapping["id"] == mapping_id
        )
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
    try:
        parsed = [_parse_map_entry(str(entry)) for entry in map_entries]
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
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


def list_gpu_mappings(*, node: str | None = None) -> list[GPUMappingDetail]:
    """列出 PCI mapping 與使用狀況：每一條啟用中的 PVE 連線，或只有 ``node`` 所在
    的那一條。

    這是讀取路徑，一條連線讀不到不影響其他連線：記 ERROR、清單裡少掉它的 mapping。
    要問的連線全部讀不到時才拋 ``ProxmoxError``。需要完整歸屬檢查的只有建立與刪除
    （``_mapping_owners``）。

    mapping id 只在單一叢集內唯一。兩條連線有同名的就各列一筆，用量各算各的
    （從 ``maps`` 的節點看得出是哪一條）。
    """
    records = _mapping_connection_records()
    node_records = _mapping_node_records()
    raw_mappings: list[tuple[int | None, dict]] = []
    errors: list[str] = []
    scopes = _mapping_read_scopes(records, node_records, node)
    for scope_id in scopes:
        try:
            mappings = _read_pci_mappings(get_proxmox_api(scope_id))
        except Exception as exc:
            logger.error(
                "Failed to list GPU mappings on Proxmox connection %s: %s",
                scope_id,
                exc,
            )
            errors.append(f"connection {scope_id}: {exc}")
            continue
        raw_mappings.extend((scope_id, mapping) for mapping in mappings)
    if len(errors) == len(scopes):
        raise ProxmoxError(t("gpu.mapping_list_failed", error="; ".join(errors)))

    # Get all VM configs to find GPU usage
    usage_map = _build_usage_map()
    managed_vmids = _get_managed_vmids()
    foreign_nodes = {
        scope_id: _foreign_mapping_nodes(records, node_records, scope_id)
        for scope_id in scopes
    }

    parsed = [
        (scope_id, mapping, _parse_mapping_maps(mapping))
        for scope_id, mapping in raw_mappings
    ]

    # 逐 mapping 探測 mdev 會串成一長串 HTTP，先併發預熱共用快取。
    _prefetch_mdev_types([maps for _scope_id, _mapping, maps in parsed])

    return [
        _build_mapping_detail(
            mapping_id=mapping["id"],
            description=mapping.get("description", ""),
            maps=maps,
            used_by=[
                item
                for item in usage_map.get(mapping["id"], [])
                if item.node not in foreign_nodes[scope_id]
            ],
            managed_vmids=managed_vmids,
            mapping_is_mdev=_mapping_is_mdev(mapping),
        )
        for scope_id, mapping, maps in parsed
    ]


def _build_mapping_detail(
    *,
    mapping_id: str,
    description: str,
    maps: list[GPUDeviceMap],
    used_by: list,
    managed_vmids: set[int],
    mapping_is_mdev: bool = False,
) -> GPUMappingDetail:
    """把一個 PCI mapping 的原始資料算成 API 回傳的容量／VRAM 明細。"""
    physical_gpu_count, is_sriov = _count_physical_gpus(maps)
    device_count = len(maps)
    used_count = len(used_by)

    # Compute VRAM totals based on the FULL usage list (so counts stay correct
    # regardless of whether VMs are SkyLab-managed or external).
    vram_info = _resolve_vram_for_mapping(
        maps,
        physical_gpu_count,
        description,
        mapping_id,
        used_by,
        mapping_is_mdev=mapping_is_mdev,
    )
    if vram_info.available_override is not None:
        available_count = vram_info.available_override
        capacity_count = used_count + available_count
    else:
        capacity_count = _effective_capacity(device_count, vram_info, is_sriov=is_sriov)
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


def _effective_capacity(
    device_count: int, vram_info: MappingVramInfo, *, is_sriov: bool = True
) -> int:
    """實際可指派上限：SR-IOV vGPU 受 framebuffer（max-instances）限制。

    SR-IOV 時每個 VF 是一個掛載點，位址數是上限；vGPU 實例數同時受
    profile 的 max-instances（= 卡上 framebuffer ÷ profile 大小）限制，
    取兩者較小值。非 SR-IOV 的 mdev 卡只有一個 PCI 位址，卻能同時建
    多個實例，位址數不是上限，以 ``instance_capacity``（max-instances
    × 實體卡數）為準。unknown 或 used VRAM 不明時回 0，不可退回 VF 數。
    """
    if vram_info.mdev_status == "unknown":
        return 0
    if vram_info.has_mdev and not vram_info.used_vram_known:
        return 0
    if vram_info.has_mdev:
        # mdev 但沒有可計算的 profile 上限時，不可退回完整 VF 數。
        if vram_info.instance_capacity <= 0:
            return 0
        if is_sriov:
            return min(device_count, vram_info.instance_capacity)
        return vram_info.instance_capacity
    return device_count


def get_gpu_node_counts(
    mapping_id: str | None = None,
    *,
    mdev_profile: str | None = None,
    raise_on_unreadable: bool = False,
) -> dict[str, int]:
    """Return assignable GPU capacity by node, optionally for one mdev profile.

    Each node is probed independently. For mdev, physical-card
    ``max_instances`` and aggregate VRAM are upper bounds; SR-IOV VF slots
    are an additional upper bound only when one physical card exposes
    several PCI addresses. An unknown probe returns zero instead of
    treating every VF as assignable.

    讀取一律走清單端點再本地篩選：單筆端點找不到時回 HTTP 500，和其他
    失敗分不開，用它無法證明「這條連線沒有這張卡」。清單讀得到卻沒有這個
    id 才是真的沒有；清單讀不到就記 ERROR 並帶原因。``iter_connection_clients``
    會略過 ``get_proxmox_api`` 失敗的連線，那些連線和清單讀不到的一樣算失敗
    （和 ``list_connection_keys()`` 比對找出沒交出 client 的連線），任一連線
    失敗時不寫快取，避免把缺一塊的結果當成完整結果。指定 ``mapping_id``、或
    ``raise_on_unreadable`` 為真，而且有連線失敗卻沒有讀到任何 mapping 時拋
    ``ProxmoxError``：無法證明沒有這張卡／沒有有 GPU 的節點，不可讓呼叫端
    把讀不到誤判成「沒有可行節點」。不指定 mapping 且不要求嚴格時全部讀不到
    仍回空字典（選節點的即時容量要能用 CPU／記憶體照常選非 GPU 機器），
    但已記 ERROR 且不寫快取。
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

    raw_mappings: list[dict] = []
    failures: list[str] = []
    seen_keys: set[int | None] = set()
    for _key, proxmox in iter_connection_clients():
        seen_keys.add(_key)
        try:
            mappings = list_pci_mappings(proxmox)
        except Exception as e:
            logger.error(
                "Failed to load GPU mappings on Proxmox connection %s: %s", _key, e
            )
            failures.append(f"connection {_key}: {e}")
            continue
        if mapping_id:
            raw_mappings.extend(
                mapping
                for mapping in mappings
                if isinstance(mapping, dict) and mapping.get("id") == mapping_id
            )
        else:
            raw_mappings.extend(mappings)
    # iter_connection_clients 會略過連不上的連線（get_proxmox_api 拋錯），
    # 沒交出 client 的連線同樣讀不到，不可當成「那條連線沒有卡」。
    for key in list_connection_keys():
        if key in seen_keys:
            continue
        logger.error(
            "Failed to load GPU mappings on Proxmox connection %s: "
            "connection did not yield a client",
            key,
        )
        failures.append(f"connection {key}: unavailable")
    if failures and not raw_mappings and (mapping_id or raise_on_unreadable):
        raise ProxmoxError(
            t("gpu.mapping_list_failed", error="; ".join(failures))
        )
    if not raw_mappings:
        return {}

    usage_map = _build_usage_map()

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
            # 傳入同一 mapping、同一節點的實際使用清單當 mdev 訊號：探測回空
            # 清單且 map 不帶旗標時，已掛 mdev 的 VM 仍能讓它判成 mdev 而不是
            # 直通卡。容量語意仍是總量（下面 passthrough／mdev 分支用
            # profile 上限，不扣已用），只是用來判定模式。
            used_by = [
                item
                for item in usage_map.get(
                    str(mapping.get("id", mapping_id or "")), []
                )
                if item.node == node
            ]
            info = _resolve_vram_for_mapping(
                maps,
                physical_count,
                mapping.get("description", ""),
                str(mapping.get("id", mapping_id or "")),
                used_by,
                mapping_is_mdev=_mapping_is_mdev(mapping),
            )
            if info.mdev_status == "unknown":
                capacity = 0
            elif info.mdev_status == "passthrough":
                capacity = 0 if mdev_profile is not None else len(maps)
            else:
                # 指定規格時也必須現在建得出來（creatable），否則卡已放滿
                # 卻仍回正容量，與不指定規格時的問法互相矛盾。
                candidates = [
                    profile
                    for profile in info.profiles
                    if profile.vram_mb > 0
                    and profile.max_instances > 0
                    and profile.creatable
                    and (mdev_profile is None or profile.mdev_type == mdev_profile)
                ]
                # 只有同一實體卡有多個 PCI 位址（SR-IOV）時位址數才是
                # 上限；單一位址的 mdev 卡以 max-instances × 實體卡數
                # 與總 VRAM 決定，不可用 len(maps) 把容量壓成 1。
                is_sriov = len(maps) > len(node_buses[node])
                capacities = [
                    min(
                        *((len(maps),) if is_sriov else ()),
                        physical_count * profile.max_instances,
                        info.total_vram_mb // profile.vram_mb,
                    )
                    for profile in candidates
                    if info.total_vram_mb > 0
                ]
                capacity = max(capacities, default=0)
            counts[node] = counts.get(node, 0) + capacity

    if not failures:
        with _gpu_node_counts_cache_lock:
            _gpu_node_counts_cache[cache_key] = (now, dict(counts))

    return counts


def get_gpu_mapping(
    mapping_id: str,
    *,
    node: str | None = None,
    connection_id: int | None = None,
) -> GPUMappingDetail:
    """Get a mapping within an explicit connection scope.

    Only the scope's own connection is asked.  Whether other connections are
    reachable, or have a mapping of the same name, does not matter for a read.
    """
    if not is_valid_mapping_id(mapping_id):
        raise NotFoundError(f"GPU mapping '{mapping_id}' not found")
    scope_id, client, _scope_nodes = _resolve_mapping_scope(
        node=node, connection_id=connection_id
    )
    try:
        mappings = _read_pci_mappings(client)
    except Exception as exc:
        logger.error(
            "Failed to read GPU mapping '%s' on Proxmox connection %s: %s",
            mapping_id,
            scope_id,
            exc,
        )
        raise ProxmoxError(
            t("gpu.mapping_read_failed", mapping_id=mapping_id, error=exc)
        ) from exc
    mapping = next((item for item in mappings if item["id"] == mapping_id), None)
    if mapping is None:
        raise NotFoundError(
            f"GPU mapping '{mapping_id}' not found in the selected connection"
        )
    maps = _parse_mapping_maps(mapping)
    used_by = _build_usage_map().get(mapping_id, [])
    if node is not None:
        maps = [item for item in maps if item.node == node]
        used_by = [item for item in used_by if item.node == node]
    else:
        # Leave out usage of a same-named mapping on another connection.  Do
        # not discard usage merely because node inventory is incomplete or a
        # node is disabled: counting it is conservative, while dropping it
        # would inflate available capacity.
        foreign_nodes = _foreign_mapping_nodes(
            _mapping_connection_records(), _mapping_node_records(), scope_id
        )
        used_by = [item for item in used_by if item.node not in foreign_nodes]
    return _build_mapping_detail(
        mapping_id=mapping_id,
        description=mapping.get("description", ""),
        maps=maps,
        used_by=used_by,
        managed_vmids=_get_managed_vmids(),
        mapping_is_mdev=_mapping_is_mdev(mapping),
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
    availability.  ``node`` 指定範本所在節點時，只問同一個 PVE 連線（叢集），
    也只回傳它的 GPU mapping；別的連線連不上不影響結果。
    """
    allowed_nodes = _cluster_nodes_for_node(node)
    mappings = (
        list_gpu_mappings()
        if allowed_nodes is None
        else list_gpu_mappings(node=node)
    )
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


def auto_profile(
    profiles: Iterable[GPUProfileOption], *, creatable_only: bool = False
) -> GPUProfileOption | None:
    """沒指定規格的 vGPU 需求會拿到哪一種規格；規格都不明時是 None。

    建機與顯卡調整都自動配現在建得出來、顯存最小的那種，替還沒掛上的需求預留名額
    也要用同一條：拿最大的規格（常常就是整張卡）去預留的話，只要有一張沒指定規格的
    申請，整張空卡就被當成用完；有兩張時還會互相擋住，誰都建不出來。

    現在什麼都建不出來（卡滿了）時，預留用目錄裡最小的。``creatable_only`` 是現在
    就要掛上去的需求，這時沒有規格可以給它。
    """
    known = [item for item in profiles if item.vram_mb > 0 and item.max_instances > 0]
    candidates = [item for item in known if item.creatable]
    if not candidates and not creatable_only:
        candidates = known
    return min(
        candidates, key=lambda item: (item.vram_mb, item.mdev_type), default=None
    )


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
    except AppError as exc:
        # 只接預期的平台錯誤（節點停用、mapping 不存在、PVE 讀不到）並記
        # ERROR；程式錯誤往上拋，不可藏起來。回 None 時呼叫端把該節點
        # 可用量設成 0，是保守結果，但日誌必須留得下原因。
        logger.error(
            "Failed to build GPU option for mapping '%s' on node %s: %s",
            option.mapping_id,
            node,
            exc,
        )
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
                spec = auto_profile(option.profiles)
                if spec is None:
                    valid = False
                    break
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
        # 機器清單的名稱是節點定期回報的，剛建好的機器還沒有；設定裡的才是現在的
        vm_name = config.get("name") or resource.get("name", "")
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


def _cached_usage_scan(*, fresh: bool = False) -> UsageScan:
    """TTL 快取版的 ``_scan_usage_map``；整次掃描失敗時例外往上拋。

    掃描成本正比於叢集 VM 數，而列表頁與 /gpu/options 會在短時間內重複要同
    一份資料（自動刷新、申請表單），因此快取數秒。回傳深拷貝，避免呼叫端
    在 ``_resolve_vram_for_mapping`` 內寫入 allocated_vram_mb 污染快取。
    ``fresh`` 必須用「自己進入函式之後才開始」的掃描：掛卡前的最後檢查
    不可共用在自己進來之前就開始、之後才完成的掃描，那次掃描可能在
    別台掛上顯卡之前就讀過 VM 設定。等待掃描鎖期間若已有一份在自己
    進來之後開始的掃描寫回，就共用那份，不必再掃一次。
    """
    now = time.time()
    entered_at = time.monotonic()
    with _usage_map_cache_lock:
        cached = _usage_map_cache.entry
    if not fresh and cached and now - cached[0] < _USAGE_MAP_CACHE_TTL_SECONDS:
        scan = cached[1]
    else:
        # 快取過期時同時進來的請求共用一次掃描：拿到掃描鎖後重新檢查，
        # 先到的那個已經掃完寫回時就用那份結果，不可各自掃一次。
        # ``fresh`` 的呼叫者只接受開始時間不早於自己進入函式的掃描；
        # 寫回時間晚不代表開始時間晚，開始就早的掃描仍要自己重掃。
        with _usage_scan_lock:
            with _usage_map_cache_lock:
                cached = _usage_map_cache.entry
                started_at = _usage_map_cache.started_at
                generation = _usage_map_cache.generation
            if cached and (
                (not fresh and now - cached[0] < _USAGE_MAP_CACHE_TTL_SECONDS)
                or (fresh and started_at is not None and started_at >= entered_at)
            ):
                scan = cached[1]
            else:
                scan_started_at = time.monotonic()
                scan = _scan_usage_map()
                with _usage_map_cache_lock:
                    if _usage_map_cache.generation == generation:
                        _usage_map_cache.entry = (time.time(), scan)
                        _usage_map_cache.started_at = scan_started_at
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


def usage_scan(node: str, *, fresh: bool = False) -> UsageScan:
    """顯卡調整算空位用的嚴格版：用量，加上用量不明的節點。``node`` 是要調整的
    機器所在的節點。

    ``unreadable_nodes`` 含：有 VM 設定讀不到的節點（節點離線時上面的 VM 都讀
    不到），以及 ``node`` 所在的連線這次沒列出機器（連不上或列清單失敗）時那條
    連線的每個節點（別的連線列不出機器不算；``node`` 不知道在哪條連線上時的
    算法見 ``_unlisted_nodes_around``）。
    整次掃描失敗時例外往上拋，不可當成沒人在用。呼叫端要把
    ``unreadable_nodes`` 上的空位當成 0。

    用量和 ``_build_usage_map`` 同一份快取；哪些連線沒列出機器、``node`` 屬於
    哪條連線每次呼叫時另外查（連線清單與節點紀錄各有自己的短期快取）。``fresh``
    不用那份快取：別的行程掛上的卡不會讓這個行程的快取失效。
    """
    scan = _cached_usage_scan(fresh=fresh)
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
        _usage_map_cache.started_at = None
        _usage_map_cache.generation += 1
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
