"""兩套分配帳本互相扣量（app.services.vm.pending_capacity）與它的使用端。

- 班級容量預檢要扣掉已核准、還沒建出來的申請單（快速練習、一般申請）。
- 申請單選點要扣掉班級已預留、還沒建出來的機器。
- 快速練習照整組預檢算好的落點建，不讓第一台自己挑叢集。
"""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.domain.placement.models import WorkingStoragePool
from app.domain.placement.schemas import NodeCapacity
from app.models import (
    ClassCapacityReservation,
    TeachingClassMachineNode,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.schemas.gpu import (
    GPUDeviceMap,
    GPUMappingDetail,
    GPUProfileOption,
    GPUUsageInfo,
)
from app.services import quick_practice
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import (
    MachineFootprint,
    PendingGpuChange,
)
from app.services.teaching import class_capacity_service
from app.services.vm import pending_capacity, placement_service, placement_support
from app.services.vm.pending_capacity import CapacityError, PendingMachine

GIB = 1024**3
MIB = 1024**2
NOW = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _request(**overrides) -> VMRequest:
    defaults = dict(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        reason="ledger",
        resource_type="lxc",
        hostname="ledger",
        cores=2,
        memory=2048,
        rootfs_size=8,
        password="encrypted",
        storage="local-lvm",
        environment_type="Test",
        ostemplate="local:vztmpl/debian.tar.zst",
        status=VMRequestStatus.approved,
        provisioning_status=VMProvisioningStatus.idle,
        assigned_node="pve1",
        start_at=NOW,
        end_at=NOW + timedelta(hours=2),
        created_at=NOW - timedelta(days=1),
    )
    defaults.update(overrides)
    return VMRequest(**defaults)


def _capacity(
    name: str, *, cores: float = 16.0, memory_gb: int = 32, gpus: int = 0
) -> NodeCapacity:
    return NodeCapacity(
        node=name,
        status="online",
        gpu_count=gpus,
        running_resources=0,
        guest_soft_limit=100,
        total_cpu_cores=cores,
        allocatable_cpu_cores=cores,
        total_memory_bytes=memory_gb * GIB,
        allocatable_memory_bytes=memory_gb * GIB,
        total_disk_bytes=1024 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )


# ---------------------------------------------------------------- ledger


def test_unbuilt_requests_only_count_approved_machines_still_to_build(session):
    counted = _request(hostname="queued", cores=3, memory=4096, rootfs_size=12)
    cloning = _request(
        hostname="cloning",
        provisioning_status=VMProvisioningStatus.running,
        assigned_node=None,
        desired_node="pve2",
    )
    no_end = _request(hostname="forever", end_at=None, assigned_node="pve3")
    ignored = [
        _request(hostname="built", vmid=101),
        _request(hostname="failed", provisioning_status=VMProvisioningStatus.failed),
        _request(hostname="pending", status=VMRequestStatus.pending),
        _request(hostname="cancelled", status=VMRequestStatus.cancelled),
        _request(hostname="expired", end_at=NOW - timedelta(minutes=1)),
        _request(hostname="unplaced", assigned_node=None),
    ]
    session.add_all([counted, cloning, no_end, *ignored])
    session.commit()

    machines = pending_capacity.unbuilt_request_machines(session, now=NOW)

    by_node = {machine.node: machine for machine in machines}
    assert set(by_node) == {"pve1", "pve2", "pve3"}
    assert by_node["pve1"] == PendingMachine(
        node="pve1",
        cpu_cores=3.0,
        memory_bytes=4096 * MIB,
        disk_gb=12,
        resource_type="lxc",
    )


def test_class_reservations_can_exclude_one_class(session):
    mine, other = uuid.uuid4(), uuid.uuid4()
    for class_id in (mine, other):
        spec = TeachingClassMachineNode(
            id=uuid.uuid4(),
            class_id=class_id,
            node_key="lab",
            source_type="custom",
            name="lab",
            role="target",
            resource_type="vm",
            cpu=2,
            memory_mb=1024,
            disk_gb=20,
            network="lab-net",
        )
        session.add(spec)
        session.add(
            ClassCapacityReservation(
                class_id=class_id,
                course_version_id=uuid.uuid4(),
                student_count=1,
                machine_count=1,
                cpu_cores=2,
                memory_mb=1024,
                disk_gb=20,
                ip_count=1,
                network_count=1,
                placement_plan={},
                student_placements={str(spec.id): {str(uuid.uuid4()): f"n-{class_id}"}},
            )
        )
    session.commit()

    machines = pending_capacity.class_reservation_machines(
        session, exclude_class_id=mine
    )
    assert [machine.node for machine in machines] == [f"n-{other}"]
    assert machines[0].disk_gb == 20 and machines[0].resource_type == "vm"


def test_legacy_reservation_counts_cpu_and_ram_without_disk(session):
    session.add(
        ClassCapacityReservation(
            class_id=uuid.uuid4(),
            course_version_id=uuid.uuid4(),
            student_count=1,
            machine_count=1,
            cpu_cores=4,
            memory_mb=1,
            disk_gb=1,
            ip_count=1,
            network_count=1,
            placement_plan={"a1": {"cpu_cores": 4, "memory_bytes": 2 * GIB}},
            student_placements={},
        )
    )
    session.commit()
    [machine] = pending_capacity.class_reservation_machines(session)
    assert (machine.node, machine.cpu_cores, machine.memory_bytes, machine.disk_gb) == (
        "a1",
        4.0,
        2 * GIB,
        0,
    )


def test_subtract_from_capacities_clamps_and_clears_candidate():
    capacities = [_capacity("pve1", cores=4, memory_gb=4), _capacity("pve2")]
    pending_capacity.subtract_from_capacities(
        capacities,
        [
            PendingMachine("pve1", 3.0, 2 * GIB, 0, "vm"),
            PendingMachine("pve1", 3.0, 3 * GIB, 0, "vm"),
            PendingMachine("unknown", 1.0, GIB, 0, "vm"),
        ],
    )
    assert capacities[0].allocatable_cpu_cores == 0.0
    assert capacities[0].allocatable_memory_bytes == 0
    assert capacities[0].candidate is False
    assert capacities[1].allocatable_cpu_cores == 16.0


def test_lock_allocation_is_a_noop_without_postgres(session):
    pending_capacity.lock_allocation(session)
    pending_capacity.lock_allocation(session)


# ------------------------------------------------ approved GPU changes


def _gpu_change(**overrides) -> PendingGpuChange:
    """預設是一張要把 150（4 核、8 GB、32 GB）從 pve-a 搬到 pve-b、掛一張 gpu0
    的顯卡調整。"""
    values = dict(
        request_id=uuid.uuid4(),
        vmid=150,
        node="pve-b",
        source_node="pve-a",
        moving=True,
        slots={"gpu0": 1},
        cpu_cores=4.0,
        memory_bytes=8192 * MIB,
        disk_gb=32,
    )
    values.update(overrides)
    return PendingGpuChange(**values)


@pytest.fixture
def gpu_changes(monkeypatch):
    """換掉 pending_gpu_changes；回傳的 dict 記下呼叫時帶的排除參數。

    共用帳本不可逐台讀 PVE 設定：``machine_footprint`` 一被呼叫就讓測試失敗。
    """
    state = {"changes": [], "excluded": []}

    def pending_gpu_changes(_session, *, exclude_request_id=None):
        state["excluded"].append(exclude_request_id)
        return list(state["changes"])

    def machine_footprint(node, vmid, *, session):
        raise AssertionError(f"ledger read the config of {vmid} on {node}")

    monkeypatch.setattr(gas, "pending_gpu_changes", pending_gpu_changes)
    monkeypatch.setattr(gas, "machine_footprint", machine_footprint)
    return state


def test_approved_gpu_change_reserves_whole_machine_on_target(session, gpu_changes):
    gpu_changes["changes"] = [_gpu_change()]
    excluded = uuid.uuid4()

    machines = pending_capacity.approved_gpu_change_machines(
        session, exclude_request_id=excluded
    )

    assert machines == [
        PendingMachine(
            node="pve-b",
            cpu_cores=4.0,
            memory_bytes=8192 * MIB,
            disk_gb=32,
            resource_type="vm",
            gpu_slots=1,
        )
    ]
    assert gpu_changes["excluded"] == [excluded]


def test_approved_gpu_change_staying_reserves_only_slot(session, gpu_changes):
    # 留在原節點：申請帶的整台大小不算，機器本身已在 PVE 的已分配量裡
    gpu_changes["changes"] = [
        _gpu_change(node="pve-a", moving=False, slots={"gpu0": 1})
    ]

    [machine] = pending_capacity.approved_gpu_change_machines(session)

    assert machine.cpu_cores == 0.0
    assert machine.memory_bytes == 0
    assert machine.disk_gb == 0
    assert machine.gpu_slots == 1
    assert machine.node == "pve-a"


def test_approved_gpu_change_ledger_does_not_read_machine_footprint(
    session, gpu_changes
):
    """來源節點離線、設定讀不到時，帳本照樣算得出來（不逐台讀 PVE 設定）。"""
    gpu_changes["changes"] = [
        _gpu_change(),
        _gpu_change(vmid=151, cpu_cores=0.0, memory_bytes=0, disk_gb=0),
    ]

    machines = pending_capacity.approved_gpu_change_machines(session)

    assert [(m.node, m.cpu_cores, m.gpu_slots) for m in machines] == [
        ("pve-b", 4.0, 1),
        ("pve-b", 0.0, 1),
    ]


def test_exact_gpu_move_ledger_uses_current_footprint_for_persisted_row(
    session, gpu_changes, monkeypatch
):
    gpu_changes["changes"] = [
        _gpu_change(disk_gb=10, target_storage="local-lvm")
    ]
    monkeypatch.setattr(
        gas,
        "machine_footprint",
        lambda _node, _vmid, *, session: MachineFootprint(
            cores=2,
            memory_mb=4096,
            local_disk_gb=60,
            local_storages=frozenset({"local-lvm"}),
        ),
    )

    [machine] = pending_capacity.approved_gpu_change_machines(
        session, exact_disk_gb=True
    )

    assert machine.disk_gb == 60
    assert machine.target_storage == "local-lvm"


def test_exact_gpu_move_ledger_fails_closed_when_footprint_is_unreadable(
    session, gpu_changes
):
    gpu_changes["changes"] = [
        _gpu_change(disk_gb=10, target_storage="local-lvm")
    ]

    with pytest.raises(CapacityError, match="exact storage footprint"):
        pending_capacity.approved_gpu_change_machines(
            session, exact_disk_gb=True
        )


def test_exact_gpu_move_ledger_rejects_unknown_disk_for_every_move(
    session, gpu_changes, monkeypatch
):
    gpu_changes["changes"] = [
        _gpu_change(target_storage="local-lvm"),
        _gpu_change(vmid=151, target_storage="local-lvm"),
    ]
    monkeypatch.setattr(
        gas,
        "machine_footprint",
        lambda _node, _vmid, *, session: SimpleNamespace(
            local_disk_gb=1,
            local_disk_known=False,
        ),
    )

    with pytest.raises(CapacityError, match="exact storage footprint"):
        pending_capacity.approved_gpu_change_machines(
            session, exact_disk_gb=True
        )


def test_subtract_from_capacities_takes_gpu_slots():
    capacities = [_capacity("pve1", gpus=2)]
    assert capacities[0].allocatable_gpu_slots == 2

    pending_capacity.subtract_from_capacities(
        capacities,
        [
            PendingMachine("pve1", 0.0, 0, 0, "vm", gpu_slots=1),
            # 沒帶顯卡名額的既有寫法不動 GPU
            PendingMachine("pve1", 1.0, GIB, 0, "vm"),
        ],
    )
    assert capacities[0].allocatable_gpu_slots == 1
    assert capacities[0].allocatable_cpu_cores == 15.0
    assert capacities[0].candidate is True

    pending_capacity.subtract_from_capacities(
        capacities, [PendingMachine("pve1", 0.0, 0, 0, "vm", gpu_slots=5)]
    )
    assert capacities[0].allocatable_gpu_slots == 0


def test_pending_gpu_reservations_use_profile_vram(monkeypatch) -> None:
    profiles = [
        GPUProfileOption(
            mdev_type="nvidia-4", vram_mb=4096, max_instances=32, creatable=True
        ),
        GPUProfileOption(
            mdev_type="nvidia-35", vram_mb=35840, max_instances=4, creatable=True
        ),
    ]
    detail = GPUMappingDetail(
        id="gpu0",
        maps=[
            GPUDeviceMap(node="pve-a", path=f"0000:15:{i // 8:02d}.{i % 8}")
            for i in range(32)
        ],
        physical_gpu_count=1,
        device_count=32,
        capacity_count=32,
        available_count=32,
        has_mdev=True,
        mdev_status="mdev",
        total_vram_mb=140 * 1024,
        profiles=profiles,
    )
    monkeypatch.setattr(gpu_service, "list_gpu_mappings", lambda: [detail])
    monkeypatch.setattr(
        gpu_service, "get_gpu_mapping", lambda _mapping_id, node=None: detail
    )
    monkeypatch.setattr(
        gpu_service,
        "_build_usage_map",
        lambda: {
            "gpu0": [
                GPUUsageInfo(
                    vmid=9000 + index,
                    node="pve-a",
                    status="running",
                    mdev_type="nvidia-35",
                )
                for index in range(1)
            ]
        },
    )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda _node: gpu_service.UsageScan(
            usage=gpu_service._build_usage_map()
        ),
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", lambda _node: 1)
    capacity = _capacity("pve-a", gpus=32)
    machine = PendingMachine(
        node="pve-a",
        cpu_cores=0,
        memory_bytes=0,
        disk_gb=0,
        resource_type="vm",
        gpu_slots=1,
        gpu_reservations={(1, "pve-a", "gpu0", "nvidia-35"): 1},
    )

    pending_capacity.subtract_from_capacities([capacity], [machine])

    # One running + one pending 35 GB profile leaves 70 GB, or 17 4 GB instances.
    assert capacity.allocatable_gpu_slots == 17


def test_request_external_load_includes_gpu_changes(session, gpu_changes):
    gpu_changes["changes"] = [_gpu_change()]

    load = pending_capacity.request_external_load(session, active_at=NOW)

    assert (
        PendingMachine(
            node="pve-b",
            cpu_cores=4.0,
            memory_bytes=8192 * MIB,
            disk_gb=32,
            resource_type="vm",
            gpu_slots=1,
        )
        in load
    )
    assert gpu_changes["excluded"] == [None]


# ------------------------------------------------- class capacity precheck


def test_class_precheck_counts_queued_quick_practice_machines(session, monkeypatch):
    """快速練習已核准、還在排隊 clone 的機器不能被當成空位分給整班。"""
    # 不設到期時間：服務端以實際時間判斷是否到期
    session.add(_request(assigned_node="a1", cores=1, memory=7 * 1024, end_at=None))
    session.commit()
    machine = TeachingClassMachineNode(
        id=uuid.uuid4(),
        class_id=uuid.uuid4(),
        node_key="lab",
        source_type="custom",
        name="lab",
        role="target",
        resource_type="lxc",
        cpu=1,
        memory_mb=2048,
        disk_gb=8,
        network="lab-net",
    )
    monkeypatch.setattr(
        class_capacity_service,
        "class_eligibility",
        lambda _s, *, nodes: ({machine.id: {"a1"}}, {1}, []),
    )
    monkeypatch.setattr(
        class_capacity_service.placement_support, "load_cluster_state", lambda: ([], [])
    )
    monkeypatch.setattr(
        class_capacity_service.placement_support,
        "build_live_node_capacities",
        lambda **_kw: [_capacity("a1", memory_gb=8)],
    )
    monkeypatch.setattr(
        class_capacity_service.placement_service,
        "get_overcommit_ratios",
        lambda _s: (1.0, 1.0),
    )
    monkeypatch.setattr(class_capacity_service, "get_connection_id_for_node", lambda _n: 1)

    _plan, _placements, issues = class_capacity_service._evaluate_cluster_capacity(
        session, nodes=[machine], student_ids=[uuid.uuid4()]
    )

    # 8 GB 被排隊中的 7 GB 佔走，只剩 1 GB，放不下 2 GB 的班級機器
    assert len(issues) == 1 and "RAM" in issues[0]


def test_student_added_after_reservation_follows_reserved_cluster(session):
    machine_id, class_id = uuid.uuid4(), uuid.uuid4()
    session.add(
        ClassCapacityReservation(
            class_id=class_id,
            course_version_id=uuid.uuid4(),
            student_count=3,
            machine_count=3,
            cpu_cores=1,
            memory_mb=1,
            disk_gb=1,
            ip_count=1,
            network_count=1,
            placement_plan={},
            student_placements={
                str(machine_id): {
                    str(uuid.uuid4()): "b2",
                    str(uuid.uuid4()): "b1",
                    str(uuid.uuid4()): "b1",
                }
            },
        )
    )
    session.commit()
    # 沒有逐位落點的學生：跟著同一台機器最多同學的節點，不另外挑叢集
    assert (
        class_capacity_service._reserved_placement(
            session, class_id=class_id, machine_node_id=machine_id, user_id=uuid.uuid4()
        )
        == "b1"
    )
    # 這台機器整個沒有落點（舊資料）時維持回 None
    assert (
        class_capacity_service._reserved_placement(
            session,
            class_id=class_id,
            machine_node_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
        )
        is None
    )


# -------------------------------------------------- quick-practice precheck


def test_quick_practice_precheck_returns_planned_nodes(monkeypatch):
    from tests.services.test_quick_practice_publication_retry import _capacity_nodes

    nodes = _capacity_nodes()
    user_id = uuid.uuid4()
    monkeypatch.setattr(quick_practice, "_node_disk_gb", lambda _s, _n: 8)
    monkeypatch.setattr(
        class_capacity_service,
        "_evaluate_cluster_capacity",
        lambda _s, *, nodes, student_ids, **_kw: (
            {},
            {node.id: {student_ids[0]: "pve3"} for node in nodes},
            [],
        ),
    )
    assert quick_practice._assert_cluster_capacity(
        None, nodes=nodes, user_id=user_id
    ) == {node.id: "pve3" for node in nodes}


# ------------------------------------------------------- request placement


@pytest.fixture
def placement_env(monkeypatch):
    state = {
        "nodes": [_capacity("pve1"), _capacity("pve2"), _capacity("other")],
        "class_machines": [],
        "pools": {},
        "managed": False,
    }
    monkeypatch.setattr(
        pending_capacity,
        "request_external_load",
        lambda _s, **_kw: list(state["class_machines"]),
    )
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        placement_support,
        "build_live_node_capacities",
        lambda **_kw: [item.model_copy(deep=True) for item in state["nodes"]],
    )

    def _pool_state(*, session, node_names):
        # 和真的一樣每次給新的物件，試放不會留到下一次查詢
        return (
            {name: copy.deepcopy(state["pools"].get(name, [])) for name in node_names},
            state["managed"],
        )

    monkeypatch.setattr(placement_support, "build_storage_pool_state", _pool_state)
    policy = placement_service.placement_policy
    monkeypatch.setattr(policy, "get_overcommit_ratios", lambda _s: (1.0, 1.0))
    monkeypatch.setattr(policy, "get_memory_overcommit_ratio", lambda _s: 1.0)
    monkeypatch.setattr(policy, "get_placement_tuning", lambda *, session: _tuning())
    # pve1 優先：沒有其他條件時策略會選它
    monkeypatch.setattr(
        policy, "get_node_priorities", lambda _s: {"pve1": 1, "pve2": 2, "other": 3}
    )
    monkeypatch.setattr(
        policy, "get_placement_strategy", lambda _s: "priority_dominant_share"
    )
    monkeypatch.setattr(
        placement_service.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **_kw: [],
    )
    monkeypatch.setattr(
        placement_support, "allowed_template_nodes_for_request", lambda _r: None
    )
    monkeypatch.setattr(
        placement_support, "allowed_affinity_nodes_for_request", lambda **_kw: None
    )
    monkeypatch.setattr(placement_support, "template_source_node", lambda _r: None)
    monkeypatch.setattr(
        placement_support,
        "connection_nodes_of",
        lambda node: {"pve1", "pve2"} if node in {"pve1", "pve2"} else {node},
    )
    return state


