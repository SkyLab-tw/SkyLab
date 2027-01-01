"""Coverage tests for app.services.resource.deletion_service."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from app.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.models import DeletionRequest, DeletionRequestStatus, MiningIncidentStatus
from app.services.resource import deletion_service
from app.services.security import mining_guard

_NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


def _request(
    *,
    status: DeletionRequestStatus = DeletionRequestStatus.pending,
    node: str | None = "pve1",
    resource_type: str | None = "lxc",
    resource_vmid: int | None = 150,
    created_at: datetime = _NOW,
) -> DeletionRequest:
    return DeletionRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        vmid=150,
        resource_vmid=resource_vmid,
        name="ct-150",
        node=node,
        resource_type=resource_type,
        status=status,
        created_at=created_at,
    )


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def first(self) -> Any:
        return self._value

    def all(self) -> Any:
        return self._value


class _FakeSession:
    """Minimal session double: queued exec results, a get map, counters."""

    def __init__(
        self,
        *,
        exec_results: list[Any] | None = None,
        get_map: dict[Any, Any] | None = None,
        rowcount: int = 1,
        commit_error: Exception | None = None,
        rollback_error: Exception | None = None,
    ) -> None:
        self.exec_results = list(exec_results or [])
        self.get_map = get_map or {}
        self.rowcount = rowcount
        self.commit_error = commit_error
        self.rollback_error = rollback_error
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.refreshed: list[Any] = []
        self.executed: list[Any] = []

    def exec(self, _stmt: Any) -> _Result:
        return _Result(self.exec_results.pop(0))

    def execute(self, stmt: Any) -> SimpleNamespace:
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=self.rowcount)

    def get(self, _model: Any, key: Any) -> Any:
        value = self.get_map.get(key)
        if isinstance(value, Exception):
            raise value
        return value

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1
        if self.commit_error is not None:
            err, self.commit_error = self.commit_error, None
            raise err

    def rollback(self) -> None:
        self.rollbacks += 1
        if self.rollback_error is not None:
            raise self.rollback_error

    def refresh(self, obj: Any) -> None:
        self.refreshed.append(obj)

    # context manager support for ``with Session(engine) as session``
    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deletion_service, "_utc_now", lambda: _NOW)


# ── helpers: presence check / template guard / queue / worker ─────────────


def _patch_connections(monkeypatch: pytest.MonkeyPatch, ids: list[int | None]) -> None:
    monkeypatch.setattr(
        deletion_service.proxmox_connection_repo,
        "get_all_connections",
        lambda _s: [SimpleNamespace(id=i) for i in ids],
    )


def test_ensure_absent_passes_when_vmid_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_connections(monkeypatch, [])
    asked: list[Any] = []

    def _find(vmid: int, ids: list[Any]) -> None:
        asked.append(ids)
        return None

    monkeypatch.setattr(
        deletion_service.proxmox_service, "find_vmid_on_connections", _find
    )
    deletion_service.ensure_vm_absent_everywhere(_FakeSession(), 150)  # type: ignore[arg-type]
    assert asked == [[None]]


# ── create_deletion_request ────────────────────────────────────────────────


def _integrity_error() -> IntegrityError:
    return IntegrityError("insert", {}, Exception("duplicate"))


def test_create_deletion_request_inserts_new_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deletion_service.resource_repo, "linked_resource_vmid", lambda _s, v: v
    )
    session = _FakeSession(exec_results=[None])
    req = deletion_service.create_deletion_request(
        session=session,  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
        vmid=150,
        resource_info={"name": "ct", "node": "pve1", "type": "lxc"},
    )
    assert req.status == DeletionRequestStatus.pending
    assert req.resource_vmid == 150
    assert req.node == "pve1"
    assert session.commits == 1
    assert session.refreshed == [req]


def test_create_deletion_request_integrity_race_returns_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deletion_service.resource_repo, "linked_resource_vmid", lambda _s, _v: None
    )
    winner = _request()
    session = _FakeSession(exec_results=[None, winner], commit_error=_integrity_error())
    req = deletion_service.create_deletion_request(
        session=session,  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
        vmid=150,
        resource_info={},
    )
    assert req is winner
    assert session.rollbacks == 1


def test_create_deletion_request_integrity_error_without_winner_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deletion_service.resource_repo, "linked_resource_vmid", lambda _s, _v: None
    )
    session = _FakeSession(exec_results=[None, None], commit_error=_integrity_error())
    with pytest.raises(IntegrityError):
        deletion_service.create_deletion_request(
            session=session,  # type: ignore[arg-type]
            user_id=uuid.uuid4(),
            vmid=150,
            resource_info={},
        )
    assert session.rollbacks == 1


# ── _ensure_not_template_update_temp_vm ───────────────────────────────────


# ── request_deletion ───────────────────────────────────────────────────────


_USER = SimpleNamespace(id=uuid.uuid4(), email="u@example.com")


def _patch_request_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_resource: Any,
    is_admin: bool,
    find: Any,
) -> dict[str, Any]:
    state: dict[str, Any] = {"enqueued": [], "created": []}
    monkeypatch.setattr(
        deletion_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kw: db_resource,
    )
    # 查不到資料列時會先確認是不是在資源回收桶裡；這裡的機器都不在
    monkeypatch.setattr(
        deletion_service.resource_repo, "is_resource_trashed", lambda **_kw: False
    )
    monkeypatch.setattr(
        deletion_service, "can_bypass_resource_ownership", lambda _u: is_admin
    )

    def _find(vmid: int) -> dict[str, Any]:
        if isinstance(find, Exception):
            raise find
        return find

    monkeypatch.setattr(deletion_service.proxmox_service, "find_resource", _find)
    return state


def test_request_deletion_admin_orphan_without_db_record_nothing_to_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_request_deps(
        monkeypatch,
        db_resource=None,
        is_admin=True,
        find=NotFoundError("gone"),
    )
    result = deletion_service.request_deletion(
        session=_FakeSession(),  # type: ignore[arg-type]
        user=_USER,  # type: ignore[arg-type]
        vmid=150,
    )
    assert result.status == DeletionRequestStatus.completed
    assert result.vmid == 150


def test_request_deletion_refuses_platform_template_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 平台範本的母機在 PVE 端是沒有資源紀錄的一般機器，不能從資源頁刪
    _patch_request_deps(
        monkeypatch,
        db_resource=None,
        is_admin=True,
        find={"vmid": 213},
    )
    monkeypatch.setattr(
        deletion_service.proxmox_service, "platform_template_vmids", lambda: {213}
    )
    with pytest.raises(ConflictError):
        deletion_service.request_deletion(
            session=_FakeSession(),  # type: ignore[arg-type]
            user=_USER,  # type: ignore[arg-type]
            vmid=213,
        )


def test_request_deletion_non_admin_without_management_rights_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_request_deps(
        monkeypatch,
        db_resource=SimpleNamespace(vmid=150, environment_type=None),
        is_admin=False,
        find={"vmid": 150},
    )

    def _deny(**_kw: Any) -> None:
        raise PermissionDeniedError("no")

    monkeypatch.setattr(deletion_service, "require_resource_management", _deny)
    with pytest.raises(PermissionDeniedError):
        deletion_service.request_deletion(
            session=_FakeSession(),  # type: ignore[arg-type]
            user=_USER,  # type: ignore[arg-type]
            vmid=150,
        )


def test_request_deletion_queues_and_enqueues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 平台上登記的機器是移到資源回收桶；管理員刪 PVE 上有、平台沒登記的機器
    # 沒有資料列可以標記，仍直接排進刪除佇列
    _patch_request_deps(
        monkeypatch,
        db_resource=None,
        is_admin=True,
        find={"vmid": 150, "node": "pve1", "type": "lxc", "name": "ct"},
    )
    req = _request()
    created_kwargs: list[dict[str, Any]] = []

    def _create(**kwargs: Any) -> DeletionRequest:
        created_kwargs.append(kwargs)
        return req

    enqueued: list[DeletionRequest] = []
    monkeypatch.setattr(deletion_service, "create_deletion_request", _create)
    monkeypatch.setattr(
        deletion_service,
        "enqueue_processing",
        lambda **kw: enqueued.append(kw["req"]),
    )
    # 未結挖礦事件守衛有專門的測試，這裡只測入列順序
    monkeypatch.setattr(
        deletion_service, "_ensure_no_open_mining_incident", lambda *a, **k: None
    )
    result = deletion_service.request_deletion(
        # 租約內會查一次有沒有正在轉成範本的範本列：這裡沒有
        session=_FakeSession(exec_results=[None]),  # type: ignore[arg-type]
        user=_USER,  # type: ignore[arg-type]
        vmid=150,
        purge=False,
        force=True,
    )
    assert result.id == req.id
    assert result.status == DeletionRequestStatus.pending
    assert result.message == "Deletion request queued"
    assert enqueued == [req]
    assert created_kwargs[0]["purge"] is False
    assert created_kwargs[0]["force"] is True


def test_request_deletion_denied_before_taking_a_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 無權限者不該先寫入一筆 delete 租約：權限檢查要在租約之外
    _patch_request_deps(
        monkeypatch,
        db_resource=SimpleNamespace(
            vmid=150,
            allocation_scope="personal",
            teaching_class_id=None,
            request_id=None,
            environment_type=None,
        ),
        is_admin=False,
        find={"vmid": 150},
    )

    def _deny(**_kw: Any) -> None:
        raise PermissionDeniedError("no")

    lease_calls: list[Any] = []

    def _lease(*_args: Any, **_kwargs: Any) -> Any:
        lease_calls.append(_args)
        raise AssertionError("lease must not be taken before the permission check")

    monkeypatch.setattr(deletion_service, "require_resource_management", _deny)
    monkeypatch.setattr(deletion_service.operation_lease_service, "lease", _lease)
    with pytest.raises(PermissionDeniedError):
        deletion_service.request_deletion(
            session=_FakeSession(),  # type: ignore[arg-type]
            user=_USER,  # type: ignore[arg-type]
            vmid=150,
        )
    assert lease_calls == []


def test_request_deletion_unknown_vmid_before_taking_a_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 非管理員查不到的 VMID 回 404，不該先佔用那台機器的租約
    _patch_request_deps(
        monkeypatch, db_resource=None, is_admin=False, find={"vmid": 150}
    )
    lease_calls: list[Any] = []

    def _lease(*_args: Any, **_kwargs: Any) -> Any:
        lease_calls.append(_args)
        raise AssertionError("lease must not be taken for an unknown vmid")

    monkeypatch.setattr(deletion_service.operation_lease_service, "lease", _lease)
    with pytest.raises(NotFoundError):
        deletion_service.request_deletion(
            session=_FakeSession(),  # type: ignore[arg-type]
            user=_USER,  # type: ignore[arg-type]
            vmid=150,
        )
    assert lease_calls == []


def test_request_deletion_refuses_machine_being_converted_to_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 正在轉成範本（範本列 creating）的機器不能移進回收桶
    _patch_request_deps(
        monkeypatch,
        db_resource=SimpleNamespace(
            vmid=150,
            allocation_scope="personal",
            teaching_class_id=None,
            request_id=None,
            environment_type=None,
        ),
        is_admin=True,
        find={"vmid": 150, "node": "pve1", "type": "lxc", "name": "ct"},
    )
    trashed: list[Any] = []
    monkeypatch.setattr(
        deletion_service.machine_trash,
        "move_to_trash",
        lambda **kw: trashed.append(kw),
    )
    session = _FakeSession(
        # _find_active 沒有進行中的單；接著查到 creating 的範本列
        exec_results=[None, uuid.uuid4()]
    )
    with pytest.raises(ConflictError):
        deletion_service.request_deletion(
            session=session,  # type: ignore[arg-type]
            user=_USER,  # type: ignore[arg-type]
            vmid=150,
        )
    assert trashed == []


def test_request_deletion_refuses_unregistered_machine_being_converted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 平台沒登記但正在轉成範本的機器也不能排進刪除佇列
    _patch_request_deps(
        monkeypatch,
        db_resource=None,
        is_admin=True,
        find={"vmid": 150, "node": "pve1", "type": "lxc", "name": "ct"},
    )
    monkeypatch.setattr(
        deletion_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    created: list[Any] = []
    monkeypatch.setattr(
        deletion_service, "create_deletion_request", lambda **kw: created.append(kw)
    )
    monkeypatch.setattr(
        deletion_service, "_ensure_no_open_mining_incident", lambda *a, **k: None
    )
    session = _FakeSession(exec_results=[uuid.uuid4()])
    with pytest.raises(ConflictError):
        deletion_service.request_deletion(
            session=session,  # type: ignore[arg-type]
            user=_USER,  # type: ignore[arg-type]
            vmid=150,
        )
    assert created == []


def test_request_deletion_enqueues_after_lease_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 入列要在租約釋放之後：REDIS_ENABLED=false 時本機 runner 會複製
    # contextvars，租約還在時入列的背景任務會繼承已釋放的租約而回 409
    _patch_request_deps(
        monkeypatch,
        db_resource=None,
        is_admin=True,
        find={"vmid": 150, "node": "pve1", "type": "lxc", "name": "ct"},
    )
    monkeypatch.setattr(
        deletion_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    req = _request()
    monkeypatch.setattr(deletion_service, "create_deletion_request", lambda **_kw: req)
    owners: list[Any] = []

    def _enqueue(**kw: Any) -> None:
        owners.append(deletion_service.operation_lease_service.current_owner())

    monkeypatch.setattr(deletion_service, "enqueue_processing", _enqueue)
    monkeypatch.setattr(
        deletion_service, "_ensure_no_open_mining_incident", lambda *a, **k: None
    )
    result = deletion_service.request_deletion(
        session=_FakeSession(exec_results=[None]),  # type: ignore[arg-type]
        user=_USER,  # type: ignore[arg-type]
        vmid=150,
    )
    assert result.id == req.id
    assert owners == [None]


def _trashed_resource(*, trashed_at: Any = _NOW) -> SimpleNamespace:
    return SimpleNamespace(
        vmid=150,
        user_id=uuid.uuid4(),
        trashed_at=trashed_at,
        trash_snapshot={"name": "ct-150", "request": None},
    )


def test_purge_aborts_when_machine_restored_during_pve_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PVE 查完鎖住重讀後發現已經還原（trashed_at 是 NULL）：不排永久刪除
    monkeypatch.setattr(
        deletion_service, "_ensure_no_open_mining_incident", lambda *a, **k: None
    )
    resource = _trashed_resource()
    restored = _trashed_resource(trashed_at=None)
    monkeypatch.setattr(
        deletion_service.proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "lxc"},
    )
    calls: list[str] = []
    monkeypatch.setattr(
        deletion_service.machine_trash,
        "restore_machine",
        lambda **_kw: calls.append("restore"),
    )
    monkeypatch.setattr(
        deletion_service,
        "create_deletion_request",
        lambda **_kw: calls.append("create"),
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda **_kw: calls.append("enqueue")
    )
    session = _FakeSession(exec_results=[restored])
    with pytest.raises(NotFoundError):
        deletion_service.purge_trashed_machine(
            session=session,  # type: ignore[arg-type]
            resource=resource,  # type: ignore[arg-type]
            actor_id=uuid.uuid4(),
        )
    assert calls == []


def test_purge_gone_machine_clears_bin_without_restoring_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 機器已經不在 PVE 上：只清回收桶標記，申請單維持已消耗，不還原
    monkeypatch.setattr(
        deletion_service, "_ensure_no_open_mining_incident", lambda *a, **k: None
    )
    resource = _trashed_resource()

    def _gone(vmid: int) -> dict[str, Any]:
        raise NotFoundError("gone")

    monkeypatch.setattr(deletion_service.proxmox_service, "find_resource", _gone)
    monkeypatch.setattr(
        deletion_service, "ensure_vm_absent_everywhere", lambda *_a, **_kw: None
    )
    restored_calls: list[Any] = []
    monkeypatch.setattr(
        deletion_service.machine_trash,
        "restore_machine",
        lambda **kw: restored_calls.append(kw),
    )
    orphan_calls: list[Any] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete_orphan_db_record",
        lambda **kw: orphan_calls.append(kw),
    )
    session = _FakeSession(exec_results=[resource])
    result = deletion_service.purge_trashed_machine(
        session=session,  # type: ignore[arg-type]
        resource=resource,  # type: ignore[arg-type]
        actor_id=uuid.uuid4(),
    )
    assert result.status == DeletionRequestStatus.completed
    assert restored_calls == []
    assert resource.trashed_at is None
    assert resource.trash_snapshot is None
    assert len(orphan_calls) == 1
    assert session.commits == 1


def test_purge_queues_deletion_in_same_transaction_as_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 移出回收桶與建立刪除單在同一個交易裡：restore 只 flush，
    # create_deletion_request 之後的 commit 才一起落地
    monkeypatch.setattr(
        deletion_service, "_ensure_no_open_mining_incident", lambda *a, **k: None
    )
    resource = _trashed_resource()
    monkeypatch.setattr(
        deletion_service.proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "lxc", "name": "ct"},
    )
    order: list[str] = []

    def _restore(**_kw: Any) -> None:
        order.append("restore")
        resource.trashed_at = None

    monkeypatch.setattr(deletion_service.machine_trash, "restore_machine", _restore)
    req = _request()
    monkeypatch.setattr(
        deletion_service,
        "create_deletion_request",
        lambda **_kw: order.append("create") or req,
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda **_kw: order.append("enqueue")
    )
    session = _FakeSession(exec_results=[resource])
    result = deletion_service.purge_trashed_machine(
        session=session,  # type: ignore[arg-type]
        resource=resource,  # type: ignore[arg-type]
        actor_id=uuid.uuid4(),
    )
    assert result.id == req.id
    assert order == ["restore", "create", "enqueue"]
    assert session.commits == 1


def test_purge_trashed_machine_blocks_held_machine_before_pve_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 因疑似挖礦被扣住的機器永久刪除會連存證快照一起清掉：非管理員在
    # 動 PVE 之前就被擋下，不排刪除單、不移出回收桶。
    monkeypatch.setattr(
        mining_guard,
        "hold_status",
        lambda _session, _vmid: MiningIncidentStatus.suspended,
    )
    calls: list[str] = []
    monkeypatch.setattr(
        deletion_service.proxmox_service,
        "find_resource",
        lambda vmid: calls.append("find") or {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda **_kw: calls.append("enqueue")
    )
    with pytest.raises(ConflictError):
        deletion_service.purge_trashed_machine(
            session=_FakeSession(),  # type: ignore[arg-type]
            resource=_trashed_resource(),  # type: ignore[arg-type]
            actor_id=uuid.uuid4(),
        )
    assert calls == []


def _purge_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    detected_at: datetime = _NOW,
    actor_role: Any = None,
) -> Any:
    """真 SQLite 的回收桶機器與未結案 detected 事件；回傳 (session, resource, actor)。"""
    from sqlmodel import Session, SQLModel, create_engine

    import app.models  # noqa: F401  (create_all 要看得到全部的表)
    from app.models import MiningIncident, Resource, User, UserRole

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    owner = User(email="owner@example.com", hashed_password="x")
    session.add(owner)
    session.commit()
    session.refresh(owner)
    resource = Resource(
        vmid=150,
        user_id=owner.id,
        environment_type="lab",
        created_at=_NOW - timedelta(days=1),
        trashed_at=_NOW,
    )
    session.add(resource)
    session.add(
        MiningIncident(
            vmid=150,
            user_id=owner.id,
            node="pve1",
            resource_type="lxc",
            avg_cpu=97.5,
            window_hours=6,
            status=MiningIncidentStatus.detected,
            detected_at=detected_at,
        )
    )
    actor = owner
    if actor_role is not None:
        actor = User(email="admin@example.com", hashed_password="x", role=actor_role)
        session.add(actor)
    session.commit()
    session.refresh(resource)
    if actor is not owner:
        session.refresh(actor)
    calls: list[str] = []
    monkeypatch.setattr(
        deletion_service.proxmox_service,
        "find_resource",
        lambda vmid: (
            calls.append("find") or {"vmid": vmid, "node": "pve1", "type": "lxc"}
        ),
    )
    monkeypatch.setattr(
        deletion_service, "enqueue_processing", lambda **_kw: calls.append("enqueue")
    )
    return session, resource, actor, calls


def test_purge_blocks_detected_open_incident_for_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 停在 detected 的事件機器還在跑、mining_guard 不擋，永久刪除一樣
    # 會清掉存證：擁有者進 PVE 查詢前就被擋下。
    session, resource, actor, calls = _purge_harness(monkeypatch)
    with pytest.raises(ConflictError):
        deletion_service.purge_trashed_machine(
            session=session, resource=resource, actor_id=actor.id
        )
    assert calls == []
    assert resource.trashed_at is not None


def test_purge_admin_can_override_open_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.models import UserRole

    session, resource, actor, calls = _purge_harness(
        monkeypatch, actor_role=UserRole.admin
    )
    result = deletion_service.purge_trashed_machine(
        session=session, resource=resource, actor_id=actor.id
    )
    assert result.status == DeletionRequestStatus.pending
    assert calls == ["find", "enqueue"]


def test_purge_allows_incident_of_previous_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 舊事件偵測早於現有資源列建立：不算這台的未結案，照常永久刪除
    session, resource, actor, calls = _purge_harness(
        monkeypatch, detected_at=_NOW - timedelta(days=30)
    )
    result = deletion_service.purge_trashed_machine(
        session=session, resource=resource, actor_id=actor.id
    )
    assert result.status == DeletionRequestStatus.pending
    assert calls == ["find", "enqueue"]


def test_list_active_for_vmids_empty_short_circuits() -> None:
    assert (
        deletion_service.list_active_for_vmids(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmids=[],
        )
        == {}
    )


# ── _execute_deletion ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status",
    [
        DeletionRequestStatus.cancelled,
        DeletionRequestStatus.completed,
        DeletionRequestStatus.failed,
    ],
)
def test_execute_deletion_skips_non_active_requests(
    status: DeletionRequestStatus,
) -> None:
    req = _request(status=status)
    session = _FakeSession()
    deletion_service._execute_deletion(session, req)  # type: ignore[arg-type]
    assert session.commits == 0
    assert req.status == status


def test_execute_deletion_missing_snapshot_marks_failed() -> None:
    req = _request(status=DeletionRequestStatus.running, node=None)
    session = _FakeSession(exec_results=[None])
    deletion_service._execute_deletion(session, req, own_retry=True)  # type: ignore[arg-type]
    assert req.status == DeletionRequestStatus.failed
    assert "missing node/resource_type" in (req.error_message or "")
    assert req.completed_at == _NOW
    assert session.commits == 1


def _patch_proxmox_status(
    monkeypatch: pytest.MonkeyPatch, status: dict[str, Any] | Exception
) -> None:
    from app.services.proxmox import proxmox_service

    def _get_status(_node: str, _vmid: int, _type: str) -> dict[str, Any]:
        if isinstance(status, Exception):
            raise status
        return status

    monkeypatch.setattr(proxmox_service, "get_status", _get_status)


def test_execute_deletion_claims_pending_and_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request()
    fresh = _request(status=DeletionRequestStatus.running)
    fresh.id = req.id
    # resource exists, belongs to this request (created before it)
    resource = SimpleNamespace(created_at=_NOW - timedelta(days=1), user_id=req.user_id)
    session = _FakeSession(exec_results=[resource], get_map={req.id: fresh})
    _patch_proxmox_status(monkeypatch, {"status": "running"})
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda **kw: seen.append(kw),
    )

    deletion_service._execute_deletion(session, req)  # type: ignore[arg-type]

    assert seen[0]["resource_info"]["status"] == "running"
    assert seen[0]["resource_info"]["node"] == "pve1"
    assert fresh.status == DeletionRequestStatus.completed
    assert fresh.completed_at == _NOW
    # claim commit + completion commit
    assert session.commits == 2


def test_execute_deletion_status_lookup_failure_still_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request(status=DeletionRequestStatus.running)
    session = _FakeSession(exec_results=[None], get_map={})
    _patch_proxmox_status(monkeypatch, RuntimeError("pve down"))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda **kw: seen.append(kw),
    )

    # fresh row vanished (None) → returns without finalizing
    deletion_service._execute_deletion(session, req, own_retry=True)  # type: ignore[arg-type]

    assert seen[0]["resource_info"]["status"] == ""
    assert session.commits == 0


def test_execute_deletion_cancelled_during_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request(status=DeletionRequestStatus.running)
    fresh = _request(status=DeletionRequestStatus.cancelled)
    session = _FakeSession(exec_results=[None], get_map={req.id: fresh})
    _patch_proxmox_status(monkeypatch, {})
    monkeypatch.setattr(deletion_service.resource_service, "delete", lambda **_kw: None)

    deletion_service._execute_deletion(session, req, own_retry=True)  # type: ignore[arg-type]

    assert fresh.status == DeletionRequestStatus.cancelled
    assert session.commits == 0


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_execute_deletion_delete_failure_rolls_back_and_reraises(
    monkeypatch: pytest.MonkeyPatch, rollback_fails: bool
) -> None:
    req = _request(status=DeletionRequestStatus.running)
    session = _FakeSession(
        exec_results=[None],
        rollback_error=RuntimeError("rollback broke") if rollback_fails else None,
    )
    _patch_proxmox_status(monkeypatch, {"status": "stopped"})

    def _boom(**_kw: Any) -> None:
        raise RuntimeError("delete failed")

    monkeypatch.setattr(deletion_service.resource_service, "delete", _boom)

    with pytest.raises(RuntimeError, match="delete failed"):
        deletion_service._execute_deletion(session, req, own_retry=True)  # type: ignore[arg-type]
    assert session.rollbacks == 1
    assert req.status == DeletionRequestStatus.running


# ── process_one_request ────────────────────────────────────────────────────


def _patch_sessions(
    monkeypatch: pytest.MonkeyPatch, sessions: list[_FakeSession]
) -> list[_FakeSession]:
    queue = list(sessions)
    monkeypatch.setattr(deletion_service, "Session", lambda _engine: queue.pop(0))
    return queue


def test_process_one_request_missing_row_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remaining = _patch_sessions(monkeypatch, [_FakeSession()])
    deletion_service.process_one_request(uuid.uuid4())
    assert remaining == []


def test_process_one_request_terminal_row_aborts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request(status=DeletionRequestStatus.completed)
    remaining = _patch_sessions(monkeypatch, [_FakeSession(get_map={req.id: req})])
    called: list[Any] = []
    monkeypatch.setattr(
        deletion_service, "_execute_deletion", lambda *a: called.append(a)
    )
    deletion_service.process_one_request(req.id)
    assert called == []
    assert remaining == []


def test_process_one_request_success_on_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request()
    _patch_sessions(monkeypatch, [_FakeSession(get_map={req.id: req})])
    called: list[Any] = []
    monkeypatch.setattr(
        deletion_service,
        "_execute_deletion",
        lambda _s, r, **_kw: called.append(r),
    )
    deletion_service.process_one_request(req.id)
    assert called == [req]


def test_process_one_request_retries_then_marks_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 從 pending 開始：第一次嘗試由執行端認領成 running 後才拋錯，
    # 重試是「自己認領後的重試」，不是第一次就讀到別人認領的單。
    req = _request()
    final = _FakeSession(get_map={req.id: req})
    _patch_sessions(
        monkeypatch,
        [
            _FakeSession(get_map={req.id: req}),
            _FakeSession(get_map={req.id: req}),
            final,
        ],
    )
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    flags: list[bool | None] = []

    def _boom(_s: Any, r: Any, **kw: Any) -> None:
        flags.append(kw.get("own_retry"))
        r.status = DeletionRequestStatus.running
        r.started_at = _NOW
        raise RuntimeError("x" * 3000)

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_one_request(
        req.id, max_retries=1, retry_delay=200.0, retry_backoff=2.0
    )

    assert flags == [False, True]
    assert sleeps == [200.0]
    assert req.status == DeletionRequestStatus.failed
    assert req.error_message == "x" * 2000
    assert req.completed_at == _NOW
    assert final.commits == 1


@pytest.mark.parametrize(
    "final_value",
    [
        None,
        DeletionRequestStatus.cancelled,
        DeletionRequestStatus.completed,
        DeletionRequestStatus.failed,
    ],
)
def test_process_one_request_exhausted_respects_final_state(
    monkeypatch: pytest.MonkeyPatch, final_value: DeletionRequestStatus | None
) -> None:
    # 從 pending 開始，執行端認領成 running 後拋錯；重試耗盡時收尾
    # 要尊重收尾那一刻讀到的最終狀態，不把已結束的單蓋成 failed。
    req = _request()
    final_req: DeletionRequest | None = None
    if final_value is None:
        final = _FakeSession()
    else:
        final_req = _request(status=final_value)
        final = _FakeSession(get_map={req.id: final_req})
    _patch_sessions(monkeypatch, [_FakeSession(get_map={req.id: req}), final])
    monkeypatch.setattr("time.sleep", lambda _d: None)
    calls: list[Any] = []

    def _boom(_s: Any, r: Any, **_kw: Any) -> None:
        calls.append(r)
        r.status = DeletionRequestStatus.running
        r.started_at = _NOW
        raise RuntimeError("nope")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_one_request(req.id, max_retries=0, retry_delay=-5)

    assert len(calls) == 1
    assert final.commits == 0
    assert req.status == DeletionRequestStatus.running
    if final_req is not None:
        assert final_req.status == final_value


def test_process_one_request_does_not_delete_running_claimed_by_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 第一次讀到就是別人認領的 running：不重試、不開第二個 session，
    # 真正的 _execute_deletion 直接退出，不刪、不改狀態。
    req = _request(status=DeletionRequestStatus.running)
    req.started_at = _NOW - timedelta(hours=1)
    remaining = _patch_sessions(monkeypatch, [_FakeSession(get_map={req.id: req})])
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service, "delete", lambda **kw: seen.append(kw)
    )

    deletion_service.process_one_request(req.id, max_retries=2, retry_delay=0.0)

    assert seen == []
    assert remaining == []
    assert req.status == DeletionRequestStatus.running
    assert req.completed_at is None


# ── process_pending_deletions ──────────────────────────────────────────────


def test_tick_finalize_failure_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    req = _request()
    session = _FakeSession(
        exec_results=[[req], []],
        get_map={req.id: RuntimeError("db gone")},
    )

    def _boom(_s: Any, _r: Any, **_kw: Any) -> None:
        raise RuntimeError("delete exploded")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_pending_deletions(session)  # type: ignore[arg-type]

    assert session.rollbacks == 1
    assert session.commits == 0


# ── 認領與重試分開─────────────────────────────────────────────────


def test_execute_deletion_running_without_own_retry_skips_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """別人認領的 running 單第一次進入時不往下刪，也不標失敗。"""
    req = _request(status=DeletionRequestStatus.running)
    session = _FakeSession(exec_results=[None], get_map={})
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service, "delete", lambda **kw: seen.append(kw)
    )

    deletion_service._execute_deletion(session, req)  # type: ignore[arg-type]

    assert seen == []
    assert session.commits == 0
    assert req.status == DeletionRequestStatus.running


def test_process_one_request_does_not_retry_running_claimed_by_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次進入看到 running（別人認領）就退出：不重試、不開第二個 session。"""
    req = _request(status=DeletionRequestStatus.running)
    remaining = _patch_sessions(monkeypatch, [_FakeSession(get_map={req.id: req})])
    called: list[Any] = []
    monkeypatch.setattr(
        deletion_service,
        "_execute_deletion",
        lambda _s, r, **_kw: called.append(r),
    )

    deletion_service.process_one_request(req.id, max_retries=2, retry_delay=0.0)

    assert called == [req]
    assert remaining == []
    assert req.status == DeletionRequestStatus.running


