import uuid
from datetime import date
from types import SimpleNamespace

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.infrastructure.ssh as ssh_pkg
from app.models import IpAllocation, TeachingClass, TeachingClassStatus
from app.services.network import ip_management_service


def test_release_ip_with_reservation_key_only_releases_its_own_row(
    monkeypatch,
) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(ssh_pkg, "forget_host_key", forgotten.append)
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    class_id = uuid.uuid4()
    try:
        with Session(engine) as session:
            # 還在上課的班級才會把釋放的 IP 還原成預留
            session.add(
                TeachingClass(
                    id=class_id,
                    owner_id=uuid.uuid4(),
                    name="網路實習",
                    code="NET101",
                    term="115-1",
                    start_date=date(2026, 9, 1),
                    end_date=date(2027, 1, 15),
                    status=TeachingClassStatus.active,
                )
            )
            session.add_all(
                [
                    IpAllocation(
                        ip_address="10.0.0.10",
                        purpose="lxc",
                        vmid=487,
                        reservation_key="class:node-a:user",
                        teaching_class_id=class_id,
                    ),
                    IpAllocation(
                        ip_address="10.0.0.11",
                        purpose="lxc",
                        vmid=487,
                        reservation_key="class:node-b:user",
                        teaching_class_id=class_id,
                    ),
                ]
            )
            session.commit()

            released = ip_management_service.release_ip(
                session,
                487,
                restore_reservation=True,
                reservation_key="class:node-b:user",
            )
            session.commit()

            assert released == "10.0.0.11"
            rows = list(session.exec(select(IpAllocation).order_by(IpAllocation.ip_address)))
            assert rows[0].vmid == 487
            assert rows[1].vmid is None
            assert rows[1].purpose == "class_reserved"
            # 只清被釋放的那個 IP 的 SSH host key，不碰執行者的家目錄檔案
            assert forgotten == ["10.0.0.11"]
    finally:
        engine.dispose()


def test_stale_class_reservation_is_reclaimed_only_for_another_node() -> None:
    class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    row = IpAllocation(
        ip_address="10.0.0.12",
        purpose="lxc",
        vmid=487,
        reservation_key=f"{class_id}:node-b:{user_id}",
        teaching_class_id=class_id,
    )
    resource = SimpleNamespace(
        vmid=487,
        teaching_class_id=class_id,
        user_id=user_id,
        batch_job_id=uuid.uuid4(),
    )
    job = SimpleNamespace(
        id=resource.batch_job_id, teaching_class_id=class_id, late_join_node_id=None
    )
    class FakeResult:
        def __init__(self, value=None):
            self._value = value

        def first(self):
            return self._value

    class FakeSession:
        def get(self, model, key):
            from app.models import BatchProvisionJob, Resource

            if model is Resource and key == 487:
                return resource
            if model is BatchProvisionJob and key == resource.batch_job_id:
                return job
            return None

        def exec(self, _statement):
            # The real statement asks for the node of this resource's job;
            # it is node-a, a different logical node from the reservation's
            # node-b, so the reservation is stale.
            return FakeResult(SimpleNamespace(node_key="node-a"))

        def add(self, _value):
            pass

        def flush(self):
            pass

    assert ip_management_service._reclaim_stale_class_reservation(
        FakeSession(), row
    )
    assert row.vmid is None
    assert row.resource_vmid is None
    assert row.purpose == "class_reserved"


def test_stale_class_reservation_is_not_reclaimed_when_node_is_unknown() -> None:
    """查不到機器所在的節點時不能證明是另一個節點，維持衝突保護。"""
    class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    row = IpAllocation(
        ip_address="10.0.0.12",
        purpose="lxc",
        vmid=487,
        reservation_key=f"{class_id}:node-b:{user_id}",
        teaching_class_id=class_id,
    )
    resource = SimpleNamespace(
        vmid=487,
        teaching_class_id=class_id,
        user_id=user_id,
        batch_job_id=uuid.uuid4(),
    )
    job = SimpleNamespace(
        id=resource.batch_job_id, teaching_class_id=class_id, late_join_node_id=None
    )

    class FakeResult:
        def first(self):
            return None

    class FakeSession:
        def get(self, model, key):
            from app.models import BatchProvisionJob, Resource

            if model is Resource and key == 487:
                return resource
            if model is BatchProvisionJob and key == resource.batch_job_id:
                return job
            return None

        def exec(self, _statement):
            # 依 batch_job_id 查不到節點（重試後舊工作已被新工作取代），
            # 沒有任何證據證明這是另一個邏輯節點。
            return FakeResult()

        def add(self, _value):
            pass

        def flush(self):
            pass

    assert not ip_management_service._reclaim_stale_class_reservation(
        FakeSession(), row
    )
    assert row.vmid == 487
    assert row.purpose == "lxc"