def _tuning():
    from app.domain.placement.models import PlacementTuning

    return PlacementTuning(
        reassignment_cost=0.15,
        peak_cpu_margin=1.1,
        peak_memory_margin=1.05,
        loadavg_warn_per_core=0.8,
        loadavg_max_per_core=1.5,
        loadavg_penalty_weight=0.9,
        disk_contention_warn_share=0.7,
        disk_contention_high_share=0.9,
        disk_penalty_weight=0.75,
    )


def _pool(name: str, *, avail_gb: float) -> WorkingStoragePool:
    return WorkingStoragePool(
        storage=name,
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


def test_preplace_storage_uses_selected_pool_and_fails_when_full() -> None:
    local = _pool("local-lvm", avail_gb=100)
    zfs = _pool("local-zfs", avail_gb=500)
    pools = {"pve-b": [local, zfs]}
    first = PendingMachine("pve-b", 0, 0, 60, "vm", target_storage="local-lvm")

    pending_capacity.preplace_storage(
        pools, [first], disk_overcommit_ratio=1.0, tuning=_tuning()
    )

    assert local.avail_gb == 40
    assert zfs.avail_gb == 500

    second = PendingMachine("pve-b", 0, 0, 60, "vm", target_storage="local-lvm")
    with pytest.raises(ValueError, match="cannot fit"):
        pending_capacity.preplace_storage(
            pools, [second], disk_overcommit_ratio=1.0, tuning=_tuning()
        )
    assert zfs.avail_gb == 500


def test_preplace_storage_skips_explicit_shared_move() -> None:
    pool = _pool("local-lvm", avail_gb=100)
    machine = PendingMachine("pve-b", 0, 0, 60, "vm", target_storage="")

    pending_capacity.preplace_storage(
        {"pve-b": [pool]}, [machine], disk_overcommit_ratio=1.0, tuning=_tuning()
    )

    assert pool.avail_gb == 100


def test_preplace_gpu_move_without_selected_pool_fails_even_with_zero_disk() -> None:
    machine = PendingMachine(
        "pve-b", 0, 0, 0, "vm", target_storage=None, gpu_move=True
    )

    with pytest.raises(CapacityError):
        pending_capacity.preplace_storage(
            {"pve-b": [_pool("local-lvm", avail_gb=100)]},
            [machine],
            disk_overcommit_ratio=1.0,
            tuning=_tuning(),
        )


def test_preplace_gpu_move_zero_disk_reserves_one_gb() -> None:
    pool = _pool("local-lvm", avail_gb=100)
    machine = PendingMachine(
        "pve-b", 0, 0, 0, "vm", target_storage="local-lvm", gpu_move=True
    )

    pending_capacity.preplace_storage(
        {"pve-b": [pool]},
        [machine],
        disk_overcommit_ratio=1.0,
        tuning=_tuning(),
    )

    assert pool.avail_gb == 99


def test_exact_preplace_gpu_move_with_approximate_disk_fails_closed() -> None:
    machine = PendingMachine(
        "pve-b",
        0,
        0,
        10,
        "vm",
        target_storage="local-lvm",
        gpu_move=True,
        gpu_move_disk_exact=False,
    )

    with pytest.raises(CapacityError, match="exact disk footprint"):
        pending_capacity.preplace_storage(
            {"pve-b": [_pool("local-lvm", avail_gb=100)]},
            [machine],
            disk_overcommit_ratio=1.0,
            tuning=_tuning(),
            require_exact_gpu_move_disk=True,
        )


def test_request_placement_skips_capacity_reserved_by_a_class(placement_env):
    placement_env["nodes"] = [_capacity("pve1", cores=4), _capacity("pve2", cores=4)]
    # 班級在 pve1 預留了 3 核還沒建：pve1 只剩 1 核，放不下 2 核的申請
    placement_env["class_machines"] = [PendingMachine("pve1", 3.0, GIB, 0, "lxc")]

    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_request()
    )

    assert selection.node == "pve2"


