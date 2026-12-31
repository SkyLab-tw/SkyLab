"""Whole-class capacity calculation and hard IP reservation."""

import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime

from sqlmodel import Session, select

from app.core.i18n import t
from app.domain.placement.schemas import ResourceType
from app.exceptions import BadRequestError, ProxmoxError
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_nodes_for_connection,
)
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    ClassCapacityReservation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    VMTemplate,
)
from app.services.network import ip_management_service
from app.services.proxmox import provisioning_service, proxmox_service
from app.services.teaching.class_network_service import network_segments
from app.services.vm import pending_capacity, placement_service, placement_support

GIB = 1024**3
MIB = 1024**2
# 存進預留快照的逐節點需求欄位；預覽另外附上的可用量不存
_PLAN_DEMAND_KEYS = ("cpu_cores", "memory_bytes", "disk_bytes", "machines")
# 預留的計數欄位（calculate() 另外回的 machines_per_student 不是預留欄位）
_RESERVATION_COUNT_KEYS = (
    "student_count",
    "machine_count",
    "cpu_cores",
    "memory_mb",
    "disk_gb",
    "ip_count",
    "network_count",
)
logger = logging.getLogger(__name__)

# (節點名, 課程機器) → 這台節點上有沒有儲存區放得下；放得下時已扣掉空間
StoragePlacer = Callable[[str, TeachingClassMachineNode], bool]


def _gib(value: float) -> str:
    """位元組換成一位小數的 GB：整數除法會把需要 7.5、可用 7.9 都顯示成 7。"""
    return f"{value / GIB:.1f}"


def _json_dict(value: object) -> dict:
    """預留的 JSON 欄位；相容遷移前以字串存放的舊值。"""
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value or "{}")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def class_ip_reservation_key(
    class_id: uuid.UUID, node_key: str, user_id: uuid.UUID
) -> str:
    """班級替一位學生的一台機器預留的 IP 鍵。

    建機 worker 用工作的 ``ip_reservation_prefix``（``班級:節點``）接上學生 id
    取用同一個鍵，兩邊的格式要一致。
    """
    return f"{class_id}:{node_key}:{user_id}"


def has_enrolled_student(students: list[TeachingClassStudent]) -> bool:
    """成員列裡除了老師自己那一列（status=instructor）以外，有沒有學生。

    老師那一列建立班級時預設就有，所以「成員列不是空的」不代表名單完成；
    要不要建機只看有沒有學生。容量則照全部成員列算，老師那一套也會建。
    """
    return any(row.status != INSTRUCTOR_ENROLLMENT_STATUS for row in students)


def calculate(
    *,
    nodes: list[TeachingClassMachineNode],
    students: list[TeachingClassStudent],
) -> dict[str, int]:
    # students 是全部成員列（含老師那一列）：每一列都要建一套機器
    student_count = len(students)
    per_student_networks = {
        name for node in nodes for name in network_segments(node.network)
    }
    return {
        "student_count": student_count,
        "machines_per_student": len(nodes),
        "machine_count": student_count * len(nodes),
        "cpu_cores": student_count * sum(node.cpu for node in nodes),
        "memory_mb": student_count * sum(node.memory_mb for node in nodes),
        "disk_gb": student_count * sum(node.disk_gb for node in nodes),
        "ip_count": student_count * len(nodes),
        "network_count": student_count * max(1, len(per_student_networks)),
    }


def preview(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
    students: list[TeachingClassStudent],
    check_cluster: bool = False,
    until: datetime | None = None,
) -> dict[str, object]:
    """``until``：班級結束時間（``pending_capacity.class_end_at``），見
    ``_evaluate_cluster_capacity``。"""
    totals = calculate(nodes=nodes, students=students)
    ip_stats = ip_management_service.get_ip_stats(session)
    issues = (
        []
        if ip_stats["available"] >= totals["ip_count"]
        else [
            t(
                "class_capacity.ip_insufficient",
                required=totals["ip_count"],
                available=ip_stats["available"],
            )
        ]
    )
    placement_plan: dict[str, dict[str, float]] = {}
    has_student = has_enrolled_student(students)
    if check_cluster and nodes and has_student:
        placement_plan, _placements, cluster_issues = _evaluate_cluster_capacity(
            session,
            nodes=nodes,
            student_ids=[student.user_id for student in students],
            until=until,
        )
        issues.extend(cluster_issues)
    return {
        **totals,
        "available_ips": ip_stats["available"],
        "ready": bool(nodes) and has_student and not issues,
        "issues": issues,
        "cluster_checked": check_cluster,
        "placement_plan": placement_plan,
    }


def _lock_class_row(session: Session, class_id: uuid.UUID) -> None:
    """鎖住班級那一列，到呼叫端 commit／rollback 為止。

    整班保留與放掉 IP 預留之前都先拿這把鎖。建機失敗的機器可能晚很久才釋放 IP，那時
    ``ip_management_service.release_ip`` 也鎖同一列，看班級還握不握著預留來決定要不要
    還原（``_owner_gave_up_reservation``）；兩邊鎖同一列才分得出先後，不會一邊剛把
    綁著機器的預留算進這次保留、另一邊卻把它當成沒人要的放掉，或一邊剛刪完預留、
    另一邊又還原一筆回來。

    和 ``class_late_join_service._lock_active_class`` 同一種鎖（``FOR NO KEY
    UPDATE``），同樣要在容量分配鎖之後拿。SQLite 沒有列鎖，只是多讀一次。

    只鎖、不重讀班級的狀態：等鎖的期間狀態可能變了，要依狀態決定的呼叫端自己在
    拿到鎖之後重讀（``class_provision_service.provision_class``）。``reserve`` 拿到
    之後還要向 PVE 查容量，這把鎖會握到那之後呼叫端 commit 為止，同一班的封存、
    狀態重算與 IP 釋放這段期間都在等。
    """
    session.exec(
        select(TeachingClass.id)
        .where(TeachingClass.id == class_id)
        .with_for_update(key_share=True)
    ).first()


