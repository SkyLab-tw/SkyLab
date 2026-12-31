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

from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.core.i18n import get_current_language, t, translate
from app.core.permissions import is_admin as _is_admin
from app.core.permissions import is_teacher
from app.domain.resource_markers import (
    GPU_WAIT_MARKERS,
    RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
    RESOURCE_DELETED_BY_USER_MARKER,
    RESOURCE_DELETED_ORPHAN_MARKER,
)
from app.infrastructure.worker import background_tasks
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    SpecChangeGpuSide,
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
from app.services.vm import gpu_change_guard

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

# 申請單的開通完成時間取自 vm_request.provision 的 TaskRecord；一次撈的上限。
_PROVISION_FINISH_FETCH_LIMIT = 1000
_PROVISION_TASK_TYPE = "vm_request.provision"


def _tr(lang: str | None, key: str, **params: object) -> str:
    """依明確給定的語言翻譯；沒給時用目前請求的語言（``t()``）。

    推播排程沒有請求語言，呼叫端要自己傳 ``lang``；HTTP／WS 路徑不傳，
    沿用請求上下文。"""
    return t(key, **params) if lang is None else translate(key, lang, **params)


# 立即模式的 start_at 是送單當下寫入的「現在時間」，與 created_at 幾乎相同；
# 差在這個門檻內的 pending 申請視為立即模式，不判排程超時。
_IMMEDIATE_START_TOLERANCE_SECONDS = 120


# ─── 狀態 mapping ─────────────────────────────────────────────────────────────

_VM_REQUEST_STATUS_MAP: dict[VMRequestStatus, JobStatus] = {
    VMRequestStatus.pending: JobStatus.pending,
    VMRequestStatus.approved: JobStatus.pending,        # 已核准、等待派發
    VMRequestStatus.rejected: JobStatus.rejected,       # 駁回是審核決定，不是執行失敗
    VMRequestStatus.cancelled: JobStatus.cancelled,
    VMRequestStatus.expired: JobStatus.cancelled,       # 時段過完沒人審，失效
}

def _spec_apply_lock_minutes(req: SpecChangeRequest) -> int:
    """這張申請的套用鎖定期：搬移的顯卡調整跟著搬移上限，其他是 30 分鐘。

    規則與 ``spec_change_service._apply_lock_minutes`` 相同，單一來源是
    ``gpu_change_guard``。"""
    if req.change_type == SpecChangeType.gpu:
        return gpu_change_guard.apply_lock_minutes(req.target_node)
    return gpu_change_guard.APPLY_LOCK_MINUTES


def _spec_apply_still_running(req: SpecChangeRequest) -> bool:
    """套用是否還在進行：本行程還有這個背景任務，或還在鎖定期內。

    後端重啟後背景任務消失，但鎖定期內仍視為套用中（比照
    ``spec_change_service._apply_recently_started``：重按套用仍會被 409 擋下）；
    超過鎖定期就代表套用已中斷，申請人可以重新套用。"""
    started = _coerce_aware(req.apply_started_at)
    if started is None:
        return False
    if background_tasks.is_active(f"spec-apply-{req.id}"):
        return True
    return _now() - started < timedelta(minutes=_spec_apply_lock_minutes(req))


def _spec_change_job_status(
    req: SpecChangeRequest, *, lang: str | None = None
) -> tuple[JobStatus, str | None]:
    """規格變更的正規化狀態與補充訊息。

    核准不再等於完成：規格要等申請人按「套用」、背景任務關機改完開機後
    才寫 applied_at。
    """
    if req.status == SpecChangeRequestStatus.pending:
        return JobStatus.pending, None
    if req.status == SpecChangeRequestStatus.rejected:
        return JobStatus.rejected, _tr(lang, "jobs.spec_change_rejected")
    if req.status == SpecChangeRequestStatus.cancelled:
        return JobStatus.cancelled, None
    if req.applied_at is not None:
        return JobStatus.completed, req.apply_error  # 成功但可能帶警告（自動開機失敗）
    if req.apply_error:
        return JobStatus.failed, req.apply_error
    if req.apply_started_at is not None:
        if not _spec_apply_still_running(req):
            return JobStatus.blocked, _tr(lang, "jobs.spec_apply_interrupted")
        if req.change_type == SpecChangeType.gpu:
            if req.target_node:
                return (
                    JobStatus.running,
                    _tr(
                        lang,
                        "jobs.spec_applying_gpu_move",
                        target_node=req.target_node,
                    ),
                )
            return JobStatus.running, _tr(lang, "jobs.spec_applying_gpu")
        return JobStatus.running, _tr(lang, "jobs.spec_applying")
    # 已核准、等申請人按套用是正常流程的等待，不是受阻；只有套用中斷才用 blocked
    return JobStatus.pending, _tr(lang, "jobs.spec_awaiting_apply")

_TASK_RECORD_STATUS_MAP: dict[TaskRecordStatus, JobStatus] = {
    TaskRecordStatus.queued: JobStatus.pending,
    TaskRecordStatus.running: JobStatus.running,
    TaskRecordStatus.succeeded: JobStatus.completed,
    TaskRecordStatus.failed: JobStatus.failed,
}

