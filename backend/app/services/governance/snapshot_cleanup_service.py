"""快照自動清理（E8）：掃描受管資源，刪除超過保留天數的一般快照，
以及對應挖礦事件已結案滿 ``MINING_EVIDENCE_RETENTION_DAYS`` 天的 ``mining-*`` 存證快照。

資格判定在 ``snapshot_cleanup_policy`` 純函式。每 tick 至多掃
``SNAPSHOT_CLEANUP_BATCH_SIZE`` 台，以 module-level vmid 游標輪替，
掃完一輪歸零重來；刪除數與總耗時各有上限，達到上限就停在本台、
下輪重掃這台，避免逐一等 PVE 刪除拖住整個排程迴圈。刪除後寫
audit log 並 email 通知 VM 擁有者
（email 失敗吞掉，絕不使排程 task 崩潰）。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Literal

from sqlmodel import Session, select

from app.models import MiningIncident, MiningIncidentStatus, Resource
from app.services.governance.snapshot_cleanup_policy import (
    MINING_EVIDENCE_RETENTION_DAYS,
    MINING_SNAPSHOT_PREFIX,
    is_cleanup_eligible,
)
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service
from app.services.user import audit_service
from app.utils import send_email

logger = logging.getLogger(__name__)

SNAPSHOT_CLEANUP_BATCH_SIZE = 20
# 每 tick 最多刪幾個快照：刪一個要等 PVE 任務跑完才回來，
# 不設上限時積壓多時會把排程迴圈（開機、關機、刪除佇列…）整個拖住。
SNAPSHOT_CLEANUP_MAX_DELETIONS_PER_TICK = 20
# 每 tick 的總耗時上限：單次刪除最長可等租約上限（300 秒），
# 只看刪除數仍擋不住儲存卡住的情況，所以到時間就停在本台、下輪繼續。
SNAPSHOT_CLEANUP_TIME_BUDGET_SECONDS = 120.0


class _ScanCursor:
    """跨 tick 的掃描游標（集中在物件上，避免 global 重新指派）。"""

    vmid: int = 0


_cursor = _ScanCursor()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic_now() -> float:
    return time.monotonic()


def _get_config(session: Session) -> Any:
    from app.repositories import governance as governance_repo

    return governance_repo.get_governance_config(session=session)


def _list_scan_batch(session: Session, cursor: int, limit: int) -> list[Resource]:
    """vmid 大於游標的受管資源，一批最多 limit 台。

    不再只掃學生：老師與管理員的機器一樣會累積快照，保留規則本來就由
    ``snapshot_cleanup_policy`` 決定（skylab-init 與未結案的存證快照受保護）。
    """
    stmt = (
        select(Resource)
        .where(Resource.vmid > cursor)
        .order_by(Resource.vmid)  # type: ignore[arg-type]
        .limit(limit)
    )
    return list(session.exec(stmt).all())


def _closed_mining_snapshots(session: Session, vmid: int) -> dict[str, datetime]:
    """該 vmid 已結案事件的 {存證快照名: 結案時間}。

    只在該機器真的有 ``mining-*`` 快照時才查（多數機器沒有，省掉一次查詢）。
    查詢失敗時例外往上拋，由呼叫端的 per-machine except 做 rollback 並
    記 ERROR，這台這一輪整台略過：吞掉例外回空 dict 會讓主 session 的
    交易留在中止狀態，後面的刪除與稽核寫入接著失敗，快照在 PVE 上刪掉
    卻沒有稽核也沒有通知。
    """
    rows = session.exec(
        select(MiningIncident).where(
            MiningIncident.vmid == vmid,
            MiningIncident.status.in_(  # type: ignore[attr-defined]
                (
                    MiningIncidentStatus.dismissed,
                    MiningIncidentStatus.banned,
                )
            ),
        )
    ).all()
    closed: dict[str, datetime] = {}
    for incident in rows:
        if not incident.snapshot_name:
            continue
        closed_at = incident.reviewed_at or incident.detected_at
        if closed_at is None:
            continue
        if closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=timezone.utc)
        closed[str(incident.snapshot_name)] = closed_at
    return closed


def _reset_cursor() -> None:
    _cursor.vmid = 0


def _audit_and_notify(
    session: Session,
    resource: Resource,
    snapname: str,
    retention_days: int,
    *,
    evidence: bool = False,
) -> None:
    """``evidence=True``：挖礦存證快照，``retention_days`` 是「事件結案後」的天數。"""
    if evidence:
        details = (
            f"Auto-cleaned mining evidence snapshot '{snapname}' "
            f"(incident closed >{retention_days}d)"
        )
        body = (
            f"<p>您的資源（VMID {resource.vmid}）安全事件存證快照 <b>{snapname}</b> "
            f"對應的事件已結案超過 {retention_days} 天，系統已自動刪除。</p>"
        )
    else:
        details = f"Auto-cleaned snapshot '{snapname}' (>{retention_days}d)"
        body = (
            f"<p>您的資源（VMID {resource.vmid}）快照 <b>{snapname}</b> "
            f"已超過保留天數（{retention_days} 天），系統已自動刪除。</p>"
        )
    audit_service.log_action(
        session=session,
        user_id=None,
        vmid=resource.vmid,
        action="snapshot_delete",
        details=details,
        commit=False,
    )
    user = resource.user
    if user is None or not user.email:
        return
    try:
        send_email(
            email_to=str(user.email),
            subject=f"[SkyLab] 資源 VMID {resource.vmid} 的過期快照已自動清理",
            html_content=body + "<p>skylab-init 初始快照不受影響。</p>",
        )
    except Exception:
        logger.exception(
            "Failed to send snapshot cleanup email for vmid=%s to %s",
            resource.vmid,
            user.email,
        )


def process_snapshot_cleanup() -> int:
    """Scheduler tick：回傳本 tick 刪除的快照數。"""
    try:
        deleted = 0
        now = _utc_now()
        started_at = _monotonic_now()
        from app.core.db import engine

        with Session(engine) as session:
            config = _get_config(session)
            if not config.snapshot_cleanup_enabled:
                return 0
            batch = _list_scan_batch(
                session, _cursor.vmid, SNAPSHOT_CLEANUP_BATCH_SIZE
            )
            if not batch:
                _reset_cursor()
                return 0
            # commit()/rollback() 會讓 batch 裡的 ORM 物件過期，之後再讀
            # resource.vmid 可能拋 ObjectDeletedError（該列已被別的行程刪掉），
            # 所以先把 vmid 存成純值，迴圈內用 session.get 重讀，查不到就跳過。
            batch_vmids = [int(resource.vmid) for resource in batch]
            pve_map = proxmox_service.list_all_resources_by_vmid()

            for vmid in batch_vmids:
                if (
                    deleted >= SNAPSHOT_CLEANUP_MAX_DELETIONS_PER_TICK
                    or _monotonic_now() - started_at
                    >= SNAPSHOT_CLEANUP_TIME_BUDGET_SECONDS
                ):
                    break
                try:
                    resource = session.get(Resource, vmid, populate_existing=True)
                    if resource is None:
                        _cursor.vmid = vmid
                        continue
                    pve_info = pve_map.get(vmid)
                    if pve_info is None:
                        _cursor.vmid = vmid
                        continue
                    node = str(pve_info.get("node") or "")
                    rtype: Literal["qemu", "lxc"] = (
                        "lxc" if str(pve_info.get("type") or "") == "lxc" else "qemu"
                    )
                    snapshots = proxmox_service.list_snapshots(node, vmid, rtype)
                    # 先查結案事件再刪任何快照：查詢失敗就整台略過，
                    # 不可刪掉一般快照後才發現交易已中止、寫不了稽核與通知。
                    closed_incidents: dict[str, datetime] | None = None
                    if any(
                        str(snap.get("name") or "").startswith(MINING_SNAPSHOT_PREFIX)
                        for snap in snapshots
                    ):
                        closed_incidents = _closed_mining_snapshots(session, vmid)
                    cap_hit = False
                    for snap in snapshots:
                        snap_name = str(snap.get("name") or "")
                        if not is_cleanup_eligible(
                            name=snap.get("name"),
                            snaptime=snap.get("snaptime"),
                            now=now,
                            retention_days=config.snapshot_retention_days,
                            mining_closed_at=(closed_incidents or {}).get(snap_name),
                        ):
                            continue
                        if (
                            deleted >= SNAPSHOT_CLEANUP_MAX_DELETIONS_PER_TICK
                            or _monotonic_now() - started_at
                            >= SNAPSHOT_CLEANUP_TIME_BUDGET_SECONDS
                        ):
                            cap_hit = True
                            break
                        with operation_lease_service.lease(
                            session,
                            vmid,
                            "snapshot_cleanup",
                            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                        ):
                            operation_lease_service.ensure_current_owner(
                                session, vmid
                            )
                            proxmox_service.delete_snapshot(
                                node, vmid, rtype, str(snap.get("name"))
                            )
                        is_evidence = snap_name.startswith(MINING_SNAPSHOT_PREFIX)
                        _audit_and_notify(
                            session,
                            resource,
                            snap_name,
                            (
                                MINING_EVIDENCE_RETENTION_DAYS
                                if is_evidence
                                else config.snapshot_retention_days
                            ),
                            evidence=is_evidence,
                        )
                        deleted += 1
                        session.commit()
                    if cap_hit:
                        # 這台還沒掃完，游標停在上一台，下輪重掃這台。
                        break
                    _cursor.vmid = vmid
                except Exception:
                    session.rollback()
                    logger.exception("Snapshot cleanup failed for vmid=%s", vmid)
                    # 單台失敗也要推進游標，壞掉的那台下一次繞回來再試；
                    # 否則 vmid 最大的那台持續失敗時，後續每輪都只掃它，
                    # 其他機器的快照永遠不會再被掃到。
                    _cursor.vmid = vmid
        return deleted
    except Exception:
        # 整輪失敗要往上拋給排程 runner 記成失敗；吞掉回 0 會讓系統健康
        # 把停擺的清理記成成功。逐台機器的隔離仍在迴圈內的 try／except。
        logger.exception("process_snapshot_cleanup failed")
        raise