def reserve(
    session: Session,
    *,
    class_id: uuid.UUID,
    course_version_id: uuid.UUID,
    nodes: list[TeachingClassMachineNode],
    students: list[TeachingClassStudent],
) -> ClassCapacityReservation:
    # 兩個班同時送出（或同時有人開快速練習）時，都會讀到同一份剩餘容量；
    # 鎖到呼叫端 commit，讓預檢與寫入預留之間不會被別人插隊
    pending_capacity.lock_allocation(session)
    _lock_class_row(session, class_id)
    existing = session.exec(
        select(ClassCapacityReservation).where(
            ClassCapacityReservation.class_id == class_id
        )
    ).first()
    if existing:
        if existing.course_version_id != course_version_id:
            raise BadRequestError(t("class_capacity.version_mismatch"))
        if existing.status != "released":
            return existing
        session.delete(existing)
        session.flush()

    totals = calculate(nodes=nodes, students=students)
    if not nodes or not has_enrolled_student(students):
        raise BadRequestError(t("class_capacity.missing_students_or_nodes"))
    placement_plan, student_placements = _check_cluster_capacity(
        session,
        nodes=nodes,
        student_ids=[student.user_id for student in students],
        until=_class_until(session, class_id),
    )
    reservation_keys = [
        class_ip_reservation_key(class_id, node.node_key, student.user_id)
        for node in nodes
        for student in students
    ]
    ip_management_service.reserve_ips(
        session,
        teaching_class_id=class_id,
        reservation_keys=reservation_keys,
    )
    reservation = ClassCapacityReservation(
        class_id=class_id,
        course_version_id=course_version_id,
        student_count=totals["student_count"],
        machine_count=totals["machine_count"],
        cpu_cores=totals["cpu_cores"],
        memory_mb=totals["memory_mb"],
        disk_gb=totals["disk_gb"],
        ip_count=totals["ip_count"],
        network_count=totals["network_count"],
        placement_plan={
            node_name: {
                key: values[key] for key in _PLAN_DEMAND_KEYS if key in values
            }
            for node_name, values in placement_plan.items()
        },
        student_placements={
            str(machine_node_id): {
                str(user_id): node for user_id, node in per_student.items()
            }
            for machine_node_id, per_student in student_placements.items()
        },
    )
    session.add(reservation)
    session.flush()
    return reservation


def _class_until(session: Session, class_id: uuid.UUID) -> datetime | None:
    """班級機器佔著容量到什麼時候；查不到班級時回 None（視為沒有盡頭）。"""
    item = session.get(TeachingClass, class_id)
    return pending_capacity.class_end_at(session, item) if item is not None else None


def extend_for_late_join(
    session: Session,
    *,
    item: TeachingClass,
    nodes: list[TeachingClassMachineNode],
    students: list[TeachingClassStudent],
) -> None:
    """班級可以上課後補加的學生：在班級原本的叢集加算容量，併進班級的預留。

    ``nodes`` 是班級的全部機器節點（補加的學生拿和同學一樣的一整套），
    ``students`` 是補加學生的名單列。新學生只能落在預留裡同學所在的叢集：
    跨叢集時 L2 不通，和同學、拓樸都連不上。替他們保留 IP、把計數與落點併進
    同一份預留，建機 worker 再照 ``reserved_node_for_student`` 建在這裡定好
    的節點上。

    只 flush，由呼叫端 commit；容量不夠拋 ``BadRequestError``、IP 不夠拋
    ``ConflictError``，呼叫端 rollback 後什麼都不會留下。
    """
    if not nodes or not has_enrolled_student(students):
        raise BadRequestError(t("class_capacity.missing_students_or_nodes"))
    # 和 reserve 一樣：讀帳本到寫回預留之間不讓別的分配插隊
    pending_capacity.lock_allocation(session)
    # 拿到鎖之後一定要讀資料庫裡的那一份：呼叫端的 session 若已經載入過這份
    # 預留，沒有 populate_existing 會拿到 identity map 裡的舊值，把同時另一個
    # 補加剛 commit 的計數與落點蓋掉
    reservation = session.exec(
        select(ClassCapacityReservation)
        .where(ClassCapacityReservation.class_id == item.id)
        .execution_options(populate_existing=True)
    ).first()
    if reservation is None or reservation.status not in ("reserved", "consumed"):
        raise BadRequestError(t("class_capacity.late_join_no_reservation"))

    reserved_placements = _json_dict(reservation.student_placements)
    only_connections = {
        get_connection_id_for_node(str(node_name))
        for per_student in reserved_placements.values()
        if isinstance(per_student, dict)
        for node_name in per_student.values()
        if node_name
    }
    if not only_connections:
        raise BadRequestError(t("class_capacity.late_join_cluster_unknown"))

    placement_plan, new_placements, issues = _evaluate_cluster_capacity(
        session,
        nodes=nodes,
        student_ids=[student.user_id for student in students],
        until=_class_until(session, item.id),
        only_connections=only_connections,
    )
    if issues:
        raise BadRequestError("；".join(issues))

    ip_management_service.reserve_ips(
        session,
        teaching_class_id=item.id,
        reservation_keys=[
            class_ip_reservation_key(item.id, node.node_key, student.user_id)
            for node in nodes
            for student in students
        ],
    )

    totals = calculate(nodes=nodes, students=students)
    for key in _RESERVATION_COUNT_KEYS:
        setattr(reservation, key, getattr(reservation, key) + totals[key])

    # 兩個 JSON 欄位都換成新的 dict：就地修改 SQLAlchemy 偵測不到，不會寫回
    merged_plan: dict[str, dict[str, float]] = {
        str(node_name): dict(values)
        for node_name, values in _json_dict(reservation.placement_plan).items()
        if isinstance(values, dict)
    }
    for node_name, values in placement_plan.items():
        target = merged_plan.setdefault(node_name, {})
        for key in _PLAN_DEMAND_KEYS:
            if key in values:
                target[key] = target.get(key, 0) + values[key]
    reservation.placement_plan = merged_plan

    merged_placements: dict[str, dict[str, str]] = {
        str(machine_node_id): dict(per_student)
        for machine_node_id, per_student in reserved_placements.items()
        if isinstance(per_student, dict)
    }
    for machine_node_id, per_student in new_placements.items():
        target_students = merged_placements.setdefault(str(machine_node_id), {})
        for user_id, node_name in per_student.items():
            target_students[str(user_id)] = node_name
    reservation.student_placements = merged_placements

    session.add(reservation)
    session.flush()


