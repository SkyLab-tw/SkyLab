"""Branch coverage for app.ai.teacher_judge.script_executor_service."""

from __future__ import annotations

import asyncio
import time
import uuid
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session

from app.ai.teacher_judge import script_executor_service as executor
from app.exceptions import NotFoundError
from app.models.teacher_judge_run_batch import TeacherJudgeRunBatch
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
    TeacherJudgeScriptRunTargetScope,
)
from app.repositories import resource as resource_repo
from app.services import os_identity_service
from tests.ai.teacher_judge.helpers import make_session


def _artifact(
    db: Session,
    *,
    status: TeacherJudgeScriptStatus = TeacherJudgeScriptStatus.approved,
    **kwargs: Any,
) -> TeacherJudgeScriptArtifact:
    kwargs.setdefault("teaching_class_id", uuid.uuid4())
    artifact = TeacherJudgeScriptArtifact(
        name="rubric",
        template_key="linux",
        rubric_snapshot_json={},
        script_content="print('x')",
        status=status,
        policy_check_result_json={},
        ai_review_result_json={},
        **kwargs,
    )
    db.add(artifact)
    db.commit()
    db.refresh(artifact)
    return artifact


def _run(
    db: Session,
    artifact_id: uuid.UUID,
    *,
    status: TeacherJudgeScriptRunStatus = TeacherJudgeScriptRunStatus.pending,
    snapshot: dict[str, Any] | None = None,
    run_batch_id: uuid.UUID | None = None,
) -> TeacherJudgeScriptRun:
    run = TeacherJudgeScriptRun(
        artifact_id=artifact_id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        status=status,
        target_snapshot_json=snapshot or {},
        run_batch_id=run_batch_id,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


@pytest.fixture
def sqlite_db(monkeypatch: pytest.MonkeyPatch) -> Session:
    session = make_session()
    monkeypatch.setattr(executor, "engine", session.get_bind())
    return session


def test_script_run_timeout_seconds_reads_every_timeout_source() -> None:
    snapshot = {
        "items": [
            "not-an-item",
            {
                "check_steps": [
                    {"timeout_seconds": 100},
                    {"parameters": {"timeout_seconds": 200}},
                    {},
                    {"collector": {"type": "file_stat"}},
                    {"collector": {"timeout_seconds": "soon"}},
                    "not-a-step",
                ]
            },
        ]
    }
    # 100 + 200 + 30 (command default) + 0 + 30 (unparseable) + 5 overhead * 5 + 30 margin
    assert executor.script_run_timeout_seconds(snapshot) == 415


def test_load_run_and_artifact_errors(sqlite_db: Session) -> None:
    with pytest.raises(RuntimeError, match="run"):
        executor._load_run_and_artifact(session=sqlite_db, run_id=uuid.uuid4())
    # The run relationship eager-joins its artifact, so an orphan row is only
    # reachable when the session hands back the in-memory instance.
    orphan = TeacherJudgeScriptRun(
        artifact_id=uuid.uuid4(),
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
    )
    sqlite_db.add(orphan)
    sqlite_db.flush()
    with pytest.raises(RuntimeError, match="artifact"):
        executor._load_run_and_artifact(session=sqlite_db, run_id=orphan.id)


def _resource(user_id: uuid.UUID, *, key: str | None = "enc") -> SimpleNamespace:
    return SimpleNamespace(
        user_id=user_id,
        guest_os=None,
        os_info=None,
        environment_type="linux",
        ssh_private_key_encrypted=key,
    )


@pytest.mark.parametrize(
    ("resource", "live", "ip", "reason"),
    [
        (None, {}, "10.0.0.1", "missing_db_resource"),
        ("other-owner", {}, "10.0.0.1", "owner_mismatch"),
        ("owner", {}, "10.0.0.1", "not_running"),
        (
            "owner",
            {"status": "running", "type": "storage"},
            "10.0.0.1",
            "invalid_resource_type",
        ),
        (
            "owner",
            {"status": "running", "type": "lxc", "node": "pve"},
            None,
            "missing_ip",
        ),
        (
            "no-key",
            {"status": "running", "type": "qemu", "node": "pve"},
            "10.0.0.1",
            "missing_ssh_key",
        ),
    ],
)
def test_resolve_runtime_target_failures(
    monkeypatch: pytest.MonkeyPatch,
    resource: str | None,
    live: dict[str, Any],
    ip: str | None,
    reason: str,
) -> None:
    owner = uuid.uuid4()
    resources = {
        None: None,
        "other-owner": _resource(uuid.uuid4()),
        "owner": _resource(owner),
        "no-key": _resource(owner, key=None),
    }
    monkeypatch.setattr(
        resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: resources[resource],
    )
    monkeypatch.setattr(os_identity_service, "ensure_guest_os", lambda **kwargs: None)
    monkeypatch.setattr(executor, "resolve_target_ip_address", lambda **kwargs: ip)

    def _missing(vmid: int, *, strict: bool = False) -> dict[str, Any]:
        assert strict is True
        raise NotFoundError(f"Resource {vmid} not found")

    monkeypatch.setattr(executor.proxmox_ops, "find_resource", _missing)
    with pytest.raises(executor.TargetExecutionError) as exc:
        executor._resolve_runtime_target(
            session=None,  # type: ignore[arg-type]
            run=SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
            target={"vmid": 101, "user_id": str(owner)},
            live_by_vmid={101: live} if live else {},
        )
    assert exc.value.reason_code == reason


def _resolve_with_live(
    monkeypatch: pytest.MonkeyPatch, *, find_resource: Any,
) -> dict[str, Any]:
    owner = uuid.uuid4()
    monkeypatch.setattr(
        resource_repo, "get_resource_by_vmid",
        lambda *, session, vmid: _resource(owner),
    )
    monkeypatch.setattr(os_identity_service, "ensure_guest_os", lambda **kwargs: None)
    monkeypatch.setattr(
        executor, "resolve_target_ip_address", lambda **kwargs: "10.0.0.1",
    )
    monkeypatch.setattr(executor.proxmox_ops, "find_resource", find_resource)
    monkeypatch.setattr(
        executor, "decrypt_value", lambda _value: "KEY",
    )
    return executor._resolve_runtime_target(
        session=None,  # type: ignore[arg-type]
        run=SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
        target={"vmid": 101, "user_id": str(owner)},
        live_by_vmid={},
    )


def test_resolve_runtime_target_falls_back_to_strict_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, bool]] = []

    def find_resource(vmid: int, *, strict: bool = False) -> dict[str, Any]:
        calls.append((vmid, strict))
        return {"status": "running", "type": "qemu", "node": "pve1"}

    resolved = _resolve_with_live(monkeypatch, find_resource=find_resource)
    assert calls == [(101, True)]
    assert resolved["proxmox_node"] == "pve1"
    assert resolved["resource_type"] == "qemu"
    assert resolved["host"] == "10.0.0.1"


