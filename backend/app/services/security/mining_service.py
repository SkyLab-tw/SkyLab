"""反挖礦偵測掃描與兩段式處置的 I/O 協調層。

決策由 ``mining_policy`` 純函式產生；本模組負責 RRD 抽樣、快照存證、
暫停 VM、警告與通知、以及管理員的 ban/dismiss 審核動作。

處置順序鐵律：快照存證為 best-effort（60 秒逾時、失敗只記 log），
**絕不阻塞暫停** — 暫停才是止血動作。
"""

from __future__ import annotations

import html as html_lib
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Literal

from sqlmodel import Session, col, select

from app.core.config import settings
from app.core.db import end_read_transaction, engine
from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.infrastructure.proxmox.rejection import task_never_started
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
    TeachingClassStatus,
    TeachingClassStudent,
    User,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import with_trashed
from app.repositories import governance as governance_repo
from app.repositories import mining as mining_repo
from app.repositories import push as push_repo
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

# 存證快照最長等待；逾時仍記錄快照名稱（任務已送出、完成狀態未知），不阻塞暫停。
SNAPSHOT_WAIT_TIMEOUT_SECONDS = 60.0

# 送出暫停後等不到 PVE 的結果時，讀幾次實際狀態、每次隔多久（排程迴圈在等，不宜長）。
HALT_CHECK_ATTEMPTS = 3
HALT_CHECK_INTERVAL_SECONDS = 2.0

# 存證快照逾時後，PVE 端任務仍在跑、機器帶著 ``lock=snapshot``，這時送暫停
# 會被 PVE 以「VM is locked (snapshot)」拒絕。送暫停前先等鎖解除：讀幾次
# 機器設定、每次隔多久；等不到就照送暫停（失敗時下一輪重掃會重試）。
SNAPSHOT_LOCK_WAIT_ATTEMPTS = 30
SNAPSHOT_LOCK_WAIT_INTERVAL_SECONDS = 2.0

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
    since: datetime | None = None,
) -> tuple[float, float] | None:
    node = str(pve_info.get("node") or "")
    rtype = _resource_type(str(pve_info.get("type") or ""))
    if not node:
        return None
    rrd = proxmox_service.get_rrd_data(
        node, resource.vmid, rtype, timeframe_for_window(window_hours)
    )
    if since is not None:
        # 結案（誤判解除／停權）時間之前的樣本已經審核過，不能再用同一段
        # 歷史重判：只留結案之後的樣本，覆蓋率不足時 decide 自然不判定，
        # 等新樣本累積夠了才可能再命中（那是結案之後的新證據）。
        cutoff = since.timestamp()
        filtered: list[dict[str, Any]] = []
        for point in rrd:
            ts = point.get("time") if isinstance(point, dict) else None
            if ts is None:
                continue
            try:
                ts_value = float(ts)
            except (TypeError, ValueError):
                continue
            if ts_value > cutoff:
                filtered.append(point)
        rrd = filtered
    return cpu_stats(rrd, window_hours=window_hours, now=now)


def _is_platform_template_mother(session: Session, vmid: int) -> bool:
    """這個 VMID 目前是不是平台範本的母機（連回收桶裡的範本也算）。

    轉範本會刪掉 Resource 列，所以母機的狀態只能從 VMTemplate 查；範本
    母機開不了機，解除挖礦事件時不可對它送 resume／start。
    """
    return (
        session.exec(
            with_trashed(
                select(VMTemplate).where(
                    VMTemplate.pve_vmid == vmid,
                    VMTemplate.status != VMTemplateStatus.deleted,
                )
            )
        ).first()
        is not None
    )


def _resolve_mining_alert_events(
    session: Session, incident: MiningIncident, resolved_at: datetime
) -> None:
    """結案時直接解除這起事件建立的 CPU 告警，不等下一輪資源告警評估。

    ``_create_alert_event`` 以 target、metric 與 ``created_at == detected_at``
    去重，解除就用同一組鍵找未解除的告警；關閉警告時排程仍會評估，
    這裡只是讓管理員結案後告警立即消失。
    """
    for alert in session.exec(
        select(AlertEvent).where(
            AlertEvent.target == str(incident.vmid),
            AlertEvent.metric == AlertMetric.cpu,
            AlertEvent.created_at == incident.detected_at,
            col(AlertEvent.resolved_at).is_(None),
        )
    ).all():
        alert.resolved_at = resolved_at
        session.add(alert)


def _open_incidents_for_vmid(session: Session, vmid: int) -> list[MiningIncident]:
    return session.exec(
        select(MiningIncident)
        .where(
            MiningIncident.vmid == vmid,
            col(MiningIncident.status).in_(OPEN_INCIDENT_STATUSES),
        )
        .order_by(MiningIncident.detected_at.asc())  # type: ignore[attr-defined]
    ).all()


