import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlmodel import Session, select

import app.infrastructure.ssh as ssh_pkg
from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError
from app.models import (
    BatchProvisionJob,
    IpAllocation,
    ProxmoxConnection,
    Resource,
    ResourceOperationLease,
    SubnetConfig,
    TeachingClass,
    TeachingClassStatus,
)
from app.models.base import get_datetime_utc
from app.services.network import ip_management_service
from app.services.network import ip_management_service as svc
from tests.utils.sqlite import sqlite_engine


def test_release_ip_with_reservation_key_only_releases_its_own_row(
    monkeypatch,
) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(ssh_pkg, "forget_host_key", forgotten.append)
    engine = sqlite_engine()
    class_id = uuid.uuid4()
    try:
        with Session(engine) as session:
            # 還在上課的班級才會把釋放的 IP 還原成預留
            session.add(
                TeachingClass(
                    id=class_id,
                    owner_id=uuid.uuid4(),
                    name="網路實習",
                    code="NET101",
                    term="115-1",
                    start_date=date(2026, 9, 1),
                    end_date=date(2027, 1, 15),
                    status=TeachingClassStatus.active,
                )
            )
            session.add_all(
                [
                    IpAllocation(
                        ip_address="10.0.0.10",
                        purpose="lxc",
                        vmid=487,
                        reservation_key="class:node-a:user",
                        teaching_class_id=class_id,
                    ),
                    IpAllocation(
                        ip_address="10.0.0.11",
                        purpose="lxc",
                        vmid=487,
                        reservation_key="class:node-b:user",
                        teaching_class_id=class_id,
                    ),
                ]
            )
            session.commit()

            released = ip_management_service.release_ip(
                session,
                487,
                restore_reservation=True,
                reservation_key="class:node-b:user",
            )
            session.commit()

            assert released == "10.0.0.11"
            rows = list(session.exec(select(IpAllocation).order_by(IpAllocation.ip_address)))
            assert rows[0].vmid == 487
            assert rows[1].vmid is None
            assert rows[1].purpose == "class_reserved"
            # 只清被釋放的那個 IP 的 SSH host key，不碰執行者的家目錄檔案
            assert forgotten == ["10.0.0.11"]
    finally:
        engine.dispose()


BASE = {
    "cidr": "10.20.0.0/24",
    "gateway": "10.20.0.1",
    "bridge_name": "vmbr1",
    "gateway_vm_ip": "10.20.0.2",
}


