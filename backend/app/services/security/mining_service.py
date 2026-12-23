"""反挖礦偵測掃描與兩段式處置的 I/O 協調層。

決策由 ``mining_policy`` 純函式產生；本模組負責 RRD 抽樣、快照存證、
暫停 VM、警告與通知、以及管理員的 ban/dismiss 審核動作。

處置順序鐵律：快照存證為 best-effort（60 秒逾時、失敗只記 log），
**絕不阻塞暫停** — 暫停才是止血動作。
"""

from __future__ import annotations

import html as html_lib
import logging
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Literal

from sqlmodel import Session, select

from app.core.db import engine
from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError
from app.infrastructure.proxmox.rrd import timeframe_for_window
from app.models import (
    AlertEvent,
    AlertMetric,
    AlertScope,
    AuditAction,
    MiningIncident,
    MiningIncidentStatus,
    Resource,
    TeachingClass,
    TeachingClassStudent,
    User,
)
from app.repositories import governance as governance_repo
from app.repositories import mining as mining_repo
from app.repositories import resource as resource_repo
from app.services.governance.snapshot_cleanup_policy import MINING_SNAPSHOT_PREFIX
from app.services.proxmox import gpu_assignment_service, proxmox_service
from app.services.resource import operation_lease_service
from app.services.security.mining_policy import (
    MiningAction,
    cpu_stats,
    decide_mining_action,
    is_suspend_protected,
)
from app.services.user import audit_service
from app.utils import send_email

logger = logging.getLogger(__name__)

# 每台資源最短重掃間隔 — 限制 RRD 呼叫頻率（挖礦特徵以小時計）。
MINING_RESCAN_MINUTES = 30

# 存證快照最長等待；逾時視同失敗，不阻塞暫停。
SNAPSHOT_WAIT_TIMEOUT_SECONDS = 60.0

# 未結案（待管理員審核）的事件狀態；TTL、閒置偵測與資源告警都以此判斷。
# 唯一定義在 repository（has_open_incident 同用），這裡只是轉出，不另存一份。
OPEN_INCIDENT_STATUSES = mining_repo.OPEN_STATUSES


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def open_incident_vmids(session: Session) -> set[int]:
    """有未結案挖礦事件（detected／suspended）的 vmid（單次查詢）。"""
    return mining_repo.list_open_incident_vmids(session=session)


def _resource_type(pve_type: str) -> Literal["qemu", "lxc"]:
    return "lxc" if pve_type == "lxc" else "qemu"


def _get_user(session: Session, user_id: uuid.UUID) -> User | None:
    return session.get(User, user_id)


# ── 偵測掃描 ──────────────────────────────────────────────────────────────


def _fetch_cpu_stats(
    resource: Resource,
    pve_info: dict[str, Any],
    *,
    window_hours: int,
    now: datetime,
) -> tuple[float, float] | None:
    node = str(pve_info.get("node") or "")
    rtype = _resource_type(str(pve_info.get("type") or ""))
    if not node:
        return None
    rrd = proxmox_service.get_rrd_data(
        node, resource.vmid, rtype, timeframe_for_window(window_hours)
    )
    return cpu_stats(rrd, window_hours=window_hours, now=now)


def _scan_one(
    session: Session,
    resource: Resource,
    pve_info: dict[str, Any],
    config: Any,
    *,
    now: datetime,
) -> bool:
    """掃描單台資源；命中則建事件並處置。回傳是否命中。

    命中時的順序是「先 commit 事件，再動作」：快照／暫停／寄信都是不可
    回復的外部動作，若與建立事件同在一筆交易裡，commit 失敗會讓下一輪
    重掃時整組重放（再拍一次快照、再暫停一次、再寄一次信）。事件先落地
    拿到 id，動作結果（快照名、暫停狀態）再寫回去 commit 一次。

    無論命中/未命中/失敗，一律推進 ``mining_checked_at`` —
    否則低 CPU 的 VM 會永遠佔住最舊清單，其他 VM 輪不到掃描。
    """
    flagged = False
    checked_at_committed = False
    try:
        stats = _fetch_cpu_stats(
            resource,
            pve_info,
            window_hours=config.mining_window_hours,
            now=now,
        )
        action = decide_mining_action(
            avg_cpu=stats[0] if stats else None,
            coverage=stats[1] if stats else 0.0,
            exempt=bool(resource.mining_exempt),
            has_open_incident=mining_repo.has_open_incident(
                session=session, vmid=resource.vmid
            ),
            threshold_percent=config.mining_cpu_threshold_percent,
        )
        if action is MiningAction.flag and stats is not None:
            incident = mining_repo.create_incident(
                session=session,
                vmid=resource.vmid,
                user_id=resource.user_id,
                node=str(pve_info.get("node") or ""),
                resource_type=_resource_type(str(pve_info.get("type") or "")),
                avg_cpu=stats[0],
                window_hours=config.mining_window_hours,
                now=now,
            )
            audit_service.log_action(
                session=session,
                user_id=None,
                vmid=resource.vmid,
                action="mining_detected",
                details=(
                    f"Sustained high CPU {stats[0]:.1f}% over "
                    f"{config.mining_window_hours}h (threshold "
                    f"{config.mining_cpu_threshold_percent:.0f}%)"
                ),
                commit=False,
            )
            # 事件與游標先落地，之後的外部動作才不會因 commit 失敗而重放
            resource.mining_checked_at = now
            session.add(resource)
            session.commit()
            checked_at_committed = True
            flagged = True
            logger.warning(
                "Mining suspected: vmid=%s avg_cpu=%.1f%% window=%dh",
                resource.vmid, stats[0], config.mining_window_hours,
            )
            respond_to_incident(session, incident, resource, config, now=now)
            session.add(incident)
            session.commit()
    except Exception:
        session.rollback()
        logger.exception("Mining scan failed for vmid=%s", resource.vmid)
    finally:
        if not checked_at_committed:
            resource.mining_checked_at = now
            session.add(resource)
            session.commit()
    return flagged


