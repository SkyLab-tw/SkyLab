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
from app.models import TrashedBackup
from app.repositories import mining as mining_repo
from app.repositories import proxmox_node as proxmox_node_repo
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
# 可掛光碟映像的磁碟設定鍵（見 _has_local_cdrom）
_CDROM_KEY_RE = re.compile(r"(?:ide|sata|scsi)\d+")
# cloud-init 磁碟的 volid 是 ``<儲存>:vm-<vmid>-cloudinit``，目錄型儲存
# （如 local、NFS）會再加副檔名（``.qcow2``、``.raw``）
_CLOUDINIT_VOLID_RE = re.compile(r"vm-\d+-cloudinit(?:\.[A-Za-z0-9]+)?")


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
    if _local_backups_stay_behind(session, backups=backups):
        reasons.append(t("gpu_change.move_blocked_local_backups"))
    if _has_local_cdrom(session, source_node=source_node, config=config):
        reasons.append(t("gpu_change.move_blocked_cdrom"))
    capacity = _online_target_capacity(
        session, target_node=target_node, exclude_request_id=exclude_request_id
    )
    if capacity is None:
        reasons.append(t("gpu_change.move_blocked_capacity", node=target_node))
        return reasons
    # 共用備份儲存要確認目標節點看得到：放在容量確認之後，目標節點不在
    # 叢集清單或不是 online 時不對它發任何 PVE 請求。
    if _shared_backup_storage_unusable(session, backups=backups, target_node=target_node):
        reasons.append(t("gpu_change.move_blocked_local_backups"))
    footprint = gpu_assignment_service.machine_footprint(
        source_node, vmid, session=session
    )
    if not _fits(capacity, footprint):
        reasons.append(t("gpu_change.move_blocked_capacity", node=target_node))
    try:
        storage = pick_target_storage(
            session,
            footprint=footprint,
            target_node=target_node,
            exclude_request_id=exclude_request_id,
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


def _pool_visibility(session: Session) -> tuple[dict[str, int | None], set[tuple[str, str]]]:
    """(節點 → 連線 id, 標成共用的 (節點, 儲存) 集合)，帳本過濾共用。"""
    connection_ids = {
        name: conn_id
        for name, (conn_id, _conn_name) in proxmox_node_repo.get_node_connection_map(
            session
        ).items()
    }
    shared_keys = {
        (row.node_name, row.storage)
        for row in proxmox_storage_repo.get_all_storages(session)
        if row.is_shared
    }
    return connection_ids, shared_keys


def _same_connection(
    connection_ids: dict[str, int | None], *, node_a: str, node_b: str
) -> bool:
    return (
        node_a in connection_ids
        and node_b in connection_ids
        and connection_ids[node_a] == connection_ids[node_b]
    )


def _shared_on_both(
    shared_keys: set[tuple[str, str]], *, node_a: str, node_b: str, storage: str
) -> bool:
    return (node_a, storage) in shared_keys and (node_b, storage) in shared_keys


def _machines_touching_target_node_pools(
    session: Session,
    machines: list[pending_capacity.PendingMachine],
    *,
    target_node: str,
) -> list[pending_capacity.PendingMachine]:
    """只留可能扣到目標節點任一個 pool 的帳本 row。

    別人落在別的節點、又用非共用儲存的搬移，放不下也不影響目標節點的
    pool。落在同一個連線、使用兩邊都是共用的儲存的 row，要留：共用 pool
    在 ``build_storage_pool_state`` 是同一個物件。還沒選定儲存的 row 也
    留（可能挑共用 pool），GPU 搬移的未選定 row 由呼叫端另行排除。
    """
    connection_ids, shared_keys = _pool_visibility(session)
    kept: list[pending_capacity.PendingMachine] = []
    for machine in machines:
        if machine.node == target_node:
            kept.append(machine)
        elif _same_connection(
            connection_ids, node_a=machine.node, node_b=target_node
        ) and (
            machine.target_storage is None
            or _shared_on_both(
                shared_keys,
                node_a=machine.node,
                node_b=target_node,
                storage=machine.target_storage,
            )
        ):
            kept.append(machine)
    return kept


def _machines_touching_target_pool(
    session: Session,
    machines: list[pending_capacity.PendingMachine],
    *,
    target_node: str,
    storage: str,
) -> list[pending_capacity.PendingMachine]:
    """只留會扣到 (``target_node``, ``storage``) 這個 pool 的帳本 row。

    同節點且儲存相同或尚未選定（None）時會；同連線上同名的共用儲存在兩邊
    是同一個 pool，也會。其他 row 扣的是別的 pool，放不下不該擋這一次。
    """
    connection_ids, shared_keys = _pool_visibility(session)
    kept: list[pending_capacity.PendingMachine] = []
    for machine in machines:
        if machine.node == target_node:
            if machine.target_storage is None or machine.target_storage == storage:
                kept.append(machine)
        elif _same_connection(
            connection_ids, node_a=machine.node, node_b=target_node
        ) and (
            machine.target_storage == storage
            or machine.target_storage is None
        ) and _shared_on_both(
            shared_keys,
            node_a=machine.node,
            node_b=target_node,
            storage=storage,
        ):
            kept.append(machine)
    return kept


def _has_local_cdrom(session: Session, *, source_node: str, config: Mapping[str, Any]) -> bool:
    """設定裡掛在本機儲存的光碟映像（非 cloud-init 磁碟）。

    PVE 離線搬移（``with-local-disks``）只搬磁碟，不搬掛在節點本機 ISO
    儲存區的光碟映像；送 migrate 前要先擋下，免得機器先被關機、拔卡，
    搬移才失敗。共用儲存上的光碟目標節點看得到，不擋。
    """
    for key, value in config.items():
        if not isinstance(value, str) or not _CDROM_KEY_RE.fullmatch(str(key)):
            continue
        options = [part.strip() for part in value.split(",")[1:]]
        if "media=cdrom" not in options:
            continue
        head = value.split(",", 1)[0].strip()
        if not head or head == "none" or ":" not in head:
            continue
        storage, _, name = head.partition(":")
        if not storage or not name:
            continue
        if _CLOUDINIT_VOLID_RE.fullmatch(name.rsplit("/", 1)[-1]):
            continue
        if _is_shared_storage(session, node=source_node, storage=storage):
            continue
        return True
    return False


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


def _local_backups_stay_behind(session: Session, *, backups: _BackupLookup) -> bool:
    """連線的備份儲存不是共用、而且這台有備份（含資源回收桶裡的）。

    搬走後舊備份會讀不到，回收桶到期清理也會誤判檔案已不存在。沒設備份儲存就
    不會有平台建的備份。備份清單讀不到時記 ERROR 並當成有備份：確認不了就不搬。
    只看來源節點，不對目標節點發 PVE 請求。
    """
    if not backups.storage:
        return False
    if _is_shared_storage(session, node=backups.node, storage=backups.storage):
        return False
    return backups.has_any()


def _shared_backup_storage_unusable(
    session: Session, *, backups: _BackupLookup, target_node: str
) -> bool:
    """備份儲存是共用、但目標節點不能用它，而且這台有備份。

    PVE 允許把共用儲存限定在部分節點，來源節點看得到不代表目標節點看得到，
    所以目標節點也必須能用這個備份儲存，否則搬過去之後備份全部讀不到。
    目標節點的備份儲存讀不到時記 ERROR，改問有沒有備份：沒有備份就不擋。
    呼叫端只在目標節點已確認在線時呼叫。
    """
    if not backups.storage:
        return False
    if not _is_shared_storage(session, node=backups.node, storage=backups.storage):
        return False
    try:
        target_accepts = proxmox_service.storage_accepts_backups(
            target_node, backups.storage
        )
    except Exception as exc:
        logger.error(
            "Checking backup storage %s on target node %s failed; "
            "treating it as unusable: %s",
            backups.storage,
            target_node,
            exc,
            exc_info=True,
        )
        return backups.has_any()
    # 目標節點看得到這個備份儲存就不用再問有沒有備份
    return not target_accepts and backups.has_any()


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
    只要求會扣到這個 (目標節點, 儲存) pool 的 moving row 使用 exact
    footprint，讀不到時以 ``CapacityError`` fail closed，不退回近似的
    cluster ``maxdisk``；其他 row 用近似值，且先濾掉不扣這個 pool 的 row，
    別人的搬移放不下不該擋這一次。沒有受管 storage 紀錄時回 ``None``，保留既有 PVE
    檢查行為，不把未知容量當成已確認不足。approval／apply 與 runner 的
    ``_prepare_move`` 會持有 allocation transaction lock；read-only preview
    不持有鎖，只做容量試算。

    資料庫的 ``avail_gb`` 只反映最近一次同步，套用完的搬移會離開帳本卻不會
    讓它變少，所以再即時讀 PVE 該儲存區的可用量、扣掉同一個 ledger 後取兩者
    較小者：只信資料庫會把已用掉的空間又算回來。
    """
    if storage is None:
        return
    _require_known_move_footprint(footprint, target_node=target_node)
    required_gb = max(footprint.local_disk_gb, 1)
    _cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    machines = pending_capacity.gpu_move_capacity_ledger(
        session,
        exclude_request_id=exclude_request_id,
        exclude_request_ids=exclude_request_ids,
        disk_gb_overrides=disk_gb_overrides,
        exact_disk_gb=True,
        exact_for=(target_node, storage),
    )
    machines = _machines_touching_target_pool(
        session, machines, target_node=target_node, storage=storage
    )
    room = pending_capacity.storage_room_gb(
        session,
        node=target_node,
        storage=storage,
        machines=machines,
        disk_overcommit_ratio=disk_ratio,
        tuning=placement_service.get_placement_tuning(session=session),
        require_exact_gpu_move_disk=True,
    )
    live_room = _live_storage_room_gb(
        target_node=target_node,
        storage=storage,
        machines=machines,
        disk_overcommit_ratio=disk_ratio,
    )
    effective_room = live_room if room is None else min(room, live_room)
    if effective_room + 1e-9 < required_gb:
        raise BadRequestError(t("gpu_change.move_blocked_storage", node=target_node))


def _live_storage_room_gb(
    *,
    target_node: str,
    storage: str,
    machines: list[pending_capacity.PendingMachine],
    disk_overcommit_ratio: float,
) -> float:
    """即時從 PVE 讀目標儲存區的剩餘空間（GB），扣掉帳本裡指定這個 pool 的預留。

    和 ``pending_capacity.storage_room_gb`` 同一套超賣算法，只是容量來源是
    PVE 現在的 ``total``／``avail`` 而不是資料庫的同步值。呼叫端已把帳本濾成
    會扣到這個 (目標節點, 儲存) pool 的 row，所以只要 ``target_storage`` 是
    這個儲存就扣，不看機器落在目標節點還是同一連線其他節點：同名共用
    pool 在兩邊是同一個實體儲存，即時可用量也要扣掉其他節點的預留。
    未指定 pool 的機器不扣這裡，資料庫那一側已用 best-storage 扣帳。
    儲存區在 PVE 清單上找不到、或讀不到可用量時當成放不下。
    """
    entry = next(
        (
            item
            for item in proxmox_service.list_node_storages(target_node)
            if isinstance(item, Mapping)
            and (item.get("storage") or item.get("id")) == storage
        ),
        None,
    )
    if entry is None or entry.get("avail") is None or entry.get("total") is None:
        raise BadRequestError(
            t("gpu_change.move_blocked_storage", node=target_node)
        )
    try:
        total_bytes = float(entry["total"])
        avail_bytes = float(entry["avail"])
    except (TypeError, ValueError):
        raise BadRequestError(
            t("gpu_change.move_blocked_storage", node=target_node)
        ) from None
    room = (
        max(
            total_bytes * max(disk_overcommit_ratio, 1.0)
            - (total_bytes - avail_bytes),
            max(avail_bytes, 0.0),
            0.0,
        )
        / (1024**3)
    )
    for machine in machines:
        if machine.target_storage != storage:
            continue
        if not pending_capacity.machine_needs_storage(machine):
            continue
        room -= max(machine.disk_gb, 1) if machine.gpu_move else machine.disk_gb
    return room


def backfill_gpu_move_storage_requests(
    session: Session, *, exclude_request_id: uuid.UUID | None = None
) -> None:
    """為其他已核准、還沒套用的顯卡搬移補上目標儲存（best effort）。

    呼叫端持有 allocation transaction，正在核准／套用／直接調整的那一張由
    ``exclude_request_id`` 排除，不在這裡處理。只補選定的儲存，不做容量檢查：
    容量只在那一張申請自己要搬移時才擋（``validate_gpu_change`` 的
    ``move_blockers`` 與 runner 的 ``_prepare_move`` 會扣帳本），別人的搬移
    讀不到設定或放不下都不能擋住這一張。單筆失敗只記 ERROR 並留著未選定，
    繼續處理下一筆；已持久化的非空 pool 是既有預留，不重新選、不覆寫。
    """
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
        except Exception as exc:
            logger.error(
                "Looking up VM %s for GPU move backfill failed; "
                "leaving request %s unselected: %s",
                request.vmid,
                request.id,
                exc,
                exc_info=True,
            )
            continue
        source_node = str(resource["node"])
        if request.target_node == source_node:
            continue
        persisted_storage = getattr(request, "target_storage", None)
        if persisted_storage:
            # 非空 pool 是既有預留，不重新選 best storage，也不覆寫它。
            continue
        try:
            footprint = gpu_assignment_service.machine_footprint(
                source_node, request.vmid, session=session
            )
            # NULL 是舊資料；空字串則可能是「共用磁碟」 sentinel。兩者都要
            # 依目前 footprint 再確認並持久化實際選擇。
            storage = pick_target_storage(
                session,
                footprint=footprint,
                target_node=request.target_node,
                exclude_request_id=request.id,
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
        except Exception as exc:
            logger.error(
                "Backfilling target storage for VM %s moving to %s failed; "
                "leaving request %s unselected: %s",
                request.vmid,
                request.target_node,
                request.id,
                exc,
                exc_info=True,
            )
            continue


def pick_target_storage(
    session: Session,
    *,
    footprint: MachineFootprint,
    target_node: str,
    required_storage: str | None = None,
    exclude_request_id: uuid.UUID | None = None,
    exclude_request_ids: Collection[uuid.UUID] = (),
    disk_gb_overrides: Mapping[uuid.UUID, int] | None = None,
) -> str | None:
    """搬到 ``target_node`` 時本機磁碟要放的儲存；磁碟都在共用儲存上時回 None。

    本機 volume 全在同一個儲存、而目標節點有同名而且放得下的受管儲存時用同名的
    （同名通常是同類型；PVE 離線搬移換成不同類型的儲存可能失敗），否則挑最佳儲存。
    挑選前先把待建帳本（班級預留、未建機申請、已核准的規格／顯卡調整）用
    ``preplace_storage`` 扣進 pool 狀態，再在扣完的 pool 上挑：同名 pool 被
    別人預留滿了就改挑別的 pool，不會先挑一個扣帳後放不下的再報放不下。
    沒有受管儲存紀錄時改用 ``select_best_storage_name`` 的舊行為（無從判斷
    是否有空間）。挑出來的再經 ``resolve_target_storage`` 確認：它在指定的
    儲存不可用時會自己換一個，回來的名稱不同就當成放不下。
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
        storage = _pick_from_preplaced_pools(
            session,
            footprint=footprint,
            target_node=target_node,
            disk_gb=disk_gb,
            exclude_request_id=exclude_request_id,
            exclude_request_ids=exclude_request_ids,
            disk_gb_overrides=disk_gb_overrides,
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


def _pick_from_preplaced_pools(
    session: Session,
    *,
    footprint: MachineFootprint,
    target_node: str,
    disk_gb: int,
    exclude_request_id: uuid.UUID | None,
    exclude_request_ids: Collection[uuid.UUID],
    disk_gb_overrides: Mapping[uuid.UUID, int] | None,
) -> str | None:
    """在扣完待建帳本的 pool 狀態上挑同名、否則挑最佳的儲存；沒有受管紀錄回 None。

    帳本用近似磁碟值（和節點容量檢查同一套）；精確容量由呼叫端的
    ``_ensure_target_storage_capacity`` 再驗。還沒選定目標儲存的搬移
    （``target_storage`` 是 None）不參與扣帳：``preplace_storage`` 對它們
    會以 ``require_selected_storage`` 失敗，它們的精確檢查由
    ``_ensure_target_storage_capacity`` fail closed；backfill 依序選定，
    選完的才會扣進後面的挑選。
    """
    machines = pending_capacity.gpu_move_capacity_ledger(
        session,
        exclude_request_id=exclude_request_id,
        exclude_request_ids=exclude_request_ids,
        disk_gb_overrides=disk_gb_overrides,
    )
    machines = _machines_touching_target_node_pools(
        session, machines, target_node=target_node
    )
    selectable = [
        machine
        for machine in machines
        if not (machine.gpu_move and machine.target_storage is None)
    ]
    pools_by_node, has_managed_storage = placement_support.build_storage_pool_state(
        session=session,
        node_names=sorted(
            {target_node}
            | {
                machine.node
                for machine in selectable
                if pending_capacity.machine_needs_storage(machine)
            }
        ),
    )
    if not has_managed_storage:
        return placement_service.select_best_storage_name(
            session=session, node_name=target_node, resource_type="vm", disk_gb=disk_gb
        )
    _cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    pending_capacity.preplace_storage(
        pools_by_node,
        selectable,
        disk_overcommit_ratio=disk_ratio,
        tuning=placement_service.get_placement_tuning(session=session),
    )
    def _select(pools: list) -> str | None:
        selection = placement_storage.select_best_storage_for_request(
            storage_pools=pools,
            resource_type="vm",
            disk_gb=disk_gb,
            disk_overcommit_ratio=disk_ratio,
            tuning=placement_service.get_placement_tuning(session=session),
        )
        return selection.pool.storage if selection else None

    def _pick(pools: list) -> str | None:
        if len(footprint.local_storages) == 1:
            (name,) = footprint.local_storages
            same_name = _select([pool for pool in pools if pool.storage == name])
            if same_name is not None:
                return same_name
        return _select(pools)

    selected = _pick(pools_by_node.get(target_node, []))
    if selected is not None:
        return selected
    # 扣帳後沒有 pool 放得下：退回未扣帳的挑選只當「選定」用（backfill 只補
    # 選定、不做容量檢查）；驗證路徑的 _ensure_target_storage_capacity 會
    # 依帳本擋下放不下的那一個。
    fresh_pools, _has_managed = placement_support.build_storage_pool_state(
        session=session, node_names=[target_node]
    )
    return _pick(fresh_pools.get(target_node, []))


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
    - 機器執行中、但回應沒有目標節點的 ``not_allowed_nodes`` 判定時，先以設定
      比對共用儲存在目標節點是否存在，找不到就擋。比對沒問題時只記 WARNING
      並繼續檢查其他項目：舊版 PVE 執行中的 VM 不回報缺少的 mapping，這一輪
      無法事先確認，關機後預檢才可信。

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
    if result.get("running") in (1, "1", True):
        not_allowed = result.get("not_allowed_nodes")
        entry = (
            not_allowed.get(target_node)
            if isinstance(not_allowed, Mapping)
            else None
        )
        if not isinstance(entry, Mapping):
            shared_detail = _unavailable_shared_storages_detail(
                target_node, config=config, footprint=footprint
            )
            if shared_detail is not None:
                return shared_detail
            logger.warning(
                "PVE migrate precheck of running VM %s from %s to %s has no "
                "not_allowed_nodes entry for the target; shared storages look "
                "available, but the precheck will be repeated after shutdown "
                "before detaching GPUs",
                vmid,
                source_node,
                target_node,
            )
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


def _unavailable_shared_storages_detail(
    target_node: str,
    *,
    config: Mapping[str, Any],
    footprint: MachineFootprint,
) -> str | None:
    """設定裡用到的共用儲存、目標節點看不到的那些（預檢缺欄位時的替代檢查）。

    本機儲存不在這裡：搬移會用選定的目標儲存帶過去。共用儲存若在目標節點
    的清單上找不到（例如用 ``nodes`` 限定），離線搬移會被 PVE 拒絕。清單
    讀不到時記 ERROR 並當成這些儲存都不可用，不把「沒確認」當成通過。
    """
    shared: set[str] = set()
    for key, value in config.items():
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:scsi|virtio|sata|ide|nvme)\d+", str(key)
        ):
            continue
        head = value.split(",", 1)[0].strip()
        if not head or head == "none" or ":" not in head:
            continue
        storage, _, name = head.partition(":")
        if storage and name and storage not in footprint.local_storages:
            shared.add(storage)
    if not shared:
        return None
    try:
        listed = proxmox_service.list_node_storages(target_node)
    except Exception as exc:
        logger.error(
            "Listing storages of target node %s for running-VM precheck "
            "fallback failed; treating shared storages as unavailable: %s",
            target_node,
            exc,
            exc_info=True,
        )
        return _describe({"unavailable_storages": sorted(shared)})
    available = {
        str(item.get("storage") or item.get("id"))
        for item in listed
        if isinstance(item, Mapping) and (item.get("storage") or item.get("id"))
    }
    missing = sorted(shared - available)
    return _describe({"unavailable_storages": missing}) if missing else None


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


def move_precheck_detail(
    source_node: str,
    vmid: int,
    target_node: str,
    *,
    config: dict[str, Any],
    footprint: MachineFootprint,
) -> str | None:
    """關機後再確認一次 PVE 預檢：``None``＝可以搬，否則是擋下的原因。

    送單、核准、開始套用的預檢都在機器還沒關機時做，舊版 PVE 執行中的 VM
    不回報缺少的 mapping／節點限定的儲存；套用時機器已關機，必須在拔卡
    之前重跑，否則拔完卡才被 PVE 拒絕搬移。呼叫本身失敗時這裡回傳錯誤
    文字（不回 ``None``），和 ``move_blockers`` 的預檢行為一致。
    """
    return _pve_precheck_detail(
        source_node, vmid, target_node, config=config, footprint=footprint
    )


__all__ = [
    "machine_busy",
    "move_blockers",
    "move_precheck_detail",
    "pick_target_storage",
]
