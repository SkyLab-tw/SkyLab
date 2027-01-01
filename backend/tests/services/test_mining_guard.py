"""因疑似挖礦被暫停的機器，管理員判定之前只有管理員能開起來（``mining_guard``＋各入口）。

資料庫是記憶體 SQLite，事件、機器與申請單都是真的資料列；PVE 是一台有電源狀態的替身
（``FakeMachine``），測的是操作之後機器有沒有真的在執行，不是函式有沒有被呼叫。
conftest 預設把 ``mining_guard.hold_status`` 換成「沒有事件」，這裡換回原函式。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from proxmoxer.core import ResourceException
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401  (create_all 要看得到全部的表)
from app.core.i18n import t, translate
from app.exceptions import ConflictError, ProxmoxError, PveTaskFailedError
from app.infrastructure.proxmox import guest
from app.models import (
    AuditLog,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    MiningIncident,
    MiningIncidentStatus,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TeachingClass,
    TeachingClassStatus,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.schemas.template import VMTemplateCreate
from app.services.network import snapshot_service
from app.services.resource import backup_service, reset_service, resource_service
from app.services.scheduling import coordinator, recurrence_scheduler
from app.services.security import mining_guard, mining_service
from app.services.template import template_service
from app.services.vm import spec_change_service

# conftest 的 autouse fixture 會換掉它：在匯入時先留住原函式
_REAL_HOLD_STATUS = mining_guard.hold_status

VMID = 150
NODE = "pve-a"
HOSTNAME = "student-machine"
CREATED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DETECTED = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
PENDING = t("mining.machine_held_pending_review")
BANNED = t("mining.machine_held_banned")


class FakeMachine:
    """PVE 上的一台機器：電源動作、快照回滾與還原都會改到 ``power``。

    ``paused`` 的 VM 在 PVE 的 ``status`` 仍是 ``running``（行程還在），所以照
    ``status`` 判斷「原本有沒有在跑」的流程會把它當成在跑；分得出來的是
    ``qmpstatus``（容器沒有這個欄位）。暫停中的 VM 不接受 ``shutdown`` 與
    ``reboot``；``reset`` 只重置虛擬硬體，不會讓它恢復執行（qemu-server 的
    ``vm_shutdown``、``vm_reboot`` 端點與 ``vm_reset``）。

    ``control_error``：電源動作做完之後才拋的例外（等任務時逾時、斷線）；
    ``ignores_control`` 為真時那個動作其實沒有做到。
    """

    def __init__(self) -> None:
        self.name = HOSTNAME
        self.type = "qemu"
        self.power = "running"
        self.snapshot_has_memory = False
        self.disk = "current"
        self.config: dict[str, Any] = {}
        self.protected = False
        self.control_error: Exception | None = None
        self.ignores_control = False
        # 還被上一個任務鎖著：設定寫不進去
        self.config_locked = False

    @property
    def info(self) -> dict[str, Any]:
        return {
            "vmid": VMID,
            "name": self.name,
            "node": NODE,
            "type": self.type,
            "status": self._status(),
        }

    def _status(self) -> str:
        return "stopped" if self.power == "stopped" else "running"

    def get_status(self, _node: str, _vmid: int, _rtype: str) -> dict[str, Any]:
        if self.type == "lxc":
            return {"status": self._status()}
        return {"status": self._status(), "qmpstatus": self.power}

    @contextmanager
    def task_wait_ceiling(self, _seconds: float):
        # 替身的 control 不等 PVE 任務，等待上限只是穿過
        yield

    def control(
        self, node: str, vmid: int, rtype: str, action: str, **_kw: Any
    ) -> bool:
        """和 ``operations.control`` 一樣：任務確認之後才對齊 ``onboot``，回傳對齊的結果。"""
        if not self.ignores_control:
            self._perform(node, vmid, rtype, action)
        if self.control_error is not None:
            raise self.control_error
        return self.sync_onboot(node, vmid, rtype, action)

    def _perform(self, _node: str, _vmid: int, rtype: str, action: str) -> None:
        if action == "suspend":
            assert rtype == "qemu" and self.power == "running"
            self.power = "paused"
        elif action == "resume":
            assert self.power == "paused"
            self.power = "running"
        elif action == "start":
            assert self.power == "stopped", f"{VMID} already running"
            self.power = "running"
        elif action == "stop":
            self.power = "stopped"
        elif action == "shutdown":
            if self.power == "paused":
                raise ProxmoxError("VM is paused - cannot shutdown")
            self.power = "stopped"
        elif action in ("reboot", "reset"):
            assert self.power != "stopped", f"{VMID} not running"
            if action == "reboot" and self.power == "paused":
                raise ProxmoxError("VM is paused - cannot shutdown")
        else:
            raise AssertionError(action)

    def rollback_snapshot(self, *_args: Any) -> str:
        self.disk = "snapshot"
        self.power = "running" if self.snapshot_has_memory else "stopped"
        return "UPID:rollback"

    def restore_backup(self, *_args: Any, **_kw: Any) -> None:
        assert self.power == "stopped"
        self.disk = "backup"

    def create_snapshot(self, *_args: Any, **_kw: Any) -> str:
        return "UPID:snapshot"

    def delete_snapshot(self, *_args: Any, **_kw: Any) -> str:
        return "UPID:delsnapshot"

    def list_snapshots(self, *_args: Any) -> list[dict[str, Any]]:
        return [{"name": reset_service.INIT_SNAPSHOT_NAME}]

    def get_config(self, *_args: Any, **_kw: Any) -> dict[str, Any]:
        return {"rootfs": "local-lvm:vm-150-disk-0,size=8G", "unprivileged": 1}

    def update_config(self, _node: str, _vmid: int, _rtype: str, **params: Any) -> None:
        self.config.update(params)

    def sync_onboot(self, node: str, vmid: int, rtype: str, action: str) -> bool:
        """和 ``operations.sync_onboot`` 一樣：停住機器的動作把 ``onboot`` 設成 0。

        寫不進去不拋例外，回傳 False。
        """
        if action in ("stop", "shutdown", "suspend"):
            if self.config_locked:
                return False
            self.update_config(node, vmid, rtype, onboot=0)
        return True

    def protect_template_guest(self, *_args: Any) -> None:
        self.protected = True

    def find_resource(self, _vmid: int, **_kw: Any) -> dict[str, Any]:
        return self.info

    def list_all_resources(self, **_kw: Any) -> list[dict[str, Any]]:
        return [self.info]

    def platform_template_vmids(self, **_kw: Any) -> set[int]:
        return set()


@pytest.fixture(autouse=True)
def _real_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mining_guard, "hold_status", _REAL_HOLD_STATUS)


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


def _user(session: Session, name: str, role: UserRole) -> User:
    user = User(email=f"{name}@example.com", hashed_password="x", role=role)
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


@pytest.fixture
def owner(session: Session) -> User:
    """機器的擁有者（學生）。"""
    user = _user(session, "owner", UserRole.student)
    session.add(
        Resource(vmid=VMID, user_id=user.id, environment_type="lab", created_at=CREATED)
    )
    session.commit()
    return user


@pytest.fixture
def admin(session: Session) -> User:
    return _user(session, "admin", UserRole.admin)


@pytest.fixture
def machine(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> FakeMachine:
    fake = FakeMachine()
    for module in (
        backup_service,
        coordinator,
        coordinator.scheduling_support,
        mining_service,
        recurrence_scheduler,
        reset_service,
        resource_service,
        snapshot_service,
        spec_change_service,
    ):
        monkeypatch.setattr(module, "proxmox_service", fake)
    monkeypatch.setattr(template_service, "proxmox_ops", fake)
    monkeypatch.setattr(
        coordinator.scheduling_support, "find_resource_strict", fake.find_resource
    )
    for module in (backup_service, reset_service):
        monkeypatch.setattr(module, "_open_lease_session", lambda: Session(engine))
        monkeypatch.setattr(module, "require_snapshot_available", _noop, raising=False)
    monkeypatch.setattr(snapshot_service, "require_snapshot_available", _noop)
    for module in (coordinator, mining_service, recurrence_scheduler, template_service):
        monkeypatch.setattr(module, "engine", engine)
    monkeypatch.setattr(spec_change_service, "_open_session", lambda: Session(engine))
    monkeypatch.setattr(spec_change_service, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(mining_service, "HALT_CHECK_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(template_service, "report_progress", _noop)
    # 收回網路資源要連 Gateway，不是這裡要測的
    monkeypatch.setattr(template_service, "_withdraw_published_routes", _noop)
    # 開機之後的收尾（防火牆、SSH、金鑰、自動關機）不是這裡要測的
    monkeypatch.setattr(resource_service.guest_ssh_login, "schedule_after_start", _noop)
    monkeypatch.setattr(resource_service, "ensure_lxc_platform_key", _noop)
    monkeypatch.setattr(resource_service, "ensure_lxc_login_password", _noop)
    monkeypatch.setattr(
        resource_service.firewall_service, "ensure_firewall_enabled", _noop
    )
    monkeypatch.setattr(
        resource_service.firewall_service, "ensure_platform_ssh_rule", _noop
    )
    monkeypatch.setattr(resource_service, "_set_auto_stop_for_user_start", _noop)
    monkeypatch.setattr(reset_service, "_sync_lxc_platform_key_after_start", _noop)
    monkeypatch.setattr(reset_service, "_audit_reset", _noop)
    monkeypatch.setattr(backup_service, "_audit_task", _noop)
    # 備份儲存與擁有者標記要讀 PVE 設定
    monkeypatch.setattr(backup_service, "_require_storage", lambda _node: "nfs")
    monkeypatch.setattr(backup_service, "_require_owner_token", lambda *_a: 1)
    monkeypatch.setattr(
        backup_service, "_require_owned_backup", lambda *_a: {"volid": "nfs:b.vma"}
    )
    return fake


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


def _incident(
    session: Session,
    status: MiningIncidentStatus = MiningIncidentStatus.suspended,
    *,
    detected_at: datetime = DETECTED,
    vmid: int = VMID,
    user_id: uuid.UUID | None = None,
    resource_type: str = "qemu",
) -> MiningIncident:
    incident = MiningIncident(
        vmid=vmid,
        user_id=user_id or uuid.uuid4(),
        node=NODE,
        resource_type=resource_type,
        avg_cpu=97.5,
        window_hours=6,
        status=status,
        detected_at=detected_at,
    )
    session.add(incident)
    session.commit()
    session.refresh(incident)
    return incident


def _detect_and_suspend(session: Session, machine: FakeMachine) -> MiningIncident:
    """跑真的處置流程：存證、暫停、記成 suspended。"""
    resource = session.get(Resource, VMID)
    assert resource is not None
    incident = _incident(
        session,
        MiningIncidentStatus.detected,
        user_id=resource.user_id,
        resource_type=machine.type,
    )
    config = SimpleNamespace(mining_auto_suspend=True, mining_cpu_threshold_percent=90)
    mining_service.respond_to_incident(
        session, incident, resource, config, now=DETECTED
    )
    session.commit()
    return incident


def _power(session: Session, machine: FakeMachine, action: str, user: User) -> None:
    resource_service.control(
        session=session,
        vmid=VMID,
        action=action,
        resource_info=machine.info,
        user_id=user.id,
    )


@pytest.fixture
def quiet_mining(monkeypatch: pytest.MonkeyPatch) -> None:
    """處置流程的警告與通知信不是這裡要測的。"""
    monkeypatch.setattr(mining_service, "_create_alert_event", _noop)
    monkeypatch.setattr(mining_service, "_notify_incident", _noop)


# ─── 規則 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "held"),
    [
        (MiningIncidentStatus.detected, None),
        (MiningIncidentStatus.suspended, MiningIncidentStatus.suspended),
        (MiningIncidentStatus.banned, MiningIncidentStatus.banned),
        (MiningIncidentStatus.dismissed, None),
    ],
)
@pytest.mark.usefixtures("owner")
def test_hold_follows_incident_status(
    session: Session, status: MiningIncidentStatus, held: MiningIncidentStatus | None
) -> None:
    assert mining_guard.hold_status(session, VMID) is None
    _incident(session, status)
    assert mining_guard.hold_status(session, VMID) is held
    assert mining_guard.is_held(session, VMID) is (held is not None)
    assert mining_guard.hold_status(session, VMID + 1) is None


@pytest.mark.usefixtures("owner")
def test_later_decision_replaces_earlier_ban(session: Session) -> None:
    """管理員把停權的機器開起來之後又被偵測到：判定誤判就放行，還沒判定不放行。"""
    _incident(session, MiningIncidentStatus.banned)
    later = _incident(
        session,
        MiningIncidentStatus.detected,
        detected_at=DETECTED + timedelta(days=1),
    )
    assert mining_guard.hold_status(session, VMID) is MiningIncidentStatus.banned
    later.status = MiningIncidentStatus.dismissed
    session.add(later)
    session.commit()
    assert mining_guard.hold_status(session, VMID) is None


@pytest.mark.parametrize(
    "status", [MiningIncidentStatus.suspended, MiningIncidentStatus.banned]
)
@pytest.mark.usefixtures("owner")
def test_incident_of_previous_machine_with_same_vmid_does_not_count(
    session: Session, status: MiningIncidentStatus
) -> None:
    """PVE 重用 VMID：前一台機器的事件不能擋住新機器的主人。"""
    _incident(session, status, detected_at=CREATED - timedelta(days=30))
    assert mining_guard.hold_status(session, VMID) is None


@pytest.mark.usefixtures("owner")
def test_machine_in_recycle_bin_is_still_held(session: Session) -> None:
    """移到回收桶再還原不能洗掉：機器還是同一台。"""
    _incident(session)
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.trashed_at = datetime.now(UTC)
    session.add(resource)
    session.commit()
    session.expunge_all()
    assert mining_guard.is_held(session, VMID)


@pytest.mark.usefixtures("owner")
def test_exemption_releases_a_ban_but_not_a_pending_review(session: Session) -> None:
    incident = _incident(session)
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.mining_exempt = True
    session.add(resource)
    session.commit()
    assert mining_guard.is_held(session, VMID)
    incident.status = MiningIncidentStatus.banned
    session.add(incident)
    session.commit()
    assert not mining_guard.is_held(session, VMID)


@pytest.mark.usefixtures("owner")
def test_hold_reads_the_database_not_an_already_loaded_incident(
    engine: Engine,
) -> None:
    """同一個 session 先載入過事件，之後別的行程把它改成 suspended：要讀到新狀態。"""
    with Session(engine) as session:
        incident = _incident(session, MiningIncidentStatus.detected)
        assert incident.status is MiningIncidentStatus.detected
        with Session(engine) as other:
            row = other.get(MiningIncident, incident.id)
            assert row is not None
            row.status = MiningIncidentStatus.suspended
            other.add(row)
            other.commit()
        assert mining_guard.is_held(session, VMID)


def test_only_admins_pass_and_the_system_never_does(
    session: Session, owner: User, admin: User
) -> None:
    teacher = _user(session, "teacher", UserRole.teacher)
    for actor_id in (owner.id, teacher.id, None):
        mining_guard.ensure_start_allowed(session, VMID, actor_id=actor_id)
    _incident(session)
    for actor_id in (owner.id, teacher.id, uuid.uuid4(), None):
        with pytest.raises(ConflictError) as exc:
            mining_guard.ensure_start_allowed(session, VMID, actor_id=actor_id)
        assert exc.value.message == PENDING
    mining_guard.ensure_start_allowed(session, VMID, actor_id=admin.id)


def test_messages_exist_in_every_language() -> None:
    for key in (
        "mining.machine_held_pending_review",
        "mining.machine_held_banned",
        "mining.restore_blocked_open_incident",
    ):
        texts = {translate(key, lang) for lang in ("zh-TW", "en", "ja")}
        assert len(texts) == 3
        assert key not in texts


# ─── 從偵測到擁有者自己開機 ───────────────────────────────


@pytest.mark.usefixtures("quiet_mining")
def test_owner_cannot_restart_a_suspended_lxc_until_dismissed(
    session: Session, owner: User, admin: User, machine: FakeMachine
) -> None:
    machine.type = "lxc"
    incident = _detect_and_suspend(session, machine)
    assert machine.power == "stopped"

    with pytest.raises(ConflictError) as exc:
        _power(session, machine, "start", owner)
    assert exc.value.message == PENDING
    assert machine.power == "stopped"

    mining_service.dismiss_incident(
        session=session, incident_id=incident.id, admin=admin, exempt=False, note=None
    )
    assert machine.power == "running"
    _power(session, machine, "stop", owner)
    _power(session, machine, "start", owner)
    assert machine.power == "running"


@pytest.mark.usefixtures("quiet_mining")
def test_owner_cannot_stop_then_start_a_suspended_vm(
    session: Session, owner: User, admin: User, machine: FakeMachine
) -> None:
    incident = _detect_and_suspend(session, machine)
    assert machine.power == "paused"

    for action in ("reboot", "reset"):
        with pytest.raises(ConflictError):
            _power(session, machine, action, owner)
        assert machine.power == "paused"
    # 停止不會讓它恢復執行，照舊可以；停了之後一樣開不起來
    _power(session, machine, "stop", owner)
    with pytest.raises(ConflictError):
        _power(session, machine, "start", owner)
    assert machine.power == "stopped"

    # 判定停權之後維持擋下，訊息換成已判定
    mining_service.ban_incident(session=session, incident_id=incident.id, admin=admin)
    with pytest.raises(ConflictError) as exc:
        _power(session, machine, "start", owner)
    assert exc.value.message == BANNED
    assert machine.power == "stopped"


def test_batch_start_reports_the_reason(
    session: Session, owner: User, machine: FakeMachine
) -> None:
    machine.power = "stopped"
    _incident(session)
    result = resource_service.batch_action(
        session=session, vmids=[VMID], action="start", user=owner
    )
    assert (result.succeeded, result.failed) == (0, 1)
    assert result.results[0].message == PENDING
    assert machine.power == "stopped"


@pytest.mark.usefixtures("owner")
def test_admin_can_still_start_a_suspended_machine(
    session: Session, admin: User, machine: FakeMachine
) -> None:
    machine.power = "stopped"
    _incident(session)
    _power(session, machine, "start", admin)
    assert machine.power == "running"


def test_detected_only_machine_is_not_blocked(
    session: Session, owner: User, machine: FakeMachine
) -> None:
    """課程機、顯卡機與沒開自動暫停的事件停在 detected，機器沒被平台停過。"""
    machine.power = "stopped"
    _incident(session, MiningIncidentStatus.detected)
    _power(session, machine, "start", owner)
    assert machine.power == "running"


def test_suspension_is_recorded_even_if_notifying_fails(
    session: Session,
    owner: User,
    machine: FakeMachine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """通知途中出錯會回滾：暫停已經寫進資料庫，擁有者仍然開不了機。"""
    machine.type = "lxc"
    monkeypatch.setattr(mining_service, "_create_alert_event", _noop)

    def fail(db: Session, *_args: Any, **_kw: Any) -> None:
        db.rollback()
        raise RuntimeError("database went away while loading recipients")

    monkeypatch.setattr(mining_service, "_notify_incident", fail)
    with pytest.raises(RuntimeError):
        _detect_and_suspend(session, machine)
    session.expire_all()

    incident = session.exec(select(MiningIncident)).one()
    assert incident.status is MiningIncidentStatus.suspended
    with pytest.raises(ConflictError):
        _power(session, machine, "start", owner)
    assert machine.power == "stopped"


# ─── 重置、快照回滾、備份還原 ─────────────────────────────────────────────────


def _reset_payload(user: User, machine: FakeMachine) -> dict[str, Any]:
    return {
        "vmid": VMID,
        "node": NODE,
        "rtype": machine.type,
        "user_id": str(user.id),
    }


def _request_reset(session: Session, machine: FakeMachine, user: User) -> None:
    reset_service.start_reset(session, vmid=VMID, resource_info=machine.info, user=user)


def _request_restore(session: Session, machine: FakeMachine, user: User) -> None:
    backup_service.start_restore(
        session,
        vmid=VMID,
        resource_info=machine.info,
        user=user,
        volid="nfs:b.vma",
    )


def _rollback(session: Session, machine: FakeMachine, user: User) -> None:
    snapshot_service.rollback_snapshot(
        session=session,
        vmid=VMID,
        snapname="with-memory",
        resource_info=machine.info,
        user_id=user.id,
    )


def _run_queued_reset(_s: Session, machine: FakeMachine, user: User) -> None:
    reset_service.run_reset_task(uuid.uuid4(), _reset_payload(user, machine))


def _run_queued_restore(_s: Session, machine: FakeMachine, user: User) -> None:
    payload = {**_reset_payload(user, machine), "volid": "nfs:b.vma"}
    backup_service.run_restore_task(uuid.uuid4(), payload)


@pytest.mark.parametrize(
    "operation",
    [
        _request_reset,
        _request_restore,
        _rollback,
        # 入列之後機器才被暫停：任務執行時要再擋一次
        _run_queued_reset,
        _run_queued_restore,
    ],
)
def test_paused_vm_is_not_brought_back_by_rewriting_it(
    session: Session,
    owner: User,
    machine: FakeMachine,
    operation: Callable[[Session, FakeMachine, User], None],
) -> None:
    machine.power = "paused"
    machine.snapshot_has_memory = True
    _incident(session)
    with pytest.raises(ConflictError) as exc:
        operation(session, machine, owner)
    assert exc.value.message == PENDING
    assert machine.power == "paused"
    assert machine.disk == "current"
    assert session.exec(select(TaskRecord)).all() == []


@pytest.mark.parametrize("operation", [_request_restore, _run_queued_restore])
def test_detected_incident_blocks_owner_restore(
    session: Session,
    owner: User,
    machine: FakeMachine,
    operation: Callable[[Session, FakeMachine, User], None],
) -> None:
    """停在 detected 的事件沒有暫停機器，但還原會清掉存證快照：擁有者要擋下。"""
    _incident(session, MiningIncidentStatus.detected)
    with pytest.raises(ConflictError) as exc:
        operation(session, machine, owner)
    assert exc.value.message == t("mining.restore_blocked_open_incident")
    assert machine.disk == "current"
    assert session.exec(select(TaskRecord)).all() == []


def _stub_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    """入列只寫 TaskRecord，不真的送背景執行器。"""

    def enqueue(
        *,
        session: Session,
        task_type: str,
        user_id: uuid.UUID,
        payload: dict[str, Any],
        **_kw: Any,
    ) -> TaskRecord:
        record = TaskRecord(task_type=task_type, user_id=user_id, payload=payload)
        session.add(record)
        session.commit()
        session.refresh(record)
        return record

    monkeypatch.setattr(backup_service, "enqueue_task_sync", enqueue)


def test_admin_can_restore_a_detected_machine(
    session: Session,
    owner: User,
    admin: User,
    machine: FakeMachine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_enqueue(monkeypatch)
    _incident(session, MiningIncidentStatus.detected)
    _request_restore(session, machine, admin)
    _run_queued_restore(session, machine, admin)
    assert machine.disk != "current"


def test_owner_can_restore_after_detected_incident_is_dismissed(
    session: Session, owner: User, machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_enqueue(monkeypatch)
    incident = _incident(session, MiningIncidentStatus.detected)
    incident.status = MiningIncidentStatus.dismissed
    session.add(incident)
    session.commit()
    _request_restore(session, machine, owner)
    _run_queued_restore(session, machine, owner)
    assert machine.disk != "current"


@pytest.mark.parametrize(
    "operation", [_rollback, _run_queued_reset, _run_queued_restore]
)
@pytest.mark.usefixtures("owner")
def test_admin_can_still_rewrite_a_paused_vm(
    session: Session,
    admin: User,
    machine: FakeMachine,
    operation: Callable[[Session, FakeMachine, User], None],
) -> None:
    machine.power = "paused"
    machine.snapshot_has_memory = operation is _rollback
    _incident(session)
    operation(session, machine, admin)
    assert machine.disk != "current"
    assert machine.power == "running"


def test_workers_do_not_hold_a_transaction_while_pve_works(
    session: Session, owner: User, engine: Engine, machine: FakeMachine
) -> None:
    """檢查用的讀取交易要在等 PVE 之前結束，不能佔住連線到還原完成。"""
    opened: list[Session] = []

    def open_session() -> Session:
        opened.append(Session(engine))
        return opened[-1]

    during: list[bool] = []
    real_status = machine.get_status

    def get_status(*args: Any) -> dict[str, Any]:
        during.append(opened[-1].in_transaction())
        return real_status(*args)

    machine.get_status = get_status  # type: ignore[method-assign]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(reset_service, "_open_lease_session", open_session)
        patch.setattr(backup_service, "_open_lease_session", open_session)
        _run_queued_reset(session, machine, owner)
        _run_queued_restore(session, machine, owner)
    assert during == [False, False]


# ─── 申請單的自動開機 ─────────────────────────────────────────────────────────


def _request(session: Session, owner: User, **fields: Any) -> VMRequest:
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "user_id": owner.id,
        "reason": "test",
        "resource_type": "lxc",
        "hostname": HOSTNAME,
        "cores": 1,
        "memory": 1024,
        "status": VMRequestStatus.approved,
        "vmid": VMID,
        "provisioning_status": VMProvisioningStatus.pending,
        "start_at": now - timedelta(hours=1),
        "end_at": now + timedelta(days=30),
        "created_at": now,
    }
    values.update(fields)
    request = VMRequest(**values)
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


@pytest.mark.parametrize(
    "fields",
    [
        {},  # 使用者按了重試
        {
            "provisioning_status": VMProvisioningStatus.completed,
            "resource_warning": coordinator.GPU_WAIT_WARNING,
        },
    ],
)
def test_retry_does_not_start_a_suspended_machine(
    session: Session, owner: User, machine: FakeMachine, fields: dict[str, Any]
) -> None:
    machine.type = "lxc"
    machine.power = "stopped"
    _incident(session)
    request = _request(session, owner, **fields)

    # 按重試之後 worker 走的路徑，與排程每分鐘走的路徑
    assert coordinator.process_single_request_start(request.id) is False
    assert coordinator.process_due_request_starts() == 0
    assert machine.power == "stopped"

    # 不再欠一次開機，也沒有標成失敗：不會一直顯示建立中，時段結束照樣有人管
    session.refresh(request)
    assert request.provisioning_status is VMProvisioningStatus.completed
    assert request.provisioning_error is None
    assert request.resource_warning is None
    assert request.vmid == VMID


def test_retry_still_starts_a_machine_that_is_not_held(
    session: Session, owner: User, machine: FakeMachine
) -> None:
    machine.type = "lxc"
    machine.power = "stopped"
    _incident(session, MiningIncidentStatus.dismissed)
    request = _request(session, owner)
    assert coordinator.process_single_request_start(request.id) is True
    assert machine.power == "running"


@pytest.mark.parametrize("held", [True, False])
def test_adopting_an_interrupted_build_respects_the_hold(
    session: Session,
    owner: User,
    machine: FakeMachine,
    held: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 中斷的那次建機已經把設定做完：這支只驗認領時是否開機，不驗
    # 「半成品」的判定（IP 分配與防火牆規則要真的 PVE 設定才查得到）
    monkeypatch.setattr(coordinator, "_machine_fully_configured", lambda **_kw: True)
    monkeypatch.setattr(
        coordinator, "_ensure_adopted_blocked_subnets", lambda *_a: None
    )
    machine.type = "lxc"
    machine.power = "stopped"
    # 沒被扣住的那一組：同一個 VMID 的前一台機器留下的事件
    _incident(
        session,
        detected_at=DETECTED if held else CREATED - timedelta(days=30),
    )
    request = _request(
        session,
        owner,
        vmid=None,
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=datetime.now(UTC) - timedelta(days=1),
    )
    # 建到一半的機器資源列屬於這張申請單：認領只認 request_id 相同
    # 的資源列，request_id 沒綁上時認領會（正確地）拒絕
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.request_id = request.id
    session.add(resource)
    session.commit()
    assert coordinator.process_single_request_start(request.id) is (not held)
    assert machine.power == ("stopped" if held else "running")
    session.refresh(request)
    assert request.vmid == VMID
    assert request.provisioning_status is VMProvisioningStatus.completed


# ─── 定期開機 ────────────────────────────────────────────────────────────────

_BOOT_RESULTS = [
    (MiningIncidentStatus.suspended, "stopped"),
    (MiningIncidentStatus.banned, "stopped"),
    (MiningIncidentStatus.dismissed, "running"),
    # 平台沒有停過的機器照常開，擋了會影響上課
    (MiningIncidentStatus.detected, "running"),
]


@pytest.mark.parametrize(("status", "power"), _BOOT_RESULTS)
def test_scheduled_boot_of_a_request_skips_a_held_machine(
    session: Session,
    owner: User,
    machine: FakeMachine,
    status: MiningIncidentStatus,
    power: str,
) -> None:
    machine.type = "lxc"
    machine.power = "stopped"
    _incident(session, status)
    now = datetime.now(UTC)
    _request(
        session,
        owner,
        provisioning_status=VMProvisioningStatus.completed,
        assigned_node=NODE,
        next_window_start=now + timedelta(minutes=1),
        next_window_end=now + timedelta(hours=2),
    )

    recurrence_scheduler.process_scheduled_boot()

    assert machine.power == power
    # 沒開的機器不可以排自動關機：下一輪會把它當成這個時段已經處理過
    session.expire_all()
    resource = session.get(Resource, VMID)
    assert resource is not None
    assert (resource.auto_stop_at is not None) is (power == "running")


@pytest.mark.parametrize(("status", "power"), _BOOT_RESULTS)
def test_scheduled_boot_of_a_class_skips_a_held_machine(
    session: Session,
    owner: User,
    machine: FakeMachine,
    monkeypatch: pytest.MonkeyPatch,
    status: MiningIncidentStatus,
    power: str,
) -> None:
    """課程機偵測到後停在 detected、照常開機；管理員判定停權後，上課時段不再把它開起來。"""
    machine.power = "stopped"
    _incident(session, status)
    now = datetime.now(UTC)
    teaching_class = TeachingClass(
        owner_id=owner.id,
        name="Linux",
        code="cls-mining",
        term="115-1",
        start_date=now.date() - timedelta(days=30),
        end_date=now.date() + timedelta(days=30),
        status=TeachingClassStatus.active,
    )
    session.add(teaching_class)
    session.commit()
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.teaching_class_id = teaching_class.id
    resource.allocation_scope = "teaching_class"
    job = BatchProvisionJob(
        teaching_class_id=teaching_class.id,
        resource_type="qemu",
        hostname_prefix="cls",
        status=BatchProvisionJobStatus.completed,
        created_at=now,
        next_window_start=now - timedelta(minutes=5),
        next_window_end=now + timedelta(hours=2),
    )
    session.add_all([resource, job])
    session.commit()
    session.add(
        BatchProvisionTask(
            job_id=job.id,
            user_id=owner.id,
            member_index=1,
            vmid=VMID,
            status=BatchProvisionTaskStatus.completed,
        )
    )
    session.commit()

    recurrence_scheduler.process_scheduled_boot()

    assert machine.power == power


# ─── 套用規格調整 ────────────────────────────────────────────────────────────


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[Callable[[], None]]:
    """送進背景的套用；測試自己決定什麼時候執行。"""
    tasks: list[Callable[[], None]] = []

    def submit(func: Callable[..., None], *args: Any, **_kw: Any) -> str:
        tasks.append(lambda: func(*args))
        return "task"

    monkeypatch.setattr(spec_change_service.background_tasks, "submit_sync", submit)
    # 目前規格、配額與節點容量不是這裡要測的
    monkeypatch.setattr(
        spec_change_service,
        "_refresh_current_specs",
        lambda _s, request, **_kw: request,
    )
    monkeypatch.setattr(spec_change_service, "_check_quota_delta", _noop)
    monkeypatch.setattr(spec_change_service, "_check_node_capacity", _noop)
    monkeypatch.setattr(spec_change_service, "_prepare_gpu_apply", _noop)
    return tasks


def _spec_request(
    session: Session, user: User, change: SpecChangeType, **fields: Any
) -> SpecChangeRequest:
    values: dict[SpecChangeType, dict[str, int]] = {
        SpecChangeType.cpu: {"current_cpu": 1, "requested_cpu": 2},
        SpecChangeType.disk: {"current_disk": 8, "requested_disk": 16},
        SpecChangeType.gpu: {},
    }
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=user.id,
        change_type=change,
        reason="more room for the project",
        status=SpecChangeRequestStatus.approved,
        created_at=datetime.now(UTC),
        **values[change],
        **fields,
    )
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


_SPEC_CASES = [
    ("qemu", "paused", SpecChangeType.cpu),
    # 擁有者先按停止再套用
    ("qemu", "stopped", SpecChangeType.cpu),
    ("qemu", "paused", SpecChangeType.disk),
    ("qemu", "paused", SpecChangeType.gpu),
    ("lxc", "stopped", SpecChangeType.cpu),
]


@pytest.mark.parametrize(("rtype", "power", "change"), _SPEC_CASES)
def test_owner_cannot_apply_a_spec_change_to_a_held_machine(
    session: Session,
    owner: User,
    machine: FakeMachine,
    queued: list[Callable[[], None]],
    rtype: str,
    power: str,
    change: SpecChangeType,
) -> None:
    machine.type, machine.power = rtype, power
    _incident(session)
    request = _spec_request(session, owner, change)

    with pytest.raises(ConflictError) as exc:
        spec_change_service.apply(session=session, request_id=request.id, user=owner)

    assert exc.value.message == PENDING
    assert queued == []
    session.rollback()
    session.refresh(request)
    assert request.apply_started_at is None
    assert request.apply_error is None
    assert (machine.power, machine.config) == (power, {})


@pytest.mark.parametrize(("rtype", "power", "change"), _SPEC_CASES)
def test_queued_spec_change_is_dropped_when_the_machine_gets_held(
    session: Session,
    owner: User,
    machine: FakeMachine,
    queued: list[Callable[[], None]],
    monkeypatch: pytest.MonkeyPatch,
    rtype: str,
    power: str,
    change: SpecChangeType,
) -> None:
    """按下套用時還沒事，背景任務開始之前機器才被暫停。"""
    gpu_applied: list[Any] = []
    monkeypatch.setattr(
        spec_change_service.gpu_change_runner,
        "apply_gpu_change",
        lambda **kw: gpu_applied.append(kw),
    )
    machine.type = rtype
    request = _spec_request(session, owner, change)
    spec_change_service.apply(session=session, request_id=request.id, user=owner)
    machine.power = power
    _incident(session)

    [run] = queued
    with pytest.raises(ConflictError):
        run()

    assert (machine.power, machine.config, gpu_applied) == (power, {}, [])
    session.expire_all()
    assert request.apply_error == PENDING
    assert request.applied_at is None


def test_admin_can_still_apply_a_spec_change_to_a_held_machine(
    session: Session,
    owner: User,
    admin: User,
    machine: FakeMachine,
    queued: list[Callable[[], None]],
) -> None:
    machine.power = "stopped"
    _incident(session)
    request = _spec_request(session, owner, SpecChangeType.cpu)

    spec_change_service.apply(session=session, request_id=request.id, user=admin)
    [run] = queued
    run()

    session.expire_all()
    assert request.applied_at is not None
    assert request.apply_error is None
    # cores 是每個 socket 的核心數，套用 CPU 時一併把 sockets 寫成 1，
    # 實際 vCPU 才等於申請的總數（test_spec_change_disk_guard 也有專門測試）
    assert machine.config == {"cores": 2, "sockets": 1}
    assert machine.power == "stopped"


# ─── 轉成範本 ────────────────────────────────────────────────────────────────

# 更新循環靠名稱認出暫存母機
_TEMP_NAME = f"tpl-{VMID - 1}-edit"


@pytest.fixture
def guest_commands(machine: FakeMachine, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """在機器裡執行過的指令；機器沒開時 agent 不會回應。"""
    commands: list[Any] = []

    def execute(_node: str, _vmid: int, command: list[str]) -> tuple[int, str, str]:
        commands.append(command)
        return 0, "", ""

    monkeypatch.setattr(
        guest, "ping_qemu_agent", lambda *_a: machine.power == "running"
    )
    monkeypatch.setattr(guest, "get_osinfo_qemu", lambda *_a: {"id": "ubuntu"})
    monkeypatch.setattr(guest, "exec_qemu", execute)
    monkeypatch.setattr(template_service, "_POLL_INTERVAL_SECONDS", 0)
    return commands


def _as_teacher(session: Session, user: User) -> User:
    """只有老師與管理員能轉範本。"""
    user.role = UserRole.teacher
    session.add(user)
    session.commit()
    return user


def _template(session: Session, user: User, **fields: Any) -> VMTemplate:
    values: dict[str, Any] = {
        "pve_vmid": VMID,
        "name": "lab",
        "owner_id": user.id,
        "node": NODE,
        "status": VMTemplateStatus.failed,
        "error_message": "previous attempt",
    }
    values.update(fields)
    template = VMTemplate(**values)
    session.add(template)
    session.commit()
    session.refresh(template)
    return template


def _new_template(session: Session, user: User) -> None:
    template_service._prepare_create(
        session, user, VMTemplateCreate(source_vmid=VMID, name="lab")
    )


def _retry_template(session: Session, user: User) -> None:
    template = _template(session, user)
    template_service._prepare_retry(session, user, template.id)


def _finish_template_update(session: Session, user: User) -> None:
    template = _updating_template(session, user)
    template_service._prepare_update_finish(session, user, template.id)


def _updating_template(session: Session, user: User) -> VMTemplate:
    """這台機器是另一個範本更新循環的暫存母機。"""
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.environment_type = template_service.UPDATE_TEMP_ENVIRONMENT_TYPE
    user_id = resource.user_id
    session.add(resource)
    return _template(
        session,
        user,
        owner_id=user_id,
        pve_vmid=VMID - 1,
        source_vmid=VMID,
        status=VMTemplateStatus.updating,
    )


_CONVERSIONS = [_new_template, _retry_template, _finish_template_update]


@pytest.mark.parametrize("convert", _CONVERSIONS)
def test_owner_cannot_turn_a_held_machine_into_a_template(
    session: Session,
    owner: User,
    machine: FakeMachine,
    convert: Callable[[Session, User], None],
) -> None:
    """擁有者先停止再轉範本：轉換會把機器開起來重設 cloud-init。"""
    teacher = _as_teacher(session, owner)
    machine.power = "stopped"
    machine.name = _TEMP_NAME
    _incident(session)

    with pytest.raises(ConflictError) as exc:
        convert(session, teacher)

    assert exc.value.message == PENDING
    # 沒有留下轉換中的範本，也沒有動到既有的範本列
    session.rollback()
    rows = session.exec(select(VMTemplate.status, VMTemplate.error_message)).all()
    assert (
        rows
        == {
            _new_template: [],
            _retry_template: [(VMTemplateStatus.failed, "previous attempt")],
            _finish_template_update: [(VMTemplateStatus.updating, "previous attempt")],
        }[convert]
    )


@pytest.mark.parametrize("convert", [_new_template, _retry_template])
@pytest.mark.parametrize(
    "status", [MiningIncidentStatus.detected, MiningIncidentStatus.suspended]
)
@pytest.mark.parametrize("actor", ["teacher", "admin"])
def test_template_conversion_blocked_by_any_open_mining_incident(
    session: Session,
    owner: User,
    admin: User,
    machine: FakeMachine,
    convert: Callable[[Session, User], None],
    status: MiningIncidentStatus,
    actor: str,
) -> None:
    """建立與重試轉換是破壞性的：有未結事件（detected 也算）時連管理員
    都要先等審核結案，否則轉換會刪掉 Resource 列，事件卻不跟著結案。"""
    machine.power = "stopped"
    machine.name = _TEMP_NAME
    # 事件屬於這台機器的擁有者（偵測時記的 user_id 就是資源擁有者）
    _incident(session, status, user_id=owner.id)
    user = _as_teacher(session, owner) if actor == "teacher" else admin
    with pytest.raises(ConflictError) as exc:
        convert(session, user)
    # suspended 的老師先被扣留檢查擋下（PENDING）；其餘情況是未結事件檢查
    assert exc.value.message in {
        PENDING,
        t("template.sourceVmHasOpenMiningIncident", vmid=VMID),
    }


@pytest.mark.parametrize(
    "status", [MiningIncidentStatus.detected, MiningIncidentStatus.suspended]
)
def test_finish_template_update_still_follows_held_rule(
    session: Session,
    owner: User,
    admin: User,
    machine: FakeMachine,
    status: MiningIncidentStatus,
) -> None:
    """完成更新只擋被扣住的機器：detected 的老師可以、管理員可以。"""
    teacher = _as_teacher(session, owner)
    machine.power = "stopped"
    machine.name = _TEMP_NAME
    _incident(session, status)
    _finish_template_update(
        session, teacher if status is MiningIncidentStatus.detected else admin
    )


def _queue_conversion(
    session: Session, user: User, *, updating: bool
) -> tuple[VMTemplate, Callable[[], dict[str, Any]]]:
    """已經入列、等著執行的轉換任務（建立範本，或完成更新）。"""
    payload: dict[str, Any] = {"resource_type": "qemu", "node": NODE}
    if updating:
        template = _updating_template(session, user)
        payload |= {"old_pve_vmid": VMID - 1, "temp_vmid": VMID}
        run = template_service.run_update_convert_task
    else:
        template = _template(session, user, status=VMTemplateStatus.creating)
        payload |= {"pve_vmid": VMID}
        run = template_service.run_convert_task
    payload["template_id"] = str(template.id)
    record = TaskRecord(
        task_type="template",
        user_id=user.id,
        payload=payload,
        created_at=datetime.now(UTC),
    )
    session.add(record)
    session.commit()
    task_id = record.id
    return template, lambda: run(task_id, payload)


@pytest.mark.parametrize("updating", [False, True])
def test_queued_conversion_stops_when_the_machine_gets_held(
    session: Session,
    owner: User,
    machine: FakeMachine,
    guest_commands: list[Any],
    updating: bool,
) -> None:
    template, run = _queue_conversion(
        session, _as_teacher(session, owner), updating=updating
    )
    machine.power = "stopped"
    machine.name = _TEMP_NAME
    _incident(session)

    with pytest.raises(ConflictError):
        run()

    assert (machine.power, machine.protected, guest_commands) == ("stopped", False, [])
    session.expire_all()
    assert template.error_message == PENDING
    # 新範本標成失敗、可以重試；更新循環維持 updating，管理員放行後可以再完成一次
    assert template.status is (
        VMTemplateStatus.updating if updating else VMTemplateStatus.failed
    )
    assert session.get(Resource, VMID) is not None


def test_queued_conversion_by_an_admin_still_runs(
    session: Session,
    admin: User,
    owner: User,
    machine: FakeMachine,
    guest_commands: list[Any],
) -> None:
    template, run = _queue_conversion(session, admin, updating=False)
    machine.power = "stopped"
    _incident(session, user_id=owner.id)

    run()

    session.expire_all()
    assert template.status is VMTemplateStatus.ready
    assert machine.protected
    assert guest_commands != []


# ─── 送出暫停後等不到 PVE 的結果 ─────────────────────────────────────────────

_NO_RESULT = [
    TimeoutError("PVE task did not finish within 300s"),
    # 等待中斷線太久
    ProxmoxError("Lost contact with PVE for 300s while waiting for task"),
    # 停下來之後的收尾步驟失敗，任務以錯誤結束
    PveTaskFailedError("Task failed with exitstatus: got timeout"),
]


@pytest.mark.parametrize("error", _NO_RESULT, ids=lambda exc: type(exc).__name__)
@pytest.mark.parametrize(("rtype", "power"), [("lxc", "stopped"), ("qemu", "paused")])
@pytest.mark.usefixtures("quiet_mining")
def test_halted_machine_is_held_even_if_pve_did_not_confirm(
    session: Session,
    owner: User,
    machine: FakeMachine,
    rtype: str,
    power: str,
    error: Exception,
) -> None:
    machine.type = rtype
    machine.control_error = error
    incident = _detect_and_suspend(session, machine)
    machine.control_error = None

    assert machine.power == power
    assert incident.status is MiningIncidentStatus.suspended
    assert incident.suspended_at is not None
    audit = session.exec(
        select(AuditLog.details).where(AuditLog.action == "mining_suspend")
    ).one()
    assert f"machine found {power}" in audit
    # PVE 主機重開機時不可以自己開起來：正常的暫停會把 onboot 關掉，這條路也要
    assert machine.config.get("onboot") == 0
    # 擁有者不能把已經停下來的機器開回來
    if power == "paused":
        _power(session, machine, "stop", owner)
    with pytest.raises(ConflictError) as exc:
        _power(session, machine, "start", owner)
    assert exc.value.message == PENDING
    assert machine.power == "stopped"


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "unconfirmed"])
@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.usefixtures("quiet_mining", "owner")
def test_onboot_left_on_after_a_halt_is_reported(
    session: Session,
    machine: FakeMachine,
    caplog: pytest.LogCaptureFixture,
    locked: bool,
    confirmed: bool,
) -> None:
    """機器停住了、開機自啟卻關不掉：照樣算暫停，但要留下給管理員看的紀錄。

    PVE 有沒有確認暫停都一樣：確認了的由 ``control`` 回報，沒確認的另外補寫一次。
    """
    if not confirmed:
        machine.control_error = TimeoutError("PVE task did not finish within 300s")
    machine.config_locked = locked

    with caplog.at_level(logging.ERROR, logger=mining_service.__name__):
        incident = _detect_and_suspend(session, machine)

    assert incident.status is MiningIncidentStatus.suspended
    assert mining_guard.is_held(session, VMID)
    audit = session.exec(
        select(AuditLog.details).where(AuditLog.action == "mining_suspend")
    ).one()
    reported = [
        record.getMessage()
        for record in caplog.records
        if "onboot" in record.getMessage()
    ]
    if locked:
        assert machine.config.get("onboot") != 0
        assert "onboot could not be turned off" in audit
        assert len(reported) == 1 and str(VMID) in reported[0]
    else:
        assert machine.config.get("onboot") == 0
        assert "onboot" not in audit
        assert reported == []


@pytest.mark.parametrize(
    ("rtype", "halted_power"), [("qemu", "paused"), ("lxc", "stopped")]
)
@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.usefixtures("owner")
def test_ban_halt_reports_onboot_left_on_when_running(
    session: Session,
    machine: FakeMachine,
    rtype: str,
    halted_power: str,
    locked: bool,
) -> None:
    """停權時機器還在執行：停得下來但開機自啟關不掉，要回傳提醒；關得掉就沒有提醒。"""
    machine.type = rtype
    machine.config_locked = locked
    incident = _incident(session, resource_type=rtype)

    note = mining_service._halt_for_ban(incident)

    assert machine.power == halted_power
    if locked:
        assert machine.config.get("onboot") != 0
        assert note is not None and "開機自啟" in note
    else:
        assert machine.config.get("onboot") == 0
        assert note is None


@pytest.mark.parametrize("rtype", ["lxc", "qemu"])
@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.usefixtures("quiet_mining", "owner")
def test_unconfirmed_halt_stays_detected_and_is_logged(
    session: Session,
    machine: FakeMachine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rtype: str,
    unreadable: bool,
) -> None:
    """機器還在跑，或根本讀不到狀態：不猜，留在 detected 並記 ERROR。"""
    machine.type = rtype
    machine.control_error = TimeoutError("PVE task did not finish within 300s")
    machine.ignores_control = True
    if unreadable:

        def get_status(*_args: Any) -> dict[str, Any]:
            raise ProxmoxError("connection refused")

        monkeypatch.setattr(machine, "get_status", get_status)

    with caplog.at_level(logging.ERROR, logger=mining_service.__name__):
        incident = _detect_and_suspend(session, machine)

    assert incident.status is MiningIncidentStatus.detected
    assert incident.suspended_at is None
    assert not mining_guard.is_held(session, VMID)
    messages = [record.getMessage() for record in caplog.records]
    last_seen = "connection refused" if unreadable else "running"
    assert any(str(VMID) in m and last_seen in m for m in messages)


@pytest.mark.usefixtures("quiet_mining", "owner")
def test_paused_state_hidden_by_a_silent_qmp_is_read_again(
    session: Session, machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QMP 一時沒回應時 PVE 用 ``status`` 頂替 ``qmpstatus``，看起來像還在跑。"""
    machine.control_error = TimeoutError("PVE task did not finish within 300s")
    answers = [{"status": "running", "qmpstatus": "running"}]
    real_status = machine.get_status
    monkeypatch.setattr(
        machine,
        "get_status",
        lambda *args: answers.pop() if answers else real_status(*args),
    )
    incident = _detect_and_suspend(session, machine)
    assert answers == []
    assert incident.status is MiningIncidentStatus.suspended


@pytest.mark.usefixtures("quiet_mining", "owner")
def test_refused_halt_does_not_hold_a_machine_the_owner_stopped(
    session: Session, machine: FakeMachine
) -> None:
    """PVE 沒有接受請求（擁有者剛好自己關機了）：平台沒有停過它，不能當成暫停。"""
    machine.type = "lxc"
    machine.power = "stopped"
    machine.ignores_control = True
    machine.control_error = ResourceException(
        500, "Internal Server Error", f"CT {VMID} not running"
    )
    incident = _detect_and_suspend(session, machine)
    assert incident.status is MiningIncidentStatus.detected