def test_resolve_runtime_target_reports_unavailable_when_connection_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def find_resource(vmid: int, *, strict: bool = False) -> dict[str, Any]:
        raise executor.proxmox_ops.ProxmoxConnectionUnavailableError("down")

    with pytest.raises(executor.TargetExecutionError) as exc:
        _resolve_with_live(monkeypatch, find_resource=find_resource)
    assert exc.value.reason_code == "vm_status_unavailable"


def test_resolve_runtime_target_ip_lookup_failure_is_not_missing_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = uuid.uuid4()
    monkeypatch.setattr(
        resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: _resource(owner),
    )
    monkeypatch.setattr(os_identity_service, "ensure_guest_os", lambda **kwargs: None)

    def boom(**kwargs: Any) -> str:
        raise executor.TargetIpLookupError("VMID 101 IP 查詢失敗，請稍後再試。")

    monkeypatch.setattr(executor, "resolve_target_ip_address", boom)
    with pytest.raises(executor.TargetExecutionError) as exc:
        executor._resolve_runtime_target(
            session=None,  # type: ignore[arg-type]
            run=SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
            target={"vmid": 101, "user_id": str(owner)},
            live_by_vmid={
                101: {"status": "running", "type": "qemu", "node": "pve1"}
            },
        )
    assert exc.value.reason_code == "ip_lookup_failed"
    assert "稍後再試" in str(exc.value)


class _FakeClient:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_execute_target_script_mkdir_failure_and_cleanup_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ticks = iter([10.0, 11.0, 12.0, 13.0])
    monkeypatch.setattr(executor, "perf_counter", lambda: next(ticks))
    client = _FakeClient()
    monkeypatch.setattr(executor.proxmox_ops, "get_status", lambda *args: {"status": "running"})
    monkeypatch.setattr(executor, "create_key_client", lambda *a, **k: client)
    calls: list[str] = []

    def fake_exec(_client, command, *, timeout, max_output_bytes):
        calls.append(command)
        if command.startswith("mkdir"):
            return 1, "", "permission denied"
        raise OSError("connection dropped")

    monkeypatch.setattr(executor, "exec_command", fake_exec)
    with caplog.at_level("WARNING", logger=executor.logger.name):
        result = executor._execute_target_script(
            target={
                "vmid": 101,
                "host": "10.0.0.1",
                "ssh_user": "root",
                "private_key_pem": "KEY",
                "run_id": "run-1",
                "proxmox_node": "pve1",
                "resource_type": "qemu",
            },
            script_content="print(1)",
        )
    assert result == executor.RemoteScriptResult(
        exit_code=1, result_json_text="", stderr_text="permission denied",
        timing={"prepare_seconds": 1.0, "cleanup_seconds": 1.0, "failure_stage": "preparing"},
        reason_code="preparation_failed",
    )
    assert len(calls) == 2
    assert client.closed is True
    assert "remote cleanup failed" in caplog.text


