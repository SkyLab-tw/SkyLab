"""教室權限檢查與 session 編排（DB session 由呼叫端注入）。

權限模型：
- 觀看（monitor）：老師只能看自己正式班級中的學生機器。
- 直播（broadcast）：需 CLASSROOM_MONITOR + 班級擁有者，
  且直播源 VM 是自己的（admin bypass）。
"""

import asyncio
import logging
import uuid
from typing import Any, Protocol

from sqlmodel import Session, col, select

from app.core.authorizers import (
    require_classroom_monitor,
    require_resource_access,
    require_teaching_access,
)
from app.core.db import end_read_transaction, run_db_in_threadpool
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    BatchProvisionTask,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
)
from app.repositories import resource as resource_repo
from app.schemas.classroom import ClassroomStudent, ClassroomVm
from app.services.classroom.presence import classroom_presence_hub
from app.services.classroom.vnc_session_manager import (
    ClassroomSession,
    SessionMode,
    vnc_session_manager,
)
from app.services.proxmox import proxmox_service

logger = logging.getLogger(__name__)


class _BroadcastFinder(Protocol):
    def find_broadcast_for_classes(
        self, class_ids: set[uuid.UUID]
    ) -> ClassroomSession | None:
        """回傳這些班級目前進行中的廣播 session（無則 None）。"""


class _SessionLister(Protocol):
    def list_sessions(self) -> list[ClassroomSession]:
        """目前所有進行中的 session 快照。"""


# ---------------------------------------------------------------------------
# 權限檢查
# ---------------------------------------------------------------------------


def _require_active_class(
    session: Session, user: User, class_id: uuid.UUID
) -> TeachingClass:
    teaching_class = session.get(TeachingClass, class_id)
    if teaching_class is None:
        raise NotFoundError(t("classroom.teaching_class_not_found"))
    require_teaching_access(user, teaching_class.owner_id)
    if teaching_class.status != TeachingClassStatus.active:
        raise BadRequestError(t("classroom.class_not_ready"))
    return teaching_class


def require_can_watch_class(
    session: Session, user: User, class_id: uuid.UUID, vmid: int
) -> TeachingClassStudentMachine:
    """教師只能觀看自己班級中已建立的 QEMU 機器。

    班級的 owner_id 不會因為帳號被降為學生而改變，所以還要確認
    「上課監看」權限，不能只看是不是班級擁有者。
    """
    require_classroom_monitor(user, detail=t("classroom.monitor_forbidden"))
    _require_active_class(session, user, class_id)
    machine = session.exec(
        select(TeachingClassStudentMachine)
        .join(
            TeachingClassStudent,
            TeachingClassStudentMachine.class_student_id == TeachingClassStudent.id,
        )
        .join(
            BatchProvisionTask,
            col(BatchProvisionTask.id) == col(TeachingClassStudentMachine.batch_task_id),
        )
        .where(
            TeachingClassStudent.class_id == class_id,
            BatchProvisionTask.vmid == vmid,
        )
    ).first()
    if machine is None:
        raise PermissionDeniedError(t("classroom.machine_not_in_class"))
    # 被刪到資源回收桶的學生機器，建機紀錄還掛在班級名下（這裡查的不是資源列），
    # 但它不能再被觀看或接管
    if resource_repo.is_resource_trashed(session=session, vmid=vmid):
        raise NotFoundError(t("classroom.resource_not_found", vmid=vmid))
    node = session.get(TeachingClassMachineNode, machine.machine_node_id)
    if node is None or node.resource_type.lower() == "lxc":
        raise BadRequestError(t("classroom.watch_vm_only"))
    return machine


def require_can_broadcast_class(
    session: Session, user: User, class_id: uuid.UUID, vmid: int
) -> None:
    """班級擁有者可將自己的 QEMU 示範機直播給班級。"""
    require_classroom_monitor(user, detail=t("classroom.monitor_forbidden"))
    _require_active_class(session, user, class_id)
    resource = session.get(Resource, vmid)
    if resource is None:
        raise NotFoundError(t("classroom.resource_not_found", vmid=vmid))
    require_resource_access(
        user,
        resource.user_id,
        detail=t("classroom.broadcast_own_vm_only"),
    )


