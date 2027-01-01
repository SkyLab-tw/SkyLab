"""機器只能用平台配發的 IP（PVE ipfilter）：該套的套、不該套的不能害它斷網。

配發紀錄、資源列、範本放在真的 SQLite 裡，網卡與 cloud-init 設定用正式程式組，
PVE 的防火牆端點是照 IPSet.pm 行為寫的替身。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401  (register every table for create_all)
from app.core import db as core_db
from app.core.config import Settings, settings
from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import operations
from app.models import (
    AuditAction,
    AuditLog,
    CourseEnvironmentNode,
    IpAllocation,
    QuickPracticeSession,
    Resource,
    TeachingClassMachineNode,
    User,
    UserRole,
    VMTemplate,
    VMTemplateStatus,
)
from app.repositories import resource as resource_repo
from app.services import quick_practice
from app.services.network import firewall_service, ip_filter, nic_config
from app.services.proxmox import provisioning_service
from app.services.resource import credentials_service
from app.services.teaching import class_capacity_service
from tests.utils.pve_firewall import FakeGuestFirewall

SOURCE, VM, OTHER = 900, 101, 102
IP, SOURCE_IP, NEW_IP, VIP = "10.0.0.5", "10.0.0.90", "10.0.0.6", "10.0.0.200"
GATEWAY_VM_IP = "10.0.0.2"
FILTER = "ipfilter-net0"
NET_CFG = {"bridge_name": "vmbr1", "prefix_len": 24, "gateway": "10.0.0.1"}
CLOUD_INIT_DRIVE = "local-lvm:vm-101-cloudinit,media=cdrom,size=4M"


def _vm_config(ip: str = IP, **changes: Any) -> dict[str, Any]:
    config = {
        "scsi0": "local-lvm:vm-101-disk-0,size=20G",
        "ide2": CLOUD_INIT_DRIVE,
        # PVE 讀設定時一律遮掉密碼
        "cipassword": "**********",
        **provisioning_service._vm_net_config(NET_CFG, ip),
        **changes,
    }
    return {key: value for key, value in config.items() if value is not None}


def _lxc_config(ip: str = IP, **changes: Any) -> dict[str, Any]:
    return {"ostype": "debian", "net0": nic_config.lxc_net0(NET_CFG, ip), **changes}


class Lab:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.configs: dict[int, dict[str, Any]] = {}
        self.firewalls: dict[int, FakeGuestFirewall] = {}
        self.config_reads = 0

    def add(
        self,
        vmid: int,
        config: dict[str, Any],
        *,
        ip: str | None = IP,
        firewall: FakeGuestFirewall | None = None,
    ) -> FakeGuestFirewall:
        self.configs[vmid] = config
        self.firewalls[vmid] = firewall or FakeGuestFirewall()
        if ip is not None:
            self.allocate(vmid, ip)
        return self.firewalls[vmid]

    def allocate(self, vmid: int, ip: str) -> None:
        with Session(self.engine) as session:
            old = session.exec(
                select(IpAllocation).where(IpAllocation.vmid == vmid)
            ).first()
            if old is not None:
                session.delete(old)
                session.flush()
            session.add(IpAllocation(ip_address=ip, purpose="vm", vmid=vmid))
            session.commit()

    def _owner_id(self, session: Session) -> uuid.UUID:
        user = session.exec(select(User)).first()
        if user is None:
            user = User(
                email="owner@example.com", hashed_password="x", role=UserRole.teacher
            )
            session.add(user)
            session.flush()
        return user.id

    def add_template(
        self, *, settable: bool, age: timedelta = timedelta(days=30), **columns: Any
    ) -> None:
        with Session(self.engine) as session:
            session.add(
                VMTemplate(
                    **{
                        "pve_vmid": SOURCE,
                        "name": "lab",
                        "owner_id": self._owner_id(session),
                        "node": "pve1",
                        "status": VMTemplateStatus.ready,
                        "password_settable": settable,
                        "created_at": datetime.now(UTC) - age,
                        **columns,
                    }
                )
            )
            session.commit()

    def register(self, vmid: int, *, settable: bool) -> None:
        """建機的最後一步：登記成從 SOURCE 範本（settable 或不是）開出來的機器。

        範本設不了密碼時平台不寫、也不記錄（password_policy）；自訂來源的例外見
        ``record``。
        """
        self.add_template(settable=settable)
        self.record(vmid, password=settable)

    def record(self, vmid: int, *, password: bool, **columns: Any) -> None:
        with Session(self.engine) as session:
            resource_repo.create_resource(
                session=session,
                vmid=vmid,
                user_id=self._owner_id(session),
                environment_type="lab",
                template_id=SOURCE,
                ssh_private_key_encrypted="sealed",
                ssh_public_key="ssh-ed25519 AAAA platform",
                login_password_encrypted="sealed" if password else None,
                **columns,
            )

    def reserve_for_node(self, vmid: int, *, origin: str, source_type: str) -> None:
        """這台是替班級或快速練習的節點建的，IP 是用節點的預留鍵拿到的。"""
        with Session(self.engine) as session:
            template = session.exec(select(VMTemplate)).one()
            user_id = self._owner_id(session)
            node: dict[str, Any] = {
                "node_key": "node-1735",
                "source_type": source_type,
                "name": "web",
                "role": "web",
                "resource_type": "qemu",
                "cpu": 1,
                "memory_mb": 1024,
                "disk_gb": 20,
            }
            if source_type == "template":
                node["source_template_id"] = template.id
            else:
                node["custom_image_ref"] = str(template.pve_vmid)
            if origin == "class":
                class_id = uuid.uuid4()
                session.add(TeachingClassMachineNode(class_id=class_id, **node))
                key = class_capacity_service.class_ip_reservation_key(
                    class_id, node["node_key"], user_id
                )
            else:
                practice = QuickPracticeSession(
                    user_id=user_id,
                    environment_version_id=uuid.uuid4(),
                    expires_at=datetime.now(UTC),
                )
                session.add(practice)
                session.add(
                    CourseEnvironmentNode(
                        version_id=practice.environment_version_id, **node
                    )
                )
                key = quick_practice._ip_reservation_key(practice.id, node["node_key"])
            allocation = session.exec(
                select(IpAllocation).where(IpAllocation.vmid == vmid)
            ).one()
            allocation.reservation_key = key
            session.add(allocation)
            session.commit()

    def template_becomes(self, fate: str) -> None:
        """機器開出來之後，來源範本的變化。"""
        with Session(self.engine) as session:
            template = session.exec(select(VMTemplate)).one()
            settable = template.password_settable
            if fate in ("updated", "vmid-reused", "another-moved-in"):
                # 更新循環的收尾：同一列換成新的 VMID，並重新偵測
                template.pve_vmid = SOURCE + 1
                template.password_settable = not settable
                template.version += 1
            elif fate == "deleted":
                template.status = VMTemplateStatus.deleted
            session.add(template)
            session.commit()
        if fate == "vmid-reused":
            self.add_template(settable=not settable, age=timedelta(days=-1))
        if fate == "another-moved-in":
            # 比機器早建立的另一個範本，更新後拿到空出來的 VMID
            self.add_template(settable=not settable, version=2)

    def reset_password(self, vmid: int) -> None:
        with Session(self.engine) as session:
            credentials_service.reset_password(
                session=session,
                vmid=vmid,
                resource_info={"node": "pve1", "type": "qemu", "status": "stopped"},
                user_id=self._owner_id(session),
                password=None,
            )

    def record_legacy_password_change(self, vmid: int) -> None:
        """模擬修復前留下的密碼紀錄：來源範本設不了密碼時平台也按得了
        重設，留下密碼紀錄與 credential_update 稽核列。現在 reset_password
        會擋下這種機器，所以直接寫紀錄，ip_filter 不能把這筆紀錄誤認成
        「建機時有 cloud-init」。"""
        with Session(self.engine) as session:
            resource = session.get(Resource, vmid)
            assert resource is not None
            resource.login_password_encrypted = "sealed"
            session.add(resource)
            session.add(
                AuditLog(
                    user_id=self._owner_id(session),
                    vmid=vmid,
                    action=AuditAction.credential_update.value,
                    details="legacy credential change",
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Lab]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'lab.db'}", connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(core_db, "engine", engine)
    lab = Lab(engine)

    def client(_node: str) -> SimpleNamespace:
        guest = lambda vmid: SimpleNamespace(firewall=lab.firewalls[vmid])  # noqa: E731
        return SimpleNamespace(
            nodes=lambda _name: SimpleNamespace(qemu=guest, lxc=guest)
        )

    def get_config(_node: str, vmid: int, _resource_type: str) -> dict[str, Any]:
        lab.config_reads += 1
        return dict(lab.configs[vmid])

    def update_config(
        _node: str, vmid: int, _resource_type: str, **values: Any
    ) -> None:
        lab.configs[vmid].update(values)

    monkeypatch.setattr(firewall_service, "get_proxmox_api_for_node", client)
    monkeypatch.setattr(operations, "get_config", get_config)
    monkeypatch.setattr(operations, "update_config", update_config)
    yield lab
    engine.dispose()


@pytest.fixture
def enabled(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    value = getattr(request, "param", True)
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", value)
    return value


either_setting = pytest.mark.parametrize(
    "enabled", [True, False], ids=["on", "off"], indirect=True
)


def _create(
    vmid: int = VM, resource_type: str = "qemu", *, told: bool | None = None
) -> None:
    """建機流程套用預設防火牆規則的那一步（已寫好網路設定、還沒開機）。

    ``told`` 是建機流程說的「來源有沒有 cloud-init」。
    """
    firewall_service.setup_default_rules(
        "pve1",
        vmid,
        resource_type,
        applies_cloud_init=told,  # type: ignore[arg-type]
    )


def _start(vmid: int = VM, resource_type: str = "qemu") -> None:
    """使用者按開機時的檢查。"""
    firewall_service.ensure_firewall_enabled("pve1", vmid, resource_type)  # type: ignore[arg-type]


def _filtered(
    comment_vmid: int | None, *addresses: str, by_hand: tuple[str, ...] = ()
) -> FakeGuestFirewall:
    """已經有 ipfilter-net0 的機器；``comment_vmid`` 是平台替哪一台建的，None 是管理員建的。"""
    firewall = FakeGuestFirewall()
    firewall.ipsets[FILTER] = [
        *({"cidr": ip, "comment": "SkyLab:allocated-ip"} for ip in addresses),
        *({"cidr": ip} for ip in by_hand),
    ]
    if comment_vmid is not None:
        firewall.ipset_comments[FILTER] = f"SkyLab:ipfilter:{comment_vmid}"
    return firewall


def _warnings_about(vmid: int, caplog: pytest.LogCaptureFixture) -> list[str]:
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    return [message for message in messages if str(vmid) in message]


def test_the_limit_is_off_unless_the_administrator_turns_it_on() -> None:
    assert Settings.model_fields["FIREWALL_IPFILTER_ENABLED"].default is False


# ─── 新機器 ──────────────────────────────────────────────────────────────────


@either_setting
@pytest.mark.parametrize(
    ("resource_type", "config"), [("qemu", _vm_config()), ("lxc", _lxc_config())]
)
def test_new_machine_cannot_use_the_address_of_someone_else(
    lab: Lab, enabled: bool, resource_type: str, config: dict[str, Any]
) -> None:
    firewall = lab.add(VM, config)

    _create(VM, resource_type, told=True)

    assert firewall.may_send_from(IP)
    assert firewall.may_send_from(GATEWAY_VM_IP) is not enabled
    assert firewall.addresses(FILTER) == ([IP] if enabled else None)
    assert set(firewall.ipsets) == ({FILTER} if enabled else set())
    # 名稱生效的那一刻內容就要是對的，中間不能有空的 ipset
    assert firewall.cut_off_after == []
    # 整台的 ipfilter 選項會連沒有 ipset 的網卡一起擋掉
    assert firewall.may_send_from("192.0.2.9", nic="net1")


@pytest.mark.parametrize(
    ("resource_type", "config", "ip"),
    [
        pytest.param("qemu", _vm_config(ide2=None), IP, id="no-cloud-init-drive"),
        pytest.param(
            "qemu", _vm_config(cipassword=None), IP, id="template-without-cloud-init"
        ),
        pytest.param("qemu", _vm_config(ipconfig0="ip=dhcp"), IP, id="vm-dhcp"),
        pytest.param("qemu", _vm_config(ipconfig0=None), IP, id="nothing-written"),
        pytest.param("qemu", _vm_config(NEW_IP), IP, id="another-ip-written"),
        pytest.param("qemu", _vm_config(), None, id="no-allocation"),
        pytest.param(
            "lxc", _lxc_config(ostype="unmanaged"), IP, id="unmanaged-container"
        ),
        pytest.param(
            "lxc",
            _lxc_config(net0="name=eth0,bridge=vmbr1,ip=dhcp"),
            IP,
            id="container-dhcp",
        ),
        pytest.param(
            "lxc",
            _lxc_config(net0="name=eth0,bridge=vmbr1,ip=manual"),
            IP,
            id="container-manual",
        ),
        pytest.param("lxc", _lxc_config(NEW_IP), IP, id="container-another-ip"),
    ],
)
def test_machine_that_does_not_get_its_ip_from_the_platform_is_left_alone(
    lab: Lab, enabled: bool, resource_type: str, config: dict[str, Any], ip: str | None
) -> None:
    firewall = lab.add(VM, config, ip=ip)

    _create(VM, resource_type, told=True)
    lab.register(VM, settable=True)
    _start(VM, resource_type)

    assert firewall.ipsets == {}


@either_setting
def test_clone_does_not_keep_the_limit_of_its_source(lab: Lab, enabled: bool) -> None:
    """PVE 克隆時連 ipset 一起複製，留著來源的 IP 會讓新機器完全沒有網路。"""
    source = _filtered(SOURCE, SOURCE_IP, by_hand=(VIP,))
    clone = lab.add(VM, _vm_config(), firewall=source.clone())

    _create(told=True)

    assert clone.may_send_from(IP)
    assert clone.addresses(FILTER) == ([IP] if enabled else None)


@either_setting
@pytest.mark.parametrize("comment_vmid", [SOURCE, None], ids=["platform", "by-hand"])
def test_clone_that_cannot_be_limited_is_not_cut_off_either(
    lab: Lab, enabled: bool, comment_vmid: int | None
) -> None:
    clone = lab.add(
        VM,
        _vm_config(cipassword=None),
        firewall=_filtered(comment_vmid, SOURCE_IP).clone(),
    )

    _create()

    assert clone.addresses(FILTER) is None


def test_machine_is_not_created_without_the_limit(lab: Lab, enabled: bool) -> None:
    firewall = lab.add(VM, _vm_config())
    firewall.broken = {"ipset.entry.post"}

    with pytest.raises(ProxmoxError):
        _create(told=True)

    # 做到一半也不能留下會擋掉所有流量的空 ipset
    assert firewall.may_send_from(IP)

    firewall.broken = set()
    lab.register(VM, settable=True)
    _start()
    assert firewall.addresses(FILTER) == [IP]
    assert set(firewall.ipsets) == {FILTER}


# 來源範本沒有 cloud-init 時平台不寫 cipassword，但克隆會把母機的 cipassword 與
# cloud-init 磁碟帶過來：這台還沒登記，只有建機流程知道來源是哪個範本。

WITH_LEFTOVERS_OF_THE_SOURCE = _vm_config()


def test_new_machine_from_a_template_without_cloud_init_is_not_cut_off(
    lab: Lab, enabled: bool
) -> None:
    # 母機本身有限制：從它複製來的那份也要拿掉
    clone = _filtered(SOURCE, SOURCE_IP).clone()
    firewall = lab.add(VM, WITH_LEFTOVERS_OF_THE_SOURCE, firewall=clone)
    lab.add_template(settable=False)

    _create(told=False)

    assert firewall.addresses(FILTER) is None
    assert firewall.may_send_from(IP)

    lab.record(VM, password=False)
    _start()
    assert firewall.addresses(FILTER) is None


@pytest.mark.parametrize("settable", [True, False])
def test_new_machine_nobody_vouches_for_is_not_guessed(
    lab: Lab, enabled: bool, settable: bool, caplog: pytest.LogCaptureFixture
) -> None:
    firewall = lab.add(VM, WITH_LEFTOVERS_OF_THE_SOURCE)
    lab.add_template(settable=settable)

    _create(told=None)

    assert firewall.addresses(FILTER) is None
    assert _warnings_about(VM, caplog)

    # 登記之後就查得到來源範本，下次開機補上該有的限制
    lab.record(VM, password=settable)
    _start()
    assert firewall.addresses(FILTER) == ([IP] if settable else None)


@pytest.mark.parametrize("told", [True, False])
def test_the_builder_overrules_what_the_records_suggest(
    lab: Lab, enabled: bool, told: bool
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=not told)
    lab.reserve_for_node(VM, origin="class", source_type="custom")

    _create(told=told)

    assert firewall.addresses(FILTER) == ([IP] if told else None)


def test_missing_cloud_init_settings_are_reported_when_they_were_expected(
    lab: Lab, enabled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    firewall = lab.add(VM, _vm_config(ide2=None))

    _create(told=True)

    assert firewall.addresses(FILTER) is None
    assert _warnings_about(VM, caplog)


def test_containers_are_limited_whatever_the_builder_says_about_cloud_init(
    lab: Lab, enabled: bool
) -> None:
    """容器沒有 cloud-init，IP 是 PVE 自己寫進去的。"""
    firewall = lab.add(VM, _lxc_config())

    _create(VM, "lxc", told=False)

    assert firewall.addresses(FILTER) == [IP]


def test_the_builders_answer_only_counts_for_a_new_machine(
    lab: Lab, enabled: bool
) -> None:
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP))

    ip_filter.sync(firewall, "pve1", VM, "qemu", applies_cloud_init=False)

    assert firewall.addresses(FILTER) == [IP]


# ─── 既有機器 ────────────────────────────────────────────────────────────────


@either_setting
def test_existing_machine_is_limited_the_next_time_it_starts(
    lab: Lab, enabled: bool
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.register(VM, settable=True)

    _start()
    _start()

    assert firewall.addresses(FILTER) == ([IP] if enabled else None)
    assert firewall.cut_off_after == []


def test_nothing_else_is_looked_up_while_the_setting_is_off(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", False)
    lab.add(VM, _vm_config())
    lab.engine.dispose()
    monkeypatch.setattr(core_db, "engine", None)

    _start()

    assert lab.config_reads == 0


@either_setting
def test_limit_follows_the_machine_to_its_new_ip(lab: Lab, enabled: bool) -> None:
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP, by_hand=(VIP,)))
    lab.allocate(VM, NEW_IP)
    lab.configs[VM] = _vm_config(NEW_IP)

    _start()

    assert firewall.may_send_from(NEW_IP)
    assert not firewall.may_send_from(IP)
    # 管理員替這台加的其他位址（VIP）要留著
    assert firewall.may_send_from(VIP)
    assert firewall.cut_off_after == []


def test_turning_the_setting_off_keeps_existing_limits(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", False)
    limited = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP))
    # 就算條件不再符合，關閉時也不去動它
    changed = lab.add(
        OTHER,
        _vm_config(NEW_IP, ide2=None),
        ip=NEW_IP,
        firewall=_filtered(OTHER, NEW_IP),
    )

    _start(VM)
    _start(OTHER)

    assert limited.addresses(FILTER) == [IP]
    assert changed.addresses(FILTER) == [NEW_IP]


@either_setting
def test_working_copy_of_a_template_gets_its_own_limit_when_started(
    lab: Lab, enabled: bool
) -> None:
    """範本更新的暫存母機不經過 setup_default_rules，帶著母機的 ipset 第一次開機。"""
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(SOURCE, SOURCE_IP).clone())
    lab.add_template(settable=True, status=VMTemplateStatus.updating, source_vmid=VM)

    _start()

    assert firewall.may_send_from(IP)
    assert firewall.addresses(FILTER) == ([IP] if enabled else None)


@either_setting
def test_ipset_made_by_an_administrator_is_respected(lab: Lab, enabled: bool) -> None:
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(None, by_hand=(VIP,)))

    _start()

    assert firewall.addresses(FILTER) == ([VIP, IP] if enabled else [VIP])


# ─── 機器裡沒有 cloud-init、設定卻看不出來 ───────────────────────────────────
#
# 範本的母機是平台建的 VM 時，克隆出來的機器一律帶著母機的 cipassword 與 cloud-init
# 磁碟，``ipconfig0`` 又是平台寫的，光看 PVE 設定和真的會套用的機器一模一樣。

after_the_template = pytest.mark.parametrize(
    "fate", ["unchanged", "updated", "vmid-reused", "another-moved-in", "deleted"]
)


@after_the_template
@pytest.mark.parametrize("limited_at_creation", [True, False])
def test_machine_without_cloud_init_is_never_cut_off(
    lab: Lab, enabled: bool, fate: str, limited_at_creation: bool
) -> None:
    firewall = lab.add(
        VM, _vm_config(), firewall=_filtered(VM, IP) if limited_at_creation else None
    )
    lab.register(VM, settable=False)
    lab.template_becomes(fate)

    _start()
    _start()

    assert firewall.addresses(FILTER) is None


@after_the_template
def test_machine_with_cloud_init_is_limited_whatever_happens_to_its_template(
    lab: Lab, enabled: bool, fate: str
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.register(VM, settable=True)
    lab.template_becomes(fate)

    _start()

    assert firewall.addresses(FILTER) == [IP]


# 教學環境的「自訂來源」（老師直接填範本的 VMID）建機時不看範本有沒有 cloud-init，
# 一律寫 cipassword 並記下密碼。

for_a_node = pytest.mark.parametrize("origin", ["class", "quick-practice"])


@for_a_node
@after_the_template
def test_custom_source_without_cloud_init_is_never_cut_off(
    lab: Lab, enabled: bool, origin: str, fate: str
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=False)
    lab.reserve_for_node(VM, origin=origin, source_type="custom")

    _create()
    assert firewall.addresses(FILTER) is None

    lab.record(VM, password=True)
    lab.template_becomes(fate)
    _start()
    assert firewall.addresses(FILTER) is None


@for_a_node
@pytest.mark.parametrize("fate", ["unchanged", "deleted"])
def test_custom_source_that_was_limited_by_mistake_is_released(
    lab: Lab, enabled: bool, origin: str, fate: str
) -> None:
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP))
    lab.add_template(settable=False)
    lab.reserve_for_node(VM, origin=origin, source_type="custom")
    lab.record(VM, password=True)
    lab.template_becomes(fate)

    _start()

    assert firewall.addresses(FILTER) is None


@for_a_node
@after_the_template
def test_custom_source_with_cloud_init_is_limited_from_the_start(
    lab: Lab, enabled: bool, origin: str, fate: str
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=True)
    lab.reserve_for_node(VM, origin=origin, source_type="custom")

    _create()
    assert firewall.addresses(FILTER) == [IP]

    lab.record(VM, password=True)
    lab.template_becomes(fate)
    _start()
    assert firewall.addresses(FILTER) == [IP]


@for_a_node
def test_recorded_password_of_a_custom_source_proves_nothing(
    lab: Lab, enabled: bool, origin: str, caplog: pytest.LogCaptureFixture
) -> None:
    """開關打開之前就建好、範本又更新過：分不出有沒有 cloud-init，不能賭。"""
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=True)
    lab.reserve_for_node(VM, origin=origin, source_type="custom")
    lab.record(VM, password=True)
    lab.template_becomes("updated")

    _start()

    assert firewall.addresses(FILTER) is None
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("101" in record.getMessage() for record in warned)


@pytest.mark.parametrize("limited", [True, False])
def test_correcting_the_template_is_enough_for_machines_built_from_it(
    lab: Lab, enabled: bool, limited: bool
) -> None:
    """自動偵測上線前的範本一律記成設得了密碼，機器也照記密碼；之後把範本改對就要算數。"""
    firewall = lab.add(
        VM, _vm_config(), firewall=_filtered(VM, IP) if limited else None
    )
    lab.register(VM, settable=True)
    with Session(lab.engine) as session:
        template = session.exec(select(VMTemplate)).one()
        template.password_settable = False
        session.add(template)
        session.commit()

    _start()

    assert firewall.addresses(FILTER) is None


def test_class_machine_from_before_ip_reservations_is_not_guessed(
    lab: Lab, enabled: bool
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=True)
    lab.record(VM, password=True, batch_job_id=uuid.uuid4())
    lab.template_becomes("updated")

    _start()

    assert firewall.addresses(FILTER) is None


@for_a_node
@pytest.mark.parametrize("settable", [True, False])
def test_new_class_machine_follows_the_template_of_its_node(
    lab: Lab, enabled: bool, origin: str, settable: bool
) -> None:
    """cipassword 可能是從母機複製來的，建立當下就要看範本，不能等下次開機才解除。"""
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=settable)
    lab.reserve_for_node(VM, origin=origin, source_type="template")

    _create()

    assert firewall.addresses(FILTER) == ([IP] if settable else None)


@for_a_node
def test_new_machine_whose_node_is_gone_is_not_limited(
    lab: Lab, enabled: bool, origin: str, caplog: pytest.LogCaptureFixture
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.add_template(settable=True)
    lab.reserve_for_node(VM, origin=origin, source_type="custom")
    with Session(lab.engine) as session:
        for model in (TeachingClassMachineNode, CourseEnvironmentNode):
            for node in session.exec(select(model)).all():
                session.delete(node)
        session.commit()

    _create()

    assert firewall.addresses(FILTER) is None
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("101" in record.getMessage() for record in warned)


def test_turning_the_setting_off_does_not_release_a_machine(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", False)
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP))
    lab.register(VM, settable=False)

    _start()

    assert firewall.addresses(FILTER) == [IP]


@after_the_template
def test_resetting_the_password_does_not_make_a_machine_look_like_it_has_cloud_init(
    lab: Lab, enabled: bool, fate: str
) -> None:
    """修復前留下的密碼紀錄也不能讓沒有 cloud-init 的機器看起來有 cloud-init。"""
    firewall = lab.add(VM, _vm_config(cipassword=None))
    lab.register(VM, settable=False)
    lab.record_legacy_password_change(VM)
    lab.template_becomes(fate)

    _start()

    assert firewall.addresses(FILTER) is None


@pytest.mark.parametrize(
    ("fate", "limited"),
    [
        ("unchanged", True),
        ("deleted", True),
        ("updated", False),
        ("vmid-reused", False),
        ("another-moved-in", False),
    ],
)
def test_after_a_password_reset_the_template_decides(
    lab: Lab, enabled: bool, caplog: pytest.LogCaptureFixture, fate: str, limited: bool
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.register(VM, settable=True)
    lab.reset_password(VM)
    lab.template_becomes(fate)

    _start()

    assert firewall.addresses(FILTER) == ([IP] if limited else None)
    # 不能確認而沒有套用的，管理員要看得到是哪一台
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("101" in r.getMessage() for r in warned) is not limited


def test_existing_limit_stays_when_nothing_can_be_confirmed(
    lab: Lab, enabled: bool
) -> None:
    """重設密碼不能變成解除限制的方法；IP 換了也要跟著換。"""
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP))
    lab.register(VM, settable=True)
    lab.reset_password(VM)
    lab.template_becomes("updated")

    _start()
    assert firewall.addresses(FILTER) == [IP]

    lab.allocate(VM, NEW_IP)
    lab.configs[VM] = _vm_config(NEW_IP)
    _start()
    assert firewall.addresses(FILTER) == [NEW_IP]


@pytest.mark.parametrize("settable", [True, False])
def test_machine_adopted_after_an_interrupted_build_follows_its_template(
    lab: Lab, enabled: bool, settable: bool
) -> None:
    """建到一半後端重啟、由排程接手登記的 VM：密碼與金鑰都沒有紀錄。"""
    firewall = lab.add(VM, _vm_config(), firewall=_filtered(VM, IP))
    lab.register(VM, settable=settable)
    with Session(lab.engine) as session:
        resource = session.get(Resource, VM)
        resource.login_password_encrypted = None
        resource.ssh_private_key_encrypted = None
        resource.ssh_public_key = None
        session.add(resource)
        session.commit()

    _start()

    assert firewall.addresses(FILTER) == ([IP] if settable else None)


@pytest.mark.parametrize("settable", [True, False])
def test_working_copy_of_a_template_follows_that_template(
    lab: Lab, enabled: bool, settable: bool
) -> None:
    """老師要在暫存母機裡裝 cloud-init，也得先有網路。"""
    firewall = lab.add(VM, _vm_config())
    lab.add_template(
        settable=settable, status=VMTemplateStatus.updating, source_vmid=VM
    )
    with Session(lab.engine) as session:
        session.add(
            Resource(
                vmid=VM,
                user_id=session.exec(select(User)).one().id,
                environment_type="範本更新母機",
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

    _start()

    assert firewall.addresses(FILTER) == ([IP] if settable else None)


def test_failure_at_start_is_logged_and_does_not_stop_the_machine(
    lab: Lab, enabled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    lab.add(VM, _vm_config()).broken = {"ipset.get"}

    _start()

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("101" in record.getMessage() for record in errors)


# ─── 儲存子網設定時的批次同步 ────────────────────────────────────────────────


@either_setting
def test_saving_the_subnet_limits_every_machine_and_reports_failures(
    lab: Lab, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = lab.add(VM, _vm_config())
    broken.broken = {"ipset.get"}
    fine = lab.add(OTHER, _lxc_config(NEW_IP), ip=NEW_IP)
    monkeypatch.setattr(
        operations,
        "list_all_resources",
        lambda **_kw: [
            {"vmid": VM, "node": "pve1", "type": "qemu"},
            {"vmid": OTHER, "node": "pve1", "type": "lxc"},
        ],
    )

    errors = firewall_service.sync_extra_block_rules()["extra_blocks"]["errors"]

    assert fine.addresses(FILTER) == ([NEW_IP] if enabled else None)
    assert [item["vmid"] for item in errors] == [VM]
    assert errors[0]["error"].startswith("ip-filter:")


@after_the_template
def test_saving_the_subnet_does_not_cut_off_a_machine_without_cloud_init(
    lab: Lab, enabled: bool, monkeypatch: pytest.MonkeyPatch, fate: str
) -> None:
    firewall = lab.add(VM, _vm_config())
    lab.register(VM, settable=False)
    lab.template_becomes(fate)
    monkeypatch.setattr(
        operations,
        "list_all_resources",
        lambda **_kw: [{"vmid": VM, "node": "pve1", "type": "qemu"}],
    )

    firewall_service.sync_extra_block_rules()

    assert firewall.addresses(FILTER) is None
