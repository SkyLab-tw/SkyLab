from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from sqlmodel import Session, col, select

from app.core.i18n import t
from app.domain.placement import advisor as placement_advisor
from app.domain.placement import policy as placement_policy
from app.domain.placement import scorer as placement_scorer
from app.domain.placement.config import settings as placement_settings
from app.domain.placement.models import (
    PlacementTuning,
    StorageSelection,
    WorkingStoragePool,
)
from app.domain.placement.schemas import (
    NodeCapacity,
    NodeSnapshot,
    PlacementDecision,
    PlacementPlan,
    PlacementRequest,
    ResourceSnapshot,
    ResourceType,
)
from app.domain.placement.storage import (
    reserve_storage_pool,
    select_best_storage_for_request,
)
from app.domain.placement.window import occupancy_window
from app.exceptions import NotFoundError, ProxmoxError
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_nodes_for_connection,
    get_proxmox_api_for_node,
)
from app.models import VMRequest, VMTemplate, VMTemplateStatus
from app.models.trash import with_trashed
from app.repositories import proxmox_node as proxmox_node_repo
from app.repositories import proxmox_storage as proxmox_storage_repo
from app.services.proxmox import gpu_assignment_service, gpu_service, proxmox_service
from app.utils.timeutil import (
    normalize_datetime,  # noqa: F401  placement_service 經由本模組取用
)

GIB = 1024**3

logger = logging.getLogger(__name__)


def _request_gpu_mdev_profile(request: PlacementRequest) -> str | None:
    """這張請求指定的 vGPU 規格；沒指定或空白回 None。"""
    profile = str(getattr(request, "gpu_mdev_profile", None) or "").strip()
    return profile or None


def _request_gpu_window(request: PlacementRequest) -> tuple[datetime, datetime] | None:
    """這張請求佔用容量的時段；沒有時段資訊回 None（逐 mapping 檢查跳過）。"""
    start = getattr(request, "window_start", None)
    end = getattr(request, "window_end", None)
    return (start, end) if start and end else None


def gpu_used_slots() -> dict[str, int]:
    """各節點已被 VM 佔用的 GPU 插槽數；查詢失敗時例外往上拋，不可當成沒有用量。"""
    total = gpu_service.get_gpu_node_counts()
    free = gpu_assignment_service.get_gpu_free_slots_by_node()
    nodes = set(total) | set(free)
    return {
        node: max(0, total.get(node, 0) - free.get(node, 0))
        for node in nodes
    }


_cluster_state_scope_active: ContextVar[bool] = ContextVar(
    "skylab_cluster_state_scope_active", default=False
)
_cluster_state_snapshot: ContextVar[
    tuple[list[NodeSnapshot], list[ResourceSnapshot]] | None
] = ContextVar("skylab_cluster_state_snapshot", default=None)


def load_cluster_state() -> tuple[list[NodeSnapshot], list[ResourceSnapshot]]:
    """PVE 節點與 guest 現況快照，每次呼叫都向 PVE 重讀，不用行程內快取。

    快取放久了，核准時看到的機器清單可能是建機或規格套用之前抓的：
    申請單寫回 vmid 後仍被當成未建機，基線又沒有它的規格，容量就被
    算少。建機與套用可能發生在另一個行程，清這裡的快取也影響不到
    後端行程，所以決策前一律重讀。逐連線在同一個 client 上一起取
    節點與機器，取不到的連線整組排除並記 ERROR，全部取不到就拋錯，
    不把部分結果當成完整叢集。機器清單不套 pool 篩選：節點上不屬
    平台的機器一樣佔著 CPU／記憶體，已分配量要算進去。

    例外是 ``cluster_state_scope`` 裡：同一次重排的各張申請共用
    範圍內第一次呼叫時抓的那一份快照，避免每張申請都重讀一次 PVE
    卻看到不同的快照；範圍外呼叫仍一律重讀。範圍內讀取失敗不記成
    快照，下一次呼叫會重讀；每次回傳的都是快照的複本，呼叫端改動
    回傳的物件不會影響後續呼叫。
    """
    if _cluster_state_scope_active.get():
        snapshot = _cluster_state_snapshot.get()
        if snapshot is None:
            snapshot = _load_cluster_state_fresh()
            _cluster_state_snapshot.set(snapshot)
        nodes, resources = snapshot
        return (
            [node.model_copy(deep=True) for node in nodes],
            [guest.model_copy(deep=True) for guest in resources],
        )
    return _load_cluster_state_fresh()


@contextmanager
def cluster_state_scope():
    """同一次決策（例如重排一批申請）共用一份叢集快照。

    進入範圍時不讀取 PVE；第一次呼叫 ``load_cluster_state`` 時才讀，
    之後範圍內的呼叫都回傳這份快照的複本，讀取失敗不記成快照、
    下一次呼叫會重讀。離開範圍後下一次呼叫又重讀（中途拋出例外
    也一樣）。巢狀進入沿用外層的快照，不重讀。
    """
    if _cluster_state_scope_active.get():
        yield
        return
    active_token = _cluster_state_scope_active.set(True)
    snapshot_token = _cluster_state_snapshot.set(None)
    try:
        yield
    finally:
        _cluster_state_snapshot.reset(snapshot_token)
        _cluster_state_scope_active.reset(active_token)


def _load_cluster_state_fresh() -> tuple[list[NodeSnapshot], list[ResourceSnapshot]]:
    raw_nodes, raw_resources, complete = _fetch_cluster_raw()
    if not complete:
        logger.error(
            "Cluster state is incomplete; placement uses only the "
            "connections that answered"
        )
    nodes = placement_advisor.parse_node_snapshots(
        _enrich_node_loadavg(raw_nodes),
        gpu_counts=gpu_service.get_gpu_node_counts(),
        disabled_nodes=proxmox_service.admin_disabled_node_names(),
    )
    resources = placement_advisor.parse_resource_snapshots(raw_resources)
    return nodes, resources


def load_cluster_state_with_pool_keys() -> tuple[
    list[NodeSnapshot], list[ResourceSnapshot], set[tuple[int, str]]
]:
    """叢集快照加上「屬於平台 pool 的 guest」鍵集合。

    鍵是 ``(vmid, 節點)``：不同連線可能有同號 VMID，只有連節點一起
    比對才不會把別條連線的機器認成平台的。可用性明細只列這些鍵的
    機器名稱，pool 外的機器只佔容量、不洩名稱。取不到某條連線的
    pool 名稱時記 ERROR 並略過該連線（寧可少列名稱，不可列錯）。
    """
    groups, complete = _fetch_cluster_raw_by_connection()
    if not complete:
        logger.error(
            "Cluster state is incomplete; placement uses only the "
            "connections that answered"
        )
    raw_nodes: list[dict] = []
    raw_resources: list[dict] = []
    for _key, nodes_raw, resources_raw in groups:
        raw_nodes.extend(nodes_raw)
        raw_resources.extend(resources_raw)
    nodes = placement_advisor.parse_node_snapshots(
        _enrich_node_loadavg(raw_nodes),
        gpu_counts=gpu_service.get_gpu_node_counts(),
        disabled_nodes=proxmox_service.admin_disabled_node_names(),
    )
    resources = placement_advisor.parse_resource_snapshots(raw_resources)
    pool_keys: set[tuple[int, str]] = set()
    for key, _nodes_raw, resources_raw in groups:
        try:
            pool_name = proxmox_service.get_proxmox_settings(key).pool_name
        except Exception:
            logger.error(
                "Failed to read pool name for Proxmox connection %s; "
                "omitting its guest names from availability detail",
                key,
                exc_info=True,
            )
            continue
        for item in resources_raw:
            if item.get("template") == 1 or str(item.get("type") or "") not in {
                "lxc",
                "qemu",
                "vm",
            }:
                continue
            if item.get("pool") != pool_name or not item.get("node"):
                continue
            try:
                vmid = int(item.get("vmid") or 0)
            except (TypeError, ValueError):
                continue
            if vmid:
                pool_keys.add((vmid, str(item["node"])))
    return nodes, resources, pool_keys


