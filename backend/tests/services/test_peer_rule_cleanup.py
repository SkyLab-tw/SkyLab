"""機器刪除後，其他機器上放行它 IP 的規則要清掉，IP 才能配給別人。

連線設定、配發紀錄、資源列都放在真的 SQLite 裡，連線清單、查詢、規則讀寫走正式程式，
只有 PVE 的回應是替身。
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
import requests
from proxmoxer.core import ResourceException
from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401  (register every table for create_all)
from app.api.routes import firewall as firewall_routes
from app.core import db as core_db
from app.core.config import settings
from app.core.i18n import t
from app.infrastructure.proxmox import operations
from app.infrastructure.proxmox.settings import invalidate_proxmox_settings_cache
from app.models import (
    AuditLog,
    DeletionRequest,
    DeletionRequestStatus,
    IpAllocation,
    Resource,
    TaskRecord,
    User,
    UserRole,
)
from app.repositories import audit_log as audit_repo
from app.repositories import proxmox_connection as connection_repo
from app.schemas.firewall import ConnectionCreate, PortSpec
from app.services.network import (
    firewall_service,
    ip_management_service,
    peer_rule_cleanup,
)
from app.services.resource import (
    backup_service,
    deletion_service,
    reset_service,
    resource_service,
)
from app.services.user import audit_service
from tests.utils.pve_cluster import FakeClusterApi
from tests.utils.pve_firewall import FakeGuestFirewall

A, B, C = 100, 200, 300
OWNER, SOMEONE_ELSE = "owner@example.com", "someone-else@example.com"

# conftest 預設把它換成什麼都不做；測還原的案例換回來
_REFRESH_RESTORED_FIREWALL = backup_service._refresh_restored_firewall


class Platform:
    """一條 PVE 連線的平台，每台機器有自己的規則表。"""

    def __init__(self, engine: Engine, connection_id: int) -> None:
        self.engine = engine
        self.connection_id = connection_id
        self.guests: dict[int, dict[str, Any]] = {}
        self.firewalls: dict[int, FakeGuestFirewall] = {}
        self.pve: dict[int, FakeClusterApi] = {connection_id: FakeClusterApi([])}
        self.now = datetime.now(UTC)

    # ── PVE ──

    def _publish(self, **options: Any) -> None:
        self.pve[self.connection_id] = FakeClusterApi(self.guests.values(), **options)
        operations.invalidate_cluster_resources_cache()

    def hide(self, vmid: int) -> None:
        """平台帳號對這台機器沒有權限：PVE 不列出來，也不報錯。"""
        self._publish(hidden_vmids=[vmid])

    def go_offline(self) -> None:
        self.pve[self.connection_id] = FakeClusterApi(RuntimeError("no route to host"))
        operations.invalidate_cluster_resources_cache()

    def come_back(self) -> None:
        self._publish()

    def add_disabled_connection(self, api: FakeClusterApi) -> int:
        """另外登記一條停用中的 PVE 連線。"""
        with Session(self.engine) as session:
            other = connection_repo.create_connection(
                session,
                name="retired",
                host="192.0.2.20",
                port=8006,
                user="root@pam",
                password="secret",
                verify_ssl=False,
                ca_cert=None,
                api_timeout=30,
                pool_name="SkyLab",
                iso_storage="local",
                task_check_interval=2,
                enabled=False,
            )
            self.pve[other.id] = api
        invalidate_proxmox_settings_cache()
        return other.id

    def move_to(self, connection_id: int, vmid: int) -> dict[str, Any]:
        """機器其實在另一條連線上；回傳它在 PVE 清單裡的條目。"""
        with Session(self.engine) as session:
            resource = session.get(Resource, vmid)
            resource.connection_id = connection_id
            session.add(resource)
            session.commit()
        guest = self.guests.pop(vmid)
        self._publish()
        return guest

    # ── 機器 ──

    def _user(self, session: Session, email: str) -> User:
        user = session.exec(select(User).where(User.email == email)).first()
        if user is None:
            user = User(email=email, hashed_password="x", role=UserRole.student)
            session.add(user)
            session.flush()
        return user

    def add_machine(
        self,
        vmid: int,
        *,
        allocated: bool = True,
        pool: str | None = "SkyLab",
        owner: str = OWNER,
        **row: Any,
    ) -> str | None:
        self.guests[vmid] = {
            "vmid": vmid,
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            **({"pool": pool} if pool else {}),
        }
        self.firewalls[vmid] = FakeGuestFirewall()
        self._publish()
        with Session(self.engine) as session:
            ip = None
            if allocated:
                ip = ip_management_service.allocate_ip(session, vmid, "vm")
            session.add(
                Resource(
                    vmid=vmid,
                    connection_id=self.connection_id,
                    user_id=self._user(session, owner).id,
                    environment_type="lab",
                    created_at=self.now,
                    **row,
                )
            )
            session.commit()
        return ip

    def start_cloning(self, source: int, vmid: int) -> str:
        """建機流程送出克隆：VMID 與 IP 先寫進資料庫，PVE 馬上複製來源的 .fw。"""
        ip = self.allocate(vmid)
        self.guests[vmid] = {
            "vmid": vmid,
            "node": "pve1",
            "type": "qemu",
            "status": "stopped",
        }
        self.firewalls[vmid] = self.firewalls[source].clone()
        self._publish()
        return ip

    def back_up(self, vmid: int) -> FakeGuestFirewall:
        """備份裡的防火牆設定（vzdump 會連 .fw 一起備份）。"""
        return self.firewalls[vmid].clone()

    def restore(
        self, vmid: int, backup: FakeGuestFirewall, *, started: bool = True
    ) -> None:
        """使用者從平台還原備份：入列時寫稽核，PVE 換掉整份 .fw，工作結束。"""
        with Session(self.engine) as session:
            user = self._user(session, OWNER)
            audit_service.log_action(
                session=session,
                user_id=user.id,
                vmid=vmid,
                action="backup_restore",
                details="Requested restore",
            )
            self.firewalls[vmid] = backup.clone()
            # 還原好了、機器卻開不起來時，工作是失敗的，也沒有完成的稽核
            session.add(
                TaskRecord(
                    task_type=backup_service.TASK_RESTORE,
                    user_id=user.id,
                    payload={"vmid": vmid},
                    status="succeeded" if started else "failed",
                    finished_at=self.now,
                )
            )
            session.commit()

    def connect_from_the_page(self, source: int, target: int, port: int) -> None:
        """管理員在防火牆頁建立連線（走真的端點，稽核也是它寫的）。"""
        with Session(self.engine) as session:
            admin = self._user(session, "admin@example.com")
            admin.role = UserRole.admin
            firewall_routes.create_connection(
                ConnectionCreate(
                    source_vmid=source,
                    target_vmid=target,
                    ports=[PortSpec(port=port, protocol="tcp")],
                ),
                session,
                admin,
            )

    def connect(self, source: int, target: int, *, both_ways: bool = False) -> None:
        with Session(self.engine) as session:
            firewall_service.create_connection(
                source,
                target,
                [PortSpec(port=22, protocol="tcp")],
                "bidirectional" if both_ways else "one_way",
                session,
            )

    def delete_machine(self, vmid: int) -> None:
        """PVE 上已經沒有這台，跑永久刪除與孤兒清理共用的收尾。"""
        del self.guests[vmid]
        del self.firewalls[vmid]
        self._publish()
        with Session(self.engine) as session:
            resource_service._cleanup_after_resource_removed(
                session=session, vmid=vmid, teaching_class_id=None, marker="deleted"
            )
            session.commit()

    # ── 觀察 ──

    def tick(self, *, minutes: int = 6) -> None:
        """過了幾分鐘之後的下一輪刪除佇列排程。"""
        self.now += timedelta(minutes=minutes)
        with Session(self.engine) as session:
            deletion_service.process_pending_deletions(session)

    def allocate(self, vmid: int) -> str:
        with Session(self.engine) as session:
            ip = ip_management_service.allocate_ip(session, vmid, "vm")
            session.commit()
        return ip

    def held(self) -> list[str]:
        with Session(self.engine) as session:
            return list(
                session.exec(
                    select(IpAllocation.ip_address).where(
                        IpAllocation.purpose == ip_management_service.RELEASED_PURPOSE
                    )
                ).all()
            )

    def rule_reads(self) -> int:
        return sum(firewall.reads for firewall in self.firewalls.values())


@pytest.fixture
def platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Platform]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'platform.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(core_db, "engine", engine)
    with Session(engine) as session:
        connection = connection_repo.create_connection(
            session,
            name="a",
            host="192.0.2.10",
            port=8006,
            user="root@pam",
            password="secret",
            verify_ssl=False,
            ca_cert=None,
            api_timeout=30,
            pool_name="SkyLab",
            iso_storage="local",
            task_check_interval=2,
            is_default=True,
        )
        session.add(User(email=OWNER, hashed_password="x", role=UserRole.student))
        ip_management_service.upsert_subnet_config(
            session,
            cidr="10.10.0.0/24",
            gateway="10.10.0.1",
            bridge_name="vmbr1",
            gateway_vm_ip="10.10.0.2",
        )
        platform = Platform(engine, connection.id)

    def firewall_client(_node: str) -> SimpleNamespace:
        guest = lambda vmid: SimpleNamespace(firewall=platform.firewalls[vmid])  # noqa: E731
        return SimpleNamespace(
            nodes=lambda _name: SimpleNamespace(qemu=guest, lxc=guest)
        )

    monkeypatch.setattr(
        operations,
        "get_proxmox_api",
        lambda connection_id=None: platform.pve[
            connection_id or platform.connection_id
        ],
    )
    monkeypatch.setattr(firewall_service, "get_proxmox_api_for_node", firewall_client)
    monkeypatch.setattr(ip_management_service, "_forget_ssh_host_key", lambda _ip: None)
    for module in (peer_rule_cleanup, ip_management_service):
        monkeypatch.setattr(module, "get_datetime_utc", lambda: platform.now)
    monkeypatch.setattr(
        audit_repo, "datetime", SimpleNamespace(now=lambda _tz: platform.now)
    )
    # 行程剛啟動會先掃一次；多數測試從「已經掃過」開始，剛啟動的情況另外測
    for name, value in {
        "scanned_at": platform.now,
        "connections": frozenset({platform.connection_id}),
        "unowned_ips": frozenset(),
        "suspects": frozenset(),
        "failures": 0,
        "failed_at": None,
        "retry_at": None,
        "expedited": frozenset(),
    }.items():
        monkeypatch.setattr(peer_rule_cleanup._SweepState, name, value)
    invalidate_proxmox_settings_cache()
    operations.invalidate_cluster_resources_cache()
    yield platform
    invalidate_proxmox_settings_cache()
    operations.invalidate_cluster_resources_cache()
    engine.dispose()


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


# ─── 主要情境 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("both_ways", [False, True])
def test_next_owner_of_the_ip_does_not_inherit_the_deleted_machines_access(
    platform: Platform, both_ways: bool
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.add_machine(C)
    platform.connect(A, B, both_ways=both_ways)
    platform.connect(C, B)
    kept = [c for c in platform.firewalls[B].comments() if "100" not in c]
    assert any(
        rule.get("source") == ip_of_a for rule in platform.firewalls[B].rule_list
    )

    platform.delete_machine(A)

    # 規則還沒清掉之前，這個 IP 不會給任何人
    assert platform.allocate(901) != ip_of_a
    platform.tick()
    assert platform.firewalls[B].comments() == kept
    assert platform.allocate(902) != ip_of_a

    # 再掃一輪確認真的沒有殘留，才放行
    platform.tick()
    assert platform.held() == []
    assert platform.allocate(903) == ip_of_a
    assert all(
        ip_of_a not in (rule.get("source"), rule.get("dest"))
        for firewall in platform.firewalls.values()
        for rule in firewall.rule_list
    )


def test_ip_without_leftover_rules_is_free_after_one_round(platform: Platform) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.delete_machine(A)

    # 剛釋放的先等一下：可能還有讀過舊 IP 的連線請求正在寫規則
    platform.tick(minutes=0)
    assert platform.held() == [ip_of_a]
    platform.tick()
    assert platform.held() == []


def test_rule_written_minutes_after_the_deletion_is_cleaned_too(
    platform: Platform,
) -> None:
    """整班的連線同步先算好全班的規則才逐台寫，寫到時對端可能已經刪掉好幾分鐘。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.delete_machine(A)

    platform.tick(minutes=1)
    platform.tick(minutes=1)
    platform.firewalls[B].rule_list = [
        _leftover(ip_of_a, "SkyLab:class-net:0a1b2c3d:100>200:any")
    ]
    platform.tick()

    assert platform.firewalls[B].rule_list == []
    platform.tick()
    assert platform.held() == []


