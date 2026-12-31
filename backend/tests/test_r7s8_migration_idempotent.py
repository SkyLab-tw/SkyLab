"""r7s8 must be re-runnable after a later migration fails.

The autocommit_block at the end of upgrade() commits the surrounding
transaction, so the section-3 columns added before it must be guarded by
existence checks; otherwise a failed upgrade leaves the columns behind
while the version stays behind, and the next run dies with
"column ... already exists".
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.alembic.versions import (
    r7s8t9u0v1w2_add_recurrence_review_auto_stop_columns as migration,
)

_SECTION_3_COLUMNS = [
    ("resources", "auto_stop_at"),
    ("resources", "auto_stop_reason"),
    ("proxmox_config", "scheduled_boot_batch_size"),
    ("proxmox_config", "scheduled_boot_batch_interval_seconds"),
    ("proxmox_config", "scheduled_boot_lead_time_minutes"),
    ("proxmox_config", "window_grace_period_minutes"),
    ("proxmox_config", "practice_session_hours"),
    ("proxmox_config", "practice_warning_minutes"),
]


class _RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.autocommit_entered = 0

    def get_bind(self):
        return SimpleNamespace()

    def get_context(self):
        owner = self

        @contextmanager
        def autocommit_block():
            owner.autocommit_entered += 1
            yield

        return SimpleNamespace(autocommit_block=autocommit_block)

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _run_upgrade(monkeypatch, existing: set[tuple[str, str]]) -> _RecordingOp:
    fake = _RecordingOp()
    monkeypatch.setattr(migration, "op", fake)
    monkeypatch.setattr(
        migration,
        "_column_exists",
        lambda _bind, table, column: (table, column) in existing,
    )
    monkeypatch.setattr(migration, "_constraint_exists", lambda *_args: True)
    migration.upgrade()
    return fake


def _added_columns(fake: _RecordingOp) -> set[tuple[str, str]]:
    return {
        (args[0], args[1].name)
        for name, args, _kwargs in fake.calls
        if name == "add_column"
    }


@pytest.mark.parametrize("existing", [set(_SECTION_3_COLUMNS), set()])
def test_section_3_columns_are_added_only_when_missing(
    monkeypatch, existing
) -> None:
    fake = _run_upgrade(monkeypatch, existing)
    added = _added_columns(fake)
    assert added.isdisjoint(existing & set(_SECTION_3_COLUMNS))
    assert set(_SECTION_3_COLUMNS) - set(existing) <= added


def test_section_3_columns_present_from_partial_upgrade_are_skipped(
    monkeypatch,
) -> None:
    """A previous run committed these columns but the version rolled back."""
    fake = _run_upgrade(monkeypatch, set(_SECTION_3_COLUMNS))
    assert _added_columns(fake).isdisjoint(_SECTION_3_COLUMNS)
    assert fake.autocommit_entered == 1
