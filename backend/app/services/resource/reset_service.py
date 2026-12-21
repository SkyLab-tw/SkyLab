"""一鍵環境重置（E1）：rollback 到受保護的 skylab-init 初始快照。

- ``ensure_init_snapshot``：provision 完成點呼叫，best-effort；失敗只記
  warning（該 VM 之後「重置不可用」，可由老師/admin 補建）。
- ``start_reset``：API 進入點，驗證前置條件後入列 arq 任務（202）。
- ``run_reset_task``：worker 端 handler 本體（見 ``resource/tasks.py``）。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any, Literal, ParamSpec, TypeVar

from sqlalchemy import text
from sqlmodel import Session, col, select

from app.core.db import end_read_transaction
from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError
from app.infrastructure.queue import enqueue_task_sync
from app.models.task_record import TaskRecord, TaskRecordStatus
from app.services.proxmox import proxmox_service
from app.services.resource import guest_ssh_login, operation_lease_service
from app.services.resource._guest_helpers import resource_type
from app.services.resource.snapshot_capability import require_snapshot_available
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

TASK_RESET = "resource.reset"

INIT_SNAPSHOT_NAME = "skylab-init"
INIT_SNAPSHOT_DESCRIPTION = "SkyLab 初始快照（受保護）"
INIT_SNAPSHOT_WAIT_SECONDS = 120.0
INIT_SNAPSHOT_ATTEMPTS = 3
INIT_SNAPSHOT_RETRY_SECONDS = 10.0

# 同一台機器的重置入列用 advisory lock 序列化（兩個 int4 的 key 空間，
# 與其他單一 bigint 的 advisory lock 不重疊）；第一個 key 是命名空間。
_RESET_LOCK_NAMESPACE = 0x52535431  # "RST1"

P = ParamSpec("P")
R = TypeVar("R")


def _leased_reset_operation(func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        options: dict[str, Any] = dict(kwargs)
        session = options.get("session", args[0] if args else None)
        if session is None:
            session = _open_lease_session()
        vmid = options["vmid"]
        with operation_lease_service.lease(
            session,
            vmid,
            "reset",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


def _has_init_snapshot(node: str, vmid: int, rtype: Literal["qemu", "lxc"]) -> bool:
    snapshots = proxmox_service.list_snapshots(node, vmid, rtype)
    return any(s.get("name") == INIT_SNAPSHOT_NAME for s in snapshots)


def ensure_init_snapshot(vmid: int) -> bool:
    """Best-effort initial snapshot, serialized with other VM operations."""
    entered = False
    try:
        with _open_lease_session() as session:
            with operation_lease_service.lease(
                session,
                vmid,
                "snapshot",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                entered = True
                return _ensure_init_snapshot_unlocked(vmid, lease_session=session)
    except ConflictError:
        if entered:
            raise
        logger.info("Init snapshot skipped for vmid=%s: operation lease held", vmid)
        return False


def _ensure_init_snapshot_unlocked(vmid: int, *, lease_session: Session) -> bool:
    """Provision 完成點 hook；失敗不阻斷 provision。

    provision 尾聲常伴隨剛下發的 start（qmstart 持有 config lock），
    快照會被 PVE 以 lock timeout 拒絕，因此帶固定間隔重試。

    機器所在 storage 本來就不支援快照時直接放棄，不重試：重試也不會成功，
    只會讓每台機器的 provision 多等兩輪間隔。
    """
    for attempt in range(1, INIT_SNAPSHOT_ATTEMPTS + 1):
        try:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            info = proxmox_service.find_resource(vmid)
            node = str(info["node"])
            rtype = resource_type(info)
            if not proxmox_service.has_snapshot_feature(node, vmid, rtype):
                logger.info(
                    "Init snapshot skipped for vmid=%s: snapshots are not"
                    " supported on its storage",
                    vmid,
                )
                return False
            if _has_init_snapshot(node, vmid, rtype):
                return True
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.create_snapshot(
                node,
                vmid,
                rtype,
                wait_timeout_seconds=INIT_SNAPSHOT_WAIT_SECONDS,
                snapname=INIT_SNAPSHOT_NAME,
                description=INIT_SNAPSHOT_DESCRIPTION,
            )
            logger.info("Init snapshot created for vmid=%s", vmid)
            return True
        except Exception:
            if attempt < INIT_SNAPSHOT_ATTEMPTS:
                logger.info(
                    "Init snapshot attempt %d/%d failed for vmid=%s;"
                    " retrying in %.0fs",
                    attempt,
                    INIT_SNAPSHOT_ATTEMPTS,
                    vmid,
                    INIT_SNAPSHOT_RETRY_SECONDS,
                )
                time.sleep(INIT_SNAPSHOT_RETRY_SECONDS)
                continue
            logger.warning(
                "Init snapshot failed for vmid=%s (reset unavailable until"
                " an instructor re-creates it)",
                vmid,
                exc_info=True,
            )
    return False


@_leased_reset_operation
def create_init_snapshot(
    session: Session, *, vmid: int, resource_info: dict[str, Any], user: Any
) -> dict[str, str]:
    """老師/admin 為舊 VM 補建初始快照；已存在回 409。

    顯卡調整套用中也回 409（和建立一般快照一樣）。建機流程走的是
    ``ensure_init_snapshot``，同樣受 per-VM lease 保護。
    """
    gpu_change_guard.ensure_not_applying(session, vmid)
    node = str(resource_info["node"])
    rtype = resource_type(resource_info)
    if isinstance(session, Session):
        end_read_transaction(session)
    require_snapshot_available(node, vmid, rtype)
    if _has_init_snapshot(node, vmid, rtype):
        raise ConflictError(t("reset.init_snapshot_exists"))
    operation_lease_service.ensure_current_owner(session, vmid)
    proxmox_service.create_snapshot(
        node,
        vmid,
        rtype,
        wait_timeout_seconds=INIT_SNAPSHOT_WAIT_SECONDS,
        snapname=INIT_SNAPSHOT_NAME,
        description=INIT_SNAPSHOT_DESCRIPTION,
    )
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action="snapshot_create",
        details="Created protected init snapshot skylab-init",
    )
    return {"message": "初始快照已建立", "snapname": INIT_SNAPSHOT_NAME}


def _audit_reset(vmid: int, user_id: uuid.UUID, *, ok: bool, detail: str) -> None:
    """背景任務內寫 audit（獨立 session；失敗吞掉）。"""
    from app.core.db import engine

    logger.log(
        logging.INFO if ok else logging.WARNING,
        "Reset audit for vmid=%s ok=%s: %s",
        vmid,
        ok,
        detail,
    )
    try:
        with Session(engine) as session:
            audit_service.log_action(
                session=session,
                user_id=user_id,
                vmid=vmid,
                action="snapshot_rollback",
                details=detail,
            )
    except Exception:
        logger.warning("Failed to audit reset for vmid=%s", vmid, exc_info=True)


def _sync_lxc_platform_key_after_start(
    node: str, vmid: int, rtype: Literal["qemu", "lxc"]
) -> None:
    """Best-effort key repair after a snapshot rollback restarts an LXC.

    QEMU 只補 sshd 的密碼登入設定（回滾可能退回設定前的狀態）。
    """
    if rtype != "lxc":
        guest_ssh_login.schedule_after_start(node, vmid, rtype)
        return

    try:
        from app.core.db import engine
        from app.services.resource import resource_service

        with Session(engine) as session:
            resource_service.ensure_lxc_platform_key(
                session=session,
                node=node,
                vmid=vmid,
            )
            resource_service.ensure_lxc_login_password(
                session=session,
                node=node,
                vmid=vmid,
                reapply_recorded=True,
            )
    except Exception:
        # Reset success must not be turned into a failure because a repair
        # attempt could not reach the guest or the database.
        logger.warning(
            "Failed to sync platform SSH key after LXC reset for vmid=%s",
            vmid,
            exc_info=True,
        )


def restore_gpus_after_rollback(
    node: str, vmid: int, rtype: Literal["qemu", "lxc"]
) -> str | None:
    """回滾或還原把機器設定整個換回舊的（``hostpci`` 也是）之後、開機之前呼叫：
    把顯卡恢復成最近一次已套用的顯卡調整。只有 QEMU 有顯卡。

    重置、備份還原、快照回滾共用。回傳給使用者看的警告（沒有是 None）；不拋
    例外，有警告時操作照樣算成功、照樣開機，警告只是帶出去。
    """
    if rtype != "qemu":
        return None
    # gpu_change_runner 經 gpu_move_check 匯入 backup_service，backup_service 又
    # 匯入本模組：只能在這裡延後匯入。經模組屬性呼叫，測試替身才換得到
    from app.services.vm import gpu_change_runner

    return gpu_change_runner.restore_intended_gpus(node, vmid)


def gpu_warning_note(warning: str | None) -> str:
    """接在稽核內容與錯誤訊息後面的顯卡警告；沒有警告是空字串。"""
    return f"; GPU not restored: {warning}" if warning else ""


class StartAfterRollbackError(Exception):
    """重置或還原之後開機失敗，而且顯卡沒有恢復。

    設定可能還指向舊的卡，這正是最可能開不了機的原因：訊息是原本的錯誤接上
    ``gpu_warning_note``，背景任務頁（顯示例外訊息）才看得到。原本的例外在
    ``__cause__``。沒有顯卡警告時不用它，原本的例外照舊往上。
    """


def _open_lease_session() -> Session:
    from app.core.db import engine

    return Session(engine)


def _run_reset(
    vmid: int, node: str, rtype: Literal["qemu", "lxc"], user_id: uuid.UUID
) -> str | None:
    """Run reset while holding the same per-VM lease as other PVE writers."""
    with _open_lease_session() as session:
        with operation_lease_service.lease(
            session,
            vmid,
            "reset",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _run_reset_unlocked(
                vmid, node, rtype, user_id, lease_session=session
            )


def _run_reset_unlocked(
    vmid: int,
    node: str,
    rtype: Literal["qemu", "lxc"],
    user_id: uuid.UUID,
    *,
    lease_session: Session,
) -> str | None:
    """背景任務本體：記電源狀態 → 強制停機 → rollback → 恢復顯卡 → 原狀態恢復。

    回傳顯卡沒恢復的警告（沒有是 None）。原本沒開機的機器設定一樣被 rollback
    換回舊的，所以不論電源狀態都恢復顯卡。恢復之後開機失敗時，顯卡警告接在
    稽核與錯誤訊息後面（``StartAfterRollbackError``）。
    """
    gpu_warning: str | None = None
    try:
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        status = proxmox_service.get_status(node, vmid, rtype)
        was_running = str(status.get("status") or "").lower() == "running"
        if was_running:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.control(node, vmid, rtype, "stop")
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        proxmox_service.rollback_snapshot(node, vmid, rtype, INIT_SNAPSHOT_NAME)
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        gpu_warning = restore_gpus_after_rollback(node, vmid, rtype)
        if was_running:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.control(node, vmid, rtype, "start")
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            _sync_lxc_platform_key_after_start(node, vmid, rtype)
        _audit_reset(
            vmid, user_id, ok=True,
            detail=(
                f"Reset to {INIT_SNAPSHOT_NAME} (was_running={was_running})"
                + gpu_warning_note(gpu_warning)
            ),
        )
        logger.info("Reset vmid=%s to init snapshot", vmid)
        return gpu_warning
    except Exception as exc:
        # gpu_warning 只有在恢復顯卡之後才會有值：之前的失敗與原本一樣
        note = gpu_warning_note(gpu_warning)
        _audit_reset(vmid, user_id, ok=False, detail=f"Reset failed: {exc}{note}")
        logger.exception("Reset failed for vmid=%s", vmid)
        if note:
            raise StartAfterRollbackError(
                f"{str(exc) or type(exc).__name__}{note}"
            ) from exc
        raise


def run_reset_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """worker 端 handler：解包 payload 後執行重置，回傳結果寫入 TaskRecord。

    顯卡沒恢復時結果帶 ``warning``（背景任務頁顯示），沒有警告就不帶這個鍵。
    """
    vmid = int(payload["vmid"])
    node = str(payload["node"])
    rtype: Literal["qemu", "lxc"] = "lxc" if payload.get("rtype") == "lxc" else "qemu"
    user_id = uuid.UUID(str(payload["user_id"]))
    logger.info("Reset task %s started for vmid=%s", task_id, vmid)
    warning = _run_reset(vmid, node, rtype, user_id)
    result: dict[str, Any] = {"vmid": vmid}
    if warning:
        result["warning"] = warning
    return result


def _lock_reset_enqueue(session: Session, vmid: int) -> None:
    """交易層級鎖住這台機器的重置入列，直到 TaskRecord 寫入的 commit 為止。

    必須用 xact 版：DB 經 PgBouncer transaction pooling，session 版的鎖
    會殘留在被共用的 server 連線上。非 PostgreSQL（單元測試）直接略過。
    """
    get_bind = getattr(session, "get_bind", None)
    if get_bind is None:
        return
    bind = get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :vmid)"),
        {"ns": _RESET_LOCK_NAMESPACE, "vmid": vmid},
    )


def _has_active_reset(session: Session, vmid: int) -> bool:
    """同一台機器是否已有排隊中／執行中的重置任務。

    TaskRecord 的 vmid 只在 JSON payload 裡，進行中的重置筆數很少，
    直接取出後在 Python 端比對；卡住的紀錄由 reap_stale_task_records 回收。
    """
    rows = session.exec(
        select(TaskRecord).where(
            TaskRecord.task_type == TASK_RESET,
            col(TaskRecord.status).in_(
                [TaskRecordStatus.queued, TaskRecordStatus.running]
            ),
        )
    ).all()
    for row in rows:
        # payload 是 JSON 欄位，ORM 讀回來就是 dict；字串形式只為相容舊資料
        raw = row.payload
        try:
            payload = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            if isinstance(payload, dict) and int(payload.get("vmid")) == vmid:
                return True
        except (TypeError, ValueError):
            continue
    return False


def start_reset(
    session: Session, *, vmid: int, resource_info: dict[str, Any], user: Any
) -> str:
    """驗證前置條件後把重置入列；回傳 TaskRecord id（同時是 arq job id）。

    走 arq 而不是行程內背景任務：重置中途 API 重啟不會讓機器停在關機狀態。
    同一台機器已有排隊中／執行中的重置時回 409：兩個重置並行會讓後者在
    前者關機期間讀到 stopped，之後的 rollback 又把已開回來的機器關掉。
    檢查與寫入 TaskRecord 在同一個交易裡，並以 advisory xact lock 序列化。
    顯卡調整套用中也回 409：重置會關機、rollback，和套用的關機／搬移互相打斷。
    顯卡調整開始套用時會拿同一把鎖，所以「檢查沒有套用中」與「寫入 TaskRecord」
    對「開始套用」是序列化的；這項檢查因此放在拿鎖之後。
    """
    node = str(resource_info["node"])
    rtype = resource_type(resource_info)
    require_snapshot_available(node, vmid, rtype)
    if not _has_init_snapshot(node, vmid, rtype):
        raise BadRequestError(t("reset.no_init_snapshot"))
    _lock_reset_enqueue(session, vmid)
    gpu_change_guard.ensure_not_applying(session, vmid, rollback=True)
    if _has_active_reset(session, vmid):
        session.rollback()
        raise ConflictError(t("reset.already_running"))
    # 備份／還原同樣會停機、覆寫磁碟（還原還會清掉快照），共用同一把鎖卻只擋
    # 重置的話，重置會在它們執行中讀到錯的電源狀態或 rollback 失敗。
    # backup_service 已 import 本模組，只能在這裡延後 import。
    from app.services.resource import backup_service

    if backup_service._has_active_machine_task(session, vmid):
        session.rollback()
        raise ConflictError(t("backup.task_running"))
    # 不在這裡 commit：commit 會提前釋放上面的交易鎖；稽核紀錄跟著
    # enqueue_task_sync 寫入 TaskRecord 的那次 commit 一起落地。
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action="snapshot_rollback",
        details="Requested reset to init snapshot",
        commit=False,
    )
    record = enqueue_task_sync(
        session=session,
        task_type=TASK_RESET,
        user_id=user.id,
        payload={
            "vmid": vmid,
            "node": node,
            "rtype": rtype,
            "user_id": str(user.id),
        },
    )
    return str(record.id)
