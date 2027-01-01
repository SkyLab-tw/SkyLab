"""PostgreSQL regression tests for the GPU spec-change migration."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlmodel import Session

from app.core.db import engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
BEFORE = "aiq03_ai_unlimited_quota"
GPU_REVISION = "gpuchg01_spec_change_gpu"
SPEC_TABLE = "spec_change_requests"
GPU_TABLE = "spec_change_request_gpus"
REQUEST_INDEX = "ix_spec_change_request_gpus_request_id"


@pytest.fixture
def scratch_engine(db: Session) -> Generator[sa.Engine, None, None]:
    """Create an isolated database for the real Alembic migration commands."""
    del db
    name = f"gpu_mig_{uuid.uuid4().hex[:12]}"
    admin = sa.create_engine(
        engine.url.set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    scratch = sa.create_engine(engine.url.set(database=name))
    try:
        yield scratch
    finally:
        scratch.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def _alembic(database: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env={**os.environ, "POSTGRES_DB": database},
        capture_output=True,
        text=True,
        timeout=300,
    )


def _prepare_database(database: str, scratch_engine: sa.Engine) -> None:
    """Create only the parent schema needed by this migration."""
    with scratch_engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TYPE specchangetype AS ENUM ('cpu', 'memory', 'disk', 'combined')"
        )
        connection.exec_driver_sql(
            "CREATE TABLE spec_change_requests ("
            "id UUID PRIMARY KEY, change_type specchangetype NOT NULL)"
        )
    stamped = _alembic(database, "stamp", BEFORE)
    assert stamped.returncode == 0, stamped.stderr


def _upgrade(database: str) -> None:
    upgraded = _alembic(database, "upgrade", GPU_REVISION)
    assert upgraded.returncode == 0, upgraded.stderr


def _drop_request_index(scratch_engine: sa.Engine) -> None:
    with scratch_engine.begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {REQUEST_INDEX}")


def _insert_request(
    scratch_engine: sa.Engine, request_id: str, change_type: str
) -> None:
    with scratch_engine.begin() as connection:
        connection.exec_driver_sql(
            f"INSERT INTO {SPEC_TABLE} (id, change_type) VALUES ('{request_id}', '{change_type}')"
        )


def _enum_labels(scratch_engine: sa.Engine) -> list[str]:
    with scratch_engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT enumlabel FROM pg_enum "
            "WHERE enumtypid = 'specchangetype'::regtype "
            "ORDER BY enumsortorder"
        ).fetchall()
    return [row[0] for row in rows]


def _request_ids(scratch_engine: sa.Engine) -> set[str]:
    with scratch_engine.connect() as connection:
        rows = connection.exec_driver_sql(
            f"SELECT id::text FROM {SPEC_TABLE}"
        ).fetchall()
    return {row[0] for row in rows}


def _assert_gpu_schema(scratch_engine: sa.Engine) -> None:
    with scratch_engine.connect() as connection:
        inspector = sa.inspect(connection)
        spec_columns = {column["name"] for column in inspector.get_columns(SPEC_TABLE)}
        assert {"target_node", "direct"} <= spec_columns
        assert GPU_TABLE in inspector.get_table_names()
        index_names = {index["name"] for index in inspector.get_indexes(GPU_TABLE)}
        assert REQUEST_INDEX in index_names


def _assert_parent_schema(scratch_engine: sa.Engine) -> None:
    with scratch_engine.connect() as connection:
        inspector = sa.inspect(connection)
        assert GPU_TABLE not in inspector.get_table_names()
        spec_columns = {column["name"] for column in inspector.get_columns(SPEC_TABLE)}
        assert "target_node" not in spec_columns
        assert "direct" not in spec_columns


def test_gpu_migration_upgrade_and_downgrade(scratch_engine: sa.Engine) -> None:
    database = scratch_engine.url.database
    assert database is not None
    _prepare_database(database, scratch_engine)
    _upgrade(database)
    _assert_gpu_schema(scratch_engine)

    # A shared database can have the table but lose its index. Re-running the
    # upgrade must restore that index instead of skipping the whole table.
    _drop_request_index(scratch_engine)
    stamped = _alembic(database, "stamp", BEFORE)
    assert stamped.returncode == 0, stamped.stderr
    _upgrade(database)
    _assert_gpu_schema(scratch_engine)

    downgraded = _alembic(database, "downgrade", BEFORE)
    assert downgraded.returncode == 0, downgraded.stderr
    _assert_parent_schema(scratch_engine)


def test_gpu_migration_adds_gpu_enum_value_and_downgrade_deletes_gpu_requests(
    scratch_engine: sa.Engine,
) -> None:
    database = scratch_engine.url.database
    assert database is not None
    _prepare_database(database, scratch_engine)

    cpu_id = str(uuid.uuid4())
    _insert_request(scratch_engine, cpu_id, "cpu")

    _upgrade(database)
    # 升版必須把 'gpu' 加進 enum，否則第一張顯卡調整申請就寫不進去
    assert "gpu" in _enum_labels(scratch_engine)
    with scratch_engine.connect() as connection:
        direct = connection.exec_driver_sql(
            f"SELECT direct FROM {SPEC_TABLE} WHERE id = '{cpu_id}'"
        ).scalar_one()
    assert direct is False

    # 升版後能寫入 change_type='gpu' 的申請單與它的顯卡列
    gpu_id = str(uuid.uuid4())
    _insert_request(scratch_engine, gpu_id, "gpu")
    with scratch_engine.begin() as connection:
        connection.exec_driver_sql(
            f"INSERT INTO {GPU_TABLE} (id, request_id, side, position, mapping_id) "
            f"VALUES ('{uuid.uuid4()}', '{gpu_id}', 'requested', 0, 'gpu-1')"
        )

    # 降版必須先刪掉 gpu 申請單，否則舊程式讀清單時認不得這個 enum 值
    downgraded = _alembic(database, "downgrade", BEFORE)
    assert downgraded.returncode == 0, downgraded.stderr
    _assert_parent_schema(scratch_engine)

    remaining = _request_ids(scratch_engine)
    assert gpu_id not in remaining
    assert cpu_id in remaining


def test_gpu_migration_downgrade_with_missing_index(
    scratch_engine: sa.Engine,
) -> None:
    database = scratch_engine.url.database
    assert database is not None
    _prepare_database(database, scratch_engine)
    _upgrade(database)
    _drop_request_index(scratch_engine)

    downgraded = _alembic(database, "downgrade", BEFORE)
    assert downgraded.returncode == 0, downgraded.stderr
    _assert_parent_schema(scratch_engine)
