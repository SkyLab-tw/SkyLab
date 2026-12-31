# ruff: noqa: F811  (pytest fixtures 從另一個測試檔借來)
"""排程迴圈執行刪除時不能久等，也不能把別人還在刪的當成中斷。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine
from sqlmodel import Session

from app.infrastructure.proxmox import operations
from app.models import DeletionRequest, DeletionRequestStatus, User
from app.services.resource import deletion_service
from app.services.resource import operation_lease_service as leases
from tests.test_resource_operation_lease_recovery import (  # noqa: F401
    NODE,
    VMID,
    FakePve,
    _acquire,
    _deletion_status,
    _FakeClock,
    _fence,
    _insert_lease,
    _register,
    clock,
    empty_database,
    engine,
    pve,
    queued_deletion,
)

pytestmark = pytest.mark.real_operation_lease

OTHER_VMID = VMID + 1


def _process(engine: Engine) -> None:
    with Session(engine) as session:
        deletion_service.process_pending_deletions(session)


def _mark_running(engine: Engine, request_id: uuid.UUID, minutes_ago: int) -> None:
    with Session(engine) as session:
        request = session.get(DeletionRequest, request_id)
        assert request is not None
        request.status = DeletionRequestStatus.running
        request.started_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        session.add(request)
        session.commit()


def _queue_another(engine: Engine, pve: FakePve) -> uuid.UUID:
    """第二台機器的刪除單，排在 ``queued_deletion`` 後面。"""
    pve.add_guest(OTHER_VMID, "other-vm")
    with Session(engine) as session:
        user = User(email="other@example.com", hashed_password="x")
        session.add(user)
        session.commit()
        user_id = user.id
    _register(engine, OTHER_VMID, user_id)
    with Session(engine) as session:
        request = DeletionRequest(
            user_id=user_id,
            vmid=OTHER_VMID,
            resource_vmid=OTHER_VMID,
            name="other-vm",
            node=NODE,
            resource_type="qemu",
            created_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        session.add(request)
        session.commit()
        return request.id


def _during_the_first_deletion(
    pve: FakePve, monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> None:
    submit = pve.submit

    def submit_and_act(kind: str, target: int, *args: object) -> str:
        if kind == "destroy" and target == VMID:
            action()
        return submit(kind, target, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(pve, "submit", submit_and_act)


def test_scheduled_deletion_waits_at_most_five_minutes(
    engine: Engine, pve: FakePve, clock: _FakeClock, queued_deletion: uuid.UUID
) -> None:
    """排程的工作逐一執行：等這台的時候，建機、關機、反挖礦全都停著。"""
    pve.hold.add("destroy")
    clock.on_tick = lambda _elapsed: None
    _process(engine)

    assert clock.now - 1000.0 <= 310
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.failed
    # 放手不等於放行：PVE 還在刪，刪完才能再動這個 VMID
    assert _acquire(engine) is False
    pve.finish_all()
    assert _acquire(engine) is True


def test_worker_still_waits_for_a_long_deletion(
    engine: Engine, pve: FakePve, clock: _FakeClock, queued_deletion: uuid.UUID
) -> None:
    """上限只限制排程：排程跑過之後，worker 在同一個行程裡照樣等得到底。"""
    _process(engine)
    request_id = _queue_another(engine, pve)
    pve.hold.add("destroy")
    clock.now = 1000.0
    clock.on_tick = lambda elapsed: pve.finish_all() if elapsed >= 900 else None
    deletion_service.process_one_request(request_id, max_retries=0)
    assert _deletion_status(engine, request_id) == DeletionRequestStatus.completed


def test_running_deletion_that_still_holds_its_lease_is_not_rerun(
    engine: Engine, pve: FakePve, queued_deletion: uuid.UUID
) -> None:
    """跑超過 30 分鐘、但還在跑：重跑會撞上它的租約，把進行中的單標成失敗。"""
    _mark_running(engine, queued_deletion, minutes_ago=40)
    with Session(engine) as session:
        assert leases.acquire(session, VMID, "delete", "worker", 7800) is True
    _process(engine)
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.running
    assert pve.called("destroy") == []

    # 執行它的行程不在了：這時才接手
    with Session(engine) as session:
        leases.release(session, VMID, "delete", "worker")
    _process(engine)
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.completed
    assert VMID not in pve.guests


def test_deletion_pve_is_still_running_is_not_rerun(
    engine: Engine, pve: FakePve, queued_deletion: uuid.UUID
) -> None:
    """行程被砍、租約也過期了，但 PVE 還在刪。"""
    _mark_running(engine, queued_deletion, minutes_ago=200)
    pve.hold.add("destroy")
    upid = pve.submit("destroy", VMID, lambda: pve.guests.pop(VMID))
    _insert_lease(
        engine,
        [_fence(task_id=upid, unknown=False, operation="delete", context_active=True)],
        expired_for=leases.CONTEXT_GRACE_SECONDS + 1,
    )
    with Session(engine) as session:
        row = session.get(leases.ResourceOperationLease, VMID)
        assert row is not None
        row.operation = "delete"
        session.add(row)
        session.commit()

    _process(engine)
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.running
    assert len(pve.called("destroy")) == 1


@pytest.mark.parametrize("still_leased", [True, False], ids=["working", "retry-pause"])
def test_deletion_a_worker_claimed_meanwhile_is_left_to_it(
    engine: Engine,
    pve: FakePve,
    queued_deletion: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    still_leased: bool,
) -> None:
    """排程一次讀出兩張待處理的單，處理第一張時 worker 認領了第二張。"""
    other = _queue_another(engine, pve)

    def worker_claims_the_other() -> None:
        _mark_running(engine, other, minutes_ago=0)
        if still_leased:
            with Session(engine) as session:
                assert leases.acquire(session, OTHER_VMID, "delete", "worker", 7800)

    _during_the_first_deletion(pve, monkeypatch, worker_claims_the_other)
    _process(engine)
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.completed
    assert _deletion_status(engine, other) == DeletionRequestStatus.running
    assert OTHER_VMID in pve.guests


def test_conflict_exhaustion_returns_to_pending_then_tick_deletes(
    engine: Engine,
    pve: FakePve,
    clock: _FakeClock,
    queued_deletion: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """圍欄還沒結清時 worker 三次都撞到租約：單退回 pending，下一輪 tick 刪掉。"""
    pve.hold.add("qmstop")
    clock.on_tick = lambda _elapsed: None
    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, VMID, "resource_control"):
                with operations.task_wait_ceiling(10):
                    operations.control(NODE, VMID, "qemu", "stop")
    # 停機任務逾時放手，圍欄留在租約列上
    assert _acquire(engine) is False

    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    deletion_service.process_one_request(queued_deletion)

    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.pending

    pve.finish_all()
    _process(engine)
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.completed
    assert VMID not in pve.guests


def test_release_claim_to_pending_ignores_a_taken_over_request(
    engine: Engine, queued_deletion: uuid.UUID
) -> None:
    """started_at 已被別人接手時，退回動作不改那張單；對上自己的值才退回。"""
    _mark_running(engine, queued_deletion, minutes_ago=5)
    with Session(engine) as session:
        request = session.get(DeletionRequest, queued_deletion)
        assert request is not None
        own_started_at = request.started_at
        assert own_started_at is not None
        assert (
            deletion_service._release_claim_to_pending(
                session, request, own_started_at + timedelta(minutes=1)
            )
            is False
        )
        assert request.status == DeletionRequestStatus.running
        assert request.started_at == own_started_at
        assert (
            deletion_service._release_claim_to_pending(session, request, own_started_at)
            is True
        )
        assert request.status == DeletionRequestStatus.pending
        assert request.started_at is None


def _queue_blocked(
    engine: Engine, pve: FakePve, vmid: int, *, created_seconds_ago: int
) -> uuid.UUID:
    """一張排在前面、租約被別人占住的 pending 刪除單。"""
    pve.add_guest(vmid, f"blocked-{vmid}")
    with Session(engine) as session:
        user = User(email=f"blocked-{vmid}@example.com", hashed_password="x")
        session.add(user)
        session.commit()
        user_id = user.id
    _register(engine, vmid, user_id)
    with Session(engine) as session:
        request = DeletionRequest(
            user_id=user_id,
            vmid=vmid,
            resource_vmid=vmid,
            name=f"blocked-{vmid}",
            node=NODE,
            resource_type="qemu",
            created_at=datetime.now(UTC) - timedelta(seconds=created_seconds_ago),
        )
        session.add(request)
        session.commit()
        request_id = request.id
    with Session(engine) as session:
        assert leases.acquire(session, vmid, "delete", "worker", 7800)
    return request_id


def test_tick_skips_held_pending_and_still_reaches_later_pending(
    engine: Engine, pve: FakePve, queued_deletion: uuid.UUID
) -> None:
    """排在前面的 pending 被租約占用時不認領，後面的可執行單仍要輪得到。"""
    # queued_deletion 是最早的單，先拿掉它讓被占用的六張排在最前面
    with Session(engine) as session:
        request = session.get(DeletionRequest, queued_deletion)
        assert request is not None
        request.created_at = datetime.now(UTC) + timedelta(seconds=60)
        session.add(request)
        session.commit()
    blocked = [
        _queue_blocked(engine, pve, VMID + 10 + index, created_seconds_ago=600 - index)
        for index in range(6)
    ]
    other = _queue_another(engine, pve)

    _process(engine)

    for request_id in blocked:
        assert _deletion_status(engine, request_id) == DeletionRequestStatus.pending
    assert _deletion_status(engine, other) == DeletionRequestStatus.completed
    assert OTHER_VMID not in pve.guests
