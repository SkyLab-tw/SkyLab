"""顯卡調整的背景套用（``spec_change_service._run_gpu_apply``／``_finish_gpu_apply``）。

拔卡、搬移、掛卡在 ``gpu_change_runner``（它自己的測試在 ``test_gpu_change_runner.py``），
這裡換成替身，只看電源怎麼動、失敗時在哪個節點開回來、結果怎麼寫回。測試經
``_run_apply`` 進來，順便確認依 ``change_type`` 分出去。
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError, NotFoundError, ProxmoxError
from app.models import (
    AuditAction,
    Resource,
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestStatus,
)
from app.repositories import spec_change_request as spec_repo
from app.services.proxmox.gpu_assignment_service import GpuSpec
from app.services.resource import operation_lease_service as operation_leases
from app.services.vm import spec_change_service as svc
from app.services.vm.gpu_change_runner import GpuApplyError, GpuApplyResult
from tests.services.test_spec_change_gpu import (
    VMID,
    Env,
    audits,
    gpu,
    gpu_request,
    make_env,
    memory_session,
    reload,
)

PVE_A = {"vmid": VMID, "node": "pve-a", "type": "qemu", "name": "gpu-vm"}


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch, session: Session) -> Env:
    environment = make_env(monkeypatch, session)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return environment


class FakeRunner:
    """``gpu_change_runner.apply_gpu_change`` 的替身；呼叫也記進 ``pve.calls``。"""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.calls: list[dict[str, Any]] = []
        self.result = GpuApplyResult(
            node="pve-a",
            gpus=[gpu(0, "gpu0")],
            changes=["Attached gpu0 at hostpci0"],
            moved_from=None,
        )
        self.error: Exception | None = None

    def __call__(self, **kwargs: Any) -> GpuApplyResult:
        self.env.pve.calls.append(f"apply_gpu_change@{kwargs['node']}")
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture()
def runner(env: Env, monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner(env)
    monkeypatch.setattr(svc.gpu_change_runner, "apply_gpu_change", fake)
    return fake


def _applying(env: Env, **fields: Any):
    """已核准、剛開始套用的顯卡調整（``fields`` 可以覆寫狀態等欄位）。"""
    fields.setdefault("status", SpecChangeRequestStatus.approved)
    fields.setdefault("user_id", env.owner.id)
    fields.setdefault("reviewer_id", env.admin.id)
    fields.setdefault("apply_started_at", datetime.now(UTC))
    return gpu_request(env.session, **fields)


def _run(env: Env, request, resource_info: dict | None = None) -> None:
    svc._run_apply(
        request.id, svc._snapshot(request), dict(resource_info or PVE_A), env.owner.id
    )


def test_background_apply_rechecks_fixed_spec_before_pve(
    env: Env, runner: FakeRunner
) -> None:
    request = _applying(env)
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()

    with pytest.raises(BadRequestError) as excinfo:
        _run(env, request)

    assert excinfo.value.message == t("spec_change.class_machine_spec_fixed")
    assert runner.calls == []
    assert not any(call.startswith("control:") for call in env.pve.calls)
    assert reload(env.session, request.id).apply_error is not None


def test_background_apply_skips_when_already_applied(env: Env, runner: FakeRunner) -> None:
    """另一副本已套用完（status 仍是 approved）：舊任務不能再動 PVE。"""
    request = _applying(env, applied_at=datetime.now(UTC))
    env.pve.statuses = ["stopped"]

    with pytest.raises(BadRequestError):
        _run(env, request)

    assert runner.calls == []
    assert not any(call.startswith("control:") for call in env.pve.calls)
    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error is None


def test_background_apply_skips_when_apply_started_at_changed(
    env: Env, runner: FakeRunner
) -> None:
    """排隊時的 apply_started_at 已不是最新一次：照舊快照執行會重複套用。"""
    request = _applying(env)
    # 用另一個 session 改資料庫的 apply_started_at，排隊時的快照仍是舊值
    with svc._open_session() as session:
        stored = session.get(SpecChangeRequest, request.id)
        assert stored is not None
        stored.apply_started_at = stored.apply_started_at + timedelta(minutes=1)
        session.add(stored)
        session.commit()
    env.pve.statuses = ["stopped"]

    with pytest.raises(ConflictError):
        _run(env, request)

    assert runner.calls == []
    assert reload(env.session, request.id).apply_error is None


def test_disk_apply_recomputes_increase_from_fresh_specs(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """磁碟增量要在租約內重讀 PVE 現況：快照 20GB、現況已是 30GB 時只加 10GB。"""
    request = _applying(
        env,
        change_type=svc.SpecChangeType.disk,
        current_disk=20,
        requested_disk=40,
        requested_cpu=None,
        requested_memory=None,
    )
    env.pve.statuses = ["stopped"]
    monkeypatch.setattr(
        env.pve,
        "get_current_specs",
        lambda *_a, **_k: {"cpu": 2, "memory": 2048, "disk": 30},
    )
    resizes: list[tuple[str, str]] = []

    def main_disk_key(*_a: Any, **_k: Any) -> str:
        return "scsi0"

    def resize_disk(node: str, vmid: int, rtype: str, disk: str, size: str) -> None:
        resizes.append((disk, size))

    monkeypatch.setattr(env.pve, "main_disk_key", main_disk_key, raising=False)
    monkeypatch.setattr(env.pve, "resize_disk", resize_disk, raising=False)

    _run(env, request)

    assert resizes == [("scsi0", "+10G")]
    assert reload(env.session, request.id).applied_at is not None


def test_lease_contention_finalizes_apply_request(env: Env) -> None:
    request = _applying(env)
    assert operation_leases.acquire(env.session, VMID, "snapshot", "other-owner", 60)
    try:
        with pytest.raises(ConflictError):
            _run(env, request)
        assert reload(env.session, request.id).apply_error is not None
    finally:
        operation_leases.release(env.session, VMID, "snapshot", "other-owner")


def test_trashed_cpu_apply_is_rejected_before_pve_and_finalized(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _applying(
        env,
        change_type=svc.SpecChangeType.cpu,
        current_cpu=2,
        requested_cpu=4,
        requested_memory=None,
        requested_disk=None,
    )
    _trash_machine(env)
    env.pve.statuses = ["stopped"]

    def update_config(*_args: Any, **_kwargs: Any) -> None:
        env.pve.calls.append("update_config")

    monkeypatch.setattr(env.pve, "update_config", update_config, raising=False)
    with pytest.raises(NotFoundError):
        _run(env, request)

    assert not any(call.startswith("update_config") for call in env.pve.calls)
    assert reload(env.session, request.id).apply_error is not None


# ---------------------------------------------------------------------------
# 成功
# ---------------------------------------------------------------------------


def test_run_gpu_apply_power_cycles_and_starts_on_new_node(
    env: Env, runner: FakeRunner
) -> None:
    request = _applying(env, target_node="pve-b")
    env.pve.statuses = ["running", "stopped"]
    runner.result = GpuApplyResult(
        node="pve-b",
        gpus=[gpu(0, "gpu0")],
        changes=["Moved pve-a -> pve-b", "Attached gpu0 at hostpci0"],
        moved_from="pve-a",
    )

    _run(env, request)

    assert env.pve.calls == [
        "get_status@pve-a",
        "control:shutdown@pve-a",
        "get_status@pve-a",
        "apply_gpu_change@pve-a",
        "control:start@pve-b",
    ]
    [call] = runner.calls
    assert call == {
        "node": "pve-a",
        "vmid": VMID,
        "requested": [GpuSpec("gpu0", None)],
        "target_node": "pve-b",
        "user_id": env.owner.id,
        "request_id": request.id,
    }
    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error is None
    [log] = audits(env.session, AuditAction.gpu_change)
    assert log.details == (
        f"Applied GPU change request {request.id}: "
        "Moved pve-a -> pve-b, Attached gpu0 at hostpci0; now on pve-b: [gpu0]"
    )
    assert log.user_id == env.owner.id


def test_run_gpu_apply_with_pending_restart_starts_stopped_machine(
    env: Env, runner: FakeRunner
) -> None:
    """上一次已關機、標記還在：重試時機器是關的，套用成功後仍要開回來。"""
    request = _applying(env, apply_restart_pending=True)
    env.pve.statuses = ["stopped"]

    _run(env, request)

    assert env.pve.calls == [
        "get_status@pve-a",
        "apply_gpu_change@pve-a",
        "control:start@pve-a",
    ]
    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_restart_pending is False


def test_run_gpu_apply_failed_restart_keeps_pending_and_retry_starts(
    env: Env, runner: FakeRunner
) -> None:
    """套用失敗、開機也失敗：待開機標記留著，重試成功後要開回來。"""
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    env.pve.start_error = RuntimeError("start boom")
    runner.error = GpuApplyError("attach failed", node="pve-a")

    with pytest.raises(GpuApplyError):
        _run(env, request)

    stored = reload(env.session, request.id)
    assert stored.applied_at is None
    assert stored.apply_restart_pending is True

    env.pve.statuses = ["stopped"]
    env.pve.start_error = None
    runner.error = None
    request = reload(env.session, request.id)
    calls_before_retry = len(env.pve.calls)
    _run(env, request)

    assert env.pve.calls[calls_before_retry:] == [
        "get_status@pve-a",
        "apply_gpu_change@pve-a",
        "control:start@pve-a",
    ]
    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_restart_pending is False


def test_run_gpu_apply_keeps_stopped_machine_stopped(
    env: Env, runner: FakeRunner
) -> None:
    request = _applying(env)
    env.pve.statuses = ["stopped"]

    _run(env, request)

    assert not any(call.startswith("control:") for call in env.pve.calls)
    assert reload(env.session, request.id).applied_at is not None


def test_run_gpu_apply_start_failure_is_warning(env: Env, runner: FakeRunner) -> None:
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    env.pve.start_error = RuntimeError("vGPU out of memory")

    _run(env, request)

    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error == t(
        "spec_change.applied_but_start_failed", error="vGPU out of memory"
    )
    [log] = audits(env.session, AuditAction.gpu_change)
    assert "warning:" in log.details


# ---------------------------------------------------------------------------
# 失敗
# ---------------------------------------------------------------------------


def test_run_gpu_apply_failure_restarts_where_machine_is(
    env: Env, runner: FakeRunner, caplog: pytest.LogCaptureFixture
) -> None:
    request = _applying(env, target_node="pve-b")
    env.pve.statuses = ["running", "stopped"]
    message = t("gpu_change.moved_but_attach_failed", node="pve-b", error="no slot")
    runner.error = GpuApplyError(message, node="pve-b")

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(GpuApplyError):
        _run(env, request)

    # 開機前先在機器現在的節點讀一次電源（已停機才開）
    assert env.pve.calls[-2:] == ["get_status@pve-b", "control:start@pve-b"]
    stored = reload(env.session, request.id)
    assert stored.applied_at is None
    assert message in stored.apply_error
    assert stored.apply_error == message + t("spec_change.restarted_after_failure")
    [log] = audits(env.session, AuditAction.spec_change_apply)
    assert log.details.startswith(f"Failed to apply GPU change request {request.id}")
    assert audits(env.session, AuditAction.gpu_change) == []
    assert any(
        record.levelname == "ERROR"
        and record.getMessage().startswith(
            f"Failed to apply GPU change request {request.id}"
        )
        for record in caplog.records
    )


def _trash_machine(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    resource.trashed_at = datetime.now(UTC)
    resource.trashed_by_id = env.admin.id
    env.session.add(resource)
    env.session.commit()


@pytest.mark.parametrize(
    "error",
    [
        NotFoundError("in the recycle bin"),
        GpuApplyError("migrate failed", node="pve-b"),
    ],
    ids=["runner-refused-trashed", "gpu-apply-error"],
)
def test_run_gpu_apply_failure_does_not_start_trashed_machine(
    env: Env,
    runner: FakeRunner,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """runner 完成後才進回收桶：失敗結果可以寫回，但不可以再開機。"""
    request = _applying(env, target_node="pve-b")
    env.pve.statuses = ["running", "stopped"]
    runner.error = error
    real_apply = runner

    def apply_then_trash(**kwargs: Any):
        try:
            return real_apply(**kwargs)
        finally:
            _trash_machine(env)

    monkeypatch.setattr(
        svc.gpu_change_runner, "apply_gpu_change", apply_then_trash
    )

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(type(error)):
        _run(env, request)

    assert not any(call.startswith("control:start") for call in env.pve.calls)
    stored = reload(env.session, request.id)
    assert stored.applied_at is None
    assert stored.apply_error == str(error)
    assert "it is in the recycle bin" in caplog.text


def test_run_gpu_apply_failure_does_not_start_when_trash_check_fails(
    env: Env,
    runner: FakeRunner,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """開機前查不到回收桶狀態：寧可不開，並請使用者手動開機。"""
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    runner.error = GpuApplyError("attach failed", node="pve-a")
    real_apply = runner
    real_is_trashed = svc.resource_repo.is_resource_trashed
    armed = False

    def apply_and_arm(**kwargs: Any):
        nonlocal armed
        try:
            return real_apply(**kwargs)
        finally:
            armed = True

    def broken(**kwargs: Any) -> bool:
        if armed:
            raise RuntimeError("db down")
        return real_is_trashed(**kwargs)

    monkeypatch.setattr(
        svc.gpu_change_runner, "apply_gpu_change", apply_and_arm
    )
    monkeypatch.setattr(svc.resource_repo, "is_resource_trashed", broken)

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(GpuApplyError):
        _run(env, request)

    assert not any(call.startswith("control:start") for call in env.pve.calls)
    assert reload(env.session, request.id).apply_error == "attach failed" + t(
        "spec_change.restart_failed_after_failure", error="db down"
    )
    assert "recycle bin check failed" in caplog.text


def test_run_gpu_apply_failure_does_not_start_machine_already_running(
    env: Env, runner: FakeRunner, caplog: pytest.LogCaptureFixture
) -> None:
    """套用途中機器被開機：已經在跑就不再送開機，錯誤後面也不接開機的字。"""
    request = _applying(env)
    env.pve.statuses = ["running", "stopped", "running"]
    message = t("gpu_change.started_during_apply")
    runner.error = GpuApplyError(message, node="pve-a")

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(GpuApplyError):
        _run(env, request)

    assert not any(call.startswith("control:start") for call in env.pve.calls)
    assert reload(env.session, request.id).apply_error == message
    # 只看開機那兩句日誌（固定英文）；失敗訊息本身跟著測試語系，可能含 "start"
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert not any("Failed to start VMID" in text for text in errors)
    assert not any("starting it anyway" in text for text in errors)


def test_run_gpu_apply_failure_starts_when_power_state_unreadable(
    env: Env, runner: FakeRunner, caplog: pytest.LogCaptureFixture
) -> None:
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    runner.error = GpuApplyError("attach failed", node="pve-a")
    real_get_status = env.pve.get_status
    reads: list[int] = []

    def get_status(node: str, vmid: int, resource_type: str) -> dict:
        reads.append(1)
        if len(reads) == 3:
            env.pve.calls.append(f"get_status@{node}")
            raise RuntimeError("status timeout")
        return real_get_status(node, vmid, resource_type)

    env.pve.get_status = get_status  # type: ignore[method-assign]

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(GpuApplyError):
        _run(env, request)

    assert env.pve.calls[-1] == "control:start@pve-a"
    assert reload(env.session, request.id).apply_error == "attach failed" + t(
        "spec_change.restarted_after_failure"
    )
    assert "Failed to read the power state" in caplog.text


def test_run_gpu_apply_success_does_not_start_trashed_machine(
    env: Env,
    runner: FakeRunner,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    real_apply = runner

    def apply_then_trash(**kwargs: Any) -> GpuApplyResult:
        result = real_apply(**kwargs)
        _trash_machine(env)
        return result

    monkeypatch.setattr(
        svc.gpu_change_runner, "apply_gpu_change", apply_then_trash
    )

    with caplog.at_level("ERROR", logger=svc.__name__):
        _run(env, request)

    assert not any(call.startswith("control:start") for call in env.pve.calls)
    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error == t("gpu_change.not_started_in_recycle_bin")
    assert "it is in the recycle bin" in caplog.text


def test_admin_created_gpu_result_allows_current_owner_after_trash(
    env: Env, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _applying(env, user_id=env.admin.id)
    env.pve.statuses = ["running", "stopped"]
    real_apply = runner

    def apply_then_trash(**kwargs: Any) -> GpuApplyResult:
        result = real_apply(**kwargs)
        _trash_machine(env)
        return result

    monkeypatch.setattr(
        svc.gpu_change_runner, "apply_gpu_change", apply_then_trash
    )

    _run(env, request)

    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error == t("gpu_change.not_started_in_recycle_bin")


def test_run_gpu_apply_failure_restart_failure_is_reported(
    env: Env, runner: FakeRunner
) -> None:
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    env.pve.start_error = RuntimeError("start boom")
    runner.error = GpuApplyError(t("gpu_change.no_free_slot"), node="pve-a")

    with pytest.raises(GpuApplyError):
        _run(env, request)

    assert reload(env.session, request.id).apply_error == t(
        "gpu_change.no_free_slot"
    ) + t("spec_change.restart_failed_after_failure", error="start boom")


def test_run_gpu_apply_start_failure_with_database_error_hides_sql(
    env: Env, runner: FakeRunner
) -> None:
    """套用成功但開機失敗時，警告只寫錯誤類別，不寫資料庫錯誤原文。"""
    request = _applying(env)
    env.pve.statuses = ["running", "stopped"]
    env.pve.start_error = OperationalError(
        "UPDATE operation_leases SET ...",
        {},
        Exception("host=db.internal:5432 server closed the connection"),
    )

    _run(env, request)

    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error == t(
        "spec_change.applied_but_start_failed", error="OperationalError"
    )
    assert "db.internal" not in stored.apply_error


def test_run_gpu_apply_unexpected_error_restarts_on_original_node(
    env: Env, runner: FakeRunner, caplog: pytest.LogCaptureFixture
) -> None:
    """動設定之前的例外（讀設定、回收桶、同步節點紀錄）：機器還在原本的節點。"""
    request = _applying(env, target_node="pve-b")
    env.pve.statuses = ["running", "stopped"]
    runner.error = ProxmoxError("config read failed")

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(ProxmoxError):
        _run(env, request)

    assert env.pve.calls[-1] == "control:start@pve-a"
    stored = reload(env.session, request.id)
    assert stored.applied_at is None
    assert stored.apply_error == "config read failed" + t(
        "spec_change.restarted_after_failure"
    )
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_run_gpu_apply_database_error_text_stays_in_the_log(
    env: Env, runner: FakeRunner, caplog: pytest.LogCaptureFixture
) -> None:
    """資料庫錯誤的原文（SQL、主機名稱）只進 ERROR log，申請上只寫類別名稱。"""
    from sqlalchemy.exc import OperationalError

    request = _applying(env)
    runner.error = OperationalError(
        "UPDATE vm_requests SET ...", {}, Exception("server closed the connection")
    )

    with caplog.at_level("ERROR", logger=svc.__name__), pytest.raises(OperationalError):
        _run(env, request)

    assert reload(env.session, request.id).apply_error == "OperationalError"
    assert "server closed the connection" in caplog.text


def test_run_gpu_apply_shutdown_failure_does_not_start(
    env: Env, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _applying(env)
    env.pve.statuses = ["running"]

    def stuck(node: str, vmid: int, resource_type: str) -> None:
        raise ProxmoxError(t("spec_change.stop_timeout", vmid=vmid))

    monkeypatch.setattr(svc, "_ensure_stopped", stuck)

    with pytest.raises(ProxmoxError):
        _run(env, request)

    assert runner.calls == []
    assert not any(call.startswith("control:") for call in env.pve.calls)
    assert reload(env.session, request.id).apply_error == t(
        "spec_change.stop_timeout", vmid=VMID
    )


# ---------------------------------------------------------------------------
# 寫回結果
# ---------------------------------------------------------------------------


def test_finish_gpu_apply_keeps_pre_apply_current_rows(env: Env) -> None:
    request = _applying(env, current=(), requested=(("gpu0", None),))

    svc._finish_gpu_apply(
        request.id,
        env.owner.id,
        VMID,
        result=GpuApplyResult(
            node="pve-a",
            gpus=[gpu(0, "gpu0"), gpu(1, "gpu1", "nvidia-4")],
            changes=["Attached gpu0 at hostpci0"],
            moved_from=None,
        ),
    )

    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    # 「目前」維持調整前的樣子，歷史紀錄才看得出從什麼改成什麼
    assert spec_repo.gpu_rows(stored, SpecChangeGpuSide.current) == []
    assert spec_repo.gpu_rows(stored, SpecChangeGpuSide.requested) == [("gpu0", None)]
    [log] = audits(env.session, AuditAction.gpu_change)
    assert log.details == (
        f"Applied GPU change request {request.id}: Attached gpu0 at hostpci0; "
        "now on pve-a: [gpu0, gpu1 (nvidia-4)]"
    )


def test_finish_gpu_apply_without_changes_says_so(env: Env) -> None:
    request = _applying(env)
    svc._finish_gpu_apply(
        request.id,
        env.owner.id,
        VMID,
        result=GpuApplyResult(
            node="pve-a", gpus=[gpu(0, "gpu0")], changes=[], moved_from=None
        ),
    )
    [log] = audits(env.session, AuditAction.gpu_change)
    assert log.details == (
        f"Applied GPU change request {request.id}: no change; now on pve-a: [gpu0]"
    )


def test_finish_gpu_apply_writes_result_despite_unresolved_task(env: Env) -> None:
    """任務等待逾時留下未解決任務時，結果寫回仍只檢查擁有者與期限。"""
    request = _applying(env)
    with operation_leases.lease(
        env.session, VMID, "spec_apply", owner="owner-a", ttl_seconds=60
    ):
        token = operation_leases._current_unresolved_check.set(lambda: True)
        try:
            assert operation_leases.has_unresolved_tasks() is True
            svc._finish_gpu_apply(
                request.id,
                env.owner.id,
                VMID,
                result=GpuApplyResult(
                    node="pve-a",
                    gpus=[gpu(0, "gpu0")],
                    changes=["Attached gpu0 at hostpci0"],
                    moved_from=None,
                ),
            )
        finally:
            operation_leases._current_unresolved_check.reset(token)
    assert reload(env.session, request.id).applied_at is not None


def test_run_gpu_apply_preserves_original_error_when_result_write_fails(
    env: Env, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """結果寫不進去時，外層收尾要保留最初的失敗原因，不要寫成租約忙碌。"""
    request = _applying(env)
    env.pve.statuses = ["stopped"]
    runner.error = GpuApplyError("migrate failed", node="pve-a")

    def broken_finish(*_args: Any, **_kwargs: Any) -> None:
        raise ConflictError("apply in progress")

    monkeypatch.setattr(svc, "_finish_gpu_apply", broken_finish)

    with pytest.raises(GpuApplyError, match="migrate failed"):
        _run(env, request)

    assert reload(env.session, request.id).apply_error == "migrate failed"


def test_lease_takeover_prevents_apply_result_write(env: Env) -> None:
    request = _applying(env)
    with operation_leases.lease(
        env.session, VMID, "spec_apply", owner="owner-a", ttl_seconds=60
    ):
        operation_leases.release(env.session, VMID, "spec_apply", "owner-a")
        assert operation_leases.acquire(
            env.session, VMID, "snapshot", "new-owner", 60
        )
        try:
            with pytest.raises(ConflictError):
                svc._finish_gpu_apply(
                    request.id,
                    env.owner.id,
                    VMID,
                    result=GpuApplyResult(
                        node="pve-a", gpus=[gpu(0, "gpu0")], changes=[], moved_from=None
                    ),
                )
            assert reload(env.session, request.id).applied_at is None
        finally:
            operation_leases.release(env.session, VMID, "snapshot", "new-owner")


def test_finish_apply_on_cancelled_request_does_not_overwrite_cancellation(
    env: Env,
) -> None:
    """申請已被作廢時，結果寫回必須失閉，不能把 cancelled 單改成 applied。"""
    gpu_change = _applying(env, status=SpecChangeRequestStatus.cancelled)
    cpu_change = _applying(env)
    cpu_change.change_type = svc.SpecChangeType.cpu
    cpu_change.status = SpecChangeRequestStatus.cancelled
    env.session.add(cpu_change)
    env.session.commit()

    with pytest.raises(ConflictError):
        svc._finish_gpu_apply(
            gpu_change.id,
            env.owner.id,
            VMID,
            result=GpuApplyResult(
                node="pve-a", gpus=[gpu(0, "gpu0")], changes=[], moved_from=None
            ),
        )
    with pytest.raises(ConflictError):
        svc._finish_apply(
            cpu_change.id, env.owner.id, VMID, changes=["CPU: 2 -> 4 cores"]
        )

    for request_id in (gpu_change.id, cpu_change.id):
        stored = reload(env.session, request_id)
        assert stored.status == SpecChangeRequestStatus.cancelled
        assert stored.applied_at is None
    assert audits(env.session, AuditAction.gpu_change) == []
    assert audits(env.session, AuditAction.spec_change_apply) == []


def test_finish_apply_logs_warning_at_warning_and_failure_at_error(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """套用成功但有警告記 WARNING、失敗記 ERROR，維運才能從 ERROR 篩到。"""
    with caplog.at_level("INFO", logger=svc.__name__):
        request = _applying(env, change_type=svc.SpecChangeType.cpu)
        svc._finish_apply(
            request.id,
            env.owner.id,
            VMID,
            changes=["CPU: 2 -> 4 cores"],
            warning="start failed",
        )
    assert any(
        record.levelname == "WARNING" and "warning: start failed" in record.getMessage()
        for record in caplog.records
    )

    caplog.clear()
    with caplog.at_level("INFO", logger=svc.__name__):
        failed = _applying(env, change_type=svc.SpecChangeType.cpu)
        svc._finish_apply(failed.id, env.owner.id, VMID, error="boom")
    assert any(
        record.levelname == "ERROR" and "Failed to apply" in record.getMessage()
        for record in caplog.records
    )


def test_invalid_gpu_result_propagates(env: Env) -> None:
    request = _applying(env)
    with pytest.raises(ValueError, match="exactly one"):
        svc._finish_gpu_apply(request.id, env.owner.id, VMID)


def test_lease_setup_error_propagates(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _applying(env)

    def broken_lease(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("lease setup failed")

    monkeypatch.setattr(svc.operation_lease_service, "lease", broken_lease)
    with pytest.raises(RuntimeError, match="lease setup failed"):
        svc._finish_gpu_apply(request.id, env.owner.id, VMID, error="boom")


def test_lease_renewal_error_propagates(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _applying(env)

    def broken_renew(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("lease renewal failed")

    monkeypatch.setattr(svc.operation_lease_service.lease_repo, "renew", broken_renew)
    with pytest.raises(RuntimeError, match="lease renewal failed"):
        svc._finish_gpu_apply(request.id, env.owner.id, VMID, error="boom")


@pytest.mark.parametrize("kind", ["gpu", "cpu"])
def test_result_renewal_operational_error_propagates(
    env: Env, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    request = _applying(
        env,
        change_type=(svc.SpecChangeType.gpu if kind == "gpu" else svc.SpecChangeType.cpu),
    )
    real_renew = svc.operation_lease_service.lease_repo.renew
    calls = 0

    def fail_first_renewal(*args: Any, **kwargs: Any):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("renewal failed", {}, Exception("db down"))
        return real_renew(*args, **kwargs)

    monkeypatch.setattr(
        svc.operation_lease_service.lease_repo, "renew", fail_first_renewal
    )
    with pytest.raises(OperationalError, match="renewal failed"):
        if kind == "gpu":
            svc._finish_gpu_apply(request.id, env.owner.id, VMID, error="boom")
        else:
            svc._finish_apply(request.id, env.owner.id, VMID, error="boom")


def test_operational_error_during_result_check_finalizes_apply(
    env: Env, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _applying(env)
    env.pve.statuses = ["stopped"]

    def fail_result_check(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("result check failed", {}, Exception("db down"))

    monkeypatch.setattr(svc, "_check_apply_result", fail_result_check)
    with pytest.raises(OperationalError, match="result check failed"):
        _run(env, request)

    stored = reload(env.session, request.id)
    assert stored.applied_at is None
    assert stored.apply_error == "OperationalError"


def test_trashed_gpu_apply_never_calls_pve(env: Env) -> None:
    request = _applying(env)
    _trash_machine(env)

    with pytest.raises(NotFoundError):
        _run(env, request)

    assert env.pve.calls == []
    assert reload(env.session, request.id).apply_error is not None


@pytest.mark.parametrize("initial_status", ["running", "stopped"])
def test_gpu_apply_rechecks_trash_before_pve_writes(
    env: Env,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    initial_status: str,
) -> None:
    request = _applying(env)
    env.pve.statuses = [initial_status, "stopped"]
    real_get_status = env.pve.get_status
    trashed = False

    def trash_then_get_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal trashed
        if not trashed:
            resource = env.session.get(Resource, VMID)
            resource.trashed_at = datetime.now(UTC)
            resource.trashed_by_id = env.admin.id
            env.session.add(resource)
            env.session.commit()
            trashed = True
        return real_get_status(*args, **kwargs)

    monkeypatch.setattr(env.pve, "get_status", trash_then_get_status)
    monkeypatch.setattr(svc, "_wait_until_stopped", lambda *args, **kwargs: True)

    with pytest.raises(NotFoundError):
        _run(env, request)

    assert not any(call.startswith("control:") for call in env.pve.calls)
    assert runner.calls == []
    assert reload(env.session, request.id).apply_error is not None


def test_finish_gpu_apply_logs_when_db_write_fails(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    request = _applying(env)

    def broken_write(*_args: Any, **_kwargs: Any) -> None:
        raise OperationalError("write failed", {}, Exception("db down"))

    monkeypatch.setattr(
        svc.spec_request_repo, "mark_spec_change_apply_failed", broken_write
    )
    svc._finish_gpu_apply(request.id, env.owner.id, VMID, error="boom")
    assert "Failed to record apply result" in caplog.text
