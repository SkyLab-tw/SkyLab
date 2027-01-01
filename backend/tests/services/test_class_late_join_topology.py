"""班級拓樸可以只套用指定的名單列。

上課中途加入的學生建好機器後，只替他套防火牆與服務發布，
不能動到同學已經在用的機器；不指定名單列時仍然處理全班。
"""

import uuid
from collections.abc import Generator
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session

from app.models import (
    BatchProvisionJob,
    BatchProvisionTask,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
)
from app.services.teaching import class_network_service as cns
from app.services.teaching import course_publication_service
from tests.utils.class_machines import add_student_machine
from tests.utils.sqlite import sqlite_engine


@pytest.fixture
def db() -> Generator[Session, None, None]:
    engine = sqlite_engine(
        tables=[
            User.__table__,  # type: ignore[attr-defined]
            TeachingClass.__table__,  # type: ignore[attr-defined]
            TeachingClassMachineNode.__table__,  # type: ignore[attr-defined]
            TeachingClassStudent.__table__,  # type: ignore[attr-defined]
            BatchProvisionJob.__table__,  # type: ignore[attr-defined]
            Resource.__table__,  # type: ignore[attr-defined]
            BatchProvisionTask.__table__,  # type: ignore[attr-defined]
            TeachingClassStudentMachine.__table__,  # type: ignore[attr-defined]
        ]
    )
    with Session(engine) as session:
        yield session


@pytest.fixture
def classroom(db: Session) -> SimpleNamespace:
    """兩位學生各一台已建好的機器：u1→vmid 101、u3→vmid 201。"""
    u1 = User(email="u1@example.com", hashed_password="x")
    u3 = User(email="u3@example.com", hashed_password="x")
    db.add(u1)
    db.add(u3)
    db.flush()
    item = TeachingClass(
        owner_id=u1.id,
        name="Net",
        code="NET-LATE",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
    )
    db.add(item)
    db.flush()
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    db.add(node)
    enrollment_u1 = TeachingClassStudent(class_id=item.id, user_id=u1.id)
    enrollment_u3 = TeachingClassStudent(class_id=item.id, user_id=u3.id)
    db.add(enrollment_u1)
    db.add(enrollment_u3)
    db.flush()
    add_student_machine(db, enrollment=enrollment_u1, node=node, vmid=101)
    add_student_machine(db, enrollment=enrollment_u3, node=node, vmid=201)
    db.commit()
    return SimpleNamespace(
        item=item,
        u1=u1.id,
        u3=u3.id,
        enrollment_u1=enrollment_u1,
        enrollment_u3=enrollment_u3,
    )


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """記下同步了哪些機器的規則、替哪些學生發布了服務。"""
    seen: dict[str, Any] = {}
    published: list[uuid.UUID] = []

    def sync(**kwargs: Any) -> list[str]:
        seen.update(kwargs)
        return []

    def publish(*_args: Any, **kwargs: Any) -> list[str]:
        published.append(kwargs["owner"].id)
        return []

    monkeypatch.setattr(cns, "sync_scope_rules", sync)
    monkeypatch.setattr(course_publication_service, "apply_for_machines", publish)
    return SimpleNamespace(seen=seen, published=published)


def test_scoped_topology_only_touches_the_given_enrollments(
    db: Session, classroom: SimpleNamespace, recorded: SimpleNamespace
) -> None:
    errors = cns.apply_class_topology(
        db,
        class_id=classroom.item.id,
        enrollment_ids={classroom.enrollment_u3.id},
    )

    assert errors == []
    assert recorded.seen["scope_vmids"] == {201}
    assert recorded.published == [classroom.u3]