def test_process_one_request_retries_only_pass_own_retry_after_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次認領後失敗的重試才帶 own_retry；第一次不帶。"""
    req = _request()
    _patch_sessions(
        monkeypatch,
        [
            _FakeSession(get_map={req.id: req}),
            _FakeSession(get_map={req.id: req}),
        ],
    )
    flags: list[bool | None] = []

    def _flaky(_s: Any, _r: Any, **kw: Any) -> None:
        flags.append(kw.get("own_retry"))
        if len(flags) == 1:
            raise RuntimeError("transient")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _flaky)
    monkeypatch.setattr("time.sleep", lambda _d: None)

    deletion_service.process_one_request(req.id, max_retries=1, retry_delay=0.0)

    assert flags == [False, True]


def test_process_one_request_does_not_finalize_when_taken_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重試間隔被別人接手（started_at 變了）後，收尾不把對方的單標成 failed。"""
    req = _request(status=DeletionRequestStatus.running)
    req.started_at = _NOW
    final_req = _request(status=DeletionRequestStatus.running)
    final_req.id = req.id
    final_req.started_at = _NOW + timedelta(hours=1)
    final = _FakeSession(get_map={req.id: final_req})
    _patch_sessions(
        monkeypatch,
        [_FakeSession(get_map={req.id: req}), final],
    )

    def _boom(_s: Any, _r: Any, **_kw: Any) -> None:
        raise RuntimeError("delete failed")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_one_request(req.id, max_retries=0, retry_delay=0.0)

    assert final_req.status == DeletionRequestStatus.running
    assert final.commits == 0


