"""Per-VM operation lease and cancellation regression tests."""

from __future__ import annotations

import ast
import json
import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import app.models  # noqa: F401  (register every table for create_all)
from app.core.i18n import t
from app.core.security import encrypt_value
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
from app.models.mining_incident import MiningIncident, MiningIncidentStatus
from app.repositories import spec_change_request as spec_repo
from app.services.resource import operation_lease_service as leases
from app.services.security import mining_guard
from app.services.template import clone_service
from app.services.vm import gpu_change_guard

# conftest 預設把 mining_guard.hold_status 換成永遠沒有扣留；要測真的
# 扣留判斷的測試在模組載入時先把原函式存起來，再換回去。
_REAL_HOLD_STATUS = mining_guard.hold_status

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


def test_lease_ttl_is_capped_to_poll_ttl(engine: Engine, session: Session) -> None:
    """呼叫端要 7800 秒的租約也只能拿到輪詢續租的上限：行程死在任務之間時，
    機器最多被鎖 POLL_TTL_SECONDS，而不是兩個多小時。"""
    with leases.lease(
        session, 150, "provision", ttl_seconds=leases.GPU_APPLY_TTL_SECONDS
    ):
        with Session(engine) as raw:
            lease = raw.get(ResourceOperationLease, 150)
            assert lease is not None
            expires_at = lease.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            remaining = (expires_at - datetime.now(UTC)).total_seconds()
            assert 0 < remaining <= leases.POLL_TTL_SECONDS
        # 後續步驟的續租一樣受上限
        leases.ensure_current_owner(session, 150)
        with Session(engine) as raw:
            lease = raw.get(ResourceOperationLease, 150)
            assert lease is not None
            expires_at = lease.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            assert (expires_at - datetime.now(UTC)).total_seconds() <= (
                leases.POLL_TTL_SECONDS
            )


def test_busy_message_names_the_holder_operation(session: Session) -> None:
    """租約被占用時說出占用者正在做的事，不再一律顯示規格調整的訊息。"""
    assert leases.acquire(session, 150, "backup", "owner-a", 60) is True
    with pytest.raises(ConflictError) as excinfo:
        with leases.lease(session, 150, "resource_control"):
            pass
    assert "備份" in str(excinfo.value)
    assert "套用作業" not in str(excinfo.value)
    with pytest.raises(ConflictError) as excinfo:
        leases.ensure_free(session, 150)
    assert "備份" in str(excinfo.value)
    assert "套用作業" not in str(excinfo.value)
    leases.release(session, 150, "backup", "owner-a")


