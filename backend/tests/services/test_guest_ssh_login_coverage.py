"""Coverage tests for app.services.resource.guest_ssh_login (agent wait / thread paths)."""

from __future__ import annotations

import importlib.util
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import requests
from proxmoxer.core import ResourceException

from app.services.resource import guest_ssh_login as svc


def _fresh_module() -> ModuleType:
    """Load an independent copy of the module.

    tests/conftest.py replaces ``_run_qemu`` on the imported module with a no-op;
    a fresh copy (same source file, so coverage still counts it) keeps the real
    implementation without undoing the global fixture.
    """
    spec = importlib.util.find_spec("app.services.resource.guest_ssh_login")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_wait_for_agent_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(svc.guest, "ping_qemu_agent", lambda _n, _v: False)
    assert svc._wait_for_agent("pve1", 400, 12.0) is False
    assert len(clock.sleeps) == 3


def test_wait_for_agent_retries_transient_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次 ping 逾時、第二次回 True：等待不應因暫時錯誤就結束。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    calls: list[int] = []

    def ping(_n: str, _v: int) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.Timeout("timed out")
        return True

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)

    assert svc._wait_for_agent("pve1", 400, 12.0) is True
    assert len(calls) == 2
    assert clock.sleeps == [svc._QEMU_POLL_SECONDS]


def test_wait_for_agent_forbidden_stops_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """403 是權限問題，重試沒用：第一次就往外拋，不等滿期限。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    calls: list[int] = []

    def ping(_n: str, _v: int) -> bool:
        calls.append(1)
        raise ResourceException(403, "Forbidden", "Permission denied")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)

    with pytest.raises(ResourceException):
        svc._wait_for_agent("pve1", 400, 12.0)
    assert len(calls) == 1
    assert clock.sleeps == []


def test_wait_for_agent_raises_last_transient_error_on_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """期限到了最後一次仍是連線錯誤時拋出例外，不回 False 當成 agent 沒起來。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)

    def ping(_n: str, _v: int) -> bool:
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)

    with pytest.raises(requests.exceptions.Timeout):
        svc._wait_for_agent("pve1", 400, 12.0)
    assert clock.sleeps


def test_enable_retries_transient_ping_then_sets_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待途中 ping 逾時一次，之後回應時仍要執行 SSH 登入設定。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(
        svc.proxmox_ops, "get_config", lambda *_a: {"agent": "enabled=1"}
    )
    calls: list[int] = []

    def ping(_n: str, _v: int) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.Timeout("timed out")
        return True

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)
    monkeypatch.setattr(svc.guest, "get_osinfo_qemu", lambda _n, _v: {"id": "ubuntu"})
    executed: list[Any] = []
    monkeypatch.setattr(
        svc.guest,
        "exec_qemu",
        lambda *_a, **_k: (executed.append(1), (0, "", ""))[1],
    )

    assert svc.enable_qemu_ssh_login("pve1", 400) is True
    assert len(calls) == 2
    assert len(executed) == 1


def test_enable_skips_when_agent_never_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        svc.proxmox_ops, "get_config", lambda *_a: {"agent": "enabled=1"}
    )
    monkeypatch.setattr(svc, "_wait_for_agent", lambda _n, _v, _t: False)
    executed: list[Any] = []
    monkeypatch.setattr(svc.guest, "exec_qemu", lambda *a, **k: executed.append(a))
    assert svc.enable_qemu_ssh_login("pve1", 400) is False
    assert executed == []


def test_enable_reports_non_zero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc.proxmox_ops, "get_config", lambda *_a: {"agent": "1"})
    monkeypatch.setattr(svc, "_wait_for_agent", lambda _n, _v, _t: True)
    monkeypatch.setattr(svc.guest, "get_osinfo_qemu", lambda _n, _v: None)
    monkeypatch.setattr(
        svc.guest,
        "exec_qemu",
        lambda *_a, **_k: (1, "", "guest-exec is disabled\n"),
    )
    assert svc.enable_qemu_ssh_login("pve1", 400) is False


def test_run_qemu_success_clears_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _fresh_module()
    seen: list[tuple[str, int]] = []
    monkeypatch.setattr(
        mod, "enable_qemu_ssh_login", lambda n, v: seen.append((n, v)) or True
    )
    mod._pending.add(("pve1", 402))
    mod._run_qemu("pve1", 402)
    assert seen == [("pve1", 402)]
    assert mod._pending == set()


def test_schedule_thread_start_failure_releases_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenThread:
        def __init__(self, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(svc, "threading", SimpleNamespace(Thread=_BrokenThread))
    svc._pending.clear()
    svc.schedule_after_start("pve1", 404, "qemu")
    assert svc._pending == set()
