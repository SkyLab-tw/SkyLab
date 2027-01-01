"""機器（VM／LXC）進出資源回收桶。

使用者刪除機器時不直接從 PVE 刪掉，而是移到資源回收桶：機器整台留在 PVE 上
（磁碟、VMID、IP、NAT 與反向代理規則都不動），只是關機並從平台各處消失——
資源列預設查不到（見 ``app.models.trash``），連管理員也不能開機、開主控台
（``services.resource.access.ensure_not_in_recycle_bin``）。配額照算，永久刪除
才釋放。

- 進回收桶：``move_to_trash``。連結的申請單標成已消耗，排程器就不會再替它開機、
  接管或重新建立；標記前的欄位值收進 ``resources.trash_snapshot``。
- 還原：``restore_machine_to_user``。機器重新出現，申請單照快照寫回；不會自動開機；
  在回收桶期間到期的重新給一段寬限期。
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
from app.core.i18n import t
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import ConflictError, NotFoundError
from app.models import (
    AuditAction,
    GovernanceConfig,
    Resource,
    VMProvisioningStatus,
    VMRequest,
)
from app.models.trash import with_trashed
from app.repositories import governance as governance_repo
from app.repositories import resource as resource_repo
from app.services.governance.lifecycle_policy import (
    granted_deletion_at,
    restored_deletion_at,
)
from app.services.proxmox import proxmox_service
from app.services.recycle_bin.core import aware, clear_trashed, mark_trashed
from app.services.resource import operation_lease_service, resource_service
from app.services.user import audit_service

logger = logging.getLogger(__name__)

# 進回收桶時先送一般關機；過了這段時間還在跑的才強制停止
SHUTDOWN_GRACE = timedelta(minutes=3)

# 進回收桶的關機最多等這麼久：租約內的 PVE 任務等待預設上限是 300 秒，
# guest 不理 ACPI 時一台就卡約 60 秒，批次刪除會累加到 nginx 讀取逾時。
# 逾時後任務在 PVE 端照跑、圍欄留著由對帳接手，寬限期滿
# ``keep_trashed_machines_stopped`` 會補停，所以這裡只送出、不等它做完。
TRASH_SHUTDOWN_WAIT_SECONDS = 10.0

# 強制停止同樣只等這麼久就放手：這是排程每輪逐台處理的路徑，租約內的
# 等待上限預設可達 300 秒，一台停不下來會拖住整輪排程。逾時代表 stop
# 已送出、任務在 PVE 端照跑，下一輪仍在跑就再送一次。
TRASH_STOP_WAIT_SECONDS = 10.0

# 關機／停止逾時、還欠 onboot=0 的回收桶機器：control() 逾時拋
# TimeoutError 時還沒執行到 sync_onboot。只記逾時的機器，下一輪看到
# 它已停下來時在租約內補寫一次、寫進去才移除；不對所有已停的機器
# 每輪重寫。只存在行程記憶體：重啟頂多等下一次關機／停止動作對齊。
_onboot_zero_pending: set[int] = set()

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
    onboot_zero_confirmed = False
    try:
        with operation_lease_service.lease(
            session,
            vmid,
            "trash_shutdown",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            operation_lease_service.ensure_current_owner(session, vmid)
            # 送關機之前先把 onboot 寫成 0：關機任務進行中 PVE 會鎖住
            # 設定，等任務結束才寫（control 內部）時，逾時就寫不進去，
            # 主機重開會把回收桶裡的機器自動拉起來。
            onboot_zero_confirmed = proxmox_service.sync_onboot(
                str(resource_info["node"]), vmid, resource_info["type"], "shutdown"
            )
            with proxmox_service.task_wait_ceiling(TRASH_SHUTDOWN_WAIT_SECONDS):
                synced = proxmox_service.control(
                    str(resource_info["node"]), vmid, resource_info["type"], "shutdown"
                )
            if synced is False and not onboot_zero_confirmed:
                # 關機送出去了，但 onboot 沒寫成 0：記下來，等機器
                # 停下來時由 keep_trashed_machines_stopped 補寫。
                _onboot_zero_pending.add(vmid)
                logger.error(
                    "onboot=0 not written for vmid=%s after moving it to "
                    "the recycle bin; will retry when it has stopped",
                    vmid,
                )
            elif onboot_zero_confirmed:
                _onboot_zero_pending.discard(vmid)
    except ConflictError:
        raise
    except TimeoutError:
        # 關機已送出、任務在 PVE 端照跑：只是等不及，不算送不出去。
        # 逾時時 control() 還沒執行到 sync_onboot；先寫成功就不欠補寫，
        # 先寫失敗才記下來等停下來補寫。
        if not onboot_zero_confirmed:
            _onboot_zero_pending.add(vmid)
        logger.warning(
            "Shutdown of vmid=%s was still running after %ss; "
            "the scheduler will stop it if it is still running",
            vmid,
            TRASH_SHUTDOWN_WAIT_SECONDS,
        )
    except Exception:
        if not onboot_zero_confirmed:
            _onboot_zero_pending.add(vmid)
        logger.error(
            "Failed to shut down vmid=%s after moving it to the recycle bin; "
            "the scheduler will stop it",
            vmid,
            exc_info=True,
        )


def lock_trashed_machine(*, session: Session, resource: Resource) -> Resource:
    """鎖住資源列重讀，確認它還在資源回收桶裡。

    呼叫端拿到的物件可能是別人（永久刪除流程）commit 之後的舊狀態：還原
    若照舊執行，會把已排進永久刪除的機器寫回可見狀態、還原申請單。重讀
    後 ``trashed_at`` 已是 NULL 就中止。列鎖握到呼叫端 commit 才放；永久
    刪除那邊用同一把鎖重讀（見 ``deletion_service._reload_trashed_machine_locked``），
    兩邊任一先 commit，另一邊重讀時都會看到對方的結果。
    """
    locked = session.exec(
        with_trashed(
            select(Resource)
            .where(Resource.vmid == resource.vmid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).first()
    if locked is None or locked.trashed_at is None:
        raise NotFoundError(t("recycleBin.itemNotFound"))
    return locked


def restore_machine(*, session: Session, resource: Resource) -> None:
    """把機器從資源回收桶拿回來（不 commit）；不會自動開機。

    還原給使用者繼續用的要呼叫 ``restore_machine_to_user``：這支不管到期，已過寬限期
    的機器下一輪就會被 TTL 刪除。
    """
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


def restore_machine_to_user(*, session: Session, resource: Resource) -> None:
    """使用者按還原：把機器拿回來，已經到期（或來不及反應就會刪）的重給寬限期（不 commit）。

    TTL 掃描看不到回收桶裡的機器，過了到期日加寬限期才還原的話，下一輪排程就會把它
    永久刪除（系統刪除，不再進回收桶）。這裡把最早可以刪的時間寫進
    ``scheduled_deletion_at``（資源頁顯示成「預定刪除」），並清掉舊的通知時間，讓 TTL
    重新通知擁有者；延期核准時這兩個欄位會一起清掉。

    系統為了刪除而把機器移出回收桶（永久刪除、班級與快速練習回收）走
    ``restore_machine``，不給寬限期。
    """
    # 先讀設定：設定列不存在時會建立並 commit，不能夾在還原的修改中間
    config = governance_repo.get_governance_config(session=session)
    # 設定列可能剛 commit 放掉先前拿到的鎖，所以鎖要在這裡再拿一次，
    # 並用重讀到的列往下走：期間被永久刪除流程移出回收桶就中止
    resource = lock_trashed_machine(session=session, resource=resource)
    # 不會自動刪除的機器不寫一個不會發生的預定刪除時間
    if _ttl_applies(config, resource):
        deletion_at = restored_deletion_at(
            expiry_date=resource.expiry_date,
            now=datetime.now(timezone.utc),
            warn_days=config.expiry_warn_days,
            grace_delete_days=config.expiry_grace_delete_days,
        )
        if deletion_at is not None:
            resource.scheduled_deletion_at = deletion_at
            resource.expiry_notified_at = None
            logger.info(
                "Restored vmid=%s (expiry %s); TTL deletion held until %s",
                resource.vmid,
                resource.expiry_date,
                deletion_at.isoformat(),
            )
    restore_machine(session=session, resource=resource)


def _ttl_applies(config: GovernanceConfig, resource: Resource) -> bool:
    """TTL 會不會動這台：要開著，而且只管個人機器（``resource_repo.list_resources_with_expiry``）。"""
    return config.ttl_enabled and resource.allocation_scope == "personal"


def restored_deletion_deadline(
    *, session: Session, resource: Resource, now: datetime
) -> datetime | None:
    """剛還原的機器最快什麼時候會被 TTL 永久刪除；照原本的到期日走、或不會自動刪除的回 None。

    上一次還原留下的時間在 TTL 關閉後還會在欄位裡，所以除了看時間也要看 TTL 會不會
    動這台，不然會說一個不會發生的刪除。
    """
    if not _ttl_applies(
        governance_repo.get_governance_config(session=session), resource
    ):
        return None
    return granted_deletion_at(
        expiry_date=resource.expiry_date,
        scheduled_deletion_at=resource.scheduled_deletion_at,
        now=now,
    )


def _sync_trashed_onboot_zero(*, vmid: int, info: dict[str, Any]) -> None:
    """回收桶機器已停下來時，把逾時留下的 onboot 補寫成 0（一次）。

    只在 ``_onboot_zero_pending`` 裡的機器呼叫，寫進去才移除記號；
    寫不進去記 ERROR 並保留記號，下一輪再試。
    """
    try:
        with Session(engine) as session:
            with operation_lease_service.lease(
                session,
                vmid,
                "trash_onboot_sync",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                operation_lease_service.ensure_current_owner(session, vmid)
                if not resource_repo.is_resource_trashed(session=session, vmid=vmid):
                    # 已還原：不替它寫 onboot，記號也不用留
                    _onboot_zero_pending.discard(vmid)
                    return
                if (
                    proxmox_service.sync_onboot(
                        str(info["node"]), vmid, info["type"], "stop"
                    )
                    is False
                ):
                    logger.error(
                        "onboot=0 not written for trashed vmid=%s; "
                        "will retry next round",
                        vmid,
                    )
                    return
                _onboot_zero_pending.discard(vmid)
    except ConflictError:
        logger.info(
            "Skip onboot sync for trashed vmid=%s: operation lease held",
            vmid,
        )
    except Exception:
        logger.error(
            "Failed to sync onboot=0 for trashed vmid=%s",
            vmid,
            exc_info=True,
        )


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
        if info is None:
            # 機器已不在 PVE 上：onboot 也不用補了
            _onboot_zero_pending.discard(int(vmid))
            continue
        if info.get("status") != "running":
            # 已停下來：只補逾時留下的 onboot，不對所有已停的機器重寫
            if int(vmid) in _onboot_zero_pending:
                _sync_trashed_onboot_zero(vmid=int(vmid), info=info)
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
                    # rows／on_pve 是迴圈開始前讀的，前一台停下來等任務的
                    # 期間這台可能已還原、或已自行關機：送 stop 前重查，別停
                    # 已還原的機器
                    if not resource_repo.is_resource_trashed(
                        session=session, vmid=int(vmid)
                    ):
                        _onboot_zero_pending.discard(int(vmid))
                        continue
                    current = proxmox_service.get_status(
                        str(info["node"]), int(vmid), info["type"]
                    )
                    if current.get("status") != "running":
                        # 送 stop 前已停下來：只補逾時留下的 onboot
                        if int(vmid) in _onboot_zero_pending:
                            if (
                                proxmox_service.sync_onboot(
                                    str(info["node"]), int(vmid), info["type"], "stop"
                                )
                                is False
                            ):
                                logger.error(
                                    "onboot=0 not written for trashed "
                                    "vmid=%s; will retry next round",
                                    vmid,
                                )
                            else:
                                _onboot_zero_pending.discard(int(vmid))
                        continue
                    try:
                        with proxmox_service.task_wait_ceiling(TRASH_STOP_WAIT_SECONDS):
                            synced = proxmox_service.control(
                                str(info["node"]), int(vmid), info["type"], "stop"
                            )
                        if synced is False:
                            # stop 送出去了，但 onboot 沒寫成 0：記下來
                            _onboot_zero_pending.add(int(vmid))
                            logger.error(
                                "onboot=0 not written for trashed vmid=%s "
                                "after stop; will retry when it has stopped",
                                vmid,
                            )
                        else:
                            _onboot_zero_pending.discard(int(vmid))
                    except TimeoutError:
                        # 強制停止已送出、任務在 PVE 端照跑：等不及任務結束
                        # 不是失敗，下一輪仍在跑就再送一次；逾時時
                        # control() 還沒執行到 sync_onboot，記下來等停
                        # 下來補寫。
                        _onboot_zero_pending.add(int(vmid))
                        logger.warning(
                            "Stop of trashed vmid=%s was still running after %ss; "
                            "will retry next round",
                            vmid,
                            TRASH_STOP_WAIT_SECONDS,
                        )
                        continue
                    except Exception:
                        _onboot_zero_pending.add(int(vmid))
                        raise
            logger.info("Stopped vmid=%s because it is in the recycle bin", vmid)
        except Exception:
            logger.error(
                "Failed to stop vmid=%s that is in the recycle bin",
                vmid,
                exc_info=True,
            )


__all__ = [
    "SHUTDOWN_GRACE",
    "TRASH_SHUTDOWN_WAIT_SECONDS",
    "TRASH_STOP_WAIT_SECONDS",
    "keep_trashed_machines_stopped",
    "lock_trashed_machine",
    "move_to_trash",
    "restore_machine",
    "restore_machine_to_user",
    "restored_deletion_deadline",
]
