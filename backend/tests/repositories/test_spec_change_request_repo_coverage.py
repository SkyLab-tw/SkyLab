"""app.repositories.spec_change_request 的分支覆蓋（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models import Resource, SpecChangeRequestStatus
from app.repositories import spec_change_request as repo


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _create(session: Session, *, vmid: int = 101, user_id=None, commit=True):
    return repo.create_spec_change_request(
        session=session,
        user_id=user_id or uuid.uuid4(),
        vmid=vmid,
        change_type="cpu",
        reason="need more",
        current_cpu=1,
        requested_cpu=2,
        commit=commit,
    )


def test_cancel_open_requests_commit_and_flush(session: Session) -> None:
    _create(session, vmid=200)
    assert (
        repo.cancel_open_spec_change_requests_for_vmid(
            session=session, vmid=200, comment="gone", commit=False
        )
        == 1
    )
    assert repo.get_open_spec_change_request_by_vmid(session=session, vmid=200) is None
    _create(session, vmid=201)
    assert (
        repo.cancel_open_spec_change_requests_for_vmid(
            session=session, vmid=201, comment="gone"
        )
        == 1
    )
    # 沒有處理中的申請時不寫入
    assert (
        repo.cancel_open_spec_change_requests_for_vmid(
            session=session, vmid=201, comment="gone"
        )
        == 0
    )


def test_cancel_in_flight_cancels_applying_request(session: Session) -> None:
    # 套用鎖定期內的申請預設保留（轉移擁有者時不打斷套用），但機器真的
    # 刪除或轉成範本時要連它一起作廢，否則殘單會擋住拿到同一個 VMID 的新機器。
    applying = repo.create_spec_change_request(
        session=session,
        user_id=uuid.uuid4(),
        vmid=202,
        change_type="cpu",
        reason="need more",
        current_cpu=1,
        requested_cpu=2,
        status=SpecChangeRequestStatus.approved,
    )
    applying.apply_started_at = datetime.now(timezone.utc)
    applying.apply_error = None
    session.add(applying)
    session.commit()

    assert (
        repo.cancel_open_spec_change_requests_for_vmid(
            session=session, vmid=202, comment="gone"
        )
        == 0
    )
    session.refresh(applying)
    assert applying.status == SpecChangeRequestStatus.approved

    assert (
        repo.cancel_open_spec_change_requests_for_vmid(
            session=session, vmid=202, comment="gone", cancel_in_flight=True
        )
        == 1
    )
    session.refresh(applying)
    assert applying.status == SpecChangeRequestStatus.cancelled
    assert repo.get_open_spec_change_request_by_vmid(session=session, vmid=202) is None


def test_list_by_user_and_all_with_filters(session: Session) -> None:
    user_id = uuid.uuid4()
    first = _create(session, vmid=300, user_id=user_id)
    _create(session, vmid=301, user_id=user_id)
    _create(session, vmid=302)

    rows, count = repo.get_spec_change_requests_by_user(
        session=session, user_id=user_id
    )
    assert count == 2
    assert {r.vmid for r in rows} == {300, 301}

    repo.update_spec_change_request_status(
        session=session,
        request_id=first.id,
        status="approved",
        reviewer_id=uuid.uuid4(),
    )

    rows, count = repo.get_all_spec_change_requests(session=session)
    assert count == 3
    rows, count = repo.get_all_spec_change_requests(session=session, status="approved")
    assert count == 1 and rows[0].id == first.id
    rows, count = repo.get_all_spec_change_requests(
        session=session, status=SpecChangeRequestStatus.pending, vmid=302
    )
    assert count == 1 and rows[0].vmid == 302


def test_update_status_and_specs_flush_and_missing(session: Session) -> None:
    req = _create(session)
    updated = repo.update_spec_change_request_status(
        session=session,
        request_id=req.id,
        status=SpecChangeRequestStatus.rejected,
        reviewer_id=uuid.uuid4(),
        review_comment="no",
        commit=False,
    )
    assert updated.status == SpecChangeRequestStatus.rejected
    with pytest.raises(ValueError):
        repo.update_spec_change_request_status(
            session=session,
            request_id=uuid.uuid4(),
            status="approved",
            reviewer_id=uuid.uuid4(),
        )

    specs = repo.update_spec_change_current_specs(
        session=session,
        request_id=req.id,
        current_cpu=4,
        current_memory=2048,
        current_disk=20,
    )
    assert specs.current_cpu == 4
    specs = repo.update_spec_change_current_specs(
        session=session,
        request_id=req.id,
        current_cpu=8,
        current_memory=None,
        current_disk=None,
        commit=False,
    )
    assert specs.current_cpu == 8
    with pytest.raises(ValueError):
        repo.update_spec_change_current_specs(
            session=session,
            request_id=uuid.uuid4(),
            current_cpu=1,
            current_memory=1,
            current_disk=1,
        )


def test_apply_lifecycle_commit_flush_and_missing(session: Session) -> None:
    req = _create(session)
    for commit in (True, False):
        started = repo.mark_spec_change_apply_started(
            session=session, request_id=req.id, commit=commit
        )
        assert started.apply_started_at is not None
        assert started.apply_error is None

        failed = repo.mark_spec_change_apply_failed(
            session=session, request_id=req.id, error="x" * 3000, commit=commit
        )
        assert len(failed.apply_error) == 2000

        applied = repo.mark_spec_change_applied(
            session=session, request_id=req.id, warning="boot failed", commit=commit
        )
        assert applied.applied_at is not None
        assert applied.apply_error == "boot failed"

    missing = uuid.uuid4()
    with pytest.raises(ValueError):
        repo.mark_spec_change_apply_started(session=session, request_id=missing)
    with pytest.raises(ValueError):
        repo.mark_spec_change_applied(session=session, request_id=missing)
    with pytest.raises(ValueError):
        repo.mark_spec_change_apply_failed(
            session=session, request_id=missing, error="e"
        )


def test_apply_restart_pending_lifecycle(session: Session) -> None:
    """待開機標記：失敗保留給重試、已開回來或套用完成時清掉。"""
    req = _create(session)
    assert req.apply_restart_pending is False

    marked = repo.set_spec_change_apply_restart_pending(
        session=session, request_id=req.id, pending=True
    )
    assert marked.apply_restart_pending is True

    # 失敗但未給 restart_pending 時保留現值
    failed = repo.mark_spec_change_apply_failed(
        session=session, request_id=req.id, error="boom"
    )
    assert failed.apply_restart_pending is True

    # 失敗後已開回來：傳 False 清掉
    failed = repo.mark_spec_change_apply_failed(
        session=session, request_id=req.id, error="boom", restart_pending=False
    )
    assert failed.apply_restart_pending is False

    repo.set_spec_change_apply_restart_pending(
        session=session, request_id=req.id, pending=True
    )
    applied = repo.mark_spec_change_applied(
        session=session, request_id=req.id, warning="start failed"
    )
    assert applied.apply_restart_pending is False

    with pytest.raises(ValueError):
        repo.set_spec_change_apply_restart_pending(
            session=session, request_id=uuid.uuid4(), pending=True
        )


def test_cancel_open_requests_clears_restart_pending(session: Session) -> None:
    req = _create(session, vmid=210)
    repo.set_spec_change_apply_restart_pending(
        session=session, request_id=req.id, pending=True
    )
    assert (
        repo.cancel_open_spec_change_requests_for_vmid(
            session=session, vmid=210, comment="gone"
        )
        == 1
    )
    session.refresh(req)
    assert req.status == SpecChangeRequestStatus.cancelled
    assert req.apply_restart_pending is False


def test_for_update_reloads_stale_identity_map_entry() -> None:
    """加鎖重讀要看到別的交易已 commit 的新狀態。

    回歸：_leased_cancel 先無鎖載入申請單，管理員核准 commit 後，
    cancel 以 for_update 重讀卻拿到 identity map 裡的舊物件（仍是
    pending），於是把已核准的單寫成 cancelled。
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as first:
        created = _create(first, vmid=400)
        request_id = created.id
        # 先無鎖載入一次，identity map 裡留著 pending 的舊物件
        assert (
            repo.get_spec_change_request_by_id(
                session=first, request_id=request_id
            ).status
            == SpecChangeRequestStatus.pending
        )
        with Session(engine) as second:
            other = repo.get_spec_change_request_by_id(
                session=second, request_id=request_id
            )
            assert other is not None
            other.status = SpecChangeRequestStatus.approved
            other.applied_at = datetime.now(timezone.utc)
            second.add(other)
            second.commit()

        refreshed = repo.get_spec_change_request_by_id(
            session=first, request_id=request_id, for_update=True
        )
        assert refreshed is not None
        assert refreshed.status == SpecChangeRequestStatus.approved
        assert refreshed.applied_at is not None


def test_get_open_ignores_orphaned_request_with_reused_vmid(
    session: Session,
) -> None:
    """resource_vmid 為 NULL 的舊單不擋拿到同一個 VMID 的新機器。

    回歸：get_open 只比對 vmid 快照，機器刪除／轉範本後留下的處理中
    申請會讓新擁有者送申請時得到 409。
    """
    orphan = _create(session, vmid=500)
    assert orphan.resource_vmid is None
    assert repo.get_open_spec_change_request_by_vmid(session=session, vmid=500) is None

    session.add(
        Resource(
            vmid=500,
            user_id=uuid.uuid4(),
            environment_type="vm",
            created_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    live = _create(session, vmid=500)
    assert live.resource_vmid == 500
    found = repo.get_open_spec_change_request_by_vmid(session=session, vmid=500)
    assert found is not None and found.id == live.id
