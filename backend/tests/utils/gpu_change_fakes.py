"""顯卡調整的測試共用的替身與環境（``gpu_change_planner``、``gpu_move_check``）。

PVE 一律用替身；資料庫是記憶體 SQLite（不用 conftest 的 ``db``）。
機器固定是 VMID 150，在 pve-a 上；同一個連線還有 pve-b、pve-c。
各測試檔自己定義 ``session``、``world`` fixture，本體呼叫這裡的
``memory_session``、``install_world``。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.domain.placement.schemas import NodeCapacity
from app.exceptions import ProxmoxError
from app.models import (
    ProxmoxNode,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
    UserRole,
)
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import (
    CreatableProfilesResult,
    FreeSlotsResult,
    GpuSpec,
    MachineFootprint,
    VmGpu,
)
from app.services.vm import (
    gpu_change_planner,
    gpu_move_check,
    placement_service,
    placement_support,
)

GIB = 1024**3
VMID = 150
NODE = "pve-a"
QEMU = {"vmid": VMID, "node": NODE, "type": "qemu"}


class FakePve:
    """planner 與 move check 直接呼叫的 operations 函式。"""

    def __init__(self) -> None:
        self.config: dict[str, Any] = {"machine": "q35"}
        self.backups: list[dict] = []
        self.backups_error: Exception | None = None
        self.precheck: Any = {}
        self.precheck_calls: list[tuple[str, int, str]] = []
        self.renamed_storage: str | None = None
        # 連不上的節點：對它讀儲存清單會拋 ProxmoxError
        self.unreachable: set[str] = set()
        self.storage_resolves: list[tuple[str, str | None]] = []
        self.template_vmids: set[int] = set()
        self.mappings = {"gpu0", "gpu1", "gpu2"}
        self.mappings_error: Exception | None = None
        self.mapping_lists: list[Any] = []
        self.backup_calls: list[tuple[str, str, int]] = []
        # storage_accepts_backups 的回應：(節點, 儲存) -> bool；沒列的預設 True
        self.backup_accepts: dict[tuple[str, str], bool] = {}
        self.backup_accepts_error: Exception | None = None
        self.backup_accepts_calls: list[tuple[str, str]] = []
        # list_node_storages 的即時容量：(節點, 儲存) -> (total_gb, avail_gb)；
        # 沒列的預設 1024 GB 全部可用
        self.live_storage_avail: dict[tuple[str, str], tuple[float, float]] = {}

    def get_config(self, node: str, vmid: int, resource_type: str, **_: Any) -> dict:
        assert (node, vmid, resource_type) == (NODE, VMID, "qemu")
        return dict(self.config)

    def list_backups(self, node: str, storage: str, vmid: int) -> list[dict]:
        self.backup_calls.append((node, storage, vmid))
        if self.backups_error is not None:
            raise self.backups_error
        return list(self.backups)

    def migrate_precheck(self, node: str, vmid: int, target: str) -> Any:
        self.precheck_calls.append((node, vmid, target))
        if isinstance(self.precheck, Exception):
            raise self.precheck
        return self.precheck

    def storage_accepts_backups(self, node: str, storage: str) -> bool:
        self.backup_accepts_calls.append((node, storage))
        if self.backup_accepts_error is not None:
            raise self.backup_accepts_error
        return self.backup_accepts.get((node, storage), True)

    def list_node_storages(self, node: str) -> list[dict]:
        if node in self.unreachable:
            raise ProxmoxError(f"{node}: 595 No route to host")
        entries = []
        for name in (
            "local",
            "local-lvm",
            "local-zfs",
            "fast-ssd",
            "backup-nfs",
            "ceph-pool",
            "nfs",
        ):
            total_gb, avail_gb = self.live_storage_avail.get(
                (node, name), (1024.0, 1024.0)
            )
            entries.append(
                {
                    "storage": name,
                    "total": int(total_gb * 1024**3),
                    "avail": int(avail_gb * 1024**3),
                    "enabled": 1,
                    "active": 1,
                    "content": "images,backup",
                }
            )
        return entries

    def resolve_target_storage(
        self, node: str, requested_storage: str | None, *, required_content: str
    ) -> str:
        assert required_content == "images"
        self.storage_resolves.append((node, requested_storage))
        if node in self.unreachable:
            raise ProxmoxError(f"{node}: 595 No route to host")
        return self.renamed_storage or str(requested_storage)

    def platform_template_vmids(self, **_: Any) -> set[int]:
        return set(self.template_vmids)

    def list_pci_mappings(self, proxmox: Any) -> list[dict]:
        self.mapping_lists.append(proxmox)
        if self.mappings_error is not None:
            raise self.mappings_error
        return [{"id": mapping_id, "map": []} for mapping_id in sorted(self.mappings)]


class FakeGpus:
    """gpu_assignment_service 的空位、規格與機器目前的卡。"""

    def __init__(self) -> None:
        # mapping → 節點 → 還能給這台幾張；沒列的節點是 0
        self.free: dict[str, dict[str, int]] = {}
        # (mapping, 節點) → 建得出來的規格；沒列的是裸直通卡（None）
        self.profiles: dict[tuple[str, str], list[str] | None] = {}
        self.attached: list[VmGpu] = []
        self.free_calls: list[str] = []
        self.requested_calls: list[tuple[str, tuple[tuple[str, str | None], ...]]] = []
        self.profile_calls: list[tuple[str, str]] = []
        self.windows: list[tuple[datetime, datetime]] = []
        self.excluded: list[uuid.UUID | None] = []
        # 用量掃描裡有機器設定讀不到的節點：和真的一樣，那裡的空位一律回 0
        self.unreadable: set[str] = set()
        # 探測失敗的 (mapping, 節點)：空位與可建規格都回保守失敗值，但要標成
        # 未知，不可當成真的滿了
        self.probe_unknown: set[tuple[str, str]] = set()
        self.batch_calls: list[str] = []
        self.detailed_calls: list[str] = []
        # ``usage_unreadable_nodes`` 每次被問時帶的節點（機器所在的節點）
        self.unreadable_asked: list[str] = []
        # mapping → 有名額的節點；沒列的 mapping 用 ``free`` 裡列到的節點
        self.capacity: dict[str, set[str]] = {}

    def usage_unreadable_nodes(self, node: str) -> frozenset[str]:
        self.unreadable_asked.append(node)
        return frozenset(self.unreadable)

    def nodes_with_capacity(self, mapping_id: str) -> frozenset[str]:
        if mapping_id in self.capacity:
            return frozenset(self.capacity[mapping_id])
        return frozenset(self.free.get(mapping_id, {}))

    def free_slots_by_node(
        self,
        mapping_id: str,
        *,
        session: Session,
        node: str,
        vmid: int,
        window: tuple[datetime, datetime],
        exclude_request_id: uuid.UUID | None = None,
        mdev_profile: str | None = None,
        requested: list[GpuSpec] | None = None,
    ) -> dict[str, int]:
        return self.free_slots_by_node_detailed(
            mapping_id,
            session=session,
            node=node,
            vmid=vmid,
            window=window,
            exclude_request_id=exclude_request_id,
            mdev_profile=mdev_profile,
            requested=requested,
        ).values

    def free_slots_by_node_detailed(
        self,
        mapping_id: str,
        *,
        session: Session,
        node: str,
        vmid: int,
        window: tuple[datetime, datetime],
        exclude_request_id: uuid.UUID | None = None,
        mdev_profile: str | None = None,
        requested: list[GpuSpec] | None = None,
    ) -> FreeSlotsResult:
        self.detailed_calls.append(mapping_id)
        if requested is None:
            self.free_calls.append(mapping_id)
        else:
            self.requested_calls.append(
                (
                    mapping_id,
                    tuple((spec.mapping_id, spec.mdev_profile or None) for spec in requested),
                )
            )
        self.windows.append(window)
        self.excluded.append(exclude_request_id)
        per_node = self.free.get(mapping_id, {})
        nodes = {"pve-a", "pve-b", "pve-c"} | set(per_node) | {node}
        count = (
            sum(spec.mapping_id == mapping_id for spec in requested)
            if requested is not None
            else 0
        )
        return FreeSlotsResult(
            values={
                name: (
                    -1
                    if requested is not None
                    and (name in self.unreadable or (mapping_id, name) in self.probe_unknown)
                    else (
                        0
                        if name in self.unreadable
                        or (mapping_id, name) in self.probe_unknown
                        else per_node.get(name, 0) - count
                    )
                )
                for name in sorted(nodes)
            },
            unknown_nodes=frozenset(
                name
                for name in nodes
                if (mapping_id, name) in self.probe_unknown
            ),
        )

    def free_slots_for_requested_groups(
        self,
        mapping_id: str,
        *,
        session: Session,
        node: str,
        vmid: int,
        window: tuple[datetime, datetime],
        exclude_request_id: uuid.UUID | None = None,
        exclude_vm_request_id: uuid.UUID | None = None,
        groups: list[list[GpuSpec]],
    ) -> list[FreeSlotsResult]:
        self.batch_calls.append(mapping_id)
        return [
            self.free_slots_by_node_detailed(
                mapping_id,
                session=session,
                node=node,
                vmid=vmid,
                window=window,
                exclude_request_id=exclude_request_id,
                requested=list(group),
            )
            for group in groups
        ]

    def creatable_profiles_state(
        self, node: str, mapping_id: str
    ) -> CreatableProfilesResult:
        self.profile_calls.append((mapping_id, node))
        if (mapping_id, node) in self.probe_unknown:
            return CreatableProfilesResult([], unknown=True)
        return CreatableProfilesResult(self.profiles.get((mapping_id, node)))

    def creatable_profiles_on(self, node: str, mapping_id: str) -> list[str] | None:
        return self.creatable_profiles_state(node, mapping_id).profiles

    def list_vm_gpus(self, node: str, vmid: int) -> list[VmGpu]:
        return list(self.attached)


def capacity(
    name: str, *, cores: float = 16, memory_gb: float = 64, status: str = "online"
) -> NodeCapacity:
    return NodeCapacity(
        node=name,
        status=status,
        total_cpu_cores=cores,
        allocatable_cpu_cores=cores,
        total_memory_bytes=int(memory_gb * GIB),
        allocatable_memory_bytes=int(memory_gb * GIB),
        total_disk_bytes=1024 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )


class World(SimpleNamespace):
    """一次測試的整個環境；各測試只改它要測的那一項。"""


def memory_session() -> Iterator[Session]:
    """記憶體 SQLite，已有 pve-a／b／c 三個節點列。"""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        for name in ("pve-a", "pve-b", "pve-c"):
            s.add(ProxmoxNode(name=name, host=f"{name}.example"))
        s.commit()
        yield s


def persist_approved_gpu_move(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    *,
    vmid: int = VMID,
    source_node: str = NODE,
    target_node: str,
    target_storage: str = "local-lvm",
    disk_gb: int = 10,
) -> SpecChangeRequest:
    """Persist a real approved move and provide its approximate PVE resource row."""
    now = datetime.now(UTC)
    user = User(
        email=f"gpu-move-{uuid.uuid4().hex}@example.com",
        hashed_password="x",
        role=UserRole.student,
    )
    session.add(user)
    session.flush()
    session.add(
        Resource(
            vmid=vmid,
            user_id=user.id,
            environment_type="Owned VM",
            created_at=now,
        )
    )
    request = SpecChangeRequest(
        user_id=user.id,
        vmid=vmid,
        resource_vmid=vmid,
        change_type=SpecChangeType.gpu,
        reason="persisted GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node=target_node,
        target_storage=target_storage,
        created_at=now,
    )
    session.add(request)
    session.commit()
    monkeypatch.setattr(
        gas.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: {
            vmid: {
                "vmid": vmid,
                "node": source_node,
                "type": "qemu",
                "maxcpu": 4,
                "maxmem": 8 * GIB,
                "maxdisk": disk_gb * GIB,
            }
        },
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    return request


def install_world(monkeypatch: pytest.MonkeyPatch, session: Session) -> World:
    """把 PVE、gpu_assignment_service、叢集容量與儲存選擇換成替身。"""
    pve = FakePve()
    gpus = FakeGpus()
    w = World(
        session=session,
        pve=pve,
        gpus=gpus,
        backup_storage=None,
        footprint=MachineFootprint(
            cores=2,
            memory_mb=4096,
            local_disk_gb=32,
            local_storages=frozenset({"local-lvm"}),
        ),
        capacities=[capacity("pve-a"), capacity("pve-b"), capacity("pve-c")],
        best_storage="local-lvm",
        storage_calls=[],
        clients={},
    )
    monkeypatch.setattr(gpu_change_planner, "proxmox_service", pve)
    monkeypatch.setattr(gpu_move_check, "proxmox_service", pve)
    monkeypatch.setattr(
        gpu_change_planner,
        "get_proxmox_api_for_node",
        lambda node: w.clients.setdefault(node, object()),
    )
    monkeypatch.setattr(
        gpu_move_check,
        "get_proxmox_settings_for_node",
        lambda node: SimpleNamespace(backup_storage=w.backup_storage),
    )
    monkeypatch.setattr(gas, "free_slots_by_node", gpus.free_slots_by_node)
    monkeypatch.setattr(
        gas, "free_slots_by_node_detailed", gpus.free_slots_by_node_detailed
    )
    monkeypatch.setattr(
        gas, "free_slots_for_requested_groups", gpus.free_slots_for_requested_groups
    )
    monkeypatch.setattr(gas, "usage_unreadable_nodes", gpus.usage_unreadable_nodes)
    monkeypatch.setattr(gas, "nodes_with_capacity", gpus.nodes_with_capacity)
    monkeypatch.setattr(gas, "creatable_profiles_on", gpus.creatable_profiles_on)
    monkeypatch.setattr(
        gas, "creatable_profiles_state", gpus.creatable_profiles_state
    )
    monkeypatch.setattr(gas, "list_vm_gpus", gpus.list_vm_gpus)
    monkeypatch.setattr(
        gas, "machine_footprint", lambda node, vmid, *, session: w.footprint
    )
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        placement_support,
        "build_live_node_capacities",
        lambda **_: [item.model_copy() for item in w.capacities],
    )

    def select_best_storage_name(**kwargs: Any) -> str | None:
        w.storage_calls.append(kwargs)
        return w.best_storage

    monkeypatch.setattr(
        placement_service, "select_best_storage_name", select_best_storage_name
    )
    return w