def test_busy_message_says_an_unconfirmed_request_clears_by_itself(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """沒有人在等、又查不到 UPID 的圍欄由對帳解除：不能說有作業正在進行。"""
    with Session(engine) as raw:
        raw.add(
            ResourceOperationLease(
                vmid=150,
                operation="snapshot",
                owner="snapshot:dead-owner",
                expires_at=datetime.now(UTC) + timedelta(seconds=60),
                pending_tasks=json.dumps(
                    [
                        {
                            "fence_id": "fence-1",
                            "task_id": "",
                            "node": "pve1",
                            "unknown": True,
                            "active_wait": False,
                            "owner": "snapshot:dead-owner",
                            "operation": "snapshot",
                            "context_active": False,
                        }
                    ]
                ),
            )
        )
        raw.commit()
    # 對帳還沒有結論：過了沉澱時間、或 PVE 又查得到時就會解除
    monkeypatch.setattr(
        leases, "_reconcile_pending_tasks", lambda *_args, **_kwargs: (False, False)
    )
    with pytest.raises(ConflictError) as excinfo:
        leases.ensure_free(session, 150)
    message = str(excinfo.value)
    assert message == t("lease.busy_unconfirmed")
    assert "正在進行" not in message


def _lease_operation_names() -> set[str]:
    """程式裡傳給 operation_lease_service.lease() 與 leased_writer() 的操作名稱。"""
    app_dir = Path(leases.__file__).resolve().parents[2]
    names: set[str] = set()
    for path in app_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            if not isinstance(node.func.value, ast.Name) or (
                node.func.value.id != "operation_lease_service"
            ):
                continue
            if node.func.attr == "lease":
                # lease(session, vmid, operation, ...)
                positional = node.args[2] if len(node.args) > 2 else None
            elif node.func.attr == "leased_writer":
                positional = node.args[0] if node.args else None
            else:
                continue
            keyword = next(
                (kw.value for kw in node.keywords if kw.arg == "operation"), None
            )
            value = keyword if keyword is not None else positional
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                names.add(value.value)
    return names


def test_every_lease_operation_has_a_label_in_every_language() -> None:
    """租約衝突訊息要說出占用者的操作，缺了語系 key 就只剩通用訊息。"""
    names = _lease_operation_names()
    # 掃描不能是空的，也要涵蓋範本與反挖礦停權這些以前缺翻譯的操作。
    assert {
        "template_convert",
        "template_delete",
        "template_update_clone",
        "template_update_cancel",
        "mining_ban",
    } <= names
    app_dir = Path(leases.__file__).resolve().parents[2]
    for lang in ("zh-TW", "en", "ja"):
        # 直接讀該語系的目錄，不經過 translate() 的預設語系回退，
        # 否則缺某語系時會誤用其他語系的文字而檢查不到。
        catalog: dict[str, str] = {}
        for path in sorted((app_dir / "locales" / lang).glob("*.json")):
            catalog.update(json.loads(path.read_text(encoding="utf-8")))
        for operation in sorted(names):
            key = f"lease.operation.{operation}"
            assert key in catalog, f"{lang} 缺少 {key}"
            assert catalog[key].strip(), f"{lang} 的 {key} 是空字串"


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
        self.guest_status = "running"
        self.cancel_calls: list[str] = []
        self.status = SimpleNamespace(
            start=SimpleNamespace(post=lambda: self.upid),
            reboot=SimpleNamespace(post=lambda: self.upid),
            stop=SimpleNamespace(post=lambda: self.upid),
            shutdown=SimpleNamespace(post=lambda: self.upid),
            reset=SimpleNamespace(post=lambda: self.upid),
            current=SimpleNamespace(get=lambda: {"status": self.guest_status}),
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

        def _delete_task() -> None:
            # 取消後任務隨即停下來，不再往佇列裡塞 running
            resource.cancel_calls.append("delete")
            resource._statuses = [{"status": "stopped", "exitstatus": "OK"}]
            resource._on_running = lambda: None

        self.task = SimpleNamespace(
            status=SimpleNamespace(get=resource.get_task_status),
            log=SimpleNamespace(get=lambda: []),
            delete=_delete_task,
        )

    def nodes(self, _node: str):
        return self

    def qemu(self, _vmid: int):
        return self.resource

    def lxc(self, _vmid: int):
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


def test_stop_supersedes_submitted_shutdown_inside_lease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """關機已送出但任務還在跑時，強制停止要能接手，不必等任務做完。"""
    engine = _lease_engine(tmp_path)
    # 任務永遠回 running：只有被接手或被清掉才會停
    resource = _FakeTaskResource(
        "UPID:shutdown", [{"status": "running"}], lambda: None
    )
    resource._on_running = lambda: resource._statuses.append({"status": "running"})
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            with pytest.raises(TimeoutError):
                with operations.task_wait_ceiling(0.05):
                    operations.control("pve", 150, "qemu", "shutdown")
        # 沒人等了但任務仍在跑：不帶接手條件的租約還是拿不到
        with pytest.raises(ConflictError):
            with leases.lease(session, 150, "resource_control", ttl_seconds=60):
                pass
        # 接手後停止任務正常結束
        resource._statuses = [{"status": "stopped", "exitstatus": "OK"}]
        resource._on_running = lambda: None
        with leases.lease(
            session, 150, "resource_control", ttl_seconds=60, supersede="shutdown"
        ):
            operations.control("pve", 150, "qemu", "stop")
    # 關機等到逾時就放手、沒走到 onboot 同步；接手的 stop 完成後才寫一次
    assert resource.config_writes == [{"onboot": 0}]


def test_shutdown_timeout_reconcile_writes_onboot_zero_when_task_ok_and_stopped(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """關機逾時放手後，任務成功結束且機器已停下來時，對帳要補寫 onboot=0。"""
    import time

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:pve:1:1:qmshutdown:150:root@pam", [{"status": "running"}], lambda: None
    )
    resource._on_running = lambda: resource._statuses.append({"status": "running"})
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            with pytest.raises(TimeoutError):
                with operations.task_wait_ceiling(0.05):
                    operations.control("pve", 150, "qemu", "shutdown")
    assert resource.config_writes == []

    resource._statuses = [{"status": "stopped", "exitstatus": "OK"}]
    resource._on_running = lambda: None
    resource.guest_status = "stopped"
    deadline = time.monotonic() + 3
    acquired = False
    while time.monotonic() < deadline and not acquired:
        with Session(engine) as other:
            acquired = leases.acquire(other, 150, "snapshot", "competitor", 60)
        if not acquired:
            time.sleep(0.02)
    assert acquired is True
    with Session(engine) as other:
        leases.release(other, 150, "snapshot", "competitor")
    assert resource.config_writes == [{"onboot": 0}]


def test_shutdown_timeout_reconcile_skips_onboot_when_task_failed_and_running(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """關機任務失敗結束、機器仍在執行時，對帳不可補寫 onboot=0。"""
    import time

    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:pve:1:1:qmshutdown:150:root@pam", [{"status": "running"}], lambda: None
    )
    resource._on_running = lambda: resource._statuses.append({"status": "running"})
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            with pytest.raises(TimeoutError):
                with operations.task_wait_ceiling(0.05):
                    operations.control("pve", 150, "qemu", "shutdown")

    resource._statuses = [{"status": "stopped", "exitstatus": "Killed"}]
    resource._on_running = lambda: None
    resource.guest_status = "running"
    deadline = time.monotonic() + 3
    acquired = False
    while time.monotonic() < deadline and not acquired:
        with Session(engine) as other:
            acquired = leases.acquire(other, 150, "snapshot", "competitor", 60)
        if not acquired:
            time.sleep(0.02)
    assert acquired is True
    with Session(engine) as other:
        leases.release(other, 150, "snapshot", "competitor")
    assert resource.config_writes == []


def test_stop_superseding_shutdown_cancels_old_task_before_stop(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """接手時舊關機任務還在跑：先取消它、等它停下來，再送 stop。"""
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:pve:1:1:qmshutdown:150:root@pam", [{"status": "running"}], lambda: None
    )
    resource._on_running = lambda: resource._statuses.append({"status": "running"})
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            with pytest.raises(TimeoutError):
                with operations.task_wait_ceiling(0.05):
                    operations.control("pve", 150, "qemu", "shutdown")

    cancel_state_at_stop: list[list[str]] = []

    def record_stop() -> str:
        cancel_state_at_stop.append(list(resource.cancel_calls))
        return resource.upid

    resource.status.stop.post = record_stop
    with Session(engine) as session:
        with leases.lease(
            session, 150, "resource_control", ttl_seconds=60, supersede="shutdown"
        ):
            operations.control("pve", 150, "qemu", "stop")
    assert resource.cancel_calls == ["delete"]
    assert cancel_state_at_stop == [["delete"]]
    assert resource.config_writes == [{"onboot": 0}]

    # 沒有可接手的關機任務時，一般 stop 不送取消
    with Session(engine) as session:
        with leases.lease(session, 150, "resource_control", ttl_seconds=60):
            operations.control("pve", 150, "qemu", "stop")
    assert resource.cancel_calls == ["delete"]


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
    """A process killed mid-wait leaves context_active=True and an expired row.

    The normal timeout path deactivates the context in ``finally``; restore
    that flag here so the row looks as if the process died before cleanup.
    Once the grace period has passed, reconciliation must still refuse a
    takeover while the UPID runs and settle the fence once PVE stops it.
    """
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource(
        "UPID:start",
        [{"status": "running"} for _ in range(1000)],
        lambda: None,
    )
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)

    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, 150, "resource_control", ttl_seconds=1):
                operations.control(
                    "pve", 150, "qemu", "start", wait_timeout_seconds=0.01
                )

    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        pending = json.loads(row.pending_tasks)
        assert any(item.get("task_id") == "UPID:start" for item in pending)
        for item in pending:
            item["context_active"] = True
        row.pending_tasks = json.dumps(pending)
        row.expires_at = datetime.now(UTC) - timedelta(
            seconds=leases.CONTEXT_GRACE_SECONDS + 1
        )
        raw.add(row)
        raw.commit()

    # Keep reporting the task as running: expiry and the vanished process
    # must not let a competitor take over the VM.
    resource._statuses = [{"status": "running"}]
    resource._on_running = lambda: resource._statuses.append(
        {"status": "running"}
    )
    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is False

    resource._statuses = [{"status": "stopped", "exitstatus": "OK"}]
    resource._on_running = lambda: None
    with Session(engine) as other:
        assert leases.acquire(other, 150, "snapshot", "competitor", 60) is True
        leases.release(other, 150, "snapshot", "competitor")
        leases.ensure_free(other, 150)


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


