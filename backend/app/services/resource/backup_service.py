"""機器備份／還原：快照不能用的機器以 vzdump 備份當還原點。

為什麼需要：磁碟在厚配置 LVM 之類不支援快照的 storage 上時（LXC 連 PVE 9 的
volume-chain 快照都用不了），使用者沒有任何「動手前先存檔」的手段。備份比
快照慢得多、佔空間也大，所以是獨立功能而不是偷偷頂替快照：

- 每個叢集（PVE 連線）由管理員指定 ``backup_storage``；沒設定就不開放。
- 備份 storage 往往和機構自己的排程備份共用，同一個 VMID 底下會混著別人的
  備份。SkyLab 建的備份在 notes 帶標記 ``skylab-backup:<機器建立時間>``，清單、
  還原、刪除都**只認標記相符的**——不會動到機構的備份，VMID 被重用時也看
  不到前一台機器的備份。
- 備份與還原都要好幾分鐘，走 arq 背景任務（202），進度在任務中心看。
- 機器刪除時由 ``purge_backups_for_removed_machine`` 一併清掉（PVE 的 purge
  不會刪備份檔）。
- 使用者刪除備份是移到資源回收桶（``trashed_backups`` 記哪一份）：檔案留在 PVE
  上，清單、還原都當它不存在，但仍然算在數量上限裡；30 天內可以放回清單，
  永久刪除（``purge_backup``）才真的刪檔。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, TypedDict
from urllib.parse import quote, unquote

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.db import end_read_transaction
from app.core.i18n import t
from app.core.permissions import is_admin
from app.core.security import decrypt_value
from app.exceptions import ConflictError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import get_proxmox_settings_for_node
from app.infrastructure.queue import enqueue_task_sync
from app.models import AuditAction, TrashedBackup, User
from app.models.task_record import TaskRecord, TaskRecordStatus
from app.repositories import governance as governance_repo
from app.repositories import mining as mining_repo
from app.repositories import resource as resource_repo
from app.services.network import block_rule_policy
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service, reset_service
from app.services.resource._guest_helpers import GuestType, resource_type
from app.services.security import mining_guard
from app.services.user import audit_service
from app.services.vm import gpu_change_guard
from app.utils.login_password import is_login_password_hash

logger = logging.getLogger(__name__)

TASK_BACKUP = "resource.backup"
TASK_RESTORE = "resource.restore"

# 同一台機器同時間只允許一個會改動機器狀態的任務（重置／備份／還原）
_EXCLUSIVE_TASK_TYPES = (reset_service.TASK_RESET, TASK_BACKUP, TASK_RESTORE)

# arq 任務上限 3600 秒（見 worker.py 的 job_timeout）；PVE 端的等待要留時間給收尾與稽核。
# 還原：停機 180 + 還原 3000 + 開機（租約等待預設上限 300）= 3480 秒，小於 3600。
# 還原等待不可再拉長：超過上限時 arq 會先把任務標成失敗，執行緒卻仍在背景
# 做完，收尾（規格／顯卡／防火牆／憑證）會和任務狀態對不上。
BACKUP_WAIT_SECONDS = 3300.0
RESTORE_WAIT_SECONDS = 3000.0
STOP_WAIT_SECONDS = 180.0

NOTE_MARKER = "skylab-backup"
DESCRIPTION_MAX_LENGTH = 120
_MARKER_RE = re.compile(rf"^{NOTE_MARKER}:(\d+)(?: \| (.*))?$")
# notes-template 會展開反斜線跳脫與 {{變數}}；控制字元會把單行備註拆成多行
_DESCRIPTION_STRIP_RE = re.compile(r"[\x00-\x1f\x7f\\{}]")

UnavailableReason = Literal["not_configured", "storage_unavailable", "unknown"]


class BackupCapabilityDict(TypedDict):
    available: bool
    reason: UnavailableReason | None
    requires_shutdown: bool
    max_count: int | None


class BackupInfoDict(TypedDict):
    volid: str
    created_at: int | None
    size: int | None
    description: str | None


# ─── 標記與清單 ───────────────────────────────────────────────────────────────


def _owner_token(created_at: datetime) -> int:
    """機器建立時間（秒）：同一個 VMID 被重用時，新舊兩台的值不同。"""
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return int(created_at.timestamp())


def clean_description(description: str | None) -> str | None:
    if not description:
        return None
    cleaned = " ".join(_DESCRIPTION_STRIP_RE.sub(" ", description).split())
    return cleaned[:DESCRIPTION_MAX_LENGTH].strip() or None


def build_notes(owner_token: int, description: str | None) -> str:
    cleaned = clean_description(description)
    marker = f"{NOTE_MARKER}:{owner_token}"
    return f"{marker} | {cleaned}" if cleaned else marker


def parse_notes(notes: object) -> tuple[int, str | None] | None:
    """解析備份備註；不是 SkyLab 建的（沒有標記）回 None。"""
    if not isinstance(notes, str):
        return None
    lines = notes.strip().splitlines()
    if not lines:
        return None
    match = _MARKER_RE.match(lines[0].strip())
    if match is None:
        return None
    return int(match.group(1)), (match.group(2) or "").strip() or None


def _backup_storage(node: str) -> str | None:
    storage = get_proxmox_settings_for_node(node).backup_storage
    return storage.strip() if storage and storage.strip() else None


def _require_storage(node: str) -> str:
    storage = _backup_storage(node)
    if storage is None:
        raise ConflictError(t("backup.not_configured"))
    try:
        usable = proxmox_service.storage_accepts_backups(node, storage)
    except Exception as exc:
        logger.warning(
            "Backup storage check failed for node=%s storage=%s", node, storage,
            exc_info=True,
        )
        raise ProxmoxError(t("backup.storage_unavailable")) from exc
    if not usable:
        raise ConflictError(t("backup.storage_unavailable"))
    return storage


def _storage_from_volid(volid: str) -> str | None:
    """volid 冒號前段是備份當時所在的 storage 名稱（``nas1:backup/...``）。"""
    if ":" not in volid:
        return None
    return volid.split(":", 1)[0].strip() or None


def _require_volid_storage(node: str, volid: str) -> str:
    """永久刪除要找的 storage 以 volid 為準，不用連線目前的備份設定。

    管理員換過備份 storage 後，舊 storage 上的檔案不會跟著搬；用目前的設定
    查不到 volid 時不能判定「已不在 PVE 上」。volid 沒有 storage 前段時
    才退回目前的設定。
    """
    storage = _storage_from_volid(volid)
    if storage is None:
        return _require_storage(node)
    try:
        usable = proxmox_service.storage_accepts_backups(node, storage)
    except Exception as exc:
        logger.warning(
            "Backup storage check failed for node=%s storage=%s", node, storage,
            exc_info=True,
        )
        raise ProxmoxError(t("backup.storage_unavailable")) from exc
    if not usable:
        raise ConflictError(t("backup.storage_unavailable"))
    return storage


def _require_owner_token(session: Session, vmid: int) -> int:
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise NotFoundError(t("backup.resource_not_tracked"))
    return _owner_token(resource.created_at)


def _owned_backups(
    node: str, storage: str, vmid: int, owner_token: int
) -> list[BackupInfoDict]:
    """這台機器（同一個建立時間）由 SkyLab 建立的備份，新的在前。"""
    owned: list[BackupInfoDict] = []
    for item in proxmox_service.list_backups(node, storage, vmid):
        parsed = parse_notes(item.get("notes"))
        if parsed is None or parsed[0] != owner_token:
            continue
        volid = item.get("volid")
        if not isinstance(volid, str) or not volid:
            continue
        ctime, size = item.get("ctime"), item.get("size")
        owned.append(
            {
                "volid": volid,
                "created_at": int(ctime) if isinstance(ctime, (int, float)) else None,
                "size": int(size) if isinstance(size, (int, float)) else None,
                "description": parsed[1],
            }
        )
    owned.sort(key=lambda b: b["created_at"] or 0, reverse=True)
    return owned


def _trashed_volids(session: Session, vmid: int) -> set[str]:
    """這台機器在資源回收桶裡的備份。"""
    return set(
        session.exec(
            select(TrashedBackup.volid).where(TrashedBackup.resource_vmid == vmid)
        ).all()
    )


def _visible_backups(
    session: Session, node: str, storage: str, vmid: int, owner_token: int
) -> list[BackupInfoDict]:
    """使用者看得到、用得到的備份：自己機器的、不在資源回收桶裡的。"""
    trashed = _trashed_volids(session, vmid)
    return [
        backup
        for backup in _owned_backups(node, storage, vmid, owner_token)
        if backup["volid"] not in trashed
    ]


def _require_owned_backup(
    session: Session, node: str, storage: str, vmid: int, owner_token: int, volid: str
) -> BackupInfoDict:
    """使用者送來的 volid 只拿來比對；之後一律用清單裡的那個值。

    在資源回收桶裡的備份當作不存在：不能拿來還原機器，也不能再刪一次。
    """
    for backup in _visible_backups(session, node, storage, vmid, owner_token):
        if backup["volid"] == volid:
            return backup
    raise NotFoundError(t("backup.not_found"))


# ─── 可用性 ───────────────────────────────────────────────────────────────────


def _backup_mode(node: str, vmid: int, rtype: GuestType) -> Literal["snapshot", "stop"]:
    """VM 一律線上備份；LXC 只有磁碟支援快照時才能線上備份，否則要先停機。

    查詢快照能力失敗時例外往上拋：不可把查詢失敗當成「不支援快照」改用停機
    模式，執行中的容器會在備份期間被停掉，且畫面上看到的可用性與實際行為不一致。
    """
    if rtype == "qemu":
        return "snapshot"
    return "snapshot" if proxmox_service.has_snapshot_feature(node, vmid, rtype) else "stop"


def _max_count(session: Session, user: Any) -> int | None:
    if is_admin(user):
        return None
    return int(
        governance_repo.get_governance_config(session=session).student_backup_max_count
    )


def get_capability(
    *, session: Session, vmid: int, resource_info: dict[str, Any], user: Any
) -> BackupCapabilityDict:
    """這台機器能不能用備份；前端據此決定要不要顯示備份分頁。"""
    node = str(resource_info["node"])
    rtype = resource_type(resource_info)

    def _unavailable(reason: UnavailableReason) -> BackupCapabilityDict:
        return {
            "available": False,
            "reason": reason,
            "requires_shutdown": False,
            "max_count": None,
        }

    try:
        storage = _backup_storage(node)
        if storage is None:
            return _unavailable("not_configured")
        if not proxmox_service.storage_accepts_backups(node, storage):
            return _unavailable("storage_unavailable")
    except Exception:
        logger.warning(
            "Backup capability check failed for vmid=%s on node=%s", vmid, node,
            exc_info=True,
        )
        return _unavailable("unknown")
    try:
        mode = _backup_mode(node, vmid, rtype)
    except Exception:
        logger.error(
            "Backup mode check failed for vmid=%s on node=%s", vmid, node,
            exc_info=True,
        )
        return _unavailable("unknown")
    return {
        "available": True,
        "reason": None,
        "requires_shutdown": mode == "stop",
        "max_count": _max_count(session, user),
    }


def list_backups(
    *, session: Session, vmid: int, resource_info: dict[str, Any]
) -> list[BackupInfoDict]:
    node = str(resource_info["node"])
    storage = _require_storage(node)
    return _visible_backups(
        session, node, storage, vmid, _require_owner_token(session, vmid)
    )


# ─── 入列 ─────────────────────────────────────────────────────────────────────


def _has_active_machine_task(session: Session, vmid: int) -> bool:
    """這台機器是否已有排隊中／執行中的重置、備份或還原任務。"""
    rows = session.exec(
        select(TaskRecord).where(
            col(TaskRecord.task_type).in_(_EXCLUSIVE_TASK_TYPES),
            col(TaskRecord.status).in_(
                [TaskRecordStatus.queued, TaskRecordStatus.running]
            ),
        )
    ).all()
    for row in rows:
        raw = row.payload
        try:
            payload = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            task_vmid = payload.get("vmid") if isinstance(payload, dict) else None
            if task_vmid is not None and int(task_vmid) == vmid:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _is_in_recycle_bin(session: Session, vmid: int) -> bool:
    """這台機器是不是在資源回收桶裡（worker 取得租約後再查一次）。"""
    return resource_repo.is_resource_trashed(session=session, vmid=vmid)


def _ensure_restore_allowed_with_open_incident(
    session: Session,
    vmid: int,
    *,
    actor: Any = None,
    actor_id: uuid.UUID | None = None,
) -> None:
    """未結案的挖礦事件（detected）時只有管理員能還原備份。

    ``mining_guard.ensure_start_allowed`` 只擋 suspended／banned：detected 的
    機器還在跑，擁有者還原舊備份會以 force 覆蓋整台、清掉存證快照，所以這裡
    一併擋下；detected 的機器仍可正常開關機。事件屬於前一台機器的舊事件
    不算（``has_current_open_incident`` 依機器建立時間判斷）。
    """
    if actor is not None and is_admin(actor):
        return
    if not mining_repo.has_current_open_incident(session=session, vmid=vmid):
        return
    if actor is None and actor_id is not None:
        found = session.get(User, actor_id)
        if found is not None and is_admin(found):
            return
    raise ConflictError(t("mining.restore_blocked_open_incident"))


def _enqueue_exclusive(
    session: Session,
    *,
    vmid: int,
    user: Any,
    task_type: str,
    payload: dict[str, Any],
    action: str,
    details: str,
) -> str:
    """交易鎖內檢查「沒有進行中的任務」再入列；回傳 TaskRecord id。

    與重置共用同一把 advisory xact lock（見 reset_service._lock_reset_enqueue），
    稽核紀錄跟著寫入 TaskRecord 的那次 commit 一起落地。備份與還原都經過這裡：
    顯卡調整套用中（關機、搬移、掛卡）不入列，回 409。顯卡調整開始套用時會拿
    同一把鎖，所以「檢查沒有套用中」與「寫入 TaskRecord」對「開始套用」是序列化
    的；這項檢查因此放在拿鎖之後。
    """
    reset_service._lock_reset_enqueue(session, vmid)
    gpu_change_guard.ensure_not_applying(session, vmid, rollback=True)
    # 正在轉成範本／更新範本的母機不能備份或還原：轉換會關機、改寫磁碟，
    # 與備份／還原搶同一台機器。轉換入口拿同一把鎖，檢查放在鎖內才序列化。
    if reset_service._has_active_template_conversion(session, vmid):
        session.rollback()
        raise ConflictError(t("backup.template_conversion_running"))
    if _has_active_machine_task(session, vmid):
        session.rollback()
        raise ConflictError(t("backup.task_running"))
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action=action,
        details=details,
        commit=False,
    )
    record = enqueue_task_sync(
        session=session, task_type=task_type, user_id=user.id, payload=payload
    )
    if record is None:
        raise ConflictError(t("backup.task_running"))
    return str(record.id)


def start_backup(
    session: Session,
    *,
    vmid: int,
    resource_info: dict[str, Any],
    user: Any,
    description: str | None,
) -> str:
    """驗證後把備份入列；回傳任務 id。"""
    node = str(resource_info["node"])
    rtype = resource_type(resource_info)
    storage = _require_storage(node)
    owner_token = _require_owner_token(session, vmid)

    limit = _max_count(session, user)
    if limit is not None:
        # 資源回收桶裡的備份檔還在儲存空間上，照樣算在上限裡
        existing = _owned_backups(node, storage, vmid, owner_token)
        if len(existing) >= limit:
            trashed = _trashed_volids(session, vmid)
            in_trash = sum(1 for backup in existing if backup["volid"] in trashed)
            if in_trash:
                raise ConflictError(
                    t(
                        "backup.max_count_reached_with_trash",
                        limit=limit,
                        trashed=in_trash,
                    )
                )
            raise ConflictError(t("backup.max_count_reached", limit=limit))

    return _enqueue_exclusive(
        session,
        vmid=vmid,
        user=user,
        task_type=TASK_BACKUP,
        payload={
            "vmid": vmid,
            "node": node,
            "rtype": rtype,
            "storage": storage,
            "notes": build_notes(owner_token, description),
            "user_id": str(user.id),
        },
        action="backup_create",
        details=f"Requested backup to storage '{storage}'",
    )


def start_restore(
    session: Session,
    *,
    vmid: int,
    resource_info: dict[str, Any],
    user: Any,
    volid: str,
) -> str:
    """驗證這份備份確實屬於這台機器後把還原入列；回傳任務 id。

    因疑似挖礦被暫停的機器只有管理員能還原，其他人回 409；任務執行時會再查一次。
    建立備份不會讓機器恢復執行，不擋。
    """
    mining_guard.ensure_start_allowed(session, vmid, actor_id=user.id)
    _ensure_restore_allowed_with_open_incident(session, vmid, actor=user)
    node = str(resource_info["node"])
    rtype = resource_type(resource_info)
    storage = _require_storage(node)
    backup = _require_owned_backup(
        session, node, storage, vmid, _require_owner_token(session, vmid), volid
    )
    return _enqueue_exclusive(
        session,
        vmid=vmid,
        user=user,
        task_type=TASK_RESTORE,
        payload={
            "vmid": vmid,
            "node": node,
            "rtype": rtype,
            "volid": backup["volid"],
            "user_id": str(user.id),
        },
        action="backup_restore",
        details=f"Requested restore from backup '{backup['volid']}'",
    )


def delete_backup(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    user: Any,
    volid: str,
) -> dict[str, str]:
    """使用者刪除一份備份：移到資源回收桶，檔案留在 PVE 上。回傳訊息與回收桶項目的 id。"""
    node = str(resource_info["node"])
    storage = _require_storage(node)
    backup = _require_owned_backup(
        session, node, storage, vmid, _require_owner_token(session, vmid), volid
    )
    created_at = backup["created_at"]
    trashed = TrashedBackup(
        resource_vmid=vmid,
        volid=backup["volid"],
        description=backup["description"],
        backup_created_at=(
            datetime.fromtimestamp(created_at, tz=timezone.utc)
            if created_at is not None
            else None
        ),
        trashed_by_id=user.id,
    )
    session.add(trashed)
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action=AuditAction.recycle_bin_trash,
        details=f"Moved backup '{backup['volid']}' to the recycle bin",
        commit=False,
    )
    try:
        session.commit()
    except IntegrityError as exc:
        # 另一個請求同時刪了同一份備份：第一個 commit 已把這份移進回收桶，
        # 這份在可見清單裡已不存在，不可讓唯一約束錯誤變成 500
        session.rollback()
        logger.error(
            "Moving backup '%s' of vmid=%s to the recycle bin hit a constraint: %s",
            backup["volid"], vmid, exc,
        )
        raise NotFoundError(t("backup.not_found")) from exc
    logger.info("Backup '%s' moved to recycle bin for vmid=%s", backup["volid"], vmid)
    # trash_id：前端刪除後的提示有「復原」鈕，直接用這個 id 從資源回收桶還原
    return {"message": "備份已移到資源回收桶", "trash_id": str(trashed.id)}


def restore_trashed_backup(session: Session, row: TrashedBackup) -> None:
    """把備份從資源回收桶放回清單（不 commit）。"""
    session.delete(row)


def purge_backup(
    *, session: Session, row: TrashedBackup, actor_id: uuid.UUID | None
) -> None:
    """真正刪除備份檔（回收桶的永久刪除與到期清除）。

    備份／還原進行中時拒絕，避免刪到正在讀的檔案。備份檔已經不在 PVE 上
    （被人直接從儲存空間刪掉）時只收掉回收桶裡的紀錄。
    """
    vmid = row.resource_vmid
    resource = resource_repo.get_resource_with_trashed(session=session, vmid=vmid)
    if resource is None:
        raise NotFoundError(t("backup.resource_not_tracked"))
    node = str(proxmox_service.find_resource(vmid)["node"])
    storage = _require_volid_storage(node, row.volid)
    if _has_active_machine_task(session, vmid):
        raise ConflictError(t("backup.task_running"))
    owned = {
        backup["volid"]
        for backup in _owned_backups(
            node, storage, vmid, _owner_token(resource.created_at)
        )
    }
    volid = row.volid
    if volid in owned:
        with operation_lease_service.lease(
            session,
            vmid,
            "backup_purge",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            operation_lease_service.ensure_current_owner(session, vmid)
            proxmox_service.delete_backup(node, storage, volid)
        audit_service.log_action(
            session=session,
            user_id=actor_id,
            vmid=vmid,
            action="backup_delete",
            details=f"Deleted backup '{volid}'",
            commit=False,
        )
        logger.info("Backup '%s' deleted for vmid=%s", volid, vmid)
    else:
        logger.warning(
            "Backup '%s' of vmid=%s is no longer on PVE; dropping its recycle bin entry",
            volid, vmid,
        )
    session.delete(row)
    session.commit()


# ─── 背景任務本體（worker 端）─────────────────────────────────────────────────


def _audit_task(vmid: int, user_id: uuid.UUID, *, action: str, ok: bool, detail: str) -> None:
    """背景任務內寫 audit（獨立 session；失敗吞掉）。"""
    from app.core.db import engine

    logger.log(
        logging.INFO if ok else logging.WARNING,
        "Backup task audit for vmid=%s action=%s ok=%s: %s",
        vmid, action, ok, detail,
    )
    try:
        with Session(engine) as session:
            audit_service.log_action(
                session=session,
                user_id=user_id,
                vmid=vmid,
                action=action,
                details=detail,
            )
    except Exception:
        logger.warning("Failed to audit backup task for vmid=%s", vmid, exc_info=True)


def _payload_rtype(payload: dict[str, Any]) -> GuestType:
    return "lxc" if payload.get("rtype") == "lxc" else "qemu"


def _open_lease_session() -> Session:
    from app.core.db import engine

    return Session(engine)


def run_backup_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """Run backup creation while holding the per-VM operation lease."""
    vmid = int(payload["vmid"])
    with _open_lease_session() as session:
        with operation_lease_service.lease(
            session,
            vmid,
            "backup",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _run_backup_task_unlocked(task_id, payload, lease_session=session)


def _run_backup_task_unlocked(
    task_id: uuid.UUID, payload: dict[str, Any], *, lease_session: Session
) -> dict[str, Any]:
    """worker 端 handler：對這台機器做一次備份。"""
    vmid = int(payload["vmid"])
    node = str(payload["node"])
    rtype = _payload_rtype(payload)
    storage = str(payload["storage"])
    user_id = uuid.UUID(str(payload["user_id"]))
    operation_lease_service.ensure_current_owner(lease_session, vmid)
    try:
        if _is_in_recycle_bin(lease_session, vmid):
            raise ConflictError(t("backup.resource_in_recycle_bin"))
        mode = _backup_mode(node, vmid, rtype)
        logger.info(
            "Backup task %s started for vmid=%s (storage=%s, mode=%s)",
            task_id, vmid, storage, mode,
        )
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        proxmox_service.create_backup(
            node,
            vmid,
            storage,
            mode=mode,
            notes=str(payload["notes"]),
            wait_timeout_seconds=BACKUP_WAIT_SECONDS,
        )
    except Exception as exc:
        _audit_task(
            vmid, user_id, action="backup_create", ok=False,
            detail=f"Backup failed: {exc}",
        )
        logger.exception("Backup failed for vmid=%s", vmid)
        raise
    _audit_task(
        vmid, user_id, action="backup_create", ok=True,
        detail=f"Backup created on storage '{storage}' (mode={mode})",
    )
    return {"vmid": vmid, "mode": mode}


def _lxc_restore_target(node: str, vmid: int) -> tuple[str | None, bool]:
    """LXC 還原要明確指定的兩件事：rootfs 所在的 storage、是否為非特權容器。

    都取自機器「目前」的設定——還原是把同一台機器的內容換回去，不該順便
    改變它放在哪裡或權限模式。
    """
    config = proxmox_service.get_config(node, vmid, "lxc")
    unprivileged = str(config.get("unprivileged") or "0") in ("1", "True", "true")
    rootfs = config.get("rootfs")
    if not isinstance(rootfs, str) or ":" not in rootfs.split(",")[0]:
        return None, unprivileged
    return rootfs.split(":", 1)[0].strip() or None, unprivileged


_SPEC_CONFIG_KEYS = ("cores", "sockets", "memory", "cpus")


def _config_int_value(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _capture_spec_params(node: str, vmid: int, rtype: GuestType) -> dict[str, int]:
    """還原前記下目前的 CPU／記憶體規格（只取 PVE 設定裡真的有、且是數字的鍵）。

    還原會把整份設定換回備份當時的樣子，cores／memory 也在內：不寫回的話，
    使用者降規格釋出配額後還原舊備份就能把規格拿回來，不經配額檢查與審核。
    """
    config = proxmox_service.get_config(node, vmid, rtype)
    captured: dict[str, int] = {}
    for key in _SPEC_CONFIG_KEYS:
        value = _config_int_value(config.get(key))
        if value is not None:
            captured[key] = value
    return captured


def _restore_spec_params(
    node: str, vmid: int, rtype: GuestType, saved: dict[str, int]
) -> None:
    """還原後、開機前把記下的 CPU／記憶體規格寫回；沒有被換掉就不寫。

    QEMU 的 cores 是每個 socket 的核心數，cores 與 sockets 只要有一個被換掉
    就兩個一起寫回，否則 update_config 會把 sockets 正規化成 1，總 vCPU 數
    會變掉。寫不回去時例外往上拋：機器留在關機、任務失敗，不可開起來。
    """
    if not saved:
        return
    current = proxmox_service.get_config(node, vmid, rtype)
    params: dict[str, Any] = {}
    if any(
        key in saved and _config_int_value(current.get(key)) != saved[key]
        for key in ("cores", "sockets")
    ):
        for key in ("cores", "sockets"):
            if key in saved:
                params[key] = saved[key]
    for key in ("memory", "cpus"):
        if key in saved and _config_int_value(current.get(key)) != saved[key]:
            params[key] = saved[key]
    if params:
        proxmox_service.update_config(node, vmid, rtype, **params)


def run_restore_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """Run restore while holding the per-VM operation lease."""
    vmid = int(payload["vmid"])
    with _open_lease_session() as session:
        with operation_lease_service.lease(
            session,
            vmid,
            "restore",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _run_restore_task_unlocked(task_id, payload, lease_session=session)


def _firewall_rule_key(rule: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """規則的身分：除 PVE 讀取時附上的欄位與值為 None 的欄位以外的全部欄位
    （值統一成字串比對）。IP 來源或目的的規則讀回來會多一個推算的
    ``ipversion``，不可拿它當成規則內容，否則同一條規則會被當成兩條。"""
    return tuple(
        sorted(
            (str(key), str(value).strip())
            for key, value in block_rule_policy.rule_content(rule).items()
        )
    )


def _capture_pre_restore_firewall_rules(
    node: str, vmid: int, rtype: GuestType
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """還原送出之前記下目前的防火牆規則（順序照 PVE 回傳的 pos）。

    還原會把備份當時的規則表整份換回來：之後撤掉的放行會復活、之後新增的
    規則會消失。記不到就回傳警告，呼叫端照舊流程還原（仍會跑封鎖網段、
    主系統 SSH 與已發布服務同步），不可把讀取失敗當成「沒有規則」。
    """
    from app.services.network import firewall_service

    try:
        rules = firewall_service.list_vm_firewall_rules_strict(node, vmid, rtype)
    except Exception as exc:
        logger.error(
            "VM %s: 還原前讀取目前的防火牆規則失敗: %s", vmid, exc, exc_info=True
        )
        return None, t("firewall.restoredRulesSnapshotUnreadable", error=exc)

    def _sort_key(rule: dict[str, Any]) -> int:
        try:
            return int(rule.get("pos") or 0)
        except (TypeError, ValueError):
            return 0

    captured: list[dict[str, Any]] = []
    for rule in sorted(rules, key=_sort_key):
        # 去掉 PVE 讀取時附上的欄位（pos、digest、ipversion、errors）與
        # 值為 None 的欄位：這些欄位送不回新增規則的 API，記下來也補不回。
        captured.append(block_rule_policy.rule_content(rule))
    return captured, None


def _restore_firewall_snapshot(
    node: str, vmid: int, rtype: GuestType, desired: list[dict[str, Any]]
) -> str | None:
    """把還原後的規則表換回還原前記下的那一份：刪掉多出來的、補回缺少的、保持順序。

    刪除由後往前、每刪一條就重讀並帶 digest（刪一條後整份規則的 digest 就
    作廢，沿用舊 pos 會刪到遞補上來的別條）。補回的規則一律插在最上面，
    之後逐條用 moveto 搬回還原前的順序。失敗只記 ERROR 並回傳警告，
    還原照樣算成功（呼叫端接著跑封鎖網段、主系統 SSH 與已發布服務同步）。
    """
    from app.services.network import firewall_service

    api = firewall_service._firewall_api(node, vmid, rtype)
    errors: list[str] = []
    try:
        current = firewall_service.list_vm_firewall_rules_strict(node, vmid, rtype)
    except Exception as exc:
        logger.error(
            "VM %s: 還原後讀取防火牆規則以換回還原前快照失敗: %s",
            vmid, exc, exc_info=True,
        )
        return t("firewall.restoredRulesSnapshotNotRestored", error=exc)
    # 刪掉還原後多出來的規則：挑 pos 最大的超量規則刪，再重讀。
    attempted: set[tuple[int, tuple[tuple[str, str], ...]]] = set()
    while True:
        desired_counts: dict[tuple[tuple[str, str], ...], int] = {}
        for rule in desired:
            key = _firewall_rule_key(rule)
            desired_counts[key] = desired_counts.get(key, 0) + 1
        seen: dict[tuple[tuple[str, str], ...], int] = {}
        excess: list[dict[str, Any]] = []
        for rule in current:
            key = _firewall_rule_key(rule)
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > desired_counts.get(key, 0):
                excess.append(rule)
        excess = [
            rule
            for rule in excess
            if (int(rule.get("pos") or 0), _firewall_rule_key(rule)) not in attempted
        ]
        if not excess:
            break
        rule = max(excess, key=lambda r: int(r.get("pos") or 0))
        pos = int(rule.get("pos") or 0)
        attempted.add((pos, _firewall_rule_key(rule)))
        try:
            api.rules(pos).delete(**firewall_service._digest_field(rule))
        except Exception as exc:
            logger.error(
                "VM %s: 刪除還原後多出的防火牆規則 pos=%s 失敗: %s",
                vmid, pos, exc, exc_info=True,
            )
            errors.append(f"delete pos={pos}: {exc}")
            continue
        try:
            current = firewall_service.list_vm_firewall_rules_strict(
                node, vmid, rtype
            )
        except Exception as exc:
            logger.error(
                "VM %s: 刪除防火牆規則後重讀規則表失敗: %s", vmid, exc, exc_info=True
            )
            errors.append(f"list after delete: {exc}")
            break
    # 補回缺少的規則：PVE 新增一律插在最上面，補完再依還原前順序逐條搬。
    present_counts: dict[tuple[tuple[str, str], ...], int] = {}
    for rule in current:
        key = _firewall_rule_key(rule)
        present_counts[key] = present_counts.get(key, 0) + 1
    for rule in desired:
        key = _firewall_rule_key(rule)
        if present_counts.get(key, 0) > 0:
            present_counts[key] -= 1
            continue
        try:
            # 送出前再過濾一次：逾時收尾用的規則可能來自升版前寫進圍欄的
            # JSON，仍帶 ipversion 等讀取時附上的欄位；值為 None 的也不要送。
            api.rules.post(**block_rule_policy.rule_content(rule))
        except Exception as exc:
            logger.error(
                "VM %s: 補回還原前防火牆規則失敗: %s", vmid, exc, exc_info=True
            )
            errors.append(f"create {rule.get('comment') or key}: {exc}")
            continue
        present_counts[key] = present_counts.get(key, 0) + 1
        try:
            current = firewall_service.list_vm_firewall_rules_strict(
                node, vmid, rtype
            )
        except Exception as exc:
            logger.error(
                "VM %s: 補回防火牆規則後重讀規則表失敗: %s", vmid, exc, exc_info=True
            )
            errors.append(f"list after create: {exc}")
            break
    # 依還原前順序逐條搬：找到目標規則的目前 pos，不對就 moveto。
    used: set[int] = set()
    for target_index, rule in enumerate(desired):
        key = _firewall_rule_key(rule)
        match: dict[str, Any] | None = None
        for candidate in current:
            if id(candidate) in used:
                continue
            try:
                if int(candidate.get("pos") or 0) < target_index:
                    # 前面幾條已搬到目標位置，不可再拿來配這一條
                    continue
            except (TypeError, ValueError):
                pass
            if _firewall_rule_key(candidate) == key:
                match = candidate
                break
        if match is None:
            continue
        used.add(id(match))
        try:
            cur_pos = int(match.get("pos") or 0)
        except (TypeError, ValueError):
            continue
        if cur_pos == target_index:
            continue
        moveto = target_index + 1 if cur_pos < target_index else target_index
        try:
            api.rules(cur_pos).put(moveto=moveto, **firewall_service._digest_field(match))
        except Exception as exc:
            logger.error(
                "VM %s: 還原前防火牆規則搬到 pos=%s 失敗: %s",
                vmid, target_index, exc, exc_info=True,
            )
            errors.append(f"moveto {target_index}: {exc}")
            continue
        try:
            current = firewall_service.list_vm_firewall_rules_strict(
                node, vmid, rtype
            )
        except Exception as exc:
            logger.error(
                "VM %s: 搬移防火牆規則後重讀規則表失敗: %s", vmid, exc, exc_info=True
            )
            errors.append(f"list after moveto: {exc}")
            break
    if errors:
        return t(
            "firewall.restoredRulesSnapshotNotRestored", error="; ".join(errors)
        )
    return None


def _refresh_restored_firewall(
    node: str,
    vmid: int,
    rtype: GuestType,
    pre_restore_rules: list[dict[str, Any]] | None = None,
    pre_restore_warning: str | None = None,
) -> str | None:
    """還原連防火牆設定也整份換回舊的（vzdump 會備份 .fw）：開機之前把它更新成現況。

    先把規則表換回還原前記下的那一份（還原前讀不到時帶警告、跳過這步），
    再清掉指向已刪除機器的連線規則（那些 IP 可能已經配給別人），確認防火牆
    開著、來源 IP 的限制跟著現在配發的 IP；接著把現行的封鎖網段、主系統 SSH
    與 Gateway 全埠規則套回來（還原會把之後新增的封鎖、之後撤掉的放行一起
    帶回備份當時的樣子），最後為仍有
    NAT／反向代理紀錄的已發布服務補回入站規則。不拋例外，沒做到的回傳警告
    （沒有是 None），還原照樣算成功。
    """
    # peer_rule_cleanup 會匯入本模組，只能在這裡延後匯入
    from app.services.network import (
        firewall_service,
        peer_rule_cleanup,
        removed_uplink,
    )

    warnings: list[str | None] = []
    if pre_restore_warning:
        warnings.append(pre_restore_warning)
    elif pre_restore_rules is not None:
        warnings.append(
            _restore_firewall_snapshot(node, vmid, rtype, pre_restore_rules)
        )
    warnings.append(peer_rule_cleanup.clean_restored_machine(node, vmid, rtype))
    protected = firewall_service.ensure_firewall_enabled(node, vmid, rtype)
    # 出站預設也換回備份當時的值了：之後才刪掉上網線的機器要重新擋下
    if not removed_uplink.ensure_restored_machine(node, vmid, rtype) or not protected:
        warnings.append(t("firewall.restoredProtectionNotConfirmed"))
    warnings.append(_sync_restored_subnet_rules(node, vmid, rtype))
    warnings.append(_restore_published_service_rules(node, vmid, rtype))
    return _join_warnings(*warnings)


def _sync_restored_subnet_rules(
    node: str, vmid: int, rtype: GuestType
) -> str | None:
    """把現行的額外封鎖網段、主系統 SSH 與 Gateway 全埠規則套回剛還原的這台。

    還原會把備份當時的規則表整份換回來：之後新增的封鎖網段 DROP 會不見，
    之後撤掉或改過的主系統 SSH 規則也會復活成舊樣子，Gateway 換過 IP 後
    舊的 Gateway 全埠放行也會復活。都用現行設定重新同步（和全機同步
    ``sync_extra_block_rules`` 用的同一支單機函式），失敗只記 ERROR
    並回傳警告，還原照樣算成功。三步各自獨立：一件失敗不擋住後面的，
    全部的警告一起回傳。
    """
    # peer_rule_cleanup 會匯入本模組，firewall_service 也只能在這裡延後匯入
    from app.services.network import firewall_service

    try:
        extra_blocks, gateway_ip, platform_ip = (
            firewall_service._load_subnet_settings()
        )
    except Exception as exc:
        logger.error(
            "VM %s: 讀取現行子網設定以套回還原後的防火牆失敗: %s",
            vmid, exc, exc_info=True,
        )
        return t("firewall.restoredSubnetSettingsUnreadable", error=exc)
    warnings: list[str | None] = []
    try:
        stats = firewall_service._apply_extra_block_rules(
            node, vmid, rtype, extra_blocks
        )
        if stats.get("errors"):
            logger.error(
                "VM %s: 套回還原後的額外封鎖網段規則失敗: %s",
                vmid, stats["errors"],
            )
            warnings.append(
                t(
                    "firewall.restoredBlockRulesNotSynced",
                    error="; ".join(str(e) for e in stats["errors"]),
                )
            )
    except Exception as exc:
        logger.error(
            "VM %s: 套回還原後的額外封鎖網段規則失敗: %s",
            vmid, exc, exc_info=True,
        )
        warnings.append(t("firewall.restoredBlockRulesNotSynced", error=exc))
    try:
        firewall_service._apply_platform_ssh_rule(
            node, vmid, rtype, platform_ip
        )
    except Exception as exc:
        logger.error(
            "VM %s: 套回還原後的主系統 SSH 規則失敗: %s",
            vmid, exc, exc_info=True,
        )
        warnings.append(t("firewall.restoredPlatformSshNotSynced", error=exc))
    try:
        firewall_service._apply_gateway_full_access_rule(
            node, vmid, rtype, gateway_ip
        )
    except Exception as exc:
        logger.error(
            "VM %s: 套回還原後的 Gateway 全埠規則失敗: %s",
            vmid, exc, exc_info=True,
        )
        warnings.append(t("firewall.restoredGatewayNotSynced", error=exc))
    return _join_warnings(*warnings)


def _restore_published_service_rules(
    node: str, vmid: int, rtype: GuestType
) -> str | None:
    """為仍有 NAT／反向代理 DB 紀錄的已發布服務補回 PVE 入站規則。

    還原會把備份當時的規則表整份換回來，之後發布的服務在 DB 裡還登記著、
    但機器上的放行規則不見了。只補 PVE 防火牆規則，不重建 NAT／反向代理
    紀錄（它們還在，Gateway 轉發照舊）；規則已經在就不重複建立。
    """
    from app.core.db import engine
    from app.repositories import nat_rule as nat_repo
    from app.repositories import reverse_proxy as rp_repo
    from app.services.network import firewall_service

    try:
        with Session(engine) as session:
            specs: list[tuple[int, str]] = [
                (rule.internal_port, "tcp")
                for rule in rp_repo.list_rules_by_vmid(session, vmid)
            ]
            specs.extend(
                (rule.internal_port, rule.protocol)
                for rule in nat_repo.list_rules_by_vmid(session, vmid)
            )
    except Exception as exc:
        logger.error(
            "VM %s: 讀取已發布服務紀錄以補回還原後的入站規則失敗: %s",
            vmid, exc, exc_info=True,
        )
        return t("firewall.restoredPublishedRulesNotRestored", error=exc)
    if not specs:
        return None
    try:
        current = firewall_service.list_vm_firewall_rules_strict(
            node, vmid, rtype
        )
    except Exception as exc:
        logger.error(
            "VM %s: 讀取還原後的防火牆規則以補回已發布服務失敗: %s",
            vmid, exc, exc_info=True,
        )
        return t("firewall.restoredPublishedRulesNotRestored", error=exc)
    existing_comments = {
        (rule.get("comment") or "").strip() for rule in current
    }
    failed: list[str] = []
    for port, protocol in dict.fromkeys(specs):
        comment = firewall_service._make_connection_comment(
            "gateway", vmid, port, protocol
        )
        if comment in existing_comments:
            continue
        try:
            firewall_service.create_rule(
                node,
                vmid,
                rtype,
                {
                    "type": "in",
                    "action": "ACCEPT",
                    **firewall_service._make_rule_fields(port, protocol),
                    "enable": 1,
                    "comment": comment,
                },
            )
        except Exception as exc:
            logger.error(
                "VM %s: 補回已發布服務 %s/%s 的入站規則失敗: %s",
                vmid, port, protocol, exc, exc_info=True,
            )
            failed.append(f"{port}/{protocol}: {exc}")
    if failed:
        return t(
            "firewall.restoredPublishedRulesNotRestored",
            error="; ".join(failed),
        )
    return None


def _join_warnings(*warnings: str | None) -> str | None:
    return "\n".join(warning for warning in warnings if warning) or None


def _restore_recorded_credentials(
    node: str,
    vmid: int,
    rtype: GuestType,
    *,
    was_running: bool,
    session: Session | None = None,
) -> str | None:
    """還原把整份設定換回備份當時的樣子之後，把資料庫記錄的憑證寫回來。

    QEMU 的 ``cipassword``／``sshkeys`` 都在設定裡：備份之後重設過密碼或
    重新產生過平台金鑰，總覽頁顯示的憑證和開機後 cloud-init 用的會不一樣。
    還原後、開機前把已記錄的密碼（明文或 SHA-512 crypt 雜湊）與平台公鑰
    寫回去；沒有已記錄的密碼（沿用範本內建憑證）就只補平台公鑰。Windows
    只收明文密碼，雜湊寫不進去時跳過密碼並回傳警告。

    LXC 執行中還原時由 ``_sync_lxc_platform_key_after_start`` 在開機後補
    金鑰與密碼；關機中還原時把已記錄的密碼複製到待套用欄位，讓下一次受管
    開機補寫（和快照回滾的處理相同）。

    不拋例外：讀不到資料庫記錄或解密失敗時記 ERROR 並回傳警告（還原照樣算
    成功）；記錄存在但寫不回去時也回傳警告。沒有已記錄的憑證時回傳 None。
    """
    if rtype == "lxc" and was_running:
        return None

    def _load(session: Session) -> str | None:
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        if resource is None:
            return None
        if rtype == "lxc":
            return _queue_lxc_recorded_login(session, resource, vmid)
        return _restore_qemu_recorded_credentials(node, vmid, resource)

    try:
        if session is not None:
            return _load(session)
        with _open_lease_session() as opened:
            return _load(opened)
    except Exception:
        logger.error(
            "Failed to read recorded credentials for vmid=%s after restore", vmid,
            exc_info=True,
        )
        if rtype == "lxc":
            return t("backup.lxc_password_not_queued")
        return t("backup.credentials_not_restored")


def _queue_lxc_recorded_login(session: Session, resource: Any, vmid: int) -> str | None:
    """關機中的 LXC 還原後：把已記錄的密碼複製到待套用欄位，下次開機補寫。"""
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
            "Failed to queue recorded login password for LXC %s after restore",
            vmid,
            exc_info=True,
        )
        return t("backup.lxc_password_not_queued")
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
        return t("backup.credentials_not_restored")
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
            "hash; leaving the restored cipassword unchanged",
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
    return t("backup.credentials_not_restored") if failed else None


def _run_restore_task_unlocked(
    task_id: uuid.UUID, payload: dict[str, Any], *, lease_session: Session
) -> dict[str, Any]:
    """worker 端 handler：記電源狀態 → 停機 → 以備份覆蓋還原 → 恢復規格、顯卡、更新
    防火牆、補回已記錄的登入憑證、清除釘選的 host key → 原狀態恢復。

    還原把設定換回備份時的樣子（``hostpci``、防火牆規則、CPU／記憶體規格與
    登入憑證也是），所以不論電源狀態都把 CPU／記憶體規格寫回還原前的樣子、
    把顯卡恢復成最近一次已套用的顯卡調整、把防火牆更新成現況、把資料庫記錄
    的密碼與平台金鑰寫回機器；原本關機的機器還要把 ``onboot`` 對齊成 0。
    顯卡、防火牆或憑證沒做到時結果帶 ``warning``（背景任務頁顯示），沒有警告
    就不帶這個鍵。還原失敗時這些都不做；規格寫不回去時機器留在關機、任務失敗。

    還原等待逾時和還原失敗分開處理：逾時時 PVE 的還原任務照跑，不可開機、
    不可把機器當成還原完成。任務標成失敗、機器留在關機；待收尾的對帳要
    等 PVE 任務結束後再補規格／顯卡／防火牆／憑證與電源狀態。
    """
    vmid = int(payload["vmid"])
    node = str(payload["node"])
    rtype = _payload_rtype(payload)
    volid = str(payload["volid"])
    user_id = uuid.UUID(str(payload["user_id"]))
    logger.info("Restore task %s started for vmid=%s from %s", task_id, vmid, volid)

    was_running = False
    saved_specs: dict[str, int] = {}
    pre_restore_rules: list[dict[str, Any]] | None = None
    pre_restore_warning: str | None = None
    restore_submitted = False
    try:
        if _is_in_recycle_bin(lease_session, vmid):
            raise ConflictError(t("backup.resource_in_recycle_bin"))
        # 排隊期間機器可能因疑似挖礦被暫停。暫停中的 VM 在 PVE 上仍是 running，
        # 不擋的話下面會把它當成原本在跑、還原後開回來
        mining_guard.ensure_start_allowed(lease_session, vmid, actor_id=user_id)
        _ensure_restore_allowed_with_open_incident(
            lease_session, vmid, actor_id=user_id
        )
        # 還原可以跑將近一小時：查完就放掉讀取交易，不佔住資料庫連線
        end_read_transaction(lease_session)
        saved_specs = _capture_spec_params(node, vmid, rtype)
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        status = proxmox_service.get_status(node, vmid, rtype)
        was_running = str(status.get("status") or "").lower() == "running"
        restore_storage: str | None = None
        unprivileged: bool | None = None
        if rtype == "lxc":
            restore_storage, unprivileged = _lxc_restore_target(node, vmid)
        # 還原會把備份當時的防火牆規則表換回來：送出之前先記下目前的規則，
        # 還原後、開機前換回這份（讀不到就帶警告照舊流程還原）。
        pre_restore_rules, pre_restore_warning = _capture_pre_restore_firewall_rules(
            node, vmid, rtype
        )
        if was_running:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.control(
                node, vmid, rtype, "stop", wait_timeout_seconds=STOP_WAIT_SECONDS
            )
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        restore_submitted = True
        proxmox_service.restore_backup(
            node,
            vmid,
            rtype,
            volid,
            storage=restore_storage,
            unprivileged=unprivileged,
            wait_timeout_seconds=RESTORE_WAIT_SECONDS,
        )
    except Exception as exc:
        if restore_submitted and isinstance(exc, TimeoutError):
            # 等待逾時不代表還原失敗：PVE 的還原任務照跑，機器還在關機、
            # 設定可能正被換掉。此時不可開機（租約圍欄也還未結），更不可把
            # 後面的規格／顯卡／防火牆／憑證收尾當成還原完成。任務標成失敗、
            # 機器留在關機，待 PVE 任務結束後由對帳接手收尾。收尾需要的
            # 還原前規格與電源狀態要先寫進圍欄——worker 結束後只剩圍欄。
            try:
                operation_lease_service.record_restore_followup(
                    session=lease_session,
                    vmid=vmid,
                    followup={
                        "node": node,
                        "rtype": rtype,
                        "volid": volid,
                        "was_running": was_running,
                        "saved_specs": saved_specs,
                        "pre_restore_rules": pre_restore_rules,
                        "pre_restore_warning": pre_restore_warning,
                        "user_id": str(user_id),
                    },
                )
            except Exception:
                logger.error(
                    "Failed to record restore follow-up for vmid=%s; the "
                    "machine will stay stopped until an operator restores it",
                    vmid,
                    exc_info=True,
                )
            _audit_task(
                vmid, user_id, action="backup_restore", ok=False,
                detail=(
                    f"Restore timed out after {RESTORE_WAIT_SECONDS}s and may "
                    f"still be running on PVE for vmid={vmid} from '{volid}'; "
                    "machine left stopped, follow-up required"
                ),
            )
            logger.error(
                "Restore wait timed out for vmid=%s from '%s'; PVE restore may "
                "still be running, machine left stopped",
                vmid, volid, exc_info=True,
            )
            raise TimeoutError(
                t(
                    "backup.restore_timeout_still_running",
                    volid=volid,
                    seconds=int(RESTORE_WAIT_SECONDS),
                )
            ) from exc
        _audit_task(
            vmid, user_id, action="backup_restore", ok=False,
            detail=f"Restore failed: {exc}",
        )
        logger.exception("Restore failed for vmid=%s", vmid)
        if was_running:
            # 還原沒做成：盡量把機器開回原本的狀態（已被還原弄壞的話這步也會失敗）
            try:
                operation_lease_service.ensure_current_owner(lease_session, vmid)
                proxmox_service.control(node, vmid, rtype, "start")
            except Exception:
                logger.warning(
                    "Could not restart vmid=%s after failed restore", vmid,
                    exc_info=True,
                )
        raise

    if not was_running:
        # 還原會把 onboot 換回備份當時的樣子：原本關機的機器若備份時是開著的，
        # onboot 會變回 1，節點重開時自動開機。原本在跑的機器下面走 control
        # 開機時會自己對齊，這裡只處理原本關機的。
        proxmox_service.sync_onboot(node, vmid, rtype, "stop")
    try:
        _restore_spec_params(node, vmid, rtype, saved_specs)
    except Exception as exc:
        # 還原已經做了，但規格沒寫回就開機等於放行繞過配額的還原：留在關機、
        # 任務失敗，由使用者重試或管理員處理，不把機器開起來
        _audit_task(
            vmid, user_id, action="backup_restore", ok=False,
            detail=(
                f"Restored from backup '{volid}', but restoring the previous "
                f"CPU/memory specs failed: {exc}"
            ),
        )
        logger.exception(
            "Failed to restore previous specs after backup restore for vmid=%s", vmid
        )
        raise
    operation_lease_service.ensure_current_owner(lease_session, vmid)
    credential_warning = _restore_recorded_credentials(
        node, vmid, rtype, was_running=was_running
    )
    operation_lease_service.ensure_current_owner(lease_session, vmid)
    gpu_warning = reset_service.restore_gpus_after_rollback(node, vmid, rtype)
    operation_lease_service.ensure_current_owner(lease_session, vmid)
    firewall_warning = _refresh_restored_firewall(
        node, vmid, rtype, pre_restore_rules, pre_restore_warning
    )
    # 還原把磁碟換回備份當時的樣子：下次開機可能產生新的 host key，
    # 開機前清掉釘選的舊 key（清除失敗只記 ERROR，不讓還原失敗）
    reset_service.forget_ssh_host_key_after_rollback(vmid)
    if was_running:
        try:
            operation_lease_service.ensure_current_owner(lease_session, vmid)
            proxmox_service.control(node, vmid, rtype, "start")
        except Exception as exc:
            # 沒有顯卡警告時照舊：例外原樣往上、不寫稽核。有的話設定可能還指向
            # 舊卡（最可能開不了機的原因），接進稽核與背景任務頁的錯誤訊息
            note = reset_service.gpu_warning_note(gpu_warning)
            if not note:
                raise
            _audit_task(
                vmid, user_id, action="backup_restore", ok=False,
                detail=(
                    f"Restored from backup '{volid}', but starting the machine "
                    f"failed: {exc}{note}"
                ),
            )
            raise reset_service.StartAfterRollbackError(
                f"{str(exc) or type(exc).__name__}{note}"
            ) from exc
        operation_lease_service.ensure_current_owner(lease_session, vmid)
        reset_service._sync_lxc_platform_key_after_start(node, vmid, rtype)
    _audit_task(
        vmid, user_id, action="backup_restore", ok=True,
        detail=(
            f"Restored from backup '{volid}' (was_running={was_running})"
            + reset_service.gpu_warning_note(gpu_warning)
            + (
                f"; firewall not fully updated: {firewall_warning}"
                if firewall_warning
                else ""
            )
            + (
                f"; login credentials not restored: {credential_warning}"
                if credential_warning
                else ""
            )
        ),
    )
    result: dict[str, Any] = {"vmid": vmid}
    warning = _join_warnings(gpu_warning, firewall_warning, credential_warning)
    if warning:
        result["warning"] = warning
    return result


def _restore_task_outcome(node: str, vmid: int, task_id: str) -> str:
    """還原任務在 PVE 上的結論：``"ok"``（OK 或 WARNINGS…）、``"failed"`` 或 ``"unknown"``。

    ``"unknown"`` 只代表任務紀錄已被 PVE 清掉（查不到 UPID），呼叫端要先
    確認機器設定存在且沒有 ``lock`` 才繼續。任務還在跑或查詢失敗時拋例外，
    圍欄留著由下一輪對帳再試。
    """
    from proxmoxer.core import ResourceException

    try:
        status = operation_lease_service._task_status(node, task_id)
    except ResourceException as exc:
        if exc.status_code == 400 and "no such task" in str(exc):
            return "unknown"
        raise
    if not isinstance(status, dict) or status.get("status") != "stopped":
        raise RuntimeError(f"Restore task {task_id} has not finished yet")
    exitstatus = status.get("exitstatus")
    if exitstatus == "OK" or (
        isinstance(exitstatus, str) and exitstatus.startswith("WARNINGS")
    ):
        return "ok"
    logger.error(
        "Restore task %s for vmid=%s ended with exitstatus=%s", task_id, vmid, exitstatus
    )
    return "failed"


def _start_blocked_for_followup(
    vmid: int, lease_session: Session | None = None
) -> bool:
    """收尾開機前重新檢查：挖礦扣留或在資源回收桶裡的機器不可開機。"""
    if lease_session is not None:
        return mining_guard.is_held(lease_session, vmid) or (
            resource_repo.is_resource_trashed(session=lease_session, vmid=vmid)
        )
    with _open_lease_session() as session:
        return mining_guard.is_held(session, vmid) or (
            resource_repo.is_resource_trashed(session=session, vmid=vmid)
        )


def complete_timed_out_restore(
    *,
    node: str,
    vmid: int,
    rtype: str,
    followup: dict[str, Any],
    task_id: str | None = None,
    lease_session: Session | None = None,
) -> str | None:
    """還原等待逾時後、PVE 任務結束時的收尾（由租約對帳在排程中呼叫）。

    和正常還原的後半段做同一件事：原本關機的機器把 ``onboot`` 對齊成 0、
    還原前的 CPU／記憶體規格寫回、把已記錄的憑證與平台金鑰補回、顯卡恢復
    成最近一次已套用的調整、防火牆更新成現況、清除釘選的 host key、
    原本在跑的機器開回來。圍欄
    在這段期間還留在租約列上，其他操作進不來；失敗時例外往上拋，圍欄留著
    由下一輪對帳再試。回傳警告（沒有是 None）。
    """
    guest_type: GuestType = "lxc" if rtype == "lxc" else "qemu"
    was_running = bool(followup.get("was_running"))
    saved_specs = followup.get("saved_specs") or {}
    volid = str(followup.get("volid") or "")
    user_id: uuid.UUID | None = None
    raw_user_id = followup.get("user_id")
    if raw_user_id:
        try:
            user_id = uuid.UUID(str(raw_user_id))
        except (TypeError, ValueError):
            user_id = None
    try:
        if task_id:
            outcome = _restore_task_outcome(node, vmid, task_id)
            if outcome == "failed":
                # 還原任務以失敗結束：不可當成還原完成去寫 ok 稽核或開機。
                # 圍欄由對帳結清（這裡正常回傳），機器留在關機等使用者處理。
                if user_id is not None:
                    _audit_task(
                        vmid,
                        user_id,
                        action="backup_restore",
                        ok=False,
                        detail=(
                            f"Restore follow-up after the wait timed out: "
                            f"PVE restore task {task_id} for backup '{volid}' "
                            f"failed; machine left stopped"
                        ),
                    )
                return None
            if outcome == "unknown":
                # 任務紀錄已被 PVE 清掉：先確認機器設定存在且沒有 lock
                # 才繼續，設定讀不到或還鎖著就拋例外留著圍欄重試。
                config = proxmox_service.get_config(node, vmid, guest_type)
                if config.get("lock"):
                    raise RuntimeError(
                        f"Machine {vmid} still locked after timed-out restore"
                    )
        if not was_running:
            proxmox_service.sync_onboot(node, vmid, guest_type, "stop")
        _restore_spec_params(node, vmid, guest_type, saved_specs)
        credential_warning = _restore_recorded_credentials(
            node,
            vmid,
            guest_type,
            was_running=was_running,
            session=lease_session,
        )
        gpu_warning = reset_service.restore_gpus_after_rollback(
            node, vmid, guest_type
        )
        firewall_warning = _refresh_restored_firewall(
            node,
            vmid,
            guest_type,
            followup.get("pre_restore_rules"),
            followup.get("pre_restore_warning"),
        )
        # 還原把磁碟換回備份當時的樣子：下次開機可能產生新的 host key，
        # 開機前清掉釘選的舊 key（清除失敗只記 ERROR，不讓收尾失敗）
        reset_service.forget_ssh_host_key_after_rollback(vmid)
        if was_running:
            if _start_blocked_for_followup(vmid, lease_session):
                logger.error(
                    "Timed-out restore follow-up for vmid=%s: machine is held "
                    "or in the recycle bin, leaving it stopped",
                    vmid,
                )
                if user_id is not None:
                    _audit_task(
                        vmid,
                        user_id,
                        action="backup_restore",
                        ok=False,
                        detail=(
                            f"Restore follow-up after the wait timed out "
                            f"(from backup '{volid}'): machine held or in the "
                            f"recycle bin, left stopped"
                        ),
                    )
                return _join_warnings(
                    gpu_warning,
                    firewall_warning,
                    credential_warning,
                    t("backup.restore_followup_not_started"),
                )
            status = proxmox_service.get_status(node, vmid, guest_type)
            if str(status.get("status") or "").lower() != "running":
                proxmox_service.control(node, vmid, guest_type, "start")
            reset_service._sync_lxc_platform_key_after_start(
                node, vmid, guest_type
            )
        if user_id is not None:
            _audit_task(
                vmid,
                user_id,
                action="backup_restore",
                ok=True,
                detail=(
                    f"Restore follow-up completed after the wait timed out "
                    f"(from backup '{volid}', was_running={was_running})"
                    + reset_service.gpu_warning_note(gpu_warning)
                    + (
                        f"; firewall not fully updated: {firewall_warning}"
                        if firewall_warning
                        else ""
                    )
                    + (
                        f"; login credentials not restored: {credential_warning}"
                        if credential_warning
                        else ""
                    )
                ),
            )
        logger.info(
            "Timed-out restore follow-up completed for vmid=%s from '%s'",
            vmid,
            volid,
        )
        return _join_warnings(gpu_warning, firewall_warning, credential_warning)
    except Exception as exc:
        if user_id is not None:
            _audit_task(
                vmid,
                user_id,
                action="backup_restore",
                ok=False,
                detail=(
                    f"Restore follow-up after the wait timed out failed for "
                    f"backup '{volid}': {exc}"
                ),
            )
        raise


# ─── 機器刪除時的清理 ─────────────────────────────────────────────────────────


def _trashed_backup_storages(vmid: int, session: Session | None) -> set[str]:
    """回收桶裡這台機器的備份出現過的 storage（volid 前段）。

    管理員換過備份 storage 後，舊 storage 上的檔案不會跟著搬；只看目前的
    設定會漏掉這些檔案。查不到（沒有 session 可用、資料庫連不上）時回空
    集，只清目前設定的 storage，不可讓清理整段失敗。
    """
    try:
        if session is not None:
            # 包在 savepoint 裡：查詢出錯時只回滾這一步，呼叫端同一個
            # session 的後續查詢與 commit 仍可用（PostgreSQL 上交易被
            # 錯誤中止後，沒有 savepoint 就整段收尾都會失敗）
            with session.begin_nested():
                rows = session.exec(
                    select(TrashedBackup.volid).where(
                        TrashedBackup.resource_vmid == vmid
                    )
                ).all()
        else:
            from app.core.db import engine

            with Session(engine) as own_session:
                rows = own_session.exec(
                    select(TrashedBackup.volid).where(
                        TrashedBackup.resource_vmid == vmid
                    )
                ).all()
    except Exception:
        logger.warning(
            "Could not read trashed backup storages for removed vmid=%s", vmid,
            exc_info=True,
        )
        return set()
    return {
        storage
        for volid in rows
        if isinstance(volid, str) and (storage := _storage_from_volid(volid))
    }


TASK_PURGE_BACKUPS_RETRY = "resource.purge_backups_retry"

# 待重試的備份清理：排程每輪只補清一次，兩次嘗試之間至少隔這麼久，
# 儲存空間還在線下的時候不要每分鐘都去打 PVE。
_PENDING_PURGE_RETRY_SECONDS = 300.0
# 嘗試這麼多次還清不掉就收成 failed，留給管理員手動處理，不要無限重試。
_PENDING_PURGE_MAX_ATTEMPTS = 100


def purge_backups_for_removed_machine_report(
    *,
    node: str,
    vmid: int,
    session: Session | None = None,
    owner_token: int | None = None,
    storages: list[str] | None = None,
    target_volids: set[str] | None = None,
    target_storages: set[str] | None = None,
) -> tuple[int, list[dict[str, str]]]:
    """機器已從 PVE 刪除後，清掉它留下的 SkyLab 備份；best-effort，絕不拋出。

    PVE 刪機器（含 purge）不會刪備份檔，而 VMID 會被重用。第一次清理時機器
    還沒被配給新機器，把該 VMID 底下所有帶 SkyLab 標記的備份都刪掉（任何一份
    都不再有主人）；沒標記的是機構自己的備份，不碰。回傳（刪掉的份數、還沒
    清掉的失敗清單）；失敗清單每筆帶 storage，逐份刪除失敗時再帶 volid。

    清目前連線設定的備份 storage，也清回收桶裡出現過的舊 storage；某個
    storage 列不出清單或某份刪不掉時記 ERROR、繼續清其他的（不擋刪除，
    但管理員在 log 看得到還沒清掉的備份），失敗清單要由呼叫端留下待重試
    的紀錄，否則備份檔會留在儲存空間上、介面也看不到。讀不到連線設定時
    失敗清單帶 ``recheck: current`` 標記（storage 仍是空字串），重試時
    重新讀設定才知道要清哪個 storage。

    待重試時（``storages``／``target_volids``／``target_storages`` 有傳）只
    清失敗清單記下的範圍：記有 volid 的只刪那一份，記只有 storage 的以
    ``owner_token`` 過濾。VMID 可能在重試期間已被新機器沿用，照第一次清
    理的範圍重查會刪掉新機器的備份。``owner_token`` 拿不到時，storage 失敗
    的那個 storage 一份都不刪並維持失敗，等管理員手動處理。
    """
    scan_storages: list[str] = []
    unreadable_failures: list[dict[str, str]] = []
    if storages is not None:
        for storage in storages:
            if isinstance(storage, str) and storage and storage not in scan_storages:
                scan_storages.append(storage)
    else:
        try:
            current = _backup_storage(node)
        except Exception:
            # 讀不到連線設定不可當成「沒有備份 storage」：沒有失敗紀錄的話
            # 呼叫端會以為清乾淨了。記 ERROR 並算成失敗，留給待重試紀錄。
            # 這一刻還不知道是哪個 storage，所以 storage 留空字串、帶
            # recheck 標記：重試時重新讀連線設定，而不是拿空字串當成
            # 「沒有可清的範圍」永遠排隊。
            logger.error(
                "Could not read backup storage setting for removed vmid=%s node=%s",
                vmid, node, exc_info=True,
            )
            unreadable_failures.append({"storage": "", "recheck": "current"})
            current = None
        if current:
            scan_storages.append(current)
        for storage in sorted(_trashed_backup_storages(vmid, session)):
            if storage not in scan_storages:
                scan_storages.append(storage)
    if not scan_storages:
        return 0, unreadable_failures

    targeted = target_volids is not None or target_storages is not None
    removed = 0
    failures: list[dict[str, str]] = []
    for storage in scan_storages:
        try:
            items = proxmox_service.list_backups(node, storage, vmid)
        except Exception:
            # 刪不掉的備份檔會一直留在儲存空間上、介面也看不到：記 ERROR
            # 讓管理員看得到，不要只當成一般警告
            logger.error(
                "Could not list backups to purge for removed vmid=%s storage=%s",
                vmid, storage, exc_info=True,
            )
            failures.append({"storage": storage})
            continue
        for item in items:
            volid = item.get("volid")
            parsed = parse_notes(item.get("notes"))
            if parsed is None or not isinstance(volid, str):
                continue
            if targeted:
                # 標記時間小於等於被刪機器的才刪：連更早、同 VMID 前任機器的
                # 殘留一起清，但絕不可刪比它新的（VMID 已被新機器沿用）。
                if volid not in (target_volids or set()) and not (
                    storage in (target_storages or set())
                    and owner_token is not None
                    and parsed[0] <= owner_token
                ):
                    continue
            try:
                proxmox_service.delete_backup(node, storage, volid)
                removed += 1
            except Exception:
                logger.error(
                    "Failed to purge backup '%s' of removed vmid=%s", volid, vmid,
                    exc_info=True,
                )
                failures.append({"storage": storage, "volid": volid})
        if targeted and storage in (target_storages or set()) and owner_token is None:
            # 沒有被刪機器的建立時間可比對，這個 storage 上 SkyLab 標記的
            # 備份分不出舊主人與新主人：維持失敗，不可當成清乾淨。
            failures.append({"storage": storage})
    if removed:
        logger.info("Purged %d backup(s) of removed vmid=%s", removed, vmid)
    return removed, [*unreadable_failures, *failures]


def purge_backups_for_removed_machine(
    *, node: str, vmid: int, session: Session | None = None
) -> int:
    """相容舊呼叫端的包裝：只回傳刪掉的份數，失敗清單由呼叫端用
    ``purge_backups_for_removed_machine_report`` 取得。"""
    removed, _failures = purge_backups_for_removed_machine_report(
        node=node, vmid=vmid, session=session
    )
    return removed


def _pending_purge_owner_token(session: Session, vmid: int) -> int | None:
    """被刪機器的建立時間標記（秒），重試時用來分出舊主人的備份。

    機器列刪掉之後 VMID 可能被新機器沿用，重試時再讀資源列會讀到新主人的
    標記，所以要趁資源列還在時把標記存進待重試紀錄。讀不到時回 None，
    重試對只有 storage 的失敗會維持失敗，不刪任何一份。
    """
    try:
        resource = resource_repo.get_resource_with_trashed(session=session, vmid=vmid)
    except Exception:
        logger.warning(
            "Could not read owner token for pending backup purge of vmid=%s", vmid,
            exc_info=True,
        )
        return None
    if resource is None or getattr(resource, "created_at", None) is None:
        return None
    try:
        return _owner_token(resource.created_at)
    except Exception:
        logger.warning(
            "Could not compute owner token for pending backup purge of vmid=%s",
            vmid,
            exc_info=True,
        )
        return None


def record_pending_backup_purge(
    *,
    session: Session,
    node: str,
    vmid: int,
    user_id: uuid.UUID,
    failures: list[dict[str, str]],
    owner_token: int | None = None,
) -> TaskRecord | None:
    """把清不掉的備份清理留成待重試的 TaskRecord，由排程補清。

    不經 arq 入列：這是排程自己掃描的紀錄，不是背景任務。同一台機器的
    待重試紀錄已存在就不重複建。寫不進去時記 ERROR，刪除本身不受影響
    （呼叫端已記下失敗清單）。
    """
    if not failures or user_id is None:
        return None
    try:
        existing = session.exec(
            select(TaskRecord).where(
                TaskRecord.task_type == TASK_PURGE_BACKUPS_RETRY,
                col(TaskRecord.status) == TaskRecordStatus.queued,
            )
        ).all()
        for row in existing:
            payload = row.payload if isinstance(row.payload, dict) else {}
            if payload.get("node") == node and payload.get("vmid") == vmid:
                return row
        payload: dict[str, Any] = {
            "node": node,
            "vmid": vmid,
            "failures": failures,
            "attempts": 0,
        }
        if owner_token is None:
            owner_token = _pending_purge_owner_token(session, vmid)
        if owner_token is not None:
            payload["owner_token"] = owner_token
        record = TaskRecord(
            task_type=TASK_PURGE_BACKUPS_RETRY,
            user_id=user_id,
            payload=payload,
            status=TaskRecordStatus.queued,
            resource_vmid=vmid,
        )
        session.add(record)
        session.commit()
        return record
    except Exception:
        try:
            session.rollback()
        except Exception:
            pass
        logger.error(
            "Failed to record pending backup purge for removed vmid=%s", vmid,
            exc_info=True,
        )
        return None


def _set_retry_record_failed(
    session: Session, record: TaskRecord, *, error: str
) -> None:
    record.status = TaskRecordStatus.failed
    record.error = error[:1000]
    record.finished_at = datetime.now(timezone.utc)
    session.add(record)
    session.commit()


def retry_pending_backup_purge(session: Session, record: TaskRecord) -> bool:
    """排程補清一筆待重試的備份清理；清乾淨回 True，仍有失敗就留在佇列重試。"""
    payload = record.payload if isinstance(record.payload, dict) else {}
    node = payload.get("node")
    vmid = payload.get("vmid")
    if not isinstance(node, str) or not isinstance(vmid, int):
        _set_retry_record_failed(session, record, error="Invalid pending purge payload")
        return False
    attempts = int(payload.get("attempts") or 0)
    if attempts >= _PENDING_PURGE_MAX_ATTEMPTS:
        _set_retry_record_failed(
            session,
            record,
            error=f"Backup purge still failing after {attempts} attempts",
        )
        return False
    # 只清失敗清單記下的範圍：重試可能隔了數小時，VMID 早已被新機器沿用，
    # 重新掃目前設定與回收桶的範圍會刪掉新機器的備份，舊 storage 也會漏清。
    raw_failures = payload.get("failures")
    failure_list = raw_failures if isinstance(raw_failures, list) else []
    scan_storages: list[str] = []
    target_volids: set[str] = set()
    target_storages: set[str] = set()
    # 第一次清理時讀不到連線設定、還不知道是哪個 storage 的失敗：
    # 這一輪重新讀設定，讀得到就當成只有 storage 的失敗（要套
    # owner_token 保護），讀不到就維持失敗、不要當成清乾淨。
    recheck_current = False
    for entry in failure_list:
        if not isinstance(entry, dict):
            continue
        storage = entry.get("storage")
        volid = entry.get("volid")
        if not (isinstance(storage, str) and storage) and not (
            isinstance(volid, str) and volid
        ):
            recheck_current = True
            continue
        if isinstance(storage, str) and storage:
            if storage not in scan_storages:
                scan_storages.append(storage)
            if not (isinstance(volid, str) and volid):
                target_storages.add(storage)
        if isinstance(volid, str) and volid:
            target_volids.add(volid)
    raw_owner_token = payload.get("owner_token")
    owner_token: int | None = None
    if isinstance(raw_owner_token, int) and not isinstance(raw_owner_token, bool):
        owner_token = raw_owner_token
    elif isinstance(raw_owner_token, str) and raw_owner_token.isdigit():
        owner_token = int(raw_owner_token)
    unresolved_failures: list[dict[str, str]] = []
    if recheck_current:
        try:
            current = _backup_storage(node)
        except Exception:
            logger.error(
                "Could not re-read backup storage setting for removed "
                "vmid=%s node=%s",
                vmid, node, exc_info=True,
            )
            unresolved_failures.append({"storage": "", "recheck": "current"})
        else:
            if current and current not in scan_storages:
                scan_storages.append(current)
                target_storages.add(current)
            # 正常讀到 None（沒設定備份 storage）不是失敗：沒有目前
            # 的 storage 可清，這筆就算處理完。
    if failure_list and not scan_storages and (unresolved_failures or not recheck_current):
        # 失敗清單沒有可用的 storage：沒有安全範圍可清，維持排隊等下輪。
        # 只有 recheck 讀到 None、且沒有其他失敗時才往下走：呼叫清理
        # 會回傳 (0, [])，紀錄標成成功，不再留著排隊。
        record.status = TaskRecordStatus.queued
        record.finished_at = datetime.now(timezone.utc)
        record.payload = {**payload, "attempts": attempts + 1}
        session.add(record)
        session.commit()
        return False
    record.status = TaskRecordStatus.running
    record.started_at = datetime.now(timezone.utc)
    session.add(record)
    session.commit()
    try:
        removed, failures = purge_backups_for_removed_machine_report(
            node=node,
            vmid=vmid,
            storages=scan_storages,
            owner_token=owner_token,
            target_volids=target_volids,
            target_storages=target_storages,
        )
    except Exception:
        session.rollback()
        logger.exception(
            "Retry of pending backup purge for vmid=%s failed", vmid
        )
        # 這一輪沒做成：回到佇列，間隔由 finished_at 擋住
        record.status = TaskRecordStatus.queued
        record.finished_at = datetime.now(timezone.utc)
        record.payload = {**payload, "attempts": attempts + 1}
        session.add(record)
        session.commit()
        return False
    failures = [*unresolved_failures, *failures]
    if not failures:
        record.status = TaskRecordStatus.succeeded
        record.result = {"removed": removed}
        record.finished_at = datetime.now(timezone.utc)
        session.add(record)
        session.commit()
        return True
    logger.error(
        "Pending backup purge for removed vmid=%s still has failures: %s",
        vmid,
        failures,
    )
    record.status = TaskRecordStatus.queued
    # 刷新 created_at：待重試紀錄不是真任務，否則 24 小時後會被
    # reap_stale_task_records 收成 failed、放棄補清。
    record.created_at = datetime.now(timezone.utc)
    record.finished_at = datetime.now(timezone.utc)
    record.payload = {**payload, "attempts": attempts + 1, "failures": failures}
    session.add(record)
    session.commit()
    return False


def process_pending_backup_purges(
    session: Session, *, now: datetime | None = None, limit: int = 5
) -> int:
    """排程入口：補清佇列裡的待重試備份清理，回傳這輪清乾淨的筆數。"""
    current = now or datetime.now(timezone.utc)
    rows = session.exec(
        select(TaskRecord)
        .where(
            TaskRecord.task_type == TASK_PURGE_BACKUPS_RETRY,
            col(TaskRecord.status) == TaskRecordStatus.queued,
        )
        .order_by(col(TaskRecord.created_at).asc())
        .limit(limit)
    ).all()
    done = 0
    for record in rows:
        if record.finished_at is not None:
            finished = record.finished_at
            if finished.tzinfo is None:
                finished = finished.replace(tzinfo=timezone.utc)
            if current - finished < timedelta(seconds=_PENDING_PURGE_RETRY_SECONDS):
                continue
        try:
            if retry_pending_backup_purge(session, record):
                done += 1
        except Exception:
            session.rollback()
            logger.exception(
                "Failed to retry pending backup purge %s", record.id
            )
    return done


__all__ = [
    "TASK_BACKUP",
    "TASK_PURGE_BACKUPS_RETRY",
    "TASK_RESTORE",
    "complete_timed_out_restore",
    "process_pending_backup_purges",
    "purge_backups_for_removed_machine_report",
    "record_pending_backup_purge",
    "retry_pending_backup_purge",
    "build_notes",
    "clean_description",
    "delete_backup",
    "get_capability",
    "list_backups",
    "parse_notes",
    "purge_backups_for_removed_machine",
    "run_backup_task",
    "run_restore_task",
    "start_backup",
    "start_restore",
]
