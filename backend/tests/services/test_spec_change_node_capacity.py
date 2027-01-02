"""規格調整核准／套用時檢查機器所在節點的容量（spec_change_service._check_node_capacity）。

機器不會搬家：調大的 CPU／RAM 落在它現在的節點、磁碟長在它現在的儲存區。
只看「增加的部分」，並先扣掉其他帳本還沒反映在 PVE 上的量（含其他已核准、
還沒套用的規格調整）。
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session

from app.domain.placement.models import WorkingStoragePool
from app.domain.placement.schemas import NodeCapacity, ResourceSnapshot
from app.exceptions import BadRequestError
from app.infrastructure.proxmox import operations as ops
from app.models import SpecChangeRequest, SpecChangeRequestStatus, SpecChangeType
from app.schemas import SpecChangeRequestReview
from app.services.vm import pending_capacity, placement_support
from app.services.vm import spec_change_service as svc
from tests.services.test_spec_change_service import (
    REASON,
    _reload,
    _resource,
    _user,
    _vmid,
)
from tests.utils.gpu_change_fakes import persist_approved_gpu_move
from tests.utils.placement import placement_tuning
from tests.utils.sqlite import sqlite_engine

# cluster fixture 會把 load_cluster_state 換成計數替身；模組載入時先存
# 原函式，測 cluster_state_scope 共用快照的測試要還原它、改換底層的
# _load_cluster_state_fresh 來計數。
_REAL_LOAD_CLUSTER_STATE = placement_support.load_cluster_state

GIB = 1024**3


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch) -> Session:
    engine = sqlite_engine()
    monkeypatch.setattr(svc, "_open_session", lambda: Session(engine))
    with Session(engine) as session:
        yield session


def _capacity(name: str, *, cores: float, memory_gb: float) -> NodeCapacity:
    return NodeCapacity(
        node=name,
        status="online",
        total_cpu_cores=cores,
        allocatable_cpu_cores=cores,
        total_memory_bytes=int(memory_gb * GIB),
        allocatable_memory_bytes=int(memory_gb * GIB),
        total_disk_bytes=1024 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )


def _pool(storage: str, *, avail_gb: float) -> WorkingStoragePool:
    return WorkingStoragePool(
        storage=storage,
        total_gb=avail_gb,
        avail_gb=avail_gb,
        active=True,
        enabled=True,
        can_vm=True,
        can_lxc=True,
        is_shared=False,
        speed_tier="ssd",
        user_priority=5,
    )


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """假的 PVE：一台 node-a，上面有測試要調整的機器。"""
    state: dict[str, Any] = {
        "capacity": _capacity("node-a", cores=4, memory_gb=8),
        "guests": [],
        "pools": {},
        "managed": False,
        "disk": "local-lvm:vm-1-disk-0,size=20G",
        "pve_calls": 0,
    }

    def load_cluster_state():
        state["pve_calls"] += 1
        if isinstance(state.get("error"), Exception):
            raise state["error"]
        return [], [ResourceSnapshot(**guest) for guest in state["guests"]]

    monkeypatch.setattr(placement_support, "load_cluster_state", load_cluster_state)
    monkeypatch.setattr(
        placement_support,
        "build_live_node_capacities",
        lambda **_kw: [state["capacity"].model_copy(deep=True)],
    )
    monkeypatch.setattr(
        placement_support,
        "build_storage_pool_state",
        lambda *, session, node_names: (
            # 每次給新的物件，和真的一樣：試放不會留到下一次查詢
            {name: copy.deepcopy(state["pools"].get(name, [])) for name in node_names},
            state["managed"],
        ),
    )
    policy = svc.placement_service.placement_policy
    monkeypatch.setattr(policy, "get_overcommit_ratios", lambda _s: (1.0, 1.0))
    monkeypatch.setattr(policy, "get_memory_overcommit_ratio", lambda _s: 1.0)
    monkeypatch.setattr(policy, "get_placement_tuning", lambda *, session: placement_tuning())
    fake_proxmox_service = SimpleNamespace(
        find_resource=lambda vmid: {"node": "node-a", "type": "qemu", "vmid": vmid},
        get_current_specs=lambda *_a, **_k: {"cpu": 2, "memory": 2048, "disk": 20},
        get_config=lambda *_a, **_k: (
            state.get("config") or {"scsi0": state["disk"]}
        ),
        main_disk=ops.main_disk,
    )
    monkeypatch.setattr(svc, "proxmox_service", fake_proxmox_service)
    # 帳本算磁碟增量時也會讀主磁碟設定，兩邊要用同一份假實作
    monkeypatch.setattr(pending_capacity, "proxmox_service", fake_proxmox_service)
    return state


def _spec(
    session: Session,
    *,
    user,
    vmid: int,
    status: SpecChangeRequestStatus = SpecChangeRequestStatus.pending,
    **fields: Any,
) -> SpecChangeRequest:
    values: dict[str, Any] = {
        "vmid": vmid,
        "resource_vmid": vmid,
        "user_id": user.id,
        "change_type": SpecChangeType.combined,
        "reason": REASON,
        "current_cpu": 2,
        "current_memory": 2048,
        "current_disk": 20,
        "status": status,
        "created_at": datetime.now(timezone.utc),
    }
    values.update(fields)
    request = SpecChangeRequest(**values)
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def _approve(session: Session, request: SpecChangeRequest, reviewer) -> None:
    svc.review(
        session=session,
        request_id=request.id,
        review_data=SpecChangeRequestReview(
            status=SpecChangeRequestStatus.approved, review_comment=None
        ),
        reviewer=reviewer,
    )


@pytest.fixture
def no_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc.quota_service, "check_quota", lambda *_a, **_k: None)


# ---------------------------------------------------------------- review


def test_approval_blocked_when_node_cpu_cannot_take_the_increase(
    db: Session, cluster, no_quota
) -> None:
    user, admin = _user(db), _user(db, admin=True)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    # 2 → 8 核：要再 6 核，節點只剩 4
    request = _spec(db, user=user, vmid=vmid, requested_cpu=8)

    with pytest.raises(BadRequestError) as exc:
        _approve(db, request, admin)

    assert "node-a" in exc.value.message and "CPU" in exc.value.message
    assert _reload(db, request.id).status == SpecChangeRequestStatus.pending


def test_approval_counts_other_approved_but_unapplied_changes(
    db: Session, cluster, no_quota
) -> None:
    """兩張單各自看都放得下，但第一張核准後還沒套用，第二張不能再用同一份空間。"""
    user, admin = _user(db), _user(db, admin=True)
    first_vmid, second_vmid = _vmid(), _vmid()
    for vmid in (first_vmid, second_vmid):
        _resource(db, user=user, vmid=vmid)
    cluster["guests"] = [
        {"vmid": first_vmid, "node": "node-a", "resource_type": "qemu"},
        {"vmid": second_vmid, "node": "node-a", "resource_type": "qemu"},
    ]
    first = _spec(db, user=user, vmid=first_vmid, requested_cpu=5)  # +3
    second = _spec(db, user=user, vmid=second_vmid, requested_cpu=5)  # +3

    _approve(db, first, admin)
    with pytest.raises(BadRequestError):
        _approve(db, second, admin)

    assert _reload(db, first.id).status == SpecChangeRequestStatus.approved
    assert _reload(db, second.id).status == SpecChangeRequestStatus.pending


def test_approval_blocked_when_ram_cannot_take_the_increase(
    db: Session, cluster, no_quota
) -> None:
    user, admin = _user(db), _user(db, admin=True)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    # 2 GB → 12 GB：要再 10 GB，節點只剩 8 GB
    request = _spec(db, user=user, vmid=vmid, requested_memory=12 * 1024)

    with pytest.raises(BadRequestError) as exc:
        _approve(db, request, admin)

    assert "RAM" in exc.value.message and "10.0" in exc.value.message


def test_approval_checks_the_storage_the_disk_lives_on(
    db: Session, cluster, no_quota
) -> None:
    user, admin = _user(db), _user(db, admin=True)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    cluster["managed"] = True
    # 另一個儲存區很空，但磁碟在 local-lvm，只能在那裡長
    cluster["pools"] = {
        "node-a": [_pool("local-lvm", avail_gb=5), _pool("ceph", avail_gb=500)]
    }
    request = _spec(db, user=user, vmid=vmid, requested_disk=40)  # +20 GB

    with pytest.raises(BadRequestError) as exc:
        _approve(db, request, admin)

    assert "local-lvm" in exc.value.message


def test_disk_growth_allows_approximate_persisted_gpu_move(
    db: Session, cluster, no_quota, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    cluster["managed"] = True
    cluster["pools"] = {"node-a": [_pool("local-lvm", avail_gb=100)]}
    request = _spec(db, user=user, vmid=vmid, requested_disk=40)
    persist_approved_gpu_move(
        db,
        monkeypatch,
        vmid=150,
        source_node="node-b",
        target_node="node-a",
    )

    issues = svc._node_capacity_issues(
        db,
        request,
        node="node-a",
        resource_type="qemu",
        cores=0,
        memory_mb=0,
        disk_gb=20,
    )

    assert issues == []


def test_unmanaged_storage_does_not_block_disk_growth(
    db: Session, cluster, no_quota
) -> None:
    user, admin = _user(db), _user(db, admin=True)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    cluster["managed"] = True
    cluster["pools"] = {"node-a": [_pool("ceph", avail_gb=1)]}  # local-lvm 沒納管
    request = _spec(db, user=user, vmid=vmid, requested_disk=40)

    _approve(db, request, admin)

    assert _reload(db, request.id).status == SpecChangeRequestStatus.approved


def test_shrinking_or_unchanged_specs_skip_the_capacity_lookup(
    db: Session, cluster, no_quota
) -> None:
    user, admin = _user(db), _user(db, admin=True)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    cluster["error"] = RuntimeError("PVE down")
    request = _spec(db, user=user, vmid=vmid, requested_cpu=1)

    _approve(db, request, admin)

    assert _reload(db, request.id).status == SpecChangeRequestStatus.approved


def test_capacity_lookup_failure_blocks_approval(
    db: Session, cluster, no_quota
) -> None:
    user, admin = _user(db), _user(db, admin=True)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    cluster["error"] = RuntimeError("PVE down")
    request = _spec(db, user=user, vmid=vmid, requested_cpu=3)

    with pytest.raises(BadRequestError) as exc:
        _approve(db, request, admin)

    assert exc.value.message == svc.t("spec_change.capacity_check_failed")


# ---------------------------------------------------------------- apply


def test_apply_blocked_when_node_filled_up_after_approval(
    db: Session, cluster, no_quota, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db)
    vmid = _vmid()
    _resource(db, user=user, vmid=vmid)
    request = _spec(
        db,
        user=user,
        vmid=vmid,
        status=SpecChangeRequestStatus.approved,
        requested_cpu=4,
    )
    cluster["capacity"] = _capacity("node-a", cores=1, memory_gb=8)
    monkeypatch.setattr(svc.background_tasks, "is_active", lambda _tid: False)

    with pytest.raises(BadRequestError):
        svc.apply(session=db, request_id=request.id, user=user)
    assert _reload(db, request.id).apply_started_at is None


# ---------------------------------------------------------------- ledger


def test_ledger_lists_only_approved_unapplied_growth(db: Session, cluster) -> None:
    user = _user(db)
    vmids = [_vmid() for _ in range(5)]
    cluster["guests"] = [
        {"vmid": vmid, "node": f"n{index}", "resource_type": "lxc"}
        for index, vmid in enumerate(vmids)
    ]
    approved = SpecChangeRequestStatus.approved
    counted = _spec(
        db,
        user=user,
        vmid=vmids[0],
        status=approved,
        requested_cpu=4,
        requested_memory=4096,
        requested_disk=30,
    )
    _spec(db, user=user, vmid=vmids[1], requested_cpu=4)  # 還沒核准
    _spec(
        db,
        user=user,
        vmid=vmids[2],
        status=approved,
        requested_cpu=4,
        applied_at=datetime.now(timezone.utc),
    )
    _spec(db, user=user, vmid=vmids[3], status=approved, requested_cpu=1)  # 調小
    _spec(
        db,
        user=user,
        vmid=vmids[4],
        status=approved,
        change_type=SpecChangeType.expiry,
        requested_cpu=None,
    )

    machines = pending_capacity.approved_spec_change_machines(db)

    assert machines == [
        pending_capacity.PendingMachine(
            node="n0",
            cpu_cores=2.0,
            memory_bytes=2048 * 1024**2,
            disk_gb=10,
            resource_type="lxc",
            # 既有機器的增量不增加 guest 數量：機器本身已在執行中數量裡
            guest_count=0,
        )
    ]
    assert pending_capacity.approved_spec_change_machines(
        db, exclude_request_id=counted.id
    ) == []


def test_disk_storage_reads_the_main_disk(cluster) -> None:
    assert svc._disk_storage("node-a", 1, "qemu") == "local-lvm"
    cluster["disk"] = ""
    assert svc._disk_storage("node-a", 1, "qemu") is None


def test_node_capacity_issues_loads_cluster_state_once(
    db: Session, cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一筆檢查：先抓節點容量、再抓已核准未套用規格調整的帳本，兩次要用同一份快照。"""
    user = _user(db)
    target_vmid, other_vmid = _vmid(), _vmid()
    _resource(db, user=user, vmid=target_vmid)
    _resource(db, user=user, vmid=other_vmid)
    cluster["guests"] = [
        {"vmid": other_vmid, "node": "node-a", "resource_type": "qemu"},
    ]
    # 另一張已核准、還沒套用的規格調整：approved_spec_change_machines
    # 會為它再抓一次叢集快照找機器所在節點。
    _spec(
        db,
        user=user,
        vmid=other_vmid,
        status=SpecChangeRequestStatus.approved,
        requested_cpu=4,
    )
    request = _spec(db, user=user, vmid=target_vmid, requested_cpu=3)

    fetch_count = {"count": 0}

    def _fresh():
        fetch_count["count"] += 1
        return [], [ResourceSnapshot(**guest) for guest in cluster["guests"]]

    monkeypatch.setattr(
        placement_support, "load_cluster_state", _REAL_LOAD_CLUSTER_STATE
    )
    monkeypatch.setattr(placement_support, "_load_cluster_state_fresh", _fresh)

    issues = svc._node_capacity_issues(
        db,
        request,
        node="node-a",
        resource_type="qemu",
        cores=1,
        memory_mb=0,
        disk_gb=0,
    )

    assert issues == []
    assert fetch_count["count"] == 1
    # 下一次檢查不共用上一次的快照，仍要重新抓
    svc._node_capacity_issues(
        db,
        request,
        node="node-a",
        resource_type="qemu",
        cores=1,
        memory_mb=0,
        disk_gb=0,
    )
    assert fetch_count["count"] == 2
