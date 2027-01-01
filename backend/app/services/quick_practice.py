"""Launch and inspect fixed, multi-machine quick-practice environments."""

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlmodel import Session, col, func, select

from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    DeletionRequest,
    DeletionRequestStatus,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    TeachingClassMachineNode,
    User,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import get_with_trashed, with_trashed
from app.repositories import mining as mining_repo
from app.repositories import resource as resource_repo
from app.schemas import VMRequestCreate
from app.services.scheduling.recurrence import get_schedule_policy
from app.services.template import password_policy
from app.services.vm import pending_capacity, vm_request_service

MAX_ACTIVE_SESSIONS_PER_USER = 1
MAX_SESSIONS_PER_24_HOURS = 3
RECLAIM_GRACE = timedelta(minutes=30)
TOPOLOGY_REPAIR_TIMEOUT = timedelta(minutes=15)
QUICK_NETWORK_COMMENT_PREFIX = "SkyLab:practice-net:"
#: 可以拿來開快速練習的課程環境 usage_scope
QUICK_PRACTICE_SCOPES = ("quick_practice", "both")
#: reconcile_session 寫進 last_error 的前綴；lifecycle 看到它就直接整組回收
MACHINE_FAILURE_PREFIX = "機器建立失敗："
#: 從未交付的拓撲失敗也算建立失敗：計次時排除，回收時保留前綴
TOPOLOGY_FAILURE_PREFIX = "網路設定失敗："
#: 回收錯誤接在建立失敗訊息後面的分隔標記；每次回收只保留「這一輪」的回收錯誤
_RECLAIM_ERROR_MARKER = "；回收錯誤："
#: 機器與拓撲都好了、只差對外網址：環境照常交給學生，背景重試發布
PUBLICATION_PENDING_PREFIX = "對外網址尚未設定完成："
#: 對外網址重試的間隔。Gateway 連不上時每次嘗試都要等 SSH 逾時，不能每輪都試
PUBLICATION_RETRY_INTERVAL = timedelta(minutes=2)
#: practice id → 下次可以重試發布的時間（各行程各自記；重啟後立刻重試一次無妨）
_publication_retry_at: dict[uuid.UUID, datetime] = {}
#: 刪除單失敗後下一次重試的間隔，依失敗次數遞增（最後一級之後維持最後一級）
_DELETION_RETRY_DELAYS = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=60),
)
#: 刪除失敗達到這個次數時記 ERROR，讓管理員處理
_DELETION_RETRY_ALERT_COUNT = 3
logger = logging.getLogger(__name__)


def _ip_reservation_prefix(practice_id: uuid.UUID) -> str:
    return f"quick:{practice_id}:"


def _ip_reservation_key(practice_id: uuid.UUID, node_key: str) -> str:
    return f"{_ip_reservation_prefix(practice_id)}{node_key}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _ensure_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _environment_for_version(
    session: Session, version: CourseEnvironmentVersion
) -> CourseEnvironment:
    # 練習可能在環境被移進回收桶之後才建立；序列化時要用回收桶版讀取，
    # 否則一筆已回收環境的練習就會讓整份清單回 404。
    environment = get_with_trashed(session, CourseEnvironment, version.environment_id)
    if environment is None:
        raise NotFoundError(t("quick_practice.environment_not_found"))
    return environment


def _latest_published_version(
    session: Session, environment_id: uuid.UUID
) -> CourseEnvironmentVersion | None:
    return session.exec(
        select(CourseEnvironmentVersion)
        .where(
            CourseEnvironmentVersion.environment_id == environment_id,
            CourseEnvironmentVersion.status == CourseEnvironmentVersionStatus.published,
        )
        .order_by(col(CourseEnvironmentVersion.version).desc())
    ).first()


def get_published_template(
    session: Session, *, environment_id: uuid.UUID
) -> tuple[CourseEnvironment, CourseEnvironmentVersion]:
    """提供為快速練習就代表任何登入者都拿得到。

    開放對象（audience 與班級白名單）已整個移除，快速練習不分對象。
    """
    environment = session.get(CourseEnvironment, environment_id)
    if environment is None or environment.usage_scope not in QUICK_PRACTICE_SCOPES:
        raise NotFoundError(t("quick_practice.template_not_found"))
    version = _latest_published_version(session, environment.id)
    if version is None:
        raise NotFoundError(t("quick_practice.published_version_not_found"))
    return environment, version


def list_published_templates(
    session: Session,
) -> list[tuple[CourseEnvironment, CourseEnvironmentVersion]]:
    environments = session.exec(
        select(CourseEnvironment)
        .where(col(CourseEnvironment.usage_scope).in_(QUICK_PRACTICE_SCOPES))
        .order_by(col(CourseEnvironment.updated_at).desc())
    ).all()
    result: list[tuple[CourseEnvironment, CourseEnvironmentVersion]] = []
    for environment in environments:
        version = _latest_published_version(session, environment.id)
        if version is not None:
            result.append((environment, version))
    return result


def nodes_for_version(
    session: Session, *, version_id: uuid.UUID
) -> list[CourseEnvironmentNode]:
    return list(
        session.exec(
            select(CourseEnvironmentNode)
            .where(CourseEnvironmentNode.version_id == version_id)
            .order_by(col(CourseEnvironmentNode.sort_order))
        ).all()
    )


def _session_machine_rows(
    session: Session, *, practice_id: uuid.UUID
) -> list[tuple[QuickPracticeSessionMachine, VMRequest, CourseEnvironmentNode]]:
    """每台機器配上它的申請單與來源節點。

    名稱、角色、類型與排序不另存在 session machine 上，一律從 Session 所屬
    （已發佈、不可再改）版本的同 node_key 節點讀，避免複製出第二份。
    """
    return list(
        session.exec(
            select(QuickPracticeSessionMachine, VMRequest, CourseEnvironmentNode)
            .join(VMRequest, QuickPracticeSessionMachine.vm_request_id == VMRequest.id)
            .join(
                QuickPracticeSession,
                col(QuickPracticeSession.id) == col(QuickPracticeSessionMachine.session_id),
            )
            .join(
                CourseEnvironmentNode,
                sa.and_(
                    col(CourseEnvironmentNode.version_id)
                    == col(QuickPracticeSession.environment_version_id),
                    col(CourseEnvironmentNode.node_key)
                    == col(QuickPracticeSessionMachine.node_key),
                ),
            )
            .where(QuickPracticeSessionMachine.session_id == practice_id)
            .order_by(col(CourseEnvironmentNode.sort_order))
        ).all()
    )


