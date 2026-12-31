"""app.repositories.mining 的事件建立與查詢覆蓋（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import NotFoundError
from app.models import MiningIncidentStatus, Resource
from app.repositories import mining as repo


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


NOW = datetime(2099, 1, 1, tzinfo=UTC)


def _incident(session: Session, vmid: int, minutes: int = 0):
    user_id = uuid.uuid4()
    # 未結案判斷要對得到現在這台機器：資源列同擁有者、建於事件偵測之前
    session.add(
        Resource(
            vmid=vmid,
            user_id=user_id,
            environment_type="lab",
            created_at=NOW - timedelta(days=1),
        )
    )
    session.flush()
    return repo.create_incident(
        session=session,
        vmid=vmid,
        user_id=user_id,
        node="pve1",
        resource_type="qemu",
        avg_cpu=97.5,
        window_hours=6,
        now=NOW + timedelta(minutes=minutes),
    )


def test_create_get_and_open_checks(session: Session) -> None:
    incident = _incident(session, 100)
    assert incident.status == MiningIncidentStatus.detected
    assert repo.get_incident(session=session, incident_id=incident.id) is incident
    with pytest.raises(NotFoundError):
        repo.get_incident(session=session, incident_id=uuid.uuid4())

    assert repo.has_open_incident(session=session, vmid=100) is True
    assert repo.has_open_incident(session=session, vmid=101) is False

    closed = _incident(session, 102, minutes=5)
    closed.status = MiningIncidentStatus.dismissed
    session.add(closed)
    session.flush()
    assert repo.list_open_incident_vmids(session=session) == {100}


def test_open_checks_ignore_incident_of_previous_machine(session: Session) -> None:
    # VMID 已被新機器沿用：舊事件（偵測早於新機器建立）不算新機器的未結案
    incident = _incident(session, 100)
    resource = session.get(Resource, 100)
    assert resource is not None
    resource.created_at = NOW + timedelta(days=1)
    session.add(resource)
    session.flush()
    assert repo.has_open_incident(session=session, vmid=100) is False
    assert repo.list_open_incident_vmids(session=session) == set()
    # 事件列保留，管理員仍能事後審核
    assert repo.get_incident(session=session, incident_id=incident.id) is incident


def test_open_checks_ignore_incident_after_resource_deleted(session: Session) -> None:
    # 資源列已永久刪除：事件不再算未結案（配號避讓另由 next_vmid 保證）
    _incident(session, 100)
    resource = session.get(Resource, 100)
    assert resource is not None
    session.delete(resource)
    session.flush()
    assert repo.has_open_incident(session=session, vmid=100) is False
    assert repo.list_open_incident_vmids(session=session) == set()


def test_open_checks_still_count_after_ownership_transfer(session: Session) -> None:
    # 擁有者轉移後還是同一台機器（建立時間早於事件偵測）：事件仍是這台的未結案
    incident = _incident(session, 100)
    resource = session.get(Resource, 100)
    assert resource is not None
    assert resource.created_at is not None and incident.detected_at is not None
    # SQLite 讀回來的時間沒有時區：比前先補上 UTC
    created_at = resource.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    detected_at = incident.detected_at
    if detected_at.tzinfo is None:
        detected_at = detected_at.replace(tzinfo=UTC)
    assert created_at < detected_at
    resource.user_id = uuid.uuid4()
    assert resource.user_id != incident.user_id
    session.add(resource)
    session.flush()
    assert repo.has_current_open_incident(session=session, vmid=100) is True
    assert repo.has_open_incident(session=session, vmid=100) is True
    assert repo.list_open_incident_vmids(session=session) == {100}


def test_list_incidents_with_status_filter(session: Session) -> None:
    first = _incident(session, 100, minutes=0)
    second = _incident(session, 101, minutes=10)
    second.status = MiningIncidentStatus.suspended
    session.add(second)
    session.commit()

    assert [
        i.id for i, _owner in repo.list_incidents_with_owners(session=session)
    ] == [second.id, first.id]
    assert [
        i.id
        for i, _owner in repo.list_incidents_with_owners(
            session=session, status=MiningIncidentStatus.detected
        )
    ] == [first.id]