def get_class_ids_of_user(session: Session, user_id: uuid.UUID) -> set[uuid.UUID]:
    """使用者作為學生或擁有者所屬、且仍在開課中的正式班級。

    準備中或已封存的班級不該再收到直播事件，也不該被算進「我的班級」：
    課都結束了，舊班級的 session 還能推到學生畫面上就太奇怪了。
    """
    member_ids = session.exec(
        select(TeachingClassStudent.class_id)
        .join(TeachingClass, col(TeachingClassStudent.class_id) == TeachingClass.id)
        .where(
            TeachingClassStudent.user_id == user_id,
            TeachingClass.status == TeachingClassStatus.active,
        )
    ).all()
    owned_ids = session.exec(
        select(TeachingClass.id).where(
            TeachingClass.owner_id == user_id,
            TeachingClass.status == TeachingClassStatus.active,
        )
    ).all()
    return set(member_ids) | set(owned_ids)


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------


def list_class_students(
    session: Session,
    class_id: uuid.UUID,
    user: User,
    *,
    cluster_resources: list[dict[str, Any]],
    online_user_ids: set[uuid.UUID] | None = None,
) -> list[ClassroomStudent]:
    """班級學生及其固定多機器，供班級內的上課監看使用。

    ``online_user_ids`` 由呼叫端在 event loop 上先讀好（presence hub 不是
    thread-safe），這樣其餘的 DB 查詢可以整段丟到 worker thread；沒給時就地讀取。
    """
    _require_active_class(session, user, class_id)
    enrollments = list(
        session.exec(
            select(TeachingClassStudent)
            .where(
                TeachingClassStudent.class_id == class_id,
                TeachingClassStudent.status != INSTRUCTOR_ENROLLMENT_STATUS,
            )
            .order_by(TeachingClassStudent.joined_at)
        ).all()
    )
    enrollment_ids = [row.id for row in enrollments]
    user_ids = [row.user_id for row in enrollments]
    users = (
        {
            row.id: row
            for row in session.exec(select(User).where(col(User.id).in_(user_ids))).all()
        }
        if user_ids
        else {}
    )
    machines = (
        list(
            session.exec(
                select(TeachingClassStudentMachine).where(
                    col(TeachingClassStudentMachine.class_student_id).in_(
                        enrollment_ids
                    )
                )
            ).all()
        )
        if enrollment_ids
        else []
    )
    nodes = {
        row.id: row
        for row in session.exec(
            select(TeachingClassMachineNode).where(
                TeachingClassMachineNode.class_id == class_id
            )
        ).all()
    }
    machines_by_enrollment: dict[uuid.UUID, list[TeachingClassStudentMachine]] = {}
    for machine in machines:
        machines_by_enrollment.setdefault(machine.class_student_id, []).append(machine)
    # 在資源回收桶裡的機器不列進監看牆：它已經關機，也不能觀看
    trashed_vmids = resource_repo.trashed_vmids(session=session) if machines else set()
    listing = {
        int(row["vmid"]): row
        for row in cluster_resources
        if row.get("vmid") is not None
    }
    online = (
        online_user_ids
        if online_user_ids is not None
        else classroom_presence_hub.online_user_ids_for_class(class_id)
    )

    result: list[ClassroomStudent] = []
    for enrollment in enrollments:
        account = users.get(enrollment.user_id)
        if account is None:
            continue
        vms: list[ClassroomVm] = []
        for machine in machines_by_enrollment.get(enrollment.id, []):
            node = nodes.get(machine.machine_node_id)
            if machine.vmid is None or node is None or machine.vmid in trashed_vmids:
                continue
            info = listing.get(machine.vmid, {})
            vms.append(
                ClassroomVm(
                    vmid=machine.vmid,
                    node_key=node.node_key,
                    display_label=f"P{int(node.sort_order) + 1}",
                    name=node.name,
                    # 叢集清單沒給這台的電源狀態時就留 None（前端顯示 unknown），
                    # 不能退回建機紀錄的狀態，那不是現在的電源狀態
                    status=info.get("status"),
                    vm_type=node.resource_type.lower(),
                )
            )
        result.append(
            ClassroomStudent(
                user_id=account.id,
                email=account.email,
                full_name=account.full_name,
                vms=sorted(vms, key=lambda row: row.vmid),
                online=account.id in online,
            )
        )
    return result