def release(
    session: Session,
    *,
    class_id: uuid.UUID,
    delete_snapshot: bool = True,
) -> int:
    """Release unused class IPs and its capacity snapshot."""
    _lock_class_row(session, class_id)
    released_ips = ip_management_service.release_class_reservations(
        session, class_id
    )
    reservation = session.exec(
        select(ClassCapacityReservation).where(
            ClassCapacityReservation.class_id == class_id
        )
    ).first()
    if reservation:
        if delete_snapshot:
            session.delete(reservation)
        else:
            reservation.status = "released"
            session.add(reservation)
    session.flush()
    return released_ips


def eligible_nodes_for_machine(
    session: Session,
    *,
    machine_node: TeachingClassMachineNode,
) -> set[str]:
    """這台課程機器實際上能被建立在哪些節點。

    刻意不重用 placement 的 allowed_template_nodes_for_request：那個函式對
    「LXC + 範本克隆」回傳不受限（節點由 provisioning 稍後以範本節點覆寫），
    容量計畫若照它算，就會出現「檢查說可行、建機卻落在別處」的落差。

    這裡只列出**建機端今天真的做得到**的節點，不是理論上可行的節點。多列一個
    就會讓容量計畫規劃出建機不會遵守的落點（檢查說可行、機器卻建在別處）。

    - 平台範本（VM 與 LXC）：範本節點，加上同叢集裡有共享儲存的節點。平台
      範本一律 full clone，PVE 允許 clone 到同叢集的其他節點，條件是目標
      儲存區是共享儲存（範本母機放在哪不影響）。批次建機的 clone_service
      照預留的落點與儲存區建，跨節點失敗才退回範本節點。
    - 自訂 VM（直接用 PVE 範本建）：與平台範本相同，範本節點加上同叢集有共享
      儲存的節點；create_vm 照預留落點跨節點 clone，失敗退回範本節點。
    - 自訂 LXC：只有 iso_storage 看得到該 vztmpl 的節點；create_lxc 接受指定
      節點。
    """
    if machine_node.source_type == "template":
        template = session.get(VMTemplate, machine_node.source_template_id)
        if template is None:
            raise LookupError("template not found")
        return {template.node} | _shared_clone_nodes(
            session,
            template_node=template.node,
            resource_type=_storage_resource_type(machine_node),
        )

    if machine_node.resource_type == "lxc":
        node_map = proxmox_service.get_lxc_template_node_map()
        # 整張映射為空多半是查詢失敗，沿用舊的單一節點行為而非誤判為全叢集可用
        if not node_map:
            return {provisioning_service.get_lxc_target_node()}
        return set(node_map.get(str(machine_node.custom_image_ref or ""), set()))

    template_node = provisioning_service.get_vm_target_node(
        int(machine_node.custom_image_ref or "0")
    )
    return {template_node} | _shared_clone_nodes(
        session, template_node=template_node, resource_type="vm"
    )


def _shared_clone_nodes(
    session: Session, *, template_node: str, resource_type: ResourceType
) -> set[str]:
    """同叢集裡、有可放這種機器的共享儲存的其他節點（範本可以跨節點 clone 過去）。

    儲存區資訊來自受管儲存的同步紀錄；沒有紀錄時無從判斷是否共享，回空集合
    （維持只在範本節點建）。
    """
    nodes = get_nodes_for_connection(get_connection_id_for_node(template_node))
    others = sorted(nodes - {template_node})
    if not others:
        return set()
    pools_by_node, has_managed_storage = placement_support.build_storage_pool_state(
        session=session, node_names=others
    )
    if not has_managed_storage:
        return set()
    return {
        name
        for name, pools in pools_by_node.items()
        if any(_shared_pool_usable(pool, resource_type) for pool in pools)
    }


def _shared_pool_usable(pool: object, resource_type: ResourceType) -> bool:
    return bool(
        getattr(pool, "is_shared", False)
        and getattr(pool, "active", False)
        and getattr(pool, "enabled", False)
        and getattr(pool, "can_lxc" if resource_type == "lxc" else "can_vm", False)
    )


