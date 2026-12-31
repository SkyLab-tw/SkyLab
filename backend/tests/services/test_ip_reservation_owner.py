"""預留的 IP 釋放時要不要還原成預留：主人（班級、快速練習）已經放掉預留就不還原。

主人放掉預留時只刪得掉還沒綁到機器的。綁著機器的要等機器的 IP 釋放才處理，而建機
失敗的機器要等租約對帳確認它不在 PVE 上，可能晚十幾分鐘以上。那時再還原，就留下
一筆沒有人會刪的預留：IP 少一個，管理員也改不了網段。

SQLite 沒有列鎖，兩邊同時發生時誰等誰這裡測不到。測得到的是每一邊送出語句的先後，
以及在 PostgreSQL 上取的是哪一種鎖。
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import (
    IpAllocation,
    QuickPracticeSession,
    SubnetConfig,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
)
from app.services import quick_practice
from app.services.network import ip_management_service as svc
from app.services.teaching import class_capacity_service, class_provision_service

VMID = 731
IP = "10.0.0.37"

# 班級握著預留的狀態：送出之後一路到可以上課。planning 只有鎖定中（剛送出）才算
HOLDING_CLASS_STATES = [
    (TeachingClassStatus.planning, True),
    *(
        (status, locked)
        for status in (
            TeachingClassStatus.pending_review,
            TeachingClassStatus.provisioning,
            TeachingClassStatus.partial_failed,
            TeachingClassStatus.active,
        )
        for locked in (True, False)
    ),
]


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    # 釋放 IP 會順手清掉這個位址的 SSH 主機金鑰，和這裡要看的事無關
    monkeypatch.setattr(svc, "_forget_ssh_host_key", lambda _ip: None)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _practice(db: Session) -> QuickPracticeSession:
    practice = QuickPracticeSession(
        user_id=uuid.uuid4(),
        environment_version_id=uuid.uuid4(),
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        status="partial_failed",
    )
    db.add(practice)
    db.commit()
    return practice


def _class(
    db: Session, status: TeachingClassStatus, *, locked: bool = True
) -> TeachingClass:
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="網路實習",
        code="NET101",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2027, 1, 15),
        status=status,
        course_version_id=uuid.uuid4(),
        locked_at=datetime.now(UTC) if locked else None,
    )
    db.add(item)
    db.commit()
    return item


def _bind_reservation(
    db: Session, key: str, *, teaching_class_id: uuid.UUID | None = None
) -> None:
    """已經綁到機器的預留，和 ``allocate_ip(reservation_key=...)`` 寫出來的一樣。"""
    db.add(
        IpAllocation(
            ip_address=IP,
            purpose="vm",
            vmid=VMID,
            reservation_key=key,
            teaching_class_id=teaching_class_id,
            description=f"VMID {VMID}（課程預留）",
        )
    )
    db.commit()


def _unused_reservation(
    db: Session, key: str, *, teaching_class_id: uuid.UUID | None = None
) -> None:
    """還沒有機器用到的預留，和 ``reserve_ips`` 寫出來的一樣。"""
    db.add(
        IpAllocation(
            ip_address="10.0.0.38",
            purpose="class_reserved"
            if teaching_class_id
            else "quick_practice_reserved",
            reservation_key=key,
            teaching_class_id=teaching_class_id,
        )
    )
    db.commit()


def _only_row(db: Session) -> IpAllocation:
    return db.exec(select(IpAllocation)).one()


def _release_after_the_machine_is_gone(db: Session) -> None:
    assert svc.release_ip(db, VMID, restore_reservation=True) == IP
    db.commit()


def _assert_given_back_to_the_pool(db: Session) -> None:
    row = _only_row(db)
    assert (row.purpose, row.vmid, row.reservation_key, row.teaching_class_id) == (
        svc.RELEASED_PURPOSE,
        None,
        None,
        None,
    )
    # 沒有留下會擋住修改網段的預留
    assert svc._reservation_holders(db) == []


@contextmanager
def _recorded_sql(db: Session) -> Iterator[list[str]]:
    """這段期間送到資料庫的語句，依先後排列。"""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        seen.append(" ".join(statement.split()))

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _position(statements: list[str], pattern: str) -> int:
    """第一句符合 ``pattern`` 的語句排第幾；沒有就讓測試失敗。"""
    for index, statement in enumerate(statements):
        if re.search(pattern, statement):
            return index
    raise AssertionError(f"沒有符合 {pattern!r} 的語句: {statements}")


# 只鎖不讀別的欄位，和 session.get／refresh 送出的整列查詢分得開
_CLASS_ROW_LOCK = (
    r"^SELECT teaching_classes\.id FROM teaching_classes "
    r"WHERE teaching_classes\.id = \?$"
)


@contextmanager
def _statements_as_postgresql(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """這段期間經 ``Session.exec`` 送出的語句，改用 PostgreSQL 的寫法呈現。

    SQLite 不支援 FOR UPDATE，實際送出的語句裡看不到用了哪一種鎖。
    """
    seen: list[str] = []
    real_exec = Session.exec

    def spy(self: Session, statement, *args, **kwargs):
        compiled = statement.compile(dialect=postgresql.dialect())
        seen.append(" ".join(str(compiled).split()))
        return real_exec(self, statement, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "exec", spy)
        yield seen


# ─── 快速練習 ──────────────────────────────────────────────────────────────


def test_reservation_is_not_restored_once_its_practice_was_reclaimed(
    db: Session,
) -> None:
    practice = _practice(db)
    _bind_reservation(db, quick_practice._ip_reservation_key(practice.id, "web"))

    # 練習回收時，綁著 VMID 但沒有資源列、租約也沒擋著的孤兒預留直接轉成
    # 已釋放的保留列，不再等機器 IP 釋放時才處理
    quick_practice._mark_reclaimed(db, practice)
    db.commit()
    _assert_given_back_to_the_pool(db)

    # 之後機器 IP 釋放時找不到這筆列，維持已釋放狀態
    assert svc.release_ip(db, VMID, restore_reservation=True) is None
    _assert_given_back_to_the_pool(db)


def test_reservation_is_restored_while_its_practice_is_still_open(
    db: Session,
) -> None:
    practice = _practice(db)
    key = quick_practice._ip_reservation_key(practice.id, "web")
    _bind_reservation(db, key)

    _release_after_the_machine_is_gone(db)

    row = _only_row(db)
    assert (row.purpose, row.vmid, row.reservation_key) == (
        "quick_practice_reserved",
        None,
        key,
    )

    # 還原回去的預留，練習回收時刪得到
    quick_practice._mark_reclaimed(db, practice)
    db.commit()
    assert db.exec(select(IpAllocation)).all() == []
    assert practice.reclaimed_at is not None


def test_practice_is_marked_reclaimed_before_its_reservations_are_deleted(
    db: Session,
) -> None:
    """先寫下已回收（這一列從此鎖著）才刪預留，釋放 IP 的那一邊才分得出先後。"""
    practice = _practice(db)
    _unused_reservation(db, quick_practice._ip_reservation_key(practice.id, "web"))

    with _recorded_sql(db) as statements:
        quick_practice._mark_reclaimed(db, practice)
        db.commit()

    assert _position(statements, r"^UPDATE quick_practice_sessions ") < _position(
        statements, r"\bip_allocation\b"
    )
    assert db.exec(select(IpAllocation)).all() == []


def test_reservation_of_a_practice_that_no_longer_exists_is_not_restored(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """練習那一列不在了：沒有人會再用、也沒有人會再刪這筆預留。"""
    _bind_reservation(db, quick_practice._ip_reservation_key(uuid.uuid4(), "web"))

    with caplog.at_level(logging.ERROR, logger=svc.logger.name):
        _release_after_the_machine_is_gone(db)

    _assert_given_back_to_the_pool(db)
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert IP in caplog.text


@pytest.mark.parametrize("key", ["quick:not-a-uuid:web", "legacy-key"])
def test_reservation_whose_owner_cannot_be_told_is_restored_and_reported(
    db: Session, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    """預留鍵看不出主人是誰時無從判斷，照舊還原，但要留下紀錄。"""
    _bind_reservation(db, key)

    with caplog.at_level(logging.ERROR, logger=svc.logger.name):
        _release_after_the_machine_is_gone(db)

    row = _only_row(db)
    assert (row.purpose, row.vmid, row.reservation_key) == (
        "quick_practice_reserved",
        None,
        key,
    )
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert key in caplog.text


# ─── 班級 ──────────────────────────────────────────────────────────────────


def test_reservation_is_not_restored_once_its_class_was_archived(
    db: Session,
) -> None:
    item = _class(db, TeachingClassStatus.archived)
    _bind_reservation(db, f"{item.id}:web:{uuid.uuid4()}", teaching_class_id=item.id)

    _release_after_the_machine_is_gone(db)

    _assert_given_back_to_the_pool(db)


def test_reservation_is_not_restored_once_its_class_went_back_to_planning(
    db: Session,
) -> None:
    """退回規劃中的班級已經放掉容量與 IP，重新送出時才會再保留。"""
    item = _class(db, TeachingClassStatus.planning, locked=False)
    _bind_reservation(db, f"{item.id}:web:{uuid.uuid4()}", teaching_class_id=item.id)

    _release_after_the_machine_is_gone(db)

    _assert_given_back_to_the_pool(db)


@pytest.mark.parametrize(("status", "locked"), HOLDING_CLASS_STATES)
def test_reservation_is_restored_while_its_class_holds_its_reservations(
    db: Session, status: TeachingClassStatus, locked: bool
) -> None:
    item = _class(db, status, locked=locked)
    key = f"{item.id}:web:{uuid.uuid4()}"
    _bind_reservation(db, key, teaching_class_id=item.id)

    _release_after_the_machine_is_gone(db)

    row = _only_row(db)
    assert (row.purpose, row.vmid, row.reservation_key, row.teaching_class_id) == (
        "class_reserved",
        None,
        key,
        item.id,
    )


def test_reservation_of_a_class_that_no_longer_exists_is_not_restored(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """正式環境有外鍵擋著不會出現；出現了也不能留下沒人管的預留。"""
    class_id = uuid.uuid4()
    _bind_reservation(db, f"{class_id}:web:{uuid.uuid4()}", teaching_class_id=class_id)

    with caplog.at_level(logging.ERROR, logger=svc.logger.name):
        _release_after_the_machine_is_gone(db)

    _assert_given_back_to_the_pool(db)
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert str(class_id) in caplog.text


def test_resetting_a_failed_class_gives_up_the_ip_its_leftover_machine_still_holds(
    db: Session,
) -> None:
    """整班建機失敗後老師重設班級，那時半成品的 IP 還沒放；之後放的時候不能還原。"""
    item = _class(db, TeachingClassStatus.partial_failed)
    _bind_reservation(db, f"{item.id}:web:{uuid.uuid4()}", teaching_class_id=item.id)
    _unused_reservation(db, f"{item.id}:db:{uuid.uuid4()}", teaching_class_id=item.id)

    class_provision_service.reset_failed_class(db, item=item)

    db.refresh(item)
    assert (item.status, item.locked_at) == (TeachingClassStatus.planning, None)
    # 重設時沒綁機器的那一筆刪除；綁著 VMID 但沒有資源列、租約也沒擋著的
    # 孤兒預留一併轉成已釋放的保留列
    _assert_given_back_to_the_pool(db)

    # 之後機器 IP 釋放時找不到這筆列，維持已釋放狀態
    assert svc.release_ip(db, VMID, restore_reservation=True) is None
    _assert_given_back_to_the_pool(db)


def test_class_row_is_locked_before_its_reservations_are_released(db: Session) -> None:
    """封存、退回規劃中、送出失敗的復原都經過這裡放掉預留。"""
    item = _class(db, TeachingClassStatus.partial_failed)
    _unused_reservation(db, f"{item.id}:web:{uuid.uuid4()}", teaching_class_id=item.id)

    with _recorded_sql(db) as statements:
        class_capacity_service.release(db, class_id=item.id)
        db.commit()

    assert _position(statements, _CLASS_ROW_LOCK) < _position(
        statements, r"\bip_allocation\b"
    )
    assert db.exec(select(IpAllocation)).all() == []


def test_class_row_is_locked_before_its_reservations_are_made(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重新送出的班級會沿用還綁著半成品的預留，所以要先鎖再讀有哪些預留。"""
    item = _class(db, TeachingClassStatus.planning, locked=False)
    db.add(
        SubnetConfig(
            cidr="10.0.0.0/24",
            gateway="10.0.0.1",
            bridge_name="vmbr1",
            gateway_vm_ip="10.0.0.2",
        )
    )
    db.commit()
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=1024,
        disk_gb=8,
    )
    student = TeachingClassStudent(class_id=item.id, user_id=uuid.uuid4())
    monkeypatch.setattr(
        class_capacity_service,
        "_check_cluster_capacity",
        lambda _session, *, nodes, student_ids, **_kwargs: (
            {"pve1": {"cpu_cores": 1, "memory_bytes": 1, "disk_bytes": 1}},
            {nodes[0].id: {student_ids[0]: "pve1"}},
        ),
    )

    with _recorded_sql(db) as statements:
        class_capacity_service.reserve(
            db,
            class_id=item.id,
            course_version_id=item.course_version_id,
            nodes=[node],
            students=[student],
        )
        db.commit()

    assert _position(statements, _CLASS_ROW_LOCK) < _position(
        statements, r"\bip_allocation\b"
    )
    row = _only_row(db)
    assert (row.purpose, row.reservation_key, row.teaching_class_id) == (
        "class_reserved",
        f"{item.id}:web:{student.user_id}",
        item.id,
    )


