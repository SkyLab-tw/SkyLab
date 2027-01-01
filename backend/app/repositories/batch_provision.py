"""批量建立資源 repository"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlmodel import Session, col, select

from app.models.batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from app.models.resource import Resource


def job_params(job: Any) -> dict[str, Any]:
    """批量工作的 template_params；相容遷移前以 JSON 字串存放的舊值。"""
    value = getattr(job, "template_params", None)
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def create_job(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    initiated_by: uuid.UUID,
    resource_type: str,
    hostname_prefix: str,
    template_params: dict[str, Any],
    member_user_ids: list[uuid.UUID],
    initial_status: BatchProvisionJobStatus = BatchProvisionJobStatus.pending_review,
    reviewer_id: uuid.UUID | None = None,
    late_join_node_id: uuid.UUID | None = None,
    commit: bool = True,
) -> BatchProvisionJob:
    """建立工作與每位成員的 task。

    ``reviewer_id`` 有值時一併記下審核時間（例如補加工作建立時就已核准）。
    ``commit=False`` 只 flush，交易由呼叫端決定。
    """
    now = datetime.now(UTC)
    job = BatchProvisionJob(
        teaching_class_id=teaching_class_id,
        initiated_by=initiated_by,
        resource_type=resource_type,
        hostname_prefix=hostname_prefix,
        template_params=template_params,
        status=initial_status,
        total=len(member_user_ids),
        done=0,
        failed_count=0,
        created_at=now,
        reviewer_id=reviewer_id,
        reviewed_at=now if reviewer_id is not None else None,
        late_join_node_id=late_join_node_id,
    )
    session.add(job)
    session.flush()  # 取得 job.id

    for idx, user_id in enumerate(member_user_ids, start=1):
        task = BatchProvisionTask(
            job_id=job.id,
            user_id=user_id,
            member_index=idx,
            status=BatchProvisionTaskStatus.pending,
        )
        session.add(task)

    if not commit:
        session.flush()
        return job
    session.commit()
    session.refresh(job)
    return job


def transition_pending_reviews(
    *,
    session: Session,
    job_ids: list[uuid.UUID],
    reviewer_id: uuid.UUID,
    decision: BatchProvisionJobStatus,
    review_comment: str | None = None,
) -> list[BatchProvisionJob]:
    """Atomically review every job in one teaching-class submission.

    Uses a conditional UPDATE so two concurrent admin requests can't both see
    ``pending_review`` and each spawn workers: unless every job is still
    pending, nothing changes and an empty list comes back.
    """
    import sqlalchemy as sa

    wanted = list(dict.fromkeys(job_ids))
    if not wanted:
        return []
    now = datetime.now(UTC)
    result = session.exec(
        sa.update(BatchProvisionJob)
        .where(
            col(BatchProvisionJob.id).in_(wanted),
            BatchProvisionJob.status == BatchProvisionJobStatus.pending_review,
        )
        .values(
            status=decision,
            reviewer_id=reviewer_id,
            reviewed_at=now,
            review_comment=(review_comment or None),
        )
    )
    if result.rowcount != len(wanted):
        session.rollback()
        return []
    session.commit()
    jobs = list(
        session.exec(
            select(BatchProvisionJob).where(col(BatchProvisionJob.id).in_(wanted))
        ).all()
    )
    for job in jobs:
        session.refresh(job)
    return jobs


def list_pending_review_jobs(*, session: Session) -> list[BatchProvisionJob]:
    stmt = (
        select(BatchProvisionJob)
        .where(BatchProvisionJob.status == BatchProvisionJobStatus.pending_review)
        .order_by(BatchProvisionJob.created_at)
    )
    return list(session.exec(stmt).all())


def list_review_jobs(
    *,
    session: Session,
    status: BatchProvisionJobStatus | None = None,
    limit: int = 100,
) -> list[BatchProvisionJob]:
    """審核頁用的列表：不限狀態（可選 status 過濾），最新的排前面。"""
    stmt = select(BatchProvisionJob)
    if status is not None:
        stmt = stmt.where(BatchProvisionJob.status == status)
    stmt = stmt.order_by(col(BatchProvisionJob.created_at).desc()).limit(limit)
    return list(session.exec(stmt).all())


def get_job(*, session: Session, job_id: uuid.UUID) -> BatchProvisionJob | None:
    return session.get(BatchProvisionJob, job_id)


def get_job_tasks(*, session: Session, job_id: uuid.UUID) -> list[BatchProvisionTask]:
    stmt = (
        select(BatchProvisionTask)
        .where(BatchProvisionTask.job_id == job_id)
        .order_by(BatchProvisionTask.member_index)
    )
    return list(session.exec(stmt).all())


def get_tasks_for_jobs(
    *, session: Session, job_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[BatchProvisionTask]]:
    """一次查好多筆 job 的 tasks，依 job 分組、每組依 member_index 排序。

    審核列表一次要轉出很多筆 job，用這個避免每筆 job 各查一次。
    """
    grouped: dict[uuid.UUID, list[BatchProvisionTask]] = {}
    if not job_ids:
        return grouped
    rows = session.exec(
        select(BatchProvisionTask)
        .where(col(BatchProvisionTask.job_id).in_(list(job_ids)))
        .order_by(BatchProvisionTask.job_id, BatchProvisionTask.member_index)
    ).all()
    for task in rows:
        grouped.setdefault(task.job_id, []).append(task)
    return grouped


def get_pending_tasks(
    *, session: Session, job_id: uuid.UUID
) -> list[BatchProvisionTask]:
    stmt = (
        select(BatchProvisionTask)
        .where(
            BatchProvisionTask.job_id == job_id,
            BatchProvisionTask.status == BatchProvisionTaskStatus.pending,
        )
        .order_by(BatchProvisionTask.member_index)
    )
    return list(session.exec(stmt).all())


def lock_job(*, session: Session, job_id: uuid.UUID) -> BatchProvisionJob | None:
    """鎖住 job 列（SELECT ... FOR UPDATE）。

    worker 收尾與回收都先鎖 job 再動 task，計數重算才不會互相覆蓋；
    鎖的順序一律 job → task，避免死結。
    """
    return session.exec(
        select(BatchProvisionJob)
        .where(BatchProvisionJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def claim_pending_task(
    *, session: Session, job_id: uuid.UUID, task_id: uuid.UUID
) -> bool:
    """條件式把 task 從 pending 轉成 running（job 必須仍在 running）。

    job 已被回收（reap）或取消、task 已被標 failed 時回 False：worker 不得
    再替這些 task 建機器。
    """
    import sqlalchemy as sa

    job = lock_job(session=session, job_id=job_id)
    if job is None or job.status != BatchProvisionJobStatus.running:
        session.rollback()
        return False
    result = session.exec(
        sa.update(BatchProvisionTask)
        .where(
            col(BatchProvisionTask.id) == task_id,
            col(BatchProvisionTask.job_id) == job_id,
            col(BatchProvisionTask.status) == BatchProvisionTaskStatus.pending,
        )
        .values(status=BatchProvisionTaskStatus.running, started_at=datetime.now(UTC))
    )
    if result.rowcount == 0:
        session.rollback()
        return False
    session.commit()
    return True


def touch_running_task_heartbeat(*, session: Session, job_id: uuid.UUID) -> int:
    """worker 心跳：把 job 內 running task 的 started_at 刷新成現在。

    單台 clone 可能等 PVE 好幾個小時；``started_at`` 是回收器
    （``reap_stale_batch_jobs``）與班級重試判斷「還有沒有在動」的時間戳，
    running 中的 task 以它記錄最後一次確認 worker 仍在等這台機器的時間。
    只動 running 的 task：已被回收標 failed 的不會因心跳復活。
    """
    import sqlalchemy as sa

    result = session.exec(
        sa.update(BatchProvisionTask)
        .where(
            col(BatchProvisionTask.job_id) == job_id,
            col(BatchProvisionTask.status) == BatchProvisionTaskStatus.running,
        )
        .values(started_at=datetime.now(UTC))
    )
    session.commit()
    return int(result.rowcount or 0)


def mark_task_failed_if_open(
    *, session: Session, task_id: uuid.UUID, error: str
) -> bool:
    """還沒結束（pending／running）的 task 標成 failed；不 commit。

    已被回收或封存流程標成 failed 的 task 不再覆寫，也就不會重複計數。
    """
    import sqlalchemy as sa

    result = session.exec(
        sa.update(BatchProvisionTask)
        .where(
            col(BatchProvisionTask.id) == task_id,
            col(BatchProvisionTask.status).in_(
                [BatchProvisionTaskStatus.pending, BatchProvisionTaskStatus.running]
            ),
        )
        .values(
            status=BatchProvisionTaskStatus.failed,
            error=error[:500],
            finished_at=datetime.now(UTC),
        )
    )
    return bool(result.rowcount)


def mark_task_completed(
    *, session: Session, task_id: uuid.UUID, vmid: int
) -> BatchProvisionTaskStatus | None:
    """task 標成 completed 並記下 vmid；不 commit。回傳原本的狀態。

    原本已是 failed 代表 worker 等 clone 的期間被回收：機器最後還是建好了，
    照樣記成成功（計數由 :func:`recount_job` 依 task 現況重算）。
    """
    task = session.get(BatchProvisionTask, task_id)
    if task is None:
        return None
    previous = task.status
    task.status = BatchProvisionTaskStatus.completed
    task.vmid = vmid if session.get(Resource, vmid) is not None else None
    task.error = None
    task.finished_at = datetime.now(UTC)
    session.add(task)
    session.flush()
    return previous


def recount_job(*, session: Session, job_id: uuid.UUID) -> BatchProvisionJob | None:
    """依 task 現況重算 job 的 done／failed_count；不 commit。

    計數一律由 task 狀態推導，同一台不會被算兩次，done + failed 也不會超過
    total。job 已結案（completed／failed，例如被回收）時，終態依同一條規則
    （全部失敗才是 failed）跟著更新，晚到的成功會把 failed 改回 completed。
    """
    import sqlalchemy as sa

    job = session.get(BatchProvisionJob, job_id)
    if job is None:
        return None
    session.flush()
    rows = session.exec(
        select(BatchProvisionTask.status, sa.func.count())
        .where(BatchProvisionTask.job_id == job_id)
        .group_by(BatchProvisionTask.status)
    ).all()
    counts = {status: int(count) for status, count in rows}
    job.done = counts.get(BatchProvisionTaskStatus.completed, 0)
    job.failed_count = counts.get(BatchProvisionTaskStatus.failed, 0)
    if job.status in (
        BatchProvisionJobStatus.completed,
        BatchProvisionJobStatus.failed,
    ):
        job.status = (
            BatchProvisionJobStatus.failed
            if job.done == 0 and job.failed_count > 0
            else BatchProvisionJobStatus.completed
        )
    session.add(job)
    return job


def transition_job_to_running(*, session: Session, job_id: uuid.UUID) -> bool:
    """Atomically start an approved/pending job without reviving a cancelled job."""
    import sqlalchemy as sa

    result = session.exec(
        sa.update(BatchProvisionJob)
        .where(
            BatchProvisionJob.id == job_id,
            col(BatchProvisionJob.status).in_(
                [BatchProvisionJobStatus.approved, BatchProvisionJobStatus.pending]
            ),
        )
        .values(status=BatchProvisionJobStatus.running)
    )
    if result.rowcount == 0:
        session.rollback()
        return False
    session.commit()
    return True


def clear_task_vmid_references(
    *, session: Session, vmid: int, commit: bool = True
) -> int:
    """Clear VMID references from batch tasks when the underlying resource is deleted.

    先依固定順序鎖住受影響的 job，再把 task 轉成 failed，最後由
    :func:`recount_job` 依 task 現況重算計數：同一個 job 的多台機器併發刪除
    時，鎖讓後到的交易看到前一個交易寫好的計數，不會用讀到的舊值覆蓋。
    """
    tasks = list(
        session.exec(
            select(BatchProvisionTask).where(BatchProvisionTask.vmid == vmid)
        ).all()
    )
    if not tasks:
        return 0

    job_ids = sorted({task.job_id for task in tasks}, key=lambda job_id: job_id.int)
    for job_id in job_ids:
        lock_job(session=session, job_id=job_id)

    for task in tasks:
        task.vmid = None
        task.status = BatchProvisionTaskStatus.failed
        task.error = "Provisioned resource was removed and requires repair"
        session.add(task)

    for job_id in job_ids:
        recount_job(session=session, job_id=job_id)

    if commit:
        session.commit()
    else:
        session.flush()

    return len(tasks)