def class_eligibility(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
) -> tuple[dict[uuid.UUID, set[str]], set[int | None], list[str]]:
    """整堂課的可建節點與可用叢集。

    回傳 (每台機器的可建節點, 全班共用的叢集集合, issues)。共用叢集是各機器
    「可落腳連線」的交集 —— 一位學生的機器必須彼此互通，所以只能落在所有
    機器類型都建得起來的叢集裡。
    """
    if not nodes:
        return {}, set(), []

    eligibility: dict[uuid.UUID, set[str]] = {}
    for machine_node in nodes:
        try:
            eligibility[machine_node.id] = eligible_nodes_for_machine(
                session, machine_node=machine_node
            )
        except LookupError:
            return {}, set(), [
                t("class_capacity.template_not_found", name=machine_node.name)
            ]
        except Exception:
            logger.exception(
                "Failed to resolve placement for class machine node_id=%s",
                machine_node.id,
            )
            return {}, set(), [
                t("class_capacity.node_resolution_failed", name=machine_node.name)
            ]

    # 有機器在任何節點都建不起來的話（例如自訂 LXC 的 vztmpl 在所有節點
    # 都找不到），交集必為空 —— 那是映像檔不見了，不是跨叢集問題，必須
    # 指名那台機器，否則老師會去查叢集配置而不是映像檔。
    empty = [machine for machine in nodes if not eligibility[machine.id]]
    if empty:
        return {}, set(), [
            t("class_capacity.no_available_nodes", name=machine.name)
            for machine in empty
        ]

    options: dict[uuid.UUID, set[int | None]] = {
        node_id: {get_connection_id_for_node(name) for name in names}
        for node_id, names in eligibility.items()
    }
    shared: set[int | None] = set.intersection(*options.values())
    if not shared:
        detail = "；".join(
            f"{machine_node.name}: {', '.join(sorted(eligibility[machine_node.id]))}"
            for machine_node in nodes
        )
        return {}, set(), [t("class_capacity.cross_cluster", detail=detail)]
    return eligibility, shared, []


def _preferred_node() -> str | None:
    """沿用各連線 default_node 的既有偏好。

    查節點失敗（ProxmoxError）時記 ERROR 並回 None，讓呼叫端退回名稱排序
    的第一個節點 —— 偏好取不到不該讓整班解不出落點，但也不能無聲失效；
    其他例外一律往外拋，不可吞掉後用預設值繼續。
    """
    try:
        return provisioning_service.get_lxc_target_node()
    except ProxmoxError:
        logger.exception(
            "Failed to resolve preferred node; falling back to the first node by name"
        )
        return None


def targets_in_cluster(
    *,
    nodes: list[TeachingClassMachineNode],
    eligibility: dict[uuid.UUID, set[str]],
    connection_id: int | None,
    preferred: str | None = None,
) -> dict[uuid.UUID, str]:
    """指定叢集內每台課程機器的建機節點；有機器落不了時回空 dict。"""
    targets: dict[uuid.UUID, str] = {}
    for machine_node in nodes:
        in_cluster = sorted(
            name
            for name in eligibility.get(machine_node.id, set())
            if get_connection_id_for_node(name) == connection_id
        )
        if not in_cluster:
            return {}
        targets[machine_node.id] = (
            preferred if preferred in in_cluster else in_cluster[0]
        )
    return targets


def _student_footprint(
    nodes: list[TeachingClassMachineNode],
) -> tuple[float, int, int]:
    """一位學生整套環境的資源用量。"""
    return (
        float(sum(node.cpu for node in nodes)),
        sum(node.memory_mb * 1024**2 for node in nodes),
        sum(node.disk_gb * GIB for node in nodes),
    )


def _ratio(used: float, total: float) -> float:
    if total <= 0:
        return float("inf")
    return used / total


def _cluster_headroom(
    *,
    connection_id: int | None,
    eligibility: dict[uuid.UUID, set[str]],
    capacities: dict[str, object],
) -> dict[str, float]:
    """該叢集內、這堂課用得到的節點加總後的可用 CPU 與 RAM。

    磁碟不在這裡比：節點層的 disk 是 PVE 主機系統碟，不是機器實際放的儲存區，
    磁碟一律交給 ``_storage_pool_issues`` 依儲存區檢查。
    """
    rows = [
        capacities[name]
        for name in {
            name
            for names in eligibility.values()
            for name in names
            if get_connection_id_for_node(name) == connection_id
        }
        if capacities.get(name) is not None
        and getattr(capacities[name], "status", "") == "online"
    ]
    return {
        "cpu": sum(float(getattr(r, "allocatable_cpu_cores", 0.0)) for r in rows),
        "mem": sum(float(getattr(r, "allocatable_memory_bytes", 0)) for r in rows),
    }


def _rank_clusters(
    *,
    nodes: list[TeachingClassMachineNode],
    clusters: set[int | None],
    eligibility: dict[uuid.UUID, set[str]],
    capacities: dict[str, object],
) -> list[int | None]:
    """全班共用的叢集依 CPU／RAM 寬鬆程度由大到小排。

    只比 CPU／RAM：節點層的 disk 是主機系統碟，磁碟一律交給儲存區檢查
    （見 ``_cluster_headroom``）。只有全班每台機器都能落在該叢集內的
    叢集才入選。
    """
    usable = [
        cid
        for cid in clusters
        if targets_in_cluster(
            nodes=nodes, eligibility=eligibility, connection_id=cid
        )
    ]
    if not usable:
        return []

    cpu_need, mem_need, _disk_need = _student_footprint(nodes)

    def _capacity_in_students(cid: int | None) -> float:
        room = _cluster_headroom(
            connection_id=cid, eligibility=eligibility, capacities=capacities
        )
        return min(
            room["cpu"] / cpu_need if cpu_need > 0 else float("inf"),
            room["mem"] / mem_need if mem_need > 0 else float("inf"),
        )

    return sorted(
        usable,
        key=lambda cid: (-_capacity_in_students(cid), cid is None, cid),
    )


