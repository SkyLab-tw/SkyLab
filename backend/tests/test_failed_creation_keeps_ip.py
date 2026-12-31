# ruff: noqa: F811  (pytest fixtures 從另一個測試檔借來)
"""建機失敗之後：機器還可能在 PVE 上時，IP 要留著，機器要留下回收紀錄。

三條建機路徑（申請單、範本克隆、直接建機）都走正式程式，PVE 是會記住機器與任務的
替身，``Link`` 可以把平台到 PVE 的連線切斷。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from proxmoxer.core import ResourceException
from sqlalchemy import Engine
from sqlmodel import Session, select
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError

from app.exceptions import NotFoundError, ProxmoxError
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations
from app.models import (
    IpAllocation,
    QuickPracticeSession,
    Resource,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.services import quick_practice
from app.services.network import ip_management_service
from app.services.proxmox import provisioning_service
from app.services.resource import operation_lease_service as leases
from app.services.scheduling import coordinator
from app.services.template import clone_service
from tests.test_resource_operation_lease_recovery import (  # noqa: F401
    NODE,
    TEMPLATE,
    VMID,
    FakePve,
    _elapse,
    _FakeClock,
    _fences,
    _ip_vmid,
    _kill_at,
    _Killed,
    _provision_plan,
    _reserve_ip,
    _row,
    _running_request,
    _settle,
    _user,
    clock,
    direct_creation,
    empty_database,
    engine,
    pve,
    quick_timeout,
)

pytestmark = pytest.mark.real_operation_lease

NET_CFG = {
    "bridge_name": "vmbr1",
    "prefix_len": 24,
    "gateway": "10.0.0.1",
    "gateway_vm_ip": "10.0.0.2",
    "vlan_tag": None,
}
DAY = 24 * 3600


# ─── 平台到 PVE 的連線 ──────────────────────────────────────────────────────


class _Unreachable:
    """連不上的 PVE：proxmoxer 組路徑時不連線，送出請求才拋錯。"""

    def __getattr__(self, name: str) -> Any:
        if name not in {"get", "post", "put", "delete", "create"}:
            return self

        def send(*_args: object, **_kwargs: object) -> None:
            reason = ConnectTimeoutError("timed out")
            raise requests.exceptions.ConnectTimeout(
                MaxRetryError(None, "/api2/json", reason)  # type: ignore[arg-type]
            )

        return send

    def __call__(self, *_args: object, **_kwargs: object) -> _Unreachable:
        return self


class Link:
    def __init__(self, pve: FakePve) -> None:
        self._pve = pve
        self.down = False
        self.used = 0

    def api(self, _target: object = None) -> Any:
        self.used += 1
        return _Unreachable() if self.down else self._pve

    def find_resource(self, vmid: int) -> dict[str, Any]:
        if self.down:
            raise ProxmoxError("All Proxmox connections are unavailable.")
        if vmid not in self._pve.guests:
            raise NotFoundError(f"Resource {vmid} not found")
        return self._pve.guests[vmid]


@pytest.fixture
def link(pve: FakePve, monkeypatch: pytest.MonkeyPatch) -> Link:
    link = Link(pve)
    for module in (operations, proxmox_client):
        monkeypatch.setattr(module, "get_proxmox_api_for_node", link.api)
    monkeypatch.setattr(operations, "get_proxmox_api", link.api)
    for module in (provisioning_service.proxmox_service, clone_service.proxmox_ops):
        monkeypatch.setattr(module, "find_resource", link.find_resource)
    return link


def _start_answer_is_lost(
    pve: FakePve, link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    """開機請求 PVE 收到也做完了，平台卻沒等到回應，之後就連不上。"""
    submit = pve.submit

    def submit_and_cut(kind: str, *args: Any) -> str:
        upid = submit(kind, *args)
        if kind in {"qmstart", "vzstart"}:
            link.down = True
            raise requests.exceptions.ReadTimeout("read timed out")
        return upid

    monkeypatch.setattr(pve, "submit", submit_and_cut)


def _assert_kept_for_reconciliation(engine: Engine, pve: FakePve) -> None:
    """機器還在、IP 沒放，而且租約已經到期、下一輪結清就看得到它。"""
    assert VMID in pve.guests
    assert _ip_vmid(engine) == VMID
    row = _row(engine)
    assert row is not None
    assert row.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)
    fences = _fences(engine)
    creations = [fence["creates"]["name"] for fence in fences if "creates" in fence]
    assert set(creations) == {"student-vm"}
    assert not any(fence["context_active"] for fence in fences)


def _assert_reclaimed_later(engine: Engine, pve: FakePve) -> None:
    for _round in range(4):
        if _row(engine) is not None:
            _elapse(engine, DAY)
        _settle(engine)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


# ─── 範本克隆（run_clone_task）─────────────────────────────────────────────


@pytest.fixture
def template_clone(
    request: pytest.FixtureRequest,
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., None]:
    """真的走 run_clone_task，只換掉網段設定、防火牆 API 與進入客體的步驟。"""
    cs = clone_service
    guest_type = getattr(request, "param", "qemu")
    pve.guests[TEMPLATE]["type"] = guest_type
    with Session(engine) as session:
        user_id = _user(session).id
        template = VMTemplate(
            name="t",
            pve_vmid=TEMPLATE,
            source_vmid=TEMPLATE,
            node=NODE,
            resource_type=guest_type,
            status=VMTemplateStatus.ready,
            owner_id=user_id,
        )
        session.add(template)
        session.commit()
        template_id = template.id

    monkeypatch.setattr(cs, "engine", engine)
    monkeypatch.setattr(cs, "report_progress", lambda *_: None)
    # 建機前配額複查不屬本測試範圍；FakePve 沒有真實連線設定，stub 掉
    monkeypatch.setattr(cs.quota_service, "check_quota", lambda *_, **__: None)
    monkeypatch.setattr(
        cs, "get_proxmox_settings_for_node", lambda _n: SimpleNamespace(pool_name="p")
    )
    monkeypatch.setattr(
        cs.ip_management_service, "get_network_config_for_vm", lambda _s: NET_CFG
    )

    def allocate_ip(session: Session, vmid: int, purpose: str, **_: object) -> str:
        session.add(IpAllocation(ip_address="10.0.0.37", purpose=purpose, vmid=vmid))
        return "10.0.0.37"

    monkeypatch.setattr(cs.ip_management_service, "allocate_ip", allocate_ip)
    monkeypatch.setattr(
        cs.firewall_service, "setup_default_rules", lambda *_, **__: None
    )
    monkeypatch.setattr(cs.firewall_service, "get_vm_firewall_rules", lambda *_: [])
    monkeypatch.setattr(cs, "_set_lxc_root_password", lambda *_, **__: True)
    monkeypatch.setattr(cs, "_inject_lxc_platform_key", lambda *_: True)
    monkeypatch.setattr(cs.guest_ssh_login, "schedule_after_start", lambda *_: None)
    monkeypatch.setattr(cs, "get_connection_id_for_node", lambda _node: None)

    def run(expected: type[Exception] | tuple[type[Exception], ...]) -> None:
        with pytest.raises(expected):
            cs.run_clone_task(
                uuid.uuid4(),
                {
                    "template_id": str(template_id),
                    "user_id": str(user_id),
                    "hostname": "student-vm",
                },
            )

    return run


BOTH_TYPES = pytest.mark.parametrize("template_clone", ["qemu", "lxc"], indirect=True)


@BOTH_TYPES
def test_template_clone_cut_off_while_configuring_leaves_a_record(
    engine: Engine,
    pve: FakePve,
    link: Link,
    template_clone: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) 複製完成，重設設定時和 PVE 斷線：刪不掉也查不到，機器不能就這樣沒人管。"""
    with monkeypatch.context() as cutting:
        for name in ("_reconfigure_qemu", "_reconfigure_lxc"):
            configure = getattr(clone_service, name)

            def cut_off(_configure: Callable[..., None] = configure, **kw: Any) -> None:
                link.down = True
                _configure(**kw)

            cutting.setattr(clone_service, name, cut_off)
        template_clone(requests.exceptions.ConnectTimeout)
    _assert_kept_for_reconciliation(engine, pve)

    # 還連不上時什麼都不能判定
    _elapse(engine, DAY)
    _settle(engine)
    assert _fences(engine)
    assert _ip_vmid(engine) == VMID

    link.down = False
    _assert_reclaimed_later(engine, pve)


