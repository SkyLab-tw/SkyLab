"""這台機器能不能整台搬到另一個節點：搬不動的原因、目標節點放磁碟的儲存、機器是不是正忙（只讀 PVE 與資料庫）。"""

# 單向相依：gpu_change_planner、gpu_change_runner 匯入這裡，這裡不可匯入它們
# （也不可匯入 spec_change_service）。gpu_change_guard 不匯入這裡，也不可以匯入
# （它只依賴 repository）。

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Collection, Mapping
from typing import Any

from sqlmodel import Session, select

from app.core.i18n import t
from app.domain.placement import storage as placement_storage
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import BadRequestError, NotFoundError
from app.infrastructure.proxmox import get_proxmox_settings_for_node
from app.infrastructure.proxmox import operations as proxmox_service
from app.models import SpecChangeRequest, TrashedBackup
from app.repositories import mining as mining_repo
from app.repositories import proxmox_storage as proxmox_storage_repo
from app.repositories import spec_change_request as spec_change_repo
from app.services.proxmox import gpu_assignment_service
from app.services.proxmox.gpu_assignment_service import MachineFootprint
from app.services.resource import backup_service, deletion_service
from app.services.vm import pending_capacity, placement_service, placement_support

logger = logging.getLogger(__name__)

MIB = 1024**2
# PVE 離線搬移時會擋下的本機裝置設定鍵（見 _local_devices_detail）
_LOCAL_DEVICE_RE = re.compile(r"(?:usb|hostpci|serial|parallel|virtiofs)\d+")
_LOCAL_DEVICE_NAMES = frozenset({"hostusb", "hostpci", "ivshmem"})


def machine_busy(session: Session, vmid: int) -> bool:
    """這台有排隊中／執行中的刪除、重置、備份或還原（它們的任務內容把節點寫死了）。"""
    if deletion_service.list_active_for_vmids(session=session, vmids=[vmid]):
        return True
    return backup_service._has_active_machine_task(session, vmid)


# ---------------------------------------------------------------------------
# 搬不動的原因
# ---------------------------------------------------------------------------


def move_blockers(
    session: Session,
    *,
    vmid: int,
    source_node: str,
    target_node: str,
    exclude_request_id: uuid.UUID | None = None,
    storage_sink: dict[str, str | None] | None = None,
) -> list[str]:
    """把機器從 ``source_node`` 整台搬到 ``target_node`` 會被擋下的原因（在地化）。

    依序檢查、全部收集；空清單＝搬得動。讀不到這台的設定或足跡時讓例外往上拋。
    ``exclude_request_id`` 那張顯卡調整自己的預留不算進目標節點的帳本。
    目標節點不在叢集清單或不是 online 時，容量那一則就是最後一個原因：之後的儲存、
    備份與 PVE 預檢都不再檢查（不對它發任何 PVE 請求），前面已收集的原因照舊回傳。
    目標節點的儲存一時讀不到時記 ERROR 並當成放不下，不讓一個壞掉的候選中斷
    整次挑節點。本機磁碟要放到不同名稱的儲存（分在多個本機儲存時一定有）、而這台
    有備份時也擋下：備份記的是原本的儲存名稱，搬過去之後還原不了。
    """
    reasons: list[str] = []
    backups = _BackupLookup(session, vmid=vmid, node=source_node)
    config = proxmox_service.get_config(source_node, vmid, "qemu")
    if gpu_assignment_service.has_foreign_passthrough(config):
        reasons.append(t("gpu_change.move_blocked_passthrough"))
    if mining_repo.has_open_incident(session=session, vmid=vmid):
        reasons.append(t("gpu_change.move_blocked_mining"))
    if machine_busy(session, vmid):
        reasons.append(t("gpu_change.move_blocked_busy"))
    if _backups_stay_behind(session, backups=backups):
        reasons.append(t("gpu_change.move_blocked_local_backups"))
    capacity = _online_target_capacity(
        session, target_node=target_node, exclude_request_id=exclude_request_id
    )
    if capacity is None:
        reasons.append(t("gpu_change.move_blocked_capacity", node=target_node))
        return reasons
    footprint = gpu_assignment_service.machine_footprint(
        source_node, vmid, session=session
    )
    if not _fits(capacity, footprint):
        reasons.append(t("gpu_change.move_blocked_capacity", node=target_node))
    try:
        storage = pick_target_storage(
            session, footprint=footprint, target_node=target_node
        )
        _ensure_target_storage_capacity(
            session,
            footprint=footprint,
            target_node=target_node,
            storage=storage,
            exclude_request_id=exclude_request_id,
        )
        if storage_sink is not None:
            # 空字串代表「已確認不需要本機磁碟」；NULL 只留給舊資料或尚未選定的紀錄。
            storage_sink[target_node] = storage if footprint.local_storages else ""
    except BadRequestError:
        reasons.append(t("gpu_change.move_blocked_storage", node=target_node))
    except Exception as exc:
        logger.error(
            "Checking storage for moving VM %s to %s failed; "
            "treating it as having no room: %s",
            vmid,
            target_node,
            exc,
            exc_info=True,
        )
        reasons.append(t("gpu_change.move_blocked_storage", node=target_node))
    else:
        # 磁碟全在共用儲存（None），或本機磁碟只在一個儲存、放到同名儲存時，備份
        # 還原得回來；分在多個儲存時一定有磁碟換了名稱
        if (
            storage is not None
            and footprint.local_storages != {storage}
            and backups.has_any()
        ):
            reasons.append(
                t("gpu_change.move_blocked_backup_storage", node=target_node)
            )
    detail = _pve_precheck_detail(
        source_node, vmid, target_node, config=config, footprint=footprint
    )
    if detail is not None:
        reasons.append(
            t("gpu_change.move_blocked_pve", node=target_node, detail=detail)
        )
    return reasons


