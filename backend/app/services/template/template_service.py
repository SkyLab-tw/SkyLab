"""範本生命週期服務：建立（VM→範本）、更新循環（Clone→Modify→Convert）、刪除。

分兩端：
- 請求端（route 呼叫）：權限／狀態校驗、DB 讀寫，耗時的 PVE 操作一律經由
  arq 隊列（enqueue_task）入列。async 入口的同步校驗（DB、PVE 查詢）一律用
  ``run_in_threadpool`` 丟到 worker thread，event loop 上只留入列。
- 執行端（``run_*_task``）：實際的 PVE 操作（停機、重設 cloud-init、轉範本、
  更新循環的 clone／convert／cancel、刪除）。由 tasks.py 的 handler 解包參數後
  以 to_thread 委派到這裡執行。
"""

from __future__ import annotations

import logging
import math
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy import func as sa_func
from sqlmodel import Session, col, select
from starlette.concurrency import run_in_threadpool

from app.core.db import engine
from app.core.i18n import t
from app.core.permissions import is_admin
from app.domain.resource_markers import RESOURCE_CONVERTED_TO_TEMPLATE_MARKER
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
    PveTaskFailedError,
)
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_proxmox_settings_for_node,
)
from app.infrastructure.proxmox import operations as proxmox_ops
from app.infrastructure.queue import (
    enqueue_task,
    enqueue_task_sync,
    report_progress,
)
from app.models import (
    AuditAction,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    CourseEnvironment,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    TaskRecord,
    TaskRecordStatus,
    TeachingClassMachineNode,
    TemplateAttachment,
    User,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import get_with_trashed, with_trashed
from app.repositories import batch_provision as batch_provision_repo
from app.repositories import mining as mining_repo
from app.repositories import task_record as task_record_repo
from app.repositories import vm_template as template_repo
from app.schemas.template import (
    TemplateCatalogItem,
    VMTemplateCreate,
    VMTemplatePublic,
    VMTemplateUpdate,
)
from app.services.recycle_bin.core import clear_trashed, mark_trashed
from app.services.resource import operation_lease_service, reset_service
from app.services.security import mining_guard
from app.services.template import template_files
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

TASK_CONVERT = "template.convert"
TASK_DELETE = "template.delete"
TASK_UPDATE_CLONE = "template.update_clone"
TASK_UPDATE_CONVERT = "template.update_convert"
TASK_UPDATE_CANCEL = "template.update_cancel"

_UPDATE_TASK_TYPES = (TASK_UPDATE_CLONE, TASK_UPDATE_CONVERT, TASK_UPDATE_CANCEL)


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------


def _to_public(
    template: VMTemplate,
    *,
    viewer: User | None = None,
    pve_raw: dict[int, dict[str, Any]] | None = None,
    attachment_count: int | None = None,
) -> VMTemplatePublic:
    public = VMTemplatePublic.model_validate(template)
    # 必須在下方 PVE 回填之前依資料庫原值判斷：未自訂的欄位回填後看起來
    # 也有值，前端分不出回填與自訂，會把回填值存回資料庫。
    public.has_custom_spec = (
        template.default_cores is not None or template.default_memory is not None
    )
    # error_message 是背景任務的例外原文（可能含節點、儲存與任務訊息），
    # 只給擁有者與管理員看；其他人一律遮蔽，免得內部細節外流。
    if viewer is not None and not (
        is_admin(viewer) or template.owner_id == viewer.id
    ):
        public.error_message = None
    if pve_raw is not None:
        public.pve_exists = template.pve_vmid in pve_raw
        # 建範本時「自訂規格」是選填，未填的欄位以 PVE 母機實際規格回填，
        # 讓前端規格控制項一律有範本基準可錨定（沒有基準就只能寫死假值）。
        raw_cores, raw_memory, raw_disk = _spec_from_raw(pve_raw.get(template.pve_vmid))
        if public.default_cores is None:
            public.default_cores = raw_cores
        if public.default_memory is None:
            public.default_memory = raw_memory
        if public.default_disk is None:
            public.default_disk = raw_disk
    if attachment_count is not None:
        public.attachment_count = attachment_count
    return public


def _attachment_counts(
    session: Session, template_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """各範本的附件數（一次 group by；失敗回空 dict 不擋列表）。"""
    if not template_ids:
        return {}
    try:
        rows = session.exec(
            select(
                TemplateAttachment.template_id,
                sa_func.count(col(TemplateAttachment.id)),
            )
            .where(col(TemplateAttachment.template_id).in_(template_ids))
            .group_by(col(TemplateAttachment.template_id))
        ).all()
        return {template_id: int(count) for template_id, count in rows}
    except Exception as exc:
        logger.warning("Failed to count template attachments: %s", exc)
        return {}


def _pve_template_raw() -> dict[int, dict[str, Any]] | None:
    """PVE 端實際存在的範本母機（vmid → pool 原始紀錄）；連不上回 None 不阻擋列表。

    對帳（範本還在不在）與規格回填共用同一次查詢，避免逐筆打 PVE。
    """
    try:
        return {int(t["vmid"]): t for t in proxmox_ops.get_vm_templates()}
    except ProxmoxError as exc:
        # 連不上 PVE 時列表照常顯示，只是規格回填不到；記 ERROR 才找得到線索。
        # 其他例外（資料庫錯誤、KeyError、程式錯誤）往外拋，不可吞掉繼續。
        logger.error("Failed to list PVE templates: %s", exc, exc_info=True)
        return None


def _spec_from_raw(
    raw: dict[str, Any] | None,
) -> tuple[int | None, int | None, int | None]:
    """PVE 原始紀錄 → (cores, memory_mb, disk_gb)；缺值一律回 None。"""
    if not raw:
        return None, None, None
    from app.services.proxmox.provisioning_service import (
        _template_disk_gb,
    )

    max_cpu = raw.get("maxcpu")
    max_memory = raw.get("maxmem")
    return (
        int(max_cpu) if max_cpu else None,
        int(max_memory) // (1024 * 1024) if max_memory else None,
        _template_disk_gb(raw) or None,
    )


def resolve_effective_spec(
    template: VMTemplate,
) -> tuple[int | None, int | None, int | None]:
    """單一範本的有效規格 (cores, memory_mb, disk_gb)。

    DB 自訂值優先；未填的欄位以 PVE 母機實際規格補上（建範本時「自訂規格」
    是選填，配額執法與前端錨點都不能因為沒填就失去基準）。
    """
    if (
        template.default_cores is not None
        and template.default_memory is not None
        and template.default_disk is not None
    ):
        return (
            template.default_cores,
            template.default_memory,
            template.default_disk,
        )
    raw_cores, raw_memory, raw_disk = _spec_from_raw(
        (_pve_template_raw() or {}).get(template.pve_vmid)
    )
    return (
        template.default_cores if template.default_cores is not None else raw_cores,
        template.default_memory if template.default_memory is not None else raw_memory,
        template.default_disk if template.default_disk is not None else raw_disk,
    )


def list_templates(*, session: Session, user: User) -> list[VMTemplatePublic]:
    if is_admin(user):
        templates = template_repo.list_all_templates(session=session)
    else:
        # 學生只看 ready；teacher 自己擁有的任何狀態都看得到（擁有者條件涵蓋）
        templates = template_repo.list_visible_templates(
            session=session,
            user_id=user.id,
            only_ready=not _can_manage(user),
        )
    _reconcile_failed_template_tasks(session, templates)
    pve_raw = _pve_template_raw()
    counts = _attachment_counts(session, [t.id for t in templates])
    return [
        _to_public(
            t,
            viewer=user,
            pve_raw=pve_raw,
            attachment_count=counts.get(t.id, 0),
        )
        for t in templates
    ]


def list_student_catalog(*, session: Session) -> list[TemplateCatalogItem]:
    """The application catalogue any signed-in user may request a machine from.

    Only ready, globally visible templates appear, and each row is enriched
    with the PVE facts the request form needs (OS family and the source
    machine's own spec, which is the clone's floor).
    """
    from app.services.proxmox.provisioning_service import (
        is_windows_template,
    )

    templates = template_repo.list_student_catalog(session=session)
    if not templates:
        return []
    # VM 與 LXC 範本都要對帳，所以讀 pool 內的原始紀錄（VM 專用清單已排除 LXC）
    raw_by_vmid = {int(item["vmid"]): item for item in proxmox_ops.get_vm_templates()}
    catalog: list[TemplateCatalogItem] = []
    for template in templates:
        raw = raw_by_vmid.get(template.pve_vmid)
        if raw is None:
            # PVE 已經找不到的範本會在建立時失敗，不該出現在目錄裡
            continue
        raw_cores, raw_memory, raw_disk = _spec_from_raw(raw)
        is_lxc = template.resource_type.lower() == "lxc"
        catalog.append(
            TemplateCatalogItem(
                id=template.id,
                pve_vmid=template.pve_vmid,
                name=template.name,
                description=template.description,
                resource_type=template.resource_type,
                node=template.node,
                version=template.version,
                # ostype 只有 VM 讀得到，而且每次查詢都會打 PVE，
                # 所以只對目錄裡的 VM 逐筆確認
                is_windows=(not is_lxc) and is_windows_template(template.pve_vmid),
                requires_gpu=bool(template.requires_gpu),
                password_settable=bool(template.password_settable),
                cores=template.default_cores or raw_cores,
                memory_mb=template.default_memory or raw_memory,
                disk_gb=template.default_disk or raw_disk,
            )
        )
    return catalog


def get_template_for_user(
    *, session: Session, user: User, template_id: uuid.UUID
) -> VMTemplatePublic:
    template = get_or_404(session, template_id)
    require_view(session, user, template)
    _reconcile_failed_template_tasks(session, [template])
    counts = _attachment_counts(session, [template.id])
    public = _to_public(
        template,
        viewer=user,
        pve_raw=_pve_template_raw(),
        attachment_count=counts.get(template.id, 0),
    )
    # 克隆視窗要在送出前就對照 Windows 的密碼規則。只有 VM 有 ostype，而且讀它要打
    # PVE，所以只在查單一範本時填。這裡只是給畫面的提示：查不到當成不是 Windows，
    # 真正把關的是克隆時的 template_is_windows（查不到就讓克隆失敗）。
    if template.resource_type.lower() == "lxc":
        public.is_windows = False
    else:
        from app.services.proxmox.provisioning_service import is_windows_template

        public.is_windows = is_windows_template(template.pve_vmid)
    return public


def _reconcile_failed_template_tasks(
    session: Session,
    templates: list[VMTemplate],
) -> None:
    """背景任務已失敗、範本狀態卻沒收尾（例如 worker 中斷）時對帳。

    只有建立（轉範本）失敗會標成 failed。更新循環的任務失敗一律保持
    updating：擁有者可以重試「完成更新」，或「取消更新循環」刪掉暫存母機
    回到 ready（failed 狀態下這兩個動作都做不了）；這裡只補上錯誤訊息。
    """
    changed = False
    for template in templates:
        if template.status not in {
            VMTemplateStatus.creating,
            VMTemplateStatus.updating,
        }:
            continue
        task = task_record_repo.get_latest_template_task(
            session=session,
            template_id=template.id,
        )
        if task is None or task.status != TaskRecordStatus.failed:
            continue
        if template.status == VMTemplateStatus.updating:
            if template.error_message:
                continue
        else:
            template.status = VMTemplateStatus.failed
        template.error_message = (task.error or "背景任務執行失敗")[:1000]
        template_repo.touch(session=session, template=template, commit=False)
        changed = True
    if changed:
        session.commit()


def describe_template_status(status: Any) -> str:
    """範本狀態的在地化名稱，避免訊息直接露出英文 enum 值。"""
    value = getattr(status, "value", status)
    keys = {
        VMTemplateStatus.creating.value: "template.status_creating",
        VMTemplateStatus.ready.value: "template.status_ready",
        VMTemplateStatus.updating.value: "template.status_updating",
        VMTemplateStatus.failed.value: "template.status_failed",
        VMTemplateStatus.deleted.value: "template.status_deleted",
    }
    key = keys.get(str(value))
    return t(key) if key else str(value)


def get_or_404(session: Session, template_id: uuid.UUID) -> VMTemplate:
    template = template_repo.get_template(session=session, template_id=template_id)
    if template is None or template.status == VMTemplateStatus.deleted:
        raise NotFoundError(t("template.notFound"))
    return template


def _can_manage(user: User) -> bool:
    from app.core.authorizers import require_template_manage

    try:
        require_template_manage(user)
    except PermissionDeniedError:
        return False
    return True


def require_view(session: Session, user: User, template: VMTemplate) -> None:
    _ = session  # 保留既有三參數呼叫介面（測試以三參數替身 monkeypatch）
    if is_admin(user):
        return
    if not template_repo.is_template_visible_to_user(
        template=template, user_id=user.id
    ):
        raise NotFoundError(t("template.notFound"))
    # 與列表一致：沒有 TEMPLATE_MANAGE 的人只看得到 ready 的範本，單筆查詢
    # 也要擋，否則知道 id 就能讀到更新中／失敗中的範本與它的錯誤訊息。
    if not _can_manage(user) and template.status != VMTemplateStatus.ready:
        raise NotFoundError(t("template.notFound"))


def _require_owner(user: User, template: VMTemplate) -> None:
    from app.core.authorizers import (
        require_template_manage,
        require_template_owner,
    )

    # 寫入端點一律先要求 TEMPLATE_MANAGE 再看擁有者：角色被降級的舊老師
    # 仍是 owner_id，但沒有管理權限，不可再改自己的範本或公開它。
    require_template_manage(user)
    require_template_owner(user, template.owner_id)


def _require_not_class_machine(user: User, source: Resource | None, vmid: int) -> None:
    """課堂機不能當範本的母機：轉換後原機消失，班級就少一台。

    「機器掛在我名下」不代表它是個人機：老師可以當別的老師班上的學生，開班的
    老師自己也可能有一套課堂機。班級歸屬已經遺失、等管理員回收的那種也算
    （判斷和 ``resource.access`` 一致）。資源頁本來就不給課堂機「轉成範本」，
    這裡是同一條規則的後端。管理員不受限。
    """
    if source is None or is_admin(user):
        return
    if source.teaching_class_id or source.allocation_scope == "teaching_class":
        raise PermissionDeniedError(t("template.sourceVmIsClassMachine", vmid=vmid))


def _require_not_live_quick_practice_machine(
    session: Session, source: Resource | None, vmid: int
) -> None:
    """還沒回收完的快速練習機器不能當範本的母機。

    練習整組回收，轉換會刪掉這台的 Resource 並把申請單標成已消耗，練習就
    少一台；轉換途中練習到期或被結束，回收還會把正在轉換的母機刪掉。
    判斷與 ``deletion_service._ensure_deletable_on_its_own`` 一致：練習已
    回收完（status 為 reclaimed）卻留下的機器不算。管理員也不例外。
    """
    if source is None or source.request_id is None:
        return
    in_live_practice = session.exec(
        select(QuickPracticeSessionMachine.id)
        .join(
            QuickPracticeSession,
            col(QuickPracticeSession.id) == col(QuickPracticeSessionMachine.session_id),
        )
        .where(
            QuickPracticeSessionMachine.vm_request_id == source.request_id,
            QuickPracticeSession.status != "reclaimed",
        )
    ).first()
    if in_live_practice is not None:
        raise ConflictError(
            t("template.sourceVmIsQuickPracticeMachine", vmid=vmid)
        )


# ---------------------------------------------------------------------------
# 建立（VM → 範本）
# ---------------------------------------------------------------------------


async def create_template(
    *, session: Session, user: User, data: VMTemplateCreate
) -> tuple[VMTemplatePublic, TaskRecord]:
    """校驗來源 VM 後建立範本紀錄並入列 convert 任務。

    校驗會同步查 DB 與 PVE，丟到 threadpool 執行；event loop 上只留入列。
    """
    template = await run_in_threadpool(_prepare_create, session, user, data)
    record = await _enqueue_convert(session=session, user=user, template=template)
    # 入列會 commit、讓 template 屬性過期：組公開回應也要在 threadpool 讀
    public = await run_in_threadpool(_public_for, template, user)
    return public, record


def _lock_against_gpu_apply(session: Session, vmid: int) -> None:
    """轉成範本和顯卡調整的套用互斥。

    拿重置／備份／還原與「開始套用顯卡調整」共用的那把每台機器的交易鎖
    （``reset_service._lock_reset_enqueue``），再查這台有沒有顯卡調整套用中
    （套用中就 409，先 rollback 放鎖）。呼叫端要在把範本列寫成 ``creating`` 的
    那次 commit 才放鎖：之後 ``gpu_change_planner`` 會把 ``creating`` 的範本列
    當成範本，不再讓這台開始套用顯卡調整。
    """
    reset_service._lock_reset_enqueue(session, vmid)
    gpu_change_guard.ensure_not_applying(session, vmid, rollback=True)
    # 進行中的重置／備份／還原任務會停機、rollback 或覆寫磁碟，與轉換搶同一台
    # 機器：鎖內查 TaskRecord（排隊中或執行中都算），擋下時先 rollback 放鎖。
    # backup_service 已 import reset_service，只能延後 import。
    from app.services.resource import backup_service

    if backup_service._has_active_machine_task(session, vmid):
        session.rollback()
        raise ConflictError(t("template.machineTaskRunning"))


def _reject_held_machine(session: Session, user: User, vmid: int) -> None:
    """因疑似挖礦被扣住的機器只有管理員能轉成範本。

    轉換會把關機的母機開起來重設 cloud-init、改寫磁碟，轉完又移除資源紀錄：擁有者
    先停止再轉範本，就能在管理員判定前把機器開起來並改掉現場。被擋下時先 rollback，
    放掉 ``_lock_against_gpu_apply`` 拿的交易鎖。
    """
    try:
        mining_guard.ensure_start_allowed(session, vmid, actor_id=user.id)
    except ConflictError:
        session.rollback()
        raise


def _require_source_not_in_trash(session: Session, vmid: int) -> None:
    """來源機器在資源回收桶裡時擋下（建立與重試轉換共用）。

    回收桶裡的機器還在 PVE 上，但對平台是不存在的：不擋的話管理員能把回收桶
    裡的機器再登記成新範本，或把失敗轉換的母機重試成範本，機器就同時是
    可用的範本母機與回收桶裡的列。只用 ``session.get`` 查不到回收桶的列，
    所以要連範本母機與資源列一起查（含回收桶）。
    """
    if template_repo.is_pve_vmid_in_trash(session=session, pve_vmid=vmid):
        raise NotFoundError(t("template.sourceVmNotFound", vmid=vmid))
    trashed_source = get_with_trashed(session, Resource, vmid)
    if trashed_source is not None and trashed_source.trashed_at is not None:
        raise NotFoundError(t("template.sourceVmNotFound", vmid=vmid))


def _recheck_source_not_in_trash_after_lock(session: Session, vmid: int) -> None:
    """拿到交易鎖之後再查一次來源沒有在回收桶裡。

    首次檢查到拿鎖之間來源可能剛被移進回收桶；鎖內重查才能把那段空窗擋住。
    擋下時先 rollback，放掉 ``_lock_against_gpu_apply`` 拿的交易鎖。

    鎖的順序一律是先 advisory lock、再鎖資源列，和刪除路徑一致，所以不可以在
    拿 advisory lock 之前鎖列。資源列要用鎖定查詢並 ``populate_existing``
    強制重讀：呼叫端在鎖內重查之前已經用 ``session.get`` 載入來源列，
    ``session.get`` 的重查只會回 identity map 裡的舊物件，看不到別的交易
    剛寫入的 ``trashed_at``。列鎖握到呼叫端的 commit，期間移進回收桶的
    UPDATE 會等待。查不到列時維持現況：未登記的機器由管理員轉換。
    """
    try:
        if template_repo.is_pve_vmid_in_trash(session=session, pve_vmid=vmid):
            raise NotFoundError(t("template.sourceVmNotFound", vmid=vmid))
        trashed_source = session.exec(
            with_trashed(
                select(Resource)
                .where(Resource.vmid == vmid)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).first()
        if trashed_source is not None and trashed_source.trashed_at is not None:
            raise NotFoundError(t("template.sourceVmNotFound", vmid=vmid))
    except NotFoundError:
        session.rollback()
        raise


def _reject_update_temp_vm(
    session: Session, source: Resource | None, vmid: int
) -> None:
    """範本更新循環進行中的暫存母機不能再轉成另一個範本。

    暫存母機登記成擁有者的一般 Resource，資源頁與建立範本的來源下拉都會
    提供它；轉換完成會刪掉它的 Resource 列，正在更新的那個範本就再也
    完成不了（只能取消、回到舊版）。刪除與顯卡調整都用
    ``deletion_service.updating_template_of_temp_vm`` 擋下這台，轉範本這條
    要用同一份判斷。延後匯入：deletion_service 會反過來匯入本模組。
    """
    if source is None:
        return
    from app.services.resource import deletion_service

    template = deletion_service.updating_template_of_temp_vm(session, source)
    if template is not None:
        raise ConflictError(
            t("template.sourceVmIsUpdateTemp", vmid=vmid, name=template.name)
        )


def _reject_open_mining_incident(session: Session, vmid: int) -> None:
    """有未結挖礦事件（detected 或 suspended）的機器不能轉成範本。

    ``_reject_held_machine`` 只擋被扣住（suspended／banned）的機器：只是
    detected、還在跑的機器照樣能轉，轉換會刪掉 Resource 列並把機器標成
    ready 範本，事件只記 vmid、不跟著結案，擁有者就能克隆出沒有事件的新機。
    轉換是破壞性的，不只是開機，所以不分管理員與否都要先等管理員審核結案；
    擋下時先 rollback，放掉 ``_lock_against_gpu_apply`` 拿的交易鎖。
    """
    if mining_repo.has_open_incident(session=session, vmid=vmid):
        session.rollback()
        raise ConflictError(
            t("template.sourceVmHasOpenMiningIncident", vmid=vmid)
        )


def _close_stale_failed_template(session: Session, vmid: int) -> bool:
    """VMID 已被新機器接走時，把同 VMID 的 failed 範本結案成 deleted。

    轉換失敗時範本保留 pve_vmid；母機被刪掉後 PVE 會把這個 VMID 配給下一台
    新機器，新擁有者的 Resource 建立時間會比 failed 範本晚。舊列不結案的話，
    新擁有者轉範本時會被 ``get_template_by_pve_vmid`` 擋下（回收桶裡的舊列
    則被 ``is_pve_vmid_in_trash`` 擋下），只能找管理員。只結案「來源機器
    已不是當初那台」的舊列：Resource 建立時間比範本晚才算接走，母機還在
    （建立時間較早）時維持 409，讓擁有者走重試。結案只 flush，真正的 commit
    由後面的 ``template_repo.create_template`` 帶著一起寫；後續校驗失敗時
    rollback 會把這次結案也撤掉。
    """
    failed = session.exec(
        with_trashed(
            select(VMTemplate).where(
                VMTemplate.pve_vmid == vmid,
                VMTemplate.status == VMTemplateStatus.failed,
            )
        )
    ).first()
    if failed is None:
        return False
    owned = session.get(Resource, vmid)
    if owned is None or owned.created_at <= failed.created_at:
        return False
    failed.status = VMTemplateStatus.deleted
    clear_trashed(failed)
    session.add(failed)
    session.flush()
    return True


def _recheck_held_machine(task_id: uuid.UUID, vmid: int) -> None:
    """worker 動機器之前再檢查一次：入列到執行之間機器可能剛被暫停。

    操作者是入列任務的人；查不到任務紀錄時當成不是管理員。
    """
    with Session(engine) as session:
        if not mining_guard.is_held(session, vmid):
            return
        record = session.get(TaskRecord, task_id)
        mining_guard.ensure_start_allowed(
            session, vmid, actor_id=record.user_id if record is not None else None
        )


def _prepare_create(session: Session, user: User, data: VMTemplateCreate) -> VMTemplate:
    """create_template 的同步部分：權限、來源 VM 校驗與建立範本紀錄。"""
    from app.core.authorizers import require_template_manage

    require_template_manage(user)

    # 轉換失敗的舊列若已被新機器接走的 VMID 佔據，先結案舊列再建新列；
    # 母機還在時維持下面的重複擋下（該走重試，不是新建）
    _close_stale_failed_template(session, data.source_vmid)
    # 只有未刪除的範本會擋重複；PVE 回收 VMID 後一律建新列，
    # 已刪除的舊列保留給歷史引用（課程版本、任務紀錄）
    existing = template_repo.get_template_by_pve_vmid(
        session=session, pve_vmid=data.source_vmid
    )
    if existing is not None:
        raise ConflictError(t("template.vmidAlreadyRegistered", vmid=data.source_vmid))
    _require_source_not_in_trash(session, data.source_vmid)

    try:
        pve_resource = proxmox_ops.find_resource(data.source_vmid)
    except NotFoundError:
        raise NotFoundError(t("template.sourceVmNotFound", vmid=data.source_vmid))
    if pve_resource.get("template") == 1:
        raise BadRequestError(
            t("template.sourceAlreadyPveTemplate", vmid=data.source_vmid)
        )
    resource_type = "lxc" if pve_resource.get("type") == "lxc" else "qemu"
    node = str(pve_resource["node"])

    if data.requires_gpu and resource_type == "lxc":
        raise BadRequestError(t("template.lxcGpuUnsupported"))

    # 母機若是平台管理的資源，僅擁有者或 admin 能轉換（轉換後原 VM 消失）；
    # 未登記在平台的 pool 內 VM（孤兒、基礎設施 VM）也只有 admin 能轉換，
    # 與 check_resource_ownership 對未登記 VMID 的處理一致。
    owned = session.get(Resource, data.source_vmid)
    if owned is None and not is_admin(user):
        raise PermissionDeniedError(
            t("template.sourceVmNotRegistered", vmid=data.source_vmid)
        )
    if owned is not None and owned.user_id != user.id and not is_admin(user):
        raise PermissionDeniedError(
            t("template.sourceVmBelongsToOther", vmid=data.source_vmid)
        )
    _require_not_class_machine(user, owned, data.source_vmid)
    _require_not_live_quick_practice_machine(session, owned, data.source_vmid)
    _reject_update_temp_vm(session, owned, data.source_vmid)

    _lock_against_gpu_apply(session, data.source_vmid)
    _recheck_source_not_in_trash_after_lock(session, data.source_vmid)
    _reject_held_machine(session, user, data.source_vmid)
    _reject_open_mining_incident(session, data.source_vmid)
    # create_template 的 commit 才放掉上面那把交易鎖：在那之前不可以 commit
    return template_repo.create_template(
        session=session,
        pve_vmid=data.source_vmid,
        name=data.name,
        description=data.description,
        owner_id=user.id,
        node=node,
        resource_type=resource_type,
        visibility=data.visibility,
        default_cores=data.default_cores,
        default_memory=data.default_memory,
        requires_gpu=data.requires_gpu,
        source_vmid=data.source_vmid,
    )


def _convert_payload(template: VMTemplate) -> dict[str, Any]:
    """TASK_CONVERT 任務的 payload（入列與「已轉換」補記錄共用）。"""
    return {
        "template_id": str(template.id),
        "pve_vmid": template.pve_vmid,
        "resource_type": template.resource_type,
        "node": template.node,
    }


def _public_for(template: VMTemplate, viewer: User) -> VMTemplatePublic:
    """``_to_public`` 的 threadpool 包裝：讀取過期的屬性會發 DB 查詢，不能在 loop 上做。"""
    return _to_public(template, viewer=viewer)


def _mark_convert_enqueue_failed(
    session: Session, template: VMTemplate, exc: Exception
) -> None:
    """入列失敗時把範本標成 failed（同步 DB 寫入，在 threadpool 執行）。"""
    template.status = VMTemplateStatus.failed
    template.error_message = f"無法啟動轉換任務: {exc}"[:1000]
    template_repo.touch(session=session, template=template)


def _convert_enqueue_args(
    user: User, template: VMTemplate
) -> tuple[dict[str, Any], uuid.UUID, uuid.UUID]:
    """在 threadpool 內組 payload 並取出入列要用的 id（準備階段可能已 commit）。"""
    return _convert_payload(template), user.id, template.id


async def _enqueue_convert(
    *, session: Session, user: User, template: VMTemplate
) -> TaskRecord:
    """把轉換任務入列；入列失敗時把範本標成 failed 再把例外往外丟。"""
    payload, user_id, template_id = await run_in_threadpool(
        _convert_enqueue_args, user, template
    )
    try:
        return await enqueue_task(
            session=session,
            task_type=TASK_CONVERT,
            user_id=user_id,
            template_id=template_id,
            payload=payload,
        )
    except Exception as exc:
        await run_in_threadpool(_mark_convert_enqueue_failed, session, template, exc)
        raise


async def retry_template_conversion(
    *,
    session: Session,
    user: User,
    template_id: uuid.UUID,
) -> tuple[VMTemplatePublic, TaskRecord]:
    template, finished = await run_in_threadpool(
        _prepare_retry, session, user, template_id
    )
    if finished is not None:
        public = await run_in_threadpool(_public_for, template, user)
        return public, finished
    record = await _enqueue_convert(session=session, user=user, template=template)
    public = await run_in_threadpool(_public_for, template, user)
    return public, record


def _prepare_retry(
    session: Session, user: User, template_id: uuid.UUID
) -> tuple[VMTemplate, TaskRecord | None]:
    """retry_template_conversion 的同步部分（DB 與 PVE 查詢）。

    回傳 ``(template, record)``：PVE 上已是範本時直接補一筆成功的任務紀錄
    （record 不為 None，不必入列）；否則 record 為 None，由呼叫端入列轉換。
    """
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    _reconcile_failed_template_tasks(session, [template])
    if template.status != VMTemplateStatus.failed:
        raise ConflictError(t("template.retryOnlyFailed"))
    # 回收桶裡的母機不能重試成範本（與 create_template 一樣，先擋再找 PVE）
    _require_source_not_in_trash(session, template.pve_vmid)

    try:
        pve_resource = proxmox_ops.find_resource(template.pve_vmid)
    except NotFoundError:
        raise NotFoundError(t("template.sourceVmGone", vmid=template.pve_vmid))
    # 失敗的範本會保留 pve_vmid；母機若已被刪除，PVE 會把這個 VMID 發給
    # 下一台新機器。重試前必須跟 create_template 一樣確認這個 VMID 上的
    # 機器仍歸呼叫者，否則會把別人的機器轉成範本（連同刪掉對方的
    # Resource、IP 與 NAT 規則）。
    owned = session.get(Resource, template.pve_vmid)
    if not is_admin(user) and owned is not None and owned.user_id != user.id:
        raise PermissionDeniedError(
            t("template.sourceVmBelongsToOther", vmid=template.pve_vmid)
        )
    _require_not_class_machine(user, owned, template.pve_vmid)
    _require_not_live_quick_practice_machine(session, owned, template.pve_vmid)
    _reject_update_temp_vm(session, owned, template.pve_vmid)
    if pve_resource.get("template") == 1:
        # 已轉成 PVE 範本（轉換成功但收尾失敗，或更新循環收尾失敗）：
        # 轉換成功時母機的 Resource 已移除，因此這裡只擋「屬於別人」
        template.status = VMTemplateStatus.ready
        template.error_message = None
        # 範本開不了機、問不到 guest，只能看 PVE 設定有沒有 cloud-init 碟
        password_settable = _detect_password_settable(
            str(pve_resource["node"]),
            template.pve_vmid,
            "lxc" if pve_resource.get("type") == "lxc" else "qemu",
            None,
        )
        if password_settable is not None:
            template.password_settable = password_settable
        template_repo.touch(session=session, template=template)
        record = task_record_repo.create_task_record(
            session=session,
            task_type=TASK_CONVERT,
            user_id=user.id,
            template_id=template.id,
            payload=_convert_payload(template),
        )
        task_record_repo.mark_task_finished(
            session=session,
            task_id=record.id,
            status=TaskRecordStatus.succeeded,
            result={"vmid": template.pve_vmid, "already_converted": True},
            resource_vmid=template.pve_vmid,
        )
        return template, session.get(TaskRecord, record.id) or record

    # 還沒轉成範本：與 create_template 相同，未登記在平台的 VM 只有 admin 能轉
    if owned is None and not is_admin(user):
        raise PermissionDeniedError(
            t("template.sourceVmNotRegistered", vmid=template.pve_vmid)
        )

    _lock_against_gpu_apply(session, template.pve_vmid)
    _recheck_source_not_in_trash_after_lock(session, template.pve_vmid)
    _reject_held_machine(session, user, template.pve_vmid)
    _reject_open_mining_incident(session, template.pve_vmid)
    # touch 的 commit 才放掉上面那把交易鎖：在那之前不可以 commit
    template.node = str(pve_resource["node"])
    template.resource_type = "lxc" if pve_resource.get("type") == "lxc" else "qemu"
    template.status = VMTemplateStatus.creating
    template.error_message = None
    template_repo.touch(session=session, template=template)
    return template, None


# ---------------------------------------------------------------------------
# 更新 metadata / 可見範圍
# ---------------------------------------------------------------------------

_NON_NULLABLE_UPDATE_FIELDS = (
    "name",
    "visibility",
    "requires_gpu",
)


def update_template(
    *,
    session: Session,
    user: User,
    template_id: uuid.UUID,
    data: VMTemplateUpdate,
) -> VMTemplatePublic:
    template = get_or_404(session, template_id)
    _require_owner(user, template)

    updates: dict[str, Any] = data.model_dump(exclude_unset=True)
    # schema 的欄位全是 Optional（PATCH 語意），但這幾個欄位在 DB 是 NOT NULL：
    # 明確送 null 要回 400，不能寫進去後在 commit 時炸成 500
    for field in _NON_NULLABLE_UPDATE_FIELDS:
        if field in updates and updates[field] is None:
            raise BadRequestError(t("template.fieldCannotBeNull", field=field))
    for field, value in updates.items():
        setattr(template, field, value)
    if template.requires_gpu and template.resource_type == "lxc":
        raise BadRequestError(t("template.lxcGpuUnsupported"))
    template_repo.touch(session=session, template=template)
    return _to_public(template, viewer=user)


# ---------------------------------------------------------------------------
# 附件（使用手冊）
# ---------------------------------------------------------------------------


def _template_attachments(
    session: Session, template_id: uuid.UUID, *, include_trashed: bool = False
) -> list[TemplateAttachment]:
    """範本的附件。``include_trashed=True`` 連資源回收桶裡的也拿（刪範本時要一起清）。"""
    statement = (
        select(TemplateAttachment)
        .where(TemplateAttachment.template_id == template_id)
        .order_by(col(TemplateAttachment.created_at).asc())
    )
    if include_trashed:
        statement = with_trashed(statement)
    return list(session.exec(statement).all())


def list_attachments(
    *, session: Session, user: User, template_id: uuid.UUID
) -> list[TemplateAttachment]:
    template = get_or_404(session, template_id)
    require_view(session, user, template)
    return _template_attachments(session, template.id)


def _template_from_update_history(
    session: Session, *, source_vmid: int, resource_created_at: datetime
) -> tuple[bool, VMTemplate | None]:
    """範本更新過後，依更新任務紀錄把舊 VMID 反查回同一列範本。

    更新循環會把 ``VMTemplate.pve_vmid`` 換成新 VMID，克隆機的
    ``Resource.template_id`` 仍是克隆當時的舊 VMID，單純以 pve_vmid 反查
    會落空（舊 VMID 被重用時還可能對到別的範本）。更新任務的 payload
    記了 ``old_pve_vmid`` 與範本列的 ``template_id``（UUID），取機器建立
    之後第一筆舊 VMID 相符、且確實換過 VMID（狀態 succeeded）的更新任務
    即可對回同一列範本，不看它現在的 pve_vmid。回傳 ``(found, template)``：
    ``found`` 為 False 表示沒有這種紀錄，呼叫端才可退回以 pve_vmid 直接查；
    ``found`` 為 True 但 template 為 None 表示紀錄指向的範本已刪除或不在
    了，不可再退回直接查。
    """
    records = session.exec(
        select(TaskRecord)
        .where(
            TaskRecord.task_type == TASK_UPDATE_CONVERT,
            TaskRecord.status == TaskRecordStatus.succeeded,
            TaskRecord.template_id.is_not(None),
            col(TaskRecord.created_at) > resource_created_at,
        )
        .order_by(col(TaskRecord.created_at).asc())
    ).all()
    for record in records:
        if (record.payload or {}).get("old_pve_vmid") != source_vmid:
            continue
        if record.template_id is None:
            continue
        template = session.get(VMTemplate, record.template_id)
        if template is None or template.status == VMTemplateStatus.deleted:
            return True, None
        return True, template
    return False, None


def get_manual_for_cloned_resource(
    *, session: Session, vmid: int
) -> tuple[VMTemplate | None, list[TemplateAttachment]]:
    """克隆機來源範本的手冊（依 Resource.template_id = 範本 pve_vmid 反查）。

    權限由呼叫端以資源擁有權驗證；刻意不檢查範本可見範圍——
    範本事後轉私人，已克隆機的擁有者仍應拿得到手冊。範本更新過、pve_vmid
    已換掉時改依更新任務紀錄反查（見 ``_template_from_update_history``）。
    """
    resource = session.get(Resource, vmid)
    if resource is None or not resource.template_id:
        return None, []
    # 先查更新歷史：範本更新過後 pve_vmid 已換掉，舊 VMID 被重用時直接查
    # 會對到別的範本（即使那筆範本比機器還早建立）。只有完全沒有換版紀錄
    # 時才退回以 pve_vmid 直接查，並保留建立時間檢查擋掉後來的範本。
    resource_created = getattr(resource, "created_at", None)
    if resource_created is not None:
        found, template = _template_from_update_history(
            session,
            source_vmid=resource.template_id,
            resource_created_at=resource_created,
        )
        if found:
            if template is None:
                return None, []
            return template, _template_attachments(session, template.id)
    template = template_repo.get_template_by_pve_vmid(
        session=session, pve_vmid=resource.template_id
    )
    template_created = getattr(template, "created_at", None)
    if (
        template is not None
        and template_created is not None
        and resource_created is not None
        and template_created > resource_created
    ):
        return None, []
    if template is None:
        return None, []
    return template, _template_attachments(session, template.id)


def get_manual_attachment_for_cloned_resource(
    *, session: Session, vmid: int, attachment_id: uuid.UUID
) -> tuple[Path, TemplateAttachment]:
    template, attachments = get_manual_for_cloned_resource(session=session, vmid=vmid)
    if template is None:
        raise NotFoundError(t("template.manualNotFound"))
    attachment = next((a for a in attachments if a.id == attachment_id), None)
    if attachment is None:
        raise NotFoundError(t("template.attachmentNotFound"))
    path = template_files.attachment_path(template.id, attachment.id)
    if path is None:
        raise NotFoundError(t("template.attachmentFileMissing"))
    return path, attachment


def add_attachment(
    *,
    session: Session,
    user: User,
    template_id: uuid.UUID,
    filename: str,
    content_type: str | None,
    data: bytes,
) -> TemplateAttachment:
    template = get_or_404(session, template_id)
    _require_owner(user, template)

    # 去掉路徑片段與控制字元（CR/LF 等），避免下載時的 Content-Disposition 被污染
    safe_name = "".join(
        ch for ch in Path(filename or "").name if ch.isprintable()
    ).strip()
    if not safe_name:
        raise BadRequestError(t("template.filenameRequired"))
    ext = Path(safe_name).suffix.lower()
    if ext not in template_files.ATTACHMENT_ALLOWED_EXTENSIONS:
        allowed = "、".join(sorted(template_files.ATTACHMENT_ALLOWED_EXTENSIONS))
        raise BadRequestError(
            t(
                "template.attachmentTypeUnsupported",
                ext=ext or t("template.noExtension"),
                allowed=allowed,
            )
        )
    if len(data) > template_files.ATTACHMENT_MAX_BYTES:
        raise BadRequestError(t("template.attachmentTooLarge"))
    # 數量上限要算回收桶裡的檔案：刪除只是 mark_trashed，實體檔還留 30 天，
    # 只算看得見的列可以反覆刪掉再上傳，磁碟用量不受上限約束
    existing = _template_attachments(
        session, template.id, include_trashed=True
    )
    if len(existing) >= template_files.ATTACHMENT_MAX_COUNT:
        raise BadRequestError(
            t(
                "template.attachmentLimitReachedWithTrash",
                limit=template_files.ATTACHMENT_MAX_COUNT,
            )
        )

    # content_type 是上傳端自稱的值，欄位上限 100 字：截斷而不是讓 commit
    # 在 PostgreSQL 寫入時失敗（檔案已寫、沒有資料列指向它）
    normalized_content_type = (content_type or "").strip()[:100] or None
    attachment = TemplateAttachment(
        template_id=template.id,
        filename=safe_name[:255],
        content_type=normalized_content_type,
        size_bytes=len(data),
    )
    template_files.save_attachment(template.id, attachment.id, data)
    try:
        session.add(attachment)
        session.commit()
    except Exception:
        # 寫檔成功但資料列沒寫進去時，剛寫的檔案會變成沒有資料列指向的
        # 孤兒檔：rollback 後刪掉檔案再把例外往外拋
        session.rollback()
        template_files.delete_attachment(template.id, attachment.id)
        raise
    session.refresh(attachment)
    return attachment


def get_attachment_for_download(
    *,
    session: Session,
    user: User,
    template_id: uuid.UUID,
    attachment_id: uuid.UUID,
) -> tuple[Path, TemplateAttachment]:
    template = get_or_404(session, template_id)
    require_view(session, user, template)
    attachment = session.get(TemplateAttachment, attachment_id)
    if attachment is None or attachment.template_id != template.id:
        raise NotFoundError(t("template.attachmentNotFound"))
    path = template_files.attachment_path(template.id, attachment.id)
    if path is None:
        raise NotFoundError(t("template.attachmentFileMissing"))
    return path, attachment


def remove_attachment(
    *,
    session: Session,
    user: User,
    template_id: uuid.UUID,
    attachment_id: uuid.UUID,
) -> None:
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    attachment = session.get(TemplateAttachment, attachment_id)
    if attachment is None or attachment.template_id != template.id:
        raise NotFoundError(t("template.attachmentNotFound"))
    # 移到資源回收桶：紀錄與檔案都留著，30 天內可以還原
    mark_trashed(attachment, actor_id=user.id)
    session.add(attachment)
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.recycle_bin_trash,
        details=(
            f"Moved template attachment {attachment.filename} "
            f"(template {template.name}) to the recycle bin"
        ),
        commit=False,
    )
    session.commit()


def ensure_attachment_restorable(
    session: Session, attachment: TemplateAttachment
) -> None:
    """還原附件前的檢查：範本還在、附件數沒有超過上限。"""
    template = get_with_trashed(session, VMTemplate, attachment.template_id)
    if template is None or template.status == VMTemplateStatus.deleted:
        raise NotFoundError(t("template.notFound"))
    if (
        len(_template_attachments(session, attachment.template_id))
        >= template_files.ATTACHMENT_MAX_COUNT
    ):
        raise BadRequestError(
            t(
                "template.attachmentLimitReached",
                limit=template_files.ATTACHMENT_MAX_COUNT,
            )
        )


def purge_attachment(session: Session, attachment: TemplateAttachment) -> None:
    """真正刪除附件：紀錄與檔案（回收桶的永久刪除與到期清除）。"""
    template_id, attachment_id = attachment.template_id, attachment.id
    session.delete(attachment)
    session.commit()
    template_files.delete_attachment(template_id, attachment_id)


# ---------------------------------------------------------------------------
# 刪除（先擋子機）
# ---------------------------------------------------------------------------


def _clone_children_vmids(session: Session, pve_vmid: int) -> list[int]:
    # 資源回收桶裡的子機也算：它們還在 PVE 上，linked clone 的磁碟仍掛在範本上
    stmt = with_trashed(select(Resource.vmid).where(Resource.template_id == pve_vmid))
    return list(session.exec(stmt).all())


def _open_request_count(session: Session, pve_vmid: int) -> int:
    """指定這個範本、但還沒開出機器的申請單數（pending / approved）。

    只擋未開通的：已經有 vmid 的申請單其實是「已克隆的機器」，由
    ``_clone_children_vmids`` 負責。範本被刪掉後這些申請單一開通就會直接
    失敗（PVE 上找不到來源），使用者只會看到莫名其妙的建立錯誤。
    """
    count = session.exec(
        select(sa_func.count())
        .select_from(VMRequest)
        .where(
            VMRequest.template_id == pve_vmid,
            col(VMRequest.status).in_(
                [VMRequestStatus.pending, VMRequestStatus.approved]
            ),
            col(VMRequest.vmid).is_(None),
        )
    ).one()
    return int(count or 0)


def _open_batch_job_count(session: Session, template_id: uuid.UUID) -> int:
    """引用這個範本、且還沒跑完的批量建立工作數（待審／已審未跑／執行中）。

    先用狀態縮小範圍再逐筆比對（未結束的 job 數量很小）。
    """
    jobs = session.exec(
        select(BatchProvisionJob).where(
            col(BatchProvisionJob.status).in_(
                [
                    BatchProvisionJobStatus.pending_review,
                    BatchProvisionJobStatus.approved,
                    BatchProvisionJobStatus.pending,
                    BatchProvisionJobStatus.running,
                ]
            )
        )
    ).all()
    wanted = str(template_id)
    count = 0
    for job in jobs:
        params = batch_provision_repo.job_params(job)
        if str(params.get("vm_template_id") or "") == wanted:
            count += 1
    return count


def _has_active_task(
    session: Session, template_id: uuid.UUID, task_types: tuple[str, ...]
) -> bool:
    """這個範本是否已有指定種類、排隊中或執行中的背景任務。"""
    return (
        session.exec(
            select(TaskRecord).where(
                TaskRecord.template_id == template_id,
                col(TaskRecord.task_type).in_(task_types),
                col(TaskRecord.status).in_(
                    [TaskRecordStatus.queued, TaskRecordStatus.running]
                ),
            )
        ).first()
        is not None
    )


def _ensure_no_active_update_task(session: Session, template: VMTemplate) -> None:
    """更新循環的開始／完成／取消不能在另一個更新任務還沒結束時再入列。"""
    if _has_active_task(session, template.id, _UPDATE_TASK_TYPES):
        raise ConflictError(t("template.updateTaskRunning"))


def _environments_referencing(session: Session, template: VMTemplate) -> list[str]:
    """引用這個母範本的教學環境名稱（不分版本狀態，草稿也算）。

    已發布的環境會在學生按下啟動時才用到來源範本，所以刪除前必須先盤點；
    草稿一樣要算，否則教師之後發布時會拿到空的來源。

    引用有兩種寫法：節點選這個範本（``source_template_id``），或節點用「自訂來源」
    直接填母機的 VMID（``custom_image_ref``，只有虛擬機這樣填）。兩種都要算，
    不然後者引用的範本照樣刪得掉，環境之後建機才發現來源不見了。
    """
    # 資源回收桶裡的環境也算：還原之後它仍然要用這個範本
    rows = session.exec(
        with_trashed(
            select(CourseEnvironment.name)
            .join(
                CourseEnvironmentVersion,
                col(CourseEnvironmentVersion.environment_id)
                == col(CourseEnvironment.id),
            )
            .join(
                CourseEnvironmentNode,
                col(CourseEnvironmentNode.version_id)
                == col(CourseEnvironmentVersion.id),
            )
            .where(
                or_(
                    col(CourseEnvironmentNode.source_template_id) == template.id,
                    and_(
                        col(CourseEnvironmentNode.source_type) == "custom",
                        col(CourseEnvironmentNode.resource_type) == "qemu",
                        col(CourseEnvironmentNode.custom_image_ref)
                        == str(template.pve_vmid),
                    ),
                )
            )
            .distinct()
        )
    ).all()
    return [str(name) for name in rows]


def delete_template(*, session: Session, user: User, template_id: uuid.UUID) -> None:
    """使用者刪除範本：檢查過後移到資源回收桶。

    母機照舊留在 PVE 上（關機、受保護），範本從平台各處消失；30 天內可以還原，
    永久刪除（``purge_template``）才真的排進 PVE 的刪除工作。
    """
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    _ensure_deletable(session, template)
    mark_trashed(template, actor_id=user.id)
    session.add(template)
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.recycle_bin_trash,
        details=(
            f"Moved template {template.name} (VMID {template.pve_vmid}) "
            "to the recycle bin"
        ),
        commit=False,
    )
    session.commit()


def purge_template(
    *, session: Session, template: VMTemplate, actor_id: uuid.UUID | None
) -> TaskRecord | None:
    """真正刪除範本（回收桶的永久刪除與到期清除）：排進 PVE 的刪除工作。

    範本留在回收桶裡直到刪除工作成功：等待期間它對平台各處都隱形，
    不會以 ready 重新公開給克隆、申請或更新循環。刪除失敗時工作
    會把範本移出回收桶、帶著錯誤訊息回到範本清單，不會卡在看不到的狀態。
    ``actor_id`` 是 None（到期清除）時工作記在擁有者名下。
    從同步的呼叫端（路由的 threadpool、排程的執行緒）呼叫。
    """
    if template.status == VMTemplateStatus.deleted:
        # 已結案的舊列沒有可刪的母機：只拿掉回收桶標記，不再入列 PVE 刪除，
        # 否則舊的 pve_vmid 若已被新範本接走，會刪到新範本的母機。
        clear_trashed(template)
        session.add(template)
        session.commit()
        return None
    _ensure_deletable(session, template)
    if _has_active_task(session, template.id, (TASK_DELETE,)):
        raise ConflictError(t("template.deleteInProgress"))
    record = enqueue_task_sync(
        session=session,
        task_type=TASK_DELETE,
        user_id=actor_id or template.owner_id,
        template_id=template.id,
        job_id=f"template_delete:{template.id}",
        payload={
            "template_id": str(template.id),
            "pve_vmid": template.pve_vmid,
            "resource_type": template.resource_type,
            "node": template.node,
        },
    )
    if record is None:
        # 固定 job_id 被去重：已有同一範本的刪除工作在排隊或執行中
        raise ConflictError(t("template.deleteInProgress"))
    return record


def _ensure_deletable(session: Session, template: VMTemplate) -> None:
    """範本能不能刪：建立中、更新中、仍被子機／申請／批量／環境引用都不行。"""
    if template.status == VMTemplateStatus.creating:
        raise ConflictError(t("template.creatingInProgress"))
    if template.status == VMTemplateStatus.updating:
        raise ConflictError(t("template.updateCycleInProgress"))

    children = _clone_children_vmids(session, template.pve_vmid)
    if children:
        raise ConflictError(
            t(
                "template.hasClonedVms",
                vmids=", ".join(str(v) for v in sorted(children)),
            )
        )

    open_requests = _open_request_count(session, template.pve_vmid)
    if open_requests:
        raise ConflictError(t("template.hasOpenRequests", count=open_requests))

    open_batch_jobs = _open_batch_job_count(session, template.id)
    if open_batch_jobs:
        raise ConflictError(t("template.referencedByBatchJobs", count=open_batch_jobs))

    environments = _environments_referencing(session, template)
    if environments:
        shown = "、".join(environments[:3])
        more = (
            t("template.referencedByEnvironmentsMore", count=len(environments))
            if len(environments) > 3
            else ""
        )
        raise ConflictError(
            t("template.referencedByEnvironments", shown=shown, more=more)
        )


# ---------------------------------------------------------------------------
# 更新循環：Clone → Modify → Convert
# ---------------------------------------------------------------------------

# 暫存母機登記成擁有者 Resource 時用的 environment_type（見 run_update_clone_task）
UPDATE_TEMP_ENVIRONMENT_TYPE = "範本更新母機"


def _update_temp_vm_name(pve_vmid: int) -> str:
    return f"tpl-{pve_vmid}-edit"


def _is_own_temp_resource(
    resource: Resource | None, owner_id: uuid.UUID | None
) -> bool:
    return (
        resource is not None
        and owner_id is not None
        and resource.user_id == owner_id
        and resource.environment_type == UPDATE_TEMP_ENVIRONMENT_TYPE
    )


def _is_update_temp_vm(
    session: Session,
    *,
    owner_id: uuid.UUID | None,
    pve_vmid: int,
    temp_vmid: int,
) -> bool:
    """temp_vmid 目前是否仍是這次更新循環克隆出來的暫存母機。

    暫存母機是擁有者的一般 Resource，可以在資源頁刪掉；刪掉後 PVE 會把
    同一個 VMID 發給下一台新機器（例如學生的機器）。完成／取消更新前
    一律重新確認，否則會把別人的機器轉成範本或整台刪除。

    - 平台紀錄：Resource 必須是範本擁有者的「範本更新母機」；範本沒有
      擁有者時（clone 當下不會登記 Resource），這個 VMID 不得有任何
      Resource 紀錄。
    - PVE 端：機器仍在、不是範本，且名稱是 clone 時取的 ``tpl-<vmid>-edit``。
    """
    if temp_vmid == pve_vmid:
        return False
    resource = session.get(Resource, temp_vmid)
    if owner_id is not None:
        if not _is_own_temp_resource(resource, owner_id):
            return False
    elif resource is not None:
        return False
    try:
        # 嚴格查詢：連線列不出清單時拋 ProxmoxConnectionUnavailableError
        # 往外傳（不可把「答不出來」當成「已不存在」，否則會刪掉平台
        # 紀錄卻把機器留在 PVE）；呼叫端失敗後範本留在 updating 可重試
        pve_resource = proxmox_ops.find_resource(temp_vmid, strict=True)
    except NotFoundError:
        return False
    if pve_resource.get("template") == 1:
        return False
    return str(pve_resource.get("name") or "") == _update_temp_vm_name(pve_vmid)


def _update_clone_enqueue_args(
    user: User, template: VMTemplate
) -> tuple[uuid.UUID, uuid.UUID, str, dict[str, Any]]:
    """在 threadpool 內取出入列要用的 id、job id 與 payload（準備階段已 commit）。"""
    return user.id, template.id, f"template_update_clone:{template.id}", {
        "template_id": str(template.id),
        "pve_vmid": template.pve_vmid,
        "resource_type": template.resource_type,
        "node": template.node,
        "name": template.name,
    }


async def start_update_cycle(
    *, session: Session, user: User, template_id: uuid.UUID
) -> TaskRecord:
    """克隆出暫存母機供修改；成功後 template.source_vmid 指向暫存機。"""
    template = await run_in_threadpool(
        _prepare_update_start, session, user, template_id
    )
    user_id, template_id_value, job_id, payload = await run_in_threadpool(
        _update_clone_enqueue_args, user, template
    )
    record = await enqueue_task(
        session=session,
        task_type=TASK_UPDATE_CLONE,
        user_id=user_id,
        template_id=template_id_value,
        job_id=job_id,
        payload=payload,
    )
    if record is None:
        raise ConflictError(t("template.updateTaskRunning"))
    return record


def _prepare_update_start(
    session: Session, user: User, template_id: uuid.UUID
) -> VMTemplate:
    """start_update_cycle 的同步部分：校驗後把範本標成 updating。"""
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    if template.status != VMTemplateStatus.ready:
        raise ConflictError(
            t("template.mustBeReadyForUpdate", status=describe_template_status(template.status))
        )
    _ensure_no_active_update_task(session, template)
    # 變成 updating 之後，批次建機的每一台都要範本是 ready 才克隆得下去；
    # 有未結束的批量工作時先擋下（比照刪除流程），免得剩下的機器全部失敗
    open_batch_jobs = _open_batch_job_count(session, template.id)
    if open_batch_jobs:
        raise ConflictError(
            t("template.updateBlockedByBatchJobs", count=open_batch_jobs)
        )

    template.status = VMTemplateStatus.updating
    # 更新循環中 source_vmid 只指向這一輪的暫存母機，克隆完成才寫入；
    # 先清掉舊值，_register_update_clone 才分得出這輪是不是已經有暫存母機
    template.source_vmid = None
    template_repo.touch(session=session, template=template)
    return template


def _update_convert_enqueue_args(
    user: User, template: VMTemplate, temp_vmid: int
) -> tuple[uuid.UUID, uuid.UUID, str, dict[str, Any]]:
    """在 threadpool 內取出入列要用的 id、job id 與 payload（準備階段已 commit）。"""
    return user.id, template.id, f"template_update_convert:{template.id}", {
        "template_id": str(template.id),
        "old_pve_vmid": template.pve_vmid,
        "temp_vmid": temp_vmid,
        "resource_type": template.resource_type,
        "node": template.node,
    }


async def finish_update_cycle(
    *, session: Session, user: User, template_id: uuid.UUID
) -> TaskRecord:
    """把修改完的暫存機轉為新版範本並汰換舊版。"""
    template, temp_vmid = await run_in_threadpool(
        _prepare_update_finish, session, user, template_id
    )
    user_id, template_id_value, job_id, payload = await run_in_threadpool(
        _update_convert_enqueue_args, user, template, temp_vmid
    )
    record = await enqueue_task(
        session=session,
        task_type=TASK_UPDATE_CONVERT,
        user_id=user_id,
        template_id=template_id_value,
        job_id=job_id,
        payload=payload,
    )
    if record is None:
        raise ConflictError(t("template.updateTaskRunning"))
    return record


def _prepare_update_finish(
    session: Session, user: User, template_id: uuid.UUID
) -> tuple[VMTemplate, int]:
    """finish_update_cycle 的同步校驗（含向 PVE 確認暫存母機仍是這次克隆的）。"""
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    if template.status != VMTemplateStatus.updating:
        raise ConflictError(t("template.notInUpdateCycle"))
    _ensure_no_active_update_task(session, template)
    temp_vmid = template.source_vmid
    if temp_vmid is None or temp_vmid == template.pve_vmid:
        raise ConflictError(t("template.updateCloneNotReady"))
    if not _is_update_temp_vm(
        session,
        owner_id=template.owner_id,
        pve_vmid=template.pve_vmid,
        temp_vmid=temp_vmid,
    ):
        raise ConflictError(t("template.updateCloneMismatch", vmid=temp_vmid))
    # 暫存母機平常可以開機使用，一樣會被偵測；完成更新走的是同一段轉換流程
    _reject_held_machine(session, user, temp_vmid)
    _clear_retry_error(session, template)
    # 暫存母機雖然登記成一般 Resource，但更新循環期間重置／備份／還原的
    # 入列都會被 ``reset_service._has_active_template_conversion`` 擋下；
    # 這裡仍在與轉換共用的交易鎖內查一次已入列的任務，擋下時先 rollback
    # 放鎖（檢查放最後，鎖拿到後不可以再 commit，免得放鎖後才入列）。
    reset_service._lock_reset_enqueue(session, temp_vmid)
    from app.services.resource import backup_service

    if backup_service._has_active_machine_task(session, temp_vmid):
        session.rollback()
        raise ConflictError(t("template.machineTaskRunning"))
    return template, temp_vmid


def _clear_retry_error(session: Session, template: VMTemplate) -> None:
    """重試收尾前清掉上一次失敗的訊息，免得與這次的進度混在一起。"""
    if template.error_message:
        template.error_message = None
        template_repo.touch(session=session, template=template)


def _update_cancel_enqueue_args(
    user: User, template: VMTemplate
) -> tuple[uuid.UUID, uuid.UUID, str, dict[str, Any]]:
    """在 threadpool 內取出入列要用的 id、job id 與 payload（準備階段可能已 commit）。"""
    return user.id, template.id, f"template_update_cancel:{template.id}", {
        "template_id": str(template.id),
        "temp_vmid": template.source_vmid,
        "pve_vmid": template.pve_vmid,
        "resource_type": template.resource_type,
        "node": template.node,
    }


async def cancel_update_cycle(
    *, session: Session, user: User, template_id: uuid.UUID
) -> TaskRecord:
    template = await run_in_threadpool(
        _prepare_update_cancel, session, user, template_id
    )
    user_id, template_id_value, job_id, payload = await run_in_threadpool(
        _update_cancel_enqueue_args, user, template
    )
    record = await enqueue_task(
        session=session,
        task_type=TASK_UPDATE_CANCEL,
        user_id=user_id,
        template_id=template_id_value,
        job_id=job_id,
        payload=payload,
    )
    if record is None:
        raise ConflictError(t("template.updateTaskRunning"))
    return record


def _prepare_update_cancel(
    session: Session, user: User, template_id: uuid.UUID
) -> VMTemplate:
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    if template.status != VMTemplateStatus.updating:
        raise ConflictError(t("template.notInUpdateCycle"))
    _ensure_no_active_update_task(session, template)
    _clear_retry_error(session, template)
    return template


# ---------------------------------------------------------------------------
# 背景任務執行（worker 端；tasks.py handler 以 to_thread 呼叫，全部同步）
# ---------------------------------------------------------------------------

_SHUTDOWN_TIMEOUT_SECONDS = 180
_STOP_TIMEOUT_SECONDS = 60
_POLL_INTERVAL_SECONDS = 5


def _as_resource_type(raw: Any) -> proxmox_ops.ResourceType:
    return "lxc" if raw == "lxc" else "qemu"


def _wait_until_stopped(
    node: str, vmid: int, resource_type: proxmox_ops.ResourceType, timeout: float
) -> bool:
    """輪詢到 stopped 或逾時。

    單次狀態查詢失敗（PVE API 短暫不通）只記錄並繼續輪詢，不中斷整個
    convert／update 任務，也不可當成已停止（與 resource_service 的刪除前
    關機、spec_change_service 的套用前關機一致）。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = proxmox_ops.get_status(node, vmid, resource_type)
        except Exception as exc:
            logger.warning(
                "Status poll failed for %s %s while waiting for stop: %s",
                resource_type,
                vmid,
                exc,
            )
        else:
            if status.get("status") == "stopped":
                return True
        time.sleep(_POLL_INTERVAL_SECONDS)
    return False


def _ensure_stopped(
    node: str, vmid: int, resource_type: proxmox_ops.ResourceType
) -> None:
    """優雅關機，逾時強制斷電；仍停不下來就放棄（convert/delete 都要求 stopped）。

    呼叫端都在操作租約內執行，``control("shutdown")`` 會等 PVE 關機任務
    結束：客體不理 ACPI 時任務以非 OK 結束（``PveTaskFailedError``，任務已
    確定結束），要先查一次狀態、還沒停就走強制 ``stop``；任務等待逾時
    （``TimeoutError``，任務可能還在跑）則只再等它停下，不送強制 ``stop``。
    其他例外照舊往上拋。
    """
    status = proxmox_ops.get_status(node, vmid, resource_type)
    if status.get("status") == "stopped":
        return
    try:
        proxmox_ops.control(node, vmid, resource_type, "shutdown")
    except PveTaskFailedError as exc:
        logger.warning(
            "Graceful shutdown task of %s %s ended with failure (%s); "
            "checking status before forcing stop",
            resource_type,
            vmid,
            exc,
        )
    except TimeoutError as exc:
        logger.warning(
            "Graceful shutdown of %s %s timed out while waiting for the task "
            "(%s); waiting for it to stop",
            resource_type,
            vmid,
            exc,
        )
        if _wait_until_stopped(
            node, vmid, resource_type, _SHUTDOWN_TIMEOUT_SECONDS
        ):
            return
        raise RuntimeError(f"VM {vmid} 無法停止") from exc
    if _wait_until_stopped(node, vmid, resource_type, _SHUTDOWN_TIMEOUT_SECONDS):
        return
    proxmox_ops.control(node, vmid, resource_type, "stop")
    if not _wait_until_stopped(node, vmid, resource_type, _STOP_TIMEOUT_SECONDS):
        raise RuntimeError(f"VM {vmid} 無法停止")


# cloud-init clean 讓克隆機首次開機重跑 first-boot 模組；host key 只在
# guest 有 cloud-init 時才刪（否則克隆機 sshd 會因缺 host key 起不來）。
# machine-id 清空後 systemd 會在下次開機自動重生，避免全班克隆機共用同一組。
_CLOUD_INIT_RESET_SCRIPT = (
    "if command -v cloud-init >/dev/null 2>&1; then "
    "cloud-init clean --logs || true; "
    "rm -f /etc/ssh/ssh_host_*; "
    "fi; "
    "truncate -s 0 /etc/machine-id 2>/dev/null || true; "
    "rm -f /var/lib/dbus/machine-id 2>/dev/null || true"
)

# Windows 對應：刪整個 Cloudbase-Init registry key（含 per-instance plugin
# 執行紀錄與 unattend 狀態），克隆機首次開機重跑全部 plugin；OpenSSH host
# key 一併清掉（Win32-OpenSSH 的 sshd 服務啟動時會自動重生）。全部
# SilentlyContinue：沒裝 Cloudbase-Init / OpenSSH 也照樣成功。sysprep 因
# rearm 次數限制刻意不在此執行。字串刻意只用單引號，避免 qemu-ga 組
# Windows 命令列時的雙引號跳脫問題。
_CLOUDBASE_INIT_RESET_SCRIPT = (
    "Remove-Item -Recurse -Force "
    "'HKLM:\\SOFTWARE\\Cloudbase Solutions\\Cloudbase-Init' "
    "-ErrorAction SilentlyContinue; "
    "Remove-Item -Force 'C:\\ProgramData\\ssh\\ssh_host_*' "
    "-ErrorAction SilentlyContinue; "
    "exit 0"
)


_BOOT_AGENT_TIMEOUT_SECONDS = 120


def _wait_for_guest_agent(node: str, vmid: int, timeout: float) -> bool:
    """輪詢 agent ping 直到回應或逾時（開機後 agent 起來需時）。

    暫時性的連線錯誤（PVE 暫時問不到、逾時）不算 agent 沒起來：記下
    例外、睡一個間隔再試；期限到了最後一次仍是連線錯誤就把它拋出來，
    不要回 False 把「PVE 問不到」當成「agent 沒起來」。401／403 與
    認證錯誤立即往外拋，不等滿期限。
    """
    from app.infrastructure.proxmox import guest

    deadline = time.monotonic() + timeout
    last_transient: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if guest.ping_qemu_agent(node, vmid):
                return True
        except Exception as exc:
            if not guest.is_transient_agent_ping_error(exc):
                raise
            last_transient = exc
        else:
            # 這一輪問得到 PVE、只是 agent 還沒回應：之前的連線錯誤
            # 已不再是「最後一次」的結果，逾時時應回 False 而非拋錯
            last_transient = None
        time.sleep(_POLL_INTERVAL_SECONDS)
    if last_transient is not None:
        raise last_transient
    return False


def _reset_cloud_init_state(
    node: str, vmid: int, resource_type: proxmox_ops.ResourceType
) -> bool:
    """轉範本關機前重設 guest 內 cloud-init / Cloudbase-Init 狀態（best-effort）。

    僅 qemu 才執行；母機是關機狀態會先開機等 agent 起來再重設，
    隨後 _ensure_stopped 照原流程關機。agent get-osinfo 回 mswindows
    時走 PowerShell 清 Cloudbase-Init registry 與 OpenSSH host key，
    其餘（含 get-osinfo 不支援時）走 /bin/sh 的 cloud-init 清理。
    LXC 無 cloud-init、agent 未裝都靜默略過，不阻擋轉換。回傳是否
    有執行成功。
    """
    if resource_type != "qemu":
        return False
    try:
        from app.infrastructure.proxmox import guest

        status = proxmox_ops.get_status(node, vmid, resource_type)
        if status.get("status") != "running":
            # 關機的母機先開機重設；轉換流程接著會把它關回去
            proxmox_ops.control(node, vmid, resource_type, "start")
            if not _wait_for_guest_agent(node, vmid, _BOOT_AGENT_TIMEOUT_SECONDS):
                logger.error(
                    "VM %d booted for cloud-init reset but guest agent "
                    "did not come up within %ds; skipping reset",
                    vmid,
                    _BOOT_AGENT_TIMEOUT_SECONDS,
                )
                return False

        osinfo = guest.get_osinfo_qemu(node, vmid) or {}
        if str(osinfo.get("id") or "").lower() == "mswindows":
            command = [
                "powershell.exe",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _CLOUDBASE_INIT_RESET_SCRIPT,
            ]
        else:
            command = ["/bin/sh", "-c", _CLOUD_INIT_RESET_SCRIPT]
        code, _out, err = guest.exec_qemu(node, vmid, command)
        if code != 0:
            logger.error(
                "cloud-init reset failed for VM %d (exit %d): %s",
                vmid,
                code,
                (err or "").strip()[:300],
            )
            return False
        return True
    except Exception as exc:
        logger.error(
            "cloud-init reset skipped for VM %d: %s", vmid, exc, exc_info=True
        )
        return False


# 平台改 VM 的登入密碼完全靠 guest 裡的 cloud-init／Cloudbase-Init 讀
# cipassword；guest 沒裝，或 VM 沒有 PVE 的 cloud-init 碟，密碼就寫不進去。
_CLOUD_INIT_PROBE_SCRIPT = "command -v cloud-init >/dev/null 2>&1"
_CLOUDBASE_INIT_PROBE_SCRIPT = (
    "if (Get-Service -Name 'cloudbase-init' -ErrorAction SilentlyContinue) "
    "{ exit 0 } else { exit 1 }"
)
_QEMU_DRIVE_KEY_RE = re.compile(r"(?:ide|sata|scsi|virtio)\d+")


def _probe_guest_cloud_init(
    node: str, vmid: int, resource_type: proxmox_ops.ResourceType
) -> bool | None:
    """母機 guest 內有沒有 cloud-init／Cloudbase-Init；問不到回 None。

    接在 _reset_cloud_init_state 後面、關機之前呼叫：那時母機還開著。
    agent 沒裝或沒起來就無從得知，交給 _detect_password_settable 只看
    PVE 設定判斷。
    """
    if resource_type != "qemu":
        return None
    try:
        from app.infrastructure.proxmox import guest

        if not guest.ping_qemu_agent(node, vmid):
            return None
        osinfo = guest.get_osinfo_qemu(node, vmid) or {}
        if str(osinfo.get("id") or "").lower() == "mswindows":
            command = [
                "powershell.exe",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _CLOUDBASE_INIT_PROBE_SCRIPT,
            ]
        else:
            command = ["/bin/sh", "-c", _CLOUD_INIT_PROBE_SCRIPT]
        code, _out, _err = guest.exec_qemu(node, vmid, command)
        return code == 0
    except Exception as exc:
        logger.error("cloud-init probe failed for VM %s: %s", vmid, exc)
        return None


def has_cloud_init_drive(config: dict[str, Any]) -> bool:
    """qemu config 有沒有掛 PVE 的 cloud-init 碟（``…:vm-<id>-cloudinit``）。"""
    return any(
        "cloudinit" in str(value)
        for key, value in config.items()
        if _QEMU_DRIVE_KEY_RE.fullmatch(str(key))
    )


def _detect_password_settable(
    node: str,
    vmid: int,
    resource_type: proxmox_ops.ResourceType,
    guest_has_cloud_init: bool | None,
) -> bool | None:
    """平台能不能把登入密碼寫進這個範本的克隆機；判斷不了回 None（維持原值）。

    LXC 一律可以（開機後 pct exec chpasswd）。VM 要同時有 PVE 的 cloud-init 碟
    與 guest 內的 cloud-init／Cloudbase-Init，少一個 cipassword 都不會生效；
    這種範本照樣能用，只是標成「密碼無法由平台設定」，克隆機沿用範本內的帳密。
    """
    if resource_type == "lxc":
        return True
    if guest_has_cloud_init is False:
        return False
    try:
        config = proxmox_ops.get_config(node, vmid, resource_type)
    except Exception as exc:
        logger.error(
            "Failed to read config of VM %s to detect cloud-init drive: %s",
            vmid,
            exc,
        )
        return None
    return has_cloud_init_drive(config)


# 開機磁碟的判斷在 infrastructure（規格調整讀目前大小、放大磁碟也用同一套）；
# 這裡保留原名給轉範本與克隆的既有呼叫端。
qemu_boot_disk = proxmox_ops.qemu_boot_disk


# PVE 寫 size 的單位：不是整數 MiB 時用 K、不是整數 KiB 時直接寫位元組數
# （見 pve-common 的 JSONSchema::format_size），沒有單位就是位元組。
_DISK_SIZE_UNIT_BYTES = {
    "": 1,
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
}


def _parse_disk_size_gb(raw: str) -> int | None:
    match = re.search(r"size=(\d+(?:\.\d+)?)([A-Za-z]*)", raw)
    if match is None:
        return None
    multiplier = _DISK_SIZE_UNIT_BYTES.get(match.group(2))
    if multiplier is None:
        return None
    value = Decimal(match.group(1))
    if value <= 0:
        return 0
    return max(1, math.ceil(value * multiplier / Decimal(1024**3)))


def _detect_template_disk_gb(
    node: str, vmid: int, resource_type: proxmox_ops.ResourceType
) -> int | None:
    """從 PVE config 讀範本開機磁碟大小（GB，best-effort）。

    default_disk 不開放使用者設定，一律以轉換完成當下的實際磁碟為準
    （克隆固定沿用，前端僅唯讀顯示）。
    """
    try:
        config = proxmox_ops.get_config(node, vmid, resource_type)
        if resource_type == "lxc":
            raw = config.get("rootfs")
        else:
            boot_disk = qemu_boot_disk(config)
            raw = boot_disk[1] if boot_disk else None
        if not raw:
            return None
        return _parse_disk_size_gb(str(raw))
    except Exception as exc:
        logger.warning("Failed to detect disk size for VM %d: %s", vmid, exc)
        return None


def _strip_hostpci_for_convert(
    node: str, vmid: int, resource_type: proxmox_ops.ResourceType
) -> bool:
    """轉範本前剝離 hostpci 直通裝置（best-effort，失敗不擋轉換）。

    範本不該綁實體 PCI 裝置：克隆機繼承 raw passthrough / SR-IOV VF 會
    導致同裝置只能一台開機、跨節點開機失敗，且 GPU 用量掃描（見
    gpu_service._build_usage_map）會把範本與克隆機都算進佔用，繞過
    申請流程。僅 qemu 有 hostpci；LXC 直接略過。回傳是否成功剝離
    （沒有 hostpci 或非 qemu 算成功）；失敗記 ERROR 並回 False，
    呼叫端要把警告寫進任務結果與範本的 error_message。
    """
    if resource_type != "qemu":
        return True
    try:
        config = proxmox_ops.get_config(node, vmid, resource_type)
        keys = [f"hostpci{i}" for i in range(16) if config.get(f"hostpci{i}")]
        if not keys:
            return True
        proxmox_ops.update_config(node, vmid, resource_type, delete=",".join(keys))
        logger.info(
            "Stripped %s from VM %d before template convert",
            ",".join(keys),
            vmid,
        )
        return True
    except Exception as exc:
        logger.error(
            "hostpci strip skipped for VM %d: %s", vmid, exc, exc_info=True
        )
        return False


def _conversion_warnings(
    *,
    cloud_init_reset: bool,
    hostpci_stripped: bool,
    resource_type: proxmox_ops.ResourceType,
) -> list[str]:
    """轉範本時 cloud-init 未重設／直通裝置未移除的使用者可見警告。

    兩步都刻意不阻擋轉換，但失敗要讓使用者看得到：克隆機共用
    machine-id 與 SSH host key（Windows 的 Cloudbase-Init 不會重跑），
    或繼承直通裝置繞過顯卡申請流程。LXC 沒有 cloud-init 與 hostpci，
    不列入警告。
    """
    if resource_type != "qemu":
        return []
    warnings: list[str] = []
    if not cloud_init_reset:
        warnings.append(t("template.cloudInitResetFailed"))
    if not hostpci_stripped:
        warnings.append(t("template.hostpciStripFailed"))
    return warnings


def _set_template_error(
    template_id: uuid.UUID,
    error: str,
    *,
    status: VMTemplateStatus | None = None,
) -> None:
    """記錄錯誤訊息；status 為 None 時保留原狀態。

    用 ``get_with_trashed`` 讀：轉換期間範本可能已進回收桶，狀態與錯誤
    仍要記得，否則還原後範本會永遠停在 creating。
    """
    with Session(engine) as session:
        template = get_with_trashed(session, VMTemplate, template_id)
        if template is None:
            return
        if status is not None:
            template.status = status
        template.error_message = error[:1000]
        template_repo.touch(session=session, template=template)


def _set_template_error_if_updating(template_id: uuid.UUID, error: str) -> None:
    """更新循環任務失敗時記錯誤，但只記給還在 updating 的範本。

    重複的完成／取消任務在另一個任務已經把範本改回 ready 後才失敗時，
    不可在正常的範本上留下錯誤訊息。
    """
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is None or template.status != VMTemplateStatus.updating:
            return
    _set_template_error(template_id, error)


def _get_template_with_trashed_locked(
    session: Session, template_id: uuid.UUID
) -> VMTemplate | None:
    """鎖住範本列（回收桶裡的也算）再讀，給刪除任務動 PVE 前的重新校驗用。"""
    return session.exec(
        with_trashed(
            select(VMTemplate)
            .where(VMTemplate.id == template_id)
            .with_for_update()
        )
    ).first()


def _mark_delete_failed_and_restore(template_id: uuid.UUID, error: str) -> None:
    """刪除失敗：記錯誤並把範本移出回收桶，回到清單讓使用者可再試。"""
    _set_template_error(template_id, error)
    with Session(engine) as session:
        template = get_with_trashed(session, VMTemplate, template_id)
        if template is not None and template.trashed_at is not None:
            clear_trashed(template)
            session.add(template)
            session.commit()


def _purge_backups_best_effort(
    *,
    node: str,
    vmid: int,
    user_id: uuid.UUID | None = None,
    session: Session | None = None,
    owner_token: int | None = None,
) -> None:
    """機器已轉成範本母機或已從 PVE 刪除：清掉 SkyLab 為它建立的備份。

    PVE 刪機器不會刪備份檔，備份清單與刪除又都要先有 Resource 列；母機的
    資源列一刪，備份檔就再也沒有入口看得到。失敗只記 log，不擋範本收尾；
    清不掉的份數若有使用者可歸屬就留下待重試的紀錄，由排程補清，否則
    備份儲存暫時連不上時檔案會一直留在儲存空間上。
    """
    try:
        from app.services.resource import backup_service

        _removed, failures = backup_service.purge_backups_for_removed_machine_report(
            node=node, vmid=vmid, session=session
        )
        if failures:
            logger.error(
                "Backup purge incomplete for removed resource %s: %s",
                vmid,
                failures,
            )
            if owner_token is None and session is not None:
                try:
                    # 包在 savepoint 裡：讀取出錯時只回滾這一步，呼叫端同一個
                    # session 的後續查詢與 commit 仍可用
                    with session.begin_nested():
                        resource = get_with_trashed(session, Resource, vmid)
                    if resource is not None and getattr(resource, "created_at", None):
                        owner_token = backup_service._owner_token(resource.created_at)
                except Exception:
                    logger.error(
                        "Could not read owner token for pending backup purge "
                        "of vmid=%s",
                        vmid,
                        exc_info=True,
                    )
            if user_id is not None:
                try:
                    with Session(engine) as retry_session:
                        backup_service.record_pending_backup_purge(
                            session=retry_session,
                            node=node,
                            vmid=vmid,
                            user_id=user_id,
                            failures=failures,
                            owner_token=owner_token,
                        )
                except Exception:
                    logger.error(
                        "Failed to record pending backup purge for removed "
                        "resource %s",
                        vmid,
                        exc_info=True,
                    )
    except Exception:
        logger.error(
            "Failed to purge backups of removed resource %s", vmid, exc_info=True
        )


def _cancel_open_spec_change_requests(
    session: Session, *, vmid: int, comment: str
) -> None:
    """機器轉成範本母機時作廢該 VMID 未結的規格調整申請。

    資源列刪除後外鍵會 SET NULL，審核與套用都只會以機器不存在拒絕，
    申請單卻永遠停在待審或已核准；VMID 之後被新機器回收時，舊殘單還會
    擋住新機器自己的調整。轉換已持有租約，不會有套用中的任務在跑，
    所以連套用鎖定期內的申請也一併作廢。
    """
    from app.repositories import spec_change_request as spec_request_repo

    cancelled = spec_request_repo.cancel_open_spec_change_requests_for_vmid(
        session=session,
        vmid=vmid,
        comment=comment,
        commit=False,
        cancel_in_flight=True,
    )
    if cancelled:
        logger.info(
            "Cancelled %s open spec change request(s) for vmid=%s", cancelled, vmid
        )


def run_convert_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """建立範本：重設 cloud-init → 關機 → 鎖定母機 → 標記 ready、移除母機 Resource。

    整段轉換持有這台機器的操作租約，與重置／備份／還原、電源操作等其他
    會動 PVE 的工作互斥（入列端的檢查只擋還沒入列的任務，已經入列的任務
    仍可能在 worker 端同時跑）。租約被別人持有時回 409，範本留在
    creating，任務失敗後由對帳把狀態收尾，擁有者可以重試。
    """
    pve_vmid = int(payload["pve_vmid"])
    with Session(engine) as lease_session:
        with operation_lease_service.lease(
            lease_session,
            pve_vmid,
            "template_convert",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _run_convert_task_unlocked(task_id, payload)


def _run_convert_task_unlocked(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    try:
        _recheck_held_machine(task_id, pve_vmid)
        report_progress(task_id, 10)
        cloud_init_reset = _reset_cloud_init_state(node, pve_vmid, resource_type)
        guest_cloud_init = _probe_guest_cloud_init(node, pve_vmid, resource_type)
        report_progress(task_id, 25)
        _ensure_stopped(node, pve_vmid, resource_type)
        report_progress(task_id, 40)
        # 關機後才剝離，避免變更卡在 pending 被一起帶進範本
        hostpci_stripped = _strip_hostpci_for_convert(node, pve_vmid, resource_type)
        report_progress(task_id, 60)
        # 先撤 NAT 與反向代理再回收 IP 與資源列：撤不掉就往外拋，範本停在
        # failed、IP 與 Resource 都不動，擁有者可以重試；若先刪 Resource，
        # nat_rule 的 CASCADE 會把規則列連帶刪掉，Gateway 就不會重寫設定，
        # 殘留的轉發在 IP 重配給別台後會導流到新住戶。
        _withdraw_published_routes(pve_vmid)
        # 平台範本：PVE 端不轉換（厚配置 LVM 放不了 PVE 範本），母機維持一般
        # 關機的機器並開 protection，範本身分以 DB 為準
        proxmox_ops.protect_template_guest(node, pve_vmid, resource_type)
        report_progress(task_id, 90)
    except Exception as exc:
        _set_template_error(template_id, str(exc), status=VMTemplateStatus.failed)
        raise
    detected_disk = _detect_template_disk_gb(node, pve_vmid, resource_type)
    password_settable = _detect_password_settable(
        node, pve_vmid, resource_type, guest_cloud_init
    )
    warnings = _conversion_warnings(
        cloud_init_reset=cloud_init_reset,
        hostpci_stripped=hostpci_stripped,
        resource_type=resource_type,
    )
    with Session(engine) as session:
        # 範本列不存在時不要動資源與 IP：這台機器並未成為可用的範本
        template = get_with_trashed(session, VMTemplate, template_id)
        if template is None:
            result: dict[str, Any] = {
                "vmid": pve_vmid,
                "cloud_init_reset": cloud_init_reset,
            }
            if warnings:
                result["warning"] = "; ".join(warnings)
            return result
        template.status = VMTemplateStatus.ready
        # cloud-init 未重設／直通裝置未移除不阻擋轉換，但要留在範本上讓
        # 擁有者看得到，否則克隆機共用身分或繼承直通裝置時無人察覺
        template.error_message = "; ".join(warnings) if warnings else None
        if detected_disk is not None:
            template.default_disk = detected_disk
        if password_settable is not None:
            template.password_settable = password_settable
        template_repo.touch(session=session, template=template, commit=False)
        # 轉換期間母機若被移進回收桶，資源列仍要刪掉：用回收桶版讀取，
        # 否則範本就緒、資源列卻留在回收桶，之後還原或永久刪除都會和
        # ready 範本打架（刪除端對 creating 範本的檢查是第一道防線，這裡
        # 是收尾的兜底）
        resource = get_with_trashed(session, Resource, pve_vmid)
        # 資源列一刪，備份清單與刪除就再也沒有入口；先清掉這台留下的備份
        _purge_backups_best_effort(
            node=node, vmid=pve_vmid, user_id=template.owner_id, session=session
        )
        _cancel_open_spec_change_requests(
            session,
            vmid=pve_vmid,
            comment=RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
        )
        # 母機已成為範本母機，從資源列表移除（克隆端會重新配置 IP/防火牆）
        if resource is not None:
            session.delete(resource)
            # 先把刪除送出：釋放 IP 出錯時回滾 savepoint 不會把這次刪除
            # 撤銷，也不會把刪除的錯誤誤記成「釋放 IP 失敗」
            session.flush()
        # NAT 與反向代理已在上面撤除，這裡只剩釋放 IP：失敗只記 ERROR
        # 並寫進任務結果，不擋範本就緒（IP 仍保留，不會被配給別台）。
        # 包在 savepoint 裡：資料庫層的錯誤只回滾這一步，後面的標記與
        # commit 仍可用同一個 session 繼續，否則交易中止後整段收尾都會失敗
        try:
            from app.services.network import ip_management_service

            with session.begin_nested():
                ip_management_service.release_ip(session, pve_vmid)
        except Exception as exc:
            logger.error(
                "Failed to release IP for VM %s: %s",
                pve_vmid,
                exc,
                exc_info=True,
            )
            warnings.append(t("template.ipReleaseFailed", vmid=pve_vmid))
        # 母機若來自申請單，一併標為已消耗；否則排程器會反覆嘗試
        # 啟動範本，資源頁也會把申請單復活成「建立失敗」placeholder
        from app.services.resource import resource_service

        resource_service.mark_linked_request_consumed(
            session=session,
            vmid=pve_vmid,
            marker=RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
        )
        session.commit()
    result = {"vmid": pve_vmid, "cloud_init_reset": cloud_init_reset}
    if warnings:
        result["warning"] = "; ".join(warnings)
    return result


def _is_template_mother(
    found: dict[str, Any],
    node: str,
    *,
    template_status: VMTemplateStatus | None = None,
) -> bool:
    """嚴格查詢找到的機器是不是這份範本的母機。

    PVE 範本（``template`` 旗標）或就緒狀態的平台範本、且在範本登記的
    節點上才算：VMID 被刪後又配給別台一般機器時，不可把那台誤刪。
    轉換失敗的範本來源仍是一般機器，不算母機，刪除時只結案平台紀錄。
    查詢不到節點資訊（舊資料）時視為母機，刪除端已先鎖列校驗過範本身分。
    """
    if found.get("template") == 1:
        return True
    return (
        template_status == VMTemplateStatus.ready
        and found.get("node") in (None, node)
    )


def _has_resource_row(pve_vmid: int) -> bool:
    """這個 VMID 目前是否還有平台 Resource 列（連回收桶裡的也算）。

    範本轉換完成時會刪掉母機的 Resource 列；若仍有列，代表母機已被刪、
    VMID 已配給別台一般機器，刪除範本時不可再動 PVE 上那台。
    """
    with Session(engine) as session:
        return get_with_trashed(session, Resource, pve_vmid) is not None


def run_delete_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """刪除範本：PVE 端存在才刪，成功後標記 deleted（軟刪除保留紀錄）。

    範本在入列後仍留在回收桶裡；動 PVE 之前鎖列重跑刪除校驗
    （入列後可能又出現子機、申請單或批量工作），失敗時把範本移出
    回收桶並記錯誤，讓使用者可再處理。成功時才把回收桶標記一併清掉。
    整段持有母機的操作租約，與電源操作等其他會動 PVE 的工作互斥。
    """
    pve_vmid = int(payload["pve_vmid"])
    with Session(engine) as lease_session:
        with operation_lease_service.lease(
            lease_session,
            pve_vmid,
            "template_delete",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _run_delete_task_unlocked(task_id, payload)


def _has_other_live_template(
    session: Session, *, template_id: uuid.UUID, pve_vmid: int
) -> bool:
    """同一個 pve_vmid 是否還有另一筆未刪除的範本（回收桶裡的也算）。"""
    return (
        session.exec(
            with_trashed(
                select(VMTemplate).where(
                    VMTemplate.pve_vmid == pve_vmid,
                    VMTemplate.id != template_id,
                    VMTemplate.status != VMTemplateStatus.deleted,
                )
            )
        ).first()
        is not None
    )


def _run_delete_task_unlocked(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    template_status: VMTemplateStatus | None = None
    template_owner_id: uuid.UUID | None = None
    stale_record = False
    try:
        with Session(engine) as session:
            template = _get_template_with_trashed_locked(session, template_id)
            if template is not None and template.trashed_at is None:
                # 已被還原：刪除工作入列後範本又回到清單，這份任務不再適用，
                # 不動 PVE、不改狀態，直接結束任務。
                logger.info(
                    "Skipping template delete task for restored template %s",
                    template_id,
                )
                return {"vmid": pve_vmid}
            if template is not None:
                template_status = template.status
                template_owner_id = template.owner_id
                # 已結案、或同 VMID 已有新範本接走時，這份紀錄只是舊列：
                # PVE 上那台是新範本的母機，不可解除保護、刪除或清備份，
                # 只把這份紀錄結案。也要先於 _ensure_deletable 判斷，
                # 否則新範本的子機／申請會把舊列的結案擋下來。
                stale_record = template_status == VMTemplateStatus.deleted or (
                    _has_other_live_template(
                        session, template_id=template_id, pve_vmid=pve_vmid
                    )
                )
                if not stale_record:
                    _ensure_deletable(session, template)
    except ConflictError as exc:
        _mark_delete_failed_and_restore(template_id, str(exc))
        raise
    unprotected = False
    target_node = node
    try:
        report_progress(task_id, 10)
        if stale_record:
            # 舊列已失效：跳過 PVE 查詢與刪除，下方只結案這份紀錄。
            found = None
        else:
            try:
                found = proxmox_ops.find_resource(pve_vmid, strict=True)
            except NotFoundError:
                # 所有連線都確認沒有這台：母機真的不在 PVE 上了
                found = None
        # 非 NotFoundError 的例外（連線列不出清單、機器在 pool 外）往外拋，
        # 不可把「答不出來」當成「已不存在」：母機還在 PVE 上卻把範本
        # 標成 deleted 之後，就沒有入口再刪它了。find_vm_template 還會把
        # 回收桶裡的範本直接回 NotFound，這個任務執行時範本正是回收桶裡的。
        # VMID 已被新機器沿用（仍有 Resource 列）時，PVE 上那台不是母機：
        # 不解除保護、不刪除，也不清它的備份；只結案這份已失效的範本紀錄。
        # 只有就緒的平台範本（或 PVE 範本）才動 PVE：轉換失敗的範本來源
        # 仍是一般機器，刪除它只結案平台紀錄，不碰那台機器也不清備份。
        # 舊列已失效時當成 VMID 已被接走：不刪 PVE、不清備份。
        reused = True if stale_record else _has_resource_row(pve_vmid)
        purge_backups = False
        if found is not None and not reused:
            actual_node = found.get("node")
            if (
                template_status == VMTemplateStatus.ready
                and found.get("template") != 1
                and actual_node not in (None, node)
            ):
                # 母機被搬到別的節點：確認不了這是不是母機，不可在別的
                # 節點上直接刪，也不可標成 deleted 把它留在 PVE 上。
                # 讓任務失敗、範本帶錯誤訊息回到清單，等管理員確認。
                raise RuntimeError(
                    t(
                        "template.deleteMotherNodeMismatch",
                        vmid=pve_vmid,
                        registered_node=node,
                        actual_node=actual_node,
                    )
                )
            if _is_template_mother(
                found, node, template_status=template_status
            ):
                target_node = str(found.get("node") or node)
                proxmox_ops.unprotect_template_guest(
                    target_node, pve_vmid, resource_type
                )
                unprotected = True
                proxmox_ops.delete_resource(target_node, pve_vmid, resource_type)
                purge_backups = True
        elif found is None and not reused and template_status == VMTemplateStatus.ready:
            purge_backups = True
        # 母機已刪（或確認不在了）：清掉它留下的 SkyLab 備份，否則檔案
        # 會一直留在備份儲存空間，介面也看不到
        if purge_backups:
            _purge_backups_best_effort(
                node=node, vmid=pve_vmid, user_id=template_owner_id
            )
        report_progress(task_id, 90)
    except Exception as exc:
        # 刪除失敗不改變狀態（範本仍可用），只記錄錯誤；但保護若已解除
        # 還沒設回去，母機就失去 PVE 端唯一的防誤刪設定，儘量補回
        error = str(exc)
        if unprotected:
            try:
                proxmox_ops.protect_template_guest(
                    target_node, pve_vmid, resource_type
                )
            except Exception as protect_exc:
                logger.error(
                    "Failed to re-protect template guest %s on %s after "
                    "failed delete: %s",
                    pve_vmid,
                    target_node,
                    protect_exc,
                    exc_info=True,
                )
                error = (
                    f"{error}；"
                    f"{t('template.reprotectFailed', vmid=pve_vmid)}"
                )
        _mark_delete_failed_and_restore(template_id, error)
        raise
    with Session(engine) as session:
        template = _get_template_with_trashed_locked(session, template_id)
        if template is not None:
            template.status = VMTemplateStatus.deleted
            template.error_message = None
            clear_trashed(template)
            template_repo.touch(session=session, template=template, commit=False)
        # 資源回收桶裡的附件也一起清：範本沒了，它們沒有地方可以還原
        for attachment in _template_attachments(
            session, template_id, include_trashed=True
        ):
            session.delete(attachment)
        session.commit()
    template_files.delete_all_for_template(template_id)
    return {"vmid": pve_vmid}


def run_update_clone_task(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """更新循環第一步：分配 IP → full clone 出暫存母機 → 重寫網路設定 → 登記。

    範本母機的 PVE 設定（VM 的 ipconfig0、LXC 的 net0）還留著轉範本時已經
    收回的 IP，PVE 複製會原樣抄過來；暫存母機要給擁有者開機修改，所以和一般
    克隆一樣要有自己的 IP。改好網路設定才登記成 Resource，在那之前沒有人能
    把它開機。
    """
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    clone_name = _update_temp_vm_name(pve_vmid)
    new_vmid: int | None = None
    ip_allocated = False
    cloned = False
    from app.services.network import ip_management_service
    from app.services.proxmox.provisioning_service import allocate_free_vmid

    try:
        with proxmox_ops.vmid_allocation_lock():
            with Session(engine) as session:
                # next_vmid 只讀 PVE 的 nextid；排程已在 DB 預留、尚未 clone 的
                # VMID 也要跳過，否則會和那台機器撞號
                new_vmid = allocate_free_vmid(session)
                net_cfg = ip_management_service.get_network_config_for_vm(session)
                allocated_ip = ip_management_service.allocate_ip(
                    session, new_vmid, "lxc" if resource_type == "lxc" else "vm"
                )
                # 先提交，避免克隆期間（可能數分鐘）併發任務拿到同一個 IP
                session.commit()
                ip_allocated = True
            report_progress(task_id, 10)
            pool = get_proxmox_settings_for_node(node).pool_name
            # 克隆與網路重寫持有新機的操作租約，與電源操作等其他會動
            # PVE 的工作互斥；租約要到 VMID 分配出來才拿得到
            with Session(engine) as lease_session:
                with operation_lease_service.lease(
                    lease_session,
                    new_vmid,
                    "template_update_clone",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                ):
                    # 範本更新需要可獨立寫入的完整副本，一律 full clone
                    if resource_type == "lxc":
                        proxmox_ops.clone_lxc(
                            node,
                            pve_vmid,
                            newid=new_vmid,
                            hostname=clone_name,
                            full=1,
                            pool=pool,
                        )
                    else:
                        proxmox_ops.clone_vm(
                            node,
                            pve_vmid,
                            newid=new_vmid,
                            name=clone_name,
                            full=1,
                            pool=pool,
                        )
                    cloned = True
        report_progress(task_id, 70)
        with Session(engine) as lease_session:
            with operation_lease_service.lease(
                lease_session,
                new_vmid,
                "template_update_clone",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                _write_update_clone_network(
                    node=node,
                    vmid=new_vmid,
                    resource_type=resource_type,
                    net_cfg=net_cfg,
                    allocated_ip=allocated_ip,
                )
                report_progress(task_id, 80)
                registered = _register_update_clone(
                    template_id, pve_vmid=pve_vmid, new_vmid=new_vmid, node=node
                )
    except Exception as exc:
        # 克隆失敗 → 清掉半成品與 IP、回復 ready，讓使用者可重新發起
        error = str(exc)
        if (
            new_vmid is not None
            and ip_allocated
            and not _discard_update_clone(
                node=node,
                vmid=new_vmid,
                resource_type=resource_type,
                clone_name=clone_name,
                cloned=cloned,
            )
        ):
            leftover = t("template.updateCloneLeftover", vmid=new_vmid)
            # 訊息長度有上限，讓「要人工處理的機器」排在前面才不會被截掉
            error = f"{leftover} {error}"
        _set_template_error(template_id, error, status=VMTemplateStatus.ready)
        raise
    if registered:
        return {"vmid": new_vmid}

    # 克隆期間更新被取消（或已有另一台暫存母機）：這台沒有人會收，當場刪掉
    if not _discard_update_clone(
        node=node,
        vmid=new_vmid,
        resource_type=resource_type,
        clone_name=clone_name,
        cloned=True,
    ):
        raise RuntimeError(t("template.updateCloneLeftover", vmid=new_vmid))
    return {
        "vmid": None,
        "warning": t("template.updateCloneDiscarded", vmid=new_vmid),
    }


def _write_update_clone_network(
    *,
    node: str,
    vmid: int,
    resource_type: proxmox_ops.ResourceType,
    net_cfg: dict[str, Any],
    allocated_ip: str,
) -> None:
    """把暫存母機的網路設定改成它自己的 IP（與 clone_service 的重配置同一套）。

    只動網路：主機名稱是辨識暫存母機的依據（見 ``_is_update_temp_vm``），帳密
    與規格沿用範本。ipconfig0 改變會讓 PVE 產生新的 cloud-init instance-id，
    下次開機 guest 就會套用新位址。
    """
    from app.services.network import nic_config

    if resource_type == "lxc":
        updates = {"net0": nic_config.lxc_net0(net_cfg, allocated_ip)}
    else:
        updates = {
            "net0": nic_config.qemu_net0(net_cfg),
            "ipconfig0": (
                f"ip={allocated_ip}/{net_cfg['prefix_len']},gw={net_cfg['gateway']}"
            ),
        }
    if net_cfg.get("dns_servers"):
        updates["nameserver"] = net_cfg["dns_servers"]
    proxmox_ops.update_config(node, vmid, resource_type, **updates)


def _register_update_clone(
    template_id: uuid.UUID, *, pve_vmid: int, new_vmid: int, node: str
) -> bool:
    """把克隆好的暫存母機記到範本上，並登記成擁有者的資源、連上它的 IP。

    鎖住範本列再確認這輪更新還在等暫存母機：克隆要好幾分鐘，期間擁有者可以
    取消更新，取消後又可以重新開始。不是的話回 False，由呼叫端刪掉機器。
    """
    from app.services.network import ip_management_service

    with Session(engine) as session:
        template = session.get(VMTemplate, template_id, with_for_update=True)
        if (
            template is None
            or template.status != VMTemplateStatus.updating
            or template.pve_vmid != pve_vmid
            or template.source_vmid not in (None, pve_vmid)
        ):
            return False
        template.source_vmid = new_vmid
        template.error_message = None
        template_repo.touch(session=session, template=template, commit=False)
        # 暫存母機登記為擁有者的資源，讓擁有者能在資源頁開機/進 console 修改
        if template.owner_id is not None:
            session.add(
                Resource(
                    vmid=new_vmid,
                    connection_id=get_connection_id_for_node(node),
                    user_id=template.owner_id,
                    environment_type=UPDATE_TEMP_ENVIRONMENT_TYPE,
                    created_at=datetime.now(timezone.utc),
                )
            )
            # resource_vmid 是外鍵，資源列要先寫進去
            session.flush()
            ip_management_service.link_ip_to_resource(session, new_vmid)
        session.commit()
    return True


def _discard_update_clone(
    *,
    node: str,
    vmid: int,
    resource_type: proxmox_ops.ResourceType,
    clone_name: str,
    cloned: bool,
) -> bool:
    """丟棄沒有登記成功的暫存母機：刪掉機器、釋放 IP。回傳機器是否確定清掉了。

    ``cloned``：克隆已經成功。還沒成功時機器可能不存在（PVE 自己會清），也可能
    是複製完才在後續步驟失敗，要先向 PVE 確認名稱對得上才刪，免得 VMID 撞號時
    刪到別人的機器。

    克隆成功卻刪不掉的機器，設定裡可能已經寫了這個 IP，所以 IP 跟著保留；
    管理員從資源頁刪掉那台機器時會一併釋放。
    """
    removed = True
    try:
        if cloned or _has_leftover_update_clone(node, vmid, clone_name):
            # 複製會把母機的 protection 一起抄來，沒解除就刪不掉
            proxmox_ops.unprotect_template_guest(node, vmid, resource_type)
            proxmox_ops.delete_resource(node, vmid, resource_type)
            _purge_backups_best_effort(node=node, vmid=vmid)
    except Exception:
        logger.error(
            "Failed to remove unregistered template update clone %s on %s",
            vmid,
            node,
            exc_info=True,
        )
        if cloned:
            return False
        removed = False

    from app.services.network import ip_management_service

    try:
        with Session(engine) as session:
            ip_management_service.release_ip(session, vmid)
            session.commit()
    except Exception:
        logger.error(
            "Failed to release the IP of template update clone %s", vmid, exc_info=True
        )
    return removed


def _has_leftover_update_clone(node: str, vmid: int, clone_name: str) -> bool:
    """克隆失敗後 PVE 上是否留下了這次的暫存母機（節點與名稱都要對得上）。"""
    try:
        found = proxmox_ops.find_resource(vmid, strict=True)
    except NotFoundError:
        return False
    return (
        str(found.get("node") or "") == node
        and str(found.get("name") or "") == clone_name
    )


def run_update_convert_task(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """更新循環收尾：暫存機轉範本 → 汰換舊版 → DB 換 vmid、版本 +1。

    整段持有暫存母機的操作租約，與對暫存機的重置／備份／還原與電源
    操作互斥；租約被持有時回 409，範本留在 updating，擁有者可以重試。
    """
    temp_vmid = int(payload["temp_vmid"])
    with Session(engine) as lease_session:
        with operation_lease_service.lease(
            lease_session,
            temp_vmid,
            "template_convert",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _run_update_convert_task_unlocked(task_id, payload)


def _run_update_convert_task_unlocked(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    template_id = uuid.UUID(payload["template_id"])
    old_pve_vmid = int(payload["old_pve_vmid"])
    temp_vmid = int(payload["temp_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    try:
        # 入列到執行之間暫存母機可能已被刪、VMID 被別台機器接走：
        # 動 PVE 之前在 worker 端再確認一次（見 _is_update_temp_vm）
        with Session(engine) as session:
            template = session.get(VMTemplate, template_id)
            verified = (
                template is not None
                and template.source_vmid == temp_vmid
                and _is_update_temp_vm(
                    session,
                    owner_id=template.owner_id,
                    pve_vmid=old_pve_vmid,
                    temp_vmid=temp_vmid,
                )
            )
        if not verified:
            raise RuntimeError(t("template.updateCloneMismatch", vmid=temp_vmid))
        _recheck_held_machine(task_id, temp_vmid)
        report_progress(task_id, 10)
        cloud_init_reset = _reset_cloud_init_state(node, temp_vmid, resource_type)
        guest_cloud_init = _probe_guest_cloud_init(node, temp_vmid, resource_type)
        report_progress(task_id, 25)
        _ensure_stopped(node, temp_vmid, resource_type)
        report_progress(task_id, 40)
        # 修改期間可能掛上 GPU：與建立範本一樣在關機後剝離
        hostpci_stripped = _strip_hostpci_for_convert(node, temp_vmid, resource_type)
        report_progress(task_id, 50)
        # 還沒動到舊版母機，撤不掉就停在這裡讓擁有者重試
        _withdraw_published_routes(temp_vmid)
        report_progress(task_id, 55)
        proxmox_ops.protect_template_guest(node, temp_vmid, resource_type)
        report_progress(task_id, 70)
    except Exception as exc:
        # 保持 updating：使用者可修好後重試 finish，或 cancel 丟棄暫存機
        # 已被另一個任務收尾的範本（不再 updating）不寫錯誤
        _set_template_error_if_updating(template_id, str(exc))
        raise
    warnings = _conversion_warnings(
        cloud_init_reset=cloud_init_reset,
        hostpci_stripped=hostpci_stripped,
        resource_type=resource_type,
    )
    detected_disk = _detect_template_disk_gb(node, temp_vmid, resource_type)
    # 更新循環裡可能裝上或移除 cloud-init，重新偵測
    password_settable = _detect_password_settable(
        node, temp_vmid, resource_type, guest_cloud_init
    )
    # 先把新 VMID 寫進資料庫並 commit，成功後才刪舊母機：若寫入失敗
    # （例如新 VMID 撞到別筆未刪除範本的唯一索引），舊母機還在、範本
    # 仍停在 updating，擁有者可以重試；先刪再寫會讓範本指向已不存在的
    # 舊 VMID 且無法回復。
    update_owner_id: uuid.UUID | None = None
    try:
        with Session(engine) as session:
            # 鎖住範本列再確認這輪更新還沒被另一個任務收尾：重複入列的任務
            # 不得再把版本加一次、改回 ready 或留下「舊版刪除失敗」的訊息
            template = session.get(VMTemplate, template_id, with_for_update=True)
            if (
                template is None
                or template.status != VMTemplateStatus.updating
                or template.pve_vmid != old_pve_vmid
                or template.source_vmid != temp_vmid
            ):
                session.rollback()
                return {"vmid": temp_vmid, "cloud_init_reset": cloud_init_reset}
            # commit 後屬性會過期，刪舊母機時清備份還要用擁有者
            update_owner_id = template.owner_id
            template.pve_vmid = temp_vmid
            template.source_vmid = temp_vmid
            template.version += 1
            template.status = VMTemplateStatus.ready
            template.error_message = "; ".join(warnings) if warnings else None
            if detected_disk is not None:
                template.default_disk = detected_disk
            if password_settable is not None:
                template.password_settable = password_settable
            template_repo.touch(session=session, template=template, commit=False)
            # 申請單以 PVE VMID 指向範本；還沒開出機器的單要跟著換到新版，
            # 否則舊版被刪後，開通時會找不到範本而失敗
            _repoint_open_requests(
                session, old_pve_vmid=old_pve_vmid, new_pve_vmid=temp_vmid
            )
            # 教學環境與班級節點以「自訂來源」直接存母機 VMID，批次工作的
            # template_params 也存了同一份快照：舊母機一刪，這些引用就全斷，
            # 要在同一個交易裡跟著換到新 VMID
            _repoint_custom_source_references(
                session, old_pve_vmid=old_pve_vmid, new_pve_vmid=temp_vmid
            )
            # 暫存機已轉為範本（關機、不再開機）：收回它的 IP。母機設定裡留著的
            # 位址無妨，克隆與下一輪更新都會重寫網路設定
            from app.services.network import ip_management_service

            ip_management_service.release_ip(session, temp_vmid)
            # 暫存機轉成範本母機後，未結的規格調整申請同樣要作廢（同
            # run_convert_task：資源列刪除後外鍵 SET NULL，申請單會殘留）
            _cancel_open_spec_change_requests(
                session,
                vmid=temp_vmid,
                comment=RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
            )
            # 撤下資源列表紀錄；轉換期間暫存機若被移進回收桶也要刪掉
            temp_resource = get_with_trashed(session, Resource, temp_vmid)
            if _is_own_temp_resource(temp_resource, template.owner_id):
                # 資源列一刪，備份清單與刪除就再也沒有入口；先清掉暫存母機
                # 留下的備份，讀得到回收桶裡記的舊 storage。重複入列提早
                # return 的任務不會走到這裡，不會清到別人的備份。
                _purge_backups_best_effort(
                    node=node,
                    vmid=temp_vmid,
                    user_id=template.owner_id,
                    session=session,
                )
                session.delete(temp_resource)
            session.commit()
    except Exception as exc:
        # 寫入沒成功：範本仍停在 updating，記下錯誤讓擁有者重試
        _set_template_error_if_updating(template_id, str(exc))
        raise
    report_progress(task_id, 90)
    # 舊母機的刪除失敗是容忍的（可能仍有 linked clone 子機），但必須記
    # ERROR 留下線索；protection 已解除就設回去，免得它變成無保護、平台
    # 也不認得的機器。
    unprotected = False
    try:
        proxmox_ops.unprotect_template_guest(node, old_pve_vmid, resource_type)
        unprotected = True
        proxmox_ops.delete_resource(node, old_pve_vmid, resource_type)
        _purge_backups_best_effort(
            node=node, vmid=old_pve_vmid, user_id=update_owner_id
        )
    except Exception as exc:
        logger.error(
            "Failed to delete superseded template mother %s on %s: %s",
            old_pve_vmid,
            node,
            exc,
            exc_info=True,
        )
        if unprotected:
            try:
                proxmox_ops.protect_template_guest(
                    node, old_pve_vmid, resource_type
                )
            except Exception as protect_exc:
                logger.error(
                    "Failed to re-protect superseded template mother %s on %s "
                    "after failed delete: %s",
                    old_pve_vmid,
                    node,
                    protect_exc,
                    exc_info=True,
                )
        warnings.append(f"舊版範本 {old_pve_vmid} 刪除失敗: {exc}")
        # 範本已經是 ready，刪除失敗的訊息要補寫回去，否則下一次更新
        # 把 error_message 清掉之前，使用者看不到這件事
        try:
            with Session(engine) as session:
                template = session.get(
                    VMTemplate, template_id, with_for_update=True
                )
                if template is not None:
                    template.error_message = (
                        "; ".join(warnings) if warnings else None
                    )
                    template_repo.touch(
                        session=session, template=template, commit=False
                    )
                    session.commit()
        except Exception:
            logger.error(
                "Failed to record superseded template mother %s delete failure "
                "on template %s",
                old_pve_vmid,
                template_id,
                exc_info=True,
            )
    result: dict[str, Any] = {
        "vmid": temp_vmid,
        "cloud_init_reset": cloud_init_reset,
    }
    if warnings:
        result["warning"] = "; ".join(warnings)
    return result


def _repoint_open_requests(
    session: Session, *, old_pve_vmid: int, new_pve_vmid: int
) -> None:
    """把指向舊版範本、尚未開出機器的申請單（pending / approved）改指新版。

    與 _open_request_count 同一組條件。已開出的機器（Resource.template_id）
    刻意不改：舊版若因 linked clone 刪不掉，它們仍依附在舊版上。
    """
    requests = session.exec(
        select(VMRequest).where(
            VMRequest.template_id == old_pve_vmid,
            col(VMRequest.status).in_(
                [VMRequestStatus.pending, VMRequestStatus.approved]
            ),
            col(VMRequest.vmid).is_(None),
        )
    ).all()
    for request in requests:
        request.template_id = new_pve_vmid
        session.add(request)


def _repoint_custom_source_references(
    session: Session, *, old_pve_vmid: int, new_pve_vmid: int
) -> None:
    """把以「自訂來源」直接存母機 VMID 的引用改指新版母機。

    教學環境節點（所有版本，含已發布）與班級機器節點的
    ``custom_image_ref``、以及尚未結束的批次工作 ``template_params`` 裡的
    ``template_id`` 都是字串／整數形式的 VMID 快照，舊母機被刪後這些
    引用會全部失效；選範本（``source_template_id``／``vm_template_id``）
    的寫法以 UUID 參照範本本身，不受 VMID 換號影響。LXC 的自訂來源存
    的是 ostemplate 路徑不是 VMID，不動。
    """
    old_ref = str(old_pve_vmid)
    new_ref = str(new_pve_vmid)
    for model in (CourseEnvironmentNode, TeachingClassMachineNode):
        nodes = session.exec(
            select(model).where(
                col(model.source_type) == "custom",
                col(model.resource_type) == "qemu",
                col(model.custom_image_ref) == old_ref,
            )
        ).all()
        for node in nodes:
            node.custom_image_ref = new_ref
            session.add(node)
    jobs = session.exec(
        select(BatchProvisionJob).where(
            col(BatchProvisionJob.resource_type) == "qemu",
            col(BatchProvisionJob.status).in_(
                [
                    BatchProvisionJobStatus.pending_review,
                    BatchProvisionJobStatus.approved,
                    BatchProvisionJobStatus.pending,
                    BatchProvisionJobStatus.running,
                ]
            ),
        )
    ).all()
    for job in jobs:
        params = batch_provision_repo.job_params(job)
        if str(params.get("template_id") or "") != old_ref:
            continue
        job.template_params = {**params, "template_id": new_pve_vmid}
        session.add(job)


def run_update_cancel_task(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """取消更新循環：銷毀暫存母機（若已產生），範本回復 ready。"""
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    raw_temp = payload.get("temp_vmid")
    removed = False
    try:
        report_progress(task_id, 10)
        temp_vmid = _resolve_cancel_target(
            template_id,
            pve_vmid=pve_vmid,
            temp_vmid=int(raw_temp) if raw_temp is not None else None,
        )
        if temp_vmid is None:
            return {"vmid": pve_vmid, "temp_removed": False}
        # 只刪確認仍是這次更新的暫存母機；已不存在或 VMID 已被別台
        # 機器接走（暫存母機先被刪掉）時不動 PVE
        with Session(engine) as session:
            template = session.get(VMTemplate, template_id)
            owner_id = template.owner_id if template is not None else None
            is_temp = _is_update_temp_vm(
                session,
                owner_id=owner_id,
                pve_vmid=pve_vmid,
                temp_vmid=temp_vmid,
            )
            # 平台紀錄（Resource、IP）還是這次更新的，但 PVE 上認不出那台機器：
            # 確定機器已經不在才可以收回，否則還在跑的機器會失去它的 IP
            clear_records = is_temp or (
                _owns_temp_vm_records(session, owner_id, temp_vmid)
                and _is_gone_from_pve(temp_vmid)
            )
        if is_temp:
            # 關機與刪除持有暫存機的操作租約，與電源操作等其他會動
            # PVE 的工作互斥（租約要等確認這是暫存母機之後才拿）
            with Session(engine) as lease_session:
                with operation_lease_service.lease(
                    lease_session,
                    temp_vmid,
                    "template_update_cancel",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                ):
                    _ensure_stopped(node, temp_vmid, resource_type)
                    if clear_records:
                        _withdraw_published_routes(temp_vmid)
                    proxmox_ops.delete_resource(node, temp_vmid, resource_type)
                    _purge_backups_best_effort(
                        node=node, vmid=temp_vmid, user_id=owner_id
                    )
                    removed = True
        else:
            logger.warning(
                "Template %s update cancel: VMID %s is no longer the "
                "update clone; leaving it untouched",
                template_id,
                temp_vmid,
            )
            if clear_records:
                _withdraw_published_routes(temp_vmid)
        report_progress(task_id, 80)
    except Exception as exc:
        _set_template_error_if_updating(template_id, str(exc))
        raise
    with Session(engine) as session:
        # 鎖住範本列再確認這輪更新還在：已被完成更新收尾的範本不要再改回，
        # 也不要把它的暫存機紀錄當成取消的對象再清一次
        template = session.get(VMTemplate, template_id, with_for_update=True)
        if (
            template is None
            or template.status != VMTemplateStatus.updating
            or template.pve_vmid != pve_vmid
        ):
            session.rollback()
            return {"vmid": pve_vmid, "temp_removed": removed}
        template.status = VMTemplateStatus.ready
        template.source_vmid = None
        template.error_message = None
        template_repo.touch(session=session, template=template, commit=False)
        if clear_records:
            from app.services.network import ip_management_service

            ip_management_service.release_ip(session, temp_vmid)
            temp_resource = session.get(Resource, temp_vmid)
            if _is_own_temp_resource(temp_resource, owner_id):
                session.delete(temp_resource)
        session.commit()
    return {"vmid": pve_vmid, "temp_removed": removed}


def _resolve_cancel_target(
    template_id: uuid.UUID, *, pve_vmid: int, temp_vmid: int | None
) -> int | None:
    """取消更新要銷毀的暫存母機；沒有時直接把範本改回 ready 並回 None。

    暫存母機還在克隆時就能送出取消，payload 裡沒有它的 VMID；排隊期間它可能
    已經登記完成，所以鎖住範本列重讀一次。仍然沒有就在同一把鎖裡改回 ready：
    克隆任務登記前也鎖同一列（見 ``_register_update_clone``），看到範本已經
    不在更新就會自己刪掉機器、釋放 IP。
    """
    if temp_vmid is not None and temp_vmid != pve_vmid:
        return temp_vmid
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id, with_for_update=True)
        if template is None or template.status != VMTemplateStatus.updating:
            return None
        if template.source_vmid is not None and template.source_vmid != pve_vmid:
            return template.source_vmid
        template.status = VMTemplateStatus.ready
        template.source_vmid = None
        template.error_message = None
        template_repo.touch(session=session, template=template)
    return None


def _owns_temp_vm_records(
    session: Session, owner_id: uuid.UUID | None, temp_vmid: int
) -> bool:
    """這個 VMID 的平台紀錄是否仍屬於這次更新的暫存母機。

    範本沒有擁有者時不會登記 Resource，所以要沒有任何 Resource 才算。
    """
    resource = session.get(Resource, temp_vmid)
    if owner_id is None:
        return resource is None
    return _is_own_temp_resource(resource, owner_id)


def _is_gone_from_pve(vmid: int) -> bool:
    """機器確定不在 PVE 上了；有連線列不出清單時往外拋，不猜。"""
    try:
        proxmox_ops.find_resource(vmid, strict=True)
    except NotFoundError:
        return True
    return False


def _withdraw_published_routes(vmid: int) -> None:
    """撤掉暫存母機對外的 NAT 轉發與反向代理，要在釋放它的 IP 之前做。

    IP 重配給別台機器後，Gateway 上殘留的轉發會導流到新住戶。撤不掉就往外拋：
    範本停在 updating、IP 仍保留，擁有者可以重試完成或取消更新。
    """
    from app.services.network import nat_service, reverse_proxy_service

    with Session(engine) as session:
        nat_service.remove_nat_rules_for_vmid(session, vmid)
        reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(session, vmid)
        session.commit()
