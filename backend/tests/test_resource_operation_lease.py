"""Per-VM operation lease and cancellation regression tests."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import app.models  # noqa: F401  (register every table for create_all)
from app.exceptions import ConflictError
from app.models import (
    Resource,
    ResourceOperationLease,
    SpecChangeRequestStatus,
    User,
    UserRole,
)
from app.repositories import spec_change_request as spec_repo
from app.services.resource import operation_lease_service as leases
from app.services.vm import gpu_change_guard

pytestmark = pytest.mark.real_operation_lease


@pytest.fixture()
def engine() -> Engine:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture()
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        yield session


def test_acquire_release_and_owner_checked_release(session: Session) -> None:
    assert leases.acquire(session, 150, "snapshot", "owner-a", 60) is True
    assert leases.acquire(session, 150, "transfer", "owner-b", 60) is False
    with pytest.raises(ConflictError):
        leases.ensure_free(session, 150)

    # A different owner cannot release the active lease.
    leases.release(session, 150, "snapshot", "owner-b")
    assert leases.acquire(session, 150, "transfer", "owner-b", 60) is False

    leases.release(session, 150, "snapshot", "owner-a")
    leases.ensure_free(session, 150)
    assert leases.acquire(session, 150, "transfer", "owner-b", 60) is True
    leases.release(session, 150, "transfer", "owner-b")
    leases.ensure_free(session, 150)


def test_expired_lease_can_be_taken_and_old_owner_cannot_release_it(
    engine: Engine, session: Session
) -> None:
    assert leases.acquire(session, 150, "snapshot", "old-owner", 1) is True
    with Session(engine) as raw:
        lease = raw.get(ResourceOperationLease, 150)
        assert lease is not None
        lease.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(lease)
        raw.commit()

    assert leases.acquire(session, 150, "gpu_apply", "new-owner", 60) is True
    leases.release(session, 150, "snapshot", "old-owner")
    with pytest.raises(ConflictError):
        leases.ensure_free(session, 150)

    leases.release(session, 150, "gpu_apply", "new-owner")
    leases.ensure_free(session, 150)


def test_ensure_owner_renews_only_an_active_owner(
    engine: Engine, session: Session
) -> None:
    assert leases.acquire(session, 150, "snapshot", "owner-a", 1) is True
    with Session(engine) as raw:
        original = raw.get(ResourceOperationLease, 150)
        assert original is not None
        original_expiry = original.expires_at

    leases.ensure_owner(session, 150, "owner-a", ttl_seconds=60)
    with Session(engine) as raw:
        renewed = raw.get(ResourceOperationLease, 150)
        assert renewed is not None
        assert renewed.expires_at > original_expiry
        renewed.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(renewed)
        raw.commit()

    with pytest.raises(ConflictError):
        leases.ensure_owner(session, 150, "owner-a", ttl_seconds=60)


def test_nested_renewal_preserves_operation_ttl(engine: Engine, session: Session) -> None:
    with leases.lease(session, 150, "spec_apply", owner="owner-a", ttl_seconds=30):
        leases.ensure_current_owner(session, 150)
        with Session(engine) as raw:
            lease = raw.get(ResourceOperationLease, 150)
            assert lease is not None
            expires_at = lease.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            assert expires_at < datetime.now(UTC) + timedelta(seconds=60)


def test_nested_operations_share_the_current_lease(session: Session) -> None:
    with leases.lease(
        session, 150, "snapshot", owner="owner-a", ttl_seconds=60
    ) as owner:
        assert leases.current_owner() == owner
        with leases.lease(session, 150, "gpu_restore") as nested_owner:
            assert nested_owner == owner
            assert leases.current_owner() == owner
        assert leases.current_owner() == owner
    assert leases.current_owner() is None
    leases.ensure_free(session, 150)


def _user_and_resource(session: Session) -> tuple[User, Resource]:
    user = User(
        email="lease-owner@example.com", hashed_password="x", role=UserRole.student
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    resource = Resource(
        vmid=150,
        user_id=user.id,
        environment_type="lab",
        created_at=datetime.now(UTC),
    )
    session.add(resource)
    session.commit()
    return user, resource


def _request(session: Session, user: User, **fields) -> object:
    request = spec_repo.create_spec_change_request(
        session=session,
        user_id=user.id,
        vmid=150,
        change_type="gpu",
        reason="lease test",
        status=SpecChangeRequestStatus.approved,
        commit=True,
    )
    for name, value in fields.items():
        setattr(request, name, value)
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def test_bulk_cancel_excludes_active_apply_but_allows_failed_retry(
    session: Session,
) -> None:
    user, _resource = _user_and_resource(session)
    now = datetime.now(UTC)
    active = _request(
        session,
        user,
        apply_started_at=now,
        apply_error=None,
    )
    failed = _request(
        session,
        user,
        apply_started_at=now - timedelta(minutes=2),
        apply_error="previous attempt failed",
    )
    expired = _request(
        session,
        user,
        apply_started_at=now
        - timedelta(minutes=gpu_change_guard.APPLY_LOCK_MINUTES + 1),
        apply_error=None,
    )

    cancelled = spec_repo.cancel_open_spec_change_requests_for_vmid(
        session=session,
        vmid=150,
        comment="transfer",
        commit=True,
    )

    assert cancelled == 2
    session.expire_all()
    assert (
        session.get(type(active), active.id).status == SpecChangeRequestStatus.approved
    )
    assert (
        session.get(type(failed), failed.id).status == SpecChangeRequestStatus.cancelled
    )
    assert (
        session.get(type(expired), expired.id).status
        == SpecChangeRequestStatus.cancelled
    )


def test_bulk_cancel_honors_long_gpu_move_lock(session: Session) -> None:
    user, _resource = _user_and_resource(session)
    request = _request(
        session,
        user,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=31),
        target_node="pve-b",
        apply_error=None,
    )

    def move_lock(_target_node: str | None) -> int:
        return 130

    cancelled = spec_repo.cancel_open_spec_change_requests_for_vmid(
        session=session,
        vmid=150,
        comment="transfer",
        lock_minutes=move_lock,
    )

    assert cancelled == 0
    session.expire_all()
    assert session.get(type(request), request.id).status == SpecChangeRequestStatus.approved


def test_lease_owner_is_unique_per_operation() -> None:
    assert leases.new_owner("snapshot") != leases.new_owner("snapshot")
    assert leases.new_owner("snapshot").startswith("snapshot:")
    assert isinstance(
        uuid.UUID(leases.new_owner("snapshot").split(":", 1)[1]), uuid.UUID
    )


def test_operation_lease_migration_schema_and_repeatability() -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.alembic.versions import oplease01_vm_ops as migration

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()

        inspector = sa.inspect(connection)
        assert "resource_operation_leases" in inspector.get_table_names()
        column_map = {
            column["name"]: column
            for column in inspector.get_columns("resource_operation_leases")
        }
        assert set(column_map) == {"vmid", "operation", "owner", "expires_at"}
        assert all(not column["nullable"] for column in column_map.values())
        assert inspector.get_pk_constraint("resource_operation_leases")[
            "constrained_columns"
        ] == ["vmid"]
        indexes = {
            index["name"]
            for index in inspector.get_indexes("resource_operation_leases")
        }
        assert "ix_resource_operation_leases_expires_at" in indexes

        # A drifted index is restored by a repeated upgrade.
        connection.exec_driver_sql("DROP INDEX ix_resource_operation_leases_expires_at")
        with Operations.context(context):
            migration.upgrade()
        assert "ix_resource_operation_leases_expires_at" in {
            index["name"]
            for index in sa.inspect(connection).get_indexes("resource_operation_leases")
        }

        with Operations.context(context):
            migration.downgrade()
        assert (
            "resource_operation_leases" not in sa.inspect(connection).get_table_names()
        )
        with Operations.context(context):
            migration.downgrade()
        with Operations.context(context):
            migration.upgrade()
        assert "resource_operation_leases" in sa.inspect(
            connection
        ).get_table_names()
        with Operations.context(context):
            migration.downgrade()


def test_concurrent_acquire_has_single_winner(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    engine = create_engine(
        f"sqlite:///{tmp_path / 'lease.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    SQLModel.metadata.create_all(engine)
    barrier = Barrier(6)

    def acquire(index: int):
        with Session(engine) as session:
            barrier.wait(timeout=10)
            try:
                return leases.acquire(session, 150, "snapshot", f"owner-{index}", 60)
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                return exc

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(acquire, range(6)))
    engine.dispose()

    assert all(isinstance(result, bool) for result in results), results
    assert sum(result is True for result in results) == 1, results
