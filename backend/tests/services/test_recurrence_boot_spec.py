"""Regression tests for the scheduled-boot ``_BootSpec`` snapshot path.

``process_scheduled_boot`` snapshots VMRequest fields into plain ``_BootSpec``
values while the session is open, because commits inside
``_filter_due_for_boot`` expire the ORM objects (DetachedInstanceError after
the session closes). ``_boot_one`` therefore consumes only plain values.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.services.scheduling import recurrence_scheduler as rs


class _FakeProxmox:
    def __init__(self) -> None:
        self.control_calls: list[tuple[str, int, str, str]] = []
        self.ceiling_calls: list[float] = []
        # 機器在 PVE 上實際所在的節點（find_resource 回報的）
        self.location = "pve1"
        self.find_error: Exception | None = None

    @contextmanager
    def task_wait_ceiling(self, seconds: float):
        self.ceiling_calls.append(seconds)
        yield

    def find_resource(self, vmid: int) -> dict[str, Any]:
        if self.find_error is not None:
            raise self.find_error
        return {"vmid": vmid, "node": self.location, "type": "qemu"}

    def control(self, node: str, vmid: int, rtype: str, action: str) -> None:
        self.control_calls.append((node, vmid, rtype, action))


class _FakeSessionCtx:
    """Stand-in for ``Session(engine)`` used as a context manager."""

    def __enter__(self) -> _FakeSessionCtx:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _spec(**overrides: Any) -> rs._BootSpec:
    defaults: dict[str, Any] = {
        "request_id": uuid4(),
        "vmid": 150,
        "node": "pve1",
        "window_end": datetime.now(UTC) + timedelta(hours=1),
        "resource_type": "qemu",
    }
    defaults.update(overrides)
    return rs._BootSpec(**defaults)


@pytest.fixture()
def fake_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    proxmox = _FakeProxmox()
    auto_stops: list[dict[str, Any]] = []

    def fake_set_auto_stop(
        *, session: Any, vmid: int, auto_stop_at: Any, auto_stop_reason: Any
    ) -> None:
        auto_stops.append(
            {"vmid": vmid, "at": auto_stop_at, "reason": auto_stop_reason}
        )

    monkeypatch.setattr(rs, "proxmox_service", proxmox)
    monkeypatch.setattr(rs, "Session", lambda engine: _FakeSessionCtx())
    monkeypatch.setattr(rs.resource_repo, "set_auto_stop", fake_set_auto_stop)
    return {"proxmox": proxmox, "auto_stops": auto_stops}


def test_boot_one_starts_vm_and_sets_grace_stop(fake_env: dict[str, Any]) -> None:
    window_end = datetime.now(UTC) + timedelta(hours=2)
    grace = timedelta(minutes=30)
    spec = _spec(window_end=window_end)

    rs._boot_one(spec=spec, grace=grace)

    assert fake_env["proxmox"].control_calls == [("pve1", 150, "qemu", "start")]
    assert fake_env["auto_stops"] == [
        {"vmid": 150, "at": window_end + grace, "reason": "window_grace"}
    ]


def test_boot_one_bounds_the_power_wait(fake_env: dict[str, Any]) -> None:
    """排程開機只等上限秒數就放手，一台慢機器不擋住整輪排程。"""
    rs._boot_one(spec=_spec(), grace=timedelta(minutes=30))

    assert fake_env["proxmox"].ceiling_calls == [rs.SCHEDULED_POWER_WAIT_SECONDS]


def test_boot_one_lxc_syncs_platform_key(
    fake_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.resource import resource_service

    sync_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_platform_key",
        lambda **kwargs: sync_calls.append(kwargs) or True,
    )

    rs._boot_one(
        spec=_spec(resource_type="lxc"),
        grace=timedelta(minutes=30),
    )

    assert fake_env["proxmox"].control_calls == [("pve1", 150, "lxc", "start")]
    assert len(sync_calls) == 1
    assert sync_calls[0]["node"] == "pve1"
    assert sync_calls[0]["vmid"] == 150
    assert "session" in sync_calls[0]


def test_boot_one_uses_actual_node_when_recorded_one_is_stale(
    fake_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """顯卡調整把機器搬到別的節點後，申請單上的節點過時：在實際節點開機並記 WARNING。"""
    from app.services.resource import resource_service

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_platform_key",
        lambda **kwargs: calls.append(("key", kwargs["node"])) or True,
    )
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_login_password",
        lambda **kwargs: calls.append(("password", kwargs["node"])),
    )
    fake_env["proxmox"].location = "pve2"

    with caplog.at_level("WARNING", logger=rs.__name__):
        rs._boot_one(spec=_spec(resource_type="lxc"), grace=timedelta(minutes=30))

    assert fake_env["proxmox"].control_calls == [("pve2", 150, "lxc", "start")]
    assert calls == [("key", "pve2"), ("password", "pve2")]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "pve1" in warnings[0] and "pve2" in warnings[0] and "150" in warnings[0]


def test_boot_one_same_node_does_not_warn(
    fake_env: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger=rs.__name__):
        rs._boot_one(spec=_spec(), grace=timedelta(minutes=30))

    assert fake_env["proxmox"].control_calls == [("pve1", 150, "qemu", "start")]
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_boot_one_lookup_failure_propagates(fake_env: dict[str, Any]) -> None:
    """查不到機器在哪：例外往上拋（呼叫端逐台記錄），不用舊節點硬開。"""
    fake_env["proxmox"].find_error = RuntimeError("cluster unreachable")

    with pytest.raises(RuntimeError):
        rs._boot_one(spec=_spec(), grace=timedelta(minutes=30))

    assert fake_env["proxmox"].control_calls == []
    assert fake_env["auto_stops"] == []


def test_boot_one_without_node_does_nothing(fake_env: dict[str, Any]) -> None:
    rs._boot_one(spec=_spec(node=None), grace=timedelta(minutes=30))

    assert fake_env["proxmox"].control_calls == []
    assert fake_env["auto_stops"] == []


def test_boot_one_without_window_end_skips_auto_stop(
    fake_env: dict[str, Any],
) -> None:
    rs._boot_one(spec=_spec(window_end=None), grace=timedelta(minutes=30))

    assert fake_env["proxmox"].control_calls == [("pve1", 150, "qemu", "start")]
    assert fake_env["auto_stops"] == []


def test_boot_spec_is_plain_data() -> None:
    """The snapshot must not hold ORM state — frozen dataclass of plain values."""
    spec = _spec()
    with pytest.raises(AttributeError):  # frozen
        spec.vmid = 999  # type: ignore[misc]


def test_scheduled_boot_query_skips_consumed_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已消耗的單留著舊 vmid；PVE 重用 VMID 後不能照它的時段開別人的機器。"""
    statements: list[Any] = []

    class _Result:
        def all(self) -> list:
            return []

    class _ScopedSession(_FakeSessionCtx):
        def exec(self, statement: Any) -> _Result:
            statements.append(statement)
            return _Result()

    monkeypatch.setattr(rs, "Session", lambda engine: _ScopedSession())
    from app.services.scheduling.recurrence import _DEFAULT_POLICY

    monkeypatch.setattr(rs, "get_schedule_policy", lambda *, session: _DEFAULT_POLICY)
    monkeypatch.setattr(rs, "_batch_boot_specs", lambda **_kwargs: [])

    rs.process_scheduled_boot()

    sql = str(statements[0])
    assert "vm_requests.status =" in sql
    assert "vm_requests.provisioning_status !=" in sql
