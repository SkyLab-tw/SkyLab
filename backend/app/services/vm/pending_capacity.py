"""已預留、還沒建出來的機器：兩套分配系統要互相扣掉的量。

平台上的容量分配有三本帳：

- 申請單（``VMRequest``）：一般申請與快速練習，核准時就定好 ``assigned_node``，
  之後才由 worker clone。
- 班級容量預留（``ClassCapacityReservation``）：整班送出時就定好每位學生每台
  機器的落點，管理員審核通過後才由批次建機照落點建。
- 規格調整（``SpecChangeRequest``）：核准後由申請人自己挑時間套用，機器已經
  在 PVE 上，但增加的 CPU／RAM／磁碟要等套用才會寫進去。顯卡調整也一樣：
  要掛的顯卡名額、要搬到別的節點時的整台機器，都要等套用才會出現在目標節點。

機器建出來（規格套用）之後，都會出現在 PVE 的已分配量裡
（``apply_committed_allocations``）；在那之前 PVE 上看不到，只能從對方的帳本讀。
少了這一步，每一邊都會把別人已經核准的容量當成空的再分出去，等到真正建機
或套用才撞上放不下。

各自帳本內部的量仍由原本的流程處理：申請單看重疊時段的已核准申請，班級
預檢看其他班的預留（也是這裡的 ``class_reservation_machines``）。

``lock_allocation`` 讓「讀帳本 → 決定落點 → 寫回帳本」這一段在整個平台上
一次只有一個交易在做，兩個同時進來的分配才不會都以為容量還在。
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlmodel import Session, col, select

from app.core.i18n import t
from app.domain import class_schedule
from app.domain.placement import advisor as placement_advisor
from app.domain.placement import storage as placement_storage
from app.domain.placement.config import settings as placement_settings
from app.domain.placement.models import PlacementTuning, WorkingStoragePool
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import BadRequestError, NotFoundError
from app.infrastructure.proxmox import get_connection_id_for_node
from app.models import (
    BatchProvisionJob,
    ClassCapacityReservation,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
)
from app.repositories import proxmox_node as proxmox_node_repo
from app.repositories import proxmox_storage as proxmox_storage_repo
from app.services.proxmox import gpu_assignment_service, proxmox_service
from app.services.teaching import class_schedule_service
from app.services.teaching.student_machine_mapping import late_join_user_ids
from app.services.vm import placement_support

logger = logging.getLogger(__name__)

MIB = 1024**2
GIB = 1024**3

#: 容量分配鎖的 key（pg_advisory_xact_lock 只吃 bigint；任意固定值即可）
_ALLOCATION_LOCK_KEY = 0x5C1A_B0C0_0001


class CapacityError(BadRequestError, ValueError):
    """容量預留失敗；同時相容既有 ValueError 與 structured HTTP 錯誤處理。"""


@dataclass(frozen=True)
class PendingMachine:
    """一台已經定好落點、還沒建出來的機器。"""

    node: str
    cpu_cores: float
    memory_bytes: int
    #: 0 代表不試放儲存區（只有逐節點加總、沒有逐台規格的舊預留）
    disk_gb: int
    resource_type: str
    #: 平台範本的母機節點：落在別的節點時只能放共享儲存；None = 不限
    template_node: str | None = None
    #: 要佔用這個節點的顯卡名額（目前只有已核准未套用的顯卡調整會帶）
    gpu_slots: int = 0
    #: 完整 profile reservation；有值時以 profile-aware ledger 計算，而非 gpu_slots
    gpu_reservations: dict[tuple[Any, ...], int] = field(
        default_factory=dict, compare=False
    )
    #: GPU 搬移實際選定的目標 storage；非空值時必須扣這個 pool，空字串代表共用磁碟不扣 pool。
    target_storage: str | None = None
    #: 是否為整台機器搬移的 GPU 調整；這類預留不能落回 best-storage。
    gpu_move: bool = field(default=False, compare=False)
    #: GPU move 的 disk_gb 是否已有 exact footprint；手動建立的舊 PendingMachine
    #: 值視為 exact。共用帳本會標記近似 row，只有要求 exact 的 storage 檢查才拒絕它。
    gpu_move_disk_exact: bool = field(default=True, compare=False)
    #: 這筆預留要加進 guest 數量上限的機器數。已存在機器的規格增量與
    #: 不搬移的顯卡調整機器本身已算在執行中數量裡，填 0；新機器與要搬移
    #: 的顯卡調整填 1。
    guest_count: int = 1


def machine_needs_storage(machine: PendingMachine) -> bool:
    """Whether this pending machine must consume a storage pool.

    Ordinary legacy aggregate reservations use ``disk_gb == 0`` to mean
    "no per-machine disk".  A GPU move is different: even a zero/unknown
    disk footprint still needs a selected pool (or an explicit shared-disk
    sentinel), so it must not disappear from the ledger.
    """
    return machine.disk_gb > 0 or (
        machine.gpu_move and machine.target_storage != ""
    )


def lock_allocation(session: Session) -> None:
    """取得平台層級的容量分配鎖，交易結束（commit／rollback）時自動釋放。

    必須在交易裡任何 ``FOR UPDATE`` 之前呼叫：核准路徑之後會鎖重疊時段的申請單，
    先拿列鎖再等這把鎖，就會和「先拿這把鎖、再鎖同一批申請單」的交易互相等待。
    同一個交易重複呼叫沒有副作用。非 PostgreSQL（單元測試的 SQLite）沒有
    advisory lock，直接略過。
    """
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(
        sa.text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": _ALLOCATION_LOCK_KEY},
    )


def _json_dict(value: object) -> dict:
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value or "{}")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def class_end_at(session: Session, teaching_class: TeachingClass) -> datetime:
    """班級機器佔著容量到什麼時候（UTC）：結束日當天最晚的下課時間。

    與排程器判斷班級到期（``recurrence_scheduler._class_expired``）同一個時間點：
    到了就封存、放掉預留、回收機器。時區無效時退回 UTC，寧可早一點也不讓
    整個判斷失敗。
    """
    try:
        tz = ZoneInfo(teaching_class.timezone or "UTC")
    except (KeyError, ValueError, OSError):
        tz = ZoneInfo("UTC")
    slots = class_schedule_service.list_slots(session, teaching_class.id)
    return class_schedule.class_end_at(
        teaching_class.end_date, class_schedule_service.to_domain(slots), tz
    )


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _machine_template_node(
    session: Session,
    machine_node: TeachingClassMachineNode,
    cache: dict[uuid.UUID, str | None],
) -> str | None:
    if machine_node.id in cache:
        return cache[machine_node.id]
    if machine_node.source_type == "template":
        template = (
            session.get(VMTemplate, machine_node.source_template_id)
            if machine_node.source_template_id
            else None
        )
        cache[machine_node.id] = template.node if template else None
    elif machine_node.resource_type.lower() == "lxc":
        # 自訂 LXC 沒有範本節點：create_lxc 接受指定節點，clone 限制不適用
        cache[machine_node.id] = None
    else:
        # 自訂 VM 直接用 PVE 範本建：跨節點只能放共享儲存，與平台範本
        # 一樣要限制，否則待建機器會被扣在錯的儲存池上。
        # 延遲匯入：provisioning_service 經 placement_service 會回到本模組。
        from app.services.proxmox import provisioning_service

        try:
            cache[machine_node.id] = provisioning_service.get_vm_target_node(
                int(machine_node.custom_image_ref or "0")
            )
        except NotFoundError:
            # 查不到範本（被刪、進了回收桶、或所在連線暫時列不出機器）時，
            # 不能讓全平台的待建帳本整批算不出來：這一台先當作沒有範本
            # 節點，照常列入，和平台範本列不存在時回 None 的處理一致。
            # 記 ERROR 並把 None 放進 cache，避免同一批反覆查詢。
            # 其他例外仍往外拋，不可吞掉。
            logger.error(
                "Custom VM template not found for class_id=%s machine_node_id=%s "
                "custom_image_ref=%s; treating as no template node",
                machine_node.class_id,
                machine_node.id,
                machine_node.custom_image_ref,
            )
            cache[machine_node.id] = None
    return cache[machine_node.id]


def class_reservation_machines(
    session: Session,
    *,
    exclude_class_id: uuid.UUID | None = None,
    active_at: datetime | None = None,
) -> list[PendingMachine]:
    """各班已預留、但機器還沒建出來的量。

    預留在班級存續期間都是 reserved；這段期間已經建好的機器會出現在 PVE 上、
    由已分配量算進去，這裡只列還沒建的，避免同一台被算兩次。沒有逐位落點的
    舊預留只有逐節點加總，轉成每個節點一筆、磁碟記 0。

    班級可以上課後預留轉成 consumed，原本的學生不再列入（機器建好了；之後被
    刪掉的也不再替它留位子）。只有補加的學生（``late_join_user_ids``）例外：
    機器沒有 vmid 就列入，還沒建好、或建好後被刪掉（vmid 被清空）都一樣，
    一直到班級結束；補加學生的容量刻意保留到班級結束，單獨替他重試時才一定
    有位子。

    ``active_at``：只列到這個時間點還沒結束的班級。排在班級結束之後才開始的
    申請不會和它搶容量（到期就封存回收）。查不到班級的預留一律算進去。
    """
    pending: list[PendingMachine] = []
    template_nodes: dict[uuid.UUID, str | None] = {}
    has_late_join_job = (
        select(BatchProvisionJob.id)
        .where(
            BatchProvisionJob.teaching_class_id == ClassCapacityReservation.class_id,
            col(BatchProvisionJob.late_join_node_id).is_not(None),
        )
        .exists()
    )
    statement = select(ClassCapacityReservation).where(
        sa.or_(
            col(ClassCapacityReservation.status) == "reserved",
            sa.and_(
                col(ClassCapacityReservation.status) == "consumed", has_late_join_job
            ),
        )
    )
    if exclude_class_id is not None:
        statement = statement.where(
            ClassCapacityReservation.class_id != exclude_class_id
        )
    for reservation in session.exec(statement).all():
        if active_at is not None:
            teaching_class = session.get(TeachingClass, reservation.class_id)
            if teaching_class is not None and class_end_at(
                session, teaching_class
            ) <= _as_utc(active_at):
                continue
        # None＝全班都列；consumed 的預留只列補加的學生
        only_users: set[str] | None = None
        if reservation.status == "consumed":
            only_users = {
                str(user_id)
                for user_id in late_join_user_ids(session, reservation.class_id)
            }
        placements = _json_dict(reservation.student_placements)
        if not placements:
            if only_users is not None:
                # 沒有逐位落點的舊預留分不出哪些是補加學生的份；補加本身也
                # 要求逐位落點（extend_for_late_join），這種預留不會有補加學生
                continue
            for node_name, values in _json_dict(reservation.placement_plan).items():
                if not isinstance(values, dict):
                    continue
                pending.append(
                    PendingMachine(
                        node=str(node_name),
                        cpu_cores=float(values.get("cpu_cores") or 0),
                        memory_bytes=int(values.get("memory_bytes") or 0),
                        disk_gb=0,
                        resource_type="vm",
                    )
                )
            continue
        specs = {
            str(row.id): row
            for row in session.exec(
                select(TeachingClassMachineNode).where(
                    TeachingClassMachineNode.class_id == reservation.class_id
                )
            ).all()
        }
        built = {
            (str(machine.machine_node_id), str(student.user_id))
            for machine, student in session.exec(
                select(TeachingClassStudentMachine, TeachingClassStudent)
                .join(
                    TeachingClassStudent,
                    col(TeachingClassStudentMachine.class_student_id)
                    == col(TeachingClassStudent.id),
                )
                .where(TeachingClassStudent.class_id == reservation.class_id)
            ).all()
            if machine.vmid is not None
        }
        for machine_node_id, per_student in placements.items():
            spec = specs.get(str(machine_node_id))
            if spec is None or not isinstance(per_student, dict):
                continue
            for user_id, node_name in per_student.items():
                if not node_name or (str(machine_node_id), str(user_id)) in built:
                    continue
                if only_users is not None and str(user_id) not in only_users:
                    continue
                pending.append(
                    PendingMachine(
                        node=str(node_name),
                        cpu_cores=float(spec.cpu),
                        memory_bytes=int(spec.memory_mb) * MIB,
                        disk_gb=int(spec.disk_gb),
                        resource_type=(
                            "lxc" if spec.resource_type.lower() == "lxc" else "vm"
                        ),
                        template_node=_machine_template_node(
                            session, spec, template_nodes
                        ),
                    )
                )
    return pending


def unbuilt_request_machines(
    session: Session, *, now: datetime, until: datetime | None = None
) -> list[PendingMachine]:
    """已核准、已選好節點、還沒建出來，而且時段和 [now, until) 重疊的申請單。

    ``until`` 是呼叫端需要容量到什麼時候：班級是班級結束、快速練習是這組
    的到期時間；None 代表沒有盡頭（任何還沒到期的申請都算）。下個月才開始
    的排程申請不會和兩小時的練習重疊，不能拿來擋人。
    正在 clone 的也算（它的 vmid 要 clone 完才寫回）；建失敗的不算。
    """
    statement = select(VMRequest).where(
        VMRequest.status == VMRequestStatus.approved,
        col(VMRequest.vmid).is_(None),
        VMRequest.provisioning_status != VMProvisioningStatus.failed,
        sa.or_(col(VMRequest.end_at).is_(None), col(VMRequest.end_at) > now),
    )
    if until is not None:
        statement = statement.where(
            sa.or_(
                col(VMRequest.start_at).is_(None), col(VMRequest.start_at) < until
            )
        )
    rows = session.exec(statement).all()
    pending: list[PendingMachine] = []
    for request in rows:
        node = str(
            request.actual_node or request.assigned_node or request.desired_node or ""
        ).strip()
        if not node:
            continue
        cpu_cores, memory_bytes, _disk_bytes = placement_support.request_capacity_tuple(
            request
        )
        gpu_reservations = {}
        if request.gpu_mapping_id:
            gpu_reservations[
                (
                    get_connection_id_for_node(node),
                    node,
                    str(request.gpu_mapping_id),
                    request.gpu_mdev_profile or None,
                )
            ] = 1
        pending.append(
            PendingMachine(
                node=node,
                cpu_cores=cpu_cores,
                memory_bytes=memory_bytes,
                disk_gb=placement_support.request_disk_gb(
                    resource_type=request.resource_type,
                    disk_size=request.disk_size,
                    rootfs_size=request.rootfs_size,
                ),
                resource_type="lxc" if request.resource_type == "lxc" else "vm",
                gpu_slots=1 if gpu_reservations else 0,
                gpu_reservations=gpu_reservations,
            )
        )
    return pending


def _growth(requested: int | None, current: int | None) -> int:
    """與配額的 ``quota_service.spec_change_delta`` 同一套：調小或沒動算 0。"""
    if requested is None:
        return 0
    return max(0, int(requested) - int(current or 0))


def _main_disk_storage(
    node: str,
    vmid: int,
    resource_type: Literal["qemu", "lxc"],
    cache: dict[tuple[str, int, str], str | None],
) -> str | None:
    """機器主磁碟所在的儲存區名稱（``local-lvm:vm-100-disk-0,size=32G`` → local-lvm）。

    resize 只會擴主磁碟（VM 的開機磁碟／LXC 的 rootfs），位置固定，所以
    增量要扣這個儲存區，不能在節點上挑別的。讀不到設定（節點離線、機器
    已刪）就記 ERROR 並回 None，呼叫端維持不指定儲存區——不能因為查不到
    就整批帳本算不出來。
    """
    key = (node, vmid, resource_type)
    if key not in cache:
        try:
            config = proxmox_service.get_config(
                node, vmid, resource_type, current=True
            )
            disk = proxmox_service.main_disk(config, resource_type)
            value = disk[1] if disk else ""
            cache[key] = value.split(",", 1)[0].split(":", 1)[0].strip() or None
        except Exception:
            logger.exception(
                "Failed to read main disk storage for vmid %s on %s", vmid, node
            )
            cache[key] = None
    return cache[key]


def _pick_platform_guest(session: Session, candidates: list, vmid: int):
    """同號 VMID 出現多台時，挑平台資源列那條連線上的那一台。

    整叢集清單不套 pool 篩選，管理員直接在另一條連線建的機器可能
    和平台機器同號；只用 vmid 建表，後出現的會蓋掉前面的，增量
    可能算到別條連線的節點。平台機器以 ``resources`` 列的
    ``connection_id`` 為準，節點歸屬用節點登記換算；查不到歸屬或
    候選不唯一時寧可略過（記 WARNING），不要猜。
    """
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        return None
    resource = session.get(Resource, vmid)
    if resource is None or resource.connection_id is None:
        logger.warning(
            "Spec change for vmid %s matches %d guests but the platform "
            "resource has no connection to disambiguate; skipping",
            vmid,
            len(candidates),
        )
        return None
    node_connections = proxmox_node_repo.get_node_connection_map(session)
    matches = [
        guest
        for guest in candidates
        if node_connections.get(str(guest.node), (None, None))[0]
        == resource.connection_id
    ]
    if len(matches) != 1:
        logger.warning(
            "Spec change for vmid %s matches %d guests on connection %s; "
            "expected exactly one, skipping",
            vmid,
            len(matches),
            resource.connection_id,
        )
        return None
    return matches[0]


def approved_spec_change_machines(
    session: Session, *, exclude_request_id: uuid.UUID | None = None
) -> list[PendingMachine]:
    """已核准、還沒套用的規格調整會多佔的量（只算增加的部分）。

    機器本身已經在 PVE 的已分配量裡，這裡只列「核准了、但還沒寫進機器」的
    增量。套用成功（applied_at 有值）後 PVE 已是新規格，不再列入；套用失敗
    仍保留核准，申請人可以重試，所以照樣列入。所在節點從 PVE 快照查，
    查不到（機器已不在）就略過。同號 VMID 出現在多條連線時以平台資源
    列的連線歸屬挑那一台，挑不出唯一一台就略過（見 ``_pick_platform_guest``）。
    磁碟增量只會擴原本的主磁碟，位置固定：
    從 PVE 設定讀主磁碟所在的儲存區放進 ``target_storage``，讓
    ``preplace_storage`` 只扣那個 pool；讀不到設定時記 ERROR 並維持
    不指定儲存區，由 ``preplace_storage`` 依速度等級挑一個。
    """
    statement = select(SpecChangeRequest).where(
        SpecChangeRequest.status == SpecChangeRequestStatus.approved,
        col(SpecChangeRequest.applied_at).is_(None),
        col(SpecChangeRequest.resource_vmid).is_not(None),
        SpecChangeRequest.change_type != SpecChangeType.expiry,
    )
    if exclude_request_id is not None:
        statement = statement.where(SpecChangeRequest.id != exclude_request_id)
    rows = session.exec(statement).all()
    if not rows:
        return []
    _nodes, resources = placement_support.load_cluster_state()
    guests_by_vmid: dict[int, list] = {}
    for guest in resources:
        guests_by_vmid.setdefault(int(guest.vmid), []).append(guest)
    pending: list[PendingMachine] = []
    disk_storages: dict[tuple[str, int, str], str | None] = {}
    for request in rows:
        guest = _pick_platform_guest(
            session, guests_by_vmid.get(int(request.vmid), []), int(request.vmid)
        )
        if guest is None:
            continue
        cores = _growth(request.requested_cpu, request.current_cpu)
        memory_mb = _growth(request.requested_memory, request.current_memory)
        disk_gb = _growth(request.requested_disk, request.current_disk)
        if not (cores or memory_mb or disk_gb):
            continue
        target_storage: str | None = None
        if disk_gb:
            target_storage = _main_disk_storage(
                str(guest.node),
                int(request.vmid),
                "lxc" if guest.resource_type == "lxc" else "qemu",
                disk_storages,
            )
        pending.append(
            PendingMachine(
                node=str(guest.node),
                cpu_cores=float(cores),
                memory_bytes=memory_mb * MIB,
                disk_gb=disk_gb,
                resource_type="lxc" if guest.resource_type == "lxc" else "vm",
                target_storage=target_storage,
                guest_count=0,
            )
        )
    return pending


def _node_connection_ids(session: Session) -> dict[str, int | None]:
    """節點名稱 → 所屬連線 id（未歸屬的節點是 None）。"""
    return {
        name: conn_id
        for name, (conn_id, _conn_name) in proxmox_node_repo.get_node_connection_map(
            session
        ).items()
    }


def _shared_storage_keys(session: Session) -> set[tuple[str, str]]:
    """標成共用的儲存：(節點, 儲存) 集合。"""
    return {
        (row.node_name, row.storage)
        for row in proxmox_storage_repo.get_all_storages(session)
        if row.is_shared
    }


def _is_shared_on_both(
    shared_keys: set[tuple[str, str]], *, node_a: str, node_b: str, storage: str
) -> bool:
    return (node_a, storage) in shared_keys and (node_b, storage) in shared_keys


def _exact_for_applies(
    change: Any,
    *,
    exact_for: tuple[str, str] | None,
    connection_ids: dict[str, int | None],
    shared_keys: set[tuple[str, str]],
) -> bool:
    """這張搬移會不會扣到 ``exact_for`` 的 (目標節點, 儲存) pool。

    同一個節點且儲存相同或尚未選定（None）時會；同一個連線上同名的共用
    儲存在兩邊是同一個 pool，也會。其他申請不扣這個 pool，用近似值就好，
    設定讀不到也不擋。
    """
    if exact_for is None:
        return True
    target_node, target_storage = exact_for
    target_storage_value = getattr(change, "target_storage", None)
    if change.node == target_node and (
        target_storage_value is None or target_storage_value == target_storage
    ):
        return True
    if target_storage_value is None:
        # 還沒選定儲存的搬移可能挑共用 pool；只有被查的 pool 本身在兩邊
        # 都是共用時才可能扣到它。
        return (
            change.node in connection_ids
            and target_node in connection_ids
            and connection_ids[change.node] == connection_ids[target_node]
            and _is_shared_on_both(
                shared_keys,
                node_a=change.node,
                node_b=target_node,
                storage=target_storage,
            )
        )
    return (
        target_storage_value == target_storage
        and change.node in connection_ids
        and target_node in connection_ids
        and connection_ids[change.node] == connection_ids[target_node]
        and _is_shared_on_both(
            shared_keys,
            node_a=change.node,
            node_b=target_node,
            storage=target_storage,
        )
    )


def approved_gpu_change_machines(
    session: Session,
    *,
    exclude_request_id: uuid.UUID | None = None,
    exclude_request_ids: Collection[uuid.UUID] = (),
    disk_gb_overrides: Mapping[uuid.UUID, int] | None = None,
    exact_disk_gb: bool = False,
    exact_for: tuple[str, str] | None = None,
) -> list[PendingMachine]:
    """已核准、還沒套用的顯卡調整：每張一台，落在套用後機器所在的節點。

    ``gpu_slots`` 是要在那個節點預留的顯卡名額。要搬到別的節點時，目標節點
    還要放得下整台機器：一般共用帳本用 ``PendingGpuChange`` 從 cluster/resources
    條目帶來的近似大小（CPU、記憶體、開機碟），不逐台讀 PVE 設定，因此某個來源
    節點離線也不能讓整個平台選點失敗。storage-specific 的 GPU move 檢查會把
    ``exact_disk_gb`` 開成 True：仍會佔 storage pool 的 moving row 都要用
    ``machine_footprint`` 的現況磁碟大小，讀不到就以 ``CapacityError`` fail closed，
    不能再落回可能只有開機碟的 ``maxdisk``。給了 ``exact_for``（目標節點、
    儲存）時，只有會扣到那個 pool 的申請才要求 exact footprint，其他申請用
    近似值、設定讀不到也不擋。共用磁碟 sentinel ``""`` 不佔 pool，不需要為
    它讀設定。留在原節點的機器本身已在 PVE 的已分配量裡，只預留顯卡名額。
    ``disk_gb_overrides`` 可帶入 backfill 已讀取的 exact footprint；
    ``exclude_request_ids`` 則用於 caller 正在重新驗證的 request。
    """
    pending: list[PendingMachine] = []
    changes = gpu_assignment_service.pending_gpu_changes(
        session, exclude_request_id=exclude_request_id
    )
    if exclude_request_ids:
        changes = [
            change
            for change in changes
            if change.request_id not in exclude_request_ids
        ]
    overrides = dict(disk_gb_overrides or {})
    if exact_disk_gb or exact_for is not None:
        connection_ids = _node_connection_ids(session) if exact_for else {}
        shared_keys = _shared_storage_keys(session) if exact_for else set()
        for change in changes:
            if (
                not change.moving
                or getattr(change, "target_storage", None) == ""
                or change.request_id in overrides
                or not _exact_for_applies(
                    change,
                    exact_for=exact_for,
                    connection_ids=connection_ids,
                    shared_keys=shared_keys,
                )
            ):
                continue
            try:
                footprint = gpu_assignment_service.machine_footprint(
                    change.source_node, change.vmid, session=session
                )
            except Exception as exc:
                logger.error(
                    "GPU move request %s for VM %s has no exact storage "
                    "footprint; refusing approximate capacity accounting: %s",
                    change.request_id,
                    change.vmid,
                    exc,
                    exc_info=True,
                )
                raise CapacityError(
                    f"GPU move {change.request_id} on {change.vmid} has no exact "
                    "storage footprint; refusing approximate capacity accounting"
                ) from exc
            if not getattr(footprint, "local_disk_known", True):
                logger.error(
                    "GPU move request %s for VM %s has an unknown disk size; "
                    "refusing approximate capacity accounting",
                    change.request_id,
                    change.vmid,
                )
                raise CapacityError(
                    f"GPU move {change.request_id} on {change.vmid} has no exact "
                    "storage footprint because a disk size is unknown; refusing "
                    "approximate capacity accounting"
                )
            overrides[change.request_id] = max(footprint.local_disk_gb, 1)
    for change in changes:
        moving = change.moving
        pending.append(
            PendingMachine(
                node=change.node,
                cpu_cores=change.cpu_cores if moving else 0.0,
                memory_bytes=change.memory_bytes if moving else 0,
                disk_gb=(
                    overrides.get(change.request_id, change.disk_gb)
                    if moving
                    else 0
                ),
                resource_type="vm",
                gpu_slots=(
                    sum(change.reservations.values())
                    if change.reservations
                    else sum(change.slots.values())
                ),
                gpu_reservations=dict(change.reservations),
                target_storage=(
                    getattr(change, "target_storage", None) if moving else None
                ),
                gpu_move=moving,
                gpu_move_disk_exact=(
                    not moving
                    or getattr(change, "target_storage", None) == ""
                    or change.request_id in overrides
                ),
                guest_count=1 if moving else 0,
            )
        )
    return pending


def gpu_move_capacity_ledger(
    session: Session,
    *,
    exclude_request_id: uuid.UUID | None = None,
    exclude_request_ids: Collection[uuid.UUID] = (),
    disk_gb_overrides: Mapping[uuid.UUID, int] | None = None,
    exact_disk_gb: bool = False,
    exact_for: tuple[str, str] | None = None,
    active_at: datetime | None = None,
) -> list[PendingMachine]:
    """GPU 搬移預檢共用的待建容量帳本。

    CPU／RAM 與儲存區都要看同一批其他已核准的機器，才不會把另一張已核准的
    GPU 搬移當成尚未佔用的空間。呼叫端排除自己的申請單，避免重複扣自己的預留；
    也可再傳入 exclusion set 與 backfill 的 exact disk override。``exact_disk_gb``
    只給 storage 檢查開啟，一般 CPU／RAM caller 保留既有近似與離線行為；
    ``exact_for`` 限定只有會扣到該 (目標節點, 儲存) pool 的搬移才要求
    exact footprint。
    """
    now = active_at if active_at is not None else datetime.now(UTC)
    return [
        *class_reservation_machines(session, active_at=now),
        *unbuilt_request_machines(session, now=now),
        *approved_spec_change_machines(session),
        *approved_gpu_change_machines(
            session,
            exclude_request_id=exclude_request_id,
            exclude_request_ids=exclude_request_ids,
            disk_gb_overrides=disk_gb_overrides,
            exact_disk_gb=exact_disk_gb,
            exact_for=exact_for,
        ),
    ]


def request_external_load(
    session: Session, *, active_at: datetime
) -> list[PendingMachine]:
    """申請單選點要另外扣的量：申請單帳本以外、PVE 上還看不到的部分。

    班級已預留未建（到 ``active_at`` 還沒結束的班級），加上已核准未套用的
    規格調整增量與顯卡調整（顯卡名額、搬移的整台機器）。其他已核准的申請單
    由選點自己依重疊時段扣。
    """
    return [
        *class_reservation_machines(session, active_at=active_at),
        *approved_spec_change_machines(session),
        *approved_gpu_change_machines(session),
    ]


def subtract_from_capacities(
    capacities: Iterable[NodeCapacity], machines: Iterable[PendingMachine]
) -> None:
    """把待建機器的 CPU／RAM 與顯卡名額從所在節點的可用量扣掉（就地修改）。

    磁碟不在這裡扣：節點層的 disk 是 PVE 主機系統碟，磁碟由 ``preplace_storage``
    依儲存區處理。顯卡名額不影響 ``candidate``（不需要顯卡的機器照樣能放）。
    """
    by_node = {item.node: item for item in capacities}
    machines = list(machines)
    profile_by_node: dict[str, Counter] = {}
    for machine in machines:
        if machine.gpu_reservations:
            profile_by_node.setdefault(machine.node, Counter()).update(
                machine.gpu_reservations
            )

    # Profile reservations are aggregated before converting them to the scalar
    # placement slot count. Other scalar GPU demands are still subtracted below.
    # 所有節點的預留合併後只查一次空位：逐節點呼叫會把整份 mapping／用量
    # 掃描重算 N 次，卻只取其中一個節點的結果。
    profile_capacities = [
        (node, by_node[node]) for node in profile_by_node if node in by_node
    ]
    if profile_capacities:
        merged: Counter = Counter()
        for reservations in profile_by_node.values():
            merged.update(reservations)
        try:
            free = gpu_assignment_service.get_gpu_free_slots_by_node(merged.items())
        except Exception:
            for _node, capacity in profile_capacities:
                capacity.allocatable_gpu_slots = 0
            raise
        for node, capacity in profile_capacities:
            capacity.allocatable_gpu_slots = min(
                capacity.allocatable_gpu_slots, free.get(node, 0)
            )

    for machine in machines:
        capacity = by_node.get(machine.node)
        if capacity is None:
            continue
        capacity.allocatable_cpu_cores = max(
            0.0, float(capacity.allocatable_cpu_cores) - machine.cpu_cores
        )
        capacity.allocatable_memory_bytes = max(
            0, int(capacity.allocatable_memory_bytes) - machine.memory_bytes
        )
        if not machine.gpu_reservations:
            capacity.allocatable_gpu_slots = max(
                0, int(capacity.allocatable_gpu_slots) - machine.gpu_slots
            )
        # 待建機器佔住 guest 名額：只扣 CPU／記憶體的話，同時段的待建
        # 機器再多，guest 數量上限都看不到。已存在機器的增量 guest_count
        # 是 0，機器本身已算在執行中數量裡。
        capacity.running_resources = int(capacity.running_resources) + int(
            machine.guest_count
        )
        capacity.guest_pressure_ratio = placement_advisor.guest_pressure_ratio(
            int(capacity.running_resources),
            int(capacity.total_cpu_cores),
        )
        capacity.guest_overloaded = (
            capacity.guest_pressure_ratio >= placement_settings.guest_pressure_threshold
        )
        capacity.candidate = (
            capacity.candidate
            and capacity.allocatable_cpu_cores > 0
            and capacity.allocatable_memory_bytes > 0
            and not capacity.guest_overloaded
        )


def place_on_storage(
    pools_by_node: dict[str, list[WorkingStoragePool]],
    *,
    node: str,
    disk_gb: int,
    resource_type: str,
    template_node: str | None,
    disk_overcommit_ratio: float,
    tuning: PlacementTuning,
    storage: str | None = None,
    require_selected_storage: bool = False,
) -> bool:
    """照 placement 的規則在節點上挑一個儲存區並扣掉空間；放不下回 False。"""
    if require_selected_storage and storage is None:
        raise CapacityError(
            f"GPU move on {node} has no selected target storage; approval backfill is required"
        )
    pools = pools_by_node.get(node, [])
    if template_node is not None and node != template_node:
        # 範本 clone 到其他節點只能放共享儲存
        pools = [pool for pool in pools if pool.is_shared]
    if storage is not None:
        # 已核准的 GPU move 必須扣原本選定的 pool；找不到就失敗，
        # 不落回 best-storage 選擇。
        pools = [pool for pool in pools if pool.storage == storage]
    selection = placement_storage.select_best_storage_for_request(
        storage_pools=pools,
        resource_type=resource_type,  # type: ignore[arg-type]
        disk_gb=int(disk_gb),
        disk_overcommit_ratio=disk_overcommit_ratio,
        tuning=tuning,
    )
    if selection is None:
        return False
    placement_storage.reserve_storage_pool(
        selection=selection,
        disk_gb=int(disk_gb),
        disk_overcommit_ratio=disk_overcommit_ratio,
    )
    return True


def storage_room_gb(
    session: Session,
    *,
    node: str,
    storage: str,
    machines: Iterable[PendingMachine],
    disk_overcommit_ratio: float,
    tuning: PlacementTuning,
    require_exact_gpu_move_disk: bool = False,
) -> float | None:
    """節點上指定儲存區先扣掉待建機器後，還能放多少 GB。

    沒有受管儲存紀錄、或這個儲存區沒有納管時回 None（無從判斷，交給呼叫端
    放行，與 placement「沒有受管儲存池時不判斷磁碟」一致）。一般容量 caller
    保留近似的 cluster ``maxdisk``；只有 GPU move 的 exact storage validation
    才開啟 ``require_exact_gpu_move_disk``，拒絕沒有 exact footprint 的 row。
    """
    with_disk = [machine for machine in machines if machine_needs_storage(machine)]
    pools_by_node, has_managed_storage = placement_support.build_storage_pool_state(
        session=session,
        node_names=sorted({node} | {machine.node for machine in with_disk}),
    )
    if not has_managed_storage:
        return None
    pool = next(
        (item for item in pools_by_node.get(node, []) if item.storage == storage),
        None,
    )
    if pool is None:
        return None
    preplace_storage(
        pools_by_node,
        with_disk,
        disk_overcommit_ratio=disk_overcommit_ratio,
        tuning=tuning,
        require_exact_gpu_move_disk=require_exact_gpu_move_disk,
    )
    return placement_storage.remaining_gb(pool, disk_overcommit_ratio)


def _mark_pool_full(
    pools_by_node: dict[str, list[WorkingStoragePool]],
    *,
    node: str,
    storage: str,
    disk_overcommit_ratio: float,
) -> None:
    """把指定 pool 標記為已滿（含超賣額度），後續試放看不到它的剩餘空間。"""
    pool = next(
        (item for item in pools_by_node.get(node, []) if item.storage == storage),
        None,
    )
    if pool is None:
        return
    pool.avail_gb = 0.0
    pool.overcommit_used_gb = max(
        float(pool.overcommit_used_gb),
        float(pool.total_gb) * max(disk_overcommit_ratio, 1.0) - float(pool.total_gb),
    )


def preplace_storage(
    pools_by_node: dict[str, list[WorkingStoragePool]],
    machines: Iterable[PendingMachine],
    *,
    disk_overcommit_ratio: float,
    tuning: PlacementTuning,
    require_exact_gpu_move_disk: bool = False,
) -> None:
    """先把待建機器的磁碟放進儲存區，後面試放的才看得到剩下多少。

    別人放不下是別人的問題，這裡只是先把它的份占掉，所以結果不回報；
    不過帶 ``target_storage`` 的 GPU move 若指定的 pool 放不下，會直接拋錯，
    避免把 reservation 靜默略過。一般 caller 使用近似磁碟值；只有 exact
    GPU move storage validation 會要求每個佔 pool 的 row 都有 exact footprint。

    帶非空 ``target_storage`` 的機器先放：未指定儲存區的機器（班級、
    未建申請）若先放，會依速度等級挑節點上最快的 pool，可能吃掉已核准
    GPU move 指定的 pool，讓兩筆原本都放得下的預留被誤判放不下。
    規格調整的磁碟增量位置固定在主磁碟所在的儲存區，扣不下時把那個
    pool 視為已滿（記 ERROR、不拋錯、不改扣別的 pool），後續檢查才不會
    看到虛假的剩餘空間。主磁碟所在的儲存區不在納管清單裡時（pool 不存在）
    沒有可以標記的 pool，直接略過不記 ERROR。
    """
    ordered = sorted(
        machines,
        key=lambda machine: 0 if machine.target_storage else 1,
    )
    for machine in ordered:
        if machine.target_storage == "":
            # 已確認全部磁碟都在共用 storage，搬移不複製它們，不扣任何 pool。
            continue
        if not machine_needs_storage(machine):
            continue
        if (
            require_exact_gpu_move_disk
            and machine.gpu_move
            and not machine.gpu_move_disk_exact
        ):
            raise CapacityError(
                f"GPU move on {machine.node} has no exact disk footprint; "
                "refusing approximate storage reservation"
            )
        disk_gb = max(machine.disk_gb, 1) if machine.gpu_move else machine.disk_gb
        placed = place_on_storage(
            pools_by_node,
            node=machine.node,
            disk_gb=disk_gb,
            resource_type=machine.resource_type,
            template_node=machine.template_node,
            disk_overcommit_ratio=disk_overcommit_ratio,
            tuning=tuning,
            storage=machine.target_storage,
            require_selected_storage=machine.gpu_move,
        )
        if machine.target_storage is not None and not placed:
            if machine.gpu_move:
                # 已核准的 storage reservation 必須 fail closed；不能因為 pool
                # 缺席或已滿就略過扣量，讓後續 move 看到虛假的剩餘空間。
                raise CapacityError(
                    t(
                        "pending_capacity.reserved_storage_full",
                        storage=machine.target_storage,
                        node=machine.node,
                        disk_gb=disk_gb,
                    )
                )
            # 主磁碟在沒有納管的儲存上時，納管清單裡沒有這個 pool，
            # 沒有可以標記的對象，直接略過，不記誤導的 ERROR。
            if not any(
                pool.storage == machine.target_storage
                for pool in pools_by_node.get(machine.node, [])
            ):
                continue
            # 規格調整的磁碟增量只能擴原本的主磁碟，位置固定：扣不下就把
            # 該 pool 視為已滿，不改扣別的 pool，也不中斷整個帳本。
            logger.error(
                "Spec change disk increment of %s GB does not fit reserved "
                "storage pool %s on %s; treating the pool as full",
                disk_gb,
                machine.target_storage,
                machine.node,
            )
            _mark_pool_full(
                pools_by_node,
                node=machine.node,
                storage=machine.target_storage,
                disk_overcommit_ratio=disk_overcommit_ratio,
            )


__all__ = [
    "CapacityError",
    "PendingMachine",
    "approved_gpu_change_machines",
    "approved_spec_change_machines",
    "gpu_move_capacity_ledger",
    "class_end_at",
    "class_reservation_machines",
    "lock_allocation",
    "machine_needs_storage",
    "place_on_storage",
    "preplace_storage",
    "request_external_load",
    "storage_room_gb",
    "subtract_from_capacities",
    "unbuilt_request_machines",
]
