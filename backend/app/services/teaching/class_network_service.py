"""Materialize a course's logical per-student topology as PVE firewall rules."""

import logging
import uuid
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, cast

from sqlmodel import Session, col, select

from app.exceptions import NotFoundError
from app.infrastructure.proxmox.operations import ResourceType
from app.models import (
    CourseEnvironmentEdge,
    CourseEnvironmentVersion,
    IpAllocation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
)
from app.services.network import firewall_service
from app.services.proxmox import proxmox_service
from app.services.teaching import course_publication_service

COMMENT_PREFIX = "SkyLab:class-net:"
# 版本上的機器互通策略（見 CourseEnvironmentVersion.peer_policy）
PEER_POLICY_EXPLICIT = "explicit"
PEER_POLICY_SEGMENT = "segment"
# PVE 只接受這些協定帶 dport；any 沒有 proto、icmp 類用 icmp-type，帶 dport 會被 400 拒絕
PORT_PROTOCOLS = frozenset({"tcp", "udp", "sctp"})
# sync_scope_rules 跨機器平行化的執行緒數（單台機器內仍串行）
_SYNC_WORKERS = 6
logger = logging.getLogger(__name__)


def network_segments(value: str | None) -> set[str]:
    """把節點的 network 欄位（``lab-net / backend-net, mgmt``）拆成網段集合。"""
    return {
        item.strip()
        for item in (value or "lab-net").replace("/", ",").split(",")
        if item.strip()
    }


def peer_policy_for_version(session: Session, version_id: uuid.UUID | None) -> str:
    """版本找不到時視為 explicit：寧可少開，也不要把整段網路打通。"""
    if version_id is None:
        return PEER_POLICY_EXPLICIT
    version = session.get(CourseEnvironmentVersion, version_id)
    if version is None or version.peer_policy != PEER_POLICY_SEGMENT:
        return PEER_POLICY_EXPLICIT
    return PEER_POLICY_SEGMENT


def topology_directions(
    *,
    peer_policy: str,
    edges: Iterable[CourseEnvironmentEdge],
    vmid_by_key: dict[str, int],
    network_by_key: dict[str, str | None],
) -> list[tuple[int, int, str, int | None]]:
    """把版本的互通策略展開成一位學生那組機器之間的單向開通清單。

    回傳 ``(來源 vmid, 目標 vmid, protocol, port)``；正式班級與快速練習共用。

    - explicit：只開老師畫的連線，``bidirectional`` 再補反方向；端點機器不在
      ``vmid_by_key``（還沒建好或建失敗）的連線略過
    - segment：共用邏輯網段的機器兩兩全協定全埠互通；節點不在 ``network_by_key``
      的機器略過
    """
    directions: list[tuple[int, int, str, int | None]] = []
    if peer_policy != PEER_POLICY_SEGMENT:
        for edge in edges:
            source = vmid_by_key.get(edge.source_node_key)
            target = vmid_by_key.get(edge.target_node_key)
            if source is None or target is None:
                continue
            directions.append((source, target, edge.protocol, edge.port))
            if edge.direction == "bidirectional":
                directions.append((target, source, edge.protocol, edge.port))
        return directions
    for source_key, source in vmid_by_key.items():
        if source_key not in network_by_key:
            continue
        source_segments = network_segments(network_by_key[source_key])
        for target_key, target in vmid_by_key.items():
            if source_key == target_key or target_key not in network_by_key:
                continue
            if source_segments & network_segments(network_by_key[target_key]):
                directions.append((source, target, "any", None))
    return directions


def _ip_by_vmid(session: Session, vmid: int) -> str | None:
    return session.exec(
        select(IpAllocation.ip_address).where(IpAllocation.vmid == vmid)
    ).first()


def _ips_by_vmid(session: Session, vmids: Iterable[int]) -> dict[int, str]:
    """一次以 ``IN`` 查詢載入指定 VMID 的預留 IP（全班共用，避免逐方向查詢）。

    同一 VMID 若有多筆 IP 以第一筆為準（同 ``_ip_by_vmid`` 的 ``.first()``）；
    沒查到的 VMID 不補進字典，由呼叫端按缺少 IP 處理。
    """
    wanted = set(vmids)
    if not wanted:
        return {}
    result: dict[int, str] = {}
    for ip_address, vmid in session.exec(
        select(IpAllocation.ip_address, IpAllocation.vmid).where(
            col(IpAllocation.vmid).in_(wanted)
        )
    ).all():
        if vmid is not None and vmid not in result:
            result[vmid] = ip_address
    return result