def _is_shared_storage(session: Session, *, node: str, storage: str) -> bool:
    """``proxmox_storages`` 裡這個節點的這個儲存是不是共用；查不到的當成不共用。"""
    return any(
        row.node_name == node and row.storage == storage and row.is_shared
        for row in proxmox_storage_repo.get_all_storages(session)
    )


class _BackupLookup:
    """這台機器有沒有備份，一次 ``move_blockers`` 只查一次。

    備份儲存是機器所在連線設定的 ``backup_storage``；沒設就不會有平台建的備份。
    """

    def __init__(self, session: Session, *, vmid: int, node: str) -> None:
        self.session = session
        self.vmid = vmid
        self.node = node
        self.storage = (
            get_proxmox_settings_for_node(node).backup_storage or ""
        ).strip()
        self._has: bool | None = None

    def has_any(self) -> bool:
        if self._has is None:
            self._has = bool(self.storage) and _has_backups(
                self.session, vmid=self.vmid, node=self.node, storage=self.storage
            )
        return self._has


def _has_backups(session: Session, *, vmid: int, node: str, storage: str) -> bool:
    """這台在備份儲存 ``storage`` 上有備份（含資源回收桶裡的）。

    備份清單讀不到時記 ERROR 並當成有備份：確認不了就不搬。
    """
    # trashed_backups 不受回收桶的自動過濾影響；回收桶裡的備份檔還留在儲存上
    trashed = session.exec(
        select(TrashedBackup.id).where(TrashedBackup.resource_vmid == vmid).limit(1)
    ).first()
    if trashed is not None:
        return True
    try:
        return bool(proxmox_service.list_backups(node, storage, vmid))
    except Exception as exc:
        logger.error(
            "Listing backups of VM %s on %s storage %s failed; "
            "treating it as having backups: %s",
            vmid,
            node,
            storage,
            exc,
            exc_info=True,
        )
        return True


def _backups_stay_behind(session: Session, *, backups: _BackupLookup) -> bool:
    """連線的備份儲存不是共用、而且這台有備份（含資源回收桶裡的）。

    搬走後舊備份會讀不到，回收桶到期清理也會誤判檔案已不存在。沒設備份儲存就
    不會有平台建的備份。備份清單讀不到時記 ERROR 並當成有備份：確認不了就不搬。
    """
    if not backups.storage or _is_shared_storage(
        session, node=backups.node, storage=backups.storage
    ):
        return False
    return backups.has_any()


def _online_target_capacity(
    session: Session,
    *,
    target_node: str,
    exclude_request_id: uuid.UUID | None,
) -> NodeCapacity | None:
    """目標節點扣掉各本帳本之後的容量；節點不在叢集清單或不是 online 時回 None。

    帳本和規格調整的節點檢查同一套：班級預留、未建機的申請、已核准的規格調整
    與顯卡調整（這張單自己的除外）。
    """
    nodes, resources = placement_support.load_cluster_state()
    cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    capacities = placement_support.build_live_node_capacities(
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=cpu_ratio,
        disk_overcommit_ratio=disk_ratio,
        memory_overcommit_ratio=placement_service.get_memory_overcommit_ratio(session),
    )
    pending_capacity.subtract_from_capacities(
        capacities,
        pending_capacity.gpu_move_capacity_ledger(
            session, exclude_request_id=exclude_request_id
        ),
    )
    capacity = next((item for item in capacities if item.node == target_node), None)
    if capacity is None or capacity.status != "online":
        return None
    return capacity


