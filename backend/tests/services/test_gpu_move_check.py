"""機器能不能整台搬到另一個節點（``gpu_move_check``）：搬不動的原因、目標節點
放磁碟的儲存、機器是不是正忙。

PVE 一律用替身；要資料庫的用記憶體 SQLite（不用 conftest 的 ``db``）。
機器固定是 VMID 150，在 pve-a 上；搬移目標是同一個連線的 pve-b。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session

from app.core.i18n import t
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import BadRequestError, ProxmoxError
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    MiningIncident,
    MiningIncidentStatus,
    ProxmoxStorage,
    Resource,
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TaskRecordStatus,
    TrashedBackup,
    User,
)
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import GpuSpec, MachineFootprint
from app.services.vm import gpu_change_planner
from app.services.vm import gpu_move_check as move_check
from tests.utils.gpu_change_fakes import (
    GIB,
    NODE,
    VMID,
    World,
    install_world,
    memory_session,
)
from tests.utils.gpu_change_fakes import capacity as _capacity

_REAL_MACHINE_FOOTPRINT = gas.machine_footprint
REASON = "Need a GPU for the deep learning course"


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, session: Session) -> World:
    return install_world(monkeypatch, session)


def _storage(
    session: Session,
    node: str,
    storage: str,
    *,
    avail_gb: float,
    speed_tier: str = "unknown",
) -> None:
    session.add(
        ProxmoxStorage(
            node_name=node,
            storage=storage,
            total_gb=avail_gb,
            avail_gb=avail_gb,
            can_vm=True,
            speed_tier=speed_tier,
        )
    )
    session.commit()


def _blockers(session: Session, **kwargs: Any) -> list[str]:
    return move_check.move_blockers(
        session, vmid=VMID, source_node=NODE, target_node="pve-b", **kwargs
    )


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == move_check.__name__ and record.levelno == logging.ERROR
    ]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == move_check.__name__ and record.levelno == logging.WARNING
    ]


# ---------------------------------------------------------------------------
# move_blockers
# ---------------------------------------------------------------------------


def test_move_allowed_when_nothing_blocks(world: World) -> None:
    assert _blockers(world.session) == []


def test_read_only_node_planning_does_not_hold_allocation_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.gpus.free = {"gpu0": {"pve-b": 1}}

    def unexpected_lock(_session: Session) -> None:
        raise AssertionError("read-only planning must not hold the allocation lock")

    monkeypatch.setattr(move_check.pending_capacity, "lock_allocation", unexpected_lock)

    resolution = gpu_change_planner.resolve_node(
        world.session,
        vmid=VMID,
        node=NODE,
        requested=[GpuSpec("gpu0")],
    )

    assert resolution.node == "pve-b"


def test_move_blocked_by_foreign_passthrough(world: World) -> None:
    world.pve.config["hostpci0"] = "0000:01:00.0"
    assert t("gpu_change.move_blocked_passthrough") in _blockers(world.session)


def test_move_blocked_by_open_mining_incident(world: World) -> None:
    # 事件屬於現在這台機器：同擁有者、機器建於偵測之前
    owner = User(email="gpu-move-owner@example.com", hashed_password="x")
    world.session.add(owner)
    world.session.flush()
    world.session.add(
        Resource(
            vmid=VMID,
            user_id=owner.id,
            environment_type="Owned VM",
            created_at=datetime.now(UTC) - timedelta(hours=1),
        )
    )
    world.session.add(
        MiningIncident(
            vmid=VMID,
            user_id=owner.id,
            node=NODE,
            resource_type="qemu",
            avg_cpu=99.0,
            window_hours=6,
            status=MiningIncidentStatus.suspended,
            detected_at=datetime.now(UTC),
        )
    )
    world.session.commit()
    assert t("gpu_change.move_blocked_mining") in _blockers(world.session)


def _deletion(status: DeletionRequestStatus) -> DeletionRequest:
    return DeletionRequest(
        user_id=uuid.uuid4(),
        vmid=VMID,
        status=status,
        created_at=datetime.now(UTC),
    )


def test_move_blocked_by_active_deletion(world: World) -> None:
    world.session.add(_deletion(DeletionRequestStatus.pending))
    world.session.commit()
    assert move_check.machine_busy(world.session, VMID) is True
    assert t("gpu_change.move_blocked_busy") in _blockers(world.session)


@pytest.mark.parametrize(
    "task_type", ["resource.reset", "resource.backup", "resource.restore"]
)
def test_move_blocked_by_active_reset_or_backup(world: World, task_type: str) -> None:
    world.session.add(
        TaskRecord(
            task_type=task_type,
            user_id=uuid.uuid4(),
            payload={"vmid": VMID},
            status=TaskRecordStatus.running,
        )
    )
    world.session.commit()
    assert move_check.machine_busy(world.session, VMID) is True
    assert t("gpu_change.move_blocked_busy") in _blockers(world.session)


def test_machine_not_busy_after_tasks_finish(world: World) -> None:
    world.session.add(
        TaskRecord(
            task_type="resource.backup",
            user_id=uuid.uuid4(),
            payload={"vmid": VMID},
            status=TaskRecordStatus.succeeded,
        )
    )
    world.session.add(_deletion(DeletionRequestStatus.completed))
    world.session.commit()
    assert move_check.machine_busy(world.session, VMID) is False


def test_move_blocked_by_local_backup_storage_with_backups(world: World) -> None:
    world.backup_storage = "local"
    world.pve.backups = [{"volid": "local:backup/vzdump-qemu-150.vma.zst"}]
    assert t("gpu_change.move_blocked_local_backups") in _blockers(world.session)
    assert world.pve.backup_calls == [(NODE, "local", VMID)]


def test_move_blocked_by_local_backup_storage_with_only_trashed_backup(
    world: World,
) -> None:
    world.backup_storage = "local"
    world.session.add(
        TrashedBackup(resource_vmid=VMID, volid="local:backup/vzdump-qemu-150.vma.zst")
    )
    world.session.commit()
    assert t("gpu_change.move_blocked_local_backups") in _blockers(world.session)
    # 回收桶裡有就確定了，不必再問 PVE
    assert world.pve.backup_calls == []


def test_move_blocked_when_backup_listing_fails(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.backup_storage = "local"
    world.pve.backups_error = ProxmoxError("storage 'local' is not online")
    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        assert t("gpu_change.move_blocked_local_backups") in _blockers(world.session)
    errors = _errors(caplog)
    assert errors
    assert all(record.exc_info is not None for record in errors)


def test_move_ignores_backups_on_shared_backup_storage(world: World) -> None:
    world.backup_storage = "backup-nfs"
    world.session.add(
        ProxmoxStorage(node_name=NODE, storage="backup-nfs", is_shared=True)
    )
    world.session.add(TrashedBackup(resource_vmid=VMID, volid="backup-nfs:x"))
    world.session.commit()
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    assert _blockers(world.session) == []
    assert world.pve.backup_calls == []


def test_move_ignores_local_backup_storage_without_backups(world: World) -> None:
    world.backup_storage = "local"
    assert _blockers(world.session) == []


def _shared_backup_storage(world: World) -> None:
    """備份放在共用儲存：不會因為「備份留在本機」擋下。"""
    world.backup_storage = "backup-nfs"
    world.session.add(
        ProxmoxStorage(node_name=NODE, storage="backup-nfs", is_shared=True)
    )
    world.session.commit()


def test_move_blocked_when_disks_change_storage_name_and_backups_exist(
    world: World,
) -> None:
    """本機磁碟要放到不同名稱的儲存、而這台有備份：備份還原不了，擋下。"""
    _shared_backup_storage(world)
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    world.best_storage = "fast-ssd"

    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_backup_storage", node="pve-b")
    ]
    assert world.pve.backup_calls == [(NODE, "backup-nfs", VMID)]


def test_move_blocked_when_disks_change_storage_name_with_only_trashed_backup(
    world: World,
) -> None:
    _shared_backup_storage(world)
    world.session.add(TrashedBackup(resource_vmid=VMID, volid="backup-nfs:x"))
    world.session.commit()
    world.best_storage = "fast-ssd"

    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_backup_storage", node="pve-b")
    ]
    assert world.pve.backup_calls == []


def test_move_allowed_when_disks_change_storage_name_without_backups(
    world: World,
) -> None:
    _shared_backup_storage(world)
    world.best_storage = "fast-ssd"
    assert _blockers(world.session) == []


def test_move_allowed_to_same_name_storage_with_backups(world: World) -> None:
    """同名儲存（預設的 local-lvm）：備份還原得回來，不擋，也不必問 PVE 有沒有備份。"""
    _shared_backup_storage(world)
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    assert _blockers(world.session) == []
    assert world.pve.backup_calls == []


def test_move_blocked_when_disks_on_two_local_storages_and_backups_exist(
    world: World,
) -> None:
    """本機磁碟分在兩個儲存、挑到的目標儲存是其中一個：另一個儲存上的磁碟還是
    換了名稱，備份還原不了，擋下。"""
    _shared_backup_storage(world)
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=40,
        local_storages=frozenset({"local-lvm", "fast-ssd"}),
    )
    world.best_storage = "local-lvm"

    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_backup_storage", node="pve-b")
    ]


def test_move_allowed_with_disks_on_shared_storage_and_backups(world: World) -> None:
    """磁碟全在共用儲存（不必選目標儲存）：不受影響。"""
    _shared_backup_storage(world)
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    world.footprint = MachineFootprint(
        cores=2, memory_mb=4096, local_disk_gb=0, local_storages=frozenset()
    )
    world.best_storage = "fast-ssd"
    assert _blockers(world.session) == []


def test_backup_listing_failure_counts_as_having_backups_for_storage_rename(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    _shared_backup_storage(world)
    world.pve.backups_error = ProxmoxError("storage 'backup-nfs' is not online")
    world.best_storage = "fast-ssd"

    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        assert _blockers(world.session) == [
            t("gpu_change.move_blocked_backup_storage", node="pve-b")
        ]
    errors = _errors(caplog)
    assert len(errors) == 1
    assert errors[0].exc_info is not None


def test_local_backups_are_listed_once_for_both_backup_checks(world: World) -> None:
    """備份在節點本機、又要換儲存名稱：兩個原因都列出，備份清單只問一次。"""
    world.backup_storage = "local"
    world.pve.backups = [{"volid": "local:backup/vzdump-qemu-150.vma.zst"}]
    world.best_storage = "fast-ssd"

    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_local_backups"),
        t("gpu_change.move_blocked_backup_storage", node="pve-b"),
    ]
    assert world.pve.backup_calls == [(NODE, "local", VMID)]


@pytest.mark.parametrize(
    "capacity",
    [
        _capacity("pve-b", cores=1),
        _capacity("pve-b", memory_gb=2),
        _capacity("pve-b", status="offline"),
        None,
    ],
)
def test_move_blocked_by_target_cpu_or_memory_short(
    world: World, capacity: NodeCapacity | None
) -> None:
    world.capacities = [_capacity("pve-a")] + ([capacity] if capacity else [])
    assert t("gpu_change.move_blocked_capacity", node="pve-b") in _blockers(
        world.session
    )


def test_move_blocked_by_no_storage_fits(world: World) -> None:
    world.best_storage = None
    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )
    assert world.storage_calls == [
        {
            "session": world.session,
            "node_name": "pve-b",
            "resource_type": "vm",
            "disk_gb": 32,
        }
    ]


def test_move_blocked_by_storage_resolved_to_different_name(world: World) -> None:
    world.best_storage = "fast-ssd"
    world.pve.renamed_storage = "local-lvm"
    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )
    with pytest.raises(BadRequestError) as excinfo:
        move_check.pick_target_storage(
            world.session, footprint=world.footprint, target_node="pve-b"
        )
    assert excinfo.value.message == t("gpu_change.move_blocked_storage", node="pve-b")


def _pick(world: World) -> str | None:
    return move_check.pick_target_storage(
        world.session, footprint=world.footprint, target_node="pve-b"
    )


def test_backfill_replaces_shared_sentinel_when_disks_are_local(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.gpu,
        reason="shared-to-local GPU move",
        status=SpecChangeRequestStatus.approved,
        target_node="pve-b",
        target_storage="",
        created_at=datetime.now(UTC),
    )
    world.session.add(request)
    world.session.commit()
    monkeypatch.setattr(
        world.pve,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": NODE, "type": "qemu"},
        raising=False,
    )

    move_check.backfill_gpu_move_storage_requests(world.session)

    world.session.expire_all()
    stored = world.session.get(SpecChangeRequest, request.id)
    assert stored is not None
    assert stored.target_storage == "local-lvm"


def test_pick_target_storage_returns_selected_storage(world: World) -> None:
    world.best_storage = "fast-ssd"
    assert _pick(world) == "fast-ssd"


def test_pick_target_storage_prefers_same_name_storage(world: World) -> None:
    _storage(world.session, "pve-b", "local-lvm", avail_gb=100)
    _storage(world.session, "pve-b", "fast-ssd", avail_gb=500)
    world.best_storage = "fast-ssd"
    assert _pick(world) == "local-lvm"
    assert world.storage_calls == []


@pytest.mark.parametrize("same_name_gb", [None, 10])
def test_pick_target_storage_falls_back_when_same_name_missing_or_small(
    world: World, same_name_gb: float | None
) -> None:
    if same_name_gb is not None:
        _storage(world.session, "pve-b", "local-lvm", avail_gb=same_name_gb)
    _storage(world.session, "pve-b", "fast-ssd", avail_gb=500)
    # 有受管儲存紀錄時直接在扣完帳本的 pool 上挑，不經 select_best_storage_name
    assert _pick(world) == "fast-ssd"
    assert world.storage_calls == []


def test_pick_target_storage_uses_selector_when_disks_span_storages(
    world: World,
) -> None:
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=32,
        local_storages=frozenset({"local-lvm", "local-zfs"}),
    )
    _storage(world.session, "pve-b", "local-lvm", avail_gb=100, speed_tier="hdd")
    _storage(world.session, "pve-b", "local-zfs", avail_gb=100, speed_tier="ssd")
    # 磁碟分在兩個儲存時不適用同名偏好，依速度等級挑較快的 pool
    assert _pick(world) == "local-zfs"
    assert world.storage_calls == []


def test_pick_target_storage_same_name_is_still_resolved_on_pve(world: World) -> None:
    _storage(world.session, "pve-b", "local-lvm", avail_gb=100)
    world.pve.renamed_storage = "local"
    with pytest.raises(BadRequestError):
        _pick(world)


@pytest.mark.parametrize("same_name", [True, False])
def test_pick_target_storage_zero_size_volumes_still_need_a_storage(
    world: World, same_name: bool
) -> None:
    # 只有 cloud-init／EFI 這類捨去成 0 GB 的本機 volume，仍要有地方放
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=0,
        local_storages=frozenset({"local-lvm"}),
    )
    if same_name:
        _storage(world.session, "pve-b", "local-lvm", avail_gb=100)
        assert _pick(world) == "local-lvm"
        assert world.storage_calls == []
    else:
        assert _pick(world) == "local-lvm"
        assert [call["disk_gb"] for call in world.storage_calls] == [1]


def test_move_blocked_by_pve_precheck_not_allowed(world: World) -> None:
    world.pve.precheck = {
        "running": 0,
        "not_allowed_nodes": {
            "pve-b": {"blocking-ha-resources": ["vm:150"]},
            "pve-c": {},
        },
    }
    assert t(
        "gpu_change.move_blocked_pve",
        node="pve-b",
        detail="blocking-ha-resources: vm:150",
    ) in _blockers(world.session)


@pytest.mark.parametrize(
    ("entry", "detail"),
    [
        # 可以搬的節點：空物件
        ({}, None),
        # 平台管的顯卡搬移前會先拔掉
        ({"unavailable-resources": ["hostpci0"]}, None),
        (
            {"unavailable-resources": ["hostpci0", "usb0"]},
            "unavailable-resources: usb0",
        ),
        # 本機磁碟會用 targetstorage 搬到目標節點選定的儲存
        ({"unavailable_storages": ["local-lvm"]}, None),
        (
            {"unavailable_storages": ["local-lvm", "ceph-pool"]},
            "unavailable_storages: ceph-pool",
        ),
        (
            {"unavailable-resources": ["hostpci0"], "unavailable_storages": ["nfs"]},
            "unavailable_storages: nfs",
        ),
        # 項目寫成 mapping 名稱也扣（確切形式本機驗證不了）
        ({"unavailable-resources": ["gpu0"]}, None),
        # 不屬於搬移流程會處理的原因
        ({"guest-identity-unsupported": 1}, "guest-identity-unsupported: 1"),
        ({"unavailable_storages": [], "blocking-ha-resources": []}, None),
    ],
)
def test_pve_precheck_ignores_what_the_move_handles(
    world: World, entry: dict, detail: str | None
) -> None:
    world.pve.config["hostpci0"] = "mapping=gpu0,pcie=1"
    world.pve.precheck = {"not_allowed_nodes": {"pve-b": entry}}
    result = _blockers(world.session)
    if detail is None:
        assert result == []
    else:
        assert result == [t("gpu_change.move_blocked_pve", node="pve-b", detail=detail)]


@pytest.mark.parametrize(
    "precheck",
    [
        [],
        {"allowed_nodes": ["pve-c"]},
        {"not_allowed_nodes": ["pve-b"]},
        {"not_allowed_nodes": {"pve-c": {"unavailable_storages": ["x"]}}},
        {"not_allowed_nodes": {"pve-b": "not a dict"}},
    ],
)
def test_pve_precheck_without_target_entry_does_not_block(
    world: World, precheck: Any
) -> None:
    world.pve.precheck = precheck
    assert _blockers(world.session) == []


@pytest.mark.parametrize(
    ("precheck", "detail"),
    [
        (
            {"local_resources": ["serial0"], "mapped-resources": []},
            "local_resources: serial0",
        ),
        (
            {"local_resources": ["serial0", "ivshmem", "clipboard=vnc"]},
            "local_resources: serial0, ivshmem",
        ),
        ({"local_resources": ["usb0"], "mapped-resources": ["usb0"]}, None),
        # 平台管的卡：機器開機中時 PVE 會列出來，搬移前本來就會拔掉
        ({"local_resources": ["hostpci0"], "mapped-resources": []}, None),
        ({"local_resources": ["amd-sev", "intel-tdx", "virtiofs"]}, None),
        ({"local_resources": "serial0"}, None),
    ],
)
def test_pve_precheck_local_devices(
    world: World, precheck: dict, detail: str | None
) -> None:
    world.pve.config["hostpci0"] = "mapping=gpu0,pcie=1"
    world.pve.precheck = precheck
    result = _blockers(world.session)
    if detail is None:
        assert result == []
    else:
        assert result == [t("gpu_change.move_blocked_pve", node="pve-b", detail=detail)]


def test_pve_precheck_merges_both_sources_into_one_reason(world: World) -> None:
    world.pve.precheck = {
        "local_resources": ["parallel0"],
        "not_allowed_nodes": {"pve-b": {"blocking-ha-resources": ["vm:150"]}},
    }
    assert _blockers(world.session) == [
        t(
            "gpu_change.move_blocked_pve",
            node="pve-b",
            detail="blocking-ha-resources: vm:150; local_resources: parallel0",
        )
    ]


def test_move_blocked_by_pve_precheck_error(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.pve.precheck = ProxmoxError("500 Internal Server Error")
    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        assert t(
            "gpu_change.move_blocked_pve",
            node="pve-b",
            detail="500 Internal Server Error",
        ) in _blockers(world.session)
    errors = _errors(caplog)
    assert errors
    assert all(record.exc_info is not None for record in errors)


def test_move_blocked_when_target_storage_cannot_be_read(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    # 目標節點在線，但它的儲存清單一時讀不到
    world.pve.unreachable = {"pve-b"}
    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        result = _blockers(world.session)
    assert t("gpu_change.move_blocked_storage", node="pve-b") in result
    errors = _errors(caplog)
    assert errors
    assert all(record.exc_info is not None for record in errors)


def test_pick_target_storage_propagates_pve_errors(world: World) -> None:
    # 套用流程直接呼叫它：PVE 的例外要原樣往上
    world.pve.unreachable = {"pve-b"}
    with pytest.raises(ProxmoxError):
        _pick(world)


@pytest.mark.parametrize(
    "capacity", [_capacity("pve-b", status="offline"), None], ids=["offline", "missing"]
)
def test_move_to_offline_target_skips_storage_and_pve_checks(
    world: World, capacity: NodeCapacity | None
) -> None:
    world.capacities = [_capacity("pve-a")] + ([capacity] if capacity else [])
    world.pve.config["usb0"] = "host=1234:5678"
    world.pve.unreachable = {"pve-b"}
    # 第 1–4 項照舊檢查；不在線的節點只回容量那一則，不對 PVE 發任何請求
    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_passthrough"),
        t("gpu_change.move_blocked_capacity", node="pve-b"),
    ]
    assert world.storage_calls == []
    assert world.pve.storage_resolves == []
    assert world.pve.precheck_calls == []


def test_move_collects_every_reason(world: World) -> None:
    world.pve.config["usb0"] = "host=1234:5678"
    world.best_storage = None
    world.pve.precheck = ProxmoxError("boom")
    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_passthrough"),
        t("gpu_change.move_blocked_storage", node="pve-b"),
        t("gpu_change.move_blocked_pve", node="pve-b", detail="boom"),
    ]


def test_move_allowed_for_shared_disk_machine(world: World) -> None:
    world.footprint = MachineFootprint(
        cores=2, memory_mb=4096, local_disk_gb=0, local_storages=frozenset()
    )
    assert _blockers(world.session) == []
    assert (
        move_check.pick_target_storage(
            world.session, footprint=world.footprint, target_node="pve-b"
        )
        is None
    )
    assert world.storage_calls == []


def _approved_move(
    session: Session, *, vmid: int = VMID, target_node: str = "pve-b"
) -> SpecChangeRequest:
    """這台自己的顯卡調整：已核准、要搬到目標節點、還沒套用。"""
    request = SpecChangeRequest(
        vmid=vmid,
        resource_vmid=vmid,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.gpu,
        reason=REASON,
        status=SpecChangeRequestStatus.approved,
        target_node=target_node,
        created_at=datetime.now(UTC) - timedelta(days=1),
    )
    request.gpus = [
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.requested.value,
            position=0,
            mapping_id="gpu0",
            mdev_profile=None,
        )
    ]
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def test_move_capacity_excludes_own_pending_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _approved_move(world.session)
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                VMID: {
                    "vmid": VMID,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 32 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas,
        "get_gpu_free_slots_by_node",
        lambda _reservations=None: {"pve-b": 0},
    )
    world.footprint = MachineFootprint(
        cores=4,
        memory_mb=8192,
        local_disk_gb=32,
        local_storages=frozenset({"local-lvm"}),
    )
    world.capacities = [_capacity("pve-b", cores=4, memory_gb=8)]

    # 不排除時，這張單自己在 pve-b 的預留把整台的位子佔掉了
    assert t("gpu_change.move_blocked_capacity", node="pve-b") in _blockers(
        world.session
    )
    assert _blockers(world.session, exclude_request_id=request.id) == []


def _second_move_setup(
    world: World, monkeypatch: pytest.MonkeyPatch, *, first_disk_gb: int
) -> None:
    """第一張已核准搬移固定放 local-lvm，第二張（這台）也要放同一個 pool。

    第一張的磁碟大小由精確帳本用 machine_footprint 讀，所以依 vmid 分開回應；
    沒有固定 target_storage 時帳本會先因「未選定」擋下，和容量扣減無關。
    """
    _storage(world.session, "pve-b", "local-lvm", avail_gb=100)
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    world.best_storage = "local-lvm"
    first = _approved_move(world.session, vmid=151)
    first.target_storage = "local-lvm"
    world.session.add(first)
    world.session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                151: {
                    "vmid": 151,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": first_disk_gb * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas, "get_gpu_free_slots_by_node", lambda _reservations=None: {"pve-b": 1}
    )

    def footprint_by_vmid(
        node: str, vmid: int, *, session: Session
    ) -> MachineFootprint:
        if vmid == 151:
            return MachineFootprint(
                cores=2,
                memory_mb=4096,
                local_disk_gb=first_disk_gb,
                local_storages=frozenset({"local-lvm"}),
            )
        return world.footprint

    monkeypatch.setattr(gas, "machine_footprint", footprint_by_vmid)


def _setup_other_move(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    *,
    vmid: int = 151,
    target_node: str = "pve-c",
    target_storage: str = "local-lvm",
    disk_gb: int = 60,
    footprint_raises: bool = False,
) -> SpecChangeRequest:
    """另一張已核准搬移：目標節點、選定儲存與近似磁碟大小由參數定。

    ``machine_footprint`` 對這台依 ``footprint_raises`` 決定是否拋錯，
    其他 vmid 一律回 ``world.footprint``（這台 150 的足跡）。
    """
    other = _approved_move(world.session, vmid=vmid, target_node=target_node)
    other.target_storage = target_storage
    world.session.add(other)
    world.session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                vmid: {
                    "vmid": vmid,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": disk_gb * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas,
        "get_gpu_free_slots_by_node",
        lambda _reservations=None: {"pve-b": 1, "pve-c": 1},
    )

    def footprint_by_vmid(
        node: str, target_vmid: int, *, session: Session
    ) -> MachineFootprint:
        if target_vmid == vmid and footprint_raises:
            raise ProxmoxError(f"{node} unreachable")
        return world.footprint

    monkeypatch.setattr(gas, "machine_footprint", footprint_by_vmid)
    return other


def test_other_move_to_other_node_with_unreadable_footprint_does_not_block(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """151 要搬到 pve-c、設定讀不到；150 要搬到 pve-b 空間充足，不擋。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=500)
    _storage(world.session, "pve-c", "local-lvm", avail_gb=500)
    _setup_other_move(world, monkeypatch, footprint_raises=True)

    assert _blockers(world.session) == []