@dataclass(frozen=True)
class PlannedRule:
    """一條拓樸規則該長什麼樣、該掛在哪一台機器上。

    節點與類型不存在這裡：``sync_scope_rules`` 寫入前會依 vmid 重新查一次。
    """

    vmid: int
    comment: str
    rule: dict[str, Any]


def _rule_content_matches(existing: dict[str, Any], planned: PlannedRule) -> bool:
    """既有規則的內容是否和 ``planned`` 一致（comment 已由呼叫端比對過）。

    comment 只含來源與目標的 vmid、協定與 port，不含 IP：重建後 vmid 可能
    沿用舊號、IP 卻換了，所以只比 comment 會把指向舊 IP 的規則當成已存在。
    比對 type、action、source／dest、proto、dport 與 enable（PVE 回傳的數字
    可能是字串或 int，一律轉成小寫字串比）。期望值有的欄位既有規則缺席就
    視為不同：PVE 上缺 source 代表任何來源都放行、缺 proto 或 dport 代表
    全部協定與埠，比預期的還寬，不可當成正確而留著；期望值沒有、既有規則
    卻帶著的欄位（例如全協定的規則被改成只開某個協定）同樣視為不同。
    ``pos`` 不比：位置由 PVE 與排版決定，不影響規則內容。
    """
    desired = {**planned.rule, "enable": 1}
    for key in ("type", "action", "source", "dest", "proto", "dport", "enable"):
        if key in desired:
            existing_value = existing.get(key)
            if existing_value in (None, ""):
                return False
            if str(existing_value).strip().lower() != str(desired[key]).strip().lower():
                return False
        elif existing.get(key) not in (None, ""):
            return False
    return True


def _sync_one_machine(
    *,
    comment_prefix: str,
    vmid: int,
    wanted: dict[str, PlannedRule],
    protected: set[int],
) -> list[str]:
    """同步單台機器的拓樸規則，只碰 PVE、不碰 DB session，可平行執行。

    單台內仍串行：先刪孤兒、再建新規則（PVE 新規則一律插在最前面，
    先建的話每建一條，剛記下的位置就整批往後位移一格，接著刪到的會是
    剛建好的規則、gateway 規則或管理員的 extra-block DROP，而真正該刪的
    舊白名單留在原地）。由後往前刪，前面的位置才不會因為刪除而位移。
    """
    errors: list[str] = []
    try:
        # strict：有連線列不出清單時不能把那邊的機器當成已刪除
        info = proxmox_service.find_resource(vmid, strict=True)
    except NotFoundError:
        # 機器已經不在了，規則跟著它一起消失，不是問題。
        return errors
    except Exception:
        # 連線問題不等於機器不在：略過不報錯的話，班級會被當成拓樸已套用
        # 而轉為可上課，這台的白名單與孤兒規則就一直沒人處理。
        logger.exception("Failed to look up resource vmid=%s", vmid)
        errors.append(f"{vmid}: resource lookup failed")
        return errors
    node = info["node"]
    resource_type = cast(ResourceType, info["type"])
    try:
        # 讀不到就不能當成「沒有規則」：那樣會重複建立、孤兒也不會被刪掉。
        existing = firewall_service.list_vm_firewall_rules_strict(
            node, vmid, resource_type
        )
    except Exception:
        logger.exception("Failed to list firewall rules vmid=%s", vmid)
        errors.append(f"{vmid}: firewall rules unreadable")
        return errors

    present = set()
    seen = set()
    stale: list[tuple[int, str]] = []
    for row in existing:
        comment = row.get("comment") or ""
        if not comment.startswith(comment_prefix):
            continue
        seen.add(comment)
        if comment in wanted:
            if _rule_content_matches(row, wanted[comment]):
                present.add(comment)
            elif vmid not in protected and row.get("pos") is not None:
                # comment 相同但 IP／協定等內容已過期：先刪掉再建新的，
                # 不可因為 comment 相同就當成已存在。
                stale.append((int(row["pos"]), comment))
        elif vmid not in protected and row.get("pos") is not None:
            stale.append((int(row["pos"]), comment))

    for pos, comment in sorted(stale, reverse=True):
        try:
            firewall_service.delete_rule_by_pos(node, vmid, resource_type, pos)
        except Exception:
            logger.exception(
                "Failed to remove stale topology rule vmid=%s pos=%s comment=%s",
                vmid,
                pos,
                comment,
            )
            errors.append(f"{vmid}: stale firewall rule cleanup failed")

    for comment, item in wanted.items():
        if comment in present:
            continue
        if vmid in protected and comment in seen:
            # 規劃失敗的機器保留既有規則，等下次規劃成功再比對更新，
            # 不為內容不同的舊規則再建一條重複的。
            continue
        try:
            firewall_service.create_rule(
                node,
                vmid,
                resource_type,
                {**item.rule, "enable": 1, "comment": comment},
            )
        except Exception:
            logger.exception("Failed to create firewall rule vmid=%s", vmid)
            errors.append(f"{vmid}: firewall configuration failed")
    return errors