def _fetch_cluster_raw_by_connection() -> tuple[
    list[tuple[int | None, list[dict], list[dict]]], bool
]:
    """逐連線取節點與機器，保留每組資料的連線 key，回傳 (分組, 是否全部成功)。"""
    expected_keys = proxmox_service.list_connection_keys()
    seen_keys: set[int | None] = set()
    groups: list[tuple[int | None, list[dict], list[dict]]] = []
    failures = 0
    for key, client in proxmox_service.iter_connection_clients():
        seen_keys.add(key)
        try:
            nodes_raw = list(client.nodes.get())
            resources_raw = list(client.cluster.resources.get(type="vm"))
        except Exception as exc:
            failures += 1
            logger.error(
                "Failed to load cluster state for Proxmox connection %s: %s",
                key,
                exc,
            )
            continue
        groups.append((key, nodes_raw, resources_raw))
    missing = [key for key in expected_keys if key not in seen_keys]
    if missing:
        failures += len(missing)
        logger.error(
            "Proxmox connection(s) %s did not answer while loading cluster state",
            missing,
        )
    if failures and failures >= len(expected_keys):
        raise ProxmoxError(t("proxmox.unavailable"))
    return groups, failures == 0


def _fetch_cluster_raw() -> tuple[list[dict], list[dict], bool]:
    """逐連線取節點與機器，回傳 (節點列, 機器列, 是否全部連線都成功)。"""
    groups, complete = _fetch_cluster_raw_by_connection()
    raw_nodes: list[dict] = []
    raw_resources: list[dict] = []
    for _key, nodes_raw, resources_raw in groups:
        raw_nodes.extend(nodes_raw)
        raw_resources.extend(resources_raw)
    return raw_nodes, raw_resources, complete


def _enrich_node_loadavg(raw_nodes: list[dict]) -> list[dict]:
    """把在線節點的 loadavg 從 ``/nodes/{node}/status`` 併進節點列。

    ``/nodes`` 清單沒有 loadavg 欄位，只在節點 status 端點回傳；
    讀不到就記 ERROR 並保留原列（扣分變 0），不讓單一節點的讀取
    失敗擋住整個選點。
    """
    enriched: list[dict] = []
    for item in raw_nodes:
        if not isinstance(item, dict):
            enriched.append(item)
            continue
        node_name = str(item.get("node") or "")
        if not node_name or str(item.get("status") or "").lower() != "online":
            enriched.append(item)
            continue
        try:
            status = get_proxmox_api_for_node(node_name).nodes(node_name).status.get()
        except Exception as exc:
            logger.error(
                "Failed to read node status for %s: %s", node_name, exc
            )
            enriched.append(item)
            continue
        if isinstance(status, dict) and "loadavg" in status:
            merged = dict(item)
            merged["loadavg"] = status["loadavg"]
            enriched.append(merged)
        else:
            enriched.append(item)
    return enriched


def build_live_node_capacities(
    *,
    nodes: list[NodeSnapshot],
    resources: list[ResourceSnapshot],
    cpu_overcommit_ratio: float = 1.0,
    disk_overcommit_ratio: float = 1.0,
    memory_overcommit_ratio: float = 1.0,
) -> list[NodeCapacity]:
    """以當下 PVE 的 GPU 佔用計算節點容量，再扣掉已分配給機器的規格。

    純即時容量（advisor）只看此刻的 CPU 使用率與記憶體用量；這裡再用
    ``apply_committed_allocations`` 把關機機器的分配量也算進去。
    """
    capacities = placement_advisor.build_node_capacities(
        nodes=nodes,
        resources=resources,
        gpu_used=gpu_used_slots(),
        cpu_overcommit_ratio=cpu_overcommit_ratio,
        disk_overcommit_ratio=disk_overcommit_ratio,
    )
    apply_committed_allocations(
        {item.node: item for item in capacities},
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=cpu_overcommit_ratio,
        memory_overcommit_ratio=memory_overcommit_ratio,
        excluded_vmids=set(),
        excluded_guest_keys=template_guest_keys() if resources else None,
    )
    return capacities


def template_guest_keys(db_engine: Any | None = None) -> set[tuple[int, str]]:
    """平台範本母機的 ``(vmid, 節點)``：只排除登錄節點上那台母機。

    只看 vmid 時，別條連線上同號的一般機器也會被當成範本排除，
    已分配量被算少。查不到時回空集合，等於把母機也算進去——寧可
    算嚴，不要放行。
    """
    try:
        if db_engine is None:
            from app.core.db import engine as db_engine
        with Session(db_engine) as session:
            rows = session.exec(
                with_trashed(
                    select(VMTemplate).where(
                        col(VMTemplate.status).in_(
                            [VMTemplateStatus.ready, VMTemplateStatus.updating]
                        )
                    )
                )
            ).all()
        return {
            (int(row.pve_vmid), str(row.node))
            for row in rows
            if row.node
        }
    except Exception:
        logger.warning("Failed to load platform template guest keys", exc_info=True)
        return set()


def template_guest_vmids(db_engine: Any | None = None) -> set[int]:
    """平台範本母機的 VMID：關機、永不開機，不算進已分配的用量。

    查不到時回空集合，等於把母機也算進去——寧可算嚴，不要放行。
    """
    try:
        return proxmox_service.platform_template_vmids(db_engine=db_engine)
    except Exception:
        logger.warning("Failed to load platform template VMIDs", exc_info=True)
        return set()


def apply_committed_allocations(
    capacities: Mapping[str, NodeCapacity],
    *,
    nodes: list[NodeSnapshot],
    resources: list[ResourceSnapshot],
    cpu_overcommit_ratio: float,
    memory_overcommit_ratio: float = 1.0,
    excluded_vmids: set[int],
    excluded_guest_keys: set[tuple[int, str]] | None = None,
) -> None:
    """可用 CPU／RAM 改以「已分配給機器的規格」計算，關機的機器也算。

    即時容量看的是此刻的 CPU 使用率與記憶體用量：下課時段機器關機，就像
    不存在，新申請照樣通過，等全部開機才擠不下；CPU 超賣倍率套在使用率上
    也形同沒擋住。這裡把每台機器（範本母機除外）分配到的 vCPU 與記憶體加總，
    和即時值取較嚴的那個——即時值仍要看，主機自己（PVE、ZFS ARC 等）也會吃
    記憶體。CPU 與 RAM 各套自己的超賣倍率，兩者都保留與即時容量相同比例的
    安全餘裕。重複套用結果不變。

    ``excluded_guest_keys`` 給了就以 ``(vmid, 節點)`` 排除範本母機，別條
    連線上同號的一般機器照樣算進已分配量；沒給時維持只看 vmid 的舊行為。
    """
    committed_cpu: dict[str, float] = defaultdict(float)
    committed_mem: dict[str, int] = defaultdict(int)
    for guest in resources:
        if excluded_guest_keys is not None:
            if (int(guest.vmid), str(guest.node)) in excluded_guest_keys:
                continue
        elif int(guest.vmid) in excluded_vmids:
            continue
        committed_cpu[guest.node] += float(guest.maxcpu or 0)
        committed_mem[guest.node] += int(guest.maxmem_bytes or 0)

    headroom = placement_settings.placement_headroom_ratio
    for node in nodes:
        capacity = capacities.get(node.node)
        if capacity is None:
            continue
        total_cpu = float(node.maxcpu) * max(cpu_overcommit_ratio, 1.0)
        cpu_left = total_cpu - committed_cpu[node.node] - total_cpu * headroom
        total_mem = int(node.maxmem_bytes * max(memory_overcommit_ratio, 1.0))
        mem_left = (
            total_mem
            - committed_mem[node.node]
            - int(node.maxmem_bytes * headroom)
        )
        capacity.allocatable_cpu_cores = max(
            0.0, min(float(capacity.allocatable_cpu_cores), cpu_left)
        )
        capacity.allocatable_memory_bytes = max(
            0, min(int(capacity.allocatable_memory_bytes), mem_left)
        )
        # 只收緊 candidate；guest 密度沿用 advisor 以實體核心算的結果
        capacity.candidate = (
            capacity.candidate
            and capacity.allocatable_cpu_cores > 0
            and capacity.allocatable_memory_bytes > 0
        )


