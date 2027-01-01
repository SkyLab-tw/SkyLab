"""envdraft01: ``course_environments.draft_request_id`` 的升／降版。

用 SQLite 記憶體資料庫實際執行升／降版檢查欄位與部分唯一索引的行為，
不需要 PostgreSQL；真正的資料庫升版由部署流程驗證。
"""

import uuid

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import envdraft01_draft_request_id as migration


def _setup(monkeypatch, connection):
    monkeypatch.setattr(
        migration, "op", Operations(MigrationContext.configure(connection))
    )


def _create_table(connection) -> None:
    connection.exec_driver_sql(
        "CREATE TABLE course_environments ("
        "id CHAR(32) PRIMARY KEY, "
        "owner_id CHAR(32) NOT NULL, "
        "name VARCHAR(255) NOT NULL, "
        "trashed_at TIMESTAMP WITH TIME ZONE)"
    )
    connection.exec_driver_sql(
        "INSERT INTO course_environments VALUES "
        f"('{uuid.uuid4().hex}', '{uuid.uuid4().hex}', 'legacy', NULL)"
    )


def _columns(connection) -> list[str]:
    return [
        column["name"]
        for column in sa.inspect(connection).get_columns("course_environments")
    ]


def _indexes(connection) -> list[dict]:
    return sa.inspect(connection).get_indexes("course_environments")


def test_revision_chain() -> None:
    assert migration.revision == "envdraft01"
    assert migration.down_revision == "specrestart01"


def test_upgrade_adds_nullable_column_and_partial_unique_index(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _create_table(connection)
        _setup(monkeypatch, connection)
        migration.upgrade()
        assert "draft_request_id" in _columns(connection)
        indexes = [index for index in _indexes(connection) if index["unique"]]
        assert len(indexes) == 1
        assert indexes[0]["name"] == migration._INDEX
        assert indexes[0]["column_names"] == ["owner_id", "draft_request_id"]
        # 既有列是 NULL，不受唯一約束影響
        assert (
            connection.exec_driver_sql(
                "SELECT draft_request_id FROM course_environments"
            ).scalar()
            is None
        )
        # 多筆 NULL 也能共存
        connection.exec_driver_sql(
            "INSERT INTO course_environments VALUES "
            f"('{uuid.uuid4().hex}', '{uuid.uuid4().hex}', 'another', NULL, NULL)"
        )
    engine.dispose()


def test_unique_index_only_covers_live_rows(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    owner_id = uuid.uuid4().hex
    request_id = uuid.uuid4().hex
    with engine.begin() as connection:
        _create_table(connection)
        _setup(monkeypatch, connection)
        migration.upgrade()
        connection.exec_driver_sql(
            "INSERT INTO course_environments VALUES "
            f"('{uuid.uuid4().hex}', '{owner_id}', 'live', NULL, '{request_id}')"
        )
        with pytest.raises(sa.exc.IntegrityError):
            connection.exec_driver_sql(
                "INSERT INTO course_environments VALUES "
                f"('{uuid.uuid4().hex}', '{owner_id}', 'duplicate', NULL, "
                f"'{request_id}')"
            )
        # 同一識別碼但已進回收桶的列不佔用：建立新的不會撞約束
        connection.exec_driver_sql(
            "INSERT INTO course_environments VALUES "
            f"('{uuid.uuid4().hex}', '{owner_id}', 'trashed', "
            f"'2026-12-31 00:00:00+00:00', '{request_id}')"
        )
    engine.dispose()


def test_upgrade_and_downgrade_are_idempotent(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _create_table(connection)
        _setup(monkeypatch, connection)
        migration.upgrade()
        migration.upgrade()
        assert "draft_request_id" in _columns(connection)
        assert len([index for index in _indexes(connection) if index["unique"]]) == 1
        migration.downgrade()
        assert "draft_request_id" not in _columns(connection)
        assert not any(
            index["name"] == migration._INDEX for index in _indexes(connection)
        )
        migration.downgrade()
        assert "draft_request_id" not in _columns(connection)
    engine.dispose()
