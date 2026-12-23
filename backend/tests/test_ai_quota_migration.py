"""AI 帳號額度遷移：在真實 Postgres 上從前一版升級；aiq01／02 不能降版，aiq03 可降版。"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlmodel import Session

from app.core.db import engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
BEFORE = "cpathrm01_drop_learning_paths"
IRREVERSIBLE_REVISIONS = ("aiq01_ai_quota", "aiq02_drop_ai_rate_limit")
UNLIMITED_REVISION = "aiq03_ai_unlimited_quota"


@pytest.fixture
def scratch_engine(db: Session) -> Generator[sa.Engine, None, None]:
    """在同一台測試 Postgres 上開一個用完即刪的資料庫（db fixture 先檢查目標是測試庫）。"""
    del db
    name = f"aiq_mig_{uuid.uuid4().hex[:12]}"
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
    """跟部署一樣用 alembic CLI（有些舊版本用 autocommit block，不能包在外層交易）。"""
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env={**os.environ, "POSTGRES_DB": database},
        capture_output=True,
        text=True,
        timeout=300,
    )


def _current(connection: sa.Connection) -> str:
    return connection.exec_driver_sql(
        "SELECT version_num FROM alembic_version"
    ).scalar_one()


def _current_head() -> str:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option(
        "script_location", str(BACKEND_ROOT / "app" / "alembic")
    )
    return ScriptDirectory.from_config(config).get_current_head()


def _seed_before(connection: sa.Connection) -> uuid.UUID:
    user_id = uuid.uuid4()
    request_id = uuid.uuid4()
    connection.execute(
        sa.text(
            "INSERT INTO quota_config (id, max_cpu_cores, max_memory_mb, max_disk_gb, "
            "max_instances, updated_at) VALUES (1, 4, 8192, 50, 3, now())"
        )
    )
    connection.execute(
        sa.text(
            'INSERT INTO "user" (id, email, is_active, role, hashed_password, '
            "auth_source, registration_status, token_version, totp_enabled, "
            "totp_required, onboarding_completed, seen_user_guides, created_at) "
            "VALUES (:id, 'ai-api-mig@example.com', true, 'student', 'x', 'local', "
            "'approved', 0, false, false, true, '[]', now())"
        ),
        {"id": user_id},
    )
    connection.execute(
        sa.text(
            "INSERT INTO ai_api_requests (id, user_id, purpose, api_key_name, duration, "
            "rate_limit, status, created_at) VALUES (:id, :user_id, 'p', 'k', 'never', "
            "20, 'approved', now())"
        ),
        {"id": request_id, "user_id": user_id},
    )
    connection.execute(
        sa.text(
            "INSERT INTO ai_api_credentials (id, user_id, request_id, base_url, "
            "api_key_encrypted, api_key_prefix, api_key_name, rate_limit, created_at) "
            "VALUES (:id, :user_id, :request_id, 'http://x', 'enc', 'ccai_migprefix01', "
            "'k', 20, now())"
        ),
        {"id": uuid.uuid4(), "user_id": user_id, "request_id": request_id},
    )
    return user_id


def test_upgrade_from_previous_head_and_refuse_downgrade(
    scratch_engine: sa.Engine,
) -> None:
    database = scratch_engine.url.database
    assert database is not None
    assert _alembic(database, "upgrade", BEFORE).returncode == 0
    with scratch_engine.begin() as connection:
        user_id = _seed_before(connection)
    upgraded = _alembic(database, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr

    with scratch_engine.connect() as connection:
        inspector = sa.inspect(connection)
        assert connection.execute(
            sa.text(
                "SELECT max_cpu_cores, ai_rpm_student, ai_rpm_teacher, "
                "ai_max_in_progress FROM quota_config WHERE id = 1"
            )
        ).one() == (4, 20, 50, 3)
        assert (
            connection.execute(
                sa.text('SELECT ai_rpm_override FROM "user" WHERE id = :id'),
                {"id": user_id},
            ).scalar_one()
            is None
        )
        assert "ai_model_limits" in inspector.get_table_names()
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM ai_model_limits"
            ).scalar_one()
            == 0
        )
        for table in ("ai_api_requests", "ai_api_credentials"):
            assert "rate_limit" not in {c["name"] for c in inspector.get_columns(table)}
        assert (
            connection.exec_driver_sql("SELECT count(*) FROM ai_api_credentials").scalar_one()
            == 1
        )
        assert {c["name"] for c in inspector.get_columns("ai_model_limits")} == {
            "model",
            "user_rpm",
            "updated_at",
            "updated_by",
        }
        assert (
            connection.execute(
                sa.text('SELECT ai_max_in_progress_override FROM "user" WHERE id = :id'),
                {"id": user_id},
            ).scalar_one()
            is None
        )
        head = _current(connection)
    assert head == _current_head()

    for revision in IRREVERSIBLE_REVISIONS:
        # 逐一把每個新版本當成目前版本，確認它自己就拒絕降版
        assert _alembic(database, "stamp", revision).returncode == 0
        refused = _alembic(database, "downgrade", "-1")
        assert refused.returncode != 0
        assert "NotImplementedError" in refused.stderr
        with scratch_engine.connect() as connection:
            assert _current(connection) == revision
    assert _alembic(database, "stamp", head).returncode == 0


def _user_columns(connection: sa.Connection) -> set[str]:
    return {c["name"] for c in sa.inspect(connection).get_columns("user")}


def test_aiq03_stores_unlimited_values_and_downgrades_back(
    scratch_engine: sa.Engine,
) -> None:
    database = scratch_engine.url.database
    assert database is not None
    assert _alembic(database, "upgrade", BEFORE).returncode == 0
    with scratch_engine.begin() as connection:
        user_id = _seed_before(connection)
    assert _alembic(database, "upgrade", "aiq02_drop_ai_rate_limit").returncode == 0
    with scratch_engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO ai_model_limits (model, user_rpm, updated_at) VALUES "
                "('kept', 7, now()), ('offline', 0, now())"
            )
        )
    upgraded = _alembic(database, "upgrade", UNLIMITED_REVISION)
    assert upgraded.returncode == 0, upgraded.stderr

    with scratch_engine.begin() as connection:
        # 既有列不變；可以存 NULL（不限）與帳號層 0（無限）、新欄位
        assert dict(
            connection.execute(sa.text("SELECT model, user_rpm FROM ai_model_limits")).all()
        ) == {"kept": 7, "offline": 0}
        connection.execute(
            sa.text(
                "INSERT INTO ai_model_limits (model, user_rpm, updated_at) "
                "VALUES ('free', NULL, now())"
            )
        )
        connection.execute(
            sa.text(
                "UPDATE quota_config SET ai_rpm_student = 0, ai_rpm_teacher = 0, "
                "ai_max_in_progress = 0 WHERE id = 1"
            )
        )
        connection.execute(
            sa.text(
                'UPDATE "user" SET ai_rpm_override = 0, ai_max_in_progress_override = 0 '
                "WHERE id = :id"
            ),
            {"id": user_id},
        )

    downgraded = _alembic(database, "downgrade", "aiq02_drop_ai_rate_limit")
    assert downgraded.returncode == 0, downgraded.stderr
    with scratch_engine.connect() as connection:
        assert _current(connection) == "aiq02_drop_ai_rate_limit"
        assert dict(
            connection.execute(sa.text("SELECT model, user_rpm FROM ai_model_limits")).all()
        ) == {"kept": 7, "offline": 0}
        user_rpm = next(
            c
            for c in sa.inspect(connection).get_columns("ai_model_limits")
            if c["name"] == "user_rpm"
        )
        assert user_rpm["nullable"] is False
        assert connection.execute(
            sa.text(
                "SELECT ai_rpm_student, ai_rpm_teacher, ai_max_in_progress "
                "FROM quota_config WHERE id = 1"
            )
        ).one() == (1000, 1000, 50)
        assert (
            connection.execute(
                sa.text('SELECT ai_rpm_override FROM "user" WHERE id = :id'),
                {"id": user_id},
            ).scalar_one()
            == 1000
        )
        assert "ai_max_in_progress_override" not in _user_columns(connection)

    again = _alembic(database, "upgrade", "head")
    assert again.returncode == 0, again.stderr
    with scratch_engine.connect() as connection:
        assert _current(connection) == _current_head()
        assert "ai_max_in_progress_override" in _user_columns(connection)
    refused = _alembic(database, "downgrade", "aiq01_ai_quota")
    assert refused.returncode != 0
    assert "NotImplementedError" in refused.stderr


def test_current_head_is_independent_of_working_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(BACKEND_ROOT)
    from_backend = _current_head()
    monkeypatch.chdir(BACKEND_ROOT.parent)
    from_root = _current_head()
    assert from_root == from_backend