@pytest.mark.parametrize(
    ("new_operation", "new_owner"),
    [
        ("resource_control", "competitor"),
        ("snapshot", "old-owner"),
        ("snapshot", "competitor"),
    ],
)
def test_replacement_before_pve_submission_is_not_cleared_or_called(
    tmp_path, monkeypatch: pytest.MonkeyPatch, new_operation: str, new_owner: str
) -> None:
    """A replaced row is never released or fenced by the old owner.

    The real repository runs here: both renewal and pending-task writes
    refuse the old owner. Each layer in isolation is checked by
    test_replaced_lease_write_paths_refuse_the_old_owner.
    """
    engine = _lease_engine(tmp_path)
    resource = _FakeTaskResource("UPID:start", [], lambda: None)
    fake = _FakePve(resource)
    _install_fake_pve(monkeypatch, fake, 0.001)
    post_calls: list[None] = []

    def post() -> str:
        post_calls.append(None)
        return "UPID:start"

    resource.status.start.post = post

    with Session(engine) as session:
        with leases.lease(
            session, 150, "resource_control", owner="old-owner", ttl_seconds=60
        ):
            with Session(engine) as raw:
                row = raw.get(ResourceOperationLease, 150)
                assert row is not None
                row.operation = new_operation
                row.owner = new_owner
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
        assert row.operation == new_operation
        assert row.owner == new_owner
        assert row.pending_tasks == "[]"


