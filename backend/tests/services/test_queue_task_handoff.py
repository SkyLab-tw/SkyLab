"""重工作改走 arq：入列 payload 與 worker handler 解包必須對得上。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.models import DeletionRequest, DeletionRequestStatus
from app.services.resource import deletion_service, reset_service
from app.services.vm import batch_provision_service


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


class _Session:
    def add(self, obj: Any) -> None:
        """測試替身。"""

    def commit(self) -> None:
        """測試替身。"""

    def exec(self, stmt: Any) -> Any:
        return SimpleNamespace(all=lambda: [])

    def rollback(self) -> None:
        """測試替身。"""


def _capture_enqueue(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[dict]:
    calls: list[dict] = []

    def fake_enqueue(**kwargs: Any):
        calls.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(module, "enqueue_task_sync", fake_enqueue)
    return calls


# ─── 一鍵重置 ─────────────────────────────────────────────────────────────────


def test_start_reset_enqueues_reset_task(monkeypatch: pytest.MonkeyPatch) -> None:
    user = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(reset_service, "require_snapshot_available", lambda *_: None)
    monkeypatch.setattr(reset_service, "_has_init_snapshot", lambda *_: True)
    monkeypatch.setattr(reset_service.audit_service, "log_action", lambda **_: None)
    calls = _capture_enqueue(monkeypatch, reset_service)

    task_id = reset_service.start_reset(
        _Session(), vmid=101, resource_info={"node": "pve1", "type": "lxc"}, user=user
    )

    assert uuid.UUID(task_id)
    assert len(calls) == 1
    assert calls[0]["task_type"] == reset_service.TASK_RESET
    assert calls[0]["user_id"] == user.id
    assert calls[0]["payload"] == {
        "vmid": 101,
        "node": "pve1",
        "rtype": "lxc",
        "user_id": str(user.id),
    }


def test_start_reset_rejects_when_reset_already_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.exceptions import ConflictError

    monkeypatch.setattr(reset_service, "require_snapshot_available", lambda *_: None)
    monkeypatch.setattr(reset_service, "_has_init_snapshot", lambda *_: True)
    monkeypatch.setattr(reset_service, "_has_active_reset", lambda *_: True)
    calls = _capture_enqueue(monkeypatch, reset_service)

    with pytest.raises(ConflictError):
        reset_service.start_reset(
            _Session(),
            vmid=101,
            resource_info={"node": "pve1", "type": "lxc"},
            user=SimpleNamespace(id=uuid.uuid4()),
        )

    assert calls == []


def test_run_reset_task_unpacks_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []
    monkeypatch.setattr(
        reset_service, "_run_reset", lambda *args: seen.append(args)
    )
    user_id = uuid.uuid4()

    result = reset_service.run_reset_task(
        uuid.uuid4(),
        {"vmid": "101", "node": "pve1", "rtype": "qemu", "user_id": str(user_id)},
    )

    assert seen == [(101, "pve1", "qemu", user_id)]
    assert result == {"vmid": 101}


# ─── 批次佈建 ─────────────────────────────────────────────────────────────────


def test_approving_batch_jobs_enqueues_instead_of_threading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id, reviewer = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(
        batch_provision_service.bp_repo,
        "transition_pending_reviews",
        lambda **_: [SimpleNamespace(id=job_id)],
    )
    calls = _capture_enqueue(monkeypatch, batch_provision_service)

    batch_provision_service.review_batch_jobs(
        session=_Session(),
        job_ids=[job_id],
        reviewer_id=reviewer,
        decision=batch_provision_service.BatchProvisionJobStatus.approved,
    )

    assert calls == [
        {
            "session": calls[0]["session"],
            "task_type": batch_provision_service.TASK_RUN_BATCH_JOB,
            "user_id": reviewer,
            "payload": {"job_id": str(job_id)},
            # 固定 arq job id：核准入列與排程補入列互相去重
            "job_id": f"batch_provision:{job_id}",
        }
    ]


def test_run_batch_job_task_runs_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[uuid.UUID] = []
    monkeypatch.setattr(batch_provision_service, "_run_queue", ran.append)
    job_id = uuid.uuid4()

    result = batch_provision_service.run_batch_job_task(
        uuid.uuid4(), {"job_id": str(job_id)}
    )

    assert ran == [job_id]
    assert result == {"job_id": str(job_id)}


# ─── 管理員直接建 VM ──────────────────────────────────────────────────────────


# ─── 刪除請求認領 ─────────────────────────────────────────────────────────────


class _ClaimSession:
    """只模擬認領那一段：條件式 UPDATE 的 rowcount 由測試決定。"""

    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount
        self.committed = 0
        self.exec_calls = 0

    def execute(self, _stmt: Any) -> SimpleNamespace:
        return SimpleNamespace(rowcount=self.rowcount)

    def commit(self) -> None:
        self.committed += 1

    def refresh(self, _obj: Any) -> None:
        """測試替身。"""

    def exec(self, _stmt: Any) -> Any:
        self.exec_calls += 1
        raise RuntimeError("continued past claim")


def _pending_request() -> DeletionRequest:
    return DeletionRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        vmid=150,
        name="ct-150",
        node="pve1",
        resource_type="lxc",
        status=DeletionRequestStatus.pending,
    )


def test_execute_deletion_skips_when_another_worker_claimed_first() -> None:
    session = _ClaimSession(rowcount=0)

    deletion_service._execute_deletion(session, _pending_request())  # type: ignore[arg-type]

    assert session.committed == 1
    assert session.exec_calls == 0


def test_execute_deletion_continues_after_winning_claim() -> None:
    session = _ClaimSession(rowcount=1)

    with pytest.raises(RuntimeError, match="continued past claim"):
        deletion_service._execute_deletion(session, _pending_request())  # type: ignore[arg-type]

    assert session.exec_calls == 1


# ─── TaskRecord 殭屍回收 ──────────────────────────────────────────────────────


def test_reap_stale_task_records_marks_lost_tasks_failed() -> None:
    # 用真實的記憶體 SQLite：假 session 不論 WHERE 條件為何都回同一批，
    # 而 select(TaskRecord) 的欄位清單本來就有 status／started_at，
    # 編譯後字串的斷言永遠成立，篩選條件其實沒被測到。
    from datetime import datetime, timedelta, timezone

    from sqlmodel import Session, SQLModel, create_engine, select

    from app.models import TaskRecord, TaskRecordStatus
    from app.repositories import task_record as task_record_repo

    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    def _record(**kwargs: Any) -> TaskRecord:
        return TaskRecord(user_id=uuid.uuid4(), payload={}, **kwargs)

    with Session(engine) as session:
        lost_running = _record(
            task_type="resource.reset", status=TaskRecordStatus.running,
            created_at=now - timedelta(hours=3),
            started_at=now - timedelta(hours=3),
        )
        lost_queued = _record(
            task_type="template.clone", status=TaskRecordStatus.queued,
            created_at=now - timedelta(days=2),
        )
        fresh_running = _record(
            task_type="resource.reset", status=TaskRecordStatus.running,
            created_at=now - timedelta(minutes=30),
            started_at=now - timedelta(minutes=30),
        )
        fresh_queued = _record(
            task_type="template.clone", status=TaskRecordStatus.queued,
            created_at=now - timedelta(hours=1),
        )
        # batch_provision.run 的回收門檻是 7 小時（timeout 加緩衝），
        # 跑了 3 小時還在合法執行範圍內，不可誤收。
        long_running = _record(
            task_type="batch_provision.run", status=TaskRecordStatus.running,
            created_at=now - timedelta(hours=3),
            started_at=now - timedelta(hours=3),
        )
        finished = _record(
            task_type="resource.reset", status=TaskRecordStatus.succeeded,
            created_at=now - timedelta(days=3),
            started_at=now - timedelta(days=3),
        )
        # running 的門檻看 started_at：建了很久、剛開始跑的任務不可誤收。
        restarted_running = _record(
            task_type="resource.reset", status=TaskRecordStatus.running,
            created_at=now - timedelta(days=3),
            started_at=now - timedelta(minutes=30),
        )
        session.add_all(
            [lost_running, lost_queued, fresh_running, fresh_queued,
             long_running, finished, restarted_running]
        )
        session.commit()

        reaped = task_record_repo.reap_stale_task_records(
            session=session, now=now
        )

        assert reaped == 2
        by_id = {row.id: row for row in session.exec(select(TaskRecord)).all()}
        assert by_id[lost_running.id].status == TaskRecordStatus.failed
        assert by_id[lost_queued.id].status == TaskRecordStatus.failed
        assert "2h" in (by_id[lost_running.id].error or "")
        assert "24h" in (by_id[lost_queued.id].error or "")
        for kept in (
            fresh_running, fresh_queued, long_running, finished,
            restarted_running,
        ):
            row = by_id[kept.id]
            assert row.status == kept.status
            assert row.error is None
            assert row.finished_at is None


def test_reap_stale_task_records_finds_stale_task_behind_fresh_ones() -> None:
    # 未逾時的任務排在前面時，查詢的篩選條件與 limit 必須先把逾時任務
    # 撈出來：只靠 Python 端門檻檢查、查詢沒篩選時，前 limit 筆全是
    # 未逾時任務，逾時那筆永遠收不到。
    from datetime import datetime, timedelta, timezone

    from sqlmodel import Session, SQLModel, create_engine, select

    from app.models import TaskRecord, TaskRecordStatus
    from app.repositories import task_record as task_record_repo

    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    def _record(**kwargs: Any) -> TaskRecord:
        return TaskRecord(user_id=uuid.uuid4(), payload={}, **kwargs)

    with Session(engine) as session:
        fresh_running = _record(
            task_type="resource.reset", status=TaskRecordStatus.running,
            created_at=now - timedelta(minutes=30),
            started_at=now - timedelta(minutes=30),
        )
        fresh_queued = _record(
            task_type="template.clone", status=TaskRecordStatus.queued,
            created_at=now - timedelta(hours=1),
        )
        fresh_running_again = _record(
            task_type="resource.reset", status=TaskRecordStatus.running,
            created_at=now - timedelta(minutes=10),
            started_at=now - timedelta(minutes=10),
        )
        lost_running = _record(
            task_type="resource.reset", status=TaskRecordStatus.running,
            created_at=now - timedelta(hours=3),
            started_at=now - timedelta(hours=3),
        )
        session.add_all(
            [fresh_running, fresh_queued, fresh_running_again, lost_running]
        )
        session.commit()

        reaped = task_record_repo.reap_stale_task_records(
            session=session, now=now, limit=1
        )

        assert reaped == 1
        by_id = {row.id: row for row in session.exec(select(TaskRecord)).all()}
        assert by_id[lost_running.id].status == TaskRecordStatus.failed
        for kept in (fresh_running, fresh_queued, fresh_running_again):
            assert by_id[kept.id].status == kept.status
            assert by_id[kept.id].error is None


def test_task_record_reaper_is_registered_on_scheduler() -> None:
    from app.services.scheduling import coordinator

    assert callable(coordinator.reap_stale_task_records_task)
    assert "reap_stale_task_records" in coordinator.run_scheduler.__code__.co_consts
