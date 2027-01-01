"""班級容量預檢：節點磁碟總量夠，不代表任何一個儲存區放得下一台機器。

一台機器不能跨儲存區，所以整班必須照實際的挑選規則逐台試放；否則預檢
會放行，開課當下才在 provisioning 撞上「沒有可用儲存區」。
"""

import uuid

import pytest
from sqlmodel import Session

from app.models import ProxmoxStorage, TeachingClassMachineNode
from app.services.teaching import class_capacity_service
from tests.utils.sqlite import sqlite_engine


@pytest.fixture(name="session")
def _session():
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture(autouse=True)
def _stub_placement_policy(monkeypatch):
    """固定 overcommit 與 tuning，讓測試只驗容量規則本身。"""
    monkeypatch.setattr(
        class_capacity_service.placement_service,
        "get_overcommit_ratios",
        lambda session: (1.0, 1.0),
    )


def _storage(session: Session, *, node: str, name: str, total: float, avail: float):
    session.add(
        ProxmoxStorage(
            node_name=node,
            storage=name,
            storage_type="lvmthin",
            total_gb=total,
            used_gb=total - avail,
            avail_gb=avail,
            can_vm=True,
            can_lxc=True,
            active=True,
            enabled=True,
            speed_tier="ssd",
        )
    )
    session.flush()


def _machine(session: Session, *, disk_gb: int) -> TeachingClassMachineNode:
    machine = TeachingClassMachineNode(
        class_id=uuid.uuid4(),
        node_key="lab",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="lab",
        role="target",
        resource_type="lxc",
        cpu=2,
        memory_mb=2048,
        disk_gb=disk_gb,
    )
    session.add(machine)
    session.flush()
    return machine


def _placements(machine, student_count: int) -> dict:
    return {machine.id: {uuid.uuid4(): "a1" for _ in range(student_count)}}


def test_split_pools_cannot_host_one_machine(session: Session) -> None:
    """兩個 40 GB 的池加起來 80 GB，但單台 60 GB 的機器無處可放。"""
    _storage(session, node="a1", name="poolA", total=40, avail=40)
    _storage(session, node="a1", name="poolB", total=40, avail=40)
    machine = _machine(session, disk_gb=60)

    issues = class_capacity_service._storage_pool_issues(
        session, nodes=[machine], placements=_placements(machine, 1)
    )

    assert len(issues) == 1
    assert "a1" in issues[0]
