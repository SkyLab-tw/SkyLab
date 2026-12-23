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
import re
import time
import uuid
from datetime import datetime, timezone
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
    Resource,
    TaskRecord,
    TaskRecordStatus,
    TemplateAttachment,
    User,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import get_with_trashed, with_trashed
from app.repositories import batch_provision as batch_provision_repo
from app.repositories import task_record as task_record_repo
from app.repositories import vm_template as template_repo
from app.schemas.template import (
    TemplateCatalogItem,
    VMTemplateCreate,
    VMTemplatePublic,
    VMTemplateUpdate,
)
from app.services.recycle_bin.core import clear_trashed, mark_trashed
from app.services.resource import reset_service
from app.services.template import template_files
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

TASK_CONVERT = "template.convert"
TASK_DELETE = "template.delete"
TASK_UPDATE_CLONE = "template.update_clone"
TASK_UPDATE_CONVERT = "template.update_convert"
TASK_UPDATE_CANCEL = "template.update_cancel"


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------


def _to_public(
    template: VMTemplate,
    *,
    pve_raw: dict[int, dict[str, Any]] | None = None,
    attachment_count: int | None = None,
) -> VMTemplatePublic:
    public = VMTemplatePublic.model_validate(template)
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
    except Exception:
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


def _require_owner(user: User, template: VMTemplate) -> None:
    from app.core.authorizers import require_template_owner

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
    return _to_public(template), record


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


def _prepare_create(session: Session, user: User, data: VMTemplateCreate) -> VMTemplate:
    """create_template 的同步部分：權限、來源 VM 校驗與建立範本紀錄。"""
    from app.core.authorizers import require_template_manage

    require_template_manage(user)

    # 只有未刪除的範本會擋重複；PVE 回收 VMID 後一律建新列，
    # 已刪除的舊列保留給歷史引用（課程版本、任務紀錄）
    existing = template_repo.get_template_by_pve_vmid(
        session=session, pve_vmid=data.source_vmid
    )
    if existing is not None:
        raise ConflictError(t("template.vmidAlreadyRegistered", vmid=data.source_vmid))
    # 資源回收桶裡的機器與範本還在 PVE 上，但對平台其他功能是不存在的：
    # 不擋的話管理員能把回收桶裡的機器（或範本的母機）再登記成新範本
    if template_repo.is_pve_vmid_in_trash(
        session=session, pve_vmid=data.source_vmid
    ):
        raise NotFoundError(t("template.sourceVmNotFound", vmid=data.source_vmid))
    trashed_source = get_with_trashed(session, Resource, data.source_vmid)
    if trashed_source is not None and trashed_source.trashed_at is not None:
        raise NotFoundError(t("template.sourceVmNotFound", vmid=data.source_vmid))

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

    _lock_against_gpu_apply(session, data.source_vmid)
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


async def _enqueue_convert(
    *, session: Session, user: User, template: VMTemplate
) -> TaskRecord:
    """把轉換任務入列；入列失敗時把範本標成 failed 再把例外往外丟。"""
    try:
        return await enqueue_task(
            session=session,
            task_type=TASK_CONVERT,
            user_id=user.id,
            template_id=template.id,
            payload=_convert_payload(template),
        )
    except Exception as exc:
        template.status = VMTemplateStatus.failed
        template.error_message = f"無法啟動轉換任務: {exc}"[:1000]
        template_repo.touch(session=session, template=template)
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
        return _to_public(template), finished
    record = await _enqueue_convert(session=session, user=user, template=template)
    return _to_public(template), record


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
    return _to_public(template)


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