def test_process_one_request_conflict_exhaustion_returns_to_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重試耗盡時最後是租約衝突：把自己的認領退回 pending，不標 failed。"""
    req = _request(status=DeletionRequestStatus.running)
    req.started_at = _NOW
    release_session = _FakeSession(get_map={req.id: req})
    remaining = _patch_sessions(
        monkeypatch,
        [_FakeSession(get_map={req.id: req}), release_session],
    )

    def _boom(_s: Any, _r: Any, **_kw: Any) -> None:
        raise ConflictError("lease busy")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_one_request(req.id, max_retries=0, retry_delay=0.0)

    assert remaining == []
    assert req.status == DeletionRequestStatus.pending
    assert req.started_at is None
    assert release_session.commits == 1
    assert len(release_session.executed) == 1


def test_process_one_request_records_claim_from_a_later_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次在認領前就失敗、第二次才認領：退回要用第二次的 started_at。"""
    req = _request()
    release_session = _FakeSession(get_map={req.id: req})
    remaining = _patch_sessions(
        monkeypatch,
        [
            _FakeSession(get_map={req.id: req}),
            _FakeSession(get_map={req.id: req}),
            release_session,
        ],
    )
    attempts = 0

    def _flaky(_s: Any, r: Any, **_kw: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("failed before claiming")
        r.status = DeletionRequestStatus.running
        r.started_at = _NOW
        raise ConflictError("lease busy")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _flaky)

    deletion_service.process_one_request(req.id, max_retries=1, retry_delay=0.0)

    assert attempts == 2
    assert remaining == []
    assert req.status == DeletionRequestStatus.pending
    assert req.started_at is None


