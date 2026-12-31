from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from types import SimpleNamespace

from sqlmodel import Session, SQLModel, create_engine

from app.api.routes.courses import list_practice_machines
from app.models.teaching_class import (
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
)
from tests.utils.class_machines import add_student_machine


def _session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def test_student_gets_every_assigned_course_machine_in_role_order(monkeypatch) -> None:
    session = _session()
    teacher_id = uuid.uuid4()
    student_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux A 班",
        code="linux-a",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    session.add(teaching_class)
    session.commit()

    enrollment = TeachingClassStudent(
        class_id=teaching_class.id,
        user_id=student_id,
    )
    # 先建 sort_order 較大的「操作主機」，再建 sort_order 較小的「資料庫主機」：
    # 建立順序與名稱順序都讓「操作主機」排前面，只有依 sort_order 才會資料庫在前。
    main_node = TeachingClassMachineNode(
        class_id=teaching_class.id,
        node_key="main",
        name="操作主機",
        role="主要練習機",
        resource_type="qemu",
        cpu=2,
        memory_mb=2048,
        disk_gb=20,
        sort_order=2,
    )
    database_node = TeachingClassMachineNode(
        class_id=teaching_class.id,
        node_key="database",
        name="資料庫主機",
        role="資料庫驗證",
        resource_type="lxc",
        cpu=1,
        memory_mb=1024,
        disk_gb=10,
        sort_order=1,
    )
    session.add(enrollment)
    session.add(main_node)
    session.add(database_node)
    session.commit()
    add_student_machine(
        session, enrollment=enrollment, node=main_node, vmid=218, status="completed"
    )
    add_student_machine(
        session, enrollment=enrollment, node=database_node, vmid=None, status="pending"
    )
    session.commit()
    monkeypatch.setattr(
        "app.api.routes.courses.course_publication_service.public_urls_by_vmid",
        lambda _session, vmids: {218: "https://linux-a-sabc-main.lab.example.edu"}
        if 218 in vmids
        else {},
    )

    machines = list_practice_machines(
        session=session,
        current_user=SimpleNamespace(id=student_id),  # type: ignore[arg-type]
        class_id=teaching_class.id,
    )

    assert [machine.name for machine in machines] == ["資料庫主機", "操作主機"]
    assert machines[0].vmid is None
    assert machines[0].status == "pending"
    assert machines[1].vmid == 218
    assert machines[1].public_url == "https://linux-a-sabc-main.lab.example.edu"
