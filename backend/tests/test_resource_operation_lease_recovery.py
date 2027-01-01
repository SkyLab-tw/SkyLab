"""操作租約在出錯、逾時、行程中斷之後怎麼恢復。

PVE 用一個會記住機器與任務狀態的替身，資料庫是真的 SQLite，租約、圍欄與對帳都走
正式程式。要「過了多久」時把資料列的時間往前撥，不用真的等。
"""

from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from proxmoxer import AuthenticationError
from proxmoxer.core import ResourceException
from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, col, create_engine, select
from urllib3.exceptions import (
    ConnectTimeoutError,
    MaxRetryError,
    NewConnectionError,
    ProtocolError,
)

import app.models  # noqa: F401  (register every table for create_all)
from app.core import db as core_db
from app.core.config import settings
from app.exceptions import ConflictError, ProxmoxError, PveTaskFailedError
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations
from app.infrastructure.proxmox.rejection import task_never_started
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    IpAllocation,
    Resource,
    ResourceOperationLease,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.services.governance import snapshot_cleanup_service
from app.services.proxmox import provisioning_service
from app.services.resource import deletion_service
from app.services.resource import lease_reconcile_service as reconcile
from app.services.resource import operation_lease_service as leases
from app.services.template import clone_service

pytestmark = pytest.mark.real_operation_lease

# conftest 會把來源鎖換成不排隊的替身，在那之前先留下真的
_real_clone_source_lock = operations.clone_source_lock

NODE = "pve1"
TEMPLATE = 900
VMID = 137
ACTIVE_LOCK_TIMEOUT = ResourceException(
    500,
    "Internal Server Error",
    "can't lock file '/var/log/pve/tasks/.active.lock' - got timeout",
)
ALREADY_RUNNING = ResourceException(
    500, "Internal Server Error", "VM 137 already running"
)


# ─── PVE 替身 ───────────────────────────────────────────────────────────────


class FakePve:
    """記得機器與任務的 PVE。任務預設立刻完成，``hold`` 裡的類型會一直跑。"""

    def __init__(self) -> None:
        self.guests: dict[int, dict[str, Any]] = {
            TEMPLATE: self._guest(TEMPLATE, "qemu", "template", protection=1)
        }
        self.tasks: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, int]] = []
        self.hold: set[str] = set()
        self.fail_with: dict[str, Exception] = {}
        self.unreachable = False
        # 機器清單的名稱與狀態是 pvestatd 上次統計的；要和現況不同時寫在這裡
        self.listed_as: dict[int, dict[str, Any]] = {}

    @staticmethod
    def _guest(vmid: int, guest_type: str, name: str, **config: Any) -> dict[str, Any]:
        config = {"hostname" if guest_type == "lxc" else "name": name, **config}
        return {
            "vmid": vmid,
            "node": NODE,
            "type": guest_type,
            "name": name,
            "status": "stopped",
            "config": config,
        }

    def add_guest(
        self, vmid: int, name: str, *, guest_type: str = "qemu", status: str = "stopped"
    ) -> None:
        self.guests[vmid] = {**self._guest(vmid, guest_type, name), "status": status}

    def submit(
        self, kind: str, target: int, effect: Callable[[], None] = lambda: None
    ) -> str:
        self.calls.append((kind, target))
        if kind in self.fail_with:
            raise self.fail_with[kind]
        upid = f"UPID:{NODE}:{len(self.tasks)}:{kind}:{target}"
        self.tasks[upid] = {"type": kind, "id": str(target), "effect": effect}
        if kind not in self.hold:
            self.finish(upid)
        return upid

    def finish(self, upid: str, exitstatus: str = "OK") -> None:
        task = self.tasks[upid]
        if exitstatus == "OK":
            task["effect"]()
        task["exitstatus"] = exitstatus

    def finish_all(self) -> None:
        for upid, task in self.tasks.items():
            if "exitstatus" not in task:
                self.finish(upid)

    def called(self, kind: str) -> list[int]:
        return [target for called, target in self.calls if called == kind]

    # proxmoxer 的介面

    def _check_reachable(self) -> None:
        if self.unreachable:
            raise requests.exceptions.ConnectTimeout("pve is down")

    @property
    def cluster(self) -> Any:
        return SimpleNamespace(
            resources=SimpleNamespace(get=self._list_guests),
            nextid=SimpleNamespace(get=self._next_id),
        )

    def _list_guests(self, **_params: Any) -> list[dict[str, Any]]:
        self._check_reachable()
        return [
            {**guest, **self.listed_as.get(vmid, {})}
            for vmid, guest in self.guests.items()
        ]

    def _next_id(self, vmid: int | None = None) -> str:
        self._check_reachable()
        if vmid is not None:
            if vmid in self.guests:
                raise ResourceException(
                    400,
                    "Bad Request",
                    "Parameter verification failed.",
                    errors={"vmid": f"guest ID {vmid} is already in use"},
                )
            return str(vmid)
        candidate = 100
        while candidate in self.guests or candidate < VMID:
            candidate += 1
        return str(candidate)

    def nodes(self, _node: str) -> Any:
        return SimpleNamespace(
            qemu=lambda vmid: _FakeGuest(self, vmid, "qemu"),
            lxc=_FakeLxcCollection(self),
            tasks=_FakeTasks(self),
        )


class _FakeLxcCollection:
    def __init__(self, pve: FakePve) -> None:
        self.pve = pve

    def __call__(self, vmid: int) -> _FakeGuest:
        return _FakeGuest(self.pve, vmid, "lxc")

    def create(self, **config: Any) -> str:
        vmid = int(config["vmid"])
        return self.pve.submit(
            "vzcreate",
            vmid,
            lambda: self.pve.add_guest(vmid, config["hostname"], guest_type="lxc"),
        )


class _FakeTasks:
    def __init__(self, pve: FakePve) -> None:
        self.pve = pve

    def get(self, **params: Any) -> list[dict[str, Any]]:
        self.pve._check_reachable()
        assert params["source"] == "active"
        return [
            {"upid": upid, "type": task["type"], "id": task["id"], "status": "RUNNING"}
            for upid, task in self.pve.tasks.items()
            if "exitstatus" not in task
        ]

    def __call__(self, upid: str) -> Any:
        def status() -> dict[str, Any]:
            self.pve._check_reachable()
            task = self.pve.tasks.get(upid)
            if task is None:
                raise ResourceException(
                    400, "Bad Request", "", errors={"upid": "no such task"}
                )
            if "exitstatus" not in task:
                return {"status": "running"}
            return {"status": "stopped", "exitstatus": task["exitstatus"]}

        return SimpleNamespace(
            status=SimpleNamespace(get=status), log=SimpleNamespace(get=lambda: [])
        )


class _FakeSnapshots:
    def __init__(self, pve: FakePve, vmid: int, prefix: str) -> None:
        self.pve = pve
        self.vmid = vmid
        self.prefix = prefix

    def get(self) -> list[dict[str, Any]]:
        return [*self.pve.guests[self.vmid].get("snapshots", []), {"name": "current"}]

    def post(self, **_params: Any) -> str:
        return self.pve.submit(f"{self.prefix}snapshot", self.vmid)

    def __call__(self, _snapname: str) -> Any:
        return SimpleNamespace(
            delete=lambda **_: self.pve.submit(f"{self.prefix}delsnapshot", self.vmid)
        )


class _FakeGuest:
    def __init__(self, pve: FakePve, vmid: int, guest_type: str) -> None:
        self.pve = pve
        self.vmid = vmid
        self.guest_type = guest_type
        prefix = "vz" if guest_type == "lxc" else "qm"
        self.config = SimpleNamespace(get=self._get_config, put=self._put_config)
        self.status = SimpleNamespace(
            current=SimpleNamespace(get=lambda: {"status": pve.guests[vmid]["status"]}),
            start=SimpleNamespace(
                post=lambda **_: pve.submit(
                    f"{prefix}start", vmid, lambda: self._set_status("running")
                )
            ),
            stop=SimpleNamespace(
                post=lambda **_: pve.submit(
                    f"{prefix}stop", vmid, lambda: self._set_status("stopped")
                )
            ),
        )
        self.clone = SimpleNamespace(post=self._clone)
        self.snapshot = _FakeSnapshots(pve, vmid, prefix)
        self.resize = SimpleNamespace(
            put=lambda **_: pve.submit("resize", vmid),
        )

    def _set_status(self, status: str) -> None:
        self.pve.guests[self.vmid]["status"] = status

    def _get_config(self) -> dict[str, Any]:
        return dict(self.pve.guests[self.vmid]["config"])

    def _put_config(self, **params: Any) -> None:
        self.pve.calls.append(("config", self.vmid))
        if "config" in self.pve.fail_with:
            raise self.pve.fail_with["config"]
        config = self.pve.guests[self.vmid]["config"]
        for key in str(params.pop("delete", "")).split(","):
            config.pop(key, None)
        config.update(params)

    def _clone(self, **params: Any) -> str:
        source = self.pve.guests[self.vmid]
        new_vmid = int(params["newid"])
        name = params.get("name") or params.get("hostname")

        def create() -> None:
            self.pve.add_guest(new_vmid, name, guest_type=self.guest_type)
            # PVE 把來源的設定原樣抄過去，包含 protection；名稱換成新的
            name_key = "hostname" if self.guest_type == "lxc" else "name"
            self.pve.guests[new_vmid]["config"] = {**source["config"], name_key: name}

        kind = "vzclone" if self.guest_type == "lxc" else "qmclone"
        return self.pve.submit(kind, self.vmid, create)

    def delete(self, **_params: Any) -> str:
        guest = self.pve.guests[self.vmid]
        if str(guest["config"].get("protection", "0")) == "1":
            raise ResourceException(
                500, "error", "can't remove - protection mode enabled"
            )
        if guest["status"] == "running":
            raise ResourceException(500, "error", "VM is running - destroy failed")
        return self.pve.submit(
            "destroy", self.vmid, lambda: self.pve.guests.pop(self.vmid)
        )