def test_process_one_request_conflict_exhaustion_does_not_touch_taken_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """衝突期間單已被別人接手（started_at 不同）：退回的條件式 UPDATE 落空。"""
    req = _request(status=DeletionRequestStatus.running)
    req.started_at = _NOW
    final_req = _request(status=DeletionRequestStatus.running)
    final_req.id = req.id
    final_req.started_at = _NOW + timedelta(hours=1)
    release_session = _FakeSession(rowcount=0, get_map={req.id: final_req})
    remaining = _patch_sessions(
        monkeypatch,
        [_FakeSession(get_map={req.id: req}), release_session],
    )

    def _boom(_s: Any, _r: Any, **_kw: Any) -> None:
        raise ConflictError("lease busy")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_one_request(req.id, max_retries=0, retry_delay=0.0)

    assert remaining == []
    assert final_req.status == DeletionRequestStatus.running
    assert final_req.started_at == _NOW + timedelta(hours=1)


# ── 殭屍接手條件式更新──────────────────────────────────────


def test_execute_deletion_takeover_loses_when_started_at_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """接手時 started_at 已變（別人認領）：條件式 UPDATE 落空，直接退出。"""
    req = _request(status=DeletionRequestStatus.running)
    req.started_at = _NOW - timedelta(hours=2)
    session = _FakeSession(rowcount=0, exec_results=[])
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service, "delete", lambda **kw: seen.append(kw)
    )

    deletion_service._execute_deletion(
        session,
        req,
        takeover_started_at=req.started_at,  # type: ignore[arg-type]
    )

    assert seen == []
    assert session.commits == 1  # only the (lost) takeover attempt