def _fits(capacity: NodeCapacity, footprint: MachineFootprint) -> bool:
    """CPU 與記憶體放不放得下整台機器。"""
    return (
        capacity.allocatable_cpu_cores >= footprint.cores
        and capacity.allocatable_memory_bytes >= footprint.memory_mb * MIB
    )


def _require_known_move_footprint(
    footprint: MachineFootprint, *, target_node: str
) -> None:
    if not getattr(footprint, "local_disk_known", True):
        raise BadRequestError(t("gpu_change.move_blocked_storage", node=target_node))


def _ensure_target_storage_capacity(
    session: Session,
    *,
    footprint: MachineFootprint,
    target_node: str,
    storage: str | None,
    exclude_request_id: uuid.UUID | None,
    exclude_request_ids: Collection[uuid.UUID] = (),
    disk_gb_overrides: Mapping[uuid.UUID, int] | None = None,
) -> None:
    """用現有 storage ledger 再檢查選定的目標儲存區。

    ``pick_target_storage`` 只看目前的 PVE 容量；這裡再把其他已核准、還沒
    建出來／套用的機器先放進同一個 ledger。自己的申請單排除，避免把自己的
    預留當成另一台機器。``exclude_request_ids`` 可再排除正在重新驗證的
    request；``disk_gb_overrides`` 可帶入 backfill 已讀取的 exact footprint。
    這裡一律要求 storage ledger 的 moving row 使用 exact footprint，讀不到時
    以 ``CapacityError`` fail closed，不退回近似的 cluster ``maxdisk``。
    沒有受管 storage 紀錄時回 ``None``，保留既有 PVE
    檢查行為，不把未知容量當成已確認不足。approval／apply 與 runner 的
    ``_prepare_move`` 會持有 allocation transaction lock；read-only preview
    不持有鎖，只做容量試算。
    """
    if storage is None:
        return
    _require_known_move_footprint(footprint, target_node=target_node)
    required_gb = max(footprint.local_disk_gb, 1)
    _cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    room = pending_capacity.storage_room_gb(
        session,
        node=target_node,
        storage=storage,
        machines=pending_capacity.gpu_move_capacity_ledger(
            session,
            exclude_request_id=exclude_request_id,
            exclude_request_ids=exclude_request_ids,
            disk_gb_overrides=disk_gb_overrides,
            exact_disk_gb=True,
        ),
        disk_overcommit_ratio=disk_ratio,
        tuning=placement_service.get_placement_tuning(session=session),
        require_exact_gpu_move_disk=True,
    )
    if room is not None and room + 1e-9 < required_gb:
        raise BadRequestError(t("gpu_change.move_blocked_storage", node=target_node))


def backfill_gpu_move_storage_requests(
    session: Session, *, exclude_request_id: uuid.UUID | None = None
) -> None:
    """Backfill and capacity-check approved GPU moves atomically.

    The caller holds the allocation transaction. Selection is deliberately
    completed for every legacy row before any ledger check: while another row
    is still NULL, that row cannot be used as a meaningful capacity entry.
    Every moving row is then checked against the same ledger, excluding its own
    request and any caller-specified request being revalidated. Exact footprints
    are collected for both newly backfilled and already persisted rows; a
    persisted non-empty pool is never replaced. Any failure propagates so the
    caller rolls back all backfill writes.
    """
    checked: list[tuple[SpecChangeRequest, MachineFootprint, str, str]] = []
    disk_gb_overrides: dict[uuid.UUID, int] = {}
    for request in spec_change_repo.get_approved_unapplied_gpu_requests(
        session=session, exclude_request_id=exclude_request_id
    ):
        if not request.target_node:
            continue
        try:
            resource = proxmox_service.find_resource(request.vmid)
        except NotFoundError:
            # The machine is already gone; pending_gpu_changes will skip it too.
            continue
        source_node = str(resource["node"])
        if request.target_node == source_node:
            continue
        footprint = gpu_assignment_service.machine_footprint(
            source_node, request.vmid, session=session
        )
        _require_known_move_footprint(footprint, target_node=request.target_node)
        # maxdisk 只是近似值，可能只含開機碟。NULL／舊 sentinel 與已持久化
        # 的 row 都要使用這次讀到的 exact footprint，不能只修正新 backfill 的 row。
        disk_gb_overrides[request.id] = max(footprint.local_disk_gb, 1)
        persisted_storage = getattr(request, "target_storage", None)
        if persisted_storage:
            # 非空 pool 是既有預留，不重新選 best storage，也不覆寫它。
            storage = persisted_storage
        else:
            # NULL 是舊資料；空字串則可能是「共用磁碟」 sentinel。兩者都要
            # 依目前 footprint 再確認並持久化實際選擇。
            storage = pick_target_storage(
                session, footprint=footprint, target_node=request.target_node
            )
            selected_storage = storage if footprint.local_storages else ""
            if footprint.local_storages and not selected_storage:
                raise BadRequestError(
                    t("gpu_change.move_blocked_storage", node=request.target_node)
                )
            spec_change_repo.set_spec_change_target_storage(
                session=session,
                request_id=request.id,
                target_storage=selected_storage,
                commit=False,
            )
            storage = selected_storage
        if storage:
            checked.append((request, footprint, request.target_node, storage))

    # 所有 row 都已選好 pool 後再逐筆檢查；persisted row 也在這裡被 exact
    # override 計量，避免它們與新 backfill 的 row 各自低估同一個 pool。
    for request, footprint, target_node, storage in checked:
        excluded_request_ids = {request.id}
        if exclude_request_id is not None:
            excluded_request_ids.add(exclude_request_id)
        _ensure_target_storage_capacity(
            session,
            footprint=footprint,
            target_node=target_node,
            storage=storage,
            exclude_request_id=request.id,
            exclude_request_ids=excluded_request_ids,
            disk_gb_overrides=disk_gb_overrides,
        )


