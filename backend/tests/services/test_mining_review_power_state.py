"""審核挖礦事件時，機器的電源狀態可能已經不是當初暫停時的樣子：解除與停權都要看現況。

回報的情境：機器被判挖礦而暫停，管理員先核准了它的規格調整，套用之後就解除不了誤判。
PVE 只在 API 層用替身（``FakePve``），照 qemu-server 與 pve-container 決定哪些動作當場
拒絕、哪些是任務失敗；租約、圍欄、電源操作、套用與審核都走正式程式。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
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
from app.exceptions import BadRequestError, ConflictError, ProxmoxError
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations
from app.models import (
    MiningIncident,
    MiningIncidentStatus,
    Resource,
    ResourceOperationLease,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
    UserRole,
)
from app.schemas import SpecChangeRequestReview
from app.services.resource import lease_reconcile_service, resource_service
from app.services.resource import operation_lease_service as leases
from app.services.security import mining_guard, mining_service
from app.services.vm import spec_change_service

pytestmark = pytest.mark.real_operation_lease

# conftest 的 autouse fixture 會換掉它：在匯入時先留住原函式
_REAL_HOLD_STATUS = mining_guard.hold_status

VMID = 150
NODE = "pve-a"
CREATED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DETECTED = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def _refusal(message: str) -> ResourceException:
    """PVE 當場拒絕：HTTP 500，原因在狀態列，沒有開任務。"""
    return ResourceException(500, "Internal Server Error", message)


class FakePve:
    """一台機器的 PVE。``power`` 是 ``stopped``，或 QEMU 回報的狀態（``running``、``paused``…）。"""

    def __init__(self) -> None:
        self.type = "qemu"
        self.node = NODE
        self.power = "running"
        self.config: dict[str, Any] = {"cores": 1, "sockets": 1, "onboot": 1}
        self.snapshots: list[str] = []
        self.tasks: dict[str, str] = {}
        self.actions: list[str] = []
        # QMP 沒回應：PVE 拿 ``status`` 頂替 ``qmpstatus``，看不出是不是暫停中
        self.qmp_silent = False
        self.status_error: Exception | None = None
        self.start_failure: str | None = None
        # 機器被 PVE 端的工作鎖著：改不了設定
        self.config_locked = False
        # 每次收到請求都先呼叫一次
        self.watch: Callable[[], None] | None = None

    # ── 電源 ──

    def _task(self, power: str | None = None, *, failure: str | None = None) -> str:
        if failure is None and power is not None:
            self.power = power
        upid = f"UPID:{self.node}:{len(self.tasks)}:{VMID}"
        self.tasks[upid] = failure or "OK"
        return upid

    def power_action(self, action: str) -> str:
        self.actions.append(action)
        if self.type == "lxc":
            if action == "start":
                if self.power == "running":
                    raise _refusal(f"CT {VMID} already running")
                return self._task("running", failure=self.start_failure)
            assert action in ("stop", "shutdown"), action
            if self.power == "stopped":
                raise _refusal(f"CT {VMID} not running")
            return self._task("stopped")
        if action == "start":
            # 暫停中的 VM 行程還在：任務會開起來，然後失敗
            failure = (
                self.start_failure
                if self.power == "stopped"
                else f"VM {VMID} already running"
            )
            return self._task("running", failure=failure)
        if action in ("resume", "suspend"):
            if self.power == "stopped":
                raise _refusal(f"VM {VMID} not running")
            return self._task("running" if action == "resume" else "paused")
        if action == "shutdown" and self.power in operations.PAUSED_QMP_STATES:
            raise _refusal("VM is paused - cannot shutdown")
        assert action in ("stop", "shutdown"), action
        return self._task("stopped")

    def status(self) -> dict[str, Any]:
        if self.status_error is not None:
            raise self.status_error
        status = "stopped" if self.power == "stopped" else "running"
        if self.type == "lxc":
            return {"status": status}
        return {
            "status": status,
            "qmpstatus": status if self.qmp_silent else self.power,
        }

    def listed(self) -> dict[str, Any]:
        # /cluster/resources 的狀態就是 qmpstatus，所以清單上看得到 paused
        return {
            "vmid": VMID,
            "name": "student-machine",
            "node": self.node,
            "type": self.type,
            "status": self.power,
        }

    # ── HTTP ──

    def request(self, method: str, path: list[str], params: dict[str, Any]) -> Any:
        # 送到機器不在的節點，PVE 一律找不到這台
        assert path[:2] == ["nodes", self.node], path
        if self.watch is not None:
            self.watch()
        if path[2] == "tasks":
            if len(path) == 3:
                return []
            result = self.tasks[path[3]]
            if path[4] == "log":
                return [{"n": 1, "t": result}]
            return {"status": "stopped", "exitstatus": result}
        assert path[2:4] == [self.type, str(VMID)], path
        resource, *rest = path[4:]
        if resource == "status":
            return self.status() if rest == ["current"] else self.power_action(rest[0])
        if resource == "config":
            if method == "get":
                return dict(self.config)
            if self.config_locked:
                raise _refusal("VM is locked (backup)")
            self.config.update(params)
            return None
        if resource == "feature":
            return {"hasFeature": 1}
        assert resource == "snapshot", path
        if method == "post":
            self.snapshots.append(params["snapname"])
        else:
            assert method == "delete"
            self.snapshots.remove(rest[0])
        return self._task()


class _Path:
    """把 proxmoxer 的 ``api.nodes(n).qemu(v).status.start.post()`` 接到替身。"""

    def __init__(self, pve: FakePve, parts: tuple[str, ...] = ()) -> None:
        self._pve, self._parts = pve, parts

    def __getattr__(self, name: str) -> Any:
        if name in ("get", "post", "put", "delete"):
            return lambda **params: self._pve.request(name, list(self._parts), params)
        return _Path(self._pve, (*self._parts, name))

    def __call__(self, *parts: Any) -> _Path:
        return _Path(self._pve, (*self._parts, *map(str, parts)))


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


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.fixture
def pve(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> FakePve:
    fake = FakePve()
    for module in (operations, proxmox_client):
        monkeypatch.setattr(module, "get_proxmox_api_for_node", lambda _n: _Path(fake))
    for module in (operations, proxmox_client, lease_reconcile_service):
        monkeypatch.setattr(module, "get_connection_id_for_node", lambda _n: 1)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda *_a: SimpleNamespace(task_check_interval=0.0),
    )
    monkeypatch.setattr(operations, "find_resource", lambda _v, **_kw: fake.listed())
    # 對帳不套 pool 篩選，直接看連線列出來的機器
    monkeypatch.setattr(operations, "_connection_keys", lambda: [1])
    monkeypatch.setattr(operations, "list_connection_vms", lambda _c: [fake.listed()])
    monkeypatch.setattr(operations, "platform_template_vmids", lambda **_kw: set())
    monkeypatch.setattr(mining_guard, "hold_status", _REAL_HOLD_STATUS)
    monkeypatch.setattr(mining_service, "engine", engine)
    monkeypatch.setattr(mining_service, "HALT_CHECK_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(mining_service, "_create_alert_event", _noop)
    monkeypatch.setattr(mining_service, "_notify_incident", _noop)
    # 目前規格、配額與節點容量不是這裡要測的
    monkeypatch.setattr(spec_change_service, "_open_session", lambda: Session(engine))
    monkeypatch.setattr(spec_change_service, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        spec_change_service,
        "_refresh_current_specs",
        lambda _s, request, **_kw: request,
    )
    monkeypatch.setattr(spec_change_service, "_check_quota_delta", _noop)
    monkeypatch.setattr(spec_change_service, "_check_node_capacity", _noop)
    # 開機之後的收尾（防火牆、SSH、金鑰、自動關機）也不是
    for owner, name in (
        (resource_service.guest_ssh_login, "schedule_after_start"),
        (resource_service.firewall_service, "ensure_firewall_enabled"),
        (resource_service.firewall_service, "ensure_platform_ssh_rule"),
        (resource_service, "ensure_lxc_platform_key"),
        (resource_service, "ensure_lxc_login_password"),
        (resource_service, "_set_auto_stop_for_user_start"),
    ):
        monkeypatch.setattr(owner, name, _noop)
    return fake


@pytest.fixture
def owner(session: Session) -> User:
    user = _user(session, "owner", UserRole.student)
    session.add(
        Resource(vmid=VMID, user_id=user.id, environment_type="lab", created_at=CREATED)
    )
    session.commit()
    return user


@pytest.fixture
def admin(session: Session) -> User:
    return _user(session, "admin", UserRole.admin)


def _user(session: Session, name: str, role: UserRole) -> User:
    user = User(email=f"{name}@example.com", hashed_password="x", role=role)
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def _detect(session: Session, pve: FakePve, rtype: str = "qemu") -> MiningIncident:
    """偵測到了，還沒處置。"""
    pve.type = rtype
    resource = session.get(Resource, VMID)
    assert resource is not None
    incident = MiningIncident(
        vmid=VMID,
        user_id=resource.user_id,
        node=NODE,
        resource_type=rtype,
        avg_cpu=97.5,
        window_hours=6,
        status=MiningIncidentStatus.detected,
        detected_at=DETECTED,
    )
    session.add(incident)
    session.commit()
    return incident


def _suspend(session: Session, pve: FakePve, rtype: str = "qemu") -> MiningIncident:
    """跑真的處置流程：存證快照、暫停（VM）或停止（LXC），事件記成 suspended。"""
    incident = _detect(session, pve, rtype)
    resource = session.get(Resource, VMID)
    config = SimpleNamespace(mining_auto_suspend=True, mining_cpu_threshold_percent=90)
    mining_service.respond_to_incident(
        session, incident, resource, config, now=DETECTED
    )
    assert incident.status is MiningIncidentStatus.suspended
    assert pve.power == ("paused" if rtype == "qemu" else "stopped")
    assert pve.config["onboot"] == 0
    assert pve.snapshots
    pve.actions.clear()
    return incident


def _dismiss(session: Session, incident: MiningIncident, admin: User) -> list[str]:
    result, warnings = mining_service.dismiss_incident(
        session=session, incident_id=incident.id, admin=admin, exempt=False, note=None
    )
    assert result.status is MiningIncidentStatus.dismissed
    return warnings


def _ban(session: Session, incident: MiningIncident, admin: User) -> MiningIncident:
    result = mining_service.ban_incident(
        session=session, incident_id=incident.id, admin=admin
    )
    assert result.status is MiningIncidentStatus.banned
    return result


def _power(session: Session, pve: FakePve, action: str, user: User) -> None:
    resource_service.control(
        session=session,
        vmid=VMID,
        action=action,
        resource_info=pve.listed(),
        user_id=user.id,
    )


def _lease(session: Session) -> ResourceOperationLease | None:
    session.expire_all()
    return session.exec(select(ResourceOperationLease)).first()


# ─── 回報的情境：先核准規格調整，再解除誤判 ─────────────────────────────────


@pytest.fixture
def run_apply(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> Callable[[uuid.UUID, User], None]:
    """按「套用」並在原地跑完背景任務；背景任務的例外照樣往外拋。"""
    queued: list[Callable[[], None]] = []

    def submit(func: Callable[..., None], *args: Any, **_kw: Any) -> str:
        queued.append(lambda: func(*args))
        return "task"

    monkeypatch.setattr(spec_change_service.background_tasks, "submit_sync", submit)

    def run(request_id: uuid.UUID, user: User) -> None:
        spec_change_service.apply(session=session, request_id=request_id, user=user)
        queued.pop()()

    return run


def _approved_cpu_request(session: Session, owner: User, admin: User) -> uuid.UUID:
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=owner.id,
        change_type=SpecChangeType.cpu,
        current_cpu=1,
        requested_cpu=2,
        reason="more room for the project",
        status=SpecChangeRequestStatus.pending,
        created_at=datetime.now(UTC),
    )
    session.add(request)
    session.commit()
    request_id = request.id
    spec_change_service.review(
        session=session,
        request_id=request_id,
        review_data=SpecChangeRequestReview(status=SpecChangeRequestStatus.approved),
        reviewer=admin,
    )
    return request_id


def test_approving_a_spec_change_first_does_not_block_the_dismissal(
    session: Session,
    owner: User,
    admin: User,
    pve: FakePve,
    run_apply: Callable[[uuid.UUID, User], None],
) -> None:
    incident = _suspend(session, pve)
    request_id = _approved_cpu_request(session, owner, admin)
    assert (pve.power, pve.actions) == ("paused", [])

    # 擁有者要等事件審核完；管理員按得下去，但暫停中的 VM 沒辦法關機
    with pytest.raises(ConflictError) as held:
        run_apply(request_id, owner)
    assert held.value.message == t("mining.machine_held_pending_review")
    with pytest.raises(ConflictError) as paused:
        run_apply(request_id, admin)
    assert paused.value.message == t("spec_change.machine_paused", vmid=VMID)
    session.expire_all()
    request = session.get(SpecChangeRequest, request_id)
    assert request is not None
    assert request.apply_error == paused.value.message
    assert request.apply_restart_pending is False
    assert (pve.power, pve.config["cores"]) == ("paused", 1)

    assert _dismiss(session, incident, admin) == []
    assert pve.power == "running"
    assert pve.snapshots == []
    assert _lease(session) is None

    # 解除之後，同一張申請照樣套用得下去
    run_apply(request_id, owner)
    session.expire_all()
    assert request.applied_at is not None
    assert request.apply_error is None
    assert (pve.power, pve.config["cores"]) == ("running", 2)


def test_gpu_change_on_a_paused_vm_says_why(
    session: Session,
    owner: User,
    admin: User,
    pve: FakePve,
    run_apply: Callable[[uuid.UUID, User], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(spec_change_service, "_prepare_gpu_apply", _noop)
    monkeypatch.setattr(
        spec_change_service.gpu_change_runner,
        "apply_gpu_change",
        lambda **_kw: pytest.fail("the VM is paused; nothing may be changed"),
    )
    _suspend(session, pve)
    request = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=owner.id,
        change_type=SpecChangeType.gpu,
        reason="training",
        status=SpecChangeRequestStatus.approved,
        created_at=datetime.now(UTC),
    )
    session.add(request)
    session.commit()

    with pytest.raises(ConflictError) as paused:
        run_apply(request.id, admin)

    assert paused.value.message == t("spec_change.machine_paused", vmid=VMID)
    assert (pve.power, pve.actions) == ("paused", [])
    assert _lease(session) is None


# ─── 解除：照現況恢復 ────────────────────────────────────────────────────────


@pytest.mark.usefixtures("owner")
def test_dismiss_leaves_a_running_container_alone(
    session: Session, admin: User, pve: FakePve
) -> None:
    """審核前就被開起來的容器：不再送開機，不能說「恢復失敗」。"""
    incident = _suspend(session, pve, "lxc")
    # 直接在 PVE 開的，暫停時關掉的開機自啟還是關的
    pve.power = "running"

    assert _dismiss(session, incident, admin) == []

    assert (pve.power, pve.actions) == ("running", [])
    assert pve.config["onboot"] == 1
    assert incident.review_note is None
    assert _lease(session) is None


@pytest.mark.usefixtures("owner")
@pytest.mark.parametrize(
    ("rtype", "power", "qmp_silent", "action"),
    [
        ("qemu", "paused", False, "resume"),
        # 看不出是不是暫停中：照樣送恢復，PVE 對已在執行的 VM 不做事
        ("qemu", "paused", True, "resume"),
        # PVE 主機重開過，暫停中的 VM 變成關機
        ("qemu", "stopped", False, "start"),
        ("lxc", "stopped", False, "start"),
    ],
)
def test_dismiss_brings_the_machine_back(
    session: Session,
    admin: User,
    pve: FakePve,
    rtype: str,
    power: str,
    qmp_silent: bool,
    action: str,
) -> None:
    incident = _suspend(session, pve, rtype)
    pve.power, pve.qmp_silent = power, qmp_silent

    assert _dismiss(session, incident, admin) == []

    assert (pve.power, pve.actions) == ("running", [action])
    assert pve.config["onboot"] == 1


@pytest.mark.usefixtures("owner")
def test_dismiss_still_closes_when_the_machine_cannot_start(
    session: Session, admin: User, pve: FakePve
) -> None:
    incident = _suspend(session, pve, "lxc")
    pve.start_failure = "no space left on device"

    [warning] = _dismiss(session, incident, admin)

    assert warning.startswith("恢復失敗，請手動開機")
    assert "no space left on device" in warning
    assert pve.power == "stopped"
    assert _lease(session) is None


@pytest.mark.usefixtures("owner")
def test_dismiss_reports_a_machine_whose_state_cannot_be_read(
    session: Session, admin: User, pve: FakePve
) -> None:
    """讀不到現況就不猜該送什麼，直接告訴管理員。"""
    incident = _suspend(session, pve)
    pve.status_error = _refusal("hostname lookup failed")

    [warning] = _dismiss(session, incident, admin)

    assert warning.startswith("恢復失敗，請手動開機")
    assert "hostname lookup failed" in warning
    assert (pve.power, pve.actions) == ("paused", [])


# ─── 停權：機器要真的停著 ────────────────────────────────────────────────────


@pytest.mark.parametrize(("rtype", "halted"), [("qemu", "paused"), ("lxc", "stopped")])
def test_ban_halts_a_machine_that_was_started_again(
    session: Session, owner: User, admin: User, pve: FakePve, rtype: str, halted: str
) -> None:
    """事件寫著已暫停，但管理員在審核前把它開起來過：停權不能讓它繼續跑。"""
    incident = _suspend(session, pve, rtype)
    _power(session, pve, "start", admin)
    assert pve.power == "running"

    result = _ban(session, incident, admin)

    assert pve.power == halted
    assert pve.config["onboot"] == 0
    assert result.review_note is None
    session.refresh(owner)
    assert owner.is_active is False


@pytest.mark.usefixtures("owner")
@pytest.mark.parametrize(
    ("rtype", "power"), [("qemu", "paused"), ("qemu", "stopped"), ("lxc", "stopped")]
)
def test_ban_leaves_a_halted_machine_alone(
    session: Session, admin: User, pve: FakePve, rtype: str, power: str
) -> None:
    incident = _suspend(session, pve, rtype)
    # 管理員把它開起來過，之後從機器裡面關機：開機自啟還是開著的
    pve.power = power
    pve.config["onboot"] = 1

    result = _ban(session, incident, admin)

    assert (pve.power, pve.actions) == (power, [])
    assert pve.config["onboot"] == 0
    assert result.review_note is None


@pytest.mark.parametrize("started_again", [True, False])
def test_ban_says_when_start_at_boot_stays_on(
    session: Session, owner: User, admin: User, pve: FakePve, started_again: bool
) -> None:
    incident = _suspend(session, pve)
    if started_again:
        _power(session, pve, "start", admin)
    pve.config_locked = True

    result = _ban(session, incident, admin)

    assert pve.power == "paused"
    assert "開機自啟" in (result.review_note or "")
    session.refresh(owner)
    assert owner.is_active is False


@pytest.mark.usefixtures("owner")
def test_ban_accepts_a_machine_that_is_already_off(
    session: Session, admin: User, pve: FakePve
) -> None:
    """還沒處置過的機器已經被擁有者關掉：不是暫停失敗。"""
    incident = _detect(session, pve)
    pve.power = "stopped"

    result = _ban(session, incident, admin)

    assert (pve.power, pve.actions) == ("stopped", [])
    assert result.review_note is None
    assert result.suspended_at is not None


def test_ban_notes_a_machine_that_cannot_be_confirmed_halted(
    session: Session, owner: User, admin: User, pve: FakePve
) -> None:
    incident = _suspend(session, pve, "lxc")
    pve.status_error = _refusal("hostname lookup failed")

    result = _ban(session, incident, admin)

    assert "無法確認機器已經停住" in (result.review_note or "")
    session.refresh(owner)
    assert owner.is_active is False


@pytest.mark.usefixtures("owner")
def test_ban_halts_a_machine_even_when_its_state_cannot_be_read(
    session: Session, admin: User, pve: FakePve
) -> None:
    incident = _suspend(session, pve)
    _power(session, pve, "start", admin)
    pve.status_error = _refusal("got timeout")

    result = _ban(session, incident, admin)

    assert pve.power == "paused"
    assert result.review_note is None


@pytest.mark.parametrize("change", ["trashed", "reused"])
def test_ban_leaves_other_machines_alone(
    session: Session, owner: User, admin: User, pve: FakePve, change: str
) -> None:
    """機器進了資源回收桶（由回收桶自己停），或 VMID 已經換成別台：只停用帳號。"""
    incident = _suspend(session, pve)
    resource = session.get(Resource, VMID)
    assert resource is not None
    if change == "trashed":
        resource.trashed_at = datetime.now(UTC)
    else:
        resource.created_at = DETECTED + timedelta(days=1)
    session.commit()
    pve.power, pve.config["onboot"] = "running", 1

    result = _ban(session, incident, admin)

    assert (pve.power, pve.actions, pve.config["onboot"]) == ("running", [], 1)
    assert result.review_note is None
    session.refresh(owner)
    assert owner.is_active is False


def test_ban_checks_the_last_administrator_again_after_waiting(
    engine: Engine, session: Session, owner: User, admin: User, pve: FakePve
) -> None:
    """等 PVE 時鎖是放掉的：審核的管理員在這段期間被停用，就不能再停用最後一位。"""
    owner.role = UserRole.admin
    session.commit()
    incident = _suspend(session, pve)
    _power(session, pve, "start", admin)
    admin_id = admin.id

    def deactivate_reviewer() -> None:
        pve.watch = None
        with Session(engine) as other:
            reviewer = other.get(User, admin_id)
            assert reviewer is not None
            reviewer.is_active = False
            other.commit()

    pve.watch = deactivate_reviewer
    with pytest.raises(BadRequestError) as refused:
        _ban(session, incident, admin)
    session.rollback()

    assert refused.value.message == t("user.lastAdminLocked")
    session.refresh(owner)
    session.refresh(incident)
    assert owner.is_active is True
    assert incident.status is MiningIncidentStatus.suspended
    assert pve.power == "paused"


# ─── 停權與解除共通 ──────────────────────────────────────────────────────────


@pytest.mark.usefixtures("owner")
@pytest.mark.parametrize(("review", "power"), [(_dismiss, "running"), (_ban, "paused")])
def test_review_follows_the_machine_to_its_current_node(
    session: Session,
    admin: User,
    pve: FakePve,
    review: Callable[..., Any],
    power: str,
) -> None:
    """事件記下的是偵測當時的節點，之後機器可能搬走了。"""
    incident = _suspend(session, pve)
    pve.node = "pve-b"
    if review is _ban:
        _power(session, pve, "start", admin)

    review(session, incident, admin)

    assert pve.power == power
    assert incident.review_note is None


@pytest.mark.parametrize("review", [_dismiss, _ban])
def test_review_holds_no_transaction_while_waiting_for_pve(
    session: Session,
    owner: User,
    admin: User,
    pve: FakePve,
    review: Callable[..., Any],
) -> None:
    """擁有者是管理員時，停權會拿全站共用的鎖：等 PVE 的期間不能還拿著。"""
    owner.role = UserRole.admin
    session.commit()
    incident = _suspend(session, pve)
    if review is _ban:
        _power(session, pve, "start", admin)
    in_transaction: list[bool] = []
    pve.watch = lambda: in_transaction.append(session.in_transaction())

    review(session, incident, admin)

    assert in_transaction
    assert not any(in_transaction)


# ─── 對暫停中的 VM 按「啟動」 ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("listed_status", "actual", "qmp_silent", "expected"),
    [
        ("paused", "paused", False, "resume"),
        # QMP 沒回應：現況看起來像在執行
        ("paused", "paused", True, "resume"),
        # 清單慢了幾秒：其實已經恢復，或已經關機
        ("paused", "running", False, "resume"),
        ("paused", "stopped", False, "start"),
        ("prelaunch", "prelaunch", False, "resume"),
        ("suspended", "suspended", False, "resume"),
    ],
)
def test_start_resumes_a_paused_vm(
    session: Session,
    owner: User,
    pve: FakePve,
    listed_status: str,
    actual: str,
    qmp_silent: bool,
    expected: str,
) -> None:
    """介面對暫停中的機器只給得出「啟動」；清單會慢幾秒，送什麼看現況。"""
    listed = {**pve.listed(), "status": listed_status}
    pve.power, pve.qmp_silent = actual, qmp_silent

    resource_service.control(
        session=session,
        vmid=VMID,
        action="start",
        resource_info=listed,
        user_id=owner.id,
    )

    assert (pve.power, pve.actions) == ("running", [expected])


@pytest.mark.parametrize("state", sorted(operations.PAUSED_QMP_STATES))
def test_every_paused_state_can_be_started_from_the_page(state: str) -> None:
    """介面只對「已暫停」和「已關機」提供「啟動」，套用被擋下時也叫人去按它。"""
    assert resource_service._normalize_live_resource_status(state) == "paused"
    with pytest.raises(ConflictError):
        spec_change_service._ensure_not_paused(
            VMID, {"status": "running", "qmpstatus": state}
        )


def test_owner_still_cannot_resume_a_held_vm(
    session: Session, owner: User, pve: FakePve
) -> None:
    _suspend(session, pve)
    with pytest.raises(ConflictError) as held:
        _power(session, pve, "start", owner)
    assert held.value.message == t("mining.machine_held_pending_review")
    assert (pve.power, pve.actions) == ("paused", [])


def test_failed_start_is_still_reported(
    session: Session, owner: User, pve: FakePve
) -> None:
    pve.power = "stopped"
    pve.start_failure = "no space left on device"
    with pytest.raises(ProxmoxError):
        _power(session, pve, "start", owner)
    assert pve.actions == ["start"]


# ─── 升級前就卡住的機器 ──────────────────────────────────────────────────────


@pytest.mark.usefixtures("owner")
def test_lock_left_by_the_previous_version_clears_itself(
    session: Session, admin: User, pve: FakePve
) -> None:
    """舊版對暫停中的 VM 送關機被拒之後，圍欄永遠留著；升級後要能自己解開。"""
    incident = _suspend(session, pve)
    operation, lease_owner = "spec_apply", "spec_apply:previous-version"
    # 舊版寫下的格式：沒有送出時間
    fence = {
        "active_wait": False,
        "context_active": False,
        "fence_id": "ec0b1389d4ad4ad2b8843762dca2687b",
        "node": NODE,
        "operation": operation,
        "owner": lease_owner,
        "task_id": "",
        "unknown": True,
    }
    row = ResourceOperationLease(
        vmid=VMID,
        operation=operation,
        owner=lease_owner,
        expires_at=datetime.now(UTC) - timedelta(minutes=5),
        pending_tasks=json.dumps([fence]),
    )
    session.add(row)
    session.commit()

    # 還在確認的期間：說清楚會自動解除，不是「作業正在進行中」
    with pytest.raises(ConflictError) as busy:
        _dismiss(session, incident, admin)
    assert busy.value.message == t("lease.busy_unconfirmed")
    session.rollback()
    assert pve.power == "paused"

    row.expires_at = datetime.now(UTC) - timedelta(minutes=11)
    session.add(row)
    session.commit()
    assert _dismiss(session, incident, admin) == []
    assert pve.power == "running"
    assert _lease(session) is None


def test_messages_exist_in_every_language() -> None:
    for key in ("lease.busy_unconfirmed", "spec_change.machine_paused"):
        texts = {translate(key, lang) for lang in ("zh-TW", "en", "ja")}
        assert len(texts) == 3
        assert key not in texts
    assert leases._busy(unconfirmed=True).message == t("lease.busy_unconfirmed")