# ─── 在 PostgreSQL 上取的鎖 ───────────────────────────────────────────────


def _owner_locks(statements: list[str], table: str) -> list[str]:
    return [
        statement
        for statement in statements
        if f"FROM {table} " in statement and " FOR " in statement
    ]


def test_owner_row_of_a_class_is_locked_without_blocking_foreign_key_writes(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``FOR NO KEY UPDATE``：建機 worker 寫入指向這個班級的資源列時不必等。"""
    item = _class(db, TeachingClassStatus.active)
    _bind_reservation(db, f"{item.id}:web:{uuid.uuid4()}", teaching_class_id=item.id)

    with _statements_as_postgresql(monkeypatch) as statements:
        _release_after_the_machine_is_gone(db)
        class_capacity_service.release(db, class_id=item.id)

    locks = _owner_locks(statements, "teaching_classes")
    # 釋放 IP 時一次、放掉班級預留時一次
    assert len(locks) == 2
    assert all(lock.endswith(" FOR NO KEY UPDATE") for lock in locks)


def test_owner_row_of_a_practice_is_locked_without_blocking_foreign_key_writes(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    practice = _practice(db)
    _bind_reservation(db, quick_practice._ip_reservation_key(practice.id, "web"))

    with _statements_as_postgresql(monkeypatch) as statements:
        _release_after_the_machine_is_gone(db)

    locks = _owner_locks(statements, "quick_practice_sessions")
    assert len(locks) == 1
    assert locks[0].endswith(" FOR NO KEY UPDATE")
