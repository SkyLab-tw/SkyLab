"""顯卡調整套用中的互斥（``gpu_change_guard``＋各入口）。

套用一張顯卡調整時平台會關機、拔卡、需要時把機器搬到別的節點、掛卡再開機；
這段期間電源、直接改規格、重置、備份、還原、刪除、快照（建立／刪除／回滾）、
定期開機，以及機器詳情頁上會寫 PVE 設定或重開機的操作（重設密碼、平台金鑰、
自己的公鑰、開機選項）都要擋下。

資料庫是記憶體 SQLite（不用 conftest 的 ``db``），PVE 一律用替身。整個檔標
``real_gpu_change_guard``：conftest 預設把 ``is_applying`` 換成回 False，這裡要測它本人。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401  (create_all 要看得到全部的表)
from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ConflictError
from app.infrastructure.proxmox import operations
from app.models import (
    DeletionRequest,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    User,
    UserRole,
)
from app.models.trash import get_with_trashed
from app.schemas.resource_settings import BootOptionsUpdate
from app.services.network import snapshot_service
from app.services.resource import (
    backup_service,
    credentials_service,
    deletion_service,
    machine_trash,
    reset_service,
    resource_service,
    settings_service,
    sharing_service,
)
from app.services.resource import (
    operation_lease_service as operation_leases,
)
from app.services.scheduling import recurrence_scheduler
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

pytestmark = pytest.mark.real_gpu_change_guard

VMID = 150
NODE = "pve-a"
INFO: dict[str, Any] = {
    "vmid": VMID,
    "name": "gpu-lab",
    "node": NODE,
    "type": "qemu",
    "status": "running",
}
APPLYING = t("gpu_change.applying")


@pytest.fixture
def engine() -> Engine:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as s:
        yield s


def _user(session: Session, email: str, role: UserRole) -> User:
    user = User(email=email, hashed_password="x", role=role)
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


@pytest.fixture
def owner(session: Session) -> User:
    """機器的擁有者（學生），VMID 150 在 pve-a 上。"""
    user = _user(session, "owner@example.com", UserRole.student)
    session.add(
        Resource(
            vmid=VMID,
            user_id=user.id,
            environment_type="lab",
            created_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    return user


@pytest.fixture
def admin(session: Session) -> User:
    return _user(session, "admin@example.com", UserRole.admin)


def _gpu_request(
    session: Session, vmid: int = VMID, **fields: Any
) -> SpecChangeRequest:
    """一張已核准、一分鐘前開始套用、還沒成功也還沒失敗、不搬移的顯卡調整。"""
    now = datetime.now(timezone.utc)
    values: dict[str, Any] = {
        "vmid": vmid,
        "resource_vmid": vmid,
        "user_id": uuid.uuid4(),
        "change_type": SpecChangeType.gpu,
        "reason": "Need a GPU for the deep learning course",
        "status": SpecChangeRequestStatus.approved,
        "created_at": now - timedelta(hours=1),
        "apply_started_at": now - timedelta(minutes=1),
    }
    values.update(fields)
    request = SpecChangeRequest(**values)
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


@pytest.fixture
def pve(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """假的 PVE：記下會改到機器的呼叫；稽核換成只記下 action（不寫資料庫）。"""
    calls: dict[str, list[Any]] = {
        "control": [],
        "update_config": [],
        "resize_disk": [],
        "rollback_snapshot": [],
        "create_snapshot": [],
        "delete_snapshot": [],
        # 稽核是開機選項與快照操作唯一的資料庫寫入：記下來才驗得到「資料庫沒被改」
        "audit": [],
    }

    def create_snapshot(node: str, vmid: int, rtype: str, **params: Any) -> str:
        calls["create_snapshot"].append((vmid, params.get("snapname")))
        return "UPID:snapshot"

    def delete_snapshot(node: str, vmid: int, rtype: str, snapname: str) -> str:
        calls["delete_snapshot"].append((vmid, snapname))
        return "UPID:delsnapshot"

    def control(node: str, vmid: int, rtype: str, action: str, **_kw: Any) -> None:
        calls["control"].append((node, vmid, action))

    def update_config(node: str, vmid: int, rtype: str, **params: Any) -> None:
        calls["update_config"].append((vmid, params))

    def resize_disk(node: str, vmid: int, rtype: str, disk: str, size: str) -> None:
        calls["resize_disk"].append((vmid, disk, size))

    def rollback_snapshot(node: str, vmid: int, rtype: str, snapname: str) -> str:
        calls["rollback_snapshot"].append((vmid, snapname))
        return "UPID:rollback"

    monkeypatch.setattr(settings, "GPU_MIGRATE_TIMEOUT_SECONDS", 7200.0)
    monkeypatch.setattr(operations, "control", control)
    monkeypatch.setattr(operations, "update_config", update_config)
    monkeypatch.setattr(operations, "main_disk_key", lambda node, vmid, rtype: "scsi0")
    monkeypatch.setattr(operations, "resize_disk", resize_disk)
    monkeypatch.setattr(operations, "rollback_snapshot", rollback_snapshot)
    monkeypatch.setattr(
        operations, "has_snapshot_feature", lambda node, vmid, rtype: True
    )
    monkeypatch.setattr(
        operations,
        "list_snapshots",
        lambda node, vmid, rtype: [{"name": reset_service.INIT_SNAPSHOT_NAME}],
    )
    monkeypatch.setattr(operations, "create_snapshot", create_snapshot)
    monkeypatch.setattr(operations, "delete_snapshot", delete_snapshot)
    monkeypatch.setattr(operations, "find_resource", lambda vmid, **_kw: dict(INFO))
    monkeypatch.setattr(
        audit_service,
        "log_action",
        lambda **kw: calls["audit"].append(kw.get("action")),
    )
    return calls


PLATFORM_KEY = "ssh-ed25519 AAAAplatformkey SkyLab-vm150"
USER_KEY = "ssh-ed25519 AAAAuserkey student@laptop"
OLD_PASSWORD_HASH = "$6$oldsalt$oldhash"
OLD_PRIVATE_KEY = "encrypted-old-private-key"


@pytest.fixture
def guest(
    session: Session, owner: User, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """機器詳情頁那幾個操作要的東西：PVE 上的 VM 設定，平台記著的密碼雜湊與金鑰。"""
    config: dict[str, Any] = {
        "ciuser": "student",
        "ostype": "l26",
        "scsi0": "local-lvm:vm-150-disk-0,size=32G",
        "ide2": "local-lvm:vm-150-cloudinit,media=cdrom,size=4M",
        "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0",
        "boot": "order=scsi0;net0",
        "sshkeys": quote(f"{PLATFORM_KEY}\n{USER_KEY}", safe=""),
    }
    monkeypatch.setattr(
        operations, "get_config", lambda node, vmid, rtype, **_kw: dict(config)
    )
    machine = session.get(Resource, VMID)
    assert machine is not None
    machine.login_password_hash = OLD_PASSWORD_HASH
    machine.ssh_public_key = PLATFORM_KEY
    machine.ssh_private_key_encrypted = OLD_PRIVATE_KEY
    session.add(machine)
    session.commit()
    return config


def _assert_credentials_untouched(session: Session) -> None:
    session.expire_all()
    machine = session.get(Resource, VMID)
    assert machine is not None
    assert machine.login_password_hash == OLD_PASSWORD_HASH
    assert machine.login_password_encrypted is None
    assert machine.ssh_public_key == PLATFORM_KEY
    assert machine.ssh_private_key_encrypted == OLD_PRIVATE_KEY


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """入列替身：照真的寫一筆 TaskRecord；刪除佇列只記下 vmid。"""
    queued: list[str] = []

    def enqueue(
        *,
        session: Session,
        task_type: str,
        user_id: uuid.UUID,
        payload: dict,
        **_kw: Any,
    ) -> TaskRecord:
        record = TaskRecord(task_type=task_type, user_id=user_id, payload=payload)
        session.add(record)
        session.commit()
        session.refresh(record)
        queued.append(task_type)
        return record

    monkeypatch.setattr(reset_service, "enqueue_task_sync", enqueue)
    monkeypatch.setattr(backup_service, "enqueue_task_sync", enqueue)
    monkeypatch.setattr(
        deletion_service,
        "enqueue_processing",
        lambda *, session, req: queued.append(f"delete:{req.vmid}"),
    )
    # 備份儲存、擁有者標記、上限與備份清單都要讀 PVE 設定：這裡只測入列前的互斥
    monkeypatch.setattr(backup_service, "_require_storage", lambda node: "nfs")
    monkeypatch.setattr(
        backup_service, "_require_owner_token", lambda session, vmid: 1_780_000_000
    )
    monkeypatch.setattr(backup_service, "_max_count", lambda session, user: None)
    monkeypatch.setattr(
        backup_service,
        "_require_owned_backup",
        lambda *_a, **_kw: {"volid": "nfs:backup/vzdump-qemu-150.vma.zst"},
    )
    return queued


@pytest.fixture
def power_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    """開機後的防火牆、SSH 設定、自動關機與使用時段檢查都不是這裡要測的。"""
    monkeypatch.setattr(resource_service, "_enforce_start_window", lambda **_kw: None)
    monkeypatch.setattr(
        resource_service.guest_ssh_login, "schedule_after_start", lambda *_a: None
    )
    monkeypatch.setattr(
        resource_service.firewall_service, "ensure_firewall_enabled", lambda *_a: None
    )
    monkeypatch.setattr(
        resource_service.firewall_service, "ensure_platform_ssh_rule", lambda *_a: None
    )
    monkeypatch.setattr(
        resource_service, "_set_auto_stop_for_user_start", lambda **_kw: None
    )


def _boot_spec() -> recurrence_scheduler._BootSpec:
    return recurrence_scheduler._BootSpec(
        request_id=uuid.uuid4(),
        vmid=VMID,
        node=NODE,
        window_end=datetime.now(timezone.utc) + timedelta(hours=1),
        resource_type="qemu",
    )


# ─── gpu_change_guard 本身 ────────────────────────────────────────────────────


def test_lock_minutes_follows_migrate_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GPU_MIGRATE_TIMEOUT_SECONDS", 7200.0)
    assert gpu_change_guard.lock_minutes() == 130
    monkeypatch.setattr(settings, "GPU_MIGRATE_TIMEOUT_SECONDS", 600.0)
    assert gpu_change_guard.lock_minutes() == 30
    # 不足一分鐘的部分無條件進位
    monkeypatch.setattr(settings, "GPU_MIGRATE_TIMEOUT_SECONDS", 3001.0)
    assert gpu_change_guard.lock_minutes() == 61


def test_apply_lock_minutes_depends_on_moving(monkeypatch: pytest.MonkeyPatch) -> None:
    """不搬移的和一般規格調整一樣 30 分鐘；要搬移的跟著搬移上限。"""
    monkeypatch.setattr(settings, "GPU_MIGRATE_TIMEOUT_SECONDS", 7200.0)
    assert gpu_change_guard.apply_lock_minutes(None) == 30
    assert gpu_change_guard.apply_lock_minutes("pve-b") == 130


def test_is_applying_states(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GPU_MIGRATE_TIMEOUT_SECONDS", 7200.0)
    now = datetime.now(timezone.utc)
    moving = {"target_node": "pve-b"}
    cases: dict[int, tuple[dict[str, Any], bool]] = {
        151: ({}, True),  # 剛開始套用
        152: ({"apply_error": "Moving to pve-b failed"}, False),
        153: ({"applied_at": now}, False),
        154: ({**moving, "apply_started_at": now - timedelta(minutes=131)}, False),
        155: ({**moving, "apply_started_at": now - timedelta(minutes=129)}, True),
        156: ({"change_type": SpecChangeType.cpu}, False),
        # 不搬移的：和一般規格調整一樣 30 分鐘
        157: ({"apply_started_at": now - timedelta(minutes=29)}, True),
        158: ({"apply_started_at": now - timedelta(minutes=31)}, False),
        # 要搬移的 31 分鐘後仍在套用中
        159: ({**moving, "apply_started_at": now - timedelta(minutes=31)}, True),
    }
    for vmid, (fields, _expected) in cases.items():
        _gpu_request(session, vmid=vmid, **fields)

    for vmid, (_fields, expected) in cases.items():
        assert gpu_change_guard.is_applying(session, vmid) is expected, vmid
    # 沒有任何申請的機器
    assert gpu_change_guard.is_applying(session, 999) is False


def test_is_applying_ignores_request_of_deleted_machine(session: Session) -> None:
    """舊機器刪掉後 VMID 被新機器拿去：舊申請的 resource_vmid 已是 NULL，
    還在鎖定期內也不擋新機器。"""
    _gpu_request(session, resource_vmid=None)
    assert gpu_change_guard.is_applying(session, VMID) is False
    assert gpu_change_guard.applying_request(session, VMID) is None


def test_ensure_not_applying_raises_conflict(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollbacks: list[str] = []
    real_rollback = session.rollback

    def rollback() -> None:
        rollbacks.append("rollback")
        real_rollback()

    monkeypatch.setattr(session, "rollback", rollback)

    # 沒有套用中：不拋錯，要求 rollback 也不會放掉呼叫端的交易
    gpu_change_guard.ensure_not_applying(session, VMID)
    gpu_change_guard.ensure_not_applying(session, VMID, rollback=True)
    assert rollbacks == []

    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        gpu_change_guard.ensure_not_applying(session, VMID)
    assert exc.value.message == APPLYING
    assert rollbacks == []

    # 在交易鎖裡檢查的呼叫端：先 rollback 放鎖再拋同樣的 409
    with pytest.raises(ConflictError) as exc:
        gpu_change_guard.ensure_not_applying(session, VMID, rollback=True)
    assert exc.value.message == APPLYING
    assert rollbacks == ["rollback"]


# ─── 各入口 ──────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("power_side_effects")
def test_power_control_blocked_while_applying(
    session: Session, owner: User, pve: dict[str, list[Any]]
) -> None:
    _gpu_request(session)
    for action in ("start", "stop", "shutdown", "reboot", "reset"):
        with pytest.raises(ConflictError) as exc:
            resource_service.control(
                session=session,
                vmid=VMID,
                action=action,
                resource_info=INFO,
                user_id=owner.id,
            )
        assert exc.value.message == APPLYING, action
    assert pve["control"] == []


def test_direct_spec_update_blocked_while_applying(
    session: Session, admin: User, pve: dict[str, list[Any]]
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        resource_service.direct_update_spec(
            session=session,
            vmid=VMID,
            resource_info=INFO,
            user_id=admin.id,
            cores=4,
            memory=8192,
            requested_disk=30,
        )
    assert exc.value.message == APPLYING
    assert pve["update_config"] == []
    assert pve["resize_disk"] == []


def test_reset_backup_restore_delete_enqueue_blocked_while_applying(
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    queue: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gpu_request(session)
    # 記下拿鎖、查套用中、放鎖（rollback）的順序；SQLite 下拿鎖本來就是空操作
    events: list[str] = []
    real_lock = reset_service._lock_reset_enqueue
    real_is_applying = gpu_change_guard.is_applying
    real_rollback = session.rollback

    def lock(s: Session, vmid: int) -> None:
        events.append("lock")
        real_lock(s, vmid)

    def is_applying(s: Session, vmid: int) -> bool:
        events.append("check")
        return real_is_applying(s, vmid)

    def rollback() -> None:
        events.append("rollback")
        real_rollback()

    monkeypatch.setattr(reset_service, "_lock_reset_enqueue", lock)
    monkeypatch.setattr(gpu_change_guard, "is_applying", is_applying)
    monkeypatch.setattr(session, "rollback", rollback)

    attempts = {
        "reset": lambda: reset_service.start_reset(
            session, vmid=VMID, resource_info=INFO, user=owner
        ),
        "backup": lambda: backup_service.start_backup(
            session, vmid=VMID, resource_info=INFO, user=owner, description=None
        ),
        "restore": lambda: backup_service.start_restore(
            session,
            vmid=VMID,
            resource_info=INFO,
            user=owner,
            volid="nfs:backup/vzdump-qemu-150.vma.zst",
        ),
        "delete": lambda: deletion_service.request_deletion(
            session=session, user=owner, vmid=VMID
        ),
    }
    # 重置、備份、還原和「開始套用」共用同一把交易鎖：拿到鎖之後才查套用中，
    # 被擋下時先 rollback 放鎖；刪除不拿這把鎖
    expected_events = {
        "reset": ["lock", "check", "rollback"],
        "backup": ["lock", "check", "rollback"],
        "restore": ["lock", "check", "rollback"],
        "delete": ["check"],
    }
    for name, attempt in attempts.items():
        events.clear()
        with pytest.raises(ConflictError) as exc:
            attempt()
        assert exc.value.message == APPLYING, name
        assert events == expected_events[name], name

    session.expire_all()
    assert queue == []
    assert session.exec(select(TaskRecord)).all() == []
    assert session.exec(select(DeletionRequest)).all() == []
    assert pve["control"] == []


def test_request_deletion_blocked_by_operation_lease(
    session: Session,
    owner: User,
    admin: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        deletion_service.machine_trash,
        "move_to_trash",
        lambda **_kwargs: calls.append("trash"),
    )
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            deletion_service.request_deletion(session=session, user=admin, vmid=VMID)
        assert calls == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_resource_delete_blocked_by_operation_lease(
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(resource_service, "proxmox_service", operations)
    monkeypatch.setattr(
        operations, "get_status", lambda *_args: {"status": "stopped"}
    )
    monkeypatch.setattr(
        operations,
        "delete_resource",
        lambda *_args, **_kwargs: calls.append("delete"),
        raising=False,
    )
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            resource_service.delete(
                session=session,
                vmid=VMID,
                resource_info=INFO,
                user_id=owner.id,
            )
        assert calls == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_request_deletion_blocked_while_applying_keeps_machine_out_of_bin(
    session: Session,
    owner: User,
    admin: User,
    pve: dict[str, list[Any]],
    queue: list[str],
) -> None:
    """管理員也不能在搬移途中把機器丟進資源回收桶。"""
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        deletion_service.request_deletion(session=session, user=admin, vmid=VMID)
    assert exc.value.message == APPLYING

    session.expire_all()
    machine = get_with_trashed(session, Resource, VMID)
    assert machine is not None
    assert machine.trashed_at is None
    assert session.get(Resource, VMID) is not None
    assert session.exec(select(DeletionRequest)).all() == []
    assert queue == []
    assert pve["control"] == []


def test_snapshot_rollback_blocked_while_applying(
    session: Session, owner: User, pve: dict[str, list[Any]]
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        snapshot_service.rollback_snapshot(
            session=session,
            vmid=VMID,
            snapname="before-exam",
            resource_info=INFO,
            user_id=owner.id,
        )
    assert exc.value.message == APPLYING
    assert pve["rollback_snapshot"] == []


def test_snapshot_rollback_blocked_by_operation_lease(
    session: Session, owner: User, pve: dict[str, list[Any]]
) -> None:
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            snapshot_service.rollback_snapshot(
                session=session,
                vmid=VMID,
                snapname="before-exam",
                resource_info=INFO,
                user_id=owner.id,
            )
        assert pve["rollback_snapshot"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_scheduled_boot_skipped_while_applying(
    engine: Engine,
    session: Session,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _gpu_request(session)
    monkeypatch.setattr(recurrence_scheduler, "engine", engine)
    stops: list[dict[str, Any]] = []
    monkeypatch.setattr(
        recurrence_scheduler.resource_repo,
        "set_auto_stop",
        lambda **kw: stops.append(kw),
    )

    with caplog.at_level(logging.INFO, logger=recurrence_scheduler.logger.name):
        recurrence_scheduler._boot_one(spec=_boot_spec(), grace=timedelta(minutes=5))

    assert pve["control"] == []
    assert stops == []
    assert f"Skip scheduled boot: GPU change applying vmid={VMID}" in caplog.text


def test_scheduled_boot_rechecks_lease_before_start(
    engine: Engine,
    session: Session,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recurrence_scheduler, "engine", engine)
    with operation_leases.lease(
        session, VMID, "scheduled_boot", owner="old-owner", ttl_seconds=60
    ):
        def find_and_take_over(vmid: int) -> dict[str, Any]:
            operation_leases.release(session, VMID, "scheduled_boot", "old-owner")
            assert operation_leases.acquire(
                session, VMID, "gpu_apply", "new-owner", 60
            )
            return dict(INFO)

        monkeypatch.setattr(
            recurrence_scheduler.proxmox_service, "find_resource", find_and_take_over
        )
        try:
            with pytest.raises(ConflictError):
                recurrence_scheduler._boot_one(
                    spec=_boot_spec(), grace=timedelta(minutes=5)
                )
            assert pve["control"] == []
        finally:
            operation_leases.release(session, VMID, "gpu_apply", "new-owner")


def test_scheduled_boot_runs_when_not_applying(
    engine: Engine,
    session: Session,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 別台機器在套用、這台的調整已經套用完：照常開機
    _gpu_request(session, vmid=VMID + 1)
    _gpu_request(session, applied_at=datetime.now(timezone.utc))
    monkeypatch.setattr(recurrence_scheduler, "engine", engine)
    stops: list[dict[str, Any]] = []
    monkeypatch.setattr(
        recurrence_scheduler.resource_repo,
        "set_auto_stop",
        lambda **kw: stops.append(kw),
    )

    recurrence_scheduler._boot_one(spec=_boot_spec(), grace=timedelta(minutes=5))

    assert pve["control"] == [(NODE, VMID, "start")]
    assert len(stops) == 1


def test_scheduled_boot_skipped_while_operation_lease_is_held(
    engine: Engine,
    session: Session,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert operation_leases.acquire(session, VMID, "snapshot", "lease-holder", 60)
    monkeypatch.setattr(recurrence_scheduler, "engine", engine)
    stops: list[dict[str, Any]] = []
    monkeypatch.setattr(
        recurrence_scheduler.resource_repo,
        "set_auto_stop",
        lambda **kw: stops.append(kw),
    )
    try:
        recurrence_scheduler._boot_one(spec=_boot_spec(), grace=timedelta(minutes=5))
        assert pve["control"] == []
        assert stops == []
    finally:
        operation_leases.release(session, VMID, "snapshot", "lease-holder")


@pytest.mark.usefixtures("power_side_effects")
def test_power_control_allowed_when_not_applying(
    session: Session, owner: User, pve: dict[str, list[Any]]
) -> None:
    now = datetime.now(timezone.utc)
    # 已套用完、已失敗的顯卡調整，以及套用中的 CPU 調整，都不在這項檢查的範圍
    _gpu_request(session, applied_at=now)
    _gpu_request(session, apply_error="Moving to pve-b failed")
    _gpu_request(session, change_type=SpecChangeType.cpu)

    result = resource_service.control(
        session=session,
        vmid=VMID,
        action="start",
        resource_info=INFO,
        user_id=owner.id,
    )

    assert result == {"message": f"Resource {VMID} start"}
    assert pve["control"] == [(NODE, VMID, "start")]


def test_scheduled_boot_propagates_guard_lookup_failure(
    engine: Engine,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """查不到有沒有在套用時不可當成「沒有」照常開機：例外往外拋，由排程記下。"""
    monkeypatch.setattr(recurrence_scheduler, "engine", engine)

    def lookup_failed(_session: Session, _vmid: int) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(gpu_change_guard, "is_applying", lookup_failed)

    with pytest.raises(RuntimeError, match="database unavailable"):
        recurrence_scheduler._boot_one(spec=_boot_spec(), grace=timedelta(minutes=5))

    assert pve["control"] == []


# ─── 機器詳情頁上會寫 PVE 設定或重開機的操作 ─────────────────────────────────


def test_password_reset_blocked_while_applying(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    """執行中的 VM 重設密碼會寫 cipassword 再重開機：等於一次沒經過檢查的電源操作。"""
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        credentials_service.reset_password(
            session=session,
            vmid=VMID,
            resource_info=INFO,
            user_id=owner.id,
            password="Lab-Passw0rd-2026",
        )
    assert exc.value.message == APPLYING
    assert pve["update_config"] == []
    assert pve["control"] == []
    _assert_credentials_untouched(session)


def test_ssh_key_regenerate_blocked_while_applying(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        credentials_service.regenerate_ssh_key(
            session=session, vmid=VMID, resource_info=INFO, user_id=owner.id
        )
    assert exc.value.message == APPLYING
    assert pve["update_config"] == []
    _assert_credentials_untouched(session)


def test_authorized_key_add_blocked_while_applying(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        credentials_service.add_authorized_key(
            session=session,
            vmid=VMID,
            resource_info=INFO,
            user_id=owner.id,
            public_key="ssh-ed25519 AAAAnewkey student@desktop",
        )
    assert exc.value.message == APPLYING
    assert pve["update_config"] == []
    _assert_credentials_untouched(session)


def test_authorized_key_remove_blocked_while_applying(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        credentials_service.remove_authorized_key(
            session=session,
            vmid=VMID,
            resource_info=INFO,
            user_id=owner.id,
            public_key=USER_KEY,
        )
    assert exc.value.message == APPLYING
    assert pve["update_config"] == []
    _assert_credentials_untouched(session)


def test_boot_options_update_blocked_while_applying(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    """改開機順序、掛 ISO 都寫 VM 設定；搬移前掛上本機 ISO 會讓離線搬移失敗。"""
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        settings_service.update_boot_options(
            session=session,
            vmid=VMID,
            resource_info=INFO,
            user_id=owner.id,
            data=BootOptionsUpdate(boot_order=["net0", "scsi0"]),
        )
    assert exc.value.message == APPLYING
    assert pve["update_config"] == []
    assert pve["audit"] == []


def test_snapshot_write_rechecks_lease_before_pve(
    session: Session,
    admin: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with operation_leases.lease(
        session, VMID, "snapshot", owner="old-owner", ttl_seconds=60
    ):
        def take_over_lease(*_args: Any, **_kwargs: Any) -> None:
            operation_leases.release(session, VMID, "snapshot", "old-owner")
            assert operation_leases.acquire(
                session, VMID, "gpu_apply", "new-owner", 60
            )

        monkeypatch.setattr(
            snapshot_service, "require_snapshot_available", take_over_lease
        )
        try:
            with pytest.raises(ConflictError):
                snapshot_service.create_snapshot(
                    session=session,
                    vmid=VMID,
                    snapname="before-exam",
                    description=None,
                    vmstate=False,
                    resource_info=INFO,
                    user=admin,
                )
            assert pve["create_snapshot"] == []
        finally:
            operation_leases.release(session, VMID, "gpu_apply", "new-owner")


def test_snapshot_create_blocked_while_applying(
    session: Session, admin: User, pve: dict[str, list[Any]]
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        snapshot_service.create_snapshot(
            session=session,
            vmid=VMID,
            snapname="before-exam",
            description=None,
            vmstate=False,
            resource_info=INFO,
            user=admin,
        )
    assert exc.value.message == APPLYING
    assert pve["create_snapshot"] == []
    assert pve["audit"] == []


def test_init_snapshot_create_blocked_while_applying(
    session: Session,
    admin: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """補建初始快照（``POST /resources/{vmid}/init-snapshot``）直接建快照，不經
    ``snapshot_service``；建機流程的 ``ensure_init_snapshot`` 是另一支函式，不受影響。"""
    _gpu_request(session)
    # 這台還沒有初始快照：沒被擋的話會走到建立
    monkeypatch.setattr(operations, "list_snapshots", lambda node, vmid, rtype: [])
    with pytest.raises(ConflictError) as exc:
        reset_service.create_init_snapshot(
            session, vmid=VMID, resource_info=INFO, user=admin
        )
    assert exc.value.message == APPLYING
    assert pve["create_snapshot"] == []
    assert pve["audit"] == []


def test_init_snapshot_create_blocked_by_operation_lease(
    session: Session,
    admin: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    monkeypatch.setattr(operations, "list_snapshots", lambda node, vmid, rtype: [])
    try:
        with pytest.raises(ConflictError):
            reset_service.create_init_snapshot(
                session, vmid=VMID, resource_info=INFO, user=admin
            )
        assert pve["create_snapshot"] == []
        assert pve["audit"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_background_reset_blocked_by_operation_lease(
    engine: Engine,
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    monkeypatch.setattr(
        reset_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    monkeypatch.setattr(reset_service, "proxmox_service", operations)
    monkeypatch.setattr(
        operations, "get_status", lambda *_args: {"status": "running"}
    )
    monkeypatch.setattr(reset_service, "_audit_reset", lambda *_args, **_kwargs: None)
    try:
        with pytest.raises(ConflictError):
            reset_service.run_reset_task(
                uuid.uuid4(),
                {
                    "vmid": VMID,
                    "node": NODE,
                    "rtype": "qemu",
                    "user_id": str(owner.id),
                },
            )
        assert pve["control"] == []
        assert pve["rollback_snapshot"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_reset_rechecks_lease_before_rollback(
    engine: Engine,
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        reset_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    monkeypatch.setattr(reset_service, "proxmox_service", operations)
    monkeypatch.setattr(
        operations, "get_status", lambda *_args: {"status": "running"}
    )
    monkeypatch.setattr(reset_service, "_audit_reset", lambda *_args, **_kwargs: None)
    real_control = operations.control

    def control_and_take_over(node: str, vmid: int, rtype: str, action: str, **kwargs: Any) -> None:
        real_control(node, vmid, rtype, action, **kwargs)
        if action == "stop":
            operation_leases.release(session, VMID, "reset", "old-owner")
            assert operation_leases.acquire(
                session, VMID, "gpu_apply", "new-owner", 60
            )

    monkeypatch.setattr(operations, "control", control_and_take_over)
    with operation_leases.lease(
        session, VMID, "reset", owner="old-owner", ttl_seconds=60
    ):
        try:
            with pytest.raises(ConflictError):
                reset_service.run_reset_task(
                    uuid.uuid4(),
                    {
                        "vmid": VMID,
                        "node": NODE,
                        "rtype": "qemu",
                        "user_id": str(owner.id),
                    },
                )
            assert pve["rollback_snapshot"] == []
        finally:
            operation_leases.release(session, VMID, "gpu_apply", "new-owner")


def test_reset_rechecks_lease_before_lxc_key_sync(
    engine: Engine,
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        reset_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    monkeypatch.setattr(reset_service, "proxmox_service", operations)
    monkeypatch.setattr(
        operations, "get_status", lambda *_args: {"status": "running"}
    )
    monkeypatch.setattr(reset_service, "_audit_reset", lambda *_args, **_kwargs: None)
    sync_calls: list[str] = []
    monkeypatch.setattr(
        reset_service,
        "_sync_lxc_platform_key_after_start",
        lambda *_args: sync_calls.append("sync"),
    )
    real_control = operations.control

    def control_and_take_over(
        node: str, vmid: int, rtype: str, action: str, **kwargs: Any
    ) -> None:
        real_control(node, vmid, rtype, action, **kwargs)
        if action == "start":
            operation_leases.release(session, VMID, "reset", "old-owner")
            assert operation_leases.acquire(
                session, VMID, "gpu_apply", "new-owner", 60
            )

    monkeypatch.setattr(operations, "control", control_and_take_over)
    with operation_leases.lease(
        session, VMID, "reset", owner="old-owner", ttl_seconds=60
    ):
        try:
            with pytest.raises(ConflictError):
                reset_service.run_reset_task(
                    uuid.uuid4(),
                    {
                        "vmid": VMID,
                        "node": NODE,
                        "rtype": "lxc",
                        "user_id": str(owner.id),
                    },
                )
            assert sync_calls == []
        finally:
            operation_leases.release(session, VMID, "gpu_apply", "new-owner")


def test_provisioning_init_snapshot_skips_while_lease_is_held(
    engine: Engine,
    session: Session,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    monkeypatch.setattr(
        reset_service, "_open_lease_session", lambda: Session(engine), raising=False
    )
    monkeypatch.setattr(reset_service, "proxmox_service", operations)
    try:
        assert reset_service.ensure_init_snapshot(VMID) is False
        assert pve["create_snapshot"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_snapshot_delete_blocked_while_applying(
    session: Session, admin: User, pve: dict[str, list[Any]]
) -> None:
    _gpu_request(session)
    with pytest.raises(ConflictError) as exc:
        snapshot_service.delete_snapshot(
            session=session,
            vmid=VMID,
            snapname="before-exam",
            resource_info=INFO,
            user=admin,
        )
    assert exc.value.message == APPLYING
    assert pve["delete_snapshot"] == []
    assert pve["audit"] == []


def test_machine_settings_allowed_when_not_applying(
    session: Session,
    owner: User,
    admin: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # update_boot_options 寫完會再讀一次開機選項，讀 ISO 儲存區設定要走替身，
    # 不能真的去查節點歸屬。
    monkeypatch.setattr(
        settings_service,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(iso_storage="local"),
    )
    # 已套用完的顯卡調整與別台機器的套用都不擋這台
    _gpu_request(session, applied_at=datetime.now(timezone.utc))
    _gpu_request(session, vmid=VMID + 1)

    result = credentials_service.reset_password(
        session=session,
        vmid=VMID,
        resource_info=INFO,
        user_id=owner.id,
        password="Lab-Passw0rd-2026",
    )
    assert result.rebooting is True
    assert pve["update_config"] == [(VMID, {"cipassword": "Lab-Passw0rd-2026"})]
    assert pve["control"] == [(NODE, VMID, "reboot")]
    session.expire_all()
    machine = session.get(Resource, VMID)
    assert machine is not None
    assert machine.login_password_hash not in (None, OLD_PASSWORD_HASH)

    settings_service.update_boot_options(
        session=session,
        vmid=VMID,
        resource_info=INFO,
        user_id=owner.id,
        data=BootOptionsUpdate(boot_order=["net0", "scsi0"]),
    )
    assert pve["update_config"][-1] == (VMID, {"boot": "order=net0;scsi0"})

    snapshot_service.create_snapshot(
        session=session,
        vmid=VMID,
        snapname="before-exam",
        description=None,
        vmstate=False,
        resource_info=INFO,
        user=admin,
    )
    assert pve["create_snapshot"] == [(VMID, "before-exam")]
    # 稽核替身真的記得到：擋下的那幾支斷言它是空的才有意義
    assert pve["audit"] == ["credential_update", "config_update", "snapshot_create"]


# ─── 轉移擁有者：會作廢這台處理中的申請，套用中的那張也算在內 ─────────────────


def test_transfer_ownership_blocked_by_operation_lease(
    session: Session,
    owner: User,
    admin: User,
    pve: dict[str, list[Any]],
) -> None:
    _user(session, "classmate@example.com", UserRole.student)
    assert operation_leases.acquire(session, VMID, "gpu_apply", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            sharing_service.transfer_ownership(
                session=session,
                vmid=VMID,
                actor=admin,
                email="classmate@example.com",
                keep_access=False,
                resource_info=INFO,
            )
        session.expire_all()
        machine = session.get(Resource, VMID)
        assert machine is not None
        assert machine.user_id == owner.id
        assert pve["audit"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "lease-holder")


def test_transfer_ownership_blocked_while_applying(
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
) -> None:
    """轉移會把這台「處理中」的規格調整全部作廢；套用中的顯卡調整被作廢後
    ``is_applying`` 就回 False，機器還在搬移時互斥會失效。"""
    request = _gpu_request(session)
    _user(session, "classmate@example.com", UserRole.student)
    with pytest.raises(ConflictError) as exc:
        sharing_service.transfer_ownership(
            session=session,
            vmid=VMID,
            actor=owner,
            email="classmate@example.com",
            keep_access=True,
            resource_info=INFO,
        )
    assert exc.value.message == APPLYING

    session.expire_all()
    machine = session.get(Resource, VMID)
    assert machine is not None
    assert machine.user_id == owner.id
    reloaded = session.get(SpecChangeRequest, request.id)
    assert reloaded is not None
    assert reloaded.status == SpecChangeRequestStatus.approved
    assert gpu_change_guard.is_applying(session, VMID) is True
    assert pve["audit"] == []


def test_transfer_ownership_allowed_when_not_applying(
    session: Session,
    owner: User,
    admin: User,
    pve: dict[str, list[Any]],
) -> None:
    # 這台的顯卡調整已經套用完、別台正在套用：照常轉移（管理員代為轉移，不查配額）
    _gpu_request(session, applied_at=datetime.now(timezone.utc))
    _gpu_request(session, vmid=VMID + 1)
    target = _user(session, "classmate@example.com", UserRole.student)

    result = sharing_service.transfer_ownership(
        session=session,
        vmid=VMID,
        actor=admin,
        email="classmate@example.com",
        keep_access=False,
        resource_info=INFO,
    )

    assert result.new_owner_id == target.id
    session.expire_all()
    machine = session.get(Resource, VMID)
    assert machine is not None
    assert machine.user_id == target.id
    assert pve["audit"] == ["resource_transfer"]


def test_recycle_bin_keep_stopped_is_blocked_by_operation_lease(
    engine: Engine,
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.trashed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    resource.trashed_by_id = owner.id
    session.add(resource)
    session.commit()
    monkeypatch.setattr(machine_trash, "engine", engine)
    monkeypatch.setattr(
        machine_trash.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: {
            VMID: {"node": NODE, "type": "qemu", "status": "running"}
        },
    )
    assert operation_leases.acquire(session, VMID, "snapshot", "lease-holder", 60)
    try:
        machine_trash.keep_trashed_machines_stopped()
        assert pve["control"] == []
    finally:
        operation_leases.release(session, VMID, "snapshot", "lease-holder")


def test_direct_spec_rechecks_lease_before_pve_write(
    session: Session,
    admin: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def take_over(**_kwargs: Any) -> None:
        owner = operation_leases.current_owner()
        assert owner is not None
        operation_leases.release(session, VMID, "spec_direct_update", owner)
        assert operation_leases.acquire(session, VMID, "gpu_apply", "new-owner", 60)

    monkeypatch.setattr(
        resource_service.spec_request_repo,
        "get_open_spec_change_request_by_vmid",
        take_over,
    )
    try:
        with pytest.raises(ConflictError):
            resource_service.direct_update_spec(
                session=session,
                vmid=VMID,
                resource_info=INFO,
                user_id=admin.id,
                cores=4,
            )
        assert pve["update_config"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "new-owner")


def test_boot_options_recheck_lease_before_pve_write(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_read = settings_service.read_config

    def read_and_take_over(resource_info: dict[str, Any], vmid: int, rtype: str):
        config = original_read(resource_info, vmid, rtype)
        current = operation_leases.current_owner()
        assert current is not None
        operation_leases.release(session, VMID, "boot_options", current)
        assert operation_leases.acquire(session, VMID, "gpu_apply", "new-owner", 60)
        return config

    monkeypatch.setattr(settings_service, "read_config", read_and_take_over)
    try:
        with pytest.raises(ConflictError):
            settings_service.update_boot_options(
                session=session,
                vmid=VMID,
                resource_info=INFO,
                user_id=owner.id,
                data=BootOptionsUpdate(boot_order=["net0", "scsi0"]),
            )
        assert pve["update_config"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "new-owner")


def test_credential_rechecks_lease_before_pve_write(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_get = credentials_service._get_db_resource

    def get_and_take_over(session_arg: Session, vmid: int):
        db_resource = original_get(session_arg, vmid)
        current = operation_leases.current_owner()
        assert current is not None
        operation_leases.release(session, VMID, "credential_reset_password", current)
        assert operation_leases.acquire(session, VMID, "gpu_apply", "new-owner", 60)
        return db_resource

    monkeypatch.setattr(credentials_service, "_get_db_resource", get_and_take_over)
    try:
        with pytest.raises(ConflictError):
            credentials_service.reset_password(
                session=session,
                vmid=VMID,
                resource_info=INFO,
                user_id=owner.id,
                password="Lab-Passw0rd-2026",
            )
        assert pve["update_config"] == []
        assert pve["control"] == []
    finally:
        operation_leases.release(session, VMID, "gpu_apply", "new-owner")


# ─── Final review I-01: every existing PVE writer uses the operation lease ───


def test_power_and_batch_are_rejected_while_operation_lease_is_held(
    session: Session,
    owner: User,
    pve: dict[str, list[Any]],
    power_side_effects: None,
) -> None:
    assert operation_leases.acquire(session, VMID, "snapshot", "lease-holder", 60)
    try:
        for action in ("start", "stop", "reboot", "shutdown", "reset"):
            with pytest.raises(ConflictError):
                resource_service.control(
                    session=session,
                    vmid=VMID,
                    action=action,
                    resource_info=INFO,
                    user_id=owner.id,
                )
        batch = resource_service.batch_action(
            session=session, vmids=[VMID], action="start", user=owner
        )
        assert batch.failed == 1
        assert pve["control"] == []
    finally:
        operation_leases.release(session, VMID, "snapshot", "lease-holder")


def test_direct_spec_is_rejected_while_operation_lease_is_held(
    session: Session,
    admin: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    assert operation_leases.acquire(session, VMID, "reset", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            resource_service.direct_update_spec(
                session=session,
                vmid=VMID,
                resource_info=INFO,
                user_id=admin.id,
                cores=4,
            )
        assert pve["update_config"] == []
        assert pve["resize_disk"] == []
    finally:
        operation_leases.release(session, VMID, "reset", "lease-holder")


def test_boot_options_are_rejected_while_operation_lease_is_held(
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    assert operation_leases.acquire(session, VMID, "backup", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            settings_service.update_boot_options(
                session=session,
                vmid=VMID,
                resource_info=INFO,
                user_id=owner.id,
                data=BootOptionsUpdate(boot_order=["net0", "scsi0"]),
            )
        assert pve["update_config"] == []
    finally:
        operation_leases.release(session, VMID, "backup", "lease-holder")


@pytest.mark.parametrize("credential_operation", ["reset", "regenerate", "add", "remove"])
def test_credential_writers_are_rejected_while_operation_lease_is_held(
    credential_operation: str,
    session: Session,
    owner: User,
    guest: dict[str, Any],
    pve: dict[str, list[Any]],
) -> None:
    assert operation_leases.acquire(session, VMID, "restore", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            if credential_operation == "reset":
                credentials_service.reset_password(
                    session=session,
                    vmid=VMID,
                    resource_info=INFO,
                    user_id=owner.id,
                    password="Lab-Passw0rd-2026",
                )
            elif credential_operation == "regenerate":
                credentials_service.regenerate_ssh_key(
                    session=session,
                    vmid=VMID,
                    resource_info=INFO,
                    user_id=owner.id,
                )
            elif credential_operation == "add":
                credentials_service.add_authorized_key(
                    session=session,
                    vmid=VMID,
                    resource_info=INFO,
                    user_id=owner.id,
                    public_key="ssh-ed25519 AAAAnewkey student@desktop",
                )
            else:
                credentials_service.remove_authorized_key(
                    session=session,
                    vmid=VMID,
                    resource_info=INFO,
                    user_id=owner.id,
                    public_key=USER_KEY,
                )
        assert pve["update_config"] == []
        assert pve["control"] == []
    finally:
        operation_leases.release(session, VMID, "restore", "lease-holder")