@pytest.fixture
def db() -> Iterator[Session]:
    engine = sqlite_engine()
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def forgotten(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    hosts: list[str] = []
    monkeypatch.setattr(ssh_pkg, "forget_host_key", hosts.append)
    return hosts


# ---------------------------------------------------------------- holder labels


def test_quick_practice_holder_label_with_invalid_session_id(db: Session) -> None:
    label = svc._quick_practice_holder_label(db, "not-a-uuid")
    assert "not-a-uuid" in label


def test_reservation_holder_label_for_missing_class(db: Session) -> None:
    class_id = uuid.uuid4()
    alloc = IpAllocation(
        ip_address="10.20.0.9", purpose="class_reserved", teaching_class_id=class_id
    )
    assert str(class_id) in (svc._reservation_holder_label(db, alloc) or "")


def test_ip_holder_label_falls_back_to_description(db: Session) -> None:
    alloc = IpAllocation(
        ip_address="10.20.0.9",
        purpose="manual",
        reservation_key="other:key",
        description="手動保留",
    )
    assert svc._reservation_holder_label(db, alloc) is None
    assert svc._ip_holder_label(db, alloc) == "手動保留"


# ---------------------------------------------------------------- upsert / delete


def test_upsert_rejects_identical_gateway_ips(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.upsert_subnet_config(db, **{**BASE, "gateway_vm_ip": BASE["gateway"]})


def test_upsert_rejects_blocked_subnet_overlapping_lab(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.upsert_subnet_config(db, **BASE, extra_blocked_subnets=["10.20.0.0/16"])


def test_upsert_blocks_cidr_change_with_machine_allocations(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE)
    db.add(IpAllocation(ip_address="10.20.0.50", purpose="vm", vmid=100))
    db.commit()

    with pytest.raises(ConflictError):
        svc.upsert_subnet_config(
            db,
            cidr="10.30.0.0/24",
            gateway="10.30.0.1",
            bridge_name="vmbr1",
            gateway_vm_ip="10.30.0.2",
        )


def test_upsert_updates_forward_port_range(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE)

    config = svc.upsert_subnet_config(
        db, **BASE, forward_port_start=31000, forward_port_end=31999
    )

    assert (config.forward_port_start, config.forward_port_end) == (31000, 31999)


def test_delete_subnet_config_requires_config(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.delete_subnet_config(db)


def test_delete_subnet_config_blocked_by_machine_allocations(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE)
    db.add(IpAllocation(ip_address="10.20.0.50", purpose="lxc", vmid=101))
    db.commit()

    with pytest.raises(ConflictError):
        svc.delete_subnet_config(db)


# ---------------------------------------------------------------- reserve / allocate


def test_reserve_ips_requires_subnet(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.reserve_ips(db, teaching_class_id=None, reservation_keys=["k"])


def test_allocate_ip_requires_subnet(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.allocate_ip(db, 100, "vm")


def test_allocate_ip_reserved_row_missing(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE)
    with pytest.raises(ConflictError):
        svc.allocate_ip(db, 200, "vm", reservation_key="quick:missing:web")


def test_allocate_ip_reserved_row_used_by_other_vmid(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE)
    db.add(
        IpAllocation(
            ip_address="10.20.0.60",
            purpose="vm",
            vmid=300,
            reservation_key="quick:b:web",
        )
    )
    db.commit()

    with pytest.raises(ConflictError):
        svc.allocate_ip(db, 301, "vm", reservation_key="quick:b:web")


# ---------------------------------------------------------------- stale reclaim


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    def __init__(self, *, resource=None, job=None, node=None):
        self.resource = resource
        self.job = job
        self.node = node

    def get(self, model, _key):
        if model is Resource:
            return self.resource
        if model is BatchProvisionJob:
            return self.job
        return None

    def exec(self, _statement):
        return _FakeResult(self.node)

    def add(self, _value):
        pass

    def flush(self):
        pass


def _stale_row(class_id: uuid.UUID, user_id: uuid.UUID, **overrides) -> IpAllocation:
    values = {
        "ip_address": "10.20.0.70",
        "purpose": "lxc",
        "vmid": 487,
        "reservation_key": f"{class_id}:node-b:{user_id}",
        "teaching_class_id": class_id,
    }
    values.update(overrides)
    return IpAllocation(**values)


def test_reclaim_stale_rejects_unrelated_rows() -> None:
    class_id, user_id = uuid.uuid4(), uuid.uuid4()
    resource = SimpleNamespace(
        vmid=487, teaching_class_id=class_id, user_id=user_id, batch_job_id=uuid.uuid4()
    )
    reclaim = svc._reclaim_stale_class_reservation

    # 沒有預留鍵
    assert (
        reclaim(_FakeSession(), _stale_row(class_id, user_id, reservation_key=None))
        is False
    )
    # 鍵格式不對
    assert (
        reclaim(_FakeSession(), _stale_row(class_id, user_id, reservation_key="nokey"))
        is False
    )
    # 鍵裡的 UUID 不合法
    assert (
        reclaim(
            _FakeSession(), _stale_row(class_id, user_id, reservation_key="x:node:y")
        )
        is False
    )
    # 鍵裡的班級和列上的班級不同
    assert (
        reclaim(
            _FakeSession(),
            _stale_row(
                class_id, user_id, reservation_key=f"{uuid.uuid4()}:n:{user_id}"
            ),
        )
        is False
    )
    # 沒有資源、租約也沒擋著：建機行程中斷留下的孤兒預留，還原給重試用
    assert reclaim(_FakeSession(), _stale_row(class_id, user_id)) is True
    # 資源屬於別人
    other = SimpleNamespace(**{**vars(resource), "user_id": uuid.uuid4()})
    assert reclaim(_FakeSession(resource=other), _stale_row(class_id, user_id)) is False
    # 找不到批次任務
    assert (
        reclaim(_FakeSession(resource=resource), _stale_row(class_id, user_id)) is False
    )
    # 資源就是這個邏輯節點
    job = SimpleNamespace(
        id=resource.batch_job_id, teaching_class_id=class_id, late_join_node_id=None
    )
    assert (
        reclaim(
            _FakeSession(
                resource=resource, job=job, node=SimpleNamespace(node_key="node-b")
            ),
            _stale_row(class_id, user_id),
        )
        is False
    )
    # 查不到節點（重試後舊工作已被取代）不代表是另一個節點，維持衝突
    assert (
        reclaim(
            _FakeSession(resource=resource, job=job, node=None),
            _stale_row(class_id, user_id),
        )
        is False
    )
    # 能證明是另一個邏輯節點時才回收
    assert (
        reclaim(
            _FakeSession(
                resource=resource, job=job, node=SimpleNamespace(node_key="node-a")
            ),
            _stale_row(class_id, user_id),
        )
        is True
    )


# ---------------------------------------------------------------- link / release


def test_link_ip_to_resource(db: Session) -> None:
    db.add(
        IpAllocation(
            ip_address="10.20.0.80", purpose="vm", vmid=800, reservation_key="k:800"
        )
    )
    db.commit()

    assert svc.link_ip_to_resource(db, 800, reservation_key="k:800") is True
    assert svc.link_ip_to_resource(db, 801) is False


def test_release_ip_holds_the_address_and_tolerates_host_key_errors(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.add(IpAllocation(ip_address="10.20.0.90", purpose="vm", vmid=900))
    db.commit()

    def broken(_host: str) -> None:
        raise OSError("known_hosts locked")

    monkeypatch.setattr(ssh_pkg, "forget_host_key", broken)

    assert svc.release_ip(db, 900) == "10.20.0.90"
    row = db.exec(select(IpAllocation)).one()
    assert (row.purpose, row.vmid) == (svc.RELEASED_PURPOSE, None)
    assert svc.release_ip(db, 900) is None


def test_released_ip_is_not_handed_out_until_it_is_freed(
    db: Session, forgotten: list[str]
) -> None:
    svc.upsert_subnet_config(db, **BASE)
    class_id = uuid.uuid4()
    svc.reserve_ips(db, teaching_class_id=class_id, reservation_keys=["c:web:u"])
    ip = svc.allocate_ip(db, 900, "vm", reservation_key="c:web:u")
    db.commit()

    svc.release_ip(db, 900)
    db.commit()

    # 班級的預留整批收回也不能把還沒清完規則的 IP 一起放掉
    assert svc.release_class_reservations(db, class_id) == 0
    assert svc.release_reservations_by_prefix(db, "c:") == 0
    other_ip = svc.allocate_ip(db, 901, "vm")
    assert other_ip != ip
    assert (
        ip
        not in svc.reserve_ips(
            db, teaching_class_id=None, reservation_keys=["quick:s:a", "quick:s:b"]
        ).values()
    )
    # 也不能拿來當系統位址，錯誤訊息要說得出是誰還佔著
    with pytest.raises(ConflictError) as conflict:
        svc.upsert_subnet_config(db, **{**BASE, "platform_ip": ip})
    assert t("ipManagement.ipHolderReleased") in str(conflict.value)

    long_ago = get_datetime_utc() - timedelta(hours=1)
    assert svc.list_released_ips(db, before=long_ago) == []
    held = svc.list_released_ips(db, before=get_datetime_utc())
    assert [row.ip_address for row in held] == [ip]

    # 使用中的配發就算混進來也不會被刪掉
    in_use = svc.get_allocation_by_ip(db, other_ip)
    assert svc.free_released_ips(db, [held[0].id, in_use.id]) == 1
    db.commit()
    assert svc.get_allocation_by_ip(db, other_ip).vmid == 901
    assert svc.allocate_ip(db, 902, "vm") == ip


# ---------------------------------------------------------------- queries


def test_get_all_allocations_sorts_numerically(db: Session) -> None:
    db.add_all(
        [
            IpAllocation(ip_address="10.20.0.100", purpose="vm", vmid=1),
            IpAllocation(ip_address="10.20.0.9", purpose="vm", vmid=2),
        ]
    )
    db.commit()

    assert [a.ip_address for a in svc.get_all_allocations(db)] == [
        "10.20.0.9",
        "10.20.0.100",
    ]


def test_get_ip_stats_without_subnet_and_for_single_host(db: Session) -> None:
    assert svc.get_ip_stats(db) == {"total": 0, "used": 0, "available": 0}

    db.add(
        SubnetConfig(
            id=1,
            cidr="10.50.0.5/32",
            gateway="10.50.0.5",
            bridge_name="vmbr0",
            gateway_vm_ip="10.50.0.6",
        )
    )
    db.commit()

    assert svc.get_ip_stats(db) == {"total": 0, "used": 0, "available": 0}


def test_ensure_subnet_configured_raises_without_config(db: Session) -> None:
    with pytest.raises(BadRequestError):
        svc.ensure_subnet_configured(db)


def test_quick_reservation_round_trip(db: Session, forgotten: list[str]) -> None:
    config = svc.upsert_subnet_config(
        db, **BASE, extra_blocked_subnets=["192.0.2.0/24"]
    )
    assert svc.get_extra_blocked_subnets(config) == ["192.0.2.0/24"]
    assert svc.get_forward_port_range(config) == (30000, 39999)
    keys = ["quick:s1:web", "quick:s1:db"]
    first = svc.reserve_ips(db, teaching_class_id=None, reservation_keys=keys)
    assert svc.reserve_ips(db, teaching_class_id=None, reservation_keys=keys) == first
    ip = svc.allocate_ip(db, 700, "vm", reservation_key="quick:s1:web")
    assert svc.get_allocation_by_ip(db, ip).vmid == 700

    assert svc.release_ip(db, 700, restore_reservation=True) == ip
    row = svc.get_allocation_by_ip(db, ip)
    assert row.purpose == "quick_practice_reserved" and row.vmid is None
    assert svc.release_ip(db, 700) is None
    assert svc.release_reservations_by_prefix(db, "quick:s1:") == 2


# ---------------------------------------------------------------- 網段位址檢查：網路與廣播位址、/31


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gateway", "10.20.0.0"),
        ("gateway", "10.20.0.255"),
        ("gateway_vm_ip", "10.20.0.0"),
        ("gateway_vm_ip", "10.20.0.255"),
        ("platform_ip", "10.20.0.0"),
        ("platform_ip", "10.20.0.255"),
    ],
)
def test_upsert_rejects_network_and_broadcast_addresses(
    db: Session, field: str, value: str
) -> None:
    with pytest.raises(BadRequestError):
        svc.upsert_subnet_config(db, **{**BASE, field: value})


def test_upsert_allows_both_addresses_of_a_slash31(db: Session) -> None:
    config = svc.upsert_subnet_config(
        db,
        cidr="10.20.0.0/31",
        gateway="10.20.0.0",
        bridge_name="vmbr1",
        gateway_vm_ip="10.20.0.1",
    )
    assert config.gateway == "10.20.0.0"


# ---------------------------------------------------------------- 建立與刪除網段設定時鎖住 subnet_config 列


def _compiled_statements(monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []
    real_exec = Session.exec

    def spy(self: Session, statement, *args, **kwargs):
        seen.append(
            " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        )
        return real_exec(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "exec", spy)
    return seen


def test_upsert_and_delete_lock_the_subnet_config_row(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    statements = _compiled_statements(monkeypatch)
    svc.upsert_subnet_config(db, **BASE)
    assert any("FROM subnet_config" in s and "FOR UPDATE" in s for s in statements)

    statements.clear()
    svc.delete_subnet_config(db)
    assert any("FROM subnet_config" in s and "FOR UPDATE" in s for s in statements)


# ---------------------------------------------------------------- DNS 伺服器位址的分配與重複設定檢查


def test_allocation_skips_dns_and_pve_host_addresses(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE, dns_servers="10.20.0.3,8.8.8.8")
    db.add(
        ProxmoxConnection(
            name="lab",
            host="10.20.0.4",
            user="root@pam",
            encrypted_password="enc",
            gateway_ip="10.20.0.5",
        )
    )
    db.commit()

    reserved = svc.reserve_ips(
        db, teaching_class_id=None, reservation_keys=["quick:s:web"]
    )
    assert reserved == {"quick:s:web": "10.20.0.6"}
    assert svc.allocate_ip(db, 100, "vm") == "10.20.0.7"


def test_upsert_rejects_dns_server_already_allocated(db: Session) -> None:
    svc.upsert_subnet_config(db, **BASE)
    assert svc.allocate_ip(db, 100, "vm") == "10.20.0.3"

    with pytest.raises(ConflictError):
        svc.upsert_subnet_config(db, **BASE, dns_servers="10.20.0.3")


def test_upsert_allows_dns_server_equal_to_platform_ip_twice(db: Session) -> None:
    kwargs = {"platform_ip": "10.20.0.10", "dns_servers": "10.20.0.10"}
    svc.upsert_subnet_config(db, **BASE, **kwargs)
    svc.upsert_subnet_config(db, **BASE, **kwargs)


# ---------------------------------------------------------------- 孤兒預留回收與釋放預留的租約檢查


def test_reclaim_orphan_logs_original_vmid(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    class_id, user_id = uuid.uuid4(), uuid.uuid4()
    row = _stale_row(class_id, user_id)
    db.add(row)
    db.commit()

    with caplog.at_level(
        logging.WARNING, logger="app.services.network.ip_management_service"
    ):
        assert svc._reclaim_stale_class_reservation(db, row) is True

    assert row.vmid is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("bound to VMID=487" in message for message in messages)
    assert not any("bound to VMID=None" in message for message in messages)


def test_reclaim_orphan_is_blocked_by_an_active_lease(db: Session) -> None:
    class_id, user_id = uuid.uuid4(), uuid.uuid4()
    row = _stale_row(class_id, user_id)
    db.add(
        ResourceOperationLease(
            vmid=487,
            operation="template_clone",
            owner="template_clone:test",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    db.add(row)
    db.commit()

    assert svc._reclaim_stale_class_reservation(db, row) is False
    assert row.vmid == 487


def test_release_by_prefix_converts_orphan_bound_row_to_released(db: Session) -> None:
    db.add_all(
        [
            IpAllocation(
                ip_address="10.20.0.11",
                purpose="vm",
                vmid=900,
                reservation_key="quick:s1:web",
            ),
            IpAllocation(
                ip_address="10.20.0.12",
                purpose="quick_practice_reserved",
                reservation_key="quick:s1:db",
            ),
        ]
    )
    db.commit()

    assert svc.release_reservations_by_prefix(db, "quick:s1:") == 2

    orphan = svc.get_allocation_by_ip(db, "10.20.0.11")
    assert orphan is not None
    assert (orphan.purpose, orphan.vmid, orphan.reservation_key) == (
        svc.RELEASED_PURPOSE,
        None,
        None,
    )
    assert svc.get_allocation_by_ip(db, "10.20.0.12") is None


def test_release_by_prefix_keeps_bound_row_while_lease_is_active(
    db: Session,
) -> None:
    db.add(
        IpAllocation(
            ip_address="10.20.0.13",
            purpose="vm",
            vmid=901,
            reservation_key="quick:s2:web",
        )
    )
    db.add(
        ResourceOperationLease(
            vmid=901,
            operation="template_clone",
            owner="template_clone:test",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    db.commit()

    assert svc.release_reservations_by_prefix(db, "quick:s2:") == 0
    assert svc.get_allocation_by_ip(db, "10.20.0.13").vmid == 901


def test_release_class_reservations_converts_orphan_bound_row(db: Session) -> None:
    class_id = uuid.uuid4()
    db.add(
        IpAllocation(
            ip_address="10.20.0.14",
            purpose="lxc",
            vmid=902,
            reservation_key=f"{class_id}:web:{uuid.uuid4()}",
            teaching_class_id=class_id,
        )
    )
    db.commit()

    assert svc.release_class_reservations(db, class_id) == 1
    row = svc.get_allocation_by_ip(db, "10.20.0.14")
    assert (row.purpose, row.vmid, row.teaching_class_id) == (
        svc.RELEASED_PURPOSE,
        None,
        None,
    )
