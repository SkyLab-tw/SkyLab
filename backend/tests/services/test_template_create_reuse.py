"""建立範本時對同 VMID 舊紀錄的處理（in-memory SQLite，mock PVE 與隊列）。

背景：範本刪除是軟刪除（status=deleted 保留紀錄），PVE 會回收重用 VMID。
pve_vmid 只對未刪除的範本唯一（partial unique），同 VMID 重新註冊時另建
新列；舊列保留原 id，課程版本等歷史引用不會被新範本接手。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import ConflictError, PermissionDeniedError
from app.models import Resource, VMTemplate, VMTemplateStatus, VMTemplateVisibility
from app.repositories import vm_template as template_repo
from app.schemas.template import VMTemplateCreate
from app.services.template import template_service


@pytest.fixture()
def db() -> Session:
    # 校驗在 threadpool 執行：in-memory SQLite 必須所有 thread 共用同一條連線，
    # 否則 worker thread 會拿到一個沒有任何資料表的新資料庫
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture()
def fake_pve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "qemu", "template": 0},
    )

    async def fake_enqueue(**kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(id=uuid.uuid4(), payload=kwargs.get("payload"))

    monkeypatch.setattr(template_service, "enqueue_task", fake_enqueue)


def make_user(role: str = "teacher") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=role, is_superuser=False)


def seed_owned_resource(session: Session, *, vmid: int, user_id: uuid.UUID) -> None:
    """把 VM 登記為該使用者的平台資源（非 admin 只能轉換自己登記的 VM）。"""
    session.add(
        Resource(
            vmid=vmid,
            user_id=user_id,
            environment_type="test",
            created_at=datetime.now(UTC),
        )
    )
    session.commit()


def seed_template(
    session: Session,
    *,
    pve_vmid: int,
    status: VMTemplateStatus,
    name: str = "old-template",
    version: int = 3,
) -> VMTemplate:
    template = VMTemplate(
        pve_vmid=pve_vmid,
        name=name,
        owner_id=uuid.uuid4(),
        node="pve1",
        resource_type="qemu",
        status=status,
        visibility=VMTemplateVisibility.global_,
        version=version,
        error_message="previous failure",
    )
    session.add(template)
    session.commit()
    session.refresh(template)
    return template


# ---------------------------------------------------------------------------
# repo：get_template_by_pve_vmid 對 deleted 的行為
# ---------------------------------------------------------------------------


def test_get_template_by_pve_vmid_excludes_deleted_by_default(
    db: Session,
) -> None:
    seed_template(db, pve_vmid=102, status=VMTemplateStatus.deleted)

    assert (
        template_repo.get_template_by_pve_vmid(session=db, pve_vmid=102)
        is None
    )
    found = template_repo.get_template_by_pve_vmid(
        session=db, pve_vmid=102, include_deleted=True
    )
    assert found is not None
    assert found.pve_vmid == 102


# ---------------------------------------------------------------------------
# service：軟刪除紀錄保留不動、另建新列，活躍紀錄仍要 409
# ---------------------------------------------------------------------------


async def test_create_template_keeps_soft_deleted_record(
    db: Session, fake_pve: None
) -> None:
    old = seed_template(db, pve_vmid=102, status=VMTemplateStatus.deleted)
    user = make_user("teacher")
    seed_owned_resource(db, vmid=102, user_id=user.id)

    public, _record = await template_service.create_template(
        session=db,
        user=user,
        data=VMTemplateCreate(
            source_vmid=102,
            name="fresh-template",
            description="rebuilt",
            visibility=VMTemplateVisibility.private,
        ),
    )

    rows = db.exec(
        select(VMTemplate).where(VMTemplate.pve_vmid == 102)
    ).all()
    assert len(rows) == 2  # 舊列保留給歷史引用，partial unique 只約束未刪除列
    db.refresh(old)
    assert old.status == VMTemplateStatus.deleted
    row = next(r for r in rows if r.id != old.id)
    assert row.status == VMTemplateStatus.creating
    assert row.name == "fresh-template"
    assert row.description == "rebuilt"
    assert row.owner_id == user.id
    assert row.visibility == VMTemplateVisibility.private
    assert row.version == 1  # 全新生命週期，版本歸零重計
    assert row.error_message is None
    assert public.name == "fresh-template"


async def test_create_template_conflicts_on_active_record(
    db: Session, fake_pve: None
) -> None:
    # 母機先存在、之後才嘗試轉範本失敗：Resource 的建立時間比 failed
    # 範本早，表示這仍是當初那台母機，要 409 讓擁有者走重試
    user = make_user("teacher")
    seed_owned_resource(db, vmid=102, user_id=user.id)
    seed_template(db, pve_vmid=102, status=VMTemplateStatus.failed)

    with pytest.raises(ConflictError):
        await template_service.create_template(
            session=db,
            user=user,
            data=VMTemplateCreate(source_vmid=102, name="dup"),
        )


async def test_create_template_rejects_unregistered_vm_for_non_admin(
    db: Session, fake_pve: None
) -> None:
    """未登記在平台的 pool 內 VM（孤兒 / 基礎設施 VM）只有 admin 能轉換。"""
    with pytest.raises(PermissionDeniedError):
        await template_service.create_template(
            session=db,
            user=make_user("teacher"),
            data=VMTemplateCreate(source_vmid=102, name="orphan"),
        )


async def test_create_template_allows_unregistered_vm_for_admin(
    db: Session, fake_pve: None
) -> None:
    public, _record = await template_service.create_template(
        session=db,
        user=make_user("admin"),
        data=VMTemplateCreate(source_vmid=102, name="infra-template"),
    )
    assert public.name == "infra-template"
