"""Per-VM operation lease and cancellation regression tests."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import app.models  # noqa: F401  (register every table for create_all)
from app.exceptions import ConflictError, ProxmoxError
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations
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


def test_nested_lease_cannot_join_a_different_vmid(session: Session) -> None:
    with leases.lease(session, 150, "snapshot", owner="owner-a", ttl_seconds=60):
        with pytest.raises(ConflictError):
            with leases.lease(session, 151, "snapshot"):
                pass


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


def test_lease_migration_marker_is_registered_in_model_metadata() -> None:
    assert hasattr(app.models, "ResourceOperationLeaseMigrationMarker")
    table = SQLModel.metadata.tables.get(
        "resource_operation_lease_migration_markers"
    )
    assert table is not None
    assert table.c.revision.primary_key
    assert not table.c.revision.nullable
    assert isinstance(table.c.revision.type, sa.String)
    assert table.c.revision.type.length == 64
    assert isinstance(table.c.payload.type, sa.Text)
    assert table.c.payload.nullable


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


def test_pending_task_migration_blocks_expired_takeover() -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.alembic.versions import oplease01_vm_ops as base_migration
    from app.alembic.versions import oplease02_pending_tasks as pending_migration
    from app.repositories import resource_operation_lease as lease_repo

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            base_migration.upgrade()
            pending_migration.upgrade()
        assert "pending_tasks" in {
            column["name"]
            for column in sa.inspect(connection).get_columns(
                "resource_operation_leases"
            )
        }
        connection.execute(
            sa.text(
                "INSERT INTO resource_operation_leases "
                "(vmid, operation, owner, expires_at, pending_tasks) "
                "VALUES (150, 'old', 'old-owner', '2020-01-01 00:00:00', :pending)"
            ),
            {"pending": '[{"node":"pve","task_id":"","unknown":true}]'},
        )

    with Session(engine) as session:
        # Unknown UPIDs fail closed rather than being treated as completed.
        assert leases.acquire(session, 150, "snapshot", "new-owner", 60) is False
        lease_repo.update_pending_tasks(
            session, vmid=150, expected='[{"node":"pve","task_id":"","unknown":true}]', updated="[]"
        )
        session.commit()
        assert leases.acquire(session, 150, "snapshot", "new-owner", 60) is True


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


# ---------------------------------------------------------------------------
# I-02: a lease covers the PVE UPID, not just the Python function call.
# ---------------------------------------------------------------------------


class _FakeTaskResource:
    def __init__(self, upid: str, statuses: list[dict], on_running) -> None:
        self.upid = upid
        self._statuses = list(statuses)
        self._on_running = on_running
        self.status_calls = 0
        self.config_writes: list[dict] = []
        self.snapshot_calls: list[str] = []
        self.status = SimpleNamespace(
            start=SimpleNamespace(post=lambda: self.upid),
            reboot=SimpleNamespace(post=lambda: self.upid),
            stop=SimpleNamespace(post=lambda: self.upid),
            shutdown=SimpleNamespace(post=lambda: self.upid),
            reset=SimpleNamespace(post=lambda: self.upid),
        )
        self.config = SimpleNamespace(put=lambda **params: self.config_writes.append(params))
        self.snapshot = SimpleNamespace(post=lambda **params: self.upid)
        self.resize = SimpleNamespace(put=lambda **params: self.upid)

    def get_task_status(self) -> dict:
        self.status_calls += 1
        result = self._statuses.pop(0) if self._statuses else {
            "status": "stopped",
            "exitstatus": "OK",
        }
        if result.get("status") == "running":
            self._on_running()
        return result


class _FakePve:
    def __init__(self, resource: _FakeTaskResource) -> None:
        self.resource = resource
        self.task = SimpleNamespace(
            status=SimpleNamespace(get=resource.get_task_status),
            log=SimpleNamespace(get=lambda: []),
        )

    def nodes(self, _node: str):
        return self

    def qemu(self, _vmid: int):
        return self.resource

    def tasks(self, _upid: str):
        return self.task


def _install_fake_pve(monkeypatch: pytest.MonkeyPatch, fake: _FakePve, interval: float) -> None:
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", lambda _node: fake)
    monkeypatch.setattr(proxmox_client, "get_proxmox_api_for_node", lambda _node: fake)
    monkeypatch.setattr(proxmox_client, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection_id: SimpleNamespace(task_check_interval=interval),
    )


def _lease_engine(tmp_path):
    from sqlmodel import create_engine

    engine = create_engine(
        f"sqlite:///{tmp_path / 'task-lease.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    return engine


def test_control_without_timeout_waits_for_upid_inside_lease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start",
        [{"status": "stopped", "exitstatus": "OK"}],
        lambda: None,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            operations.control("pve", 150, "qemu", "start")

    assert resource.status_calls == 1
    assert resource.config_writes == [{"onboot": 1}]


def test_resize_waits_for_upid_inside_lease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:resize",
        [{"status": "stopped", "exitstatus": "OK"}],
        lambda: None,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with leases.lease(session, 150, "spec_direct_update", ttl_seconds=60):
            operations.resize_disk("pve", 150, "qemu", "scsi0", "+5G")

    assert resource.status_calls == 1


def test_delete_backup_empty_upid_is_fenced_inside_lease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    volume = SimpleNamespace(put=lambda **_kwargs: None, delete=lambda: None)
    storage = SimpleNamespace(content=lambda _volid: volume)
    api = SimpleNamespace(
        nodes=lambda _node: SimpleNamespace(storage=lambda _storage: storage)
    )
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", lambda _node: api)

    with Session(engine) as session:
        with leases.lease(session, 150, "backup_delete", ttl_seconds=60):
            with pytest.raises(ProxmoxError):
                operations.delete_backup("pve", "local", "backup volid")
        row = session.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.pending_tasks != "[]"


def test_leased_wait_has_a_bounded_default_timeout(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource("UPID:start", [], lambda: None)
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)
    seen: dict[str, object] = {}

    def fake_wait(_node: str, _task: str, **kwargs: object) -> dict:
        seen.update(kwargs)
        return {"status": "stopped", "exitstatus": "OK"}

    monkeypatch.setattr(operations, "basic_blocking_task_status", fake_wait)
    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            operations.control("pve", 150, "qemu", "start")

    assert seen.get("timeout_seconds") is not None


def test_delayed_upid_renews_lease_beyond_ttl(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    competitor_results: list[bool] = []

    def competing_acquire() -> None:
        with Session(engine) as other:
            competitor_results.append(
                leases.acquire(other, 150, "snapshot", "competitor", 60)
            )

    resource = _FakeTaskResource(
        "UPID:start",
        [
            {"status": "running"},
            {"status": "running"},
            {"status": "stopped", "exitstatus": "OK"},
        ],
        competing_acquire,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 1.05)

    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=1):
            operations.control(
                "pve", 150, "qemu", "start", wait_timeout_seconds=5
            )

    assert resource.status_calls == 3
    assert competitor_results == [False, False]
    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is True


def test_snapshot_wait_renews_lease_beyond_ttl(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    competitor_results: list[bool] = []

    def competing_acquire() -> None:
        with Session(engine) as other:
            competitor_results.append(
                leases.acquire(other, 150, "gpu_apply", "competitor", 60)
            )

    resource = _FakeTaskResource(
        "UPID:snapshot",
        [{"status": "running"}, {"status": "running"}, {"status": "stopped", "exitstatus": "OK"}],
        competing_acquire,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 1.05)

    with Session(engine) as session:
        with leases.lease(session, 150, "snapshot", ttl_seconds=1):
            operations.create_snapshot("pve", 150, "qemu", snapname="lab1")

    assert resource.status_calls == 3
    assert competitor_results == [False, False]
    with Session(engine) as other:
        assert leases.acquire(other, 150, "gpu_apply", "competitor", 60) is True


def test_timeout_leaves_lease_fenced_until_task_completes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start",
        [{"status": "running"} for _ in range(100)],
        lambda: None,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.01)

    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, 150, "resource_control", ttl_seconds=60):
                operations.control(
                    "pve", 150, "qemu", "start", wait_timeout_seconds=0.05
                )
        with Session(engine) as other:
            assert leases.acquire(other, 150, "snapshot", "competitor", 60) is False
            with pytest.raises(ConflictError):
                leases.ensure_free(other, 150)

        # The original task is still running.  Once PVE confirms completion,
        # both read-side guards and acquire reconcile the durable fence.
        resource._statuses = [{"status": "stopped", "exitstatus": "OK"}]
        deadline = time.monotonic() + 3
        acquired = False
        while time.monotonic() < deadline and not acquired:
            with Session(engine) as other:
                try:
                    leases.ensure_free(other, 150)
                except ConflictError:
                    pass
                else:
                    acquired = leases.acquire(
                        other, 150, "snapshot", "competitor", 60
                    )
            if not acquired:
                time.sleep(0.02)
        assert acquired is True
        with Session(engine) as other:
            leases.release(other, 150, "snapshot", "competitor")


def test_unresolved_task_fences_survive_process_loss_and_lease_expiry(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout must leave a durable fence, not only a daemon-local set."""
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start",
        [{"status": "running"} for _ in range(1000)],
        lambda: None,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    class _NoStartThread:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            # Simulate process loss: no watcher gets a chance to run.
            pass

    monkeypatch.setattr(leases.threading, "Thread", _NoStartThread)
    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, 150, "resource_control", ttl_seconds=1):
                operations.control(
                    "pve", 150, "qemu", "start", wait_timeout_seconds=0.01
                )

    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(row)
        raw.commit()

    with Session(engine) as other:
        # The old UPID is still running.  Expiry and process loss must not let
        # a competitor take over the VM.
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is False