def test_request_placement_skips_storage_reserved_by_a_class(placement_env):
    placement_env["managed"] = True
    placement_env["pools"] = {
        "pve1": [_pool("local-lvm", avail_gb=10)],
        "pve2": [_pool("local-lvm", avail_gb=10)],
    }
    # 班級在 pve1 的儲存區預留了 8 GB：剩 2 GB，放不下 8 GB 的申請
    placement_env["class_machines"] = [PendingMachine("pve1", 0.0, 0, 8, "lxc")]

    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_request()
    )

    assert selection.node == "pve2"


def test_preferred_node_wins_over_strategy(placement_env):
    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_request(), preferred_node="pve2"
    )
    assert selection.node == "pve2"


def test_preferred_node_falls_back_inside_its_cluster_only(placement_env):
    # 預檢選的 pve2 剛好滿了：退回同叢集的 pve1，不能跑去別的叢集
    placement_env["nodes"] = [
        _capacity("pve1"),
        _capacity("pve2", cores=1),
        _capacity("other"),
    ]
    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_request(), preferred_node="pve2"
    )
    assert selection.node == "pve1"

    placement_env["nodes"] = [
        _capacity("pve1", cores=1),
        _capacity("pve2", cores=1),
        _capacity("other"),
    ]
    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_request(), preferred_node="pve2"
    )
    # 整個叢集都放不下就明確失敗，不建到 other
    assert selection.node is None