def invalidate_cluster_cache() -> None:
    """清掉即時儲存區容量快取；``load_cluster_state`` 本身已不快取。"""
    with _live_storage_cache_lock:
        _live_storage_cache.clear()


def utc_now() -> datetime:
    return datetime.now(UTC)


def request_window(db_request: VMRequest) -> tuple[datetime | None, datetime | None]:
    """申請佔用容量的時段；沒有結束時間（無期限）的規則見 ``occupancy_window``。"""
    return occupancy_window(db_request.start_at, db_request.end_at)


def request_disk_gb(
    *,
    resource_type: str | None,
    disk_size: int | None,
    rootfs_size: int | None,
) -> int:
    """申請的磁碟 GB：VM 看 disk_size、LXC 看 rootfs_size，未填時 VM 20／LXC 8。"""
    is_vm = resource_type == "vm"
    disk_gb = int(disk_size or 0) if is_vm else int(rootfs_size or 0)
    if disk_gb <= 0:
        return 20 if is_vm else 8
    return disk_gb


def request_capacity_tuple(db_request: VMRequest) -> tuple[float, int, int]:
    cpu_cores = float(db_request.cores or 1)
    memory_bytes = int(db_request.memory or 512) * 1024 * 1024
    disk_gb = request_disk_gb(
        resource_type=db_request.resource_type,
        disk_size=db_request.disk_size,
        rootfs_size=db_request.rootfs_size,
    )
    return cpu_cores, memory_bytes, disk_gb * GIB


def request_gpu_slots(db_request: VMRequest) -> int:
    """這張申請會佔用幾個 GPU 槽。目前一台機器最多掛一張卡。"""
    return 1 if str(getattr(db_request, "gpu_mapping_id", "") or "").strip() else 0


def build_storage_pool_state(
    *,
    session: Session,
    node_names: list[str],
) -> tuple[dict[str, list[WorkingStoragePool]], bool]:
    storages = proxmox_storage_repo.get_all_storages(session)
    if not storages:
        return {node_name: [] for node_name in node_names}, False

    # 共享儲存以「連線（叢集）+ storage 名稱」為單位：不同叢集各有一個叫
    # ceph 的共享儲存時是兩份實體儲存，容量不能合併
    node_connection = {
        name: conn_id
        for name, (conn_id, _conn_name) in proxmox_node_repo.get_node_connection_map(
            session
        ).items()
    }
    shared_registry: dict[tuple[int | None, str], WorkingStoragePool] = {}
    by_node: dict[str, list[WorkingStoragePool]] = {node_name: [] for node_name in node_names}
    node_set = set(node_names)

    for storage in storages:
        node_name = str(storage.node_name or "")
        if node_name not in node_set:
            continue

        # 共享儲存在所有節點上是同一個池，扣容量時必須共用同一個物件
        if storage.is_shared:
            key = (node_connection.get(node_name), storage.storage)
            pool = shared_registry.get(key)
            if pool is None:
                pool = _working_pool(storage)
                shared_registry[key] = pool
            by_node[node_name].append(pool)
            continue

        by_node[node_name].append(_working_pool(storage))

    # 資料列的容量只到上次手動同步為止，建出的機器不會扣掉。選點前
    # 用 PVE 即時的 total／avail 覆寫容量欄位（管理員設定仍以資料列為準）。
    # 未啟用的儲存不當成容量來源：共享池只被有掛載的節點更新，不會被
    # 另一個節點回報的 0 蓋掉；非共享池即時未啟用時視為不可用，不沿用
    # 資料列的舊可用量。
    for node_name in node_names:
        result = _live_storage_capacities(node_name)
        if result is None:
            continue
        live, inactive = result
        for pool in by_node.get(node_name, []):
            if pool.is_shared:
                live_entry = live.get(pool.storage)
                if live_entry is None:
                    continue
            elif pool.storage in inactive:
                pool.active = False
                continue
            else:
                live_entry = live.get(pool.storage)
                if live_entry is None:
                    continue
            if live_entry[0] is not None:
                pool.total_gb = live_entry[0]
            if live_entry[1] is not None:
                pool.avail_gb = live_entry[1]

    has_managed_storage = any(pools for pools in by_node.values())
    return by_node, has_managed_storage


def _working_pool(storage: Any) -> WorkingStoragePool:
    return WorkingStoragePool(
        storage=storage.storage,
        total_gb=float(storage.total_gb or 0.0),
        avail_gb=float(storage.avail_gb or 0.0),
        active=bool(storage.active),
        enabled=bool(storage.enabled),
        can_vm=bool(storage.can_vm),
        can_lxc=bool(storage.can_lxc),
        is_shared=bool(storage.is_shared),
        speed_tier=str(storage.speed_tier or "unknown"),
        user_priority=int(storage.user_priority or 5),
    )


# 即時儲存區容量快取：(查詢時間, (啟用中的 {storage 名稱: (total_gb, avail_gb)}, 未啟用名稱集合))，
# TTL 沿用 source_cache_ttl_seconds；失敗不寫入快取。
_live_storage_cache: dict[
    str,
    tuple[
        float,
        tuple[dict[str, tuple[float | None, float | None]], set[str]],
    ],
] = {}
_live_storage_cache_lock = threading.Lock()


def _live_storage_is_active(entry: dict) -> bool:
    """PVE 即時儲存是否啟用：與 operations._storage_is_active 同規則。

    PVE 對沒掛載的儲存回 ``active=0``、total／avail 都是 0；沒有 active
    欄位時視為啟用（除非 status 是 disabled）。
    """
    active = entry.get("active")
    if active is None:
        return entry.get("status") != "disabled"
    return active not in (0, "0", False, "false")


