"""Resource deletion request service.

提供「將刪除請求加入佇列並交給 arq worker」、「worker 端執行（含重試）」、
「scheduler tick 安全網（撿回 pending 與殭屍 running）」三組能力。
實際刪除邏輯仍委派給 `resource_service.delete`，本 service 只負責生命週期管理與 audit。
使用者按刪除（``request_deletion``）的機器不進這個佇列，而是移到資源回收桶
（``machine_trash``）；回收桶的永久刪除與到期清除由 ``purge_trashed_machine`` 送進來，
系統自己發起的刪除（到期、封存回收、結束練習）照舊直接進佇列。
進度與結果由 Jobs 顯示；``cancelled`` 有兩個寫入端：到期往後推或拿掉時，把 TTL
排進去、還沒開始的單收回來（``cancel_pending``，由 ``expiry_service`` 呼叫）；以及
送單之後才偵測到疑似挖礦，執行前把單收回來等管理員審核。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.authorizers import can_bypass_resource_ownership
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.infrastructure.proxmox import operations as proxmox_operations
from app.infrastructure.queue import enqueue_task_sync
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    User,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import with_trashed
from app.repositories import mining as mining_repo
from app.repositories import proxmox_connection as proxmox_connection_repo
from app.repositories import resource as resource_repo
from app.repositories import vm_template as template_repo
from app.schemas.deletion_request import DeletionRequestCreated
from app.services.network import peer_rule_cleanup
from app.services.proxmox import proxmox_service
from app.services.recycle_bin.core import clear_trashed
from app.services.resource import (
    machine_trash,
    operation_lease_service,
    resource_service,
)
from app.services.resource.access import require_resource_management
from app.services.security import mining_guard
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

TASK_DELETE = "resource.delete"

_HELD_FOR_MINING_REVIEW = (
    "Cancelled: suspected mining was detected after the deletion was requested; "
    "the machine is kept until an admin reviews it"
)

# 仍在處理中的刪除單；同一 vmid 同時只能有一張（partial unique index 把關）
_ACTIVE_STATUSES = (DeletionRequestStatus.pending, DeletionRequestStatus.running)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _find_active(session: Session, vmid: int) -> DeletionRequest | None:
    return session.exec(
        select(DeletionRequest).where(
            DeletionRequest.vmid == vmid,
            DeletionRequest.status.in_(_ACTIVE_STATUSES),  # type: ignore[union-attr]
        )
    ).first()


def _ensure_no_open_mining_incident(
    session: Session,
    vmid: int,
    *,
    actor_id: uuid.UUID | None,
    resource: Resource | Any | None = None,
) -> None:
    """永久刪除前擋下這台機器本身的未結案挖礦事件（detected／suspended）。

    永久刪除會連存證快照與現場一起清掉，管理員還沒審核就刪了就無從查證。
    ``mining_guard.ensure_start_allowed`` 只擋已暫停（suspended）或已判定
    停權（banned）的機器，停在 detected 的事件（課程機、顯卡機、沒開自動
    暫停）機器還在跑，這裡一併擋下。屬於 VMID 之前一台機器的舊事件不算
    （``has_current_open_incident`` 依建立時間判斷）。管理員可覆寫，
    到期清除（``actor_id`` 是 None）一律延後。
    """
    if actor_id is not None:
        actor = session.get(User, actor_id)
        if actor is not None and is_admin(actor):
            return
    if mining_repo.has_current_open_incident(
        session=session, vmid=vmid, resource=resource
    ):
        raise ConflictError(t("mining.delete_blocked_open_incident"))


# ──────────────────────────────────────────────────────────────────────────────
# Public API
# ──────────────────────────────────────────────────────────────────────────────


def create_deletion_request(
    *,
    session: Session,
    user_id: uuid.UUID,
    vmid: int,
    resource_info: dict,
    purge: bool = True,
    force: bool = False,
) -> DeletionRequest:
    """建立一筆 pending DeletionRequest。

    若該 vmid 已有 pending/running 的請求，直接回傳該請求避免重複佇列。
    """
    existing = _find_active(session, vmid)
    if existing is not None:
        return existing

    req = DeletionRequest(
        user_id=user_id,
        vmid=vmid,
        resource_vmid=resource_repo.linked_resource_vmid(session, vmid),
        name=resource_info.get("name"),
        node=resource_info.get("node"),
        resource_type=resource_info.get("type"),
        purge=purge,
        force=force,
        status=DeletionRequestStatus.pending,
        created_at=_utc_now(),
    )
    session.add(req)
    try:
        session.commit()
    except IntegrityError:
        # Another scheduler/API replica may have queued the same VM between
        # our read and insert. The partial unique index is the final arbiter.
        session.rollback()
        existing = _find_active(session, vmid)
        if existing is not None:
            return existing
        raise
    session.refresh(req)
    logger.info("Queued deletion request %s for vmid=%s", req.id, vmid)
    return req


def ensure_vm_absent_everywhere(session: Session, vmid: int) -> None:
    """確認 VM 真的已經不在任何 PVE 上，才允許清掉孤兒 DB 記錄。

    任何呼叫 ``resource_service.delete_orphan_db_record`` 的流程都要先過這一關。

    ``find_resource`` 只看啟用中的連線、只看各連線自己的 pool，且只要還有
    一個連線答得出來就會默默略過連不上的連線；拿它的 NotFound 當「機器已不
    存在」會在連線停用／斷線時把活著的機器的 DB 記錄、IP 與稽核紀錄一併刪掉。
    這裡改為逐一詢問所有連線（含停用中的）、不套 pool 篩選：任何一個連線
    列不出清單就丟 ProxmoxError（502，不動 DB）；在 pool 外找到同一個 vmid
    就回 409，交給管理員處理。
    """
    connection_ids: list[int | None] = [
        conn.id
        for conn in proxmox_connection_repo.get_all_connections(session)
        if conn.id is not None
    ] or [None]
    try:
        hit = proxmox_service.find_vmid_on_connections(vmid, connection_ids)
    except ProxmoxError as exc:
        # find_vmid_on_connections 的訊息已含連線 id
        logger.warning("Cannot confirm resource %s is gone: %s", vmid, exc)
        raise ProxmoxError(t("resource.delete_presence_unverified")) from exc
    if hit is not None:
        logger.warning(
            "Resource %s is outside its pool or on a disabled "
            "connection (%s); refusing orphan cleanup",
            vmid, hit[0],
        )
        raise ConflictError(t("resource.delete_outside_pool"))


def _ensure_deletable_on_its_own(session: Session, resource: Resource) -> None:
    """班級與快速練習的機器不能單台刪除，由班級／練習整組回收。

    介面本來就不給刪（``ResourcePublic.can_delete``、環境群組裡的機器沒有刪除），
    守衛放在這裡，直接呼叫 API 才會同樣被擋下。封存班級、把學生移出班級、結束
    練習這些系統回收不走 ``request_deletion``，不受影響。

    快速練習只看還沒回收完的練習，和介面把機器收進練習群組的條件一致：練習已經
    回收完卻留下來的機器，還是要能單獨刪掉。
    """
    if resource.allocation_scope == "teaching_class" or resource.teaching_class_id:
        raise ConflictError(t("resource.delete_class_machine"))
    if resource.request_id is None:
        return
    in_live_practice = session.exec(
        select(QuickPracticeSessionMachine.id)
        .join(
            QuickPracticeSession,
            col(QuickPracticeSession.id) == col(QuickPracticeSessionMachine.session_id),
        )
        .where(
            QuickPracticeSessionMachine.vm_request_id == resource.request_id,
            QuickPracticeSession.status != "reclaimed",
        )
    ).first()
    if in_live_practice is not None:
        raise ConflictError(t("resource.delete_practice_machine"))


def updating_template_of_temp_vm(
    session: Session, resource: Resource
) -> VMTemplate | None:
    """``resource`` 是範本更新循環進行中的暫存母機時，回傳正在更新的那個範本。

    條件：資源列登記成 ``UPDATE_TEMP_ENVIRONMENT_TYPE``，而且有範本在 ``updating``、
    ``source_vmid`` 指向這台。刪除的防護與顯卡調整（``gpu_change_planner``，把它
    當成範本的母機）共用這個判斷，兩邊不要各寫一份。
    """
    from app.services.template.template_service import UPDATE_TEMP_ENVIRONMENT_TYPE

    if getattr(resource, "environment_type", None) != UPDATE_TEMP_ENVIRONMENT_TYPE:
        return None
    return template_repo.get_updating_template_by_source_vmid(
        session=session, source_vmid=resource.vmid
    )


def _ensure_not_template_update_temp_vm(session: Session, resource: Resource) -> None:
    """範本更新循環進行中的暫存母機不能從資源頁刪，要從範本頁取消更新。

    直接刪掉的話，範本會一直卡在 updating，直到使用者自己去按取消。
    """
    template = updating_template_of_temp_vm(session, resource)
    if template is not None:
        raise ConflictError(
            t("resource.delete_template_update_temp", name=template.name)
        )


def _ensure_not_converting_to_template(session: Session, vmid: int) -> None:
    """正在轉成範本（範本列是 ``creating``）的機器不能移進回收桶或排進刪除。

    轉換任務收尾時會把資源列刪掉、釋放 IP 並把範本標成 ready；機器先被
    移進回收桶的話，收尾的 ``session.get`` 會被回收桶過濾成 None，資源列
    留在回收桶裡、範本卻已經可用。呼叫端要在 ``_lock_reset_enqueue`` 裡
    查，免得檢查通過後、寫入前轉換先把範本列寫成 ``creating``。
    """
    converting = session.exec(
        with_trashed(
            select(VMTemplate.id)
            .where(VMTemplate.pve_vmid == vmid)
            .where(VMTemplate.status == VMTemplateStatus.creating)
        )
    ).first()
    if converting is not None:
        raise ConflictError(t("resource.delete_converting_to_template"))


def _lock_against_template_conversion(session: Session, vmid: int) -> None:
    """和轉成範本共用交易鎖，再檢查這台有沒有正在轉換。

    ``template_service._prepare_create``／``_prepare_retry`` 拿同一把鎖
    （``reset_service._lock_reset_enqueue``）再把範本列寫成 ``creating``，
    寫入的 commit 才放鎖。刪除端在這裡拿鎖、檢查通過後由後續的 commit
    （``machine_trash.move_to_trash`` 或 ``create_deletion_request``）放鎖：
    兩邊任一先完成，另一邊都會看到對方的結果。非 PostgreSQL 時鎖直接
    略過（單元測試），檢查本身照樣執行。
    """
    from app.services.resource import reset_service

    reset_service._lock_reset_enqueue(session, vmid)
    _ensure_not_converting_to_template(session, vmid)


def _reload_trashed_machine_locked(session: Session, vmid: int) -> Resource | None:
    """PVE 查完之後，鎖住資源列重讀，確認它還在回收桶裡。

    呼叫端進來時拿到的物件可能是 PVE 查詢（數秒）之前讀出來的舊狀態：
    期間有人還原成功的話，舊物件上的 ``trashed_at`` 照樣有值，照舊往下
    走就會把剛還原的機器排進永久刪除。``with_for_update`` 加
    ``populate_existing`` 讓這次讀到資料庫裡的最新值並鎖住這列，直到
    呼叫端的 commit（移出回收桶與建立刪除單在同一個交易裡）。
    """
    return session.exec(
        with_trashed(
            select(Resource)
            .where(Resource.vmid == vmid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).first()


def request_deletion(
    *,
    session: Session,
    user: User,
    vmid: int,
    purge: bool = True,
    force: bool = False,
) -> DeletionRequestCreated:
    """``DELETE /resources/{vmid}`` 的本體：權限檢查後移到資源回收桶。

    - 主路徑：平台上登記的機器移到資源回收桶（``machine_trash.move_to_trash``），
      機器留在 PVE 上，回應的 ``trashed`` 是 True。真正的刪除要等使用者在回收桶
      按永久刪除，或 30 天到期（``purge_trashed_machine``）。
    - 孤兒清理：若 VM 在 Proxmox 已不存在但 DB 仍有記錄，直接清理 DB 並回
      completed 的合成回應。
    - 管理員刪 PVE 上有、平台沒登記的機器：沒有資料列可以標記，照舊寫入
      DeletionRequest 後入列 ``resource.delete`` 任務（scheduler tick 兜底）。

    權限與存在檢查先在 delete 租約之外做：無權限者不該能寫入一筆租約，
    也不該用 409 探出目標機器正在作業。租約只包後段的 PVE 查詢與寫入，
    取得租約後重讀資源列，檢查與寫入之間狀態可能已變。
    """
    # Check DB ownership first (without requiring Proxmox to be available)
    db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    is_admin = can_bypass_resource_ownership(user)

    if db_resource is None:
        # 已經在資源回收桶裡的機器資料列查不到，但它不是孤兒：
        # 不擋的話管理員會走到下面「PVE 有、平台沒登記」的路直接刪掉
        if resource_repo.is_resource_trashed(session=session, vmid=vmid):
            raise NotFoundError(f"Resource {vmid} not found")
        if not is_admin:
            raise NotFoundError(f"Resource {vmid} not found")
        # Admin deleting an orphan resource (exists in Proxmox but not in DB).
        # Fall through to locate it in Proxmox below.
        logger.info(
            "Admin %s deleting orphan resource %s (no DB record)",
            user.email, vmid,
        )
    elif not is_admin:
        try:
            require_resource_management(session=session, user=user, vmid=vmid)
        except PermissionDeniedError:
            logger.warning(
                "User %s attempted to delete resource %s without management rights",
                user.email, vmid,
            )
            raise

    # 顯卡調整套用中（關機、搬移最長兩小時、掛卡）不能移進回收桶或排進刪除；
    # 權限檢查之後、讀 PVE 之前擋下
    gpu_change_guard.ensure_not_applying(session, vmid)

    if db_resource is not None:
        _ensure_deletable_on_its_own(session, db_resource)
        _ensure_not_template_update_temp_vm(session, db_resource)
    elif vmid in proxmox_service.platform_template_vmids():
        # 平台範本的母機在 PVE 端是一般機器，從資源頁刪掉範本就壞了
        raise ConflictError(t("resource.delete_platform_template"))

    with operation_lease_service.lease(
        session,
        vmid,
        "delete",
        ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
    ):
        operation_lease_service.ensure_current_owner(session, vmid)
        # 取得租約後重讀：檢查通過到這裡之間，資源列可能被刪掉或換了用途
        fresh = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        if fresh is not None:
            _ensure_deletable_on_its_own(session, fresh)
            _ensure_not_template_update_temp_vm(session, fresh)
        elif db_resource is not None:
            raise NotFoundError(f"Resource {vmid} not found")

        # Try to locate the VM in Proxmox.
        # - If gone and DB record exists → clean up orphan DB record.
        # - If gone and no DB record → nothing to do.
        try:
            operation_lease_service.ensure_current_owner(session, vmid)
            resource_info = proxmox_service.find_resource(vmid)
        except NotFoundError:
            if fresh is not None:
                # find_resource 的 NotFound 不夠嚴格（見 helper 說明），清 DB 前再確認一次
                ensure_vm_absent_everywhere(session, vmid)
                logger.warning(
                    "Resource %s not found in Proxmox; cleaning up orphan DB record", vmid
                )
                resource_service.delete_orphan_db_record(
                    session=session, vmid=vmid, user_id=user.id
                )
            else:
                logger.info(
                    "Resource %s not found in Proxmox and no DB record; nothing to clean up",
                    vmid,
                )
            return DeletionRequestCreated(
                id=uuid.uuid4(),
                vmid=vmid,
                status=DeletionRequestStatus.completed,
                message="Orphan DB record cleaned up (VM already removed from Proxmox)",
            )

        if fresh is not None:
            active = _find_active(session, vmid)
            if active is not None:
                # 系統已經在刪這台（到期、封存回收）：不搶，讓那張單跑完
                return DeletionRequestCreated(
                    id=active.id,
                    vmid=active.vmid,
                    status=active.status,
                    message="Deletion request queued",
                )
            # 正在轉成範本的機器不能移進回收桶；拿與轉換共用的交易鎖
            # 再查，免得檢查通過後、寫入前轉換先把範本列寫成 creating
            _lock_against_template_conversion(session, vmid)
            operation_lease_service.ensure_current_owner(session, vmid)
            machine_trash.move_to_trash(
                session=session,
                resource=fresh,
                resource_info=resource_info,
                actor_id=user.id,
            )
            return DeletionRequestCreated(
                id=uuid.uuid4(),
                vmid=vmid,
                status=DeletionRequestStatus.completed,
                message="Moved to recycle bin",
                trashed=True,
            )

        # 平台沒登記的機器直接永久刪除（不經回收桶）：未結案挖礦事件的
        # 存證同樣會被清掉，先擋下。管理員在此路徑可覆寫（守衛內判斷）。
        _ensure_no_open_mining_incident(session, vmid, actor_id=user.id)
        _lock_against_template_conversion(session, vmid)
        req = create_deletion_request(
            session=session,
            user_id=user.id,
            vmid=vmid,
            resource_info=resource_info,
            purge=purge,
            force=force,
        )

    # 入列在租約釋放之後：REDIS_ENABLED=false 時本機 runner 會複製
    # 呼叫執行緒的 contextvars，租約還沒釋放就入列，背景任務會繼承
    # 已釋放的租約、走巢狀分支回 409，刪除單最後標成 failed。
    enqueue_processing(session=session, req=req)
    return DeletionRequestCreated(
        id=req.id,
        vmid=req.vmid,
        status=req.status,
        message="Deletion request queued",
    )


def purge_trashed_machine(
    *, session: Session, resource: Resource, actor_id: uuid.UUID | None
) -> DeletionRequestCreated:
    """真正刪除資源回收桶裡的機器（永久刪除、到期清除、班級回收）。

    先把機器移出回收桶，再排進平常的刪除佇列：之後就是和系統刪除完全相同的
    流程，刪除失敗時機器回到清單上、刪除單在 Jobs 看得到，不會卡在看不到的地方。
    PVE 查不到（連不上）時直接拋錯，機器留在回收桶。``actor_id`` 是 None
    （到期清除）時刪除單記在擁有者名下。

    PVE 查完之後鎖住資源列重讀：期間被還原的機器不能再排進永久刪除。
    機器已經不在 PVE 上時只清掉回收桶標記、不還原申請單（申請單維持
    進回收桶時標的已消耗），排程不會在孤兒清理的外部清理期間把機器
    重新克隆出來。

    因疑似挖礦被扣住的機器只有管理員能永久刪除：刪掉會連存證快照與現場
    一起清掉。到期清除（``actor_id`` 是 None）一律延後，等管理員判定。
    未結案但未暫停（detected）的機器同樣只有管理員能永久刪除。
    """
    vmid = resource.vmid
    mining_guard.ensure_start_allowed(session, vmid, actor_id=actor_id)
    # detected 的未結事件 mining_guard 不擋（機器沒被暫停），永久刪除一樣
    # 會清掉存證：進 PVE 查詢前先擋，鎖列重讀後再查一次。
    _ensure_no_open_mining_incident(
        session, vmid, actor_id=actor_id, resource=resource
    )
    requested_by = actor_id or resource.user_id
    try:
        resource_info: dict[str, Any] | None = proxmox_service.find_resource(vmid)
    except NotFoundError:
        ensure_vm_absent_everywhere(session, vmid)
        resource_info = None

    # PVE 查詢可能等數秒，期間還原可能已經成功：拿呼叫端傳進來的舊
    # 物件往下走會把剛還原的機器排進永久刪除。鎖住重讀後確認還在
    # 回收桶裡，才往下走；列鎖握到下面的 commit 為止。
    locked = _reload_trashed_machine_locked(session, vmid)
    if locked is None or locked.trashed_at is None:
        raise NotFoundError(t("recycleBin.itemNotFound"))
    resource = locked
    _ensure_no_open_mining_incident(
        session, vmid, actor_id=actor_id, resource=resource
    )

    if resource_info is None:
        # 只清回收桶標記，讓後面的孤兒清理找得到資源列；申請單不要
        # 還原（restore_machine 會把申請單寫回核准狀態），孤兒清理
        # 收尾時自己會標記已消耗。
        clear_trashed(resource)
        resource.trash_snapshot = None
        session.add(resource)
        session.commit()
        logger.warning(
            "Trashed resource %s is no longer in Proxmox; cleaning up its DB record",
            vmid,
        )
        resource_service.delete_orphan_db_record(
            session=session, vmid=vmid, user_id=requested_by
        )
        return DeletionRequestCreated(
            id=uuid.uuid4(),
            vmid=vmid,
            status=DeletionRequestStatus.completed,
            message="Orphan DB record cleaned up (VM already removed from Proxmox)",
        )

    # 移出回收桶與建立刪除單在同一個交易裡：restore_machine 只 flush，
    # create_deletion_request 的 commit 才把兩件事一起落地；去重回傳
    # 既有單時它不會 commit，補一次把還原的修改一起落地。
    machine_trash.restore_machine(session=session, resource=resource)
    req = create_deletion_request(
        session=session,
        user_id=requested_by,
        vmid=vmid,
        resource_info=resource_info,
        purge=True,
        force=True,
    )
    session.commit()
    enqueue_processing(session=session, req=req)
    return DeletionRequestCreated(
        id=req.id,
        vmid=req.vmid,
        status=req.status,
        message="Deletion request queued",
    )


def list_active_for_vmids(
    *,
    session: Session,
    vmids: list[int],
) -> dict[int, DeletionRequest]:
    """回傳 vmid → 仍進行中（pending/running）的 DeletionRequest 的 mapping。"""
    if not vmids:
        return {}
    rows = session.exec(
        select(DeletionRequest).where(
            DeletionRequest.vmid.in_(vmids),  # type: ignore[union-attr]
            DeletionRequest.status.in_(_ACTIVE_STATUSES),  # type: ignore[union-attr]
        )
    ).all()
    return {r.vmid: r for r in rows}


def cancel_pending(session: Session, req: DeletionRequest, *, reason: str) -> bool:
    """把還沒開始的刪除單改成 cancelled；不 commit，跟呼叫端的修改同一筆交易成立。

    執行端認領也是 pending → running 的條件式 UPDATE（見 ``_execute_deletion``），
    兩邊搶同一列：只有這裡把 pending 翻成 cancelled 才算收回，回 False 表示
    已經被認領、機器正在刪（或單已結束），由呼叫端決定怎麼處理。
    """
    result = session.execute(
        update(DeletionRequest)
        .where(
            DeletionRequest.id == req.id,  # type: ignore[arg-type]
            DeletionRequest.status == DeletionRequestStatus.pending,  # type: ignore[arg-type]
        )
        .values(
            status=DeletionRequestStatus.cancelled,
            error_message=reason,
            completed_at=_utc_now(),
        )
    )
    if result.rowcount == 0:  # type: ignore[attr-defined]
        return False
    logger.info(
        "Deletion request %s for vmid=%s cancelled: %s", req.id, req.vmid, reason
    )
    return True


# ──────────────────────────────────────────────────────────────────────────────
# Execution
# ──────────────────────────────────────────────────────────────────────────────


def _claim_pending(session: Session, req: DeletionRequest) -> bool:
    """條件式認領 pending 單：只有把 pending 翻成 running 的那個執行者能繼續。"""
    claimed = session.execute(
        update(DeletionRequest)
        .where(
            DeletionRequest.id == req.id,  # type: ignore[arg-type]
            DeletionRequest.status == DeletionRequestStatus.pending,  # type: ignore[arg-type]
        )
        .values(status=DeletionRequestStatus.running, started_at=_utc_now())
    )
    session.commit()
    session.refresh(req)
    return claimed.rowcount != 0  # type: ignore[attr-defined]


def _takeover_stale(
    session: Session, req: DeletionRequest, expected_started_at: datetime
) -> bool:
    """條件式接手殭屍 running 單：只接手 started_at 還是撈出來時那個值的單。

    撈出來之後被別的執行者認領（started_at 變新）或已結束的單，條件式
    UPDATE 不會命中，呼叫端直接退出，不會和對方同時刪同一台。
    """
    claimed = session.execute(
        update(DeletionRequest)
        .where(
            DeletionRequest.id == req.id,  # type: ignore[arg-type]
            DeletionRequest.status == DeletionRequestStatus.running,  # type: ignore[arg-type]
            DeletionRequest.started_at == expected_started_at,  # type: ignore[arg-type]
        )
        .values(status=DeletionRequestStatus.running, started_at=_utc_now())
    )
    session.commit()
    session.refresh(req)
    return claimed.rowcount != 0  # type: ignore[attr-defined]


def _release_claim_to_pending(
    session: Session, req: DeletionRequest, claimed_started_at: datetime | None
) -> bool:
    """把自己認領的 running 單退回 pending，下一輪 tick 就能重撿。

    條件式 UPDATE 只命中「還是 running、started_at 還是自己認領時那個值」
    的單：期間已被別人接手或結束的單 started_at 已變，影響列數是 0，
    這裡不動它。退回後 ``started_at`` 清空，單回到 pending 的佇列尾端，
    等待期間 ``cancel_pending`` 也收得回來。
    """
    if claimed_started_at is None:
        return False
    released = session.execute(
        update(DeletionRequest)
        .where(
            DeletionRequest.id == req.id,  # type: ignore[arg-type]
            DeletionRequest.status == DeletionRequestStatus.running,  # type: ignore[arg-type]
            DeletionRequest.started_at == claimed_started_at,  # type: ignore[arg-type]
        )
        .values(status=DeletionRequestStatus.pending, started_at=None)
    )
    session.commit()
    if released.rowcount == 0:  # type: ignore[attr-defined]
        return False
    session.refresh(req)
    req.status = DeletionRequestStatus.pending
    req.started_at = None
    return True


def _recover_orphan_after_delete_failure(
    session: Session,
    req: DeletionRequest,
    node: str,
) -> bool:
    """PVE 刪除成功但資料庫收尾失敗時，改走孤兒清理把 DB 收尾做完。

    ``resource_service.delete`` 先刪 PVE 機器、再做資料庫收尾；收尾
    （作廢規格調整、稽核等）失敗時例外往外拋，但機器已經不在了。
    這裡用全連線嚴格確認機器真的不存在（``ensure_vm_absent_everywhere``），
    確認不到就回 False 讓呼叫端照原例外重試，絕不用單一節點查不到的
    結果清 DB。確認不存在時清備份、呼叫孤兒清理並把單標成 completed。
    """
    try:
        ensure_vm_absent_everywhere(session, req.vmid)
    except Exception as exc:
        logger.warning(
            "Deletion request %s: cannot confirm vmid=%s is gone after delete "
            "failure; keeping the original error for retry: %s",
            req.id,
            req.vmid,
            exc,
        )
        return False
    logger.warning(
        "Deletion request %s: vmid=%s already gone from Proxmox; "
        "cleaning up orphan DB record",
        req.id,
        req.vmid,
    )
    try:
        from app.services.resource import backup_service

        try:
            _removed, failures = (
                backup_service.purge_backups_for_removed_machine_report(
                    node=node, vmid=req.vmid, session=session
                )
            )
            if failures:
                logger.error(
                    "Backup purge incomplete for removed resource %s: %s",
                    req.vmid,
                    failures,
                )
                backup_service.record_pending_backup_purge(
                    session=session,
                    node=node,
                    vmid=req.vmid,
                    user_id=req.user_id,
                    failures=failures,
                )
        except Exception:
            logger.error(
                "Failed to purge backups of removed resource %s", req.vmid, exc_info=True
            )
        resource_service.delete_orphan_db_record(
            session=session, vmid=req.vmid, user_id=req.user_id
        )
    except Exception:
        try:
            session.rollback()
        except Exception:
            pass
        raise
    fresh = session.get(DeletionRequest, req.id)
    if fresh is None or fresh.status == DeletionRequestStatus.cancelled:
        return True
    fresh.status = DeletionRequestStatus.completed
    fresh.completed_at = _utc_now()
    session.add(fresh)
    session.commit()
    logger.info(
        "Deletion request %s completed via orphan cleanup (vmid=%s)",
        req.id,
        req.vmid,
    )
    return True


def _execute_deletion(
    session: Session,
    req: DeletionRequest,
    *,
    own_retry: bool = False,
    takeover_started_at: datetime | None = None,
) -> None:
    """Execute one DeletionRequest end-to-end (claim → delete → finalize).

    Caller has already loaded the row; this function transitions
    pending → running → completed and commits at each transition.

    認領和重試分開：pending 必須條件式認領成功才能執行；running 只有
    自己的重試（``own_retry``，由 ``process_one_request`` 在第一次認領
    後的重試傳入）或殭屍接手（``takeover_started_at``，條件式 UPDATE
    比對撈出來時的 started_at）能執行，看到別人認領的 running 直接
    退出，不往下刪、不標失敗。

    On failure: rolls back the session and **re-raises** so the caller's
    retry loop can decide whether to retry or finalize as ``failed``.
    Status stays ``running`` between retry attempts; the caller is
    responsible for flipping to ``failed`` after retries are exhausted,
    or returning the claim to ``pending`` when the failure is a lease
    conflict (``ConflictError``).
    """
    if req.status == DeletionRequestStatus.cancelled:
        logger.info("Deletion request %s already cancelled; skipping", req.id)
        return
    if req.status in (
        DeletionRequestStatus.completed,
        DeletionRequestStatus.failed,
    ):
        logger.debug(
            "Deletion request %s in terminal status=%s; skipping",
            req.id, req.status.value,
        )
        return
    if req.status == DeletionRequestStatus.pending:
        # 條件式 UPDATE 認領：API 背景任務與排程 tick 可能同時拿到同一張
        # pending 單，只有把 pending 翻成 running 的那個能繼續，另一個直接退出，
        # 不會對同一台機器下兩次刪除。
        if not _claim_pending(session, req):
            logger.info(
                "Deletion request %s already claimed by another worker; skipping",
                req.id,
            )
            return
    elif req.status == DeletionRequestStatus.running:
        if takeover_started_at is not None:
            # 殭屍接手：started_at 必須還是撈出來時那個值，否則有人已經接手
            if not _takeover_stale(session, req, takeover_started_at):
                logger.info(
                    "Deletion request %s already taken over by another worker; "
                    "skipping",
                    req.id,
                )
                return
        elif not own_retry:
            # 別人的執行者在跑（或正在重試間隔）：這不是自己的重試，不往下刪
            logger.info(
                "Deletion request %s already running under another worker; skipping",
                req.id,
            )
            return
        # else: 自己的重試，沿用既有的 started_at

    resource = session.exec(
        select(Resource).where(Resource.vmid == req.vmid)
    ).first()
    # resource may be None for admin-initiated deletion of orphan resources
    # (machines that exist in Proxmox but have no DB record). In that case
    # we still attempt the Proxmox deletion using the snapshot data.
    if (
        resource is not None
        and req.resource_vmid is None
        and resource.created_at is not None
        and resource.created_at > req.created_at
    ):
        # 這張單原本指的機器已被別的途徑刪掉（resource_vmid 已被 SET NULL）、
        # VMID 又配給了新機器：絕不能拿舊單的快照去刪現在這台。
        # 原本的條件要求 resource_vmid 不為 NULL，但那代表原資源列還在，
        # created_at 不可能晚於申請，這道防線從來不會觸發。
        req.status = DeletionRequestStatus.failed
        req.error_message = (
            f"VMID {req.vmid} now belongs to a different resource created after this "
            "request; refusing to delete it"
        )
        req.completed_at = _utc_now()
        session.add(req)
        session.commit()
        logger.warning(
            "Deletion request %s aborted: vmid=%s was reassigned to user %s",
            req.id, req.vmid, resource.user_id,
        )
        return

    if mining_repo.has_current_open_incident(
        session=session, vmid=req.vmid, since=req.created_at
    ):
        # 單排在佇列裡時才偵測到的事件，送單的人（包含管理員）不可能看過：刪掉會連
        # 存證快照一起消失。收回這張單，結案後由原本的流程（到期、班級與練習回收）
        # 再送一次；送單之前就有的事件在送單時已經檢查過，這裡不重複擋。
        req.status = DeletionRequestStatus.cancelled
        req.error_message = _HELD_FOR_MINING_REVIEW
        req.completed_at = _utc_now()
        session.add(req)
        session.commit()
        logger.warning(
            "Deletion request %s cancelled: vmid=%s has a mining incident detected "
            "after the request",
            req.id, req.vmid,
        )
        return

    # The Resource model only stores user/business metadata (env type, owner,
    # SSH keys, etc.). Live Proxmox info (node / type / status) must come from
    # the DeletionRequest snapshot (captured at request time) and a live
    # status query.
    node = req.node
    resource_type = req.resource_type
    if not node or not resource_type:
        req.status = DeletionRequestStatus.failed
        req.error_message = (
            f"Deletion request {req.id} missing node/resource_type snapshot"
        )
        req.completed_at = _utc_now()
        session.add(req)
        session.commit()
        logger.error(
            "Deletion request %s aborted: snapshot missing node=%s type=%s",
            req.id, node, resource_type,
        )
        return

    try:
        from app.services.proxmox import proxmox_service

        live_status = proxmox_service.get_status(node, req.vmid, resource_type).get(
            "status", ""
        )
    except Exception as exc:
        logger.warning(
            "Deletion request %s: failed to fetch live status for vmid=%s on node=%s: %s",
            req.id, req.vmid, node, exc,
        )
        live_status = ""

    resource_info = {
        "vmid": req.vmid,
        "node": node,
        "type": resource_type,
        "name": req.name,
        "status": live_status,
    }

    try:
        resource_service.delete(
            session=session,
            vmid=req.vmid,
            resource_info=resource_info,
            user_id=req.user_id,
            purge=req.purge,
            force=req.force,
        )
        # Re-check whether the user cancelled while we were running.
        fresh = session.get(DeletionRequest, req.id)
        if fresh is None:
            return
        if fresh.status == DeletionRequestStatus.cancelled:
            logger.info(
                "Deletion request %s was cancelled during execution; "
                "deletion still completed on Proxmox",
                req.id,
            )
            return
        fresh.status = DeletionRequestStatus.completed
        fresh.completed_at = _utc_now()
        session.add(fresh)
        session.commit()
        logger.info("Deletion request %s completed (vmid=%s)", req.id, req.vmid)
    except Exception:
        try:
            session.rollback()
        except Exception:
            # rollback 失敗不影響錯誤回報
            pass
        # PVE 機器可能已經刪掉、只是資料庫收尾失敗：確認機器真的不存在
        # 就改走孤兒清理收尾，不要再對不存在的 VMID 送一次刪除。
        if _recover_orphan_after_delete_failure(session, req, node):
            return
        # Surface the error to the caller's retry loop. We deliberately do
        # NOT mark the row as ``failed`` here so the row stays ``running``
        # between retry attempts — the wrapper finalizes on exhaustion.
        raise


def enqueue_processing(*, session: Session, req: DeletionRequest) -> None:
    """把剛建立的 pending 刪除單交給 arq worker（``resource.delete``）。

    只對 ``pending`` 的單入列：``create_deletion_request`` 去重回傳既有的
    pending/running 單時，那張單已經有人在處理。入列失敗會拋出，呼叫端
    不用補救：排程 tick 的 ``process_pending_deletions`` 會撿起 pending 單。
    """
    if req.status != DeletionRequestStatus.pending:
        return
    enqueue_task_sync(
        session=session,
        task_type=TASK_DELETE,
        user_id=req.user_id,
        payload={"request_id": str(req.id), "vmid": req.vmid},
    )


def run_delete_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """worker 端 handler：解包 payload 後跑 ``process_one_request``。"""
    request_id = uuid.UUID(str(payload["request_id"]))
    logger.info("Deletion task %s started for request %s", task_id, request_id)
    process_one_request(request_id)
    return {"request_id": str(request_id), "vmid": payload.get("vmid")}


def process_one_request(
    request_id: uuid.UUID,
    *,
    max_retries: int = 2,
    retry_delay: float = 10.0,
    retry_backoff: float = 2.0,
) -> None:
    """Background entrypoint: process a single DeletionRequest by id.


    Opens its own DB session per attempt so it's safe to run as a
    fire-and-forget task. On failure, retries up to ``max_retries`` times
    with exponential backoff. Only after all attempts fail does the
    request transition to ``failed``. Cancelled requests are honoured
    immediately at the start of each attempt.
    """
    import time

    from app.core.db import engine

    delay = max(0.0, retry_delay)
    last_exc: Exception | None = None
    # 第一次認領成功時寫入的 started_at，是「這張單是我們認領的」憑證：
    # 重試前與收尾時都要比對，別人在重試間隔接手後就不再是我們的單。
    claimed_started_at: datetime | None = None

    for attempt in range(1, max_retries + 2):
        # Honour cancellation between retries.
        with Session(engine) as session:
            req = session.get(DeletionRequest, request_id)
            if req is None:
                logger.warning(
                    "process_one_request: DeletionRequest %s not found", request_id
                )
                return
            if req.status in (
                DeletionRequestStatus.cancelled,
                DeletionRequestStatus.completed,
                DeletionRequestStatus.failed,
            ):
                logger.info(
                    "process_one_request: %s already in terminal status=%s; aborting",
                    request_id, req.status.value,
                )
                return
            if attempt > 1 and claimed_started_at is not None and (
                req.started_at != claimed_started_at
            ):
                logger.info(
                    "Deletion request %s was taken over by another worker; "
                    "aborting retries",
                    request_id,
                )
                return

            try:
                # 第一次進入只接受 pending 認領；之後的重試用 own_retry
                # 表明是自己認領的單。看到別人認領的 running 時
                # _execute_deletion 直接退出，這裡不重試、不標失敗。
                _execute_deletion(session, req, own_retry=attempt > 1)
                return  # success (or not ours to run)
            except Exception as exc:
                last_exc = exc
                # 每次嘗試失敗後都記下認領後的 started_at：第一次可能在
                # 認領之前就失敗、第二次才認領成功，只記第一次會讓後面
                # 的退回／收尾比對不到自己的認領。
                try:
                    claimed_started_at = req.started_at
                except Exception:
                    claimed_started_at = None
                logger.warning(
                    "Deletion request %s attempt %d/%d failed: %s",
                    request_id, attempt, max_retries + 1, exc,
                )

        if attempt > max_retries:
            break
        time.sleep(delay)
        delay = min(delay * retry_backoff, 300.0)

    # All attempts exhausted — finalize as failed (unless cancelled meanwhile).
    # 租約衝突不是刪除失敗：把自己認領的單退回 pending，下一輪 tick
    # （約 60 秒）重撿，不必等 30 分鐘的殭屍門檻。退回以 claimed_started_at
    # 做條件式比對，期間已被別人接手或結束的單不動它。
    if isinstance(last_exc, ConflictError):
        if claimed_started_at is None:
            logger.warning(
                "Deletion request %s exhausted retries on a lease conflict "
                "without a recorded claim; leaving it running",
                request_id,
            )
            return
        with Session(engine) as session:
            req = session.get(DeletionRequest, request_id)
            if req is None or req.status != DeletionRequestStatus.running:
                return
            if _release_claim_to_pending(session, req, claimed_started_at):
                logger.info(
                    "Deletion request %s returned to pending after a lease "
                    "conflict; the next tick will retry it",
                    request_id,
                )
            else:
                logger.warning(
                    "Deletion request %s was taken over while its lease "
                    "conflict was being unwound; leaving it to the new owner",
                    request_id,
                )
        return
    with Session(engine) as session:
        req = session.get(DeletionRequest, request_id)
        if req is None:
            return
        if req.status != DeletionRequestStatus.running:
            return
        if claimed_started_at is not None and req.started_at != claimed_started_at:
            # 已經被別的執行者接手，收尾不該蓋掉對方的狀態
            return
        req.status = DeletionRequestStatus.failed
        req.error_message = (
            (str(last_exc)[:2000]) if last_exc is not None else "Deletion failed"
        )
        req.completed_at = _utc_now()
        session.add(req)
        session.commit()
        logger.error(
            "Deletion request %s permanently failed after %d attempt(s): %s",
            request_id, max_retries + 1, last_exc,
        )


# ──────────────────────────────────────────────────────────────────────────────
# Scheduler tick (safety net — picks up requests dropped by background path)
# ──────────────────────────────────────────────────────────────────────────────


# 排程逐一等每個任務做完才跑下一個，一台刪不完的機器不能讓建機、關機、反挖礦跟著停。
# 等不到就放手：這張單標成失敗，PVE 的刪除照跑，圍欄留給租約對帳
_SCHEDULED_TASK_WAIT_SECONDS = 300.0
# 每輪最多執行 5 張 pending，但候選多撈一些：排在前面的單被租約占用時
# 這一輪跳過，後面的可執行單仍要輪得到，不可讓被占用的舊單擋住整輪。
_PENDING_PER_TICK = 5
_PENDING_CANDIDATE_LIMIT = 20


def process_pending_deletions(session: Session) -> None:
    """Scheduler tick: process pending DeletionRequests as a safety net.

    Most deletions are kicked off via background task right after the API call.
    This tick exists to recover from server restarts or background-task failures.
    Processes up to a small batch per tick to avoid blocking the scheduler loop, and
    waits at most ``_SCHEDULED_TASK_WAIT_SECONDS`` for each PVE task.
    """
    # 機器刪掉後的收尾：其他機器上放行它的規則清完，它的 IP 才會重新配發。
    # 放在最前面，這個 session 還沒開始交易，掃 PVE 時不會佔著資料庫連線。
    peer_rule_cleanup.settle_released_ips(session)

    pending = list(
        session.exec(
            select(DeletionRequest)
            .where(DeletionRequest.status == DeletionRequestStatus.pending)
            .order_by(DeletionRequest.created_at.asc())  # type: ignore[union-attr]
            .limit(_PENDING_CANDIDATE_LIMIT)
        ).all()
    )

    # 回收殭屍 running：伺服器重啟或背景任務消失會把請求永遠留在 running，
    # 而 create_deletion_request 看到 running 會擋掉同 vmid 的新請求。
    stale_cutoff = _utc_now() - timedelta(minutes=30)
    stale_running = list(
        session.exec(
            select(DeletionRequest)
            .where(
                DeletionRequest.status == DeletionRequestStatus.running,
                DeletionRequest.started_at.is_not(None),  # type: ignore[union-attr]
                DeletionRequest.started_at <= stale_cutoff,
            )
            .limit(5)
        ).all()
    )

    pending_ids = {req.id for req in pending}
    # 撈出來的瞬間就記下殭屍單的 started_at：接手時用它做條件式
    # UPDATE 的比對，撈出來之後被別人認領的單 started_at 已變，接手會落空
    stale_started_at = {req.id: req.started_at for req in stale_running}
    pending_executed = 0
    for req in pending + stale_running:
        try:
            # 前面幾張單可能做了好幾分鐘，這時才看得準。執行中的單只有一種要重跑：
            # 執行它的行程已經不在了。撈出來之後才被 worker 認領的不是；租約還有效，
            # 或 PVE 還在刪的也不是，重跑只會撞上租約而標成失敗，下一輪再看
            if req.status == DeletionRequestStatus.running and (
                req.id in pending_ids
                or operation_lease_service.is_held(session, req.vmid)
            ):
                logger.info(
                    "Deletion request %s for vmid=%s is still in progress; skipping",
                    req.id, req.vmid,
                )
                continue
            if (
                req.id in pending_ids
                and req.status == DeletionRequestStatus.pending
            ):
                # pending 單認領前先看租約：被占用就這一輪跳過、不認領，
                # 免得每分鐘在 pending 與 running 之間來回。跳過不計入
                # 本輪執行數，後面的候選仍可執行。
                if operation_lease_service.is_held(session, req.vmid):
                    logger.info(
                        "Deletion request %s for vmid=%s is held by a lease; "
                        "skipping this tick",
                        req.id, req.vmid,
                    )
                    continue
                if pending_executed >= _PENDING_PER_TICK:
                    continue
                pending_executed += 1
            with proxmox_operations.task_wait_ceiling(_SCHEDULED_TASK_WAIT_SECONDS):
                if req.id in stale_started_at:
                    _execute_deletion(
                        session,
                        req,
                        takeover_started_at=stale_started_at[req.id],
                    )
                else:
                    _execute_deletion(session, req)
        except ConflictError as exc:
            # 租約被別人持有（或 PVE 任務圍欄還沒結清）：不是刪除失敗，
            # 把自己認領／接手的單退回 pending，下一輪 tick 重撿；
            # 標成 failed 只會讓使用者誤以為刪除失敗、也讓 partial unique
            # index 暫時擋不住新單。rollback 之後重讀的 started_at 就是
            # _execute_deletion 認領或接手後寫入的值，退回以它做條件式
            # 比對：期間已被別人接手或結束的單不動它。
            try:
                session.rollback()
            except Exception:
                logger.exception(
                    "process_pending_deletions: rollback failed for request %s",
                    req.id,
                )
                continue
            try:
                fresh = session.get(DeletionRequest, req.id)
                if (
                    fresh is not None
                    and fresh.status == DeletionRequestStatus.running
                    and fresh.started_at is not None
                    and _release_claim_to_pending(session, fresh, fresh.started_at)
                ):
                    logger.info(
                        "process_pending_deletions: request %s returned to "
                        "pending after a lease conflict: %s",
                        req.id,
                        exc,
                    )
                else:
                    logger.warning(
                        "process_pending_deletions: request %s blocked by a "
                        "lease conflict and not returned to pending: %s",
                        req.id,
                        exc,
                    )
            except Exception:
                logger.exception(
                    "process_pending_deletions: failed to return request %s "
                    "to pending after a lease conflict",
                    req.id,
                )
            continue
        except Exception as exc:
            logger.exception(
                "process_pending_deletions: unhandled error for request %s", req.id
            )
            # 安全網路徑沒有重試 wrapper：若不收尾，請求會永遠卡在 running
            # （之後的 tick 只撈 pending）。標記 failed，使用者可再送一次刪除（failed 不算進行中）。
            try:
                session.rollback()
                fresh = session.get(DeletionRequest, req.id)
                if fresh is not None and fresh.status == DeletionRequestStatus.running:
                    fresh.status = DeletionRequestStatus.failed
                    fresh.error_message = str(exc)[:2000]
                    fresh.completed_at = _utc_now()
                    session.add(fresh)
                    session.commit()
            except Exception:
                logger.exception(
                    "process_pending_deletions: failed to finalize request %s", req.id
                )

