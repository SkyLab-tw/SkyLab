import logging
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any, ParamSpec, TypeVar

from sqlmodel import Session

from app.core.db import end_read_transaction
from app.core.i18n import t
from app.core.permissions import is_admin as _is_admin
from app.exceptions import BadRequestError, ConflictError, PermissionDeniedError
from app.repositories import governance as governance_repo
from app.services.governance.snapshot_cleanup_policy import MINING_SNAPSHOT_PREFIX
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service, reset_service

# 受保護的初始快照名稱由 reset_service（負責建立／還原它）統一定義
from app.services.resource.reset_service import INIT_SNAPSHOT_NAME
from app.services.resource.snapshot_capability import (
    SnapshotCapabilityDict,
    get_snapshot_capability,
    require_snapshot_available,
)
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")


def _leased_snapshot_operation(func: Callable[P, R]) -> Callable[P, R]:
    """Run a snapshot mutation under the same per-VM lease as GPU apply."""

    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        options: dict[str, Any] = dict(kwargs)
        session = options["session"]
        vmid = options["vmid"]
        # Preserve the established GPU-apply error and check again inside the
        # lease below; the lease closes the guard/apply race.
        gpu_change_guard.ensure_not_applying(session, vmid)
        with operation_lease_service.lease(
            session,
            vmid,
            "snapshot",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


def _end_read_transaction(session: Session) -> None:
    if isinstance(session, Session):
        end_read_transaction(session)


def _is_mining_evidence(snapname: str | None) -> bool:
    """反挖礦存證快照（``mining-*``）：只有管理員能建／刪，也不佔使用者的快照配額。"""
    return bool(snapname) and str(snapname).startswith(MINING_SNAPSHOT_PREFIX)


def _snapshot_max_count(session: Session) -> int:
    return int(
        governance_repo.get_governance_config(session=session).student_snapshot_max_count
    )


def get_capability(
    *, vmid: int, resource_info: dict[str, Any]
) -> SnapshotCapabilityDict:
    """這台機器當下能否使用快照；前端據此顯示或隱藏整組快照功能。"""
    return get_snapshot_capability(
        resource_info["node"], vmid, resource_info["type"]
    )


def list_snapshots(*, vmid: int, resource_info: dict) -> list[dict]:
    node = resource_info["node"]
    resource_type = resource_info["type"]

    snapshots = proxmox_service.list_snapshots(node, vmid, resource_type)

    return [
        {
            "name": snap.get("name", ""),
            "description": snap.get("description"),
            "snaptime": snap.get("snaptime"),
            "vmstate": snap.get("vmstate"),
        }
        for snap in snapshots
        if snap.get("name") != "current"
    ]


@_leased_snapshot_operation
def create_snapshot(
    *,
    session: Session,
    vmid: int,
    snapname: str,
    description: str | None,
    vmstate: bool,
    resource_info: dict,
    user: Any,
) -> dict:
    # 快照的建立／刪除／回滾都要鎖住機器設定，和套用中的顯卡調整互相打斷
    gpu_change_guard.ensure_not_applying(session, vmid)
    node = resource_info["node"]
    resource_type = resource_info["type"]

    _end_read_transaction(session)
    require_snapshot_available(node, vmid, resource_type)
    if snapname == INIT_SNAPSHOT_NAME and not _is_admin(user):
        raise BadRequestError(t("snapshot.reservedName"))
    if _is_mining_evidence(snapname) and not _is_admin(user):
        raise BadRequestError(t("snapshot.miningReservedName"))
    if not _is_admin(user):
        existing = proxmox_service.list_snapshots(node, vmid, resource_type)
        countable = [
            s
            for s in existing
            if s.get("name") not in ("current", INIT_SNAPSHOT_NAME)
            and not _is_mining_evidence(s.get("name"))
        ]
        limit = _snapshot_max_count(session)
        if len(countable) >= limit:
            raise ConflictError(
                t("snapshot.maxCountReached", limit=limit)
            )

    params: dict[str, Any] = {"snapname": snapname}
    if description:
        params["description"] = description
    if resource_type == "qemu" and vmstate:
        params["vmstate"] = 1

    _end_read_transaction(session)
    operation_lease_service.ensure_current_owner(session, vmid)
    task = proxmox_service.create_snapshot(node, vmid, resource_type, **params)

    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action="snapshot_create",
        details=f"Created snapshot '{snapname}': {description or 'No description'}",
    )

    logger.info(f"Snapshot '{snapname}' created for {vmid}")
    return {
        "message": f"Snapshot '{snapname}' created successfully",
        "task_id": task,
    }


@_leased_snapshot_operation
def delete_snapshot(
    *,
    session: Session,
    vmid: int,
    snapname: str,
    resource_info: dict,
    user: Any,
) -> dict:
    gpu_change_guard.ensure_not_applying(session, vmid)
    node = resource_info["node"]
    resource_type = resource_info["type"]

    _end_read_transaction(session)
    require_snapshot_available(node, vmid, resource_type)
    if snapname == INIT_SNAPSHOT_NAME and not _is_admin(user):
        raise PermissionDeniedError(t("snapshot.initProtected"))
    if _is_mining_evidence(snapname) and not _is_admin(user):
        raise PermissionDeniedError(t("snapshot.miningEvidenceProtected"))

    operation_lease_service.ensure_current_owner(session, vmid)
    task = proxmox_service.delete_snapshot(node, vmid, resource_type, snapname)

    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action="snapshot_delete",
        details=f"Deleted snapshot '{snapname}'",
    )

    logger.info(f"Snapshot '{snapname}' deleted for {vmid}")
    return {
        "message": f"Snapshot '{snapname}' deleted successfully",
        "task_id": task,
    }


@_leased_snapshot_operation
def rollback_snapshot(
    *,
    session: Session,
    vmid: int,
    snapname: str,
    resource_info: dict,
    user_id: uuid.UUID,
) -> dict:
    # 回滾會改寫 hostpci，和套用中的顯卡調整互相蓋掉
    gpu_change_guard.ensure_not_applying(session, vmid)
    node = resource_info["node"]
    resource_type = resource_info["type"]

    _end_read_transaction(session)
    require_snapshot_available(node, vmid, resource_type)
    operation_lease_service.ensure_current_owner(session, vmid)
    task = proxmox_service.rollback_snapshot(node, vmid, resource_type, snapname)
    # 回滾把 hostpci 也換回快照時的樣子：恢復成最近一次已套用的顯卡調整。快照含
    # 記憶體狀態時機器回滾後是執行中，會拿到「執行中，顯卡未恢復」的警告
    gpu_warning = reset_service.restore_gpus_after_rollback(node, vmid, resource_type)

    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="snapshot_rollback",
        details=(
            f"Rolled back to snapshot '{snapname}'"
            + reset_service.gpu_warning_note(gpu_warning)
        ),
    )

    logger.info(f"Rolled back to snapshot '{snapname}' for {vmid}")
    return {
        "message": f"Rolled back to snapshot '{snapname}' successfully",
        "task_id": task,
        "warning": gpu_warning,
    }