def pick_target_storage(
    session: Session,
    *,
    footprint: MachineFootprint,
    target_node: str,
    required_storage: str | None = None,
) -> str | None:
    """搬到 ``target_node`` 時本機磁碟要放的儲存；磁碟都在共用儲存上時回 None。

    本機 volume 全在同一個儲存、而目標節點有同名而且放得下的受管儲存時用同名的
    （同名通常是同類型；PVE 離線搬移換成不同類型的儲存可能失敗），否則由
    ``select_best_storage_name`` 挑。挑出來的再經 ``resolve_target_storage`` 確認：
    它在指定的儲存不可用時會自己換一個，回來的名稱不同就當成放不下。
    只有 cloud-init、EFI 這類大小捨去成 0 GB 的 volume 時，需求以 1 GB 計（挑儲存
    的函式對 0 GB 一律回「沒有」）。放不下時拋 BadRequestError；讀 PVE 失敗的
    例外原樣往上（套用流程直接呼叫這裡，要看到真正的錯誤）。
    """
    if not footprint.local_storages:
        return None
    _require_known_move_footprint(footprint, target_node=target_node)
    disk_gb = max(footprint.local_disk_gb, 1)
    storage: str | None
    if required_storage:
        # Persisted reservations are validated, never replaced by a best pool.
        storage = required_storage
    else:
        storage = _same_name_storage(
            session, footprint=footprint, target_node=target_node, disk_gb=disk_gb
        ) or placement_service.select_best_storage_name(
            session=session, node_name=target_node, resource_type="vm", disk_gb=disk_gb
        )
    error = t("gpu_change.move_blocked_storage", node=target_node)
    if storage is None:
        raise BadRequestError(error)
    try:
        resolved = proxmox_service.resolve_target_storage(
            target_node, storage, required_content="images"
        )
    except BadRequestError as exc:
        raise BadRequestError(error) from exc
    if resolved != storage:
        raise BadRequestError(error)
    return storage


def _same_name_storage(
    session: Session,
    *,
    footprint: MachineFootprint,
    target_node: str,
    disk_gb: int,
) -> str | None:
    """目標節點上和機器本機 volume 同名、可放 VM 磁碟而且放得下的受管儲存。

    判斷和 ``select_best_storage_name`` 同一套（啟用、active、可放 VM、含超賣的
    剩餘空間），只是候選限定為同名的那一個。volume 分散在多個儲存時不適用。
    """
    if len(footprint.local_storages) != 1:
        return None
    (name,) = footprint.local_storages
    pools_by_node, _has_managed = placement_support.build_storage_pool_state(
        session=session, node_names=[target_node]
    )
    pools = [
        pool for pool in pools_by_node.get(target_node, []) if pool.storage == name
    ]
    if not pools:
        return None
    _cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    selection = placement_storage.select_best_storage_for_request(
        storage_pools=pools,
        resource_type="vm",
        disk_gb=disk_gb,
        disk_overcommit_ratio=disk_ratio,
        tuning=placement_service.get_placement_tuning(session=session),
    )
    return selection.pool.storage if selection else None


