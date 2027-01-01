"""TaskRecord CRUD helpers."""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from app.models import TaskRecord, TaskRecordStatus


def create_task_record(
    *,
    session: Session,
    task_type: str,
    user_id: uuid.UUID,
    payload: dict[str, Any],
    template_id: uuid.UUID | None = None,
    commit: bool = True,
) -> TaskRecord:
    record = TaskRecord(
        task_type=task_type,
        user_id=user_id,
        template_id=template_id,
        payload=payload,
    )
    session.add(record)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(record)
    return record


def get_latest_template_task(
    *,
    session: Session,
    template_id: uuid.UUID,
) -> TaskRecord | None:
    return session.exec(
        select(TaskRecord)
        .where(TaskRecord.template_id == template_id)
        .order_by(TaskRecord.created_at.desc())  # type: ignore[attr-defined]
    ).first()


def mark_task_running(*, session: Session, task_id: uuid.UUID) -> None:
    record = session.get(TaskRecord, task_id)
    if record is None:
        return
    record.status = TaskRecordStatus.running
    record.started_at = datetime.now(timezone.utc)
    # 新一次執行開始時，清掉上一次失敗／回收留下的錯誤與結束時間，
    # 否則執行中與之後的成功狀態仍會帶著舊錯誤顯示。
    record.error = None
    record.finished_at = None
    session.add(record)
    session.commit()


def mark_task_finished(
    *,
    session: Session,
    task_id: uuid.UUID,
    status: TaskRecordStatus,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    resource_vmid: int | None = None,
) -> None:
    record = session.get(TaskRecord, task_id)
    if record is None:
        return
    record.status = status
    record.finished_at = datetime.now(timezone.utc)
    if status == TaskRecordStatus.succeeded:
        record.progress = 100
        # 成功時清掉先前失敗／回收留下的錯誤；否則 succeeded 仍會帶著
        # 舊的 error 顯示（例如被回收器誤收後 worker 正常完成）。
        record.error = None
    elif error is not None:
        record.error = error[:1000]
    if result is not None:
        record.result = result
    if resource_vmid is not None:
        record.resource_vmid = resource_vmid
    session.add(record)
    session.commit()


def mark_task_requeued(*, session: Session, task_id: uuid.UUID) -> None:
    """handler 以 Retry 讓出：退回 queued，清掉這次的開始時間。"""
    record = session.get(TaskRecord, task_id)
    if record is None:
        return
    record.status = TaskRecordStatus.queued
    record.started_at = None
    # 退回排隊中不是失敗，清掉上一次執行留下的錯誤與結束時間。
    record.error = None
    record.finished_at = None
    session.add(record)
    session.commit()


# 註冊 timeout 超過預設 running_hours 的 task_type：回收門檻不得早於
# timeout 加緩衝，否則任務還在合法執行時就會被誤收成 failed。
# 其餘任務的 timeout 都不超過 1 小時，預設的 2 小時已有 1 小時緩衝。
_RUNNING_HOURS_FLOOR_BY_TASK_TYPE: dict[str, float] = {
    # batch_provision.run 註冊 timeout_seconds=6 * 3600（app.services.vm.tasks），
    # 批次工作另有依心跳進度判斷的 reap_stale_batch_jobs 回收；這邊用
    # timeout 加 1 小時緩衝，worker 被硬殺後仍會在逾時後被收掉。
    "batch_provision.run": 7.0,
}


def _running_threshold_hours(task_type: str, running_hours: float) -> float:
    return max(
        running_hours, _RUNNING_HOURS_FLOOR_BY_TASK_TYPE.get(task_type, 0.0)
    )


def _as_aware(value: datetime) -> datetime:
    # SQLite 讀回的 datetime 沒有時區，視為 UTC 才能和 aware 的 now 比較。
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def reap_stale_task_records(
    *,
    session: Session,
    now: datetime | None = None,
    running_hours: float = 2.0,
    queued_hours: float = 24.0,
    limit: int = 50,
) -> int:
    """把被硬殺的任務從 running／queued 收成 failed；回傳處理筆數。

    worker 被 OOM／SIGKILL 殺掉時沒有任何收尾程式碼會跑，arq 也因為
    max_tries=1 不會重跑 handler；沒有這支，TaskRecord 會永遠停在 running。
    running 的門檻依 task_type 的註冊 timeout 決定（見
    ``_RUNNING_HOURS_FLOOR_BY_TASK_TYPE``），不一律用 ``running_hours``。
    """
    current = now or datetime.now(timezone.utc)
    condition = (TaskRecord.status == TaskRecordStatus.queued) & (
        TaskRecord.created_at <= current - timedelta(hours=queued_hours)
    )
    for task_type in _RUNNING_HOURS_FLOOR_BY_TASK_TYPE:
        condition = condition | (
            (TaskRecord.status == TaskRecordStatus.running)
            & (TaskRecord.task_type == task_type)
            & (
                TaskRecord.started_at
                <= current
                - timedelta(
                    hours=_running_threshold_hours(task_type, running_hours)
                )
            )
        )
    if _RUNNING_HOURS_FLOOR_BY_TASK_TYPE:
        condition = condition | (
            (TaskRecord.status == TaskRecordStatus.running)
            & (TaskRecord.task_type.not_in(tuple(_RUNNING_HOURS_FLOOR_BY_TASK_TYPE)))
            & (TaskRecord.started_at <= current - timedelta(hours=running_hours))
        )
    else:
        condition = condition | (
            (TaskRecord.status == TaskRecordStatus.running)
            & (TaskRecord.started_at <= current - timedelta(hours=running_hours))
        )
    stale = list(
        session.exec(select(TaskRecord).where(condition).limit(limit)).all()
    )
    reaped = 0
    for record in stale:
        # 再依 Python 端的門檻確認一次：查詢已分型，但替身 session
        # 可能回傳未過門檻的紀錄，未過門檻的一律不收。
        if record.status == TaskRecordStatus.running:
            threshold = _running_threshold_hours(record.task_type, running_hours)
            if (
                record.started_at is None
                or _as_aware(record.started_at)
                > current - timedelta(hours=threshold)
            ):
                continue
            hours = threshold
        elif record.status == TaskRecordStatus.queued:
            if _as_aware(record.created_at) > current - timedelta(hours=queued_hours):
                continue
            hours = queued_hours
        else:
            continue
        # 先記下被收掉前的狀態，訊息才寫得出是卡在 running 還是 queued。
        previous = record.status
        record.status = TaskRecordStatus.failed
        record.finished_at = current
        record.error = (
            f"Task lost: still {previous.value} after {hours:g}h; "
            "worker restarted or was killed"
        )
        session.add(record)
        reaped += 1
    if reaped:
        session.commit()
    return reaped


def set_task_progress(

    *, session: Session, task_id: uuid.UUID, progress: int
) -> None:
    record = session.get(TaskRecord, task_id)
    if record is None:
        return
    record.progress = max(0, min(100, progress))
    session.add(record)
    session.commit()
