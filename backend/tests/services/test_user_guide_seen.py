"""Guide history survives sessions and stays per account."""

from types import SimpleNamespace

import pytest
from sqlmodel import Session, create_engine

from app.exceptions import BadRequestError
from app.models import User
from app.schemas import UserPublic
from app.services.user.user_service import MAX_SEEN_USER_GUIDES, mark_user_guide_seen


def test_guide_viewing_is_persistent_idempotent_and_account_scoped():
    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    with Session(engine) as session:
        first = User(email="guide@example.com", hashed_password="unused")
        other = User(email="other@example.com", hashed_password="unused")
        session.add_all([first, other])
        session.commit()
        first_id, other_id = first.id, other.id
        for guide_id in ["student-home", "student-home", "my-requests"]:
            mark_user_guide_seen(session=session, current_user=first, guide_id=guide_id)
    with Session(engine) as session:
        first = session.get(User, first_id)
        assert UserPublic.model_validate(first).seen_user_guides == [
            "student-home",
            "my-requests",
        ]
        assert session.get(User, other_id).seen_user_guides == []
    engine.dispose()


def test_seen_guides_rejects_new_id_at_cap_but_allows_duplicate():
    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    with Session(engine) as session:
        user = User(
            email="cap@example.com",
            hashed_password="unused",
            seen_user_guides=[f"guide-{i}" for i in range(MAX_SEEN_USER_GUIDES)],
        )
        session.add(user)
        session.commit()
        user_id = user.id
        with pytest.raises(BadRequestError):
            mark_user_guide_seen(
                session=session, current_user=user, guide_id="guide-new"
            )
        assert len(session.get(User, user_id).seen_user_guides) == MAX_SEEN_USER_GUIDES
        # 已在清單裡的 id 仍是冪等回傳，不受上限影響
        result = mark_user_guide_seen(
            session=session, current_user=user, guide_id="guide-0"
        )
        assert len(result.seen_user_guides) == MAX_SEEN_USER_GUIDES
    engine.dispose()


def test_migration_suppresses_existing_accounts_but_keeps_new_accounts_unseen(
    monkeypatch,
):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    migration = importlib.import_module(
        "app.alembic.versions.guide01_account_seen_guides"
    )
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "user" (id INTEGER PRIMARY KEY)'))
        connection.execute(text('INSERT INTO "user" (id) VALUES (1)'))
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        connection.execute(text('INSERT INTO "user" (id) VALUES (2)'))
        rows = (
            connection.execute(text('SELECT seen_user_guides FROM "user" ORDER BY id'))
            .scalars()
            .all()
        )
        import json

        assert json.loads(rows[0]) == ["student-home", "my-requests"]
        assert json.loads(rows[1]) == []
    engine.dispose()


class _FakeBatch:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def alter_column(self, *args, **kwargs):
        return None


class _FakeOp:
    def __init__(self, bind, add_column_error=None):
        self._bind = bind
        self.calls: list[tuple] = []
        self.add_column_error = add_column_error

    def get_bind(self):
        return self._bind

    def get_context(self):
        return SimpleNamespace(
            as_sql=False, dialect=SimpleNamespace(name="postgresql")
        )

    def execute(self, sql, *args, **kwargs):
        self.calls.append(("execute", str(sql)))

    def add_column(self, table, column):
        self.calls.append(("add_column", table, column.name))
        if self.add_column_error is not None:
            raise self.add_column_error

    def batch_alter_table(self, _table):
        self.calls.append(("batch_alter_table",))
        return _FakeBatch()


def test_migration_restores_postgresql_timeouts_after_ddl(monkeypatch):
    """The 2s/10s limits must not leak into later migrations of one upgrade."""
    import importlib

    migration = importlib.import_module(
        "app.alembic.versions.guide01_account_seen_guides"
    )
    previous = {"lock_timeout": "5s", "statement_timeout": "8s"}
    monkeypatch.setattr(
        migration, "_current_timeout", lambda name: previous[name]
    )
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE "user" (id INTEGER PRIMARY KEY)')
        fake = _FakeOp(connection)
        monkeypatch.setattr(migration, "op", fake)
        migration.upgrade()
    engine.dispose()

    assert fake.calls == [
        ("execute", "SET LOCAL lock_timeout = '2s'"),
        ("execute", "SET LOCAL statement_timeout = '10s'"),
        ("add_column", "user", "seen_user_guides"),
        ("batch_alter_table",),
        ("execute", "SET LOCAL lock_timeout = '5s'"),
        ("execute", "SET LOCAL statement_timeout = '8s'"),
    ]


def test_migration_failed_ddl_propagates_original_error_without_restoring(
    monkeypatch,
):
    """A failed DDL must surface its own error, not a restore failure.

    Restoring SET LOCAL after a failed statement would run inside an
    aborted transaction and mask the original lock timeout, even though
    rolling the transaction back already discards the SET LOCAL values.
    """
    import importlib

    migration = importlib.import_module(
        "app.alembic.versions.guide01_account_seen_guides"
    )
    previous = {"lock_timeout": "5s", "statement_timeout": "8s"}
    monkeypatch.setattr(
        migration, "_current_timeout", lambda name: previous[name]
    )
    original_error = RuntimeError("lock timeout")
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE "user" (id INTEGER PRIMARY KEY)')
        fake = _FakeOp(connection, add_column_error=original_error)
        monkeypatch.setattr(migration, "op", fake)
        with pytest.raises(RuntimeError) as excinfo:
            migration.upgrade()
    engine.dispose()

    assert excinfo.value is original_error
    assert fake.calls == [
        ("execute", "SET LOCAL lock_timeout = '2s'"),
        ("execute", "SET LOCAL statement_timeout = '10s'"),
        ("add_column", "user", "seen_user_guides"),
    ]


def test_restore_timeout_without_previous_value_uses_unquoted_default(
    monkeypatch,
):
    import importlib

    migration = importlib.import_module(
        "app.alembic.versions.guide01_account_seen_guides"
    )
    fake = _FakeOp(None)
    monkeypatch.setattr(migration, "op", fake)
    migration._restore_timeout("lock_timeout", None)
    migration._restore_timeout("statement_timeout", "")

    assert fake.calls == [
        ("execute", "SET LOCAL lock_timeout = DEFAULT"),
        ("execute", "SET LOCAL statement_timeout = DEFAULT"),
    ]
