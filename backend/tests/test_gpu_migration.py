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