def test_same_pool_move_with_unreadable_footprint_still_blocks(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """151 也要搬到 pve-b 的同一個 pool、設定讀不到：仍擋，並記 ERROR。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=500)
    _setup_other_move(
        world, monkeypatch, target_node="pve-b", footprint_raises=True
    )
    with caplog.at_level(logging.ERROR, logger=move_check.pending_capacity.__name__):
        assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
            world.session
        )
    errors = [
        record
        for record in caplog.records
        if record.name == move_check.pending_capacity.__name__
        and record.levelno == logging.ERROR
    ]
    assert errors
    assert all(record.exc_info is not None for record in errors)


def test_other_move_overfull_on_other_node_does_not_block(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """151 要搬到 pve-c 的 local-lvm 需要 60 GB、只剩 40 GB；150 搬到
    pve-b 的 local-lvm 有 500 GB，不擋、挑得到 local-lvm。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=500)
    _storage(world.session, "pve-c", "local-lvm", avail_gb=40)
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    world.best_storage = "local-lvm"
    _setup_other_move(world, monkeypatch)

    assert _blockers(world.session) == []
    assert _pick(world) == "local-lvm"


def test_same_pool_overfull_other_move_still_blocks(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """151 也搬到 pve-b 的 local-lvm、需要 60 GB 只剩 40 GB：仍擋。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=40)
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    world.best_storage = "local-lvm"
    _setup_other_move(world, monkeypatch, target_node="pve-b")

    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


def test_shared_pool_reservation_on_other_node_still_counts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pve-b 與 pve-c 共用同一個 shared-pool：151 的 60 GB 預留要從
    150 可用的 100 GB 扣掉，放不下就擋。"""
    for node in ("pve-b", "pve-c"):
        world.session.add(
            ProxmoxStorage(
                node_name=node,
                storage="shared-pool",
                total_gb=100,
                avail_gb=100,
                can_vm=True,
                is_shared=True,
            )
        )
    world.session.commit()
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"shared-pool"}),
    )
    world.best_storage = "shared-pool"
    _setup_other_move(
        world, monkeypatch, target_node="pve-c", target_storage="shared-pool"
    )

    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