def list_class_broadcast_sources(
    session: Session,
    class_id: uuid.UUID,
    user: User,
    *,
    cluster_resources: list[dict[str, Any]],
) -> list[ClassroomVm]:
    """列出教師自己的執行中 QEMU，作為班級直播來源。"""
    _require_active_class(session, user, class_id)
    owned = list(session.exec(select(Resource).where(Resource.user_id == user.id)).all())
    listing = {
        int(row["vmid"]): row
        for row in cluster_resources
        if row.get("vmid") is not None
    }
    result = []
    for resource in owned:
        info = listing.get(resource.vmid, {})
        if info.get("type") == "lxc" or info.get("status") != "running":
            continue
        result.append(
            ClassroomVm(
                vmid=resource.vmid,
                name=info.get("name") or f"VM {resource.vmid}",
                status="running",
                vm_type=info.get("type") or "qemu",
            )
        )
    return result


def get_live_for_user(
    session: Session,
    user: User,
    *,
    manager: _BroadcastFinder = vnc_session_manager,
) -> ClassroomSession | None:
    """學生自己班級進行中的 broadcast session（沒有則 None）。"""
    return manager.find_broadcast_for_classes(get_class_ids_of_user(session, user.id))


def list_taken_over_vmids_for_user(
    session: Session,
    user: User,
    *,
    manager: _SessionLister | None = None,
) -> list[int]:
    """使用者自己的機器中，目前正被老師接管（monitor session 有控制者）的 vmid。

    學生端重連後用這份清單重建「老師接管中」覆蓋，不必等下一個事件。
    """
    lister = manager if manager is not None else vnc_session_manager
    controlled = {
        live.vmid
        for live in lister.list_sessions()
        if live.mode is SessionMode.monitor and live.controller_user_id is not None
    }
    if not controlled:
        return []
    owned = session.exec(
        select(Resource.vmid).where(
            Resource.user_id == user.id,
            col(Resource.vmid).in_(controlled),
        )
    ).all()
    return sorted(int(vmid) for vmid in owned)


def list_sessions_for(user: User) -> list[ClassroomSession]:
    """admin 看全部；其他人只看自己發起的。"""
    sessions = vnc_session_manager.list_sessions()
    if is_admin(user):
        return sessions
    return [s for s in sessions if s.started_by == user.id]


# ---------------------------------------------------------------------------
# 編排（session 生命週期 + 事件推播）
# ---------------------------------------------------------------------------


def _event(event_type: str, session: ClassroomSession) -> dict[str, Any]:
    return {
        "type": event_type,
        "session_id": session.id,
        "vmid": session.vmid,
        "class_id": str(session.class_id),
    }


def _check_watch_and_release(
    session: Session, user: User, class_id: uuid.UUID, vmid: int
) -> None:
    """觀看權限檢查（須在 worker thread 執行），結束時釋放讀取交易。

    檢查完就讓出連線：後面等 PVE 連線與 RFB 握手的期間不能抱著交易。
    """
    try:
        require_can_watch_class(session, user, class_id, vmid)
    finally:
        end_read_transaction(session)


def _check_broadcast_and_release(
    session: Session, user: User, class_id: uuid.UUID, vmid: int
) -> None:
    """直播權限檢查（須在 worker thread 執行），結束時釋放讀取交易。"""
    try:
        require_can_broadcast_class(session, user, class_id, vmid)
    finally:
        end_read_transaction(session)


def _lookup_class_name(session: Session, class_id: uuid.UUID) -> str | None:
    """查別班的名稱（須在 worker thread 執行），結束時釋放讀取交易。"""
    try:
        teaching_class = session.get(TeachingClass, class_id)
        return teaching_class.name if teaching_class is not None else None
    finally:
        end_read_transaction(session)


def _check_operator_and_lookup_owner(
    session: Session,
    user: User,
    live: ClassroomSession,
    *,
    detail: str,
    require_monitor: bool = False,
) -> uuid.UUID | None:
    """操作者資格檢查與學生帳號查詢（須在 worker thread 執行），結束時釋放讀取交易。

    擁有者 id 在交易結束前先取成區域變數，後續的推播 await 不再碰 session。
    """
    try:
        _require_session_operator(
            session, user, live, detail=detail, require_monitor=require_monitor
        )
        resource = session.get(Resource, live.vmid)
        return resource.user_id if resource is not None else None
    finally:
        end_read_transaction(session)