def _live_storage_capacities(
    node_name: str,
) -> tuple[dict[str, tuple[float | None, float | None]], set[str]] | None:
    """節點上各儲存區的即時 (total_gb, avail_gb) 與未啟用名稱；讀不到回 None 並記 ERROR。

    未啟用的儲存不進容量 dict：它的 total／avail 是 0，不該覆寫
    共享池已被其他節點更新的真實容量，也不該讓非共享池看起來已滿
    而可用量還停在舊值——未啟用交由呼叫端把池標成不可用。
    """
    ttl = placement_settings.source_cache_ttl_seconds
    if ttl > 0:
        with _live_storage_cache_lock:
            cached = _live_storage_cache.get(node_name)
            if cached and (time.monotonic() - cached[0]) < ttl:
                return cached[1]
    try:
        # 與 resolve_target_storage 共用 operations 的即時儲存清單快取：
        # 同一 TTL 內同節點只向 PVE 抓一次，抓取失敗仍往上拋、不寫入快取。
        entries = proxmox_service.list_node_storages_cached(node_name)
    except Exception as exc:
        logger.error(
            "Failed to read live storage capacities for node %s: %s",
            node_name,
            exc,
        )
        return None
    capacities: dict[str, tuple[float | None, float | None]] = {}
    inactive: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("storage") or entry.get("id") or "")
        if not name:
            continue
        if not _live_storage_is_active(entry):
            inactive.add(name)
            continue
        total = entry.get("total")
        avail = entry.get("avail")
        capacities[name] = (
            round(float(total) / GIB, 2)
            if isinstance(total, (int, float)) and not isinstance(total, bool)
            else None,
            round(float(avail) / GIB, 2)
            if isinstance(avail, (int, float)) and not isinstance(avail, bool)
            else None,
        )
    result = (capacities, inactive)
    if ttl > 0:
        with _live_storage_cache_lock:
            _live_storage_cache[node_name] = (time.monotonic(), result)
    return result


def provisioned_current_node(request: VMRequest) -> str | None:
    if request.vmid is None:
        return None
    current = str(request.actual_node or "").strip()
    if current:
        return current
    assigned = str(request.assigned_node or "").strip()
    return assigned or None


def build_preview_vm_request(
    *,
    request: PlacementRequest,
    start_at: datetime,
    end_at: datetime,
) -> VMRequest:
    is_vm = str(request.resource_type) == "vm"
    return VMRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        reason="placement-preview",
        resource_type=str(request.resource_type),
        hostname="placement-preview",
        cores=int(request.cpu_cores or 1),
        memory=int(request.memory_mb or 512),
        password="preview",
        storage="preview",
        environment_type="Preview",
        start_at=start_at,
        end_at=end_at,
        ostemplate=None if is_vm else "preview",
        rootfs_size=None if is_vm else int(request.disk_gb or 0),
        unprivileged=True,
        template_id=1 if is_vm else None,
        disk_size=int(request.disk_gb or 0) if is_vm else None,
        username="preview" if is_vm else None,
        gpu_mapping_id=getattr(request, "gpu_mapping_id", None),
        gpu_mdev_profile=getattr(request, "gpu_mdev_profile", None),
        created_at=utc_now(),
    )


def refresh_node_candidate(node: NodeCapacity) -> None:
    node.guest_pressure_ratio = placement_advisor.guest_pressure_ratio(
        int(node.running_resources),
        int(node.total_cpu_cores),
    )
    node.guest_overloaded = (
        node.guest_pressure_ratio >= placement_settings.guest_pressure_threshold
    )
    node.candidate = (
        node.status == "online"
        and node.allocatable_cpu_cores > 0
        and node.allocatable_memory_bytes > 0
        and node.allocatable_disk_bytes > 0
        and not node.guest_overloaded
    )


def node_can_host_request(
    node: NodeCapacity,
    *,
    cores: float,
    memory_bytes: int,
    disk_bytes: int,
    gpu_required: int,
    has_managed_storage: bool,
    allowed_gpu_nodes: set[str] | None = None,
    allowed_nodes: set[str] | None = None,
    allowed_affinity_nodes: set[str] | None = None,
) -> bool:
    # 模板節點白名單（None = 不受限；空集合 = 模板在任何節點都拿不到）
    if allowed_nodes is not None and node.node not in allowed_nodes:
        return False
    # 群組 affinity 白名單（None = 群組尚無錨點或不屬於任何群組）
    if allowed_affinity_nodes is not None and node.node not in allowed_affinity_nodes:
        return False
    if gpu_required > 0:
        if allowed_gpu_nodes is not None:
            if node.node not in allowed_gpu_nodes:
                return False
        elif node.gpu_count < gpu_required:
            return False
        # 白名單只回答「這個節點有沒有這張卡」，額度是否還有剩要另外算 ——
        # 否則同一張卡在同一時段可被多張申請排入並全部核准，直到建機時
        # 才由 _build_gpu_hostpci 發現額度用盡而失敗。
        if node.allocatable_gpu_slots < gpu_required:
            return False
    if (
        node.status != "online"
        or node.allocatable_cpu_cores < cores
        or node.allocatable_memory_bytes < memory_bytes
        or node.running_resources >= node.guest_soft_limit
    ):
        return False
    # 磁碟只在有受管儲存池時才判斷（由 select_best_storage_for_request 負責）。
    # 沒有受管儲存池時，節點的 maxdisk 是 PVE 自己的 root 檔案系統（常只有
    # 幾十 GB），拿它當客體磁碟容量會把每個節點都判成放不下；此時寧可不判，
    # 由 plan 的 warning 提醒管理員把儲存池納管。
    return True


def node_disk_bytes_for_capacity(*, disk_bytes: int, has_managed_storage: bool) -> int:
    """節點層要扣掉的磁碟位元組 —— 一律 0。

    有受管儲存池時磁碟記在儲存池上；沒有時節點 maxdisk 是 root fs，
    扣它只會把 allocatable_disk_bytes 誤扣成 0（節點被判成不可用）。
    參數保留讓呼叫端維持原本的語意表達。
    """
    return 0


def group_anchor_node(
    *,
    session: Session,
    placement_group_id: uuid.UUID | None,
    exclude_request_id: uuid.UUID | None = None,
) -> str | None:
    """同群組中已經定下落點的那個節點；None = 群組還沒有錨點。

    取最早建立的一台為錨點，讓同一組的每次查詢都得到同一個答案（後建的
    機器不會因為查詢順序不同而跟到不同節點）。

    預設不排除呼叫者自己，這點是刻意的：研究申請核准時
    rebuild_reserved_assignments 會重新求解整個時窗，其中包含尚未建機的
    群組成員。此時每個成員都已經有 assigned_node，會以自己為錨點而留在
    原地，整組因此被凍結成一個單位，不會在重解過程中被拆散到不同節點。
    要讓某台真的重新自由選點時，才傳入 exclude_request_id。
    """
    if placement_group_id is None:
        return None

    statement = (
        select(VMRequest)
        .where(VMRequest.placement_group_id == placement_group_id)
        .order_by(VMRequest.created_at, VMRequest.id)
    )
    for peer in session.exec(statement).all():
        if exclude_request_id is not None and peer.id == exclude_request_id:
            continue
        node = str(
            peer.actual_node or peer.assigned_node or peer.desired_node or ""
        ).strip()
        if node:
            return node
    return None


def allowed_affinity_nodes_for_request(
    *,
    session: Session,
    request: PlacementRequest,
    exclude_request_id: uuid.UUID | None = None,
) -> set[str] | None:
    """同群組已有落點時的節點白名單；None = 不受群組限制。

    約束是「同一個叢集」而不是「同一台節點」：叢集內跨節點靠同一個 bridge
    加 PVE firewall 是通的，機器不必擠在同一台。跨叢集才是真正的問題 ——
    L2 不通、firewall 規則各自獨立、IP 由全域單例網段配發但 gateway 是每個
    連線各自設定，拓樸 edge 會形同虛設。

    釘成同節點還會讓一組「範本分屬同叢集不同節點」的環境變成無解：LXC
    linked clone 不能離開自己的範本節點，兩台機器本來就不可能同節點。

    群組第一台自由選點，之後的機器限制在同一叢集；整組放不下時明確失敗，
    不會出現半組在 A 叢集、半組在 B 叢集的壞環境。
    """
    anchor = group_anchor_node(
        session=session,
        placement_group_id=request.placement_group_id,
        exclude_request_id=exclude_request_id,
    )
    if not anchor:
        return None
    return get_nodes_for_connection(get_connection_id_for_node(anchor)) or {anchor}


