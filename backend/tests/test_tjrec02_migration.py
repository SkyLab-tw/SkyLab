"""tjrec02：已經升過舊版 tjrec01 的資料庫要補兩件事。

複合外鍵 ``fk_teacher_judge_batches_session_same_class`` 要刪掉重建，
讓它排在單欄 SET NULL 外鍵之後；``teacher_judge_run_targets`` 上被舊版
回填寫成 NULL 的 exit_code 0，要從 run 的原始 JSON 補回。兩件事都可以用
SQLite 記憶體資料庫（資料修正）或 mock engine（DDL 產生）驗證，不需要
PostgreSQL。
"""

from __future__ import annotations

import importlib
import uuid

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = importlib.import_module(
    "app.alembic.versions.tjrec02_batch_fk_and_exit_code"
)


def _make_tables(metadata: sa.MetaData) -> tuple[sa.Table, sa.Table]:
    runs = sa.Table(
        "teacher_judge_script_runs",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("target_snapshot_json", sa.JSON()),
        sa.Column("target_results_json", sa.JSON()),
    )
    targets = sa.Table(
        "teacher_judge_run_targets",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid()),
        sa.Column("target_key", sa.String()),
        sa.Column("exit_code", sa.Integer()),
    )
    return runs, targets


def _setup(monkeypatch: pytest.MonkeyPatch, connection: sa.Connection) -> None:
    monkeypatch.setattr(
        migration, "op", Operations(MigrationContext.configure(connection))
    )


def _add_target(
    connection: sa.Connection, targets: sa.Table, run_id: uuid.UUID, key: str, exit_code
) -> uuid.UUID:
    target_id = uuid.uuid4()
    connection.execute(
        targets.insert().values(
            id=target_id, run_id=run_id, target_key=key, exit_code=exit_code
        )
    )
    return target_id


def _exit_codes(connection: sa.Connection, targets: sa.Table) -> dict[str, object]:
    return {
        str(row["id"]): row["exit_code"]
        for row in connection.execute(sa.select(targets)).mappings()
    }


def test_revision_chain() -> None:
    assert migration.revision == "tjrec02"
    assert migration.down_revision == "envdraft01"


def test_restore_zero_exit_codes_from_original_json(monkeypatch) -> None:
    metadata = sa.MetaData()
    runs, targets = _make_tables(metadata)
    engine = sa.create_engine("sqlite://")
    metadata.create_all(engine)

    students = {name: str(uuid.uuid4()) for name in range(1, 11)}
    with engine.begin() as connection:
        _setup(monkeypatch, connection)
        run_id = uuid.uuid4()
        connection.execute(
            runs.insert().values(
                id=run_id,
                target_snapshot_json={
                    "targets": [
                        # 被結果文件覆寫：結果文件說 exit_code 是 1，不可補
                        {
                            "vmid": 108,
                            "student_id": students[8],
                            "exit_code": 0,
                        },
                        # 只在快照裡：快照的 0 也要補回
                        {"vmid": 109, "student_id": students[9], "exit_code": 0},
                    ],
                    "preflight_results": [
                        {"vmid": 110, "student_id": students[10], "exit_code": 0},
                    ],
                },
                target_results_json={
                    "targets": [
                        {"vmid": 101, "student_id": students[1], "exit_code": 0},
                        {"vmid": 102, "student_id": students[2], "exit_code": "0"},
                        {"vmid": 103, "student_id": students[3], "exit_code": 1},
                        {"vmid": 104, "student_id": students[4], "exit_code": "1"},
                        {"vmid": 105, "student_id": students[5]},
                        {"vmid": 106, "student_id": students[6], "exit_code": True},
                        {"vmid": 107, "student_id": students[7], "exit_code": 0},
                        # 覆寫快照裡的 0：結果文件是 1
                        {"vmid": 108, "student_id": students[8], "exit_code": 1},
                        # 沒有對應的目標列
                        {"vmid": 999, "student_id": str(uuid.uuid4()), "exit_code": 0},
                    ]
                },
            )
        )
        ids = {
            f"student:{students[1]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[1]}:node:", None
            ),
            f"student:{students[2]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[2]}:node:", None
            ),
            f"student:{students[3]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[3]}:node:", None
            ),
            f"student:{students[4]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[4]}:node:", None
            ),
            f"student:{students[5]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[5]}:node:", None
            ),
            f"student:{students[6]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[6]}:node:", None
            ),
            # 已經有值（不為 NULL）的列不動
            f"student:{students[7]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[7]}:node:", 2
            ),
            f"student:{students[8]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[8]}:node:", None
            ),
            f"student:{students[9]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[9]}:node:", None
            ),
            f"student:{students[10]}:node:": _add_target(
                connection, targets, run_id, f"student:{students[10]}:node:", None
            ),
        }

        # 格式不對的原始 JSON：跳過，不補
        bad_run = uuid.uuid4()
        connection.execute(
            runs.insert().values(
                id=bad_run,
                target_snapshot_json={},
                target_results_json="not a document",
            )
        )
        bad_id = _add_target(connection, targets, bad_run, "vmid:201", None)

        malformed_run = uuid.uuid4()
        connection.execute(
            runs.insert().values(
                id=malformed_run,
                target_snapshot_json=None,
                target_results_json={"targets": "not a list"},
            )
        )
        malformed_id = _add_target(
            connection, targets, malformed_run, "vmid:202", None
        )

        assert migration._restore_zero_exit_codes() == 4
        codes = _exit_codes(connection, targets)
        assert codes[str(ids[f"student:{students[1]}:node:"])] == 0
        assert codes[str(ids[f"student:{students[2]}:node:"])] == 0
        assert codes[str(ids[f"student:{students[3]}:node:"])] is None
        assert codes[str(ids[f"student:{students[4]}:node:"])] is None
        assert codes[str(ids[f"student:{students[5]}:node:"])] is None
        assert codes[str(ids[f"student:{students[6]}:node:"])] is None
        assert codes[str(ids[f"student:{students[7]}:node:"])] == 2
        assert codes[str(ids[f"student:{students[8]}:node:"])] is None
        assert codes[str(ids[f"student:{students[9]}:node:"])] == 0
        assert codes[str(ids[f"student:{students[10]}:node:"])] == 0
        assert codes[str(bad_id)] is None
        assert codes[str(malformed_id)] is None

        # 重跑：已經補過的列不再是 NULL，第二次不動任何列
        assert migration._restore_zero_exit_codes() == 0
        assert _exit_codes(connection, targets) == codes
    engine.dispose()


