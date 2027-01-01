"""範本更新循環的暫存母機要有自己的 IP（in-memory SQLite，PVE 換成記憶體裡的替身）。

轉範本時母機的 IP 會收回重配，但母機的 PVE 設定（ipconfig0／net0）仍寫著它，
PVE 複製又會原樣抄給暫存母機。這裡用真的 IP 配發紀錄確認：

- 暫存母機登記之前，網路設定就已經改成新配的 IP
- 克隆失敗、克隆期間取消、取消更新、完成更新都會把 IP 還回去
- 機器還在 PVE 上時不會先把它的 IP 放掉
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import ConflictError, NotFoundError, ProxmoxError
from app.models import (
    NatRule,
    Resource,
    ReverseProxyRule,
    SubnetConfig,
    User,
    UserRole,
    VMTemplate,
    VMTemplateStatus,
    VMTemplateVisibility,
)
from app.models.ip_allocation import IpAllocation
from app.services.network import (
    ip_management_service,
    nat_service,
    reverse_proxy_service,
)
from app.services.proxmox import provisioning_service
from app.services.template import template_service as ts

MASTER = 105
STUDENT_VM = 110
TEMP = 120
TEMP_NAME = f"tpl-{MASTER}-edit"
# 母機轉範本前的 IP，已經收回並配給學生的機器
RECYCLED_IP = "10.0.0.2"
NEXT_IP = "10.0.0.3"


class FakePve:
    """只有設定檔的 PVE：複製會把來源設定原樣抄過去，protection 沒解除不能刪。"""

    def __init__(self) -> None:
        self.machines: dict[int, dict[str, Any]] = {}
        self.deleted: list[int] = []
        self.listing_down = False
        self.on_clone: Callable[[int], None] = lambda _newid: None
        self.on_update: Callable[[int, dict[str, Any]], None] = lambda _v, _p: None

    def add(self, vmid: int, kind: str, name: str, **config: Any) -> None:
        self.machines[vmid] = {"type": kind, "name": name, "config": dict(config)}

    def config(self, vmid: int) -> dict[str, Any]:
        return self.machines[vmid]["config"]

    def _clone(self, vmid: int, newid: int, name: str) -> None:
        if newid in self.machines:
            raise ProxmoxError(
                f"unable to create VM {newid}: VM {newid} already exists"
            )
        source = self.machines[vmid]
        self.machines[newid] = {
            "type": source["type"],
            "name": name,
            "config": dict(source["config"]),
        }
        # 複製完成後的步驟（清掉繼承的 protection）也可能失敗，on_clone 在它之前
        self.on_clone(newid)
        self.config(newid).pop("protection", None)

    def clone_vm(
        self, _node: str, vmid: int, *, newid: int, name: str, **_: Any
    ) -> None:
        self._clone(vmid, newid, name)

    def clone_lxc(
        self, _node: str, vmid: int, *, newid: int, hostname: str, **_: Any
    ) -> None:
        self._clone(vmid, newid, hostname)

    def update_config(self, _node: str, vmid: int, _kind: str, **params: Any) -> None:
        self.on_update(vmid, params)
        self.config(vmid).update(params)

    def unprotect(self, _node: str, vmid: int, _kind: str = "qemu") -> None:
        self.config(vmid).pop("protection", None)

    def protect(self, _node: str, vmid: int, _kind: str = "qemu") -> None:
        self.config(vmid)["protection"] = 1

    def delete(self, _node: str, vmid: int, _kind: str, **_: Any) -> None:
        if self.config(vmid).get("protection"):
            raise ProxmoxError(f"can't remove VM {vmid} - protection mode enabled")
        del self.machines[vmid]
        self.deleted.append(vmid)

    def find_resource(self, vmid: int, *, strict: bool = False) -> dict[str, Any]:
        if self.listing_down:
            # 與 operations.find_resource 一致：連線列不出來時，嚴格模式不說「不存在」
            if strict:
                raise ProxmoxError("connection unavailable")
            raise NotFoundError(f"Resource {vmid} not found")
        machine = self.machines.get(vmid)
        if machine is None:
            raise NotFoundError(f"Resource {vmid} not found")
        return {
            "vmid": vmid,
            "node": "pve1",
            "type": machine["type"],
            "name": machine["name"],
        }


@pytest.fixture()
def eng(monkeypatch: pytest.MonkeyPatch) -> Engine:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    # 外鍵要真的檢查：IP 連到資源列的寫入順序錯了在 PostgreSQL 會失敗
    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(ts, "engine", engine)
    monkeypatch.setattr(ts, "report_progress", lambda *a: None)
    return engine


@pytest.fixture()
def sess(eng: Engine) -> Iterator[Session]:
    with Session(eng) as session:
        session.add(
            SubnetConfig(
                id=1,
                cidr="10.0.0.0/29",
                gateway="10.0.0.1",
                bridge_name="vmbr1",
                vlan_tag=30,
                gateway_vm_ip="10.0.0.6",
            )
        )
        session.add(IpAllocation(ip_address="10.0.0.1", purpose="gateway"))
        session.add(IpAllocation(ip_address="10.0.0.6", purpose="gateway_vm"))
        session.commit()
        yield session


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> FakePve:
    fake = FakePve()

    @contextmanager
    def no_lock() -> Iterator[None]:
        yield

    ops = ts.proxmox_ops
    monkeypatch.setattr(ops, "vmid_allocation_lock", no_lock)
    monkeypatch.setattr(ops, "clone_vm", fake.clone_vm)
    monkeypatch.setattr(ops, "clone_lxc", fake.clone_lxc)
    monkeypatch.setattr(ops, "update_config", fake.update_config)
    monkeypatch.setattr(ops, "unprotect_template_guest", fake.unprotect)
    monkeypatch.setattr(ops, "protect_template_guest", fake.protect)
    monkeypatch.setattr(ops, "delete_resource", fake.delete)
    monkeypatch.setattr(ops, "find_resource", fake.find_resource)
    monkeypatch.setattr(ops, "next_vmid", lambda: TEMP)
    monkeypatch.setattr(provisioning_service.proxmox_service, "next_vmid", lambda: TEMP)
    monkeypatch.setattr(
        ts, "get_proxmox_settings_for_node", lambda node: SimpleNamespace(pool_name="p")
    )
    monkeypatch.setattr(ts, "get_connection_id_for_node", lambda node: None)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: False)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: None)
    return fake


def _user(session: Session, email: str) -> uuid.UUID:
    user = User(email=email, hashed_password="x", role=UserRole.teacher)
    session.add(user)
    session.commit()
    return user.id


def _scenario(
    session: Session,
    pve: FakePve,
    *,
    kind: str = "qemu",
    status: VMTemplateStatus = VMTemplateStatus.updating,
    owned: bool = True,
) -> SimpleNamespace:
    """母機的設定還寫著已經配給學生機器的 IP，老師開始更新循環。"""
    teacher = _user(session, "teacher@example.com")
    student = _user(session, "student@example.com")
    network = (
        {"net0": f"name=eth0,bridge=vmbr1,tag=30,ip={RECYCLED_IP}/29,gw=10.0.0.1"}
        if kind == "lxc"
        else {
            "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr1,tag=30,firewall=1",
            "ipconfig0": f"ip={RECYCLED_IP}/29,gw=10.0.0.1",
        }
    )
    pve.add(MASTER, kind, "ubuntu-lab", protection=1, onboot=0, **network)
    pve.add(STUDENT_VM, "qemu", "student-vm", ipconfig0=f"ip={RECYCLED_IP}/29")
    session.add(
        Resource(
            vmid=STUDENT_VM,
            user_id=student,
            environment_type="Custom",
            created_at=datetime.now(UTC),
        )
    )
    session.commit()
    assert ip_management_service.allocate_ip(session, STUDENT_VM, "vm") == RECYCLED_IP
    template = VMTemplate(
        pve_vmid=MASTER,
        source_vmid=None,
        name="ubuntu-lab",
        owner_id=teacher if owned else None,
        node="pve1",
        resource_type=kind,
        status=status,
        visibility=VMTemplateVisibility.private,
    )
    session.add(template)
    session.commit()
    return SimpleNamespace(template_id=template.id, teacher=teacher, kind=kind)


def _clone(case: SimpleNamespace, *, pve_vmid: int = MASTER) -> dict[str, Any]:
    return ts.run_update_clone_task(
        uuid.uuid4(),
        {
            "template_id": str(case.template_id),
            "pve_vmid": pve_vmid,
            "resource_type": case.kind,
            "node": "pve1",
        },
    )


def _cancel(case: SimpleNamespace, temp_vmid: int | None = TEMP) -> dict[str, Any]:
    return ts.run_update_cancel_task(
        uuid.uuid4(),
        {
            "template_id": str(case.template_id),
            "temp_vmid": temp_vmid,
            "pve_vmid": MASTER,
            "resource_type": case.kind,
            "node": "pve1",
        },
    )


def _finish(case: SimpleNamespace) -> dict[str, Any]:
    return ts.run_update_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(case.template_id),
            "old_pve_vmid": MASTER,
            "temp_vmid": TEMP,
            "resource_type": case.kind,
            "node": "pve1",
        },
    )


def _ips(session: Session) -> dict[str, int]:
    """配給機器的 IP（ip → vmid）；閘道等保留位址不算。"""
    session.expire_all()
    return {
        row.ip_address: row.vmid
        for row in session.exec(select(IpAllocation)).all()
        if row.vmid is not None
    }


def _template(session: Session, case: SimpleNamespace) -> VMTemplate:
    session.expire_all()
    template = session.get(VMTemplate, case.template_id)
    assert template is not None
    return template


def _raise(message: str) -> Callable[..., None]:
    def boom(*_a: Any, **_k: Any) -> None:
        raise ProxmoxError(message)

    return boom


# ---------------------------------------------------------------------------
# 克隆：暫存母機拿到自己的 IP
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
def test_update_clone_gets_its_own_ip_before_it_is_registered(
    sess: Session, pve: FakePve, eng: Engine, kind: str
) -> None:
    case = _scenario(sess, pve, kind=kind)
    registered_when_rewritten: list[bool] = []

    def spy(vmid: int, _params: dict[str, Any]) -> None:
        with Session(eng) as other:
            registered_when_rewritten.append(other.get(Resource, vmid) is not None)

    pve.on_update = spy

    assert _clone(case) == {"vmid": TEMP}

    # 母機的舊 IP 是學生的，暫存母機要拿另一個
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM, NEXT_IP: TEMP}
    written = pve.config(TEMP)
    assert RECYCLED_IP not in f"{written.get('ipconfig0')} {written['net0']}"
    if kind == "lxc":
        assert written["net0"] == (
            f"name=eth0,bridge=vmbr1,tag=30,ip={NEXT_IP}/29,gw=10.0.0.1,firewall=1"
        )
        assert "ipconfig0" not in written
    else:
        assert written["net0"] == "virtio,bridge=vmbr1,tag=30,firewall=1"
        assert written["ipconfig0"] == f"ip={NEXT_IP}/29,gw=10.0.0.1"
    # 登記成資源之後擁有者就能開機，所以網路設定一定要先改好
    assert registered_when_rewritten == [False]
    # 名稱是完成／取消更新時辨識暫存母機的依據，不能跟著改
    assert pve.machines[TEMP]["name"] == TEMP_NAME

    resource = sess.get(Resource, TEMP)
    assert resource is not None
    assert resource.user_id == case.teacher
    allocation = sess.exec(
        select(IpAllocation).where(IpAllocation.ip_address == NEXT_IP)
    ).one()
    assert allocation.resource_vmid == TEMP
    assert _template(sess, case).source_vmid == TEMP


def test_update_clone_writes_configured_dns(
    sess: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _scenario(sess, pve)
    monkeypatch.setattr(ip_management_service, "get_dns_servers", lambda _c: "10.0.0.6")
    _clone(case)
    assert pve.config(TEMP)["nameserver"] == "10.0.0.6"


def test_update_clone_of_ownerless_template_still_gets_ip_and_returns_it(
    sess: Session, pve: FakePve
) -> None:
    """沒有擁有者就不登記 Resource，IP 不能連到不存在的資源列。"""
    case = _scenario(sess, pve, owned=False)
    assert _clone(case) == {"vmid": TEMP}
    assert _ips(sess)[NEXT_IP] == TEMP
    assert sess.get(Resource, TEMP) is None

    assert _cancel(case)["temp_removed"] is True
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}


# ---------------------------------------------------------------------------
# 克隆失敗
# ---------------------------------------------------------------------------


def _assert_rolled_back(sess: Session, case: SimpleNamespace) -> VMTemplate:
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, TEMP) is None
    template = _template(sess, case)
    assert template.status == VMTemplateStatus.ready
    assert template.source_vmid is None
    assert template.error_message
    return template


def test_clone_rejected_by_pve_returns_the_ip(
    sess: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _scenario(sess, pve)
    monkeypatch.setattr(ts.proxmox_ops, "clone_vm", _raise("storage full"))
    with pytest.raises(ProxmoxError):
        _clone(case)
    assert _assert_rolled_back(sess, case).error_message == "storage full"
    assert pve.deleted == []


def test_clone_failing_after_the_copy_removes_the_protected_machine(
    sess: Session, pve: FakePve
) -> None:
    """複製完才失敗：機器還帶著從母機抄來的 protection 與舊 IP。"""
    case = _scenario(sess, pve)
    pve.on_clone = _raise("reading config failed")
    with pytest.raises(ProxmoxError):
        _clone(case)
    _assert_rolled_back(sess, case)
    assert pve.deleted == [TEMP]


def test_vmid_collision_does_not_delete_the_other_machine(
    sess: Session, pve: FakePve
) -> None:
    case = _scenario(sess, pve)
    pve.add(TEMP, "qemu", "someone-else")
    with pytest.raises(ProxmoxError):
        _clone(case)
    _assert_rolled_back(sess, case)
    assert pve.deleted == []
    assert pve.machines[TEMP]["name"] == "someone-else"


def test_failing_to_rewrite_network_discards_the_clone(
    sess: Session, pve: FakePve
) -> None:
    """網路設定改不了就不能交給擁有者：那台機器還寫著別人的 IP。"""
    case = _scenario(sess, pve)
    pve.on_update = _raise("config locked")
    with pytest.raises(ProxmoxError):
        _clone(case)
    _assert_rolled_back(sess, case)
    assert pve.deleted == [TEMP]


def test_failing_to_register_discards_the_clone(
    sess: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _scenario(sess, pve)
    monkeypatch.setattr(ip_management_service, "link_ip_to_resource", _raise("db down"))
    with pytest.raises(ProxmoxError):
        _clone(case)
    _assert_rolled_back(sess, case)
    assert pve.deleted == [TEMP]


def test_undeletable_clone_keeps_its_ip_and_is_reported(
    sess: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """機器還在 PVE 上就不能把寫進它設定的 IP 配給別人。"""
    case = _scenario(sess, pve)
    monkeypatch.setattr(ip_management_service, "link_ip_to_resource", _raise("db down"))
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", _raise("locked"))
    with pytest.raises(ProxmoxError):
        _clone(case)
    assert _ips(sess)[NEXT_IP] == TEMP
    template = _template(sess, case)
    assert template.status == VMTemplateStatus.ready
    assert str(TEMP) in (template.error_message or "")
    assert "db down" in (template.error_message or "")


def test_no_free_ip_aborts_before_cloning(sess: Session, pve: FakePve) -> None:
    case = _scenario(sess, pve)
    for vmid in (201, 202, 203):
        ip_management_service.allocate_ip(sess, vmid, "vm")
    sess.commit()
    before = _ips(sess)
    with pytest.raises(ConflictError):
        _clone(case)
    assert TEMP not in pve.machines
    assert _ips(sess) == before
    assert _template(sess, case).status == VMTemplateStatus.ready


# ---------------------------------------------------------------------------
# 克隆期間取消
# ---------------------------------------------------------------------------


def test_cancel_while_cloning_leaves_neither_machine_nor_ip(
    sess: Session, pve: FakePve
) -> None:
    case = _scenario(sess, pve)
    pve.on_clone = lambda _newid: _cancel(case, temp_vmid=None)

    result = _clone(case)

    assert result["vmid"] is None
    assert str(TEMP) in result["warning"]
    assert pve.deleted == [TEMP]
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, TEMP) is None
    template = _template(sess, case)
    assert template.status == VMTemplateStatus.ready
    assert template.source_vmid is None


def test_cancel_queued_before_the_clone_was_registered_still_removes_it(
    sess: Session, pve: FakePve
) -> None:
    """送出取消時 payload 還沒有暫存母機的 VMID，執行時它已經登記好了。"""
    case = _scenario(sess, pve)
    _clone(case)
    assert _cancel(case, temp_vmid=None)["temp_removed"] is True
    assert pve.deleted == [TEMP]
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, TEMP) is None


def test_second_clone_of_the_same_cycle_is_discarded(
    sess: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _scenario(sess, pve)
    _clone(case)
    monkeypatch.setattr(
        provisioning_service.proxmox_service, "next_vmid", lambda: TEMP + 1
    )
    assert _clone(case)["vmid"] is None
    assert pve.deleted == [TEMP + 1]
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM, NEXT_IP: TEMP}
    assert _template(sess, case).source_vmid == TEMP


def test_start_forgets_the_previous_source_vmid(sess: Session, pve: FakePve) -> None:
    """更新前 source_vmid 可能是舊的來源機器，留著會讓新的暫存母機登記不了。"""
    case = _scenario(sess, pve, status=VMTemplateStatus.ready)
    template = _template(sess, case)
    template.source_vmid = 77
    sess.add(template)
    sess.commit()
    teacher = SimpleNamespace(id=case.teacher, role="teacher", is_superuser=False)

    ts._prepare_update_start(sess, teacher, case.template_id)

    assert _template(sess, case).source_vmid is None
    assert _clone(case) == {"vmid": TEMP}


# ---------------------------------------------------------------------------
# 取消與完成更新：還回 IP、撤掉對外轉發
# ---------------------------------------------------------------------------


@pytest.fixture()
def gateway(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Gateway 上目前生效的 NAT 目標與反向代理網域；down=True 時同步失敗。"""
    state = SimpleNamespace(nat=[NEXT_IP], domains=["lab.example.com"], down=False)

    def sync_stream(_session: Any, rules: list | None = None) -> None:
        if state.down:
            raise ProxmoxError("gateway unreachable")
        state.nat = [rule.vm_ip for rule in rules or []]

    def sync_http(session: Session, *, exclude_rule_ids=None) -> None:
        state.domains = [
            r.domain
            for r in session.exec(select(ReverseProxyRule)).all()
            if r.id not in (exclude_rule_ids or set())
        ]

    monkeypatch.setattr(nat_service, "_sync_nginx_stream", sync_stream)
    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", sync_http)
    monkeypatch.setattr(
        reverse_proxy_service, "_cleanup_managed_dns_record", lambda *a: None
    )
    return state