def allowed_gpu_nodes_for_request(
    request: PlacementRequest, *, mdev_profile: str | None = None
) -> set[str] | None:
    mapping_id = str(request.gpu_mapping_id or "").strip()
    if not mapping_id:
        return None
    # 選點就要依 vGPU 規格篩：同一個 mapping 跨節點時各節點支援的規格
    # 可能不同，只看 mapping 容量會選到不支援該規格的節點，事後檢查才
    # 會失敗且不會改試其他節點。get_gpu_node_counts 帶 mdev_profile 時
    # 只回報該規格現在建得出來（creatable）的容量。
    profile = mdev_profile or _request_gpu_mdev_profile(request)
    # mapping ID 可能在多個叢集重複；只保留範本所在連線的節點，
    # 不以範本節點本身取代後續實際選點的 profile 檢查。
    allowed_nodes = allowed_template_nodes_for_request(request)
    return {
        node
        for node, count in gpu_service.get_gpu_node_counts(
            mapping_id=mapping_id, mdev_profile=profile
        ).items()
        if count > 0 and (allowed_nodes is None or node in allowed_nodes)
    }


_TEMPLATE_NODES_CACHE_TTL_SECONDS = 60.0
# cache value: (timestamp, 模板可見節點集合或 None, 模板是否標記需要 GPU)
# (查詢時間, 可建節點, 範本需要 GPU, 範本所在節點)
_template_nodes_cache: dict[
    tuple[str, str], tuple[float, set[str] | None, bool, str | None]
] = {}
_template_nodes_cache_lock = threading.Lock()

# 範本名稱／映像檔名以 -GPU 結尾（副檔名或版本段前）代表該作業系統需要 GPU
_GPU_MARKER_RE = re.compile(r"-gpu(?=[_.]|$)", re.IGNORECASE)


def _template_needs_gpu(name: str) -> bool:
    return bool(_GPU_MARKER_RE.search(str(name or "").strip()))


def _gpu_capable_nodes() -> set[str]:
    # 全部連線讀不到時要拋錯，由 allowed_template_nodes_for_request 接住
    # 並放行；不可把讀不到當成沒有有 GPU 的節點。
    return {
        node
        for node, count in gpu_service.get_gpu_node_counts(
            raise_on_unreadable=True
        ).items()
        if count > 0
    }


def _template_cache_key(request: PlacementRequest) -> tuple[str, str] | None:
    resource_type = str(request.resource_type)
    if resource_type == "lxc" and request.ostemplate:
        return ("lxc", str(request.ostemplate))
    if resource_type == "lxc" and request.template_vmid:
        return ("lxc_clone", str(request.template_vmid))
    if resource_type == "vm" and request.template_vmid:
        return ("vm", str(request.template_vmid))
    return None


def connection_nodes_of(node: str) -> set[str] | None:
    """與這個節點同一個連線（叢集）的所有節點；空字串回 None。"""
    if not node:
        return None
    return get_nodes_for_connection(get_connection_id_for_node(node)) or {node}


_connection_nodes_of = connection_nodes_of


def _template_node_info(
    cache_key: tuple[str, str],
) -> tuple[set[str] | None, bool, str | None]:
    """(可建節點, 範本需要 GPU, 範本所在節點)，快取 60 秒。"""
    now = time.monotonic()
    with _template_nodes_cache_lock:
        cached = _template_nodes_cache.get(cache_key)
        if cached and (now - cached[0]) < _TEMPLATE_NODES_CACHE_TTL_SECONDS:
            return (
                set(cached[1]) if cached[1] is not None else None,
                cached[2],
                cached[3],
            )

    allowed: set[str] | None
    needs_gpu = False
    source_node: str | None = None
    try:
        if cache_key[0] == "lxc":
            node_map = proxmox_service.get_lxc_template_node_map()
            # 整張映射為空多半是所有節點查詢都失敗，視同不受限
            allowed = node_map.get(cache_key[1], set()) if node_map else None
            needs_gpu = _template_needs_gpu(cache_key[1])
        else:
            # 範本克隆：平台範本一律 full clone，可以落在範本所屬連線的任何
            # 節點；範本節點以外只能放共享儲存，由 build_plan 把關
            try:
                if cache_key[0] == "lxc_clone":
                    source = proxmox_service.find_resource(int(cache_key[1]))
                else:
                    source = proxmox_service.find_vm_template(int(cache_key[1]))
            except NotFoundError:
                allowed = set()
                source = None
            else:
                source_node = str(source.get("node") or "") or None
                allowed = _connection_nodes_of(source_node or "")
            needs_gpu = _template_needs_gpu(str((source or {}).get("name") or ""))
    except Exception as exc:
        logger.warning(
            "Unable to resolve template nodes for %s %s: %s",
            cache_key[0],
            cache_key[1],
            exc,
        )
        allowed = None
        needs_gpu = False
        source_node = None

    with _template_nodes_cache_lock:
        _template_nodes_cache[cache_key] = (
            time.monotonic(),
            set(allowed) if allowed is not None else None,
            needs_gpu,
            source_node,
        )
    return allowed, needs_gpu, source_node


def template_source_node(request: PlacementRequest) -> str | None:
    """範本克隆的範本所在節點；不是範本克隆、或查不到時回 None。"""
    cache_key = _template_cache_key(request)
    if cache_key is None or cache_key[0] == "lxc":
        return None
    return _template_node_info(cache_key)[2]


def allowed_template_nodes_for_request(request: PlacementRequest) -> set[str] | None:
    """模板決定的候選節點白名單；None = 不受模板限制。

    - LXC + ostemplate：只有 iso_storage 看得到該 vztmpl 的節點可選。
    - 範本克隆（LXC 與 VM 的 template_vmid）：clone 不可跨連線，限制在範本
      所屬連線的節點；範本已不存在時回空集合（無可行節點，讓 placement 明確
      失敗）。範本節點以外的節點只能用共享儲存（見 ``build_plan``）。
    - 名稱標記 -GPU 的模板且未指定 GPU mapping 時，再縮限到有 GPU 的
      節點（有指定 mapping 時交由 allowed_gpu_nodes 過濾，不重複處理）。
    - PVE 查詢異常時回 None（寧可放行讓後續建立報錯，也不因暫時性
      故障把整個排程判成不可行）。
    """
    cache_key = _template_cache_key(request)
    if cache_key is None:
        return None

    allowed, needs_gpu, _source_node = _template_node_info(cache_key)

    if needs_gpu and not str(request.gpu_mapping_id or "").strip():
        try:
            gpu_nodes = _gpu_capable_nodes()
        except Exception as exc:
            logger.warning("Unable to resolve GPU-capable nodes: %s", exc)
            gpu_nodes = None
        if gpu_nodes is not None:
            allowed = gpu_nodes if allowed is None else (allowed & gpu_nodes)

    return set(allowed) if allowed is not None else None