# ------------------------------------------------------------ time windows


def test_unbuilt_requests_outside_the_window_do_not_block(session):
    """下週才開始的一般申請，不能擋掉現在要開、兩小時後到期的練習。"""
    soon = _request(hostname="soon", start_at=NOW + timedelta(hours=1))
    next_week = _request(
        hostname="next-week",
        start_at=NOW + timedelta(days=7),
        end_at=NOW + timedelta(days=8),
    )
    session.add_all([soon, next_week])
    session.commit()

    within_two_hours = pending_capacity.unbuilt_request_machines(
        session, now=NOW, until=NOW + timedelta(hours=2)
    )
    no_limit = pending_capacity.unbuilt_request_machines(session, now=NOW)

    assert len(within_two_hours) == 1
    assert len(no_limit) == 2


def _teaching_class(session, *, end_date, end_time):
    """結束日當天有兩段課的班級；``end_time`` 是比較晚那一段的下課時間。"""
    from datetime import time as dtime

    from app.models import TeachingClass
    from tests.utils.class_schedule import add_slot

    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Net",
        code="NET",
        term="115-1",
        start_date=end_date - timedelta(days=90),
        end_date=end_date,
        timezone="Asia/Taipei",
    )
    session.add(item)
    session.flush()
    weekday = end_date.weekday()
    add_slot(session, item.id, weekday=weekday, start=dtime(7, 0), end=dtime(8, 0))
    add_slot(session, item.id, weekday=weekday, start=dtime(9, 0), end=end_time)
    return item