def _latest_reviewed_at(session: Session, resource: Resource) -> datetime | None:
    """這台機器最近一次結案事件的審核時間（VMID 已沿用的舊事件不算）。"""
    rows = session.exec(
        select(MiningIncident)
        .where(
            MiningIncident.vmid == resource.vmid,
            col(MiningIncident.status).in_(
                (MiningIncidentStatus.dismissed, MiningIncidentStatus.banned)
            ),
            col(MiningIncident.reviewed_at).is_not(None),
        )
        .order_by(MiningIncident.reviewed_at.desc())  # type: ignore[attr-defined]
    ).all()
    for row in rows:
        if row.reviewed_at is not None and not mining_repo.is_stale_incident(
            detected_at=row.detected_at, resource=resource
        ):
            return row.reviewed_at
    return None


def _current_node(incident: MiningIncident) -> str | None:
    """機器目前實際所在的節點（事件記下的節點可能已過時）。

    查不到時回 None，呼叫端要回報失敗，不要拿事件上的舊節點硬送。
    """
    try:
        found = proxmox_service.find_resource(incident.vmid, strict=True)
    except Exception:
        logger.warning(
            "Could not look up the current node of vmid=%s for mining incident %s",
            incident.vmid,
            incident.id,
            exc_info=True,
        )
        return None
    node = str(found.get("node") or "") if isinstance(found, dict) else ""
    return node or None


def _pending_detected_incident(
    session: Session, vmid: int, *, config: Any
) -> MiningIncident | None:
    """這台還沒完成處置的 detected 事件（租約衝突或暫停失敗時停在這裡的）。

    租約衝突時 ``respond_to_incident`` 根本沒執行，事件停在 ``detected`` 且
    ``snapshot_name`` 為 None；暫停失敗（含存證快照逾時、PVE 還鎖著機器）時
    快照名已記下，但事件仍是 ``detected``，下一輪重掃也要重試暫停。兩種
    都重跑一次處置（已拍過快照的重試會跳過快照、只補做暫停，見
    ``respond_to_incident``）；受保護的機器重跑時仍會被保護規則擋下，不會
    暫停。自動暫停未開啟時不重跑。
    """
    if not getattr(config, "mining_auto_suspend", False):
        return None
    rows = session.exec(
        select(MiningIncident)
        .where(
            MiningIncident.vmid == vmid,
            MiningIncident.status == MiningIncidentStatus.detected,
        )
        .order_by(MiningIncident.detected_at.asc())  # type: ignore[attr-defined]
    ).all()
    for incident in rows:
        return incident
    return None


