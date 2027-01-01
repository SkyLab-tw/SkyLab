"""被硬殺的 script run 會由排程 tick 從 running 收成 failed。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.ai.teacher_judge import script_executor_service as svc
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
)
from tests.ai.teacher_judge.helpers import make_session


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.statements: list[Any] = []

    def exec(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows if len(self.statements) == 1 else [])


def test_reaper_marks_each_stale_run_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    stale_ids = [uuid.uuid4(), uuid.uuid4()]
    marked: list[tuple[uuid.UUID, str, datetime | None]] = []

    def record_mark(
        run_id: uuid.UUID, msg: str, *, stale_before: datetime | None = None
    ) -> None:
        marked.append((run_id, msg, stale_before))

    monkeypatch.setattr(svc, "mark_run_executor_failed", record_mark)
    session = _Session(stale_ids)
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)

    reaped = svc.reap_stale_script_runs(
        session,  # type: ignore[arg-type]
        now=now,
    )

    assert reaped == 2
    assert [run_id for run_id, _, _ in marked] == stale_ids
    assert all("reaped" in msg for _, msg, _ in marked)
    # 重新確認用的界線必須帶上：回收選出之後才有新進度的 run 不可被收掉。
    cutoff = now - timedelta(hours=svc.STALE_RUN_HOURS)
    assert all(stale_before == cutoff for _, _, stale_before in marked)


def _make_run(
    db: Any,
    artifact: TeacherJudgeScriptArtifact,
    *,
    status: TeacherJudgeScriptRunStatus,
    updated_at: datetime,
) -> uuid.UUID:
    run = TeacherJudgeScriptRun(
        artifact_id=artifact.id,
        status=status,
        target_snapshot_json={"targets": [{"vmid": 101}]},
        created_at=updated_at,
        updated_at=updated_at,
    )
    db.add(run)
    db.commit()
    return run.id


def _run_status(db: Any, run_id: uuid.UUID) -> TeacherJudgeScriptRunStatus:
    db.expire_all()
    run = db.get(TeacherJudgeScriptRun, run_id)
    assert run is not None
    return run.status


def test_reaper_only_reaps_pending_and_running_before_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 用真的資料庫驗證 cutoff 的比較方向：把外層條件寫反或拿掉，
    # cutoff 前後的 run 會被錯誤地回收或放過，狀態斷言就會失敗。
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    cutoff = now - timedelta(hours=svc.STALE_RUN_HOURS)
    db = make_session()
    monkeypatch.setattr(svc, "engine", db.get_bind())
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=uuid.uuid4(),
        name="test",
        template_key="linux",
        rubric_snapshot_json={},
        script_content="print('x')",
        status=TeacherJudgeScriptStatus.approved,
    )
    db.add(artifact)
    db.commit()
    db.refresh(artifact)

    stale_pending = _make_run(
        db,
        artifact,
        status=TeacherJudgeScriptRunStatus.pending,
        updated_at=cutoff - timedelta(hours=1),
    )
    stale_running = _make_run(
        db,
        artifact,
        status=TeacherJudgeScriptRunStatus.running,
        updated_at=cutoff - timedelta(minutes=1),
    )
    at_cutoff = _make_run(
        db,
        artifact,
        status=TeacherJudgeScriptRunStatus.pending,
        updated_at=cutoff,
    )
    recent_running = _make_run(
        db,
        artifact,
        status=TeacherJudgeScriptRunStatus.running,
        updated_at=cutoff + timedelta(minutes=10),
    )
    recent_pending = _make_run(
        db,
        artifact,
        status=TeacherJudgeScriptRunStatus.pending,
        updated_at=now - timedelta(minutes=10),
    )
    finished_old = _make_run(
        db,
        artifact,
        status=TeacherJudgeScriptRunStatus.completed,
        updated_at=cutoff - timedelta(hours=1),
    )

    assert svc.reap_stale_script_runs(db, now=now) == 3

    assert _run_status(db, stale_pending) == TeacherJudgeScriptRunStatus.failed
    assert _run_status(db, stale_running) == TeacherJudgeScriptRunStatus.failed
    assert _run_status(db, at_cutoff) == TeacherJudgeScriptRunStatus.failed
    assert _run_status(db, recent_running) == TeacherJudgeScriptRunStatus.running
    assert _run_status(db, recent_pending) == TeacherJudgeScriptRunStatus.pending
    assert _run_status(db, finished_old) == TeacherJudgeScriptRunStatus.completed


def test_reaper_is_registered_on_scheduler() -> None:
    from app.services.scheduling import coordinator

    assert callable(coordinator.reap_stale_script_runs_task)
    assert "reap_stale_script_runs" in coordinator.run_scheduler.__code__.co_consts