def reserve_request_on_capacities(
    *,
    node_capacities: list[NodeCapacity],
    db_request: VMRequest,
    node_name: str,
    request_capacity_tuple_fn,
    refresh_node_candidate_fn,
) -> None:
    node = next((item for item in node_capacities if item.node == node_name), None)
    if node is None:
        raise ValueError(f"Target node {node_name} not found in capacity list")

    cpu_cores, memory_bytes, _disk_bytes = request_capacity_tuple_fn(db_request)
    node.allocatable_cpu_cores = max(round(node.allocatable_cpu_cores - cpu_cores, 2), 0.0)
    node.allocatable_memory_bytes = max(node.allocatable_memory_bytes - memory_bytes, 0)
    # 節點層不扣磁碟：節點的 allocatable_disk_bytes 是 PVE 主機的 root fs，
    # 客體磁碟只記在受管儲存區（見 node_disk_bytes_for_capacity）。
    node.running_resources = int(node.running_resources) + 1
    node.allocatable_gpu_slots = max(
        int(node.allocatable_gpu_slots) - request_gpu_slots(db_request), 0
    )
    refresh_node_candidate_fn(node)


def window_checkpoints(
    *,
    start_at: datetime,
    end_at: datetime,
    reserved_requests: list[VMRequest],
    normalize_datetime_fn,
) -> list[datetime]:
    """時段內需要檢查容量的時間點：start_at 加上時段內每筆預約的開始時間。

    某個時間點 t 的佔用只取決於當下生效的預約（reserved_start <= t < reserved_end）。
    生效集合只在預約開始時變大、結束時變小，所以 [start_at, end_at) 內佔用
    最高的時刻一定落在 start_at 或某筆預約的開始時間：任一時刻的生效集合，
    都包含在它之前最近的那個開始點（或 start_at）的生效集合裡。只檢查這些點
    就涵蓋整段時段（含不在整點的重疊，例如 10:30–10:45 的預約），成本只跟
    預約筆數有關、不跟時段長度成正比。GPU 槽與 CPU／記憶體／磁碟走同一組點。
    """
    if end_at <= start_at:
        return [start_at]
    points: set[datetime] = set()
    for reserved in reserved_requests:
        reserved_start = normalize_datetime_fn(getattr(reserved, "start_at", None))
        if reserved_start is None:
            continue
        if start_at < reserved_start < end_at:
            points.add(reserved_start)
    return [start_at] + sorted(points)


def apply_reserved_requests_to_capacities(
    *,
    baseline_capacities,
    reserved_requests: list[VMRequest],
    at_time: datetime,
    normalize_datetime_fn,
    request_capacity_tuple_fn,
):
    adjusted = [item.model_copy(deep=True) for item in baseline_capacities]
    by_node = {item.node: item for item in adjusted}

    for reserved in reserved_requests:
        # 已經建出機器的申請不再重複扣：它的 CPU／記憶體／磁碟／GPU 佔用
        # 已經反映在節點即時用量（baseline 由 PVE 現況算出），再扣一次
        # 等於同一台機器被算兩份，節點會提早被判成放不下。
        if getattr(reserved, "vmid", None) is not None:
            continue
        reserved_start = normalize_datetime_fn(reserved.start_at)
        reserved_end = normalize_datetime_fn(reserved.end_at)
        assigned_node = str(reserved.assigned_node or "")
        if not reserved_start or not assigned_node:
            continue
        # 沒有結束時間（無期限）的預約從開始時間起一直佔著
        if at_time < reserved_start:
            continue
        if reserved_end is not None and at_time >= reserved_end:
            continue

        node = by_node.get(assigned_node)
        if not node:
            continue

        reserved_cpu, reserved_memory, _reserved_disk = request_capacity_tuple_fn(
            reserved
        )
        node.allocatable_cpu_cores = max(node.allocatable_cpu_cores - reserved_cpu, 0.0)
        node.allocatable_memory_bytes = max(node.allocatable_memory_bytes - reserved_memory, 0)
        # 節點層不扣磁碟：節點的 allocatable_disk_bytes 是 PVE 主機的 root fs，
        # 客體磁碟只記在受管儲存區（見 node_disk_bytes_for_capacity）。扣到
        # 節點層會把磁碟占比算到 1.0，選點因此避開較空的節點。
        # 每筆生效的預約都是一台將來的機器，要算進 guest 數量上限：
        # 只扣 CPU／記憶體的話，同時段的預留再多，核准時都看不到上限。
        node.running_resources = int(node.running_resources) + 1
        node.allocatable_gpu_slots = max(
            int(node.allocatable_gpu_slots) - request_gpu_slots(reserved), 0
        )
        refresh_node_candidate(node)

    return adjusted


def _gpu_reservations_at(
    checkpoint: datetime,
    *,
    mapping_id: str,
    reserved_requests: list,
    exclude_request_id: Any = None,
) -> list:
    """在 ``checkpoint`` 當下生效的未建機同 mapping 預留。

    已建機器的佔用已在 PVE 用量裡，不重複扣；沒有結束時間的預約從開始
    時間起一直生效。呼叫端傳入的清單要先排除自己（或靠 ``exclude_request_id``
    在這裡排除）。
    """
    effective: list = []
    for reserved in reserved_requests or []:
        if getattr(reserved, "vmid", None) is not None:
            continue
        if str(getattr(reserved, "gpu_mapping_id", "") or "").strip() != mapping_id:
            continue
        if exclude_request_id is not None and getattr(reserved, "id", None) == exclude_request_id:
            continue
        reserved_start = normalize_datetime(getattr(reserved, "start_at", None))
        if reserved_start is None or checkpoint < reserved_start:
            continue
        reserved_end = normalize_datetime(getattr(reserved, "end_at", None))
        if reserved_end is not None and checkpoint >= reserved_end:
            continue
        effective.append(reserved)
    return effective


def _gpu_free_for_reservations(
    *,
    session: Session,
    request: PlacementRequest,
    node_names: list[str],
    effective: list,
) -> dict[str, int]:
    """指定 mapping（與 vGPU 規格）在各節點的剩餘名額，逐 mapping 計算。

    ``allocatable_gpu_slots`` 是節點上所有 mapping 的總和，同一張卡已滿時
    總額還剩別張卡的名額也會通過。逐 mapping 的剩餘要扣掉 PVE 已用、
    檢查點當下生效的同 mapping 預留與顯卡調整預留，沿用
    ``gpu_assignment_service.free_slots_by_node``（傳入 ``effective``，不查
    資料庫）。``free_slots_by_node`` 一次就回傳所在連線的所有節點，結果裡
    已有的節點不再重查，不同連線的節點仍各查一次。查詢失敗例外往上拋，
    不可當成沒有用量。
    """
    mapping_id = str(request.gpu_mapping_id or "").strip()
    profile = _request_gpu_mdev_profile(request)
    window = _request_gpu_window(request) or (datetime.now(UTC), datetime.now(UTC))
    free: dict[str, int] = {}
    covered: set[str] = set()
    for node in dict.fromkeys(node_names):
        if node in covered:
            continue
        result = gpu_assignment_service.free_slots_by_node(
            mapping_id,
            session=session,
            node=node,
            vmid=-1,
            window=window,
            exclude_vm_request_id=getattr(request, "vm_request_id", None),
            mdev_profile=profile,
            unbuilt_requests=effective,
        )
        free.update(result)
        covered.update(result)
    return free