def test_execute_deletion_takeover_with_matching_started_at_proceeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = _request(status=DeletionRequestStatus.running)
    req.started_at = _NOW - timedelta(hours=2)
    fresh = _request(status=DeletionRequestStatus.running)
    fresh.id = req.id
    session = _FakeSession(rowcount=1, exec_results=[None], get_map={req.id: fresh})
    _patch_proxmox_status(monkeypatch, {"status": "stopped"})
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service, "delete", lambda **kw: seen.append(kw)
    )

    deletion_service._execute_deletion(
        session,
        req,
        takeover_started_at=req.started_at,  # type: ignore[arg-type]
    )

    assert len(seen) == 1
    assert fresh.status == DeletionRequestStatus.completed


def test_tick_passes_snapshot_started_at_for_stale_takeover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排程接手殭屍單時帶撈出來的 started_at 做比對。"""
    stale = _request(status=DeletionRequestStatus.running)
    stale.started_at = _NOW - timedelta(hours=2)
    session = _FakeSession(exec_results=[[], [stale]], get_map={stale.id: stale})
    recorded: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(
        deletion_service,
        "_execute_deletion",
        lambda _s, r, **kw: recorded.append((r, kw)),
    )

    deletion_service.process_pending_deletions(session)  # type: ignore[arg-type]

    assert len(recorded) == 1
    assert recorded[0][0] is stale
    assert recorded[0][1]["takeover_started_at"] == stale.started_at


def test_tick_conflict_error_returns_to_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排程執行撞到租約衝突時不標 failed，把自己的認領退回 pending。"""
    req = _request()
    session = _FakeSession(exec_results=[[req], []], get_map={req.id: req})

    def _boom(_s: Any, r: Any, **_kw: Any) -> None:
        r.status = DeletionRequestStatus.running
        r.started_at = _NOW
        raise ConflictError("lease busy")

    monkeypatch.setattr(deletion_service, "_execute_deletion", _boom)

    deletion_service.process_pending_deletions(session)  # type: ignore[arg-type]

    assert req.status == DeletionRequestStatus.pending
    assert req.started_at is None
    assert session.commits == 1
    assert session.rollbacks == 1


