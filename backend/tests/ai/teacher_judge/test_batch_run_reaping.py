"""批次子 run 排隊等待時不會被回收；已被回收的 run 不再執行、也不會被改回 completed。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlmodel import Session

from app.ai.teacher_judge import script_executor_service as executor
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
)
from tests.ai.teacher_judge.helpers import make_session

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
LONG_AGO = NOW - timedelta(hours=executor.STALE_RUN_HOURS + 1)
RECENT = NOW - timedelta(minutes=10)


@pytest.fixture
def db_session(monkeypatch: pytest.MonkeyPatch) -> Session:
    session = make_session()
    monkeypatch.setattr(executor, "engine", session.get_bind())
    return session


def _artifact(session: Session) -> TeacherJudgeScriptArtifact:
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=uuid.uuid4(),
        name="test",
        template_key="linux",
        rubric_snapshot_json={},
        script_content="print('x')",
        status=TeacherJudgeScriptStatus.approved,
    )
    session.add(artifact)
    session.commit()
    session.refresh(artifact)
    return artifact


def _run(
    session: Session,
    artifact: TeacherJudgeScriptArtifact,
    *,
    status: TeacherJudgeScriptRunStatus,
    updated_at: datetime,
    batch_id: uuid.UUID | None = None,
) -> uuid.UUID:
    run = TeacherJudgeScriptRun(
        artifact_id=artifact.id,
        run_batch_id=batch_id,
        status=status,
        target_snapshot_json={"targets": [{"vmid": 101}]},
        created_at=updated_at,
        updated_at=updated_at,
    )
    session.add(run)
    session.commit()
    return run.id


def _status(session: Session, run_id: uuid.UUID) -> TeacherJudgeScriptRunStatus:
    session.expire_all()
    run = session.get(TeacherJudgeScriptRun, run_id)
    assert run is not None
    return run.status


def _valid_result() -> executor.RemoteScriptResult:
    return executor.RemoteScriptResult(
        0,
        json.dumps(
            {
                "schema_version": "teacher_judge_result.v1",
                "metadata": {"timestamp": "2026-10-12T00:00:00Z", "platform": "linux"},
                "summary": "done",
                "checks": [],
                "errors": [],
            }
        ),
        "",
    )


def _fake_execution(monkeypatch: pytest.MonkeyPatch, ssh: Any) -> None:
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})
    monkeypatch.setattr(
        executor, "_resolve_runtime_target", lambda **kwargs: dict(kwargs["target"])
    )
    monkeypatch.setattr(executor, "_execute_target_script", ssh)


def test_queued_batch_children_survive_while_the_batch_progresses(db_session: Session) -> None:
    artifact = _artifact(db_session)
    batch_id = uuid.uuid4()
    finished = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.completed,
        updated_at=LONG_AGO, batch_id=batch_id,
    )
    active = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.running,
        updated_at=RECENT, batch_id=batch_id,
    )
    queued = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.pending,
        updated_at=LONG_AGO, batch_id=batch_id,
    )
    lone = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.pending, updated_at=LONG_AGO
    )

    assert executor.reap_stale_script_runs(db_session, now=NOW) == 1

    assert _status(db_session, queued) == TeacherJudgeScriptRunStatus.pending
    assert _status(db_session, active) == TeacherJudgeScriptRunStatus.running
    assert _status(db_session, finished) == TeacherJudgeScriptRunStatus.completed
    assert _status(db_session, lone) == TeacherJudgeScriptRunStatus.failed


def test_startup_reap_uses_shorter_threshold_than_schedule(db_session: Session) -> None:
    # 啟動時只等上一個行程的殭屍：1 小時沒進度就回收，
    # 10 分鐘內的 run 還可能是正常執行中的（單支腳本上限 900 秒）。
    artifact = _artifact(db_session)
    old = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.running,
        updated_at=NOW - timedelta(hours=1),
    )
    recent = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.running,
        updated_at=NOW - timedelta(minutes=10),
    )

    assert executor.reap_orphaned_script_runs_on_startup(now=NOW) == 1

    assert _status(db_session, old) == TeacherJudgeScriptRunStatus.failed
    assert _status(db_session, recent) == TeacherJudgeScriptRunStatus.running


def test_delayed_startup_reap_only_reaps_pre_start_stale_runs(
    db_session: Session,
) -> None:
    # 行程被強制終止後幾十秒就重啟：剛被打斷的 run 還不到門檻，
    # 啟動當下不能收，過了 STARTUP_STALE_RUN_HOURS 補跑才收；
    # 啟動後才建立的 pending run 即使已超過門檻也不收。
    artifact = _artifact(db_session)
    process_started_at = NOW
    interrupted = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.running,
        updated_at=NOW - timedelta(seconds=10),
    )
    created_after_start = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.pending,
        updated_at=NOW + timedelta(minutes=1),
    )

    assert executor.reap_orphaned_script_runs_on_startup(
        now=NOW, process_started_at=process_started_at
    ) == 0
    assert _status(db_session, interrupted) == TeacherJudgeScriptRunStatus.running
    assert _status(db_session, created_after_start) == TeacherJudgeScriptRunStatus.pending

    # 補跑時間已超過門檻：created_after_start 也有 59 分鐘沒更新，
    # 但 updated_at 在行程啟動之後，只收啟動前被打斷的那一筆。
    assert executor.reap_orphaned_script_runs_on_startup(
        now=NOW + timedelta(hours=1), process_started_at=process_started_at
    ) == 1
    assert _status(db_session, interrupted) == TeacherJudgeScriptRunStatus.failed
    assert _status(db_session, created_after_start) == TeacherJudgeScriptRunStatus.pending


@pytest.mark.asyncio
async def test_delayed_startup_reap_waits_for_threshold_then_reaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import main as app_main

    calls: list[datetime] = []

    def record_reap(*, process_started_at: datetime | None = None) -> int:
        calls.append(process_started_at)  # type: ignore[arg-type]
        return 0

    monkeypatch.setattr(app_main, "reap_orphaned_script_runs_on_startup", record_reap)
    monkeypatch.setattr(app_main, "STARTUP_STALE_RUN_HOURS", 0.001)
    started_at = NOW
    await app_main._delayed_startup_reap(started_at)
    assert calls == [started_at]


@pytest.mark.asyncio
async def test_delayed_startup_reap_cancelled_before_threshold_does_not_reap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app import main as app_main

    calls: list[datetime] = []
    monkeypatch.setattr(
        app_main,
        "reap_orphaned_script_runs_on_startup",
        lambda **kwargs: calls.append(kwargs["process_started_at"]) or 0,
    )
    monkeypatch.setattr(app_main, "STARTUP_STALE_RUN_HOURS", 3600.0)
    task = asyncio.create_task(app_main._delayed_startup_reap(NOW))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == []


def test_queued_batch_children_are_reaped_once_the_whole_batch_is_idle(
    db_session: Session,
) -> None:
    artifact = _artifact(db_session)
    batch_id = uuid.uuid4()
    stuck = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.running,
        updated_at=LONG_AGO, batch_id=batch_id,
    )
    queued = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.pending,
        updated_at=LONG_AGO, batch_id=batch_id,
    )

    assert executor.reap_stale_script_runs(db_session, now=NOW) == 2

    assert _status(db_session, stuck) == TeacherJudgeScriptRunStatus.failed
    assert _status(db_session, queued) == TeacherJudgeScriptRunStatus.failed


def test_reaper_leaves_a_run_that_progressed_after_it_was_selected(db_session: Session) -> None:
    artifact = _artifact(db_session)
    run_id = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.running, updated_at=RECENT
    )

    executor.mark_run_executor_failed(
        run_id,
        "reaped",
        stale_before=NOW - timedelta(hours=executor.STALE_RUN_HOURS),
    )

    assert _status(db_session, run_id) == TeacherJudgeScriptRunStatus.running


@pytest.mark.asyncio
async def test_reaped_batch_child_is_not_executed(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = _artifact(db_session)
    batch_id = uuid.uuid4()
    run_id = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.pending,
        updated_at=LONG_AGO, batch_id=batch_id,
    )
    assert executor.reap_stale_script_runs(db_session, now=NOW) == 1
    executed: list[int] = []

    def ssh(*, target: dict[str, Any], script_content: str) -> executor.RemoteScriptResult:
        executed.append(target["vmid"])
        return _valid_result()

    _fake_execution(monkeypatch, ssh)

    await executor.execute_script_run_batch(batch_id)

    assert executed == []
    db_session.expire_all()
    run = db_session.get(TeacherJudgeScriptRun, run_id)
    assert run is not None
    assert run.status == TeacherJudgeScriptRunStatus.failed
    assert "reaped" in run.result_summary_json["executor_error"]
    assert run.target_results_json == {}


@pytest.mark.asyncio
async def test_run_reaped_during_execution_is_not_overwritten_as_completed(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = _artifact(db_session)
    run_id = _run(
        db_session, artifact, status=TeacherJudgeScriptRunStatus.pending, updated_at=NOW
    )

    def ssh(*, target: dict[str, Any], script_content: str) -> executor.RemoteScriptResult:
        # 模擬回收在 SSH 期間把 run 收成 failed
        executor.mark_run_executor_failed(run_id, "reaped while running")
        return _valid_result()

    _fake_execution(monkeypatch, ssh)

    await executor.execute_script_run(run_id)

    db_session.expire_all()
    run = db_session.get(TeacherJudgeScriptRun, run_id)
    assert run is not None
    assert run.status == TeacherJudgeScriptRunStatus.failed
    assert run.result_summary_json["executor_error"] == "reaped while running"
    assert run.progress_json["stage"] == "failed"
    assert run.target_results_json == {}