def sync_scope_rules(
    *,
    comment_prefix: str,
    scope_vmids: set[int],
    planned: list[PlannedRule],
    delete_protected_vmids: set[int] | Iterable[int] | None = None,
) -> list[str]:
    """把每台機器上帶 ``comment_prefix`` 的規則同步成 ``planned``。

    只做「建立缺的」不夠：重試時機器會換一個新的 vmid 與新的 IP，舊機器上
    指向舊 IP 的白名單會留在原地；那個 IP 回到池子後被分配給別的學生，就變成
    一條意外的跨學生連通。所以要跟 ``firewall_service`` 的 extra-block 規則
    一樣，先把帶自家前綴、卻不在目標清單內的孤兒刪掉，再補建缺的規則。

    只碰自己前綴的規則，gateway、extra-block、反向代理等其他來源不受影響。

    ``delete_protected_vmids`` 是規劃失敗的機器（某個方向算不出來）：它們
    這次的 ``planned`` 不完整，帶自家前綴的既有規則不論在不在 ``planned``
    裡都不可刪、也不要為內容不同的既有規則再建一條重複的，等下次規劃成功
    再清理。這樣「這次沒算出來」不會被當成「不該存在」。

    跨機器平行化（每台機器互不相干），單台內仍串行；錯誤依 ``desired``
    的順序彙總，不受完成順序影響。
    """
    protected = set(delete_protected_vmids or ())
    desired: dict[int, dict[str, PlannedRule]] = {vmid: {} for vmid in scope_vmids}
    for item in planned:
        desired.setdefault(item.vmid, {})[item.comment] = item
    if not desired:
        return []
    vmids = list(desired)
    if len(vmids) == 1:
        return _sync_one_machine(
            comment_prefix=comment_prefix,
            vmid=vmids[0],
            wanted=desired[vmids[0]],
            protected=protected,
        )
    with ThreadPoolExecutor(
        max_workers=min(_SYNC_WORKERS, len(vmids)),
        thread_name_prefix="class-network-sync",
    ) as pool:
        per_machine = pool.map(
            lambda vmid: _sync_one_machine(
                comment_prefix=comment_prefix,
                vmid=vmid,
                wanted=desired[vmid],
                protected=protected,
            ),
            vmids,
        )
        errors: list[str] = []
        for machine_errors in per_machine:
            errors.extend(machine_errors)
        return errors


