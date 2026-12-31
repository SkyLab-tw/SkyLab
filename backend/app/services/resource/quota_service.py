"""配額計算與執法 I/O 層（純函式在 quota_policy）。

用量來源：DB resources 表中的個人資源決定 vmid 與台數；班級持有的
教學資源與快速練習的機器不計入個人配額。specs 取自 PVE cluster/resources
（maxcpu / maxmem / maxdisk，單次呼叫）。
PVE 不可用時 fail-open（記 ERROR、放行），不阻斷 provisioning；其他錯誤一律往上拋。
管理員沒有配額：有效配額一律無限制，所有執法點直接放行，也不能替管理員設個人配額。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import timedelta
from typing import Any, Generic, TypeVar

from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core import metrics
from app.core.db import engine
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import AppError, ConflictError, NotFoundError, ProxmoxError
from app.models import (
    AIModelLimit,
    AuditAction,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    QuotaConfig,
    Resource,
    ResourceQuota,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TaskRecordStatus,
    User,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
)
from app.models.base import get_datetime_utc
from app.models.trash import with_trashed
from app.schemas import ResourceQuotaCreate, ResourceQuotaUpdate
from app.services.proxmox import proxmox_service
from app.services.resource.quota_policy import (
    NO_QUOTA,
    AIQuotaConfig,
    EffectiveQuota,
    QuotaUsage,
    check_quota_delta,
    is_unlimited,
    resolve_ai_model_limit,
    resolve_effective_quota,
)
from app.services.user import audit_service

logger = logging.getLogger(__name__)

_MIB = 1024**2
_GIB = 1024**3
_QUOTA_CONFIG_ID = 1


def _ceil_gib(value: int) -> int:
    """bytes 無條件進位成 GiB：PVE 對執行中的 LXC 回報的 maxdisk 會比設定的
    rootfs 略小，捨去會每台少算至少 1 GB（與 provisioning／gpu_assignment 一致）。"""
    return -(-int(value) // _GIB)


# 只有 PVE／連線類錯誤才 fail-open；資料庫與程式錯誤一律往上拋。
_PVE_UNAVAILABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (ProxmoxError, OSError)


def _global_quota_row(session: Session) -> QuotaConfig | None:
    """純讀取全域預設配額 singleton。

    刻意不 lazy-create：這條路徑會被 check_quota 在 provisioning 途中呼叫，
    一旦在此 commit 就會把呼叫端未完成的交易一起提交。列不存在時由
    quota_policy 退回內建預設。
    """
    return session.get(QuotaConfig, _QUOTA_CONFIG_ID)


def get_global_quota(session: Session) -> QuotaConfig:
    """管理 API 用：取得 singleton，不存在則以內建預設建立。

    兩邊同時第一次建立時，後 commit 的一方會撞主鍵：捕捉 ``IntegrityError``
    後 rollback 並重新讀取先寫入的那一列，而不是把例外往外拋。
    """
    config = _global_quota_row(session)
    if config is None:
        config = QuotaConfig(id=_QUOTA_CONFIG_ID)
        session.add(config)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            config = _global_quota_row(session)
            if config is None:
                raise
            return config
        session.refresh(config)
    return config


def update_global_quota(session: Session, data: dict[str, Any]) -> QuotaConfig:
    """partial 更新全域預設配額；None 與未知欄位一律忽略。"""
    config = get_global_quota(session)
    for key, value in data.items():
        if value is not None and hasattr(config, key):
            setattr(config, key, value)
    now = get_datetime_utc()
    # Windows 的系統時鐘可能讓連續兩次 datetime.now() 取得相同值；API 的
    # updated_at 必須保持單調遞增，否則快取與前端變更偵測會漏掉這次更新。
    if config.updated_at is not None and now <= config.updated_at:
        now = config.updated_at + timedelta(microseconds=1)
    config.updated_at = now
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


def _quota_for_user(session: Session, user_id: uuid.UUID) -> ResourceQuota | None:
    return session.exec(
        select(ResourceQuota).where(ResourceQuota.user_id == user_id)
    ).first()


def list_user_quotas(session: Session) -> list[ResourceQuota]:
    """管理 API：列出所有個人配額。"""
    return list(session.exec(select(ResourceQuota)).all())


def create_user_quota(
    session: Session, body: ResourceQuotaCreate, *, actor_id: uuid.UUID
) -> ResourceQuota:
    """建立個人配額；使用者不存在 404，已有配額 409。配額與稽核同一筆交易。"""
    target = session.get(User, body.user_id)
    if target is None:
        raise NotFoundError("User not found")
    if is_admin(target):
        raise ConflictError(t("quotas.adminUnlimited"))
    if _quota_for_user(session, body.user_id) is not None:
        raise ConflictError(t("quotas.alreadyExists"))

    quota = ResourceQuota(
        user_id=body.user_id,
        max_cpu_cores=body.max_cpu_cores,
        max_memory_mb=body.max_memory_mb,
        max_disk_gb=body.max_disk_gb,
        max_instances=body.max_instances,
    )
    try:
        session.add(quota)
        audit_service.log_action(
            session=session,
            user_id=actor_id,
            action=AuditAction.config_update,
            details=f"Created user quota for {body.user_id}",
            commit=False,
        )
        session.commit()
    except IntegrityError as exc:
        # 兩個請求同時建立同一使用者的配額時，先查後建擋不住：寫稽核紀錄的
        # flush 或 commit 撞上 uq_resource_quotas_user_id。回滾後重查，已有
        # 配額就是 409，不是伺服器錯誤。
        session.rollback()
        if _quota_for_user(session, body.user_id) is not None:
            raise ConflictError(t("quotas.alreadyExists")) from exc
        raise
    session.refresh(quota)
    return quota


def _get_user_quota_or_404(session: Session, quota_id: uuid.UUID) -> ResourceQuota:
    quota = session.get(ResourceQuota, quota_id)
    if quota is None:
        raise NotFoundError("Quota not found")
    return quota


def update_user_quota(
    session: Session,
    quota_id: uuid.UUID,
    body: ResourceQuotaUpdate,
    *,
    actor_id: uuid.UUID,
) -> ResourceQuota:
    """partial 更新個人配額。

    exclude_none 必須保留：欄位送 null 時不可把 NOT NULL 欄位寫成 None
    （否則 commit 時 IntegrityError → 500）。
    """
    quota = _get_user_quota_or_404(session, quota_id)
    for field, value in body.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(quota, field, value)
    session.add(quota)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.config_update,
        details=f"Updated quota {quota_id}",
        commit=False,
    )
    session.commit()
    session.refresh(quota)
    return quota


def delete_user_quota(
    session: Session, quota_id: uuid.UUID, *, actor_id: uuid.UUID
) -> None:
    """刪除個人配額（之後回退全域預設）。"""
    quota = _get_user_quota_or_404(session, quota_id)
    session.delete(quota)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.config_update,
        details=f"Deleted quota {quota_id}",
        commit=False,
    )
    session.commit()


def _in_live_practice() -> ColumnElement[bool]:
    """``Resource`` 這一列是不是還沒回收完的快速練習的機器（SQL 條件）。

    快速練習機器的 ``allocation_scope`` 也是 personal，只能從申請單連回練習。
    用 EXISTS 比對：沒有申請單的機器（``request_id`` 為 NULL，例如範本克隆）
    一律不是快速練習，不會像 ``NOT IN`` 那樣被整列濾掉。

    只認還沒回收完的練習，和 ``deletion_service`` 不准單台刪除的條件一致：練習
    回收完就不會再有人來收，萬一留下機器，就跟個人機器一樣算進配額。
    """
    return (
        select(QuickPracticeSessionMachine.id)
        .join(
            QuickPracticeSession,
            col(QuickPracticeSession.id) == col(QuickPracticeSessionMachine.session_id),
        )
        .where(
            col(QuickPracticeSessionMachine.vm_request_id) == col(Resource.request_id),
            QuickPracticeSession.status != "reclaimed",
        )
        .correlate(Resource)
        .exists()
    )


def _owned_vmids(session: Session, user_id: uuid.UUID) -> list[int]:
    """算進配額的機器：班級與快速練習的機器除外。

    資源回收桶裡的也算：磁碟還佔在 PVE 上，永久刪除才釋放。
    """
    return [
        int(v)
        for v in session.exec(
            with_trashed(
                select(Resource.vmid).where(
                    Resource.user_id == user_id,
                    Resource.allocation_scope == "personal",
                    ~_in_live_practice(),
                )
            )
        ).all()
    ]


def _is_admin_user(session: Session, user_id: uuid.UUID) -> bool:
    user = session.get(User, user_id)
    return user is not None and is_admin(user)


def get_effective_quota(session: Session, user_id: uuid.UUID) -> EffectiveQuota:
    """管理員一律無限制（就算資料表裡留著舊的個人配額也不套用）。"""
    if _is_admin_user(session, user_id):
        return NO_QUOTA
    return resolve_effective_quota(
        _quota_for_user(session, user_id), _global_quota_row(session)
    )


# provisioning 預設值（與 provisioning_service 的 `or 8` / `or 20` 一致）
_DEFAULT_LXC_DISK_GB = 8
_DEFAULT_VM_DISK_GB = 20
# 快速練習申請單的 request_kind（vm_request_service.create_quick_practice_request）
_QUICK_PRACTICE_REQUEST_KIND = "quick_template"


def _is_quick_practice_request(request: Any) -> bool:
    """快速練習的申請單不計入個人配額（建好的機器見 ``_in_live_practice``）。

    這種單只有 ``quick_practice.launch`` 建得出來，數量由同時一組、24 小時 3 次與
    叢集容量預檢管；一般申請送 ``mode=quick_template`` 會被拒絕。
    """
    return getattr(request, "request_kind", None) == _QUICK_PRACTICE_REQUEST_KIND


def request_specs(request: Any) -> tuple[int, int, int]:
    """申請單會佔用的 (cores, memory_mb, disk_gb)。"""
    if str(getattr(request, "resource_type", "") or "") == "lxc":
        disk_gb = int(getattr(request, "rootfs_size", None) or _DEFAULT_LXC_DISK_GB)
    else:
        disk_gb = int(getattr(request, "disk_size", None) or _DEFAULT_VM_DISK_GB)
    return (
        int(getattr(request, "cores", 0) or 0),
        int(getattr(request, "memory", 0) or 0),
        disk_gb,
    )


def _request_status_value(request: Any) -> Any:
    return getattr(getattr(request, "status", None), "value", getattr(request, "status", None))


def _is_earlier_than(request: Any, before_request: Any) -> bool:
    """``request`` 是否比 ``before_request`` 更早送出（created_at，相同時間以 id 排序）。

    兩邊任一邊沒有 created_at 時無法判斷先後，保守地視為更早（計入）。
    """
    before_created = getattr(before_request, "created_at", None)
    if before_created is None:
        return True
    created = getattr(request, "created_at", None)
    if created is None:
        return True
    if created != before_created:
        return created < before_created
    before_id = getattr(before_request, "id", None)
    request_id = getattr(request, "id", None)
    if before_id is None or request_id is None:
        return True
    return request_id < before_id


def _reserved_by_requests(
    session: Session,
    user_id: uuid.UUID,
    *,
    exclude_request_id: uuid.UUID | None = None,
    before_request: Any | None = None,
) -> tuple[int, int, int, int]:
    """尚未佈建的申請單已預約的資源，回傳 (cores, memory_mb, disk_gb, 張數)。

    待審核／已核准但還沒拿到 vmid 的申請單，在 PVE 上還看不到，但核准之後
    一定會變成機器。不計入的話，使用者可以一次送十張單把配額整個繞過去；
    台數（max_instances）同理，每張單都預約一台，並行克隆中的單彼此也要互相計入。

    使用時段內一直佔著；時段結束還沒開出機器就不再建立（排程只在時段內
    佈建，``vm_request_expiry_service`` 會把它標成 expired），所以不再計入。
    clone 已經在跑（provisioning running）的仍計入，機器隨時會出現。沒有結束
    時間的申請（immediate 模式）沒有時段可結束，保守地一直計入。

    ``before_request`` 只給佈建前檢查用：只計入比自己更早送出且已核准的單。
    若把所有其他單都算進去，兩張同時送出的單會互相擋死（每張都因另一張而
    超額）；先到的單看不到後到的單、後到的單看得到先到的單，超額時先到的
    能完成。送單時的檢查不傳這個參數，仍把所有待審核／已核准的單算進去。
    """
    now = get_datetime_utc()
    statement = select(VMRequest).where(
        VMRequest.user_id == user_id,
        col(VMRequest.status).in_(
            [VMRequestStatus.pending, VMRequestStatus.approved]
        ),
        col(VMRequest.vmid).is_(None),
        or_(
            col(VMRequest.end_at).is_(None),
            col(VMRequest.end_at) > now,
            col(VMRequest.provisioning_status) == VMProvisioningStatus.running,
        ),
    )
    if before_request is not None:
        before_created = getattr(before_request, "created_at", None)
        before_id = getattr(before_request, "id", None)
        if before_created is not None:
            if before_id is not None:
                statement = statement.where(
                    or_(
                        col(VMRequest.created_at) < before_created,
                        and_(
                            col(VMRequest.created_at) == before_created,
                            col(VMRequest.id) < before_id,
                        ),
                    )
                )
            else:
                statement = statement.where(
                    col(VMRequest.created_at) < before_created
                )
        statement = statement.where(
            col(VMRequest.status) == VMRequestStatus.approved
        )
    if exclude_request_id is not None:
        statement = statement.where(VMRequest.id != exclude_request_id)
    cores = memory_mb = disk_gb = count = 0
    for request in session.exec(statement).all():
        if before_request is not None:
            status = _request_status_value(request)
            if status is not None and status != VMRequestStatus.approved.value:
                continue
            if not _is_earlier_than(request, before_request):
                continue
        # 建好的快速練習機器不計入個人配額，建立中的這幾張申請單同樣不能先被
        # 算成個人預約。
        if _is_quick_practice_request(request):
            continue
        req_cores, req_memory, req_disk = request_specs(request)
        cores += req_cores
        memory_mb += req_memory
        disk_gb += req_disk
        count += 1
    return cores, memory_mb, disk_gb, count


def spec_change_delta(request: Any) -> tuple[int, int, int]:
    """規格調整申請會多佔用的 (cores, memory_mb, disk_gb)；調小或沒動的欄位算 0。"""

    def grow(requested: Any, current: Any) -> int:
        if requested is None:
            return 0
        return max(0, int(requested) - int(current or 0))

    return (
        grow(getattr(request, "requested_cpu", None), getattr(request, "current_cpu", None)),
        grow(
            getattr(request, "requested_memory", None),
            getattr(request, "current_memory", None),
        ),
        grow(getattr(request, "requested_disk", None), getattr(request, "current_disk", None)),
    )


def _reserved_by_spec_changes(
    session: Session,
    user_id: uuid.UUID,
    *,
    exclude_spec_request_id: uuid.UUID | None = None,
) -> tuple[int, int, int]:
    """尚未套用的規格調整申請預約的增量，回傳 (cores, memory_mb, disk_gb)。

    待審核／已核准但還沒套用成功的申請，PVE 上的規格還是舊的。不計入的話，
    每台機器各送一張調大的單，單張看都沒超過，核准後加起來就超過配額。
    套用成功（applied_at 有值）後 PVE 已是新規格，不再重複計算。
    """
    statement = select(SpecChangeRequest).where(
        SpecChangeRequest.user_id == user_id,
        col(SpecChangeRequest.status).in_(
            [SpecChangeRequestStatus.pending, SpecChangeRequestStatus.approved]
        ),
        col(SpecChangeRequest.applied_at).is_(None),
        col(SpecChangeRequest.resource_vmid).is_not(None),
        SpecChangeRequest.change_type != SpecChangeType.expiry,
    )
    if exclude_spec_request_id is not None:
        statement = statement.where(SpecChangeRequest.id != exclude_spec_request_id)
    cores = memory_mb = disk_gb = 0
    for request in session.exec(statement).all():
        req_cores, req_memory, req_disk = spec_change_delta(request)
        cores += req_cores
        memory_mb += req_memory
        disk_gb += req_disk
    return cores, memory_mb, disk_gb


_CLONE_TASK_TYPE = "template.clone"


def _is_pending_clone_record(record: Any) -> bool:
    """是不是排隊中／執行中的範本克隆任務（不只看 SQL：測試替身會回傳別的列）。"""
    if getattr(record, "task_type", None) != _CLONE_TASK_TYPE:
        return False
    status = getattr(getattr(record, "status", None), "value", getattr(record, "status", None))
    return status in (TaskRecordStatus.queued.value, TaskRecordStatus.running.value)


def _clone_task_specs(record: Any, template: Any) -> tuple[int, int, int]:
    """克隆任務會開出來的 (cores, memory_mb, disk_gb)。

    payload 沒填時沿用範本預設規格（與 clone_service 的取法一致）；範本也
    沒填磁碟時用與申請單相同的預設值。cores／memory 查不到就當 0，台數
    仍照樣計入。
    """
    payload = getattr(record, "payload", None)
    if not isinstance(payload, dict):
        payload = {}

    def _pick(key: str, template_attr: str) -> int | None:
        value = payload.get(key) or getattr(template, template_attr, None)
        return int(value) if value else None

    cores = _pick("cores", "default_cores")
    memory = _pick("memory", "default_memory")
    disk = _pick("disk", "default_disk")
    if disk is None:
        disk = (
            _DEFAULT_LXC_DISK_GB
            if getattr(template, "resource_type", None) == "lxc"
            else _DEFAULT_VM_DISK_GB
        )
    return cores or 0, memory or 0, disk or 0


def _clone_allocated_vmid(record: Any) -> int | None:
    """克隆任務 payload 裡已配到的 VMID（IP 配發後就寫入），沒有則回 None。"""
    payload = getattr(record, "payload", None)
    if not isinstance(payload, dict):
        return None
    try:
        return int(payload.get("allocated_vmid"))
    except (TypeError, ValueError):
        return None


def _reserved_by_clones(
    session: Session,
    user_id: uuid.UUID,
    *,
    exclude_task_id: uuid.UUID | None = None,
    owned_vmids: Collection[int] | None = None,
) -> tuple[int, int, int, int]:
    """排隊中／執行中的範本克隆已預約的資源，回傳 (cores, memory_mb, disk_gb, 台數)。

    範本克隆不建立申請單，Resource 列要等克隆與重配置全部完成才寫入；只看
    已佈建機器與申請單的話，送出後數分鐘內用量完全看不到這些機器，連續送出
    就能繞過配額。這裡把 queued／running 的克隆任務算進去，與未佈建的
    申請單同一套邏輯。完成或失敗的任務不再計入（完成後機器會出現在
    PVE 清單裡，失敗則不會開出機器）。

    Resource 寫入 commit 之後、任務標成 succeeded 之前，任務仍是 running：
    ``allocated_vmid`` 已在使用者已擁有的機器裡時，那台已由已佈建用量計入，
    再算一次預約會重複計算，故略過這類任務。
    """
    statement = select(TaskRecord).where(
        TaskRecord.user_id == user_id,
        TaskRecord.task_type == _CLONE_TASK_TYPE,
        col(TaskRecord.status).in_(
            [TaskRecordStatus.queued, TaskRecordStatus.running]
        ),
    )
    if exclude_task_id is not None:
        statement = statement.where(TaskRecord.id != exclude_task_id)
    records = [
        record
        for record in session.exec(statement).all()
        if _is_pending_clone_record(record)
        and getattr(record, "id", None) != exclude_task_id
    ]
    if not records:
        return 0, 0, 0, 0
    if any(_clone_allocated_vmid(record) is not None for record in records):
        owned = (
            set(owned_vmids)
            if owned_vmids is not None
            else set(_owned_vmids(session, user_id))
        )
        if owned:
            records = [
                record
                for record in records
                if _clone_allocated_vmid(record) not in owned
            ]
            if not records:
                return 0, 0, 0, 0
    template_ids = {
        record.template_id
        for record in records
        if getattr(record, "template_id", None) is not None
    }
    templates_by_id: dict[Any, Any] = {}
    if template_ids:
        for template in session.exec(
            select(VMTemplate).where(col(VMTemplate.id).in_(template_ids))
        ).all():
            # 只認範本列（有 default_* 欄位），避免測試替身回傳別的列被誤認。
            if hasattr(template, "default_cores") and hasattr(template, "default_disk"):
                templates_by_id[getattr(template, "id", None)] = template
    cores = memory_mb = disk_gb = 0
    for record in records:
        req_cores, req_memory, req_disk = _clone_task_specs(
            record, templates_by_id.get(getattr(record, "template_id", None))
        )
        cores += req_cores
        memory_mb += req_memory
        disk_gb += req_disk
    return cores, memory_mb, disk_gb, len(records)


def get_usage(
    session: Session,
    user_id: uuid.UUID,
    *,
    cluster_resources: list[dict[str, Any]] | None = None,
    exclude_request_id: uuid.UUID | None = None,
    exclude_spec_request_id: uuid.UUID | None = None,
    exclude_clone_task_id: uuid.UUID | None = None,
    before_request: Any | None = None,
) -> QuotaUsage:
    """已佈建機器（PVE 實況）＋ 尚未佈建的申請單 ＋ 尚未套用的規格調整 ＋
    排隊中／執行中的範本克隆（DB 預約）。

    ``exclude_request_id``／``exclude_spec_request_id``／``exclude_clone_task_id``
    給「正要處理這張單」的呼叫端把自己扣掉，否則同一張單會被算兩次
    （一次預約、一次增量）。``before_request`` 只給佈建前檢查用，見
    ``_reserved_by_requests``。

    DB 查詢先做、PVE 清單後取：資料庫錯誤要往上拋，呼叫端的 fail-open
    只能攔到 PVE 查詢失敗。
    """
    vmids = set(_owned_vmids(session, user_id))
    reserved_cores, reserved_memory, reserved_disk, reserved_count = (
        _reserved_by_requests(
            session,
            user_id,
            exclude_request_id=exclude_request_id,
            before_request=before_request,
        )
    )
    spec_cores, spec_memory, spec_disk = _reserved_by_spec_changes(
        session, user_id, exclude_spec_request_id=exclude_spec_request_id
    )
    clone_cores, clone_memory, clone_disk, clone_count = _reserved_by_clones(
        session,
        user_id,
        exclude_task_id=exclude_clone_task_id,
        owned_vmids=vmids,
    )
    listing = (
        cluster_resources
        if cluster_resources is not None
        else proxmox_service.list_all_resources(require_complete=True)
    )
    cores = memory_mb = disk_gb = 0
    for item in listing:
        if int(item.get("vmid") or 0) not in vmids:
            continue
        cores += int(item.get("maxcpu") or 0)
        memory_mb += int(item.get("maxmem") or 0) // _MIB
        disk_gb += _ceil_gib(int(item.get("maxdisk") or 0))
    return QuotaUsage(
        cpu_cores=cores + reserved_cores + spec_cores + clone_cores,
        memory_mb=memory_mb + reserved_memory + spec_memory + clone_memory,
        disk_gb=disk_gb + reserved_disk + spec_disk + clone_disk,
        instances=len(vmids) + reserved_count + clone_count,
    )


def check_quota(
    session: Session,
    user_id: uuid.UUID,
    *,
    delta_cores: int = 0,
    delta_memory_mb: int = 0,
    delta_disk_gb: int = 0,
    delta_instances: int = 0,
    exclude_spec_request_id: uuid.UUID | None = None,
    exclude_clone_task_id: uuid.UUID | None = None,
) -> None:
    """執法點呼叫；超限 raise ConflictError(409)。PVE 失敗 fail-open。"""
    quota = get_effective_quota(session, user_id)
    if is_unlimited(quota):
        return
    try:
        usage = get_usage(
            session,
            user_id,
            exclude_spec_request_id=exclude_spec_request_id,
            exclude_clone_task_id=exclude_clone_task_id,
        )
    except _PVE_UNAVAILABLE_EXCEPTIONS:
        logger.error(
            "Quota usage lookup failed for user %s; PVE unavailable, "
            "skipping enforcement",
            user_id,
            exc_info=True,
        )
        return
    violations = check_quota_delta(
        usage,
        quota,
        delta_cores=delta_cores,
        delta_memory_mb=delta_memory_mb,
        delta_disk_gb=delta_disk_gb,
        delta_instances=delta_instances,
    )
    if violations:
        raise ConflictError(t("quota.exceeded", violations="；".join(violations)))


def check_quota_for_existing_resource(
    session: Session, user_id: uuid.UUID, resource_info: dict[str, Any]
) -> None:
    """把一台已存在的機器算到 ``user_id`` 名下前的配額檢查（例如轉移擁有權）。

    ``resource_info`` 是 PVE cluster/resources 的單筆（maxcpu / maxmem /
    maxdisk 為 bytes）；缺值時規格增量當 0，但台數仍會 +1。
    """
    check_quota(
        session,
        user_id,
        delta_cores=int(resource_info.get("maxcpu") or 0),
        delta_memory_mb=int(resource_info.get("maxmem") or 0) // _MIB,
        delta_disk_gb=_ceil_gib(int(resource_info.get("maxdisk") or 0)),
        delta_instances=1,
    )


def check_quota_for_provision(session: Session, request: Any) -> None:
    """真正要開機器前的配額檢查（排程器 provisioning 路徑用）。

    這張申請單自己已經算在 ``get_usage`` 的「預約」裡，所以先把它排除，
    再用它的實際規格當增量；否則同一張單會被重複計算而永遠過不了。
    與 ``check_quota`` 一樣，PVE 查詢失敗時 fail-open（不阻斷佈建）。

    快速練習的申請單不計入個人配額，啟動時也沒有拿配額擋；這裡若再擋，整組會
    建到一半失敗、被整組回收。
    """
    if _is_quick_practice_request(request):
        return
    quota = get_effective_quota(session, request.user_id)
    if is_unlimited(quota):
        return
    try:
        usage = get_usage(
            session,
            request.user_id,
            exclude_request_id=request.id,
            before_request=request,
        )
    except _PVE_UNAVAILABLE_EXCEPTIONS:
        logger.error(
            "Quota usage lookup failed for user %s; PVE unavailable, "
            "skipping enforcement",
            request.user_id,
            exc_info=True,
        )
        return
    delta_cores, delta_memory_mb, delta_disk_gb = request_specs(request)
    violations = check_quota_delta(
        usage,
        quota,
        delta_cores=delta_cores,
        delta_memory_mb=delta_memory_mb,
        delta_disk_gb=delta_disk_gb,
        delta_instances=1,
    )
    if violations:
        raise ConflictError(t("quota.exceeded", violations="；".join(violations)))


__all__ = [
    "check_quota",
    "check_quota_for_existing_resource",
    "check_quota_for_provision",
    "spec_change_delta",
    "create_user_quota",
    "delete_user_quota",
    "get_effective_quota",
    "get_global_quota",
    "get_usage",
    "list_user_quotas",
    "request_specs",
    "update_global_quota",
    "update_user_quota",
]


# ── AI API 額度設定快取 ─────────────────────────────────────────────────────
#
# 生成請求的熱路徑不查 DB：quota_config 的 AI 欄位與 ai_model_limits 在程序內
# 快取 30 秒。到期時先用舊值、背景重新載入（single-flight，同時只有一次載入）；
# 管理員修改後 invalidate，下一個請求等待重新載入，直接套用新值。
# 載入失敗沿用舊值；從未載入成功時回 None，由呼叫端決定後備
# （quota_config → 內建預設；ai_model_limits → 不套模型上限）。

AI_SETTINGS_TTL_SECONDS = 30.0
# 載入失敗後多久再試；避免 DB 掛掉時每個請求都去打一次 DB。
AI_SETTINGS_RETRY_SECONDS = 5.0

_T = TypeVar("_T")
AIDBRunner = Callable[[Callable[[], Any]], Awaitable[Any]]


def load_ai_quota_config(session: Session) -> AIQuotaConfig | None:
    """讀 quota_config 的 AI 欄位；列不存在回 None（呼叫端用內建預設）。"""
    row = _global_quota_row(session)
    if row is None:
        return None
    return AIQuotaConfig(
        ai_rpm_student=int(row.ai_rpm_student),
        ai_rpm_teacher=int(row.ai_rpm_teacher),
        ai_max_in_progress=int(row.ai_max_in_progress),
    )


def load_ai_model_limits(session: Session) -> dict[str, int | None]:
    """讀全部模型每人上限，key 為小寫 alias；值為 None = 不限。"""
    rows = session.exec(select(AIModelLimit)).all()
    return {
        row.model.lower(): None if row.user_rpm is None else int(row.user_rpm)
        for row in rows
    }


class AISettingsCache(Generic[_T]):
    """程序內、single-flight 的設定快取（只在建立 task 的事件迴圈內重用）。"""

    def __init__(
        self,
        name: str,
        loader: Callable[[Session], _T],
        *,
        ttl_seconds: float = AI_SETTINGS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.loader = loader
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self.value: _T | None = None
        self.loaded = False
        self.valid = False
        self.until = 0.0
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._generation = 0
        # invalidate() 由同步路由在 threadpool 執行緒呼叫，get()／_load()
        # 則在事件迴圈執行緒上：所有狀態的讀寫都要在這把鎖內完成，否則
        # 兩個執行緒可以在同一組敘述之間切換（例如 get() 建立 task 後、
        # _task 被清成 None 再被拿去 shield）。
        self._lock = threading.RLock()

    def invalidate(self) -> None:
        """管理員修改後呼叫：下一個 get() 等待重新載入（失敗時仍沿用舊值）。

        修改前就開始的那次載入可能讀到舊資料，所以換一個世代、不再採用它的結果。
        """
        with self._lock:
            self._generation += 1
            self._task = None
            self.valid = False
            self.until = 0.0

    def reset(self) -> None:
        """測試用：回到從未載入的狀態。"""
        with self._lock:
            self.value = None
            self.loaded = False
            self.invalidate()
            self._task = None
            self._loop = None

    def _load_in_session(self) -> _T:
        with Session(engine) as session:
            return self.loader(session)

    async def _load(self, runner: AIDBRunner) -> None:
        with self._lock:
            generation = self._generation
        try:
            value = await runner(self._load_in_session)
        except Exception:
            with self._lock:
                if generation != self._generation:
                    return
                was_loaded = self.loaded
                self.valid = True
                self.until = self.clock() + AI_SETTINGS_RETRY_SECONDS
            metrics.AI_QUOTA_SETTINGS_LOAD_FAILURES.labels(setting=self.name).inc()
            if was_loaded:
                logger.warning(
                    "Reloading AI quota setting %s failed; keeping the last value",
                    self.name,
                    exc_info=True,
                )
            else:
                logger.warning(
                    "Loading AI quota setting %s failed and it was never loaded; "
                    "using the backend fallback",
                    self.name,
                    exc_info=True,
                )
            return
        with self._lock:
            if generation != self._generation:
                return
            self.value = value
            self.loaded = True
            self.valid = True
            self.until = self.clock() + self.ttl_seconds

    async def get(self, runner: AIDBRunner) -> _T | None:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._loop is not loop:
                self._task = None
                self._loop = loop
            if self.valid and self.clock() < self.until:
                return self.value
            if self._task is None or self._task.done():
                # 建立與取用 task 在同一把鎖內：invalidate() 不可能插在
                # 兩者之間把 self._task 清成 None。
                task = asyncio.create_task(self._load(runner))
                self._task = task
            else:
                task = self._task
            if self.valid and self.loaded:
                # 一般到期：先用舊值，背景那一次載入完成後就換新。
                return self.value
        await asyncio.shield(task)
        with self._lock:
            valid = self.valid
            value = self.value
        if not valid:
            # 等待中又被 invalidate：再等一次新世代的載入。
            return await self.get(runner)
        return value


ai_quota_config_cache: AISettingsCache[AIQuotaConfig | None] = AISettingsCache(
    "quota_config", load_ai_quota_config
)
ai_model_limits_cache: AISettingsCache[dict[str, int | None]] = AISettingsCache(
    "model_limits", load_ai_model_limits
)


# ── AI 模型每人上限（後台設定） ───────────────────────────────────────────────


def replace_ai_model_limits(
    session: Session, items: list[tuple[str, int | None]], *, actor_id: uuid.UUID
) -> tuple[dict[str, int | None], dict[str, int | None]]:
    """整批取代模型每人上限（alias 存小寫，沒列出的刪除＝回到預設）；回傳 (舊值, 新值)。

    user_rpm 為 None 存成 NULL（不限）。alias 不分大小寫不得重複（422）；
    呼叫端負責寫 audit 與清快取。
    """
    new: dict[str, int | None] = {}
    for model, user_rpm in items:
        key = model.strip().lower()
        if key in new:
            raise AppError(t("quotas.aiModelLimitDuplicate", model=model), 422)
        new[key] = user_rpm
    rows = {row.model: row for row in session.exec(select(AIModelLimit)).all()}
    old = {model: row.user_rpm for model, row in rows.items()}
    now = get_datetime_utc()
    for model, row in rows.items():
        if model not in new:
            session.delete(row)
    for model, user_rpm in new.items():
        existing = rows.get(model)
        if existing is None:
            session.add(
                AIModelLimit(
                    model=model, user_rpm=user_rpm, updated_at=now, updated_by=actor_id
                )
            )
        elif existing.user_rpm != user_rpm:
            existing.user_rpm = user_rpm
            existing.updated_at = now
            existing.updated_by = actor_id
            session.add(existing)
    return old, new


def merge_ai_model_limits(
    limits: dict[str, int | None], capacities: dict[str, int | None]
) -> list[dict[str, Any]]:
    """設定頁清單：以 LiteLLM 的模型為主合併 DB 設定；DB 有、LiteLLM 沒有的標下線。

    ``user_rpm`` 是生效值：沒有列 → 預設 20，NULL → None（不限），預設值只由
    ``resolve_ai_model_limit`` 決定。
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for alias, capacity in sorted(capacities.items()):
        key = alias.lower()
        seen.add(key)
        rows.append(
            {
                "model": alias,
                "user_rpm": resolve_ai_model_limit(alias, limits),
                "capacity_rpm": capacity,
                "online": True,
            }
        )
    for model, user_rpm in sorted(limits.items()):
        if model not in seen:
            rows.append(
                {
                    "model": model,
                    "user_rpm": user_rpm,
                    "capacity_rpm": None,
                    "online": False,
                }
            )
    return rows
