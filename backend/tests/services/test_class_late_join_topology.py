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
from sqlmodel import Session, SQLModel, create_engine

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


@pytest.fixture
def db() -> Generator[Session, None, None]:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            User.__table__,  # type: ignore[attr-defined]
            TeachingClass.__table__,  # type: ignore[attr-defined]
            TeachingClassMachineNode.__table__,  # type: ignore[attr-defined]
            TeachingClassStudent.__table__,  # type: ignore[attr-defined]
            BatchProvisionJob.__table__,  # type: ignore[attr-defined]
            Resource.__table__,  # type: ignore[attr-defined]
            BatchProvisionTask.__table__,  # type: ignore[attr-defined]
            TeachingClassStudentMachine.__table__,  # type: ignore[attr-defined]
        ],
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


def test_unscoped_topology_still_covers_everyone(
    db: Session, classroom: SimpleNamespace, recorded: SimpleNamespace
) -> None:
    errors = cns.apply_class_topology(db, class_id=classroom.item.id)

    assert errors == []
    assert recorded.seen["scope_vmids"] == {101, 201}
    assert sorted(recorded.published) == sorted([classroom.u1, classroom.u3])


def test_scoped_topology_plans_rules_only_between_the_given_students_machines(
    db: Session, recorded: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兩台機器的班級，三位學生；只替其中兩位套用時，第三位的機器不會出現在
    任何一條規則裡，也不會跨學生開通。"""
    users = [User(email=f"s{n}@example.com", hashed_password="x") for n in (1, 2, 3)]
    db.add_all(users)
    db.flush()
    item = TeachingClass(
        owner_id=users[0].id,
        name="Net",
        code="NET-TWO",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
    )
    db.add(item)
    db.flush()
    # 同一個預設網段：segment 策略下，同一位學生的兩台互通
    nodes = [
        TeachingClassMachineNode(
            class_id=item.id,
            node_key=key,
            source_type="custom",
            name=key,
            role=key,
            resource_type="lxc",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
            sort_order=index,
        )
        for index, key in enumerate(("web", "db"))
    ]
    db.add_all(nodes)
    db.flush()
    vmids = {users[0].id: (101, 102), users[1].id: (201, 202), users[2].id: (301, 302)}
    enrollments = {}
    for user in users:
        enrollment = TeachingClassStudent(class_id=item.id, user_id=user.id)
        db.add(enrollment)
        db.flush()
        for node, vmid in zip(nodes, vmids[user.id], strict=True):
            add_student_machine(db, enrollment=enrollment, node=node, vmid=vmid)
        enrollments[user.id] = enrollment
    db.commit()
    monkeypatch.setattr(
        cns, "peer_policy_for_version", lambda *_a: cns.PEER_POLICY_SEGMENT
    )

    def plan_one_way(_session: Session, **kwargs: Any) -> list[Any]:
        return [(kwargs["source_vmid"], kwargs["target_vmid"])]

    monkeypatch.setattr(cns, "plan_one_way", plan_one_way)

    errors = cns.apply_class_topology(
        db,
        class_id=item.id,
        enrollment_ids={enrollments[users[1].id].id, enrollments[users[2].id].id},
    )

    assert errors == []
    assert sorted(recorded.seen["planned"]) == [
        (201, 202),
        (202, 201),
        (301, 302),
        (302, 301),
    ]
    assert recorded.seen["scope_vmids"] == {201, 202, 301, 302}
    assert sorted(recorded.published) == sorted([users[1].id, users[2].id])
