"""app.repositories.task_record 的狀態轉換與不存在任務分支覆蓋（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import TaskRecord, TaskRecordStatus
from app.repositories import task_record as repo


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _record(session: Session, *, commit: bool = True) -> TaskRecord:
    return repo.create_task_record(
        session=session,
        task_type="template_clone",
        user_id=uuid.uuid4(),
        payload={"a": 1},
        commit=commit,
    )


def test_create_without_commit_flushes(session: Session) -> None:
    record = _record(session, commit=False)
    assert record.id is not None
    assert record.status == TaskRecordStatus.queued


def test_lifecycle_updates(session: Session) -> None:
    record = _record(session)

    repo.mark_task_running(session=session, task_id=record.id)
    session.refresh(record)
    assert record.status == TaskRecordStatus.running
    assert record.started_at is not None

    repo.set_task_progress(session=session, task_id=record.id, progress=150)
    session.refresh(record)
    assert record.progress == 100

    repo.mark_task_requeued(session=session, task_id=record.id)
    session.refresh(record)
    assert record.status == TaskRecordStatus.queued
    assert record.started_at is None

    repo.mark_task_finished(
        session=session,
        task_id=record.id,
        status=TaskRecordStatus.failed,
        result={"ok": False},
        error="e" * 2000,
        resource_vmid=321,
    )
    session.refresh(record)
    assert record.status == TaskRecordStatus.failed
    assert record.result == {"ok": False}
    assert len(record.error) == 1000
    assert record.resource_vmid == 321

    repo.mark_task_finished(
        session=session, task_id=record.id, status=TaskRecordStatus.succeeded
    )
    session.refresh(record)
    assert record.progress == 100
    # 先前 failed 留下的錯誤在成功後要清掉，不能殘留在 succeeded 紀錄上。
    assert record.error is None


def test_missing_task_ids_are_ignored(session: Session) -> None:
    missing = uuid.uuid4()
    repo.mark_task_running(session=session, task_id=missing)
    repo.mark_task_finished(
        session=session, task_id=missing, status=TaskRecordStatus.failed
    )
    repo.mark_task_requeued(session=session, task_id=missing)
    repo.set_task_progress(session=session, task_id=missing, progress=10)
    assert session.get(TaskRecord, missing) is None


def test_mark_task_running_clears_previous_error_and_finished_at(
    session: Session,
) -> None:
    record = _record(session)
    repo.mark_task_finished(
        session=session,
        task_id=record.id,
        status=TaskRecordStatus.failed,
        error="Task lost: still running after 2h; worker restarted or was killed",
    )
    session.refresh(record)
    assert record.error is not None
    assert record.finished_at is not None

    repo.mark_task_running(session=session, task_id=record.id)
    session.refresh(record)
    assert record.status == TaskRecordStatus.running
    assert record.started_at is not None
    assert record.error is None
    assert record.finished_at is None


def test_mark_task_requeued_clears_previous_error_and_finished_at(
    session: Session,
) -> None:
    record = _record(session)
    repo.mark_task_finished(
        session=session,
        task_id=record.id,
        status=TaskRecordStatus.failed,
        error="boom",
    )
    session.refresh(record)
    assert record.error == "boom"
    assert record.finished_at is not None

    repo.mark_task_requeued(session=session, task_id=record.id)
    session.refresh(record)
    assert record.status == TaskRecordStatus.queued
    assert record.started_at is None
    assert record.error is None
    assert record.finished_at is None


def _stale_record(
    session: Session,
    *,
    task_type: str,
    status: TaskRecordStatus,
    started_at: datetime | None,
    created_at: datetime,
) -> TaskRecord:
    record = TaskRecord(
        task_type=task_type,
        user_id=uuid.uuid4(),
        payload={},
        status=status,
        started_at=started_at,
        created_at=created_at,
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def test_reap_keeps_batch_provision_running_past_default_hours(
    session: Session,
) -> None:
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    # batch_provision.run 的註冊 timeout 是 6 小時：跑滿 6 小時仍不該被
    # 預設 2 小時門檻回收；其餘任務跑滿 3 小時仍照舊回收。
    batch = _stale_record(
        session,
        task_type="batch_provision.run",
        status=TaskRecordStatus.running,
        started_at=now - timedelta(hours=6),
        created_at=now - timedelta(hours=6),
    )
    normal = _stale_record(
        session,
        task_type="resource.reset",
        status=TaskRecordStatus.running,
        started_at=now - timedelta(hours=3),
        created_at=now - timedelta(hours=3),
    )

    reaped = repo.reap_stale_task_records(session=session, now=now)

    assert reaped == 1
    session.refresh(batch)
    assert batch.status == TaskRecordStatus.running
    assert batch.error is None
    assert batch.finished_at is None
    session.refresh(normal)
    assert normal.status == TaskRecordStatus.failed
    assert "still running after 2h" in (normal.error or "")


def test_reap_batch_provision_running_after_its_threshold(
    session: Session,
) -> None:
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    batch = _stale_record(
        session,
        task_type="batch_provision.run",
        status=TaskRecordStatus.running,
        started_at=now - timedelta(hours=8),
        created_at=now - timedelta(hours=8),
    )

    reaped = repo.reap_stale_task_records(session=session, now=now)

    assert reaped == 1
    session.refresh(batch)
    assert batch.status == TaskRecordStatus.failed
    # SQLite 讀回的 datetime 沒有時區，值應等於 now（UTC）。
    assert batch.finished_at == now.replace(tzinfo=None)
    assert "still running after 7h" in (batch.error or "")
