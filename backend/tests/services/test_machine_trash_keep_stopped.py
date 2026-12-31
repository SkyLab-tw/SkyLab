"""``keep_trashed_machines_stopped`` 的逐台等待上限（不需資料庫）。"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.resource import machine_trash


class _FakeSession:
    def __init__(self, rows: list) -> None:
        self.rows = rows

    def exec(self, _statement: Any) -> Any:
        return SimpleNamespace(all=lambda: self.rows)

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _patch(monkeypatch, *, control) -> list[float]:
    ceilings: list[float] = []

    @contextmanager
    def ceiling(seconds: float):
        ceilings.append(seconds)
        yield

    trashed_at = datetime.now(UTC) - timedelta(days=1)
    monkeypatch.setattr(
        machine_trash,
        "Session",
        lambda engine: _FakeSession([(132, trashed_at)]),
    )
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: {132: {"node": "pve1", "type": "qemu", "status": "running"}},
    )
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )
    monkeypatch.setattr(
        machine_trash.proxmox_service, "task_wait_ceiling", ceiling
    )
    monkeypatch.setattr(machine_trash.proxmox_service, "control", control)
    monkeypatch.setattr(
        machine_trash.resource_repo,
        "is_resource_trashed",
        lambda **kw: True,
    )
    monkeypatch.setattr(
        machine_trash.operation_lease_service,
        "lease",
        lambda *a, **k: nullcontext(),
    )
    monkeypatch.setattr(
        machine_trash.operation_lease_service,
        "ensure_current_owner",
        lambda *a, **k: None,
    )
    return ceilings


def test_keep_stopped_bounds_the_stop_wait(monkeypatch) -> None:
    """強制停止只等短時間：上限包住 control，等逾時不記錯誤、留給下一輪。"""
    controls: list[tuple] = []

    def slow_stop(node: str, vmid: int, rtype: str, action: str) -> None:
        controls.append((node, vmid, rtype, action))
        raise TimeoutError("PVE task did not finish")

    ceilings = _patch(monkeypatch, control=slow_stop)

    machine_trash.keep_trashed_machines_stopped()

    assert controls == [("pve1", 132, "qemu", "stop")]
    assert ceilings == [machine_trash.TRASH_STOP_WAIT_SECONDS]
    assert machine_trash.TRASH_STOP_WAIT_SECONDS <= 10.0


def test_keep_stopped_stops_a_running_trashed_machine(monkeypatch) -> None:
    controls: list[tuple] = []
    ceilings = _patch(
        monkeypatch,
        control=lambda node, vmid, rtype, action: controls.append(
            (node, vmid, rtype, action)
        ),
    )

    machine_trash.keep_trashed_machines_stopped()

    assert controls == [("pve1", 132, "qemu", "stop")]
    assert ceilings == [machine_trash.TRASH_STOP_WAIT_SECONDS]


def test_keep_stopped_does_not_touch_a_restored_machine(monkeypatch) -> None:
    """送停之前重查：已還原的機器不送 stop，也不需要等待上限。"""
    controls: list[tuple] = []
    ceilings = _patch(
        monkeypatch,
        control=lambda node, vmid, rtype, action: controls.append(
            (node, vmid, rtype, action)
        ),
    )
    monkeypatch.setattr(
        machine_trash.resource_repo,
        "is_resource_trashed",
        lambda **kw: False,
    )

    machine_trash.keep_trashed_machines_stopped()

    assert controls == []
    assert ceilings == []


def test_keep_stopped_skips_when_nothing_is_trashed(monkeypatch) -> None:
    monkeypatch.setattr(
        machine_trash, "Session", lambda engine: _FakeSession([])
    )
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: (_ for _ in ()).throw(AssertionError("empty bin must not touch PVE")),
    )

    machine_trash.keep_trashed_machines_stopped()


def _patch_stopped(monkeypatch, *, control, sync_result=True):
    """把 132 設成已停下來，並記錄 sync_onboot 呼叫。"""
    ceilings = _patch(monkeypatch, control=control)
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: {132: {"node": "pve1", "type": "qemu", "status": "stopped"}},
    )
    sync_calls: list[tuple] = []

    def _sync(node, vmid, rtype, action):
        sync_calls.append((node, vmid, rtype, action))
        return sync_result

    monkeypatch.setattr(machine_trash.proxmox_service, "sync_onboot", _sync)
    return ceilings, sync_calls


def test_keep_stopped_syncs_onboot_once_for_pending_stopped_machine(
    monkeypatch,
) -> None:
    """逾時留下的機器停下來後只補一次 onboot=0，補完移除記號。"""
    monkeypatch.setattr(machine_trash, "_onboot_zero_pending", {132})
    controls: list[tuple] = []
    _ceilings, sync_calls = _patch_stopped(
        monkeypatch,
        control=lambda node, vmid, rtype, action: controls.append(
            (node, vmid, rtype, action)
        ),
    )

    machine_trash.keep_trashed_machines_stopped()

    assert sync_calls == [("pve1", 132, "qemu", "stop")]
    assert controls == []
    assert machine_trash._onboot_zero_pending == set()

    # 再跑一輪：沒有待補記號時不重寫
    machine_trash.keep_trashed_machines_stopped()
    assert sync_calls == [("pve1", 132, "qemu", "stop")]


def test_keep_stopped_does_not_sync_onboot_for_stopped_machine_without_pending(
    monkeypatch,
) -> None:
    """沒有逾時記號的已停機器不重寫 onboot。"""
    monkeypatch.setattr(machine_trash, "_onboot_zero_pending", set())
    _ceilings, sync_calls = _patch_stopped(
        monkeypatch, control=lambda *args: (_ for _ in ()).throw(AssertionError("no control"))
    )

    machine_trash.keep_trashed_machines_stopped()

    assert sync_calls == []


def test_keep_stopped_keeps_pending_when_onboot_sync_fails(
    monkeypatch, caplog
) -> None:
    """sync_onboot 回 False 記 ERROR，保留記號下一輪再補。"""
    import logging

    monkeypatch.setattr(machine_trash, "_onboot_zero_pending", {132})
    _ceilings, sync_calls = _patch_stopped(
        monkeypatch, control=lambda *args: None, sync_result=False
    )

    with caplog.at_level(logging.ERROR, logger=machine_trash.logger.name):
        machine_trash.keep_trashed_machines_stopped()

    assert sync_calls == [("pve1", 132, "qemu", "stop")]
    assert machine_trash._onboot_zero_pending == {132}
    assert "onboot=0 not written" in caplog.text


def test_keep_stopped_stop_timeout_waits_for_next_round_to_sync_onboot(
    monkeypatch,
) -> None:
    """stop 逾時先記待補，下一輪看到已停下來時補寫 onboot=0。"""
    monkeypatch.setattr(machine_trash, "_onboot_zero_pending", set())

    def slow_stop(node: str, vmid: int, rtype: str, action: str) -> None:
        raise TimeoutError("PVE task did not finish")

    _patch(monkeypatch, control=slow_stop)
    machine_trash.keep_trashed_machines_stopped()
    assert machine_trash._onboot_zero_pending == {132}

    sync_calls: list[tuple] = []
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: {132: {"node": "pve1", "type": "qemu", "status": "stopped"}},
    )
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: sync_calls.append(
            (node, vmid, rtype, action)
        )
        or True,
    )
    machine_trash.keep_trashed_machines_stopped()
    assert sync_calls == [("pve1", 132, "qemu", "stop")]
    assert machine_trash._onboot_zero_pending == set()


class _FakeTrashSession:
    def add(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def commit(self) -> None:
        pass


def _patch_move_to_trash(monkeypatch, *, sync_result, control):
    """把 move_to_trash 的資料庫與 PVE 依賴換成替身，記錄呼叫順序。"""
    import uuid

    events: list[tuple] = []
    ceilings: list[float] = []

    @contextmanager
    def ceiling(seconds: float):
        ceilings.append(seconds)
        yield

    def _sync(node, vmid, rtype, action):
        events.append(("sync_onboot", node, vmid, rtype, action))
        return sync_result

    def _control(node, vmid, rtype, action, **_kw):
        events.append(("control", node, vmid, rtype, action))
        return control(node, vmid, rtype, action)

    monkeypatch.setattr(machine_trash, "_onboot_zero_pending", set())
    monkeypatch.setattr(
        machine_trash.resource_service,
        "mark_linked_request_consumed",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        machine_trash, "mark_trashed", lambda resource, **_kw: None
    )
    monkeypatch.setattr(machine_trash.audit_service, "log_action", lambda **_kw: None)
    monkeypatch.setattr(
        machine_trash.operation_lease_service,
        "lease",
        lambda *a, **k: nullcontext(),
    )
    monkeypatch.setattr(
        machine_trash.operation_lease_service,
        "ensure_current_owner",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(machine_trash.proxmox_service, "task_wait_ceiling", ceiling)
    monkeypatch.setattr(machine_trash.proxmox_service, "sync_onboot", _sync)
    monkeypatch.setattr(machine_trash.proxmox_service, "control", _control)
    return events, ceilings, uuid


def _move_to_trash_running(uuid) -> None:
    machine_trash.move_to_trash(
        session=_FakeTrashSession(),
        resource=SimpleNamespace(vmid=132, trash_snapshot=None),
        resource_info={"node": "pve1", "type": "qemu", "status": "running"},
        actor_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
    )


def test_move_to_trash_writes_onboot_zero_before_a_timed_out_shutdown(
    monkeypatch,
) -> None:
    """關機逾時時 onboot 已先寫成 0：送關機前先寫，不留待補記號。"""

    def slow_shutdown(node, vmid, rtype, action):
        raise TimeoutError("PVE task did not finish")

    events, ceilings, uuid = _patch_move_to_trash(
        monkeypatch, sync_result=True, control=slow_shutdown
    )

    _move_to_trash_running(uuid)

    assert events == [
        ("sync_onboot", "pve1", 132, "qemu", "shutdown"),
        ("control", "pve1", 132, "qemu", "shutdown"),
    ]
    assert ceilings == [machine_trash.TRASH_SHUTDOWN_WAIT_SECONDS]
    assert machine_trash._onboot_zero_pending == set()


def test_move_to_trash_keeps_pending_when_the_pre_write_fails(monkeypatch) -> None:
    """先寫失敗時關機逾時仍留待補記號，停下來後由排程補寫。"""

    def slow_shutdown(node, vmid, rtype, action):
        raise TimeoutError("PVE task did not finish")

    _events, _ceilings, uuid = _patch_move_to_trash(
        monkeypatch, sync_result=False, control=slow_shutdown
    )

    _move_to_trash_running(uuid)

    assert machine_trash._onboot_zero_pending == {132}


def test_move_to_trash_does_not_mark_pending_when_pre_write_succeeded(
    monkeypatch,
) -> None:
    """先寫成功、任務結束後再寫失敗時 onboot 已是 0，不留待補記號。"""
    _events, _ceilings, uuid = _patch_move_to_trash(
        monkeypatch, sync_result=True, control=lambda *args: False
    )

    _move_to_trash_running(uuid)

    assert machine_trash._onboot_zero_pending == set()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
