"""一鍵環境重置（E1）：rollback 到受保護的 skylab-init 初始快照。

- ``ensure_init_snapshot``：provision 完成點呼叫，best-effort；失敗只記
  warning（該 VM 之後「重置不可用」，可由老師/admin 補建）。
- ``start_reset``：API 進入點，驗證前置條件後入列 arq 任務（202）。
- ``run_reset_task``：worker 端 handler 本體（見 ``resource/tasks.py``）。
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any, Literal, ParamSpec, TypeVar
from urllib.parse import quote, unquote

from sqlalchemy import text
from sqlmodel import Session, col, select

from app.core.db import end_read_transaction
from app.core.i18n import t
from app.core.security import decrypt_value
from app.exceptions import BadRequestError, ConflictError
from app.infrastructure.queue import enqueue_task_sync
from app.infrastructure.ssh import forget_host_key
from app.models import VMTemplate, VMTemplateStatus
from app.models.task_record import TaskRecord, TaskRecordStatus
from app.repositories import resource as resource_repo
from app.services.proxmox import proxmox_service
from app.services.resource import guest_ssh_login, operation_lease_service
from app.services.resource._guest_helpers import resource_type
from app.services.resource.snapshot_capability import require_snapshot_available
from app.services.security import mining_guard
from app.services.user import audit_service
from app.services.vm import gpu_change_guard
from app.utils.login_password import is_login_password_hash

logger = logging.getLogger(__name__)

TASK_RESET = "resource.reset"

INIT_SNAPSHOT_NAME = "skylab-init"
INIT_SNAPSHOT_DESCRIPTION = "SkyLab 初始快照（受保護）"
INIT_SNAPSHOT_WAIT_SECONDS = 120.0
INIT_SNAPSHOT_ATTEMPTS = 3
INIT_SNAPSHOT_RETRY_SECONDS = 10.0

# PVE 回傳的 ZFS 儲存類型：本機 ZFS 是 zfspool，ZFS over iSCSI 是 zfs，
# 兩種都只能回滾到最新的一個快照。
_ZFS_STORAGE_TYPES = frozenset({"zfspool", "zfs"})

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
        from app.services.resource import resource_service

        def _sync(session: Session) -> None:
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

        # 在租約上下文裡時用接手那支 session 的同一個引擎開 session；
        # 逾時收尾接手原租約時這支 session 才會讀得到同一份資料庫。
        with operation_lease_service.current_lease_session() as session:
            if session is None:
                from app.core.db import engine

                with Session(engine) as fallback:
                    _sync(fallback)
            else:
                _sync(session)
    except Exception:
        # Reset success must not be turned into a failure because a repair
        # attempt could not reach the guest or the database.
        logger.warning(
            "Failed to sync platform SSH key after LXC reset for vmid=%s",
            vmid,
            exc_info=True,
        )


def _restore_recorded_credentials(
    node: str, vmid: int, rtype: Literal["qemu", "lxc"], *, was_running: bool
) -> str | None:
    """回滾把整份設定換回初始快照當時的樣子之後，把資料庫記錄的憑證寫回來。

    QEMU 的 ``cipassword``／``sshkeys`` 都在設定裡：初始快照之後重設過密碼或
    重新產生過平台金鑰，資源詳情顯示的憑證和開機後 cloud-init 用的會不一樣。
    回滾後、開機前把已記錄的密碼（明文或 SHA-512 crypt 雜湊）與平台公鑰
    寫回去；沒有已記錄的密碼（沿用範本內建憑證）就只補平台公鑰。Windows
    只收明文密碼，雜湊寫不進去時跳過密碼並回傳警告。

    LXC 執行中重置時由 ``_sync_lxc_platform_key_after_start`` 在開機後補
    金鑰與密碼；關機中重置時把已記錄的密碼複製到待套用欄位，讓下一次受管
    開機補寫。

    不拋例外：讀不到資料庫記錄或解密失敗時記 ERROR 並回傳警告（重置照樣算
    成功）；記錄存在但寫不回去時也回傳警告。沒有已記錄的憑證時回傳 None。
    """
    if rtype == "lxc" and was_running:
        return None
    try:
        with _open_lease_session() as session:
            resource = resource_repo.get_resource_by_vmid(
                session=session, vmid=vmid
            )
            if resource is None:
                return None
            if rtype == "lxc":
                return _queue_lxc_recorded_password(session, resource, vmid)
            return _restore_qemu_recorded_credentials(node, vmid, resource)
    except Exception:
        logger.error(
            "Failed to read recorded credentials for vmid=%s after reset", vmid,
            exc_info=True,
        )
        if rtype == "lxc":
            return t("reset.lxc_password_not_queued")
        return t("reset.credentials_not_restored")


def _queue_lxc_recorded_password(
    session: Session, resource: Any, vmid: int
) -> str | None:
    """關機中的 LXC 重置後：把已記錄的密碼複製到待套用欄位，下次開機補寫。"""
    if (
        getattr(resource, "login_password_pending_encrypted", None)
        or getattr(resource, "login_password_pending_hash", None)
    ):
        # 待套用的密碼本來就會在下次開機寫回，不用再搬
        return None
    if getattr(resource, "login_password_encrypted", None):
        resource.login_password_pending_encrypted = (
            resource.login_password_encrypted
        )
        resource.login_password_pending_hash = None
    elif getattr(resource, "login_password_hash", None):
        resource.login_password_pending_hash = resource.login_password_hash
        resource.login_password_pending_encrypted = None
    else:
        return None
    try:
        session.add(resource)
        session.commit()
    except Exception:
        try:
            session.rollback()
        except Exception:
            logger.error(
                "Failed to roll back session after queuing LXC %s login "
                "password for the next start",
                vmid,
                exc_info=True,
            )
        logger.error(
            "Failed to queue recorded login password for LXC %s after reset",
            vmid,
            exc_info=True,
        )
        return t("reset.lxc_password_not_queued")
    return None


def _restore_qemu_recorded_credentials(
    node: str, vmid: int, resource: Any
) -> str | None:
    """把已記錄的 QEMU 密碼與平台公鑰寫回 PVE 設定（開機前）。"""
    secret: str | None = None
    if getattr(resource, "login_password_pending_encrypted", None):
        secret = decrypt_value(resource.login_password_pending_encrypted)
    elif getattr(resource, "login_password_pending_hash", None):
        secret = resource.login_password_pending_hash
    elif getattr(resource, "login_password_encrypted", None):
        secret = decrypt_value(resource.login_password_encrypted)
    elif getattr(resource, "login_password_hash", None):
        secret = resource.login_password_hash
    public_key = str(getattr(resource, "ssh_public_key", None) or "").strip()
    if not secret and not public_key:
        return None
    try:
        config = proxmox_service.get_config(node, vmid, "qemu")
    except Exception as exc:
        logger.error(
            "Failed to read QEMU %s config to restore recorded credentials: %s",
            vmid, exc, exc_info=True,
        )
        return t("reset.credentials_not_restored")
    failed = False
    if secret and not (
        str(config.get("ostype") or "").startswith("w")
        and is_login_password_hash(secret)
    ):
        # Windows 的 cloudbase-init 只收明文：雜湊寫不進去，跳過並警告，
        # 不可把雜湊寫進 cipassword 讓機器登不進去
        try:
            proxmox_service.update_config(node, vmid, "qemu", cipassword=secret)
        except Exception as exc:
            logger.error(
                "Failed to restore recorded cipassword for QEMU %s: %s",
                vmid, exc, exc_info=True,
            )
            failed = True
    elif secret:
        logger.error(
            "Recorded login password for Windows QEMU %s is only stored as a "
            "hash; leaving the reset cipassword unchanged",
            vmid,
        )
        failed = True
    if public_key:
        keys = [
            line.strip()
            for line in unquote(str(config.get("sshkeys") or "")).splitlines()
            if line.strip()
        ]
        if public_key not in keys:
            try:
                proxmox_service.update_config(
                    node, vmid, "qemu", sshkeys=quote("\n".join([*keys, public_key]), safe="")
                )
            except Exception as exc:
                logger.error(
                    "Failed to restore platform SSH key for QEMU %s: %s",
                    vmid, exc, exc_info=True,
                )
                failed = True
    return t("reset.credentials_not_restored") if failed else None


def forget_ssh_host_key_after_rollback(vmid: int) -> None:
    """回滾或還原把磁碟換回較早的狀態後，機器下次開機會重新產生 SSH host key：清掉釘選的舊 key。

    一鍵重置、快照回滾與備份還原共用。初始快照或較早的備份通常早於首次開機
    完成，磁碟裡還沒有 host key；回滾／還原後第一次開機會產生新 key，IP 卻
    不變。平台的 known_hosts 還留著舊 key 時，之後的 SSH 連線會一律被拒。
    清除失敗只記 ERROR，不讓回滾或還原失敗。
    """
    try:
        with _open_lease_session() as session:
            ip = resource_repo.get_allocated_ip_address(
                session=session, vmid=vmid
            ) or resource_repo.get_cached_ip_address(session=session, vmid=vmid)
        if not ip:
            logger.warning(
                "No IP recorded for vmid=%s; SSH host key not cleared after rollback",
                vmid,
            )
            return
        forget_host_key(ip)
    except Exception:
        logger.error(
            "Failed to clear SSH host key for vmid=%s after rollback", vmid,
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


def _error_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _spec_params_from_config(config: dict[str, Any], rtype: str) -> dict[str, Any]:
    """機器設定裡的 CPU／記憶體欄位（回滾後要寫回的那些）。

    QEMU 是 ``cores``（每個 socket）加 ``sockets``，LXC 的設定是 ``cpus``
    （總數）。只收有值的欄位，寫回時和回滾後的設定比對，只寫不同的。
    """
    keys = ("cores", "sockets", "memory") if rtype == "qemu" else ("cpus", "cores", "memory")
    return {
        key: config[key] for key in keys if key in config and config[key] is not None
    }


# PVE 以能整除的最大單位輸出 size：1024G 會變成 1T，不是整數 GiB 的
# 磁碟（例如雲端映像檔的 3584M）會以 M 輸出。換算與 operations 的
# ``_parse_disk_size_gb`` 相同：T 乘 1024、M／K 無條件進位成 GB。
_DISK_SIZE_GB_FACTORS = {"": 1.0, "K": 1 / 1024**2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}
_DISK_SIZE_RE = re.compile(r"size=(\d+(?:\.\d+)?)([KMGT]?)(?:[,\)]|$)", re.IGNORECASE)


def _parse_disk_size_gb(disk_value: str) -> int | None:
    """從磁碟設定字串的 ``size=`` 解析容量（GB，整數）。"""
    match = _DISK_SIZE_RE.search(disk_value)
    if match is None:
        return None
    try:
        gib = float(match.group(1)) * _DISK_SIZE_GB_FACTORS[match.group(2).upper()]
    except ValueError:
        return None
    if gib <= 0:
        return 0
    return max(1, math.ceil(gib - 1e-9))


def _capture_spec_before_rollback(
    node: str, vmid: int, rtype: Literal["qemu", "lxc"]
) -> tuple[dict[str, Any], Exception | None]:
    """回滾前記下目前的 CPU／記憶體與主磁碟大小；讀不到設定時記 ERROR 並回傳錯誤。

    磁碟大小讀不到不算整份擷取失敗：只放棄磁碟那一部分的恢復，CPU／記憶體
    照樣記。
    """
    try:
        config = proxmox_service.get_config(node, vmid, rtype)
    except Exception as exc:
        logger.error(
            "Failed to read %s %s spec before reset; it will not be restored "
            "after the rollback",
            rtype,
            vmid,
            exc_info=True,
        )
        return {}, exc
    disk_gb: int | None = None
    try:
        disk = proxmox_service.main_disk(config, rtype)
        if disk:
            disk_gb = _parse_disk_size_gb(disk[1])
    except Exception:
        logger.error(
            "Failed to read %s %s main disk size before reset; the disk will "
            "not be resized back after the rollback",
            rtype,
            vmid,
            exc_info=True,
        )
    return {"params": _spec_params_from_config(config, rtype), "disk_gb": disk_gb}, None


def _restore_specs_after_rollback(
    node: str,
    vmid: int,
    rtype: Literal["qemu", "lxc"],
    before_spec: dict[str, Any],
    capture_error: Exception | None,
) -> str | None:
    """回滾把整份設定換回初始快照當時的樣子，CPU／記憶體與磁碟大小也一樣：寫回回滾前的規格。

    還原成回滾前的規格不會比回滾前多佔配額，所以不需要另外查配額；已套用的
    規格調整也不會被無聲撤銷。磁碟只放大、不縮小：回滾後比回滾前小才用增量
    resize 撐回來。寫不回去時回傳警告，不讓重置失敗。
    """
    if capture_error is not None:
        return t("reset.spec_not_restored", error=_error_text(capture_error))
    params = before_spec.get("params") or {}
    before_disk_gb = before_spec.get("disk_gb")
    if not params and before_disk_gb is None:
        return None
    try:
        after_config = proxmox_service.get_config(node, vmid, rtype)
        after_params = _spec_params_from_config(after_config, rtype)
        diff: dict[str, Any] = {}
        # cores 與 sockets 只要有一個被換掉就兩個一起寫回，否則 update_config
        # 會把 sockets 正規化成 1，總 vCPU 數會變掉
        if any(
            after_params.get(key) != value
            for key, value in params.items()
            if key in ("cores", "sockets")
        ):
            for key in ("cores", "sockets"):
                if key in params:
                    diff[key] = params[key]
        for key in ("memory", "cpus"):
            if key in params and after_params.get(key) != params[key]:
                diff[key] = params[key]
        if diff:
            proxmox_service.update_config(node, vmid, rtype, **diff)
        if before_disk_gb is not None:
            disk = proxmox_service.main_disk(after_config, rtype)
            after_disk_gb = _parse_disk_size_gb(disk[1]) if disk else None
            if after_disk_gb is None:
                raise RuntimeError(
                    f"main disk size unknown for {rtype} {vmid} after reset"
                )
            if before_disk_gb > after_disk_gb:
                proxmox_service.resize_disk(
                    node, vmid, rtype, disk[0], f"+{before_disk_gb - after_disk_gb}G"
                )
    except Exception as exc:
        logger.error(
            "Failed to restore %s %s spec after reset", rtype, vmid, exc_info=True
        )
        return t("reset.spec_not_restored", error=_error_text(exc))
    return None


def _snapshot_time(snap: dict[str, Any]) -> int | None:
    try:
        return int(snap.get("snaptime"))
    except (TypeError, ValueError):
        return None


def _has_newer_snapshot_than_init(snapshots: list[dict[str, Any]]) -> bool:
    """skylab-init 之後是否還有較新的快照（``current`` 除外）。

    兩邊都有 ``snaptime`` 時依時間比；缺時間戳時依清單順序（PVE 以建立
    順序回傳快照清單），排在 skylab-init 後面的就算較新。
    """
    init_index = next(
        (
            index
            for index, snap in enumerate(snapshots)
            if snap.get("name") == INIT_SNAPSHOT_NAME
        ),
        None,
    )
    if init_index is None:
        return False
    init_time = _snapshot_time(snapshots[init_index])
    for index, snap in enumerate(snapshots):
        if index == init_index or snap.get("name") in (None, "current"):
            continue
        other_time = _snapshot_time(snap)
        if init_time is not None and other_time is not None:
            if other_time > init_time:
                return True
        elif index > init_index:
            return True
    return False


def _init_snapshot_blocked_by_zfs(
    node: str, vmid: int, rtype: Literal["qemu", "lxc"]
) -> bool:
    """主磁碟在 ZFS 儲存區且 skylab-init 不是最新快照時，回滾必定被 PVE 拒絕。

    ZFS 儲存只能回滾到最新的一個快照。讀不到設定、磁碟或儲存區清單時記
    ERROR 並回傳 False：不確定就維持原本的行為，讓回滾照舊失敗或成功，
    不因預檢的讀取錯誤擋住重置。
    """
    try:
        config = proxmox_service.get_config(node, vmid, rtype)
        disk = proxmox_service.main_disk(config, rtype)
        if not disk:
            return False
        storage_name = disk[1].split(",", 1)[0].split(":", 1)[0].strip()
        if not storage_name:
            return False
        is_zfs = any(
            (entry.get("storage") or entry.get("id")) == storage_name
            and str(entry.get("type") or "").lower() in _ZFS_STORAGE_TYPES
            for entry in proxmox_service.list_node_storages(node) or []
        )
        if not is_zfs:
            return False
        return _has_newer_snapshot_than_init(
            proxmox_service.list_snapshots(node, vmid, rtype)
        )
    except Exception:
        logger.error(
            "Failed to check whether init snapshot rollback is blocked by "
            "newer snapshots on ZFS for vmid=%s",
            vmid,
            exc_info=True,
        )
        return False


def _has_active_template_conversion(session: Session, vmid: int) -> bool:
    """這台機器是否有正在轉成範本／更新範本中的範本列（status 為 creating／updating）。"""
    return bool(
        session.exec(
            select(VMTemplate).where(
                VMTemplate.source_vmid == vmid,
                col(VMTemplate.status).in_(
                    [VMTemplateStatus.creating, VMTemplateStatus.updating]
                ),
            )
        ).all()
    )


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
    """背景任務本體：記電源狀態 → 強制停機 → rollback → 恢復顯卡、補回規格與
    憑證、清除釘選的 host key → 原狀態恢復。

    回傳顯卡、規格或憑證沒恢復的警告（沒有是 None）。原本沒開機的機器設定
    一樣被 rollback 換回舊的，所以不論電源狀態都恢復顯卡、補回規格與憑證
    並清除 host key。原本關機的機器 rollback 後把 onboot 寫回 0（rollback 會
    把它換回初始快照當時的 1）。恢復之後開機失敗時，顯卡警告接在稽核與錯誤
    訊息後面（``StartAfterRollbackError``）。

    停機之後、開機之前失敗時，盡量把原本在跑的機器開回來：rollback 明確失敗
    （任務回報非 OK）時圍欄已解除，可以開機；等待逾時時 PVE 任務可能還在跑、
    圍欄也還沒解除，不可開機。開回的結果記在稽核裡。
    """
    gpu_warning: str | None = None
    spec_warning: str | None = None
    credential_warning: str | None = None
    stopped = False
    restarted = False
    try:
        # 排隊期間機器可能因疑似挖礦被暫停。暫停中的 VM 在 PVE 上仍是 running，
        # 不擋的話下面會把它當成原本在跑、重置後開回來
        mining_guard.ensure_start_allowed(lease_session, vmid, actor_id=user_id)
        # 入列後排隊期間可能又多了較新的快照：ZFS 只能回滾到最新快照，停機
        # 之前再檢查一次，必定失敗的情況不要先把機器停掉
        if _init_snapshot_blocked_by_zfs(node, vmid, rtype):
            raise ConflictError(t("reset.zfs_newer_snapshots"))
        # rollback 會把 CPU／記憶體與磁碟大小換回初始快照當時的樣子：停機前
        # 先記下目前的規格，rollback 後寫回（比照顯卡）
        before_spec, spec_capture_error = _capture_spec_before_rollback(
            node, vmid, rtype
        )
        # 重置要等好幾個 PVE 任務：查完就放掉讀取交易，不佔住資料庫連線
        end_read_transaction(lease_session)
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        status = proxmox_service.get_status(node, vmid, rtype)
        was_running = str(status.get("status") or "").lower() == "running"
        if was_running:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.control(node, vmid, rtype, "stop")
            stopped = True
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        proxmox_service.rollback_snapshot(node, vmid, rtype, INIT_SNAPSHOT_NAME)
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        if not was_running:
            # rollback 把 onboot 換回初始快照當時的 1：原本關機的機器寫回 0，
            # 否則節點重開時會自動開機。原本在跑的機器下面走 control 開機時
            # 會自己對齊
            proxmox_service.sync_onboot(node, vmid, rtype, "stop")
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        gpu_warning = restore_gpus_after_rollback(node, vmid, rtype)
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        spec_warning = _restore_specs_after_rollback(
            node, vmid, rtype, before_spec, spec_capture_error
        )
        credential_warning = _restore_recorded_credentials(
            node, vmid, rtype, was_running=was_running
        )
        forget_ssh_host_key_after_rollback(vmid)
        if was_running:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.control(node, vmid, rtype, "start")
            restarted = True
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            _sync_lxc_platform_key_after_start(node, vmid, rtype)
        _audit_reset(
            vmid, user_id, ok=True,
            detail=(
                f"Reset to {INIT_SNAPSHOT_NAME} (was_running={was_running})"
                + gpu_warning_note(gpu_warning)
                + (
                    f"; spec not restored: {spec_warning}"
                    if spec_warning
                    else ""
                )
                + (
                    f"; login credentials not restored: {credential_warning}"
                    if credential_warning
                    else ""
                )
            ),
        )
        logger.info("Reset vmid=%s to init snapshot", vmid)
        return _join_warnings(gpu_warning, spec_warning, credential_warning)
    except Exception as exc:
        restart_status = ""
        if stopped and not restarted:
            if isinstance(exc, TimeoutError):
                # 等待逾時：PVE 的回滾任務照跑，圍欄尚未解除，不可開機
                restart_status = "; machine left stopped (rollback still running on PVE)"
            else:
                try:
                    operation_lease_service.ensure_current_owner(
                        lease_session, vmid
                    )
                    proxmox_service.control(node, vmid, rtype, "start")
                    restart_status = "; machine restarted after failed reset"
                except Exception:
                    logger.warning(
                        "Could not restart vmid=%s after failed reset", vmid,
                        exc_info=True,
                    )
                    restart_status = "; machine left stopped after failed reset"
        # gpu_warning 只有在恢復顯卡之後才會有值：之前的失敗與原本一樣
        note = gpu_warning_note(gpu_warning)
        _audit_reset(
            vmid, user_id, ok=False,
            detail=f"Reset failed: {exc}{note}{restart_status}",
        )
        logger.exception("Reset failed for vmid=%s", vmid)
        if note:
            raise StartAfterRollbackError(
                f"{str(exc) or type(exc).__name__}{note}{restart_status}"
            ) from exc
        raise


def _join_warnings(*warnings: str | None) -> str | None:
    return "\n".join(warning for warning in warnings if warning) or None


def run_reset_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """worker 端 handler：解包 payload 後執行重置，回傳結果寫入 TaskRecord。

    顯卡或憑證沒恢復時結果帶 ``warning``（背景任務頁顯示），沒有警告就不帶這個鍵。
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
    對「開始套用」是序列化的；這項檢查因此放在拿鎖之後。正在轉成範本或更新
    範本的母機也回 409（同一把鎖，檢查也在鎖內）。
    因疑似挖礦被暫停的機器只有管理員能重置，其他人回 409；任務執行時會再查一次
    （``_run_reset_unlocked``），所以這裡不必在鎖內。
    """
    mining_guard.ensure_start_allowed(session, vmid, actor_id=user.id)
    node = str(resource_info["node"])
    rtype = resource_type(resource_info)
    require_snapshot_available(node, vmid, rtype)
    if not _has_init_snapshot(node, vmid, rtype):
        raise BadRequestError(t("reset.no_init_snapshot"))
    # 主磁碟在 ZFS 上且 skylab-init 不是最新快照時，回滾必定被 PVE 拒絕：
    # 入列前就擋下，不要先把機器停掉
    if _init_snapshot_blocked_by_zfs(node, vmid, rtype):
        raise ConflictError(t("reset.zfs_newer_snapshots"))
    _lock_reset_enqueue(session, vmid)
    gpu_change_guard.ensure_not_applying(session, vmid, rollback=True)
    # 正在轉成範本／更新範本的母機不能重置：重置會 rollback 並重新開機，
    # 把轉換中的內容換回初始快照。轉換入口拿同一把鎖，檢查放在鎖內才序列化
    if _has_active_template_conversion(session, vmid):
        session.rollback()
        raise ConflictError(t("reset.template_conversion_running"))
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