def _publish(session: Session) -> None:
    session.add(
        NatRule(
            ssh_host="",
            vmid=TEMP,
            vm_ip=NEXT_IP,
            external_port=30001,
            internal_port=22,
            protocol="tcp",
        )
    )
    session.add(
        ReverseProxyRule(
            vmid=TEMP, vm_ip=NEXT_IP, domain="lab.example.com", internal_port=80
        )
    )
    session.commit()


def test_cancel_returns_the_ip_and_withdraws_routes(
    sess: Session, pve: FakePve, gateway: SimpleNamespace
) -> None:
    case = _scenario(sess, pve)
    _clone(case)
    _publish(sess)

    assert _cancel(case) == {"vmid": MASTER, "temp_removed": True}

    assert pve.deleted == [TEMP]
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, TEMP) is None
    assert (gateway.nat, gateway.domains) == ([], [])
    assert _template(sess, case).status == VMTemplateStatus.ready


def test_finish_returns_the_ip_and_next_cycle_rewrites_it_again(
    sess: Session,
    pve: FakePve,
    gateway: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _scenario(sess, pve)
    _clone(case)
    _publish(sess)

    assert _finish(case)["vmid"] == TEMP

    assert pve.deleted == [MASTER]
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, TEMP) is None
    assert (gateway.nat, gateway.domains) == ([], [])
    template = _template(sess, case)
    assert (template.pve_vmid, template.status) == (TEMP, VMTemplateStatus.ready)

    # 新母機的設定還留著剛收回的 IP，它配給別人之後再更新一次
    # （收回的 IP 要等排程確認沒有防火牆規則指向它才放行，見 peer_rule_cleanup）
    held = ip_management_service.list_released_ips(sess, before=datetime.now(UTC))
    ip_management_service.free_released_ips(sess, [row.id for row in held])
    assert ip_management_service.allocate_ip(sess, 130, "vm") == NEXT_IP
    sess.commit()
    teacher = SimpleNamespace(id=case.teacher, role="teacher", is_superuser=False)
    ts._prepare_update_start(sess, teacher, case.template_id)
    monkeypatch.setattr(provisioning_service.proxmox_service, "next_vmid", lambda: 140)
    assert _clone(case, pve_vmid=TEMP) == {"vmid": 140}
    assert pve.config(140)["ipconfig0"] == "ip=10.0.0.4/29,gw=10.0.0.1"
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM, NEXT_IP: 130, "10.0.0.4": 140}


