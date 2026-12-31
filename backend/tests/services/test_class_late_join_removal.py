"""刪掉補加學生的機器不改班級狀態。

補加學生的機器（建它的工作有 ``late_join_node_id``）被刪掉時，不論是老師或管理員
手動刪除、建機 worker 丟掉重複的機器，還是重試時 PVE 上已經沒有這台而做的孤兒
清理，班級都維持原本的狀態：名單列顯示失敗、可以單獨重試。其他班級機器被刪掉
時照舊把班級標成部分失敗，最後一台刪掉時記下資源已回收。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models import (
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    User,
    UserRole,
)
from app.models.batch_provision import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
)
from app.services.network import nat_service, reverse_proxy_service
from app.services.resource import resource_service

NOW = datetime(2026, 10, 1, tzinfo=UTC)
CLASSMATE_VMID, LATE_JOINER_VMID = 101, 201


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture(autouse=True)
def _no_outside_systems(monkeypatch: pytest.MonkeyPatch) -> None:
    """PVE、Gateway 與備份都換成什麼都不做的替身；這裡只驗 DB 收尾。"""
    monkeypatch.setattr(
        reverse_proxy_service, "remove_reverse_proxy_rules_for_vmid", lambda *_a: None
    )
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda *_a: None)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda *_a: {"status": "stopped"},
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "delete_resource", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        resource_service, "_purge_backups_best_effort", lambda **_k: None
    )


def _user(db: Session, name: str, role: UserRole = UserRole.student) -> User:
    user = User(email=f"{name}@example.edu", hashed_password="x", role=role)
    db.add(user)
    db.flush()
    return user


def _job(
    db: Session,
    item: TeachingClass,
    user: User,
    *,
    vmid: int,
    late_join_node_id: uuid.UUID | None = None,
) -> BatchProvisionJob:
    """建好一台機器的工作：一個完成的 task，以及它建出來的資源列。"""
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        initiated_by=item.owner_id,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params={},
        status=BatchProvisionJobStatus.completed,
        total=1,
        done=1,
        created_at=NOW,
        late_join_node_id=late_join_node_id,
    )
    db.add(job)
    db.flush()
    db.add(
        BatchProvisionTask(
            job_id=job.id,
            user_id=user.id,
            member_index=1,
            status=BatchProvisionTaskStatus.completed,
            vmid=vmid,
        )
    )
    db.add(
        Resource(
            vmid=vmid,
            user_id=user.id,
            teaching_class_id=item.id,
            allocation_scope="teaching_class",
            batch_job_id=job.id,
            environment_type="Linux-web",
            created_at=NOW,
        )
    )
    db.flush()
    return job


def _classroom(db: Session, status: TeachingClassStatus) -> SimpleNamespace:
    """一個機器節點；同學的機器由節點的主工作建，補加學生的由補加工作建。"""
    owner = _user(db, "owner", UserRole.teacher)
    item = TeachingClass(
        owner_id=owner.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=status,
    )
    db.add(item)
    db.flush()
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian-12.tar.zst",
        name="web",
        role="web",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    db.add(node)
    db.flush()
    node.batch_job_id = _job(db, item, _user(db, "amy"), vmid=CLASSMATE_VMID).id
    db.add(node)
    _job(
        db,
        item,
        _user(db, "cara"),
        vmid=LATE_JOINER_VMID,
        late_join_node_id=node.id,
    )
    db.commit()
    return SimpleNamespace(item=item, owner=owner)


def _remove_orphan(db: Session, vmid: int, actor_id: uuid.UUID) -> None:
    """PVE 上已經沒有這台（重試時的認回也走這裡）。"""
    resource_service.delete_orphan_db_record(session=db, vmid=vmid, user_id=actor_id)


def _delete(db: Session, vmid: int, actor_id: uuid.UUID) -> None:
    """手動刪除；建機 worker 丟掉重複的機器也走這裡。"""
    resource_service.delete(
        session=db,
        vmid=vmid,
        resource_info={"node": "pve1", "type": "lxc", "name": f"m{vmid}"},
        user_id=actor_id,
    )


Removal = Callable[[Session, int, uuid.UUID], None]
removals = pytest.mark.parametrize(
    "remove", [_remove_orphan, _delete], ids=["orphan-cleanup", "delete"]
)


def _class_after(db: Session, item: TeachingClass) -> TeachingClass:
    db.expire_all()
    return db.get(TeachingClass, item.id)


@removals
def test_removing_a_late_joiners_machine_keeps_the_class_active(
    db: Session, remove: Removal
) -> None:
    room = _classroom(db, TeachingClassStatus.active)

    remove(db, LATE_JOINER_VMID, room.owner.id)

    item = _class_after(db, room.item)
    assert db.get(Resource, LATE_JOINER_VMID) is None
    assert item.status == TeachingClassStatus.active
    assert item.resources_reclaimed_at is None


@removals
def test_removing_a_regular_machine_still_marks_the_class_partially_failed(
    db: Session, remove: Removal
) -> None:
    room = _classroom(db, TeachingClassStatus.active)

    remove(db, CLASSMATE_VMID, room.owner.id)

    item = _class_after(db, room.item)
    assert item.status == TeachingClassStatus.partial_failed
    # 補加學生的機器還在：還沒全部回收
    assert item.resources_reclaimed_at is None


def test_removing_the_last_regular_machine_of_an_active_class_does_not_record_reclaim(
    db: Session,
) -> None:
    # 未封存的班級中途清空不算回收：之後重建機器、封存時回收失敗時，
    # 排程還要能重試（M-524）。
    room = _classroom(db, TeachingClassStatus.active)
    db.delete(db.get(Resource, LATE_JOINER_VMID))
    db.commit()

    _remove_orphan(db, CLASSMATE_VMID, room.owner.id)

    item = _class_after(db, room.item)
    assert item.status == TeachingClassStatus.partial_failed
    assert item.resources_reclaimed_at is None


def test_an_archived_class_records_the_reclaim_when_a_late_joiners_machine_goes_last(
    db: Session,
) -> None:
    """封存後逐台回收：最後刪掉的是補加學生的機器，一樣記下資源已回收。"""
    room = _classroom(db, TeachingClassStatus.archived)

    _remove_orphan(db, CLASSMATE_VMID, room.owner.id)
    assert _class_after(db, room.item).resources_reclaimed_at is None
    _remove_orphan(db, LATE_JOINER_VMID, room.owner.id)

    item = _class_after(db, room.item)
    assert item.status == TeachingClassStatus.archived
    assert item.resources_reclaimed_at is not None