def choose_class_cluster(
    *,
    nodes: list[TeachingClassMachineNode],
    clusters: set[int | None],
    eligibility: dict[uuid.UUID, set[str]],
    capacities: dict[str, object],
) -> int | None:
    """整堂課要用哪一個叢集。

    一堂課的所有學生固定在同一個叢集：跨叢集時 L2 不通、同名 bridge 指向
    不同的實體網路、firewall 規則逐台下在各自節點上 —— 教室功能、監控與
    故障範圍也都會被切開。

    挑 CPU／RAM 最寬鬆的叢集；是否放得下全班（含儲存區）由
    ``_evaluate_cluster_capacity`` 依這個排序逐一檢查，全部不行才回報
    最寬鬆那個的不足，而不是在這裡無聲失敗。
    """
    ranked = _rank_clusters(
        nodes=nodes,
        clusters=clusters,
        eligibility=eligibility,
        capacities=capacities,
    )
    return ranked[0] if ranked else None


def allocate_class_placements(
    *,
    nodes: list[TeachingClassMachineNode],
    student_ids: list[uuid.UUID],
    connection_id: int | None,
    eligibility: dict[uuid.UUID, set[str]],
    capacities: dict[str, object],
    fits_storage: StoragePlacer | None = None,
) -> dict[uuid.UUID, dict[uuid.UUID, str]]:
    """叢集內把學生分散到不同節點。

    同一個叢集不代表同一台 server：叢集內跨節點靠同一個 bridge 加 PVE
    firewall 是通的，所以一位學生的機器不必擠在同一台，可以依容量攤開。

    每種機器類型各自分配 —— 它們的可建節點不同（LXC 範本克隆只能待在範本
    節點，自訂 LXC 則是所有看得到該 vztmpl 的節點）。逐位學生放置，每次挑
    「放上去之後占用比例最低」的節點，讓同型機器平均攤在該叢集的各台
    server 上。

    ``fits_storage``：節點上有沒有儲存區放得下這台機器（放得下就順便扣掉
    空間）。給了就照 CPU／RAM 的排序往下找第一個放得下的節點 —— 最閒的
    節點不一定有地方放：範本 clone 到其他節點只能用共享儲存，共享儲存滿了
    時，只有範本節點還能用本機儲存。全部放不下時仍給最閒的節點，由後續的
    儲存區檢查回報不足。

    回傳 {machine_node_id: {student_id: 節點名}}。
    """
    placements: dict[uuid.UUID, dict[uuid.UUID, str]] = {}
    # 同一份 taken 跨機器類型累加：一台 server 已經接了很多 attacker 時，
    # 後面的 target 就會傾向落到別台，而不是每種類型各自從零開始攤。
    taken: dict[str, dict[str, float]] = defaultdict(
        lambda: {"cpu": 0.0, "mem": 0.0, "disk": 0.0}
    )

    for machine_node in nodes:
        candidates = sorted(
            name
            for name in eligibility.get(machine_node.id, set())
            if get_connection_id_for_node(name) == connection_id
            and capacities.get(name) is not None
            and getattr(capacities[name], "status", "") == "online"
        )
        if not candidates:
            return {}

        cpu_need = float(machine_node.cpu)
        mem_need = float(machine_node.memory_mb * MIB)
        disk_need = float(machine_node.disk_gb * GIB)

        def _projected(
            name: str,
            *,
            cpu: float = cpu_need,
            mem: float = mem_need,
        ) -> float:
            # 需求量以預設參數綁在定義當下，避免閉包抓到下一輪的機器規格。
            # 只比 CPU／RAM：節點層的 disk 是主機系統碟，拿來攤開學生沒有意義
            capacity = capacities[name]
            return max(
                _ratio(
                    taken[name]["cpu"] + cpu,
                    float(getattr(capacity, "allocatable_cpu_cores", 0.0)),
                ),
                _ratio(
                    taken[name]["mem"] + mem,
                    float(getattr(capacity, "allocatable_memory_bytes", 0)),
                ),
            )

        per_student: dict[uuid.UUID, str] = {}
        for student_id in student_ids:
            # sorted 是穩定排序：占用比例相同時照節點名，與先前的 min 一致
            ranked = sorted(candidates, key=_projected)
            chosen = ranked[0]
            if fits_storage is not None:
                chosen = next(
                    (name for name in ranked if fits_storage(name, machine_node)),
                    chosen,
                )
            per_student[student_id] = chosen
            taken[chosen]["cpu"] += cpu_need
            taken[chosen]["mem"] += mem_need
            taken[chosen]["disk"] += disk_need
        placements[machine_node.id] = per_student

    return placements


def resolve_class_targets(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
    connection_id: int | None = None,
) -> tuple[dict[uuid.UUID, str], list[str]]:
    """指定叢集（未指定時取全班共用叢集）內每台課程機器的建機節點。

    這是「不分散」的退路：預留階段沒留下落點時（舊資料、或預覽情境）用它得到
    一個確定的節點。整班仍固定在同一個叢集。
    """
    eligibility, shared, issues = class_eligibility(session, nodes=nodes)
    if issues or not nodes:
        return {}, issues

    if connection_id is None:
        connection_id = sorted(shared, key=lambda item: (item is None, item))[0]
    elif connection_id not in shared:
        return {}, [t("class_capacity.no_node_in_cluster", name=nodes[0].name)]

    targets = targets_in_cluster(
        nodes=nodes,
        eligibility=eligibility,
        connection_id=connection_id,
        preferred=_preferred_node(),
    )
    if not targets:
        return {}, [t("class_capacity.no_node_in_cluster", name=nodes[0].name)]
    return targets, []