async def start_class_watch(
    session: Session, user: User, vmid: int, class_id: uuid.UUID
) -> ClassroomSession:
    await run_db_in_threadpool(
        _check_watch_and_release, session, user, class_id, vmid
    )
    existing = vnc_session_manager.get_session_for_vmid(vmid)
    if (
        existing is not None
        and existing.mode is SessionMode.monitor
        and existing.class_id == class_id
        and (existing.started_by == user.id or is_admin(user))
        and existing.subscriber_count == 0
    ):
        # 重新整理或離開頁面後再點同一位學生：沿用還沒收掉、也沒人掛著的
        # 觀看 session，不要回 409 讓老師卡在一個看不到、也停不掉的 session 上。
        # 還有人在看時不沿用：後來的人關視窗會把正在觀看的人一併踢掉，
        # 改讓 start_session 回 409，兩人各自重開即可
        return existing
    return await vnc_session_manager.start_session(
        vmid=vmid,
        mode=SessionMode.monitor,
        class_id=class_id,
        started_by=user.id,
    )


async def start_class_broadcast(
    session: Session, user: User, vmid: int, class_id: uuid.UUID
) -> ClassroomSession:
    await run_db_in_threadpool(
        _check_broadcast_and_release, session, user, class_id, vmid
    )
    # 這台機器若正被別的班級直播或監看，manager 只會回一個不說是哪一班的
    # 409，老師在新班級既看不到、也停不掉。先查出那個班級的名稱說清楚；
    # 已經是自己班的既有 session 交給 manager 照常回衝突。
    existing = vnc_session_manager.get_session_for_vmid(vmid)
    if existing is not None and existing.class_id != class_id:
        other_name = await run_db_in_threadpool(
            _lookup_class_name, session, existing.class_id
        )
        if other_name is not None:
            raise ConflictError(
                t(
                    "classroom.broadcast_session_in_other_class",
                    vmid=vmid,
                    class_name=other_name,
                )
            )
    # 直播上游一律用 qemu 路徑取 VNC ticket，LXC 只能在這裡擋下；
    # 放過去會在 PVE 才以誤導的 502 失敗
    info = await asyncio.to_thread(proxmox_service.find_resource, vmid)
    if str(info.get("type") or "").lower() == "lxc":
        raise BadRequestError(t("classroom.broadcast_vm_only"))
    live = await vnc_session_manager.start_session(
        vmid=vmid,
        mode=SessionMode.broadcast,
        class_id=class_id,
        started_by=user.id,
    )
    await classroom_presence_hub.broadcast_to_class(
        class_id, _event("live_started", live)
    )
    return live


def _require_session_operator(
    session: Session,
    user: User,
    live: ClassroomSession,
    *,
    detail: str,
    require_monitor: bool = False,
) -> None:
    """重新確認操作者仍有資格動這個 session。

    session 可能開了一整堂課，期間老師的權限或班級擁有者是會變的；
    開場時檢查過不代表現在還成立，每次操作都要重新問一次。
    ``require_monitor`` 只給接管用：停止 session 刻意不要求「上課監看」權限，
    讓被降級的發起者仍能把殘留的 session 收掉。
    """
    if require_monitor:
        require_classroom_monitor(user, detail=t("classroom.monitor_forbidden"))
    if live.started_by != user.id and not is_admin(user):
        raise PermissionDeniedError(detail)
    teaching_class = session.get(TeachingClass, live.class_id)
    if teaching_class is None:
        # 班級都不在了，讓發起者能把殘留的 session 收掉
        return
    require_teaching_access(user, teaching_class.owner_id, detail=detail)


