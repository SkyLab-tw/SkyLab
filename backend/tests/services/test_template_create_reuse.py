"""建立範本時對同 VMID 舊紀錄的處理（in-memory SQLite，mock PVE 與隊列）。

背景：範本刪除是軟刪除（status=deleted 保留紀錄），PVE 會回收重用 VMID。
pve_vmid 只對未刪除的範本唯一（partial unique），同 VMID 重新註冊時另建
新列；舊列保留原 id，課程版本等歷史引用不會被新範本接手。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session

from app.exceptions import PermissionDeniedError
from app.schemas.template import VMTemplateCreate
from app.services.template import template_service
from tests.utils.sqlite import sqlite_engine


@pytest.fixture()
def db() -> Session:
    # 校驗在 threadpool 執行：in-memory SQLite 必須所有 thread 共用同一條連線，
    # 否則 worker thread 會拿到一個沒有任何資料表的新資料庫
    engine = sqlite_engine()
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


# ---------------------------------------------------------------------------
# service：軟刪除紀錄保留不動、另建新列，活躍紀錄仍要 409
# ---------------------------------------------------------------------------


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