def _student_placements_for_machine(
    session: Session,
    *,
    class_id: uuid.UUID,
    machine_node_id: uuid.UUID,
) -> dict | None:
    """班級預留裡這台機器的逐位落點 ``{user_id: 節點名}``。

    沒有預留、預留裡沒有這台機器，或這台機器的值不是 dict（舊資料）時回 None。
    """
    reservation = session.exec(
        select(ClassCapacityReservation).where(
            ClassCapacityReservation.class_id == class_id
        )
    ).first()
    if reservation is None:
        return None
    per_student = _json_dict(reservation.student_placements).get(str(machine_node_id))
    return per_student if isinstance(per_student, dict) else None


def reserved_node_for_student(
    session: Session,
    *,
    class_id: uuid.UUID,
    machine_node_id: uuid.UUID,
    user_id: uuid.UUID,
) -> str | None:
    """預留裡這位學生這台機器自己的落點；沒有就回 None。

    不像 ``_reserved_placement`` 退回同學最常用的節點：補加的學生只能建在
    補加時替他預留好的節點上，查不到時由呼叫端讓建機失敗。
    """
    per_student = _student_placements_for_machine(
        session, class_id=class_id, machine_node_id=machine_node_id
    )
    if per_student is None:
        return None
    node = per_student.get(str(user_id))
    return str(node) if node else None


def _reserved_placement(
    session: Session,
    *,
    class_id: uuid.UUID,
    machine_node_id: uuid.UUID,
    user_id: uuid.UUID | None,
) -> str | None:
    """預留時定案的建機節點。

    這位學生沒有逐位落點時（預留之後才加入班級），改用同一台機器其他學生
    最常被分到的節點：那是預留時替這種機器選定的叢集裡、確定建得起來的節點。
    沒有這一步會退回 ``resolve_class_targets``，它不知道預留選了哪個叢集，
    可能把這位學生建到別的叢集，和同學、拓樸都不通。整份預留都沒有逐位落點
    （舊資料）時回 None。
    """
    if user_id is None:
        return None
    per_student = _student_placements_for_machine(
        session, class_id=class_id, machine_node_id=machine_node_id
    )
    if per_student is None:
        return None
    node = per_student.get(str(user_id))
    if node:
        return str(node)
    counts: dict[str, int] = defaultdict(int)
    for name in per_student.values():
        if name:
            counts[str(name)] += 1
    if not counts:
        return None
    return min(counts, key=lambda name: (-counts[name], name))


def target_node_for_machine(
    session: Session,
    *,
    machine_node: TeachingClassMachineNode,
    user_id: uuid.UUID | None = None,
) -> str | None:
    """建機時取這位學生這台機器的節點，與容量預留使用同一份分配。

    優先查預留階段存下的落點 —— 整班在同一個叢集內，但學生被分散到不同的
    server，重算得不到同樣的結果。查不到時退回全班共用叢集的單一節點。
    """
    placed = _reserved_placement(
        session,
        class_id=machine_node.class_id,
        machine_node_id=machine_node.id,
        user_id=user_id,
    )
    if placed:
        return placed

    siblings = list(
        session.exec(
            select(TeachingClassMachineNode).where(
                TeachingClassMachineNode.class_id == machine_node.class_id
            )
        ).all()
    )
    targets, issues = resolve_class_targets(
        session, nodes=siblings or [machine_node]
    )
    if issues:
        # 解不出全班共用叢集時仍回 None（呼叫端決定是否繼續建機），但
        # 必須記 ERROR：否則機器會改由預設流程挑節點，可能建到別的叢集，
        # 日誌裡也找不到原因。
        logger.error(
            "Could not resolve class target node for class_id=%s machine_node_id=%s; "
            "falling back to provisioning defaults (issues: %s)",
            machine_node.class_id,
            machine_node.id,
            "；".join(issues),
        )
        return None
    return targets.get(machine_node.id)