def test_read_remote_text_handles_missing_file_and_text_reads() -> None:
    class _MissingSFTP:
        def file(self, path: str, mode: str) -> Any:
            raise FileNotFoundError("no such file")

    assert executor._read_remote_text(_MissingSFTP(), "/x", 10) == ("", False)

    class _TextFile:
        def __enter__(self) -> _TextFile:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, size: int) -> str:
            return "abcdefghijkl"[:size]

    class _TextSFTP:
        def file(self, path: str, mode: str) -> _TextFile:
            return _TextFile()

    assert executor._read_remote_text(_TextSFTP(), "/x", 5) == ("abcde", True)


class _BlockingChannel:
    def __init__(self, release: Event) -> None:
        self.release = release
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self.release.set()


class _BlockingFile:
    def __init__(self, release: Event) -> None:
        self.release = release

    def __enter__(self) -> _BlockingFile:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        self.release.wait(timeout=5)
        return b""

    def write(self, data: bytes) -> None:
        self.release.wait(timeout=5)


class _BlockingSFTP:
    def __init__(self) -> None:
        self.release = Event()
        self.channel = _BlockingChannel(self.release)

    def get_channel(self) -> _BlockingChannel:
        return self.channel

    def file(self, path: str, mode: str) -> _BlockingFile:
        return _BlockingFile(self.release)


def test_read_remote_text_deadline_closes_channel_and_times_out() -> None:
    sftp = _BlockingSFTP()
    with pytest.raises(TimeoutError, match="total deadline"):
        executor._read_remote_text(
            sftp, "/x", 10, deadline=executor.perf_counter() - 1,
        )
    assert sftp.channel.closed is True


def test_write_remote_file_deadline_closes_channel_and_times_out() -> None:
    sftp = _BlockingSFTP()
    with pytest.raises(TimeoutError, match="total deadline"):
        executor._write_remote_file(
            sftp, "/x", b"data", deadline=executor.perf_counter() - 1,
        )
    assert sftp.channel.closed is True


class _BlockingOpenSftpClient:
    """open_sftp() 卡住，只有 close() 放行；等待上限避免測試無限卡住。"""

    def __init__(self) -> None:
        self.release = Event()
        self.closed = False
        self.open_released_by_close = False

    def open_sftp(self) -> Any:
        if self.release.wait(timeout=5):
            self.open_released_by_close = True
            return SimpleNamespace(
                get_channel=lambda: SimpleNamespace(settimeout=lambda *a, **k: None),
                file=lambda *a, **k: None,
                close=lambda: None,
            )
        raise RuntimeError("open_sftp was not released")

    def close(self) -> None:
        self.closed = True
        self.release.set()


def test_execute_target_script_open_sftp_deadline_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor, "SFTP_TRANSFER_TIMEOUT_SECONDS", 0.1)
    client = _BlockingOpenSftpClient()
    monkeypatch.setattr(
        executor.proxmox_ops, "get_status", lambda *args: {"status": "running"},
    )
    monkeypatch.setattr(executor, "create_key_client", lambda *a, **k: client)
    monkeypatch.setattr(executor, "exec_command", lambda *a, **k: (0, "", ""))
    started = executor.perf_counter()
    with pytest.raises(executor.TargetExecutionError):
        executor._execute_target_script(
            target={
                "vmid": 101, "host": "10.0.0.1", "ssh_user": "root",
                "private_key_pem": "KEY", "run_id": "run-1",
                "proxmox_node": "pve1", "resource_type": "qemu",
            },
            script_content="print(1)",
        )
    # 逾時要靠關 client 放行，不能等 open_sftp 自己的等待上限（5 秒）才回來
    assert executor.perf_counter() - started < 2
    assert client.closed is True
    # 逾時執行緒被放行後才會標記，等它醒來（有上限）
    poll_deadline = executor.perf_counter() + 2
    while not client.open_released_by_close and executor.perf_counter() < poll_deadline:
        time.sleep(0.01)
    assert client.open_released_by_close is True