def _refresh_pending_node(
    incident: MiningIncident, pve_info: dict[str, Any]
) -> None:
    """重試前把事件的節點更新成這輪掃描看到的（機器可能已搬家）。"""
    node = str(pve_info.get("node") or "")
    if node:
        incident.node = node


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
        has_open = mining_repo.has_open_incident(
            session=session, vmid=resource.vmid
        )
        if has_open:
            open_rows = _open_incidents_for_vmid(session, resource.vmid)
            current_rows = [
                row
                for row in open_rows
                if not mining_repo.is_stale_incident(
                    detected_at=row.detected_at, resource=resource
                )
            ]
            if open_rows and not current_rows:
                # 未結案事件屬於 VMID 之前的一台機器：新機器要照常掃描，
                # 舊事件不擋它、也不重跑它的處置。
                has_open = False
            elif current_rows:
                # 上一輪建立事件後處置被租約擋下（事件停在 detected、沒拍存證）：
                # 重跑處置，否則 has_open_incident 會讓 decide 永遠回 none。
                pending = (
                    next(
                        (
                            row
                            for row in current_rows
                            if row.status is MiningIncidentStatus.detected
                        ),
                        None,
                    )
                    if getattr(config, "mining_auto_suspend", False)
                    else None
                )
                if pending is not None and not bool(resource.mining_exempt):
                    # 豁免機器不重跑處置：管理員設了豁免、事件還沒結案時，
                    # 重掃也不能再暫停它；游標在 finally 推進。
                    _refresh_pending_node(pending, pve_info)
                    logger.warning(
                        "Retrying mining response for vmid=%s (incident=%s)",
                        resource.vmid,
                        pending.id,
                    )
                    respond_to_incident(session, pending, resource, config, now=now)
                    session.add(pending)
                    session.commit()
                return False
            else:
                # 查詢沒回列（替身或資料不一致）：維持舊的重跑路徑。
                pending = _pending_detected_incident(
                    session, resource.vmid, config=config
                )
                if pending is not None and not bool(resource.mining_exempt):
                    _refresh_pending_node(pending, pve_info)
                    logger.warning(
                        "Retrying mining response for vmid=%s (incident=%s)",
                        resource.vmid,
                        pending.id,
                    )
                    respond_to_incident(session, pending, resource, config, now=now)
                    session.add(pending)
                    session.commit()
                return False
        stats = _fetch_cpu_stats(
            resource,
            pve_info,
            window_hours=config.mining_window_hours,
            now=now,
            since=_latest_reviewed_at(session, resource),
        )
        action = decide_mining_action(
            avg_cpu=stats[0] if stats else None,
            coverage=stats[1] if stats else 0.0,
            exempt=bool(resource.mining_exempt),
            has_open_incident=has_open,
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
        raise


# ── 自動處置（偵測後立即執行）────────────────────────────────────────────


def _snapshot_evidence(
    incident: MiningIncident, *, now: datetime
) -> tuple[str | None, bool]:
    """存證快照 — best-effort：失敗回 ``(None, False)``，絕不拋出。

    回傳 ``(快照名稱, 完成狀態未知)``。等待逾時時任務已送出、PVE 端照跑
    （之後通常仍會完成），所以仍回傳快照名稱，讓解除事件與自動清理找得到
    它；第二個值標示完成狀態未知，通知信據此寫明。送出失敗（沒等到任務）
    才回 None。
    """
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
        return snapname, False
    except TimeoutError:
        logger.warning(
            "Evidence snapshot for vmid=%s did not finish within %ss; "
            "the PVE task may still complete, recording '%s' as unknown",
            incident.vmid,
            SNAPSHOT_WAIT_TIMEOUT_SECONDS,
            snapname,
            exc_info=True,
        )
        return snapname, True
    except Exception:
        logger.warning(
            "Evidence snapshot failed for vmid=%s (continuing to suspend)",
            incident.vmid,
            exc_info=True,
        )
        return None, False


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
    session: Session, incident: MiningIncident, *, node: str | None = None
) -> str | None:
    """誤判結案時刪掉存證快照（best-effort）。回傳失敗原因，成功回 None。

    證據對誤判事件沒有價值，留著只會佔用儲存；刪不掉也不擋結案 ——
    ``snapshot_cleanup`` 會在結案滿保留天數後再收一次。
    節點以機器目前實際所在的為準（事件記下的節點可能已過時）；查不到就
    回報失敗，不要拿舊節點硬送。
    """
    snapname = incident.snapshot_name
    if not snapname:
        return None
    if node is None:
        node = _current_node(incident)
    if node is None:
        return "查不到機器目前所在的節點，無法刪除存證快照"
    try:
        with operation_lease_service.lease(
            session,
            incident.vmid,
            "mining_evidence_delete",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            operation_lease_service.ensure_current_owner(session, incident.vmid)
            proxmox_service.delete_snapshot(
                node,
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
    """把處置錯誤併進 review_note（欄位上限 1024 字）。

    失敗原因優先保留：先截管理員備註，只留得下放得進 1024 字上限的部份，
    否則備註接近上限時被截掉的正好是失敗原因（之後只剩後端 log 查不到）。
    """
    if not extra:
        return (note or "")[:1024]
    if not note:
        return extra[:1024]
    budget = 1024 - len(extra) - len(" | ")
    if budget <= 0:
        return extra[:1024]
    return f"{note[:budget]} | {extra}"


def _create_alert_event(
    session: Session,
    incident: MiningIncident,
    config: Any,
    *,
    protection: SuspendProtection | None = None,
    deferred: bool = False,
    auto_suspend_enabled: bool = True,
) -> bool:
    """建立挖礦告警；回傳是否要通知（新增告警，或既有告警被改成已處置）。

    訊息依實際處置結果寫：只有真的暫停才寫「已觸發自動處置」，租約衝突
    延後、未啟用自動處置、受保護未暫停、暫停失敗各寫各的原因。同一事件
    已有告警時一般回 False 去重；例外是這次重試真的把事件暫停了（狀態
    變成 suspended）：既有告警還是延後／失敗時寫的，就把訊息改成已處置
    並回 True，讓呼叫端補寄一次。仍忙碌、仍失敗、受保護的重試不更新、
    不重寄。
    """
    from app.services.monitoring.alert_service import connection_id_for_node

    base = (
        f"疑似挖礦：VMID {incident.vmid} 過去 {incident.window_hours} 小時"
        f"平均 CPU {incident.avg_cpu:.1f}%"
    )
    existing = session.exec(
        select(AlertEvent).where(
            AlertEvent.target == str(incident.vmid),
            AlertEvent.metric == AlertMetric.cpu,
            AlertEvent.created_at == incident.detected_at,
        )
    ).first()
    if existing is not None:
        suspended_message = f"{base}，已觸發自動處置"
        if (
            not deferred
            and getattr(incident, "status", None) is MiningIncidentStatus.suspended
            and existing.message != suspended_message
        ):
            existing.message = suspended_message
            session.add(existing)
            return True
        return False
    if deferred:
        message = f"{base}，機器忙碌，處置延後，未暫停"
    elif getattr(incident, "status", None) is MiningIncidentStatus.suspended:
        message = f"{base}，已觸發自動處置"
    elif not auto_suspend_enabled:
        message = f"{base}，未啟用自動處置，僅通知"
    elif protection is not None:
        message = f"{base}，已存證，未自動暫停"
    else:
        message = f"{base}，暫停失敗，未暫停"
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
    return True


def _teacher_emails(
    session: Session, user_id: uuid.UUID, *, class_id: uuid.UUID | None = None
) -> list[str]:
    """使用者所屬未封存班級的老師 email。

    封存班級的名單不會被刪，所以不過濾狀態的話，過去學期的老師也會收到
    含擁有者姓名的挖礦通知。機器屬於某個班級時只通知那個班級的老師。
    """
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
            TeachingClass.status != TeachingClassStatus.archived,
        )
    )
    if class_id is not None:
        stmt = stmt.where(TeachingClass.id == class_id)
    return [str(e) for e in session.exec(stmt).all() if e]


