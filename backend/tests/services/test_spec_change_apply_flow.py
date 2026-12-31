"""Unit tests for the user-driven spec change apply flow (no DB / Proxmox).

Approval no longer writes to Proxmox. ``_run_apply`` is the background task
that decides whether a power cycle is needed (running QEMU + cores/memory),
shuts the machine down, applies, and starts it again. Everything that touches
the DB (``_finish_apply``) is stubbed out here.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.i18n import t
from app.exceptions import ProxmoxError, PveTaskFailedError
from app.infrastructure.proxmox import operations as proxmox_operations
from app.models import (
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
    UserRole,
)
from app.services.resource import operation_lease_service
from app.services.vm import spec_change_service as scs


@pytest.fixture(autouse=True)
def _background_database(monkeypatch: pytest.MonkeyPatch):
    """Provide an isolated DB for the real background prechecks and lease."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(scs, "_open_session", lambda: Session(engine))
    return engine


class FakeProxmox:
    """Records calls; ``statuses`` is consumed by successive get_status calls."""

    def __init__(self, statuses: list[str], *, fail_update: bool = False,
                 fail_start: bool = False) -> None:
        self._statuses = list(statuses)
        self.fail_update = fail_update
        self.fail_start = fail_start
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def get_status(self, node: str, vmid: int, rtype: str) -> dict:
        self.calls.append(("get_status", (node, vmid, rtype)))
        status = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        return {"status": status}

    def control(self, node: str, vmid: int, rtype: str, action: str) -> None:
        self.calls.append(("control", (node, vmid, rtype, action)))
        if action == "start" and self.fail_start:
            raise RuntimeError("start boom")

    def update_config(self, node: str, vmid: int, rtype: str, **params: Any) -> None:
        self.calls.append(("update_config", (node, vmid, rtype, params)))
        if self.fail_update:
            raise RuntimeError("update boom")

    def resize_disk(self, node: str, vmid: int, rtype: str, disk: str, size: str) -> None:
        self.calls.append(("resize_disk", (node, vmid, rtype, disk, size)))

    def find_resource(self, vmid: int) -> dict:
        return {"node": "pve1", "type": "qemu", "vmid": vmid}

    def actions(self) -> list[str]:
        return [
            f"{name}:{args[3]}" if name == "control" else name
            for name, args in self.calls
        ]


def _request(**overrides: Any) -> SimpleNamespace:
    defaults: dict[str, Any] = {
        "id": uuid.uuid4(),
        "vmid": 150,
        "requested_cpu": 4,
        "requested_memory": None,
        "requested_disk": None,
        "current_cpu": 2,
        "current_memory": 2048,
        "current_disk": 20,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture()
def finish_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_finish(request_id: uuid.UUID, user_id: uuid.UUID, vmid: int, **kw: Any) -> None:
        calls.append({"request_id": request_id, "vmid": vmid, **kw})

    monkeypatch.setattr(scs, "_finish_apply", fake_finish)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return calls


def _run(
    fake: FakeProxmox,
    req: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    rtype: str = "qemu",
) -> None:
    monkeypatch.setattr(scs, "proxmox_service", fake)
    with scs._open_session() as session:
        owner = session.exec(
            select(User).where(User.email == "owner@example.com")
        ).first()
        if owner is None:
            owner = User(
                email="owner@example.com", hashed_password="x", role=UserRole.student
            )
            session.add(owner)
            session.commit()
            session.refresh(owner)
        if session.get(Resource, req.vmid) is None:
            session.add(
                Resource(
                    vmid=req.vmid,
                    user_id=owner.id,
                    environment_type="Owned VM",
                    created_at=datetime.now(timezone.utc),
                )
            )
        started = getattr(req, "apply_started_at", None) or datetime.now(timezone.utc)
        db_request = session.get(SpecChangeRequest, req.id)
        if db_request is None:
            change_type = getattr(req, "change_type", SpecChangeType.cpu) or SpecChangeType.cpu
            db_request = SpecChangeRequest(
                id=req.id,
                vmid=req.vmid,
                resource_vmid=req.vmid,
                user_id=owner.id,
                change_type=change_type,
                reason="apply flow test",
                current_cpu=getattr(req, "current_cpu", None),
                requested_cpu=getattr(req, "requested_cpu", None),
                current_memory=getattr(req, "current_memory", None),
                requested_memory=getattr(req, "requested_memory", None),
                current_disk=getattr(req, "current_disk", None),
                requested_disk=getattr(req, "requested_disk", None),
                status=SpecChangeRequestStatus.approved,
                apply_started_at=started,
                created_at=datetime.now(timezone.utc),
            )
            session.add(db_request)
        session.commit()
        req.user_id = db_request.user_id
        req.apply_started_at = db_request.apply_started_at
        req.change_type = db_request.change_type
    scs._run_apply(
        req.id, req, {"node": "pve1", "type": rtype, "vmid": req.vmid}, req.user_id
    )


def _ensure_stopped_with_lease(node: str, vmid: int, rtype: str) -> None:
    with scs._open_session() as session:
        with operation_lease_service.lease(session, vmid, "test"):
            scs._ensure_stopped(node, vmid, rtype)


# ── needs_power_cycle ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("rtype", "running", "cpu", "mem", "disk", "expected"),
    [
        ("qemu", True, 4, None, None, True),
        ("qemu", True, None, 4096, None, True),
        ("qemu", True, None, None, 40, False),  # disk resize is online
        ("qemu", False, 4, None, None, False),  # already off
        ("lxc", True, 4, 4096, None, False),  # cgroup limits apply live
        ("lxc", True, None, None, 40, False),
    ],
)
def test_needs_power_cycle(rtype, running, cpu, mem, disk, expected) -> None:
    req = _request(requested_cpu=cpu, requested_memory=mem, requested_disk=disk)
    assert scs.needs_power_cycle(rtype, running, req) is expected