def _assert_unstarted_failure_summary(
    run: TeacherJudgeScriptRun, expected: dict[str, Any],
) -> None:
    assert run.finished_at is not None
    assert run.result_summary_json == {
        **expected,
        "ssh_concurrency_per_run": 50,
        "ssh_concurrency_total": 200,
        "timing": {
            "queue_seconds": None,
            "preparation_seconds": None,
            "execution_seconds": None,
            "total_seconds": pytest.approx(
                (run.finished_at - run.created_at).total_seconds(), abs=0.001,
            ),
        },
    }


def test_mark_run_failed_with_missing_judge_session(sqlite_db: Session) -> None:
    artifact = _artifact(sqlite_db, session_id=uuid.uuid4())
    run = _run(sqlite_db, artifact.id, status=TeacherJudgeScriptRunStatus.running)
    executor.mark_run_executor_failed(run.id, "boom")
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    assert stored.status == TeacherJudgeScriptRunStatus.failed


def test_execute_targets_rejects_unapproved_artifact(sqlite_db: Session) -> None:
    artifact = _artifact(sqlite_db, status=TeacherJudgeScriptStatus.draft)
    run = _run(sqlite_db, artifact.id, snapshot={"targets": [{"vmid": 101}]})
    assert executor._execute_targets(run.id) is None
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    assert stored.status == TeacherJudgeScriptRunStatus.failed
    _assert_unstarted_failure_summary(stored, {"error": "只有已核准的腳本可以執行。"})


def test_execute_targets_rejects_empty_targets(sqlite_db: Session) -> None:
    artifact = _artifact(sqlite_db)
    run = _run(sqlite_db, artifact.id)
    assert executor._execute_targets(run.id) is None
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    assert stored.status == TeacherJudgeScriptRunStatus.failed
    _assert_unstarted_failure_summary(stored, {"error": "執行目標數量不合法。"})


def test_execute_targets_records_unexpected_resolution_errors(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = _artifact(sqlite_db)
    run = _run(
        sqlite_db, artifact.id, snapshot={"targets": [{"vmid": 101, "name": "vm"}]}
    )
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})

    def explode(**kwargs: object) -> dict[str, Any]:
        raise ValueError("lookup exploded")

    monkeypatch.setattr(executor, "_resolve_runtime_target", explode)

    collected = executor._execute_targets(run.id)

    assert collected is not None
    assert len(collected.results) == 1
    failure = collected.results[0]
    assert failure["reason_code"] == "executor_error"
    assert failure["stderr_excerpt"] == "lookup exploded"


async def test_await_worker_drains_failing_worker_after_cancel() -> None:
    release = asyncio.Event()

    async def work() -> None:
        await release.wait()
        raise RuntimeError("boom")

    worker = asyncio.create_task(work())
    waiter = asyncio.create_task(executor._await_worker(worker))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(waiter)
    assert worker.done()
    assert isinstance(worker.exception(), RuntimeError)


# --- SSH 回報的結束碼超出 int4 / shell 範圍 ---

@pytest.mark.parametrize("bad_code", [256, 4294967295, 2147483648, -2, True])
def test_target_result_rejects_out_of_range_exit_code(bad_code: Any) -> None:
    result = executor._target_result(
        {"vmid": 101, "run_id": "run-1"},
        executor.RemoteScriptResult(
            exit_code=bad_code, result_json_text="", stderr_text="",
        ),
    )
    assert result["status"] == "failed"
    assert result["reason_code"] == "invalid_exit_code"
    assert result["exit_code"] is None


def test_target_result_keeps_valid_exit_code() -> None:
    result = executor._target_result(
        {"vmid": 101, "run_id": "run-1"},
        executor.RemoteScriptResult(
            exit_code=255, result_json_text="", stderr_text="boom",
        ),
    )
    assert result["exit_code"] == 255
    assert result["reason_code"] == "execution_nonzero"


def test_execute_target_script_rejects_invalid_mkdir_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    monkeypatch.setattr(executor.proxmox_ops, "get_status", lambda *args: {"status": "running"})
    monkeypatch.setattr(executor, "create_key_client", lambda *a, **k: client)

    def fake_exec(_client, command, *, timeout, max_output_bytes):
        if command.startswith("mkdir"):
            return 0xFFFFFFFF, "", ""
        return 0, "", ""

    monkeypatch.setattr(executor, "exec_command", fake_exec)
    result = executor._execute_target_script(
        target={
            "vmid": 101, "host": "10.0.0.1", "ssh_user": "root",
            "private_key_pem": "KEY", "run_id": "run-1",
            "proxmox_node": "pve1", "resource_type": "qemu",
        },
        script_content="print(1)",
    )
    assert result.exit_code is None
    assert result.reason_code == "invalid_exit_code"