@pytest.mark.parametrize("action", [_cancel, _finish])
def test_gateway_failure_keeps_the_ip_and_can_be_retried(
    sess: Session,
    pve: FakePve,
    gateway: SimpleNamespace,
    action: Callable[[SimpleNamespace], dict[str, Any]],
) -> None:
    """轉發撤不掉就不能放掉 IP，否則外部連線會導到下一台拿到它的機器。"""
    case = _scenario(sess, pve)
    _clone(case)
    _publish(sess)
    gateway.down = True

    with pytest.raises(ProxmoxError):
        action(case)

    assert pve.deleted == []
    assert _ips(sess)[NEXT_IP] == TEMP
    template = _template(sess, case)
    assert template.status == VMTemplateStatus.updating
    assert template.error_message == "gateway unreachable"

    gateway.down = False
    action(case)
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert gateway.nat == []
    assert _template(sess, case).status == VMTemplateStatus.ready


def test_finish_failure_keeps_the_ip(
    sess: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成更新失敗時暫存母機還要繼續用。"""
    case = _scenario(sess, pve)
    _clone(case)
    monkeypatch.setattr(ts, "_ensure_stopped", _raise("cannot stop"))
    with pytest.raises(ProxmoxError):
        _finish(case)
    assert _ips(sess)[NEXT_IP] == TEMP
    assert sess.get(Resource, TEMP) is not None


def test_cancel_after_the_machine_vanished_returns_the_ip(
    sess: Session, pve: FakePve
) -> None:
    case = _scenario(sess, pve)
    _clone(case)
    del pve.machines[TEMP]
    assert _cancel(case)["temp_removed"] is False
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, TEMP) is None


def test_cancel_does_not_free_the_ip_while_pve_cannot_be_listed(
    sess: Session, pve: FakePve
) -> None:
    """連線列不出清單不代表機器不在：它可能正開著用這個 IP。"""
    case = _scenario(sess, pve)
    _clone(case)
    pve.listing_down = True
    with pytest.raises(ProxmoxError):
        _cancel(case)
    assert _ips(sess)[NEXT_IP] == TEMP
    assert sess.get(Resource, TEMP) is not None
    assert _template(sess, case).status == VMTemplateStatus.updating

    pve.listing_down = False
    assert _cancel(case)["temp_removed"] is True
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}


def test_cancel_keeps_records_of_a_machine_it_does_not_recognise(
    sess: Session, pve: FakePve
) -> None:
    """名稱對不上就不刪機器；機器還在，資源與 IP 也要留著給擁有者自己處理。"""
    case = _scenario(sess, pve)
    _clone(case)
    pve.machines[TEMP]["name"] = "renamed"
    assert _cancel(case)["temp_removed"] is False
    assert pve.deleted == []
    assert _ips(sess)[NEXT_IP] == TEMP
    assert sess.get(Resource, TEMP) is not None
    assert _template(sess, case).status == VMTemplateStatus.ready


def test_cancel_does_not_touch_the_ip_of_a_reused_vmid(
    sess: Session, pve: FakePve
) -> None:
    case = _scenario(sess, pve)
    template = _template(sess, case)
    template.source_vmid = STUDENT_VM
    sess.add(template)
    sess.commit()
    assert _cancel(case, temp_vmid=STUDENT_VM)["temp_removed"] is False
    assert pve.deleted == []
    assert _ips(sess) == {RECYCLED_IP: STUDENT_VM}
    assert sess.get(Resource, STUDENT_VM) is not None
