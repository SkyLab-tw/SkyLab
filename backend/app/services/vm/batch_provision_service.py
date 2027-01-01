"""批量建立資源服務 — 包含逐一排隊邏輯"""

import asyncio
import logging
import re
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import Session, col, select

from app.core.db import engine
from app.core.i18n import t
from app.exceptions import BadRequestError
from app.infrastructure.queue import enqueue_task_sync
from app.models import (
    ClassCapacityReservation,
    IpAllocation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from app.models.trash import with_trashed
from app.repositories import batch_provision as bp_repo
from app.repositories import resource as resource_repo
from app.repositories import vm_template as vm_template_repo
from app.schemas import LXCCreateRequest, VMCreateRequest
from app.schemas.batch_provision import (
    BatchProvisionJobPublic,
    BatchProvisionJobSpec,
    BatchProvisionTaskPublic,
    ScheduleSlotPublic,
)
from app.services.network import ip_management_service
from app.services.proxmox import provisioning_service, proxmox_service
from app.services.resource import quota_service
from app.services.teaching import class_schedule_service
from app.services.teaching.student_machine_mapping import (
    machine_node_for_job,
    mapping_moved_to_newer_job,
    upsert_student_machine_mapping,
)
from app.services.template import clone_service, password_policy
from app.utils.login_password import generate_login_password
from app.utils.timeutil import normalize_datetime

logger = logging.getLogger(__name__)

TASK_RUN_BATCH_JOB = "batch_provision.run"

# running 超過這個時數且毫無進度的 job 視為 worker 已死（例如被 OOM kill）
STALE_BATCH_JOB_HOURS = 2.0

# 更短的版本，給等不了兩小時的地方：補加學生的建機工作（老師在課堂上替一位學生
# 建機）超過這段時間沒有任何進度就回收，班級重試也以它判斷 running 的 task 已經
# 卡死。worker 還活著時心跳每 BATCH_HEARTBEAT_SECONDS 秒刷新一次進度，不會誤判。
# class_provision_service.STALE_TASK_MINUTES 就是這個值
STALE_TASK_MINUTES = 30

# worker 等 PVE clone 時多久記一次心跳（刷新 running task 的 started_at）
BATCH_HEARTBEAT_SECONDS = 60

# 已核准超過這麼久仍沒有 worker 接手（入列失敗、Redis 掉資料）就由排程重新入列
APPROVED_JOB_REQUEUE_MINUTES = 5

# 記錄單台失敗時資料庫短暫斷線的退避重試：每次都開新 Session，資料庫恢復後
# 還能把失敗記下來，批次才不會因為這一台的記錄寫不進去就整批停住
TASK_FAILURE_RECORD_ATTEMPTS = 3
TASK_FAILURE_RECORD_BASE_DELAY_SECONDS = 0.5


# ─── 公開 API ─────────────────────────────────────────────────────────────────


def submit_batch_job_for_users(
    *,
    session: Session,
    member_user_ids: list[uuid.UUID],
    initiated_by_id: uuid.UUID,
    resource_type: str,
    hostname_prefix: str,
    params: dict,
    teaching_class_id: uuid.UUID,
    capacity_reserved: bool = False,
    initial_status: BatchProvisionJobStatus = BatchProvisionJobStatus.pending_review,
    reviewer_id: uuid.UUID | None = None,
    late_join_node_id: uuid.UUID | None = None,
    commit: bool = True,
) -> uuid.UUID:
    """Create a reviewed batch for an explicit class-student roster.

    預設送出待審核的工作並 commit。補加學生的工作建立時就已核准
    （``initial_status``／``reviewer_id``）、指向它要建的機器節點
    （``late_join_node_id``），並以 ``commit=False`` 留給呼叫端在同一個交易
    裡一起 commit。
    """
    if not member_user_ids:
        raise BadRequestError(t("batch_provision.no_students"))

    # 範本系統 2.0：指定 vm_template_id 時走克隆路徑，範本必須存在且 ready
    if params.get("vm_template_id"):
        template = vm_template_repo.get_template(
            session=session,
            template_id=uuid.UUID(str(params["vm_template_id"])),
        )
        if template is None or template.status != VMTemplateStatus.ready:
            raise BadRequestError(t("batch_provision.template_not_ready"))

    # 防護：子網必須已設定
    ip_management_service.ensure_subnet_configured(session)

    # 檢查可用 IP 是否足夠
    stats = ip_management_service.get_ip_stats(session)
    if not capacity_reserved and stats["available"] < len(member_user_ids):
        raise BadRequestError(
            t(
                "batch_provision.insufficient_ip",
                needed=len(member_user_ids),
                available=stats["available"],
            )
        )

    job = bp_repo.create_job(
        session=session,
        teaching_class_id=teaching_class_id,
        initiated_by=initiated_by_id,
        resource_type=resource_type,
        hostname_prefix=hostname_prefix,
        template_params=params,
        member_user_ids=member_user_ids,
        initial_status=initial_status,
        reviewer_id=reviewer_id,
        late_join_node_id=late_join_node_id,
        commit=commit,
    )

    logger.info(
        "Batch provision job %s submitted (%s): %s members, type=%s prefix=%s",
        job.id,
        initial_status.value,
        len(member_user_ids),
        resource_type,
        hostname_prefix,
    )
    return job.id


def review_batch_jobs(
    *,
    session: Session,
    job_ids: list[uuid.UUID],
    reviewer_id: uuid.UUID,
    decision: BatchProvisionJobStatus,
    review_comment: str | None = None,
) -> list[BatchProvisionJob]:
    """Review all current jobs of a class as one atomic decision.

    審核一律以班級為單位：狀態轉換是一次條件式 UPDATE，兩位管理員同時按下時
    只有一邊成功，另一邊拿到 BadRequestError；核准後才把每個工作入列。
    """
    if not job_ids:
        raise BadRequestError(t("batch_provision.class_no_pending_jobs"))
    jobs = bp_repo.transition_pending_reviews(
        session=session,
        job_ids=job_ids,
        reviewer_id=reviewer_id,
        decision=decision,
        review_comment=review_comment,
    )
    if len(jobs) != len(set(job_ids)):
        raise BadRequestError(
            t("batch_provision.class_jobs_not_all_pending")
        )
    if decision == BatchProvisionJobStatus.approved:
        for job in jobs:
            enqueue_approved_job(
                session=session, job_id=job.id, reviewer_id=reviewer_id
            )
    logger.info(
        "Teaching class batch jobs %s reviewed as %s by %s",
        ",".join(str(job.id) for job in jobs),
        decision.value,
        reviewer_id,
    )
    return jobs


def _template_names_for_jobs(
    session: Session, jobs: list[BatchProvisionJob]
) -> dict[uuid.UUID, str]:
    """依各 job 參數裡的 vm_template_id 批次查平台範本名稱，一次查完。

    範本在回收桶裡時也要查得到名稱（審核者仍要看得出來源），所以用
    ``with_trashed``；查不到或 id 不是合法 UUID 時不補名稱，交給前端
    依 ostemplate／template_id 等備援顯示。
    """
    template_ids: set[uuid.UUID] = set()
    for job in jobs:
        raw = bp_repo.job_params(job).get("vm_template_id")
        if not raw:
            continue
        try:
            template_ids.add(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not template_ids:
        return {}
    return {
        row.id: row.name
        for row in session.exec(
            with_trashed(
                select(VMTemplate).where(col(VMTemplate.id).in_(list(template_ids)))
            )
        ).all()
    }


def _template_name_for_job(
    job: BatchProvisionJob, template_names: dict[uuid.UUID, str]
) -> str | None:
    raw = bp_repo.job_params(job).get("vm_template_id")
    if not raw:
        return None
    try:
        return template_names.get(uuid.UUID(str(raw)))
    except ValueError:
        return None


def _build_public(
    job: BatchProvisionJob,
    *,
    tasks: list[BatchProvisionTask],
    users: dict[uuid.UUID, User],
    teaching_class: TeachingClass | None,
    slots: list,
    template_name: str | None = None,
) -> BatchProvisionJobPublic:
    """用已載入的 tasks／users／班級／時段組成回應，不再查資料庫。"""
    # Parse the JSON-encoded spec snapshot.
    params = bp_repo.job_params(job)
    spec = BatchProvisionJobSpec(
        cores=params.get("cores"),
        memory=params.get("memory"),
        disk_size=params.get("disk_size"),
        rootfs_size=params.get("rootfs_size"),
        ostemplate=params.get("ostemplate"),
        template_id=params.get("template_id"),
        vm_template_id=params.get("vm_template_id"),
        template_name=template_name,
        username=params.get("username"),
        environment_type=params.get("environment_type"),
        os_info=params.get("os_info"),
        expiry_date=params.get("expiry_date"),
    )

    task_publics = [
        BatchProvisionTaskPublic(
            id=task.id,
            user_id=task.user_id,
            user_email=users[task.user_id].email if task.user_id in users else None,
            user_name=users[task.user_id].full_name if task.user_id in users else None,
            member_index=task.member_index,
            vmid=task.vmid,
            status=task.status,
            error=task.error,
            started_at=task.started_at,
            finished_at=task.finished_at,
        )
        for task in tasks
    ]

    initiator = users.get(job.initiated_by) if job.initiated_by else None
    reviewer = users.get(job.reviewer_id) if job.reviewer_id else None

    return BatchProvisionJobPublic(
        id=job.id,
        teaching_class_id=job.teaching_class_id,
        teaching_class_name=teaching_class.name if teaching_class else None,
        resource_type=job.resource_type,
        hostname_prefix=job.hostname_prefix,
        status=job.status,
        total=job.total,
        done=job.done,
        failed_count=job.failed_count,
        created_at=job.created_at,
        finished_at=job.finished_at,
        initiated_by=job.initiated_by,
        initiated_by_email=initiator.email if initiator else None,
        initiated_by_name=initiator.full_name if initiator else None,
        reviewer_id=job.reviewer_id,
        reviewer_email=reviewer.email if reviewer else None,
        reviewed_at=job.reviewed_at,
        review_comment=job.review_comment,
        schedule_slots=[
            ScheduleSlotPublic(
                weekday=slot.weekday,
                start_time=slot.start_time,
                end_time=slot.end_time,
            )
            for slot in slots
        ],
        boot_lead_minutes=teaching_class.boot_lead_minutes if teaching_class else None,
        shutdown_grace_minutes=(
            teaching_class.shutdown_grace_minutes if teaching_class else None
        ),
        schedule_timezone=teaching_class.timezone if teaching_class else None,
        next_window_start=job.next_window_start,
        next_window_end=job.next_window_end,
        spec=spec,
        tasks=task_publics,
    )


def to_public(session: Session, job: BatchProvisionJob) -> BatchProvisionJobPublic:
    """把 job 連同 task、發起人／審核人與班級名稱組成審核頁用的回應。"""
    tasks = bp_repo.get_job_tasks(session=session, job_id=job.id)

    # Collect every user we want to display: task owners + initiator + reviewer.
    user_ids: set[uuid.UUID] = {task.user_id for task in tasks}
    if job.initiated_by:
        user_ids.add(job.initiated_by)
    if job.reviewer_id:
        user_ids.add(job.reviewer_id)

    users: dict[uuid.UUID, User] = {}
    if user_ids:
        rows = session.exec(select(User).where(col(User.id).in_(list(user_ids)))).all()
        users = {user.id: user for user in rows}

    teaching_class = (
        session.get(TeachingClass, job.teaching_class_id)
        if job.teaching_class_id
        else None
    )
    template_names = _template_names_for_jobs(session, [job])
    return _build_public(
        job,
        tasks=tasks,
        users=users,
        teaching_class=teaching_class,
        slots=class_schedule_service.list_slots(session, job.teaching_class_id),
        template_name=_template_name_for_job(job, template_names),
    )


def to_public_many(
    session: Session, jobs: list[BatchProvisionJob]
) -> list[BatchProvisionJobPublic]:
    """一次把多筆 job 轉成回應：tasks、users、classes、時段各只查一次。

    審核列表每 30 秒輪詢，逐筆呼叫 ``to_public`` 會隨 job 數線性放大查詢數；
    這裡先把所有需要的資料批次載入，再逐筆組裝，維持輸入的順序。
    """
    if not jobs:
        return []
    tasks_by_job = bp_repo.get_tasks_for_jobs(
        session=session, job_ids=[job.id for job in jobs]
    )
    user_ids: set[uuid.UUID] = set()
    for job in jobs:
        for task in tasks_by_job.get(job.id, []):
            user_ids.add(task.user_id)
        if job.initiated_by:
            user_ids.add(job.initiated_by)
        if job.reviewer_id:
            user_ids.add(job.reviewer_id)
    users: dict[uuid.UUID, User] = {}
    if user_ids:
        rows = session.exec(select(User).where(col(User.id).in_(list(user_ids)))).all()
        users = {user.id: user for user in rows}
    class_ids = {job.teaching_class_id for job in jobs if job.teaching_class_id}
    classes: dict[uuid.UUID, TeachingClass] = {}
    if class_ids:
        rows = session.exec(
            select(TeachingClass).where(col(TeachingClass.id).in_(list(class_ids)))
        ).all()
        classes = {item.id: item for item in rows}
    slots_by_class = class_schedule_service.slots_by_class(session, class_ids)
    template_names = _template_names_for_jobs(session, jobs)
    return [
        _build_public(
            job,
            tasks=tasks_by_job.get(job.id, []),
            users=users,
            teaching_class=(
                classes.get(job.teaching_class_id)
                if job.teaching_class_id
                else None
            ),
            slots=slots_by_class.get(job.teaching_class_id, [])
            if job.teaching_class_id
            else [],
            template_name=_template_name_for_job(job, template_names),
        )
        for job in jobs
    ]


# ─── 背景排隊執行 ──────────────────────────────────────────────────────────────


def batch_run_task_id(job_id: uuid.UUID) -> str:
    """一個 job 的 arq job id；核准入列與排程補入列共用，排隊中不會重複入列。"""
    return f"batch_provision:{job_id}"


def _enqueue_job_run(
    *, session: Session, job_id: uuid.UUID, reviewer_id: uuid.UUID
) -> Any:
    """把已核准的 job 交給 arq worker 執行；同一 job 已在排隊／執行中時回 None。

    之前用 daemon thread 跑在 API 行程裡：API 重啟整批就消失，只能等
    ``reap_stale_batch_jobs`` 兩小時後標成 failed。arq 的 job 存在 Redis，
    還在排隊、尚未開始的 job 在 worker 重啟後會照常執行；但執行中的 job
    不會續跑：worker 正常關機時 arq 會取消進行中的 job，``max_tries=1``
    讓重啟後的重排直接以 max retries exceeded 收掉，而 ``_run_queue``
    起手的 approved→running 條件式轉換也不接受已是 running 的工作，
    所以工作會停在 running，只能等 ``reap_stale_batch_jobs``（一般工作
    兩小時、補加工作 30 分鐘）回收。部署 worker 前先讓執行中的批次
    跑完，別以為重啟安全。
    """
    return enqueue_task_sync(
        session=session,
        task_type=TASK_RUN_BATCH_JOB,
        user_id=reviewer_id,
        payload={"job_id": str(job_id)},
        job_id=batch_run_task_id(job_id),
    )


def enqueue_approved_job(
    *, session: Session, job_id: uuid.UUID, reviewer_id: uuid.UUID
) -> None:
    """核准後入列；失敗不讓審核失敗。

    走到這裡 job 已經以 approved 寫進 DB，入列失敗時回錯誤反而讓審核者以為
    沒核准成功（再按一次只會得到「已不是待審」）。排程的
    ``requeue_stalled_approved_jobs`` 會在幾分鐘內把它重新入列，所以這裡只記
    ERROR，審核照常回成功。管理員審核與補加學生（工作建立時就已核准，
    commit 之後才入列）共用。
    """
    try:
        _enqueue_job_run(session=session, job_id=job_id, reviewer_id=reviewer_id)
    except Exception:
        session.rollback()
        logger.exception(
            "Batch provision job %s approved but enqueue failed; the scheduler "
            "will re-enqueue it within %s minutes",
            job_id,
            APPROVED_JOB_REQUEUE_MINUTES,
        )


def requeue_stalled_approved_jobs(
    *, stalled_minutes: float = APPROVED_JOB_REQUEUE_MINUTES
) -> int:
    """排程安全網：已核准、超過 ``stalled_minutes`` 仍沒有 worker 接手的 job 重新入列。

    核准時入列失敗（Redis 斷線、逾時）或排隊中的 arq job 遺失，job 會永遠停在
    「已核准」。arq job id 固定（``batch_run_task_id``），還在排隊／執行中的不會
    重複入列；就算真的多跑一次，``_run_queue`` 起手的 approved→running 條件式
    轉換也只會讓其中一個執行。回傳本輪重新入列的 job 數。
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=stalled_minutes)
    requeued = 0
    try:
        with Session(engine) as session:
            jobs = list(
                session.exec(
                    select(BatchProvisionJob).where(
                        BatchProvisionJob.status == BatchProvisionJobStatus.approved,
                        or_(
                            col(BatchProvisionJob.reviewed_at) <= cutoff,
                            and_(
                                col(BatchProvisionJob.reviewed_at).is_(None),
                                col(BatchProvisionJob.created_at) <= cutoff,
                            ),
                        ),
                    )
                ).all()
            )
            for job in jobs:
                user_id = job.reviewer_id or job.initiated_by
                if user_id is None:
                    teaching_class = session.get(TeachingClass, job.teaching_class_id)
                    user_id = teaching_class.owner_id if teaching_class else None
                if user_id is None:
                    logger.error(
                        "Approved batch job %s has no reviewer, initiator or class "
                        "owner to enqueue it as; it cannot be started",
                        job.id,
                    )
                    continue
                try:
                    record = _enqueue_job_run(
                        session=session, job_id=job.id, reviewer_id=user_id
                    )
                except Exception:
                    session.rollback()
                    logger.exception(
                        "Failed to re-enqueue approved batch provision job %s", job.id
                    )
                    continue
                if record is not None:
                    requeued += 1
                    logger.warning(
                        "Approved batch provision job %s had no worker; re-enqueued",
                        job.id,
                    )
    except Exception:
        logger.exception("requeue_stalled_approved_jobs failed")
    return requeued


def record_heartbeat(job_id: uuid.UUID) -> int:
    """刷新 job 內 running task 的心跳；回傳更新的 task 數。"""
    with Session(engine) as session:
        return bp_repo.touch_running_task_heartbeat(session=session, job_id=job_id)


async def heartbeat_loop(
    job_id: uuid.UUID, *, interval_seconds: float = BATCH_HEARTBEAT_SECONDS
) -> None:
    """worker 端心跳：每 ``interval_seconds`` 秒刷新一次，直到被取消。

    跟著 arq job 的 coroutine 走：job 超過 6 小時上限被 arq 取消時心跳一起
    停，卡住的 clone 之後仍會被 ``reap_stale_batch_jobs`` 回收。
    """
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await asyncio.to_thread(record_heartbeat, job_id)
        except Exception:
            logger.exception("Batch provision heartbeat failed for job %s", job_id)


def run_batch_job_task(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """worker 端 handler：解包 payload 後跑 ``_run_queue``。

    全部失敗時拋出帶台數的錯誤，讓 TaskRecord 標成 failed；部分失敗時
    結果帶 ``warning``，任務中心與推播顯示警告而不是成功。``_run_queue``
    已先完成班級收尾，這裡才拋出。
    """
    job_id = uuid.UUID(str(payload["job_id"]))
    logger.info("Batch provision task %s started for job %s", task_id, job_id)
    summary = _run_queue(job_id) or {}
    result: dict[str, Any] = {"job_id": str(job_id)}
    if isinstance(summary, dict):
        for key in ("status", "done", "failed", "total", "warning"):
            if key in summary:
                result[key] = summary[key]
    if summary.get("status") == BatchProvisionJobStatus.failed.value:
        raise RuntimeError(
            t(
                "batch_provision.all_failed",
                failed=summary.get("failed", 0),
                total=summary.get("total", 0),
            )
        )
    return result


def _job_result_summary(
    *,
    job_id: uuid.UUID,
    status: BatchProvisionJobStatus,
    done: int,
    failed: int,
    total: int,
) -> dict[str, Any]:
    """``_run_queue`` 結束後的結果摘要；部分失敗時帶 ``warning``。"""
    result: dict[str, Any] = {
        "job_id": str(job_id),
        "status": status.value,
        "done": done,
        "failed": failed,
        "total": total,
    }
    if failed > 0 and done > 0:
        result["warning"] = t(
            "batch_provision.partial_failed_warning", failed=failed, total=total
        )
    return result


def _run_queue(job_id: uuid.UUID) -> dict[str, Any]:
    """逐一建立每個成員的資源（在 arq worker 內執行）。

    回傳本次執行的結果摘要（job_id／status／done／failed／total，失敗時
    另帶 warning）；沒有真正執行（工作已在執行中、已結案或已消失）時
    只回 job_id。
    """
    with Session(engine) as session:
        if not bp_repo.transition_job_to_running(
            session=session, job_id=job_id
        ):
            return {"job_id": str(job_id)}

    with Session(engine) as session:
        tasks = bp_repo.get_pending_tasks(session=session, job_id=job_id)
        task_ids = [t.id for t in tasks]
        job = session.get(BatchProvisionJob, job_id)
        late_join = job is not None and job.late_join_node_id is not None

    for task_id in task_ids:
        try:
            _process_task(job_id=job_id, task_id=task_id)
        except Exception:
            # 逐台隔離：單台意外的例外不該讓剩下的學生停在等待。失敗的
            # 記錄由 _process_task 內部以退避重試處理，這裡只記 ERROR
            # 後繼續下一台
            logger.exception(
                "Batch task %s of job %s raised unexpectedly; continuing "
                "with the next task",
                task_id,
                job_id,
            )

    if late_join:
        # 補加工作先替它的學生套網路設定，套完才把工作標成結束：名單以「補加
        # 工作還沒結束」表示網路設定還沒有結果（class_late_join_service.
        # pending_enrollment_ids）。反過來的話，機器建好、網路還沒套完的這段
        # 期間前端會當成就緒而停止輪詢，之後網路設定失敗就看不到。worker 在
        # 這兩步之間掛掉時工作停在執行中，回收時會再套一次（可以重複執行）才結案
        _set_up_late_join_network(job_id)

    summary: dict[str, Any] | None = None
    with Session(engine) as session:
        job = bp_repo.lock_job(session=session, job_id=job_id)
        if job is None:
            return {"job_id": str(job_id)}
        if job.status == BatchProvisionJobStatus.cancelled:
            return {"job_id": str(job_id)}
        teaching_class_id = job.teaching_class_id
        if job.status == BatchProvisionJobStatus.running:
            # 單台失敗的記錄可能在退避重試用完仍寫不進去，task 還停在
            # pending／running；收尾時先把這些未結的 task 標成 failed，
            # 計數與重試入口才不會缺失（reap 只挑 running 的 job）。
            for open_task in bp_repo.get_job_tasks(session=session, job_id=job_id):
                if open_task.status not in (
                    BatchProvisionTaskStatus.pending,
                    BatchProvisionTaskStatus.running,
                ):
                    continue
                bp_repo.mark_task_failed_if_open(
                    session=session,
                    task_id=open_task.id,
                    error="Provisioning failed. Retry or contact an administrator.",
                )
                _sync_class_machine_mapping(
                    session=session,
                    job_id=job_id,
                    task_id=open_task.id,
                    user_id=open_task.user_id,
                    commit=False,
                    keep_newer=True,
                )
            bp_repo.recount_job(session=session, job_id=job_id)
            # 部分失敗仍標 completed：週期性課程的自動開機與清單只認 completed，
            # 一台失敗就把整個工作標 failed 會讓全班都不再自動開機。失敗台數由
            # failed_count 呈現，前端據此顯示重試入口；全部失敗才標 failed。
            final = (
                BatchProvisionJobStatus.failed
                if job.failed_count > 0 and job.done == 0
                else BatchProvisionJobStatus.completed
            )
            job.status = final
            job.finished_at = datetime.now(UTC)
            session.add(job)
            session.commit()
            summary = _job_result_summary(
                job_id=job_id,
                status=final,
                done=job.done,
                failed=job.failed_count,
                total=job.total,
            )
            log = logger.warning if job.failed_count > 0 else logger.info
            log(
                "Batch provision job %s finished as %s: done=%d failed=%d total=%d",
                job_id,
                final.value,
                job.done,
                job.failed_count,
                job.total,
            )
        else:
            # 已被回收（reap）結案：終態以回收結果為準，晚到的成功已在
            # _record_task_success 補記
            closed_status = job.status
            closed_done = job.done
            closed_failed = job.failed_count
            closed_total = job.total
            session.rollback()
            logger.warning(
                "Batch provision job %s was closed as %s while the worker was "
                "still running; keeping that result",
                job_id,
                closed_status.value,
            )
            summary = _job_result_summary(
                job_id=job_id,
                status=closed_status,
                done=closed_done,
                failed=closed_failed,
                total=closed_total,
            )

    # 補加工作的網路設定已經在上面標成結束之前套過
    if teaching_class_id is not None and not late_join:
        _settle_class_after_job(job_id, teaching_class_id)
    return summary or {"job_id": str(job_id)}


def _set_up_late_join_network(job_id: uuid.UUID) -> None:
    """替補加工作的學生套網路設定；不往外丟，結果記在他們的名單列。"""
    # 函式內 import：class_late_join_service 經 class_provision_service 依賴本模組
    from app.services.teaching import class_late_join_service

    class_late_join_service.finish_job_by_id(job_id)


def _settle_class_after_job(job_id: uuid.UUID, teaching_class_id: uuid.UUID) -> None:
    """一份建機工作結束（晚到成功；一般工作也包括跑完、被回收）後替它的班級收尾。

    一般工作重算班級狀態。補加工作不重算：班級已經可以上課，同學的機器與
    班級狀態都不能因為補加的學生而改變，只由 ``class_late_join_service``
    替這份工作的學生套網路設定（它自己不往外丟）。補加工作跑完與被回收時，
    網路設定在標成結束之前就套了，不經這裡。讀取失敗時記 ERROR 後返回，和
    ``_refresh_teaching_class_status`` 一樣不往外丟（呼叫端是 worker 收尾與
    排程回收，不能因此中斷）。
    """
    try:
        with Session(engine) as session:
            job = session.get(BatchProvisionJob, job_id)
            late_join_node_id = job.late_join_node_id if job is not None else None
    except Exception:
        logger.exception(
            "Failed to read batch job %s to settle teaching class %s",
            job_id,
            teaching_class_id,
        )
        return
    if late_join_node_id is not None:
        _set_up_late_join_network(job_id)
        return
    _refresh_teaching_class_status(teaching_class_id)


def _refresh_teaching_class_status(teaching_class_id: uuid.UUID) -> None:
    """Advance the owning class once a node job reaches a terminal state.

    Without this the class list keeps showing "建立中" until a teacher happens
    to open the class workspace, which is the only other caller that recomputes
    the status.
    """
    from app.services.teaching import class_status_service

    try:
        with Session(engine) as session:
            class_status_service.recompute(
                session=session, class_id=teaching_class_id
            )
            session.commit()
    except Exception:
        logger.exception(
            "Failed to refresh teaching class status class_id=%s", teaching_class_id
        )


def _process_task(*, job_id: uuid.UUID, task_id: uuid.UUID) -> None:
    """執行單一成員的建立，並更新 task / job 計數。

    讀取與認領等開頭步驟的例外不往外丟：記 ERROR 後以有限次退避重試
    把這台標成 failed，批次繼續處理下一台；記錄也寫不進去時只記 ERROR
    返回，不讓整批停在 running 等回收。
    """
    try:
        _process_task_inner(job_id=job_id, task_id=task_id)
    except Exception:
        logger.exception(
            "Batch task %s of job %s failed before provisioning could be "
            "recorded; marking it failed",
            task_id,
            job_id,
        )
        _record_task_failure(job_id=job_id, task_id=task_id)


def _record_task_failure(
    *,
    job_id: uuid.UUID,
    task_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
) -> bool:
    """把單台 task 標成 failed 並重算 job 計數；資料庫短暫斷線時退避重試。

    每次嘗試都開新 Session（連線可能已失效）。全部嘗試都失敗時記 ERROR
    並回傳 False，不往外丟例外：呼叫端是批次迴圈，記錄失敗寫不進去
    也不該讓剩下的學生停在等待。回傳 True 代表已寫入。
    """
    delay = TASK_FAILURE_RECORD_BASE_DELAY_SECONDS
    for attempt in range(1, TASK_FAILURE_RECORD_ATTEMPTS + 1):
        try:
            with Session(engine) as session:
                resolved_user_id = user_id
                if resolved_user_id is None:
                    task_row = session.get(BatchProvisionTask, task_id)
                    resolved_user_id = (
                        task_row.user_id if task_row is not None else None
                    )
                bp_repo.lock_job(session=session, job_id=job_id)
                # 已被回收標 failed 的 task 不再覆寫、不重複計數
                bp_repo.mark_task_failed_if_open(
                    session=session,
                    task_id=task_id,
                    error="Provisioning failed. Retry or contact an administrator.",
                )
                # 被回收、老師也已按重試時，對應已經指到重試的 task：失敗的
                # 舊 task 不能搶回來（補加工作的節點永遠查得到，不會像一般
                # 工作那樣自然略過）
                if resolved_user_id is not None:
                    _sync_class_machine_mapping(
                        session=session,
                        job_id=job_id,
                        task_id=task_id,
                        user_id=resolved_user_id,
                        commit=False,
                        keep_newer=True,
                    )
                bp_repo.recount_job(session=session, job_id=job_id)
                session.commit()
            return True
        except Exception:
            if attempt >= TASK_FAILURE_RECORD_ATTEMPTS:
                logger.exception(
                    "Failed to record batch task %s of job %s as failed after "
                    "%s attempts",
                    task_id,
                    job_id,
                    TASK_FAILURE_RECORD_ATTEMPTS,
                )
                return False
            logger.warning(
                "Recording batch task %s failure attempt %s/%s failed; retrying",
                task_id,
                attempt,
                TASK_FAILURE_RECORD_ATTEMPTS,
            )
            time.sleep(delay)
            delay *= 2
    return False


def _process_task_inner(*, job_id: uuid.UUID, task_id: uuid.UUID) -> None:
    """執行單一成員的建立，並更新 task / job 計數。"""
    # 讀取必要資訊
    with Session(engine) as session:
        task = session.get(BatchProvisionTask, task_id)
        if task is None:
            return
        job = bp_repo.get_job(session=session, job_id=job_id)
        if job is None:
            return
        params = bp_repo.job_params(job)
        member_index = task.member_index
        user_id = task.user_id
        resource_type = job.resource_type
        teaching_class_id = job.teaching_class_id
        hostname = _build_hostname(job.hostname_prefix, member_index)
        teaching_class = session.get(TeachingClass, teaching_class_id)
        class_archived = (
            teaching_class is None
            or teaching_class.status == TeachingClassStatus.archived
        )
        job_cancelled = job.status == BatchProvisionJobStatus.cancelled
        initiated_by_id = job.initiated_by
        reservation_key = (
            f"{params['ip_reservation_prefix']}:{user_id}"
            if params.get("ip_reservation_prefix")
            else None
        )

    if class_archived or job_cancelled:
        with Session(engine) as session:
            bp_repo.lock_job(session=session, job_id=job_id)
            bp_repo.mark_task_failed_if_open(
                session=session,
                task_id=task_id,
                error="Teaching class is archived or provisioning was cancelled",
            )
            bp_repo.recount_job(session=session, job_id=job_id)
            session.commit()
        return

    with Session(engine) as session:
        if not bp_repo.claim_pending_task(
            session=session, job_id=job_id, task_id=task_id
        ):
            # job 已被回收（reap）或結案、task 已標 failed：不要再替它建機器
            logger.warning(
                "Batch task %s of job %s is no longer pending; skipping",
                task_id,
                job_id,
            )
            return

    try:
        with Session(engine) as session:
            vmid = _provision_one(
                session=session,
                resource_type=resource_type,
                hostname=hostname,
                user_id=user_id,
                params=params,
                # 班級機器建好先不開機：開關機由排程器照班級課表處理
                start=False,
                batch_job_id=job_id,
                teaching_class_id=teaching_class_id,
                target_node=_class_target_node(
                    session=session, job_id=job_id, user_id=user_id
                ),
            )

        # E1：批量建立完成點也建初始快照（best-effort）
        with Session(engine) as session:
            resource = resource_repo.assign_to_teaching_class(
                session=session,
                vmid=vmid,
                teaching_class_id=teaching_class_id,
            )
            if resource is None:
                # 機器建出來了但沒有 resources 列可以掛班級：留著它只會變成
                # 沒人管得到的孤兒，重試還會再開一台。與「班級已封存」走同
                # 一條清理路徑（刪機、刪 DB 列、釋放 IP）後才讓 task 失敗。
                _discard_provisioned_machine(
                    vmid=vmid,
                    initiated_by_id=initiated_by_id,
                    reason=f"resource {vmid} has no database record",
                    reservation_key=reservation_key,
                )
                raise RuntimeError(
                    f"Provisioned class resource {vmid} has no database record"
                )
            teaching_class = session.get(TeachingClass, teaching_class_id)
            if (
                teaching_class is None
                or teaching_class.status == TeachingClassStatus.archived
            ):
                _discard_provisioned_machine(
                    vmid=vmid,
                    initiated_by_id=initiated_by_id,
                    reason="teaching class archived during provisioning",
                    reservation_key=reservation_key,
                )
                raise RuntimeError(
                    "Teaching class was archived while resource was provisioning"
                )
            if _superseded_by_retry(session=session, task_id=task_id):
                # 等 clone 的期間被回收、老師也已按重試：新的 job 會替這位學生
                # 再建一台，這台留著就是重複的機器
                _discard_provisioned_machine(
                    vmid=vmid,
                    initiated_by_id=initiated_by_id,
                    reason="task was reaped and superseded by a class retry",
                    reservation_key=reservation_key,
                )
                raise RuntimeError(
                    "Batch task was superseded by a class retry while provisioning"
                )

        # Snapshot failure must not turn a successfully created resource into
        # a failed task, otherwise retrying can create a duplicate machine.
        try:
            from app.services.resource import reset_service

            reset_service.ensure_init_snapshot(vmid)
        except Exception:
            logger.warning("Initial snapshot failed for class vmid=%s", vmid)

        try:
            late = _record_task_success(
                job_id=job_id, task_id=task_id, user_id=user_id, vmid=vmid
            )
        except Exception:
            # 授權紀錄寫不進去 = 學生拿不到這台機器；留著它，重試時又會再
            # 開一台。同樣先清掉機器再讓 task 失敗。
            _discard_provisioned_machine(
                vmid=vmid,
                initiated_by_id=initiated_by_id,
                reason=f"failed to record class machine grant for task {task_id}",
                reservation_key=reservation_key,
            )
            raise

        if late:
            logger.warning(
                "Batch task %s finished after it was reaped; recorded the late "
                "success: vmid=%s user=%s",
                task_id,
                vmid,
                user_id,
            )
            if teaching_class_id is not None:
                _settle_class_after_job(job_id, teaching_class_id)
        else:
            logger.info("Batch task %s done: vmid=%d user=%s", task_id, vmid, user_id)

    except Exception:
        logger.exception("Batch task failed task=%s user=%s", task_id, user_id)
        # 記錄失敗本身也可能遇到資料庫短暫斷線：退避重試寫入，寫不進去
        # 只記 ERROR，不往外丟（呼叫端是批次迴圈，要繼續下一台）
        _record_task_failure(job_id=job_id, task_id=task_id, user_id=user_id)


def _record_task_success(
    *, job_id: uuid.UUID, task_id: uuid.UUID, user_id: uuid.UUID, vmid: int
) -> bool:
    """把建好的機器記到 task 上（同一個交易內：task、學生對應、job 計數）。

    回傳 True 代表這是晚到的成功：worker 等 clone 的期間 task 已被回收標成
    failed。機器最後還是建好了，照樣記成 completed；計數依 task 現況重算，
    不會重複計算，job 若已被標成 failed 也會改回 completed。
    """
    with Session(engine) as session:
        bp_repo.lock_job(session=session, job_id=job_id)
        previous = bp_repo.mark_task_completed(
            session=session, task_id=task_id, vmid=vmid
        )
        _sync_class_machine_mapping(
            session=session,
            job_id=job_id,
            task_id=task_id,
            user_id=user_id,
            commit=False,
        )
        bp_repo.recount_job(session=session, job_id=job_id)
        session.commit()
    return previous is not None and previous != BatchProvisionTaskStatus.running


def _superseded_by_retry(*, session: Session, task_id: uuid.UUID) -> bool:
    """被回收的 task 之後，班級重試是否已替同一位學生送出新的建機 task。

    只看「被標 failed 之後才建立」的同班、同機器節點的 job：同一位學生
    在其他機器節點的 job 不算（重試會替每個失敗的節點各送一個新 job，
    別的節點的新 task 不能取代這台）。新 task 又失敗了也不算，這台晚到
    的機器照常記入。舊工作的機器節點查不到時（例如沒有節點列與預留前
    鍵可反查）沿用舊行為：任何較新的同班 task 都算取代。
    """
    task = session.get(BatchProvisionTask, task_id)
    if task is None or task.status != BatchProvisionTaskStatus.failed:
        return False
    failed_at = normalize_datetime(task.finished_at)
    job = session.get(BatchProvisionJob, task.job_id)
    if failed_at is None or job is None:
        return False
    newer_rows = session.exec(
        select(BatchProvisionTask.job_id, BatchProvisionTask.id)
        .join(
            BatchProvisionJob,
            col(BatchProvisionJob.id) == col(BatchProvisionTask.job_id),
        )
        .where(
            BatchProvisionJob.teaching_class_id == job.teaching_class_id,
            BatchProvisionJob.id != job.id,
            col(BatchProvisionJob.created_at) >= failed_at,
            col(BatchProvisionJob.status).not_in(
                [
                    BatchProvisionJobStatus.rejected,
                    BatchProvisionJobStatus.cancelled,
                ]
            ),
            BatchProvisionTask.user_id == task.user_id,
            BatchProvisionTask.status != BatchProvisionTaskStatus.failed,
        )
    ).all()
    if not newer_rows:
        return False
    old_node = machine_node_for_job(session, job)
    if old_node is None:
        return True
    seen_job_ids: set[uuid.UUID] = set()
    for candidate_job_id, _candidate_task_id in newer_rows:
        if candidate_job_id in seen_job_ids:
            continue
        seen_job_ids.add(candidate_job_id)
        candidate = session.get(BatchProvisionJob, candidate_job_id)
        if candidate is None:
            continue
        candidate_node = machine_node_for_job(session, candidate)
        if candidate_node is not None and candidate_node.id == old_node.id:
            return True
    return False


def _discard_provisioned_machine(
    *,
    vmid: int,
    initiated_by_id: uuid.UUID,
    reason: str,
    reservation_key: str | None = None,
) -> None:
    """把已經建出來、但接不上班級的機器整台收掉（best-effort）。

    走 ``resource_service.delete``：刪 Proxmox 機器、刪 resources 列、釋放
    IP 與相關規則。清不掉也不再往外丟例外 —— 呼叫端本來就要讓 task 失敗，
    再丟一次只會蓋掉原本的失敗原因。

    帶 ``reservation_key`` 時，刪除成功後把這台的 IP 還原成未使用的預留：
    ``resource_service.delete`` 內部的釋放不帶還原旗標，會把預留列轉成已釋放
    並清掉鍵，之後重試的 ``allocate_ip`` 就找不到預留而永遠失敗。班級已封存
    時不還原（見 ``_restore_discarded_reservation``）。
    """
    try:
        captured_ip: str | None = None
        if reservation_key is not None:
            with Session(engine) as capture_session:
                row = capture_session.exec(
                    select(IpAllocation).where(
                        IpAllocation.vmid == vmid,
                        IpAllocation.reservation_key == reservation_key,
                    )
                ).first()
                if row is not None:
                    captured_ip = row.ip_address
        with Session(engine) as session:
            resource_info = proxmox_service.find_resource(vmid)
            from app.services.resource import resource_service

            resource_service.delete(
                session=session,
                vmid=vmid,
                resource_info=resource_info,
                user_id=initiated_by_id,
                purge=True,
                force=True,
            )
        if reservation_key is not None:
            _restore_discarded_reservation(
                vmid=vmid,
                reservation_key=reservation_key,
                ip_address=captured_ip,
            )
        logger.warning(
            "Discarded orphaned batch machine vmid=%s (%s)", vmid, reason
        )
    except Exception:
        logger.exception(
            "Failed to discard orphaned batch machine vmid=%s (%s); "
            "manual cleanup required",
            vmid,
            reason,
        )


def _restore_discarded_reservation(
    *, vmid: int, reservation_key: str, ip_address: str | None
) -> None:
    """丟棄機器成功後，把它的 IP 還原成未使用的班級預留。

    ``resource_service.delete`` 已經把 IP 釋放掉：若那一筆還綁著 VMID
    （刪除的收尾沒走到 IP 釋放），就用 ``release_ip`` 還原；若已被轉成
    ``released`` 保留列（鍵與班級關聯都清掉），則以刪除前記下的 IP 找回
    來還原。主人已放掉預留時不還原：班級不存在、已封存，或退回未鎖定的
    規劃中（和 ``ip_management_service._owner_gave_up_reservation`` 同一套
    判斷）。還原失敗只記 ERROR，不讓已刪掉的機器變成丟棄失敗。
    """
    try:
        with Session(engine) as session:
            bound = session.exec(
                select(IpAllocation).where(
                    IpAllocation.vmid == vmid,
                    IpAllocation.reservation_key == reservation_key,
                )
            ).first()
            if bound is not None:
                ip_management_service.release_ip(
                    session,
                    vmid,
                    restore_reservation=True,
                    reservation_key=reservation_key,
                )
                session.commit()
                return
            if ip_address is None:
                return
            try:
                class_id = uuid.UUID(reservation_key.partition(":")[0])
            except ValueError:
                return
            # 先鎖住班級列再判斷主人是否放掉預留，和
            # ip_management_service._owner_gave_up_reservation 用同一種鎖與
            # 同一套條件：封存或退回規劃中的交易先鎖班級、再刪預留，這裡等到
            # 它們提交後才讀狀態，不會在對方刪完之後又還原出一筆沒人會刪的預留。
            owner = session.exec(
                select(TeachingClass.status, TeachingClass.locked_at)
                .where(TeachingClass.id == class_id)
                .with_for_update(key_share=True)
            ).first()
            if owner is None:
                return
            owner_status, owner_locked_at = owner
            if owner_status == TeachingClassStatus.archived or (
                owner_status == TeachingClassStatus.planning
                and owner_locked_at is None
            ):
                return
            # 班級鎖拿到之後才讀保留列並鎖住它：free_released_ips 可能同時
            # 刪掉這列，沒鎖住就改會在刪完之後又把列寫回來。
            row = session.exec(
                select(IpAllocation)
                .where(IpAllocation.ip_address == ip_address)
                .with_for_update()
            ).first()
            if (
                row is None
                or row.purpose != ip_management_service.RELEASED_PURPOSE
                or row.reservation_key is not None
            ):
                # 保留列在刪除與還原之間被排程刪掉、或已被別人配走時，預留
                # 就此消失、重試會在 allocate_ip 失敗；必須留一則 ERROR 說明
                # 是哪一筆、哪個 IP 沒還原回去，否則事後查不到原因。
                logger.error(
                    "IP reservation %s for discarded vmid=%s could not be "
                    "restored: released row for %s is %s (purpose=%s, "
                    "reservation_key=%s)",
                    reservation_key,
                    vmid,
                    ip_address,
                    "missing" if row is None else "already taken",
                    row.purpose if row is not None else None,
                    row.reservation_key if row is not None else None,
                )
                return
            row.vmid = None
            row.resource_vmid = None
            row.reservation_key = reservation_key
            row.teaching_class_id = class_id
            row.purpose = "class_reserved"
            row.description = f"班級預留 {reservation_key}"
            session.add(row)
            session.commit()
    except Exception:
        logger.exception(
            "Failed to restore IP reservation %s after discarding vmid=%s",
            reservation_key,
            vmid,
        )


def _last_progress_at(
    job: BatchProvisionJob, tasks: list[BatchProvisionTask]
) -> datetime | None:
    """這個 job 最後一次有動靜的時間（任一 task 開始/結束，否則審核/建立時間）。

    running task 的 ``started_at`` 會被 worker 心跳（``heartbeat_loop``）持續
    刷新，單台 clone 等再久，只要 worker 還在等就不會被當成卡死。
    """
    stamps = [
        stamp
        for task in tasks
        for stamp in (
            normalize_datetime(task.finished_at),
            normalize_datetime(task.started_at),
        )
        if stamp is not None
    ]
    stamps.extend(
        stamp
        for stamp in (
            normalize_datetime(job.reviewed_at),
            normalize_datetime(job.created_at),
        )
        if stamp is not None
    )
    return max(stamps) if stamps else None


def reap_stale_batch_jobs(
    *,
    max_running_hours: float = STALE_BATCH_JOB_HOURS,
    late_join_max_idle_minutes: float = STALE_TASK_MINUTES,
) -> int:
    """回收卡死的 running 批次工作（供排程器每 tick 呼叫）。回傳回收的 job 數。

    批量建立在 arq worker 裡執行：worker 在 job 跑到一半時被砍掉、OOM 或
    崩潰，job 就會永遠停在 running —— 班級狀態卡在「建立中」，重試入口
    也不會出現。狀態為 ``running``、且太久沒有任何 task 有進度（含 worker
    心跳）的 job，連同它尚未結束的 task 一起標成 failed。多久算太久：一般
    工作是 ``max_running_hours``（預設兩小時）；補加學生的工作
    （``late_join_node_id`` 有值）是 ``late_join_max_idle_minutes``（預設 30
    分鐘），兩者取較短的。補加是老師在課堂上替一位學生建機，回收後名單就
    顯示建立失敗與重試，不必等兩小時。

    回收後 worker 若其實還活著（例如等 clone 超過 6 小時上限、心跳已停）：
    被標 failed 的 task 不會再建（``claim_pending_task``），正在等的那台最後
    建好時記成晚到的成功（``_record_task_success``），計數不會重複；老師若
    已按重試、替這位學生另開了新工作，晚到的那台會被收掉
    （``_superseded_by_retry``），不會變成兩台。

    補加工作和 worker 收尾一樣，先替它的學生套網路設定（已經建好的機器）
    再結案：結案就代表網路設定有結果了（見 ``_run_queue``）。套網路設定要
    呼叫 PVE，不在持有任何列鎖或交易時做；套完再鎖住工作、確認它還在執行中
    而且仍然沒有進度才結案。
    """
    reaped = 0
    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=max_running_hours)
    late_join_cutoff = max(cutoff, now - timedelta(minutes=late_join_max_idle_minutes))
    # (job id, 班級 id, 是否補加工作)
    stale: list[tuple[uuid.UUID, uuid.UUID, bool]] = []
    # 一般工作結案後要重算班級狀態
    reaped_regular: list[tuple[uuid.UUID, uuid.UUID]] = []
    try:
        with Session(engine) as session:
            jobs = list(
                session.exec(
                    select(BatchProvisionJob).where(
                        BatchProvisionJob.status == BatchProvisionJobStatus.running
                    )
                ).all()
            )
            for job in jobs:
                tasks = bp_repo.get_job_tasks(session=session, job_id=job.id)
                if _is_stale(
                    job, tasks, cutoff=cutoff, late_join_cutoff=late_join_cutoff
                ):
                    late_join = job.late_join_node_id is not None
                    stale.append((job.id, job.teaching_class_id, late_join))
    except Exception:
        logger.exception("reap_stale_batch_jobs failed to scan stale jobs")
        return 0

    # 逐個工作隔離例外：前面已回收的工作不能因為後面一個出錯就跳過班級
    # 收尾（它們已經結案，下一輪不會再挑到），後面的卡死工作留到下一輪。
    for job_id, class_id, late_join in stale:
        try:
            if late_join:
                _set_up_late_join_network(job_id)
            if not _reap_job(
                job_id, now=now, cutoff=cutoff, late_join_cutoff=late_join_cutoff
            ):
                continue
        except Exception:
            logger.exception(
                "Failed to reap stale batch provision job %s", job_id
            )
            continue
        reaped += 1
        if not late_join:
            reaped_regular.append((job_id, class_id))

    for job_id, class_id in reaped_regular:
        if class_id is not None:
            _settle_class_after_job(job_id, class_id)
    return reaped


def _is_stale(
    job: BatchProvisionJob,
    tasks: list[BatchProvisionTask],
    *,
    cutoff: datetime,
    late_join_cutoff: datetime,
) -> bool:
    """執行中的工作是否太久沒有進度（補加工作用比較短的 ``late_join_cutoff``）。"""
    last_progress = _last_progress_at(job, tasks)
    job_cutoff = late_join_cutoff if job.late_join_node_id is not None else cutoff
    return last_progress is None or last_progress <= job_cutoff


def _reap_job(
    job_id: uuid.UUID,
    *,
    now: datetime,
    cutoff: datetime,
    late_join_cutoff: datetime,
) -> bool:
    """鎖住工作後再確認一次仍然卡住，才把它和沒結束的 task 標成結束；回傳是否結案。

    補加工作在這之前剛套過網路設定，這段期間 worker 可能恢復、有了進度，或
    已經自己收尾，所以不能沿用先前讀到的狀態。
    """
    with Session(engine) as session:
        job = bp_repo.lock_job(session=session, job_id=job_id)
        if job is None or job.status != BatchProvisionJobStatus.running:
            session.rollback()
            return False
        tasks = bp_repo.get_job_tasks(session=session, job_id=job_id)
        if not _is_stale(job, tasks, cutoff=cutoff, late_join_cutoff=late_join_cutoff):
            session.rollback()
            return False
        for task in tasks:
            if task.status in (
                BatchProvisionTaskStatus.pending,
                BatchProvisionTaskStatus.running,
            ):
                task.status = BatchProvisionTaskStatus.failed
                task.error = "Batch worker stopped responding; task was reaped"
                task.finished_at = now
                session.add(task)
        # 計數以 task 現況重算，避免與被回收的 task 對不上
        job.done = sum(
            task.status == BatchProvisionTaskStatus.completed for task in tasks
        )
        job.failed_count = sum(
            task.status == BatchProvisionTaskStatus.failed for task in tasks
        )
        # 與 worker 收尾同一條規則：全部失敗才標 failed。已建好的機器仍屬於
        # 班級，排程器的週期開關機只認 completed，標成 failed 會讓這些學生
        # 整學期都不再自動開機；失敗台數仍由 failed_count 帶出重試入口。
        job.status = (
            BatchProvisionJobStatus.completed
            if job.done > 0
            else BatchProvisionJobStatus.failed
        )
        job.finished_at = now
        session.add(job)
        session.commit()
        logger.warning(
            "Reaped stale batch provision job %s: done=%d failed=%d total=%d",
            job.id,
            job.done,
            job.failed_count,
            job.total,
        )
    return True


def _class_target_node(
    *, session: Session, job_id: uuid.UUID, user_id: uuid.UUID
) -> str | None:
    """這位學生的這台課程機器該建在哪個節點。

    與容量預留共用 class_capacity_service 的同一份分配：先查該學生在預留階段
    被分到哪個叢集，再在該叢集內決定節點。這確保同一位學生的每一台機器都落
    在同一個叢集（跨叢集 L2 不通、拓樸形同虛設），同時允許不同學生分屬不同
    叢集 —— 例如 25 位在 A、10 位在 B。

    自訂 LXC 原本走 pick_target_node，會在所有連線之間自由挑選。

    一般工作查落點失敗時記 ERROR，回 None 由後面的流程決定節點。
    補加工作只用預留裡這位學生自己的落點，查不到就拋 RuntimeError 讓這台
    建機失敗：退回預設節點或同學的落點可能建到別的叢集，和同學、拓樸都不通。
    """
    from app.services.teaching import class_capacity_service

    job = session.get(BatchProvisionJob, job_id)
    if job is None:
        return None
    machine_node = machine_node_for_job(session, job)
    if job.late_join_node_id is not None:
        return _late_join_target_node(
            session, job=job, machine_node=machine_node, user_id=user_id
        )
    if machine_node is None:
        return None
    try:
        return class_capacity_service.target_node_for_machine(
            session, machine_node=machine_node, user_id=user_id
        )
    except Exception:
        logger.exception(
            "Failed to resolve class target node for job=%s user=%s; "
            "no target node is passed to provisioning",
            job_id,
            user_id,
        )
        return None


def _late_join_target_node(
    session: Session,
    *,
    job: BatchProvisionJob,
    machine_node: TeachingClassMachineNode | None,
    user_id: uuid.UUID,
) -> str:
    """補加工作這位學生這台機器的建機節點：只認預留裡他自己的落點。"""
    from app.services.teaching import class_capacity_service

    if machine_node is None:
        raise RuntimeError(
            f"Late-join batch job {job.id} points at machine node "
            f"{job.late_join_node_id}, which no longer exists"
        )
    try:
        placed = class_capacity_service.reserved_node_for_student(
            session,
            class_id=job.teaching_class_id,
            machine_node_id=machine_node.id,
            user_id=user_id,
        )
    except Exception as exc:
        raise RuntimeError(
            f"Cannot read the reserved placement of user {user_id} on machine "
            f"node {machine_node.id} for late-join batch job {job.id}"
        ) from exc
    if placed is None:
        raise RuntimeError(
            f"Capacity reservation has no placement for user {user_id} on "
            f"machine node {machine_node.id} (late-join batch job {job.id})"
        )
    return placed


def _template_clone_placement(
    session: Session,
    *,
    template: VMTemplate,
    target_node: str,
    disk_gb: int,
) -> dict[str, str | None]:
    """班級範本機器要建在哪台、磁碟放哪個儲存區（與容量預檢同一套規則）。

    - 目標節點不是範本節點：磁碟必須放共享儲存（PVE 跨節點 clone 的限制），
      挑不到就退回範本節點建。
    - 範本節點上同樣挑最適合的儲存區：以前一律沿用母機的儲存區，容量預檢
      試放的卻是節點上最適合的那個，兩邊對不上時會預檢通過、建機放不下。
      沒有受管儲存紀錄時回 None，照舊沿用母機的儲存區。
    """
    from app.services.vm import placement_service

    resource_type = "lxc" if str(template.resource_type).lower() == "lxc" else "vm"
    disk_gb = max(int(disk_gb or 0), int(template.default_disk or 0), 1)
    target_storage = None
    if target_node != template.node:
        target_storage = placement_service.select_best_storage_name(
            session=session,
            node_name=target_node,
            resource_type=resource_type,
            disk_gb=disk_gb,
            shared_only=True,
        )
    fallback_storage = placement_service.select_best_storage_name(
        session=session,
        node_name=template.node,
        resource_type=resource_type,
        disk_gb=disk_gb,
    )
    return {
        "target_node": target_node,
        "target_storage": target_storage,
        "fallback_storage": fallback_storage,
    }


def _node_can_repoint_to_job(
    *, session: Session, node: TeachingClassMachineNode, job: BatchProvisionJob
) -> bool:
    """節點目前指的工作，是否可以安全地改指回這份較早的工作。

    只能在目前那份工作已經結束、沒有任何 completed／pending／running 的
    task，且它的學生全都在舊工作裡時改指。否則改指會把目前工作裡已建好
    或還在建的學生一起藏到舊工作（舊工作裡他們的 task 仍是 failed），班級
    會被重算成部分失敗、重試與回收也只看得到舊工作。那些情況只改學生對應
    就好：重試時 ``_find_existing_resource`` 會由較早的工作認回這台機器。
    """
    current_job_id = node.batch_job_id
    if current_job_id is None or current_job_id == job.id:
        return False
    current_job = session.get(BatchProvisionJob, current_job_id)
    if current_job is None or current_job.status not in (
        BatchProvisionJobStatus.completed,
        BatchProvisionJobStatus.failed,
        BatchProvisionJobStatus.rejected,
        BatchProvisionJobStatus.cancelled,
    ):
        return False
    current_tasks = bp_repo.get_job_tasks(session=session, job_id=current_job_id)
    if any(
        task.status
        in (
            BatchProvisionTaskStatus.completed,
            BatchProvisionTaskStatus.pending,
            BatchProvisionTaskStatus.running,
        )
        for task in current_tasks
    ):
        return False
    old_user_ids = {
        task.user_id
        for task in bp_repo.get_job_tasks(session=session, job_id=job.id)
    }
    return {task.user_id for task in current_tasks} <= old_user_ids


def _sync_class_machine_mapping(
    *,
    session: Session,
    job_id: uuid.UUID,
    task_id: uuid.UUID,
    user_id: uuid.UUID,
    commit: bool = True,
    keep_newer: bool = False,
) -> None:
    """Persist the class-to-student machine grant as soon as provisioning ends.

    The task must already carry the outcome (vmid / status / error); the
    mapping only points at it. ``commit=False`` leaves the transaction to the
    caller (the worker records task, mapping and job counts together).

    ``keep_newer=True`` (the failure path) leaves the mapping alone when it
    already points at a task of a job created after this one: a class retry
    has replaced this task, and pointing the student back at the failed task
    would hide the retry's machine (and drop it from the network setup). A
    late success does not pass it: it only gets here when the retry's task has
    itself failed (``_superseded_by_retry``), so the built machine wins.
    """
    job = session.get(BatchProvisionJob, job_id)
    if job is None:
        return
    node = machine_node_for_job(session, job)
    enrollment = session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == job.teaching_class_id,
            TeachingClassStudent.user_id == user_id,
        )
    ).first()
    if enrollment is None:
        return
    if node is None:
        # 工作沒有 ip_reservation_prefix 可反查、節點又已改指新工作時，
        # 用這位學生唯一的既有對應認出節點（重試先把對應寫到新 task，
        # 晚到成功要改指回這台）。對應不止一筆就無法分辨是哪個節點，不猜。
        existing = session.exec(
            select(TeachingClassStudentMachine).where(
                TeachingClassStudentMachine.class_student_id == enrollment.id
            )
        ).all()
        if len(existing) != 1:
            return
        node = session.get(
            TeachingClassMachineNode, existing[0].machine_node_id
        )
        if node is None:
            return
    if keep_newer and mapping_moved_to_newer_job(
        session, enrollment_id=enrollment.id, node_id=node.id, job_id=job_id
    ):
        logger.warning(
            "Batch task %s of job %s failed after a class retry replaced it; "
            "keeping the student's machine mapping on the retry",
            task_id,
            job_id,
        )
        return
    if (
        not keep_newer
        and job.late_join_node_id is None
        and node.batch_job_id != job.id
        and _node_can_repoint_to_job(session=session, node=node, job=job)
    ):
        # 晚到成功：節點已被重試改指新工作，且那份工作已全部失敗、學生也
        # 都在舊工作裡，對應改指回舊 task 的同時把節點也指回舊工作，班級
        # 狀態重算與下次重試的認回才看得到這台。補加工作不掛在節點的
        # batch_job_id 上，不動。重試裡還有已建好或還在建的學生時不改指
        # 節點（見 _node_can_repoint_to_job），只改這位學生的對應。
        node.batch_job_id = job.id
        session.add(node)
    upsert_student_machine_mapping(
        session,
        enrollment_id=enrollment.id,
        node_id=node.id,
        task_id=task_id,
    )
    if commit:
        session.commit()


def _provision_one(
    *,
    session: Session,
    resource_type: str,
    hostname: str,
    user_id: uuid.UUID,
    params: dict,
    start: bool = True,
    batch_job_id: uuid.UUID | None = None,
    teaching_class_id: uuid.UUID | None = None,
    target_node: str | None = None,
) -> int:
    """建立單一資源，回傳 vmid。

    指定 ``vm_template_id`` 時走範本系統 2.0 統一克隆路徑
    （linked 優先退 full）；否則沿用 provisioning_service 舊路徑。
    """
    # Formal classes use the administrator-approved whole-class capacity
    # reservation and must not consume each student's personal quota.
    if teaching_class_id is not None:
        reservation = session.exec(
            select(ClassCapacityReservation).where(
                ClassCapacityReservation.class_id == teaching_class_id,
                col(ClassCapacityReservation.status).in_(["reserved", "consumed"]),
            )
        ).first()
        if reservation is None:
            raise BadRequestError(
                t("batch_provision.class_no_capacity_reservation")
            )
    else:
        quota_service.check_quota(
            session,
            user_id,
            delta_cores=int(params.get("cores") or 0),
            delta_memory_mb=int(params.get("memory") or 0),
            delta_disk_gb=int(
                params.get("disk_size") or params.get("rootfs_size") or 0
            ),
            delta_instances=1,
        )

    reservation_key = (
        f"{params['ip_reservation_prefix']}:{user_id}"
        if params.get("ip_reservation_prefix")
        else None
    )

    if params.get("vm_template_id"):
        # 少了這個 key，clone worker 會當成「設得了」而一律發隨機密碼，
        # 密碼平台設不了的範本也被當成有套用
        source_template = password_policy.find_template(
            session, template_id=params["vm_template_id"]
        )
        payload = {
            "allow_password_reset": not password_policy.keeps_template_credentials(
                source_template
            ),
            "template_id": str(params["vm_template_id"]),
            "user_id": str(user_id),
            "hostname": hostname,
            "cores": params.get("cores"),
            "memory": params.get("memory"),
            "disk": params.get("disk_size"),
            "start": start,
            "batch_job_id": str(batch_job_id) if batch_job_id else None,
            "environment_type": params.get("environment_type", "批量建立"),
            "expiry_date": params.get("expiry_date"),
            "ip_reservation_key": reservation_key,
        }
        if target_node and source_template is not None:
            payload.update(
                _template_clone_placement(
                    session,
                    template=source_template,
                    target_node=target_node,
                    disk_gb=int(
                        params.get("disk_size") or params.get("rootfs_size") or 0
                    ),
                )
            )
        # 同步執行（本身已在 arq worker 的批次 job 裡）；task_id 無對應 TaskRecord，
        # report_progress 會自動 no-op
        clone_result = clone_service.run_clone_task(uuid.uuid4(), payload)
        return int(clone_result["vmid"])

    if resource_type == "lxc":
        # 班級的容器一律非特權。舊的工作可能還存著 unprivileged=False（以前老師
        # 能經 API 指定），不照做：特權容器的 root 等於節點的 root，而學生有密碼
        if not params.get("unprivileged", True):
            logger.warning(
                "Batch job %s asks for a privileged container (%s); "
                "creating it unprivileged",
                batch_job_id,
                hostname,
            )
        req = LXCCreateRequest(
            hostname=hostname,
            ostemplate=params["ostemplate"],
            cores=params["cores"],
            memory=params["memory"],
            rootfs_size=params.get("rootfs_size", 8),
            password=params.get("password") or generate_login_password(),
            storage=params.get("storage", "local-lvm"),
            environment_type=params.get("environment_type", "批量建立"),
            os_info=params.get("os_info"),
            expiry_date=_parse_date(params.get("expiry_date")),
            start=start,
            unprivileged=True,
        )
        result = provisioning_service.create_lxc(
            session=session,
            lxc_data=req,
            user_id=user_id,
            batch_job_id=batch_job_id,
            ip_reservation_key=reservation_key,
            target_node=target_node,
        )
    else:
        req = VMCreateRequest(
            hostname=hostname,
            template_id=params["template_id"],
            username=params.get("username") or "student",
            password=params.get("password") or generate_login_password(),
            cores=params["cores"],
            memory=params["memory"],
            disk_size=params.get("disk_size", 20),
            storage=params.get("storage", "local-lvm"),
            environment_type=params.get("environment_type", "批量建立"),
            os_info=params.get("os_info"),
            expiry_date=_parse_date(params.get("expiry_date")),
            start=start,
        )
        result = provisioning_service.create_vm(
            session=session,
            vm_data=req,
            user_id=user_id,
            batch_job_id=batch_job_id,
            ip_reservation_key=reservation_key,
            target_node=target_node,
        )

    if result.vmid is None:
        # 批量路徑走同步 provision，正常不會沒有 vmid（202 背景克隆才會）
        raise RuntimeError(f"Provisioning for '{hostname}' did not return a vmid")
    return result.vmid


# ─── 工具函式 ──────────────────────────────────────────────────────────────────


def _build_hostname(prefix: str, index: int) -> str:
    # Replace any character that isn't a letter, digit, or hyphen with a hyphen
    sanitized = re.sub(r"[^a-zA-Z0-9-]", "-", prefix)
    # Collapse consecutive hyphens and strip leading/trailing hyphens
    sanitized = re.sub(r"-{2,}", "-", sanitized).strip("-") or "vm"
    suffix = str(index)
    max_prefix = 63 - 1 - len(suffix)
    return f"{sanitized[:max_prefix]}-{suffix}"


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None