def _apply_session_topology(
    session: Session, *, practice: QuickPracticeSession
) -> tuple[list[str], list[str]]:
    """Materialize one student's published topology as idempotent firewall rules.

    回傳 (拓撲防火牆錯誤, 對外發布錯誤)。兩者分開：防火牆沒套好代表機器之間
    該通的不通、不該通的可能通，環境不能交出去；對外網址只是少了從外網連進來
    的入口，機器本身可以用，交給背景重試即可。
    """
    # Local import avoids a module cycle with the VM scheduling coordinator.
    from app.services.teaching import class_network_service

    rows = _session_machine_rows(session, practice_id=practice.id)
    machines_by_key = {
        machine.node_key: request
        for machine, request, _node in rows
        if request.vmid is not None
        and request.provisioning_status == VMProvisioningStatus.completed
    }
    nodes = nodes_for_version(session, version_id=practice.environment_version_id)
    edges = list(
        session.exec(
            select(CourseEnvironmentEdge).where(
                CourseEnvironmentEdge.version_id == practice.environment_version_id
            )
        ).all()
    )
    peer_policy = class_network_service.peer_policy_for_version(
        session, practice.environment_version_id
    )
    vmid_by_key = {
        key: request.vmid
        for key, request in machines_by_key.items()
        if request.vmid is not None
    }
    network_by_key = {node.node_key: node.network for node in nodes}
    # 與正式班級共用同一套展開規則（explicit 連線／segment 同網段互通）
    directions = class_network_service.topology_directions(
        peer_policy=peer_policy,
        edges=edges,
        vmid_by_key=vmid_by_key,
        network_by_key=network_by_key,
    )

    errors: list[str] = []
    planned = []
    plan_failed_vmids: set[int] = set()
    scope_vmids = {
        request.vmid for request in machines_by_key.values() if request.vmid is not None
    }
    for source_vmid, target_vmid, protocol, port in directions:
        try:
            planned.extend(
                class_network_service.plan_one_way(
                    session,
                    scope_id=practice.id,
                    comment_prefix=QUICK_NETWORK_COMMENT_PREFIX,
                    source_vmid=source_vmid,
                    target_vmid=target_vmid,
                    protocol=protocol,
                    port=port,
                )
            )
        except Exception:
            logger.exception(
                "Failed to apply quick-practice topology session=%s source=%s target=%s",
                practice.id,
                source_vmid,
                target_vmid,
            )
            errors.append(f"{source_vmid} → {target_vmid}: topology failed")
            # 這兩個方向沒算出來，同步時不可把它們既有的規則當孤兒刪掉
            plan_failed_vmids.add(source_vmid)
            plan_failed_vmids.add(target_vmid)
    # 同步而非只建立：重試換過 vmid 的機器會留下指向舊 IP 的白名單
    errors.extend(
        class_network_service.sync_scope_rules(
            comment_prefix=QUICK_NETWORK_COMMENT_PREFIX,
            scope_vmids=scope_vmids,
            planned=planned,
            delete_protected_vmids=plan_failed_vmids,
        )
    )

    # 「外網 → 機器」的宣告：每位學生各配一個網址，重複執行會略過已發布的
    from app.services.teaching import course_publication_service

    publication_errors: list[str] = []
    owner = session.get(User, practice.user_id)
    if owner is not None:
        try:
            publication_errors = course_publication_service.apply_for_machines(
                session,
                version_id=practice.environment_version_id,
                vmid_by_key=vmid_by_key,
                owner=owner,
            )
        except Exception:
            logger.exception(
                "Failed to publish quick-practice services session=%s", practice.id
            )
            publication_errors = ["publishing failed"]
    return errors, publication_errors