def plan_one_way(
    session: Session,
    *,
    scope_id: uuid.UUID,
    comment_prefix: str,
    source_vmid: int,
    target_vmid: int,
    protocol: str = "any",
    port: int | None = None,
    ip_by_vmid: Mapping[int, str] | None = None,
    resource_by_vmid: Mapping[int, dict[str, Any]] | None = None,
) -> list[PlannedRule]:
    """單向開通需要的兩條規則：來源出站、目標入站。

    給了 ``ip_by_vmid``／``resource_by_vmid`` 就用預載入的索引（一次批次
    載入給整班用），命中時不逐方向查 IP 與 PVE；索引未命中時退回
    ``find_resource``（未命中會強制重抓一次，剛建立的機器還沒進快取時
    不可直接判缺），找不到仍拋錯、由呼叫端記成防火牆設定失敗。沒給
    索引就照舊逐筆查。
    """
    if ip_by_vmid is None:
        source_ip = _ip_by_vmid(session, source_vmid)
        target_ip = _ip_by_vmid(session, target_vmid)
    else:
        source_ip = ip_by_vmid.get(source_vmid)
        target_ip = ip_by_vmid.get(target_vmid)
    if not source_ip or not target_ip:
        raise RuntimeError("課程機器缺少已預留 IP，無法套用隔離網路")
    # 兩台機器都必須還在：找不到會拋錯，由呼叫端記成防火牆設定失敗
    if resource_by_vmid is None:
        proxmox_service.find_resource(source_vmid)
        proxmox_service.find_resource(target_vmid)
    else:
        for vmid in (source_vmid, target_vmid):
            if vmid not in resource_by_vmid:
                proxmox_service.find_resource(vmid)
    # API 已會把 any／icmp 的 port 清掉，但舊版本存下的連線仍可能帶 port：
    # 照「該協定全開」處理，comment 也跟著用無 port 的寫法，才會跟實際規則一致。
    if protocol not in PORT_PROTOCOLS:
        port = None
    service = protocol if port is None else f"{protocol}/{port}"
    comment = (
        f"{comment_prefix}{str(scope_id)[:8]}:{source_vmid}>{target_vmid}:{service}"
    )
    protocol_fields: dict[str, Any] = {}
    if protocol != "any":
        protocol_fields["proto"] = protocol
    if port is not None:
        protocol_fields["dport"] = str(port)
    return [
        PlannedRule(
            vmid=source_vmid,
            comment=comment,
            # pos 0：管理員設定的額外封鎖網段是 out-DROP，白名單得排在它前面
            rule={
                "type": "out",
                "action": "ACCEPT",
                "pos": 0,
                "dest": target_ip,
                **protocol_fields,
            },
        ),
        PlannedRule(
            vmid=target_vmid,
            comment=comment,
            rule={
                "type": "in",
                "action": "ACCEPT",
                "source": source_ip,
                **protocol_fields,
            },
        ),
    ]


