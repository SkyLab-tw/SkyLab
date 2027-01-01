"""vmreqpw03：已結束申請單上暫存的登入密碼要清掉，未結束的一律留著。

終態是 rejected、cancelled、expired，兩欄清成 NULL，和執行期
``repositories/vm_request.py`` 的 ``_drop_password_material`` 一致。
pending 與 approved（建置中、failed 後還可重試）都不清；migration
可以重跑，已清過的列第二次不會再被動到；downgrade 是單向清理，
清掉的密碼還原不了。
"""

from __future__ import annotations

import logging
from io import StringIO

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import vmreqpw03_clear_closed_passwords as migration

_SECRET = "encrypted-secret-value"
_HASH = "$6$stored-hash-value"


def _make_connection() -> sa.Connection:
    engine = sa.create_engine("sqlite://")
    connection = engine.connect()
    connection.exec_driver_sql(
        "CREATE TABLE vm_requests ("
        "id INTEGER PRIMARY KEY, status TEXT, password TEXT, password_hash TEXT)"
    )
    connection.commit()
    return connection


def _insert(
    connection: sa.Connection, row_id: int, status: str, *, password, password_hash
) -> None:
    connection.exec_driver_sql(
        "INSERT INTO vm_requests (id, status, password, password_hash) "
        "VALUES (:id, :status, :password, :password_hash)",
        {
            "id": row_id,
            "status": status,
            "password": password,
            "password_hash": password_hash,
        },
    )
    connection.commit()


def _run_upgrade(monkeypatch: pytest.MonkeyPatch, connection: sa.Connection) -> None:
    monkeypatch.setattr(
        migration, "op", Operations(MigrationContext.configure(connection))
    )
    migration.upgrade()


def _rows(connection: sa.Connection) -> dict[int, tuple[str, object, object]]:
    return {
        row[0]: (row[1], row[2], row[3])
        for row in connection.exec_driver_sql(
            "SELECT id, status, password, password_hash FROM vm_requests ORDER BY id"
        )
    }


def _seed_closed_and_open(monkeypatch: pytest.MonkeyPatch) -> sa.Connection:
    connection = _make_connection()
    # 終態：三種都要清，含只剩其中一欄有值的列
    _insert(connection, 1, "rejected", password=_SECRET, password_hash=_HASH)
    _insert(connection, 2, "cancelled", password=_SECRET, password_hash=None)
    _insert(connection, 3, "expired", password=None, password_hash=_HASH)
    _insert(connection, 4, "rejected", password=None, password_hash=None)
    # 未結束：密碼一律留著
    _insert(connection, 5, "pending", password=_SECRET, password_hash=_HASH)
    _insert(connection, 6, "approved", password=_SECRET, password_hash=_HASH)
    return connection


def test_revision_and_down_revision() -> None:
    assert migration.revision == "vmreqpw03"
    assert migration.down_revision == "tjrec02"


def test_upgrade_clears_passwords_only_from_closed_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _seed_closed_and_open(monkeypatch)
    try:
        _run_upgrade(monkeypatch, connection)
        assert _rows(connection) == {
            1: ("rejected", None, None),
            2: ("cancelled", None, None),
            3: ("expired", None, None),
            4: ("rejected", None, None),
            5: ("pending", _SECRET, _HASH),
            6: ("approved", _SECRET, _HASH),
        }
    finally:
        connection.close()


def test_upgrade_logs_only_the_count(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    connection = _seed_closed_and_open(monkeypatch)
    try:
        with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
            _run_upgrade(monkeypatch, connection)
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "3" in message and "closed vm_requests" in message for message in messages
        )
        assert not any(_SECRET in message or _HASH in message for message in messages)
    finally:
        connection.close()


def test_upgrade_is_idempotent(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    connection = _seed_closed_and_open(monkeypatch)
    try:
        _run_upgrade(monkeypatch, connection)
        before = _rows(connection)
        with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
            _run_upgrade(monkeypatch, connection)
        assert _rows(connection) == before
        assert any(
            "0" in record.getMessage() and "closed vm_requests" in record.getMessage()
            for record in caplog.records
        )
    finally:
        connection.close()


def test_downgrade_does_not_restore_cleared_passwords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _seed_closed_and_open(monkeypatch)
    try:
        _run_upgrade(monkeypatch, connection)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.downgrade()
        assert _rows(connection)[1] == ("rejected", None, None)
        assert _rows(connection)[5] == ("pending", _SECRET, _HASH)
    finally:
        connection.close()


def test_update_casts_status_to_text_before_comparing_it() -> None:
    """PostgreSQL 上 status 是列舉型別，比對前必須先轉成文字。

    SQLite 沒有列舉型別，執行測試測不到型別不合；用 psycopg 方言編譯
    UPDATE，確認比對左邊是轉型後的狀態，而不是直接拿字串和列舉比。
    """
    from sqlalchemy.dialects.postgresql import psycopg

    compiled = str(
        migration._clear_closed_passwords_statement().compile(
            dialect=psycopg.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "CAST(vm_requests.status AS VARCHAR)" in compiled
    assert "vm_requests.status IN" not in compiled
    assert "SET password=NULL, password_hash=NULL" in compiled
    assert "'rejected', 'cancelled', 'expired'" in compiled


def test_upgrade_offline_sql_clears_only_closed_requests(monkeypatch) -> None:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    monkeypatch.setattr(migration, "op", Operations(context))
    migration.upgrade()
    sql = output.getvalue()
    assert "SET password = NULL, password_hash = NULL" in sql
    assert "'rejected', 'cancelled', 'expired'" in sql
    assert "password IS NOT NULL OR password_hash IS NOT NULL" in sql
