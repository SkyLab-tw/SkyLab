"""顯卡調整的實際動手（``gpu_change_runner.apply_gpu_change``）：拔卡、搬移、掛卡、復原。

PVE 一律用替身（設定只有一份，跟著機器所在的節點走）；資料庫是記憶體 SQLite
（不用 conftest 的 ``db``）。機器固定是 VMID 150，一開始在 pve-a 上。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from proxmoxer.core import ResourceException
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from app.core.i18n import t
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import BadRequestError, ConflictError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import operations
from app.models import (
    AuditAction,
    AuditLog,
    ProxmoxStorage,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    VMRequest,
    VMRequestStatus,
)
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import (
    GpuSpec,
    MachineFootprint,
    VmGpu,
)
from app.services.resource import operation_lease_service as operation_leases
from app.services.vm import (
    gpu_change_planner,
    gpu_change_runner,
    gpu_move_check,
    placement_support,
)
from app.services.vm.gpu_change_runner import GpuApplyError
from tests.utils.gpu_change_fakes import VMID, FakeGpus, World, memory_session

# 模組載入時拿到的是真的函式（個別測試會換成替身）
_REAL_LIST_VM_GPUS = gas.list_vm_gpus
_REAL_PICK_TARGET_STORAGE = gpu_move_check.pick_target_storage

USER_ID = uuid.uuid4()
WINDOW = (
    datetime(2026, 12, 1, tzinfo=UTC),
    datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC),
)


class FakePve:
    """runner 直接呼叫的 operations 函式。

    ``calls`` 依序記下 get_status、get_config、update_config、migrate_vm、
    find_resource 與三個清快取的函式（快取的兩個由 fixture 接進來）。
    """

    def __init__(self, config: dict[str, Any], *, location: str = "pve-a") -> None:
        self.config = dict(config)
        self.location = location
        self.calls: list[tuple[Any, ...]] = []
        # 依序被 get_status 取用（例外就拋）；用完之後一律 stopped
        self.statuses: list[str | Exception] = []
        # update_config 的失敗條件：回傳例外就拋（PVE 沒套用）
        self.fail_update: Callable[[str, dict[str, Any]], Exception | None] = (
            lambda node, params: None
        )
        # 先在 PVE 套用再拋：模擬回應逾時／連線中斷，呼叫端收到例外但設定已變
        self.apply_then_fail_update: Callable[
            [str, dict[str, Any]], Exception | None
        ] = lambda node, params: None
        self.migrate_error: Exception | None = None
        # 搬移失敗時要對 PVE 狀態做的事（例如留下 lock、機器其實已到目標節點）
        self.on_migrate_failure: Callable[[FakePve], None] = lambda pve: None
        # 關機後重跑的 PVE 預檢回應；預設 {}（不擋），例外就拋
        self.precheck: Any = {}
        self.precheck_calls: list[tuple[str, int, str]] = []

    def get_status(self, node: str, vmid: int, resource_type: str) -> dict[str, Any]:
        assert (vmid, resource_type) == (VMID, "qemu")
        self.calls.append(("get_status", node))
        if node != self.location:
            raise ProxmoxError(f"VM {vmid} is not on {node}")
        status = self.statuses.pop(0) if self.statuses else "stopped"
        if isinstance(status, Exception):
            raise status
        return {"status": status}

    def get_config(
        self, node: str, vmid: int, resource_type: str, **_: Any
    ) -> dict[str, Any]:
        assert (vmid, resource_type) == (VMID, "qemu")
        self.calls.append(("get_config", node))
        if node != self.location:
            raise ProxmoxError(
                f"Configuration file 'nodes/{node}/qemu-server/{vmid}.conf' "
                "does not exist"
            )
        return dict(self.config)

    def update_config(
        self, node: str, vmid: int, resource_type: str, **params: Any
    ) -> None:
        assert (vmid, resource_type) == (VMID, "qemu")
        self.calls.append(("update_config", node, dict(params)))
        assert node == self.location
        error = self.fail_update(node, params)
        if error is not None:
            raise error
        late_error = self.apply_then_fail_update(node, params)
        if late_error is not None:
            for key in str(params.get("delete", "")).split(","):
                if key:
                    self.config.pop(key, None)
            for key, value in params.items():
                if key != "delete":
                    self.config[key] = value
            raise late_error
        for key in str(params.get("delete", "")).split(","):
            if key:
                self.config.pop(key, None)
        for key, value in params.items():
            if key != "delete":
                self.config[key] = value

    def migrate_precheck(self, node: str, vmid: int, target: str) -> Any:
        self.calls.append(("migrate_precheck", (node, vmid, target)))
        self.precheck_calls.append((node, vmid, target))
        if isinstance(self.precheck, Exception):
            raise self.precheck
        return self.precheck

    def migrate_vm(
        self,
        node: str,
        vmid: int,
        target: str,
        *,
        with_local_disks: bool,
        targetstorage: str | None = None,
        timeout_seconds: float,
    ) -> None:
        self.calls.append(
            (
                "migrate_vm",
                (node, vmid, target),
                {
                    "with_local_disks": with_local_disks,
                    "targetstorage": targetstorage,
                    "timeout_seconds": timeout_seconds,
                },
            )
        )
        if self.migrate_error is not None:
            self.on_migrate_failure(self)
            raise self.migrate_error
        self.location = target

    def find_resource(self, vmid: int, **_: Any) -> dict[str, Any]:
        self.calls.append(("find_resource", vmid))
        return {"vmid": vmid, "node": self.location, "type": "qemu"}

    def list_node_storages(self, node: str) -> list[dict[str, Any]]:
        return [
            {
                "storage": "local-lvm",
                "total": 100 * 1024**3,
                "avail": 100 * 1024**3,
            },
            {
                "storage": "local-zfs",
                "total": 500 * 1024**3,
                "avail": 500 * 1024**3,
            },
        ]

    def invalidate_cluster_resources_cache(self) -> None:
        self.calls.append(("invalidate", "cluster_resources"))

    # ── 查詢 ──

    def updates(self) -> list[tuple[str, dict[str, Any]]]:
        return [(call[1], call[2]) for call in self.calls if call[0] == "update_config"]

    def migrations(self) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == "migrate_vm"]

    def index(self, predicate: Callable[[tuple[Any, ...]], bool]) -> int:
        return next(i for i, call in enumerate(self.calls) if predicate(call))


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, session: Session) -> World:
    pve = FakePve({"machine": "q35"})
    gpus = FakeGpus()
    # 預設每張卡在 pve-a、pve-b 都還能給這台一張
    gpus.free = {
        mapping_id: {"pve-a": 1, "pve-b": 1} for mapping_id in ("gpu0", "gpu1", "gpu2")
    }
    w = World(
        session=session,
        pve=pve,
        gpus=gpus,
        footprint=MachineFootprint(
            cores=2,
            memory_mb=4096,
            local_disk_gb=32,
            local_storages=frozenset({"local-lvm"}),
        ),
        storage="local-lvm",
        storage_error=None,
        storage_calls=[],
        footprint_calls=[],
    )
    engine = session.get_bind()
    monkeypatch.setattr(gpu_change_runner, "_open_session", lambda: Session(engine))
    monkeypatch.setattr(gpu_change_runner, "proxmox_service", pve)
    monkeypatch.setattr(gpu_move_check, "proxmox_service", pve)
    # 結果的 gpus 由真的 list_vm_gpus 讀替身的設定
    monkeypatch.setattr(gas, "proxmox_service", pve)
    monkeypatch.setattr(gas, "free_slots_by_node", gpus.free_slots_by_node)
    monkeypatch.setattr(gas, "usage_unreadable_nodes", gpus.usage_unreadable_nodes)
    monkeypatch.setattr(gas, "creatable_profiles_on", gpus.creatable_profiles_on)

    def machine_footprint(
        node: str, vmid: int, *, session: Session
    ) -> MachineFootprint:
        w.footprint_calls.append((node, vmid))
        footprint: MachineFootprint = w.footprint
        return footprint

    monkeypatch.setattr(gas, "machine_footprint", machine_footprint)

    def pick_target_storage(
        session: Session,
        *,
        footprint: MachineFootprint,
        target_node: str,
        required_storage: str | None = None,
        exclude_request_id: Any = None,
        exclude_request_ids: Any = (),
        disk_gb_overrides: Any = None,
    ) -> str | None:
        w.storage_calls.append((footprint, target_node))
        if w.storage_error is not None:
            raise w.storage_error
        storage: str | None = required_storage or w.storage
        return storage

    monkeypatch.setattr(gpu_move_check, "pick_target_storage", pick_target_storage)
    monkeypatch.setattr(
        gpu_change_planner, "occupancy_window", lambda session, vmid: WINDOW
    )
    monkeypatch.setattr(
        placement_support,
        "invalidate_cluster_cache",
        lambda: pve.calls.append(("invalidate", "placement")),
    )
    monkeypatch.setattr(
        gpu_service,
        "invalidate_caches",
        lambda: pve.calls.append(("invalidate", "gpu")),
    )
    return w


def _apply(
    requested: list[GpuSpec],
    *,
    node: str = "pve-a",
    target_node: str | None = None,
    request_id: uuid.UUID | None = None,
    target_storage: str | None = "local-lvm",
) -> gpu_change_runner.GpuApplyResult:
    return gpu_change_runner.apply_gpu_change(
        node=node,
        vmid=VMID,
        requested=requested,
        target_node=target_node,
        user_id=USER_ID,
        request_id=request_id,
        target_storage=target_storage,
    )


def _apply_error(requested: list[GpuSpec], **kwargs: Any) -> GpuApplyError:
    with pytest.raises(GpuApplyError) as excinfo:
        _apply(requested, **kwargs)
    return excinfo.value


def _seed_request(
    session: Session,
    *,
    assigned: str | None = "pve-a",
    actual: str | None = "pve-a",
    desired: str | None = None,
    resource_warning: str | None = None,
    reviewed_at: datetime | None = None,
) -> uuid.UUID:
    request = VMRequest(
        user_id=USER_ID,
        reason="gpu work",
        resource_type="vm",
        hostname="gpu-box",
        status=VMRequestStatus.approved,
        vmid=VMID,
        assigned_node=assigned,
        actual_node=actual,
        desired_node=desired,
        resource_warning=resource_warning,
        reviewed_at=reviewed_at or datetime.now(UTC),
        created_at=datetime.now(UTC),
    )
    session.add(request)
    session.commit()
    return request.id


def _request_row(session: Session, request_id: uuid.UUID) -> VMRequest:
    session.expire_all()
    row = session.get(VMRequest, request_id)
    assert row is not None
    return row


def _node_moves(session: Session) -> list[AuditLog]:
    session.expire_all()
    return list(
        session.exec(
            select(AuditLog).where(
                AuditLog.action == AuditAction.resource_node_move.value
            )
        ).all()
    )


# ---------------------------------------------------------------------------
# 不搬：拔、掛
# ---------------------------------------------------------------------------


def test_attach_first_card_same_node(world: World) -> None:
    world.gpus.profiles[("gpu0", "pve-a")] = ["nvidia-1", "nvidia-2"]
    request_id = uuid.uuid4()

    result = _apply([GpuSpec("gpu0", "nvidia-1")], request_id=request_id)

    assert world.pve.updates() == [
        ("pve-a", {"hostpci0": "mapping=gpu0,mdev=nvidia-1,pcie=1"})
    ]
    assert world.pve.migrations() == []
    assert result.moved_from is None
    assert result.node == "pve-a"
    assert result.gpus == [
        VmGpu(0, "gpu0", "nvidia-1", "mapping=gpu0,mdev=nvidia-1,pcie=1")
    ]
    assert result.changes == ["Attached gpu0 (nvidia-1) at hostpci0"]
    # 名額以這台佔用的時段計，這張單自己的預留不算
    assert world.gpus.windows == [WINDOW]
    assert world.gpus.excluded == [request_id]


def test_apply_cannot_overwrite_hostpci_while_another_lease_is_held(
    world: World, session: Session
) -> None:
    assert operation_leases.acquire(session, VMID, "snapshot", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            _apply([GpuSpec("gpu1")])
        assert world.pve.updates() == []
    finally:
        operation_leases.release(session, VMID, "snapshot", "lease-holder")


def test_lease_takeover_during_power_check_prevents_hostpci_write(
    world: World, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    with operation_leases.lease(
        session, VMID, "gpu_apply", owner="owner-a", ttl_seconds=60
    ):
        real_get_status = world.pve.get_status

        def take_over_lease(*args: Any) -> dict[str, Any]:
            operation_leases.release(session, VMID, "gpu_apply", "owner-a")
            assert operation_leases.acquire(
                session, VMID, "snapshot", "new-owner", 60
            )
            return real_get_status(*args)

        monkeypatch.setattr(world.pve, "get_status", take_over_lease)
        try:
            with pytest.raises(GpuApplyError):
                _apply([GpuSpec("gpu1")])
            assert world.pve.updates() == []
        finally:
            operation_leases.release(session, VMID, "snapshot", "new-owner")


def test_swap_detaches_then_attaches(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    result = _apply([GpuSpec("gpu1")])

    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu1"}),
    ]
    assert result.changes == ["Detached gpu0", "Attached gpu1 at hostpci0"]
    assert result.gpus == [VmGpu(0, "gpu1", None, "mapping=gpu1")]


def test_remove_all(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    result = _apply([])

    assert world.pve.updates() == [("pve-a", {"delete": "hostpci0"})]
    assert result.gpus == []
    assert result.changes == ["Detached gpu0"]
    assert world.gpus.free_calls == []


def test_admin_adds_second_card_keeps_first(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    result = _apply([GpuSpec("gpu0"), GpuSpec("gpu1")])

    assert world.pve.updates() == [("pve-a", {"hostpci1": "mapping=gpu1"})]
    assert [gpu.mapping_id for gpu in result.gpus] == ["gpu0", "gpu1"]


def test_foreign_passthrough_slot_untouched(world: World) -> None:
    world.pve.config = {"hostpci0": "0000:01:00.0", "hostpci2": "mapping=gpu0"}

    _apply([GpuSpec("gpu1")])

    updates = world.pve.updates()
    assert ("pve-a", {"hostpci1": "mapping=gpu1"}) in updates
    deletes = [params["delete"] for _node, params in updates if "delete" in params]
    assert deletes == ["hostpci2"]
    assert all("hostpci0" not in value.split(",") for value in deletes)
    assert world.pve.config["hostpci0"] == "0000:01:00.0"


def test_gpu_cache_cleared_after_attach_without_move(world: World) -> None:
    _apply([GpuSpec("gpu1")])

    last_update = max(
        i for i, call in enumerate(world.pve.calls) if call[0] == "update_config"
    )
    assert ("invalidate", "gpu") in world.pve.calls[last_update + 1 :]


# ---------------------------------------------------------------------------
# 搬到別的節點
# ---------------------------------------------------------------------------


def test_move_detaches_all_migrates_then_attaches(
    world: World, session: Session
) -> None:
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}
    request_row = _seed_request(session, desired="pve-a")

    result = _apply([GpuSpec("gpu1")], target_node="pve-b")

    calls = world.pve.calls
    detach = world.pve.index(lambda c: c[0] == "update_config" and c[1] == "pve-a")
    migrate = world.pve.index(lambda c: c[0] == "migrate_vm")
    attach = world.pve.index(lambda c: c[0] == "update_config" and c[1] == "pve-b")
    assert detach < migrate < attach
    assert calls[detach][2] == {"delete": "hostpci0"}
    assert calls[migrate][1:] == (
        ("pve-a", 150, "pve-b"),
        {
            "with_local_disks": True,
            "targetstorage": "local-lvm",
            "timeout_seconds": 7200.0,
        },
    )
    assert calls[attach][2] == {"hostpci0": "mapping=gpu1,pcie=1"}
    between = calls[migrate + 1 : attach]
    for name in ("cluster_resources", "placement", "gpu"):
        assert ("invalidate", name) in between
    # 足跡與目標儲存在動設定之前就算好
    assert world.footprint_calls == [("pve-a", VMID)]
    assert world.storage_calls == [(world.footprint, "pve-b")]

    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-b"
    assert row.desired_node == "pve-b"
    moves = _node_moves(session)
    assert len(moves) == 1
    assert "pve-a" in moves[0].details and "pve-b" in moves[0].details
    assert moves[0].vmid == VMID
    assert moves[0].user_id == USER_ID

    assert result.moved_from == "pve-a"
    assert result.node == "pve-b"
    assert result.gpus == [VmGpu(0, "gpu1", None, "mapping=gpu1,pcie=1")]
    assert result.changes == [
        "Detached gpu0",
        "Moved pve-a -> pve-b",
        "Attached gpu1 at hostpci0",
    ]


def test_move_rechecks_precheck_before_detach(world: World) -> None:
    """搬移成功時關機後的預檢要在拔卡與搬移之前跑一次。"""
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}

    _apply([GpuSpec("gpu1")], target_node="pve-b")

    assert world.pve.precheck_calls == [("pve-a", VMID, "pve-b")]
    precheck = world.pve.index(lambda c: c[0] == "migrate_precheck")
    detach = world.pve.index(lambda c: c[0] == "update_config" and c[1] == "pve-a")
    migrate = world.pve.index(lambda c: c[0] == "migrate_vm")
    assert precheck < detach < migrate


def test_move_precheck_blocks_before_detach(world: World) -> None:
    """關機後的預檢擋下時不拔卡、不搬移，設定維持原樣。"""
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}
    world.pve.precheck = {
        "running": 0,
        "not_allowed_nodes": {"pve-b": {"unavailable_storages": ["nfs"]}},
    }

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert str(err) == t(
        "gpu_change.move_blocked_pve",
        node="pve-b",
        detail="unavailable_storages: nfs",
    )
    assert world.pve.updates() == []
    assert world.pve.migrations() == []
    assert world.pve.config == {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}


def test_move_precheck_error_blocks_before_detach(world: World) -> None:
    """預檢呼叫失敗也擋下，不把沒確認當成可以搬。"""
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}
    world.pve.precheck = ProxmoxError("500 Internal Server Error")

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert str(err) == t(
        "gpu_change.move_blocked_pve",
        node="pve-b",
        detail="500 Internal Server Error",
    )
    assert world.pve.updates() == []
    assert world.pve.migrations() == []


def test_runner_backfill_picks_free_pool_for_legacy_null_move(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 第二張已固定 local-lvm（60 GB）；backfill 替第一張選定時要先扣這份
    # 預留，改選 local-zfs，第二張的重新驗證才放得下。
    first = SpecChangeRequest(
        vmid=151,
        resource_vmid=151,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="first legacy GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        target_storage=None,
        created_at=datetime.now(UTC),
    )
    second = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="second GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        target_storage="local-lvm",
        created_at=datetime.now(UTC),
    )
    world.session.add_all([first, second])
    world.session.add_all(
        [
            ProxmoxStorage(
                node_name="pve-b",
                storage="local-lvm",
                total_gb=100,
                avail_gb=100,
                can_vm=True,
                speed_tier="hdd",
            ),
            ProxmoxStorage(
                node_name="pve-b",
                storage="local-zfs",
                total_gb=500,
                avail_gb=500,
                can_vm=True,
                speed_tier="ssd",
            ),
        ]
    )
    world.session.commit()
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    resources = {
        vmid: {
            "vmid": vmid,
            "node": "pve-a",
            "type": "qemu",
            "maxcpu": 4,
            "maxmem": 8 * 1024**3,
            "maxdisk": 60 * 1024**3,
        }
        for vmid in (150, 151)
    }
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(list_all_resources_by_vmid=lambda: resources),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(gpu_move_check, "proxmox_service", world.pve)
    monkeypatch.setattr(gpu_move_check, "pick_target_storage", _REAL_PICK_TARGET_STORAGE)
    monkeypatch.setattr(
        world.pve,
        "resolve_target_storage",
        lambda _node, storage, *, required_content: storage,
        raising=False,
    )
    monkeypatch.setattr(
        gas, "get_gpu_free_slots_by_node", lambda _reservations=None: {"pve-b": 1}
    )
    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=second.id,
        target_storage="local-lvm",
    )

    _footprint, storage = gpu_change_runner._prepare_move(run, "pve-b")

    assert storage == "local-lvm"
    # 補寫是 commit=False 的寫入，正式流程要靠 _release_connection 的 commit
    # 才落盤；只 expire_all 讀同一個未 commit 的交易看不到這個差別。
    gpu_change_runner._release_connection(run, "pve-b")
    world.session.expire_all()
    stored_first = world.session.get(SpecChangeRequest, first.id)
    assert stored_first is not None
    assert stored_first.target_storage == "local-zfs"


def test_runner_recheck_rejects_mixed_persisted_and_null_overfull_moves(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = SpecChangeRequest(
        vmid=151,
        resource_vmid=151,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="persisted legacy GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        target_storage="local-lvm",
        created_at=datetime.now(UTC),
    )
    second = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="NULL legacy GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        target_storage=None,
        created_at=datetime.now(UTC),
    )
    world.session.add_all([first, second])
    world.session.add(
        ProxmoxStorage(
            node_name="pve-b",
            storage="local-lvm",
            total_gb=100,
            avail_gb=100,
            can_vm=True,
            speed_tier="hdd",
        )
    )
    world.session.commit()
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    resources = {
        vmid: {
            "vmid": vmid,
            "node": "pve-a",
            "type": "qemu",
            "maxcpu": 4,
            "maxmem": 8 * 1024**3,
            "maxdisk": 10 * 1024**3,
        }
        for vmid in (150, 151)
    }
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(list_all_resources_by_vmid=lambda: resources),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(gpu_move_check, "pick_target_storage", _REAL_PICK_TARGET_STORAGE)
    monkeypatch.setattr(
        world.pve,
        "resolve_target_storage",
        lambda _node, storage, *, required_content: storage,
        raising=False,
    )
    real_ensure = gpu_move_check._ensure_target_storage_capacity

    def ensure_only_runner_recheck(*args: Any, **kwargs: Any) -> None:
        # Backfill still performs its real selection/write, but its own capacity
        # checks are suppressed here so this test isolates the runner's final
        # exact recheck instead of passing because backfill rejected first.
        if kwargs.get("disk_gb_overrides") is not None:
            return
        real_ensure(*args, **kwargs)

    monkeypatch.setattr(
        gpu_move_check,
        "_ensure_target_storage_capacity",
        ensure_only_runner_recheck,
    )
    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=second.id,
        target_storage=None,
    )

    with pytest.raises(GpuApplyError) as exc_info:
        gpu_change_runner._prepare_move(run, "pve-b")

    assert isinstance(exc_info.value.__cause__, BadRequestError)
    assert exc_info.value.__cause__.message == t(
        "gpu_change.move_blocked_storage", node="pve-b"
    )


def test_prepare_move_fails_closed_without_selected_storage(world: World) -> None:
    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=None,
        target_storage=None,
    )

    with pytest.raises(GpuApplyError):
        gpu_change_runner._prepare_move(run, "pve-b")


def test_move_releases_connection_before_migrate_vm(
    world: World, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """搬移前要先 commit 結束 allocation 交易，不能抱著連線等搬移。

    走完整 _apply、真的 _release_connection：記錄 lock_allocation、
    _assert_lease 與 session 的 commit。排除外層租約 session 並不足以防止
    假通過：_move 呼叫 _release_connection 之後馬上呼叫的 _assert_lease
    內部 end_read_transaction(run.session) 也會對同一個內層 session
    commit，所以只看「內層 session 有 commit 在搬移前」時，把
    _release_connection 移到搬移之後、或拿掉它的 commit，測試仍會通過。
    因此要看 lock 之後的第一個內層 session commit 是否排在 lock 之後的第一
    個 _assert_lease 之前；內層 session 從 lock_allocation 收到的 session
    參數判斷，不寫死開啟順序的索引。
    """
    engine = session.get_bind()
    events: list[tuple[str, Any]] = []

    class RecordingSession(Session):
        def commit(self) -> None:
            events.append(("commit", self))
            super().commit()

    monkeypatch.setattr(
        gpu_change_runner, "_open_session", lambda: RecordingSession(engine)
    )

    def recording_lock(session: Session) -> None:
        events.append(("lock", session))

    monkeypatch.setattr(
        gpu_change_runner.pending_capacity, "lock_allocation", recording_lock
    )

    real_assert_lease = gpu_change_runner._assert_lease

    def recording_assert_lease(run: Any) -> None:
        events.append(("assert_lease", None))
        real_assert_lease(run)

    monkeypatch.setattr(gpu_change_runner, "_assert_lease", recording_assert_lease)

    real_migrate = world.pve.migrate_vm

    def recording_migrate(*args: Any, **kwargs: Any) -> None:
        events.append(("migrate_vm", None))
        real_migrate(*args, **kwargs)

    monkeypatch.setattr(world.pve, "migrate_vm", recording_migrate)

    result = _apply([GpuSpec("gpu1")], target_node="pve-b")

    assert result.moved_from == "pve-a"
    assert result.node == "pve-b"
    lock_index = next(
        index for index, event in enumerate(events) if event[0] == "lock"
    )
    inner_session = events[lock_index][1]
    assert_index = next(
        index
        for index in range(lock_index + 1, len(events))
        if events[index][0] == "assert_lease"
    )
    migrate_index = next(
        index for index, event in enumerate(events) if event[0] == "migrate_vm"
    )
    inner_commits = [
        index
        for index in range(lock_index + 1, len(events))
        if events[index][0] == "commit" and events[index][1] is inner_session
    ]
    assert inner_commits, "內層 session 在 lock 之後沒有 commit"
    assert inner_commits[0] < assert_index, (
        "lock 之後的第一個內層 commit 沒有排在第一個 _assert_lease 之前"
    )
    assert inner_commits[0] < migrate_index


def test_prepare_move_locks_allocation_before_reusing_selected_storage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """既有選定的目標儲存要先拿 allocation 鎖，才重新驗證與檢查容量。"""
    events: list[Any] = []

    def recording_lock(session: Session) -> None:
        events.append("lock")

    def recording_pick(
        session: Session,
        *,
        footprint: MachineFootprint,
        target_node: str,
        required_storage: str | None = None,
        **_: Any,
    ) -> str | None:
        events.append(("pick", required_storage))
        return required_storage

    def recording_ensure(
        session: Session,
        *,
        footprint: MachineFootprint,
        target_node: str,
        storage: str | None,
        exclude_request_id: Any = None,
        **_: Any,
    ) -> None:
        events.append(("ensure", storage))

    monkeypatch.setattr(
        gpu_change_runner.pending_capacity, "lock_allocation", recording_lock
    )
    monkeypatch.setattr(gpu_move_check, "pick_target_storage", recording_pick)
    monkeypatch.setattr(
        gpu_move_check, "_ensure_target_storage_capacity", recording_ensure
    )

    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=None,
        target_storage="local-lvm",
    )

    _footprint, storage = gpu_change_runner._prepare_move(run, "pve-b")

    assert storage == "local-lvm"
    assert events == ["lock", ("pick", "local-lvm"), ("ensure", "local-lvm")]


def test_prepare_move_persists_legacy_selected_storage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="legacy GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        created_at=datetime.now(UTC),
    )
    world.session.add(request)
    world.session.commit()
    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=request.id,
    )
    monkeypatch.setattr(
        gpu_move_check,
        "_ensure_target_storage_capacity",
        lambda *_args, **_kwargs: None,
    )

    _footprint, storage = gpu_change_runner._prepare_move(run, "pve-b")
    gpu_change_runner._release_connection(run, "pve-b")

    assert storage == "local-lvm"
    world.session.expire_all()
    stored = world.session.get(SpecChangeRequest, request.id)
    assert stored is not None
    assert stored.target_storage == "local-lvm"


def test_prepare_move_selects_pool_when_shared_sentinel_becomes_local(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=None,
        target_storage="",
    )
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    world.storage = "local-lvm"
    checked: list[str | None] = []
    monkeypatch.setattr(
        gpu_move_check,
        "_ensure_target_storage_capacity",
        lambda _session, **kwargs: checked.append(kwargs["storage"]),
    )

    _footprint, storage = gpu_change_runner._prepare_move(run, "pve-b")

    assert storage == "local-lvm"
    assert checked == ["local-lvm"]


def test_prepare_move_persists_legacy_shared_move_as_no_pool(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="legacy shared GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        created_at=datetime.now(UTC),
    )
    world.session.add(request)
    world.session.commit()
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=0,
        local_storages=frozenset(),
    )
    run = gpu_change_runner._Run(
        session=world.session,
        vmid=VMID,
        node="pve-a",
        user_id=USER_ID,
        request_id=request.id,
    )
    monkeypatch.setattr(
        gpu_move_check,
        "_ensure_target_storage_capacity",
        lambda *_args, **_kwargs: None,
    )

    _footprint, storage = gpu_change_runner._prepare_move(run, "pve-b")
    gpu_change_runner._release_connection(run, "pve-b")

    assert storage is None
    world.session.expire_all()
    stored = world.session.get(SpecChangeRequest, request.id)
    assert stored is not None
    assert stored.target_storage == ""


def test_move_shared_disks_omits_local_disk_flags(world: World) -> None:
    world.footprint = MachineFootprint(
        cores=2, memory_mb=4096, local_disk_gb=0, local_storages=frozenset()
    )
    world.storage = None

    _apply([GpuSpec("gpu1")], target_node="pve-b", target_storage="")

    [migrate] = world.pve.migrations()
    assert migrate[2]["with_local_disks"] is False
    assert migrate[2]["targetstorage"] is None


def test_move_without_cards_skips_detach(world: World) -> None:
    result = _apply([GpuSpec("gpu1")], target_node="pve-b")

    assert world.pve.updates() == [("pve-b", {"hostpci0": "mapping=gpu1,pcie=1"})]
    assert result.changes == ["Moved pve-a -> pve-b", "Attached gpu1 at hostpci0"]


def test_target_storage_failure_before_touching_config(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.storage_error = BadRequestError(
        t("gpu_change.move_blocked_storage", node="pve-b")
    )

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert str(err) == t(
        "gpu_change.migrate_failed",
        node="pve-b",
        error=t("gpu_change.move_blocked_storage", node="pve-b"),
    )
    assert world.pve.updates() == []
    assert world.pve.migrations() == []


def test_target_storage_pve_error_is_logged(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.storage_error = ProxmoxError("pve-b: 595 No route to host")

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert "595 No route to host" in str(err)
    assert world.pve.updates() == []
    assert world.pve.migrations() == []
    assert any(record.levelname == "ERROR" for record in caplog.records)


@pytest.mark.parametrize(
    "error",
    [
        ProxmoxError("boom"),
    ],
    ids=["task-failed"],
)
def test_migrate_failure_reattaches_original_cards(
    world: World, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}
    world.pve.migrate_error = error

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    migrate = world.pve.index(lambda c: c[0] == "migrate_vm")
    after = [c for c in world.pve.calls[migrate + 1 :] if c[0] == "update_config"]
    assert after == [("update_config", "pve-a", {"hostpci0": "mapping=gpu0,pcie=1"})]
    assert world.pve.config["hostpci0"] == "mapping=gpu0,pcie=1"
    assert err.node == "pve-a"
    assert "boom" in str(err)
    assert str(err) == t("gpu_change.migrate_failed", node="pve-b", error=str(error))
    assert isinstance(err.__cause__, type(error))
    # 逾時時機器可能已到目標節點：失敗也要清掉放置與顯卡的快取
    assert ("invalidate", "placement") in world.pve.calls[migrate + 1 :]
    assert ("invalidate", "gpu") in world.pve.calls[migrate + 1 :]
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_migrate_rejected_by_pve_reattaches_through_real_task_submission(
    world: World, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PVE 對 POST /migrate 當場明確拒絕時，圍欄要清掉，復原才掛得回原本的卡。

    走真的 operations.migrate_vm 與租約的 TaskWaitPolicy，只把 _resource_api
    換成會拋 ResourceException 的假 guest：換掉 migrate_vm 本身時 _task_submission
    根本不會執行，圍欄的清除也驗不到。
    """
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}
    error = ResourceException(500, "Internal Server Error", "boom")
    posts: list[dict[str, Any]] = []

    def reject(**kwargs: Any) -> Any:
        posts.append(kwargs)
        raise error

    guest = SimpleNamespace(migrate=SimpleNamespace(post=reject))
    monkeypatch.setattr(operations, "_resource_api", lambda *_args: guest)
    monkeypatch.setattr(world.pve, "migrate_vm", operations.migrate_vm)

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert posts == [
        {"target": "pve-b", "online": 0, "with-local-disks": 1, "targetstorage": "local-lvm"}
    ]
    # 拔掉的 gpu0 掛回來源節點 pve-a
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0,pcie=1"}),
    ]
    assert world.pve.config["hostpci0"] == "mapping=gpu0,pcie=1"
    assert err.node == "pve-a"
    assert "boom" in str(err)
    assert isinstance(err.__cause__, ResourceException)
    # 圍欄與租約都已釋放，別人可以立刻再拿到這台的操作租約
    assert operation_leases.acquire(session, VMID, "snapshot", "after-reject", 60)
    operation_leases.release(session, VMID, "snapshot", "after-reject")