@pytest.mark.parametrize(
    ("new_operation", "new_owner"),
    [
        ("resource_control", "competitor"),
        ("snapshot", "old-owner"),
        ("snapshot", "competitor"),
    ],
)
def test_replaced_lease_write_paths_refuse_the_old_owner(
    engine: Engine,
    session: Session,
    new_operation: str,
    new_owner: str,
) -> None:
    """The ordinary and fail-closed pending-task writes are owner-scoped.

    ``prepare_task`` renews first, so the end-to-end test above can pass on
    the renewal alone.  Exercise both write paths directly against a
    replaced row: each must refuse and leave the replacement row untouched.
    """
    from app.repositories import resource_operation_lease as lease_repo

    assert leases.acquire(session, 150, "resource_control", "old-owner", 60) is True
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        row.operation = new_operation
        row.owner = new_owner
        row.pending_tasks = "[]"
        row.expires_at = datetime.now(UTC) + timedelta(seconds=60)
        raw.add(row)
        raw.commit()

    entry = {
        "fence_id": "fence-old-owner",
        "task_id": "",
        "node": "pve",
        "unknown": True,
        "active_wait": False,
        "owner": "old-owner",
        "operation": "resource_control",
        "context_active": True,
    }
    assert (
        leases._update_pending_for_vmid(
            session,
            150,
            add=entry,
            owner="old-owner",
            operation="resource_control",
        )
        is False
    )
    assert (
        leases._fail_closed_pending_for_vmid(
            session,
            150,
            owner="old-owner",
            operation="resource_control",
            entry=entry,
        )
        is False
    )
    assert (
        lease_repo.update_pending_tasks(
            session,
            vmid=150,
            expected="[]",
            updated=json.dumps([entry]),
            operation="resource_control",
            owner="old-owner",
        )
        is False
    )
    assert (
        lease_repo.update_pending_tasks_for_owner(
            session,
            vmid=150,
            expected="[]",
            updated=json.dumps([entry]),
            operation="resource_control",
            owner="old-owner",
        )
        is False
    )
    session.rollback()
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 150)
        assert row is not None
        assert row.operation == new_operation
        assert row.owner == new_owner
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