def process_mining_detection() -> int:
    """Scheduler tick：挖礦偵測（每 tick 至多掃 mining_scan_batch_size 台）。"""
    try:
        flagged = 0
        now = _utc_now()
        with Session(engine) as session:
            config = governance_repo.get_governance_config(session=session)
            if not config.mining_detection_enabled:
                return 0

            pve_map = proxmox_service.list_all_resources_by_vmid()
            running_vmids = [
                vmid
                for vmid, info in pve_map.items()
                if str(info.get("status") or "") == "running"
            ]
            candidates = resource_repo.list_mining_scan_candidates(
                session=session,
                vmids=running_vmids,
                checked_before=now - timedelta(minutes=MINING_RESCAN_MINUTES),
                limit=config.mining_scan_batch_size,
            )
            for resource in candidates:
                pve_info = pve_map.get(resource.vmid)
                if pve_info is None:
                    continue
                if _scan_one(session, resource, pve_info, config, now=now):
                    flagged += 1
        return flagged
    except Exception:
        logger.exception("process_mining_detection failed")
        return 0


# ── 自動處置（偵測後立即執行）────────────────────────────────────────────


def _snapshot_evidence(incident: MiningIncident, *, now: datetime) -> str | None:
    """存證快照 — best-effort：逾時/失敗回 None，絕不拋出。"""
    snapname = f"{MINING_SNAPSHOT_PREFIX}{now:%Y%m%d%H%M}"
    try:
        with Session(engine) as session:
            with operation_lease_service.lease(
                session,
                incident.vmid,
                "mining_evidence",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                operation_lease_service.ensure_current_owner(session, incident.vmid)
                proxmox_service.create_snapshot(
                    incident.node,
                    incident.vmid,
                    _resource_type(incident.resource_type),
                    wait_timeout_seconds=SNAPSHOT_WAIT_TIMEOUT_SECONDS,
                    snapname=snapname,
                    description=(
                        f"Mining evidence (auto) — avg CPU {incident.avg_cpu:.1f}% "
                        f"over {incident.window_hours}h"
                    ),
                )
        return snapname
    except Exception:
        logger.warning(
            "Evidence snapshot failed for vmid=%s (continuing to suspend)",
            incident.vmid,
            exc_info=True,
        )
        return None


# 不自動暫停的原因（``_suspend_protected`` 的回傳值；None＝不受保護）：課程機、
# 掛著顯卡、讀不到顯卡狀態
SuspendProtection = Literal["class", "gpu", "gpu_unreadable"]

# 讀不到顯卡狀態而沒有自動暫停時，警告與通知信都附上這句：管理員才看得出這台可能
# 其實沒有顯卡，該人工確認後再決定要不要暫停（課程機、顯卡機的文字不變）
GPU_UNREADABLE_NOTE = "讀不到顯卡狀態，未自動暫停，請人工確認"


def _suspend_protected(
    resource: Resource, *, resource_type: str
) -> SuspendProtection | None:
    """這台為什麼只告警不暫停（規則見 ``mining_policy.is_suspend_protected``）；
    不受保護回 None。

    課程機光看資料列就知道，不讀 PVE；LXC 不會掛顯卡，也不讀。其他機器有沒有顯卡
    看 PVE 上實際掛的（顯卡可以事後加、換、拔，開通它的申請單不準）。讀不到時不能
    確定有沒有顯卡：記 ERROR、這一次不自動暫停（``gpu_unreadable``），存證與通知
    照做，交給管理員判斷；絕不當成沒掛卡而暫停。
    """
    allocation_scope = getattr(resource, "allocation_scope", None)
    teaching_class_id = getattr(resource, "teaching_class_id", None)
    if is_suspend_protected(
        allocation_scope=allocation_scope,
        teaching_class_id=teaching_class_id,
        gpu_mapping_id=None,
    ):
        return "class"
    if resource_type == "lxc":
        return None
    try:
        attached = gpu_assignment_service.attached_mapping_ids(resource.vmid)
    except Exception:
        logger.error(
            "Could not read the GPUs attached to vmid=%s; not auto-suspending it "
            "on mining suspicion (evidence and notifications still go out)",
            resource.vmid,
            exc_info=True,
        )
        return "gpu_unreadable"
    if is_suspend_protected(
        allocation_scope=allocation_scope,
        teaching_class_id=teaching_class_id,
        gpu_mapping_id=next(iter(attached), None),
    ):
        return "gpu"
    return None


def _delete_evidence_snapshot(
    session: Session, incident: MiningIncident
) -> str | None:
    """誤判結案時刪掉存證快照（best-effort）。回傳失敗原因，成功回 None。

    證據對誤判事件沒有價值，留著只會佔用儲存；刪不掉也不擋結案 ——
    ``snapshot_cleanup`` 會在結案滿保留天數後再收一次。
    """
    snapname = incident.snapshot_name
    if not snapname:
        return None
    try:
        with operation_lease_service.lease(
            session,
            incident.vmid,
            "mining_evidence_delete",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            operation_lease_service.ensure_current_owner(session, incident.vmid)
            proxmox_service.delete_snapshot(
                incident.node,
                incident.vmid,
                _resource_type(incident.resource_type),
                snapname,
            )
    except Exception as exc:
        logger.warning(
            "Failed to delete mining evidence snapshot '%s' for vmid=%s: %s",
            snapname, incident.vmid, exc,
        )
        return str(exc)
    audit_service.log_action(
        session=session,
        user_id=None,
        vmid=incident.vmid,
        action="snapshot_delete",
        details=f"Mining evidence snapshot '{snapname}' removed on dismiss",
        commit=False,
    )
    logger.info(
        "Mining evidence snapshot '%s' deleted for vmid=%s (dismissed)",
        snapname, incident.vmid,
    )
    return None


def _append_review_note(note: str | None, extra: str) -> str:
    """把處置錯誤併進 review_note（欄位上限 1024 字）。"""
    parts = [part for part in (note, extra) if part]
    return " | ".join(parts)[:1024]


def _create_alert_event(
    session: Session,
    incident: MiningIncident,
    config: Any,
    *,
    protection: SuspendProtection | None = None,
) -> None:
    from app.services.monitoring.alert_service import connection_id_for_node

    message = (
        f"疑似挖礦：VMID {incident.vmid} 過去 {incident.window_hours} 小時"
        f"平均 CPU {incident.avg_cpu:.1f}%，已觸發自動處置"
    )
    if protection == "gpu_unreadable":
        message += f"；{GPU_UNREADABLE_NOTE}"
    event = AlertEvent(
        scope=AlertScope.vm,
        # 與資源告警同一套鍵：VM 所在節點的連線，多叢集下同號 VM 才不會混在一起
        connection_id=connection_id_for_node(session, incident.node),
        target=str(incident.vmid),
        metric=AlertMetric.cpu,
        value=incident.avg_cpu,
        threshold=config.mining_cpu_threshold_percent,
        message=message,
        created_at=incident.detected_at,
    )
    session.add(event)


def _teacher_emails(session: Session, user_id: uuid.UUID) -> list[str]:
    """使用者所屬正式班級的老師 email。"""
    stmt = (
        select(User.email)
        .join(TeachingClass, TeachingClass.owner_id == User.id)  # type: ignore[arg-type]
        .join(
            TeachingClassStudent,
            TeachingClassStudent.class_id == TeachingClass.id,
        )
        .where(
            TeachingClassStudent.user_id == user_id,
            User.is_active == True,  # noqa: E712
        )
    )
    return [str(e) for e in session.exec(stmt).all() if e]


def _notify_incident(
    session: Session,
    incident: MiningIncident,
    resource: Resource,
    *,
    protection: SuspendProtection | None = None,
) -> None:
    from app.services.monitoring.alert_service import list_active_admin_emails

    recipients = set(list_active_admin_emails(session))
    recipients.update(_teacher_emails(session, incident.user_id))
    owner = resource.user
    # full_name 由使用者自行填寫，放進 HTML 前一律跳脫，避免在官方安全通知裡
    # 夾帶連結或標記
    owner_label = html_lib.escape(
        f"{owner.full_name or owner.email}" if owner is not None else "未知使用者"
    )
    snapshot_label = html_lib.escape(incident.snapshot_name or "失敗")
    subject = f"[SkyLab 安全] VMID {incident.vmid} 疑似挖礦，已自動處置"
    html = (
        f"<p>系統偵測到 VMID {incident.vmid}（擁有者：{owner_label}）"
        f"過去 {incident.window_hours} 小時平均 CPU "
        f"{incident.avg_cpu:.1f}%，疑似挖礦行為。</p>"
        f"<p>已執行：存證快照（{snapshot_label}）、"
        f"{'暫停 VM' if incident.status is MiningIncidentStatus.suspended else '（未暫停）'}。</p>"
        + (
            f"<p>{GPU_UNREADABLE_NOTE}。</p>"
            if protection == "gpu_unreadable"
            else ""
        )
        + "<p>請管理員至「資源監控 → 挖礦事件」確認後決定停權或解除。</p>"
    )
    for email in recipients:
        try:
            send_email(email_to=email, subject=subject, html_content=html)
        except Exception:
            logger.warning(
                "Failed to send mining notification for vmid=%s to %s",
                incident.vmid, email,
            )


def _leased_mining_response(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        session = kwargs.get("session", args[0] if args else None)
        incident = kwargs.get("incident", args[1] if len(args) > 1 else None)
        if session is None or incident is None:
            raise ValueError("mining response requires session and incident")
        with operation_lease_service.lease(
            session,
            incident.vmid,
            "mining_response",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


@_leased_mining_response
def respond_to_incident(
    session: Session,
    incident: MiningIncident,
    resource: Resource,
    config: Any,
    *,
    now: datetime,
) -> None:
    """自動段處置：存證 → 暫停 → 警告 → 通知。

    ``mining_auto_suspend=False`` 時跳過存證與暫停（事件停留 detected，
    仍發警告與通知，處置全人工）。課程機與 GPU 機（以及讀不到顯卡狀態的機器）
    視同 auto_suspend 關閉——但仍拍存證快照，見 ``_suspend_protected``；讀不到
    顯卡狀態時警告與通知信會寫出來。
    """
    protection: SuspendProtection | None = None
    if config.mining_auto_suspend:
        # 先判斷保護再拍存證：判斷要讀 PVE，不依賴快照，放在任何副作用之前
        protection = _suspend_protected(
            resource, resource_type=_resource_type(incident.resource_type)
        )
        incident.snapshot_name = _snapshot_evidence(incident, now=now)
        if protection is not None:
            logger.warning(
                "Mining suspected on protected resource vmid=%s (%s): "
                "evidence snapshot taken, not suspended",
                incident.vmid,
                protection,
            )
        else:
            try:
                action = "suspend" if incident.resource_type == "qemu" else "stop"
                # Evidence is best-effort.  A timed-out snapshot must not
                # prevent the emergency stop; owner and expiry checks still run.
                operation_lease_service.ensure_current_owner(
                    session, incident.vmid, allow_unresolved=True
                )
                proxmox_service.control(
                    incident.node,
                    incident.vmid,
                    _resource_type(incident.resource_type),
                    action,
                )
                incident.status = MiningIncidentStatus.suspended
                incident.suspended_at = now
                audit_service.log_action(
                    session=session,
                    user_id=None,
                    vmid=incident.vmid,
                    action="mining_suspend",
                    details=f"Auto-{action} on mining suspicion",
                    commit=False,
                )
            except Exception:
                logger.exception(
                    "Failed to suspend vmid=%s on mining suspicion (stays detected)",
                    incident.vmid,
                )
    session.add(incident)
    _create_alert_event(session, incident, config, protection=protection)
    _notify_incident(session, incident, resource, protection=protection)


# ── 人工段（管理員審核）──────────────────────────────────────────────────


def _get_open_incident_for_review(
    session: Session, incident_id: uuid.UUID
) -> MiningIncident:
    incident = mining_repo.get_incident(session=session, incident_id=incident_id)
    if incident.status not in OPEN_INCIDENT_STATUSES:
        raise BadRequestError(t("mining.incident_already_closed"))
    return incident


def ban_incident(
    *, session: Session, incident_id: uuid.UUID, admin: User
) -> MiningIncident:
    """管理員確認挖礦 → 帳號停權（VM 維持暫停狀態，留存證據）。"""
    incident = _get_open_incident_for_review(session, incident_id)
    owner = _get_user(session, incident.user_id)
    if owner is None:
        raise NotFoundError(t("mining.incident_owner_missing"))
    owner.is_active = False
    session.add(owner)
    incident.status = MiningIncidentStatus.banned
    incident.reviewed_by = admin.id
    incident.reviewed_at = _utc_now()
    session.add(incident)
    audit_service.log_action(
        session=session,
        user_id=admin.id,
        vmid=incident.vmid,
        action="mining_ban",
        details=f"Account {owner.id} deactivated for mining incident {incident.id}",
        commit=False,
    )
    session.commit()
    logger.warning(
        "Mining ban: user=%s vmid=%s incident=%s by admin=%s",
        owner.id, incident.vmid, incident.id, admin.id,
    )
    return incident


def _leased_mining_dismiss(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        session = kwargs["session"]
        incident = _get_open_incident_for_review(
            session, kwargs["incident_id"]
        )
        with operation_lease_service.lease(
            session,
            incident.vmid,
            "mining_dismiss",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


@_leased_mining_dismiss
def dismiss_incident(
    *,
    session: Session,
    incident_id: uuid.UUID,
    admin: User,
    exempt: bool,
    note: str | None,
) -> tuple[MiningIncident, list[str]]:
    """管理員判定誤判 → 恢復 VM（best-effort），可一併加入豁免。

    恢復失敗不擋結案，但失敗原因會寫進 ``review_note`` —— 否則管理員只會
    看到「已解除」，不知道機器其實還停著。
    回傳 tuple 的第二項逐條列出非致命失敗（恢復失敗、存證快照刪除失敗），
    供 API 回應的 ``warnings`` 欄位使用。
    """
    incident = _get_open_incident_for_review(session, incident_id)
    failures: list[str] = []
    # 擁有者可以把被暫停的機器刪到資源回收桶；那裡的機器不能開機，只結案
    in_recycle_bin = resource_repo.is_resource_trashed(
        session=session, vmid=incident.vmid
    )
    if in_recycle_bin:
        failures.append("機器在資源回收桶裡，沒有恢復執行；還原後請手動開機")
    elif incident.status is MiningIncidentStatus.suspended:
        try:
            action = "resume" if incident.resource_type == "qemu" else "start"
            operation_lease_service.ensure_current_owner(session, incident.vmid)
            proxmox_service.control(
                incident.node,
                incident.vmid,
                _resource_type(incident.resource_type),
                action,
            )
        except Exception as exc:
            logger.error(
                "Failed to resume vmid=%s on dismiss (manual start required): %s",
                incident.vmid, exc,
                exc_info=True,
            )
            failures.append(f"恢復失敗，請手動開機：{exc}")
    snapshot_error = _delete_evidence_snapshot(session, incident)
    if snapshot_error:
        failures.append(f"存證快照刪除失敗：{snapshot_error}")
    if exempt:
        # 回收桶裡的機器也記下豁免：還原之後不該再被同一個誤判暫停
        resource = resource_repo.get_resource_with_trashed(
            session=session, vmid=incident.vmid
        )
        if resource is not None:
            resource.mining_exempt = True
            session.add(resource)
    incident.status = MiningIncidentStatus.dismissed
    incident.reviewed_by = admin.id
    incident.reviewed_at = _utc_now()
    incident.review_note = (
        _append_review_note(note, "；".join(failures))
        if failures
        else note
    )
    session.add(incident)
    audit_service.log_action(
        session=session,
        user_id=admin.id,
        vmid=incident.vmid,
        action="mining_dismiss",
        details=(
            f"Incident {incident.id} dismissed"
            f"{' with exemption' if exempt else ''}"
        ),
        commit=False,
    )
    session.commit()
    logger.info(
        "Mining incident dismissed: vmid=%s incident=%s exempt=%s",
        incident.vmid, incident.id, exempt,
    )
    return incident, failures


def set_exemption(
    *, session: Session, vmid: int, exempt: bool, admin: User
) -> Resource:
    """設定/解除資源的挖礦偵測豁免（合法長時間高負載的 VM）。"""
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise NotFoundError(f"Resource {vmid} not found")
    resource.mining_exempt = exempt
    session.add(resource)
    audit_service.log_action(
        session=session,
        user_id=admin.id,
        vmid=vmid,
        action=AuditAction.mining_exempt_change,
        details=(
            f"Mining exemption {'granted' if exempt else 'revoked'} "
            f"for vmid={vmid}"
        ),
        commit=False,
    )
    session.commit()
    return resource