# ── _run_apply ────────────────────────────────────────────────────────────


def test_running_qemu_is_shut_down_applied_and_started(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProxmox(["running", "stopped"])
    req = _request()

    _run(fake, req, monkeypatch)

    assert fake.actions() == [
        "get_status",  # was_running?
        "control:shutdown",
        "get_status",  # stopped
        "update_config",
        "control:start",
    ]
    assert fake.calls[3][1][3] == {"cores": 4, "sockets": 1}
    assert finish_calls == [
        {
            "request_id": req.id,
            "vmid": 150,
            "changes": ["CPU: 2 -> 4 cores"],
            "warning": None,
            "power_cycled": True,
        }
    ]


def test_stopped_qemu_is_applied_without_power_actions(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProxmox(["stopped"])

    _run(fake, _request(), monkeypatch)

    assert fake.actions() == ["get_status", "update_config"]
    assert finish_calls[0]["power_cycled"] is False


def test_running_lxc_is_applied_live(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProxmox(["running"])

    _run(fake, _request(requested_memory=4096), monkeypatch, rtype="lxc")

    assert fake.actions() == ["get_status", "update_config"]
    assert fake.calls[1][1][3] == {"cores": 4, "memory": 4096}
    assert finish_calls[0]["power_cycled"] is False


def test_apply_failure_after_shutdown_restarts_machine_and_records_error(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProxmox(["running", "stopped"], fail_update=True)
    req = _request()

    with pytest.raises(ProxmoxError):
        _run(fake, req, monkeypatch)

    # 失敗時先查一次狀態（已停才開回），再送 start
    assert fake.actions()[-3:] == ["update_config", "get_status", "control:start"]
    assert len(finish_calls) == 1
    error = finish_calls[0]["error"]
    assert "update boom" in error
    assert "機器已重新開機" in error
    assert "changes" not in finish_calls[0]


def test_start_failure_after_apply_is_reported_as_warning(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProxmox(["running", "stopped"], fail_start=True)

    _run(fake, _request(), monkeypatch)

    assert finish_calls[0]["changes"] == ["CPU: 2 -> 4 cores"]
    assert "自動開機失敗" in finish_calls[0]["warning"]
    assert finish_calls[0]["power_cycled"] is True


def test_failed_restart_keeps_restart_pending_and_retry_starts_machine(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一次套用失敗、開機也失敗：待開機標記要留著，重試時機器已關也要開回來。"""
    fake = FakeProxmox(["running", "stopped"], fail_update=True, fail_start=True)
    req = _request()

    with pytest.raises(ProxmoxError):
        _run(fake, req, monkeypatch)

    # 關機前已把標記提交，失敗寫回（這裡是替身）也要帶「還待開機」
    with scs._open_session() as session:
        assert session.get(SpecChangeRequest, req.id).apply_restart_pending is True
    assert finish_calls[0]["restart_pending"] is True

    # 重試：機器已關（標記還在），套用成功後要開機，不只是寫入規格
    req.apply_restart_pending = True
    retry_fake = FakeProxmox(["stopped"])
    _run(retry_fake, req, monkeypatch)

    assert retry_fake.actions() == ["get_status", "update_config", "control:start"]
    assert finish_calls[-1]["power_cycled"] is True
    assert finish_calls[-1]["warning"] is None


def test_apply_database_error_text_stays_in_the_log(
    finish_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """套用時資料庫錯誤的原文只進 ERROR log，申請上只寫類別名稱。"""
    from sqlalchemy.exc import OperationalError

    class DbDownProxmox(FakeProxmox):
        def update_config(self, node: str, vmid: int, rtype: str, **params: Any) -> None:
            self.calls.append(("update_config", (node, vmid, rtype, params)))
            raise OperationalError(
                "SELECT * FROM resources WHERE vmid=%s",
                {},
                Exception("host=db.internal:5432 server closed the connection"),
            )

    fake = DbDownProxmox(["running", "stopped"])

    with caplog.at_level("ERROR", logger=scs.__name__), pytest.raises(OperationalError):
        _run(fake, _request(), monkeypatch)

    assert len(finish_calls) == 1
    error = finish_calls[0]["error"]
    assert error.startswith("OperationalError")
    assert "db.internal" not in error
    assert "SELECT" not in error
    assert "db.internal" in caplog.text
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_start_failure_with_database_error_logs_error_and_hides_sql(
    finish_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """套用成功但開不回來：ERROR 日誌要帶 traceback，警告只寫錯誤類別。"""
    from sqlalchemy.exc import OperationalError

    class StartDbDownProxmox(FakeProxmox):
        def control(self, node: str, vmid: int, rtype: str, action: str) -> None:
            self.calls.append(("control", (node, vmid, rtype, action)))
            if action == "start":
                raise OperationalError(
                    "UPDATE operation_leases SET ...",
                    {},
                    Exception("host=db.internal:5432 server closed the connection"),
                )

    fake = StartDbDownProxmox(["running", "stopped"])

    with caplog.at_level("ERROR", logger=scs.__name__):
        _run(fake, _request(), monkeypatch)

    assert finish_calls[0]["changes"] == ["CPU: 2 -> 4 cores"]
    warning = finish_calls[0]["warning"]
    assert "OperationalError" in warning
    assert "db.internal" not in warning
    assert "Failed to start VMID" in caplog.text
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_graceful_shutdown_timeout_falls_back_to_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # never reports stopped during the graceful window, stopped after "stop"
    class StubbornProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            super().control(node, vmid, rtype, action)
            if action == "stop":
                self._statuses = ["stopped"]

    fake = StubbornProxmox(["running"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    _ensure_stopped_with_lease("pve1", 150, "qemu")

    control_actions = [a for a in fake.actions() if a.startswith("control:")]
    assert control_actions == ["control:shutdown", "control:stop"]


def test_unstoppable_machine_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProxmox(["running"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with pytest.raises(ProxmoxError):
        _ensure_stopped_with_lease("pve1", 150, "qemu")


def test_shutdown_task_failed_falls_back_to_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 租約內 control("shutdown") 等任務：任務以非 OK 結束時要先查狀態，
    # 還沒停就改用強制 stop，而不是直接失敗。
    class TaskFailedProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            if action == "shutdown":
                self.calls.append(("control", (node, vmid, rtype, action)))
                raise PveTaskFailedError("powerdown task failed")
            super().control(node, vmid, rtype, action)
            if action == "stop":
                self._statuses = ["stopped"]

    fake = TaskFailedProxmox(["running"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    _ensure_stopped_with_lease("pve1", 150, "qemu")

    control_actions = [a for a in fake.actions() if a.startswith("control:")]
    assert control_actions == ["control:shutdown", "control:stop"]


def test_shutdown_task_failed_but_already_stopped_skips_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TaskFailedStoppedProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            if action == "shutdown":
                self.calls.append(("control", (node, vmid, rtype, action)))
                self._statuses = ["stopped"]
                raise PveTaskFailedError("powerdown task failed")
            super().control(node, vmid, rtype, action)

    fake = TaskFailedStoppedProxmox(["running"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    _ensure_stopped_with_lease("pve1", 150, "qemu")

    assert fake.actions() == ["control:shutdown", "get_status"]


def test_shutdown_task_timeout_waits_without_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 租約內 control("shutdown") 等任務逾時時，任務可能還在跑：
    # 只再輪詢等它停下，不送強制 stop；停下就正常結束。
    class TimeoutProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            if action == "shutdown":
                self.calls.append(("control", (node, vmid, rtype, action)))
                raise TimeoutError("shutdown task wait timed out")
            super().control(node, vmid, rtype, action)

    fake = TimeoutProxmox(["running", "stopped"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    _ensure_stopped_with_lease("pve1", 150, "qemu")

    control_actions = [a for a in fake.actions() if a.startswith("control:")]
    assert control_actions == ["control:shutdown"]


def test_shutdown_task_timeout_still_running_raises_without_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 等待逾時後還沒停下：拋錯讓套用失敗，不送強制 stop
    # （任務可能還在跑，強制斷電會和它搶著改電源狀態）。
    class TimeoutProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            if action == "shutdown":
                self.calls.append(("control", (node, vmid, rtype, action)))
                raise TimeoutError("shutdown task wait timed out")
            super().control(node, vmid, rtype, action)

    fake = TimeoutProxmox(["running"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with pytest.raises(ProxmoxError):
        _ensure_stopped_with_lease("pve1", 150, "qemu")

    control_actions = [a for a in fake.actions() if a.startswith("control:")]
    assert control_actions == ["control:shutdown"]


def test_shutdown_task_timeout_with_unresolved_task_reports_unresolved_and_keeps_restart_pending(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 關機任務等待逾時、機器已停下但任務仍未解決：不能回傳成功讓後續
    # 寫入被租約擋下，要說明原因、保留待開機標記，且不接上矛盾的
    # 「作業正在進行中，請手動開機」。
    def blocking_task_status_timeout(*args: Any, **kwargs: Any) -> dict:
        raise TimeoutError("shutdown task wait timed out")

    class UnresolvedShutdownProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            self.calls.append(("control", (node, vmid, rtype, action)))
            if action == "shutdown":
                with proxmox_operations._task_submission(node, action=action):
                    proxmox_operations._wait_for_task(
                        node,
                        "UPID:pve1:1:2:3:qmshutdown:150:u:",
                        always=True,
                    )

    fake = UnresolvedShutdownProxmox(["running", "stopped"])
    monkeypatch.setattr(
        proxmox_operations, "basic_blocking_task_status", blocking_task_status_timeout
    )
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    req = _request()

    with pytest.raises(ProxmoxError) as excinfo:
        _run(fake, req, monkeypatch)

    expected = t("spec_change.shutdown_task_unresolved", vmid=150)
    assert str(excinfo.value) == expected
    assert "update_config" not in fake.actions()
    assert "control:stop" not in fake.actions()
    assert "control:start" not in fake.actions()
    assert len(finish_calls) == 1
    assert finish_calls[0]["error"] == expected
    assert finish_calls[0]["restart_pending"] is True
    with scs._open_session() as session:
        assert session.get(SpecChangeRequest, req.id).apply_restart_pending is True


def test_status_checks_failing_throughout_reports_unknown_not_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 狀態端點持續失敗、控制指令可用：最後要說狀態查不到並帶出原因，
    # 不是誤報「關不掉」。
    class StatusDownProxmox(FakeProxmox):
        def get_status(self, node, vmid, rtype):
            self.calls.append(("get_status", (node, vmid, rtype)))
            raise RuntimeError("status endpoint 500")

    fake = StatusDownProxmox(["running"])
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with caplog.at_level("WARNING", logger=scs.__name__), pytest.raises(
        ProxmoxError
    ) as excinfo:
        _ensure_stopped_with_lease("pve1", 150, "qemu")

    assert "status endpoint 500" in str(excinfo.value)
    assert "control:stop" in fake.actions()
    assert any(
        record.levelname == "ERROR" and "status endpoint 500" in record.getMessage()
        for record in caplog.records
    )


def test_transient_status_error_then_running_reports_timeout_not_unknown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 強制 stop 後第一次狀態查詢失敗、之後都明確回報 running：
    # 最後一次查詢的結果是「還在執行」，不能誤報狀態查不到。
    class TransientStatusProxmox(FakeProxmox):
        def __init__(self) -> None:
            super().__init__(["running"])
            self._stop_seen = False
            self._raised_after_stop = False

        def control(self, node, vmid, rtype, action):
            super().control(node, vmid, rtype, action)
            if action == "stop":
                self._stop_seen = True

        def get_status(self, node, vmid, rtype):
            self.calls.append(("get_status", (node, vmid, rtype)))
            if self._stop_seen and not self._raised_after_stop:
                self._raised_after_stop = True
                raise RuntimeError("status endpoint 500")
            return {"status": "running"}

    fake = TransientStatusProxmox()
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scs, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    with caplog.at_level("WARNING", logger=scs.__name__), pytest.raises(
        ProxmoxError
    ) as excinfo:
        _ensure_stopped_with_lease("pve1", 150, "qemu")

    assert str(excinfo.value) == t("spec_change.stop_timeout", vmid=150)
    assert "control:stop" in fake.actions()
    assert not any(
        record.levelname == "ERROR"
        and "Status checks kept failing" in record.getMessage()
        for record in caplog.records
    )


def test_apply_restarts_when_ensure_stopped_raises_after_shutdown(
    finish_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # shutdown 已送出但 _ensure_stopped 拋錯（例如狀態查詢持續失敗）：
    # 失敗路徑仍要查狀態並開回來。
    class ShutdownBoomProxmox(FakeProxmox):
        def control(self, node, vmid, rtype, action):
            if action == "shutdown":
                self.calls.append(("control", (node, vmid, rtype, action)))
                raise RuntimeError("shutdown boom")
            super().control(node, vmid, rtype, action)

    fake = ShutdownBoomProxmox(["running", "stopped"])
    req = _request()

    with pytest.raises(RuntimeError, match="shutdown boom"):
        _run(fake, req, monkeypatch)

    assert fake.actions()[-2:] == ["get_status", "control:start"]
    assert len(finish_calls) == 1
    assert "shutdown boom" in finish_calls[0]["error"]


# ── _apply_status ─────────────────────────────────────────────────────────


def _row(status: SpecChangeRequestStatus, **overrides: Any) -> SimpleNamespace:
    defaults: dict[str, Any] = {
        "id": uuid.uuid4(),
        "status": status,
        "applied_at": None,
        "apply_error": None,
        "apply_started_at": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_apply_status_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    approved = SpecChangeRequestStatus.approved

    assert scs._apply_status(_row(SpecChangeRequestStatus.pending)) is None
    assert scs._apply_status(_row(approved)) == "ready"
    assert scs._apply_status(_row(approved, applied_at=now)) == "applied"
    assert scs._apply_status(_row(approved, apply_error="boom")) == "failed"
    # applied wins over a leftover warning in apply_error
    assert scs._apply_status(_row(approved, applied_at=now, apply_error="warn")) == "applied"

    monkeypatch.setattr(scs.background_tasks, "is_active", lambda _tid: True)
    assert scs._apply_status(_row(approved, apply_started_at=now)) == "applying"
    monkeypatch.setattr(scs.background_tasks, "is_active", lambda _tid: False)
    assert scs._apply_status(_row(approved, apply_started_at=now)) == "interrupted"


# ── _apply_spec_changes：balloon ──────────────────────────────────────────


class _ConfigFakeProxmox:
    """只回 get_config / 收 update_config 的替身，給 _apply_spec_changes 直接測。"""

    def __init__(
        self, config: dict[str, Any], *, config_error: Exception | None = None
    ) -> None:
        self._config = dict(config)
        self._config_error = config_error
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def get_config(
        self, node: str, vmid: int, rtype: str, *, current: bool = False
    ) -> dict[str, Any]:
        self.calls.append(("get_config", (node, vmid, rtype)))
        if self._config_error is not None:
            raise self._config_error
        return dict(self._config)

    def update_config(self, node: str, vmid: int, rtype: str, **params: Any) -> None:
        self.calls.append(("update_config", (node, vmid, rtype, params)))

    def update_params(self) -> dict[str, Any]:
        for name, args in self.calls:
            if name == "update_config":
                return args[3]
        raise AssertionError("update_config was not called")


def _apply_direct(
    monkeypatch: pytest.MonkeyPatch,
    fake: _ConfigFakeProxmox,
    *,
    rtype: str = "qemu",
    requested_cpu: int | None = None,
    requested_memory: int | None = None,
) -> list[str]:
    monkeypatch.setattr(scs, "proxmox_service", fake)
    monkeypatch.setattr(scs, "_assert_apply_lease", lambda _vmid: None)
    # balloon 判斷在 provisioning_service 裡，它讀的是自己的
    # proxmox_service，兩個模組的替身要指向同一支假物件。
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(provisioning_service, "proxmox_service", fake)
    request = SimpleNamespace(
        vmid=150,
        requested_cpu=requested_cpu,
        requested_memory=requested_memory,
        requested_disk=None,
        current_cpu=2,
        current_memory=4096,
        current_disk=20,
    )
    return scs._apply_spec_changes(
        db_request=request,
        resource_info={"node": "pve1", "type": rtype, "vmid": 150},
    )


def test_memory_shrink_lowers_balloon_in_same_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 現況 balloon 大於新 memory 時，同一筆 update_config 要一併把
    # balloon 降到新 memory，否則 PVE 會拒絕整筆設定。
    fake = _ConfigFakeProxmox({"balloon": 4096})
    changes = _apply_direct(monkeypatch, fake, requested_memory=2048)

    assert fake.update_params() == {"memory": 2048, "balloon": 2048}
    assert [name for name, _ in fake.calls] == ["get_config", "update_config"]
    assert fake.calls[0][1] == ("pve1", 150, "qemu")
    assert changes == ["Memory: 4096 -> 2048MB"]


@pytest.mark.parametrize(
    "config",
    [
        {"balloon": 1024},  # balloon 不高於新 memory，不用動
        {"balloon": 2048},  # 等於新 memory，也不動
        {},  # 沒設 balloon
    ],
)
def test_memory_change_without_balloon_overhang(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    fake = _ConfigFakeProxmox(config)
    _apply_direct(monkeypatch, fake, requested_memory=2048)

    assert fake.update_params() == {"memory": 2048}


def test_lxc_memory_change_does_not_read_balloon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # LXC 沒有 balloon：不讀設定、不帶這個鍵。
    fake = _ConfigFakeProxmox({"balloon": 4096})
    _apply_direct(monkeypatch, fake, rtype="lxc", requested_memory=2048)

    assert fake.update_params() == {"memory": 2048}
    assert all(name != "get_config" for name, _ in fake.calls)


def test_cpu_only_change_does_not_read_balloon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _ConfigFakeProxmox({"balloon": 4096})
    _apply_direct(monkeypatch, fake, requested_cpu=4)

    assert fake.update_params() == {"cores": 4, "sockets": 1}
    assert all(name != "get_config" for name, _ in fake.calls)


def test_balloon_config_read_failure_blocks_memory_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 讀不到現況設定時不能吞掉例外照寫 memory：balloon 可能還在，
    # 整筆設定一樣會被 PVE 拒絕，而且要讓套用失敗而不是假裝成功。
    fake = _ConfigFakeProxmox({}, config_error=ProxmoxError("config unavailable"))

    with pytest.raises(ProxmoxError):
        _apply_direct(monkeypatch, fake, requested_memory=2048)

    assert all(name != "update_config" for name, _ in fake.calls)
