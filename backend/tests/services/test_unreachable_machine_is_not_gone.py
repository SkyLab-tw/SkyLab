"""機器所在的 PVE 連線被停用、斷線或改了 pool 時，平台不能把它當成已刪除。

平台有 A、B 兩條連線，機器在 B。連線設定、申請單、資源列都放在真的 SQLite 裡，
連線清單、設定與查詢走正式程式，只有 PVE 的回應是替身。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401  (register every table for create_all)
from app.core import db as core_db
from app.infrastructure.proxmox import operations
from app.infrastructure.proxmox.settings import invalidate_proxmox_settings_cache
from app.models import (
    DeletionRequest,
    Resource,
    TeachingClass,
    TeachingClassStatus,
    User,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.repositories import proxmox_connection as connection_repo
from app.services.resource import deletion_service
from app.services.scheduling import coordinator, recurrence_scheduler
from app.services.teaching import class_lifecycle_service
from tests.utils.pve_cluster import FakeClusterApi

VMID = 150
HOSTNAME = "student-vm"


class Platform:
    """兩條連線的平台；``pve`` 是每條連線現在的 PVE 回應。"""

    def __init__(self, engine: Engine, a: int, b: int) -> None:
        self.engine = engine
        self.a = a
        self.b = b
        self.machine: dict[str, Any] = {
            "vmid": VMID,
            "node": "pve-b",
            "type": "qemu",
            "name": HOSTNAME,
            "status": "running",
            "pool": "SkyLab",
        }
        self.pve: dict[int, FakeClusterApi] = {a: FakeClusterApi([])}
        self.power_actions: list[str] = []
        self.recover()

    def update_b(self, **updates: Any) -> None:
        """「PVE 連線」頁的儲存：寫資料庫，再清掉設定快取。"""
        with Session(self.engine) as session:
            connection_repo.update_connection(session, self.b, updates=updates)
        self.forget_caches()

    def recover(self) -> None:
        self.pve[self.b] = FakeClusterApi([self.machine])
        self.update_b(enabled=True, pool_name="SkyLab")

    @staticmethod
    def forget_caches() -> None:
        invalidate_proxmox_settings_cache()
        operations.invalidate_cluster_resources_cache()

    def request(self) -> VMRequest:
        with Session(self.engine) as session:
            return session.exec(select(VMRequest)).one()

    def resource(self) -> Resource | None:
        with Session(self.engine) as session:
            return session.get(Resource, VMID)


def _disable(platform: Platform) -> None:
    platform.update_b(enabled=False)


def _disable_and_power_off(platform: Platform) -> None:
    platform.pve[platform.b] = FakeClusterApi(RuntimeError("no route to host"))
    platform.update_b(enabled=False)


def _disconnect(platform: Platform) -> None:
    platform.pve[platform.b] = FakeClusterApi(RuntimeError("no route to host"))
    platform.forget_caches()


def _rename_pool(platform: Platform) -> None:
    platform.update_b(pool_name="Campus")


def _move_out_of_pool(platform: Platform) -> None:
    outside = {key: value for key, value in platform.machine.items() if key != "pool"}
    platform.pve[platform.b] = FakeClusterApi([outside])
    platform.forget_caches()


def _revoke_account_rights(platform: Platform) -> None:
    platform.pve[platform.b] = FakeClusterApi([], hidden_vmids=[VMID])
    platform.forget_caches()


every_situation = pytest.mark.parametrize(
    "make_unreachable",
    [
        _disable,
        _disable_and_power_off,
        _disconnect,
        _rename_pool,
        _move_out_of_pool,
        _revoke_account_rights,
    ],
)


@pytest.fixture
def platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Platform]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'platform.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    for module in (core_db, coordinator, recurrence_scheduler):
        monkeypatch.setattr(module, "engine", engine)

    ids = []
    with Session(engine) as session:
        for name in ("a", "b"):
            connection = connection_repo.create_connection(
                session,
                name=name,
                host=f"10.0.0.{len(ids) + 1}",
                port=8006,
                user="root@pam",
                password="secret",
                verify_ssl=False,
                ca_cert=None,
                api_timeout=30,
                pool_name="SkyLab",
                iso_storage="local",
                task_check_interval=2,
                is_default=not ids,
            )
            ids.append(connection.id)
    platform = Platform(engine, *ids)

    monkeypatch.setattr(
        operations,
        "get_proxmox_api",
        lambda connection_id: platform.pve[connection_id or platform.a],
    )
    monkeypatch.setattr(
        operations, "get_status", lambda *_args: {"status": platform.machine["status"]}
    )
    monkeypatch.setattr(
        operations,
        "control",
        lambda _node, _vmid, _type, action, **_kw: platform.power_actions.append(
            action
        ),
    )
    monkeypatch.setattr(coordinator.time, "sleep", lambda _seconds: None)
    yield platform
    engine.dispose()


def _add_machine(platform: Platform, **resource: Any) -> None:
    now = datetime.now(UTC)
    with Session(platform.engine) as session:
        user = User(email="student@example.com", hashed_password="x")
        session.add(user)
        session.commit()
        session.add(
            Resource(
                vmid=VMID,
                user_id=user.id,
                connection_id=platform.b,
                environment_type="lab",
                ssh_private_key_encrypted="private-key",
                created_at=now,
                **resource,
            )
        )
        session.commit()


def _add_request(platform: Platform, *, end_at: datetime | None = None) -> None:
    now = datetime.now(UTC)
    with Session(platform.engine) as session:
        owner = session.exec(select(User)).one()
        session.add(
            VMRequest(
                user_id=owner.id,
                reason="lab",
                resource_type="vm",
                hostname=HOSTNAME,
                status=VMRequestStatus.approved,
                vmid=VMID,
                assigned_node="pve-b",
                desired_node="pve-b",
                actual_node="pve-b",
                provisioning_status=VMProvisioningStatus.completed,
                start_at=now - timedelta(days=1),
                end_at=end_at,
                created_at=now,
            )
        )
        session.commit()


# ─── 排程：時段內的申請單 ───────────────────────────────────────────────────


@pytest.fixture
def rebuilds(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """排程重新建置的申請單。

    tick 不再同步 clone：確認機器不在 PVE 後清掉 vmid，再經
    provision_pool.submit_provision 入列重建，真正的 clone 在 worker 裡跑。
    """
    rebuilt: list[uuid.UUID] = []
    monkeypatch.setattr(
        coordinator.provision_pool,
        "submit_provision",
        lambda _session, **kwargs: rebuilt.append(kwargs["request_id"]),
    )
    return rebuilt


@every_situation
def test_active_machine_keeps_its_record_and_is_not_rebuilt(
    platform: Platform,
    rebuilds: list[uuid.UUID],
    make_unreachable: Callable[[Platform], None],
) -> None:
    _add_machine(platform)
    _add_request(platform)
    make_unreachable(platform)

    for _tick in range(3):
        assert coordinator.process_due_request_starts() == 0

    resource = platform.resource()
    assert resource is not None
    assert resource.ssh_private_key_encrypted == "private-key"
    request = platform.request()
    assert request.vmid == VMID
    # 也不能標成 failed，否則連線恢復後排程就不再管這台了
    assert request.provisioning_status == VMProvisioningStatus.completed
    assert rebuilds == []


def test_machine_deleted_on_pve_is_still_rebuilt(
    platform: Platform, rebuilds: list[uuid.UUID]
) -> None:
    """兩條連線都確認沒有這台機器（B 停用中但答得出來）：照舊重建。"""
    _add_machine(platform)
    _add_request(platform)
    platform.pve[platform.b] = FakeClusterApi([])
    platform.update_b(enabled=False)

    coordinator.process_due_request_starts()

    assert platform.resource() is None
    assert rebuilds == [platform.request().id]


# ─── 排程：時段結束與自動關機 ───────────────────────────────────────────────


@every_situation
def test_finished_request_is_shut_down_once_the_machine_is_back(
    platform: Platform, make_unreachable: Callable[[Platform], None]
) -> None:
    _add_machine(platform)
    _add_request(platform, end_at=datetime.now(UTC) - timedelta(hours=1))
    make_unreachable(platform)

    assert coordinator.process_due_request_stops() == 0
    request = platform.request()
    assert request.provisioning_status == VMProvisioningStatus.completed
    assert request.provisioning_error is None

    platform.recover()
    assert coordinator.process_due_request_stops() == 1
    assert platform.power_actions == ["shutdown"]


def test_finished_request_of_a_deleted_machine_is_marked_failed(
    platform: Platform,
) -> None:
    _add_machine(platform)
    _add_request(platform, end_at=datetime.now(UTC) - timedelta(hours=1))
    platform.pve[platform.b] = FakeClusterApi([])
    platform.forget_caches()

    assert coordinator.process_due_request_stops() == 0
    assert platform.request().provisioning_status == VMProvisioningStatus.failed


@every_situation
def test_auto_stop_schedule_survives(
    platform: Platform, make_unreachable: Callable[[Platform], None]
) -> None:
    _add_machine(platform, auto_stop_at=datetime.now(UTC) - timedelta(minutes=1))
    make_unreachable(platform)

    recurrence_scheduler.process_auto_stops()

    resource = platform.resource()
    assert resource is not None
    assert resource.auto_stop_at is not None

    platform.recover()
    recurrence_scheduler.process_auto_stops()
    assert platform.power_actions == ["shutdown"]


# ─── 班級回收 ───────────────────────────────────────────────────────────────


@pytest.fixture
def archived_class(platform: Platform) -> uuid.UUID:
    _add_machine(platform)
    with Session(platform.engine) as session:
        owner = session.exec(select(User)).one()
        item = TeachingClass(
            owner_id=owner.id,
            name="Linux",
            code="LNX",
            term="115-1",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 30),
            status=TeachingClassStatus.archived,
        )
        session.add(item)
        session.commit()
        resource = session.get(Resource, VMID)
        assert resource is not None
        resource.teaching_class_id = item.id
        session.add(resource)
        session.commit()
        return item.id


def _reclaim(platform: Platform, class_id: uuid.UUID) -> tuple[dict, datetime | None]:
    with Session(platform.engine) as session:
        item = session.get(TeachingClass, class_id)
        assert item is not None
        result = class_lifecycle_service.queue_reclaim(
            session=session, item=item, requested_by=item.owner_id, force=True
        )
        return result, item.resources_reclaimed_at


@every_situation
def test_class_reclaim_waits_for_a_machine_it_cannot_see(
    platform: Platform,
    archived_class: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    make_unreachable: Callable[[Platform], None],
) -> None:
    monkeypatch.setattr(deletion_service, "enqueue_processing", lambda **_kw: None)
    make_unreachable(platform)

    result, reclaimed_at = _reclaim(platform, archived_class)

    assert [entry["vmid"] for entry in result["failed"]] == [VMID]
    assert result["cleaned_vmids"] == []
    assert platform.resource() is not None
    # 沒標成回收完成，排程才會再試
    assert reclaimed_at is None

    platform.recover()
    result, _reclaimed_at = _reclaim(platform, archived_class)
    assert result["queued_vmids"] == [VMID]
    with Session(platform.engine) as session:
        assert session.exec(select(DeletionRequest)).one().node == "pve-b"


def test_class_reclaim_cleans_up_a_machine_that_is_really_gone(
    platform: Platform, archived_class: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 只換掉會連到 Gateway 的部分
    from app.services.network import nat_service, reverse_proxy_service

    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda *_args: None)
    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_for_vmid",
        lambda *_args: None,
    )
    platform.pve[platform.b] = FakeClusterApi([])
    platform.update_b(enabled=False)

    result, reclaimed_at = _reclaim(platform, archived_class)

    assert result["cleaned_vmids"] == [VMID]
    assert result["failed"] == []
    assert platform.resource() is None
    assert reclaimed_at is not None
