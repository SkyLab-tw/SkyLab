"""Split from tests/test_backend_workflows.py: placement, provisioning plan & storage selection."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.core.security import encrypt_value
from app.domain.placement.schemas import NodeCapacity, PlacementRequest
from app.models import (
    ProxmoxConfig,
    ProxmoxNode,
    ProxmoxStorage,
    VMRequest,
    VMRequestStatus,
)
from app.schemas import (
    VMCreateRequest,
)
from app.services.proxmox import gpu_service, provisioning_service
from app.services.vm import (
    vm_request_placement_service,
)
from tests.utils.backend_workflows import create_workflow_user, seed_subnet_config
from tests.utils.sqlite import sqlite_engine


@pytest.fixture()
def db() -> Session:
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session


def _seed_managed_storage(
    session: Session,
    *,
    node_name: str,
    storage: str,
    speed_tier: str,
    user_priority: int,
    can_vm: bool = True,
    can_lxc: bool = True,
    avail_gb: float = 200.0,
    total_gb: float = 400.0,
) -> None:
    session.add(
        ProxmoxStorage(
            node_name=node_name,
            storage=storage,
            storage_type="dir",
            total_gb=total_gb,
            used_gb=max(total_gb - avail_gb, 0.0),
            avail_gb=avail_gb,
            can_vm=can_vm,
            can_lxc=can_lxc,
            can_iso=False,
            can_backup=False,
            is_shared=False,
            active=True,
            enabled=True,
            speed_tier=speed_tier,
            user_priority=user_priority,
        )
    )


def test_gpu_node_counts_are_loaded_from_proxmox_mappings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_mappings = [
        {
            "id": "gpu-a",
            "map": [
                "node=pve-a,path=0000:01:00.0",
                "node=pve-a,path=0000:02:00.0",
            ],
        },
        {
            "id": "gpu-b",
            "map": "node=pve-b,path=0000:03:00.0",
        },
    ]

    class FakePciMappings:
        def get(self):
            return raw_mappings

        def __call__(self, mapping_id: str):
            return SimpleNamespace(
                get=lambda: next(
                    item for item in raw_mappings if item["id"] == mapping_id
                )
            )

    proxmox = SimpleNamespace(
        cluster=SimpleNamespace(mapping=SimpleNamespace(pci=FakePciMappings()))
    )
    monkeypatch.setattr(
        gpu_service, "iter_connection_clients", lambda: [(None, proxmox)]
    )
    # 探測成功但沒有 vGPU profile（passthrough）；不 mock 會走真實探測
    # 失敗的 fail-closed 路徑，節點容量一律回 0。
    monkeypatch.setattr(gpu_service, "_get_mdev_types", lambda node, path: {})
    # Module-level TTL cache would otherwise leak real counts warmed by
    # earlier tests (the pre-split module only passed because this ran first).
    gpu_service._gpu_node_counts_cache.clear()

    assert gpu_service.get_gpu_node_counts() == {"pve-a": 2, "pve-b": 1}
    assert gpu_service.get_gpu_node_counts(mapping_id="gpu-b") == {"pve-b": 1}


def test_select_request_placement_falls_back_when_reserved_node_is_unavailable(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        resource_type="lxc",
        password=encrypt_value("strongpass123"),
        start_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        end_at=datetime.now(timezone.utc) + timedelta(hours=1),
        cores=2,
        memory=2048,
        storage="local-lvm",
        hostname="fallback-lxc",
        ostemplate="local:vztmpl/debian-12-standard.tar.zst",
        rootfs_size=8,
        environment_type="Fallback Runtime",
        os_info=None,
        expiry_date=None,
        unprivileged=True,
        assigned_node="pve-a",
        placement_strategy_used="priority_dominant_share",
    )
    placement_request = SimpleNamespace()

    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.placement_support"
        ".allowed_template_nodes_for_request",
        lambda request: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.placement_support.load_cluster_state",
        lambda: ([], []),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.placement_support.build_live_node_capacities",
        lambda **kwargs: [SimpleNamespace(node="pve-a")],
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.placement_advisor.decide_resource_type",
        lambda request: ("lxc", "Prefer LXC for this request."),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.vm_request_placement_service.build_plan",
        lambda **kwargs: SimpleNamespace(feasible=False),
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.vm_request_repo.get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [],
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.vm_request_placement_service.select_reserved_target_node",
        lambda **kwargs: SimpleNamespace(
            node="pve-b",
            strategy="priority_dominant_share",
            plan=SimpleNamespace(feasible=True),
        ),
    )

    placement = provisioning_service._select_request_placement(
        session=db,
        db_request=request,
        placement_request=placement_request,
        placement_strategy="priority_dominant_share",
    )

    assert placement.node == "pve-b"
    assert placement.strategy == "priority_dominant_share"
    assert placement.plan.feasible is True


def test_reserved_target_node_prefers_admin_storage_profile(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = create_workflow_user(db)
    now = datetime.now(timezone.utc)
    db.add(
        ProxmoxNode(
            name="pve-a",
            host="10.0.0.1",
            port=8006,
            is_primary=True,
            is_online=True,
            priority=5,
        )
    )
    db.add(
        ProxmoxNode(
            name="pve-b",
            host="10.0.0.2",
            port=8006,
            is_primary=False,
            is_online=True,
            priority=5,
        )
    )
    db.add(
        ProxmoxConfig(
            id=1,
            cpu_overcommit_ratio=2.0,
            disk_overcommit_ratio=1.0,
        )
    )
    _seed_managed_storage(
        db,
        node_name="pve-a",
        storage="data-hdd",
        speed_tier="hdd",
        user_priority=8,
    )
    _seed_managed_storage(
        db,
        node_name="pve-b",
        storage="data-nvme",
        speed_tier="nvme",
        user_priority=1,
    )
    db.commit()

    request = VMRequest(
        user_id=user.id,
        reason="Need a VM with managed storage placement.",
        resource_type="vm",
        hostname="storage-aware",
        cores=2,
        memory=2048,
        password=encrypt_value("strongpass123"),
        storage="local-lvm",
        environment_type="Storage Aware",
        template_id=100,
        disk_size=40,
        username="student",
        status=VMRequestStatus.approved,
        start_at=now + timedelta(hours=1),
        end_at=now + timedelta(hours=2),
        created_at=now,
    )

    monkeypatch.setattr(
        "app.services.vm.placement_service.placement_support.load_cluster_state",
        lambda: ([], []),
    )
    monkeypatch.setattr(
        "app.services.vm.placement_service.placement_support.build_live_node_capacities",
        lambda **kwargs: [
            NodeCapacity(
                node="pve-a",
                status="online",
                total_cpu_cores=16,
                allocatable_cpu_cores=16,
                cpu_ratio=0.0,
                total_memory_bytes=64 * 1024**3,
                allocatable_memory_bytes=64 * 1024**3,
                memory_ratio=0.0,
                total_disk_bytes=400 * 1024**3,
                allocatable_disk_bytes=400 * 1024**3,
                disk_ratio=0.0,
                gpu_count=0,
                running_resources=0,
                guest_soft_limit=32,
                guest_pressure_ratio=0.0,
                candidate=True,
            ),
            NodeCapacity(
                node="pve-b",
                status="online",
                total_cpu_cores=16,
                allocatable_cpu_cores=16,
                cpu_ratio=0.0,
                total_memory_bytes=64 * 1024**3,
                allocatable_memory_bytes=64 * 1024**3,
                memory_ratio=0.0,
                total_disk_bytes=400 * 1024**3,
                allocatable_disk_bytes=400 * 1024**3,
                disk_ratio=0.0,
                gpu_count=0,
                running_resources=0,
                guest_soft_limit=32,
                guest_pressure_ratio=0.0,
                candidate=True,
            ),
        ],
    )
    # 此測試只驗證管理員儲存設定的選點優先序；模板節點可見性另有專屬測試。
    monkeypatch.setattr(
        "app.services.vm.placement_service.placement_support"
        ".allowed_template_nodes_for_request",
        lambda request: None,
    )

    selection = vm_request_placement_service.select_reserved_target_node(
        session=db,
        db_request=request,
        reserved_requests=[],
    )

    assert selection.node == "pve-b"
    assert selection.plan.feasible is True


def test_placement_request_with_gpu_mapping_uses_mapping_nodes(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "app.services.vm.placement_support.gpu_service.get_gpu_node_counts",
        lambda mapping_id=None, *, mdev_profile=None: (
            {"pve-b": 1} if mapping_id == "gpu-b" else {"pve-a": 1, "pve-b": 1}
        ),
    )

    plan = vm_request_placement_service.build_plan(
        session=db,
        request=PlacementRequest(
            resource_type="vm",
            cpu_cores=2,
            memory_mb=2048,
            disk_gb=40,
            instance_count=1,
            gpu_required=1,
            gpu_mapping_id="gpu-b",
        ),
        node_capacities=[
            NodeCapacity(
                node="pve-a",
                status="online",
                total_cpu_cores=32,
                allocatable_cpu_cores=32,
                total_memory_bytes=128 * 1024**3,
                allocatable_memory_bytes=128 * 1024**3,
                total_disk_bytes=1000 * 1024**3,
                allocatable_disk_bytes=1000 * 1024**3,
                gpu_count=1,
                running_resources=0,
                guest_soft_limit=64,
                candidate=True,
            ),
            NodeCapacity(
                node="pve-b",
                status="online",
                total_cpu_cores=8,
                allocatable_cpu_cores=8,
                total_memory_bytes=32 * 1024**3,
                allocatable_memory_bytes=32 * 1024**3,
                total_disk_bytes=500 * 1024**3,
                allocatable_disk_bytes=500 * 1024**3,
                gpu_count=1,
                running_resources=0,
                guest_soft_limit=16,
                candidate=True,
            ),
        ],
        effective_resource_type="vm",
        resource_type_reason="VM request uses VM placement.",
        placement_strategy="priority_dominant_share",
    )

    assert plan.feasible is True
    assert plan.recommended_node == "pve-b"


def test_create_vm_prefers_admin_selected_storage(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = create_workflow_user(db)
    seed_subnet_config(db)
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.next_vmid",
        lambda: 902,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.find_vm_template",
        lambda template_id: {"vmid": template_id, "node": "node-d"},
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.template_is_windows",
        lambda template_id: False,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.get_config",
        lambda node, vmid, resource_type, **_kw: {"balloon": 1024},
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.vm_request_placement_service.select_best_storage_name",
        lambda **kwargs: "data-nvme",
    )

    def _resolve_target_storage(node, requested_storage, required_content):
        captured["resolved"] = (node, requested_storage, required_content)
        return requested_storage

    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.resolve_target_storage",
        _resolve_target_storage,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.clone_vm",
        lambda node, template_id, **clone_config: (
            captured.setdefault("clone", (node, template_id, clone_config)),
            "UPID:clone",
        )[1],
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.update_config",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.resize_disk",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.proxmox_service.control",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.firewall_service.setup_default_rules",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.audit_service.log_action",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="SkyLab"),
    )

    provisioning_service.create_vm(
        session=db,
        user_id=user.id,
        vm_data=VMCreateRequest(
            hostname="admin-storage-choice",
            template_id=779,
            username="student",
            password="strongpass123",
            cores=2,
            memory=2048,
            disk_size=20,
            storage="user-picked-storage",
            environment_type="Managed Storage",
            start=True,
        ),
    )

    assert captured["resolved"] == ("node-d", "data-nvme", "images")
    assert captured["clone"] == (
        "node-d",
        779,
        {
            "newid": 902,
            "name": "admin-storage-choice",
            "full": 1,
            "storage": "data-nvme",
            "pool": "SkyLab",
        },
    )


def test_build_plan_avoids_high_loadavg_and_peak_risk_node(
    db: Session,
) -> None:
    db.add(
        ProxmoxConfig(
            id=1,
            placement_peak_cpu_margin=2.0,
            placement_peak_memory_margin=1.05,
            placement_loadavg_warn_per_core=0.5,
            placement_loadavg_max_per_core=1.0,
            placement_loadavg_penalty_weight=1.5,
        )
    )
    db.commit()

    plan = vm_request_placement_service.build_plan(
        session=db,
        request=PlacementRequest(
            resource_type="vm",
            cpu_cores=1,
            memory_mb=1024,
            disk_gb=10,
            instance_count=1,
        ),
        node_capacities=[
            NodeCapacity(
                node="pve-a",
                status="online",
                candidate=True,
                guest_soft_limit=100,
                total_cpu_cores=10,
                allocatable_cpu_cores=4.2,
                total_memory_bytes=100 * 1024**3,
                allocatable_memory_bytes=90 * 1024**3,
                total_disk_bytes=500 * 1024**3,
                allocatable_disk_bytes=450 * 1024**3,
                current_loadavg_1=9.0,
            ),
            NodeCapacity(
                node="pve-b",
                status="online",
                candidate=True,
                guest_soft_limit=100,
                total_cpu_cores=10,
                allocatable_cpu_cores=10.0,
                total_memory_bytes=100 * 1024**3,
                allocatable_memory_bytes=31 * 1024**3,
                total_disk_bytes=500 * 1024**3,
                allocatable_disk_bytes=450 * 1024**3,
                current_loadavg_1=1.0,
            ),
        ],
        effective_resource_type="vm",
        resource_type_reason="vm",
    )

    assert plan.recommended_node == "pve-b"


def test_storage_selection_penalizes_high_contention_even_with_better_priority() -> (
    None
):
    tuning = vm_request_placement_service._PlacementTuning(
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

    chosen = vm_request_placement_service._select_best_storage_for_request(
        storage_pools=[
            vm_request_placement_service._WorkingStoragePool(
                storage="priority-fast-but-hot",
                total_gb=100.0,
                avail_gb=25.0,
                active=True,
                enabled=True,
                can_vm=True,
                can_lxc=True,
                is_shared=False,
                speed_tier="nvme",
                user_priority=1,
            ),
            vm_request_placement_service._WorkingStoragePool(
                storage="slightly-lower-priority-but-cooler",
                total_gb=500.0,
                avail_gb=300.0,
                active=True,
                enabled=True,
                can_vm=True,
                can_lxc=True,
                is_shared=False,
                speed_tier="nvme",
                user_priority=5,
            ),
        ],
        resource_type="vm",
        disk_gb=20,
        disk_overcommit_ratio=1.0,
        tuning=tuning,
    )

    assert chosen is not None
    assert chosen.pool.storage == "slightly-lower-priority-but-cooler"