def test_tick_skips_pending_held_by_a_lease_without_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pending 單的租約還被占用時，tick 不認領、不執行，留在 pending。"""
    req = _request()
    session = _FakeSession(exec_results=[[req], []], get_map={req.id: req})
    monkeypatch.setattr(
        deletion_service.operation_lease_service, "is_held", lambda _s, _vmid: True
    )
    called: list[Any] = []
    monkeypatch.setattr(
        deletion_service, "_execute_deletion", lambda _s, r, **_kw: called.append(r)
    )

    deletion_service.process_pending_deletions(session)  # type: ignore[arg-type]

    assert called == []
    assert req.status == DeletionRequestStatus.pending
    assert session.commits == 0


# ── PVE 已刪但收尾失敗的孤兒清理───────────────────────────────────


def test_execute_deletion_orphan_cleanup_when_machine_already_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """delete 失敗但全連線確認機器已不在：清備份、孤兒清理、標 completed。"""
    req = _request(status=DeletionRequestStatus.running)
    fresh = _request(status=DeletionRequestStatus.running)
    fresh.id = req.id
    session = _FakeSession(exec_results=[None], get_map={req.id: fresh})
    _patch_proxmox_status(monkeypatch, {"status": "stopped"})
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("spec cancel failed")),
    )
    monkeypatch.setattr(
        deletion_service, "ensure_vm_absent_everywhere", lambda _s, _vmid: None
    )
    orphaned: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete_orphan_db_record",
        lambda **kw: orphaned.append(kw),
    )
    purged: list[dict[str, Any]] = []

    def _purge_report(
        *, node: str, vmid: int, session: Any = None
    ) -> tuple[int, list[dict[str, Any]]]:
        purged.append({"node": node, "vmid": vmid, "session": session})
        return 0, []

    monkeypatch.setattr(
        "app.services.resource.backup_service.purge_backups_for_removed_machine_report",
        _purge_report,
    )

    deletion_service._execute_deletion(session, req, own_retry=True)  # type: ignore[arg-type]

    assert purged == [{"node": "pve1", "vmid": 150, "session": session}]
    assert orphaned[0]["vmid"] == 150
    assert orphaned[0]["user_id"] == req.user_id
    assert fresh.status == DeletionRequestStatus.completed


def test_execute_deletion_orphan_cleanup_logs_error_when_backup_purge_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """清備份拋例外時仍完成孤兒清理，但要記 ERROR 而不是只記 WARNING。"""
    req = _request(status=DeletionRequestStatus.running)
    fresh = _request(status=DeletionRequestStatus.running)
    fresh.id = req.id
    session = _FakeSession(exec_results=[None], get_map={req.id: fresh})
    _patch_proxmox_status(monkeypatch, {"status": "stopped"})
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("spec cancel failed")),
    )
    monkeypatch.setattr(
        deletion_service, "ensure_vm_absent_everywhere", lambda _s, _vmid: None
    )
    orphaned: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete_orphan_db_record",
        lambda **kw: orphaned.append(kw),
    )

    def _boom(**_kw: Any) -> tuple[int, list[dict[str, Any]]]:
        raise RuntimeError("backup storage offline")

    monkeypatch.setattr(
        "app.services.resource.backup_service.purge_backups_for_removed_machine_report",
        _boom,
    )

    with caplog.at_level(
        logging.ERROR, logger="app.services.resource.deletion_service"
    ):
        deletion_service._execute_deletion(session, req, own_retry=True)  # type: ignore[arg-type]

    assert orphaned[0]["vmid"] == 150
    assert fresh.status == DeletionRequestStatus.completed
    assert any(
        record.levelno == logging.ERROR
        and "Failed to purge backups of removed resource 150" in record.getMessage()
        for record in caplog.records
    )


def test_execute_deletion_orphan_cleanup_not_attempted_when_presence_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """確認不到機器已不在（連線斷線）時不走孤兒清理，原例外照樣拋出。"""
    req = _request(status=DeletionRequestStatus.running)
    session = _FakeSession(exec_results=[None], get_map={})
    _patch_proxmox_status(monkeypatch, {"status": "stopped"})
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("delete failed")),
    )

    def _unverified(_s: Any, _vmid: int) -> None:
        raise ProxmoxError("presence unverified")

    monkeypatch.setattr(deletion_service, "ensure_vm_absent_everywhere", _unverified)
    orphaned: list[dict[str, Any]] = []
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete_orphan_db_record",
        lambda **kw: orphaned.append(kw),
    )

    with pytest.raises(RuntimeError, match="delete failed"):
        deletion_service._execute_deletion(
            session,
            req,
            own_retry=True,  # type: ignore[arg-type]
        )

    assert orphaned == []
    assert session.rollbacks == 1