def test_save_run_progress_isolates_one_bad_target_and_sanitizes_exit_code(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    targets = [{"vmid": 101}, {"vmid": 102}]
    run = _run(
        sqlite_db, artifact.id,
        status=TeacherJudgeScriptRunStatus.running,
        snapshot={"targets": targets},
    )
    first = executor._target_failure(targets[0], "first boom", "executor_error")
    second = executor._target_failure(targets[1], "second boom", "executor_error")
    second["exit_code"] = 4294967295  # type: ignore[assignment]
    original_store = executor.store_target_result
    calls: list[int] = []

    def flaky_store(row: Any, result: dict[str, Any]) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("synthetic store failure")
        original_store(row, result)

    monkeypatch.setattr(executor, "store_target_result", flaky_store)
    executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "failed"}, done=2, results=[first, second],
    )
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    by_vmid = {row.vmid: row for row in stored.target_records}
    assert by_vmid[102].reason_code == "executor_error"
    assert by_vmid[102].result_json["stderr_excerpt"] == "second boom"
    assert by_vmid[102].exit_code is None


def test_save_run_progress_only_stores_new_results(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    targets = [{"vmid": 101}, {"vmid": 102}]
    run = _run(
        sqlite_db, artifact.id,
        status=TeacherJudgeScriptRunStatus.running,
        snapshot={"targets": targets},
    )
    first = executor._target_failure(targets[0], "first boom", "executor_error")
    second = executor._target_failure(targets[1], "second boom", "executor_error")
    original_store = executor.store_target_result
    stored_vmids: list[int] = []

    def counting_store(row: Any, result: dict[str, Any]) -> None:
        stored_vmids.append(int(result["vmid"]))
        original_store(row, result)

    monkeypatch.setattr(executor, "store_target_result", counting_store)
    executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "queued"}, done=1, results=[first],
    )
    executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "failed"}, done=2, results=[first, second],
    )
    # 第二次存檔只寫新增的 102，不重寫已存好的 101。
    assert stored_vmids == [101, 102]
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    assert stored.progress_json["done"] == 2
    by_vmid = {row.vmid: row for row in stored.target_records}
    assert by_vmid[101].reason_code == "executor_error"
    assert by_vmid[102].reason_code == "executor_error"


def test_save_run_progress_reports_only_successfully_stored_results(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    targets = [{"vmid": 101}, {"vmid": 102}]
    run = _run(
        sqlite_db, artifact.id,
        status=TeacherJudgeScriptRunStatus.running,
        snapshot={"targets": targets},
    )
    first = executor._target_failure(targets[0], "first boom", "executor_error")
    second = executor._target_failure(targets[1], "second boom", "executor_error")
    original_store = executor.store_target_result
    attempts: list[int] = []

    def flaky_store(row: Any, result: dict[str, Any]) -> None:
        attempts.append(int(result["vmid"]))
        if len(attempts) == 1:
            raise RuntimeError("synthetic store failure")
        original_store(row, result)

    monkeypatch.setattr(executor, "store_target_result", flaky_store)
    stored = executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "failed"}, done=2, results=[first, second],
    )
    # 101 第一次寫入失敗，不算已存；102 成功才回報。
    assert stored == {executor.target_key(second)}
    stored = executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "failed"}, done=2, results=[first],
    )
    assert stored == {executor.target_key(first)}
    sqlite_db.expire_all()
    stored_run = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored_run is not None
    by_vmid = {row.vmid: row for row in stored_run.target_records}
    assert by_vmid[101].reason_code == "executor_error"
    assert by_vmid[102].reason_code == "executor_error"


