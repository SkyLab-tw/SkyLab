import uuid
from datetime import date

from sqlmodel import Session, select

import app.infrastructure.ssh as ssh_pkg
from app.models import IpAllocation, TeachingClass, TeachingClassStatus
from app.services.network import ip_management_service
from tests.utils.sqlite import sqlite_engine


def test_release_ip_with_reservation_key_only_releases_its_own_row(
    monkeypatch,
) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(ssh_pkg, "forget_host_key", forgotten.append)
    engine = sqlite_engine()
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
