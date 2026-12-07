"""補建初始快照的授權：課堂機看班級關係，不看帳號角色。

老師可以當別的老師班上的學生。那台課堂機掛在他名下，但他在這個班是學生：
初始快照是之後「重置」還原的目標，只有開這個班的老師和管理員能補建。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.routes import resource_details as routes
from app.exceptions import PermissionDeniedError
from app.models import (
    Resource,
    TeachingClass,
    TeachingClassStatus,
    User,
    UserRole,
)

VMID = 105
INFO = {"vmid": VMID, "node": "pve1", "type": "qemu"}


def _teacher(email: str) -> User:
    return User(
        id=uuid.uuid4(), email=email, hashed_password="x", role=UserRole.teacher
    )


CLASS_TEACHER = _teacher("class-teacher@example.edu")
ENROLLED_TEACHER = _teacher("enrolled-teacher@example.edu")


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture()
def created(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """真正送去建快照的 vmid；授權沒過就不該出現在這裡。"""
    calls: list[int] = []

    def _create(_session: Any, *, vmid: int, **_kwargs: Any) -> dict[str, str]:
        calls.append(vmid)
        return {"message": "ok", "snapname": "skylab-init"}

    monkeypatch.setattr(routes.reset_service, "create_init_snapshot", _create)
    return calls


def _class_machine(db: Session, *, owner: User, assigned_to: User) -> None:
    teaching_class = TeachingClass(
        owner_id=owner.id,
        name="教師研習",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 29),
        end_date=date(2026, 12, 29),
        weekday=1,
        start_time=time(9, 0),
        end_time=time(12, 0),
        status=TeachingClassStatus.active,
    )
    db.add(teaching_class)
    db.flush()
    db.add(
        Resource(
            vmid=VMID,
            user_id=assigned_to.id,
            teaching_class_id=teaching_class.id,
            allocation_scope="teaching_class",
            environment_type="Custom",
            created_at=datetime.now(UTC),
        )
    )
    db.commit()


def test_a_teacher_enrolled_in_the_class_cannot_create_the_init_snapshot(
    db: Session, created: list[int]
) -> None:
    _class_machine(db, owner=CLASS_TEACHER, assigned_to=ENROLLED_TEACHER)
    with pytest.raises(PermissionDeniedError):
        routes.create_init_snapshot(VMID, INFO, db, ENROLLED_TEACHER)
    assert created == []


def test_the_class_teacher_can_create_it_for_a_members_machine(
    db: Session, created: list[int]
) -> None:
    _class_machine(db, owner=CLASS_TEACHER, assigned_to=ENROLLED_TEACHER)
    routes.create_init_snapshot(VMID, INFO, db, CLASS_TEACHER)
    assert created == [VMID]


def test_a_teacher_can_still_create_it_for_their_own_personal_machine(
    db: Session, created: list[int]
) -> None:
    db.add(
        Resource(
            vmid=VMID,
            user_id=ENROLLED_TEACHER.id,
            environment_type="Custom",
            created_at=datetime.now(UTC),
        )
    )
    db.commit()
    routes.create_init_snapshot(VMID, INFO, db, ENROLLED_TEACHER)
    assert created == [VMID]
