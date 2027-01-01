"""上網線已刪掉的機器，出站預設要真的是擋下（見 ``removed_uplink``）。"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import db as core_db
from app.models import AuditAction, AuditLog, Resource
from app.schemas.firewall import PortSpec
from app.services.network import firewall_service, removed_uplink

CREATED = datetime(2026, 11, 1, tzinfo=UTC)
WEB = [PortSpec(port=443, protocol="tcp")]


class _Pve:
    """每台機器一份規則表與選項；``broken`` 裡的機器一律讀不到。"""

    def __init__(self) -> None:
        self.rules: dict[int, list[dict]] = {}
        self.options: dict[int, dict] = {}
        self.broken: set[int] = set()

    def api(self, _node: str, vmid: int, _resource_type: str) -> SimpleNamespace:
        def read(table):
            if vmid in self.broken:
                raise RuntimeError("pve down")
            return table[vmid]

        return SimpleNamespace(
            rules=SimpleNamespace(get=lambda: read(self.rules)),
            options=SimpleNamespace(
                get=lambda: read(self.options),
                put=lambda **values: self.options[vmid].update(values),
            ),
        )


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(core_db, "engine", engine)
    monkeypatch.setattr(removed_uplink._Schedule, "next_check_at", 0.0)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def pve(monkeypatch) -> _Pve:
    fake = _Pve()
    monkeypatch.setattr(firewall_service, "_firewall_api", fake.api)
    monkeypatch.setattr(
        removed_uplink.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: {vmid: {"node": "pve1", "type": "qemu"} for vmid in fake.rules},
    )
    return fake


def _machine(
    db: Session,
    pve: _Pve,
    vmid: int,
    *,
    rules: list[str] | None = None,
    options: dict | None = None,
) -> None:
    db.add(
        Resource(
            vmid=vmid,
            user_id=uuid.uuid4(),
            environment_type="custom",
            created_at=CREATED,
        )
    )
    db.commit()
    pve.rules[vmid] = [
        {"pos": pos, "type": "out", "action": "ACCEPT", "comment": comment}
        for pos, comment in enumerate(rules or [])
    ]
    pve.options[vmid] = {"enable": 1, "policy_out": "ACCEPT"} if options is None else options


def _log(
    db: Session,
    vmid: int,
    *,
    deleted: bool,
    ports: list[PortSpec] | None = None,
    target: int | None = None,
    days: int = 1,
) -> None:
    prefix = removed_uplink.DELETED_PREFIX if deleted else removed_uplink.CREATED_PREFIX
    action = (
        AuditAction.firewall_connection_delete
        if deleted
        else AuditAction.firewall_connection_create
    )
    db.add(
        AuditLog(
            vmid=vmid,
            action=action.value,
            details=prefix
            + removed_uplink.describe_connection(vmid, target, ports)
            + ("" if deleted else " dir=one_way"),
            created_at=CREATED + timedelta(days=days),
        )
    )
    db.commit()


def test_machine_whose_line_was_deleted_is_blocked(db, pve) -> None:
    _machine(db, pve, 101)
    _log(db, 101, deleted=True)

    assert removed_uplink.enforce_removed_uplinks() == 1

    assert pve.options[101]["policy_out"] == "DROP"
    entry = db.exec(
        select(AuditLog).where(AuditLog.action == AuditAction.firewall_rule_update.value)
    ).one()
    assert entry.vmid == 101 and entry.user_id is None


def test_unset_outbound_policy_counts_as_allowed(db, pve) -> None:
    _machine(db, pve, 101, options={"enable": 1})
    _log(db, 101, deleted=True)

    assert removed_uplink.enforce_removed_uplinks() == 1


def test_details_written_before_this_change_are_recognised(db, pve) -> None:
    """2026 年起的舊紀錄就是這個格式，改了就找不到那些機器。"""
    _machine(db, pve, 101)
    db.add(
        AuditLog(
            vmid=101,
            action="firewall_connection_delete",
            details="Deleted firewall connection: src=101 → dst=None ports=None",
            created_at=CREATED + timedelta(days=1),
        )
    )
    db.commit()

    assert removed_uplink.removed_vmids(db) == {101}


def test_machine_without_a_deletion_record_keeps_its_internet(db, pve) -> None:
    """沒有這條規則、也沒有人刪過：自行匯入或很早以前建的機器，不能無故斷網。"""
    _machine(db, pve, 101)

    assert removed_uplink.enforce_removed_uplinks() == 0
    assert pve.options[101]["policy_out"] == "ACCEPT"


@pytest.mark.parametrize(
    "history",
    [
        pytest.param([{"deleted": True}, {"deleted": False, "ports": []}], id="recreated"),
        pytest.param([{"deleted": True, "ports": WEB}], id="only-some-ports"),
        pytest.param([{"deleted": True, "target": 202}], id="line-to-another-machine"),
        pytest.param([{"deleted": True, "days": -5}], id="previous-machine-same-vmid"),
    ],
)
def test_history_that_does_not_mean_offline(db, pve, history) -> None:
    _machine(db, pve, 101)
    for day, entry in enumerate(history, start=1):
        _log(db, 101, **{"days": day, **entry})

    assert removed_uplink.removed_vmids(db) == set()


@pytest.mark.parametrize("comment", ["SkyLab:gateway:default", "SkyLab:101->gateway:443/tcp"])
def test_existing_uplink_rule_wins_over_the_record(db, pve, comment) -> None:
    _machine(db, pve, 101, rules=[comment])
    _log(db, 101, deleted=True)

    assert removed_uplink.enforce_removed_uplinks() == 0
    assert pve.options[101]["policy_out"] == "ACCEPT"


def test_unreadable_machine_does_not_stop_the_others(db, pve, caplog) -> None:
    for vmid in (101, 102):
        _machine(db, pve, vmid)
        _log(db, vmid, deleted=True)
    pve.broken.add(101)

    assert removed_uplink.enforce_removed_uplinks() == 1
    assert pve.options[102]["policy_out"] == "DROP"
    assert "VM 101" in caplog.text


def test_checks_are_spaced_out(db, pve) -> None:
    assert removed_uplink.enforce_removed_uplinks() == 0
    _machine(db, pve, 101)
    _log(db, 101, deleted=True)
    assert removed_uplink.enforce_removed_uplinks() == 0


def test_restored_machine_is_blocked_again_at_once(db, pve) -> None:
    """還原把出站預設換回備份當時的允許；不受排程間隔影響。"""
    _machine(db, pve, 101)
    _log(db, 101, deleted=True)
    _machine(db, pve, 102)

    assert removed_uplink.ensure_restored_machine("pve1", 101, "qemu") is True
    assert removed_uplink.ensure_restored_machine("pve1", 102, "qemu") is True

    assert pve.options[101]["policy_out"] == "DROP"
    assert pve.options[102]["policy_out"] == "ACCEPT"


def test_restored_machine_that_cannot_be_checked_is_reported(db, pve) -> None:
    _machine(db, pve, 101)
    _log(db, 101, deleted=True)
    pve.broken.add(101)

    assert removed_uplink.ensure_restored_machine("pve1", 101, "qemu") is False
