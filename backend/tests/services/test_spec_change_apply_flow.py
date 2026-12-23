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

from app.exceptions import ProxmoxError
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
    assert fake.calls[3][1][3] == {"cores": 4}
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

    assert fake.actions()[-2:] == ["update_config", "control:start"]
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
