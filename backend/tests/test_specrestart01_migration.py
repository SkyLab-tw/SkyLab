"""specrestart01: ``spec_change_requests.apply_restart_pending`` 的升／降版。

用記錄用的 ``op`` 替身檢查產生的 DDL，不需要 PostgreSQL；真正的資料庫
升版由部署流程驗證。
"""

from __future__ import annotations

from app.alembic.versions import specrestart01_apply_restart_pending as migration


class _RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _run(monkeypatch, existing: bool, func) -> _RecordingOp:
    fake = _RecordingOp()
    monkeypatch.setattr(migration, "op", fake)
    monkeypatch.setattr(
        migration,
        "_has_column",
        lambda table, column: (
            existing and (table, column) == (migration._TABLE, migration._COLUMN)
        ),
    )
    func()
    return fake


def test_revision_chain() -> None:
    assert migration.revision == "specrestart01"
    assert migration.down_revision == "oplease03_legacy_backfill"


def test_upgrade_adds_not_null_boolean_with_false_default(monkeypatch) -> None:
    fake = _run(monkeypatch, False, migration.upgrade)

    assert len(fake.calls) == 1
    name, args, _kwargs = fake.calls[0]
    assert name == "add_column"
    assert args[0] == "spec_change_requests"
    column = args[1]
    assert column.name == "apply_restart_pending"
    assert column.nullable is False
    assert str(column.server_default.arg) == "false"


def test_upgrade_skips_column_left_by_partial_run(monkeypatch) -> None:
    fake = _run(monkeypatch, True, migration.upgrade)
    assert fake.calls == []


def test_downgrade_drops_only_existing_column(monkeypatch) -> None:
    fake = _run(monkeypatch, True, migration.downgrade)
    assert fake.calls == [
        ("drop_column", ("spec_change_requests", "apply_restart_pending"), {})
    ]

    fake = _run(monkeypatch, False, migration.downgrade)
    assert fake.calls == []
