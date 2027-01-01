# ruff: noqa: F811  (pytest fixtures 從另一個測試檔借來)
"""三條 VM 建機路徑要告訴防火牆來源有沒有 cloud-init。

母機的 PVE 設定一律帶著 cloud-init 磁碟與密碼，克隆會原樣抄過去，所以只看 PVE 設定分不
出來。三條路徑都走正式程式，PVE 是會記住機器、設定與防火牆的替身，資料庫是真的 SQLite。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from app.core.config import settings
from app.models import (
    IpAllocation,
    Resource,
    SubnetConfig,
    VMProvisioningStatus,
    VMRequest,
    VMTemplate,
    VMTemplateStatus,
)
from app.schemas import VMCreateRequest
from app.services.network import firewall_service
from app.services.proxmox import provisioning_service
from app.services.resource import quota_service, reset_service
from app.services.scheduling import coordinator
from app.services.template import clone_service, password_policy
from tests.test_resource_operation_lease_recovery import (  # noqa: F401
    NODE,
    TEMPLATE,
    VMID,
    FakePve,
    _running_request,
    _user,
    empty_database,
    engine,
    pve,
)
from tests.utils.pve_firewall import FakeGuestFirewall

pytestmark = pytest.mark.real_operation_lease

FILTER = "ipfilter-net0"


class Lab:
    """一台母機、三種建法；``told`` 是建機流程告訴防火牆的值。"""

    def __init__(self, engine: Engine, pve: FakePve) -> None:
        self.engine = engine
        self.pve = pve
        self.told: list[bool | None] = []
        # 母機以前也被限制過，那份 ipset 會跟著克隆過來
        source = FakeGuestFirewall()
        source.ipsets[FILTER] = [
            {"cidr": "10.0.0.90", "comment": "SkyLab:allocated-ip"}
        ]
        source.ipset_comments[FILTER] = f"SkyLab:ipfilter:{TEMPLATE}"
        self.firewalls = {TEMPLATE: source}

    def firewall_of(self, vmid: int) -> FakeGuestFirewall:
        if vmid not in self.firewalls:
            assert vmid in self.pve.guests
            self.firewalls[vmid] = self.firewalls[TEMPLATE].clone()
        return self.firewalls[vmid]

    def register_template(
        self,
        settable: bool,
        status: VMTemplateStatus = VMTemplateStatus.ready,
    ) -> uuid.UUID:
        created = datetime.now(UTC) - timedelta(days=30)
        with Session(self.engine) as session:
            template = VMTemplate(
                name="lab",
                pve_vmid=TEMPLATE,
                source_vmid=TEMPLATE,
                node=NODE,
                resource_type="qemu",
                status=status,
                owner_id=uuid.uuid4(),
                password_settable=settable,
                created_at=created,
                updated_at=created,
            )
            session.add(template)
            session.commit()
            return template.id

    def ip(self) -> str | None:
        with Session(self.engine) as session:
            return session.exec(
                select(IpAllocation.ip_address).where(IpAllocation.vmid == VMID)
            ).first()

    # 三條建機路徑

    def create_directly(self) -> None:
        with Session(self.engine) as session:
            provisioning_service.create_vm(
                session=session,
                vm_data=VMCreateRequest(
                    hostname="student-vm",
                    template_id=TEMPLATE,
                    username="student",
                    password="Str0ng!Pass",
                    cores=2,
                    memory=2048,
                    environment_type="lab",
                    start=True,
                ),
                user_id=uuid.uuid4(),
            )

    def create_from_request(self) -> uuid.UUID:
        request_id = _running_request(
            self.engine,
            template_id=TEMPLATE,
            username="student",
            password_hash="$6$salt$hash",
            cores=2,
            memory=2048,
            environment_type="lab",
        )
        with Session(self.engine) as session:
            request = session.get(VMRequest, request_id)
            assert request is not None
            coordinator._provision_new_resource(session=session, request=request)
        return request_id

    def clone(self, template_id: uuid.UUID, **payload: Any) -> None:
        # run_clone_task 執行時會確認擁有者帳號還在，所以要用真的帳號
        with Session(self.engine) as session:
            user_id = _user(session).id
        clone_service.run_clone_task(
            uuid.uuid4(),
            {
                "template_id": str(template_id),
                "user_id": str(user_id),
                "hostname": "student-vm",
                **payload,
            },
        )


@pytest.fixture
def lab(engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch) -> Lab:
    lab = Lab(engine, pve)
    pve.guests[TEMPLATE]["config"].update(
        scsi0="local-lvm:vm-900-disk-0,size=20G",
        ide2="local-lvm:vm-900-cloudinit,media=cdrom,size=4M",
        cipassword="**********",
        ipconfig0="ip=10.0.0.90/24,gw=10.0.0.1",
    )
    with Session(engine) as session:
        session.add(
            SubnetConfig(
                cidr="10.0.0.0/24",
                gateway="10.0.0.1",
                bridge_name="vmbr1",
                gateway_vm_ip="10.0.0.2",
            )
        )
        session.commit()

    svc = provisioning_service
    pool = lambda _node: SimpleNamespace(pool_name="p")  # noqa: E731
    for module in (svc, clone_service):
        monkeypatch.setattr(module, "get_proxmox_settings_for_node", pool)
        monkeypatch.setattr(module, "get_connection_id_for_node", lambda _node: None)
    monkeypatch.setattr(coordinator, "get_connection_id_for_node", lambda _node: None)
    for module in (svc.proxmox_service, clone_service.proxmox_ops):
        monkeypatch.setattr(module, "find_resource", lambda vmid: pve.guests[vmid])
    monkeypatch.setattr(
        svc.proxmox_service, "find_vm_template", lambda vmid: pve.guests[vmid]
    )
    for module in (clone_service, coordinator):
        monkeypatch.setattr(module, "engine", engine)
    monkeypatch.setattr(clone_service, "report_progress", lambda *_: None)
    monkeypatch.setattr(svc.guest_ssh_login, "schedule_after_start", lambda *_: None)
    monkeypatch.setattr(svc, "initial_guest_os_identity", lambda **_: None)
    monkeypatch.setattr(svc, "_resolve_managed_storage", lambda **_: "local-lvm")
    monkeypatch.setattr(svc, "_resize_clone_disk_if_needed", lambda *_: None)
    monkeypatch.setattr(
        svc,
        "vm_request_placement_service",
        SimpleNamespace(
            _to_placement_request=lambda _request: object(),
            DEFAULT_PLACEMENT_STRATEGY="balanced",
        ),
    )
    monkeypatch.setattr(
        svc,
        "_select_request_placement",
        lambda **_: SimpleNamespace(
            node=NODE, strategy="balanced", plan=SimpleNamespace(feasible=True)
        ),
    )
    monkeypatch.setattr(quota_service, "check_quota_for_provision", lambda *_: None)
    # run_clone_task 建機前會複查配額，這裡不驗配額，stub 掉避免打真 PVE
    monkeypatch.setattr(quota_service, "check_quota", lambda *a, **kw: None)
    monkeypatch.setattr(reset_service, "ensure_init_snapshot", lambda *_: None)

    def firewall_client(_node: str) -> SimpleNamespace:
        guest = lambda vmid: SimpleNamespace(firewall=lab.firewall_of(vmid))  # noqa: E731
        return SimpleNamespace(
            nodes=lambda _name: SimpleNamespace(qemu=guest, lxc=guest)
        )

    monkeypatch.setattr(firewall_service, "get_proxmox_api_for_node", firewall_client)
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", True)
    setup = firewall_service.setup_default_rules

    def record_and_setup(*args: Any, **kwargs: Any) -> None:
        lab.told.append(kwargs.get("applies_cloud_init"))
        # 還沒開機就要套好
        assert pve.guests[VMID]["status"] == "stopped"
        setup(*args, **kwargs)

    monkeypatch.setattr(firewall_service, "setup_default_rules", record_and_setup)
    return lab


def _create_by_clone(lab: Lab, settable: bool) -> None:
    lab.clone(lab.register_template(settable), allow_password_reset=settable)


def _create_directly(lab: Lab, settable: bool) -> None:
    lab.register_template(settable)
    lab.create_directly()


def _create_from_request(lab: Lab, settable: bool) -> None:
    lab.register_template(settable)
    lab.create_from_request()


every_path = pytest.mark.parametrize(
    "create", [_create_directly, _create_from_request, _create_by_clone]
)


def _assert_looks_like_cloud_init_applies(lab: Lab) -> None:
    """只看 PVE 設定的話，這台看起來一定會套用配發的 IP。"""
    config = lab.pve.guests[VMID]["config"]
    assert config["cipassword"]
    assert "cloudinit" in config["ide2"]
    assert f"ip={lab.ip()}/24" in config["ipconfig0"]


@every_path
def test_machine_from_a_template_without_cloud_init_keeps_its_network(
    lab: Lab, create: Callable[[Lab, bool], None]
) -> None:
    create(lab, False)

    _assert_looks_like_cloud_init_applies(lab)
    assert lab.told == [False]
    firewall = lab.firewalls[VMID]
    assert firewall.ipsets == {}
    # 機器實際用的是母機留下的位址
    assert firewall.may_send_from("10.0.0.90")
    assert lab.pve.guests[VMID]["status"] == "running"

    # 登記之後從平台開機也不能補上
    firewall_service.ensure_firewall_enabled(NODE, VMID, "qemu")
    assert firewall.ipsets == {}


@every_path
def test_machine_from_a_template_with_cloud_init_is_limited_to_its_ip(
    lab: Lab, create: Callable[[Lab, bool], None]
) -> None:
    create(lab, True)

    _assert_looks_like_cloud_init_applies(lab)
    assert lab.told == [True]
    ip = lab.ip()
    assert ip is not None
    assert lab.firewalls[VMID].addresses(FILTER) == [ip]


@pytest.mark.parametrize("path", ["create_directly", "create_from_request"])
@pytest.mark.parametrize(
    "leftover", [None, True, False], ids=["none", "had", "had-not"]
)
def test_unregistered_source_is_reported_as_unknown(
    lab: Lab, caplog: pytest.LogCaptureFixture, path: str, leftover: bool | None
) -> None:
    """一般映像、原生 PVE 範本；已刪除的範本只是 VMID 剛好相同，也不能拿來回答。"""
    if leftover is not None:
        lab.register_template(leftover, VMTemplateStatus.deleted)
    with caplog.at_level(logging.WARNING):
        getattr(lab, path)()

    assert lab.told == [None]
    assert lab.firewalls[VMID].ipsets == {}
    assert any(
        str(VMID) in record.getMessage() and FILTER in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("payload", [{}, {"allow_password_reset": None}])
def test_old_clone_task_without_the_field_is_reported_as_unknown(
    lab: Lab, payload: dict[str, Any]
) -> None:
    """欄位不存在時照舊發密碼，但那不代表來源有 cloud-init。"""
    lab.clone(lab.register_template(False), **payload)

    assert lab.told == [None]
    assert lab.firewalls[VMID].ipsets == {}


def test_template_that_lost_cloud_init_while_the_clone_was_queued(lab: Lab) -> None:
    """入列時有，輪到時範本已經更新成沒有 cloud-init 的一版，複製的是新的這一版。"""
    lab.clone(lab.register_template(False), allow_password_reset=True)

    _assert_looks_like_cloud_init_applies(lab)
    assert lab.told == [False]
    assert lab.firewalls[VMID].ipsets == {}


def test_template_that_gained_cloud_init_while_the_clone_was_queued(lab: Lab) -> None:
    """入列時沒有，輪到時範本已經更新成有 cloud-init 的一版，複製的是新的這一版。

    這次沒有發密碼，登記之後從平台開機時看機器的紀錄只會當成沒有 cloud-init。
    建機時要說一樣的答案：說有的話，限制只會留到下一次開機就被拿掉。
    """
    lab.clone(lab.register_template(True), allow_password_reset=False)

    assert lab.told == [False]
    assert lab.firewalls[VMID].ipsets == {}

    firewall_service.ensure_firewall_enabled(NODE, VMID, "qemu")
    assert lab.firewalls[VMID].ipsets == {}


def _break_the_template_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT", {}, Exception("server closed the connection"))

    monkeypatch.setattr(password_policy, "find_template", broken)


def test_direct_creation_fails_when_the_template_cannot_be_looked_up(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_the_template_lookup(monkeypatch)
    with pytest.raises(OperationalError):
        lab.create_directly()
    assert VMID not in lab.pve.guests
    assert lab.ip() is None


def test_request_fails_when_the_template_cannot_be_looked_up(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_the_template_lookup(monkeypatch)
    with pytest.raises(OperationalError):
        lab.create_from_request()
    assert VMID not in lab.pve.guests
    assert lab.ip() is None
    with Session(lab.engine) as session:
        assert session.exec(select(Resource)).all() == []
        status = session.exec(select(VMRequest.provisioning_status)).one()
    assert status == VMProvisioningStatus.failed
