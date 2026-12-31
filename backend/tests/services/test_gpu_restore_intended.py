"""重置、快照回滾、備份還原之後把顯卡恢復成最近一次已套用的顯卡調整。

``gpu_change_runner.restore_intended_gpus`` 本身，三個掛入點（重置、備份還原、
快照回滾）在開機前呼叫它並把警告帶出去，以及背景任務頁顯示任務結果裡的警告。

PVE 一律用替身；資料庫是記憶體 SQLite（不用 conftest 的 ``db``）。整個檔標
``real_gpu_restore``：conftest 預設把 ``restore_intended_gpus`` 換成什麼都不做。
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from proxmoxer.core import ResourceException
from sqlmodel import Session

from app.api.deps.auth import get_current_user
from app.api.deps.database import get_db
from app.api.deps.proxmox import get_resource_info_teaching
from app.api.routes import resource_details
from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ConflictError, ProxmoxError
from app.infrastructure.proxmox import operations
from app.main import app
from app.models import (
    Resource,
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TaskRecordStatus,
    User,
    UserRole,
)
from app.schemas.gpu import GPUDeviceMap, GPUMappingDetail
from app.services.jobs import jobs_service
from app.services.network import snapshot_service
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.resource import backup_service, reset_service
from app.services.resource import operation_lease_service as operation_leases
from app.services.vm import gpu_change_planner, gpu_change_runner
from tests.utils.gpu_change_fakes import VMID, FakeGpus, World, memory_session

pytestmark = pytest.mark.real_gpu_restore

# 模組載入時拿到真的名額函式（world fixture 會換成替身，需要真實名額的測試要換回來）
_REAL_FREE_SLOTS_BY_NODE = gas.free_slots_by_node

USER_ID = uuid.uuid4()
NODE = "pve-a"
WINDOW = (
    datetime(2026, 12, 1, tzinfo=UTC),
    datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC),
)
WARNING = "GPU warning from the restore"
START_ERROR = "start failed: no PCI device for mapping gpu0 on pve-a"


# ---------------------------------------------------------------------------
# restore_intended_gpus
# ---------------------------------------------------------------------------


class FakePve:
    """``restore_intended_gpus`` 直接呼叫的 operations 函式；``calls`` 依序記下每次呼叫。"""

    def __init__(self) -> None:
        self.config: dict[str, Any] = {}
        self.status = "stopped"
        # 依序被 get_status 取用；用完之後回 ``status``
        self.statuses: list[str] = []
        # 有值時 update_config 什麼都不改、直接拋它
        self.update_error: Exception | None = None
        self.calls: list[tuple[Any, ...]] = []

    def get_config(
        self, node: str, vmid: int, resource_type: str, **_: Any
    ) -> dict[str, Any]:
        assert (node, vmid, resource_type) == (NODE, VMID, "qemu")
        self.calls.append(("get_config",))
        return dict(self.config)

    def get_status(self, node: str, vmid: int, resource_type: str) -> dict[str, Any]:
        assert (node, vmid, resource_type) == (NODE, VMID, "qemu")
        self.calls.append(("get_status",))
        return {"status": self.statuses.pop(0) if self.statuses else self.status}

    def update_config(
        self, node: str, vmid: int, resource_type: str, **params: Any
    ) -> None:
        assert (node, vmid, resource_type) == (NODE, VMID, "qemu")
        self.calls.append(("update_config", dict(params)))
        if self.update_error is not None:
            raise self.update_error
        for key in str(params.get("delete", "")).split(","):
            if key:
                self.config.pop(key, None)
        for key, value in params.items():
            if key != "delete":
                self.config[key] = value

    def updates(self) -> list[dict[str, Any]]:
        return [call[1] for call in self.calls if call[0] == "update_config"]


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, session: Session) -> World:
    pve = FakePve()
    gpus = FakeGpus()
    # 預設每張卡在 pve-a 都還能給這台一張
    gpus.free = {mapping_id: {NODE: 1} for mapping_id in ("gpu0", "gpu1")}
    w = World(session=session, pve=pve, gpus=gpus, invalidations=[])
    monkeypatch.setattr(gpu_change_runner, "engine", session.get_bind())
    monkeypatch.setattr(gpu_change_runner, "proxmox_service", pve)
    monkeypatch.setattr(gas, "free_slots_by_node", gpus.free_slots_by_node)
    monkeypatch.setattr(gas, "usage_unreadable_nodes", gpus.usage_unreadable_nodes)
    monkeypatch.setattr(gas, "creatable_profiles_on", gpus.creatable_profiles_on)
    monkeypatch.setattr(
        gpu_change_planner, "occupancy_window", lambda session, vmid: WINDOW
    )
    monkeypatch.setattr(
        gpu_service, "invalidate_caches", lambda: w.invalidations.append("gpu")
    )
    return w


def _seed_applied(session: Session, requested: list[tuple[str, str | None]]) -> None:
    """這台機器一張已套用的顯卡調整，``requested`` 是它應該掛的卡。"""
    now = datetime.now(UTC)
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="Need a GPU for the deep learning course",
        status=SpecChangeRequestStatus.approved,
        created_at=now,
        reviewed_at=now,
        applied_at=now,
    )
    session.add(request)
    session.flush()
    for position, (mapping_id, profile) in enumerate(requested):
        session.add(
            SpecChangeRequestGpu(
                request_id=request.id,
                side=SpecChangeGpuSide.requested.value,
                position=position,
                mapping_id=mapping_id,
                mdev_profile=profile,
            )
        )
    session.commit()


def _seed_pending(session: Session, requested: list[tuple[str, str | None]]) -> None:
    """這台機器一張已核准、還沒套用的顯卡調整。"""
    now = datetime.now(UTC)
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=USER_ID,
        change_type=SpecChangeType.gpu,
        reason="Pending GPU change",
        status=SpecChangeRequestStatus.approved,
        created_at=now,
        reviewed_at=now,
    )
    session.add(request)
    session.flush()
    for position, (mapping_id, profile) in enumerate(requested):
        session.add(
            SpecChangeRequestGpu(
                request_id=request.id,
                side=SpecChangeGpuSide.requested.value,
                position=position,
                mapping_id=mapping_id,
                mdev_profile=profile,
            )
        )
    session.commit()


def _restore() -> str | None:
    return gpu_change_runner.restore_intended_gpus(NODE, VMID)


def test_no_applied_gpu_request_means_no_pve_calls(world: World) -> None:
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    assert _restore() is None

    assert world.pve.calls == []
    assert world.gpus.free_calls == []


def test_restores_cards_after_config_was_rolled_back(
    world: World, session: Session
) -> None:
    _seed_applied(session, [("gpu1", None)])
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    assert _restore() is None

    assert world.pve.updates() == [
        {"delete": "hostpci0"},
        {"hostpci0": "mapping=gpu1"},
    ]
    # 顯卡管理頁與申請表單馬上看到新的用量
    assert world.invalidations == ["gpu"]


def test_removes_stale_card_when_intended_is_empty(
    world: World, session: Session
) -> None:
    _seed_applied(session, [])
    world.pve.config = {"hostpci0": "mapping=gpu0"}

    assert _restore() is None

    assert world.pve.updates() == [{"delete": "hostpci0"}]


def test_matching_config_is_left_alone(world: World, session: Session) -> None:
    _seed_applied(session, [("gpu0", None)])
    world.pve.config = {"machine": "q35", "hostpci3": "mapping=gpu0,pcie=1"}

    assert _restore() is None

    assert world.pve.updates() == []
    assert world.invalidations == []


def test_running_machine_returns_warning(world: World, session: Session) -> None:
    _seed_applied(session, [("gpu1", None)])
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.status = "running"

    assert _restore() == t("gpu_change.restore_skipped_running")

    assert world.pve.updates() == []


def test_failure_returns_warning_not_exception(world: World, session: Session) -> None:
    _seed_applied(session, [("gpu1", None)])
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.gpus.free = {}

    warning = _restore()

    assert warning is not None
    assert warning.startswith(t("gpu_change.restore_failed", error=""))
    # 舊卡已拔、沒有掛回（它是回滾換回來的設定，不是這台該有的卡）
    assert world.pve.updates() == [{"delete": "hostpci0"}]
    # 失敗時 finally 也清快取
    assert world.invalidations == ["gpu"]


def test_unreadable_node_returns_warning(world: World, session: Session) -> None:
    """節點上有機器設定讀不到、不確定還有沒有空位：照既有約定回警告，不拋錯。"""
    _seed_applied(session, [("gpu1", None)])
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.gpus.unreadable = {NODE}

    warning = _restore()

    assert warning == t(
        "gpu_change.restore_failed",
        error=t("gpu_change.usage_unreadable", node=NODE),
    )


def test_detach_failure_returns_warning_and_leaves_config(
    world: World, session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    _seed_applied(session, [("gpu1", None)])
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    world.pve.update_error = RuntimeError("hostpci0: device is busy")

    with caplog.at_level("ERROR", logger=gpu_change_runner.__name__):
        warning = _restore()

    assert warning == t("gpu_change.restore_failed", error="hostpci0: device is busy")
    # 只試了拔卡那一次，設定沒有被改成半套
    assert world.pve.updates() == [{"delete": "hostpci0"}]
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}
    assert world.invalidations == ["gpu"]
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].exc_info is not None


def test_started_during_restore_stops_writing(world: World, session: Session) -> None:
    _seed_applied(session, [("gpu1", None)])
    world.pve.config = {"hostpci0": "mapping=gpu0"}
    # 恢復前的檢查、拔卡前都還是關機；掛卡前發現被開機了
    world.pve.statuses = ["stopped", "stopped", "running"]

    assert _restore() == t("gpu_change.restore_skipped_running")

    assert world.pve.updates() == [{"delete": "hostpci0"}]
    last_status = max(
        i for i, call in enumerate(world.pve.calls) if call[0] == "get_status"
    )
    assert all(call[0] != "update_config" for call in world.pve.calls[last_status:])
    assert world.invalidations == ["gpu"]


def test_trashed_machine_is_not_touched(world: World, session: Session) -> None:
    _seed_applied(session, [("gpu1", None)])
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

    warning = _restore()

    assert warning is not None
    assert warning.startswith(t("gpu_change.restore_failed", error=""))
    assert world.pve.calls == []


def test_lease_failure_returns_warning_not_exception(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外層取得 lease 失敗時不拋例外：呼叫端的重置或還原照樣完成。"""

    @contextlib.contextmanager
    def broken_lease(*_args: Any, **_kwargs: Any) -> Iterator[str]:
        raise ConflictError("lease busy")
        yield "owner"

    monkeypatch.setattr(
        gpu_change_runner.operation_lease_service, "lease", broken_lease
    )

    assert _restore() == t("gpu_change.restore_failed", error="ConflictError")
    assert world.pve.calls == []


