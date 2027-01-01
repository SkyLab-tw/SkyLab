"""The compat script must run against a legacy database and reach the models.

Regression: ``NEW_TABLE_NAMES`` used to list ``course_environment_audiences``
(a table dropped by dbw01), so ``apply()`` raised KeyError before doing
anything, and the hand-written column list never added later columns such as
the recycle-bin markers.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlmodel import SQLModel

from scripts import apply_course_environment_compat as compat

importlib.import_module("app.models")


def test_managed_tables_exist_in_metadata() -> None:
    assert set(compat.MANAGED_TABLE_NAMES) <= set(SQLModel.metadata.tables)
    assert "course_environment_audiences" not in compat.MANAGED_TABLE_NAMES


def test_script_no_longer_recreates_removed_audience() -> None:
    source = Path(compat.__file__).read_text(encoding="utf-8")
    assert "course_environment_audiences" not in source.split('"""', 2)[-1]
    assert '"audience"' not in source.split('"""', 2)[-1]


_LEGACY_DDL = [
    # course_environments: before usage_scope / max_concurrent_sessions /
    # recycle-bin markers; still has the removed NOT NULL code column.
    "CREATE TABLE course_environments (id CHAR(32) PRIMARY KEY, owner_id CHAR(32) NOT NULL, name VARCHAR(255) NOT NULL, description VARCHAR(2000), code VARCHAR(80) NOT NULL, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL)",
    # versions: before peer_policy / draft_data / recycle-bin markers.
    "CREATE TABLE course_environment_versions (id CHAR(32) PRIMARY KEY, environment_id CHAR(32) NOT NULL, version INTEGER NOT NULL, status VARCHAR(20) NOT NULL, configuration_hash VARCHAR(64), created_at TIMESTAMP NOT NULL, published_at TIMESTAMP)",
    # nodes: before the custom-image columns.
    "CREATE TABLE course_environment_nodes (id CHAR(32) PRIMARY KEY, version_id CHAR(32) NOT NULL, node_key VARCHAR(80) NOT NULL, name VARCHAR(255) NOT NULL, role VARCHAR(120) NOT NULL, resource_type VARCHAR(10) NOT NULL, cpu INTEGER NOT NULL, memory_mb INTEGER NOT NULL, disk_gb INTEGER NOT NULL, network VARCHAR(255) NOT NULL, sort_order INTEGER NOT NULL)",
    "CREATE TABLE course_environment_edges (id CHAR(32) PRIMARY KEY, version_id CHAR(32) NOT NULL, source_node_key VARCHAR(80) NOT NULL, target_node_key VARCHAR(80) NOT NULL, direction VARCHAR(16) NOT NULL, protocol VARCHAR(8) NOT NULL, port INTEGER)",
    # reservations: before student_placements.
    "CREATE TABLE class_capacity_reservations (id CHAR(32) PRIMARY KEY, class_id CHAR(32) NOT NULL, course_version_id CHAR(32) NOT NULL, student_count INTEGER NOT NULL, machine_count INTEGER NOT NULL, cpu_cores INTEGER NOT NULL, memory_mb INTEGER NOT NULL, disk_gb INTEGER NOT NULL, ip_count INTEGER NOT NULL, network_count INTEGER NOT NULL, placement_plan JSON NOT NULL, status VARCHAR(24) NOT NULL, created_at TIMESTAMP NOT NULL)",
    # sessions: before the lifecycle columns.
    "CREATE TABLE quick_practice_sessions (id CHAR(32) PRIMARY KEY, user_id CHAR(32) NOT NULL, environment_version_id CHAR(32) NOT NULL, created_at TIMESTAMP NOT NULL, expires_at TIMESTAMP NOT NULL)",
    # templates: before requires_gpu and the recycle-bin markers.
    "CREATE TABLE vm_templates (id CHAR(32) PRIMARY KEY, pve_vmid INTEGER NOT NULL, name VARCHAR(255) NOT NULL, node VARCHAR(63) NOT NULL, status VARCHAR(20) NOT NULL, visibility VARCHAR(20) NOT NULL, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL)",
    # classes: before course_version_id / locked_at / governance timestamps.
    "CREATE TABLE teaching_classes (id CHAR(32) PRIMARY KEY, owner_id CHAR(32) NOT NULL, name VARCHAR(255) NOT NULL, code VARCHAR(80) NOT NULL, term VARCHAR(80) NOT NULL, start_date DATE NOT NULL, end_date DATE NOT NULL, timezone VARCHAR(64) NOT NULL, boot_lead_minutes INTEGER NOT NULL, shutdown_grace_minutes INTEGER NOT NULL, status VARCHAR(20) NOT NULL, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL)",
    # machine nodes: before source_type / custom_*; source_template_id NOT NULL.
    "CREATE TABLE teaching_class_machine_nodes (id CHAR(32) PRIMARY KEY, class_id CHAR(32) NOT NULL, node_key VARCHAR(80) NOT NULL, source_template_id CHAR(32) NOT NULL, name VARCHAR(255) NOT NULL, role VARCHAR(120) NOT NULL, resource_type VARCHAR(10) NOT NULL, cpu INTEGER NOT NULL, memory_mb INTEGER NOT NULL, disk_gb INTEGER NOT NULL, sort_order INTEGER NOT NULL)",
    "CREATE TABLE ip_allocation (id CHAR(32) PRIMARY KEY, ip_address VARCHAR(50) NOT NULL, purpose VARCHAR(30) NOT NULL, vmid INTEGER, description VARCHAR(255), allocated_at TIMESTAMP NOT NULL)",
]


def _legacy_engine():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        for statement in _LEGACY_DDL:
            connection.execute(text(statement))
    return engine


def test_apply_brings_legacy_schema_up_to_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _legacy_engine()
    monkeypatch.setattr(compat, "engine", engine)

    compat.apply()

    inspector = inspect(engine)
    for table_name in compat.MANAGED_TABLE_NAMES:
        actual = {row["name"] for row in inspector.get_columns(table_name)}
        expected = {
            column.name for column in SQLModel.metadata.tables[table_name].columns
        }
        assert expected <= actual, table_name
        # Legacy-only columns are kept (NOT NULL relaxed on PostgreSQL).
        assert actual - expected == (
            {"code"} if table_name == "course_environments" else set()
        ), table_name
    # The removed audience must not come back.
    assert "audience" not in {
        row["name"] for row in inspector.get_columns("course_environments")
    }


def test_apply_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _legacy_engine()
    monkeypatch.setattr(compat, "engine", engine)

    compat.apply()
    compat.apply()
