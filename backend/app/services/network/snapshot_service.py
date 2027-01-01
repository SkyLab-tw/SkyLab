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
from app.repositories import resource as resource_repo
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
from app.services.security import mining_guard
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


def _error_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _enforce_start_window_if_vmstate(
    session: Session, node: str, vmid: int, resource_type: str, snapname: str
) -> None:
    """含記憶體狀態的快照回滾後機器就是執行中：和開機一樣先檢查使用時段。

    沒有記憶體狀態的回滾機器停在關機，不受時段限制。快照清單讀不到時
    不猜，讓例外往上（fail-closed），免得繞過這項檢查。
    """
    for snap in proxmox_service.list_snapshots(node, vmid, resource_type):
        if snap.get("name") == snapname and snap.get("vmstate"):
            from app.services.resource import resource_service

            resource_service._enforce_start_window(session=session, vmid=vmid)
            return


def _spec_params_from_config(config: dict[str, Any], resource_type: str) -> dict[str, Any]:
    """機器設定裡的 CPU／記憶體欄位（回滾後要寫回的那些）。

    QEMU 是 ``cores``（每個 socket）加 ``sockets``，LXC 的設定是 ``cpus``
    （總數）。只收有值的欄位，寫回時和回滾後的設定比對：``cores`` 與
    ``sockets`` 只要一個不同就兩個一起寫回，其他欄位只寫不同的。
    """
    params: dict[str, Any] = {}
    if resource_type == "qemu":
        keys = ("cores", "sockets", "memory")
    else:
        keys = ("cpus", "cores", "memory")
    for key in keys:
        if key in config and config[key] is not None:
            params[key] = config[key]
    return params


def _capture_spec_before_rollback(
    node: str, vmid: int, resource_type: str
) -> tuple[dict[str, Any], Exception | None]:
    """回滾前記下目前的 CPU／記憶體與主磁碟大小；讀不到設定時記 ERROR 並回傳錯誤。

    磁碟大小讀不到不算整份擷取失敗：只放棄磁碟那一部分的恢復，CPU／記憶體
    照樣記（回傳 ``{"params": ..., "disk_gb": None}``）。
    """
    try:
        config = proxmox_service.get_config(node, vmid, resource_type)
    except Exception as exc:
        logger.error(
            "Failed to read %s %s spec before snapshot rollback; "
            "it will not be restored after the rollback",
            resource_type,
            vmid,
            exc_info=True,
        )
        return {}, exc
    disk_gb: int | None = None
    try:
        disk = proxmox_service.main_disk(config, resource_type)
        if disk:
            disk_gb = reset_service._parse_disk_size_gb(disk[1])
    except Exception:
        logger.error(
            "Failed to read %s %s main disk size before snapshot rollback; "
            "the disk will not be resized back after the rollback",
            resource_type,
            vmid,
            exc_info=True,
        )
    return {
        "params": _spec_params_from_config(config, resource_type),
        "disk_gb": disk_gb,
    }, None


