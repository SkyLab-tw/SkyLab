"""記憶體版 operation lease 替身的圍欄規則測試。

不標 ``real_operation_lease``：conftest 的 autouse fixture 會用記憶體
實作替換 repository，假 session（非 Session）走的就是那份實作。這裡驗證
它和真正的 repository 一樣：過期列只有 pending_tasks 為 "[]" 時才能接手，
同一擁有者重取保留圍欄，release 只刪圍欄為空的列。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from app.repositories import resource_operation_lease as lease_repo


def _now() -> datetime:
    return datetime.now(UTC)


def _acquire(session, vmid, operation, owner, ttl_seconds=60):
    now = _now()
    return lease_repo.acquire(
        session,
        vmid=vmid,
        operation=operation,
        owner=owner,
        expires_at=now + timedelta(seconds=ttl_seconds),
        now=now,
    )


def test_expired_lease_with_pending_tasks_cannot_be_taken_over() -> None:
    session = object()
    assert _acquire(session, 150, "snapshot", "old-owner") is True
    lease = lease_repo.get_lease(session, 150)
    assert lease is not None
    lease.pending_tasks = json.dumps([{"task_id": "UPID:old"}])
    lease.expires_at = _now() - timedelta(seconds=1)

    assert _acquire(session, 150, "gpu_apply", "new-owner") is False
    still = lease_repo.get_lease(session, 150)
    assert still is not None
    assert still.owner == "old-owner"
    assert still.pending_tasks != "[]"


def test_expired_lease_with_empty_pending_tasks_can_be_taken_over() -> None:
    session = object()
    assert _acquire(session, 150, "snapshot", "old-owner") is True
    lease = lease_repo.get_lease(session, 150)
    assert lease is not None
    lease.expires_at = _now() - timedelta(seconds=1)

    assert _acquire(session, 150, "gpu_apply", "new-owner") is True
    taken = lease_repo.get_lease(session, 150)
    assert taken is not None
    assert taken.owner == "new-owner"
    assert taken.pending_tasks == "[]"


def test_same_owner_reacquire_preserves_pending_tasks() -> None:
    session = object()
    assert _acquire(session, 150, "snapshot", "owner-a") is True
    lease = lease_repo.get_lease(session, 150)
    assert lease is not None
    lease.pending_tasks = json.dumps([{"task_id": "UPID:running"}])
    first_expiry = lease.expires_at

    assert _acquire(session, 150, "snapshot", "owner-a", ttl_seconds=600) is True
    renewed = lease_repo.get_lease(session, 150)
    assert renewed is not None
    assert renewed.pending_tasks == json.dumps([{"task_id": "UPID:running"}])
    assert renewed.expires_at > first_expiry


def test_release_keeps_lease_with_pending_tasks() -> None:
    session = object()
    assert _acquire(session, 150, "snapshot", "owner-a") is True
    lease = lease_repo.get_lease(session, 150)
    assert lease is not None
    lease.pending_tasks = json.dumps([{"task_id": "UPID:running"}])

    lease_repo.release(session, vmid=150, operation="snapshot", owner="owner-a")
    assert lease_repo.get_lease(session, 150) is not None

    lease = lease_repo.get_lease(session, 150)
    assert lease is not None
    lease.pending_tasks = "[]"
    lease_repo.release(session, vmid=150, operation="snapshot", owner="owner-a")
    assert lease_repo.get_lease(session, 150) is None