def _notify_incident(
    session: Session,
    incident: MiningIncident,
    resource: Resource,
    *,
    protection: SuspendProtection | None = None,
    deferred: bool = False,
    auto_suspend_enabled: bool = True,
    snapshot_attempted: bool = True,
    snapshot_unknown: bool = False,
) -> None:
    from app.services.monitoring.alert_service import list_active_admin_emails

    recipients = set(list_active_admin_emails(session))
    recipients.update(
        _teacher_emails(
            session,
            incident.user_id,
            class_id=getattr(resource, "teaching_class_id", None),
        )
    )
    if recipients and not settings.emails_enabled:
        logger.error(
            "Email notifications are not configured; %d mining notification "
            "email(s) for vmid=%s were not sent",
            len(recipients),
            incident.vmid,
        )
        return
    owner = resource.user
    # full_name 由使用者自行填寫，放進 HTML 前一律跳脫，避免在官方安全通知裡
    # 夾帶連結或標記
    owner_label = html_lib.escape(
        f"{owner.full_name or owner.email}" if owner is not None else "未知使用者"
    )
    if not snapshot_attempted:
        snapshot_label = "未嘗試"
    elif incident.snapshot_name:
        snapshot_label = html_lib.escape(
            f"{incident.snapshot_name}，完成狀態未知"
            if snapshot_unknown
            else str(incident.snapshot_name)
        )
    else:
        snapshot_label = "失敗"
    suspended = getattr(incident, "status", None) is MiningIncidentStatus.suspended
    if deferred:
        subject = f"[SkyLab 安全] VMID {incident.vmid} 疑似挖礦，處置延後未暫停"
        suspend_label = "（未暫停：機器忙碌，處置延後）"
    elif suspended:
        subject = f"[SkyLab 安全] VMID {incident.vmid} 疑似挖礦，已自動處置"
        suspend_label = "暫停 VM"
    elif not auto_suspend_enabled:
        subject = f"[SkyLab 安全] VMID {incident.vmid} 疑似挖礦，未啟用自動處置"
        suspend_label = "（未暫停：未啟用自動處置）"
    elif protection is not None:
        subject = f"[SkyLab 安全] VMID {incident.vmid} 疑似挖礦，已存證未暫停"
        suspend_label = "（未暫停）"
    else:
        subject = f"[SkyLab 安全] VMID {incident.vmid} 疑似挖礦，暫停失敗未暫停"
        suspend_label = "（未暫停）"
    html = (
        f"<p>系統偵測到 VMID {incident.vmid}（擁有者：{owner_label}）"
        f"過去 {incident.window_hours} 小時平均 CPU "
        f"{incident.avg_cpu:.1f}%，疑似挖礦行為。</p>"
        f"<p>已執行：存證快照（{snapshot_label}）、{suspend_label}。</p>"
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
            # logger.exception 附上例外內容與 traceback，否則認證失敗、
            # 連線逾時與未設定郵件無法區分
            logger.exception(
                "Failed to send mining notification for vmid=%s to %s",
                incident.vmid, email,
            )


def _halted_state(incident: MiningIncident, node: str) -> str | None:
    """機器現在確定停著時回傳它的狀態（``stopped``／``paused``），否則 None。

    暫停中的 VM 在 PVE 的 ``status`` 仍是 ``running``，要看 ``qmpstatus``；QMP 一時
    沒回應時 PVE 會拿 ``status`` 頂替它，所以沒看到停著要再讀幾次。其他狀態（例如
    ``io-error``、``suspended``）不是平台暫停的結果，不算。
    """
    last: object = None
    for attempt in range(HALT_CHECK_ATTEMPTS):
        if attempt:
            time.sleep(HALT_CHECK_INTERVAL_SECONDS)
        try:
            current = proxmox_service.get_status(
                node, incident.vmid, _resource_type(incident.resource_type)
            )
        except Exception as exc:
            last = exc
            continue
        if current.get("status") == "stopped":
            return "stopped"
        if current.get("qmpstatus") == "paused":
            return "paused"
        last = current.get("qmpstatus") or current.get("status")
    logger.error(
        "Could not confirm that vmid=%s was halted on mining suspicion; last seen: %s",
        incident.vmid,
        last,
    )
    return None


def _wait_for_snapshot_lock(incident: MiningIncident) -> bool:
    """等存證快照的 ``lock=snapshot`` 解除，鎖不在時回 True。

    快照等待逾時只是平台不再等，PVE 端任務還在跑；鎖還在時送暫停會被
    拒絕，所以送暫停前先看機器設定。讀不到設定就不再等（照送暫停，
    失敗時下一輪重掃重試），等到上限還鎖著也照送，不讓等待無限拖住
    排程迴圈。
    """
    for attempt in range(SNAPSHOT_LOCK_WAIT_ATTEMPTS):
        if attempt:
            time.sleep(SNAPSHOT_LOCK_WAIT_INTERVAL_SECONDS)
        try:
            config = proxmox_service.get_config(
                incident.node,
                incident.vmid,
                _resource_type(incident.resource_type),
                current=True,
            )
        except Exception:
            logger.warning(
                "Could not read the lock state of vmid=%s before halting it; "
                "attempting the halt anyway",
                incident.vmid,
                exc_info=True,
            )
            return False
        lock = config.get("lock") if isinstance(config, dict) else None
        if lock != "snapshot":
            return True
    logger.warning(
        "Snapshot lock for vmid=%s still held after %ss; attempting the halt anyway",
        incident.vmid,
        SNAPSHOT_LOCK_WAIT_ATTEMPTS * SNAPSHOT_LOCK_WAIT_INTERVAL_SECONDS,
    )
    return False


def _log_onboot_left_on(incident: MiningIncident) -> None:
    logger.error(
        "vmid=%s was halted but its onboot could not be turned off: it will "
        "start by itself when its PVE host reboots; turn onboot off manually",
        incident.vmid,
    )


def _halt_machine(
    incident: MiningIncident, node: str, action: str
) -> tuple[str, bool]:
    """暫停（VM）或停止（LXC）機器；沒有停下來就拋出原本的例外。

    回傳稽核說明，以及開機自啟是不是關掉了。

    等 PVE 任務時逾時、斷線，或任務以錯誤收尾，都不代表機器還在跑：停住了卻把事件
    留在 detected，擁有者就能自己開回來。所以要讀回實際狀態才下結論。PVE 根本沒有
    接受請求（``task_never_started``）時平台沒有停過它，不讀。

    停住之後還要關掉開機自啟（``onboot``）：開著的話 PVE 主機重開機時這台會自己開
    起來，那不經過平台，``mining_guard`` 擋不到。關不掉時結論不變（機器確實停住
    了），但記 ERROR 並寫進稽核說明，管理員才知道得自己去關。
    """
    details = f"Auto-{action} on mining suspicion"
    try:
        onboot_off = proxmox_service.control(
            node,
            incident.vmid,
            _resource_type(incident.resource_type),
            action,
        )
    except Exception as exc:
        if task_never_started(exc):
            raise
        state = _halted_state(incident, node)
        if state is None:
            raise
        logger.warning(
            "PVE did not confirm the %s of vmid=%s, but the machine is %s",
            action,
            incident.vmid,
            state,
            exc_info=True,
        )
        details += f" (PVE task not confirmed; machine found {state})"
        # control() 等任務時就拋出了，沒有走到最後的 onboot 對齊，這裡補做
        onboot_off = proxmox_service.sync_onboot(
            node,
            incident.vmid,
            _resource_type(incident.resource_type),
            action,
        )
    # False 是 sync_onboot 回報寫不進去，多半是機器還被任務鎖著
    if onboot_off is False:
        _log_onboot_left_on(incident)
        details += "; onboot could not be turned off"
    return details, onboot_off is not False


def _halt_for_ban(incident: MiningIncident) -> str | None:
    """停權時讓機器確實停著；沒有停下來就拋出例外。

    要不要停看機器現在的狀態，不看事件寫的：審核前管理員可以把暫停的機器開起來
    （``mining_guard`` 只擋擁有者），只停用帳號的話它會繼續挖；還沒處置過的機器也
    可能已經被關掉，再送一次會被 PVE 拒絕，看起來就像沒停下來。
    已經停著的也要關開機自啟：機器被開起來時它會跟著打開，之後從機器裡面關機，
    平台不會把它關回去。

    回傳還要請管理員自己處理的事，沒有就回 None。
    """
    node = _current_node(incident)
    if node is None:
        raise ProxmoxError("查不到機器目前所在的節點")
    resource_type = _resource_type(incident.resource_type)
    action = "suspend" if resource_type == "qemu" else "stop"
    try:
        current = proxmox_service.get_status(node, incident.vmid, resource_type)
    except Exception:
        # 看不出狀態也要試著停；真的停不下來，下面會拋出
        logger.warning(
            "Could not read the state of vmid=%s when banning mining incident %s; "
            "halting it anyway",
            incident.vmid,
            incident.id,
            exc_info=True,
        )
        current = {}
    if current.get("status") == "stopped" or current.get("qmpstatus") == "paused":
        onboot_off = proxmox_service.sync_onboot(
            node, incident.vmid, resource_type, action
        )
        if not onboot_off:
            _log_onboot_left_on(incident)
    else:
        # QMP 一時沒回應時，暫停中的 VM 看起來也像在執行；再送一次 suspend 沒有影響
        _, onboot_off = _halt_machine(incident, node, action)
    if onboot_off:
        return None
    return (
        "機器已停住，但關不掉它在 PVE 的開機自啟（Start at boot），"
        "PVE 主機重開機時它會自己開起來，請手動關閉"
    )


def _resume_machine(session: Session, incident: MiningIncident, node: str) -> None:
    """解除誤判後讓機器回到執行中；做不到時拋出例外。

    要送什麼看機器現在的狀態，不是把當初的動作反過來做：審核前管理員可以自己把它
    開起來，PVE 主機重開機也會讓暫停中的 VM 變成關機。對執行中的容器送 ``start``、
    對關機的 VM 送 ``resume``，PVE 都會當場拒絕，管理員就會看到一個不存在的失敗。
    """
    resource_type = _resource_type(incident.resource_type)
    current = proxmox_service.get_status(node, incident.vmid, resource_type)
    operation_lease_service.ensure_current_owner(session, incident.vmid)
    if current.get("status") == "stopped":
        action = "start"
    elif resource_type == "qemu":
        # 不管看起來是不是暫停中都送：QMP 沒回應時分不出來（見 ``_halted_state``），
        # 而 PVE 對已經在執行的 VM 收到 resume 不做事
        action = "resume"
    else:
        # 容器已經在執行：只補回暫停時關掉的開機自啟
        proxmox_service.sync_onboot(node, incident.vmid, resource_type, "start")
        return
    proxmox_service.control(node, incident.vmid, resource_type, action)


def _leased_mining_response(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        session = kwargs.get("session", args[0] if args else None)
        incident = kwargs.get("incident", args[1] if len(args) > 1 else None)
        if session is None or incident is None:
            raise ValueError("mining response requires session and incident")
        try:
            with operation_lease_service.lease(
                session,
                incident.vmid,
                "mining_response",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                return func(*args, **kwargs)
        except ConflictError:
            # 機器正在備份、還原、重置或有未對帳任務：存證與暫停都做不了，
            # 但告警與通知不能一起消失。只發「處置延後、未暫停」的告警與信，
            # 並靠告警去重避免下一輪重掃重寄；下一輪重掃會重跑處置（見
            # ``_pending_detected_incident``）。
            logger.warning(
                "Mining response deferred for vmid=%s: machine is busy, "
                "sending alert and notification without suspending",
                incident.vmid,
            )
            resource = kwargs.get("resource", args[2] if len(args) > 2 else None)
            config = kwargs.get("config", args[3] if len(args) > 3 else None)
            if resource is None or config is None:
                raise
            try:
                created = _create_alert_event(
                    session,
                    incident,
                    config,
                    deferred=True,
                    auto_suspend_enabled=bool(
                        getattr(config, "mining_auto_suspend", True)
                    ),
                )
                if created is False:
                    return None
                session.commit()
                _notify_incident(
                    session,
                    incident,
                    resource,
                    deferred=True,
                    auto_suspend_enabled=bool(
                        getattr(config, "mining_auto_suspend", True)
                    ),
                    snapshot_attempted=False,
                )
            except Exception:
                logger.exception(
                    "Failed to send deferred mining notification for vmid=%s",
                    incident.vmid,
                )
            return None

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
    # 取得租約後先重讀事件：掃描讀到 detected 之後、管理員可能已經結案
    # （解除或停權）。狀態不是 detected 就不再處置，避免暫停已放行的機器
    # 並把狀態寫回 suspended。
    session.refresh(incident)
    if getattr(incident, "status", None) is not MiningIncidentStatus.detected:
        return
    protection: SuspendProtection | None = None
    snapshot_attempted = False
    snapshot_unknown = False
    if config.mining_auto_suspend:
        # 先判斷保護再拍存證：判斷要讀 PVE，不依賴快照，放在任何副作用之前
        protection = _suspend_protected(
            resource, resource_type=_resource_type(incident.resource_type)
        )
        # 重試時快照名已記下（上一輪暫停失敗），不重拍、只補做暫停
        had_snapshot = bool(incident.snapshot_name)
        snapshot_attempted = True
        if not had_snapshot:
            incident.snapshot_name, snapshot_unknown = _snapshot_evidence(
                incident, now=now
            )
            # 快照名一拿到就先落地：暫停還沒做、行程若在此中斷，解除與
            # 自動清理仍找得到這份存證
            session.add(incident)
            session.commit()
        if protection is not None:
            logger.warning(
                "Mining suspected on protected resource vmid=%s (%s): "
                "evidence snapshot taken, not suspended",
                incident.vmid,
                protection,
            )
        else:
            if snapshot_unknown or had_snapshot:
                # 快照逾時（或上一輪逾時）時 PVE 端任務可能還鎖著機器，
                # 鎖還在就送暫停會被拒絕；先等鎖解除再送
                _wait_for_snapshot_lock(incident)
            try:
                action = "suspend" if incident.resource_type == "qemu" else "stop"
                # Evidence is best-effort.  A timed-out snapshot must not
                # prevent the emergency stop; owner and expiry checks still run.
                operation_lease_service.ensure_current_owner(
                    session, incident.vmid, allow_unresolved=True
                )
                details, _ = _halt_machine(incident, incident.node, action)
                incident.status = MiningIncidentStatus.suspended
                incident.suspended_at = now
                audit_service.log_action(
                    session=session,
                    user_id=None,
                    vmid=incident.vmid,
                    action="mining_suspend",
                    details=details,
                    commit=False,
                )
            except Exception:
                logger.exception(
                    "Failed to suspend vmid=%s on mining suspicion (stays detected)",
                    incident.vmid,
                )
    # 趁還拿著這台的租約就先寫進資料庫：快照名與暫停狀態都是外部動作的結果，
    # 等警告與通知信都處理完才 commit 的話，中途失敗回滾會把已暫停的機器
    # 寫回 detected（``mining_guard`` 讀的是資料庫狀態），或把已拍的存證
    # 快照名稱弄丟，讓解除與自動清理找不著它。
    session.add(incident)
    session.commit()
    created = _create_alert_event(
        session,
        incident,
        config,
        protection=protection,
        auto_suspend_enabled=bool(config.mining_auto_suspend),
    )
    # 告警（新增或把延後時的訊息改成已處置）先落地再寄信：寄信失敗時
    # 告警不能跟著回滾，否則管理員看不到這起事件被處置過。
    session.commit()
    if created is not False:
        _notify_incident(
            session,
            incident,
            resource,
            protection=protection,
            auto_suspend_enabled=bool(config.mining_auto_suspend),
            snapshot_attempted=snapshot_attempted,
            snapshot_unknown=snapshot_unknown,
        )


# ── 人工段（管理員審核）──────────────────────────────────────────────────


def _get_open_incident_for_review(
    session: Session, incident_id: uuid.UUID
) -> MiningIncident:
    incident = mining_repo.get_incident(session=session, incident_id=incident_id)
    if incident.status not in OPEN_INCIDENT_STATUSES:
        raise BadRequestError(t("mining.incident_already_closed"))
    return incident


def _recheck_open_incident_after_lease(
    session: Session, incident: MiningIncident
) -> None:
    """取得租約後強制重讀事件狀態，再確認仍未結案。

    租約取得前先讀到的事件物件會留在 Session 的 identity map 裡，
    ``session.get`` 再次讀取時直接回傳舊物件，不查資料庫；等到租約
    取得後若另一位管理員已結案，必須 refresh 才看得到新狀態。
    """
    session.refresh(incident)
    if incident.status not in OPEN_INCIDENT_STATUSES:
        raise BadRequestError(t("mining.incident_already_closed"))


def _leased_mining_ban(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        session = kwargs["session"]
        incident = _get_open_incident_for_review(
            session, kwargs["incident_id"]
        )
        with operation_lease_service.lease(
            session,
            incident.vmid,
            "mining_ban",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


@_leased_mining_ban
def ban_incident(
    *, session: Session, incident_id: uuid.UUID, admin: User
) -> MiningIncident:
    """管理員確認挖礦 → 帳號停權（VM 維持暫停狀態，留存證據）。

    結案後這台仍然只有管理員能開（``mining_guard``），設成豁免才放行。
    停權與解除共用同一台機器的租約，取到租約後才重讀事件結案狀態：
    兩位管理員同時處理時後到者拿不到租約，或重讀到已結案，不會互相覆蓋。
    不論事件有沒有暫停過機器，停權時都要讓它停著（見 ``_halt_for_ban``）：這是
    管理員的明確決定，不受自動暫停的保護規則限制。停不下來、或還有要管理員自己
    處理的事，寫進 ``review_note``，不擋停權。
    """
    incident = _get_open_incident_for_review(session, incident_id)
    _recheck_open_incident_after_lease(session, incident)
    owner = _get_user(session, incident.user_id)
    if owner is None:
        raise NotFoundError(t("mining.incident_owner_missing"))
    # 停權和一般停用同一套保護：不可停用自己、不可拿掉最後一位啟用中的
    # 管理員。檢查放在任何暫停動作之前，擋下時事件維持未結案。
    if owner.id == admin.id:
        raise PermissionDeniedError(t("user.selfEditLocked"))
    from app.services.user.user_service import _ensure_not_removing_last_admin

    _ensure_not_removing_last_admin(
        session=session, db_user=owner, deactivating=True, role_changed=False
    )
    # VMID 已被新機器沿用（或機器列已不存在）時，事件對應的不是現在這台，
    # 不對現在的機器送暫停；停權帳號仍照做（證據屬於事件當時的擁有者）。
    current_resource = resource_repo.get_resource_with_trashed(
        session=session, vmid=incident.vmid
    )
    if current_resource is not None and mining_repo.is_stale_incident(
        detected_at=incident.detected_at, resource=current_resource
    ):
        current_resource = None
    # 回收桶裡的機器已由回收桶的守衛停著，不再動它
    if current_resource is not None and not resource_repo.is_resource_trashed(
        session=session, vmid=incident.vmid
    ):
        # 等 PVE 可能要好幾分鐘。先結束交易，把連線還回去；擁有者是管理員時，上面的
        # 檢查還拿著全站共用的鎖，不放掉的話這段期間誰都改不了任何管理員
        end_read_transaction(session)
        try:
            note = _halt_for_ban(incident)
            if incident.suspended_at is None:
                incident.suspended_at = _utc_now()
        except Exception as exc:
            logger.error(
                "Could not make sure vmid=%s is halted when banning mining "
                "incident %s: %s",
                incident.vmid,
                incident.id,
                exc,
                exc_info=True,
            )
            note = f"停權時無法確認機器已經停住，它可能仍在執行，請手動檢查：{exc}"
        if note:
            incident.review_note = _append_review_note(incident.review_note, note)
        # 鎖放掉之後別人可能改過管理員，寫入之前重新確認
        session.refresh(owner)
        _ensure_not_removing_last_admin(
            session=session, db_user=owner, deactivating=True, role_changed=False
        )
    # 停用要連 token_version 一起遞增：否則重新啟用後，停權前簽出的
    # access／refresh token 會恢復有效（一般停用在 repositories/user.py
    # 已有這一步）。已停用者不再重複遞增。
    if owner.is_active:
        owner.token_version += 1
        # 停權讓舊登入全部失效，推播訂閱一併刪掉（不 commit，隨這筆交易）。
        push_repo.delete_subscriptions_for_user(session=session, user_id=owner.id)
    owner.is_active = False
    session.add(owner)
    incident.status = MiningIncidentStatus.banned
    incident.reviewed_by = admin.id
    reviewed_at = _utc_now()
    incident.reviewed_at = reviewed_at
    if current_resource is not None:
        current_resource.mining_checked_at = reviewed_at
        session.add(current_resource)
    _resolve_mining_alert_events(session, incident, reviewed_at)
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
    _recheck_open_incident_after_lease(session, incident)
    failures: list[str] = []
    resource = resource_repo.get_resource_with_trashed(
        session=session, vmid=incident.vmid
    )
    # VMID 已被新機器沿用時，事件對應的已不是現在這台：只結案，不碰
    # 現在的機器（不恢復、不刪快照、不設豁免），免得誤傷別人的機器。
    stale = resource is not None and mining_repo.is_stale_incident(
        detected_at=incident.detected_at, resource=resource
    )
    if stale:
        failures.append("事件對應的機器已不存在或 VMID 已被新機器使用，僅結案，未操作 PVE")
    else:
        # 擁有者可以把被暫停的機器刪到資源回收桶；那裡的機器不能開機，只結案
        in_recycle_bin = resource_repo.is_resource_trashed(
            session=session, vmid=incident.vmid
        )
        # 已轉成範本的母機開不了機：只結案，不對它送 resume／start
        is_template_mother = _is_platform_template_mother(session, incident.vmid)
        # 接下來要等 PVE，先把資料庫連線還回去
        end_read_transaction(session)
        # 恢復與刪快照共用同一個現況節點；只有需要其中一項時才查。
        current_node: str | None = None
        node_resolved = False
        if incident.status is MiningIncidentStatus.suspended or incident.snapshot_name:
            current_node = _current_node(incident)
            node_resolved = True
        if in_recycle_bin:
            failures.append("機器在資源回收桶裡，沒有恢復執行；還原後請手動開機")
        elif is_template_mother:
            failures.append("機器已轉成範本，沒有恢復執行")
        elif incident.status is MiningIncidentStatus.suspended:
            if current_node is None:
                failures.append("查不到機器目前所在的節點，無法恢復執行，請手動開機")
            else:
                try:
                    _resume_machine(session, incident, current_node)
                except Exception as exc:
                    logger.error(
                        "Failed to resume vmid=%s on dismiss (manual start required): %s",
                        incident.vmid, exc,
                        exc_info=True,
                    )
                    failures.append(f"恢復失敗，請手動開機：{exc}")
        if incident.snapshot_name:
            if node_resolved and current_node is None:
                failures.append("存證快照刪除失敗：查不到機器目前所在的節點")
            else:
                snapshot_error = _delete_evidence_snapshot(
                    session, incident, node=current_node
                )
                if snapshot_error:
                    failures.append(f"存證快照刪除失敗：{snapshot_error}")
        if exempt and resource is not None:
            # 回收桶裡的機器也記下豁免：還原之後不該再被同一個誤判暫停
            resource.mining_exempt = True
            session.add(resource)
    incident.status = MiningIncidentStatus.dismissed
    incident.reviewed_by = admin.id
    reviewed_at = _utc_now()
    incident.reviewed_at = reviewed_at
    if resource is not None and not stale:
        # 記下結案時間：掃描只用結案之後的樣本，不會用同一段已審核的
        # 歷史立刻再判定一次。
        resource.mining_checked_at = reviewed_at
        session.add(resource)
    incident.review_note = (
        _append_review_note(note, "；".join(failures))
        if failures
        else note
    )
    _resolve_mining_alert_events(session, incident, reviewed_at)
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


def list_exempt_resources(*, session: Session) -> list[Resource]:
    """目前在挖礦偵測豁免名單的資源（依 VMID 排序）。

    回收桶裡的列預設查不到，和 ``set_exemption`` 的查詢一致：管理員在介面
    看到的豁免都能夠解除。
    """
    return list(
        session.exec(
            select(Resource)
            .where(col(Resource.mining_exempt).is_(True))
            .order_by(Resource.vmid.asc())
        ).all()
    )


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