def apply_class_topology(
    session: Session,
    *,
    class_id: uuid.UUID,
    enrollment_ids: set[uuid.UUID] | None = None,
) -> list[str]:
    """把版本的機器互通策略實體化成每位學生自己那組機器上的規則。

    explicit：只開老師畫的連線，沒畫就完全隔離。
    segment：共用邏輯網段的機器全協定全埠互通（舊行為）。

    不同學生的機器之間靠各自的 policy_in=DROP 隔離，這裡不會跨學生開通。

    ``enrollment_ids`` 給了就只處理這幾列名單（中途加入的學生建好機器時用），
    同學的機器與服務發布都不會碰；``None`` 處理全班，空集合代表一個人都不處理。
    """
    nodes = {
        row.id: row
        for row in session.exec(
            select(TeachingClassMachineNode).where(
                TeachingClassMachineNode.class_id == class_id
            )
        ).all()
    }
    network_by_key = {node.node_key: node.network for node in nodes.values()}
    teaching_class = session.get(TeachingClass, class_id)
    version_id = teaching_class.course_version_id if teaching_class else None
    edges = (
        list(
            session.exec(
                select(CourseEnvironmentEdge).where(
                    CourseEnvironmentEdge.version_id == version_id
                )
            ).all()
        )
        if version_id
        else []
    )
    peer_policy = peer_policy_for_version(session, version_id)
    enrollment_query = select(TeachingClassStudent).where(
        TeachingClassStudent.class_id == class_id
    )
    if enrollment_ids is not None:
        enrollment_query = enrollment_query.where(
            col(TeachingClassStudent.id).in_(enrollment_ids)
        )
    enrollments = session.exec(enrollment_query).all()
    # 全班機器一次以 IN 載入再依名單列分組（vmid／狀態讀 batch task）；
    # 使用者也一次載入，不逐學生查。
    machines_by_enrollment: dict[uuid.UUID, list[TeachingClassStudentMachine]] = {
        enrollment.id: [] for enrollment in enrollments
    }
    if enrollments:
        for row in session.exec(
            select(TeachingClassStudentMachine).where(
                col(TeachingClassStudentMachine.class_student_id).in_(
                    [enrollment.id for enrollment in enrollments]
                )
            )
        ).all():
            if row.class_student_id in machines_by_enrollment:
                machines_by_enrollment[row.class_student_id].append(row)
    users_by_id: dict[uuid.UUID, User] = {}
    if enrollments:
        users_by_id = {
            user.id: user
            for user in session.exec(
                select(User).where(
                    col(User.id).in_([enrollment.user_id for enrollment in enrollments])
                )
            ).all()
        }
    # 先算好每位學生的機器與方向，IP 與資源索引才知道一次要載哪些；
    # 沒有任何方向時不查 IP 也不抓資源清單（同舊行為：不規劃就不用）。
    student_plans: list[
        tuple[
            TeachingClassStudent,
            dict[str, int],
            list[tuple[int, int, str, int | None]],
        ]
    ] = []
    scope_vmids: set[int] = set()
    for enrollment in enrollments:
        machines = [
            row
            for row in machines_by_enrollment[enrollment.id]
            if row.vmid is not None and row.status == "completed"
        ]
        vmid_by_key = {
            nodes[row.machine_node_id].node_key: row.vmid
            for row in machines
            if row.machine_node_id in nodes and row.vmid is not None
        }
        scope_vmids.update(row.vmid for row in machines if row.vmid is not None)
        student_plans.append(
            (
                enrollment,
                vmid_by_key,
                list(
                    topology_directions(
                        peer_policy=peer_policy,
                        edges=edges,
                        vmid_by_key=vmid_by_key,
                        network_by_key=network_by_key,
                    )
                ),
            )
        )
    ip_by_vmid: dict[int, str] | None = None
    resource_by_vmid: dict[int, dict[str, Any]] | None = None
    if any(directions for _enrollment, _vmid_by_key, directions in student_plans):
        try:
            ip_by_vmid = _ips_by_vmid(session, scope_vmids)
            resource_by_vmid = proxmox_service.list_all_resources_by_vmid()
        except Exception:
            # 預載入失敗（例如全部 PVE 連線都失敗）不可中斷後續流程：
            # 退回逐筆路徑，讓每個方向各自記錯、保護 VMID，
            # 仍回傳錯誤清單給呼叫端，不讓例外往上拋。
            logger.exception(
                "Failed to preload class topology index class_id=%s", class_id
            )
            ip_by_vmid = None
            resource_by_vmid = None

    errors: list[str] = []
    planned: list[PlannedRule] = []
    plan_failed_vmids: set[int] = set()

    def plan(
        source_vmid: int, target_vmid: int, protocol: str, port: int | None
    ) -> None:
        try:
            planned.extend(
                plan_one_way(
                    session,
                    scope_id=class_id,
                    comment_prefix=COMMENT_PREFIX,
                    source_vmid=source_vmid,
                    target_vmid=target_vmid,
                    protocol=protocol,
                    port=port,
                    ip_by_vmid=ip_by_vmid,
                    resource_by_vmid=resource_by_vmid,
                )
            )
        except Exception:
            logger.exception(
                "Failed to plan class firewall rule class_id=%s source_vmid=%s target_vmid=%s",
                class_id,
                source_vmid,
                target_vmid,
            )
            errors.append(
                f"{source_vmid} → {target_vmid}: firewall configuration failed"
            )
            # 這兩個方向沒算出來，同步時不可把它們既有的規則當孤兒刪掉
            plan_failed_vmids.add(source_vmid)
            plan_failed_vmids.add(target_vmid)

    for enrollment, vmid_by_key, directions in student_plans:
        student = users_by_id.get(enrollment.user_id)
        if student is not None:
            errors.extend(
                course_publication_service.apply_for_machines(
                    session,
                    version_id=teaching_class.course_version_id,
                    vmid_by_key=vmid_by_key,
                    owner=student,
                )
            )
        for source_vmid, target_vmid, protocol, port in directions:
            plan(source_vmid, target_vmid, protocol, port)

    errors.extend(
        sync_scope_rules(
            comment_prefix=COMMENT_PREFIX,
            scope_vmids=scope_vmids,
            planned=planned,
            delete_protected_vmids=plan_failed_vmids,
        )
    )
    return errors