def test_class_reservations_stop_counting_after_the_class_ends(session):
    from datetime import time as dtime

    item = _teaching_class(session, end_date=NOW.date(), end_time=dtime(12, 0))
    spec = TeachingClassMachineNode(
        id=uuid.uuid4(),
        class_id=item.id,
        node_key="lab",
        source_type="custom",
        name="lab",
        role="target",
        resource_type="lxc",
        cpu=2,
        memory_mb=1024,
        disk_gb=8,
        network="lab-net",
    )
    session.add(spec)
    session.add(
        ClassCapacityReservation(
            class_id=item.id,
            course_version_id=uuid.uuid4(),
            student_count=1,
            machine_count=1,
            cpu_cores=2,
            memory_mb=1024,
            disk_gb=8,
            ip_count=1,
            network_count=1,
            placement_plan={},
            student_placements={str(spec.id): {str(uuid.uuid4()): "pve1"}},
        )
    )
    session.commit()

    # 結束日最晚那一段在台北 12:00 下課 = UTC 04:00 結束
    end = pending_capacity.class_end_at(session, item)
    assert end == datetime(NOW.year, NOW.month, NOW.day, 4, 0, tzinfo=UTC)
    before = pending_capacity.class_reservation_machines(
        session, active_at=end - timedelta(minutes=1)
    )
    after = pending_capacity.class_reservation_machines(session, active_at=end)
    assert len(before) == 1
    assert after == []
