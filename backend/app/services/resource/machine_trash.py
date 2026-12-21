"""機器（VM／LXC）進出資源回收桶。

使用者刪除機器時不直接從 PVE 刪掉，而是移到資源回收桶：機器整台留在 PVE 上
（磁碟、VMID、IP、NAT 與反向代理規則都不動），只是關機並從平台各處消失——
資源列預設查不到（見 ``app.models.trash``），連管理員也不能開機、開主控台
（``services.resource.access.ensure_not_in_recycle_bin``）。配額照算，永久刪除
才釋放。

- 進回收桶：``move_to_trash``。連結的申請單標成已消耗，排程器就不會再替它開機、
  接管或重新建立；標記前的欄位值收進 ``resources.trash_snapshot``。
- 還原：``restore_machine``。機器重新出現，申請單照快照寫回；不會自動開機。
- 永久刪除在 ``deletion_service.purge_trashed_machine``：先還原再排進平常的刪除
  佇列，刪除失敗時機器回到清單上而不是卡在看不到的地方。
- ``keep_trashed_machines_stopped``（排程每輪）：回收桶裡的機器若還在跑就停掉。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, col, select

from app.core.db import engine
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import ConflictError
from app.models import AuditAction, Resource, VMProvisioningStatus, VMRequest
from app.models.trash import with_trashed
from app.services.proxmox import proxmox_service
from app.services.recycle_bin.core import aware, clear_trashed, mark_trashed
from app.services.resource import operation_lease_service, resource_service
from app.services.user import audit_service

logger = logging.getLogger(__name__)

# 進回收桶時先送一般關機；過了這段時間還在跑的才強制停止
SHUTDOWN_GRACE = timedelta(minutes=3)

_REQUEST_FIELDS = (
    "provisioning_status",
    "provisioning_error",
    "resource_warning",
    "review_comment",
)


def _request_snapshot(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    """``mark_linked_request_consumed`` 的快照轉成可以存進 JSON 欄位的樣子。"""
    if snapshot is None:
        return None
    status = snapshot["provisioning_status"]
    return {
        "id": str(snapshot["request"].id),
        "provisioning_status": getattr(status, "value", status),
        "provisioning_error": snapshot["provisioning_error"],
        "resource_warning": snapshot["resource_warning"],
        "review_comment": snapshot["review_comment"],
    }


def move_to_trash(
    *,
    session: Session,
    resource: Resource,
    resource_info: dict[str, Any],
    actor_id: uuid.UUID,
) -> None:
    """把機器移到資源回收桶並送出關機。

    ``resource_info`` 是 PVE 上這台機器的資料（名稱、節點、類型）。關機是
    best-effort：送不出去只記錯誤，``keep_trashed_machines_stopped`` 之後會補停。
    """
    vmid = resource.vmid
    request_fields = _request_snapshot(
        resource_service.mark_linked_request_consumed(
            session=session, vmid=vmid, marker=RESOURCE_DELETED_BY_USER_MARKER
        )
    )
    resource.trash_snapshot = {
        "name": resource_info.get("name"),
        "resource_type": resource_info.get("type"),
        "request": request_fields,
    }
    mark_trashed(resource, actor_id=actor_id)
    session.add(resource)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        vmid=vmid,
        action=AuditAction.recycle_bin_trash,
        details=(
            f"Moved machine {resource_info.get('name') or vmid} (VMID {vmid}) "
            "to the recycle bin"
        ),
        commit=False,
    )
    session.commit()
    logger.info("Machine vmid=%s moved to recycle bin by user %s", vmid, actor_id)

    if resource_info.get("status") != "running":
        return
    try:
        with operation_lease_service.lease(
            session,
            vmid,
            "trash_shutdown",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            operation_lease_service.ensure_current_owner(session, vmid)
            proxmox_service.control(
                str(resource_info["node"]), vmid, resource_info["type"], "shutdown"
            )
    except ConflictError:
        raise
    except Exception:
        logger.error(
            "Failed to shut down vmid=%s after moving it to the recycle bin; "
            "the scheduler will stop it",
            vmid,
            exc_info=True,
        )


def restore_machine(*, session: Session, resource: Resource) -> None:
    """把機器從資源回收桶拿回來（不 commit）；不會自動開機。"""
    request_fields = (resource.trash_snapshot or {}).get("request")
    if request_fields:
        request = session.get(VMRequest, uuid.UUID(str(request_fields["id"])))
        # 只還原仍帶著進回收桶時那個標記的申請單：期間被改過的就照現況留著
        if (
            request is not None
            and request.resource_warning == RESOURCE_DELETED_BY_USER_MARKER
        ):
            request.provisioning_status = VMProvisioningStatus(
                request_fields["provisioning_status"]
            )
            for field in _REQUEST_FIELDS[1:]:
                setattr(request, field, request_fields[field])
            session.add(request)
    resource.trash_snapshot = None
    clear_trashed(resource)
    session.add(resource)
    session.flush()


def keep_trashed_machines_stopped() -> None:
    """排程每輪：資源回收桶裡的機器若還在跑（關機沒成功、或被人從 PVE 直接開機）就強制停止。

    回收桶是空的時候不碰 PVE。單台失敗記錯誤後繼續處理下一台。
    """
    with Session(engine) as session:
        rows = session.exec(
            with_trashed(
                select(Resource.vmid, Resource.trashed_at).where(
                    col(Resource.trashed_at).is_not(None)
                )
            )
        ).all()
    if not rows:
        return
    deadline = datetime.now(timezone.utc) - SHUTDOWN_GRACE
    on_pve = proxmox_service.list_all_resources_by_vmid()
    for vmid, trashed_at in rows:
        info = on_pve.get(int(vmid))
        if info is None or info.get("status") != "running":
            continue
        if trashed_at is not None and aware(trashed_at) > deadline:
            # 剛進回收桶：一般關機還在進行
            continue
        try:
            with Session(engine) as session:
                with operation_lease_service.lease(
                    session,
                    int(vmid),
                    "trash_keep_stopped",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                ):
                    operation_lease_service.ensure_current_owner(session, int(vmid))
                    proxmox_service.control(
                        str(info["node"]), int(vmid), info["type"], "stop"
                    )
            logger.info("Stopped vmid=%s because it is in the recycle bin", vmid)
        except Exception:
            logger.error(
                "Failed to stop vmid=%s that is in the recycle bin",
                vmid,
                exc_info=True,
            )


__all__ = [
    "SHUTDOWN_GRACE",
    "keep_trashed_machines_stopped",
    "move_to_trash",
    "restore_machine",
]