# ─── fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def empty_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """建好所有資料表的空資料庫；每個測試複製一份，比各自建表快得多。"""
    path = tmp_path_factory.mktemp("lease-recovery") / "empty.db"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    return path


@pytest.fixture
def engine(
    tmp_path: Path, empty_database: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    # 用檔案而不是共用連線的記憶體資料庫：租約靠獨立交易運作，要有真的多條連線
    path = shutil.copy(empty_database, tmp_path / "lease-recovery.db")
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"check_same_thread": False}
    )
    # next_vmid 與心跳自己開應用程式資料庫
    monkeypatch.setattr(core_db, "engine", engine)
    yield engine
    engine.dispose()


@pytest.fixture
def pve(monkeypatch: pytest.MonkeyPatch) -> FakePve:
    fake = FakePve()
    for module in (operations, proxmox_client):
        monkeypatch.setattr(module, "get_proxmox_api_for_node", lambda _node: fake)
        monkeypatch.setattr(module, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(operations, "get_proxmox_api", lambda _connection: fake)
    monkeypatch.setattr(operations, "_connection_keys", lambda: [1])
    monkeypatch.setattr(reconcile, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection: SimpleNamespace(task_check_interval=0.001),
    )
    return fake


@pytest.fixture
def quick_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """長任務的等待上限縮到幾毫秒，讓「等到逾時」不必真的等。"""
    monkeypatch.setattr(settings, "PVE_LONG_TASK_TIMEOUT_SECONDS", 0.01)


def _row(engine: Engine, vmid: int = VMID) -> ResourceOperationLease | None:
    with Session(engine) as session:
        return session.get(ResourceOperationLease, vmid)


def _fences(engine: Engine, vmid: int = VMID) -> list[dict[str, Any]]:
    row = _row(engine, vmid)
    return json.loads(row.pending_tasks) if row is not None else []


def _elapse(engine: Engine, seconds: float, vmid: int = VMID) -> None:
    """過了 ``seconds`` 秒：把資料列上的時間往前撥。"""
    with Session(engine) as session:
        row = session.get(ResourceOperationLease, vmid)
        assert row is not None
        row.expires_at = row.expires_at - timedelta(seconds=seconds)
        fences = json.loads(row.pending_tasks)
        for fence in fences:
            if fence.get("submitted_at"):
                fence["submitted_at"] = (
                    datetime.fromisoformat(fence["submitted_at"])
                    - timedelta(seconds=seconds)
                ).isoformat()
        row.pending_tasks = json.dumps(fences)
        session.add(row)
        session.commit()


def _insert_lease(
    engine: Engine,
    fences: list[dict[str, Any]],
    *,
    vmid: int = VMID,
    expired_for: float = 0.0,
) -> None:
    """別的行程留下來的租約。"""
    with Session(engine) as session:
        session.add(
            ResourceOperationLease(
                vmid=vmid,
                operation="provision",
                owner="gone",
                expires_at=datetime.now(UTC) - timedelta(seconds=expired_for),
                pending_tasks=json.dumps(fences),
            )
        )
        session.commit()


def _fence(**fields: Any) -> dict[str, Any]:
    return {
        "fence_id": "f1",
        "task_id": "",
        "node": NODE,
        "unknown": True,
        "active_wait": False,
        "owner": "gone",
        "operation": "provision",
        "context_active": False,
        "submitted_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        **fields,
    }


def _settle(engine: Engine) -> None:
    with Session(engine) as session:
        leases.settle_abandoned_leases(session)


def _acquire(engine: Engine, vmid: int = VMID) -> bool:
    with Session(engine) as session:
        return leases.acquire(session, vmid, "snapshot", "next-owner", 60)


def _clone(vmid: int = VMID, name: str = "student-vm") -> None:
    operations.clone_vm(NODE, TEMPLATE, newid=vmid, name=name, full=1)


def _reserve_ip(engine: Engine, vmid: int = VMID, **fields: Any) -> None:
    with Session(engine) as session:
        session.add(
            IpAllocation(ip_address="10.0.0.37", purpose="vm", vmid=vmid, **fields)
        )
        session.commit()


def _ip_vmid(engine: Engine) -> int | None:
    with Session(engine) as session:
        return session.exec(select(IpAllocation.vmid)).first()


def _user(session: Session) -> User:
    user = User(email="owner@example.com", hashed_password="x", role=UserRole.student)
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


# ─── 送出失敗：任務有沒有開始─────────────────────────


def _requests_error(reason: Exception) -> requests.exceptions.ConnectionError:
    retry_error = MaxRetryError(None, "/api2/json", reason)  # type: ignore[arg-type]
    return requests.exceptions.ConnectionError(retry_error)


NEVER_STARTED = [
    pytest.param(ALREADY_RUNNING, id="refused-500"),
    pytest.param(ResourceException(400, "Bad Request", "invalid"), id="refused-400"),
    pytest.param(
        ResourceException(403, "Forbidden", "no permission"), id="refused-403"
    ),
    pytest.param(ResourceException(595, "Connection refused", ""), id="proxy-refused"),
    pytest.param(
        _requests_error(NewConnectionError(None, "refused")),  # type: ignore[arg-type]
        id="connection-refused",
    ),
    pytest.param(
        requests.exceptions.ConnectTimeout(
            MaxRetryError(None, "/", ConnectTimeoutError("timed out"))  # type: ignore[arg-type]
        ),
        id="connect-timeout",
    ),
    pytest.param(AuthenticationError("no ticket"), id="no-ticket"),
]
MAY_HAVE_STARTED = [
    pytest.param(requests.exceptions.ReadTimeout("read timed out"), id="read-timeout"),
    pytest.param(
        requests.exceptions.ConnectionError(ProtocolError("aborted")), id="aborted"
    ),
    pytest.param(ACTIVE_LOCK_TIMEOUT, id="active-lock"),
    pytest.param(
        ResourceException(596, "Connection timed out", ""), id="proxy-timeout"
    ),
    pytest.param(ResourceException(502, "Bad Gateway", ""), id="bad-gateway"),
    pytest.param(ResourceException(504, "Gateway Timeout", ""), id="gateway-timeout"),
    pytest.param(ResourceException(408, "Request Timeout", ""), id="request-timeout"),
    pytest.param(RuntimeError("something else"), id="unclassified"),
]


@pytest.mark.parametrize("error", NEVER_STARTED)
def test_task_never_started_for_definite_refusals(error: Exception) -> None:
    assert task_never_started(error) is True


@pytest.mark.parametrize("error", MAY_HAVE_STARTED)
def test_ambiguous_failures_are_not_refusals(error: Exception) -> None:
    assert task_never_started(error) is False


@pytest.mark.parametrize("error", NEVER_STARTED)
def test_refused_submission_leaves_the_machine_usable(
    engine: Engine, pve: FakePve, error: Exception
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.fail_with["qmstart"] = error

    with Session(engine) as session:
        with leases.lease(session, VMID, "resource_control"):
            with pytest.raises(type(error)):
                operations.control(NODE, VMID, "qemu", "start")
            # 同一個操作裡還能收尾：建機失敗的回滾就是這樣刪機器的
            assert leases.has_unresolved_tasks() is False
            leases.ensure_current_owner(session, VMID)
            operations.delete_resource(NODE, VMID, "qemu")

    assert VMID not in pve.guests
    assert _row(engine) is None
    assert _acquire(engine) is True


@pytest.mark.parametrize("error", MAY_HAVE_STARTED)
def test_ambiguous_submission_keeps_the_fence(
    engine: Engine, pve: FakePve, error: Exception
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.fail_with["qmstart"] = error

    with Session(engine) as session:
        with leases.lease(session, VMID, "resource_control"):
            with pytest.raises(type(error)):
                operations.control(NODE, VMID, "qemu", "start")
            assert leases.has_unresolved_tasks() is True

    assert [fence["unknown"] for fence in _fences(engine)] == [True]
    assert _acquire(engine) is False


def test_task_that_fails_after_it_started_is_not_a_refusal(
    engine: Engine, pve: FakePve
) -> None:
    """已經拿到 UPID 之後的錯誤不能當成「沒有任務」。"""
    pve.add_guest(VMID, "student-vm")
    pve.hold.add("qmstart")

    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, VMID, "resource_control"):
                operations.control(
                    NODE, VMID, "qemu", "start", wait_timeout_seconds=0.01
                )

    assert [fence["unknown"] for fence in _fences(engine)] == [False]


def test_unreachable_node_fails_before_a_fence_is_written(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(_node: str) -> None:
        raise ProxmoxError("no usable host")

    monkeypatch.setattr(operations, "get_proxmox_api_for_node", unavailable)
    with Session(engine) as session:
        for operation in (
            lambda: operations.control(NODE, VMID, "qemu", "start"),
            lambda: operations.delete_resource(NODE, VMID, "qemu"),
            lambda: operations.resize_disk(NODE, VMID, "qemu", "scsi0", "20G"),
            lambda: operations.create_snapshot(NODE, VMID, "qemu", snapname="before"),
            lambda: operations.delete_snapshot(NODE, VMID, "qemu", "before"),
            lambda: operations.rollback_snapshot(NODE, VMID, "qemu", "before"),
            lambda: operations.migrate_vm(
                NODE, VMID, target="pve2", with_local_disks=True, timeout_seconds=60
            ),
        ):
            with leases.lease(session, VMID, "resource_control"):
                with pytest.raises(ProxmoxError, match="no usable host"):
                    operation()
            assert _row(engine) is None


# ─── 等待上限────────────────────────────────────────


class _FakeClock:
    """``time.sleep`` 直接把時間往前推的時鐘。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.on_tick: Callable[[float], None] = lambda _elapsed: None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.on_tick(self.now - 1000.0)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, pve: FakePve) -> _FakeClock:
    fake = _FakeClock()
    monkeypatch.setattr(proxmox_client, "time", fake)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection: SimpleNamespace(task_check_interval=2),
    )

    def finish_when_due(elapsed: float) -> None:
        if elapsed >= 40 * 60:
            pve.finish_all()

    fake.on_tick = finish_when_due
    return fake


def test_forty_minute_clone_succeeds_and_keeps_its_lease(
    engine: Engine, pve: FakePve, clock: _FakeClock
) -> None:
    pve.hold.add("qmclone")
    renewals: list[float] = []

    with Session(engine) as session:
        with leases.lease(
            session, VMID, "provision", ttl_seconds=leases.GPU_APPLY_TTL_SECONDS
        ):
            with operations.task_poll_hook(lambda: renewals.append(clock.now)):
                _clone()
            assert leases.has_unresolved_tasks() is False

    assert clock.now - 1000.0 >= 40 * 60
    assert pve.guests[VMID]["name"] == "student-vm"
    assert "protection" not in pve.guests[VMID]["config"]
    # 每次詢問進度都續租，間隔遠小於續租後的有效時間
    gaps = [
        later - earlier for earlier, later in zip(renewals, renewals[1:], strict=False)
    ]
    assert max(gaps) <= leases.POLL_RENEW_SECONDS < leases.POLL_TTL_SECONDS
    assert _row(engine) is None


def test_power_action_still_gives_up_after_five_minutes(
    engine: Engine, pve: FakePve, clock: _FakeClock
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.hold.add("qmstart")

    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(
                session,
                VMID,
                "resource_control",
                ttl_seconds=leases.GPU_APPLY_TTL_SECONDS,
            ):
                operations.control(NODE, VMID, "qemu", "start")

    assert 290 <= clock.now - 1000.0 <= 310


@pytest.mark.parametrize(
    "operation",
    [
        lambda: operations.clone_vm(NODE, TEMPLATE, newid=VMID, name="a"),
        lambda: operations.clone_lxc(NODE, TEMPLATE, newid=VMID, hostname="a"),
        lambda: operations.create_lxc(NODE, vmid=VMID, hostname="a"),
        lambda: operations.resize_disk(NODE, VMID, "qemu", "scsi0", "20G"),
        lambda: operations.rollback_snapshot(NODE, VMID, "qemu", "before"),
        lambda: operations.create_backup(NODE, VMID, "nas", mode="stop", notes=""),
        lambda: operations.restore_backup(NODE, VMID, "qemu", "nas:backup/a"),
    ],
    ids=[
        "clone_vm",
        "clone_lxc",
        "create_lxc",
        "resize",
        "rollback_snapshot",
        "create_backup",
        "restore_backup",
    ],
)
def test_disk_sized_tasks_use_the_long_limit(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    operation: Callable[[], object],
) -> None:
    from unittest.mock import MagicMock

    limits: list[object] = []
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", MagicMock())
    monkeypatch.setattr(operations, "_clear_inherited_template_marks", lambda *_: None)
    monkeypatch.setattr(
        operations,
        "basic_blocking_task_status",
        lambda _node, _task, **kwargs: limits.append(kwargs["timeout_seconds"]) or {},
    )

    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            operation()

    assert limits == [settings.PVE_LONG_TASK_TIMEOUT_SECONDS]
    assert settings.PVE_LONG_TASK_TIMEOUT_SECONDS >= 3600


def _register(engine: Engine, vmid: int, user_id: uuid.UUID) -> None:
    with Session(engine) as session:
        session.add(
            Resource(
                vmid=vmid,
                user_id=user_id,
                environment_type="lab",
                created_at=datetime.now(UTC) - timedelta(days=90),
            )
        )
        session.commit()


def test_scheduled_snapshot_cleanup_is_not_held_up_by_a_stuck_snapshot(
    engine: Engine, pve: FakePve, clock: _FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排程逐一等每個任務：一個刪不完的快照不能讓建機、關機、反挖礦停好幾個小時。"""
    monkeypatch.setattr(snapshot_cleanup_service._cursor, "vmid", 0)
    monkeypatch.setattr(
        snapshot_cleanup_service,
        "_get_config",
        lambda _session: SimpleNamespace(
            snapshot_cleanup_enabled=True, snapshot_retention_days=7
        ),
    )
    monkeypatch.setattr(
        snapshot_cleanup_service.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: pve.guests,
    )
    with Session(engine) as session:
        user_id = _user(session).id
    pve.add_guest(VMID, "student-vm")
    pve.guests[VMID]["snapshots"] = [{"name": "before", "snaptime": 1}]
    _register(engine, VMID, user_id)
    pve.hold.add("qmdelsnapshot")
    clock.on_tick = lambda _elapsed: None

    assert snapshot_cleanup_service.process_snapshot_cleanup() == 0

    assert pve.called("qmdelsnapshot") == [VMID]
    assert clock.now - 1000.0 <= 310
    # 放手之後 PVE 把它刪完，機器照樣可以再操作
    assert _acquire(engine) is False
    pve.finish_all()
    assert _acquire(engine) is True


def test_snapshot_endpoint_does_not_occupy_its_thread_for_hours(
    engine: Engine, pve: FakePve, clock: _FakeClock
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.hold.add("qmsnapshot")
    clock.on_tick = lambda _elapsed: None

    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(
                session, VMID, "snapshot", ttl_seconds=leases.GPU_APPLY_TTL_SECONDS
            ):
                operations.create_snapshot(NODE, VMID, "qemu", snapname="before")

    assert clock.now - 1000.0 <= 310


@pytest.fixture
def queued_deletion(engine: Engine, pve: FakePve) -> uuid.UUID:
    """一台關著的機器和它的刪除單。"""
    with Session(engine) as session:
        user_id = _user(session).id
    pve.add_guest(VMID, "student-vm")
    _register(engine, VMID, user_id)
    with Session(engine) as session:
        request = DeletionRequest(
            user_id=user_id,
            vmid=VMID,
            resource_vmid=VMID,
            name="student-vm",
            node=NODE,
            resource_type="qemu",
            created_at=datetime.now(UTC),
        )
        session.add(request)
        session.commit()
        return request.id


def _deletion_status(engine: Engine, request_id: uuid.UUID) -> DeletionRequestStatus:
    with Session(engine) as session:
        request = session.get(DeletionRequest, request_id)
        assert request is not None
        return request.status


def test_deletion_that_takes_fifteen_minutes_succeeds(
    engine: Engine, pve: FakePve, clock: _FakeClock, queued_deletion: uuid.UUID
) -> None:
    pve.hold.add("destroy")
    clock.on_tick = lambda elapsed: pve.finish_all() if elapsed >= 900 else None

    deletion_service.process_one_request(queued_deletion, max_retries=0)

    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.completed
    assert VMID not in pve.guests
    assert _row(engine) is None


def test_scheduled_deletion_lets_go_before_the_queue_calls_it_dead(
    engine: Engine, pve: FakePve, clock: _FakeClock, queued_deletion: uuid.UUID
) -> None:
    """刪除滿 30 分鐘就會被當成中斷而重跑：等待要在那之前結束，不能等 4 小時。"""
    from app.infrastructure.queue import registry
    from app.services.resource import tasks  # noqa: F401  (registers the task)

    _handler, job_limit = registry._registry[deletion_service.TASK_DELETE]
    pve.hold.add("destroy")
    clock.on_tick = lambda _elapsed: None

    with Session(engine) as session:
        deletion_service.process_pending_deletions(session)

    # 留 5 分鐘以上給刪除前的關機
    assert clock.now - 1000.0 <= job_limit - 300
    assert _deletion_status(engine, queued_deletion) == DeletionRequestStatus.failed
    # PVE 還在刪：機器擋著不讓別人動，刪完之後才放行
    assert _acquire(engine) is False
    pve.finish_all()
    assert _acquire(engine) is True


def test_waiting_shortens_the_lease_and_completion_does_not_restore_it(
    engine: Engine, pve: FakePve
) -> None:
    """等 PVE 時行程被砍，機器不能跟著被鎖兩個多小時；任務完成後也不能恢復長期限。

    完成後接著跑的 SSH／資料庫步驟沒有輪詢續租，恢復 7800 秒會讓行程死在
    兩個 PVE 任務之間時，機器被鎖兩個多小時。
    """
    during: list[float] = []

    def remaining() -> float:
        row = _row(engine)
        assert row is not None
        return (row.expires_at.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()

    with Session(engine) as session:
        with leases.lease(
            session, VMID, "provision", ttl_seconds=leases.GPU_APPLY_TTL_SECONDS
        ):
            # 取得租約當下也只能看到上限內的期限
            assert remaining() <= leases.POLL_TTL_SECONDS
            with operations.task_poll_hook(lambda: during.append(remaining())):
                _clone()
            after = remaining()

    assert during and max(during) <= leases.POLL_TTL_SECONDS
    assert 0 < after <= leases.POLL_TTL_SECONDS


# ─── 行程中斷後的接手──────────────────────────────────────────────


def _killed_during(pve: FakePve, engine: Engine, kind: str = "qmstart") -> str:
    """行程在等任務時被砍：圍欄停在 ``context_active``、``active_wait``。"""
    upid = pve.submit(kind, VMID)
    _insert_lease(
        engine,
        [_fence(task_id=upid, unknown=False, active_wait=True, context_active=True)],
        expired_for=1,
    )
    return upid


def test_killed_context_is_taken_over_only_after_the_grace(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(VMID, "student-vm")
    _killed_during(pve, engine)

    # 剛過期還不能證明原本的行程已經不在
    assert _acquire(engine) is False
    _elapse(engine, leases.CONTEXT_GRACE_SECONDS - 60)
    assert _acquire(engine) is False

    _elapse(engine, 120)
    assert _acquire(engine) is True
    row = _row(engine)
    assert row is not None and row.owner == "next-owner"


def test_killed_context_with_a_running_task_stays_fenced(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.hold.add("qmstart")
    upid = _killed_during(pve, engine)
    _elapse(engine, 24 * 3600)
    assert _acquire(engine) is False

    pve.finish(upid)
    assert _acquire(engine) is True


def test_fence_survives_while_pve_cannot_be_asked(engine: Engine, pve: FakePve) -> None:
    pve.add_guest(VMID, "student-vm")
    _killed_during(pve, engine)
    _elapse(engine, 24 * 3600)

    pve.unreachable = True
    assert _acquire(engine) is False
    pve.unreachable = False
    assert _acquire(engine) is True


def test_stalled_context_cannot_continue_after_it_was_declared_dead(
    engine: Engine, pve: FakePve
) -> None:
    """卡住十多分鐘的行程醒來後，不能在別人的租約底下再送任務。"""
    pve.add_guest(VMID, "student-vm")

    with Session(engine) as session:
        with leases.lease(session, VMID, "resource_control", owner="stalled"):
            _elapse(engine, leases.DEFAULT_TTL_SECONDS + leases.CONTEXT_GRACE_SECONDS)
            # 還沒有人接手，過期的行程也不能再送
            with pytest.raises(ConflictError):
                operations.control(NODE, VMID, "qemu", "start")
            assert _acquire(engine) is True
            with pytest.raises(ConflictError):
                operations.control(NODE, VMID, "qemu", "start")

    assert pve.called("qmstart") == []
    row = _row(engine)
    assert row is not None and row.owner == "next-owner"


def test_wait_that_outlived_its_lease_does_not_report_success(
    engine: Engine, pve: FakePve
) -> None:
    """等到任務結束時租約已經丟了：呼叫端不能接著寫，複製出來的機器也不能遺失。"""
    pve.hold.add("qmclone")

    def lose_the_lease() -> None:
        _elapse(engine, leases.POLL_TTL_SECONDS + 1)
        pve.finish_all()

    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            with operations.task_poll_hook(lose_the_lease):
                with pytest.raises(ConflictError):
                    _clone()

    assert [fence["creates"]["name"] for fence in _fences(engine)] == ["student-vm"]


def test_task_pve_no_longer_remembers_counts_as_finished(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(VMID, "student-vm")
    _insert_lease(
        engine, [_fence(task_id="UPID:pve1:rotated", unknown=False)], expired_for=1
    )
    assert _acquire(engine) is True


def test_other_errors_about_a_task_do_not_count_as_finished(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(_node: str, _task: str) -> dict:
        raise ResourceException(403, "Forbidden", "permission check failed")

    pve.add_guest(VMID, "student-vm")
    monkeypatch.setattr(leases, "_task_status", denied)
    _insert_lease(engine, [_fence(task_id="UPID:x", unknown=False)], expired_for=1)
    assert _acquire(engine) is False


# ─── 結果不明的圍欄自己會清掉─────────────────────────


def test_unknown_fence_is_not_settled_before_pve_had_time(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.fail_with["qmstart"] = requests.exceptions.ReadTimeout("read timed out")
    with Session(engine) as session:
        with leases.lease(session, VMID, "resource_control"):
            with pytest.raises(requests.exceptions.ReadTimeout):
                operations.control(NODE, VMID, "qemu", "start")

    assert _acquire(engine) is False
    _elapse(engine, reconcile.UNKNOWN_SETTLE_SECONDS)
    assert _acquire(engine) is True


@pytest.mark.parametrize(
    ("task_type", "task_id", "blocks"),
    [
        ("qmstart", "137", True),
        ("imgdel", "137@local-lvm", True),
        ("vncproxy", "137", False),
        ("qmstart", "1137", False),
        ("qmclone", "900", False),
    ],
)
def test_unknown_fence_waits_for_tasks_on_the_same_machine(
    engine: Engine, pve: FakePve, task_type: str, task_id: str, blocks: bool
) -> None:
    pve.add_guest(VMID, "student-vm")
    pve.tasks["UPID:other"] = {
        "type": task_type,
        "id": task_id,
        "effect": lambda: None,
    }
    _insert_lease(engine, [_fence()], expired_for=1)
    assert _acquire(engine) is not blocks


LEGACY_FENCE = {
    "task_id": "",
    "node": "",
    "unknown": True,
    "active_wait": False,
    "context_active": False,
    "legacy": True,
}


@pytest.mark.parametrize("guest_exists", [True, False])
def test_legacy_fence_without_a_node_is_settled(
    engine: Engine, pve: FakePve, guest_exists: bool
) -> None:
    """升版時回填的圍欄沒有節點也沒有時間，一樣要能自己解除。"""
    if guest_exists:
        pve.add_guest(VMID, "student-vm")
    _insert_lease(engine, [LEGACY_FENCE], expired_for=reconcile.UNKNOWN_SETTLE_SECONDS)
    assert _acquire(engine) is True


def test_legacy_fence_waits_for_any_running_clone(engine: Engine, pve: FakePve) -> None:
    """改版前沒記下在做什麼，正在跑的複製可能就是在建這一台。"""
    pve.add_guest(VMID, "student-vm")
    pve.hold.add("qmclone")
    upid = pve.submit("qmclone", TEMPLATE)
    _insert_lease(engine, [LEGACY_FENCE], expired_for=reconcile.UNKNOWN_SETTLE_SECONDS)
    assert _acquire(engine) is False
    pve.finish(upid)
    assert _acquire(engine) is True


# ─── VMID 配發──────────────────────────────────────────────


def test_failed_clone_does_not_block_the_next_creation(
    engine: Engine, pve: FakePve
) -> None:
    """137 送出後斷線，下一台要拿到 138，不能一直撞在 137。"""
    pve.fail_with["qmclone"] = requests.exceptions.ReadTimeout("read timed out")
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            with pytest.raises(requests.exceptions.ReadTimeout):
                _clone()
    assert pve._next_id() == str(VMID)

    pve.fail_with.clear()
    with Session(engine) as session:
        new_vmid = provisioning_service.allocate_free_vmid(session)
        assert new_vmid == VMID + 1
        with leases.lease(session, new_vmid, "provision"):
            _clone(new_vmid, "second-vm")
    assert pve.guests[VMID + 1]["name"] == "second-vm"

    # 過一陣子確認 137 真的沒建出來，號碼就能再用
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert _row(engine) is None
    with Session(engine) as session:
        assert provisioning_service.allocate_free_vmid(session) == VMID


@pytest.mark.parametrize(
    ("fences", "expired_for", "blocked"),
    [
        ([], -60, True),
        ([], 60, False),
        ([_fence()], 24 * 3600, True),
    ],
    ids=["held", "expired", "expired-but-fenced"],
)
def test_allocation_skips_vmids_that_cannot_be_leased(
    engine: Engine,
    pve: FakePve,
    monkeypatch: pytest.MonkeyPatch,
    fences: list[dict[str, Any]],
    expired_for: float,
    blocked: bool,
) -> None:
    _insert_lease(engine, fences, expired_for=expired_for)
    assert (VMID in operations._db_claimed_vmids()) is blocked
    assert (operations.next_vmid() == VMID) is not blocked

    # allocate_free_vmid 自己也檢查，不只靠 next_vmid
    monkeypatch.setattr(operations, "next_vmid", lambda: VMID)
    with Session(engine) as session:
        assert provisioning_service.allocate_free_vmid(session) == (
            VMID + 1 if blocked else VMID
        )


def test_settling_skips_rows_it_cannot_settle(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一筆壞掉的紀錄不能讓別人的建機失敗，也不能擋住其他筆。"""
    _insert_lease(engine, [_fence()], expired_for=1)
    _insert_lease(engine, [_fence()], vmid=138, expired_for=1)
    real = leases._reconcile_pending_tasks

    def broken_for_137(
        lease_session: Session, *, vmid: int, pending: list, **kwargs: object
    ) -> object:
        if vmid == VMID:
            raise RuntimeError("unexpected")
        return real(lease_session, vmid=vmid, pending=pending, **kwargs)

    monkeypatch.setattr(leases, "_reconcile_pending_tasks", broken_for_137)
    _settle(engine)
    assert _row(engine, VMID) is not None
    assert _row(engine, 138) is None


# ─── 建到一半的機器──────────────────────────────────


def _time_out_a_clone(engine: Engine, pve: FakePve) -> None:
    pve.hold.add("qmclone")
    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, VMID, "provision"):
                _clone()


def test_timed_out_clone_is_deleted_once_pve_is_done(
    engine: Engine, pve: FakePve, quick_timeout: None
) -> None:
    _reserve_ip(engine)
    _time_out_a_clone(engine, pve)

    # 複製還在跑：不動它、不放 IP
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert pve.called("destroy") == []
    assert _ip_vmid(engine) == VMID

    pve.finish_all()
    assert VMID in pve.guests
    _settle(engine)
    # 機器帶著範本的 protection，照樣要刪得掉
    assert VMID not in pve.guests
    assert _ip_vmid(engine) == VMID

    # 下一輪確認機器真的不在了，才放掉 IP 與 VMID
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_reserved_ip_goes_back_to_its_reservation(
    engine: Engine, pve: FakePve, quick_timeout: None
) -> None:
    _reserve_ip(engine, reservation_key="class:1:student:2")
    _time_out_a_clone(engine, pve)
    pve.finish_all()
    _elapse(engine, 24 * 3600)
    _settle(engine)
    _settle(engine)

    with Session(engine) as session:
        allocation = session.exec(select(IpAllocation)).one()
        assert allocation.vmid is None
        assert allocation.reservation_key == "class:1:student:2"


def test_same_vmid_cannot_be_cloned_again_while_the_first_is_unsettled(
    engine: Engine, pve: FakePve, quick_timeout: None
) -> None:
    """clone_service 的「失敗就用同一個 VMID 再複製一次」不能在結果不明時發生。"""
    pve.hold.add("qmclone")
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            with pytest.raises(TimeoutError):
                _clone()
            with pytest.raises(ConflictError, match=str(VMID)):
                _clone()
    assert len(pve.called("qmclone")) == 1


def test_failed_clone_can_be_retried_with_the_same_vmid(
    engine: Engine, pve: FakePve
) -> None:
    """任務確定失敗（不是結果不明）時，退回別的方式再複製仍然可行。"""
    pve.hold.add("qmclone")
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):

            def fail_the_task() -> None:
                for upid, task in pve.tasks.items():
                    if "exitstatus" not in task:
                        pve.finish(upid, "clone failed: storage is not shared")

            with operations.task_poll_hook(fail_the_task):
                with pytest.raises(PveTaskFailedError):
                    _clone()
            pve.hold.clear()
            _clone()
    assert VMID in pve.guests
    assert _row(engine) is None


def _left_behind(engine: Engine, pve: FakePve, **guest: Any) -> None:
    """行程中斷，PVE 之後把機器建完了。"""
    pve.add_guest(VMID, guest.pop("name", "student-vm"), **guest)
    _insert_lease(
        engine,
        [
            _fence(
                context_active=True,
                creates={
                    "resource_type": "qemu",
                    "name": "student-vm",
                    "source_vmid": TEMPLATE,
                },
            )
        ],
        expired_for=leases.CONTEXT_GRACE_SECONDS + 1,
    )


def test_machine_left_by_a_killed_process_is_deleted(
    engine: Engine, pve: FakePve
) -> None:
    _left_behind(engine, pve)
    _settle(engine)
    assert VMID not in pve.guests
    _settle(engine)
    assert _row(engine) is None


def test_unknown_clone_waits_for_running_clones_of_the_same_template(
    engine: Engine, pve: FakePve
) -> None:
    pve.hold.add("qmclone")
    upid = pve.submit("qmclone", TEMPLATE)
    _left_behind(engine, pve)
    _settle(engine)
    assert VMID in pve.guests
    pve.finish(upid)
    _settle(engine)
    assert VMID not in pve.guests


@pytest.mark.parametrize(
    "guest",
    [
        {"name": "someone-elses"},
        {"status": "running"},
        {"guest_type": "lxc"},
    ],
    ids=["other-name", "running", "other-type"],
)
def test_unrecognized_machine_is_never_deleted(
    engine: Engine, pve: FakePve, guest: dict[str, Any]
) -> None:
    _reserve_ip(engine)
    _left_behind(engine, pve, **guest)
    _settle(engine)
    _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _row(engine) is None
    assert _ip_vmid(engine) == VMID


@pytest.mark.parametrize("claim", ["resource", "trashed-resource", "request"])
def test_claimed_machine_is_never_deleted(
    engine: Engine, pve: FakePve, claim: str
) -> None:
    _reserve_ip(engine)
    _left_behind(engine, pve)
    with Session(engine) as session:
        user = _user(session)
        if claim == "request":
            session.add(
                VMRequest(
                    user_id=user.id,
                    reason="lab",
                    resource_type="vm",
                    hostname="student-vm",
                    status=VMRequestStatus.approved,
                    vmid=VMID,
                    created_at=datetime.now(UTC),
                )
            )
        else:
            session.add(
                Resource(
                    vmid=VMID,
                    user_id=user.id,
                    environment_type="lab",
                    created_at=datetime.now(UTC),
                    trashed_at=(
                        datetime.now(UTC) if claim == "trashed-resource" else None
                    ),
                )
            )
        session.commit()

    _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _row(engine) is None
    assert _ip_vmid(engine) == VMID


def test_offline_node_keeps_the_record(engine: Engine, pve: FakePve) -> None:
    _left_behind(engine, pve, status="unknown")
    _settle(engine)
    assert pve.called("destroy") == []
    assert _fences(engine)


def test_failed_deletion_is_retried_with_a_growing_delay(
    engine: Engine, pve: FakePve
) -> None:
    _left_behind(engine, pve)
    pve.fail_with["destroy"] = ResourceException(500, "error", "storage is busy")
    _settle(engine)
    _settle(engine)
    assert len(pve.called("destroy")) == 1
    assert _fences(engine)[0]["reclaim_attempts"] == 1

    _elapse(engine, 601)
    _settle(engine)
    assert len(pve.called("destroy")) == 2
    _elapse(engine, 601)
    _settle(engine)
    assert len(pve.called("destroy")) == 2

    _elapse(engine, 601)
    pve.fail_with.clear()
    _settle(engine)
    assert VMID not in pve.guests


def test_only_one_process_removes_the_machine(engine: Engine, pve: FakePve) -> None:
    """兩個行程同時對帳到同一筆：搶輸的不能再送一次刪除。"""
    _left_behind(engine, pve)
    pve.hold.add("destroy")
    row = _row(engine)
    assert row is not None
    with Session(engine) as session:
        for _process in range(2):
            leases._reclaim_abandoned_guest(
                session,
                vmid=VMID,
                owner="gone",
                operation="provision",
                expected=row.pending_tasks,
                item=json.loads(row.pending_tasks)[0],
                guest=pve.guests[VMID],
            )
    assert pve.called("destroy") == [VMID]


_CREATES_STUDENT_VM = {
    "resource_type": "qemu",
    "name": "student-vm",
    "source_vmid": TEMPLATE,
}


@pytest.mark.parametrize("leased", [False, True], ids=["allocated", "leased"])
def test_slow_reconciliation_leaves_the_next_machine_its_ip(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch, leased: bool
) -> None:
    """兩個行程對帳同一列：慢的那個問完 PVE 時，VMID 已經配給新機器、有了新的 IP。"""
    _reserve_ip(engine)
    _insert_lease(engine, [_fence(creates=_CREATES_STUDENT_VM)], expired_for=1)
    real_find_guest = reconcile._find_guest

    def slow_find_guest(session: Session, vmid: int, node: str) -> dict | None:
        guest = real_find_guest(session, vmid, node)
        monkeypatch.setattr(reconcile, "_find_guest", real_find_guest)
        # 等 PVE 回答的這段時間，另一個行程先結清，號碼馬上被下一台拿走
        _settle(engine)
        assert _row(engine) is None
        assert _ip_vmid(engine) is None
        with Session(engine) as other:
            assert provisioning_service.allocate_free_vmid(other) == VMID
            other.add(IpAllocation(ip_address="10.0.0.99", purpose="vm", vmid=VMID))
            other.commit()
        if leased:
            assert _acquire(engine) is True
        return guest

    monkeypatch.setattr(reconcile, "_find_guest", slow_find_guest)
    _settle(engine)

    assert reconcile._find_guest is real_find_guest
    with Session(engine) as session:
        # 舊機器的 IP 已釋放、還沒放行重新配發，不屬於任何 VMID
        allocation = session.exec(
            select(IpAllocation).where(col(IpAllocation.vmid).is_not(None))
        ).one()
    assert (allocation.ip_address, allocation.vmid) == ("10.0.0.99", VMID)
    row = _row(engine)
    assert (row is not None and row.owner == "next-owner") is leased


def test_ip_stays_while_another_task_of_the_same_vmid_is_open(
    engine: Engine, pve: FakePve
) -> None:
    """IP 要和 VMID 一起放：還有任務沒結束時 VMID 不能配出去，IP 也不能。"""
    _reserve_ip(engine)
    pve.hold.add("qmconfig")
    upid = pve.submit("qmconfig", 999)
    _insert_lease(
        engine,
        [
            _fence(creates=_CREATES_STUDENT_VM),
            _fence(fence_id="f2", task_id=upid, unknown=False),
        ],
        expired_for=1,
    )
    _settle(engine)
    assert _ip_vmid(engine) == VMID
    assert operations._db_claimed_vmids() == {VMID}

    pve.finish(upid)
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_failed_ip_release_keeps_the_vmid_blocked(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兩者在同一個交易裡：IP 放不掉時 VMID 也不能先放。"""
    _reserve_ip(engine)
    _insert_lease(engine, [_fence(creates=_CREATES_STUDENT_VM)], expired_for=1)

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database is down")

    with monkeypatch.context() as broken:
        broken.setattr(reconcile.ip_management_service, "release_ip", unavailable)
        _settle(engine)
    assert _fences(engine)
    assert _ip_vmid(engine) == VMID

    _settle(engine)
    assert _row(engine) is None
    assert _ip_vmid(engine) is None


def test_running_machine_handed_over_by_its_creator_is_stopped_then_deleted(
    engine: Engine, pve: FakePve
) -> None:
    """機器建好了卻死在開機：建機流程自己交出來的，開著也要收。"""
    pve.add_guest(VMID, "student-vm", status="running")
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            leases.abandon_created_guest(NODE, resource_type="qemu", name="student-vm")
    assert _acquire(engine) is False

    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert pve.guests[VMID]["status"] == "stopped"
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert VMID not in pve.guests
    _settle(engine)
    assert _row(engine) is None


def test_cleanup_that_fails_leaves_a_record_for_every_caller(
    engine: Engine, pve: FakePve
) -> None:
    """clone_service 與排程自己呼叫清理，刪不掉時一樣要留下可以回收的紀錄。"""
    pve.add_guest(VMID, "student-vm")
    pve.guests[VMID]["config"]["name"] = "student-vm"
    pve.fail_with["destroy"] = ResourceException(500, "error", "storage is busy")

    # 沒有外層租約（排程收掉已取消申請單的機器）
    assert provisioning_service.cleanup_failed_resource(NODE, VMID, "qemu") is False
    assert [fence["creates"]["name"] for fence in _fences(engine)] == ["student-vm"]

    pve.fail_with.clear()
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert VMID not in pve.guests


def test_cleanup_during_an_unresolved_task_leaves_one_record(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(VMID, "student-vm", status="running")
    pve.guests[VMID]["config"]["name"] = "student-vm"
    pve.fail_with["resize"] = requests.exceptions.ReadTimeout("read timed out")
    with Session(engine) as session:
        with leases.lease(session, VMID, "template_clone"):
            with pytest.raises(requests.exceptions.ReadTimeout):
                operations.resize_disk(NODE, VMID, "qemu", "scsi0", "20G")
            for _attempt in range(2):
                assert (
                    provisioning_service.cleanup_failed_resource(NODE, VMID, "qemu")
                    is False
                )
    assert pve.called("destroy") == []
    assert [bool(fence.get("abandoned")) for fence in _fences(engine)] == [False, True]

    for _round in range(3):
        _elapse(engine, 24 * 3600)
        _settle(engine)
    assert VMID not in pve.guests
    assert _row(engine) is None


@pytest.mark.parametrize(
    "clone",
    [
        pytest.param(
            lambda: provisioning_service._clone_vm_to_node(
                template_node=NODE,
                template_id=TEMPLATE,
                new_vmid=VMID,
                clone_config={"newid": VMID, "name": "student-vm", "full": 1},
                cross_node="pve2",
                cross_node_storage="ceph",
            ),
            id="create_vm",
        ),
        pytest.param(
            lambda: clone_service.clone_with_fallback(
                node=NODE,
                template_vmid=TEMPLATE,
                new_vmid=VMID,
                hostname="student-vm",
                resource_type="qemu",
            ),
            id="linked-to-full",
        ),
        pytest.param(
            lambda: clone_service.clone_to_node(
                template_node=NODE,
                template_vmid=TEMPLATE,
                new_vmid=VMID,
                hostname="student-vm",
                resource_type="qemu",
                target_node="pve2",
                target_storage="ceph",
            ),
            id="cross-node",
        ),
    ],
)
def test_no_second_clone_while_the_leftover_of_the_first_is_still_there(
    engine: Engine,
    pve: FakePve,
    monkeypatch: pytest.MonkeyPatch,
    clone: Callable[[], object],
) -> None:
    """第一次複製留下的殘骸刪不掉：再複製出來的機器會被回收紀錄當成殘骸刪掉。"""
    pve.guests[TEMPLATE]["template"] = 1
    for module in (provisioning_service.proxmox_service, clone_service.proxmox_ops):
        monkeypatch.setattr(module, "find_resource", lambda vmid: pve.guests[vmid])
    monkeypatch.setattr(
        clone_service,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="pool"),
    )
    pve.fail_with["destroy"] = ResourceException(500, "error", "storage is busy")
    pve.hold.add("qmclone")

    def fail_leaving_the_machine() -> None:
        for upid, task in pve.tasks.items():
            if "exitstatus" not in task:
                task["effect"]()
                pve.finish(upid, "clone failed: storage is not shared")

    with Session(engine) as session:
        with leases.lease(session, VMID, "template_clone"):
            with operations.task_poll_hook(fail_leaving_the_machine):
                with pytest.raises(ConflictError, match=str(VMID)):
                    clone()
    assert len(pve.called("qmclone")) == 1
    assert [bool(fence.get("abandoned")) for fence in _fences(engine)] == [True]

    pve.fail_with.clear()
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert VMID not in pve.guests


def test_two_records_of_the_same_machine_need_one_removal(
    engine: Engine, pve: FakePve
) -> None:
    creates = {"resource_type": "qemu", "name": "student-vm", "source_vmid": TEMPLATE}
    pve.add_guest(VMID, "student-vm", status="running")
    _insert_lease(
        engine,
        [
            _fence(fence_id="f1", creates=creates, abandoned=True),
            _fence(fence_id="f2", creates=creates, abandoned=True),
        ],
        expired_for=1,
    )
    _settle(engine)
    assert pve.called("qmstop") == [VMID]
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert pve.called("destroy") == [VMID]


def test_clone_whose_template_marks_cannot_be_cleared_is_recorded(
    engine: Engine, pve: FakePve
) -> None:
    """複製已經完成、收尾失敗：呼叫端只看到失敗，機器不能就這樣留在 PVE。"""
    pve.fail_with["config"] = ResourceException(500, "error", "config is locked")
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            with pytest.raises(ResourceException):
                _clone()
            assert leases.has_unresolved_tasks() is True
    assert VMID in pve.guests

    pve.fail_with.clear()
    _elapse(engine, 24 * 3600)
    _settle(engine)
    assert VMID not in pve.guests


def test_clone_of_the_leased_machine_is_not_reclaimed_through_its_lease(
    engine: Engine, pve: FakePve, quick_timeout: None
) -> None:
    """租約在來源機器上時，新機器的 VMID 不受這筆租約保護，不能靠它刪機器。"""
    pve.hold.add("qmclone")
    with Session(engine) as session:
        with pytest.raises(TimeoutError):
            with leases.lease(session, TEMPLATE, "convert"):
                _clone()
    assert "creates" not in _fences(engine, TEMPLATE)[0]


# ─── 建機流程（provisioning_service）───────────────────────────────────────


@pytest.fixture
def direct_creation(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], object]:
    """真的走 create_vm，只換掉選節點、儲存與客體設定。"""
    svc = provisioning_service
    net_cfg = {
        "bridge_name": "vmbr1",
        "prefix_len": 24,
        "gateway": "10.0.0.1",
        "gateway_vm_ip": "10.0.0.2",
        "vlan_tag": None,
    }

    def allocate_ip(
        session: Session, vmid: int, purpose: str, *, reservation_key: str | None = None
    ) -> str:
        session.add(IpAllocation(ip_address="10.0.0.37", purpose=purpose, vmid=vmid))
        session.flush()
        return "10.0.0.37"

    monkeypatch.setattr(svc, "get_vm_target_node", lambda _template: NODE)
    monkeypatch.setattr(svc, "_resolve_managed_storage", lambda **_: "local-lvm")
    monkeypatch.setattr(
        svc,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="skylab"),
    )
    monkeypatch.setattr(
        svc.ip_management_service, "get_network_config_for_vm", lambda _s: net_cfg
    )
    monkeypatch.setattr(svc.ip_management_service, "allocate_ip", allocate_ip)
    monkeypatch.setattr(svc, "_resize_clone_disk_if_needed", lambda *_: None)
    monkeypatch.setattr(
        svc.firewall_service, "setup_default_rules", lambda *_, **__: None
    )
    monkeypatch.setattr(svc.firewall_service, "get_vm_firewall_rules", lambda *_: [])

    def create() -> object:
        with Session(engine) as session:
            return svc.create_vm(
                session=session,
                vm_data=SimpleNamespace(  # type: ignore[arg-type]
                    hostname="student-vm",
                    template_id=TEMPLATE,
                    username="student",
                    password="Str0ng!Pass",
                    cores=2,
                    memory=2048,
                    disk_size=None,
                    storage="local-lvm",
                    environment_type="lab",
                    os_info=None,
                    expiry_date=None,
                    start=True,
                ),
                user_id=uuid.uuid4(),
            )

    return create


def test_create_vm_keeps_the_ip_until_a_timed_out_clone_is_cleaned_up(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    quick_timeout: None,
) -> None:
    pve.hold.add("qmclone")
    with pytest.raises(ProxmoxError):
        direct_creation()
    assert _ip_vmid(engine) == VMID
    assert _fences(engine)[0]["creates"]["name"] == "student-vm"

    pve.finish_all()
    _elapse(engine, 24 * 3600)
    _settle(engine)
    _settle(engine)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None


def test_create_vm_releases_everything_when_pve_refuses_the_clone(
    engine: Engine, pve: FakePve, direct_creation: Callable[[], object]
) -> None:
    pve.fail_with["qmclone"] = ResourceException(500, "error", "no space left")
    with pytest.raises(ProxmoxError):
        direct_creation()
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_create_vm_hands_over_a_machine_stuck_at_power_on(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    clock: _FakeClock,
) -> None:
    pve.hold.add("qmstart")
    clock.on_tick = lambda _elapsed: None
    with pytest.raises(ProxmoxError):
        direct_creation()
    # 開機任務可能還在跑：現在不能刪，也不能把它的 IP 給別人
    assert VMID in pve.guests
    assert _ip_vmid(engine) == VMID
    assert any(fence.get("abandoned") for fence in _fences(engine))

    pve.finish_all()
    for _round in range(3):
        _elapse(engine, 24 * 3600)
        _settle(engine)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_create_vm_hands_over_a_machine_it_failed_to_delete(
    engine: Engine, pve: FakePve, direct_creation: Callable[[], object]
) -> None:
    pve.fail_with["qmstart"] = ALREADY_RUNNING
    pve.fail_with["destroy"] = ResourceException(500, "error", "storage is busy")
    with pytest.raises(ProxmoxError):
        direct_creation()
    assert VMID in pve.guests
    assert _ip_vmid(engine) == VMID

    pve.fail_with.clear()
    _elapse(engine, 24 * 3600)
    _settle(engine)
    _settle(engine)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None


class _Killed(BaseException):
    """行程被 SIGKILL：後面什麼都不會執行，包含 ``except`` 與 ``finally``。"""


def _kill_at(killing: pytest.MonkeyPatch, target: object, name: str) -> None:
    def die(*_args: object, **_kwargs: object) -> None:
        # 測試裡的 finally 照樣會跑，讓它寫不到資料庫，留下和被砍時一樣的紀錄
        killing.setattr(leases, "_update_pending_for_vmid", lambda *_, **__: True)
        killing.setattr(leases, "release", lambda *_, **__: None)
        raise _Killed

    killing.setattr(target, name, die)


def test_machine_nobody_registered_before_the_kill_is_reclaimed(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """複製完成到寫進 resources 之間被砍：機器與 IP 都要收得回來。"""
    with monkeypatch.context() as killing:
        _kill_at(killing, provisioning_service.firewall_service, "setup_default_rules")
        with pytest.raises(_Killed):
            direct_creation()
    assert VMID in pve.guests
    assert _ip_vmid(engine) == VMID

    # 租約還沒過期時，原本的行程可能還活著
    _settle(engine)
    assert VMID in pve.guests

    _elapse(engine, leases.GPU_APPLY_TTL_SECONDS + leases.CONTEXT_GRACE_SECONDS)
    _settle(engine)
    assert VMID not in pve.guests
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_running_machine_nobody_registered_before_the_kill_is_reclaimed(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台自己開的機、還沒登記就被砍：先關機再刪，機器不在了才放 IP。"""
    with monkeypatch.context() as killing:
        _kill_at(killing, provisioning_service.resource_repo, "create_resource")
        with pytest.raises(_Killed):
            direct_creation()
    assert pve.guests[VMID]["status"] == "running"

    # 租約還沒過期時，原本的行程可能還活著
    _settle(engine)
    assert pve.guests[VMID]["status"] == "running"

    _elapse(engine, leases.GPU_APPLY_TTL_SECONDS + leases.CONTEXT_GRACE_SECONDS)
    _settle(engine)
    assert pve.guests[VMID]["status"] == "stopped"
    assert _ip_vmid(engine) == VMID
    _elapse(engine, leases.CONTEXT_GRACE_SECONDS)
    _settle(engine)
    assert VMID not in pve.guests
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_running_machine_registered_before_the_kill_is_kept(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """登記完、租約還沒收掉就被砍：機器已經是使用者的了。"""
    with monkeypatch.context() as killing:
        _kill_at(killing, provisioning_service.resource_repo, "create_resource")
        with pytest.raises(_Killed):
            direct_creation()
    with Session(engine) as session:
        owner_id = _user(session).id
    _register(engine, VMID, owner_id)

    _elapse(engine, leases.GPU_APPLY_TTL_SECONDS + leases.CONTEXT_GRACE_SECONDS)
    _settle(engine)
    _settle(engine)
    assert pve.guests[VMID]["status"] == "running"
    assert pve.called("qmstop") == []
    assert _ip_vmid(engine) == VMID
    assert _row(engine) is None


def test_creation_that_was_declared_dead_does_not_register_its_machine(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """行程沒死、只是停頓太久：機器已經被對帳刪掉，醒來不能再登記一台空的。"""

    def stall(*_args: object) -> None:
        for _ in range(3):
            _elapse(engine, leases.GPU_APPLY_TTL_SECONDS + leases.CONTEXT_GRACE_SECONDS)
            _settle(engine)
        assert VMID not in pve.guests
        assert _row(engine) is None

    monkeypatch.setattr(
        provisioning_service.guest_ssh_login, "schedule_after_start", stall
    )
    with pytest.raises(ProxmoxError):
        direct_creation()
    with Session(engine) as session:
        assert session.get(Resource, VMID) is None


def test_only_a_machine_the_platform_powers_on_is_recorded_as_started(
    engine: Engine, pve: FakePve
) -> None:
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            _clone()
            assert [bool(fence.get("started")) for fence in _fences(engine)] == [False]
            operations.control(NODE, VMID, "qemu", "start")
            assert [bool(fence.get("started")) for fence in _fences(engine)] == [True]


def test_creation_record_lasts_exactly_as_long_as_its_context(
    engine: Engine, pve: FakePve
) -> None:
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            _clone()
            assert [fence["creates"]["name"] for fence in _fences(engine)] == [
                "student-vm"
            ]
            # 紀錄留著，不擋同一個租約後面的步驟
            assert leases.has_unresolved_tasks() is False
            leases.ensure_current_owner(session, VMID)
            operations.control(NODE, VMID, "qemu", "start")
        assert _row(engine) is None

        # 後面的步驟結果不明時，只留那一步的圍欄
        pve.fail_with["qmstop"] = requests.exceptions.ReadTimeout("read timed out")
        with leases.lease(session, VMID + 1, "provision"):
            _clone(VMID + 1)
            with pytest.raises(requests.exceptions.ReadTimeout):
                operations.control(NODE, VMID + 1, "qemu", "stop")
    assert ["creates" in fence for fence in _fences(engine, VMID + 1)] == [False]


def test_other_creations_are_not_queued_behind_a_slow_clone(
    engine: Engine,
    pve: FakePve,
    direct_creation: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """複製期間 VMID 配發鎖與 IP 列鎖都要放開，而且別人不會配到同一個號碼。"""
    seen: list[int] = []
    real_submit = pve.submit

    def submit(
        kind: str, target: int, effect: Callable[[], None] = lambda: None
    ) -> str:
        if kind == "qmclone":
            assert operations._vmid_allocation_thread_lock.locked() is False
            # 另一個連線看得到已提交的 IP，也寫得進資料庫
            assert _ip_vmid(engine) == VMID
            with Session(engine) as other:
                seen.append(provisioning_service.allocate_free_vmid(other))
        return real_submit(kind, target, effect)

    monkeypatch.setattr(pve, "submit", submit)
    monkeypatch.setattr(
        provisioning_service.resource_repo,
        "create_resource",
        lambda **_: (_ for _ in ()).throw(RuntimeError("stop here")),
    )
    with pytest.raises(ProxmoxError):
        direct_creation()
    assert seen == [VMID + 1]


def test_allocation_lock_ends_once_the_vmid_is_leased(
    engine: Engine, pve: FakePve
) -> None:
    """範本克隆在配發鎖裡面複製；VMID 寫進 DB 之後就不必再擋別人。"""
    locked: list[bool] = []
    with Session(engine) as session:
        with operations.vmid_allocation_lock(db_engine=engine):
            assert operations._vmid_allocation_thread_lock.locked() is True
            with leases.lease(session, VMID, "template_clone"):
                with operations.task_poll_hook(
                    lambda: locked.append(
                        operations._vmid_allocation_thread_lock.locked()
                    )
                ):
                    _clone()
    assert locked and not any(locked)
    assert operations._vmid_allocation_thread_lock.locked() is False


def test_allocation_lock_is_kept_when_the_vmid_is_not_recorded(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(150, "leased")
    with Session(engine) as session:
        with operations.vmid_allocation_lock(db_engine=engine):
            with leases.lease(session, 150, "resource_control"):
                operations.control(NODE, 150, "qemu", "start")
                _clone()
            assert operations._vmid_allocation_thread_lock.locked() is True


# ─── 同一個 LXC 範本的複製要排隊 ───────────────────────────────────────────

CT_TEMPLATE = 901


@pytest.fixture
def ct_queue(pve: FakePve, monkeypatch: pytest.MonkeyPatch) -> None:
    """換回真的來源鎖（conftest 預設不排隊）。"""
    monkeypatch.setattr(operations, "clone_source_lock", _real_clone_source_lock)
    monkeypatch.setattr(operations, "_CLONE_SOURCE_LOCK_POLL_SECONDS", 0.01)
    pve.add_guest(CT_TEMPLATE, "ct-template", guest_type="lxc")


def _clone_ct(vmid: int = VMID, name: str = "student-ct") -> None:
    operations.clone_lxc(NODE, CT_TEMPLATE, newid=vmid, hostname=name, full=1)


@pytest.mark.parametrize(
    "leased", [True, False], ids=["template-clone", "template-update"]
)
def test_queued_ct_clone_does_not_stop_other_creations(
    engine: Engine, pve: FakePve, ct_queue: None, leased: bool
) -> None:
    """第二台要等第一台複製完（可能好幾個小時），等的時候別人照樣要配得到 VMID。

    範本克隆在配發鎖裡面拿租約、複製；範本更新的暫存母機沒有租約，只有 IP 紀錄。
    """
    allocating = threading.Event()

    def second_clone() -> None:
        with Session(engine) as session, ExitStack() as held:
            with operations.vmid_allocation_lock(db_engine=engine):
                allocating.set()
                _reserve_ip(engine)
                if leased:
                    held.enter_context(leases.lease(session, VMID, "template_clone"))
                _clone_ct()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _real_clone_source_lock(CT_TEMPLATE, db_engine=engine):
            second = pool.submit(second_clone)
            assert allocating.wait(timeout=10)
            assert operations._vmid_allocation_thread_lock.acquire(timeout=5), (
                "the queued clone still holds the allocation lock"
            )
            operations._vmid_allocation_thread_lock.release()
            assert not second.done()
            assert pve.called("vzclone") == []
            with Session(engine) as session:
                assert provisioning_service.allocate_free_vmid(session) == VMID + 1
        second.result(timeout=10)
    assert pve.guests[VMID]["name"] == "student-ct"


def test_queued_ct_clone_keeps_its_lease_and_reports_progress(
    engine: Engine, pve: FakePve, ct_queue: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排隊比租約還久時，輪到的那一刻租約要還有效，也不能被排程當成中斷。"""
    monkeypatch.setattr(leases, "POLL_RENEW_SECONDS", 0.05)
    reports: list[float] = []

    def second_clone() -> None:
        with Session(engine) as session:
            with leases.lease(session, VMID, "provision", ttl_seconds=60):
                with operations.task_poll_hook(
                    lambda: reports.append(time.monotonic())
                ):
                    _clone_ct()

    def wait_for_reports(count: int) -> None:
        deadline = time.monotonic() + 10
        while len(reports) < count:
            assert time.monotonic() < deadline, "the queued clone stopped reporting"
            time.sleep(0.01)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _real_clone_source_lock(CT_TEMPLATE, db_engine=engine):
            second = pool.submit(second_clone)
            wait_for_reports(1)
            # 一共過了 150 秒，比 60 秒的租約久
            for _round in range(3):
                _elapse(engine, 50)
                wait_for_reports(len(reports) + 2)
            assert not second.done()
        second.result(timeout=10)
    assert VMID in pve.guests


def test_queued_ct_clone_gives_up_once_its_lease_is_gone(
    engine: Engine, pve: FakePve, ct_queue: None
) -> None:
    """租約已經不是自己的就不能再排下去：輪到時會動到別人的 VMID。"""

    def lose_the_lease() -> None:
        with Session(engine) as session:
            row = session.get(ResourceOperationLease, VMID)
            assert row is not None
            row.owner = "somebody-else"
            session.add(row)
            session.commit()

    def second_clone() -> None:
        with Session(engine) as session:
            with leases.lease(session, VMID, "provision"):
                lose_the_lease()
                _clone_ct()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _real_clone_source_lock(CT_TEMPLATE, db_engine=engine):
            # 前一台還在複製，不必等到它做完才知道
            with pytest.raises(ConflictError):
                pool.submit(second_clone).result(timeout=10)
    assert pve.called("vzclone") == []


def _provision_plan(**overrides: Any) -> dict[str, Any]:
    return {
        "vmid": VMID,
        "target_node": "pve2",
        "template_node": NODE,
        "template_id": TEMPLATE,
        "resource_type": "qemu",
        "hostname": "student-vm",
        "target_storage": "ceph",
        "cores": 2,
        "memory": 2048,
        "allocated_ip": "10.0.0.37",
        "net_cfg": {"bridge_name": "vmbr1"},
        "start_immediately": False,
        **overrides,
    }


def test_execute_provision_does_not_fall_back_after_an_unknown_clone(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        provisioning_service,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="skylab"),
    )
    pve.fail_with["qmclone"] = requests.exceptions.ReadTimeout("read timed out")
    with pytest.raises(requests.exceptions.ReadTimeout):
        provisioning_service.execute_provision(_provision_plan())
    assert len(pve.called("qmclone")) == 1
    assert _fences(engine)[0]["creates"]["name"] == "student-vm"


def test_create_vm_does_not_fall_back_after_an_unknown_clone(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    pve.fail_with["qmclone"] = requests.exceptions.ReadTimeout("read timed out")
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            with pytest.raises(requests.exceptions.ReadTimeout):
                provisioning_service._clone_vm_to_node(
                    template_node=NODE,
                    template_id=TEMPLATE,
                    new_vmid=VMID,
                    clone_config={"newid": VMID, "name": "student-vm", "full": 1},
                    cross_node="pve2",
                    cross_node_storage="ceph",
                )
    assert len(pve.called("qmclone")) == 1
    assert pve.called("destroy") == []


# ─── 長時間複製不會被排程當成中斷 ──────────────────────────────────────────


def _running_request(engine: Engine, **fields: Any) -> uuid.UUID:
    with Session(engine) as session:
        request = VMRequest(
            user_id=_user(session).id,
            reason="lab",
            resource_type="vm",
            hostname="student-vm",
            status=VMRequestStatus.approved,
            provisioning_status=fields.pop(
                "provisioning_status", VMProvisioningStatus.running
            ),
            provisioning_started_at=datetime.now(UTC) - timedelta(minutes=29),
            created_at=datetime.now(UTC),
            **fields,
        )
        session.add(request)
        session.commit()
        return request.id


def _started_minutes_ago(engine: Engine, request_id: uuid.UUID) -> float:
    with Session(engine) as session:
        request = session.get(VMRequest, request_id)
        assert request is not None and request.provisioning_started_at is not None
        started = request.provisioning_started_at.replace(tzinfo=UTC)
    return (datetime.now(UTC) - started).total_seconds() / 60


def test_execute_provision_keeps_a_long_running_request_fresh(
    engine: Engine, pve: FakePve, clock: _FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = provisioning_service
    request_id = _running_request(engine)
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(
        svc,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="skylab"),
    )
    pve.hold.add("qmclone")
    # 網路設定不完整：複製完就停下來，這個測試只看複製期間
    with pytest.raises(ProxmoxError):
        svc.execute_provision(_provision_plan(request_id=request_id, net_cfg={}))
    assert _started_minutes_ago(engine, request_id) < 1


@pytest.mark.parametrize(
    "fields",
    [
        {"provisioning_status": VMProvisioningStatus.failed},
        {"vmid": 200},
    ],
    ids=["failed", "finished"],
)
def test_heartbeat_does_not_touch_requests_nobody_is_building(
    engine: Engine, clock: _FakeClock, monkeypatch: pytest.MonkeyPatch, fields: dict
) -> None:
    request_id = _running_request(engine, **fields)
    monkeypatch.setattr(provisioning_service, "time", clock)
    beat = provisioning_service._provisioning_heartbeat(request_id)
    clock.now += 3600
    beat()
    assert _started_minutes_ago(engine, request_id) > 28


def test_heartbeat_failure_does_not_abort_the_clone(
    clock: _FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(_engine: object) -> object:
        raise RuntimeError("database is down")

    monkeypatch.setattr(provisioning_service, "time", clock)
    monkeypatch.setattr(provisioning_service, "Session", unavailable)
    beat = provisioning_service._provisioning_heartbeat(uuid.uuid4())
    clock.now += 3600
    beat()


def test_undo_reports_whether_the_ip_can_be_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = provisioning_service
    state = {"unresolved": False, "removed": True}
    abandoned: list[str] = []
    monkeypatch.setattr(leases, "current_lease_vmid", lambda: VMID)
    monkeypatch.setattr(leases, "has_unresolved_tasks", lambda: state["unresolved"])
    monkeypatch.setattr(
        leases,
        "abandon_created_guest",
        lambda _node, *, resource_type, name: abandoned.append(name),
    )
    monkeypatch.setattr(svc, "_rollback_created_resource", lambda *_: state["removed"])

    def undo(*, created: bool) -> bool:
        return svc._undo_failed_creation(NODE, VMID, "qemu", name="vm", created=created)

    assert undo(created=False) is True
    assert undo(created=True) is True
    assert abandoned == []
    state["removed"] = False
    assert undo(created=True) is False
    assert abandoned == ["vm"]
    state["unresolved"] = True
    # 沒建出來的由建立任務自己的圍欄負責，不另外登記
    assert undo(created=False) is False
    assert abandoned == ["vm"]


def test_poll_hook_outside_a_lease_is_a_no_op() -> None:
    called: list[bool] = []
    with operations.task_poll_hook(lambda: called.append(True)):
        pass
    assert called == []
