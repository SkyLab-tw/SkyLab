"""totp01 must be re-runnable after an interrupted upgrade.

``autocommit_block`` commits the surrounding transaction when it is entered,
so it must run before any DDL: the table, seed row and columns added after
it then share a transaction with the version stamp, and a later failure
rolls both back instead of leaving the objects behind while the version
stays behind. The DDL is also guarded by existence checks (and the seed
insert uses ON CONFLICT DO NOTHING) so a partial run can be retried.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.alembic.versions import totp01_user_totp as migration

_TOTP_COLUMNS = {
    ("user", "totp_secret_encrypted"),
    ("user", "totp_enabled"),
    ("user", "totp_last_used_step"),
}


class _RecordingOp:
    def __init__(self, dialect_name: str = "postgresql") -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.autocommit_entered = 0
        self._dialect_name = dialect_name

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name=self._dialect_name))

    def get_context(self):
        owner = self

        @contextmanager
        def autocommit_block():
            owner.autocommit_entered += 1
            owner.calls.append(("autocommit_enter", (), {}))
            yield

        return SimpleNamespace(autocommit_block=autocommit_block)

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _run_upgrade(
    monkeypatch,
    existing_tables: set[str],
    existing_columns: set[tuple[str, str]],
    dialect_name: str = "postgresql",
) -> _RecordingOp:
    fake = _RecordingOp(dialect_name)
    monkeypatch.setattr(migration, "op", fake)
    monkeypatch.setattr(
        migration, "_has_table", lambda name: name in existing_tables
    )
    monkeypatch.setattr(
        migration,
        "_has_column",
        lambda table, column: (table, column) in existing_columns,
    )
    migration.upgrade()
    return fake


def _added_columns(fake: _RecordingOp) -> set[tuple[str, str]]:
    return {
        (args[0], args[1].name)
        for name, args, _kwargs in fake.calls
        if name == "add_column"
    }


def _executed(fake: _RecordingOp) -> list[str]:
    return [str(args[0]) for name, args, _kwargs in fake.calls if name == "execute"]


def _call_names(fake: _RecordingOp) -> list[str]:
    return [name for name, _args, _kwargs in fake.calls]


def test_upgrade_runs_autocommit_block_before_any_ddl(monkeypatch) -> None:
    fake = _run_upgrade(monkeypatch, set(), set())

    names = _call_names(fake)
    assert fake.autocommit_entered == 1
    assert names.index("autocommit_enter") < names.index("create_table")
    assert names.index("autocommit_enter") < names.index("add_column")
    assert [name for name, _args, _kwargs in fake.calls].count("create_table") == 1
    assert _added_columns(fake) == _TOTP_COLUMNS


def test_upgrade_adds_every_audit_value_on_postgresql(monkeypatch) -> None:
    fake = _run_upgrade(monkeypatch, set(), set())

    assert [
        statement
        for statement in _executed(fake)
        if statement.startswith("ALTER TYPE")
    ] == [
        f"ALTER TYPE auditaction ADD VALUE IF NOT EXISTS '{value}'"
        for value in migration.AUDIT_VALUES
    ]


def test_upgrade_seed_insert_is_idempotent(monkeypatch) -> None:
    fake = _run_upgrade(monkeypatch, {"auth_policy"}, set())

    inserts = [
        statement
        for statement in _executed(fake)
        if statement.startswith("INSERT INTO auth_policy")
    ]
    assert len(inserts) == 1
    assert "ON CONFLICT (id) DO NOTHING" in inserts[0]


@pytest.mark.parametrize(
    "existing_tables, existing_columns",
    [
        ({"auth_policy"}, _TOTP_COLUMNS),
        ({"auth_policy"}, {("user", "totp_enabled")}),
        (set(), _TOTP_COLUMNS),
    ],
)
def test_upgrade_skips_objects_left_by_a_partial_run(
    monkeypatch, existing_tables, existing_columns
) -> None:
    fake = _run_upgrade(monkeypatch, existing_tables, existing_columns)

    assert ("create_table" in _call_names(fake)) == (
        "auth_policy" not in existing_tables
    )
    assert _added_columns(fake) == _TOTP_COLUMNS - existing_columns
    assert fake.autocommit_entered == 1


def test_upgrade_on_other_dialects_skips_enum_but_still_adds_schema(
    monkeypatch,
) -> None:
    fake = _run_upgrade(monkeypatch, set(), set(), dialect_name="sqlite")

    assert fake.autocommit_entered == 0
    assert not any(statement.startswith("ALTER TYPE") for statement in _executed(fake))
    assert _added_columns(fake) == _TOTP_COLUMNS
    assert "create_table" in _call_names(fake)


def test_downgrade_drops_only_existing_objects(monkeypatch) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(migration, "op", fake)
    monkeypatch.setattr(migration, "_has_table", lambda name: name == "auth_policy")
    monkeypatch.setattr(
        migration,
        "_has_column",
        lambda table, column: (table, column)
        in {("user", "totp_secret_encrypted"), ("user", "totp_last_used_step")},
    )

    migration.downgrade()

    assert fake.calls == [
        ("drop_column", ("user", "totp_last_used_step"), {}),
        ("drop_column", ("user", "totp_secret_encrypted"), {}),
        ("drop_table", ("auth_policy",), {}),
    ]


def test_downgrade_with_nothing_present_is_noop(monkeypatch) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(migration, "op", fake)
    monkeypatch.setattr(migration, "_has_table", lambda name: False)
    monkeypatch.setattr(migration, "_has_column", lambda table, column: False)

    migration.downgrade()

    assert fake.calls == []
