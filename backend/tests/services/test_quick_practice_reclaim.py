"""還在建立中的快速練習被結束／回收時，不能留下沒人回收的機器。"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    IpAllocation,
    QuickPracticeSession,
    Resource,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.services import quick_practice
from tests.services.test_quick_practice_service import _session_graph


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _unprovisioned_session(
    db: Session, *, provisioning_status: VMProvisioningStatus, started_minutes_ago: int = 1
) -> tuple[QuickPracticeSession, list[VMRequest]]:
    practice, requests = _session_graph(db)
    # _session_graph 會建好兩台「已完成」的機器，這裡改成還沒 clone 完的樣子
    for allocation in db.exec(select(IpAllocation)).all():
        db.delete(allocation)
    for index, request in enumerate(requests):
        request.vmid = None
        request.actual_node = None
        request.provisioning_status = provisioning_status
        request.provisioning_started_at = datetime.now(UTC) - timedelta(
            minutes=started_minutes_ago
        )
        db.add(request)
        db.add(
            IpAllocation(
                ip_address=f"10.20.0.{50 + index}",
                purpose="quick_practice",
                reservation_key=quick_practice._ip_reservation_key(
                    practice.id, f"node{index}"
                ),
            )
        )
    db.commit()
    return practice, requests


def _reservations(db: Session, practice_id: uuid.UUID) -> list[IpAllocation]:
    prefix = quick_practice._ip_reservation_prefix(practice_id)
    return [
        row
        for row in db.exec(select(IpAllocation)).all()
        if (row.reservation_key or "").startswith(prefix)
    ]


def test_ending_while_cloning_keeps_session_reclaiming_and_ips_reserved(
    db: Session,
) -> None:
    practice, requests = _unprovisioned_session(
        db, provisioning_status=VMProvisioningStatus.running
    )
    student_id = practice.user_id

    ended = quick_practice.end_session(
        db, user=SimpleNamespace(id=student_id), practice_id=practice.id
    )

    assert ended.status == "reclaiming"
    assert ended.reclaimed_at is None
    assert len(_reservations(db, practice.id)) == 2
    for request in requests:
        db.refresh(request)
        # 正在 clone 的不能取消（會變成孤兒），等建好再走刪除
        assert request.status == VMRequestStatus.approved


def test_ending_before_clone_starts_cancels_the_requests(db: Session) -> None:
    practice, requests = _unprovisioned_session(
        db, provisioning_status=VMProvisioningStatus.pending
    )

    ended = quick_practice.end_session(
        db, user=SimpleNamespace(id=practice.user_id), practice_id=practice.id
    )

    assert ended.status == "reclaimed"
    assert ended.reclaimed_at is not None
    assert _reservations(db, practice.id) == []
    for request in requests:
        db.refresh(request)
        assert request.status == VMRequestStatus.cancelled


def test_stale_running_clone_does_not_block_reclaim_forever(db: Session) -> None:
    practice, requests = _unprovisioned_session(
        db,
        provisioning_status=VMProvisioningStatus.running,
        started_minutes_ago=24 * 60,
    )

    ended = quick_practice.end_session(
        db, user=SimpleNamespace(id=practice.user_id), practice_id=practice.id
    )

    assert ended.status == "reclaimed"
    for request in requests:
        db.refresh(request)
        assert request.status == VMRequestStatus.cancelled


def test_failed_machine_without_vmid_counts_as_done(db: Session) -> None:
    practice, requests = _unprovisioned_session(
        db, provisioning_status=VMProvisioningStatus.failed
    )

    ended = quick_practice.end_session(
        db, user=SimpleNamespace(id=practice.user_id), practice_id=practice.id
    )

    assert ended.status == "reclaimed"


def test_lifecycle_deletes_the_machine_once_its_clone_lands(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    practice, requests = _unprovisioned_session(
        db, provisioning_status=VMProvisioningStatus.running
    )
    practice_id = practice.id
    quick_practice.end_session(
        db, user=SimpleNamespace(id=practice.user_id), practice_id=practice_id
    )

    # worker 把 clone 做完：vmid、completed 與 Resource 同一筆交易寫入
    for index, request in enumerate(requests):
        db.refresh(request)
        request.vmid = 9300 + index
        request.provisioning_status = VMProvisioningStatus.completed
        db.add(request)
        db.add(
            Resource(
                vmid=request.vmid,
                request_id=request.id,
                user_id=request.user_id,
                environment_type="快速練習",
                created_at=datetime.now(UTC),
            )
        )
    db.commit()

    from app.services.proxmox import proxmox_service
    from app.services.resource import deletion_service

    monkeypatch.setattr("app.core.db.engine", db.get_bind())
    monkeypatch.setattr(
        deletion_service, "list_active_for_vmids", lambda **_kwargs: {}
    )
    monkeypatch.setattr(
        proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "qemu"},
    )
    deleted: list[int] = []
    monkeypatch.setattr(
        deletion_service,
        "create_deletion_request",
        lambda **kwargs: deleted.append(kwargs["vmid"]) or SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda *, session, req: None
    )

    quick_practice.process_lifecycle()

    assert sorted(deleted) == [9300, 9301]
    db.expire_all()
    refreshed = db.get(QuickPracticeSession, practice_id)
    assert refreshed is not None
    assert refreshed.status == "reclaiming"
    assert refreshed.reclaimed_at is None


def test_ending_a_practice_reclaims_a_machine_sitting_in_the_recycle_bin(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """練習的機器先被刪到資源回收桶、之後才結束練習：系統回收照樣把它收走。

    結束練習是系統刪除，不進回收桶；漏掉回收桶裡那台的話，練習算回收完了，
    機器卻還佔著 PVE 與 IP。
    """
    practice, requests = _session_graph(db)
    for request in requests:
        db.add(
            Resource(
                vmid=request.vmid,
                request_id=request.id,
                user_id=request.user_id,
                environment_type="快速練習",
                created_at=datetime.now(UTC),
            )
        )
    db.commit()
    binned = db.get(Resource, requests[0].vmid)
    binned.trashed_at = datetime.now(UTC)
    binned.trashed_by_id = practice.user_id
    db.add(binned)
    db.commit()
    practice_id, binned_vmid = practice.id, binned.vmid
    vmids = sorted(request.vmid for request in requests)
    # 下一個請求：回收桶裡那台已經讀不到了
    db.expunge_all()
    assert db.get(Resource, binned_vmid) is None

    from app.services.proxmox import proxmox_service
    from app.services.resource import deletion_service

    monkeypatch.setattr(
        deletion_service, "list_active_for_vmids", lambda **_kwargs: {}
    )
    monkeypatch.setattr(
        proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "qemu"},
    )
    deleted: list[int] = []
    monkeypatch.setattr(
        deletion_service,
        "create_deletion_request",
        lambda **kwargs: deleted.append(kwargs["vmid"]) or SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda *, session, req: None
    )

    queued = quick_practice._queue_session_reclaim(
        db, practice=db.get(QuickPracticeSession, practice_id)
    )

    assert queued == 2
    assert sorted(deleted) == vmids
    db.expire_all()
    # 先移出回收桶，再交給原本的刪除佇列
    assert db.get(Resource, binned_vmid).trashed_at is None
    assert db.get(QuickPracticeSession, practice_id).status == "reclaiming"


def test_reclaim_cancels_failed_request_without_vmid(db: Session) -> None:
    """建機失敗、沒有 vmid 的申請單回收時要取消，不要留在 approved／failed。

    IP 預留回收時已釋放，重試不可能成功；留在那個組合只會讓「我的申請」
    一直顯示一定失敗的重試按鈕。
    """
    practice, requests = _session_graph(db)
    failed = requests[0]
    failed.vmid = None
    failed.actual_node = None
    failed.provisioning_status = VMProvisioningStatus.failed
    failed.provisioning_error = "clone failed"
    db.add(failed)
    db.commit()

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 0
    db.refresh(failed)
    assert failed.status == VMRequestStatus.cancelled
    assert failed.provisioning_status == VMProvisioningStatus.failed
    assert failed.provisioning_error == "clone failed"


def _reclaim_with_resources(db: Session, monkeypatch) -> tuple:
    """兩台都有 Resource 的練習，刪除佇列改成記錄呼叫。

    Resource 建立時間設為兩小時前，讓後面補的失敗單（幾分鐘前）都落在
    機器建立之後，符合真實順序；建立之前的舊失敗單另有專門的測試。
    """
    practice, requests = _session_graph(db)
    for request in requests:
        db.add(
            Resource(
                vmid=request.vmid,
                request_id=request.id,
                user_id=request.user_id,
                environment_type="快速練習",
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
        )
    db.commit()
    from app.services.proxmox import proxmox_service
    from app.services.resource import deletion_service

    monkeypatch.setattr(
        deletion_service, "list_active_for_vmids", lambda **_kwargs: {}
    )
    monkeypatch.setattr(
        proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "qemu"},
    )
    deleted: list[int] = []
    monkeypatch.setattr(
        deletion_service,
        "create_deletion_request",
        lambda **kwargs: deleted.append(kwargs["vmid"])
        or SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda *, session, req: None
    )
    return practice, requests, deleted


def _failed_deletion(db: Session, *, user_id, vmid: int, minutes_ago: int) -> None:
    when = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    db.add(
        DeletionRequest(
            user_id=user_id,
            vmid=vmid,
            status=DeletionRequestStatus.failed,
            error_message="pve unavailable",
            created_at=when,
            completed_at=when,
        )
    )
    db.commit()


def test_recently_failed_deletion_is_not_requeued_immediately(
    db: Session, monkeypatch
) -> None:
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    _failed_deletion(db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=1)

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 1
    assert deleted == [requests[1].vmid]
    db.refresh(practice)
    assert f"VMID {requests[0].vmid}" in (practice.last_error or "")


def test_deletion_is_requeued_after_the_first_backoff(
    db: Session, monkeypatch
) -> None:
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    _failed_deletion(db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=10)

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 2
    assert sorted(deleted) == sorted(request.vmid for request in requests)


def test_second_failure_uses_the_longer_backoff(
    db: Session, monkeypatch
) -> None:
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    _failed_deletion(db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=20)
    _failed_deletion(db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=10)

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    # 第二次失敗要等 15 分鐘，10 分鐘前那張還在退避期內
    assert queued == 1
    assert deleted == [requests[1].vmid]


def test_repeated_deletion_failures_are_logged_as_error(
    db: Session, monkeypatch, caplog
) -> None:
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    for minutes_ago in (3, 2, 1):
        _failed_deletion(
            db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=minutes_ago
        )
    caplog.set_level(logging.ERROR, logger="app.services.quick_practice")

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 1
    assert deleted == [requests[1].vmid]
    assert "keeps failing" in caplog.text
    db.refresh(practice)
    assert "3 次" in (practice.last_error or "")


def test_failed_deletions_before_the_machine_was_created_do_not_count(
    db: Session, monkeypatch
) -> None:
    """同一 VMID 曾屬別台機器：建立之前的失敗單不算這台的退避與次數。"""
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    # 這台機器十分鐘前才建立；這三張失敗單都在建立之前不久。
    # 若不看建立時間，它們會被算成這台的三次失敗並擋住排單。
    for request in requests:
        row = db.get(Resource, request.vmid)
        row.created_at = datetime.now(UTC) - timedelta(minutes=10)
        db.add(row)
    db.commit()
    for minutes_ago in (32, 31, 30):
        _failed_deletion(
            db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=minutes_ago
        )

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 2
    assert sorted(deleted) == sorted(request.vmid for request in requests)
    db.refresh(practice)
    assert practice.last_error is None


def test_only_failures_since_creation_count_toward_backoff(
    db: Session, monkeypatch, caplog
) -> None:
    """建立前三張、建立後一張（10 分鐘前）：只算一級 5 分鐘間隔，不記 ERROR。"""
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    for minutes_ago in (182, 181, 180):
        _failed_deletion(
            db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=minutes_ago
        )
    _failed_deletion(
        db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=10
    )
    caplog.set_level(logging.ERROR, logger="app.services.quick_practice")

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 2
    assert sorted(deleted) == sorted(request.vmid for request in requests)
    assert "keeps failing" not in caplog.text


def test_deletion_error_is_logged_only_once_for_the_same_failure_count(
    db: Session, monkeypatch, caplog
) -> None:
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    for minutes_ago in (3, 2, 1):
        _failed_deletion(
            db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=minutes_ago
        )
    caplog.set_level(logging.ERROR, logger="app.services.quick_practice")

    first = quick_practice._queue_session_reclaim(db, practice=practice)
    db.refresh(practice)
    second = quick_practice._queue_session_reclaim(db, practice=practice)

    assert first == 1
    assert second == 1
    assert deleted == [requests[1].vmid, requests[1].vmid]
    assert caplog.text.count("keeps failing") == 1
    db.refresh(practice)
    assert "3 次" in (practice.last_error or "")


def test_deletion_backoff_preserves_machine_failure_prefix_until_reclaimed(
    db: Session, monkeypatch
) -> None:
    """建機失敗的練習，刪除退避錯誤只能接在前綴後面，回收完成仍不計次。"""
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    practice.last_error = quick_practice.MACHINE_FAILURE_PREFIX + "DB"
    db.add(practice)
    db.commit()
    _failed_deletion(
        db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=1
    )

    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 1
    assert deleted == [requests[1].vmid]
    db.refresh(practice)
    assert (practice.last_error or "").startswith(quick_practice.MACHINE_FAILURE_PREFIX)
    assert f"VMID {requests[0].vmid} 刪除持續失敗（1 次）" in (practice.last_error or "")

    # 機器之後都刪完、練習標記回收完成：前綴仍在，launch 的計次排除條件成立
    for request in requests:
        row = db.get(Resource, request.vmid)
        db.delete(row)
    db.commit()
    queued = quick_practice._queue_session_reclaim(db, practice=practice)

    assert queued == 0
    db.refresh(practice)
    assert practice.status == "reclaimed"
    assert practice.reclaimed_at is not None
    assert (practice.last_error or "").startswith(quick_practice.MACHINE_FAILURE_PREFIX)


def test_machine_failure_prefix_replaces_previous_reclaim_error_count(
    db: Session, monkeypatch
) -> None:
    """前綴情況下回收錯誤應取代上一輪的，不可把舊次數一起留著。"""
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    practice.last_error = quick_practice.MACHINE_FAILURE_PREFIX + "DB"
    db.add(practice)
    db.commit()
    for minutes_ago in (3, 2, 1):
        _failed_deletion(
            db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=minutes_ago
        )

    quick_practice._queue_session_reclaim(db, practice=practice)
    db.refresh(practice)
    assert "（3 次）" in (practice.last_error or "")

    _failed_deletion(
        db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=1
    )
    quick_practice._queue_session_reclaim(db, practice=practice)

    db.refresh(practice)
    assert (practice.last_error or "").startswith(quick_practice.MACHINE_FAILURE_PREFIX)
    assert "（4 次）" in (practice.last_error or "")
    assert "（3 次）" not in (practice.last_error or "")


def test_full_machine_failure_prefix_still_logs_deletion_error_only_once(
    db: Session, monkeypatch, caplog
) -> None:
    """last_error 已滿 2000 字時，回收錯誤仍要放得進去，同一失敗次數只記一次 ERROR。"""
    practice, requests, deleted = _reclaim_with_resources(db, monkeypatch)
    prefix = quick_practice.MACHINE_FAILURE_PREFIX
    practice.last_error = prefix + "長" * (2000 - len(prefix))
    assert len(practice.last_error) == 2000
    db.add(practice)
    db.commit()
    for minutes_ago in (3, 2, 1):
        _failed_deletion(
            db, user_id=practice.user_id, vmid=requests[0].vmid, minutes_ago=minutes_ago
        )
    caplog.set_level(logging.ERROR, logger="app.services.quick_practice")

    for _ in range(5):
        quick_practice._queue_session_reclaim(db, practice=practice)

    assert caplog.text.count("keeps failing") == 1
    db.refresh(practice)
    assert (practice.last_error or "").startswith(prefix)
    assert len(practice.last_error or "") <= 2000
    assert "3 次" in (practice.last_error or "")