def test_save_run_progress_stores_only_new_results_when_results_is_full(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    targets = [{"vmid": 101}, {"vmid": 102}]
    run = _run(
        sqlite_db, artifact.id,
        status=TeacherJudgeScriptRunStatus.running,
        snapshot={"targets": targets},
    )
    first = executor._target_failure(targets[0], "first boom", "executor_error")
    second = executor._target_failure(targets[1], "second boom", "executor_error")
    original_store = executor.store_target_result
    attempts: list[int] = []

    def failing_first_store(row: Any, result: dict[str, Any]) -> None:
        attempts.append(int(result["vmid"]))
        if len(attempts) == 1:
            raise RuntimeError("synthetic store failure")
        original_store(row, result)

    monkeypatch.setattr(executor, "store_target_result", failing_first_store)
    stored = executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "queued"}, done=1, results=[first],
    )
    assert stored == set()
    sqlite_db.expire_all()
    first_row = next(
        row for row in sqlite_db.get(TeacherJudgeScriptRun, run.id).target_records
        if row.vmid == 101
    )
    # 101 寫入失敗後仍是非終態：若只靠「終態就不存」，下一輪
    # 仍會重寫它；只有真正遵守 new_results 才不會。
    assert first_row.status not in {"completed", "failed", "cancelled"}
    assert first_row.reason_code is None

    stored_vmids: list[int] = []

    def counting_store(row: Any, result: dict[str, Any]) -> None:
        stored_vmids.append(int(result["vmid"]))
        original_store(row, result)

    monkeypatch.setattr(executor, "store_target_result", counting_store)
    stored = executor._save_run_progress(
        run_id=run.id, stage="executing", targets=targets,
        statuses={101: "failed", 102: "failed"}, done=2,
        results=[first, second], new_results=[second],
    )
    assert stored_vmids == [102]
    assert stored == {executor.target_key(second)}
    sqlite_db.expire_all()
    stored_run = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored_run is not None
    assert stored_run.progress_json["done"] == 2
    assert {
        target["vmid"]: target["reason_code"]
        for target in stored_run.progress_json["targets"]
    } == {101: "executor_error", 102: "executor_error"}
    by_vmid = {row.vmid: row for row in stored_run.target_records}
    assert by_vmid[102].reason_code == "executor_error"
    # 101 不在 new_results 裡，結果不得被存入（狀態迴圈仍依
    # statuses 把它標成 failed，這與是否存結果無關）。
    assert by_vmid[101].reason_code is None
    assert by_vmid[101].result_json == {}


def test_execute_targets_progress_passes_only_new_results(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json as _json
    from concurrent.futures import ThreadPoolExecutor

    artifact = _artifact(sqlite_db)
    targets = [{"vmid": 101}, {"vmid": 102}]
    run = _run(sqlite_db, artifact.id, snapshot={"targets": targets})
    release = Event()
    calls: list[dict[str, Any]] = []

    def fake_save(**kwargs: Any) -> set[str]:
        calls.append(kwargs)
        to_store = kwargs.get("new_results", kwargs.get("results") or [])
        return {executor.target_key(result) for result in to_store}

    def remote(*, target: dict[str, Any], script_content: str) -> Any:
        if target["vmid"] == 102:
            assert release.wait(5)
        return executor.RemoteScriptResult(
            0,
            _json.dumps({
                "schema_version": "teacher_judge_result.v1",
                "metadata": {"timestamp": "2026-10-14T00:00:00Z", "platform": "linux"},
                "checks": [{"id": "check", "title": "Check", "status": "pass"}],
                "errors": [],
            }),
            "",
        )

    monkeypatch.setattr(executor, "_save_run_progress", fake_save)
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})
    monkeypatch.setattr(
        executor, "_resolve_runtime_target",
        lambda **kwargs: {**kwargs["target"], "run_id": str(kwargs["run"].id)},
    )
    monkeypatch.setattr(executor, "_execute_target_script", remote)
    monkeypatch.setattr(executor, "PROGRESS_UPDATE_INTERVAL_SECONDS", 0.05)
    try:
        with ThreadPoolExecutor(max_workers=1) as coordinator:
            future = coordinator.submit(executor._execute_targets, run.id)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if any(call.get("done") == 1 for call in calls):
                    break
                time.sleep(0.01)
            else:
                pytest.fail("Periodic progress was not reported after first target")
            release.set()
            collected = future.result(timeout=5)
    finally:
        executor.shutdown_script_executor()
    assert collected is not None
    assert len(collected.results) == 2
    # 每次存檔的 new_results 只含尚未存過的結果；results 仍是全量，
    # 供 progress_json 取每台的 reason_code。
    seen_new: list[int] = []
    for call in calls:
        assert "new_results" in call
        for result in call["new_results"]:
            assert int(result["vmid"]) not in seen_new
            seen_new.append(int(result["vmid"]))
    assert sorted(seen_new) == [101, 102]
    assert [int(result["vmid"]) for result in calls[-1]["results"]] == [101, 102]
    assert [int(result["vmid"]) for result in calls[-1]["new_results"]] == [102]


# --- 解析目標的非預期例外要寫 ERROR log 且保留類別名 ---

