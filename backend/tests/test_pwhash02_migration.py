"""pwhash02：舊克隆機器的自訂密碼轉成雜湊，平台代發的密碼仍要看得到。"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import pwhash02_clone_password_hash as migration
from app.core.security import encrypt_value
from app.utils.login_password import generate_login_password, is_login_password_hash
from app.utils.sha512_crypt import sha512_crypt

TYPED = "my-Passw0rd!"
# 剛好符合代發格式的自訂密碼：只有任務紀錄能證明它是使用者自己填的
LOOKS_GENERATED = "Campus2Shark"


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch):
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE resources (vmid INTEGER PRIMARY KEY, request_id CHAR(32), "
            "batch_job_id CHAR(32), teaching_class_id CHAR(32), template_id INTEGER, "
            "login_password_encrypted TEXT, login_password_pending_encrypted TEXT, "
            "login_password_hash TEXT, login_password_pending_hash TEXT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE task_records (id CHAR(32) PRIMARY KEY, task_type TEXT, "
            "status TEXT, resource_vmid INTEGER, payload JSON NOT NULL)"
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(conn))
        )
        yield conn
    engine.dispose()


def _machine(connection: sa.Connection, vmid: int, **values: Any) -> None:
    row = {"vmid": vmid, "template_id": 9000, **values}
    connection.exec_driver_sql(
        f"INSERT INTO resources ({', '.join(row)}) "
        f"VALUES ({', '.join('?' for _ in row)})",
        tuple(row.values()),
    )


def _task(
    connection: sa.Connection,
    vmid: int | None,
    payload: dict[str, Any],
    *,
    status: str = "succeeded",
    task_type: str = "template.clone",
) -> str:
    task_id = uuid.uuid4().hex
    connection.exec_driver_sql(
        "INSERT INTO task_records VALUES (?, ?, ?, ?, ?)",
        (task_id, task_type, status, vmid, json.dumps(payload)),
    )
    return task_id


def _passwords(connection: sa.Connection, vmid: int) -> sa.Row[Any]:
    return connection.exec_driver_sql(
        "SELECT login_password_encrypted AS applied, "
        "login_password_pending_encrypted AS pending, "
        "login_password_hash AS applied_hash, "
        "login_password_pending_hash AS pending_hash "
        "FROM resources WHERE vmid = ?",
        (vmid,),
    ).one()


def _payload(connection: sa.Connection, task_id: str) -> dict[str, Any]:
    return json.loads(
        connection.exec_driver_sql(
            "SELECT payload FROM task_records WHERE id = ?", (task_id,)
        ).scalar_one()
    )


def _is_hash_of(password: str, hashed: str) -> bool:
    salt = hashed.split("$")[2]
    return is_login_password_hash(hashed) and sha512_crypt(password, salt) == hashed


def test_typed_passwords_become_hashes(connection: sa.Connection) -> None:
    # 克隆後重設成自訂密碼：任務紀錄沒有這組密碼，只能靠格式分辨
    _machine(connection, 101, login_password_encrypted=encrypt_value(TYPED))
    _machine(connection, 102, login_password_pending_encrypted=encrypt_value(TYPED))

    migration.upgrade()

    applied = _passwords(connection, 101)
    assert _is_hash_of(TYPED, applied.applied_hash)
    assert (applied.applied, applied.pending, applied.pending_hash) == (None,) * 3
    pending = _passwords(connection, 102)
    assert _is_hash_of(TYPED, pending.pending_hash)
    assert (pending.applied, pending.pending, pending.applied_hash) == (None,) * 3


def test_clone_task_proves_a_password_was_typed(connection: sa.Connection) -> None:
    for vmid in (101, 102):
        _machine(
            connection, vmid, login_password_encrypted=encrypt_value(LOOKS_GENERATED)
        )
    _task(connection, 101, {"login_password_enc": encrypt_value(LOOKS_GENERATED)})

    migration.upgrade()

    assert _is_hash_of(LOOKS_GENERATED, _passwords(connection, 101).applied_hash)
    assert _passwords(connection, 101).applied is None
    assert _passwords(connection, 102).applied is not None


def test_generated_passwords_stay_visible(connection: sa.Connection) -> None:
    stored = {
        vmid: encrypt_value(generate_login_password()) for vmid in range(101, 121)
    }
    for vmid, encrypted in stored.items():
        _machine(connection, vmid, login_password_encrypted=encrypted)
        _task(connection, vmid, {"login_password_enc": None})

    migration.upgrade()

    for vmid, encrypted in stored.items():
        row = _passwords(connection, vmid)
        assert (row.applied, row.applied_hash) == (encrypted, None)


@pytest.mark.parametrize(
    "owner",
    [
        {"request_id": uuid.uuid4().hex},
        {"batch_job_id": uuid.uuid4().hex},
        {"teaching_class_id": uuid.uuid4().hex},
        {"template_id": None},
    ],
)
def test_machines_that_are_not_personal_clones_are_skipped(
    connection: sa.Connection, owner: dict[str, Any]
) -> None:
    # 老師替全班設的密碼要讓學生看得到；申請單的機器 pwhash01 已經處理過
    encrypted = encrypt_value(TYPED)
    _machine(connection, 101, login_password_encrypted=encrypted, **owner)
    migration.upgrade()
    assert _passwords(connection, 101).applied == encrypted


def test_undecryptable_password_is_left_alone(
    connection: sa.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    _machine(connection, 101, login_password_encrypted="not-a-token")
    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
        migration.upgrade()
    assert _passwords(connection, 101).applied == "not-a-token"
    assert any("101" in record.getMessage() for record in caplog.records)


def test_only_finished_clone_payloads_are_scrubbed(connection: sa.Connection) -> None:
    secret = {"login_password_enc": encrypt_value(TYPED), "hostname": "web"}
    done = _task(connection, 101, secret)
    failed = _task(connection, None, secret, status="failed")
    queued = _task(connection, None, secret, status="queued")
    other = _task(connection, 101, secret, task_type="resource.reset")

    migration.upgrade()

    assert _payload(connection, done) == {
        "login_password_enc": None,
        "login_password_hash": None,
        "hostname": "web",
    }
    # 失敗的任務重送時要用同一組密碼，排隊中的還沒用到
    for task_id in (failed, queued, other):
        assert _payload(connection, task_id) == secret


def test_upgrade_can_run_again_and_never_logs_passwords(
    connection: sa.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    _machine(connection, 101, login_password_encrypted=encrypt_value(TYPED))
    _task(connection, 101, {"login_password_enc": encrypt_value(TYPED)})
    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        migration.upgrade()
        first = _passwords(connection, 101)
        migration.upgrade()
    assert _passwords(connection, 101) == first
    assert caplog.records
    assert TYPED not in caplog.text
    assert str(first.applied_hash) not in caplog.text