def gpu_free_at_checkpoint(
    *,
    session: Session | None,
    request: PlacementRequest,
    node_names: list[str],
    checkpoint: datetime,
    reserved_requests: list | None,
) -> dict[str, int] | None:
    """``checkpoint`` 當下指定 mapping 在各節點的剩餘名額；沒有時段資訊或
    沒有 session 時回 None（維持原本的總量檢查）。"""
    mapping_id = str(request.gpu_mapping_id or "").strip()
    if not mapping_id or request.gpu_required <= 0 or session is None:
        return None
    effective = _gpu_reservations_at(
        checkpoint,
        mapping_id=mapping_id,
        reserved_requests=reserved_requests or [],
        exclude_request_id=getattr(request, "vm_request_id", None),
    )
    return _gpu_free_for_reservations(
        session=session,
        request=request,
        node_names=node_names,
        effective=effective,
    )


def gpu_free_by_node_over_window(
    *,
    session: Session | None,
    request: PlacementRequest,
    node_names: list[str],
    reserved_requests: list | None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> dict[str, int] | None:
    """整個時段內各檢查點指定 mapping 剩餘名額的逐節點最小值。

    只算每個檢查點當下生效的預留，不把整段時段所有重疊的預約加總：前後
    不重疊的兩筆預約在任何時刻只佔一個名額。``reserved_requests`` 是呼叫端
    已查好的重疊預留清單；沒有時段或沒有 session 時回 None。
    """
    if session is None:
        return None
    window = (start_at, end_at) if start_at and end_at else _request_gpu_window(request)
    if window is None:
        return None
    mapping_id = str(request.gpu_mapping_id or "").strip()
    if not mapping_id or request.gpu_required <= 0:
        return None
    checkpoints = window_checkpoints(
        start_at=window[0],
        end_at=window[1],
        reserved_requests=reserved_requests or [],
        normalize_datetime_fn=normalize_datetime,
    )
    worst: dict[str, int] | None = None
    cache: dict[tuple[str, ...], dict[str, int]] = {}
    for checkpoint in checkpoints:
        effective = _gpu_reservations_at(
            checkpoint,
            mapping_id=mapping_id,
            reserved_requests=reserved_requests or [],
            exclude_request_id=getattr(request, "vm_request_id", None),
        )
        key = tuple(sorted(str(getattr(item, "id", "")) for item in effective))
        if key not in cache:
            cache[key] = _gpu_free_for_reservations(
                session=session,
                request=request,
                node_names=node_names,
                effective=effective,
            )
        free = cache[key]
        if worst is None:
            worst = {node: int(free.get(node, 0)) for node in node_names}
        else:
            for node in node_names:
                worst[node] = min(worst[node], int(free.get(node, 0)))
    return worst


def build_plan(
    *,
    session: Session,
    request: PlacementRequest,
    node_capacities: list[NodeCapacity],
    effective_resource_type: ResourceType,
    resource_type_reason: str,
    placement_strategy: str | None = None,
    node_priorities: dict[str, int] | None = None,
    current_node: str | None = None,
    build_storage_pool_state_fn,
    get_placement_tuning_fn,
    get_overcommit_ratios_fn,
    get_node_priorities_fn,
    placement_sort_key_fn,
    gpu_free_by_node: dict[str, int] | None = None,
) -> PlacementPlan:
    strategy = placement_strategy or placement_policy.get_placement_strategy(session)
    priorities = node_priorities or get_node_priorities_fn(session)
    tuning = get_placement_tuning_fn(session=session)
    working_nodes = [item.model_copy(deep=True) for item in node_capacities]
    storage_pools_by_node, has_managed_storage = build_storage_pool_state_fn(
        session=session,
        node_names=[item.node for item in working_nodes],
    )
    _, disk_overcommit_ratio = get_overcommit_ratios_fn(session)
    required_cpu = placement_advisor.effective_cpu_cores(request, effective_resource_type)
    required_memory = placement_advisor.effective_memory_bytes(request, effective_resource_type)
    required_disk = request.disk_gb * GIB
    node_disk_bytes = node_disk_bytes_for_capacity(
        disk_bytes=required_disk,
        has_managed_storage=has_managed_storage,
    )
    allowed_gpu_nodes = allowed_gpu_nodes_for_request(request)
    allowed_nodes = allowed_template_nodes_for_request(request)
    # 範本 clone 到範本節點以外的節點時，PVE 只接受共享儲存當目標
    clone_source_node = template_source_node(request)
    allowed_affinity_nodes = allowed_affinity_nodes_for_request(
        session=session, request=request
    )
    # 逐 mapping 的剩餘名額，由呼叫端依檢查點算好傳入（None = 只看總量）。
    # 多台機器要放進同一個 plan 時，每放一台就要扣一次這裡的餘數。
    gpu_free_remaining = (
        dict(gpu_free_by_node) if gpu_free_by_node is not None else None
    )
    placements: dict[str, int] = {item.node: 0 for item in working_nodes}
    remaining = request.instance_count

    while remaining > 0:
        candidates: list[tuple[NodeCapacity, StorageSelection | None]] = []
        for item in working_nodes:
            if gpu_free_remaining is not None and (
                gpu_free_remaining.get(item.node, 0) < request.gpu_required
            ):
                continue
            if not node_can_host_request(
                item,
                cores=required_cpu,
                memory_bytes=required_memory,
                disk_bytes=required_disk,
                gpu_required=request.gpu_required,
                has_managed_storage=has_managed_storage,
                allowed_gpu_nodes=allowed_gpu_nodes,
                allowed_nodes=allowed_nodes,
                allowed_affinity_nodes=allowed_affinity_nodes,
            ):
                continue
            storage_selection: StorageSelection | None = None
            if has_managed_storage:
                pools = storage_pools_by_node.get(item.node, [])
                if clone_source_node and item.node != clone_source_node:
                    pools = [pool for pool in pools if pool.is_shared]
                storage_selection = select_best_storage_for_request(
                    storage_pools=pools,
                    resource_type=str(request.resource_type),
                    disk_gb=int(request.disk_gb),
                    disk_overcommit_ratio=disk_overcommit_ratio,
                    tuning=tuning,
                )
                if storage_selection is None:
                    continue
            candidates.append((item, storage_selection))
        if not candidates:
            break

        chosen, chosen_storage = min(
            candidates,
            key=lambda candidate: placement_sort_key_fn(
                candidate[0],
                placements=placements,
                priorities=priorities,
                strategy=strategy,
                cores=required_cpu,
                memory_bytes=required_memory,
                disk_bytes=node_disk_bytes,
                storage_selection=candidate[1],
                tuning=tuning,
                current_node=current_node,
            ),
        )
        placements[chosen.node] += 1
        chosen.allocatable_cpu_cores = max(chosen.allocatable_cpu_cores - required_cpu, 0.0)
        chosen.allocatable_memory_bytes = max(chosen.allocatable_memory_bytes - required_memory, 0)
        chosen.allocatable_disk_bytes = max(chosen.allocatable_disk_bytes - node_disk_bytes, 0)
        chosen.running_resources += 1
        chosen.allocatable_gpu_slots = max(
            int(chosen.allocatable_gpu_slots) - request.gpu_required, 0
        )
        if gpu_free_remaining is not None:
            gpu_free_remaining[chosen.node] = max(
                gpu_free_remaining.get(chosen.node, 0) - request.gpu_required, 0
            )
        refresh_node_candidate(chosen)
        if chosen_storage is not None:
            reserve_storage_pool(
                selection=chosen_storage,
                disk_gb=int(request.disk_gb),
                disk_overcommit_ratio=disk_overcommit_ratio,
            )
        remaining -= 1

    assigned = request.instance_count - remaining
    placement_decisions = [
        PlacementDecision(
            node=item.node,
            instance_count=placements[item.node],
            cpu_cores_reserved=round(placements[item.node] * required_cpu, 2),
            memory_bytes_reserved=placements[item.node] * required_memory,
            disk_bytes_reserved=placements[item.node] * required_disk,
            remaining_cpu_cores=round(item.allocatable_cpu_cores, 2),
            remaining_memory_bytes=item.allocatable_memory_bytes,
            remaining_disk_bytes=item.allocatable_disk_bytes,
        )
        for item in working_nodes
        if placements[item.node] > 0
    ]
    placement_decisions.sort(key=lambda item: (-item.instance_count, item.node))

    warnings = placement_advisor.build_warnings(
        node_capacities=node_capacities,
        request=request,
        effective_resource_type=effective_resource_type,
        remaining=remaining,
    )
    if not has_managed_storage:
        warnings.append(
            "No managed storage pool is registered, so disk capacity was not "
            "evaluated for this placement."
        )

    return PlacementPlan(
        feasible=remaining == 0,
        requested_resource_type=request.resource_type,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        assigned_instances=assigned,
        unassigned_instances=remaining,
        recommended_node=placement_decisions[0].node if placement_decisions else None,
        summary=placement_advisor.build_summary_text(
            request=request,
            placement_decisions=placement_decisions,
            effective_resource_type=effective_resource_type,
            assigned=assigned,
            remaining=remaining,
        ),
        rationale=placement_advisor.build_rationale(
            request=request,
            placement_decisions=placement_decisions,
            effective_resource_type=effective_resource_type,
            node_capacities=node_capacities,
        ),
        warnings=warnings,
        placements=placement_decisions,
        candidate_nodes=node_capacities,
    )


def placement_sort_key(
    node: NodeCapacity,
    *,
    placements: dict[str, int],
    priorities: dict[str, int],
    strategy: str,
    cores: float,
    memory_bytes: int,
    disk_bytes: int,
    storage_selection: StorageSelection | None = None,
    tuning: PlacementTuning | None = None,
    current_node: str | None = None,
) -> tuple:
    tuning = tuning or PlacementTuning(
        reassignment_cost=0.15,
        peak_cpu_margin=1.1,
        peak_memory_margin=1.05,
        loadavg_warn_per_core=0.8,
        loadavg_max_per_core=1.5,
        loadavg_penalty_weight=0.9,
        disk_contention_warn_share=0.7,
        disk_contention_high_share=0.9,
        disk_penalty_weight=0.75,
    )
    projected_cpu_share = placement_scorer.projected_share(
        used=max(node.total_cpu_cores - node.allocatable_cpu_cores, 0.0) + cores,
        total=max(node.total_cpu_cores, 1.0),
    )
    projected_memory_share = placement_scorer.projected_share(
        used=max(node.total_memory_bytes - node.allocatable_memory_bytes, 0) + memory_bytes,
        total=max(node.total_memory_bytes, 1),
    )
    projected_disk_share = placement_scorer.projected_share(
        used=max(node.total_disk_bytes - node.allocatable_disk_bytes, 0) + disk_bytes,
        total=max(node.total_disk_bytes, 1),
    )
    w_cpu = tuning.resource_weight_cpu
    w_mem = tuning.resource_weight_memory
    w_disk = tuning.resource_weight_disk
    weighted_shares = [
        projected_cpu_share * w_cpu,
        projected_memory_share * w_mem,
        projected_disk_share * w_disk,
    ]
    dominant_share = max(weighted_shares)
    weight_sum = w_cpu + w_mem + w_disk
    average_share = sum(weighted_shares) / max(weight_sum, 0.01)
    peak_penalty = placement_scorer.peak_penalty(
        projected_cpu_share=placement_scorer.projected_share(
            used=max(node.total_cpu_cores - node.allocatable_cpu_cores, 0.0)
            + (cores * tuning.peak_cpu_margin),
            total=max(node.total_cpu_cores, 1.0),
        ),
        projected_memory_share=placement_scorer.projected_share(
            used=max(node.total_memory_bytes - node.allocatable_memory_bytes, 0)
            + int(memory_bytes * tuning.peak_memory_margin),
            total=max(node.total_memory_bytes, 1),
        ),
        tuning=tuning,
    )
    loadavg_penalty = placement_scorer.loadavg_penalty(
        placement_scorer.reference_loadavg_per_core(node),
        tuning=tuning,
    )
    cpu_contention = placement_scorer.cpu_contention_penalty(projected_cpu_share, tuning=tuning)
    cpu_contention_score = cpu_contention * tuning.cpu_contention_weight
    memory_overflow_penalty = (
        tuning.memory_overflow_weight if projected_memory_share > 1.0 + 1e-9 else 0.0
    )
    reassignment_penalty = tuning.reassignment_cost if current_node and current_node != node.node else 0.0
    disk_penalty = (
        storage_selection.contention_penalty * tuning.disk_penalty_weight
        if storage_selection is not None
        else 0.0
    )
    total_score = (
        dominant_share
        + peak_penalty
        + cpu_contention_score
        + memory_overflow_penalty
        + (loadavg_penalty * tuning.loadavg_penalty_weight)
        + reassignment_penalty
        + disk_penalty
    )
    placement_count = placements.get(node.node, 0)
    storage_speed_rank = storage_selection.speed_rank if storage_selection is not None else 99
    storage_user_priority = storage_selection.user_priority if storage_selection is not None else 99
    storage_projected_share = storage_selection.projected_share if storage_selection is not None else 1.0
    return (
        total_score,
        dominant_share,
        average_share,
        priorities.get(node.node, 5),
        placement_count,
        projected_cpu_share,
        storage_speed_rank,
        storage_user_priority,
        storage_projected_share,
        node.node,
    )


def to_placement_request(db_request: VMRequest) -> PlacementRequest:
    disk_gb = request_disk_gb(
        resource_type=db_request.resource_type,
        disk_size=db_request.disk_size,
        rootfs_size=db_request.rootfs_size,
    )
    # LXC 帶 template_id 時走克隆路徑：不帶 ostemplate 約束，改以 template_vmid
    # 表示「必須落在範本所在節點」（linked clone 不能離開它，建機端也會強制
    # 覆寫成範本節點）。不帶這個約束的話，placement 會選出一個之後被覆寫掉的
    # 節點，群組 affinity 與容量計算都會跟著失準。
    ostemplate = (
        getattr(db_request, "ostemplate", None)
        if db_request.resource_type == "lxc"
        and not getattr(db_request, "template_id", None)
        else None
    )
    template_vmid = getattr(db_request, "template_id", None)
    window_start, window_end = occupancy_window(
        getattr(db_request, "start_at", None),
        getattr(db_request, "end_at", None),
    )
    return PlacementRequest(
        resource_type=db_request.resource_type,
        cpu_cores=int(db_request.cores or 1),
        memory_mb=int(db_request.memory or 512),
        disk_gb=disk_gb,
        instance_count=1,
        gpu_required=1 if bool(getattr(db_request, "gpu_mapping_id", None)) else 0,
        gpu_mapping_id=getattr(db_request, "gpu_mapping_id", None),
        ostemplate=ostemplate,
        template_vmid=template_vmid,
        placement_group_id=getattr(db_request, "placement_group_id", None),
        gpu_mdev_profile=getattr(db_request, "gpu_mdev_profile", None),
        vm_request_id=getattr(db_request, "id", None),
        window_start=window_start,
        window_end=window_end,
    )