def test_second_move_reserves_target_storage_in_existing_ledger(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _second_move_setup(world, monkeypatch, first_disk_gb=60)

    # 第一張固定扣 60 GB，只剩 40 GB，這台的 60 GB 放不下。
    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


def test_second_move_fits_when_first_move_is_small(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _second_move_setup(world, monkeypatch, first_disk_gb=1)

    # 對照組：第一張只扣 1 GB，剩下的空間放得下這台的 60 GB，不擋。
    assert _blockers(world.session) == []


def test_second_move_charges_the_first_selected_storage_pool(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _storage(world.session, "pve-b", "local-lvm", avail_gb=100, speed_tier="hdd")
    _storage(world.session, "pve-b", "local-zfs", avail_gb=500, speed_tier="ssd")
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    world.best_storage = "local-lvm"
    first = _approved_move(world.session, vmid=151)
    # The request was pinned to local-lvm by the same-name preference.
    first.target_storage = "local-lvm"
    world.session.add(first)
    world.session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                151: {
                    "vmid": 151,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 60 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas, "get_gpu_free_slots_by_node", lambda _reservations=None: {"pve-b": 1}
    )

    # 第一張固定扣在 local-lvm（剩 40 GB），同名 pool 扣帳後放不下這台的
    # 60 GB 時要改挑 local-zfs，不會誤擋；若第一張被誤扣到
    # local-zfs，這裡會選到同名的 local-lvm。
    assert _pick(world) == "local-zfs"
    assert _blockers(world.session) == []


def test_move_footprint_failure_propagates(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(node: str, vmid: int, *, session: Session) -> MachineFootprint:
        raise ProxmoxError("config unreadable")

    monkeypatch.setattr(gas, "machine_footprint", broken)
    with pytest.raises(ProxmoxError):
        _blockers(world.session)


def test_backfill_unknown_unused_disk_leaves_moves_unselected(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """別人足跡讀不到的搬移：backfill 記 ERROR、留著未選定，不擋呼叫端。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=2)
    first = _approved_move(world.session, vmid=151)
    second = _approved_move(world.session, vmid=152)
    resources = {
        vmid: {
            "vmid": vmid,
            "node": NODE,
            "type": "qemu",
            "maxcpu": 2,
            "maxmem": 4 * GIB,
            "maxdisk": GIB,
        }
        for vmid in (151, 152)
    }
    monkeypatch.setattr(
        move_check.proxmox_service,
        "find_resource",
        lambda vmid: resources[vmid],
        raising=False,
    )
    monkeypatch.setattr(
        gas.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: resources,
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas,
        "machine_footprint",
        lambda _node, _vmid, *, session: SimpleNamespace(
            cores=2,
            memory_mb=4096,
            local_disk_gb=1,
            local_storages=frozenset({"local-lvm"}),
            local_disk_known=False,
        ),
    )

    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        move_check.backfill_gpu_move_storage_requests(world.session)
    assert _errors(caplog)
    world.session.expire_all()
    assert world.session.get(SpecChangeRequest, first.id).target_storage is None
    assert world.session.get(SpecChangeRequest, second.id).target_storage is None


def test_unknown_unused_disk_footprint_fails_closed(world: World) -> None:
    _storage(world.session, "pve-b", "local-zfs", avail_gb=100)
    footprint = SimpleNamespace(
        cores=2,
        memory_mb=4096,
        local_disk_gb=1,
        local_storages=frozenset({"local-zfs"}),
        local_disk_known=False,
    )

    with pytest.raises(BadRequestError):
        move_check._ensure_target_storage_capacity(
            world.session,
            footprint=footprint,
            target_node="pve-b",
            storage="local-zfs",
            exclude_request_id=None,
        )


def test_real_unused_disk_without_size_fails_exact_move_validation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real config parser, not a mocked unknown footprint."""
    config = {
        "cores": 2,
        "memory": 4096,
        "unused0": "local-lvm:vm-150-disk-9",
    }
    world.pve.config = config
    monkeypatch.setattr(gas, "machine_footprint", _REAL_MACHINE_FOOTPRINT)
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            get_current_specs=lambda *_args: {
                "cpu": 2,
                "memory": 4096,
                "disk": 0,
            },
            get_config=lambda *_args, **_kwargs: dict(config),
        ),
    )

    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


# ---------------------------------------------------------------------------
# 共用備份儲存要確認目標節點看得到
# ---------------------------------------------------------------------------


def test_move_blocked_when_shared_backup_storage_unavailable_on_target(
    world: World,
) -> None:
    _shared_backup_storage(world)
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    world.pve.backup_accepts[("pve-b", "backup-nfs")] = False
    assert t("gpu_change.move_blocked_local_backups") in _blockers(world.session)
    assert ("pve-b", "backup-nfs") in world.pve.backup_accepts_calls


def test_move_allowed_when_shared_backup_storage_unavailable_on_target_without_backups(
    world: World,
) -> None:
    _shared_backup_storage(world)
    world.pve.backup_accepts[("pve-b", "backup-nfs")] = False
    assert _blockers(world.session) == []


def test_move_blocked_when_shared_backup_storage_unreadable_on_target(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    _shared_backup_storage(world)
    world.pve.backups = [{"volid": "backup-nfs:backup/vzdump-qemu-150.vma.zst"}]
    world.pve.backup_accepts_error = ProxmoxError("pve-b unreachable")
    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        assert t("gpu_change.move_blocked_local_backups") in _blockers(world.session)
    assert _errors(caplog)


@pytest.mark.parametrize(
    "capacity", [_capacity("pve-b", status="offline"), None], ids=["offline", "missing"]
)
def test_move_to_offline_target_skips_shared_backup_storage_check(
    world: World, capacity: NodeCapacity | None
) -> None:
    """目標節點不在線時，只回容量那一則，不對它查備份儲存能不能用。"""
    _shared_backup_storage(world)
    world.pve.backup_accepts_error = ProxmoxError("pve-b unreachable")
    world.capacities = [_capacity("pve-a")] + ([capacity] if capacity else [])

    assert _blockers(world.session) == [
        t("gpu_change.move_blocked_capacity", node="pve-b")
    ]
    assert world.pve.backup_accepts_calls == []


def test_move_allowed_when_shared_backup_storage_unreadable_without_backups(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """目標節點在線但備份儲存讀不到、又沒有備份：記 ERROR 但不擋。"""
    _shared_backup_storage(world)
    world.pve.backup_accepts_error = ProxmoxError("pve-b unreachable")
    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        assert _blockers(world.session) == []
    assert _errors(caplog)


# ---------------------------------------------------------------------------
# 容量要用 PVE 即時可用量，不只看資料庫的同步值
# ---------------------------------------------------------------------------


def test_move_blocked_by_live_pve_avail_below_stale_db(world: World) -> None:
    _storage(world.session, "pve-b", "local-lvm", avail_gb=500)
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=300,
        local_storages=frozenset({"local-lvm"}),
    )
    world.pve.live_storage_avail[("pve-b", "local-lvm")] = (500.0, 200.0)
    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


def test_move_blocked_by_live_avail_after_deducting_other_move(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _storage(world.session, "pve-b", "local-lvm", avail_gb=500)
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    world.best_storage = "local-lvm"
    world.pve.live_storage_avail[("pve-b", "local-lvm")] = (500.0, 100.0)
    _approved_move(world.session, vmid=151)
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                151: {
                    "vmid": 151,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 60 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas, "get_gpu_free_slots_by_node", lambda _reservations=None: {"pve-b": 1}
    )
    # 資料庫還記得 500 GB、帳本扣掉別人的 60 GB 還剩 440 GB；PVE 即時只剩
    # 100 GB，扣掉別人的 60 GB 後只剩 40 GB，放不下這台的 60 GB。
    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


def test_move_blocked_by_live_avail_after_deducting_other_node_shared_pool_move(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """另一張搬到同連線其他節點、落在同名共用 pool 的預留，即時容量也要扣。"""
    for node in ("pve-b", "pve-c"):
        world.session.add(
            ProxmoxStorage(
                node_name=node,
                storage="nfs",
                total_gb=500,
                avail_gb=500,
                can_vm=True,
                is_shared=True,
            )
        )
    world.session.commit()
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"nfs"}),
    )
    world.best_storage = "nfs"
    world.pve.live_storage_avail[("pve-b", "nfs")] = (500.0, 100.0)
    world.pve.live_storage_avail[("pve-c", "nfs")] = (500.0, 100.0)
    other = _approved_move(world.session, vmid=151, target_node="pve-c")
    other.target_storage = "nfs"
    world.session.add(other)
    world.session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                151: {
                    "vmid": 151,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 60 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas,
        "get_gpu_free_slots_by_node",
        lambda _reservations=None: {"pve-b": 1, "pve-c": 1},
    )
    # 資料庫記 500 GB、扣掉別人的 60 GB 還剩 440 GB；PVE 即時只剩 100 GB，
    # 扣掉落在同一個共用 pool 的 60 GB 後只剩 40 GB，放不下這台的 60 GB。
    assert t("gpu_change.move_blocked_storage", node="pve-b") in _blockers(
        world.session
    )


# ---------------------------------------------------------------------------
# 別人一張搬移讀不到或放不下，不擋這一張的 backfill
# ---------------------------------------------------------------------------


def test_backfill_skips_unreadable_other_move_and_continues(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = _approved_move(world.session, vmid=151)
    good = _approved_move(world.session, vmid=152)
    monkeypatch.setattr(
        world.pve,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": NODE, "type": "qemu"},
        raising=False,
    )
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                vmid: {
                    "vmid": vmid,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 60 * GIB,
                }
                for vmid in (151, 152)
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})

    def footprint(node: str, vmid: int, *, session: Session) -> MachineFootprint:
        if vmid == 151:
            raise ProxmoxError("pve-a unreachable")
        return world.footprint

    monkeypatch.setattr(gas, "machine_footprint", footprint)
    with caplog.at_level(logging.ERROR, logger=move_check.__name__):
        move_check.backfill_gpu_move_storage_requests(world.session)
    assert _errors(caplog)
    world.session.expire_all()
    assert world.session.get(SpecChangeRequest, broken.id).target_storage is None
    assert world.session.get(SpecChangeRequest, good.id).target_storage == "local-lvm"


def test_backfill_overfull_other_moves_still_backfills(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兩張 60 GB 的搬移共用 100 GB 的儲存：只補選定，不做容量檢查。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=100)
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    first = _approved_move(world.session, vmid=151)
    second = _approved_move(world.session, vmid=152)
    monkeypatch.setattr(
        world.pve,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": NODE, "type": "qemu"},
        raising=False,
    )
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                vmid: {
                    "vmid": vmid,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 60 * GIB,
                }
                for vmid in (151, 152)
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    move_check.backfill_gpu_move_storage_requests(world.session)
    world.session.expire_all()
    assert world.session.get(SpecChangeRequest, first.id).target_storage == "local-lvm"
    assert world.session.get(SpecChangeRequest, second.id).target_storage == "local-lvm"


# ---------------------------------------------------------------------------
# 挑目標儲存要先扣待建帳本
# ---------------------------------------------------------------------------


def test_pick_falls_back_when_same_name_pool_reserved_by_pending_move(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同名 pool 扣帳後只剩 50 GB，另一 pool 放得下時要改挑那一個。"""
    _storage(world.session, "pve-b", "local-lvm", avail_gb=500, speed_tier="nvme")
    _storage(world.session, "pve-b", "fast-ssd", avail_gb=800, speed_tier="ssd")
    world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=100,
        local_storages=frozenset({"local-lvm"}),
    )
    first = _approved_move(world.session, vmid=151)
    first.target_storage = "local-lvm"
    world.session.add(first)
    world.session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                151: {
                    "vmid": 151,
                    "node": NODE,
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 450 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas, "get_gpu_free_slots_by_node", lambda _reservations=None: {"pve-b": 1}
    )

    assert _pick(world) == "fast-ssd"
    assert _blockers(world.session) == []


# ---------------------------------------------------------------------------
# 掛在本機儲存的 ISO 不可搬
# ---------------------------------------------------------------------------


def test_move_blocked_by_local_cdrom_iso(world: World) -> None:
    world.pve.config["ide2"] = "local:iso/ubuntu.iso,media=cdrom"
    assert t("gpu_change.move_blocked_cdrom") in _blockers(world.session)


@pytest.mark.parametrize(
    "cdrom",
    [
        "local-lvm:vm-150-cloudinit,media=cdrom",
        "local:150/vm-150-cloudinit.qcow2,media=cdrom,size=4M",
        "local:150/vm-150-cloudinit.raw,media=cdrom",
    ],
)
def test_move_allowed_with_cloudinit_cdrom(world: World, cdrom: str) -> None:
    world.pve.config["ide2"] = cdrom
    assert _blockers(world.session) == []


def test_move_blocked_by_local_cdrom_iso_with_cloudinit_in_name(world: World) -> None:
    # 檔名只是含 cloudinit，不是 cloud-init 磁碟，仍要擋下
    world.pve.config["ide2"] = "local:iso/debian-cloudinit.iso,media=cdrom"
    assert t("gpu_change.move_blocked_cdrom") in _blockers(world.session)


def test_move_allowed_with_shared_cdrom(world: World) -> None:
    world.session.add(
        ProxmoxStorage(node_name=NODE, storage="nfs", is_shared=True)
    )
    world.session.commit()
    world.pve.config["ide2"] = "nfs:iso/ubuntu.iso,media=cdrom"
    assert _blockers(world.session) == []


# ---------------------------------------------------------------------------
# 執行中預檢缺 not_allowed_nodes 不當成通過
# ---------------------------------------------------------------------------


def test_running_precheck_without_not_allowed_nodes_does_not_block_when_shared_storages_visible(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    # 共用儲存都在目標節點看得到時不擋，記 WARNING 並留給關機後再確認
    world.pve.config["virtio0"] = "nfs:vm-150-disk-0,size=32G"
    world.pve.precheck = {"running": 1}
    with caplog.at_level(logging.WARNING, logger=move_check.__name__):
        assert _blockers(world.session) == []
    assert _warnings(caplog)


def test_running_precheck_without_not_allowed_nodes_still_blocks_local_devices(
    world: World,
) -> None:
    # 缺 not_allowed_nodes 時仍要檢查 local_resources：本機裝置照樣擋下
    world.pve.precheck = {"running": 1, "local_resources": ["usb0"]}
    assert _blockers(world.session) == [
        t(
            "gpu_change.move_blocked_pve",
            node="pve-b",
            detail="local_resources: usb0",
        )
    ]


def test_running_precheck_without_not_allowed_reports_unavailable_shared_storage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.pve.config["virtio0"] = "nfs:vm-150-disk-0,size=32G"
    world.pve.precheck = {"running": 1}
    monkeypatch.setattr(
        move_check.proxmox_service,
        "list_node_storages",
        lambda node: [
            {"storage": "local-lvm", "total": 1024 * GIB, "avail": 1024 * GIB}
        ],
        raising=False,
    )
    assert _blockers(world.session) == [
        t(
            "gpu_change.move_blocked_pve",
            node="pve-b",
            detail="unavailable_storages: nfs",
        )
    ]


def test_stopped_precheck_without_not_allowed_nodes_does_not_block(world: World) -> None:
    world.pve.precheck = {"running": 0}
    assert _blockers(world.session) == []
