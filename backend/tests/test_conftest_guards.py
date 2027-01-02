"""conftest 測試守門與清理輔助的回歸測試。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401  (register every table for create_all)
from app.core.config import settings
from app.models import (
    AIAPICredential,
    AIAPIRequest,
    AIAPIUsage,
    TeachingClass,
    User,
    UserRole,
)
from tests.conftest import (
    _assert_safe_pytest_database_target,
    _cleanup_test_data,
    _is_test_user_email,
    _needs_worker_database,
    _worker_redis_url,
    db,
)
from tests.utils.utils import random_email


def test_wireguard_reconciler_is_disabled_for_tests() -> None:
    # conftest 在 import app 之前就把這個環境變數預設成 false，
    # 否則 TestClient 的 lifespan 會啟動背景 reconciler。
    assert os.environ.get("WIREGUARD_RECONCILE_ENABLED") == "false"
    assert settings.WIREGUARD_RECONCILE_ENABLED is False


@pytest.mark.parametrize("host", ["db", "pgbouncer", "localhost"])
def test_safe_database_target_rejects_non_test_db_name(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_ALLOW_NON_TEST_DB", raising=False)
    monkeypatch.setattr(settings, "POSTGRES_SERVER", host)
    monkeypatch.setattr(settings, "POSTGRES_DB", "app")
    with pytest.raises(RuntimeError):
        _assert_safe_pytest_database_target()


@pytest.mark.parametrize("host", ["localhost", "db", "pgbouncer"])
def test_safe_database_target_accepts_test_db_name_on_allowed_host(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_ALLOW_NON_TEST_DB", raising=False)
    monkeypatch.setattr(settings, "POSTGRES_SERVER", host)
    monkeypatch.setattr(settings, "POSTGRES_DB", "skylab_pytest")
    _assert_safe_pytest_database_target()


def test_safe_database_target_rejects_test_db_name_on_untrusted_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_ALLOW_NON_TEST_DB", raising=False)
    monkeypatch.setattr(settings, "POSTGRES_SERVER", "some-host")
    monkeypatch.setattr(settings, "POSTGRES_DB", "skylab_pytest")
    with pytest.raises(RuntimeError):
        _assert_safe_pytest_database_target()


def test_safe_database_target_override_allows_any_db_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTEST_ALLOW_NON_TEST_DB", "1")
    monkeypatch.setattr(settings, "POSTGRES_SERVER", "pgbouncer")
    monkeypatch.setattr(settings, "POSTGRES_DB", "app")
    _assert_safe_pytest_database_target()


def _collected_item(**fixtures: object) -> SimpleNamespace:
    definitions = {
        name: [SimpleNamespace(func=func)] for name, func in fixtures.items()
    }
    return SimpleNamespace(_fixtureinfo=SimpleNamespace(name2fixturedefs=definitions))


def test_worker_database_is_only_prepared_for_tests_that_reach_postgresql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 本機沒有 PostgreSQL 時，不碰資料庫的測試仍要能用 pytest -n 平行跑
    monkeypatch.delenv("TEACHER_JUDGE_TEST_DATABASE_URL", raising=False)
    unit_test = _collected_item(session=object())
    assert not _needs_worker_database([unit_test])
    assert _needs_worker_database([unit_test, _collected_item(db=db.__wrapped__)])

    monkeypatch.setenv("TEACHER_JUDGE_TEST_DATABASE_URL", "postgresql://x/app_test")
    assert _needs_worker_database([unit_test])


def test_each_worker_gets_its_own_local_redis_database() -> None:
    url = "redis://localhost:6379/0"
    assert _worker_redis_url(url, "gw0") == "redis://localhost:6379/1"
    assert _worker_redis_url(url, "gw13") == "redis://localhost:6379/14"
    # 15 是 Redis 測試自己用的，16 以後 Redis 預設沒有
    with pytest.raises(RuntimeError, match="At most 14"):
        _worker_redis_url(url, "gw14")
    assert _worker_redis_url("redis://redis:6379/0", "gw14") == "redis://redis:6379/0"


def test_sqlite_files_do_not_wait_for_the_disk(tmp_path: Path) -> None:
    """等磁碟的話，每個自己建資料庫檔的測試都要多花好幾秒。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'plain.db'}")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA synchronous").scalar() == 0
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "memory"
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    engine.dispose()
    # 自己選了 WAL 的測試，之後的連線不會被換回來
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
    engine.dispose()


def test_random_email_is_recognized_by_cleanup() -> None:
    for _ in range(20):
        email = random_email()
        assert email.endswith("@example.com")
        assert _is_test_user_email(email)


@pytest.fixture()
def cleanup_engine() -> Iterator[sa.Engine]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_cleanup_removes_usage_before_credential_and_class_before_user(
    cleanup_engine: sa.Engine,
) -> None:
    """用量指向金鑰、班級以 RESTRICT 指向使用者：清理必須先刪它們，
    否則外鍵擋下刪除、整個交易回滾，測試資料一筆都清不掉。"""
    with Session(cleanup_engine) as session:
        test_user = User(
            email="cleanup-test@example.com",
            hashed_password="x",
            role=UserRole.student,
        )
        keeper = User(
            email="real-user@school.edu",
            hashed_password="x",
            role=UserRole.student,
        )
        session.add_all([test_user, keeper])
        session.commit()
        session.refresh(test_user)
        session.refresh(keeper)
        test_user_id = test_user.id
        keeper_id = keeper.id

        request = AIAPIRequest(user_id=test_user.id, purpose="cleanup test")
        session.add(request)
        session.commit()
        session.refresh(request)

        credential = AIAPICredential(
            user_id=test_user.id,
            request_id=request.id,
            base_url="https://example.test",
            api_key_encrypted="encrypted",
            api_key_prefix="ccai_cleanuptest",
        )
        session.add(credential)
        session.commit()
        session.refresh(credential)

        session.add(
            AIAPIUsage(
                user_id=test_user.id,
                credential_id=credential.id,
                model_name="test-model",
                call_type="chat_completion",
                status="success",
            )
        )
        session.add(
            TeachingClass(
                owner_id=test_user.id,
                name="cleanup class",
                code="CLEANUP",
                term="2026 Fall",
                start_date=date(2026, 9, 1),
                end_date=date(2027, 1, 15),
            )
        )
        session.commit()

        _cleanup_test_data(session)

    with Session(cleanup_engine) as session:
        assert session.get(User, test_user_id) is None
        assert session.get(User, keeper_id) is not None
        assert session.exec(select(AIAPIUsage)).all() == []
        assert session.exec(select(AIAPICredential)).all() == []
        assert session.exec(select(AIAPIRequest)).all() == []
        assert session.exec(select(TeachingClass)).all() == []