def test_pending_task_migration_backfills_legacy_rows_as_unknown() -> None:
    """A pre-fence lease cannot become takeable merely because it was upgraded."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.alembic.versions import oplease01_vm_ops as base_migration
    from app.alembic.versions import oplease02_pending_tasks as pending_migration
    from app.repositories import resource_operation_lease as lease_repo

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            base_migration.upgrade()
        connection.execute(
            sa.text(
                "INSERT INTO resource_operation_leases "
                "(vmid, operation, owner, expires_at) "
                "VALUES (150, 'old', 'old-owner', '2020-01-01 00:00:00')"
            )
        )
        with Operations.context(context):
            pending_migration.upgrade()

    with Session(engine) as session:
        # The old version kept an in-flight UPID only in memory.  Upgrade must
        # therefore fail closed instead of turning that unknown state into [].
        assert leases.acquire(session, 150, "snapshot", "new-owner", 60) is False
        row = session.get(ResourceOperationLease, 150)
        assert row is not None
        legacy_pending = row.pending_tasks
        assert any(item.get("unknown") for item in json.loads(legacy_pending))

        # An operator can reconcile the unknown marker explicitly; repeating
        # the migration must not fence the row again afterwards.
        lease_repo.update_pending_tasks(
            session,
            vmid=150,
            expected=legacy_pending,
            updated="[]",
        )
        session.commit()
        assert leases.acquire(session, 150, "snapshot", "new-owner", 60) is True

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            pending_migration.upgrade()
    with Session(engine) as session:
        row = session.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.pending_tasks == "[]"


def test_failed_durable_task_registration_leaves_a_fence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories import resource_operation_lease as lease_repo

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start", [{"status": "running"}], lambda: None
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    # Simulate a durable CAS that never succeeds.  The service must still leave
    # an owner-scoped durable fence rather than an expired, empty lease row.
    monkeypatch.setattr(
        lease_repo, "update_pending_tasks", lambda *args, **kwargs: False
    )
    with Session(engine) as session:
        with pytest.raises(ConflictError):
            with leases.lease(session, 150, "resource_control", ttl_seconds=1):
                operations.control(
                    "pve", 150, "qemu", "start", wait_timeout_seconds=0.01
                )

    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        pending = json.loads(row.pending_tasks)
        assert any(item.get("task_id") == "UPID:start" for item in pending)
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(row)
        raw.commit()

    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is False


def test_expired_active_pending_lease_cannot_be_taken_over(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert leases.acquire(session, 150, "snapshot", "old-owner", 60) is True
    pending = [
        {
            "task_id": "UPID:old",
            "node": "pve",
            "unknown": False,
            "active_wait": True,
            "owner": "old-owner",
            "operation": "snapshot",
            "context_active": True,
        }
    ]
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        row.pending_tasks = json.dumps(pending)
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(row)
        raw.commit()

    monkeypatch.setattr(
        leases,
        "_task_status",
        lambda _node, _task: {"status": "stopped", "exitstatus": "OK"},
    )
    with Session(engine) as other:
        # Expiry alone is not proof that the process which owned the final
        # poll has exited.  Its context must be deactivated first.
        assert leases.acquire(other, 150, "gpu_apply", "new-owner", 60) is False

    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        pending[0]["context_active"] = False
        row.pending_tasks = json.dumps(pending)
        raw.add(row)
        raw.commit()
    with Session(engine) as other:
        # Once the old context is known to be inactive, a confirmed stopped
        # UPID can be reconciled and the VM can be acquired.
        assert leases.acquire(other, 150, "gpu_apply", "new-owner", 60) is True


def test_empty_pending_fence_is_not_treated_as_no_fence(
    engine: Engine, session: Session
) -> None:
    assert leases.acquire(session, 150, "snapshot", "old-owner", 60) is True
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        row.pending_tasks = ""
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(row)
        raw.commit()

    with Session(engine) as other:
        with pytest.raises(ConflictError):
            leases.acquire(other, 150, "gpu_apply", "new-owner", 60)


def test_reconcile_does_not_release_replacement_with_stale_pending(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert leases.acquire(session, 150, "snapshot", "old-owner", 60) is True
    pending = [
        {
            "task_id": "UPID:old",
            "node": "pve",
            "unknown": False,
            "active_wait": False,
            "owner": "old-owner",
            "operation": "snapshot",
            "context_active": False,
        }
    ]
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        row.pending_tasks = json.dumps(pending)
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.add(row)
        raw.commit()

    monkeypatch.setattr(
        leases,
        "_task_status",
        lambda _node, _task: {"status": "stopped", "exitstatus": "OK"},
    )
    real_reconcile = leases._reconcile_pending_tasks

    def replace_then_reconcile(lease_session, *, vmid, pending):
        # Simulate a competitor replacing the row after the caller read the old
        # pending list but before reconciliation reads the row again.
        with Session(engine) as raw:
            row = raw.get(ResourceOperationLease, vmid)
            assert row is not None
            row.owner = "replacement-owner"
            row.operation = "gpu_apply"
            row.pending_tasks = "[]"
            row.expires_at = datetime.now(UTC) + timedelta(seconds=60)
            raw.add(row)
            raw.commit()
        return real_reconcile(lease_session, vmid=vmid, pending=pending)

    monkeypatch.setattr(
        leases, "_reconcile_pending_tasks", replace_then_reconcile
    )
    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is False
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.owner == "replacement-owner"


def test_replacement_after_final_poll_blocks_onboot_write(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start", [{"status": "stopped", "exitstatus": "OK"}], lambda: None
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)
    real_wait = operations._wait_for_task

    def wait_then_replace(*args, **kwargs):
        result = real_wait(*args, **kwargs)
        with Session(engine) as raw:
            row = raw.get(ResourceOperationLease, 150)
            assert row is not None
            row.owner = "competitor"
            row.pending_tasks = "[]"
            row.expires_at = datetime.now(UTC) + timedelta(seconds=60)
            raw.add(row)
            raw.commit()
        return result

    monkeypatch.setattr(operations, "_wait_for_task", wait_then_replace)
    with Session(engine) as session:
        with pytest.raises(ConflictError):
            with leases.lease(
                session, 150, "resource_control", owner="old-owner", ttl_seconds=60
            ):
                operations.control("pve", 150, "qemu", "start")

    # The fence was cleared by the old owner before the replacement arrived;
    # the immediate pre-onboot ownership check is therefore still required.
    assert resource.config_writes == []


def test_replacement_lease_during_final_poll_blocks_onboot_write(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _lease_engine(tmp_path)

    class _ReplaceResource(_FakeTaskResource):
        def __init__(self) -> None:
            super().__init__(
                "UPID:start",
                [{"status": "stopped", "exitstatus": "OK"}],
                lambda: None,
            )
            self.replaced = False

        def get_task_status(self) -> dict:
            result = super().get_task_status()
            if result.get("status") == "stopped" and not self.replaced:
                self.replaced = True
                with Session(engine) as raw:
                    row = raw.get(ResourceOperationLease, 150)
                    assert row is not None
                    row.operation = "resource_control"
                    row.owner = "competitor"
                    row.pending_tasks = "[]"
                    row.expires_at = datetime.now(UTC) + timedelta(seconds=60)
                    raw.add(row)
                    raw.commit()
            return result

    resource = _ReplaceResource()
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with pytest.raises(ConflictError):
            with leases.lease(
                session, 150, "resource_control", owner="old-owner", ttl_seconds=60
            ):
                operations.control("pve", 150, "qemu", "start")

    # The old owner must not clear the replacement's empty fence (a no-op
    # removal) and must not perform the post-task onboot write.
    assert resource.config_writes == []
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.owner == "competitor"


def test_task_fence_is_registered_before_pve_submission_on_expiry(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired lease cannot be replaced while its UPID is unfenced."""
    from app.repositories import resource_operation_lease as lease_repo

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start",
        [{"status": "stopped", "exitstatus": "OK"}],
        lambda: None,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    real_update = lease_repo.update_pending_tasks
    real_fallback = lease_repo.update_pending_tasks_for_owner

    def fail_known_update(real):
        def wrapped(*args, **kwargs):
            # The pre-submission unknown fence must still be writable.  Once
            # PVE returns the UPID, force both durable registration paths to
            # fail so the test exercises the complete race rather than a guard
            # mock alone.
            if "UPID:start" in str(kwargs.get("updated") or ""):
                return False
            return real(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(
        lease_repo, "update_pending_tasks", fail_known_update(real_update)
    )
    monkeypatch.setattr(
        lease_repo,
        "update_pending_tasks_for_owner",
        fail_known_update(real_fallback),
    )

    competitor_results: list[bool] = []

    def expire_and_compete() -> None:
        with Session(engine) as raw:
            row = raw.get(ResourceOperationLease, 150)
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            raw.add(row)
            raw.commit()
        with Session(engine) as other:
            competitor_results.append(
                leases.acquire(other, 150, "snapshot", "competitor", 60)
            )

    def post() -> str:
        expire_and_compete()
        return "UPID:start"

    resource.status.start.post = post
    with Session(engine) as session:
        with pytest.raises(ConflictError):
            with leases.lease(
                session, 150, "resource_control", owner="old-owner", ttl_seconds=60
            ):
                operations.control(
                    "pve", 150, "qemu", "start", wait_timeout_seconds=0.01
                )

    # The competitor must not be able to replace the row during the PVE call.
    # Both known-UPID writes failed, so the pre-submission unknown fence is the
    # only safe durable state left behind.
    assert competitor_results == [False]
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.owner == "old-owner"
        assert any(item.get("unknown") for item in json.loads(row.pending_tasks))
    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is False


def test_lease_loss_before_pve_submission_does_not_start_untracked_task(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the initial durable fence cannot be written, do not call PVE."""
    from app.repositories import resource_operation_lease as lease_repo

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource("UPID:start", [], lambda: None)
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)
    post_calls: list[None] = []

    def post() -> str:
        post_calls.append(None)
        return "UPID:start"

    resource.status.start.post = post
    monkeypatch.setattr(
        lease_repo, "update_pending_tasks", lambda *args, **kwargs: False
    )
    monkeypatch.setattr(
        lease_repo, "update_pending_tasks_for_owner", lambda *args, **kwargs: False
    )

    with Session(engine) as session:
        with leases.lease(
            session, 150, "resource_control", owner="old-owner", ttl_seconds=60
        ):
            with Session(engine) as raw:
                row = raw.get(ResourceOperationLease, 150)
                assert row is not None
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                raw.add(row)
                raw.commit()
            with pytest.raises(ConflictError):
                operations.control("pve", 150, "qemu", "start")

    # No PVE task was submitted, so the old empty row may be released.  Most
    # importantly, no UPID existed during the interval when both writes failed.
    assert post_calls == []
    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is True


def test_replacement_before_pve_submission_is_not_cleared_or_called(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replaced row is never released or fenced by the old owner."""
    from app.repositories import resource_operation_lease as lease_repo

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource("UPID:start", [], lambda: None)
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)
    post_calls: list[None] = []

    def post() -> str:
        post_calls.append(None)
        return "UPID:start"

    resource.status.start.post = post
    monkeypatch.setattr(
        lease_repo, "update_pending_tasks", lambda *args, **kwargs: False
    )
    monkeypatch.setattr(
        lease_repo, "update_pending_tasks_for_owner", lambda *args, **kwargs: False
    )

    with Session(engine) as session:
        with leases.lease(
            session, 150, "resource_control", owner="old-owner", ttl_seconds=60
        ):
            with Session(engine) as raw:
                row = raw.get(ResourceOperationLease, 150)
                assert row is not None
                row.operation = "snapshot"
                row.owner = "competitor"
                row.pending_tasks = "[]"
                row.expires_at = datetime.now(UTC) + timedelta(seconds=60)
                raw.add(row)
                raw.commit()
            with pytest.raises(ConflictError):
                operations.control("pve", 150, "qemu", "start")

    assert post_calls == []
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.operation == "snapshot"
        assert row.owner == "competitor"
        assert row.pending_tasks == "[]"


def test_legacy_backfill_migration_handles_existing_column_and_is_repeatable() -> None:
    """A database already at the vulnerable fix base gets the same safe backfill."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.alembic.versions import oplease01_vm_ops as base_migration
    from app.alembic.versions import (
        oplease03_legacy_pending_backfill as backfill_migration,
    )

    engine = create_engine("sqlite://")
    known_pending = json.dumps(
        [{"task_id": "UPID:done", "node": "pve", "unknown": False}]
    )
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            base_migration.upgrade()
            # Simulate the second-wave migration already applied by a database:
            # the column exists, but its rows still have the default [].
            connection.execute(
                sa.text(
                    "ALTER TABLE resource_operation_leases "
                    "ADD COLUMN pending_tasks TEXT NOT NULL DEFAULT '[]'"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO resource_operation_leases "
                    "(vmid, operation, owner, expires_at) "
                    "VALUES (150, 'old', 'old-owner', '2020-01-01 00:00:00')"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO resource_operation_leases "
                    "(vmid, operation, owner, expires_at, pending_tasks) "
                    "VALUES (151, 'old', 'known-owner', '2020-01-01 00:00:00', :pending)"
                ),
                {"pending": known_pending},
            )
        with Operations.context(context):
            backfill_migration.upgrade()

        legacy_pending = connection.execute(
            sa.text(
                "SELECT pending_tasks FROM resource_operation_leases WHERE vmid = 150"
            )
        ).scalar_one()
        assert any(item.get("unknown") for item in json.loads(legacy_pending))
        assert (
            connection.execute(
                sa.text(
                    "SELECT pending_tasks FROM resource_operation_leases "
                    "WHERE vmid = 151"
                )
            ).scalar_one()
            == known_pending
        )

    with Session(engine) as session:
        assert leases.acquire(session, 150, "snapshot", "new-owner", 60) is False

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        # Simulate an operator clearing the legacy fence and a new lease row
        # created after the backfill.  Repeating the migration must not re-fence
        # either row.
        connection.execute(
            sa.text(
                "UPDATE resource_operation_leases SET pending_tasks = '[]' "
                "WHERE vmid = 150"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO resource_operation_leases "
                "(vmid, operation, owner, expires_at) "
                "VALUES (152, 'new', 'new-owner', '2030-01-01 00:00:00')"
            )
        )
        with Operations.context(context):
            backfill_migration.upgrade()
        assert (
            connection.execute(
                sa.text(
                    "SELECT pending_tasks FROM resource_operation_leases "
                    "WHERE vmid = 150"
                )
            ).scalar_one()
            == "[]"
        )
        assert (
            connection.execute(
                sa.text(
                    "SELECT pending_tasks FROM resource_operation_leases "
                    "WHERE vmid = 152"
                )
            ).scalar_one()
            == "[]"
        )


def test_fallback_registration_preserves_other_unknown_fence_ids(
    tmp_path,
) -> None:
    """A fallback for one submission must not erase another submission."""
    engine = _lease_engine(tmp_path)
    with Session(engine) as session:
        assert leases.acquire(
            session, 150, "resource_control", "owner", 60
        )
        first = {
            "fence_id": "first-fence",
            "task_id": "",
            "node": "pve",
            "unknown": True,
            "active_wait": False,
            "owner": "owner",
            "operation": "resource_control",
            "context_active": True,
        }
        second = {
            **first,
            "fence_id": "second-fence",
        }
        with Session(engine) as raw:
            row = raw.get(ResourceOperationLease, 150)
            assert row is not None
            row.pending_tasks = json.dumps([first])
            raw.add(row)
            raw.commit()

        assert leases._fail_closed_pending_for_vmid(
            session,
            150,
            owner="owner",
            operation="resource_control",
            entry=second,
        )

    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        pending = json.loads(row.pending_tasks)
        assert {item.get("fence_id") for item in pending} == {
            "first-fence",
            "second-fence",
        }
        assert all(item.get("unknown") for item in pending)


def test_legacy_backfill_downgrade_reupgrade_backfills_vulnerable_rows() -> None:
    """A downgrade reopens the vulnerable window without re-fencing safe rows."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.alembic.versions import oplease01_vm_ops as base_migration
    from app.alembic.versions import (
        oplease03_legacy_pending_backfill as backfill_migration,
    )

    engine = create_engine("sqlite://")
    known_pending = json.dumps(
        [{"task_id": "UPID:done", "node": "pve", "unknown": False}]
    )
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            base_migration.upgrade()
            connection.execute(
                sa.text(
                    "ALTER TABLE resource_operation_leases "
                    "ADD COLUMN pending_tasks TEXT NOT NULL DEFAULT '[]'"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO resource_operation_leases "
                    "(vmid, operation, owner, expires_at) "
                    "VALUES (150, 'old', 'old-owner', '2020-01-01 00:00:00')"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO resource_operation_leases "
                    "(vmid, operation, owner, expires_at, pending_tasks) "
                    "VALUES (151, 'old', 'known-owner', '2020-01-01 00:00:00', :pending)"
                ),
                {"pending": known_pending},
            )
        with Operations.context(context):
            backfill_migration.upgrade()

        # These rows were safe when the database was at oplease03: one was
        # reconciled and one was created by the fixed release.
        connection.execute(
            sa.text(
                "UPDATE resource_operation_leases SET pending_tasks = '[]' "
                "WHERE vmid = 150"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO resource_operation_leases "
                "(vmid, operation, owner, expires_at) "
                "VALUES (152, 'new', 'new-owner', '2030-01-01 00:00:00')"
            )
        )

        # This is the oplease03 step of a supported downgrade to oplease02.
        with Operations.context(context):
            backfill_migration.downgrade()

        # The older release can create a new [] row and can clear an existing
        # fence while the database is at oplease02.
        connection.execute(
            sa.text(
                "INSERT INTO resource_operation_leases "
                "(vmid, operation, owner, expires_at) "
                "VALUES (153, 'vulnerable', 'old-owner', '2020-01-01 00:00:00')"
            )
        )
        connection.execute(
            sa.text(
                "UPDATE resource_operation_leases SET pending_tasks = '[]' "
                "WHERE vmid = 151"
            )
        )
        with Operations.context(context):
            backfill_migration.upgrade()

        pending_by_vmid = {
            row[0]: row[1]
            for row in connection.execute(
                sa.text(
                    "SELECT vmid, pending_tasks FROM resource_operation_leases"
                )
            )
        }
        assert any(
            item.get("unknown") for item in json.loads(pending_by_vmid[153])
        )
        assert any(
            item.get("unknown") for item in json.loads(pending_by_vmid[151])
        )
        # Rows already idle/reconciled at the downgrade boundary are not
        # rewritten merely because the migration runs again.
        assert pending_by_vmid[150] == "[]"
        assert pending_by_vmid[152] == "[]"

    with Session(engine) as session:
        assert leases.acquire(session, 153, "snapshot", "new-owner", 60) is False