def test_migrate_timeout_with_pve_lock_does_not_touch_config(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.migrate_error = ProxmoxError("Migration did not finish: timed out")

    def still_running(pve: FakePve) -> None:
        pve.config["lock"] = "migrate"

    world.pve.on_migrate_failure = still_running

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    migrate = world.pve.index(lambda c: c[0] == "migrate_vm")
    assert [c for c in world.pve.calls[migrate + 1 :] if c[0] == "update_config"] == []
    assert t("gpu_change.migrate_still_running") in str(err)
    assert "timed out" in str(err)
    assert err.node == "pve-a"


def test_migrate_failure_with_unreadable_config_reports_located_node(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.migrate_error = ProxmoxError("Migration did not finish: timed out")

    def arrived_anyway(pve: FakePve) -> None:
        pve.location = "pve-b"

    world.pve.on_migrate_failure = arrived_anyway

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    migrate = world.pve.index(lambda c: c[0] == "migrate_vm")
    assert [c for c in world.pve.calls[migrate + 1 :] if c[0] == "update_config"] == []
    assert err.node == "pve-b"
    assert "timed out" in str(err)
    assert "does not exist" in str(err)
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_migrate_failure_reattach_failure_is_reported(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.migrate_error = ProxmoxError("boom")
    world.pve.fail_update = lambda node, params: (
        ProxmoxError("reattach boom") if "hostpci0" in params else None
    )

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert "boom" in str(err)
    assert t("gpu_change.reattach_failed", error="reattach boom") in str(err)


def test_commit_failure_before_move_touches_nothing(
    world: World,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    engine = session.get_bind()

    class BrokenCommit(Session):
        def commit(self) -> None:
            raise OperationalError(
                "COMMIT", {}, Exception("server closed the connection unexpectedly")
            )

    monkeypatch.setattr(
        gpu_change_runner, "_open_session", lambda: BrokenCommit(engine)
    )

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert isinstance(err.__cause__, OperationalError)
    # 資料庫錯誤原文（SQL、主機）不給使用者看，只放類別名稱；原文在 ERROR log
    assert str(err) == t(
        "gpu_change.migrate_failed", node="pve-b", error="OperationalError"
    )
    assert "SQL" not in str(err)
    assert "server closed the connection" not in str(err)
    assert any(record.levelname == "ERROR" for record in caplog.records)
    assert "server closed the connection unexpectedly" in caplog.text
    assert world.pve.updates() == []
    assert world.pve.migrations() == []


def test_detach_failure_before_move_is_reported(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.fail_update = lambda node, params: (
        ProxmoxError("delete boom") if "delete" in params else None
    )

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert str(err) == t("gpu_change.migrate_failed", node="pve-b", error="delete boom")
    # 拔卡本身沒成功，沒有東西要掛回
    assert world.pve.updates() == [("pve-a", {"delete": "hostpci0"})]
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}
    assert world.pve.migrations() == []
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_status_check_failure_after_detach_reattaches_before_move(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.pve.config = {"machine": "q35", "hostpci0": "mapping=gpu0,pcie=1"}
    # 拔卡前正常；搬移前查電源時 PVE 暫時連不上；掛回前又正常
    world.pve.statuses = ["stopped", ProxmoxError("595 No route to host"), "stopped"]

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert str(err) == t(
        "gpu_change.migrate_failed", node="pve-b", error="595 No route to host"
    )
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0,pcie=1"}),
    ]
    assert world.pve.migrations() == []
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_failed_migration_that_landed_on_target_updates_node_records(
    world: World, session: Session
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    request_row = _seed_request(session)
    world.pve.migrate_error = ProxmoxError("Migration did not finish: timed out")

    def arrived_anyway(pve: FakePve) -> None:
        pve.location = "pve-b"

    world.pve.on_migrate_failure = arrived_anyway

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-b"
    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-b"
    moves = _node_moves(session)
    assert len(moves) == 1
    assert "pve-a" in moves[0].details and "pve-b" in moves[0].details


def test_node_record_failure_after_failed_migration_keeps_migration_error(
    world: World,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.migrate_error = ProxmoxError("Migration did not finish: timed out")

    def arrived_anyway(pve: FakePve) -> None:
        pve.location = "pve-b"

    world.pve.on_migrate_failure = arrived_anyway
    real_sync = gpu_change_runner._sync_node_records

    def sync(run: Any, node: str) -> None:
        if node == "pve-b":
            raise OperationalError("UPDATE", {}, Exception("db down"))
        real_sync(run, node)

    monkeypatch.setattr(gpu_change_runner, "_sync_node_records", sync)

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-b"
    assert "timed out" in str(err)
    assert "db down" not in str(err)
    assert any(
        record.levelname == "ERROR" and "is now on pve-b" in record.getMessage()
        for record in caplog.records
    )


def test_started_after_move_before_attach(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    # 拔卡前、搬移前都關著；搬到 pve-b 之後、掛卡前被開機
    world.pve.statuses = ["stopped", "stopped", "running"]

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert str(err) == t("gpu_change.started_during_apply")
    assert err.node == "pve-b"
    migrate = world.pve.index(lambda c: c[0] == "migrate_vm")
    assert [c for c in world.pve.calls[migrate + 1 :] if c[0] == "update_config"] == []


def test_attach_failure_after_move_leaves_machine_on_target(
    world: World, session: Session
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    request_row = _seed_request(session)
    world.pve.fail_update = lambda node, params: (
        ProxmoxError("attach boom") if node == "pve-b" else None
    )

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-b"
    assert "pve-b" in str(err)
    assert str(err) == t(
        "gpu_change.moved_but_attach_failed", node="pve-b", error="attach boom"
    )
    assert len(world.pve.migrations()) == 1
    # 不搬回去、也不在目標節點掛回原本的卡
    assert [node for node, _params in world.pve.updates()] == ["pve-a", "pve-b"]
    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-b"
    assert ("invalidate", "gpu") in world.pve.calls


def test_retry_after_move_only_attaches(world: World, session: Session) -> None:
    world.pve.location = "pve-b"
    request_row = _seed_request(session, assigned="pve-a", actual="pve-a")

    result = _apply([GpuSpec("gpu1")], node="pve-b", target_node="pve-b")

    assert world.pve.migrations() == []
    assert world.pve.updates() == [("pve-b", {"hostpci0": "mapping=gpu1,pcie=1"})]
    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-b"
    assert row.desired_node is None
    assert len(_node_moves(session)) == 1
    assert result.moved_from is None
    assert result.node == "pve-b"


# ---------------------------------------------------------------------------
# 節點紀錄
# ---------------------------------------------------------------------------


def test_sync_fills_missing_nodes_without_audit(world: World, session: Session) -> None:
    request_row = _seed_request(session, assigned=None, actual=None, desired=None)

    _apply([GpuSpec("gpu1")])

    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-a"
    assert row.desired_node is None
    assert _node_moves(session) == []


def test_sync_leaves_matching_nodes_alone(world: World, session: Session) -> None:
    request_row = _seed_request(session, desired="pve-a")

    _apply([GpuSpec("gpu1")])

    row = _request_row(session, request_row)
    assert (row.assigned_node, row.actual_node, row.desired_node) == (
        "pve-a",
        "pve-a",
        "pve-a",
    )
    assert _node_moves(session) == []


def test_sync_skips_closed_request_of_recycled_vmid(
    world: World, session: Session
) -> None:
    # 同一個 VMID 先前那台已刪除；它的舊申請仍是 approved、保留 vmid
    old_row = _seed_request(
        session,
        assigned="pve-c",
        actual="pve-c",
        desired="pve-c",
        resource_warning=RESOURCE_DELETED_BY_USER_MARKER,
        reviewed_at=datetime(2027, 1, 1, tzinfo=UTC),
    )
    current_row = _seed_request(session, reviewed_at=datetime(2026, 1, 1, tzinfo=UTC))

    _apply([GpuSpec("gpu1")], target_node="pve-b")

    old = _request_row(session, old_row)
    assert (old.assigned_node, old.actual_node, old.desired_node) == (
        "pve-c",
        "pve-c",
        "pve-c",
    )
    current = _request_row(session, current_row)
    assert current.assigned_node == current.actual_node == "pve-b"
    moves = _node_moves(session)
    assert len(moves) == 1
    assert "pve-c" not in moves[0].details


# ---------------------------------------------------------------------------
# 拒絕與復原
# ---------------------------------------------------------------------------


def test_refuses_trashed_machine_without_pve_writes(
    world: World, session: Session
) -> None:
    session.add(
        Resource(
            vmid=VMID,
            user_id=USER_ID,
            environment_type="Owned VM",
            created_at=datetime.now(UTC),
            trashed_at=datetime.now(UTC),
        )
    )
    session.commit()
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    with pytest.raises(NotFoundError) as excinfo:
        _apply([GpuSpec("gpu1")], target_node="pve-b")

    assert excinfo.value.message == t("access.resource_not_found", vmid=VMID)
    # 任何 PVE 呼叫之前就擋下
    assert world.pve.calls == []


def test_refuses_trash_after_initial_check_before_config_write(
    world: World, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.add(
        Resource(
            vmid=VMID,
            user_id=USER_ID,
            environment_type="Owned VM",
            created_at=datetime.now(UTC),
        )
    )
    session.commit()
    real_get_config = world.pve.get_config
    trashed = False

    def trash_then_get_config(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal trashed
        if not trashed:
            resource = session.get(Resource, VMID)
            resource.trashed_at = datetime.now(UTC)
            session.add(resource)
            session.commit()
            trashed = True
        return real_get_config(*args, **kwargs)

    monkeypatch.setattr(world.pve, "get_config", trash_then_get_config)

    with pytest.raises(GpuApplyError):
        _apply([GpuSpec("gpu1")])

    assert world.pve.updates() == []
    assert world.pve.migrations() == []


def test_refuses_when_machine_was_started_midway(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.statuses = ["stopped", "running"]

    err = _apply_error([GpuSpec("gpu1")])

    assert str(err) == t("gpu_change.started_during_apply")
    assert err.node == "pve-a"
    second_status = [
        i for i, call in enumerate(world.pve.calls) if call[0] == "get_status"
    ][1]
    assert [c for c in world.pve.calls[second_status:] if c[0] == "update_config"] == []
    # 被拔掉的卡也不掛回去：之後不再動設定
    assert world.pve.updates() == [("pve-a", {"delete": "hostpci0"})]


def test_refuses_to_migrate_when_started_after_detach(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.statuses = ["stopped", "running"]

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert str(err) == t("gpu_change.started_during_apply")
    assert err.node == "pve-a"
    assert world.pve.migrations() == []
    assert world.pve.updates() == [("pve-a", {"delete": "hostpci0"})]


@pytest.mark.parametrize("target_node", [None, "pve-b"])
def test_refuses_when_pve_lock_present(world: World, target_node: str | None) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0", "lock": "backup"}

    err = _apply_error([GpuSpec("gpu1")], target_node=target_node)

    assert str(err) == t("gpu_change.pve_locked", lock="backup")
    assert err.node == "pve-a"
    assert world.pve.updates() == []
    assert world.pve.migrations() == []


def test_slot_taken_at_apply_time_restores_original(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0,pcie=1"}
    world.gpus.free["gpu1"] = {"pve-a": 0, "pve-b": 1}

    err = _apply_error([GpuSpec("gpu1")])

    assert str(err) == t("gpu_change.slot_taken", mapping_id="gpu1")
    assert err.node == "pve-a"
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0,pcie=1"}),
    ]
    assert world.pve.config["hostpci0"] == "mapping=gpu0,pcie=1"
    last_update = max(
        i for i, call in enumerate(world.pve.calls) if call[0] == "update_config"
    )
    assert ("invalidate", "gpu") in world.pve.calls[last_update + 1 :]


def test_unreadable_node_blocks_attach_and_restores_original(world: World) -> None:
    """掛卡前的名額檢查：節點上有機器設定讀不到時空位算 0，回「讀不到」並走
    原本的 GpuApplyError 路徑（還沒搬移，掛回原本的卡）。"""
    world.pve.config = {"hostpci0": "mapping=gpu0,pcie=1"}
    world.gpus.unreadable = {"pve-a"}

    err = _apply_error([GpuSpec("gpu1")])

    assert str(err) == t("gpu_change.usage_unreadable", node="pve-a")
    assert err.node == "pve-a"
    assert world.gpus.unreadable_asked == ["pve-a"]
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0,pcie=1"}),
    ]


def test_unreadable_target_node_after_move_is_asked_about_the_target(
    world: World,
) -> None:
    """搬過去之後才發現目標節點讀不到：問的是搬移後機器所在的節點。"""
    world.gpus.unreadable = {"pve-b"}

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert t("gpu_change.usage_unreadable", node="pve-b") in str(err)
    assert err.node == "pve-b"
    assert world.gpus.unreadable_asked == ["pve-b"]


def test_two_cards_of_one_mapping_with_one_free_slot_restores_original(
    world: World,
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu2"}
    # 不含這台自己掛的，gpu0 在 pve-a 只剩一個空位
    world.gpus.free["gpu0"] = {"pve-a": 1}

    err = _apply_error([GpuSpec("gpu0"), GpuSpec("gpu0")])

    assert str(err) == t("gpu_change.slot_taken", mapping_id="gpu0")
    assert err.node == "pve-a"
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu2"}),
    ]


def test_unavailable_profile_is_slot_taken(world: World) -> None:
    world.gpus.profiles[("gpu0", "pve-a")] = ["nvidia-2"]

    err = _apply_error([GpuSpec("gpu0", "nvidia-1")])

    assert str(err) == t("gpu_change.slot_taken", mapping_id="gpu0")
    assert world.pve.updates() == []


def test_empty_profile_catalog_cannot_attach_raw_mapping(world: World) -> None:
    world.gpus.profiles[("gpu0", "pve-a")] = []

    err = _apply_error([GpuSpec("gpu0")])

    assert str(err) == t("gpu_change.slot_taken", mapping_id="gpu0")
    assert world.pve.updates() == []


def test_attach_failure_undoes_new_cards_and_reattaches_old(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.fail_update = lambda node, params: (
        ProxmoxError("attach boom")
        if params.get("hostpci1") == "mapping=gpu2"
        else None
    )

    err = _apply_error([GpuSpec("gpu1"), GpuSpec("gpu2")])

    assert str(err) == "attach boom"
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu1"}),
        ("pve-a", {"hostpci1": "mapping=gpu2"}),
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0"}),
    ]
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}


def test_restore_failure_is_reported(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.gpus.free["gpu1"] = {"pve-a": 0}
    world.pve.fail_update = lambda node, params: (
        ProxmoxError("restore boom") if "hostpci0" in params else None
    )

    err = _apply_error([GpuSpec("gpu1")])

    assert str(err).startswith(t("gpu_change.slot_taken", mapping_id="gpu1"))
    assert t("gpu_change.reattach_failed", error="restore boom") in str(err)
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_wrong_node_raises_before_writing_anything(
    world: World, session: Session
) -> None:
    # 機器其實在 pve-b，呼叫端卻給了申請單上舊的 pve-a
    world.pve.location = "pve-b"
    request_row = _seed_request(session, assigned="pve-b", actual="pve-b")

    with pytest.raises(ProxmoxError):
        _apply([GpuSpec("gpu1")], node="pve-a", target_node="pve-b")

    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-b"
    assert _node_moves(session) == []
    assert world.pve.updates() == []
    assert world.pve.migrations() == []


def test_read_back_failure_after_move_then_retry_on_reported_node(
    world: World, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    request_row = _seed_request(session)
    reads: list[str] = []

    def flaky_list_vm_gpus(node: str, vmid: int) -> list[VmGpu]:
        reads.append(node)
        if len(reads) == 1:
            raise ProxmoxError("read boom")
        return _REAL_LIST_VM_GPUS(node, vmid)

    monkeypatch.setattr(gas, "list_vm_gpus", flaky_list_vm_gpus)

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-b"
    assert str(err) == "read boom"
    updates_before = world.pve.updates()

    # 約定：node 換成 GpuApplyError.node，其餘參數不變
    result = _apply([GpuSpec("gpu1")], node=err.node, target_node="pve-b")

    assert world.pve.updates() == updates_before
    assert len(world.pve.migrations()) == 1
    assert result.changes == []
    assert result.node == "pve-b"
    row = _request_row(session, request_row)
    assert row.assigned_node == row.actual_node == "pve-b"
    assert len(_node_moves(session)) == 1


def test_started_during_restore_stops_writing(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.gpus.free["gpu1"] = {"pve-a": 0}
    # 拔卡前關著；掛卡失敗、要掛回原本的卡時已被開機
    world.pve.statuses = ["stopped", "running"]

    err = _apply_error([GpuSpec("gpu1")])

    assert err.node == "pve-a"
    assert str(err).startswith(t("gpu_change.slot_taken", mapping_id="gpu1"))
    assert t("gpu_change.started_during_apply") in str(err)
    assert world.pve.updates() == [("pve-a", {"delete": "hostpci0"})]


def test_read_back_failure_then_retry_is_noop(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    def flaky_list_vm_gpus(node: str, vmid: int) -> list[VmGpu]:
        reads.append(node)
        if len(reads) == 1:
            raise ProxmoxError("read boom")
        return _REAL_LIST_VM_GPUS(node, vmid)

    monkeypatch.setattr(gas, "list_vm_gpus", flaky_list_vm_gpus)
    attached = ("pve-a", {"hostpci0": "mapping=gpu1,pcie=1"})

    err = _apply_error([GpuSpec("gpu1")])

    assert err.node == "pve-a"
    assert str(err) == "read boom"
    assert world.pve.updates() == [attached]

    result = _apply([GpuSpec("gpu1")])

    assert world.pve.updates() == [attached]
    assert result.changes == []
    assert result.node == "pve-a"
    assert result.gpus == [VmGpu(0, "gpu1", None, "mapping=gpu1,pcie=1")]


def test_no_free_hostpci_slot(world: World) -> None:
    world.pve.config = {f"hostpci{slot}": f"0000:{slot:02x}:00.0" for slot in range(16)}

    err = _apply_error([GpuSpec("gpu1")])

    assert str(err) == t("gpu_change.no_free_slot")
    assert err.node == "pve-a"
    assert world.pve.updates() == []


def test_detach_applied_but_response_lost_restores_original(world: World) -> None:
    """拔卡在 PVE 已套用、回應逾時：還原要重讀設定，把原本的卡掛回去。"""
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.apply_then_fail_update = lambda node, params: (
        ProxmoxError("timeout") if "delete" in params else None
    )

    err = _apply_error([GpuSpec("gpu1")])

    assert err.node == "pve-a"
    assert str(err) == "timeout"
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0"}),
    ]


def test_attach_applied_but_response_lost_undoes_new_cards(world: World) -> None:
    """第二張新卡已掛上、回應逾時：還原要拔掉所有新掛的卡，只留原本的。"""
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.apply_then_fail_update = lambda node, params: (
        ProxmoxError("attach timeout")
        if params.get("hostpci1") == "mapping=gpu2"
        else None
    )

    err = _apply_error([GpuSpec("gpu1"), GpuSpec("gpu2")])

    assert str(err) == "attach timeout"
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}


def test_move_detach_applied_but_response_lost_reattaches(world: World) -> None:
    """搬移前拔卡已在 PVE 套用、回應逾時：照實際設定掛回，不搬移。"""
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.apply_then_fail_update = lambda node, params: (
        ProxmoxError("delete timeout") if "delete" in params else None
    )

    err = _apply_error([GpuSpec("gpu1")], target_node="pve-b")

    assert err.node == "pve-a"
    assert str(err) == t(
        "gpu_change.migrate_failed", node="pve-b", error="delete timeout"
    )
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}
    assert world.pve.migrations() == []


def test_restore_read_failure_reports_unknown_gpu_state(world: World) -> None:
    """還原時讀不到 PVE 設定：不猜哪些卡還在，訊息說明狀態不明。"""
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.gpus.free["gpu1"] = {"pve-a": 0}
    real_get_config = world.pve.get_config
    reads = {"count": 0}

    def flaky_get_config(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reads["count"] += 1
        if reads["count"] == 2:
            raise ProxmoxError("config read boom")
        return real_get_config(*args, **kwargs)

    # 第一次是套用開頭讀設定，第二次是還原重讀
    world.pve.get_config = flaky_get_config  # type: ignore[method-assign]

    err = _apply_error([GpuSpec("gpu1")])

    assert err.node == "pve-a"
    assert t("gpu_change.slot_taken", mapping_id="gpu1") in str(err)
    assert t(
        "gpu_change.gpu_state_unknown", error="config read boom"
    ) in str(err)
    # 沒讀到設定就不能再寫：只有開頭拔卡那一次
    assert world.pve.updates() == [("pve-a", {"delete": "hostpci0"})]


def test_db_failure_after_detach_still_restores_original(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """掛卡前名額查詢拋資料庫錯誤、交易失敗：還原先 rollback，卡掛得回去。

    ``PoisonedSession`` 模擬 PostgreSQL 交易 aborted 後未 rollback 就再查會拋
    ``PendingRollbackError`` 的狀態；名額查詢第一次拋錯時把 session 標記成
    毒化，之後只有 rollback 能清掉。
    """
    from sqlalchemy.exc import PendingRollbackError

    class PoisonedSession(Session):
        def __init__(self, bind: Any) -> None:
            super().__init__(bind)
            self.poisoned = False

        def exec(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            if self.poisoned:
                raise PendingRollbackError(
                    "Can't reconnect until invalid transaction is rolled back"
                )
            return super().exec(*args, **kwargs)

        def rollback(self) -> None:
            self.poisoned = False
            super().rollback()

    engine = world.session.get_bind()
    monkeypatch.setattr(
        gpu_change_runner, "_open_session", lambda: PoisonedSession(engine)
    )
    real_free_slots = world.gpus.free_slots_by_node
    failed = {"done": False}

    def failing_free_slots(*args: Any, **kwargs: Any) -> Any:
        if not failed["done"]:
            failed["done"] = True
            session = kwargs.get("session")
            if session is not None:
                session.poisoned = True
            raise OperationalError(
                "SELECT", {}, Exception("server closed the connection unexpectedly")
            )
        return real_free_slots(*args, **kwargs)

    monkeypatch.setattr(gas, "free_slots_by_node", failing_free_slots)
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    err = _apply_error([GpuSpec("gpu1")])

    assert err.node == "pve-a"
    assert "server closed the connection unexpectedly" in str(err)
    assert "PendingRollbackError" not in str(err)
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}
    assert world.pve.updates() == [
        ("pve-a", {"delete": "hostpci0"}),
        ("pve-a", {"hostpci0": "mapping=gpu0"}),
    ]