def test_topology_rules_and_every_direction_are_cleaned(platform: Platform) -> None:
    ip_of_a = platform.add_machine(A)
    ip_of_b = platform.add_machine(B)
    ip_of_c = platform.add_machine(C)
    alive = {
        "type": "in",
        "action": "ACCEPT",
        "source": ip_of_c,
        "enable": 1,
        "comment": "SkyLab:class-net:0a1b2c3d:300>200:any",
    }
    custom = {
        "type": "in",
        "action": "ACCEPT",
        "source": ip_of_a,
        "enable": 1,
        "comment": "my friend",
    }
    gateway = {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.10.0.2",
        "enable": 1,
        "comment": "SkyLab:gateway:full-access",
    }
    platform.firewalls[B].rule_list = [
        {
            **alive,
            "source": ip_of_a,
            "comment": "SkyLab:class-net:0a1b2c3d:100>200:any",
        },
        gateway,
        {
            **alive,
            "source": ip_of_a,
            "comment": "SkyLab:practice-net:0a1b2c3d:100>200:tcp/80",
        },
        alive,
        {
            **alive,
            "type": "out",
            "source": None,
            "dest": ip_of_a,
            "comment": "SkyLab:200->100:icmp",
        },
        custom,
    ]
    # 從 B 克隆出來的機器會帶著 B 的規則，comment 裡沒有它自己的 VMID
    platform.firewalls[C] = platform.firewalls[B].clone()

    platform.delete_machine(A)
    platform.tick()

    for vmid in (B, C):
        assert platform.firewalls[vmid].rule_list == [gateway, alive, custom]
    assert ip_of_b not in platform.held()


