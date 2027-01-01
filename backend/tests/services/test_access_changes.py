"""``app.core.access_changes``：影響觀看權限的寫入 commit 後，等待中的連線要立刻被叫醒。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Generator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, update
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core import access_changes
from app.models import (
    TeachingClass,
    TeachingClassStatus,
    TeachingClassStudent,
    User,
    UserRole,
)


@pytest.fixture
def session() -> Generator[Session, None, None]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    # pysqlite 預設自己管交易，savepoint 要照 SQLAlchemy 文件的做法才正確
    @event.listens_for(engine, "connect")
    def _no_implicit_begin(connection: Any, _record: Any) -> None:
        connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(connection: Any) -> None:
        connection.exec_driver_sql("BEGIN")

    SQLModel.metadata.create_all(
        engine,
        tables=[
            SQLModel.metadata.tables[name]
            for name in ("user", "teaching_classes", "teaching_class_students")
        ],
    )
    with Session(engine) as db:
        yield db


def _user(session: Session, role: UserRole = UserRole.student) -> User:
    user = User(
        email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", role=role
    )
    session.add(user)
    session.commit()
    return user


async def _was_woken(waiter: asyncio.Event) -> bool:
    """給排進 event loop 的叫醒一次執行機會，再看有沒有被叫醒。"""
    await asyncio.sleep(0)
    woken = waiter.is_set()
    waiter.clear()
    return woken


async def test_changing_an_access_column_wakes_waiters_on_commit(
    session: Session,
) -> None:
    user = _user(session)
    with access_changes.subscribe() as changed:
        user.is_active = False
        session.add(user)
        session.flush()
        assert not await _was_woken(changed)

        session.commit()
        assert await _was_woken(changed)


async def test_unrelated_column_does_not_wake(session: Session) -> None:
    user = _user(session)
    with access_changes.subscribe() as changed:
        user.full_name = "New name"
        session.add(user)
        session.commit()
        assert not await _was_woken(changed)


async def test_bulk_update_wakes_waiters(session: Session) -> None:
    user = _user(session)
    with access_changes.subscribe() as changed:
        session.execute(
            update(User)
            .where(User.id == user.id)  # type: ignore[arg-type]
            .values(token_version=5)
        )
        session.commit()
        assert await _was_woken(changed)


async def test_savepoint_waits_for_the_outer_commit(session: Session) -> None:
    user = _user(session)
    with access_changes.subscribe() as changed:
        with session.begin_nested():
            user.role = UserRole.teacher
            session.add(user)
        assert not await _was_woken(changed)

        session.commit()
        assert await _was_woken(changed)


async def test_roster_and_class_changes_wake_waiters(session: Session) -> None:
    teacher = _user(session, UserRole.teacher)
    student = _user(session)
    now = datetime.now(UTC)
    teaching_class = TeachingClass(
        name="Linux",
        owner_id=teacher.id,
        code="LINUX",
        term="115-1",
        start_date=now.date(),
        end_date=now.date(),
        status=TeachingClassStatus.active,
    )
    session.add(teaching_class)
    session.commit()
    membership = TeachingClassStudent(
        class_id=teaching_class.id, user_id=student.id
    )
    session.add(membership)
    session.commit()

    with access_changes.subscribe() as changed:
        session.delete(membership)
        session.commit()
        assert await _was_woken(changed)

        teaching_class.status = TeachingClassStatus.archived
        session.add(teaching_class)
        session.commit()
        assert await _was_woken(changed)


async def test_wait_returns_on_timeout_and_unsubscribes(session: Session) -> None:
    user = _user(session)
    with access_changes.subscribe() as changed:
        await asyncio.wait_for(access_changes.wait_for_change(changed, 0.01), 1)
    user.is_active = False
    session.add(user)
    session.commit()
    assert not await _was_woken(changed)


async def test_wakes_from_another_thread(session: Session) -> None:
    """REST 路由在執行緒池裡 commit，叫醒要能跨執行緒。"""
    user = _user(session)

    def deactivate() -> None:
        user.is_active = False
        session.add(user)
        session.commit()

    with access_changes.subscribe() as changed:
        waiting = asyncio.create_task(access_changes.wait_for_change(changed, 30))
        await asyncio.sleep(0)
        await asyncio.to_thread(deactivate)
        await asyncio.wait_for(waiting, 2)