def test_legacy_backfill_migration_logs_fenced_vmids(caplog) -> None:
    """Operators must be able to see which VMIDs the backfill fenced."""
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
        with caplog.at_level(
            logging.WARNING, logger="alembic.runtime.migration"
        ):
            with Operations.context(context):
                backfill_migration.upgrade()

    assert any(
        "vmid=150" in record.message and "operation=old" in record.message
        for record in caplog.records
        if record.name == "alembic.runtime.migration"
    )
    assert not any(
        "vmid=151" in record.message
        for record in caplog.records
        if record.name == "alembic.runtime.migration"
    )
    # Legacy fences are settled by reconciliation, which checks PVE first;
    # the warning must not send an administrator to clear them by hand.
    assert any(
        "vmid=150" in record.message and "Reconciliation settles" in record.message
        for record in caplog.records
        if record.name == "alembic.runtime.migration"
    )
    assert not any(
        "clearing the fence" in record.message
        for record in caplog.records
        if record.name == "alembic.runtime.migration"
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


# ---------------------------------------------------------------------------
# 還原等待逾時的待收尾狀態
# ---------------------------------------------------------------------------


def _restore_fence_pending() -> list[dict]:
    return [
        {
            "fence_id": "fence-1",
            "task_id": "UPID:pve1:restore",
            "node": "pve1",
            "unknown": False,
            "active_wait": False,
            "owner": "restore:abc",
            "operation": "restore",
            "context_active": False,
            "submitted_at": datetime.now(UTC).isoformat(),
        }
    ]


def _seed_expired_restore_lease(
    engine: Engine, *, pending: list[dict]
) -> None:
    with Session(engine) as raw:
        raw.add(
            ResourceOperationLease(
                vmid=150,
                operation="restore",
                owner="restore:abc",
                expires_at=datetime.now(UTC) - timedelta(seconds=700),
                pending_tasks=json.dumps(pending),
            )
        )
        raw.commit()


def test_record_restore_followup_attaches_to_the_restore_fence(
    engine: Engine, session: Session
) -> None:
    _seed_expired_restore_lease(engine, pending=_restore_fence_pending())
    token = leases._current_owner.set("restore:abc")
    try:
        assert (
            leases.record_restore_followup(
                session=session,
                vmid=150,
                followup={"was_running": True, "saved_specs": {"cores": 2}},
            )
            is True
        )
    finally:
        leases._current_owner.reset(token)
    with Session(engine) as raw:
        lease = raw.get(ResourceOperationLease, 150)
        assert lease is not None
        assert json.loads(lease.pending_tasks)[0]["restore_followup"] == {
            "was_running": True,
            "saved_specs": {"cores": 2},
        }


def test_record_restore_followup_without_a_matching_fence_returns_false(
    engine: Engine, session: Session
) -> None:
    _seed_expired_restore_lease(engine, pending=_restore_fence_pending())
    token = leases._current_owner.set("restore:someone-else")
    try:
        assert (
            leases.record_restore_followup(
                session=session, vmid=150, followup={"was_running": True}
            )
            is False
        )
    finally:
        leases._current_owner.reset(token)


def test_reconcile_runs_restore_followup_only_when_requested(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.resource import backup_service, lease_reconcile_service

    pending = _restore_fence_pending()
    pending[0]["restore_followup"] = {
        "node": "pve1",
        "rtype": "qemu",
        "was_running": False,
        "saved_specs": {},
        "volid": "nas1:backup/vm/150/x",
    }
    _seed_expired_restore_lease(engine, pending=pending)
    monkeypatch.setattr(
        lease_reconcile_service,
        "inspect_fence",
        lambda *args, **kwargs: lease_reconcile_service.FenceVerdict(
            lease_reconcile_service.FenceState.SETTLED
        ),
    )
    followups: list[dict] = []
    monkeypatch.setattr(
        backup_service,
        "complete_timed_out_restore",
        lambda **kw: followups.append(kw),
    )

    # 一般查詢路徑（取租約／查占用）不做收尾，也不能把圍欄拿掉
    assert (
        leases._reconcile_pending_tasks(session, vmid=150, pending=pending)
        == (False, False)
    )
    assert followups == []
    with Session(engine) as raw:
        assert raw.get(ResourceOperationLease, 150) is not None

    # 排程的 settle 路徑才執行收尾，成功後圍欄與租約列一併結清
    assert (
        leases._reconcile_pending_tasks(
            session, vmid=150, pending=pending, run_followups=True
        )
        == (True, True)
    )
    assert len(followups) == 1
    assert followups[0]["vmid"] == 150
    assert followups[0]["followup"]["volid"] == "nas1:backup/vm/150/x"
    with Session(engine) as raw:
        assert raw.get(ResourceOperationLease, 150) is None


# ---------------------------------------------------------------------------
# 逾時收尾接手原租約：真的 settle_abandoned_leases + SQLite 租約列
# ---------------------------------------------------------------------------


def _seed_restore_followup_lease(
    engine: Engine,
    *,
    rtype: str = "qemu",
    was_running: bool = True,
    attempts: int | None = None,
) -> dict:
    pending = [
        {
            "fence_id": "fence-restore",
            "task_id": "UPID:pve1:123:qmrestore:150:0:",
            "node": "pve1",
            "unknown": False,
            "active_wait": False,
            "owner": "restore:abc",
            "operation": "restore",
            "context_active": False,
            "submitted_at": datetime.now(UTC).isoformat(),
            "restore_followup": {
                "node": "pve1",
                "rtype": rtype,
                "was_running": was_running,
                "saved_specs": {},
                "volid": "nas1:backup/vm/150/x",
                "user_id": str(uuid.uuid4()),
            },
        }
    ]
    if attempts is not None:
        pending[0]["restore_followup_attempts"] = attempts
    with Session(engine) as raw:
        raw.add(
            ResourceOperationLease(
                vmid=150,
                operation="restore",
                owner="restore:abc",
                expires_at=datetime.now(UTC) - timedelta(seconds=700),
                pending_tasks=json.dumps(pending),
            )
        )
        raw.commit()
    return pending


def _patch_restore_followup_pve(
    monkeypatch: pytest.MonkeyPatch,
    engine: Engine,
    events: list,
    audits: list,
    *,
    exitstatus: str = "OK",
    status: str = "stopped",
) -> None:
    from app.services.resource import backup_service, reset_service
    from app.services.vm import gpu_change_runner

    monkeypatch.setattr(
        leases,
        "_task_status",
        lambda node, task_id: {"status": "stopped", "exitstatus": exitstatus},
    )
    pve = backup_service.proxmox_service
    monkeypatch.setattr(
        pve,
        "sync_onboot",
        lambda node, vmid, rtype, action: events.append(("sync_onboot", action)),
    )
    monkeypatch.setattr(
        pve, "get_status", lambda node, vmid, rtype: {"status": status}
    )
    monkeypatch.setattr(
        pve,
        "control",
        lambda node, vmid, rtype, action, **kw: events.append(("control", action)),
    )
    monkeypatch.setattr(pve, "get_config", lambda node, vmid, rtype: {})
    monkeypatch.setattr(
        pve, "update_config", lambda *args, **kw: events.append(("update_config", kw))
    )
    monkeypatch.setattr(
        backup_service,
        "_audit_task",
        lambda vmid, user_id, **kw: audits.append(kw),
    )
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: events.append(("host_key", vmid)),
    )
    monkeypatch.setattr(gpu_change_runner, "_open_session", lambda: Session(engine))


@pytest.mark.real_gpu_restore
def test_settle_restore_followup_restores_gpus_before_start(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QEMU 收尾要接手原租約：顯卡恢復真的執行，而且在開機之前。"""
    from app.services.vm import gpu_change_runner

    _user_and_resource(session)
    _seed_restore_followup_lease(engine)
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(monkeypatch, engine, events, audits)
    real_unlocked = gpu_change_runner._restore_intended_gpus_unlocked

    def _tracking(node: str, vmid: int):
        events.append(("gpu_unlocked", vmid))
        return real_unlocked(node, vmid)

    monkeypatch.setattr(
        gpu_change_runner, "_restore_intended_gpus_unlocked", _tracking
    )
    leases.settle_abandoned_leases(session)
    assert ("gpu_unlocked", 150) in events
    assert ("control", "start") in events
    assert events.index(("gpu_unlocked", 150)) < events.index(("control", "start"))
    with Session(engine) as raw:
        assert raw.get(ResourceOperationLease, 150) is None


def test_settle_restore_followup_lxc_writes_login_password_after_start(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LXC 收尾開機後要真的寫入平台金鑰與已記錄的登入密碼。"""
    user = User(
        email="lxc-owner@example.com", hashed_password="x", role=UserRole.student
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    session.add(
        Resource(
            vmid=150,
            user_id=user.id,
            environment_type="lab",
            ssh_public_key="ssh-ed25519 AAAAplatform",
            login_password_pending_encrypted=encrypt_value("Secret12345"),
            created_at=datetime.now(UTC),
        )
    )
    session.commit()
    _seed_restore_followup_lease(engine, rtype="lxc")
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(monkeypatch, engine, events, audits)
    monkeypatch.setattr(
        clone_service,
        "inject_lxc_platform_key",
        lambda node, vmid, key: events.append(("inject_key", vmid)) or True,
    )
    monkeypatch.setattr(
        clone_service,
        "set_lxc_root_password",
        lambda node, vmid, secret, hashed=False: events.append(
            ("set_password", vmid, secret, hashed)
        )
        or True,
    )
    leases.settle_abandoned_leases(session)
    assert ("control", "start") in events
    assert ("inject_key", 150) in events
    assert ("set_password", 150, "Secret12345", False) in events
    assert events.index(("control", "start")) < events.index(("inject_key", 150))
    with Session(engine) as raw:
        assert raw.get(ResourceOperationLease, 150) is None


def test_settle_restore_followup_failed_exitstatus_does_not_start(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """還原任務以失敗結束：不可開機，稽核也不是 ok。"""
    _user_and_resource(session)
    _seed_restore_followup_lease(engine)
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(
        monkeypatch, engine, events, audits, exitstatus="unable to restore: disk full"
    )
    leases.settle_abandoned_leases(session)
    assert ("control", "start") not in events
    assert audits and audits[-1]["ok"] is False
    with Session(engine) as raw:
        assert raw.get(ResourceOperationLease, 150) is None


def test_settle_restore_followup_held_machine_does_not_start(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """收尾前重新檢查挖礦扣留：被扣留的機器不可開機。"""
    user, _resource = _user_and_resource(session)
    session.add(
        MiningIncident(
            vmid=150,
            user_id=user.id,
            node="pve1",
            resource_type="qemu",
            avg_cpu=99.0,
            window_hours=1,
            status=MiningIncidentStatus.suspended,
            detected_at=datetime.now(UTC),
        )
    )
    session.commit()
    monkeypatch.setattr(mining_guard, "hold_status", _REAL_HOLD_STATUS)
    _seed_restore_followup_lease(engine)
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(monkeypatch, engine, events, audits)
    leases.settle_abandoned_leases(session)
    assert ("control", "start") not in events


def test_settle_restore_followup_trashed_machine_does_not_start(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在資源回收桶裡的機器收尾不可開機。"""
    _user, resource = _user_and_resource(session)
    resource.trashed_at = datetime.now(UTC)
    session.add(resource)
    session.commit()
    _seed_restore_followup_lease(engine)
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(monkeypatch, engine, events, audits)
    leases.settle_abandoned_leases(session)
    assert ("control", "start") not in events


def test_settle_restore_followup_failure_keeps_fence_and_counts_attempt(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """收尾失敗時圍欄留著，嘗試次數記在圍欄上。"""
    from app.services.resource import backup_service

    _user_and_resource(session)
    _seed_restore_followup_lease(engine)
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(monkeypatch, engine, events, audits)
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "get_status",
        lambda *args, **kw: (_ for _ in ()).throw(RuntimeError("PVE down")),
    )
    leases.settle_abandoned_leases(session)
    with Session(engine) as raw:
        lease = raw.get(ResourceOperationLease, 150)
        assert lease is not None
        assert json.loads(lease.pending_tasks)[0]["restore_followup_attempts"] == 1


def test_settle_restore_followup_releases_fence_at_attempt_cap(
    engine: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """連續失敗到上限就放掉圍欄，不要無限重試一直鎖住機器。"""
    from app.services.resource import backup_service

    _user_and_resource(session)
    _seed_restore_followup_lease(
        engine, attempts=leases._RESTORE_FOLLOWUP_MAX_ATTEMPTS - 1
    )
    events: list = []
    audits: list = []
    _patch_restore_followup_pve(monkeypatch, engine, events, audits)
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "get_status",
        lambda *args, **kw: (_ for _ in ()).throw(RuntimeError("PVE down")),
    )
    leases.settle_abandoned_leases(session)
    with Session(engine) as raw:
        assert raw.get(ResourceOperationLease, 150) is None