def _evaluate_cluster_capacity(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
    student_ids: list[uuid.UUID],
    until: datetime | None = None,
    only_connections: set[int | None] | None = None,
) -> tuple[
    dict[str, dict[str, float]],
    dict[uuid.UUID, dict[uuid.UUID, str]],
    list[str],
]:
    """Return the per-node demand plan, the student placements and issues.

    整班固定在同一個叢集（跨叢集 L2 不通），但叢集內依容量把學生分散到不同
    的 server —— 同一個叢集不代表同一台 server。

    ``until``：這批機器要佔著容量到什麼時候（班級結束、快速練習到期）。
    只有在這之前開始的已核准申請會被扣掉；None 代表全部都扣。

    ``only_connections``：只能在這些叢集裡挑（補加學生要和同學在同一個叢集）；
    None 代表不限。
    """
    eligibility, clusters, issues = class_eligibility(session, nodes=nodes)
    if issues:
        return {}, {}, issues
    if only_connections is not None:
        clusters = clusters & only_connections
        if not clusters:
            return {}, {}, [t("class_capacity.no_node_in_cluster", name=nodes[0].name)]

    try:
        cluster_nodes, resources = placement_support.load_cluster_state()
        cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
        memory_ratio = placement_service.get_memory_overcommit_ratio(session)
        capacities = {
            row.node: row
            for row in placement_support.build_live_node_capacities(
                nodes=cluster_nodes,
                resources=resources,
                cpu_overcommit_ratio=cpu_ratio,
                disk_overcommit_ratio=disk_ratio,
                memory_overcommit_ratio=memory_ratio,
            )
        }
    except Exception:
        logger.exception("Failed to fetch Proxmox capacity for class reservation")
        return {}, {}, [t("class_capacity.capacity_check_failed")]

    # build_live_node_capacities 已經套過一次；這裡用本次 session 的 DB 再套一次
    # 範本母機的排除名單（重複套用結果不變）
    placement_support.apply_committed_allocations(
        capacities,
        nodes=cluster_nodes,
        resources=resources,
        cpu_overcommit_ratio=cpu_ratio,
        memory_overcommit_ratio=memory_ratio,
        excluded_vmids=_template_guest_vmids(session),
    )
    # 已定好落點、還沒建出來的機器 PVE 上看不到，要另外扣；已建出來的上面
    # 已經算過
    pending_machines = _pending_load(session, until=until)
    pending_capacity.subtract_from_capacities(capacities.values(), pending_machines)

    # 整班鎖定一個叢集，再於叢集內把學生分散到不同 server。依 CPU／RAM
    # 寬鬆程度逐一試每個可用叢集（含儲存區檢查）：最寬鬆的叢集儲存區可能
    # 已滿，後面的叢集放得下就用後面的。全部不行才回報最寬鬆那個的 issues，
    # 而不是只試第一個就擋下整班。
    ranked = _rank_clusters(
        nodes=nodes,
        clusters=clusters,
        eligibility=eligibility,
        capacities=capacities,
    )
    if not ranked:
        return {}, {}, [t("class_capacity.no_node_in_cluster", name=nodes[0].name)]
    first_result = _evaluate_in_cluster(
        session,
        nodes=nodes,
        student_ids=student_ids,
        eligibility=eligibility,
        capacities=capacities,
        connection_id=ranked[0],
        pending_machines=pending_machines,
    )
    if not first_result[2]:
        return first_result
    for connection_id in ranked[1:]:
        result = _evaluate_in_cluster(
            session,
            nodes=nodes,
            student_ids=student_ids,
            eligibility=eligibility,
            capacities=capacities,
            connection_id=connection_id,
            pending_machines=pending_machines,
        )
        if not result[2]:
            return result
    return first_result


def _evaluate_in_cluster(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
    student_ids: list[uuid.UUID],
    eligibility: dict[uuid.UUID, set[str]],
    capacities: dict[str, object],
    connection_id: int | None,
    pending_machines: list[pending_capacity.PendingMachine],
) -> tuple[
    dict[str, dict[str, float]],
    dict[uuid.UUID, dict[uuid.UUID, str]],
    list[str],
]:
    """在指定叢集內把學生分散到節點，並檢查節點容量與儲存區。"""
    demand: dict[str, dict[str, float]] = defaultdict(
        lambda: {"cpu_cores": 0, "memory_bytes": 0, "disk_bytes": 0, "machines": 0}
    )
    # 選點與最後的儲存區檢查用同一組節點建儲存池，兩邊對共享儲存的認知一致
    storage_nodes = sorted(
        {
            name
            for names in eligibility.values()
            for name in names
            if get_connection_id_for_node(name) == connection_id
        }
    )
    placements = allocate_class_placements(
        nodes=nodes,
        student_ids=student_ids,
        connection_id=connection_id,
        eligibility=eligibility,
        capacities=capacities,
        fits_storage=_storage_placer(
            session, node_names=storage_nodes, pending_machines=pending_machines
        ),
    )
    if not placements:
        return {}, {}, [t("class_capacity.no_node_in_cluster", name=nodes[0].name)]

    for node in nodes:
        for target_node in placements[node.id].values():
            target = demand[target_node]
            target["cpu_cores"] += node.cpu
            target["memory_bytes"] += node.memory_mb * MIB
            target["disk_bytes"] += node.disk_gb * GIB
            target["machines"] += 1

    issues = []
    for node_name, values in demand.items():
        capacity = capacities.get(node_name)
        if capacity is None or capacity.status != "online":
            issues.append(t("class_capacity.node_offline", node=node_name))
            continue
        # 預覽頁逐節點列出「需要／可用」；存進預留快照前會拿掉
        # Keep the raw value: the preview UI rounds only for display and must
        # still be able to distinguish 3.96 available from a demand of 4.
        values["available_cpu_cores"] = float(capacity.allocatable_cpu_cores)
        values["available_memory_bytes"] = int(capacity.allocatable_memory_bytes)
        if capacity.allocatable_cpu_cores < values["cpu_cores"]:
            issues.append(
                t(
                    "class_capacity.cpu_insufficient",
                    node=node_name,
                    required=values["cpu_cores"],
                    available=values["available_cpu_cores"],
                )
            )
        if capacity.allocatable_memory_bytes < values["memory_bytes"]:
            issues.append(
                t(
                    "class_capacity.ram_insufficient",
                    node=node_name,
                    required=_gib(values["memory_bytes"]),
                    available=_gib(capacity.allocatable_memory_bytes),
                )
            )
    # 磁碟一律依儲存區檢查（節點層的 disk 是主機系統碟），不因 CPU／RAM
    # 不足就略過，老師才能一次看到所有不足的項目
    issues.extend(
        _storage_pool_issues(
            session,
            nodes=nodes,
            placements=placements,
            pending_machines=pending_machines,
            storage_nodes=storage_nodes,
        )
    )
    return dict(demand), placements, issues


def _template_guest_vmids(session: Session) -> set[int]:
    """平台範本母機的 VMID（查不到時回空集合，等於把母機也算進去）。"""
    return placement_support.template_guest_vmids(db_engine=session.get_bind())