# ─── 清不乾淨就不放行 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("endpoint", ["rules.get", "rules.delete"])
def test_ip_stays_held_until_the_rules_can_be_cleaned(
    platform: Platform, caplog: pytest.LogCaptureFixture, endpoint: str
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.add_machine(C)
    platform.connect(A, B)
    platform.connect(A, C)
    platform.delete_machine(A)
    platform.firewalls[B].broken = {endpoint}

    for _round in range(3):
        caplog.clear()
        platform.tick()
        assert platform.held() == [ip_of_a]
        assert any("200" in message for message in _errors(caplog))
    # 其他機器照樣清掉
    assert platform.firewalls[C].rule_list == []

    platform.firewalls[B].broken = set()
    platform.tick(minutes=15)
    platform.tick(minutes=1)
    assert platform.firewalls[B].rule_list == []
    assert platform.held() == []


@pytest.mark.parametrize("situation", ["offline", "hidden"])
def test_ip_stays_held_while_some_machine_cannot_be_listed(
    platform: Platform, caplog: pytest.LogCaptureFixture, situation: str
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    platform.delete_machine(A)
    platform.go_offline() if situation == "offline" else platform.hide(B)

    platform.tick()

    assert platform.held() == [ip_of_a]
    assert _errors(caplog)
    assert len(platform.firewalls[B].rule_list) == 1

    platform.come_back()
    platform.tick()
    platform.tick()
    assert platform.firewalls[B].rule_list == []
    assert platform.held() == []


def test_scans_get_rarer_while_a_machine_stays_unreadable(platform: Platform) -> None:
    """排程迴圈後面還有刪除、到期關機要做，不能每分鐘都卡在同一台離線的機器上。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.add_machine(C)
    platform.connect(A, B)
    platform.delete_machine(A)
    platform.firewalls[B].broken = {"rules.get"}

    scans = []
    platform.tick(minutes=5)
    for minute in range(60):
        before = platform.firewalls[C].reads
        platform.tick(minutes=1)
        if platform.firewalls[C].reads > before:
            scans.append(minute)
        assert platform.held() == [ip_of_a]

    # 失敗後 1、5、15 分鐘，之後都是每 15 分鐘
    gaps = [later - earlier for earlier, later in zip(scans, scans[1:], strict=False)]
    assert gaps[0] in (1, 5) and gaps[-1] == 15
    assert len(scans) <= 6

    platform.firewalls[B].broken = set()
    platform.tick(minutes=15)
    assert platform.firewalls[B].rule_list == []
    # 恢復之後回到每輪都掃，不再等
    platform.tick(minutes=1)
    assert platform.held() == []

    # 之後新的失敗也從頭算起
    platform.delete_machine(C)
    platform.firewalls[B].broken = {"rules.get"}
    platform.tick()
    platform.firewalls[B].broken = set()
    platform.tick(minutes=1)
    assert platform.held() == []


def test_unreachable_pve_is_retried_less_often_too(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.delete_machine(A)
    platform.go_offline()
    asked = []
    list_vms = operations.list_connection_vms
    monkeypatch.setattr(
        operations,
        "list_connection_vms",
        lambda key: asked.append(key) or list_vms(key),
    )

    platform.tick(minutes=5)
    for _minute in range(60):
        platform.tick(minutes=1)

    assert platform.held() == [ip_of_a]
    assert 3 <= len(asked) <= 6


def test_restored_machine_does_not_wait_for_the_retry(platform: Platform) -> None:
    """別台一直讀不到、還在等重試時還原舊備份：帶回來的規則放行的 IP 已經是別人的。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(C, owner=SOMEONE_ELSE) == ip_of_a
    platform.add_machine(400)
    platform.add_machine(500)
    platform.delete_machine(500)
    platform.firewalls[400].broken = {"rules.get"}
    for _round in range(3):
        platform.tick()
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads == reads

    platform.restore(B, backup)
    platform.tick(minutes=1)

    assert platform.firewalls[B].rule_list == []
    # 只多掃這一次，之後照樣等
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads == reads


def _restore_while_waiting_to_retry(platform: Platform) -> FakeGuestFirewall:
    """別台一直讀不到、重試已經拉長到 15 分鐘時，B 還原了舊備份；回傳那份備份。

    備份裡的規則放行的是 A；A 刪掉之後，別人的新機器剛好兩個號碼都拿到。
    """
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.firewalls[B].rule_list = [_leftover(ip_of_a, "SkyLab:100->200:22/tcp")]
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A, owner=SOMEONE_ELSE) == ip_of_a
    platform.add_machine(400)
    platform.add_machine(500)
    platform.delete_machine(500)
    platform.firewalls[400].broken = {"rules.get"}
    for _round in range(3):
        platform.tick()
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads == reads

    platform.restore(B, backup)
    return backup


def test_doubtful_restored_rule_does_not_wait_for_the_retry(platform: Platform) -> None:
    """第一次看到只算可疑、要再看到一次才刪；那一次不能排到拉長後的重試時間。"""
    _restore_while_waiting_to_retry(platform)

    platform.tick(minutes=1)
    # 第一次看到還分不出是不是剛建立、稽核還沒寫好的連線
    assert len(platform.firewalls[B].rule_list) == 1
    platform.tick(minutes=1)

    assert platform.firewalls[B].rule_list == []
    # 只多掃這兩次，之後照樣等
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads == reads


def test_doubtful_rule_that_cannot_be_deleted_is_rechecked_early_only_once(
    platform: Platform,
) -> None:
    """刪不掉的可疑規則會一直留在可疑的名單裡，不能因此每次重試之外又多掃。"""
    _restore_while_waiting_to_retry(platform)
    platform.firewalls[B].broken = {"rules.delete"}
    platform.tick(minutes=1)
    platform.tick(minutes=1)
    assert len(platform.firewalls[B].rule_list) == 1

    scans = 0
    for _minute in range(45):
        reads = platform.firewalls[B].reads
        platform.tick(minutes=1)
        scans += platform.firewalls[B].reads > reads
    assert scans <= 3

    platform.firewalls[B].broken = platform.firewalls[400].broken = set()
    platform.tick(minutes=15)
    assert platform.firewalls[B].rule_list == []


@pytest.mark.parametrize("broken", ["rules.get", "rules.delete"])
def test_doubtful_rule_stays_doubtful_while_its_machine_cannot_be_settled(
    platform: Platform, broken: str
) -> None:
    """提早複查的那一輪讀不到那台、或刪到一半失敗：之前看過的那一次照樣算數。

    忘掉的話，下次讀到又是「第一次看到」，要再多等一輪重試（最長 15 分鐘）才刪。
    """
    _restore_while_waiting_to_retry(platform)
    platform.tick(minutes=1)
    assert len(platform.firewalls[B].rule_list) == 1
    platform.firewalls[B].broken = {broken}
    platform.tick(minutes=1)
    assert len(platform.firewalls[B].rule_list) == 1

    platform.firewalls[B].broken = set()
    platform.tick(minutes=15)

    assert platform.firewalls[B].rule_list == []


def test_rule_brought_back_by_another_restore_is_rechecked_early_again(
    platform: Platform,
) -> None:
    """同一串失敗裡又還原一次同一份備份：帶回來的是同一條規則，一樣不能等到重試。"""
    backup = _restore_while_waiting_to_retry(platform)
    platform.tick(minutes=1)
    platform.tick(minutes=1)
    assert platform.firewalls[B].rule_list == []

    platform.restore(B, backup)
    platform.tick(minutes=1)
    assert len(platform.firewalls[B].rule_list) == 1
    platform.tick(minutes=1)

    assert platform.firewalls[B].rule_list == []
    # 也是只多掃這兩次
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads == reads


@pytest.mark.parametrize("readable", [True, False])
def test_kept_rule_does_not_wait_for_the_retry_once_its_ip_is_taken(
    platform: Platform, readable: bool
) -> None:
    """留著的規則指向沒人用的 IP；等重試的期間那個 IP 配給了別人。"""
    platform.add_machine(A)
    platform.add_machine(B)
    platform.add_machine(777)
    platform.add_machine(400)
    with Session(platform.engine) as session:
        next_free = ip_management_service.allocate_ip(session, 999, "vm")
        session.rollback()
    platform.firewalls[B].rule_list = [_leftover(next_free)]
    platform.delete_machine(A)
    platform.firewalls[400].broken = {"rules.get"}
    for _round in range(3):
        platform.tick()
    assert len(platform.firewalls[B].rule_list) == 1

    assert platform.add_machine(C, owner=SOMEONE_ELSE) == next_free
    if not readable:
        platform.firewalls[B].broken = {"rules.get"}
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads > reads

    if readable:
        assert platform.firewalls[B].rule_list == []
        return
    # 還是讀不到就回到原本的間隔，但不會忘了它
    reads = platform.firewalls[B].reads
    platform.tick(minutes=1)
    assert platform.firewalls[B].reads == reads
    platform.firewalls[B].broken = platform.firewalls[400].broken = set()
    platform.tick(minutes=15)
    assert platform.firewalls[B].rule_list == []


@pytest.mark.parametrize(
    ("answer", "asks_everyone"),
    [
        (requests.exceptions.ConnectTimeout("timed out"), False),
        (requests.exceptions.ReadTimeout("timed out"), False),
        (ResourceException(595, "No route to host", ""), False),
        (ResourceException(403, "Forbidden", "Permission check failed"), True),
    ],
    ids=["connect-timeout", "read-timeout", "proxy-595", "refused"],
)
def test_silent_node_is_not_waited_for_once_per_machine(
    platform: Platform,
    caplog: pytest.LogCaptureFixture,
    answer: Exception,
    asks_everyone: bool,
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    on_silent_node = list(range(500, 530))
    for vmid in on_silent_node:
        platform.add_machine(vmid)
        platform.guests[vmid]["node"] = "pve2"
        platform.firewalls[vmid].no_answer = answer
    platform.come_back()
    platform.delete_machine(A)

    platform.tick()

    asked = sum(platform.firewalls[vmid].reads for vmid in on_silent_node)
    if asks_everyone:
        assert asked == len(on_silent_node)
    else:
        # 同時送出的那一批各等一次，後面的不再等
        assert 1 <= asked <= peer_rule_cleanup._SCAN_WORKERS
    # 沒問的也算沒確認：IP 繼續扣著、記錄裡看得到是哪幾台
    assert platform.held() == [ip_of_a]
    assert any(
        all(str(vmid) in message for vmid in on_silent_node)
        for message in _errors(caplog)
    )
    # 其他節點上的機器照樣清
    assert platform.firewalls[B].rule_list == []


# ─── 正在克隆的機器 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("visible", [True, False], ids=["listed", "not-listed"])
def test_machine_being_cloned_does_not_keep_the_old_rules(
    platform: Platform, visible: bool
) -> None:
    """克隆一開始就把來源的規則整份複製過去；進 pool、登記到平台都是很久以後的事。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    assert platform.start_cloning(B, C) != ip_of_a
    platform.delete_machine(A)
    if not visible:
        # 帳號只有 pool 的權限時，還沒進 pool 的機器不會列出來
        platform.hide(C)

    platform.tick()
    platform.tick()
    if not visible:
        assert len(platform.firewalls[C].rule_list) == 1
        assert platform.held() == [ip_of_a]
        platform.come_back()
        platform.tick(minutes=15)
        platform.tick(minutes=1)

    assert platform.firewalls[C].rule_list == []
    assert platform.held() == []
    assert platform.allocate(901) == ip_of_a


def test_clone_started_while_the_machines_are_listed_is_not_missed(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    platform.delete_machine(A)
    list_vms = operations.list_connection_vms

    def clone_right_after(key: int | None) -> list[dict[str, Any]]:
        listed = list_vms(key)
        if C not in platform.firewalls:
            platform.start_cloning(B, C)
            # 來源上的規則剛好被別人拿掉：這一輪看不到任何殘留
            platform.firewalls[B].rule_list = []
        return listed

    monkeypatch.setattr(operations, "list_connection_vms", clone_right_after)

    platform.tick()
    assert platform.held() == [ip_of_a]
    platform.tick()
    platform.tick()

    assert platform.firewalls[C].rule_list == []
    assert platform.held() == []


def test_reserved_number_that_was_never_built_does_not_block_the_ip(
    platform: Platform,
) -> None:
    platform.add_machine(A)
    platform.add_machine(B)
    platform.allocate(901)
    platform.delete_machine(A)

    platform.tick()

    assert platform.held() == []


def test_disabled_connection_does_not_block_the_ip_forever(platform: Platform) -> None:
    platform.add_machine(A)
    platform.add_machine(B)
    retired = platform.add_disabled_connection(
        FakeClusterApi(RuntimeError("powered off"))
    )
    platform.move_to(retired, B)
    platform.delete_machine(A)

    platform.tick()

    assert platform.held() == []


def test_machines_are_cleaned_once_their_connection_is_enabled_again(
    platform: Platform,
) -> None:
    platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    paused = platform.add_disabled_connection(FakeClusterApi([]))
    platform.pve[paused] = FakeClusterApi([platform.move_to(paused, B)])
    platform.delete_machine(A)
    platform.tick()
    assert platform.held() == []
    assert len(platform.firewalls[B].rule_list) == 1

    with Session(platform.engine) as session:
        connection_repo.update_connection(session, paused, updates={"enabled": True})
    invalidate_proxmox_settings_cache()
    operations.invalidate_cluster_resources_cache()
    platform.tick()

    assert platform.firewalls[B].rule_list == []


def test_machines_outside_the_pool_and_in_the_recycle_bin_are_cleaned_too(
    platform: Platform,
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B, trashed_at=platform.now)
    platform.add_machine(C)
    for vmid in (B, C):
        platform.firewalls[vmid].rule_list = [
            {
                "type": "in",
                "action": "ACCEPT",
                "source": ip_of_a,
                "enable": 1,
                "comment": f"SkyLab:100->{vmid}:22/tcp",
            }
        ]
    # 管理員把 C 移出 pool；平台仍有它的紀錄
    del platform.guests[C]["pool"]

    platform.delete_machine(A)
    platform.tick()

    assert platform.firewalls[B].rule_list == []
    assert platform.firewalls[C].rule_list == []


# ─── 刪除當下規則表正在變動 ──────────────────────────────────────────────────


def test_rule_added_meanwhile_is_not_deleted_by_position(platform: Platform) -> None:
    platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    platform.delete_machine(A)
    firewall = platform.firewalls[B]
    mine = {"type": "in", "action": "ACCEPT", "enable": 1, "comment": "just added"}
    firewall.before_delete = lambda: firewall.rules.post(**mine)

    platform.tick()

    assert firewall.comments() == ["just added"]


def test_rule_of_the_new_owner_is_kept(platform: Platform) -> None:
    """IP 放行後配給新機器，新機器自己的連線不是殘留。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.delete_machine(A)
    platform.tick()
    assert platform.add_machine(C) == ip_of_a
    platform.connect(C, B)
    before = list(platform.firewalls[B].rule_list)

    # 再刪一台別的，讓它重新掃一輪
    platform.add_machine(400)
    platform.delete_machine(400)
    platform.tick()

    assert platform.firewalls[B].rule_list == before
    assert platform.held() == []


# ─── 上線前就留下的殘留 ──────────────────────────────────────────────────────


@pytest.fixture
def just_started(platform: Platform, monkeypatch: pytest.MonkeyPatch) -> Platform:
    monkeypatch.setattr(peer_rule_cleanup._SweepState, "scanned_at", None)
    return platform


def test_leftovers_from_before_are_cleaned_after_a_restart(
    just_started: Platform,
) -> None:
    platform = just_started
    platform.add_machine(A)
    platform.add_machine(B)
    ip_of_c = platform.add_machine(C)
    platform.connect(A, B)
    live = platform.firewalls[B].comments()
    rule = {"type": "in", "action": "ACCEPT", "enable": 1}
    platform.firewalls[B].rule_list += [
        # 對端早就刪了，IP 已經配給 C
        {**rule, "source": ip_of_c, "comment": "SkyLab:777->200:22/tcp"},
        # 對端早就刪了，IP 目前沒有人用
        {**rule, "source": "10.10.0.200", "comment": "SkyLab:778->200:22/tcp"},
    ]

    platform.tick()

    assert platform.firewalls[B].comments() == live
    platform.tick()
    reads = platform.rule_reads()
    platform.tick()
    # 掃乾淨之後，沒有新的刪除就不再每分鐘讀一次全部機器
    assert platform.rule_reads() == reads


def test_rule_is_kept_when_the_peer_might_still_exist(just_started: Platform) -> None:
    """對端沒有平台紀錄、但 PVE 上還在（或問不到）時不能當成殘留。"""
    platform = just_started
    platform.add_machine(B)
    rule = {"type": "in", "action": "ACCEPT", "enable": 1, "source": "10.10.0.200"}
    platform.firewalls[B].rule_list = [
        {**rule, "comment": "SkyLab:777->200:22/tcp"},
        {**rule, "comment": "SkyLab:778->200:22/tcp"},
    ]
    platform.guests[777] = {"vmid": 777, "node": "pve1", "type": "qemu"}
    platform.guests[778] = {"vmid": 778, "node": "pve1", "type": "qemu"}
    platform.hide(778)

    platform.tick()

    assert len(platform.firewalls[B].rule_list) == 2


def _leftover(source: str, comment: str = "SkyLab:777->200:22/tcp") -> dict[str, Any]:
    return {
        "type": "in",
        "action": "ACCEPT",
        "source": source,
        "enable": 1,
        "comment": comment,
    }


def _gateway_rules() -> list[dict[str, Any]]:
    """還原收尾補回的 Gateway 全埠規則（先寫 tcp、再寫 udp，所以 udp 在上面）。"""
    return [
        {
            "type": "in",
            "action": "ACCEPT",
            "source": "10.10.0.2",
            "dport": "1:65535",
            "proto": proto,
            "enable": 1,
            "comment": "SkyLab:gateway:full-access",
        }
        for proto in ("udp", "tcp")
    ]


def test_peer_that_could_not_be_checked_is_checked_again(
    just_started: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    """問不到對端還在不在：規則先留著、記 ERROR，查得到之後就要清掉。"""
    platform = just_started
    platform.add_machine(B)
    ip_of_c = platform.add_machine(C)
    platform.firewalls[B].rule_list = [_leftover("10.10.0.200")]
    platform.guests[777] = {"vmid": 777, "node": "pve1", "type": "qemu"}
    platform.delete_machine(C)
    platform.hide(777)

    for _round in range(2):
        caplog.clear()
        platform.tick()
        assert len(platform.firewalls[B].rule_list) == 1
        assert any("777" in message for message in _errors(caplog))
    # 那條規則用的是別的 IP，不能連帶讓 C 的 IP 一直放不掉
    assert ip_of_c is not None and platform.held() == []

    del platform.guests[777]
    platform.come_back()
    platform.tick()
    assert platform.firewalls[B].rule_list == []


def test_unreachable_disabled_connection_does_not_keep_leftovers(
    just_started: Platform,
) -> None:
    platform = just_started
    platform.add_machine(B)
    platform.add_disabled_connection(FakeClusterApi(RuntimeError("powered off")))
    platform.firewalls[B].rule_list = [_leftover("10.10.0.200")]

    platform.tick()

    assert platform.firewalls[B].rule_list == []


def test_kept_rule_is_removed_as_soon_as_its_ip_goes_to_another_machine(
    just_started: Platform,
) -> None:
    """對端早就刪了、VMID 換成別台機器：規則看起來還有主人，IP 一配出去就要清。"""
    platform = just_started
    platform.add_machine(B)
    platform.add_machine(777)
    with Session(platform.engine) as session:
        next_free = ip_management_service.allocate_ip(session, 999, "vm")
        session.rollback()
    platform.firewalls[B].rule_list = [_leftover(next_free)]
    platform.tick()
    assert len(platform.firewalls[B].rule_list) == 1
    reads = platform.rule_reads()
    platform.tick()
    assert platform.rule_reads() == reads

    assert platform.add_machine(C) == next_free
    platform.tick()

    assert platform.firewalls[B].rule_list == []


# ─── 清掉的規則跟著備份回來 ──────────────────────────────────────────────────


def _delete_and_release(platform: Platform, vmid: int) -> None:
    platform.delete_machine(vmid)
    platform.tick()
    platform.tick()
    assert platform.held() == []


@pytest.mark.parametrize("started", [True, False], ids=["started", "did-not-start"])
def test_restoring_an_old_backup_does_not_let_the_new_owner_of_the_ip_in(
    platform: Platform, started: bool
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(C, owner=SOMEONE_ELSE) == ip_of_a

    platform.restore(B, backup, started=started)
    assert len(platform.firewalls[B].rule_list) == 1
    platform.tick(minutes=1)

    assert platform.firewalls[B].rule_list == []
    # 確認乾淨之後不再每分鐘重掃
    platform.tick(minutes=1)
    reads = platform.rule_reads()
    platform.tick(minutes=1)
    assert platform.rule_reads() == reads


@pytest.mark.parametrize(
    "comment", ["SkyLab:100->200:22/tcp", "SkyLab:class-net:0a1b2c3d:100>200:any"]
)
def test_restored_rule_is_cleaned_when_the_new_machine_took_both_numbers(
    platform: Platform, comment: str
) -> None:
    """VMID 和 IP 都從最小的空號開始發，下一台機器常常兩個一起拿到。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.firewalls[B].rule_list = [_leftover(ip_of_a, comment)]
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A, owner=SOMEONE_ELSE) == ip_of_a
    # 新擁有者替自己的機器建立的連線，不代表 B 的擁有者同意讓它連進來
    platform.add_machine(C, owner=SOMEONE_ELSE)
    platform.connect_from_the_page(A, C, 80)

    platform.restore(B, backup)
    platform.tick(minutes=1)
    # 第一次看到還分不出是不是剛建立、稽核還沒寫好的連線
    assert len(platform.firewalls[B].rule_list) == 1
    platform.tick(minutes=1)

    assert platform.firewalls[B].rule_list == []
    assert len(platform.firewalls[C].rule_list) == 1
    # 清完之後不再每分鐘重掃
    platform.tick(minutes=1)
    reads = platform.rule_reads()
    platform.tick(minutes=1)
    assert platform.rule_reads() == reads


def test_doubt_starts_over_when_another_process_takes_over(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重啟或換副本：晚一點刪，不會一看到就刪。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.firewalls[B].rule_list = [_leftover(ip_of_a, "SkyLab:100->200:22/tcp")]
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    platform.add_machine(A, owner=SOMEONE_ELSE)
    platform.restore(B, backup)
    platform.tick(minutes=1)

    monkeypatch.setattr(peer_rule_cleanup._SweepState, "suspects", frozenset())
    monkeypatch.setattr(peer_rule_cleanup._SweepState, "scanned_at", None)
    platform.tick(minutes=1)
    assert len(platform.firewalls[B].rule_list) == 1
    platform.tick(minutes=1)
    assert platform.firewalls[B].rule_list == []


@pytest.mark.parametrize("reversed_", [False, True])
def test_connection_being_made_during_a_scan_is_kept(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, reversed_: bool
) -> None:
    """規則寫進 PVE 之後、寫稽核之前剛好輪到掃描。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A, owner=SOMEONE_ELSE) == ip_of_a
    for vmid in (A, B):
        platform.restore(vmid, backup)
    scanned: list[int] = []

    def scan_then_log(**entry: Any) -> Any:
        before = platform.rule_reads()
        platform.tick(minutes=1)
        scanned.append(platform.rule_reads() - before)
        return audit_service.log_action(**entry)

    monkeypatch.setattr(
        firewall_routes, "audit_service", SimpleNamespace(log_action=scan_then_log)
    )
    ends = (B, A) if reversed_ else (A, B)
    platform.connect_from_the_page(*ends, 443)
    made = [list(platform.firewalls[vmid].rule_list) for vmid in (A, B)]
    assert scanned[0] > 0 and any(made)

    for _round in range(3):
        platform.tick(minutes=1)

    assert [platform.firewalls[vmid].rule_list for vmid in (A, B)] == made


@pytest.mark.parametrize("reversed_", [False, True])
def test_connection_made_to_the_new_machine_survives_the_cleanup(
    platform: Platform, reversed_: bool
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A, owner=SOMEONE_ELSE) == ip_of_a
    platform.restore(B, backup)
    ends = (B, A) if reversed_ else (A, B)
    platform.connect_from_the_page(*ends, 443)
    made = [list(platform.firewalls[vmid].rule_list) for vmid in (A, B)]
    assert any(made)

    platform.tick(minutes=1)
    platform.tick(minutes=1)

    assert [platform.firewalls[vmid].rule_list for vmid in (A, B)] == made


def test_restored_rules_between_machines_of_one_owner_are_kept(
    platform: Platform,
) -> None:
    """課堂與練習的拓撲沒有稽核紀錄；機器重建後沿用原本的號碼，規則還是對的。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.firewalls[B].rule_list = [
        _leftover(ip_of_a, "SkyLab:class-net:0a1b2c3d:100>200:any")
    ]
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A) == ip_of_a

    platform.restore(B, backup)
    platform.tick(minutes=1)

    assert len(platform.firewalls[B].rule_list) == 1


def test_changes_made_directly_on_pve_are_found_by_the_periodic_scan(
    platform: Platform,
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(C, owner=SOMEONE_ELSE) == ip_of_a

    # 管理員在 PVE 介面還原，平台沒有任何紀錄
    platform.firewalls[B] = backup
    platform.tick()
    assert len(platform.firewalls[B].rule_list) == 1
    for _hour in range(6):
        platform.tick(minutes=60)

    assert platform.firewalls[B].rule_list == []


def test_rules_written_before_the_project_was_renamed_are_cleaned(
    platform: Platform,
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    blocked = {
        "type": "out",
        "action": "DROP",
        "dest": "192.0.2.1",
        "enable": 1,
        "comment": "campus-cloud:block-proxmox-host",
    }
    platform.firewalls[B].rule_list = [
        _leftover(ip_of_a, "campus-cloud:100->200:22/tcp"),
        blocked,
    ]
    platform.delete_machine(A)

    platform.tick()

    assert platform.firewalls[B].rule_list == [blocked]
    platform.tick()
    assert platform.held() == []


def test_deleting_a_machine_without_an_allocation_also_triggers_a_scan(
    platform: Platform,
) -> None:
    platform.add_machine(B)
    platform.firewalls[B].rule_list = [
        {
            "type": "in",
            "action": "ACCEPT",
            "source": "10.10.0.200",
            "enable": 1,
            "comment": "SkyLab:777->200:22/tcp",
        }
    ]
    platform.tick()
    assert platform.rule_reads() == 0

    with Session(platform.engine) as session:
        session.add(
            DeletionRequest(
                id=uuid.uuid4(),
                user_id=session.exec(select(User)).one().id,
                vmid=777,
                status=DeletionRequestStatus.completed,
                created_at=platform.now,
                completed_at=platform.now,
            )
        )
        session.commit()
    platform.tick()

    assert platform.firewalls[B].rule_list == []


# ─── 還原之後、開機之前 ──────────────────────────────────────────────────────


class RestoreTask:
    """從平台還原：入列寫稽核，再跑真的還原工作；PVE 還原時整份換掉 .fw。

    ``at_boot`` 是開機那一刻機器帶著的防火牆，沒開機就是 None。
    """

    def __init__(self, platform: Platform, monkeypatch: pytest.MonkeyPatch) -> None:
        self.platform = platform
        self.waited: list[float] = []
        self.during_wait: Any = lambda: None
        self.at_boot: FakeGuestFirewall | None = None
        self.power = "running"
        self.backup = FakeGuestFirewall()
        for name in ("get_status", "control", "restore_backup"):
            monkeypatch.setattr(operations, name, getattr(self, f"_{name}"))
        monkeypatch.setattr(
            operations,
            "get_config",
            lambda _node, vmid, _type: {
                "ostype": "debian",
                "rootfs": "local-lvm:vm-200-disk-0,size=8G",
                "net0": f"name=eth0,ip={self.ip_of(vmid)}/24,gw=10.10.0.1",
            },
        )
        monkeypatch.setattr(
            backup_service, "_refresh_restored_firewall", _REFRESH_RESTORED_FIREWALL
        )
        monkeypatch.setattr(
            backup_service.mining_repo, "has_current_open_incident", lambda **_kw: False
        )
        monkeypatch.setattr(
            reset_service, "_sync_lxc_platform_key_after_start", lambda *_args: None
        )
        monkeypatch.setattr(
            peer_rule_cleanup, "time", SimpleNamespace(sleep=self._sleep)
        )

    def ip_of(self, vmid: int) -> str | None:
        with Session(self.platform.engine) as session:
            return session.exec(
                select(IpAllocation.ip_address).where(IpAllocation.vmid == vmid)
            ).first()

    def _sleep(self, seconds: float) -> None:
        self.waited.append(seconds)
        self.during_wait()

    def _get_status(self, _node: str, _vmid: int, _type: str) -> dict[str, Any]:
        return {"status": self.power}

    def _control(
        self, _node: str, vmid: int, _type: str, action: str, **_options: Any
    ) -> None:
        self.power = "running" if action == "start" else "stopped"
        if action == "start":
            self.at_boot = self.platform.firewalls[vmid].clone()

    def _restore_backup(
        self, _node: str, vmid: int, _type: str, _volid: str, **_options: Any
    ) -> None:
        self.platform.firewalls[vmid] = self.backup

    def run(self, vmid: int, backup: FakeGuestFirewall) -> dict[str, Any]:
        self.backup = backup
        with Session(self.platform.engine) as session:
            user_id = self.platform._user(session, OWNER).id
            audit_service.log_action(
                session=session,
                user_id=user_id,
                vmid=vmid,
                action="backup_restore",
                details="Requested restore",
            )
        return backup_service.run_restore_task(
            uuid.uuid4(),
            {
                "vmid": vmid,
                "node": "pve1",
                "rtype": "lxc",
                "volid": "nfs:backup/vzdump-lxc-200.tar.zst",
                "user_id": str(user_id),
            },
        )


@pytest.fixture
def restore_task(platform: Platform, monkeypatch: pytest.MonkeyPatch) -> RestoreTask:
    return RestoreTask(platform, monkeypatch)


@pytest.mark.parametrize("power", ["running", "stopped"])
def test_restored_machine_never_boots_with_the_old_rules(
    platform: Platform, restore_task: RestoreTask, power: str
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    backup = platform.back_up(B)
    mine = {"type": "in", "action": "ACCEPT", "source": ip_of_a, "enable": 1}
    backup.rule_list.append(mine)
    _delete_and_release(platform, A)
    assert platform.add_machine(C, owner=SOMEONE_ELSE) == ip_of_a
    restore_task.power = power

    result = restore_task.run(B, backup)

    assert result == {"vmid": B}
    # 還原前記下的規則表已經清過舊連線，備份裡的連線與自訂規則都不會跟著回來；
    # 還原收尾只補回 Gateway 全埠規則，舊 IP 的放行不會出現在開機的規則表
    assert platform.firewalls[B].rule_list == _gateway_rules()
    if power == "running":
        assert restore_task.at_boot is not None
        assert restore_task.at_boot.rule_list == _gateway_rules()
    else:
        assert restore_task.at_boot is None
    assert restore_task.waited == []


def test_restored_machine_never_boots_open_to_whoever_took_both_numbers(
    platform: Platform, restore_task: RestoreTask
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A, owner=SOMEONE_ELSE) == ip_of_a

    restore_task.run(B, backup)

    # 備份裡的舊連線換回還原前的規則表就消失，開機時只剩補回的 Gateway 規則
    assert restore_task.at_boot is not None
    assert restore_task.at_boot.rule_list == _gateway_rules()
    assert all(rule.get("source") != ip_of_a for rule in restore_task.at_boot.rule_list)


def test_connection_made_right_after_the_restore_is_kept(
    platform: Platform, restore_task: RestoreTask
) -> None:
    """還原一結束就有人建立連線：規則已經在，稽核還沒寫。"""
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(A, owner=SOMEONE_ELSE) == ip_of_a
    backup.rule_list = [_leftover(ip_of_a, "SkyLab:100->200:443/tcp")]
    # 還原前的規則表也留著這條：換回還原前快照不會刪它，留給還原後清理判斷
    platform.firewalls[B].rule_list = [_leftover(ip_of_a, "SkyLab:100->200:443/tcp")]

    def finish_the_request() -> None:
        with Session(platform.engine) as session:
            audit_service.log_action(
                session=session,
                user_id=platform._user(session, OWNER).id,
                vmid=A,
                action="firewall_connection_create",
                details="Firewall connection: src=100 → dst=200 ports=[] dir=one_way",
            )

    restore_task.during_wait = finish_the_request
    restore_task.run(B, backup)

    assert restore_task.at_boot is not None
    # 等稽核寫完才認定不是剛建立的連線，規則留著；Gateway 規則照樣補回
    assert (
        _leftover(ip_of_a, "SkyLab:100->200:443/tcp") in restore_task.at_boot.rule_list
    )
    assert restore_task.at_boot.rule_list == [
        *_gateway_rules(),
        _leftover(ip_of_a, "SkyLab:100->200:443/tcp"),
    ]
    assert restore_task.waited == [peer_rule_cleanup._AUDIT_WAIT_SECONDS]


@pytest.mark.parametrize(
    ("endpoint", "user_facing"),
    [
        ("rules.get", "無法取得"),
        ("rules.delete", "刪除防火牆規則 pos=0 失敗"),
    ],
)
def test_restore_succeeds_with_a_warning_when_the_rules_cannot_be_cleaned(
    platform: Platform,
    restore_task: RestoreTask,
    caplog: pytest.LogCaptureFixture,
    endpoint: str,
    user_facing: str,
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.add_machine(B)
    platform.connect(A, B)
    backup = platform.back_up(B)
    _delete_and_release(platform, A)
    assert platform.add_machine(C, owner=SOMEONE_ELSE) == ip_of_a
    backup.broken = {endpoint}

    result = restore_task.run(B, backup)

    assert restore_task.at_boot is not None
    # 還原後清理那一則警告給使用者看的是本地化的說明，不帶 PVE 的原始錯誤；
    # 換回還原前快照那一則則保留原始錯誤，兩則分開檢查
    assert "防火牆" in result["warning"] and user_facing in result["warning"]
    clean_line = next(
        line for line in result["warning"].split("\n") if user_facing in line
    )
    assert endpoint not in clean_line
    # 原始錯誤仍然寫進 ERROR 日誌，附上機器編號與端點
    assert any("200" in message and endpoint in message for message in _errors(caplog))

    # 工作結束後的定期掃描會再清
    platform.firewalls[B].broken = set()
    with Session(platform.engine) as session:
        session.add(
            TaskRecord(
                task_type=backup_service.TASK_RESTORE,
                user_id=platform._user(session, OWNER).id,
                payload={"vmid": B},
                status="succeeded",
                finished_at=platform.now,
            )
        )
        session.commit()
    platform.tick(minutes=1)
    assert all(
        rule.get("source") != ip_of_a for rule in platform.firewalls[B].rule_list
    )
    if endpoint == "rules.delete":
        # 還原收尾讀得到規則表，Gateway 規則已經補回；掃描只清舊 IP 的放行
        assert platform.firewalls[B].rule_list == _gateway_rules()


def test_restored_machine_boots_with_the_current_protection(
    platform: Platform, restore_task: RestoreTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    """備份比來源 IP 限制的開關還早，防火牆當時也是關的。"""
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", True)
    ip_of_b = platform.add_machine(B)
    backup = platform.back_up(B)
    backup.option_values = {"enable": 0, "policy_in": "ACCEPT"}

    assert restore_task.run(B, backup) == {"vmid": B}

    boot = restore_task.at_boot
    assert boot is not None
    assert boot.addresses("ipfilter-net0") == [ip_of_b]
    assert boot.option_values == {"enable": 1, "policy_in": "DROP"}


def test_restored_machine_boots_protected_when_its_options_cannot_be_read(
    platform: Platform, restore_task: RestoreTask, caplog: pytest.LogCaptureFixture
) -> None:
    """讀不到選項時分不出「都沒設定」和「備份帶回放行」，兩項直接寫回去。"""
    platform.add_machine(B)
    backup = platform.back_up(B)
    backup.option_values = {"enable": 1, "policy_in": "ACCEPT"}
    backup.broken = {"options.get"}

    assert restore_task.run(B, backup) == {"vmid": B}

    boot = restore_task.at_boot
    assert boot is not None
    assert boot.option_values == {"enable": 1, "policy_in": "DROP"}
    assert any("options.get" in message for message in _errors(caplog))


def test_restore_warns_when_the_protection_can_be_neither_read_nor_written(
    platform: Platform, restore_task: RestoreTask
) -> None:
    platform.add_machine(B)
    backup = platform.back_up(B)
    backup.option_values = {"enable": 1, "policy_in": "ACCEPT"}
    backup.broken = {"options.get", "options.put"}

    result = restore_task.run(B, backup)

    assert "預設保護" in result["warning"]
    # 還原本身照樣算成功，機器也開了
    boot = restore_task.at_boot
    assert boot is not None and boot.option_values["policy_in"] == "ACCEPT"


def test_restore_warns_about_a_restored_rule_whose_peer_cannot_be_checked(
    platform: Platform, restore_task: RestoreTask, caplog: pytest.LogCaptureFixture
) -> None:
    """對端沒有平台紀錄、又問不到還在不在：規則先留著，但使用者要知道。"""
    platform.add_machine(B)
    backup = platform.back_up(B)
    backup.rule_list = [_leftover("10.10.0.200")]
    # 還原前的規則表也留著這條：換回還原前快照不會刪它，留給還原後清理判斷
    platform.firewalls[B].rule_list = [_leftover("10.10.0.200")]
    platform.guests[777] = {"vmid": 777, "node": "pve1", "type": "qemu"}
    platform.hide(777)

    result = restore_task.run(B, backup)

    assert "777" in result["warning"]
    boot = restore_task.at_boot
    assert boot is not None
    assert _leftover("10.10.0.200") in boot.rule_list
    assert any("777" in message for message in _errors(caplog))
    assert restore_task.waited == []


def test_every_warning_of_a_restore_reaches_the_user(
    platform: Platform, restore_task: RestoreTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.add_machine(B)
    backup = platform.back_up(B)
    backup.option_values = {"enable": 0}
    backup.broken = {"options.put", "rules.get"}
    monkeypatch.setattr(
        reset_service, "restore_gpus_after_rollback", lambda *_args: "GPU warning"
    )

    lines = restore_task.run(B, backup)["warning"].split("\n")

    assert lines[0] == "GPU warning"
    # 顯卡、換回還原前快照、殘留規則清理、防火牆保護各一則，加上封鎖網段、主系統
    # SSH、Gateway 全埠三步同步各一則：三步各自獨立，讀不到規則表時三則都要出現
    assert len(lines) == 7
    for key in (
        "firewall.restoredBlockRulesNotSynced",
        "firewall.restoredPlatformSshNotSynced",
        "firewall.restoredGatewayNotSynced",
    ):
        # 各句獨有的開頭（error 佔位符留空），少了任何一則這裡就會紅
        assert any(line.startswith(t(key, error="")) for line in lines), key
    assert any("rules.get" in line for line in lines)
    with Session(platform.engine) as session:
        logged = session.exec(select(AuditLog.details)).all()
    assert any("rules.get" in (details or "") for details in logged)


# ─── 排程掛鉤 ────────────────────────────────────────────────────────────────


def test_no_scan_when_nothing_was_deleted(platform: Platform) -> None:
    platform.add_machine(A)
    platform.add_machine(B)

    platform.tick()

    assert platform.rule_reads() == 0


def test_without_an_enabled_connection_the_ip_is_kept(
    platform: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    ip_of_a = platform.add_machine(A)
    platform.delete_machine(A)
    with Session(platform.engine) as session:
        connection_repo.update_connection(
            session, platform.connection_id, updates={"enabled": False}
        )
    invalidate_proxmox_settings_cache()

    platform.tick()

    assert platform.held() == [ip_of_a]
    assert any(ip_of_a in message for message in _errors(caplog))