def test_restore_zero_exit_codes_paginates_runs(monkeypatch) -> None:
    metadata = sa.MetaData()
    runs, targets = _make_tables(metadata)
    engine = sa.create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as connection:
        _setup(monkeypatch, connection)
        # 超過一頁（200 筆）也要全部補回
        for _ in range(205):
            run_id = uuid.uuid4()
            student_id = str(uuid.uuid4())
            connection.execute(
                runs.insert().values(
                    id=run_id,
                    target_snapshot_json={},
                    target_results_json={
                        "targets": [
                            {"vmid": 301, "student_id": student_id, "exit_code": 0}
                        ]
                    },
                )
            )
            _add_target(
                connection,
                targets,
                run_id,
                f"student:{student_id}:node:",
                None,
            )
        assert migration._restore_zero_exit_codes() == 205
        assert all(
            row["exit_code"] == 0
            for row in connection.execute(sa.select(targets)).mappings()
        )
    engine.dispose()


def test_downgrade_leaves_restored_exit_codes(monkeypatch) -> None:
    metadata = sa.MetaData()
    runs, targets = _make_tables(metadata)
    engine = sa.create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as connection:
        _setup(monkeypatch, connection)
        run_id = uuid.uuid4()
        student_id = str(uuid.uuid4())
        connection.execute(
            runs.insert().values(
                id=run_id,
                target_snapshot_json={},
                target_results_json={
                    "targets": [{"vmid": 401, "student_id": student_id, "exit_code": 0}]
                },
            )
        )
        target_id = _add_target(
            connection, targets, run_id, f"student:{student_id}:node:", None
        )
        assert migration._restore_zero_exit_codes() == 1
        migration.downgrade()
        assert _exit_codes(connection, targets)[str(target_id)] == 0
    engine.dispose()


def _capture_upgrade(monkeypatch, *, foreign_key_exists: bool) -> list[str]:
    from sqlalchemy.dialects import postgresql

    statements: list[str] = []

    def capture(sql, parameters=None) -> None:
        if isinstance(sql, str):
            statements.append(sql)
        else:
            statements.append(str(sql.compile(dialect=postgresql.dialect())))

    connection = sa.create_mock_engine("postgresql://", capture)
    monkeypatch.setattr(
        migration, "op", Operations(MigrationContext.configure(connection))
    )
    monkeypatch.setattr(
        migration, "_has_foreign_key", lambda *_args, **_kwargs: foreign_key_exists
    )
    monkeypatch.setattr(migration, "_restore_zero_exit_codes", lambda: 0)
    migration.upgrade()
    return statements


def test_upgrade_drops_and_recreates_composite_fk(monkeypatch) -> None:
    statements = _capture_upgrade(monkeypatch, foreign_key_exists=True)
    drop_index = next(
        index
        for index, statement in enumerate(statements)
        if "DROP CONSTRAINT fk_teacher_judge_batches_session_same_class" in statement
    )
    add_index = next(
        index
        for index, statement in enumerate(statements)
        if "ADD CONSTRAINT fk_teacher_judge_batches_session_same_class" in statement
    )
    assert drop_index < add_index
    add_sql = statements[add_index]
    assert "teacher_judge_run_batches" in add_sql
    assert "teacher_judge_sessions" in add_sql
    assert "(session_id, teaching_class_id)" in add_sql
    assert "(id, teaching_class_id)" in add_sql
    # 內容不變：複合外鍵維持 NO ACTION（不寫 ON DELETE）
    assert "ON DELETE" not in add_sql


def test_upgrade_creates_composite_fk_when_missing(monkeypatch) -> None:
    statements = _capture_upgrade(monkeypatch, foreign_key_exists=False)
    assert not any(
        "DROP CONSTRAINT fk_teacher_judge_batches_session_same_class" in statement
        for statement in statements
    )
    assert any(
        "ADD CONSTRAINT fk_teacher_judge_batches_session_same_class" in statement
        for statement in statements
    )
