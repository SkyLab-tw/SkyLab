"""Regression tests for regpolicy03 and ret01 migration fixes.

regpolicy03: an existing deployment that never saved registration settings
has no registration_policy row, so the default-domain UPDATE touches zero
rows. The upgrade must warn when existing users or classes prove this is
not a fresh install. ret01: downgrade must recreate vm_migration_jobs with
the named resource_vmid foreign key and every index the earlier
migrations drop by name.
"""

from __future__ import annotations

import logging
from io import StringIO

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import regpolicy03_student_domain as regpolicy03
from app.alembic.versions import ret01_remove_vm_migration_feature as ret01


def _run_regpolicy03_upgrade(
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy_rows: int,
    user_rows: int,
    class_rows: int,
) -> sa.Connection:
    engine = sa.create_engine("sqlite://")
    connection = engine.connect()
    connection.exec_driver_sql(
        "CREATE TABLE registration_policy (id INTEGER PRIMARY KEY)"
    )
    connection.exec_driver_sql('CREATE TABLE "user" (id INTEGER PRIMARY KEY)')
    connection.exec_driver_sql(
        "CREATE TABLE teaching_classes (id INTEGER PRIMARY KEY)"
    )
    for row_id in range(1, policy_rows + 1):
        connection.exec_driver_sql(
            f"INSERT INTO registration_policy VALUES ({row_id})"
        )
    for row_id in range(1, user_rows + 1):
        connection.exec_driver_sql(f'INSERT INTO "user" VALUES ({row_id})')
    for row_id in range(1, class_rows + 1):
        connection.exec_driver_sql(
            f"INSERT INTO teaching_classes VALUES ({row_id})"
        )
    connection.commit()
    monkeypatch.setattr(
        regpolicy03, "op", Operations(MigrationContext.configure(connection))
    )
    regpolicy03.upgrade()
    return connection


def test_regpolicy03_upgrade_sets_default_domain_for_existing_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _run_regpolicy03_upgrade(
        monkeypatch, policy_rows=1, user_rows=0, class_rows=0
    )
    try:
        assert (
            connection.exec_driver_sql(
                "SELECT student_email_domain FROM registration_policy WHERE id = 1"
            ).scalar()
            == "ntub.edu.tw"
        )
    finally:
        connection.close()


def test_regpolicy03_upgrade_warns_when_no_policy_row_but_users_exist(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(
        logging.WARNING, logger="alembic.runtime.migration"
    ):
        _run_regpolicy03_upgrade(
            monkeypatch, policy_rows=0, user_rows=1, class_rows=0
        )
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert any("註冊設定" in message for message in warnings)
    assert any("student_email_domain" in message for message in warnings)


def test_regpolicy03_upgrade_warns_when_only_classes_exist(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(
        logging.WARNING, logger="alembic.runtime.migration"
    ):
        _run_regpolicy03_upgrade(
            monkeypatch, policy_rows=0, user_rows=0, class_rows=1
        )
    assert any(
        record.levelno == logging.WARNING and "註冊設定" in record.getMessage()
        for record in caplog.records
    )


def test_regpolicy03_upgrade_no_warning_on_fresh_install(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(
        logging.WARNING, logger="alembic.runtime.migration"
    ):
        _run_regpolicy03_upgrade(
            monkeypatch, policy_rows=0, user_rows=0, class_rows=0
        )
    assert not [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


def test_regpolicy03_upgrade_no_warning_when_policy_row_exists(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(
        logging.WARNING, logger="alembic.runtime.migration"
    ):
        _run_regpolicy03_upgrade(
            monkeypatch, policy_rows=1, user_rows=3, class_rows=2
        )
    assert not [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


def test_regpolicy03_upgrade_offline_sql_skips_database_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    monkeypatch.setattr(regpolicy03, "op", Operations(context))
    regpolicy03.upgrade()
    sql = output.getvalue()
    assert "ADD COLUMN student_email_domain" in sql
    assert (
        "UPDATE registration_policy SET student_email_domain = 'ntub.edu.tw'"
        in sql
    )


def test_ret01_downgrade_recreates_jobs_with_named_fk_and_all_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    monkeypatch.setattr(ret01, "op", Operations(context))
    ret01.downgrade()
    sql = output.getvalue()
    assert (
        "CONSTRAINT fk_vm_migration_jobs_resource_vmid FOREIGN KEY"
        "(resource_vmid) REFERENCES resources (vmid) ON DELETE SET NULL"
        in sql
    )
    for index_name, column in (
        ("ix_vm_migration_jobs_request_id", "request_id"),
        ("ix_vm_migration_jobs_vmid", "vmid"),
        ("ix_vm_migration_jobs_rebalance_epoch", "rebalance_epoch"),
        ("ix_vm_migration_jobs_requested_at", "requested_at"),
        ("ix_vm_migration_jobs_available_at", "available_at"),
        ("ix_vm_migration_jobs_claim_expires_at", "claim_expires_at"),
        ("ix_vm_migration_jobs_resource_vmid", "resource_vmid"),
    ):
        assert (
            f"CREATE INDEX {index_name} ON vm_migration_jobs ({column})" in sql
        ), index_name