class _SilentResolutionError(Exception):
    """str() 為空的例外（例如 cryptography 的 InvalidToken）。"""


def test_execute_targets_logs_unexpected_resolution_errors_with_empty_message(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    artifact = _artifact(sqlite_db)
    run = _run(
        sqlite_db, artifact.id, snapshot={"targets": [{"vmid": 101, "name": "vm"}]}
    )
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})

    def explode(**kwargs: object) -> dict[str, Any]:
        raise _SilentResolutionError()

    monkeypatch.setattr(executor, "_resolve_runtime_target", explode)
    with caplog.at_level("ERROR", logger=executor.logger.name):
        collected = executor._execute_targets(run.id)
    assert collected is not None
    failure = collected.results[0]
    assert failure["reason_code"] == "executor_error"
    assert failure["stderr_excerpt"] == "_SilentResolutionError"
    assert failure["validation"]["error"] == "_SilentResolutionError"
    assert "target resolution failed" in caplog.text
    assert str(run.id) in caplog.text
    assert any(
        record.exc_info and record.levelname == "ERROR"
        for record in caplog.records
        if "target resolution failed" in record.getMessage()
    )


# --- 取消時先關連線、排空工作執行緒，再由呼叫端記失敗 ---

async def test_await_worker_runs_on_interrupt_before_draining() -> None:
    release = asyncio.Event()
    entered = asyncio.Event()

    async def work() -> None:
        entered.set()
        await release.wait()

    worker = asyncio.create_task(work())
    interrupted: list[str] = []
    waiter = asyncio.create_task(
        executor._await_worker(
            worker, on_interrupt=lambda: interrupted.append("interrupted"),
        ),
    )
    await entered.wait()
    waiter.cancel()
    deadline = asyncio.get_running_loop().time() + 5
    while not interrupted and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert interrupted == ["interrupted"]
    assert not worker.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(waiter)
    assert worker.done()


def test_close_active_ssh_clients_only_closes_that_run() -> None:
    first, second = _FakeClient(), _FakeClient()
    executor._register_active_ssh_client("run-1", first)
    executor._register_active_ssh_client("run-2", second)
    try:
        executor._close_active_ssh_clients("run-1")
        assert first.closed is True
        assert second.closed is False
    finally:
        executor._unregister_active_ssh_client("run-1", first)
        executor._unregister_active_ssh_client("run-2", second)


def test_execute_target_script_stops_after_mkdir_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    monkeypatch.setattr(executor.proxmox_ops, "get_status", lambda *args: {"status": "running"})
    monkeypatch.setattr(executor, "create_key_client", lambda *a, **k: client)
    monkeypatch.setattr(
        executor, "exec_command", lambda *a, **k: (0, "", ""),
    )
    stop = Event()
    stop.set()
    with pytest.raises(executor.TargetExecutionError) as exc:
        executor._execute_target_script(
            target={
                "vmid": 101, "host": "10.0.0.1", "ssh_user": "root",
                "private_key_pem": "KEY", "run_id": "run-1",
                "proxmox_node": "pve1", "resource_type": "qemu",
                "_stop_event": stop,
            },
            script_content="print(1)",
        )
    assert exc.value.reason_code == "executor_cancelled"
    assert client.closed is True