def _pve_precheck_detail(
    source_node: str,
    vmid: int,
    target_node: str,
    *,
    config: dict[str, Any],
    footprint: MachineFootprint,
) -> str | None:
    """PVE 搬移預檢（``migrate_precheck``）擋下的內容；None＝PVE 這邊不擋。

    比照 PVE 自己在搬移開始時的檢查寫的，目的是在關機之前就擋下來。判斷依 PVE
    回應的形狀寫成（qemu-server 的 ``migrate_vm_precondition`` 與
    ``QemuMigrate::Helpers::check_local_resources``），要在真的 PVE 上驗證：

    - ``not_allowed_nodes`` 會把**每一個**其他節點都列為 key，可搬的節點值是
      ``{}``，所以「有沒有這個 key」不能當成不允許，要看那一項扣完之後還有沒有
      內容。那一項可能出現的 key：``unavailable_storages``（儲存名稱；只有被停用
      或用 ``nodes`` 限定節點的儲存才會出現）、``unavailable-resources``（mapping
      在該節點不存在的資源，項目是設定鍵如 ``hostpci0``）、
      ``blocking-ha-resources``、``guest-identity-unsupported``。
      扣掉搬移流程本來就會處理的兩種：平台管的顯卡（搬移前先拔掉；設定鍵或
      mapping 名稱都扣）、機器的本機儲存（本機磁碟用 targetstorage 搬到選定的
      儲存）。其他 key 有內容就擋。
    - 最上層的 ``local_resources``（本機資源的設定鍵）裡，離線搬移會失敗的本機
      裝置扣掉 ``mapped-resources`` 與平台管的顯卡後還有剩就擋；``amd-sev`` 這類
      只在開機時才算的項目不看。

    兩個來源都有內容時合成一則（用「; 」接起來）。呼叫本身失敗記 ERROR 並擋下。
    """
    try:
        result = proxmox_service.migrate_precheck(source_node, vmid, target_node)
    except Exception as exc:
        logger.error(
            "PVE migrate precheck of VM %s from %s to %s failed: %s",
            vmid,
            source_node,
            target_node,
            exc,
            exc_info=True,
        )
        return str(exc) or type(exc).__name__
    if not isinstance(result, Mapping):
        return None
    gpus = gpu_assignment_service.parse_vm_gpus(config)
    gpu_keys = {f"hostpci{gpu.slot}" for gpu in gpus}
    parts = [
        part
        for part in (
            _not_allowed_detail(
                result,
                target_node,
                handled_resources=gpu_keys | {gpu.mapping_id for gpu in gpus},
                local_storages=footprint.local_storages,
            ),
            _local_devices_detail(result, gpu_keys=gpu_keys),
        )
        if part
    ]
    return "; ".join(parts) if parts else None


def _without(value: object, drop: Collection[str]) -> object:
    if isinstance(value, (list, tuple)):
        return [item for item in value if str(item) not in drop]
    return value


def _not_allowed_detail(
    result: Mapping[str, Any],
    target_node: str,
    *,
    handled_resources: Collection[str],
    local_storages: Collection[str],
) -> str | None:
    not_allowed = result.get("not_allowed_nodes")
    if not isinstance(not_allowed, Mapping):
        return None
    entry = not_allowed.get(target_node)
    if not isinstance(entry, Mapping):
        return None
    remaining: dict[str, object] = {}
    for key, value in entry.items():
        if key == "unavailable-resources":
            value = _without(value, handled_resources)
        elif key == "unavailable_storages":
            value = _without(value, local_storages)
        if value:
            remaining[str(key)] = value
    return _describe(remaining) if remaining else None


def _local_devices_detail(
    result: Mapping[str, Any], *, gpu_keys: Collection[str]
) -> str | None:
    local = result.get("local_resources")
    if not isinstance(local, list):
        return None
    mapped = result.get("mapped-resources")
    handled = set(gpu_keys) | (
        {str(item) for item in mapped} if isinstance(mapped, list) else set()
    )
    devices = [
        str(item)
        for item in local
        if (_LOCAL_DEVICE_RE.fullmatch(str(item)) or str(item) in _LOCAL_DEVICE_NAMES)
        and str(item) not in handled
    ]
    return _describe({"local_resources": devices}) if devices else None


def _describe(value: object) -> str:
    """PVE 回應的一段排成文字：``key: v1, v2; key2: …``。"""
    if isinstance(value, Mapping):
        return "; ".join(f"{key}: {_describe(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return ", ".join(_describe(item) for item in value)
    return str(value)


__all__ = [
    "machine_busy",
    "move_blockers",
    "pick_target_storage",
]