def _lock_practice(
    session: Session, *, practice_id: uuid.UUID
) -> QuickPracticeSession | None:
    """鎖住練習列並讀取資料庫裡的最新狀態。

    ``populate_existing`` 必要：呼叫端可能已在同一個 session 載入過這列，
    只靠 ``with_for_update()`` 不會覆寫已載入物件的屬性，鎖到之後看到的
    仍是等待前的舊值。套拓撲途中若有 commit 釋放列鎖，寫入前也要再用
    這裡重新上鎖重看，否則學生在中途按結束的 reclaiming 會被蓋回 ready。
    """
    return session.exec(
        select(QuickPracticeSession)
        .where(QuickPracticeSession.id == practice_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def _lock_environment(
    session: Session, *, environment_id: uuid.UUID
) -> CourseEnvironment | None:
    """鎖住環境列並讀取最新狀態。

    初始讀取到寫入練習之間要等容量鎖並打 PVE，期間環境可能被移進回收桶；
    ``populate_existing`` 加上回收桶過濾後，移入回收桶的列會回 None。
    鎖到 commit 前不放，讓刪除環境的 UPDATE 等這筆交易結束。
    """
    return session.exec(
        select(CourseEnvironment)
        .where(CourseEnvironment.id == environment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def reconcile_session(
    session: Session, *, practice_id: uuid.UUID
) -> QuickPracticeSession | None:
    """Advance creating sessions after all machine workers have completed.

    The row lock makes concurrent final machine callbacks idempotent. Topology
    failures remain retryable by the periodic lifecycle scheduler.
    """
    practice = _lock_practice(session, practice_id=practice_id)
    if practice is None or practice.status in {"reclaiming", "reclaimed"}:
        return practice

    rows = _session_machine_rows(session, practice_id=practice.id)
    if not rows:
        return practice
    failed = [
        node.name
        for _machine, request, node in rows
        if request.provisioning_status == VMProvisioningStatus.failed
    ]
    if failed:
        practice.status = "partial_failed"
        practice.last_error = MACHINE_FAILURE_PREFIX + "、".join(failed)
        session.add(practice)
        return practice

    completed = all(
        request.vmid is not None
        and request.provisioning_status == VMProvisioningStatus.completed
        for _machine, request, _node in rows
    )
    if not completed:
        practice.status = "creating"
        session.add(practice)
        return practice
    if practice.topology_applied_at is not None:
        practice.status = "ready"
        practice.last_error = None
        session.add(practice)
        return practice
    now = _utc_now()
    if _publication_pending(practice) and now < _publication_retry_at.get(
        practice.id, now
    ):
        # 只差對外網址、還沒到重試時間：不必每輪都重套拓撲、重連 Gateway
        return practice

    # 已交給學生的練習（上次拓撲套好、只差對外網址）：這次重試的暫時錯誤
    # 不能把它降級成 partial_failed，否則 lifecycle 會以機器建好時間起算的
    # 修復期限立刻回收整組，學生正在用的環境當場消失。
    was_delivered = practice.status == "ready" or _publication_pending(practice)
    try:
        topology_errors, publication_errors = _apply_session_topology(
            session, practice=practice
        )
    except Exception:
        # 讀資料或打 PVE 的意外錯誤：記成拓撲失敗，交給修復期限處理，
        # 不讓例外往上丟把整個 callback 回滾、session 永遠停在 creating
        logger.exception("Failed to reconcile quick-practice session %s", practice.id)
        session.rollback()
        topology_errors, publication_errors = ["topology failed"], []

    # _apply_session_topology 發布對外服務時，nat_rule／reverse_proxy 倉儲會
    # 在同一個 session 上 commit，上面拿到的列鎖因此已釋放；例外分支的
    # rollback 也會放掉鎖。寫入結果前重新上鎖重看狀態：中途已被結束的練習
    # （reclaiming／reclaimed）直接返回，不要把狀態蓋回 ready。
    practice = _lock_practice(session, practice_id=practice_id)
    if practice is None or practice.status in {"reclaiming", "reclaimed"}:
        return practice

    if topology_errors and was_delivered:
        # 重試時碰到暫時錯誤：維持 ready 與待發布訊息，排下一次重試，
        # 不要進入修復期限的回收判斷（到期時 lifecycle 仍會回收）。
        practice.status = "ready"
        practice.last_error = (
            PUBLICATION_PENDING_PREFIX
            + "；".join(publication_errors or topology_errors)
        )[:2000]
        _publication_retry_at[practice.id] = now + PUBLICATION_RETRY_INTERVAL
    elif topology_errors:
        practice.status = "partial_failed"
        practice.last_error = (
            TOPOLOGY_FAILURE_PREFIX + "；".join(topology_errors + publication_errors)
        )[:2000]
    elif publication_errors:
        # 機器與防火牆都好了：環境照常交給學生，對外網址在背景補。
        # topology_applied_at 維持空值，lifecycle 才會再進來重試發布
        practice.status = "ready"
        practice.last_error = (
            PUBLICATION_PENDING_PREFIX + "；".join(publication_errors)
        )[:2000]
        _publication_retry_at[practice.id] = now + PUBLICATION_RETRY_INTERVAL
    else:
        practice.status = "ready"
        practice.topology_applied_at = now
        practice.last_error = None
        _publication_retry_at.pop(practice.id, None)
    session.add(practice)
    return practice


def _publication_pending(practice: QuickPracticeSession) -> bool:
    return (practice.last_error or "").startswith(PUBLICATION_PENDING_PREFIX)


def _machines_ready_at(session: Session, practice: QuickPracticeSession) -> datetime:
    """整組機器最後一台建好的時間；拓撲修復期限從這裡起算。

    從 session 建立時間算的話，機器 clone 比較久（排隊、完整複製）時，第一次
    套拓撲就已經超過期限，一次暫時性錯誤就整組回收，等於沒有修復時間。
    """
    latest = session.exec(
        select(func.max(Resource.created_at))
        .join(
            QuickPracticeSessionMachine,
            col(QuickPracticeSessionMachine.vm_request_id) == col(Resource.request_id),
        )
        .where(QuickPracticeSessionMachine.session_id == practice.id)
    ).one()
    return _ensure_utc(latest or practice.created_at)


def reconcile_for_request(session: Session, *, request_id: uuid.UUID) -> None:
    practice_id = session.exec(
        select(QuickPracticeSessionMachine.session_id).where(
            QuickPracticeSessionMachine.vm_request_id == request_id
        )
    ).first()
    if practice_id is not None:
        reconcile_session(session, practice_id=practice_id)


def _resources_for_session(
    session: Session, *, practice_id: uuid.UUID, include_trashed: bool = False
) -> list[Resource]:
    """這次練習的機器。回收時要連資源回收桶裡的一起算（``include_trashed``）。"""
    statement = (
        select(Resource)
        .join(
            QuickPracticeSessionMachine,
            QuickPracticeSessionMachine.vm_request_id == Resource.request_id,
        )
        .where(QuickPracticeSessionMachine.session_id == practice_id)
    )
    if include_trashed:
        statement = with_trashed(statement)
    return list(session.exec(statement).all())


_UNSTARTED_PROVISIONING = {
    VMProvisioningStatus.idle,
    VMProvisioningStatus.pending,
    VMProvisioningStatus.blocked,
}
_OPEN_REQUEST_STATUSES = {VMRequestStatus.pending, VMRequestStatus.approved}


def _clone_in_flight(request: VMRequest, *, now: datetime) -> bool:
    """clone 正在 worker 上跑：running 且未超過 stale 門檻。"""
    from app.services.scheduling import policy as scheduling_policy

    return (
        request.provisioning_status == VMProvisioningStatus.running
        and not scheduling_policy.is_provisioning_stale(
            request.provisioning_started_at, now=now
        )
    )


def _settle_unstarted_machines(
    session: Session, *, practice_id: uuid.UUID
) -> bool:
    """取消還沒開始 clone 的機器申請單；回傳是否仍有 clone 在進行。

    回收只看得到已經有 Resource 的機器。還在排隊的申請單若維持 approved，
    排程器之後照樣會 clone，session 卻已標 reclaimed、IP 預留也放掉了，那台
    機器就沒人回收。沒開始的直接取消（worker 開跑前會檢查 status ==
    approved）；正在 clone 的（running 且未逾時，或被 worker 鎖住）不能動，
    交給下一輪 lifecycle 等它建好再排刪除。
    """
    now = _utc_now()
    in_flight = False
    cancellable: list[uuid.UUID] = []
    for _machine, request, _node in _session_machine_rows(session, practice_id=practice_id):
        if request.vmid is not None or request.status not in _OPEN_REQUEST_STATUSES:
            continue
        if _clone_in_flight(request, now=now):
            in_flight = True
        elif request.provisioning_status in _UNSTARTED_PROVISIONING or (
            # 逾時的 running 視同沒開始：worker 真的還在跑的話，完成時看到
            # 非 approved 會自己把機器收掉。
            request.provisioning_status == VMProvisioningStatus.running
        ) or (
            # 沒有 vmid 的 failed 建機：IP 預留回收時已釋放，重試不可能成功
            # （allocate_ip 找不到預留就丟 ConflictError），留在 approved／
            # failed 只會在「我的申請」留著一定失敗的重試按鈕。
            request.provisioning_status == VMProvisioningStatus.failed
        ):
            cancellable.append(request.id)
    if not cancellable:
        return in_flight

    # SKIP LOCKED：worker 正拿著鎖準備 clone 的單不等它，視為進行中。
    locked = session.exec(
        select(VMRequest)
        .where(col(VMRequest.id).in_(cancellable))
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    if len(locked) < len(cancellable):
        in_flight = True
    for request in locked:
        if request.vmid is not None or request.status not in _OPEN_REQUEST_STATUSES:
            continue
        if _clone_in_flight(request, now=now):
            in_flight = True
            continue
        request.status = VMRequestStatus.cancelled
        # 終態不再建機：密碼材料（Windows 的可還原密文與雜湊）一併清掉，
        # 不能像走 repository 的終態路徑一樣保留到永遠
        request.password = None
        request.password_hash = None
        if request.provisioning_status != VMProvisioningStatus.failed:
            request.provisioning_status = VMProvisioningStatus.idle
        # provisioning_error 保留，供查詢時看得到建機失敗的原因
        request.review_comment = "Cancelled by quick-practice reclaim"
        session.add(request)
    session.commit()
    return in_flight


def _mark_reclaimed(session: Session, practice: QuickPracticeSession) -> None:
    from app.services.network import ip_management_service

    # 先寫下已回收、再刪預留，順序不能反過來。綁著機器的預留這裡刪不到，要等那台
    # 機器的 IP 釋放時才處理（建機失敗、機器還可能在 PVE 上的，會晚十幾分鐘以上）；
    # ``ip_management_service.release_ip`` 那時鎖住這一列看練習結束了沒。這裡先寫
    # （flush 之後這一列就鎖著），它看到的是已結束、不會把預留還原回來；它先的話，
    # 這裡等它提交，接著刪掉它還原好的預留
    practice.status = "reclaimed"
    practice.reclaimed_at = _utc_now()
    session.add(practice)
    session.flush()
    ip_management_service.release_reservations_by_prefix(
        session,
        _ip_reservation_prefix(practice.id),
    )
    _publication_retry_at.pop(practice.id, None)


def _failed_deletion_backoff(
    session: Session, *, vmid: int, since: datetime | None = None
) -> tuple[int, datetime | None]:
    """回傳 (已失敗的刪除單數, 下次可以再建刪除單的時間)。

    沒有失敗紀錄時第二個值為 None。PVE 端持續刪不掉時，process_lifecycle
    每輪都建新單只會洗版背景任務與推播；依失敗次數遞增間隔，失敗達到
    門檻時由呼叫端記 ERROR 並寫進 last_error。

    VMID 會被重複使用，刪除單不會清掉：只算 ``since``（這台機器建立時間）
    之後建立的失敗單，別台舊機器留下的失敗不能算到這台頭上。
    """
    conditions = [
        DeletionRequest.vmid == vmid,
        DeletionRequest.status == DeletionRequestStatus.failed,
    ]
    if since is not None:
        conditions.append(DeletionRequest.created_at >= _ensure_utc(since))
    rows = session.exec(select(DeletionRequest).where(*conditions)).all()
    if not rows:
        return 0, None
    latest = max(_ensure_utc(row.completed_at or row.created_at) for row in rows)
    delay = _DELETION_RETRY_DELAYS[
        min(len(rows) - 1, len(_DELETION_RETRY_DELAYS) - 1)
    ]
    return len(rows), latest + delay


def _queue_session_reclaim(
    session: Session, *, practice: QuickPracticeSession
) -> int:
    """Queue all remaining resources through the normal idempotent delete path."""
    from app.services.proxmox import proxmox_service
    from app.services.resource import (
        deletion_service,
        machine_trash,
        resource_service,
    )

    # 先鎖住練習列再改狀態：reconcile_session 在套拓撲途中可能還沒寫入，
    # 若這裡不鎖、對方在寫入前也沒重看，就可能把 reclaiming 蓋回 ready。
    locked = _lock_practice(session, practice_id=practice.id)
    if locked is None or locked.status == "reclaimed":
        return 0
    practice = locked

    in_flight = _settle_unstarted_machines(session, practice_id=practice.id)
    # 結束練習是系統回收，直接刪：被管理員刪到資源回收桶的機器也一起收走，
    # 不然它還佔著 PVE 與 IP，練習卻已經算回收完了
    resources = _resources_for_session(
        session, practice_id=practice.id, include_trashed=True
    )
    # 有未結案挖礦事件的機器先不刪（回收桶裡的也留在回收桶）：刪掉會連存證快照一起
    # 消失，管理員就無從審核。這組停在 reclaiming，結案後由 process_lifecycle 收掉
    under_review = mining_repo.list_open_incident_vmids(session=session)
    for resource in resources:
        if resource.trashed_at is not None and resource.vmid not in under_review:
            machine_trash.restore_machine(session=session, resource=resource)
    if not resources:
        if in_flight:
            # 還有機器在 clone：保留 IP 預留、停在 reclaiming，
            # process_lifecycle 每輪會再進來，等它建好就排刪除。
            practice.status = "reclaiming"
            practice.reclaim_started_at = practice.reclaim_started_at or _utc_now()
        else:
            _mark_reclaimed(session, practice)
        session.add(practice)
        session.commit()
        return 0

    practice.status = "reclaiming"
    practice.reclaim_started_at = practice.reclaim_started_at or _utc_now()
    session.add(practice)
    session.commit()
    active = deletion_service.list_active_for_vmids(
        session=session,
        vmids=[resource.vmid for resource in resources],
    )
    queued = 0
    errors: list[str] = []
    for resource in resources:
        # rollback 會讓 ORM 物件過期，進迴圈就先把 vmid 取出來
        vmid = resource.vmid
        if vmid in active:
            continue
        if vmid in under_review:
            errors.append(f"VMID {vmid} 有待審核的挖礦事件，審核完才會回收")
            continue
        failed_count, retry_at = _failed_deletion_backoff(
            session,
            vmid=vmid,
            since=_ensure_utc(resource.created_at)
            if resource.created_at is not None
            else None,
        )
        if retry_at is not None and _utc_now() < retry_at:
            alert_message = f"VMID {vmid} 刪除持續失敗（{failed_count} 次）"
            if failed_count >= _DELETION_RETRY_ALERT_COUNT and alert_message not in (
                practice.last_error or ""
            ):
                # 退避期間每輪都會進來；同一失敗次數只記一次 ERROR，
                # 寫進 last_error 之後就不再重複記，等次數變多才再記。
                logger.error(
                    "Quick-practice deletion keeps failing session=%s vmid=%s "
                    "failures=%s next_retry=%s",
                    practice.id,
                    vmid,
                    failed_count,
                    retry_at.isoformat(),
                )
            errors.append(alert_message)
            continue
        try:
            resource_info = proxmox_service.find_resource(vmid)
        except NotFoundError:
            # 非 strict 的 find_resource 會略過連不上的連線：NotFound 不代表
            # 機器真的不存在。清孤兒紀錄前先逐一確認所有連線（含停用中）
            # 都沒有這台，確認不了就留在 reclaiming 等下一輪，不要刪 DB 紀錄
            # 並釋放 IP（與 request_deletion／purge_trashed_machine 相同）。
            try:
                deletion_service.ensure_vm_absent_everywhere(
                    session, vmid
                )
            except Exception:
                logger.exception(
                    "Cannot confirm quick-practice resource is gone "
                    "session=%s vmid=%s",
                    practice.id,
                    vmid,
                )
                errors.append(f"VMID {vmid} 無法排入回收")
                continue
            try:
                resource_service.delete_orphan_db_record(
                    session=session,
                    vmid=vmid,
                    user_id=practice.user_id,
                )
                session.commit()
            except Exception:
                # Gateway 清理失敗時資源列與規則還在：回滾後記成失敗、下一輪重試，
                # 不能讓這一台擋住同一次練習其他機器的回收
                session.rollback()
                logger.exception(
                    "Failed to clean up orphan quick-practice resource "
                    "session=%s vmid=%s",
                    practice.id,
                    vmid,
                )
                errors.append(f"VMID {vmid} 無法排入回收")
                continue
            continue
        except Exception:
            logger.exception(
                "Failed to inspect quick-practice resource session=%s vmid=%s",
                practice.id,
                vmid,
            )
            errors.append(f"VMID {vmid} 無法排入回收")
            continue

        deletion = deletion_service.create_deletion_request(
            session=session,
            user_id=practice.user_id,
            vmid=vmid,
            resource_info=resource_info,
            purge=True,
            force=True,
        )
        deletion_service.enqueue_processing(session=session, req=deletion)
        queued += 1


    refreshed = _lock_practice(session, practice_id=practice.id)
    if refreshed is not None and refreshed.status != "reclaimed":
        if not in_flight and not _resources_for_session(
            session, practice_id=practice.id, include_trashed=True
        ):
            _mark_reclaimed(session, refreshed)
        elif errors:
            reclaim_errors = "；".join(errors)
            if (refreshed.last_error or "").startswith(
                (MACHINE_FAILURE_PREFIX, TOPOLOGY_FAILURE_PREFIX)
            ):
                # 機器建立失敗或網路設定失敗的標記是計次排除的依據，回收的暫時錯誤
                # 只接在後面，不可蓋掉前綴，否則這組練習會被誤計次。每次只保留
                # 「這一輪」的回收錯誤、取代上一輪接的那段，不可累加，否則欄位
                # 被接滿後新訊息進不去、依「訊息不在 last_error」做的去重就失效。
                current_error = refreshed.last_error or ""
                matched_prefix = (
                    MACHINE_FAILURE_PREFIX
                    if current_error.startswith(MACHINE_FAILURE_PREFIX)
                    else TOPOLOGY_FAILURE_PREFIX
                )
                base = current_error.split(_RECLAIM_ERROR_MARKER, 1)[0]
                suffix = _RECLAIM_ERROR_MARKER + reclaim_errors
                # 先截建立失敗訊息本身，確保回收錯誤一定放得進 2000 字；
                # 回收錯誤本身就超過上限時，至少保留前綴與截斷後的回收錯誤。
                available = 2000 - len(suffix)
                if available < len(matched_prefix):
                    refreshed.last_error = (matched_prefix + suffix)[:2000]
                else:
                    refreshed.last_error = base[:available] + suffix
            else:
                refreshed.last_error = reclaim_errors[:2000]
        session.add(refreshed)
        session.commit()
    return queued


def process_lifecycle() -> int:
    """Reconcile topology and reclaim expired quick-practice sessions."""
    from app.core.db import engine

    now = _utc_now()
    with Session(engine) as session:
        candidate_ids = list(
            session.exec(
                select(QuickPracticeSession.id)
                .where(
                    QuickPracticeSession.reclaimed_at.is_(None),  # type: ignore[union-attr]
                    sa.or_(
                        QuickPracticeSession.topology_applied_at.is_(None),  # type: ignore[union-attr]
                        QuickPracticeSession.expires_at <= now,
                        QuickPracticeSession.status.in_(  # type: ignore[union-attr]
                            ["stopping", "reclaiming"]
                        ),
                    ),
                )
                .order_by(col(QuickPracticeSession.created_at))
                .limit(200)
            ).all()
        )

    processed = 0
    for practice_id in candidate_ids:
        try:
            with Session(engine) as session:
                practice = session.get(QuickPracticeSession, practice_id)
                if practice is None or practice.reclaimed_at is not None:
                    continue
                expires_at = _ensure_utc(practice.expires_at)
                if practice.status == "reclaiming":
                    # 學生提前結束時還沒到期。不先收尾的話會掉進下面的
                    # reconcile 分支（對 reclaiming 直接 return），session 就卡到
                    # expires_at + RECLAIM_GRACE，期間佔住「同時一組」名額無法重開。
                    _queue_session_reclaim(session, practice=practice)
                    processed += 1
                    continue
                if now < expires_at:
                    reconciled = reconcile_session(
                        session,
                        practice_id=practice.id,
                    )
                    session.commit()
                    if (
                        reconciled is not None
                        and reconciled.status == "partial_failed"
                        and (
                            (reconciled.last_error or "").startswith(
                                MACHINE_FAILURE_PREFIX
                            )
                            or now
                            >= _machines_ready_at(session, reconciled)
                            + TOPOLOGY_REPAIR_TIMEOUT
                        )
                    ):
                        # Do not hand a partial environment to the student.
                        # Provisioning workers already had their bounded retry.
                        # Topology gets a bounded repair window. If either can
                        # no longer recover, reclaim successful siblings too.
                        _queue_session_reclaim(session, practice=reconciled)
                    processed += 1
                    continue
                if now < expires_at + RECLAIM_GRACE:
                    practice.status = "stopping"
                    session.add(practice)
                    session.commit()
                    processed += 1
                    continue
                _queue_session_reclaim(session, practice=practice)
                processed += 1
        except Exception:
            logger.exception(
                "Quick-practice lifecycle failed for session %s", practice_id
            )
    return processed


def _node_disk_gb(session: Session, node: CourseEnvironmentNode) -> int:
    """節點磁碟的實際大小，含來源範本下限；容量預檢與申請單共用同一個值。"""
    # 頂層 import 會與 provisioning_service 互相相依
    from app.services.proxmox import provisioning_service

    return provisioning_service.clone_source_disk_gb(session, node)


def _hostname_label(node: CourseEnvironmentNode) -> str:
    """機器名轉成合法的主機名片段。

    用 ``name`` 而不是 ``node_key``：後者是編輯器產生的 ``node-<timestamp>``，
    放進主機名比流水號更難讀。名稱是老師自己取的，才帶得出「哪台是哪台」。
    """
    cleaned = re.sub(r"[^a-z0-9]+", "-", (node.name or "").lower()).strip("-")
    # 截斷後可能斷在連字號上，再修一次尾巴；純中文名會清空，退回流水號
    return cleaned[:24].strip("-") or f"m{node.sort_order + 1}"


def _machine_request(
    *,
    session: Session,
    node: CourseEnvironmentNode,
    environment: CourseEnvironment,
    practice_session_id: uuid.UUID,
    now: datetime,
    expires_at: datetime,
) -> VMRequestCreate:
    is_lxc = node.resource_type.lower() == "lxc"
    template: VMTemplate | None = None
    if node.source_type == "template" and node.source_template_id:
        template = session.get(VMTemplate, node.source_template_id)
        if template is None or template.status != VMTemplateStatus.ready:
            raise BadRequestError(
                t("quick_practice.machine_template_not_ready", name=node.name)
            )

    template_id: int | None = None
    ostemplate: str | None = None
    storage = node.custom_storage or "local-lvm"
    username: str | None = None
    if template is not None:
        template_id = template.pve_vmid
        storage = template.storage or storage
        if not is_lxc:
            username = "student"
    elif is_lxc:
        ostemplate = node.custom_image_ref
    else:
        try:
            template_id = int(node.custom_image_ref or "0")
        except ValueError as exc:
            raise BadRequestError(
                t("quick_practice.machine_template_invalid", name=node.name)
            ) from exc
        username = node.custom_username or "student"

    disk_gb = _node_disk_gb(session, node)
    return VMRequestCreate(
        reason=f"Quick practice environment: {environment.name[:120]}",
        resource_type="lxc" if is_lxc else "vm",
        hostname=f"practice-{practice_session_id.hex[:6]}-{_hostname_label(node)}",
        cores=node.cpu,
        memory=node.memory_mb,
        # 範本的密碼平台設不了就沿用範本內的密碼（None）；否則發隨機密碼，
        # 會真的套用並存進 resources 憑證卡片
        password=password_policy.resolve_login_password(template=template),
        storage=storage,
        environment_type=f"快速練習｜{environment.name}",
        os_info=node.name,
        mode="immediate",
        start_at=now,
        end_at=expires_at,
        ostemplate=ostemplate,
        rootfs_size=disk_gb if is_lxc else None,
        template_id=template_id,
        disk_size=None if is_lxc else disk_gb,
        username=username,
    )


def _session_has_live_request(session: Session, item: QuickPracticeSession) -> bool:
    requests = list(
        session.exec(
            select(VMRequest)
            .join(
                QuickPracticeSessionMachine,
                QuickPracticeSessionMachine.vm_request_id == VMRequest.id,
            )
            .where(QuickPracticeSessionMachine.session_id == item.id)
        ).all()
    )
    return any(
        request.status == VMRequestStatus.approved
        and (
            request.vmid is not None
            or request.provisioning_status != VMProvisioningStatus.failed
        )
        for request in requests
    )


def _assert_publications_ready(
    session: Session, *, version_id: uuid.UUID
) -> None:
    """環境有「外網 → 機器」宣告時，開機器前先確認發布需要的設定都在。

    只檢查設定，不實際連 Gateway：設定缺了（Gateway 沒設、Cloudflare 沒設、
    zone 不在、配號池沒設或用完）重試也不會好，建了機器只是白開；Gateway
    暫時連不上則交給建好後的背景重試，不擋學生開環境。
    """
    from app.repositories import gateway_config as gw_repo
    from app.services.network import nat_service, reverse_proxy_service
    from app.services.teaching import course_publication_service

    publications = course_publication_service.list_for_version(
        session, version_id=version_id
    )
    if not publications:
        return
    gateway = gw_repo.get_gateway_config(session)
    if gateway is None or not gateway.host or not gateway.encrypted_private_key:
        raise BadRequestError(t("quick_practice.publication_gateway_not_ready"))

    domain_zones = {
        str(item.zone_id) for item in publications if item.mode == "domain"
    }
    if domain_zones:
        context = reverse_proxy_service.get_reverse_proxy_setup_context(session)
        if not context.enabled:
            raise BadRequestError(
                t(
                    "quick_practice.publication_domain_not_ready",
                    reason="；".join(context.reasons),
                )
            )
        if not domain_zones <= {zone.id for zone in context.zones}:
            raise BadRequestError(t("quick_practice.publication_zone_missing"))

    needed: dict[str, int] = {}
    for item in publications:
        if item.mode != "domain":
            needed[item.protocol] = needed.get(item.protocol, 0) + 1
    for protocol, count in needed.items():
        free = nat_service.count_free_external_ports(session, protocol)
        if free is None:
            raise BadRequestError(t("quick_practice.publication_port_pool_missing"))
        if free < count:
            raise BadRequestError(
                t(
                    "quick_practice.publication_port_pool_full",
                    protocol=protocol.upper(),
                    needed=count,
                    free=free,
                )
            )


def _assert_cluster_capacity(
    session: Session,
    *,
    nodes: list[CourseEnvironmentNode],
    user_id: uuid.UUID,
    until: datetime | None = None,
) -> dict[uuid.UUID, str]:
    """開機器前先確認叢集放得下整組，放不下就直接擋下；回傳每台機器的落點。

    與班級容量預檢同一套算法（已分配規格、同叢集、逐節點、儲存區試放），
    只是把這組機器當成「一位學生」的班級來算。不先檢查的話，要等建機失敗
    才知道，已經建好的那幾台又得整組回收。

    回傳 {課程節點 id: 節點名}。建申請單時照這份落點放，和班級建機照預留
    落點建是同一個道理：預檢是先選「所有機器都建得起來的叢集」再分節點；
    若改讓每台機器自己選點，第一台會依自己的範本挑叢集，後面的機器被綁到
    那個叢集卻可能根本建不起來，預檢說可行、開環境卻失敗。

    ``until`` 是這組的到期時間：只扣在這之前開始的已核准申請，下週才開始的
    排程申請不會擋到現在要開的練習。
    """
    from app.services.teaching import class_capacity_service

    machines = [
        TeachingClassMachineNode(
            id=node.id,
            # 只用來算容量，不會寫進資料庫
            class_id=uuid.UUID(int=0),
            node_key=node.node_key,
            source_type=node.source_type,
            source_template_id=node.source_template_id,
            custom_image_ref=node.custom_image_ref,
            name=node.name,
            role=node.role,
            resource_type=node.resource_type,
            cpu=node.cpu,
            memory_mb=node.memory_mb,
            disk_gb=_node_disk_gb(session, node),
            network=node.network,
            sort_order=node.sort_order,
        )
        for node in nodes
    ]
    _plan, placements, issues = class_capacity_service._evaluate_cluster_capacity(
        session, nodes=machines, student_ids=[user_id], until=until
    )
    if issues:
        raise BadRequestError(
            t("quick_practice.cluster_capacity_insufficient", detail="；".join(issues))
        )
    return {
        node_id: per_student[user_id]
        for node_id, per_student in placements.items()
        if per_student.get(user_id)
    }


def launch(
    session: Session, *, user, environment_id: uuid.UUID
) -> QuickPracticeSession:
    environment, version = get_published_template(
        session, environment_id=environment_id
    )
    nodes = nodes_for_version(session, version_id=version.id)
    if not nodes:
        raise BadRequestError(t("quick_practice.template_no_machines"))
    _assert_publications_ready(session, version_id=version.id)

    # 容量預檢到申請單寫入（commit）之間不讓別的分配插隊：兩位學生同時開，
    # 都會讀到同一份剩餘容量。要在任何列鎖之前拿（見 pending_capacity）。
    pending_capacity.lock_allocation(session)
    # Serialize launches for one user so simultaneous clicks cannot bypass the
    # one-active-session and rolling 24-hour limits.
    locked_user = session.exec(
        select(User).where(User.id == user.id).with_for_update()
    ).one_or_none()
    if locked_user is None:
        raise NotFoundError(t("quick_practice.user_not_found"))

    # 初始讀取之後、容量預檢之前重讀環境：期間老師可能已把它移進回收桶。
    # 鎖住這列到 commit，刪除環境的 UPDATE 會等這筆交易；重讀到的列若已被
    # 過濾掉（回收桶）或 usage_scope 已改，不再開新練習。版本是發佈後不可變的，
    # 只需確認它仍是發佈狀態。
    locked_environment = _lock_environment(session, environment_id=environment.id)
    if (
        locked_environment is None
        or locked_environment.trashed_at is not None
        or locked_environment.usage_scope not in QUICK_PRACTICE_SCOPES
        or version.status != CourseEnvironmentVersionStatus.published
    ):
        raise NotFoundError(t("quick_practice.template_not_found"))
    environment = locked_environment

    now = _utc_now()
    active_sessions = list(
        session.exec(
            select(QuickPracticeSession).where(
                QuickPracticeSession.user_id == user.id,
                QuickPracticeSession.expires_at > now,
                QuickPracticeSession.status != "reclaimed",
            )
        ).all()
    )
    if sum(_session_has_live_request(session, item) for item in active_sessions) >= MAX_ACTIVE_SESSIONS_PER_USER:
        raise BadRequestError(t("quick_practice.active_session_exists"))

    # 只排除真正沒交付的練習（機器建立失敗或網路設定失敗）：last_error
    # 還會殘留「對外網址尚未設定完成」與回收時的暫時錯誤，這些練習學生
    # 已經用過，計次時要算，否則 24 小時上限可以無限重開。
    recent_count = session.exec(
        select(func.count(col(QuickPracticeSession.id))).where(
            QuickPracticeSession.user_id == user.id,
            QuickPracticeSession.created_at >= now - timedelta(hours=24),
            sa.not_(
                sa.and_(
                    QuickPracticeSession.status == "reclaimed",
                    sa.or_(
                        func.coalesce(
                            col(QuickPracticeSession.last_error), ""
                        ).like(MACHINE_FAILURE_PREFIX + "%"),
                        func.coalesce(
                            col(QuickPracticeSession.last_error), ""
                        ).like(TOPOLOGY_FAILURE_PREFIX + "%"),
                    ),
                )
            ),
        )
    ).one()
    if int(recent_count or 0) >= MAX_SESSIONS_PER_24_HOURS:
        raise BadRequestError(t("quick_practice.daily_limit_reached"))

    if environment.max_concurrent_sessions:
        version_ids = list(
            session.exec(
                select(CourseEnvironmentVersion.id).where(
                    CourseEnvironmentVersion.environment_id == environment.id
                )
            ).all()
        )
        running = [
            item
            for item in session.exec(
                select(QuickPracticeSession).where(
                    col(QuickPracticeSession.environment_version_id).in_(version_ids),
                    QuickPracticeSession.expires_at > now,
                    QuickPracticeSession.status != "reclaimed",
                )
            ).all()
            if _session_has_live_request(session, item)
        ]
        if len(running) >= environment.max_concurrent_sessions:
            raise BadRequestError(
                t(
                    "quick_practice.environment_full",
                    max=environment.max_concurrent_sessions,
                )
            )

    # 快速練習是固定配置的環境機器，不計入個人配額：quota_service 算用量、算預約與
    # 建機前的檢查都會略過（我的資源頁的配額卡片也是這樣寫）；這裡若再拿個人配額擋，
    # 學生會看到「配額不足」卻怎麼算都對不上。上限由同時一組、24 小時 3 次與叢集容量
    # 預檢管。
    duration_hours = get_schedule_policy(session=session).practice_session_hours
    expires_at = now + timedelta(hours=duration_hours)
    target_nodes = _assert_cluster_capacity(
        session, nodes=nodes, user_id=user.id, until=expires_at
    )

    practice = QuickPracticeSession(
        user_id=user.id,
        environment_version_id=version.id,
        expires_at=expires_at,
        status="creating",
    )
    session.add(practice)
    session.flush()

    # Reserve the entire environment's concrete IPs before creating any
    # machine request. IP shortage therefore rolls back the same launch
    # transaction instead of leaving a partial multi-machine environment.
    from app.services.network import ip_management_service

    ip_management_service.reserve_ips(
        session,
        teaching_class_id=None,
        reservation_keys=[
            _ip_reservation_key(practice.id, node.node_key) for node in nodes
        ],
    )

    request_ids: list[uuid.UUID] = []
    requester_id = user.id
    for node in nodes:
        request_in = _machine_request(
            session=session,
            node=node,
            environment=environment,
            practice_session_id=practice.id,
            now=now,
            expires_at=practice.expires_at,
        )
        db_request = vm_request_service.create_quick_practice_request(
            session=session,
            request_in=request_in,
            user=user,
            # 整組共用 Session id 當群組鍵：placement 會把後續機器限制在
            # 第一台所在的叢集（同叢集跨節點靠同一個 bridge 互通），拓樸 edge
            # 才有實際連通性可言。
            placement_group_id=practice.id,
            # 預檢替整組選好的落點；第一台也照它放，叢集才會是整組都建得起來的那個
            target_node=target_nodes.get(node.id),
        )
        session.add(
            QuickPracticeSessionMachine(
                session_id=practice.id,
                vm_request_id=db_request.id,
                node_key=node.node_key,
            )
        )
        request_ids.append(db_request.id)

    session.commit()
    session.refresh(practice)
    for request_id in request_ids:
        vm_request_service.submit_course_provision(
            session, request_id=request_id, user_id=requester_id
        )
    return practice



def end_session(
    session: Session, *, user, practice_id: uuid.UUID
) -> QuickPracticeSession:
    """學生自己結束練習：立刻回收整組，不必等到期。

    只有本人或管理員能結束；建立次數已經計入 24 小時上限，提早結束只釋放
    資源與「同時一組」的名額，不會退還次數。
    """
    # 鎖住練習列再判斷：reconcile_session 套拓撲途中若已釋放列鎖，
    # 兩邊都要鎖同一列才不會互相蓋掉對方的狀態。
    practice = _lock_practice(session, practice_id=practice_id)
    if practice is None or (practice.user_id != user.id and not is_admin(user)):
        raise NotFoundError(t("quick_practice.session_not_found"))
    if practice.status in {"reclaiming", "reclaimed"} or practice.reclaimed_at:
        return practice
    _queue_session_reclaim(session, practice=practice)
    session.refresh(practice)
    return practice


def list_sessions(
    session: Session, *, user_id: uuid.UUID | None = None
) -> list[QuickPracticeSession]:
    now = _utc_now()
    sessions_with_resources = select(QuickPracticeSessionMachine.session_id).join(
        Resource,
        Resource.request_id == QuickPracticeSessionMachine.vm_request_id,
    )
    statement = select(QuickPracticeSession).where(
        QuickPracticeSession.status != "reclaimed",
        sa.or_(
            QuickPracticeSession.expires_at > now,
            col(QuickPracticeSession.id).in_(sessions_with_resources),
        )
    )
    if user_id is not None:
        statement = statement.where(QuickPracticeSession.user_id == user_id)
    return list(
        session.exec(
            statement.order_by(col(QuickPracticeSession.created_at).desc()).limit(100)
        ).all()
    )


_TEARDOWN_STATUSES = frozenset({"stopping", "reclaiming", "reclaimed"})


def serialize_session(session: Session, item: QuickPracticeSession) -> dict:
    version = session.get(CourseEnvironmentVersion, item.environment_version_id)
    if version is None:
        raise NotFoundError(t("quick_practice.version_not_found"))
    environment = _environment_for_version(session, version)
    rows = _session_machine_rows(session, practice_id=item.id)
    # 對外網址直接讀反向代理紀錄，清單頁不打 Proxmox
    from app.services.teaching import course_publication_service

    vmids = [request.vmid for _machine, request, _node in rows if request.vmid is not None]
    public_urls = course_publication_service.public_urls_by_vmid(session, vmids)
    forward_endpoints = course_publication_service.forward_endpoints_by_vmid(
        session, vmids
    )
    machines = []
    for machine, request, node in rows:
        if request.vmid is not None:
            status = "running" if request.provisioning_status == VMProvisioningStatus.completed else "provisioning"
        elif request.provisioning_status == VMProvisioningStatus.failed:
            status = "failed"
        else:
            status = "provisioning"
        machines.append(
            {
                "id": machine.id,
                "node_key": machine.node_key,
                "name": node.name,
                "role": node.role,
                "resource_type": node.resource_type,
                "request_id": request.id,
                "vmid": request.vmid,
                "status": status,
                "node": request.actual_node or request.assigned_node or request.desired_node,
                "ip_address": (
                    resource_repo.get_cached_ip_address(session=session, vmid=request.vmid)
                    if request.vmid is not None
                    else None
                ),
                "os_info": request.os_info,
                "public_url": public_urls.get(request.vmid) if request.vmid else None,
                "forward_endpoints": (
                    forward_endpoints.get(request.vmid, []) if request.vmid else []
                ),
            }
        )
    statuses = {machine["status"] for machine in machines}
    machine_group_status = (
        "failed"
        if statuses == {"failed"}
        else "partial_failed"
        if "failed" in statuses
        else "running"
        if statuses == {"running"}
        else "provisioning"
    )
    group_status = practice_status = item.status or "creating"
    if practice_status == "creating":
        group_status = machine_group_status
        # Even when every VM exists, the environment stays provisioning until
        # the topology coordinator has completed successfully.
        if machine_group_status == "running" and item.topology_applied_at is None:
            group_status = "provisioning"
    elif practice_status == "ready":
        group_status = "running"
    # 環境在收尾（準備回收／回收中／已回收）時，每台機器都跟著環境狀態。
    # 機器狀態原本只看各自的建立進度：還沒建好、或 clone 到一半就被結束的機器會一直是
    # provisioning，清單就變成環境「回收中」、底下的機器卻寫「開通中」
    if practice_status in _TEARDOWN_STATUSES:
        for machine in machines:
            machine["status"] = practice_status
    return {
        "id": item.id,
        "kind": "quick_practice",
        "kind_label": "快速練習",
        "title": environment.name,
        "environment_id": environment.id,
        "environment_version_id": version.id,
        "version": version.version,
        "status": group_status,
        "created_at": item.created_at,
        "expires_at": item.expires_at,
        "topology_applied_at": item.topology_applied_at,
        "reclaim_started_at": item.reclaim_started_at,
        "error": item.last_error,
        # 機器可以用、只差對外網址（背景重試中）
        "publication_pending": _publication_pending(item),
        "machines": machines,
    }