def _restore_specs_after_rollback(
    node: str,
    vmid: int,
    resource_type: str,
    before_spec: dict[str, Any],
    capture_error: Exception | None,
) -> str | None:
    """回滾把整份設定換回快照當時的樣子，CPU／記憶體與磁碟大小也一樣：寫回回滾前的規格。

    還原成回滾前的規格不會比回滾前多佔配額，所以不需要另外查配額；已套用的
    規格調整也不會被無聲撤銷。磁碟只放大、不縮小：回滾後比回滾前小才用增量
    resize 撐回來。寫不回去時回傳警告，不讓回滾失敗。
    """
    if capture_error is not None:
        return t("snapshot.specRestoreFailed", error=_error_text(capture_error))
    params = before_spec.get("params") or {}
    before_disk_gb = before_spec.get("disk_gb")
    if not params and before_disk_gb is None:
        return None
    try:
        after_config = proxmox_service.get_config(node, vmid, resource_type)
        after_spec = _spec_params_from_config(after_config, resource_type)
        diff: dict[str, Any] = {}
        # cores 與 sockets 只要有一個被換掉就兩個一起寫回，否則 update_config
        # 會把 sockets 正規化成 1，總 vCPU 數會變掉
        if any(
            after_spec.get(key) != value
            for key, value in params.items()
            if key in ("cores", "sockets")
        ):
            for key in ("cores", "sockets"):
                if key in params:
                    diff[key] = params[key]
        for key in ("memory", "cpus"):
            if key in params and after_spec.get(key) != params[key]:
                diff[key] = params[key]
        if diff:
            proxmox_service.update_config(node, vmid, resource_type, **diff)
        if before_disk_gb is not None:
            disk = proxmox_service.main_disk(after_config, resource_type)
            after_disk_gb = (
                reset_service._parse_disk_size_gb(disk[1]) if disk else None
            )
            if after_disk_gb is None:
                raise RuntimeError(
                    f"main disk size unknown for {resource_type} {vmid} "
                    "after snapshot rollback"
                )
            if before_disk_gb > after_disk_gb:
                proxmox_service.resize_disk(
                    node,
                    vmid,
                    resource_type,
                    disk[0],
                    f"+{before_disk_gb - after_disk_gb}G",
                )
    except Exception as exc:
        logger.error(
            "Failed to restore %s %s spec after snapshot rollback",
            resource_type,
            vmid,
            exc_info=True,
        )
        return t("snapshot.specRestoreFailed", error=_error_text(exc))
    return None


def _sync_lxc_login_after_rollback(
    session: Session, node: str, vmid: int, resource_type: str
) -> str | None:
    """LXC 回滾會把容器的 ``/etc/shadow`` 換回快照當時的樣子，補回平台記錄的密碼。

    執行中就用 ``reapply_recorded=True`` 直接寫回（比照一鍵重置）；關機就把
    記錄的密碼搬到待套用欄位，下次受管開機時由 ``ensure_lxc_login_password``
    寫回。補不回去時回傳警告，不讓回滾失敗。
    """
    if resource_type != "lxc" or not isinstance(session, Session):
        return None
    try:
        status = proxmox_service.get_status(node, vmid, resource_type)
    except Exception:
        logger.error(
            "Failed to read LXC %s status after snapshot rollback; "
            "login password was not synced",
            vmid,
            exc_info=True,
        )
        return t("snapshot.lxcLoginSyncFailed")
    if str(status.get("status") or "").lower() == "running":
        from app.services.resource import resource_service

        try:
            key_ok = resource_service.ensure_lxc_platform_key(
                session=session, node=node, vmid=vmid
            )
            password_ok = resource_service.ensure_lxc_login_password(
                session=session,
                node=node,
                vmid=vmid,
                reapply_recorded=True,
            )
        except Exception:
            logger.error(
                "Failed to sync platform key and login password for LXC %s "
                "after snapshot rollback",
                vmid,
                exc_info=True,
            )
            return t("snapshot.lxcLoginSyncFailed")
        if key_ok and password_ok:
            return None
        return t("snapshot.lxcLoginSyncFailed")
    try:
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        if resource is None:
            return None
        if (
            resource.login_password_pending_encrypted
            or resource.login_password_pending_hash
        ):
            # 待套用的密碼本來就會在下次開機寫回，不用再搬
            return None
        if resource.login_password_encrypted:
            resource.login_password_pending_encrypted = (
                resource.login_password_encrypted
            )
            resource.login_password_pending_hash = None
        elif resource.login_password_hash:
            resource.login_password_pending_hash = resource.login_password_hash
            resource.login_password_pending_encrypted = None
        else:
            return None
        session.add(resource)
        session.commit()
    except Exception:
        try:
            session.rollback()
        except Exception:
            logger.error(
                "Failed to roll back session after LXC %s login password "
                "sync failed",
                vmid,
                exc_info=True,
            )
        logger.error(
            "Failed to queue recorded login password for LXC %s after "
            "snapshot rollback",
            vmid,
            exc_info=True,
        )
        return t("snapshot.lxcLoginSyncFailed")
    return None