async def stop_session(session: Session, user: User, session_id: str) -> None:
    """發起者或 admin 可停止；live_stopped 由 on_session_end 統一推播。

    monitor session 還有「呼叫者以外的人」在訂閱時只是「離開」：只釋放
    呼叫者自己的控制權，不收掉整個 session，否則後加入的人關視窗會把
    正在觀看的人一併踢掉；閒置檢查會在最後一位訂閱者離開後收掉。
    判斷看訂閱者的使用者 id 而不是訂閱連線數：呼叫者關視窗時自己的
    連線常常先斷，連線數只剩另一位觀看者時仍不能收掉；同一個人開兩個
    分頁時 id 只有呼叫者自己，沒有別人就照舊收掉。
    """
    live = vnc_session_manager.get_session(session_id)
    if live is None:
        raise NotFoundError(t("classroom.session_not_found"))
    owner_id = await run_db_in_threadpool(
        _check_operator_and_lookup_owner,
        session,
        user,
        live,
        detail=t("classroom.stop_forbidden"),
    )
    has_other_subscriber = any(
        subscriber_id != user.id for subscriber_id in live.subscriber_user_ids
    )
    if live.mode is SessionMode.monitor and has_other_subscriber:
        if live.controller_user_id == user.id:
            await vnc_session_manager.set_controller(session_id, None)
            if owner_id is not None:
                await classroom_presence_hub.send_to_user(
                    owner_id, _event("takeover_stopped", live)
                )
        return
    await vnc_session_manager.stop_session(session_id)


async def set_control(
    session: Session, user: User, session_id: str, action: str
) -> ClassroomSession:
    """接管 / 釋放學生 VM 的控制權（僅 monitor session 發起者或 admin）。"""
    live = vnc_session_manager.get_session(session_id)
    if live is None:
        raise NotFoundError(t("classroom.session_not_found"))
    if live.mode is not SessionMode.monitor:
        raise BadRequestError(t("classroom.control_monitor_only"))
    owner_id = await run_db_in_threadpool(
        _check_operator_and_lookup_owner,
        session,
        user,
        live,
        detail=t("classroom.control_forbidden"),
        require_monitor=True,
    )

    if action == "take":
        await vnc_session_manager.set_controller(session_id, user.id)
        event_type = "takeover_started"
    else:
        await vnc_session_manager.set_controller(session_id, None)
        event_type = "takeover_stopped"

    if owner_id is not None:
        await classroom_presence_hub.send_to_user(
            owner_id, _event(event_type, live)
        )
    updated = vnc_session_manager.get_session(session_id)
    return updated if updated is not None else live


# ---------------------------------------------------------------------------
# session 結束事件（上游關閉 / 手動停止都會經過這裡）
# ---------------------------------------------------------------------------


def _lookup_resource_owner(vmid: int) -> uuid.UUID | None:
    from app.core.db import engine  # 延遲 import：測試環境不一定有 DB 設定

    try:
        with Session(engine) as db:
            resource = db.get(Resource, vmid)
            return resource.user_id if resource else None
    except Exception:
        logger.exception("Failed to look up resource owner for vmid %s", vmid)
        return None


async def _on_session_end(session: ClassroomSession, _reason: str) -> None:
    try:
        if session.mode is SessionMode.broadcast:
            await classroom_presence_hub.broadcast_to_class(
                session.class_id, _event("live_stopped", session)
            )
        elif (
            session.mode is SessionMode.monitor
            and session.controller_user_id is not None
        ):
            # 接管中結束 → 解除學生端的「老師接管中」覆蓋
            # 同步 DB 查詢丟到執行緒：DB 慢或連不上時不能把整個 event loop 凍住
            owner_id = await asyncio.to_thread(_lookup_resource_owner, session.vmid)
            if owner_id is not None:
                await classroom_presence_hub.send_to_user(
                    owner_id, _event("takeover_stopped", session)
                )
    except Exception:
        logger.exception("Classroom session end event push failed")


async def _on_controller_released(session: ClassroomSession) -> None:
    """控制者離線被自動收回控制權 → 解除學生端的「老師接管中」覆蓋。"""
    try:
        owner_id = await asyncio.to_thread(_lookup_resource_owner, session.vmid)
        if owner_id is not None:
            await classroom_presence_hub.send_to_user(
                owner_id, _event("takeover_stopped", session)
            )
    except Exception:
        logger.exception("Classroom controller release event push failed")


vnc_session_manager.on_session_end(_on_session_end)
vnc_session_manager.on_controller_released(_on_controller_released)