async def test_execute_script_run_marks_failed_only_after_worker_drains(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    run = _run(
        sqlite_db, artifact.id, snapshot={"targets": [{"vmid": 101}]},
    )
    entered, release = Event(), Event()
    stop_events: list[Event | None] = []

    def blocking_targets(run_id: uuid.UUID, *, stop_event: Event | None = None):
        stop_events.append(stop_event)
        entered.set()
        assert release.wait(10)
        return None

    monkeypatch.setattr(executor, "_execute_targets", blocking_targets)
    task = asyncio.create_task(executor.execute_script_run(run.id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        deadline = asyncio.get_running_loop().time() + 5
        while not (
            stop_events and stop_events[0] is not None and stop_events[0].is_set()
        ) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert stop_events and stop_events[0] is not None and stop_events[0].is_set()
        assert not release.is_set()
        sqlite_db.expire_all()
        stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
        assert stored is not None
        assert stored.status != TeacherJudgeScriptRunStatus.failed
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    assert stored.status == TeacherJudgeScriptRunStatus.failed


class _BlockingScriptSFTPFile:
    def __enter__(self) -> _BlockingScriptSFTPFile:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        return b""

    def write(self, data: bytes) -> None:
        return None


class _BlockingScriptSFTP:
    def get_channel(self) -> Any:
        return SimpleNamespace(
            settimeout=lambda *args, **kwargs: None,
            close=lambda: None,
        )

    def file(self, path: str, mode: str) -> _BlockingScriptSFTPFile:
        return _BlockingScriptSFTPFile()

    def close(self) -> None:
        return None


class _BlockingScriptClient:
    """exec_command 卡在腳本執行指令上，只有 close() 才放行並拋例外。"""

    def __init__(self, release: Event, entered: Event) -> None:
        self.release = release
        self.entered = entered
        self.closed = False

    def open_sftp(self) -> _BlockingScriptSFTP:
        return _BlockingScriptSFTP()

    def close(self) -> None:
        self.closed = True
        self.release.set()


async def test_cancel_during_script_execution_closes_ssh_and_marks_failed(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    run = _run(
        sqlite_db, artifact.id, snapshot={"targets": [{"vmid": 101}]},
    )
    release, entered = Event(), Event()
    client = _BlockingScriptClient(release, entered)

    def fake_exec(_client: Any, command: str, *, timeout: int, max_output_bytes: int):
        if command.startswith("mkdir"):
            return 0, "", ""
        if "python3 script.py" in command:
            entered.set()
            release.wait(timeout=30)
            raise OSError("channel closed")
        return 0, "", ""

    def fake_resolve(**kwargs: Any) -> dict[str, Any]:
        return {
            **kwargs["target"],
            "host": "10.0.0.1",
            "ssh_user": "root",
            "private_key_pem": "KEY",
            "run_id": str(kwargs["run"].id),
            "proxmox_node": "pve1",
            "resource_type": "qemu",
        }

    monkeypatch.setattr(executor, "exec_command", fake_exec)
    monkeypatch.setattr(executor, "create_key_client", lambda *a, **k: client)
    monkeypatch.setattr(
        executor.proxmox_ops, "get_status", lambda *args: {"status": "running"}
    )
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})
    monkeypatch.setattr(executor, "_resolve_runtime_target", fake_resolve)

    task = asyncio.create_task(executor.execute_script_run(run.id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        deadline = asyncio.get_running_loop().time() + 5
        while not task.done() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        # 取消要關掉進行中的 SSH 連線讓卡住的指令以例外結束，
        # 不能等到腳本自然跑完（最長 900 秒）才回來。
        assert task.done()
    finally:
        release.set()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    assert client.closed is True
    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
    assert stored is not None
    assert stored.status == TeacherJudgeScriptRunStatus.failed
    assert stored.result_summary_json["executor_reason"] == "executor_cancelled"


# --- 批次第一筆查詢失敗／被取消時也要收尾 ---

def _batch(sqlite_db: Session) -> TeacherJudgeRunBatch:
    batch = TeacherJudgeRunBatch(teaching_class_id=uuid.uuid4(), status="pending")
    sqlite_db.add(batch)
    sqlite_db.commit()
    sqlite_db.refresh(batch)
    return batch


def test_batch_run_ids_failure_without_children_marks_batch_failed(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch = _batch(sqlite_db)
    monkeypatch.setattr(
        executor, "_batch_run_ids",
        lambda _batch_id: (_ for _ in ()).throw(RuntimeError("db down")),
    )

    asyncio.run(executor.execute_script_run_batch(batch.id))

    sqlite_db.expire_all()
    stored = sqlite_db.get(TeacherJudgeRunBatch, batch.id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.error_message == "批次前置處理失敗，請稍後重試。"


async def test_batch_cancellation_during_run_ids_query_marks_children(
    sqlite_db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(sqlite_db)
    batch = _batch(sqlite_db)
    run = _run(sqlite_db, artifact.id, run_batch_id=batch.id)
    entered, release = Event(), Event()

    def slow_batch_ids(_batch_id: uuid.UUID) -> list[uuid.UUID]:
        entered.set()
        assert release.wait(10)
        return [run.id]

    monkeypatch.setattr(executor, "_batch_run_ids", slow_batch_ids)
    task = asyncio.create_task(executor.execute_script_run_batch(batch.id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        deadline = asyncio.get_running_loop().time() + 5
        stored = None
        while asyncio.get_running_loop().time() < deadline:
            sqlite_db.expire_all()
            stored = sqlite_db.get(TeacherJudgeScriptRun, run.id)
            if stored is not None and stored.status == TeacherJudgeScriptRunStatus.failed:
                break
            await asyncio.sleep(0.05)
        assert stored is not None
        assert stored.status == TeacherJudgeScriptRunStatus.failed
        # 子 run 已在慢查詢的執行緒放行前就被標失敗
        assert not release.is_set()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