def test_restore_excludes_own_pending_gpu_request_with_real_free_slots(
    world: World, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已套用 A、另有已核准未套用的 B，gpu0 只剩一個名額：恢復 A 不可被
    自己那張 B 的預留擋下。用真的 ``free_slots_by_node``，只換 PVE 底層。"""
    _seed_applied(session, [("gpu0", None)])
    _seed_pending(session, [("gpu0", None)])
    world.pve.config = {}

    monkeypatch.setattr(gas, "free_slots_by_node", _REAL_FREE_SLOTS_BY_NODE)
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 7)
    monkeypatch.setattr(
        gas,
        "get_nodes_for_connection",
        lambda connection_id: {"pve-a"} if connection_id == 7 else set(),
    )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda node, **_kwargs: gpu_service.UsageScan({}, frozenset()),
    )
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: GPUMappingDetail(
            id="gpu0",
            maps=[GPUDeviceMap(node="pve-a", path="0000:15:00.0")],
            physical_gpu_count=1,
            device_count=1,
            capacity_count=1,
            available_count=1,
            has_mdev=False,
            mdev_status="passthrough",
            total_vram_mb=1024,
            used_vram_known=True,
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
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
                    "maxmem": 8 * 1024**3,
                    "maxdisk": 32 * 1024**3,
                }
            }
        ),
    )

    assert _restore() is None

    assert world.pve.updates() == [{"hostpci0": "mapping=gpu0"}]
    assert world.pve.config == {"hostpci0": "mapping=gpu0"}


# ---------------------------------------------------------------------------
# 掛入點：重置、備份還原、快照回滾
# ---------------------------------------------------------------------------


class FakeMachinePve:
    """掛入點用到的 PVE 操作；和 ``restore_intended_gpus`` 記在同一份 ``calls``。"""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.status = "running"
        self.config: dict[str, Any] = {}
        self.snapshots: list[dict[str, Any]] = []
        # 有值時開機（control start）拋它
        self.start_error: Exception | None = None
        # 有值時 restore_backup 拋它
        self.restore_error: Exception | None = None

    def list_snapshots(self, *_args: Any) -> list[dict[str, Any]]:
        return list(self.snapshots)

    def get_config(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return dict(self.config)

    def main_disk(self, config: dict[str, Any], resource_type: str) -> None:
        # 假設定是空的：沒有開機磁碟／rootfs
        return None

    def list_node_storages(self, node: str) -> list[dict[str, Any]]:
        return []

    def update_config(self, *_args: Any, **params: Any) -> None:
        for key in str(params.get("delete", "")).split(","):
            if key:
                self.config.pop(key, None)
        for key, value in params.items():
            if key != "delete":
                self.config[key] = value

    def get_status(self, node: str, vmid: int, rtype: str) -> dict[str, Any]:
        self.calls.append("get_status")
        return {"status": self.status}

    def control(self, node: str, vmid: int, rtype: str, action: str, **_: Any) -> None:
        self.calls.append(f"control:{action}")
        if action == "start" and self.start_error is not None:
            raise self.start_error

    def rollback_snapshot(self, node: str, vmid: int, rtype: str, snapname: str) -> str:
        self.calls.append("rollback_snapshot")
        return "UPID:rollback"

    def restore_backup(
        self, node: str, vmid: int, rtype: str, volid: str, **_: Any
    ) -> None:
        self.calls.append("restore_backup")
        if self.restore_error is not None:
            raise self.restore_error

    def sync_onboot(self, *_args: Any, **_kwargs: Any) -> bool:
        # 還原後原本關機的機器要把 onboot 對齊成 0；這裡只回成功，
        # 呼叫時機由 test_backup_service 的測試驗證
        return True


@pytest.fixture()
def hooks(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    calls: list[str] = []
    h = SimpleNamespace(
        calls=calls,
        pve=FakeMachinePve(calls),
        warning=WARNING,
        restored=[],
        audits=[],
    )

    def restore_intended_gpus(node: str, vmid: int) -> str | None:
        calls.append("restore_intended_gpus")
        h.restored.append((node, vmid))
        warning: str | None = h.warning
        return warning

    monkeypatch.setattr(
        gpu_change_runner, "restore_intended_gpus", restore_intended_gpus
    )
    monkeypatch.setattr(reset_service, "proxmox_service", h.pve)
    monkeypatch.setattr(backup_service, "proxmox_service", h.pve)
    monkeypatch.setattr(
        backup_service.mining_repo, "has_current_open_incident", lambda **_kw: False
    )
    # 憑證與防火牆收尾本來就沒有已記錄的東西：回 None／沒有預存規則，
    # 不讓未替身的資料庫與 PVE 讀取多出警告蓋住顯卡警告的斷言
    monkeypatch.setattr(
        reset_service,
        "_restore_recorded_credentials",
        lambda node, vmid, rtype, *, was_running: None,
    )
    monkeypatch.setattr(
        reset_service, "forget_ssh_host_key_after_rollback", lambda vmid: None
    )
    monkeypatch.setattr(
        backup_service,
        "_restore_recorded_credentials",
        lambda node, vmid, rtype, *, was_running, session=None: None,
    )
    monkeypatch.setattr(
        backup_service,
        "_capture_pre_restore_firewall_rules",
        lambda node, vmid, rtype: ([], None),
    )
    monkeypatch.setattr(snapshot_service, "proxmox_service", h.pve)
    monkeypatch.setattr(
        reset_service, "_sync_lxc_platform_key_after_start", lambda *_args: None
    )
    monkeypatch.setattr(
        reset_service,
        "_audit_reset",
        lambda _vmid, _user_id, *, ok, detail: h.audits.append(detail),
    )
    monkeypatch.setattr(
        backup_service,
        "_audit_task",
        lambda _vmid, _user_id, *, action, ok, detail: h.audits.append(detail),
    )
    monkeypatch.setattr(
        snapshot_service, "require_snapshot_available", lambda *_args: None
    )
    monkeypatch.setattr(
        snapshot_service,
        "audit_service",
        SimpleNamespace(log_action=lambda **kwargs: h.audits.append(kwargs["details"])),
    )
    return h


def _reset_payload(rtype: str = "qemu") -> dict[str, Any]:
    return {"vmid": VMID, "node": NODE, "rtype": rtype, "user_id": str(USER_ID)}


def _restore_payload() -> dict[str, Any]:
    return {
        "vmid": VMID,
        "node": NODE,
        "rtype": "qemu",
        "volid": "backup:backup/vzdump-qemu-150-2026_12_01-00_00_00.vma.zst",
        "user_id": str(USER_ID),
    }


def test_backup_task_blocked_by_real_lease(
    hooks: SimpleNamespace, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = session.get_bind()
    monkeypatch.setattr(
        backup_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    monkeypatch.setattr(backup_service, "_backup_mode", lambda *_args: "stop")
    calls: list[str] = []
    monkeypatch.setattr(
        hooks.pve, "create_backup", lambda *_args, **_kwargs: calls.append("backup"), raising=False
    )
    assert operation_leases.acquire(session, VMID, "snapshot", "lease-holder", 60)
    payload = _reset_payload()
    payload.update({"storage": "nfs", "notes": "backup"})
    try:
        with pytest.raises(ConflictError):
            backup_service.run_backup_task(uuid.uuid4(), payload)
        assert calls == []
    finally:
        operation_leases.release(session, VMID, "snapshot", "lease-holder")


def test_restore_task_blocked_by_real_lease(
    hooks: SimpleNamespace, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = session.get_bind()
    monkeypatch.setattr(
        backup_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    assert operation_leases.acquire(session, VMID, "snapshot", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            backup_service.run_restore_task(uuid.uuid4(), _restore_payload())
        assert hooks.calls == []
    finally:
        operation_leases.release(session, VMID, "snapshot", "lease-holder")


def test_reset_restores_gpus_before_starting(hooks: SimpleNamespace) -> None:
    result = reset_service.run_reset_task(uuid.uuid4(), _reset_payload())

    assert hooks.calls == [
        "get_status",
        "control:stop",
        "rollback_snapshot",
        "restore_intended_gpus",
        "control:start",
    ]
    assert hooks.restored == [(NODE, VMID)]
    assert result == {"vmid": VMID, "warning": WARNING}
    assert "GPU not restored" in hooks.audits[-1]
    assert WARNING in hooks.audits[-1]


def test_restore_task_restores_gpus_before_starting(hooks: SimpleNamespace) -> None:
    result = backup_service.run_restore_task(uuid.uuid4(), _restore_payload())

    assert hooks.calls == [
        "get_status",
        "control:stop",
        "restore_backup",
        "restore_intended_gpus",
        "control:start",
    ]
    assert hooks.restored == [(NODE, VMID)]
    assert result == {"vmid": VMID, "warning": WARNING}
    assert "GPU not restored" in hooks.audits[-1]
    assert WARNING in hooks.audits[-1]


def test_stopped_machine_gets_gpus_restored_without_starting(
    hooks: SimpleNamespace,
) -> None:
    """原本沒開機的機器，設定一樣被換回舊的：照樣恢復，只是不開機。"""
    hooks.pve.status = "stopped"
    hooks.warning = None

    reset_result = reset_service.run_reset_task(uuid.uuid4(), _reset_payload())
    restore_result = backup_service.run_restore_task(uuid.uuid4(), _restore_payload())

    assert hooks.calls == [
        "get_status",
        "rollback_snapshot",
        "restore_intended_gpus",
        "get_status",
        "restore_backup",
        "restore_intended_gpus",
    ]
    # 沒有警告就不帶這個鍵
    assert reset_result == {"vmid": VMID}
    assert restore_result == {"vmid": VMID}
    assert all("GPU not restored" not in detail for detail in hooks.audits)


def test_reset_start_failure_reports_gpu_warning(hooks: SimpleNamespace) -> None:
    """顯卡沒恢復、接著開機失敗：設定可能還指向舊卡，背景任務頁要看得到這個原因。"""
    hooks.pve.start_error = ProxmoxError(START_ERROR)

    with pytest.raises(Exception) as excinfo:
        reset_service.run_reset_task(uuid.uuid4(), _reset_payload())

    # 背景任務頁顯示的是 str(例外)
    message = str(excinfo.value)
    assert START_ERROR in message
    assert f"GPU not restored: {WARNING}" in message
    assert excinfo.value.__cause__ is hooks.pve.start_error
    assert START_ERROR in hooks.audits[-1]
    assert f"GPU not restored: {WARNING}" in hooks.audits[-1]


def test_reset_start_failure_without_gpu_warning_is_unchanged(
    hooks: SimpleNamespace,
) -> None:
    hooks.warning = None
    error = ProxmoxError(START_ERROR)
    hooks.pve.start_error = error

    with pytest.raises(ProxmoxError) as excinfo:
        reset_service.run_reset_task(uuid.uuid4(), _reset_payload())

    # 沒有顯卡警告時例外原樣往上，不包成 StartAfterRollbackError
    assert excinfo.value is error
    # 失敗後會再試一次開機（這次也失敗），稽核要記下機器留在關機的狀態
    assert hooks.calls.count("control:start") == 2
    assert hooks.audits == [
        f"Reset failed: {error}; machine left stopped after failed reset"
    ]


def test_restore_task_start_failure_reports_gpu_warning(
    hooks: SimpleNamespace,
) -> None:
    hooks.pve.start_error = ProxmoxError(START_ERROR)

    with pytest.raises(Exception) as excinfo:
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload())

    message = str(excinfo.value)
    assert START_ERROR in message
    assert f"GPU not restored: {WARNING}" in message
    assert excinfo.value.__cause__ is hooks.pve.start_error
    [audit] = hooks.audits
    assert START_ERROR in audit
    assert f"GPU not restored: {WARNING}" in audit


def test_restore_task_start_failure_without_gpu_warning_is_unchanged(
    hooks: SimpleNamespace,
) -> None:
    hooks.warning = None
    error = ProxmoxError(START_ERROR)
    hooks.pve.start_error = error

    with pytest.raises(ProxmoxError) as excinfo:
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload())

    assert excinfo.value is error
    # 既有行為：還原成功之後的開機失敗不寫稽核
    assert hooks.audits == []


def test_failed_restore_does_not_restore_gpus(hooks: SimpleNamespace) -> None:
    hooks.pve.restore_error = RuntimeError("restore failed")

    with pytest.raises(RuntimeError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload())

    # 還原沒做成：只把機器開回來，不恢復顯卡
    assert hooks.calls == [
        "get_status",
        "control:stop",
        "restore_backup",
        "control:start",
    ]
    assert hooks.restored == []


def test_restore_rejected_by_pve_starts_machine_again_through_real_task_submission(
    hooks: SimpleNamespace,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PVE 對 POST /nodes/{node}/qemu 當場明確拒絕時，圍欄要清掉，開機才會通過。

    走真的 ``operations.restore_backup`` 與租約的 TaskWaitPolicy，只把最底層的
    ``get_proxmox_api_for_node`` 換成會拋 ResourceException 的假 client：換掉
    ``restore_backup`` 本身時 ``_task_submission`` 根本不會執行，圍欄的清除
    與失敗後開機的 ``ensure_current_owner`` 檢查也驗不到。
    """
    engine = session.get_bind()
    monkeypatch.setattr(
        backup_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    error = ResourceException(500, "Internal Server Error", "boom")
    posts: list[dict[str, Any]] = []

    def reject(**kwargs: Any) -> Any:
        posts.append(kwargs)
        raise error

    qemu = SimpleNamespace(post=reject)
    monkeypatch.setattr(
        operations,
        "get_proxmox_api_for_node",
        lambda _node: SimpleNamespace(
            nodes=lambda _node: SimpleNamespace(qemu=qemu)
        ),
    )
    monkeypatch.setattr(hooks.pve, "restore_backup", operations.restore_backup)

    with pytest.raises(ResourceException) as excinfo:
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload())

    assert excinfo.value is error
    assert posts == [
        {
            "vmid": VMID,
            "archive": "backup:backup/vzdump-qemu-150-2026_12_01-00_00_00.vma.zst",
            "force": 1,
        }
    ]
    # 還原沒做成：只把機器開回來，不恢復顯卡
    assert hooks.calls == ["get_status", "control:stop", "control:start"]
    assert hooks.restored == []
    # 圍欄與租約都已釋放，別人可以立刻再拿到這台的操作租約
    assert operation_leases.acquire(session, VMID, "snapshot", "after-reject", 60)
    operation_leases.release(session, VMID, "snapshot", "after-reject")


def test_snapshot_rollback_returns_gpu_warning(hooks: SimpleNamespace) -> None:
    result = snapshot_service.rollback_snapshot(
        session=object(),
        vmid=VMID,
        snapname="before-upgrade",
        resource_info={"vmid": VMID, "node": NODE, "type": "qemu"},
        user_id=USER_ID,
    )

    # get_status 是回滾後查電源狀態、決定要不要把 onboot 寫回 0 的那一步
    assert hooks.calls == ["rollback_snapshot", "restore_intended_gpus", "get_status"]
    assert result["warning"] == WARNING
    assert "GPU not restored" in hooks.audits[-1]


def test_lxc_reset_does_not_call_restore(hooks: SimpleNamespace) -> None:
    result = reset_service.run_reset_task(uuid.uuid4(), _reset_payload("lxc"))

    assert "restore_intended_gpus" not in hooks.calls
    assert hooks.restored == []
    assert result == {"vmid": VMID}


def test_lxc_snapshot_rollback_does_not_call_restore(hooks: SimpleNamespace) -> None:
    result = snapshot_service.rollback_snapshot(
        session=object(),
        vmid=VMID,
        snapname="before-upgrade",
        resource_info={"vmid": VMID, "node": NODE, "type": "lxc"},
        user_id=USER_ID,
    )

    assert hooks.restored == []
    assert result["warning"] is None


# ---------------------------------------------------------------------------
# 帶到使用者看得到的地方
# ---------------------------------------------------------------------------


def test_job_message_shows_task_warning() -> None:
    record = TaskRecord(
        task_type=reset_service.TASK_RESET,
        user_id=uuid.uuid4(),
        payload={"vmid": VMID},
        status=TaskRecordStatus.succeeded,
        result={"vmid": 150, "warning": "x"},
        error=None,
        created_at=datetime.now(UTC),
    )

    job = jobs_service._task_record_to_job(record)

    assert job.message == "x"


@pytest.mark.parametrize("result", [None, {"vmid": 150}, {"warning": 5}])
def test_job_message_without_warning_stays_empty(result: Any) -> None:
    record = TaskRecord(
        task_type=reset_service.TASK_RESET,
        user_id=uuid.uuid4(),
        payload={"vmid": VMID},
        status=TaskRecordStatus.succeeded,
        result=result,
        error=None,
        created_at=datetime.now(UTC),
    )

    assert jobs_service._task_record_to_job(record).message is None


def test_job_message_prefers_error_over_warning() -> None:
    record = TaskRecord(
        task_type=reset_service.TASK_RESET,
        user_id=uuid.uuid4(),
        payload={"vmid": VMID},
        status=TaskRecordStatus.failed,
        result={"vmid": 150, "warning": "x"},
        error="boom",
        created_at=datetime.now(UTC),
    )

    assert jobs_service._task_record_to_job(record).message == "boom"


def test_snapshot_rollback_route_returns_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``response_model`` 會濾掉 schema 沒有的鍵：警告要真的出現在 API 回應裡。"""
    monkeypatch.setattr(
        resource_details,
        "snapshot_service",
        SimpleNamespace(
            rollback_snapshot=lambda **_kwargs: {
                "message": "Rolled back",
                "task_id": "UPID:rollback",
                "warning": WARNING,
            }
        ),
    )
    monkeypatch.setattr(
        resource_details, "require_resource_management", lambda **_kwargs: None
    )
    admin = User(
        id=uuid.uuid4(),
        email="admin-gpu-restore-test@example.com",
        hashed_password="x",
        role=UserRole.admin,
    )
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[get_resource_info_teaching] = lambda: {
        "vmid": VMID,
        "node": NODE,
        "type": "qemu",
    }
    try:
        response = TestClient(app).post(
            f"{settings.API_V1_STR}/resources/{VMID}/snapshots/before-upgrade/rollback"
        )
    finally:
        for dep in (get_current_user, get_db, get_resource_info_teaching):
            app.dependency_overrides.pop(dep, None)

    assert response.status_code == 200
    assert response.json()["warning"] == WARNING