# 與前端 TEMPLATE_TASK_LABEL 對齊；值是語系鍵，顯示時依語言翻譯。
_TEMPLATE_TASK_TYPE_LABEL_KEY: dict[str, str] = {
    "template.convert": "jobs.template_convert",
    "template.delete": "jobs.template_delete",
    "template.update_clone": "jobs.template_update_clone",
    "template.update_convert": "jobs.template_update_convert",
    "template.update_cancel": "jobs.template_update_cancel",
    "template.clone": "jobs.template_clone",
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


def _latest_aware(*values: datetime | None) -> datetime | None:
    """幾個時間裡最新的那個（None 忽略）；全是 None 時回 None。"""
    aware = [_coerce_aware(value) for value in values]
    aware = [value for value in aware if value is not None]
    return max(aware) if aware else None


# ─── 各來源 → JobItem ──────────────────────────────────────────────────────────


# 申請單被「消耗」（資源刪除 / 轉範本）時 mark_linked_request_consumed 會把
# marker 寫進 provisioning_error / review_comment 並標 failed（讓排程器停手）。
# 對使用者而言這不是失敗——機器曾成功開通，只是後續生命週期把申請單結束掉，
# 因此顯示層轉譯成「已結案」而非紅色錯誤。
_CONSUMED_REQUEST_MESSAGE_KEYS = {
    RESOURCE_CONVERTED_TO_TEMPLATE_MARKER: "jobs.consumed_converted",
    RESOURCE_DELETED_BY_USER_MARKER: "jobs.consumed_deleted",
    RESOURCE_DELETED_ORPHAN_MARKER: "jobs.consumed_orphan",
}


def _consumed_request_message(
    req: VMRequest, *, lang: str | None = None
) -> str | None:
    key = _CONSUMED_REQUEST_MESSAGE_KEYS.get(
        req.provisioning_error or ""
    ) or _CONSUMED_REQUEST_MESSAGE_KEYS.get(req.review_comment or "")
    return _tr(lang, key) if key else None


def _vm_request_to_job(
    req: VMRequest,
    *,
    lang: str | None = None,
    is_admin: bool = False,
    provision_finished_at: datetime | None = None,
) -> JobItem:
    user_email = req.user.email if req.user else None
    title = _tr(
        lang,
        "jobs.vm_request_title",
        hostname=req.hostname,
        cores=req.cores,
        memory=req.memory,
    )
    status = _VM_REQUEST_STATUS_MAP.get(req.status, JobStatus.pending)
    consumed_message = _consumed_request_message(req, lang=lang)
    if req.status == VMRequestStatus.approved:
        if consumed_message:
            status = JobStatus.completed
        elif req.provisioning_status == VMProvisioningStatus.failed or req.provisioning_error:
            status = JobStatus.failed
        elif req.vmid is not None and req.provisioning_status in (
            VMProvisioningStatus.pending,
            VMProvisioningStatus.running,
        ):
            # 機器已建好但還欠一次開機（例如重試剛送出、或等 GPU 釋出）：
            # provisioning_status 不是 completed 就不能算完成，否則重試一送出
            # 任務就從 failed 跳成 completed，還會發出「完成」通知。
            status = JobStatus.running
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
        # 立即模式的 start_at 是送單當下的時間，不是使用者選的排程：pending
        # 階段（start_at 與 created_at 幾乎相同）不判超時。已核准後改從
        # start_at 與 reviewed_at 較晚者起算，避免審核拖了多久就先欠多久。
        is_immediate_pending = (
            req.status == VMRequestStatus.pending
            and _coerce_aware(req.created_at) is not None
            and start_at_aware is not None
            and abs(
                (start_at_aware - _coerce_aware(req.created_at)).total_seconds()  # type: ignore[operator]
            )
            <= _IMMEDIATE_START_TOLERANCE_SECONDS
        )
        if not is_immediate_pending and start_at_aware is not None:
            baseline = start_at_aware
            if req.status == VMRequestStatus.approved:
                reviewed_at = _coerce_aware(req.reviewed_at)
                if reviewed_at is not None:
                    baseline = max(start_at_aware, reviewed_at)
            delta = (_now() - baseline).total_seconds()
            if delta > 0:
                overdue = True
                overdue_minutes = int(delta // 60)

    waiting_gpu = (
        req.vmid is not None
        and req.resource_warning in GPU_WAIT_MARKERS
        and status == JobStatus.running
    )
    # 建機錯誤原文含節點、儲存池、範本 VMID 與例外全文，只給管理員看；
    # 非管理員一律換成通用說明（比照「我的申請」頁的作法）。
    visible_error = req.provisioning_error if is_admin else (
        _tr(lang, "jobs.vm_request_provisioning_failed")
        if req.provisioning_error
        else None
    )
    if waiting_gpu:
        base_message: str | None = _tr(lang, "jobs.vm_request_waiting_gpu")
    elif (
        consumed_message is None
        and status == JobStatus.failed
        and req.status == VMRequestStatus.approved
        and req.provisioning_error
    ):
        # 建機失敗時錯誤原因優先：核准後 review_comment 仍留著審核意見，
        # 若先取它，使用者看到的是核准備註而不是真正的失敗原因。
        base_message = visible_error
    else:
        base_message = consumed_message or req.review_comment or visible_error
    if overdue:
        overdue_label = (
            _tr(lang, "jobs.duration_hours", hours=overdue_minutes // 60)
            if overdue_minutes and overdue_minutes >= 60
            else _tr(lang, "jobs.duration_minutes", minutes=overdue_minutes or 0)
        )
        # 建置已經開始（provisioning_started_at 有值）就不能寫「仍未開始建立」，
        # 只保留超時資訊；尚未開始建置的才用完整文案。
        overdue_key = (
            "jobs.overdue_started"
            if req.provisioning_started_at is not None
            else "jobs.overdue"
        )
        overdue_msg = _tr(lang, overdue_key, duration=overdue_label)
        message = f"{base_message}\n{overdue_msg}" if base_message else overdue_msg
    else:
        message = base_message

    # updated_at 取已知時間裡最新的：排程申請核准後好幾天才開通時，
    # 只看 reviewed_at 會讓任務排序停在審核當天。completed_at 對已核准的
    # 申請是真正的開通結束時間（provision 的 TaskRecord.finished_at）；
    # 拿不到就回 None，不要拿審核時間冒充。駁回的完成時間就是審核時間。
    updated_at = (
        _latest_aware(
            req.created_at,
            req.reviewed_at,
            req.provisioning_started_at,
            provision_finished_at,
        )
        or _now()
    )
    if status not in {
        JobStatus.completed,
        JobStatus.failed,
        JobStatus.rejected,
        JobStatus.cancelled,
    }:
        completed_at: datetime | None = None
    elif req.status == VMRequestStatus.rejected:
        completed_at = _coerce_aware(req.reviewed_at)
    elif req.status == VMRequestStatus.approved:
        completed_at = _coerce_aware(provision_finished_at)
    else:
        completed_at = _coerce_aware(req.reviewed_at)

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
        updated_at=updated_at,
        completed_at=completed_at,
        detail_url=f"/jobs?job=vm_request:{req.id}",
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


def _spec_change_to_job(
    req: SpecChangeRequest,
    *,
    lang: str | None = None,
    show_vmid: bool = True,
) -> JobItem:
    user_email = req.user.email if req.user else None
    # 非老師的標題不含 VMID（規格申請本身沒有機器名稱可替代，只留變更類型）
    title = (
        _tr(
            lang,
            "jobs.spec_change_title",
            vmid=req.vmid,
            change_type=req.change_type.value,
        )
        if show_vmid
        else _tr(lang, "jobs.spec_change_title_plain", change_type=req.change_type.value)
    )
    if req.direct:
        title += _tr(lang, "jobs.spec_change_direct")
    status, status_message = _spec_change_job_status(req, lang=lang)
    progress = 100 if status == JobStatus.completed else (0 if status == JobStatus.pending else None)
    # 完成時間要對應真正結束的那個動作：撤銷寫 cancelled_at（不覆寫
    # reviewed_at），套用失敗寫 apply_started_at；只有駁回才用 reviewed_at。
    if status == JobStatus.completed:
        finished_at = req.applied_at
    elif status == JobStatus.cancelled:
        finished_at = req.cancelled_at or req.reviewed_at
    elif status == JobStatus.rejected:
        finished_at = req.reviewed_at
    elif status == JobStatus.failed:
        finished_at = req.apply_started_at
    else:
        finished_at = None
    last_touched = _latest_aware(
        req.applied_at,
        req.apply_started_at,
        req.reviewed_at,
        req.created_at,
        req.cancelled_at,
    )

    # 終態的訊息不能退到申請理由：駁回且審核者沒寫意見時，通知內文會變成
    # 申請人自己寫的理由，看起來像失敗原因。駁回時優先保留審核意見，
    # 沒有意見才用在地化的駁回訊息；其他終態只用狀態訊息與審核意見。
    # 進行中（待審／套用中）尚未結案，仍可顯示申請理由。
    if req.status == SpecChangeRequestStatus.rejected:
        message = req.review_comment or status_message
    elif status in {
        JobStatus.completed,
        JobStatus.failed,
        JobStatus.rejected,
        JobStatus.cancelled,
        JobStatus.blocked,
    }:
        message = status_message or req.review_comment
    else:
        message = status_message or req.review_comment or req.reason
    return JobItem(
        id=f"spec_change:{req.id}",
        kind=JobKind.spec_change,
        title=title,
        status=status,
        progress=progress,
        message=message,
        # 已套用而且帶 apply_error（例如自動開機失敗）才是警告；審核意見與申請理由不是
        warning=(req.apply_error or None) if status == JobStatus.completed else None,
        user_id=req.user_id,
        user_email=user_email,
        created_at=_coerce_aware(req.created_at) or _now(),
        updated_at=_coerce_aware(last_touched) or _now(),
        completed_at=_coerce_aware(finished_at) if finished_at else None,
        detail_url=f"/jobs?job=spec_change:{req.id}",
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


def _without_meta_vmid(item: JobItem) -> JobItem:
    """詳情回傳時拿掉 meta 裡的 VMID（清單仍保留，供本人頁面比對任務用）。"""
    return item.model_copy(
        update={
            "meta": {
                key: value
                for key, value in item.meta.items()
                if key not in ("vmid", "resource_vmid")
            }
        }
    )


def _can_see_vmid(user: User) -> bool:
    """VMID 只給管理員與老師看（與前端 JobDetailDialog 的 canTeachUser 一致）。

    標題與詳情的 VMID 判斷一律走這裡：非老師看自己的任務時，
    標題改用不含 VMID 的形式、詳情不回傳 vmid／payload 內的 vmid。"""
    return _is_admin(user) or is_teacher(user)


def _with_user_scope(stmt: Any, model: Any, user: User, *, sees_all: bool) -> Any:
    """非全站視角時在 SQL 層就只取本人的列。"""
    return stmt if sees_all else stmt.where(model.user_id == user.id)


def _deduplicate_by_id(rows: Iterable[Any]) -> list[Any]:
    """進行中查詢與歷史查詢會重疊，依 id 去重（保留先出現的那筆）。"""
    seen: set[Any] = set()
    deduped: list[Any] = []
    for row in rows:
        if row.id not in seen:
            seen.add(row.id)
            deduped.append(row)
    return deduped


def _history_activity_order(model: Any, *activity_fields: Any) -> Any:
    """歷史查詢的排序鍵：``created_at`` 與各變動時間欄位裡最新的那個。

    可為空的欄位先以 ``created_at`` 替代，再用巢狀 ``case`` 取最大值
    （不依賴資料庫的 ``greatest``／``max`` 多參數函式，兩種資料庫都能算）。
    依建立時間取 200 筆時，較早建立但剛剛結束的任務會被較晚建立卻早就
    結束的歷史擠掉；依最近變動時間排序才留得住剛結束的那筆。"""
    latest = model.created_at
    for field in activity_fields:
        candidate = func.coalesce(field, model.created_at)
        latest = case((latest >= candidate, latest), else_=candidate)
    return latest.desc()


def _latest_provision_finished_at(
    session: Session, req: VMRequest
) -> datetime | None:
    """這張申請最近一次 provision 任務的 ``finished_at``（不看時間視窗）。

    依申請人縮小範圍再依完成時間倒序，逐筆比對 payload 內的 ``request_id``
    取第一筆相符的；清單用的 ``_provision_finished_at_map`` 會以視窗與
    上限截斷，單筆詳情不能共用那個截斷。沒有相符紀錄時回 None。"""
    stmt = (
        select(TaskRecord)
        .where(
            TaskRecord.task_type == _PROVISION_TASK_TYPE,
            TaskRecord.status.in_(
                [TaskRecordStatus.succeeded, TaskRecordStatus.failed]
            ),
            TaskRecord.finished_at.is_not(None),
            TaskRecord.user_id == req.user_id,
        )
        .order_by(TaskRecord.finished_at.desc())
    )
    for record in session.exec(stmt).all():
        if record.finished_at and _parse_json(record.payload).get("request_id") == str(
            req.id
        ):
            return record.finished_at
    return None


def _provision_finished_at_map(
    session: Session,
    *,
    user: User,
    since: datetime,
    sees_all: bool,
    request_ids: set[uuid.UUID],
) -> dict[uuid.UUID, datetime]:
    """各申請單最近一次 provision 任務的 finished_at（取最新一筆）。

    依 finished_at 倒序撈，第一次遇到的就是該申請單最新的一次；只留
    本次撈到的申請單，避免無謂的資料。"""
    if not request_ids:
        return {}
    stmt = select(TaskRecord).where(
        TaskRecord.task_type == _PROVISION_TASK_TYPE,
        TaskRecord.status.in_(
            [TaskRecordStatus.succeeded, TaskRecordStatus.failed]
        ),
        TaskRecord.finished_at.is_not(None),
        TaskRecord.finished_at >= since,
    )
    stmt = _with_user_scope(stmt, TaskRecord, user, sees_all=sees_all)
    stmt = stmt.order_by(TaskRecord.finished_at.desc()).limit(
        _PROVISION_FINISH_FETCH_LIMIT
    )
    finished: dict[uuid.UUID, datetime] = {}
    for record in session.exec(stmt).all():
        raw_id = _parse_json(record.payload).get("request_id")
        if not raw_id:
            continue
        try:
            request_id = uuid.UUID(str(raw_id))
        except ValueError:
            continue
        if request_id in request_ids and request_id not in finished and record.finished_at:
            finished[request_id] = record.finished_at
    return finished


def _fetch_vm_requests(
    session: Session,
    *,
    user: User,
    since: datetime,
    own_only: bool = False,
    lang: str | None = None,
) -> list[JobItem]:
    """只回傳「進行中」與「最近結束」的 VM Request（避免 my-resources 整個倒灌進來）。

    進行中（待審、已核准但尚未完成／失敗開通）不看 created_at、也不受
    歷史上限影響：排程申請可能好幾天前就送出，開通時才該出現在任務中心。
    歷史列則以最近變動時間（建立、審核、開通開始）落入視窗為準，限 200 筆。"""
    sees_all = _sees_all_jobs(user, own_only=own_only)
    base = select(VMRequest).options(selectinload(VMRequest.user))
    active_stmt = _with_user_scope(
        base.where(
            or_(
                VMRequest.status == VMRequestStatus.pending,
                and_(
                    VMRequest.status == VMRequestStatus.approved,
                    VMRequest.provisioning_status.not_in(
                        [
                            VMProvisioningStatus.completed,
                            VMProvisioningStatus.failed,
                        ]
                    ),
                ),
            )
        ),
        VMRequest,
        user,
        sees_all=sees_all,
    )
    history_stmt = _with_user_scope(
        base.where(
            or_(
                VMRequest.created_at >= since,
                VMRequest.reviewed_at >= since,
                VMRequest.provisioning_started_at >= since,
            )
        ),
        VMRequest,
        user,
        sees_all=sees_all,
    ).order_by(
        _history_activity_order(
            VMRequest, VMRequest.reviewed_at, VMRequest.provisioning_started_at
        )
    ).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = _deduplicate_by_id(
        [*session.exec(active_stmt).all(), *session.exec(history_stmt).all()]
    )
    finished_map = _provision_finished_at_map(
        session,
        user=user,
        since=since,
        sees_all=sees_all,
        request_ids={row.id for row in rows},
    )
    return [
        _vm_request_to_job(
            row,
            lang=lang,
            is_admin=_is_admin(user),
            provision_finished_at=finished_map.get(row.id),
        )
        for row in rows
    ]


def _fetch_spec_changes(
    session: Session,
    *,
    user: User,
    since: datetime,
    own_only: bool = False,
    lang: str | None = None,
) -> list[JobItem]:
    sees_all = _sees_all_jobs(user, own_only=own_only)
    base = select(SpecChangeRequest).options(selectinload(SpecChangeRequest.user))
    # 進行中：待審，或已核准但尚未套用成功、也沒有套用錯誤。
    active_stmt = _with_user_scope(
        base.where(
            or_(
                SpecChangeRequest.status == SpecChangeRequestStatus.pending,
                and_(
                    SpecChangeRequest.status == SpecChangeRequestStatus.approved,
                    SpecChangeRequest.applied_at.is_(None),
                    SpecChangeRequest.apply_error.is_(None),
                ),
            )
        ),
        SpecChangeRequest,
        user,
        sees_all=sees_all,
    )
    history_stmt = _with_user_scope(
        base.where(
            or_(
                SpecChangeRequest.created_at >= since,
                SpecChangeRequest.reviewed_at >= since,
                SpecChangeRequest.applied_at >= since,
                SpecChangeRequest.apply_started_at >= since,
                SpecChangeRequest.cancelled_at >= since,
            )
        ),
        SpecChangeRequest,
        user,
        sees_all=sees_all,
    ).order_by(
        _history_activity_order(
            SpecChangeRequest,
            SpecChangeRequest.reviewed_at,
            SpecChangeRequest.applied_at,
            SpecChangeRequest.apply_started_at,
            SpecChangeRequest.cancelled_at,
        )
    ).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = _deduplicate_by_id(
        [*session.exec(active_stmt).all(), *session.exec(history_stmt).all()]
    )
    show_vmid = _can_see_vmid(user)
    return [
        _spec_change_to_job(r, lang=lang, show_vmid=show_vmid) for r in rows
    ]


def _deletion_to_job(
    req: DeletionRequest,
    *,
    user_email: str | None = None,
    lang: str | None = None,
    show_vmid: bool = True,
) -> JobItem:
    if req.name:
        title = _tr(lang, "jobs.deletion_title", name=req.name)
    elif show_vmid:
        title = _tr(lang, "jobs.deletion_title", name=_tr(lang, "jobs.vmid", vmid=req.vmid))
    else:
        # 沒有機器名稱、又不能顯示 VMID 時只留動作
        title = _tr(lang, "jobs.deletion")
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
        detail_url=f"/jobs?job=deletion:{req.id}",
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
    session: Session,
    *,
    user: User,
    since: datetime,
    own_only: bool = False,
    lang: str | None = None,
) -> list[JobItem]:
    sees_all = _sees_all_jobs(user, own_only=own_only)
    base = select(DeletionRequest).options(selectinload(DeletionRequest.user))
    active_stmt = _with_user_scope(
        base.where(
            DeletionRequest.status.in_(
                [DeletionRequestStatus.pending, DeletionRequestStatus.running]
            )
        ),
        DeletionRequest,
        user,
        sees_all=sees_all,
    )
    history_stmt = _with_user_scope(
        base.where(
            or_(
                DeletionRequest.created_at >= since,
                DeletionRequest.started_at >= since,
                DeletionRequest.completed_at >= since,
            )
        ),
        DeletionRequest,
        user,
        sees_all=sees_all,
    ).order_by(
        _history_activity_order(
            DeletionRequest, DeletionRequest.started_at, DeletionRequest.completed_at
        )
    ).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = _deduplicate_by_id(
        [*session.exec(active_stmt).all(), *session.exec(history_stmt).all()]
    )
    show_vmid = _can_see_vmid(user)
    return [
        _deletion_to_job(
            r,
            user_email=r.user.email if r.user else None,
            lang=lang,
            show_vmid=show_vmid,
        )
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


def _queue_task_title(
    kind: JobKind,
    payload: dict[str, Any],
    *,
    lang: str | None = None,
    show_vmid: bool = True,
) -> str:
    # payload 只有 vmid、沒有機器名稱：非老師只能看到動作本身，不能顯示 VMID
    if kind == JobKind.resource_reset:
        vmid = payload.get("vmid")
        return (
            _tr(lang, "jobs.reset_vmid", vmid=vmid)
            if vmid and show_vmid
            else _tr(lang, "jobs.reset")
        )
    if kind == JobKind.batch_provision:
        job_id = str(payload.get("job_id") or "")
        return (
            _tr(lang, "jobs.batch_provision_id", job_id=job_id[:8])
            if job_id
            else _tr(lang, "jobs.batch_provision")
        )
    if kind == JobKind.resource_backup:
        vmid = payload.get("vmid")
        return (
            _tr(lang, "jobs.backup_vmid", vmid=vmid)
            if vmid and show_vmid
            else _tr(lang, "jobs.backup")
        )
    if kind == JobKind.resource_restore:
        vmid = payload.get("vmid")
        return (
            _tr(lang, "jobs.restore_vmid", vmid=vmid)
            if vmid and show_vmid
            else _tr(lang, "jobs.restore")
        )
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
    lang: str | None = None,
    show_vmid: bool = True,
) -> JobItem:
    payload = _parse_json(record.payload)
    kind = _QUEUE_TASK_KINDS.get(record.task_type, JobKind.template)
    if kind == JobKind.template:
        label_key = _TEMPLATE_TASK_TYPE_LABEL_KEY.get(record.task_type)
        label = (
            _tr(lang, label_key)
            if label_key is not None
            else record.task_type
        )
        # 目標：克隆任務顯示新主機名，其餘顯示範本名（範本已刪除時退回 VMID）
        target = (
            payload.get("hostname")
            if record.task_type == "template.clone"
            else template_name
        ) or (
            _tr(lang, "jobs.vmid", vmid=payload["pve_vmid"])
            if payload.get("pve_vmid") and show_vmid
            else None
        )
        title = (
            _tr(lang, "jobs.title_with_target", label=label, target=target)
            if target
            else label
        )
    else:
        title = _queue_task_title(kind, payload, lang=lang, show_vmid=show_vmid)

    status = _TASK_RECORD_STATUS_MAP.get(record.status, JobStatus.pending)
    progress = 100 if status == JobStatus.completed else record.progress

    updated = (
        _coerce_aware(record.finished_at)
        or _coerce_aware(record.started_at)
        or _coerce_aware(record.created_at)
        or _now()
    )
    job_id = f"{kind.value}:{record.id}"
    return JobItem(
        id=job_id,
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
        detail_url=f"/jobs?job={job_id}",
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
    lang: str | None = None,
) -> list[JobItem]:
    """依 Job 種類撈 TaskRecord：template 走 ``template.%``，其餘各對應一個 task_type。

    排隊／執行中的任務不看 created_at、也不受歷史上限影響；歷史列以最近
    變動時間（建立、開始、完成）落入視窗為準，限 200 筆。"""
    sees_all = _sees_all_jobs(user, own_only=own_only)

    def _kind_stmt(stmt: Any) -> Any:
        if kind == JobKind.template:
            return stmt.where(TaskRecord.task_type.like("template.%"))  # type: ignore[union-attr]
        task_types = [t for t, k in _QUEUE_TASK_KINDS.items() if k == kind]
        return stmt.where(TaskRecord.task_type.in_(task_types))  # type: ignore[union-attr]

    active_stmt = _with_user_scope(
        _kind_stmt(
            select(TaskRecord).where(
                TaskRecord.status.in_(
                    [TaskRecordStatus.queued, TaskRecordStatus.running]
                )
            )
        ),
        TaskRecord,
        user,
        sees_all=sees_all,
    )
    history_stmt = _with_user_scope(
        _kind_stmt(
            select(TaskRecord).where(
                or_(
                    TaskRecord.created_at >= since,
                    TaskRecord.started_at >= since,
                    TaskRecord.finished_at >= since,
                )
            )
        ),
        TaskRecord,
        user,
        sees_all=sees_all,
    ).order_by(
        _history_activity_order(
            TaskRecord, TaskRecord.started_at, TaskRecord.finished_at
        )
    ).limit(_PER_SOURCE_FETCH_LIMIT)
    rows = _deduplicate_by_id(
        [*session.exec(active_stmt).all(), *session.exec(history_stmt).all()]
    )

    user_ids = {r.user_id for r in rows}
    email_map: dict[uuid.UUID, str] = {}
    if user_ids:
        users = session.exec(select(User).where(User.id.in_(user_ids))).all()
        email_map = {u.id: u.email for u in users}
    name_map = _template_name_map(session, rows)

    show_vmid = _can_see_vmid(user)
    return [
        _task_record_to_job(
            r,
            user_email=email_map.get(r.user_id),
            template_name=name_map.get(r.template_id) if r.template_id else None,
            lang=lang,
            show_vmid=show_vmid,
        )
        for r in rows
    ]


def _task_record_fetcher(kind: JobKind):
    def _fetch(
        session: Session,
        *,
        user: User,
        since: datetime,
        own_only: bool = False,
        lang: str | None = None,
    ) -> list[JobItem]:
        return _fetch_task_records(
            session,
            user=user,
            since=since,
            kind=kind,
            own_only=own_only,
            lang=lang,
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
    lang: str | None = None,
) -> list[JobItem]:
    # kinds 為空清單是「有帶篩選但全都不認得」，要回空結果；
    # 只有 None 才是沒帶篩選、取全部種類（與路由 _parse_enum_csv 的約定一致）。
    selected = list(kinds) if kinds is not None else list(JobKind)
    items: list[JobItem] = []
    for kind in selected:
        fetcher = _FETCHERS.get(kind)
        if fetcher is None:
            continue
        try:
            items.extend(
                fetcher(
                    session, user=user, since=since, own_only=own_only, lang=lang
                )
            )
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
    lang: str | None = None,
) -> JobsListResponse:
    since = _now() - timedelta(days=history_days)
    all_items = _aggregate_jobs(
        session=session, user=user, kinds=kinds, since=since, lang=lang
    )

    active_count = sum(1 for j in all_items if j.status in ACTIVE_JOB_STATUSES)

    filtered = all_items
    if active_only:
        filtered = [j for j in filtered if j.status in ACTIVE_JOB_STATUSES]
    elif statuses is not None:
        # 空清單是「有帶篩選但全都不認得」，回空結果，不當成不篩選。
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
    lang: str | None = None,
) -> JobsListResponse:
    """提供 banner popover 用：active 優先排在最上方，再補最近的已結束任務。

    ``own_only=True`` 時連管理員也只取本人的任務（在 SQL 層過濾）。Web Push
    只推本人任務，若先撈全站再截 limit，全站進行中任務一多，管理員自己剛
    結束的任務就會被截掉而漏推。

    沒給 ``lang`` 時用目前請求的語言；快取鍵要含語言，否則同一位使用者
    切換語言後會先吃到另一種語言的快取。
    """
    lang = lang or get_current_language()
    key = (user.id, limit, own_only, lang)
    now = time.monotonic()
    with _recent_cache_lock:
        cached = _recent_cache.get(key)
    if cached is not None and now - cached[0] < _RECENT_CACHE_TTL_SECONDS:
        # 呼叫端（WS）會在回傳值上再掛 reminders，一律給複本
        return cached[1].model_copy(deep=True)
    snapshot = _build_recent_for_user(
        session=session, user=user, limit=limit, own_only=own_only, lang=lang
    )
    with _recent_cache_lock:
        for stale_key in [
            k for k, (at, _snap) in _recent_cache.items()
            if now - at >= _RECENT_CACHE_TTL_SECONDS
        ]:
            del _recent_cache[stale_key]
        existing = _recent_cache.get(key)
        # 時間戳用查詢開始前的 now，不是寫入當下：慢查詢讀到的舊資料
        # 不該在寫入後再被當成新鮮快取用滿一個 TTL；且若重建期間已有
        # 較新的快照寫入（時間戳晚於 now），不覆蓋它，避免狀態倒退。
        if existing is None or existing[0] < now:
            _recent_cache[key] = (now, snapshot)
    return snapshot.model_copy(deep=True)


def _build_recent_for_user(
    *,
    session: Session,
    user: User,
    limit: int,
    own_only: bool,
    lang: str | None = None,
) -> JobsListResponse:
    since = _now() - timedelta(days=_HISTORY_WINDOW_DAYS)
    all_items = _aggregate_jobs(
        session=session,
        user=user,
        kinds=None,
        since=since,
        own_only=own_only,
        lang=lang,
    )
    active_count = sum(1 for j in all_items if j.status in ACTIVE_JOB_STATUSES)

    actives = [j for j in all_items if j.status in ACTIVE_JOB_STATUSES]
    others = [j for j in all_items if j.status not in ACTIVE_JOB_STATUSES]
    # active 全部納入（即使超過 limit，也要全部讓 user 看到正在跑的）；
    # 已結束任務另外固定保留最近 limit 筆，不能被進行中任務擠掉：
    # 前端靠快照裡出現終態任務才知道轉換，進行中超過 limit 時若歷史
    # 變 0 筆，剛結束的任務會直接從快照消失而漏掉通知。others 已依
    # updated_at 由新到舊排序，剛結束的排在前面。
    page = actives + others[:limit]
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


def _detail_vm_request(
    session: Session, raw_id: str, user: User, *, lang: str | None = None
) -> JobDetail:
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
    viewer_is_admin = _is_admin(user)
    item = _vm_request_to_job(
        req,
        lang=lang,
        is_admin=viewer_is_admin,
        provision_finished_at=_latest_provision_finished_at(session, req),
    )
    extra: dict[str, Any] = {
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
    if not _can_see_vmid(user):
        extra.pop("vmid", None)
        item = _without_meta_vmid(item)
    return JobDetail(
        item=item,
        # 錯誤原文只給管理員；非管理員的通用說明已在 item.message
        error=(
            req.provisioning_error
            if viewer_is_admin and not _consumed_request_message(req, lang=lang)
            else None
        ),
        extra=extra,
    )


def _detail_spec_change(
    session: Session, raw_id: str, user: User, *, lang: str | None = None
) -> JobDetail:
    try:
        sc_uuid = uuid.UUID(raw_id)
    except ValueError as e:
        raise JobNotFoundError(f"invalid spec_change id {raw_id}") from e
    req = session.exec(
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .options(selectinload(SpecChangeRequest.gpus))
        .where(SpecChangeRequest.id == sc_uuid)
    ).first()
    if req is None:
        raise JobNotFoundError("spec change not found")
    _ensure_owner_or_admin(user, req.user_id)
    show_vmid = _can_see_vmid(user)
    item = _spec_change_to_job(req, lang=lang, show_vmid=show_vmid)
    extra: dict[str, Any] = {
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
    if not show_vmid:
        extra.pop("vmid", None)
        item = _without_meta_vmid(item)
    if req.change_type == SpecChangeType.gpu:
        # 顯卡調整的內容不在 CPU／記憶體／磁碟欄位：現有與申請的顯卡
        # 清單在 spec_change_request_gpus，目標節點在 target_node。
        # label 與規格申請列表共用同一來源；查不到型號時退回 mapping id。
        # 函式內匯入，避免與規格申請服務的匯入關係形成循環。
        from app.services.vm import spec_change_service

        gpu_labels = spec_change_service._gpu_labels([req])
        extra["current_gpus"] = [
            gpu.model_dump()
            for gpu in spec_change_service._gpu_public(
                req, SpecChangeGpuSide.current, gpu_labels
            )
        ]
        extra["requested_gpus"] = [
            gpu.model_dump()
            for gpu in spec_change_service._gpu_public(
                req, SpecChangeGpuSide.requested, gpu_labels
            )
        ]
        extra["target_node"] = req.target_node
    return JobDetail(item=item, error=None, extra=extra)


def _detail_deletion(
    session: Session, raw_id: str, user: User, *, lang: str | None = None
) -> JobDetail:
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
    show_vmid = _can_see_vmid(user)
    item = _deletion_to_job(
        req,
        user_email=req.user.email if req.user else None,
        lang=lang,
        show_vmid=show_vmid,
    )
    extra: dict[str, Any] = {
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
    if not show_vmid:
        extra.pop("vmid", None)
        item = _without_meta_vmid(item)
    return JobDetail(item=item, error=req.error_message, extra=extra)


# TaskRecord.payload／result 裡不可外流的欄位：自訂登入密碼只存雜湊
# （Windows 則是加密後的明文），API 不回傳。
_SECRET_PAYLOAD_KEYS = frozenset({"login_password_hash", "login_password_enc"})


def _without_secret_keys(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in _SECRET_PAYLOAD_KEYS}


# payload／result 裡的 VMID 相關鍵：非老師看詳情時連巢狀物件裡的都要去掉，
# 否則整份 JSON 印出來還是看得到 VMID。鍵名是 "vmid"、以 "_vmid" 結尾
# （allocated_vmid、temp_vmid、old_pve_vmid 等），或備份檔路徑 "volid"
# （檔名本身就含 VMID，例如 vzdump-qemu-101-…）。
def _is_vmid_key(key: Any) -> bool:
    return key == "vmid" or key == "volid" or (
        isinstance(key, str) and key.endswith("_vmid")
    )


def _without_vmid_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_vmid_keys(item)
            for key, item in value.items()
            if not _is_vmid_key(key)
        }
    if isinstance(value, list):
        return [_without_vmid_keys(item) for item in value]
    return value


def _detail_task_record(
    session: Session, raw_id: str, user: User, *, lang: str | None = None
) -> JobDetail:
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

    show_vmid = _can_see_vmid(user)
    item = _task_record_to_job(
        record,
        user_email=owner.email if owner else None,
        template_name=template_name,
        lang=lang,
        show_vmid=show_vmid,
    )
    # 範本克隆的 payload 含自訂密碼的雜湊與 Windows 加密密碼，
    # 只有克隆成功後才會被清掉；詳情一律不回傳這兩個欄位，
    # 排隊中、執行中與失敗的任務都不例外。
    payload = _without_secret_keys(_parse_json(record.payload))
    result = _without_secret_keys(_parse_json(record.result))
    if not show_vmid:
        # 非老師連 payload／result 裡的 VMID 也不能看到
        payload = _without_vmid_keys(payload)
        result = _without_vmid_keys(result)
    extra: dict[str, Any] = {
        "task_type": record.task_type,
        "template_id": str(record.template_id) if record.template_id else None,
        "template_name": template_name,
        "raw_status": record.status.value,
        "resource_vmid": record.resource_vmid,
        "payload": payload,
        "result": result,
        "started_at": _isoformat(record.started_at),
        "finished_at": _isoformat(record.finished_at),
    }
    if not show_vmid:
        extra.pop("resource_vmid", None)
        item = _without_meta_vmid(item)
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



def get_job_detail(
    *, session: Session, user: User, job_id: str, lang: str | None = None
) -> JobDetail:
    """job_id 格式：<kind>:<source_id>。"""
    if ":" not in job_id:
        raise JobNotFoundError(f"invalid job id {job_id}")
    kind_str, _, raw_id = job_id.partition(":")
    try:
        kind = JobKind(kind_str)
    except ValueError as e:
        raise JobNotFoundError(f"unknown kind {kind_str}") from e
    fetcher = _DETAIL_FETCHERS[kind]
    return fetcher(session, raw_id, user, lang=lang)
