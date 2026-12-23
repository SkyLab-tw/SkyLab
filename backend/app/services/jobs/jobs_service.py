"""聚合多個 Job 來源並正規化為 JobItem。

設計策略：
- 直接查 DB（in-memory union + 排序），來源資料量在合理範圍內（最近 N 天）。
- 非 admin：依 user_id 過濾。
- 排序：依 updated_at desc，提供 limit/offset 分頁。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.core.i18n import t
from app.core.permissions import is_admin as _is_admin
from app.domain.resource_markers import (
    RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
    RESOURCE_DELETED_BY_USER_MARKER,
    RESOURCE_DELETED_ORPHAN_MARKER,
)
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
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
from app.schemas.jobs import (
    ACTIVE_JOB_STATUSES,
    JobDetail,
    JobItem,
    JobKind,
    JobsListResponse,
    JobStatus,
)

logger = logging.getLogger(__name__)


# 預設只回傳「最近 N 天」的歷史 job，避免 union 後資料量爆炸。
_HISTORY_WINDOW_DAYS = 30

# list_recent_for_user 的行程內短暫快取：/ws/jobs 每個分頁每 3 秒、REST 補位、
# Web Push 每 10 秒都會對同一位使用者重算一次（每次約 10 餘次查詢）。
# 同一位使用者開好幾個分頁時共用同一份結果；TTL 比 WS 間隔短，任務變化最多晚一輪。
_RECENT_CACHE_TTL_SECONDS = 2.5
_recent_cache_lock = threading.Lock()
_recent_cache: dict[tuple[Any, int, bool], tuple[float, JobsListResponse]] = {}


def clear_recent_jobs_cache() -> None:
    with _recent_cache_lock:
        _recent_cache.clear()
# 每個來源預先抓取的上限（避免一次拉太多）。
_PER_SOURCE_FETCH_LIMIT = 200


# ─── 狀態 mapping ─────────────────────────────────────────────────────────────

_VM_REQUEST_STATUS_MAP: dict[VMRequestStatus, JobStatus] = {
    VMRequestStatus.pending: JobStatus.pending,
    VMRequestStatus.approved: JobStatus.pending,        # 已核准、等待派發
    VMRequestStatus.rejected: JobStatus.failed,
    VMRequestStatus.cancelled: JobStatus.cancelled,
    VMRequestStatus.expired: JobStatus.cancelled,       # 時段過完沒人審，失效
}

def _spec_change_job_status(req: SpecChangeRequest) -> tuple[JobStatus, str | None]:
    """規格變更的正規化狀態與補充訊息。

    核准不再等於完成：規格要等申請人按「套用」、背景任務關機改完開機後
    才寫 applied_at。
    """
    if req.status == SpecChangeRequestStatus.pending:
        return JobStatus.pending, None
    if req.status == SpecChangeRequestStatus.rejected:
        return JobStatus.failed, None
    if req.status == SpecChangeRequestStatus.cancelled:
        return JobStatus.cancelled, None
    if req.applied_at is not None:
        return JobStatus.completed, req.apply_error  # 成功但可能帶警告（自動開機失敗）
    if req.apply_error:
        return JobStatus.failed, req.apply_error
    if req.apply_started_at is not None:
        if req.change_type == SpecChangeType.gpu:
            if req.target_node:
                return (
                    JobStatus.running,
                    f"套用中：關機 → 搬移到 {req.target_node} → 調整顯卡 → 開機",
                )
            return JobStatus.running, "套用中：關機 → 調整顯卡 → 開機"
        return JobStatus.running, "套用中：關機 → 改規格 → 開機"
    return JobStatus.blocked, "已核准，等待申請人按「套用」"

_TASK_RECORD_STATUS_MAP: dict[TaskRecordStatus, JobStatus] = {
    TaskRecordStatus.queued: JobStatus.pending,
    TaskRecordStatus.running: JobStatus.running,
    TaskRecordStatus.succeeded: JobStatus.completed,
    TaskRecordStatus.failed: JobStatus.failed,
}

# 與前端 TEMPLATE_TASK_LABEL 對齊
_TEMPLATE_TASK_TYPE_LABEL: dict[str, str] = {
    "template.convert": "轉換範本",
    "template.delete": "刪除範本",
    "template.update_clone": "更新循環：建立暫存母機",
    "template.update_convert": "更新循環：轉換新版",
    "template.update_cancel": "更新循環：取消",
    "template.clone": "克隆開通",
}

_DELETION_STATUS_MAP: dict[DeletionRequestStatus, JobStatus] = {
    DeletionRequestStatus.pending: JobStatus.pending,
    DeletionRequestStatus.running: JobStatus.running,
    DeletionRequestStatus.completed: JobStatus.completed,
    DeletionRequestStatus.failed: JobStatus.failed,
    DeletionRequestStatus.cancelled: JobStatus.cancelled,
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ─── 各來源 → JobItem ──────────────────────────────────────────────────────────


# 申請單被「消耗」（資源刪除 / 轉範本）時 mark_linked_request_consumed 會把
# marker 寫進 provisioning_error / review_comment 並標 failed（讓排程器停手）。
# 對使用者而言這不是失敗——機器曾成功開通，只是後續生命週期把申請單結束掉，
# 因此顯示層轉譯成「已結案」而非紅色錯誤。
_CONSUMED_REQUEST_MESSAGES = {
    RESOURCE_CONVERTED_TO_TEMPLATE_MARKER: "母機已轉為範本，申請單已結案",
    RESOURCE_DELETED_BY_USER_MARKER: "資源已由使用者刪除，申請單已結案",
    RESOURCE_DELETED_ORPHAN_MARKER: "資源紀錄已清理（PVE 端已不存在），申請單已結案",
}


def _consumed_request_message(req: VMRequest) -> str | None:
    return _CONSUMED_REQUEST_MESSAGES.get(
        req.provisioning_error or ""
    ) or _CONSUMED_REQUEST_MESSAGES.get(req.review_comment or "")


def _vm_request_to_job(req: VMRequest) -> JobItem:
    user_email = req.user.email if req.user else None
    title = f"開機申請：{req.hostname}（{req.cores} cores / {req.memory} MB）"
    status = _VM_REQUEST_STATUS_MAP.get(req.status, JobStatus.pending)
    consumed_message = _consumed_request_message(req)
    if req.status == VMRequestStatus.approved:
        if consumed_message:
            status = JobStatus.completed
        elif req.provisioning_status == VMProvisioningStatus.failed or req.provisioning_error:
            status = JobStatus.failed
        elif req.vmid is not None:
            status = JobStatus.completed
        elif req.provisioning_status == VMProvisioningStatus.running:
            status = JobStatus.running
    progress: int | None = None
    if status == JobStatus.completed:
        progress = 100
    elif status == JobStatus.running:
        progress = 60
    elif status == JobStatus.pending:
        progress = 0

    # 排程超時判斷：start_at 已過但仍在 pending / approved（尚未進入 provisioning）。
    # 開通後申請單仍停在 approved（coordinator 只寫 vmid），所以要另外排除
    # 已拿到 vmid、克隆中（running）與已完成的申請單，否則每張成功開通的
    # 排程申請都會被標成「仍未開始建立」。
    overdue = False
    overdue_minutes: int | None = None
    if (
        consumed_message is None
        and req.status in (VMRequestStatus.pending, VMRequestStatus.approved)
        and req.vmid is None
        and status in (JobStatus.pending, JobStatus.failed)
        and req.start_at is not None
    ):
        start_at_aware = _coerce_aware(req.start_at)
        if start_at_aware is not None:
            delta = (_now() - start_at_aware).total_seconds()
            if delta > 0:
                overdue = True
                overdue_minutes = int(delta // 60)

    base_message = (
        consumed_message or req.review_comment or req.provisioning_error
    )
    if overdue:
        overdue_label = (
            f"{overdue_minutes // 60} 小時"
            if overdue_minutes and overdue_minutes >= 60
            else f"{overdue_minutes or 0} 分鐘"
        )
        overdue_msg = f"排程開機時間已超時 {overdue_label}，仍未開始建立"
        message = f"{base_message}\n{overdue_msg}" if base_message else overdue_msg
    else:
        message = base_message

    return JobItem(
        id=f"vm_request:{req.id}",
        kind=JobKind.vm_request,
        title=title,
        status=status,
        progress=progress,
        message=message,
        user_id=req.user_id,
        user_email=user_email,
        created_at=_coerce_aware(req.created_at) or _now(),
        updated_at=_coerce_aware(req.reviewed_at) or _coerce_aware(req.created_at) or _now(),
        completed_at=_coerce_aware(req.reviewed_at) if status in {JobStatus.completed, JobStatus.failed, JobStatus.cancelled} else None,
        detail_url=f"/approvals/{req.id}",
        meta={
            "vmid": req.vmid,
            "hostname": req.hostname,
            "raw_status": req.status.value,
            "resource_type": req.resource_type,
            "start_at": _isoformat(req.start_at),
            "overdue": overdue,
            "overdue_minutes": overdue_minutes,
            "consumed": consumed_message is not None,
        },
    )


def _spec_change_to_job(req: SpecChangeRequest) -> JobItem:
    user_email = req.user.email if req.user else None
    title = f"規格變更：VMID {req.vmid}（{req.change_type.value}）"
    if req.direct:
        title += "（管理員直接調整）"
    status, status_message = _spec_change_job_status(req)
    progress = 100 if status == JobStatus.completed else (0 if status == JobStatus.pending else None)
    finished_at = (
        req.applied_at
        if status == JobStatus.completed
        else req.reviewed_at if status in {JobStatus.failed, JobStatus.cancelled} else None
    )
    last_touched = req.applied_at or req.apply_started_at or req.reviewed_at or req.created_at

    return JobItem(
        id=f"spec_change:{req.id}",
        kind=JobKind.spec_change,
        title=title,
        status=status,
        progress=progress,
        message=status_message or req.review_comment or req.reason,
        # 已套用而且帶 apply_error（例如自動開機失敗）才是警告；審核意見與申請理由不是
        warning=(req.apply_error or None) if status == JobStatus.completed else None,
        user_id=req.user_id,
        user_email=user_email,
        created_at=_coerce_aware(req.created_at) or _now(),
        updated_at=_coerce_aware(last_touched) or _now(),
        completed_at=_coerce_aware(finished_at) if finished_at else None,
        detail_url=f"/approvals/{req.id}",
        meta={
            "vmid": req.vmid,
            "raw_status": req.status.value,
            "change_type": req.change_type.value,
        },
    )


# ─── 來源查詢（已根據 user 過濾） ────────────────────────────────────────────


def _sees_all_jobs(user: User, *, own_only: bool) -> bool:
    """管理員預設看全站任務；``own_only`` 強制只看本人（Web Push 用）。"""
    if own_only:
        return False
    return _is_admin(user)


def _fetch_vm_requests(
    session: Session, *, user: User, since: datetime, own_only: bool = False
) -> list[JobItem]:
    """只回傳「進行中」與「最近結束」的 VM Request（避免 my-resources 整個倒灌進來）。"""
    is_admin = _sees_all_jobs(user, own_only=own_only)
    stmt = (
        select(VMRequest)
        .options(selectinload(VMRequest.user))
        .where(VMRequest.created_at >= since)
    )
    if not is_admin:
        stmt = stmt.where(VMRequest.user_id == user.id)
    stmt = stmt.order_by(VMRequest.created_at.desc()).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = session.exec(stmt).all()
    return [_vm_request_to_job(r) for r in rows]


def _fetch_spec_changes(
    session: Session, *, user: User, since: datetime, own_only: bool = False
) -> list[JobItem]:
    is_admin = _sees_all_jobs(user, own_only=own_only)
    stmt = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .where(SpecChangeRequest.created_at >= since)
    )
    if not is_admin:
        stmt = stmt.where(SpecChangeRequest.user_id == user.id)
    stmt = stmt.order_by(SpecChangeRequest.created_at.desc()).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = session.exec(stmt).all()
    return [_spec_change_to_job(r) for r in rows]


def _deletion_to_job(req: DeletionRequest, *, user_email: str | None = None) -> JobItem:
    name = req.name or f"VMID {req.vmid}"
    title = f"刪除 {name}"
    status = _DELETION_STATUS_MAP.get(req.status, JobStatus.pending)
    progress: int | None
    if status == JobStatus.completed:
        progress = 100
    elif status == JobStatus.running:
        progress = 50
    elif status == JobStatus.pending:
        progress = 0
    else:
        progress = None
    updated = (
        _coerce_aware(req.completed_at)
        or _coerce_aware(req.started_at)
        or _coerce_aware(req.created_at)
        or _now()
    )
    return JobItem(
        id=f"deletion:{req.id}",
        kind=JobKind.deletion,
        title=title,
        status=status,
        progress=progress,
        message=req.error_message,
        user_id=req.user_id,
        user_email=user_email,
        created_at=_coerce_aware(req.created_at) or _now(),
        updated_at=updated,
        completed_at=_coerce_aware(req.completed_at)
        if status in {JobStatus.completed, JobStatus.failed, JobStatus.cancelled}
        else None,
        detail_url=f"/jobs?focus=deletion:{req.id}",
        meta={
            "vmid": req.vmid,
            "node": req.node,
            "resource_type": req.resource_type,
            "raw_status": req.status.value,
            "purge": req.purge,
            "force": req.force,
        },
    )


def _fetch_deletions(
    session: Session, *, user: User, since: datetime, own_only: bool = False
) -> list[JobItem]:
    is_admin = _sees_all_jobs(user, own_only=own_only)
    stmt = (
        select(DeletionRequest)
        .options(selectinload(DeletionRequest.user))
        .where(DeletionRequest.created_at >= since)
    )
    if not is_admin:
        stmt = stmt.where(DeletionRequest.user_id == user.id)
    stmt = stmt.order_by(DeletionRequest.created_at.desc()).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = session.exec(stmt).all()
    return [
        _deletion_to_job(r, user_email=r.user.email if r.user else None)
        for r in rows
    ]


def _parse_json(value: dict | str | None) -> dict:
    """task_records.payload/result 已是 JSON 欄位；仍接受舊的字串形式。"""
    if not value:
        return {}
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


# 非範本的 arq 任務：task_type → Job 種類（其餘 task_type 一律視為範本任務）
_QUEUE_TASK_KINDS: dict[str, JobKind] = {
    "resource.reset": JobKind.resource_reset,
    "batch_provision.run": JobKind.batch_provision,
    "resource.backup": JobKind.resource_backup,
    "resource.restore": JobKind.resource_restore,
}


def _queue_task_title(kind: JobKind, payload: dict[str, Any]) -> str:
    if kind == JobKind.resource_reset:
        vmid = payload.get("vmid")
        return f"重置：VMID {vmid}" if vmid else "重置"
    if kind == JobKind.batch_provision:
        job_id = str(payload.get("job_id") or "")
        return f"批次佈建：{job_id[:8]}" if job_id else "批次佈建"
    if kind == JobKind.resource_backup:
        vmid = payload.get("vmid")
        return f"備份：VMID {vmid}" if vmid else "備份"
    if kind == JobKind.resource_restore:
        vmid = payload.get("vmid")
        return f"還原備份：VMID {vmid}" if vmid else "還原備份"
    return kind.value


def _result_warning(result: dict[str, Any] | str | None) -> str | None:
    """任務成功了、但有事要讓使用者知道（例如重置或還原後顯卡沒恢復）：
    任務結果裡的 ``warning``。結果不是 dict 或沒有這個鍵時是 None。"""
    warning = _parse_json(result).get("warning")
    return warning if isinstance(warning, str) and warning else None


def _task_record_to_job(
    record: TaskRecord,
    *,
    user_email: str | None = None,
    template_name: str | None = None,
) -> JobItem:
    payload = _parse_json(record.payload)
    kind = _QUEUE_TASK_KINDS.get(record.task_type, JobKind.template)
    if kind == JobKind.template:
        label = _TEMPLATE_TASK_TYPE_LABEL.get(record.task_type, record.task_type)
        # 目標：克隆任務顯示新主機名，其餘顯示範本名（範本已刪除時退回 VMID）
        target = (
            payload.get("hostname")
            if record.task_type == "template.clone"
            else template_name
        ) or (f"VMID {payload['pve_vmid']}" if payload.get("pve_vmid") else None)
        title = f"{label}：{target}" if target else label
    else:
        title = _queue_task_title(kind, payload)

    status = _TASK_RECORD_STATUS_MAP.get(record.status, JobStatus.pending)
    progress = 100 if status == JobStatus.completed else record.progress

    updated = (
        _coerce_aware(record.finished_at)
        or _coerce_aware(record.started_at)
        or _coerce_aware(record.created_at)
        or _now()
    )
    return JobItem(
        id=f"{kind.value}:{record.id}",
        kind=kind,
        title=title,
        status=status,
        progress=progress,
        message=record.error or _result_warning(record.result),
        warning=(
            _result_warning(record.result) if status == JobStatus.completed else None
        ),
        user_id=record.user_id,
        user_email=user_email,
        created_at=_coerce_aware(record.created_at) or _now(),
        updated_at=updated,
        completed_at=_coerce_aware(record.finished_at),
        detail_url=f"/jobs?focus={kind.value}:{record.id}",
        meta={
            "task_type": record.task_type,
            "template_id": str(record.template_id) if record.template_id else None,
            "template_name": template_name,
            "resource_vmid": record.resource_vmid,
            "hostname": payload.get("hostname"),
            # 任務針對的機器（重置／備份／還原）：執行中就有值，前端用它判斷
            # 「這台機器現在有沒有任務在跑」；resource_vmid 要等任務完成才寫入
            "vmid": payload.get("vmid"),
        },
    )


def _template_name_map(
    session: Session, records: Iterable[TaskRecord]
) -> dict[uuid.UUID, str]:
    ids = {r.template_id for r in records if r.template_id is not None}
    if not ids:
        return {}
    rows = session.exec(select(VMTemplate).where(VMTemplate.id.in_(ids))).all()
    return {t.id: t.name for t in rows}


def _fetch_task_records(
    session: Session,
    *,
    user: User,
    since: datetime,
    kind: JobKind,
    own_only: bool = False,
) -> list[JobItem]:
    """依 Job 種類撈 TaskRecord：template 走 ``template.%``，其餘各對應一個 task_type。"""
    is_admin = _sees_all_jobs(user, own_only=own_only)
    stmt = select(TaskRecord).where(TaskRecord.created_at >= since)
    if kind == JobKind.template:
        stmt = stmt.where(TaskRecord.task_type.like("template.%"))  # type: ignore[union-attr]
    else:
        task_types = [t for t, k in _QUEUE_TASK_KINDS.items() if k == kind]
        stmt = stmt.where(TaskRecord.task_type.in_(task_types))  # type: ignore[union-attr]
    if not is_admin:
        stmt = stmt.where(TaskRecord.user_id == user.id)
    stmt = stmt.order_by(TaskRecord.created_at.desc()).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = list(session.exec(stmt).all())

    user_ids = {r.user_id for r in rows}
    email_map: dict[uuid.UUID, str] = {}
    if user_ids:
        users = session.exec(select(User).where(User.id.in_(user_ids))).all()
        email_map = {u.id: u.email for u in users}
    name_map = _template_name_map(session, rows)

    return [
        _task_record_to_job(
            r,
            user_email=email_map.get(r.user_id),
            template_name=name_map.get(r.template_id) if r.template_id else None,
        )
        for r in rows
    ]


def _task_record_fetcher(kind: JobKind):
    def _fetch(
        session: Session, *, user: User, since: datetime, own_only: bool = False
    ) -> list[JobItem]:
        return _fetch_task_records(
            session, user=user, since=since, kind=kind, own_only=own_only
        )

    return _fetch


_FETCHERS = {
    JobKind.vm_request: _fetch_vm_requests,
    JobKind.spec_change: _fetch_spec_changes,
    JobKind.deletion: _fetch_deletions,
    JobKind.template: _task_record_fetcher(JobKind.template),
    JobKind.resource_reset: _task_record_fetcher(JobKind.resource_reset),
    JobKind.batch_provision: _task_record_fetcher(JobKind.batch_provision),
    JobKind.resource_backup: _task_record_fetcher(JobKind.resource_backup),
    JobKind.resource_restore: _task_record_fetcher(JobKind.resource_restore),
}


# ─── Public API ───────────────────────────────────────────────────────────────


def _aggregate_jobs(
    *,
    session: Session,
    user: User,
    kinds: Iterable[JobKind] | None,
    since: datetime,
    own_only: bool = False,
) -> list[JobItem]:
    selected = list(kinds) if kinds else list(JobKind)
    items: list[JobItem] = []
    for kind in selected:
        fetcher = _FETCHERS.get(kind)
        if fetcher is None:
            continue
        try:
            items.extend(fetcher(session, user=user, since=since, own_only=own_only))
        except Exception as exc:
            session.rollback()
            logger.exception("fetch jobs for kind=%s failed: %s", kind.value, exc)
    items.sort(key=lambda j: j.updated_at, reverse=True)
    return items


def list_jobs(
    *,
    session: Session,
    user: User,
    kinds: Iterable[JobKind] | None = None,
    statuses: Iterable[JobStatus] | None = None,
    active_only: bool = False,
    limit: int = 50,
    offset: int = 0,
    history_days: int = _HISTORY_WINDOW_DAYS,
) -> JobsListResponse:
    since = _now() - timedelta(days=history_days)
    all_items = _aggregate_jobs(session=session, user=user, kinds=kinds, since=since)

    active_count = sum(1 for j in all_items if j.status in ACTIVE_JOB_STATUSES)

    filtered = all_items
    if active_only:
        filtered = [j for j in filtered if j.status in ACTIVE_JOB_STATUSES]
    elif statuses:
        wanted = set(statuses)
        filtered = [j for j in filtered if j.status in wanted]

    total = len(filtered)
    page = filtered[offset : offset + limit]
    return JobsListResponse(items=page, total=total, active_count=active_count)


def list_recent_for_user(
    *,
    session: Session,
    user: User,
    limit: int = 5,
    own_only: bool = False,
) -> JobsListResponse:
    """提供 banner popover 用：active 優先排在最上方，再補最近的歷史任務直到 limit。

    ``own_only=True`` 時連管理員也只取本人的任務（在 SQL 層過濾）。Web Push
    只推本人任務，若先撈全站再截 limit，全站進行中任務一多，管理員自己剛
    結束的任務就會被截掉而漏推。
    """
    key = (user.id, limit, own_only)
    now = time.monotonic()
    with _recent_cache_lock:
        cached = _recent_cache.get(key)
    if cached is not None and now - cached[0] < _RECENT_CACHE_TTL_SECONDS:
        # 呼叫端（WS）會在回傳值上再掛 reminders，一律給複本
        return cached[1].model_copy(deep=True)
    snapshot = _build_recent_for_user(
        session=session, user=user, limit=limit, own_only=own_only
    )
    with _recent_cache_lock:
        for stale_key in [
            k for k, (at, _snap) in _recent_cache.items()
            if now - at >= _RECENT_CACHE_TTL_SECONDS
        ]:
            del _recent_cache[stale_key]
        _recent_cache[key] = (time.monotonic(), snapshot)
    return snapshot.model_copy(deep=True)


def _build_recent_for_user(
    *, session: Session, user: User, limit: int, own_only: bool
) -> JobsListResponse:
    since = _now() - timedelta(days=_HISTORY_WINDOW_DAYS)
    all_items = _aggregate_jobs(
        session=session, user=user, kinds=None, since=since, own_only=own_only
    )
    active_count = sum(1 for j in all_items if j.status in ACTIVE_JOB_STATUSES)

    actives = [j for j in all_items if j.status in ACTIVE_JOB_STATUSES]
    others = [j for j in all_items if j.status not in ACTIVE_JOB_STATUSES]
    # active 全部納入（即使超過 limit，也要全部讓 user 看到正在跑的）；
    # 剩餘空間再補最近的歷史，但不少於 limit 筆總量
    page = actives + others[: max(0, limit - len(actives))]
    return JobsListResponse(items=page, total=len(all_items), active_count=active_count)


# ─── Detail (單筆) ────────────────────────────────────────────────────────────


class JobNotFoundError(Exception):
    pass


class JobAccessDeniedError(Exception):
    pass


def _isoformat(dt: datetime | None) -> str | None:
    aware = _coerce_aware(dt)
    return aware.isoformat() if aware else None


def _ensure_owner_or_admin(user: User, owner_id: uuid.UUID | None) -> None:
    if _is_admin(user):
        return
    if owner_id is None or owner_id != user.id:
        raise JobAccessDeniedError(t("resource_access.job_view_forbidden"))


def _detail_vm_request(session: Session, raw_id: str, user: User) -> JobDetail:
    try:
        req_uuid = uuid.UUID(raw_id)
    except ValueError as e:
        raise JobNotFoundError(f"invalid vm_request id {raw_id}") from e
    req = session.exec(
        select(VMRequest).options(selectinload(VMRequest.user)).where(VMRequest.id == req_uuid)
    ).first()
    if req is None:
        raise JobNotFoundError("vm request not found")
    _ensure_owner_or_admin(user, req.user_id)
    item = _vm_request_to_job(req)
    extra = {
        "vmid": req.vmid,
        "hostname": req.hostname,
        "resource_type": req.resource_type,
        "raw_status": req.status.value,
        "cores": req.cores,
        "memory": req.memory,
        "storage": req.storage,
        "disk_size": req.disk_size,
        "rootfs_size": req.rootfs_size,
        "ostemplate": req.ostemplate,
        "template_id": req.template_id,
        "assigned_node": req.assigned_node,
        "actual_node": req.actual_node,
        "desired_node": req.desired_node,
        "provisioning_status": req.provisioning_status.value,
        "expiry_date": req.expiry_date.isoformat() if req.expiry_date else None,
        "start_at": _isoformat(req.start_at),
        "end_at": _isoformat(req.end_at),
        "reason": req.reason,
        "review_comment": req.review_comment,
    }
    return JobDetail(
        item=item,
        error=(
            None
            if _consumed_request_message(req)
            else req.provisioning_error
        ),
        extra=extra,
    )


def _detail_spec_change(session: Session, raw_id: str, user: User) -> JobDetail:
    try:
        sc_uuid = uuid.UUID(raw_id)
    except ValueError as e:
        raise JobNotFoundError(f"invalid spec_change id {raw_id}") from e
    req = session.exec(
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .where(SpecChangeRequest.id == sc_uuid)
    ).first()
    if req is None:
        raise JobNotFoundError("spec change not found")
    _ensure_owner_or_admin(user, req.user_id)
    item = _spec_change_to_job(req)
    extra = {
        "vmid": req.vmid,
        "change_type": req.change_type.value,
        "raw_status": req.status.value,
        "current_cpu": req.current_cpu,
        "current_memory": req.current_memory,
        "current_disk": req.current_disk,
        "requested_cpu": req.requested_cpu,
        "requested_memory": req.requested_memory,
        "requested_disk": req.requested_disk,
        "reason": req.reason,
        "review_comment": req.review_comment,
        "applied_at": _isoformat(req.applied_at),
    }
    return JobDetail(item=item, error=None, extra=extra)


def _detail_deletion(session: Session, raw_id: str, user: User) -> JobDetail:
    try:
        del_uuid = uuid.UUID(raw_id)
    except ValueError as e:
        raise JobNotFoundError(f"invalid deletion id {raw_id}") from e
    req = session.exec(
        select(DeletionRequest)
        .options(selectinload(DeletionRequest.user))
        .where(DeletionRequest.id == del_uuid)
    ).first()
    if req is None:
        raise JobNotFoundError("deletion request not found")
    _ensure_owner_or_admin(user, req.user_id)
    item = _deletion_to_job(req, user_email=req.user.email if req.user else None)
    extra = {
        "vmid": req.vmid,
        "node": req.node,
        "name": req.name,
        "resource_type": req.resource_type,
        "purge": req.purge,
        "force": req.force,
        "raw_status": req.status.value,
        "started_at": _isoformat(req.started_at),
        "completed_at": _isoformat(req.completed_at),
    }
    return JobDetail(item=item, error=req.error_message, extra=extra)


def _detail_task_record(session: Session, raw_id: str, user: User) -> JobDetail:
    try:
        task_uuid = uuid.UUID(raw_id)
    except ValueError as e:
        raise JobNotFoundError(f"invalid task id {raw_id}") from e
    record = session.get(TaskRecord, task_uuid)
    if record is None:
        raise JobNotFoundError("task not found")
    _ensure_owner_or_admin(user, record.user_id)

    owner = session.get(User, record.user_id)
    template_name: str | None = None
    if record.template_id is not None:
        template = session.get(VMTemplate, record.template_id)
        if template is not None:
            template_name = template.name

    item = _task_record_to_job(
        record,
        user_email=owner.email if owner else None,
        template_name=template_name,
    )
    extra = {
        "task_type": record.task_type,
        "template_id": str(record.template_id) if record.template_id else None,
        "template_name": template_name,
        "raw_status": record.status.value,
        "resource_vmid": record.resource_vmid,
        "payload": _parse_json(record.payload),
        "result": _parse_json(record.result),
        "started_at": _isoformat(record.started_at),
        "finished_at": _isoformat(record.finished_at),
    }
    return JobDetail(item=item, error=record.error, extra=extra)


_DETAIL_FETCHERS = {
    JobKind.vm_request: _detail_vm_request,
    JobKind.spec_change: _detail_spec_change,
    JobKind.deletion: _detail_deletion,
    # TaskRecord 來源共用同一個 detail：item 的 kind 由 task_type 決定
    JobKind.template: _detail_task_record,
    JobKind.resource_reset: _detail_task_record,
    JobKind.batch_provision: _detail_task_record,
    JobKind.resource_backup: _detail_task_record,
    JobKind.resource_restore: _detail_task_record,
}



def get_job_detail(*, session: Session, user: User, job_id: str) -> JobDetail:
    """job_id 格式：<kind>:<source_id>。"""
    if ":" not in job_id:
        raise JobNotFoundError(f"invalid job id {job_id}")
    kind_str, _, raw_id = job_id.partition(":")
    try:
        kind = JobKind(kind_str)
    except ValueError as e:
        raise JobNotFoundError(f"unknown kind {kind_str}") from e
    fetcher = _DETAIL_FETCHERS[kind]
    return fetcher(session, raw_id, user)