@BOTH_TYPES
def test_template_clone_that_never_learned_it_was_started_leaves_a_record(
    engine: Engine,
    pve: FakePve,
    link: Link,
    template_clone: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(b) 開機請求讀取逾時，其實已經開機，清理時連不上：機器開著、正用著那個 IP。"""
    with monkeypatch.context() as cutting:
        _start_answer_is_lost(pve, link, cutting)
        template_clone(requests.exceptions.ReadTimeout)
    assert pve.guests[VMID]["status"] == "running"
    _assert_kept_for_reconciliation(engine, pve)

    _elapse(engine, DAY)
    _settle(engine)
    assert pve.guests[VMID]["status"] == "running"
    assert _ip_vmid(engine) == VMID

    link.down = False
    _settle(engine)
    # 先停止再刪；還沒確認刪掉之前 IP 都留著
    assert pve.guests[VMID]["status"] == "stopped"
    assert _ip_vmid(engine) == VMID
    _assert_reclaimed_later(engine, pve)


def test_template_clone_registered_before_the_error_keeps_its_machine(
    engine: Engine,
    pve: FakePve,
    link: Link,
    template_clone: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """資源列其實提交成功、只是平台收到錯誤：回收前要認得它已經有主人。"""
    link_ip = clone_service.ip_management_service.link_ip_to_resource

    def commit_then_fail(session: Session, vmid: int, **kwargs: Any) -> None:
        link_ip(session, vmid, **kwargs)
        session.commit()
        link.down = True
        raise RuntimeError("connection reset while committing")

    with monkeypatch.context() as failing:
        failing.setattr(
            clone_service.ip_management_service, "link_ip_to_resource", commit_then_fail
        )
        template_clone(RuntimeError)
    link.down = False
    _elapse(engine, DAY)
    _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _ip_vmid(engine) == VMID
    assert _row(engine) is None


def test_template_clone_keeps_the_ip_of_a_machine_it_could_not_delete(
    engine: Engine, pve: FakePve, template_clone: Callable[..., None]
) -> None:
    pve.fail_with["qmstart"] = ResourceException(500, "error", "no kvm")
    pve.fail_with["destroy"] = ResourceException(500, "error", "storage is busy")
    template_clone(ResourceException)
    _assert_kept_for_reconciliation(engine, pve)

    pve.fail_with.clear()
    _assert_reclaimed_later(engine, pve)


def test_template_clone_releases_the_ip_after_the_machine_is_removed(
    engine: Engine, pve: FakePve, template_clone: Callable[..., None]
) -> None:
    pve.fail_with["qmstart"] = ResourceException(500, "error", "no kvm")
    template_clone(ResourceException)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_template_clone_keeps_the_ip_while_the_clone_may_still_be_running(
    engine: Engine,
    pve: FakePve,
    template_clone: Callable[..., None],
    quick_timeout: None,
) -> None:
    pve.hold.add("qmclone")
    template_clone(TimeoutError)
    assert _ip_vmid(engine) == VMID
    assert VMID not in pve.guests

    pve.finish_all()
    assert VMID in pve.guests
    _assert_reclaimed_later(engine, pve)


def test_template_clone_removes_a_machine_whose_marks_could_not_be_cleared(
    engine: Engine, pve: FakePve, template_clone: Callable[..., None]
) -> None:
    """複製函式在 PVE 做完之後才失敗：呼叫端以為沒建出來，機器其實在 PVE 上。"""
    pve.fail_with["config"] = ResourceException(500, "error", "config is locked")
    template_clone(ResourceException)
    _assert_kept_for_reconciliation(engine, pve)

    pve.fail_with.clear()
    _assert_reclaimed_later(engine, pve)


@pytest.mark.parametrize("listed", [f"VM {VMID}", "previous-machine"])
def test_template_clone_settled_before_pve_lists_its_name_is_still_removed(
    engine: Engine, pve: FakePve, template_clone: Callable[..., None], listed: str
) -> None:
    """剛失敗就有另一次建機順便結清，PVE 的清單上還不是這台的名稱。"""
    pve.fail_with["config"] = ResourceException(500, "error", "config is locked")
    pve.listed_as[VMID] = {"name": listed}
    template_clone(ResourceException)
    pve.fail_with.clear()
    _settle(engine)
    pve.listed_as.clear()
    _assert_reclaimed_later(engine, pve)


# ─── 清殘骸再重試的呼叫端，PVE 連不上時 ────────────────────────────────────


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
def test_retry_that_cannot_clean_up_leaves_the_first_attempt_on_record(
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    clone: Callable[[], object],
) -> None:
    """第一次複製失敗留下殘骸，要清掉它時 PVE 斷線，重試也送不出去。"""
    pve.guests[TEMPLATE]["template"] = 1
    monkeypatch.setattr(
        clone_service,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="pool"),
    )

    def find_resource(vmid: int) -> dict[str, Any]:
        if vmid == VMID:
            link.down = True
        return link.find_resource(vmid)

    for module in (provisioning_service.proxmox_service, clone_service.proxmox_ops):
        monkeypatch.setattr(module, "find_resource", find_resource)
    pve.hold.add("qmclone")

    def fail_leaving_the_machine() -> None:
        for upid, task in pve.tasks.items():
            if "exitstatus" not in task:
                task["effect"]()
                pve.finish(upid, "clone failed: storage is not shared")

    _reserve_ip(engine)
    with Session(engine) as session:
        with pytest.raises((requests.exceptions.ConnectTimeout, ProxmoxError)):
            with leases.lease(session, VMID, "template_clone"):
                with operations.task_poll_hook(fail_leaving_the_machine):
                    clone()
    assert len(pve.called("qmclone")) == 1
    _assert_kept_for_reconciliation(engine, pve)

    link.down = False
    _assert_reclaimed_later(engine, pve)


# ─── 直接建機（create_vm／create_lxc）──────────────────────────────────────


@pytest.fixture
def direct_lxc(
    engine: Engine,
    direct_creation: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], object]:
    svc = provisioning_service
    monkeypatch.setattr(svc, "_open_lxc_ssh_login", lambda *_: None)

    def create() -> object:
        with Session(engine) as session:
            return svc.create_lxc(
                session=session,
                lxc_data=SimpleNamespace(  # type: ignore[arg-type]
                    hostname="student-vm",
                    ostemplate="local:vztmpl/debian-12.tar.zst",
                    cores=1,
                    memory=512,
                    rootfs_size=8,
                    storage="local-lvm",
                    password="Str0ng!Pass",
                    unprivileged=True,
                    environment_type="lab",
                    os_info=None,
                    expiry_date=None,
                    start=True,
                ),
                user_id=uuid.uuid4(),
                target_node=NODE,
            )

    return create


@pytest.mark.parametrize("creation", ["direct_creation", "direct_lxc"])
def test_direct_creation_cut_off_at_power_on_leaves_a_record(
    request: pytest.FixtureRequest,
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    creation: str,
) -> None:
    create = request.getfixturevalue(creation)
    with monkeypatch.context() as cutting:
        _start_answer_is_lost(pve, link, cutting)
        with pytest.raises(ProxmoxError):
            create()
    assert pve.guests[VMID]["status"] == "running"
    _assert_kept_for_reconciliation(engine, pve)

    link.down = False
    _assert_reclaimed_later(engine, pve)


@pytest.mark.parametrize("creation", ["direct_creation", "direct_lxc"])
def test_direct_creation_that_pve_failed_without_leftovers_releases_the_ip(
    request: pytest.FixtureRequest,
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    creation: str,
) -> None:
    """任務開始了才失敗，PVE 自己收乾淨了：問過 PVE 就能立刻放 IP。"""
    create = request.getfixturevalue(creation)
    pve.hold.update({"qmclone", "vzcreate"})
    wait = operations.basic_blocking_task_status

    def fail_then_wait(*args: Any, **kwargs: Any) -> Any:
        for upid, task in pve.tasks.items():
            if "exitstatus" not in task:
                pve.finish(upid, "unable to create image: no space left on device")
        return wait(*args, **kwargs)

    monkeypatch.setattr(operations, "basic_blocking_task_status", fail_then_wait)
    with pytest.raises(ProxmoxError, match="no space left"):
        create()
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def _fail_the_creation_leaving(
    pve: FakePve, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    """建立任務在 PVE 上失敗，那個 VMID 底下卻有一台設定是 ``config`` 的機器。

    PVE 的機器清單還沒讀到它的名稱。
    """
    pve.hold.update({"qmclone", "vzcreate"})
    wait = operations.basic_blocking_task_status

    def fail_then_wait(*args: Any, **kwargs: Any) -> Any:
        for upid, task in pve.tasks.items():
            if "exitstatus" not in task:
                guest_type = "lxc" if task["type"] == "vzcreate" else "qemu"
                pve.add_guest(VMID, f"VM {VMID}", guest_type=guest_type)
                pve.guests[VMID]["config"] = config
                pve.finish(upid, "interrupted by signal")
        return wait(*args, **kwargs)

    monkeypatch.setattr(operations, "basic_blocking_task_status", fail_then_wait)


@pytest.mark.parametrize(
    ("creation", "lock"), [("direct_creation", "clone"), ("direct_lxc", "create")]
)
def test_failed_creation_that_left_a_remnant_keeps_its_ip(
    request: pytest.FixtureRequest,
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    creation: str,
    lock: str,
) -> None:
    """PVE 沒收乾淨，殘骸連名稱都還沒寫上：不能當成別人的機器就把 IP 放掉。"""
    create = request.getfixturevalue(creation)
    _fail_the_creation_leaving(pve, monkeypatch, {"lock": lock})
    with pytest.raises(ProxmoxError, match="interrupted by signal"):
        create()
    _assert_kept_for_reconciliation(engine, pve)
    _settle(engine)
    _assert_kept_for_reconciliation(engine, pve)

    # 管理員在 PVE 上把殘骸清掉
    del pve.guests[VMID]
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_failed_creation_releases_the_ip_when_the_vmid_is_somebody_elses(
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    direct_creation: Callable[[], object],
) -> None:
    """送出後才發現號碼被佔用：那台不是這次建的，沒有用到這次配的 IP。"""
    _fail_the_creation_leaving(pve, monkeypatch, {"name": "someone-elses"})
    with pytest.raises(ProxmoxError, match="interrupted by signal"):
        direct_creation()
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_ip_stays_when_nobody_can_tell_whether_a_failed_clone_left_a_machine(
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    direct_creation: Callable[[], object],
) -> None:
    """PVE 說複製失敗，接著就連不上：PVE 收了沒有不知道，不能當成收了。"""
    pve.hold.add("qmclone")
    wait = operations.basic_blocking_task_status

    def fail_then_wait(*args: Any, **kwargs: Any) -> Any:
        for upid, task in pve.tasks.items():
            if "exitstatus" not in task:
                pve.finish(upid, "clone failed: disk is full")
        try:
            return wait(*args, **kwargs)
        finally:
            link.down = True

    monkeypatch.setattr(operations, "basic_blocking_task_status", fail_then_wait)
    with pytest.raises(ProxmoxError, match="disk is full"):
        direct_creation()
    assert _ip_vmid(engine) == VMID

    link.down = False
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


@pytest.mark.parametrize("creation", ["direct_creation", "direct_lxc", "template"])
def test_failure_before_the_ip_is_committed_does_not_touch_the_vmid(
    request: pytest.FixtureRequest,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    creation: str,
) -> None:
    """配 IP 時就失敗：號碼沒有保留住，現在佔著它的 IP 是別的建機配的。"""
    name = "template_clone" if creation == "template" else creation
    create = request.getfixturevalue(name)

    def no_free_ip(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("no free ip")

    monkeypatch.setattr(
        provisioning_service.ip_management_service, "allocate_ip", no_free_ip
    )
    allocate_vmid = provisioning_service.allocate_free_vmid

    def allocate_after_somebody_else(session: Session) -> int:
        vmid = allocate_vmid(session)
        session.rollback()
        _reserve_ip(engine, vmid)
        return vmid

    monkeypatch.setattr(
        provisioning_service, "allocate_free_vmid", allocate_after_somebody_else
    )
    if creation == "template":
        create(RuntimeError)
    else:
        with pytest.raises(ProxmoxError, match="no free ip"):
            create()
    assert _ip_vmid(engine) == VMID
    assert _row(engine) is None


# ─── IP 放不掉 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("creation", ["direct_creation", "direct_lxc", "template"])
def test_ip_that_cannot_be_released_is_released_later(
    request: pytest.FixtureRequest,
    engine: Engine,
    pve: FakePve,
    monkeypatch: pytest.MonkeyPatch,
    creation: str,
) -> None:
    """機器刪掉了、IP 放不掉：要留下可以重試的狀態，不能只記一行日誌。"""
    name = "template_clone" if creation == "template" else creation
    create = request.getfixturevalue(name)
    pve.fail_with["qmstart"] = ResourceException(500, "error", "no kvm")
    pve.fail_with["vzstart"] = ResourceException(500, "error", "no cgroup")

    def database_down(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database is down")

    with monkeypatch.context() as failing:
        failing.setattr(
            provisioning_service.ip_management_service, "release_ip", database_down
        )
        if creation == "template":
            create(ResourceException)
        else:
            with pytest.raises(ProxmoxError):
                create()
    assert VMID not in pve.guests
    assert _ip_vmid(engine) == VMID
    with Session(engine) as session:
        assert leases.blocks_vmid(session, VMID) is True

    _settle(engine)
    assert _ip_vmid(engine) == VMID
    _elapse(engine, 601)
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


# ─── 申請單（coordinator）──────────────────────────────────────────────────


@pytest.fixture
def request_creation(
    engine: Engine, pve: FakePve, link: Link, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., uuid.UUID]:
    """真的走 _provision_new_resource 與 execute_provision，只換掉規劃那一步。"""
    svc = provisioning_service
    monkeypatch.setattr(coordinator, "engine", engine)
    monkeypatch.setattr(
        svc, "get_proxmox_settings_for_node", lambda _n: SimpleNamespace(pool_name="p")
    )
    monkeypatch.setattr(svc, "_resize_clone_disk_if_needed", lambda *_: None)
    monkeypatch.setattr(
        svc.firewall_service, "setup_default_rules", lambda *_, **__: None
    )
    monkeypatch.setattr(svc.firewall_service, "get_vm_firewall_rules", lambda *_: [])
    monkeypatch.setattr(svc.guest_ssh_login, "schedule_after_start", lambda *_: None)
    from app.services.resource import quota_service

    monkeypatch.setattr(quota_service, "check_quota_for_provision", lambda *_: None)

    def plan(*, session: Session, db_request: VMRequest) -> dict[str, Any]:
        session.add(IpAllocation(ip_address="10.0.0.37", purpose="vm", vmid=VMID))
        return _provision_plan(
            target_node="pve2", net_cfg=NET_CFG, start_immediately=True
        )

    monkeypatch.setattr(svc, "plan_provision", plan)

    def create(expected: type[Exception] | None = Exception) -> uuid.UUID:
        request_id = _running_request(engine)
        with Session(engine) as session:
            request = session.get(VMRequest, request_id)
            assert request is not None
            if expected is None:
                coordinator._provision_new_resource(session=session, request=request)
            else:
                with pytest.raises(expected):
                    coordinator._provision_new_resource(
                        session=session, request=request
                    )
        return request_id

    return create


def _provisioning_status(
    engine: Engine, request_id: uuid.UUID
) -> VMProvisioningStatus | None:
    with Session(engine) as session:
        request = session.get(VMRequest, request_id)
        assert request is not None
        return request.provisioning_status


def test_request_keeps_the_ip_of_a_machine_stuck_at_power_on(
    engine: Engine,
    pve: FakePve,
    clock: _FakeClock,
    request_creation: Callable[..., uuid.UUID],
) -> None:
    pve.hold.add("qmstart")
    clock.on_tick = lambda _elapsed: None
    request_id = request_creation()
    _assert_kept_for_reconciliation(engine, pve)
    assert _provisioning_status(engine, request_id) == VMProvisioningStatus.failed

    pve.finish_all()
    _assert_reclaimed_later(engine, pve)


def test_request_cut_off_at_power_on_leaves_a_record(
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    request_creation: Callable[..., uuid.UUID],
) -> None:
    with monkeypatch.context() as cutting:
        _start_answer_is_lost(pve, link, cutting)
        request_id = request_creation()
    assert pve.guests[VMID]["status"] == "running"
    _assert_kept_for_reconciliation(engine, pve)
    assert _provisioning_status(engine, request_id) == VMProvisioningStatus.failed

    link.down = False
    _assert_reclaimed_later(engine, pve)


def _use_a_practice_reservation(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> uuid.UUID:
    """讓申請單用的是快速練習預留的 IP；回傳那次練習的 id。"""
    with Session(engine) as session:
        practice = QuickPracticeSession(
            user_id=uuid.uuid4(),
            environment_version_id=uuid.uuid4(),
            expires_at=datetime.now(UTC) + timedelta(hours=2),
        )
        session.add(practice)
        session.commit()
        practice_id = practice.id
    key = quick_practice._ip_reservation_key(practice_id, "node-1")

    def plan(*, session: Session, db_request: VMRequest) -> dict[str, Any]:
        # 和 allocate_ip(reservation_key=...) 把預留綁到機器之後一樣
        session.add(
            IpAllocation(
                ip_address="10.0.0.37", purpose="vm", vmid=VMID, reservation_key=key
            )
        )
        return _provision_plan(
            target_node="pve2",
            net_cfg=NET_CFG,
            start_immediately=True,
            ip_reservation_key=key,
        )

    monkeypatch.setattr(provisioning_service, "plan_provision", plan)
    return practice_id


def _reclaim_practice(engine: Engine, practice_id: uuid.UUID) -> None:
    with Session(engine) as session:
        practice = session.get(QuickPracticeSession, practice_id)
        assert practice is not None
        quick_practice._mark_reclaimed(session, practice)
        session.commit()


def _ip_rows(engine: Engine) -> list[tuple[str, str | None]]:
    with Session(engine) as session:
        return [
            (row.purpose, row.reservation_key)
            for row in session.exec(select(IpAllocation)).all()
        ]


def test_reserved_ip_is_not_restored_after_its_practice_was_reclaimed(
    engine: Engine,
    pve: FakePve,
    clock: _FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    request_creation: Callable[..., uuid.UUID],
) -> None:
    """快速練習的機器卡在開機：IP 留到機器收掉為止，練習卻早就回收完了。

    回收時刪不到綁著機器的預留；之後 IP 釋放時要是還原成預留，就沒有人會再刪它。
    """
    practice_id = _use_a_practice_reservation(engine, monkeypatch)
    pve.hold.add("qmstart")
    clock.on_tick = lambda _elapsed: None
    request_creation()
    _assert_kept_for_reconciliation(engine, pve)

    _reclaim_practice(engine, practice_id)
    assert _ip_vmid(engine) == VMID

    pve.finish_all()
    _assert_reclaimed_later(engine, pve)
    assert _ip_rows(engine) == [(ip_management_service.RELEASED_PURPOSE, None)]
    with Session(engine) as session:
        # 沒有留下會擋住修改網段的預留
        assert ip_management_service._reservation_holders(session) == []


def test_reserved_ip_goes_back_to_a_practice_that_is_still_open(
    engine: Engine,
    pve: FakePve,
    clock: _FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    request_creation: Callable[..., uuid.UUID],
) -> None:
    practice_id = _use_a_practice_reservation(engine, monkeypatch)
    key = quick_practice._ip_reservation_key(practice_id, "node-1")
    pve.hold.add("qmstart")
    clock.on_tick = lambda _elapsed: None
    request_creation()

    pve.finish_all()
    _assert_reclaimed_later(engine, pve)
    assert _ip_rows(engine) == [("quick_practice_reserved", key)]

    # 還原回去的預留，練習回收時刪得到
    _reclaim_practice(engine, practice_id)
    assert _ip_rows(engine) == []


@pytest.mark.parametrize("refused", ["qmclone", "qmstart"])
def test_request_releases_the_ip_when_no_machine_is_left(
    engine: Engine,
    pve: FakePve,
    request_creation: Callable[..., uuid.UUID],
    refused: str,
) -> None:
    pve.fail_with[refused] = ResourceException(500, "error", "refused")
    request_id = request_creation()
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None
    assert _row(engine) is None
    assert _provisioning_status(engine, request_id) == VMProvisioningStatus.failed


def test_request_is_marked_failed_even_when_its_ip_cannot_be_released(
    engine: Engine,
    pve: FakePve,
    monkeypatch: pytest.MonkeyPatch,
    request_creation: Callable[..., uuid.UUID],
) -> None:
    pve.fail_with["qmclone"] = ResourceException(500, "error", "no space left")

    def broken_release(session: Session, *_args: object, **_kwargs: object) -> None:
        # 讓交易真的壞掉：沒有 rollback 的話，後面標記申請單也會失敗
        session.add(IpAllocation(ip_address="10.0.0.37", purpose="vm", vmid=VMID))
        session.flush()

    with monkeypatch.context() as failing:
        failing.setattr(
            coordinator.ip_management_service, "release_ip", broken_release
        )
        request_id = request_creation(ResourceException)
    assert _provisioning_status(engine, request_id) == VMProvisioningStatus.failed
    assert _ip_vmid(engine) == VMID

    _elapse(engine, 601)
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def _cancel_during_the_clone(engine: Engine, pve: FakePve, how: str) -> None:
    """機器在建的時候，申請單被取消或整張不見。"""
    submit = pve.submit

    def submit_then_cancel(kind: str, *args: Any) -> str:
        upid = submit(kind, *args)
        if kind == "qmstart":
            with Session(engine) as session:
                request = session.exec(select(VMRequest)).one()
                if how == "cancelled":
                    request.status = VMRequestStatus.cancelled
                    session.add(request)
                else:
                    session.delete(request)
                session.commit()
        return upid

    pve.submit = submit_then_cancel  # type: ignore[method-assign]


@pytest.mark.parametrize("how", ["cancelled", "vanished"])
def test_machine_of_a_dropped_request_is_removed_with_its_ip(
    engine: Engine,
    pve: FakePve,
    request_creation: Callable[..., uuid.UUID],
    how: str,
) -> None:
    _cancel_during_the_clone(engine, pve, how)
    request_creation(None if how == "cancelled" else NotFoundError)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


@pytest.mark.parametrize("how", ["cancelled", "vanished"])
def test_machine_of_a_dropped_request_keeps_its_ip_until_it_is_removed(
    engine: Engine,
    pve: FakePve,
    link: Link,
    monkeypatch: pytest.MonkeyPatch,
    request_creation: Callable[..., uuid.UUID],
    how: str,
) -> None:
    """要收掉的機器正開著，收的時候 PVE 斷線：以前照樣把它的 IP 配給別人。"""
    _cancel_during_the_clone(engine, pve, how)
    cleanup = provisioning_service.cleanup_failed_resource

    def cut_off(*args: Any, **kwargs: Any) -> bool:
        link.down = True
        return cleanup(*args, **kwargs)

    with monkeypatch.context() as cutting:
        cutting.setattr(provisioning_service, "cleanup_failed_resource", cut_off)
        request_creation(None if how == "cancelled" else NotFoundError)
    assert pve.guests[VMID]["status"] == "running"
    _assert_kept_for_reconciliation(engine, pve)

    link.down = False
    _assert_reclaimed_later(engine, pve)


# ─── IP 已提交、還沒送出任何東西就被砍 ─────────────────────────────────────


def _age_ip(engine: Engine, seconds: float) -> None:
    with Session(engine) as session:
        allocation = session.exec(select(IpAllocation)).one()
        allocation.allocated_at = datetime.now(UTC) - timedelta(seconds=seconds)
        session.add(allocation)
        session.commit()


@pytest.mark.parametrize("creation", ["direct_creation", "template"])
def test_ip_of_a_creation_killed_before_its_first_request_is_released(
    request: pytest.FixtureRequest,
    engine: Engine,
    pve: FakePve,
    monkeypatch: pytest.MonkeyPatch,
    creation: str,
) -> None:
    name = "template_clone" if creation == "template" else creation
    create = request.getfixturevalue(name)
    with monkeypatch.context() as killing:
        if creation == "template":
            _kill_at(killing, clone_service, "clone_to_node")
            create(_Killed)  # type: ignore[arg-type]
        else:
            _kill_at(killing, provisioning_service, "_clone_vm_to_node")
            with pytest.raises(_Killed):
                create()
    assert _fences(engine) == []
    assert _ip_vmid(engine) == VMID

    # 租約還沒過期，原本的行程可能還活著
    _settle(engine)
    assert _fences(engine) == []

    _elapse(engine, leases.GPU_APPLY_TTL_SECONDS + leases.CONTEXT_GRACE_SECONDS + 1)
    _age_ip(engine, 2 * DAY)
    _settle(engine)
    # 先擋住這個 VMID，過了沉澱時間、問過 PVE 才放 IP
    assert _ip_vmid(engine) == VMID
    with Session(engine) as session:
        assert leases.blocks_vmid(session, VMID) is True
    _elapse(engine, 601)
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def _dead_lease_without_fences(engine: Engine, **ip_fields: Any) -> None:
    from tests.test_resource_operation_lease_recovery import _insert_lease

    _insert_lease(engine, [], expired_for=leases.CONTEXT_GRACE_SECONDS + 1)
    _reserve_ip(engine, **ip_fields)


def test_ip_given_out_after_the_dead_lease_is_not_taken_back(
    engine: Engine, pve: FakePve
) -> None:
    """過期的租約不擋 VMID：同號的新建機剛配好 IP、還沒拿到租約。"""
    _dead_lease_without_fences(engine)
    for _round in range(3):
        _settle(engine)
    assert _ip_vmid(engine) == VMID
    # 擋不住新的建機
    assert _row(engine) is None


@pytest.mark.parametrize("claimed", [True, False], ids=["registered", "unregistered"])
def test_ip_of_an_existing_machine_is_not_released_after_a_dead_lease(
    engine: Engine, pve: FakePve, claimed: bool
) -> None:
    pve.add_guest(VMID, "student-vm", status="running")
    _dead_lease_without_fences(
        engine, allocated_at=datetime.now(UTC) - timedelta(days=2)
    )
    if claimed:
        with Session(engine) as session:
            session.add(
                Resource(
                    vmid=VMID,
                    user_id=_user(session).id,
                    environment_type="lab",
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()
    _settle(engine)
    if _row(engine) is not None:
        _elapse(engine, 601)
        _settle(engine)
    assert pve.guests[VMID]["status"] == "running"
    assert pve.called("qmstop") == []
    assert _ip_vmid(engine) == VMID
    assert _row(engine) is None
