"""tjsub03 合併回報：完成項目取聯集時，ready_at 也要跟著重算。

同一學生在同一對話有多筆回報（不同版本腳本）時，保留最近更新的那筆。
保留筆當時只完成部分項目、ready_at 為空，但舊筆已全部完成時，合併後
項目已湊齊，ready_at 應沿用那組最大的 ready_at，否則老師端會把已完成的
學生顯示成部分完成。
"""

from __future__ import annotations

import importlib
import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = importlib.import_module(
    "app.alembic.versions.tjsub03_submission_per_session"
)

_T0 = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
_T1 = datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc)
_T2 = datetime(2026, 10, 3, 9, 0, tzinfo=timezone.utc)


def _make_engine() -> sa.Engine:
    metadata = sa.MetaData()
    sa.Table(
        "teacher_judge_student_submissions",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("artifact_id", sa.Uuid()),
        sa.Column("session_id", sa.Uuid()),
        sa.Column("student_id", sa.Uuid()),
        sa.Column("ready_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
    )
    sa.Table(
        "teacher_judge_submission_items",
        metadata,
        sa.Column(
            "submission_id",
            sa.Uuid(),
            sa.ForeignKey("teacher_judge_student_submissions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("item_id", sa.String(), primary_key=True),
    )
    engine = sa.create_engine("sqlite://")

    @sa.event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    metadata.create_all(engine)
    return engine


def _add(
    engine,
    submission_id,
    *,
    session_id,
    student_id,
    items,
    ready_at,
    updated_at,
    artifact_id=None,
):
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO teacher_judge_student_submissions "
                "(id, artifact_id, session_id, student_id, ready_at, "
                "created_at, updated_at) VALUES (:id, :artifact_id, :session_id, "
                ":student_id, :ready_at, :updated_at, :updated_at)"
            ),
            {
                "id": str(submission_id),
                "artifact_id": str(artifact_id or uuid.uuid4()),
                "session_id": str(session_id) if session_id else None,
                "student_id": str(student_id),
                "ready_at": ready_at.isoformat() if ready_at else None,
                "updated_at": updated_at.isoformat(),
            },
        )
        for item_id in items:
            connection.execute(
                sa.text(
                    "INSERT INTO teacher_judge_submission_items "
                    "(submission_id, item_id) VALUES (:submission_id, :item_id)"
                ),
                {"submission_id": str(submission_id), "item_id": item_id},
            )


def _run_merge(engine) -> None:
    with engine.connect() as connection:
        migration.op = Operations(MigrationContext.configure(connection))
        migration._merge_duplicate_submissions()
        connection.commit()


def _rows(engine):
    with engine.connect() as connection:
        submissions = {
            row[0]: datetime.fromisoformat(row[1]) if row[1] else None
            for row in connection.execute(
                sa.text("SELECT id, ready_at FROM teacher_judge_student_submissions")
            )
        }
        items = {}
        for submission_id, item_id in connection.execute(
            sa.text("SELECT submission_id, item_id FROM teacher_judge_submission_items")
        ):
            items.setdefault(submission_id, set()).add(item_id)
    return submissions, items


def test_merge_restores_ready_at_when_older_row_was_complete() -> None:
    engine = _make_engine()
    session_id, student_id = uuid.uuid4(), uuid.uuid4()
    older, newer = uuid.uuid4(), uuid.uuid4()
    _add(
        engine,
        older,
        session_id=session_id,
        student_id=student_id,
        items=["a", "b"],
        ready_at=_T1,
        updated_at=_T0,
    )
    _add(
        engine,
        newer,
        session_id=session_id,
        student_id=student_id,
        items=["a"],
        ready_at=None,
        updated_at=_T2,
    )
    _run_merge(engine)

    submissions, items = _rows(engine)
    assert set(submissions) == {str(newer)}
    assert items == {str(newer): {"a", "b"}}
    assert submissions[str(newer)] == _T1


def test_merge_keeps_existing_ready_at_on_kept_row() -> None:
    engine = _make_engine()
    session_id, student_id = uuid.uuid4(), uuid.uuid4()
    older, newer = uuid.uuid4(), uuid.uuid4()
    _add(
        engine,
        older,
        session_id=session_id,
        student_id=student_id,
        items=["a", "b"],
        ready_at=_T2,
        updated_at=_T0,
    )
    _add(
        engine,
        newer,
        session_id=session_id,
        student_id=student_id,
        items=["a", "b"],
        ready_at=_T1,
        updated_at=_T2,
    )
    _run_merge(engine)

    submissions, items = _rows(engine)
    assert set(submissions) == {str(newer)}
    assert items == {str(newer): {"a", "b"}}
    assert submissions[str(newer)] == _T1


def test_merge_leaves_ready_at_null_when_no_row_was_ready() -> None:
    engine = _make_engine()
    session_id, student_id = uuid.uuid4(), uuid.uuid4()
    older, newer = uuid.uuid4(), uuid.uuid4()
    _add(
        engine,
        older,
        session_id=session_id,
        student_id=student_id,
        items=["a"],
        ready_at=None,
        updated_at=_T0,
    )
    _add(
        engine,
        newer,
        session_id=session_id,
        student_id=student_id,
        items=["b"],
        ready_at=None,
        updated_at=_T2,
    )
    _run_merge(engine)

    submissions, items = _rows(engine)
    assert set(submissions) == {str(newer)}
    assert items == {str(newer): {"a", "b"}}
    assert submissions[str(newer)] is None


def test_merge_ignores_rows_without_session() -> None:
    engine = _make_engine()
    student_id = uuid.uuid4()
    first, second = uuid.uuid4(), uuid.uuid4()
    _add(
        engine,
        first,
        session_id=None,
        student_id=student_id,
        items=["a"],
        ready_at=_T1,
        updated_at=_T0,
    )
    _add(
        engine,
        second,
        session_id=None,
        student_id=student_id,
        items=["b"],
        ready_at=None,
        updated_at=_T2,
    )
    _run_merge(engine)

    submissions, items = _rows(engine)
    assert set(submissions) == {str(first), str(second)}
    assert items == {str(first): {"a"}, str(second): {"b"}}
    assert submissions[str(first)] == _T1
