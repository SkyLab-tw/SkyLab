"""兩套分配帳本互相扣量（app.services.vm.pending_capacity）與它的使用端。

- 班級容量預檢要扣掉已核准、還沒建出來的申請單（快速練習、一般申請）。
- 申請單選點要扣掉班級已預留、還沒建出來的機器。
- 快速練習照整組預檢算好的落點建，不讓第一台自己挑叢集。
"""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.domain.placement.models import WorkingStoragePool
from app.domain.placement.schemas import NodeCapacity, ResourceSnapshot
from app.models import (
    ClassCapacityReservation,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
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


def test_class_reservations_can_exclude_one_class(session, monkeypatch):
    from app.services.proxmox import provisioning_service

    # 自訂 VM 會查 PVE 範本節點；這個測試只驗證排除邏輯，替身回固定節點
    monkeypatch.setattr(
        provisioning_service, "get_vm_target_node", lambda _vmid: "pve1"
    )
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


def _pending_spec(**overrides) -> TeachingClassMachineNode:
    defaults = dict(
        id=uuid.uuid4(),
        class_id=uuid.uuid4(),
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
    defaults.update(overrides)
    return TeachingClassMachineNode(**defaults)


def _pending_reservation(spec: TeachingClassMachineNode, node: str) -> ClassCapacityReservation:
    return ClassCapacityReservation(
        class_id=spec.class_id,
        course_version_id=uuid.uuid4(),
        student_count=1,
        machine_count=1,
        cpu_cores=2,
        memory_mb=1024,
        disk_gb=20,
        ip_count=1,
        network_count=1,
        placement_plan={},
        student_placements={str(spec.id): {str(uuid.uuid4()): node}},
    )


def test_machine_template_node_custom_vm_uses_pve_template_node_and_caches(
    session, monkeypatch
):
    from app.services.proxmox import provisioning_service

    seen: list[int] = []
    monkeypatch.setattr(
        provisioning_service,
        "get_vm_target_node",
        lambda vmid: seen.append(vmid) or "pve1",
    )
    spec = _pending_spec(custom_image_ref="123")
    cache: dict[uuid.UUID, str | None] = {}
    assert pending_capacity._machine_template_node(session, spec, cache) == "pve1"
    assert pending_capacity._machine_template_node(session, spec, cache) == "pve1"
    assert seen == [123]


def test_machine_template_node_custom_lxc_has_no_template_node(session, monkeypatch):
    from app.services.proxmox import provisioning_service

    def _unexpected(_vmid: int) -> str:
        raise AssertionError("自訂 LXC 不應查詢 PVE 範本節點")

    monkeypatch.setattr(provisioning_service, "get_vm_target_node", _unexpected)
    spec = _pending_spec(resource_type="lxc", custom_image_ref="local:vztmpl/x.tar.zst")
    assert (
        pending_capacity._machine_template_node(session, spec, {}) is None
    )


def test_machine_template_node_custom_vm_missing_template_logs_and_caches_none(
    session, monkeypatch, caplog
):
    from app.exceptions import NotFoundError
    from app.services.proxmox import provisioning_service

    seen: list[int] = []

    def _missing(vmid: int) -> str:
        seen.append(vmid)
        raise NotFoundError(f"VM template {vmid} not found")

    monkeypatch.setattr(provisioning_service, "get_vm_target_node", _missing)
    spec = _pending_spec(custom_image_ref="123")
    cache: dict[uuid.UUID, str | None] = {}
    with caplog.at_level(logging.ERROR, logger=pending_capacity.__name__):
        assert pending_capacity._machine_template_node(session, spec, cache) is None
        # 第二次呼叫走 cache，不再查詢
        assert pending_capacity._machine_template_node(session, spec, cache) is None
    assert seen == [123]
    errors = [
        record for record in caplog.records if record.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert str(spec.class_id) in message
    assert str(spec.id) in message
    assert "123" in message


def test_class_reservation_machines_keeps_other_classes_when_custom_vm_template_missing(
    session, monkeypatch
):
    from app.exceptions import NotFoundError
    from app.services.proxmox import provisioning_service

    def _lookup(vmid: int) -> str:
        if vmid == 999:
            raise NotFoundError(f"VM template {vmid} not found")
        return "pve1"

    monkeypatch.setattr(provisioning_service, "get_vm_target_node", _lookup)
    missing = _pending_spec(custom_image_ref="999")
    present = _pending_spec(custom_image_ref="123")
    session.add_all([missing, present])
    session.add(_pending_reservation(missing, "pve-missing"))
    session.add(_pending_reservation(present, "pve2"))
    session.commit()

    machines = pending_capacity.class_reservation_machines(session)

    by_node = {machine.node: machine for machine in machines}
    assert set(by_node) == {"pve-missing", "pve2"}
    assert by_node["pve-missing"].template_node is None
    assert by_node["pve2"].template_node == "pve1"


def test_machine_template_node_custom_vm_other_errors_propagate(
    session, monkeypatch
):
    from app.services.proxmox import provisioning_service

    def _down(_vmid: int) -> str:
        raise RuntimeError("connection down")

    monkeypatch.setattr(provisioning_service, "get_vm_target_node", _down)
    spec = _pending_spec(custom_image_ref="123")
    cache: dict[uuid.UUID, str | None] = {}
    with pytest.raises(RuntimeError, match="connection down"):
        pending_capacity._machine_template_node(session, spec, cache)
    assert cache == {}


def test_class_reservation_machines_custom_vm_carries_template_node(
    session, monkeypatch
):
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(
        provisioning_service, "get_vm_target_node", lambda vmid: "pve1"
    )
    spec = _pending_spec(custom_image_ref="123")
    session.add(spec)
    session.add(_pending_reservation(spec, "pve2"))
    session.commit()

    [machine] = pending_capacity.class_reservation_machines(session)
    assert machine.node == "pve2"
    assert machine.template_node == "pve1"


def test_preplace_storage_custom_vm_on_other_node_only_uses_shared_storage() -> None:
    local = _pool("local-lvm", avail_gb=100)
    shared = _pool("shared-zfs", avail_gb=30)
    shared.is_shared = True
    pools = {"pve2": [local, shared]}
    machine = PendingMachine(
        "pve2", 2.0, 1024 * MIB, 20, "vm", template_node="pve1"
    )

    pending_capacity.preplace_storage(
        pools, [machine], disk_overcommit_ratio=1.0, tuning=_tuning()
    )

    assert shared.avail_gb == 10
    assert local.avail_gb == 100


def test_preplace_storage_custom_vm_without_shared_storage_does_not_use_local() -> None:
    local = _pool("local-lvm", avail_gb=100)
    machine = PendingMachine(
        "pve2", 2.0, 1024 * MIB, 20, "vm", template_node="pve1"
    )

    pending_capacity.preplace_storage(
        {"pve2": [local]}, [machine], disk_overcommit_ratio=1.0, tuning=_tuning()
    )

    assert local.avail_gb == 100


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


def test_subtract_from_capacities_counts_pending_guests():
    # 待建機器也要算進 guest 數量上限：只扣 CPU／記憶體的話，同時段的
    # 待建機器再多，核准時都看不到上限
    capacity = NodeCapacity(
        node="pve1",
        status="online",
        running_resources=15,
        guest_soft_limit=16,
        total_cpu_cores=8.0,
        allocatable_cpu_cores=8.0,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=32 * GIB,
        total_disk_bytes=1024 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )
    pending_capacity.subtract_from_capacities(
        [capacity], [PendingMachine("pve1", 1.0, GIB, 0, "vm")]
    )
    assert capacity.running_resources == 16
    assert capacity.guest_overloaded is True
    assert capacity.candidate is False
    assert (
        placement_support.node_can_host_request(
            capacity,
            cores=1.0,
            memory_bytes=GIB,
            disk_bytes=GIB,
            gpu_required=0,
            has_managed_storage=False,
        )
        is False
    )


def test_subtract_from_capacities_guest_count_by_machine_kind():
    # 規格調整增量與不搬移的顯卡調整機器本身已算在執行中數量裡，不可再加 1；
    # 要搬移的顯卡調整與待建申請各加 1。
    capacity = NodeCapacity(
        node="pve1",
        status="online",
        running_resources=10,
        guest_soft_limit=16,
        total_cpu_cores=8.0,
        allocatable_cpu_cores=8.0,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=32 * GIB,
        total_disk_bytes=1024 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )
    pending_capacity.subtract_from_capacities(
        [capacity],
        [
            PendingMachine("pve1", 1.0, GIB, 0, "vm", guest_count=0),
            PendingMachine("pve1", 0.0, 0, 0, "vm", gpu_slots=1, guest_count=0),
            PendingMachine("pve1", 1.0, GIB, 0, "vm", guest_count=1),
            PendingMachine("pve1", 1.0, GIB, 0, "vm"),
        ],
    )
    assert capacity.running_resources == 12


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
    if "reservations" not in values:
        # 正式的 _pending_change 對搬移與留駐都會填 reservations（完整
        # (connection, 節點, mapping, profile) key），預設也帶上，否則帳本
        # 測試走的會是只有 slots 的舊相容分支。
        values["reservations"] = {(None, values["node"], "gpu0", None): 1}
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
    # gpu_reservations／gpu_move／gpu_move_disk_exact 是 compare=False，
    # == 比不到，漏帶時上面照樣通過；搬移申請要逐欄驗證。
    [machine] = machines
    assert machine.gpu_move is True
    # 沒選定儲存區也沒讀 exact footprint：近似磁碟不可當精確值
    assert machine.gpu_move_disk_exact is False
    assert machine.target_storage is None
    assert machine.gpu_reservations == {(None, "pve-b", "gpu0", None): 1}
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
    assert machine.gpu_move is False
    assert machine.gpu_move_disk_exact is True
    assert machine.gpu_reservations == {(None, "pve-a", "gpu0", None): 1}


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
    assert machine.gpu_move is True
    assert machine.gpu_move_disk_exact is True
    assert machine.gpu_reservations == {(None, "pve-b", "gpu0", None): 1}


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
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(
        gpu_service,
        "_get_mdev_types",
        lambda _node, _path: {
            "nvidia-4": gpu_service.MdevProfile("NVIDIA H200-4C", 4096, 32),
            "nvidia-35": gpu_service.MdevProfile("NVIDIA H200-35C", 35 * 1024, 4),
        },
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


def test_subtract_from_capacities_queries_gpu_free_slots_once(monkeypatch) -> None:
    """多個節點都有 profile 預留時，空位只查一次並把預留合併傳入。"""
    calls: list[list] = []

    def fake_free(reservations) -> dict[str, int]:
        calls.append(sorted(reservations))
        return {"pve-a": 10, "pve-b": 7}

    monkeypatch.setattr(gas, "get_gpu_free_slots_by_node", fake_free)
    capacities = [_capacity("pve-a", gpus=32), _capacity("pve-b", gpus=32)]
    pending_capacity.subtract_from_capacities(
        capacities,
        [
            PendingMachine(
                node="pve-a",
                cpu_cores=0,
                memory_bytes=0,
                disk_gb=0,
                resource_type="vm",
                gpu_slots=1,
                gpu_reservations={(1, "pve-a", "gpu0", "nvidia-4"): 1},
            ),
            PendingMachine(
                node="pve-b",
                cpu_cores=0,
                memory_bytes=0,
                disk_gb=0,
                resource_type="vm",
                gpu_slots=1,
                gpu_reservations={(1, "pve-b", "gpu0", "nvidia-4"): 2},
            ),
        ],
    )

    assert len(calls) == 1
    assert calls[0] == [
        ((1, "pve-a", "gpu0", "nvidia-4"), 1),
        ((1, "pve-b", "gpu0", "nvidia-4"), 2),
    ]
    assert capacities[0].allocatable_gpu_slots == 10
    assert capacities[1].allocatable_gpu_slots == 7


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
    # in 用的 == 同樣比不到 compare=False 的欄位
    [machine] = [item for item in load if item.node == "pve-b"]
    assert machine.gpu_move is True
    assert machine.gpu_move_disk_exact is False
    assert machine.gpu_reservations == {(None, "pve-b", "gpu0", None): 1}
    assert gpu_changes["excluded"] == [None]


def test_approved_gpu_change_output_uses_profile_vram_in_subtract(
    session, gpu_changes, monkeypatch
):
    """帳本輸出直接餵給 subtract_from_capacities：35 GB profile 的預留要依
    VRAM 換算名額（32 降到 17），不是只扣 gpu_slots 的 1 個。"""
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
            GPUDeviceMap(node="pve-b", path=f"0000:15:{i // 8:02d}.{i % 8}")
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
    monkeypatch.setattr(gpu_service, "_get_managed_vmids", lambda: set())
    monkeypatch.setattr(
        gpu_service,
        "_get_mdev_types",
        lambda _node, _path: {
            "nvidia-4": gpu_service.MdevProfile("NVIDIA H200-4C", 4096, 32),
            "nvidia-35": gpu_service.MdevProfile("NVIDIA H200-35C", 35 * 1024, 4),
        },
    )
    monkeypatch.setattr(
        gpu_service,
        "_build_usage_map",
        lambda: {
            "gpu0": [
                GPUUsageInfo(
                    vmid=9001,
                    node="pve-b",
                    status="running",
                    mdev_type="nvidia-35",
                )
            ]
        },
    )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda _node: gpu_service.UsageScan(usage=gpu_service._build_usage_map()),
    )
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(gpu_service, "get_connection_id_for_node", lambda _node: 1)
    gpu_changes["changes"] = [
        _gpu_change(reservations={(None, "pve-b", "gpu0", "nvidia-35"): 1})
    ]

    [machine] = pending_capacity.approved_gpu_change_machines(session)
    assert machine.gpu_reservations == {(None, "pve-b", "gpu0", "nvidia-35"): 1}

    capacity = _capacity("pve-b", gpus=32)
    pending_capacity.subtract_from_capacities([capacity], [machine])

    # 已用 1 張 35 GB ＋ 待套用 1 張 35 GB，剩 70 GB，換算成 17 個 4 GB 實例
    assert capacity.allocatable_gpu_slots == 17
    # 搬移的整台機器也要扣 CPU
    assert capacity.allocatable_cpu_cores == 12.0


def test_approved_gpu_move_without_selected_storage_fails_closed(
    session, gpu_changes
):
    """帳本輸出沒選定儲存區的搬移，preplace_storage 必須 fail closed，
    不可把 gpu_move 弄丟後改扣節點上挑到的 pool。"""
    gpu_changes["changes"] = [_gpu_change()]

    [machine] = pending_capacity.approved_gpu_change_machines(session)
    assert machine.gpu_move is True
    assert machine.target_storage is None

    pool = _pool("local-lvm", avail_gb=100)
    with pytest.raises(CapacityError):
        pending_capacity.preplace_storage(
            {"pve-b": [pool]},
            [machine],
            disk_overcommit_ratio=1.0,
            tuning=_tuning(),
        )
    assert pool.avail_gb == 100


# ------------------------------------------------ approved spec changes


def _spec_change_request(**overrides) -> SpecChangeRequest:
    defaults = dict(
        id=uuid.uuid4(),
        vmid=150,
        resource_vmid=150,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.disk,
        reason="ledger",
        current_disk=32,
        requested_disk=64,
        status=SpecChangeRequestStatus.approved,
        created_at=NOW,
    )
    defaults.update(overrides)
    return SpecChangeRequest(**defaults)


def _cluster_with_guest(monkeypatch, *, resource_type="qemu"):
    monkeypatch.setattr(
        placement_support,
        "load_cluster_state",
        lambda: (
            [],
            [
                ResourceSnapshot(
                    vmid=150, resource_type=resource_type, node="pve1"
                )
            ],
        ),
    )


def test_approved_spec_change_guest_count_is_zero(session, monkeypatch):
    # 規格調整是已存在機器的增量，機器本身已算在執行中數量裡
    session.add(_spec_change_request())
    session.commit()
    _cluster_with_guest(monkeypatch)
    [machine] = pending_capacity.approved_spec_change_machines(session)
    assert machine.guest_count == 0


def _add_platform_resource(session, *, vmid, connection_id):
    from app.models import Resource

    session.add(
        Resource(
            vmid=vmid,
            user_id=uuid.uuid4(),
            environment_type="Test",
            connection_id=connection_id,
            created_at=NOW,
        )
    )
    session.commit()


def test_approved_spec_change_picks_platform_connection_for_duplicate_vmid(
    session, monkeypatch
):
    # 同號 150 在兩條連線都有機器：平台那台在 pve1（連線 1），
    # 另一台在 pve-other（連線 2）。增量要算到 pve1，不能被後出現
    # 的同號機器蓋掉。
    session.add(_spec_change_request())
    _add_platform_resource(session, vmid=150, connection_id=1)
    monkeypatch.setattr(
        placement_support,
        "load_cluster_state",
        lambda: (
            [],
            [
                # 平台那台先出現、別條連線的同號機器後出現：只用 vmid
                # 建表時後出現的會蓋掉前面的
                ResourceSnapshot(vmid=150, resource_type="qemu", node="pve1"),
                ResourceSnapshot(
                    vmid=150, resource_type="qemu", node="pve-other"
                ),
            ],
        ),
    )
    monkeypatch.setattr(
        pending_capacity.proxmox_node_repo,
        "get_node_connection_map",
        lambda _session: {"pve1": (1, "c1"), "pve-other": (2, "c2")},
    )

    [machine] = pending_capacity.approved_spec_change_machines(session)

    assert machine.node == "pve1"
    assert machine.disk_gb == 32


def test_approved_spec_change_skips_duplicate_vmid_without_connection(
    session, monkeypatch
):
    # 平台資源列沒有連線歸屬時，同號兩台無法分辨：略過，不要猜。
    session.add(_spec_change_request())
    _add_platform_resource(session, vmid=150, connection_id=None)
    monkeypatch.setattr(
        placement_support,
        "load_cluster_state",
        lambda: (
            [],
            [
                ResourceSnapshot(vmid=150, resource_type="qemu", node="pve1"),
                ResourceSnapshot(
                    vmid=150, resource_type="qemu", node="pve-other"
                ),
            ],
        ),
    )

    assert pending_capacity.approved_spec_change_machines(session) == []


def test_approved_gpu_change_guest_count_by_moving(session, gpu_changes):
    gpu_changes["changes"] = [
        _gpu_change(),
        _gpu_change(vmid=151, node="pve-a", moving=False, slots={"gpu0": 1}),
    ]
    machines = pending_capacity.approved_gpu_change_machines(session)
    assert [machine.guest_count for machine in machines] == [1, 0]


def test_approved_spec_change_pins_disk_to_actual_storage(session, monkeypatch):
    """磁碟增量只扣主磁碟所在的儲存區，帳本不能再由節點上挑最快的 pool。"""
    session.add(_spec_change_request())
    session.commit()
    _cluster_with_guest(monkeypatch)
    calls = []

    def get_config(node, vmid, resource_type, *, current=False):
        calls.append((node, vmid, resource_type, current))
        return {"scsi0": "hdd:vm-150-disk-0,size=32G"}

    monkeypatch.setattr(pending_capacity.proxmox_service, "get_config", get_config)
    monkeypatch.setattr(
        pending_capacity.proxmox_service,
        "main_disk",
        lambda config, resource_type: ("scsi0", config["scsi0"]),
    )

    [machine] = pending_capacity.approved_spec_change_machines(session)

    assert machine.disk_gb == 32
    assert machine.target_storage == "hdd"
    assert calls == [("pve1", 150, "qemu", True)]


def test_approved_spec_change_without_disk_growth_skips_config_read(
    session, monkeypatch
):
    session.add(
        _spec_change_request(
            change_type=SpecChangeType.cpu,
            current_cpu=2,
            requested_cpu=4,
            current_disk=None,
            requested_disk=None,
        )
    )
    session.commit()
    _cluster_with_guest(monkeypatch)
    calls = []
    monkeypatch.setattr(
        pending_capacity.proxmox_service,
        "get_config",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    [machine] = pending_capacity.approved_spec_change_machines(session)

    assert machine.disk_gb == 0
    assert machine.target_storage is None
    assert calls == []


def test_approved_spec_change_keeps_no_storage_when_config_unreadable(
    session, monkeypatch
):
    """設定讀不到時照樣列入帳本（CPU／RAM 增量不丟），只不指定儲存區。"""
    session.add(_spec_change_request())
    session.commit()
    _cluster_with_guest(monkeypatch)

    def get_config(node, vmid, resource_type, *, current=False):
        raise RuntimeError("node offline")

    monkeypatch.setattr(pending_capacity.proxmox_service, "get_config", get_config)

    [machine] = pending_capacity.approved_spec_change_machines(session)

    assert machine.disk_gb == 32
    assert machine.target_storage is None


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

    # 顯卡搬移指定的 pool 滿了必須 fail closed，不改扣別的 pool
    second = PendingMachine(
        "pve-b", 0, 0, 60, "vm", target_storage="local-lvm", gpu_move=True
    )
    with pytest.raises(CapacityError, match="60 GB"):
        pending_capacity.preplace_storage(
            pools, [second], disk_overcommit_ratio=1.0, tuning=_tuning()
        )
    assert zfs.avail_gb == 500


def test_preplace_storage_spec_change_deducts_actual_disk_pool() -> None:
    """已核准規格調整的磁碟增量只扣主磁碟所在的 pool，不挑速度較快的。"""
    nvme = _pool("nvme", avail_gb=1000)
    nvme.speed_tier = "nvme"
    hdd = _pool("hdd", avail_gb=300)
    hdd.speed_tier = "hdd"
    pools = {"pve1": [nvme, hdd]}

    pending_capacity.preplace_storage(
        pools,
        [PendingMachine("pve1", 0, 0, 200, "vm", target_storage="hdd")],
        disk_overcommit_ratio=1.0,
        tuning=_tuning(),
    )

    assert hdd.avail_gb == 100
    assert nvme.avail_gb == 1000


def test_preplace_storage_spec_change_drains_pool_when_full() -> None:
    """規格調整扣不下時把該 pool 視為已滿，不拋錯、不改扣別的 pool。"""
    nvme = _pool("nvme", avail_gb=1000)
    nvme.speed_tier = "nvme"
    hdd = _pool("hdd", avail_gb=300)
    hdd.speed_tier = "hdd"
    pools = {"pve1": [nvme, hdd]}
    first = PendingMachine("pve1", 0, 0, 200, "vm", target_storage="hdd")
    second = PendingMachine("pve1", 0, 0, 200, "vm", target_storage="hdd")

    pending_capacity.preplace_storage(
        pools, [first, second], disk_overcommit_ratio=1.0, tuning=_tuning()
    )

    assert hdd.avail_gb == 0
    assert pending_capacity.placement_storage.remaining_gb(hdd, 1.0) == 0
    assert nvme.avail_gb == 1000


def test_preplace_storage_unmanaged_disk_pool_does_not_log_error(caplog) -> None:
    """主磁碟在沒有納管的儲存上時，納管清單沒有這個 pool，不記誤導的 ERROR。"""
    nvme = _pool("nvme", avail_gb=1000)
    pools = {"pve1": [nvme]}

    with caplog.at_level(logging.ERROR, logger=pending_capacity.__name__):
        pending_capacity.preplace_storage(
            pools,
            [PendingMachine("pve1", 0, 0, 200, "vm", target_storage="unmanaged")],
            disk_overcommit_ratio=1.0,
            tuning=_tuning(),
        )

    assert not [
        record for record in caplog.records if record.levelno == logging.ERROR
    ]
    assert nvme.avail_gb == 1000


def test_preplace_storage_full_managed_pool_still_logs_error(caplog) -> None:
    """納管的 pool 存在但放不下時，仍記 ERROR 並把該 pool 標記為已滿。"""
    hdd = _pool("hdd", avail_gb=100)
    pools = {"pve1": [hdd]}

    with caplog.at_level(logging.ERROR, logger=pending_capacity.__name__):
        pending_capacity.preplace_storage(
            pools,
            [PendingMachine("pve1", 0, 0, 200, "vm", target_storage="hdd")],
            disk_overcommit_ratio=1.0,
            tuning=_tuning(),
        )

    errors = [
        record for record in caplog.records if record.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    assert "hdd" in errors[0].getMessage()
    assert hdd.avail_gb == 0


def test_preplace_storage_places_specified_pools_before_best_pick() -> None:
    """未指定儲存區的機器排在帳本前面時，也要先放顯卡搬移指定的 pool。"""
    nvme = _pool("nvme", avail_gb=100)
    nvme.speed_tier = "nvme"
    ssd = _pool("ssd", avail_gb=1000)
    ssd.speed_tier = "ssd"
    pools = {"pve-b": [nvme, ssd]}
    class_machine = PendingMachine("pve-b", 0, 0, 50, "vm")
    gpu_move = PendingMachine(
        "pve-b", 0, 0, 80, "vm", target_storage="nvme", gpu_move=True
    )

    pending_capacity.preplace_storage(
        pools, [class_machine, gpu_move], disk_overcommit_ratio=1.0, tuning=_tuning()
    )

    assert nvme.avail_gb == 20
    assert ssd.avail_gb == 950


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
