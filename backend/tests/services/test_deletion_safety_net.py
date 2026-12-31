"""Regression tests for the deletion-request scheduler safety net.

Covers two zombie scenarios fixed in ``process_pending_deletions``:
- a tick failure used to leave the row stuck in ``running`` forever (later
  ticks only query ``pending``), which also blocks new deletion requests for
  the same vmid;
- a server restart mid-deletion leaves ``running`` rows nobody re-picks —
  the tick now recovers stale running rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.models import DeletionRequest, DeletionRequestStatus
from app.services.resource import deletion_service


def _request(
    *,
    status: DeletionRequestStatus,
    started_at: datetime | None = None,
) -> DeletionRequest:
    return DeletionRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        vmid=150,
        name="ct-150",
        node="pve1",
        resource_type="lxc",
        status=status,
        created_at=datetime.now(timezone.utc),
        started_at=started_at,
    )


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _FakeSession:
    """Returns queued query results in order; records mutations."""

    def __init__(self, results: list[list[Any]], get_map: dict[Any, Any]) -> None:
        self._results = list(results)
        self._get_map = get_map
        self.rolled_back = 0
        self.committed = 0
        self.added: list[Any] = []

    def exec(self, stmt: Any) -> _FakeResult:
        return _FakeResult(self._results.pop(0))

    def get(self, model: Any, key: Any) -> Any:
        return self._get_map.get(key)

    def rollback(self) -> None:
        self.rolled_back += 1

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.committed += 1


def test_tick_failure_finalizes_request_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request(status=DeletionRequestStatus.pending)
    session = _FakeSession(results=[[req], []], get_map={req.id: req})

    def exploding_execute(s: Any, r: DeletionRequest) -> None:
        # mimic the real flow: pending → running, then the deletion blows up
        r.status = DeletionRequestStatus.running
        raise RuntimeError("proxmox down")

    monkeypatch.setattr(deletion_service, "_execute_deletion", exploding_execute)

    deletion_service.process_pending_deletions(session)  # must not raise

    assert req.status == DeletionRequestStatus.failed
    assert "proxmox down" in (req.error_message or "")
    assert req.completed_at is not None
    assert session.rolled_back == 1
    assert session.committed == 1


def _stale_tick_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    started_at: datetime,
    lease_expires_at: datetime | None = None,
) -> tuple[Any, DeletionRequest, list[dict[str, Any]]]:
    """真 SQLite：放一張 running 單（與可選的未到期 delete 租約）。

    只換掉 PVE 邊界（即時狀態查詢與實際刪除），查詢的 30 分鐘門檻、
    租約檢查與接手更新都走正式碼。
    """
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine

    import app.models  # noqa: F401  (create_all 要看得到全部的表)
    from app.models import ResourceOperationLease, User
    from app.services.proxmox import proxmox_service

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    owner = User(email="owner@example.com", hashed_password="x")
    session.add(owner)
    session.commit()
    session.refresh(owner)

    req = _request(
        status=DeletionRequestStatus.running,
        started_at=started_at,
    )
    req.user_id = owner.id
    session.add(req)
    if lease_expires_at is not None:
        session.add(
            ResourceOperationLease(
                vmid=req.vmid,
                operation="delete",
                owner="delete:other-worker",
                expires_at=lease_expires_at,
                pending_tasks="[]",
            )
        )
    session.commit()
    session.refresh(req)

    monkeypatch.setattr(
        deletion_service.peer_rule_cleanup, "settle_released_ips", lambda _s: None
    )
    monkeypatch.setattr(
        proxmox_service,
        "get_status",
        lambda _node, _vmid, _rtype: {"status": "stopped"},
    )
    deleted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda **kw: deleted.append(kw),
    )
    return session, req, deleted


def test_stale_running_request_is_recovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    session, req, deleted = _stale_tick_harness(
        monkeypatch, started_at=now - timedelta(hours=2)
    )

    deletion_service.process_pending_deletions(session)

    assert len(deleted) == 1
    assert deleted[0]["vmid"] == req.vmid
    assert req.status == DeletionRequestStatus.completed
    assert req.completed_at is not None


def test_stale_running_request_with_unexpired_lease_is_left_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 殭屍單超過 30 分鐘，但別人的 delete 租約還有效：tick 不接手、
    # 不刪、不標 failed，留著 running 等租約到期後下一輪再接。
    now = datetime.now(timezone.utc)
    session, req, deleted = _stale_tick_harness(
        monkeypatch,
        started_at=now - timedelta(hours=2),
        lease_expires_at=now + timedelta(hours=2),
    )

    deletion_service.process_pending_deletions(session)

    assert deleted == []
    assert req.status == DeletionRequestStatus.running
    assert req.completed_at is None


def test_recent_running_request_is_not_taken_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 還沒滿 30 分鐘的 running 單可能還在執行，不撈、不刪。
    now = datetime.now(timezone.utc)
    session, req, deleted = _stale_tick_harness(
        monkeypatch, started_at=now - timedelta(minutes=10)
    )

    deletion_service.process_pending_deletions(session)

    assert deleted == []
    assert req.status == DeletionRequestStatus.running
    assert req.completed_at is None


def test_successful_tick_does_not_touch_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request(status=DeletionRequestStatus.pending)
    session = _FakeSession(results=[[req], []], get_map={req.id: req})

    monkeypatch.setattr(
        deletion_service, "_execute_deletion", lambda s, r: None
    )

    deletion_service.process_pending_deletions(session)

    assert req.status == DeletionRequestStatus.pending  # untouched by the wrapper
    assert session.rolled_back == 0
    assert session.committed == 0