def _pending_load(
    session: Session, *, until: datetime | None
) -> list[pending_capacity.PendingMachine]:
    """還沒建出來、但落點已經定好，而且會和這批機器同時存在的機器。

    - 其他班已預留、還沒建、現在還沒結束的機器。
    - 已核准、還沒 clone 完、在 ``until`` 之前開始的申請單（快速練習、一般
      申請）。這些不在班級預留裡，不扣的話，排隊中的機器會被當成空位分出去。
    - 已核准、還沒套用的規格調整增量。
    - 已核准、還沒套用的顯卡調整（顯卡名額、要搬移時的整台機器）。
    """
    now = datetime.now(UTC)
    return [
        *pending_capacity.class_reservation_machines(session, active_at=now),
        *pending_capacity.unbuilt_request_machines(session, now=now, until=until),
        *pending_capacity.approved_spec_change_machines(session),
        *pending_capacity.approved_gpu_change_machines(session),
    ]


def _storage_pool_issues(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
    placements: dict[uuid.UUID, dict[uuid.UUID, str]],
    pending_machines: list[pending_capacity.PendingMachine] | None = None,
    storage_nodes: list[str] | None = None,
) -> list[str]:
    """依實際儲存區檢查磁碟：整班逐台試放，一台機器不能跨池。

    節點層的 disk 是 PVE 主機系統碟，跟機器放的 local-lvm／Ceph 無關，不能
    拿來判斷磁碟夠不夠。這裡照 placement 的真實規則逐台挑儲存區；其他班級
    已預留、以及已核准還沒建出來的機器先放進去，避免兩邊都通過、開課才撞上
    空間不足。

    ``storage_nodes``：建儲存池時另外納入的節點（選點時用的候選節點），讓
    這裡和選點看到的共享儲存是同一份；落點本身一定會納入。
    """
    target_names = sorted(
        {name for machine in placements.values() for name in machine.values()}
    )
    if not target_names:
        return []
    place = _storage_placer(
        session,
        node_names=sorted(set(target_names) | set(storage_nodes or [])),
        pending_machines=pending_machines,
    )
    if place is None:
        return []
    for machine_node in nodes:
        for target_node in placements[machine_node.id].values():
            if not place(target_node, machine_node):
                # 第一個放不下的就足以擋下整班，不必把剩下的學生也列出來
                return [
                    t(
                        "class_capacity.storage_insufficient",
                        node=target_node,
                        required=int(machine_node.disk_gb),
                    )
                ]
    return []


def _storage_placer(
    session: Session,
    *,
    node_names: list[str],
    pending_machines: list[pending_capacity.PendingMachine] | None = None,
) -> StoragePlacer | None:
    """照 placement 的真實規則逐台挑儲存區、扣空間的試放器。

    其他班級已預留、以及已核准還沒建出來的機器先放進去。共享儲存在各節點
    是同一個池物件，放在哪個節點都扣同一份。沒有任何受管儲存紀錄時回 None
    （無從判斷，不擋）。
    """
    pending_machines = pending_machines or []
    pools_by_node, has_managed_storage = placement_support.build_storage_pool_state(
        session=session,
        node_names=sorted(
            set(node_names) | {machine.node for machine in pending_machines}
        ),
    )
    if not has_managed_storage:
        return None

    _cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    tuning = placement_service.get_placement_tuning(session=session)
    template_nodes: dict[uuid.UUID, str | None] = {}

    def _template_node(machine_node: TeachingClassMachineNode) -> str | None:
        if machine_node.id in template_nodes:
            return template_nodes[machine_node.id]
        if machine_node.source_type == "template":
            template = (
                session.get(VMTemplate, machine_node.source_template_id)
                if machine_node.source_template_id
                else None
            )
            template_nodes[machine_node.id] = template.node if template else None
        elif _storage_resource_type(machine_node) == "lxc":
            # 自訂 LXC 沒有範本節點：create_lxc 接受指定節點，clone 限制不適用
            template_nodes[machine_node.id] = None
        else:
            # 自訂 VM 直接用 PVE 範本建：跨節點只能放共享儲存，與平台範本
            # 一樣要限制，否則預檢會認可本機儲存、建機卻退回範本節點。
            template_nodes[machine_node.id] = provisioning_service.get_vm_target_node(
                int(machine_node.custom_image_ref or "0")
            )
        return template_nodes[machine_node.id]

    def _place(target_node: str, machine_node: TeachingClassMachineNode) -> bool:
        return pending_capacity.place_on_storage(
            pools_by_node,
            node=target_node,
            disk_gb=int(machine_node.disk_gb),
            resource_type=_storage_resource_type(machine_node),
            template_node=_template_node(machine_node),
            disk_overcommit_ratio=disk_ratio,
            tuning=tuning,
        )

    pending_capacity.preplace_storage(
        pools_by_node,
        pending_machines,
        disk_overcommit_ratio=disk_ratio,
        tuning=tuning,
    )
    return _place


def _storage_resource_type(machine_node: TeachingClassMachineNode) -> ResourceType:
    return "lxc" if machine_node.resource_type.lower() == "lxc" else "vm"


def _check_cluster_capacity(
    session: Session,
    *,
    nodes: list[TeachingClassMachineNode],
    student_ids: list[uuid.UUID],
    until: datetime | None = None,
) -> tuple[dict[str, dict[str, float]], dict[uuid.UUID, dict[uuid.UUID, str]]]:
    """Validate capacity for reservation while preview uses structured issues."""
    placement_plan, placements, issues = _evaluate_cluster_capacity(
        session,
        nodes=nodes,
        student_ids=student_ids,
        until=until,
    )
    if issues:
        raise BadRequestError("；".join(issues))
    return placement_plan, placements
