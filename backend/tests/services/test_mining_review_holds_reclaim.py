"""系統回收機器時，還沒審核完的挖礦事件要把機器（與存證快照）留下來。"""

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    MiningIncident,
    MiningIncidentStatus,
    Resource,
    TeachingClass,
)
from app.models.trash import get_with_trashed
from app.services import quick_practice
from app.services.resource import deletion_service, resource_service
from app.services.teaching import class_lifecycle_service
from tests.services.test_quick_practice_service import _session_graph

CREATED = datetime(2026, 12, 1, tzinfo=UTC)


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


@pytest.fixture(autouse=True)
def _fake_pve(monkeypatch):
    def find(vmid, **_kwargs):
        return {"vmid": vmid, "name": f"vm-{vmid}", "node": "pve1", "type": "qemu"}

    monkeypatch.setattr(class_lifecycle_service.proxmox_service, "find_resource", find)
    monkeypatch.setattr(deletion_service, "enqueue_processing", lambda **_kw: None)


def _incident(
    db: Session,
    vmid: int,
    *,
    status: MiningIncidentStatus = MiningIncidentStatus.detected,
    detected_at: datetime = CREATED + timedelta(days=1),
) -> MiningIncident:
    incident = MiningIncident(
        vmid=vmid,
        user_id=uuid.uuid4(),
        node="pve1",
        resource_type="qemu",
        avg_cpu=99.0,
        window_hours=6,
        snapshot_name="mining-202612020000",
        status=status,
        detected_at=detected_at,
    )
    db.add(incident)
    db.commit()
    return incident


def _resource(db: Session, vmid: int, **overrides) -> Resource:
    resource = Resource(
        vmid=vmid,
        user_id=uuid.uuid4(),
        environment_type="class",
        created_at=CREATED,
        **overrides,
    )
    db.add(resource)
    db.commit()
    return resource


def _queued(db: Session) -> list[int]:
    return sorted(db.exec(select(DeletionRequest.vmid)).all())


# ─── 封存班級 ───────────────────────────────────────────────────────────────


def _archived_class(db: Session, monkeypatch, vmids: list[int]) -> TeachingClass:
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Linux",
        code="LNX",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 30),
    )
    db.add(item)
    db.commit()
    monkeypatch.setattr(
        class_lifecycle_service.resource_repo,
        "get_resources_by_teaching_class",
        lambda **_kw: [get_with_trashed(db, Resource, vmid) for vmid in vmids],
    )
    return item


def _reclaim(db: Session, item: TeachingClass) -> dict:
    return class_lifecycle_service.queue_reclaim(
        session=db, item=item, requested_by=item.owner_id, force=True
    )


@pytest.mark.parametrize(
    "status", [MiningIncidentStatus.detected, MiningIncidentStatus.suspended]
)
def test_class_reclaim_keeps_the_machine_until_it_is_reviewed(
    db, monkeypatch, status
) -> None:
    _resource(db, 101)
    _resource(db, 102)
    incident = _incident(db, 101, status=status)
    item = _archived_class(db, monkeypatch, [101, 102])

    result = _reclaim(db, item)

    assert result["mining_review_vmids"] == [101]
    assert result["queued_vmids"] == [102]
    assert result["failed"] == []
    assert _queued(db) == [102]
    # 班級還沒清空，排程才會再回來收
    assert item.resources_reclaimed_at is None

    incident.status = MiningIncidentStatus.banned
    db.add(incident)
    db.commit()
    assert _reclaim(db, item)["queued_vmids"] == [101]
    assert _queued(db) == [101, 102]


def test_class_reclaim_ignores_an_incident_of_the_previous_machine(
    db, monkeypatch
) -> None:
    _resource(db, 101)
    _incident(db, 101, detected_at=CREATED - timedelta(days=3))
    item = _archived_class(db, monkeypatch, [101])

    result = _reclaim(db, item)

    assert result["mining_review_vmids"] == []
    assert result["queued_vmids"] == [101]


def test_class_reclaim_leaves_a_held_machine_in_the_recycle_bin(
    db, monkeypatch
) -> None:
    _resource(db, 101, trashed_at=CREATED + timedelta(days=2))
    _incident(db, 101)
    item = _archived_class(db, monkeypatch, [101])

    assert _reclaim(db, item)["mining_review_vmids"] == [101]
    assert get_with_trashed(db, Resource, 101).trashed_at is not None


# ─── 結束快速練習 ───────────────────────────────────────────────────────────


def test_quick_practice_reclaim_waits_for_the_review(db) -> None:
    practice, requests = _session_graph(db)
    for request in requests:
        _resource(db, int(request.vmid), request_id=request.id)
    first, second = sorted(int(request.vmid) for request in requests)
    incident = _incident(db, first, status=MiningIncidentStatus.suspended)

    ended = quick_practice.end_session(
        db, user=SimpleNamespace(id=practice.user_id), practice_id=practice.id
    )

    assert ended.status == "reclaiming"
    assert str(first) in (ended.last_error or "")
    assert _queued(db) == [second]

    incident.status = MiningIncidentStatus.dismissed
    db.add(incident)
    db.commit()
    quick_practice._queue_session_reclaim(db, practice=ended)
    assert _queued(db) == [first, second]


# ─── 刪除單已經排好才偵測到 ─────────────────────────────────────────────────


def _pending(db: Session, vmid: int, *, created_at: datetime) -> DeletionRequest:
    req = DeletionRequest(
        user_id=uuid.uuid4(),
        vmid=vmid,
        resource_vmid=vmid,
        name=f"vm-{vmid}",
        node="pve1",
        resource_type="qemu",
        status=DeletionRequestStatus.pending,
        created_at=created_at,
    )
    db.add(req)
    db.commit()
    return req


@pytest.fixture
def deletions(monkeypatch):
    done: list[int] = []
    monkeypatch.setattr(
        resource_service, "delete", lambda **kwargs: done.append(kwargs["vmid"])
    )
    monkeypatch.setattr(
        class_lifecycle_service.proxmox_service,
        "get_status",
        lambda *_args: {"status": "running"},
    )
    return done


def test_incident_found_while_queued_withdraws_the_deletion(db, deletions) -> None:
    _resource(db, 101)
    req = _pending(db, 101, created_at=CREATED + timedelta(days=2))
    _incident(db, 101, detected_at=CREATED + timedelta(days=2, minutes=5))

    deletion_service._execute_deletion(db, req)

    db.refresh(req)
    assert deletions == []
    assert req.status == DeletionRequestStatus.cancelled
    assert "mining" in (req.error_message or "")
    # 收回的單不擋下一次：結案後可以再送
    assert deletion_service._find_active(db, 101) is None


def test_incident_known_before_the_request_does_not_withdraw_it(db, deletions) -> None:
    """送單時已經檢查過（管理員可以明確覆寫），執行時不再擋一次。"""
    _resource(db, 101)
    _incident(db, 101)
    req = _pending(db, 101, created_at=CREATED + timedelta(days=2))

    deletion_service._execute_deletion(db, req)

    db.refresh(req)
    assert deletions == [101]
    assert req.status == DeletionRequestStatus.completed


def test_reviewed_incident_does_not_withdraw_the_deletion(db, deletions) -> None:
    _resource(db, 101)
    req = _pending(db, 101, created_at=CREATED + timedelta(days=2))
    _incident(
        db,
        101,
        status=MiningIncidentStatus.banned,
        detected_at=CREATED + timedelta(days=3),
    )

    deletion_service._execute_deletion(db, req)

    assert deletions == [101]