def get_manual_for_cloned_resource(
    *, session: Session, vmid: int
) -> tuple[VMTemplate | None, list[TemplateAttachment]]:
    """克隆機來源範本的手冊（依 Resource.template_id = 範本 pve_vmid 反查）。

    權限由呼叫端以資源擁有權驗證；刻意不檢查範本可見範圍——
    範本事後轉私人，已克隆機的擁有者仍應拿得到手冊。
    """
    resource = session.get(Resource, vmid)
    if resource is None or not resource.template_id:
        return None, []
    template = template_repo.get_template_by_pve_vmid(
        session=session, pve_vmid=resource.template_id
    )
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
    existing = list_attachments(session=session, user=user, template_id=template_id)
    if len(existing) >= template_files.ATTACHMENT_MAX_COUNT:
        raise BadRequestError(
            t(
                "template.attachmentLimitReached",
                limit=template_files.ATTACHMENT_MAX_COUNT,
            )
        )

    attachment = TemplateAttachment(
        template_id=template.id,
        filename=safe_name[:255],
        content_type=(content_type or None),
        size_bytes=len(data),
    )
    template_files.save_attachment(template.id, attachment.id, data)
    session.add(attachment)
    session.commit()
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

    先把範本移出回收桶再入列：刪除工作失敗時範本帶著錯誤訊息回到範本清單，
    不會卡在一個看不到的狀態。``actor_id`` 是 None（到期清除）時工作記在擁有者名下。
    從同步的呼叫端（路由的 threadpool、排程的執行緒）呼叫。
    """
    _ensure_deletable(session, template)
    clear_trashed(template)
    session.add(template)
    session.commit()
    return enqueue_task_sync(
        session=session,
        task_type=TASK_DELETE,
        user_id=actor_id or template.owner_id,
        template_id=template.id,
        payload={
            "template_id": str(template.id),
            "pve_vmid": template.pve_vmid,
            "resource_type": template.resource_type,
            "node": template.node,
        },
    )


def _ensure_deletable(session: Session, template: VMTemplate) -> None:
    """範本能不能刪：更新中、仍被子機／申請／批量／環境引用都不行。"""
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
        pve_resource = proxmox_ops.find_resource(temp_vmid)
    except NotFoundError:
        return False
    if pve_resource.get("template") == 1:
        return False
    return str(pve_resource.get("name") or "") == _update_temp_vm_name(pve_vmid)


async def start_update_cycle(
    *, session: Session, user: User, template_id: uuid.UUID
) -> TaskRecord:
    """克隆出暫存母機供修改；成功後 template.source_vmid 指向暫存機。"""
    template = await run_in_threadpool(
        _prepare_update_start, session, user, template_id
    )
    return await enqueue_task(
        session=session,
        task_type=TASK_UPDATE_CLONE,
        user_id=user.id,
        template_id=template.id,
        payload={
            "template_id": str(template.id),
            "pve_vmid": template.pve_vmid,
            "resource_type": template.resource_type,
            "node": template.node,
            "name": template.name,
        },
    )


def _prepare_update_start(
    session: Session, user: User, template_id: uuid.UUID
) -> VMTemplate:
    """start_update_cycle 的同步部分：校驗後把範本標成 updating。"""
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    if template.status != VMTemplateStatus.ready:
        raise ConflictError(
            t("template.mustBeReadyForUpdate", status=template.status.value)
        )

    template.status = VMTemplateStatus.updating
    template_repo.touch(session=session, template=template)
    return template


async def finish_update_cycle(
    *, session: Session, user: User, template_id: uuid.UUID
) -> TaskRecord:
    """把修改完的暫存機轉為新版範本並汰換舊版。"""
    template, temp_vmid = await run_in_threadpool(
        _prepare_update_finish, session, user, template_id
    )
    return await enqueue_task(
        session=session,
        task_type=TASK_UPDATE_CONVERT,
        user_id=user.id,
        template_id=template.id,
        payload={
            "template_id": str(template.id),
            "old_pve_vmid": template.pve_vmid,
            "temp_vmid": temp_vmid,
            "resource_type": template.resource_type,
            "node": template.node,
        },
    )


def _prepare_update_finish(
    session: Session, user: User, template_id: uuid.UUID
) -> tuple[VMTemplate, int]:
    """finish_update_cycle 的同步校驗（含向 PVE 確認暫存母機仍是這次克隆的）。"""
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    if template.status != VMTemplateStatus.updating:
        raise ConflictError(t("template.notInUpdateCycle"))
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
    _clear_retry_error(session, template)
    return template, temp_vmid


def _clear_retry_error(session: Session, template: VMTemplate) -> None:
    """重試收尾前清掉上一次失敗的訊息，免得與這次的進度混在一起。"""
    if template.error_message:
        template.error_message = None
        template_repo.touch(session=session, template=template)


async def cancel_update_cycle(
    *, session: Session, user: User, template_id: uuid.UUID
) -> TaskRecord:
    template = await run_in_threadpool(
        _prepare_update_cancel, session, user, template_id
    )
    return await enqueue_task(
        session=session,
        task_type=TASK_UPDATE_CANCEL,
        user_id=user.id,
        template_id=template.id,
        payload={
            "template_id": str(template.id),
            "temp_vmid": template.source_vmid,
            "pve_vmid": template.pve_vmid,
            "resource_type": template.resource_type,
            "node": template.node,
        },
    )


def _prepare_update_cancel(
    session: Session, user: User, template_id: uuid.UUID
) -> VMTemplate:
    template = get_or_404(session, template_id)
    _require_owner(user, template)
    if template.status != VMTemplateStatus.updating:
        raise ConflictError(t("template.notInUpdateCycle"))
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
    """優雅關機，逾時強制斷電；仍停不下來就放棄（convert/delete 都要求 stopped）。"""
    status = proxmox_ops.get_status(node, vmid, resource_type)
    if status.get("status") == "stopped":
        return
    proxmox_ops.control(node, vmid, resource_type, "shutdown")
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
    """輪詢 agent ping 直到回應或逾時（開機後 agent 起來需時）。"""
    from app.infrastructure.proxmox import guest

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if guest.ping_qemu_agent(node, vmid):
            return True
        time.sleep(_POLL_INTERVAL_SECONDS)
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
                logger.warning(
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
            logger.warning(
                "cloud-init reset failed for VM %d (exit %d): %s",
                vmid,
                code,
                (err or "").strip()[:300],
            )
            return False
        return True
    except Exception as exc:
        logger.warning("cloud-init reset skipped for VM %d: %s", vmid, exc)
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


def _parse_disk_size_gb(raw: str) -> int | None:
    match = re.search(r"size=(\d+)([MGT]?)", raw)
    if match is None:
        return None
    value = int(match.group(1))
    unit = match.group(2) or "G"
    if unit == "M":
        return max(1, (value + 1023) // 1024)
    if unit == "T":
        return value * 1024
    return value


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
) -> None:
    """轉範本前剝離 hostpci 直通裝置（best-effort，失敗不擋轉換）。

    範本不該綁實體 PCI 裝置：克隆機繼承 raw passthrough / SR-IOV VF 會
    導致同裝置只能一台開機、跨節點開機失敗，且 GPU 用量掃描（見
    gpu_service._build_usage_map）會把範本與克隆機都算進佔用，繞過
    申請流程。僅 qemu 有 hostpci；LXC 直接略過。
    """
    if resource_type != "qemu":
        return
    try:
        config = proxmox_ops.get_config(node, vmid, resource_type)
        keys = [f"hostpci{i}" for i in range(16) if config.get(f"hostpci{i}")]
        if not keys:
            return
        proxmox_ops.update_config(node, vmid, resource_type, delete=",".join(keys))
        logger.info(
            "Stripped %s from VM %d before template convert",
            ",".join(keys),
            vmid,
        )
    except Exception as exc:
        logger.warning("hostpci strip skipped for VM %d: %s", vmid, exc)


def _set_template_error(
    template_id: uuid.UUID,
    error: str,
    *,
    status: VMTemplateStatus | None = None,
) -> None:
    """記錄錯誤訊息；status 為 None 時保留原狀態。"""
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is None:
            return
        if status is not None:
            template.status = status
        template.error_message = error[:1000]
        template_repo.touch(session=session, template=template)


def run_convert_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """建立範本：重設 cloud-init → 關機 → 鎖定母機 → 標記 ready、移除母機 Resource。"""
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    try:
        report_progress(task_id, 10)
        cloud_init_reset = _reset_cloud_init_state(node, pve_vmid, resource_type)
        guest_cloud_init = _probe_guest_cloud_init(node, pve_vmid, resource_type)
        report_progress(task_id, 25)
        _ensure_stopped(node, pve_vmid, resource_type)
        report_progress(task_id, 40)
        # 關機後才剝離，避免變更卡在 pending 被一起帶進範本
        _strip_hostpci_for_convert(node, pve_vmid, resource_type)
        report_progress(task_id, 60)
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
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is not None:
            template.status = VMTemplateStatus.ready
            template.error_message = None
            if detected_disk is not None:
                template.default_disk = detected_disk
            if password_settable is not None:
                template.password_settable = password_settable
            template_repo.touch(session=session, template=template, commit=False)
        # 母機已成為範本母機，從資源列表移除（克隆端會重新配置 IP/防火牆）
        resource = session.get(Resource, pve_vmid)
        if resource is not None:
            session.delete(resource)
        # 母機網路資源一併回收：IP 若留在已配置狀態會永久佔用，gateway
        # 上殘留的 NAT 埠轉發在 IP 重配給別台 VM 後會導流到新住戶
        try:
            from app.services.network import ip_management_service

            ip_management_service.release_ip(session, pve_vmid)
        except Exception as exc:
            logger.warning("Failed to release IP for VM %s: %s", pve_vmid, exc)
        try:
            from app.services.network import nat_service

            nat_service.remove_nat_rules_for_vmid(session, pve_vmid)
        except Exception as exc:
            logger.warning("Failed to remove NAT rules for VM %s: %s", pve_vmid, exc)
        # 母機若來自申請單，一併標為已消耗；否則排程器會反覆嘗試
        # 啟動範本，資源頁也會把申請單復活成「建立失敗」placeholder
        from app.services.resource import resource_service

        resource_service.mark_linked_request_consumed(
            session=session,
            vmid=pve_vmid,
            marker=RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
        )
        session.commit()
    return {"vmid": pve_vmid, "cloud_init_reset": cloud_init_reset}


def run_delete_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """刪除範本：PVE 端存在才刪，成功後標記 deleted（軟刪除保留紀錄）。"""
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    try:
        report_progress(task_id, 10)
        try:
            proxmox_ops.find_vm_template(pve_vmid)
            exists = True
        except NotFoundError:
            exists = False
        if exists:
            proxmox_ops.unprotect_template_guest(node, pve_vmid, resource_type)
            proxmox_ops.delete_resource(node, pve_vmid, resource_type)
        report_progress(task_id, 90)
    except Exception as exc:
        # 刪除失敗不改變狀態（範本仍可用），只記錄錯誤
        _set_template_error(template_id, str(exc))
        raise
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is not None:
            template.status = VMTemplateStatus.deleted
            template.error_message = None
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
    """更新循環第一步：full clone 出暫存母機並登記為擁有者的 Resource。"""
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    from app.services.proxmox.provisioning_service import allocate_free_vmid

    try:
        with proxmox_ops.vmid_allocation_lock():
            # next_vmid 只讀 PVE 的 nextid；排程已在 DB 預留、尚未 clone 的 VMID
            # 也要跳過，否則會和那台機器撞號
            with Session(engine) as vmid_session:
                new_vmid = allocate_free_vmid(vmid_session)
            report_progress(task_id, 10)
            clone_name = _update_temp_vm_name(pve_vmid)
            pool = get_proxmox_settings_for_node(node).pool_name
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
        report_progress(task_id, 80)
    except Exception as exc:
        # 克隆失敗 → 回復 ready，讓使用者可重新發起
        _set_template_error(template_id, str(exc), status=VMTemplateStatus.ready)
        raise
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is not None:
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
        session.commit()
    return {"vmid": new_vmid}


def run_update_convert_task(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """更新循環收尾：暫存機轉範本 → 汰換舊版 → DB 換 vmid、版本 +1。"""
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
        report_progress(task_id, 10)
        cloud_init_reset = _reset_cloud_init_state(node, temp_vmid, resource_type)
        guest_cloud_init = _probe_guest_cloud_init(node, temp_vmid, resource_type)
        report_progress(task_id, 25)
        _ensure_stopped(node, temp_vmid, resource_type)
        report_progress(task_id, 40)
        # 修改期間可能掛上 GPU：與建立範本一樣在關機後剝離
        _strip_hostpci_for_convert(node, temp_vmid, resource_type)
        report_progress(task_id, 55)
        proxmox_ops.protect_template_guest(node, temp_vmid, resource_type)
        report_progress(task_id, 70)
    except Exception as exc:
        # 保持 updating：使用者可修好後重試 finish，或 cancel 丟棄暫存機
        _set_template_error(template_id, str(exc))
        raise
    warning: str | None = None
    try:
        proxmox_ops.unprotect_template_guest(node, old_pve_vmid, resource_type)
        proxmox_ops.delete_resource(node, old_pve_vmid, resource_type)
    except Exception as exc:  # 舊版可能仍有 linked clone 子機，容忍失敗
        warning = f"舊版範本 {old_pve_vmid} 刪除失敗: {exc}"
    report_progress(task_id, 90)
    detected_disk = _detect_template_disk_gb(node, temp_vmid, resource_type)
    # 更新循環裡可能裝上或移除 cloud-init，重新偵測
    password_settable = _detect_password_settable(
        node, temp_vmid, resource_type, guest_cloud_init
    )
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is not None:
            template.pve_vmid = temp_vmid
            template.source_vmid = temp_vmid
            template.version += 1
            template.status = VMTemplateStatus.ready
            template.error_message = warning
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
        # 暫存機已轉為範本，撤下資源列表紀錄
        temp_resource = session.get(Resource, temp_vmid)
        if _is_own_temp_resource(
            temp_resource, template.owner_id if template is not None else None
        ):
            session.delete(temp_resource)
        session.commit()
    result: dict[str, Any] = {
        "vmid": temp_vmid,
        "cloud_init_reset": cloud_init_reset,
    }
    if warning:
        result["warning"] = warning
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


def run_update_cancel_task(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """取消更新循環：銷毀暫存母機（若已產生），範本回復 ready。"""
    template_id = uuid.UUID(payload["template_id"])
    pve_vmid = int(payload["pve_vmid"])
    resource_type = _as_resource_type(payload["resource_type"])
    node = str(payload["node"])
    raw_temp = payload.get("temp_vmid")
    temp_vmid = int(raw_temp) if raw_temp is not None else None
    removed = False
    try:
        report_progress(task_id, 10)
        if temp_vmid is not None and temp_vmid != pve_vmid:
            # 只刪確認仍是這次更新的暫存母機；已不存在或 VMID 已被別台
            # 機器接走（暫存母機先被刪掉）時只重設 DB 狀態
            with Session(engine) as session:
                template = session.get(VMTemplate, template_id)
                is_temp = _is_update_temp_vm(
                    session,
                    owner_id=template.owner_id if template is not None else None,
                    pve_vmid=pve_vmid,
                    temp_vmid=temp_vmid,
                )
            if is_temp:
                _ensure_stopped(node, temp_vmid, resource_type)
                proxmox_ops.delete_resource(node, temp_vmid, resource_type)
                removed = True
            else:
                logger.warning(
                    "Template %s update cancel: VMID %s is no longer the "
                    "update clone; leaving it untouched",
                    template_id,
                    temp_vmid,
                )
        report_progress(task_id, 80)
    except Exception as exc:
        _set_template_error(template_id, str(exc))
        raise
    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is not None:
            template.status = VMTemplateStatus.ready
            template.source_vmid = None
            template.error_message = None
            template_repo.touch(session=session, template=template, commit=False)
        if temp_vmid is not None and temp_vmid != pve_vmid:
            temp_resource = session.get(Resource, temp_vmid)
            if _is_own_temp_resource(
                temp_resource,
                template.owner_id if template is not None else None,
            ):
                session.delete(temp_resource)
        session.commit()
    return {"vmid": pve_vmid, "temp_removed": removed}