def _sync_onboot_if_stopped_after_rollback(
    node: str, vmid: int, resource_type: str
) -> None:
    """回滾後機器停在關機時把 onboot 寫回 0。

    回滾會把設定換回快照當時的樣子，含 onboot：快照是在開機後拍的時 onboot
    通常是 1，機器回滾後卻停在關機，節點重開時會自動開機。含記憶體狀態的
    回滾機器回滾後是執行中，不動 onboot。讀不到電源狀態時記 ERROR 不猜，
    也不讓回滾失敗（``sync_onboot`` 本身也是 best-effort）。
    """
    try:
        status = proxmox_service.get_status(node, vmid, resource_type)
    except Exception:
        logger.error(
            "Failed to read %s %s status after snapshot rollback; "
            "onboot was not synced",
            resource_type,
            vmid,
            exc_info=True,
        )
        return
    if str(status.get("status") or "").lower() != "stopped":
        return
    try:
        proxmox_service.sync_onboot(node, vmid, resource_type, "stop")
    except Exception:
        logger.error(
            "Failed to sync onboot for %s %s after snapshot rollback",
            resource_type,
            vmid,
            exc_info=True,
        )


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
    # 含記憶體狀態的快照回滾後機器就是執行中：因疑似挖礦被暫停的只有管理員能回滾
    mining_guard.ensure_start_allowed(session, vmid, actor_id=user_id)
    node = resource_info["node"]
    resource_type = resource_info["type"]

    _end_read_transaction(session)
    require_snapshot_available(node, vmid, resource_type)
    # 含記憶體狀態的快照回滾後機器就是執行中：先檢查使用時段
    _enforce_start_window_if_vmstate(session, node, vmid, resource_type, snapname)
    # 回滾會把 CPU／記憶體規格也換回快照當時的樣子：先記下目前的規格
    before_spec, spec_capture_error = _capture_spec_before_rollback(
        node, vmid, resource_type
    )
    operation_lease_service.ensure_current_owner(session, vmid)
    task = proxmox_service.rollback_snapshot(node, vmid, resource_type, snapname)
    # 回滾把磁碟換回快照當時的樣子：下次開機可能產生新的 host key，
    # 清掉釘選的舊 key（清除失敗只記 ERROR，不讓回滾失敗）
    reset_service.forget_ssh_host_key_after_rollback(vmid)
    # 回滾把 hostpci 也換回快照時的樣子：恢復成最近一次已套用的顯卡調整。快照含
    # 記憶體狀態時機器回滾後是執行中，會拿到「執行中，顯卡未恢復」的警告
    gpu_warning = reset_service.restore_gpus_after_rollback(node, vmid, resource_type)
    spec_warning = _restore_specs_after_rollback(
        node, vmid, resource_type, before_spec, spec_capture_error
    )
    # 回滾把 onboot 換回快照當時的 1：機器停在關機時寫回 0
    _sync_onboot_if_stopped_after_rollback(node, vmid, resource_type)
    lxc_warning = _sync_lxc_login_after_rollback(session, node, vmid, resource_type)
    warnings = [w for w in (gpu_warning, spec_warning, lxc_warning) if w]

    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="snapshot_rollback",
        details=(
            f"Rolled back to snapshot '{snapname}'"
            + reset_service.gpu_warning_note(gpu_warning)
            + "".join(f"; {warning}" for warning in (spec_warning, lxc_warning) if warning)
        ),
    )

    logger.info(f"Rolled back to snapshot '{snapname}' for {vmid}")
    return {
        "message": f"Rolled back to snapshot '{snapname}' successfully",
        "task_id": task,
        "warning": "; ".join(warnings) if warnings else None,
    }
