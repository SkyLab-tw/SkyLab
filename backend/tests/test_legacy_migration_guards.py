"""Regression tests for legacy migrations that must not destroy data.

- tplgpu01: upgrade must preserve vm_templates.requires_gpu values (it is
  re-added by tplgpu02 with a false default, so dropping it here lost
  every true value).
- vmreqpw02: upgrade/downgrade must be no-ops; NULL passwords are normal
  after vmreqpw01, and nullability is settled by mrg05.
- u1v2w3x4y5z6: _get_secret_key must read .env as UTF-8 (zh-TW Windows
  locale defaults to cp950 and fails on the Chinese comments).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import tplgpu01_drop_template_requires_gpu as tplgpu01
from app.alembic.versions import (
    u1v2w3x4y5z6_security_upgrade as security_upgrade,
)
from app.alembic.versions import (
    vmreqpw02_vm_request_password_not_null as vmreqpw02,
)


class _RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def get_bind(self):
        return SimpleNamespace()

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _operations(connection) -> Operations:
    return Operations(MigrationContext.configure(connection))


# --- tplgpu01 ------------------------------------------------------------


def test_tplgpu01_upgrade_preserves_requires_gpu_values(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE vm_templates ("
            "id INTEGER PRIMARY KEY, requires_gpu BOOLEAN NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO vm_templates (id, requires_gpu) VALUES (1, 1), (2, 0)"
        )
        monkeypatch.setattr(tplgpu01, "op", _operations(connection))
        tplgpu01.upgrade()

        rows = connection.exec_driver_sql(
            "SELECT id, requires_gpu FROM vm_templates ORDER BY id"
        ).fetchall()
    engine.dispose()
    assert rows == [(1, 1), (2, 0)]


def test_tplgpu01_downgrade_with_existing_column_is_noop(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE vm_templates ("
            "id INTEGER PRIMARY KEY, requires_gpu BOOLEAN NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO vm_templates (id, requires_gpu) VALUES (1, 1)"
        )
        monkeypatch.setattr(tplgpu01, "op", _operations(connection))
        tplgpu01.downgrade()

        rows = connection.exec_driver_sql(
            "SELECT id, requires_gpu FROM vm_templates"
        ).fetchall()
    engine.dispose()
    assert rows == [(1, 1)]


def test_tplgpu01_downgrade_restores_missing_column(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE vm_templates (id INTEGER PRIMARY KEY)"
        )
        monkeypatch.setattr(tplgpu01, "op", _operations(connection))
        tplgpu01.downgrade()

        columns = {
            col["name"] for col in sa.inspect(connection).get_columns("vm_templates")
        }
    engine.dispose()
    assert "requires_gpu" in columns


# --- vmreqpw02 ------------------------------------------------------------


def test_vmreqpw02_upgrade_keeps_null_password_rows(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE vm_requests (id INTEGER PRIMARY KEY, password TEXT)"
        )
        connection.exec_driver_sql(
            "INSERT INTO vm_requests (id, password) VALUES (1, NULL), (2, 'enc')"
        )
        monkeypatch.setattr(
            vmreqpw02, "op", _operations(connection), raising=False
        )
        vmreqpw02.upgrade()
        vmreqpw02.downgrade()

        rows = connection.exec_driver_sql(
            "SELECT id, password FROM vm_requests ORDER BY id"
        ).fetchall()
        # Still nullable after both directions.
        connection.exec_driver_sql(
            "INSERT INTO vm_requests (id, password) VALUES (3, NULL)"
        )
    engine.dispose()
    assert rows == [(1, None), (2, "enc")]


def test_vmreqpw02_upgrade_and_downgrade_issue_no_operations(
    monkeypatch,
) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(vmreqpw02, "op", fake, raising=False)
    vmreqpw02.upgrade()
    vmreqpw02.downgrade()
    assert fake.calls == []


# --- u1v2w3x4y5z6 _get_secret_key -----------------------------------------


def _fake_env_path(tmp_path, monkeypatch):
    versions_dir = tmp_path / "a" / "b" / "c" / "d" / "versions"
    versions_dir.mkdir(parents=True)
    monkeypatch.setattr(
        security_upgrade,
        "__file__",
        str(versions_dir / "u1v2w3x4y5z6_security_upgrade.py"),
    )
    return tmp_path / "a" / ".env"


def test_get_secret_key_reads_utf8_env_with_chinese_comments(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
    env_path = _fake_env_path(tmp_path, monkeypatch)
    env_path.write_text(
        "# SkyLab 部署設定\n"
        "# 繁體中文註解：SECRET_KEY 必須設成固定值\n"
        "SECRET_KEY='utf8-secret-key-1234567890'\n"
        "OTHER=1\n",
        encoding="utf-8",
    )
    assert security_upgrade._get_secret_key() == "utf8-secret-key-1234567890"


def test_get_secret_key_prefers_environment_variable(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_KEY", "from-environment")
    _fake_env_path(tmp_path, monkeypatch)
    assert security_upgrade._get_secret_key() == "from-environment"


def test_get_secret_key_raises_without_env_or_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
    _fake_env_path(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="SECRET_KEY not found"):
        security_upgrade._get_secret_key()
