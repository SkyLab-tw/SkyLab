"""tjsrc01 修復共用評分表：只用 tjpg01 就有的欄位，不碰後來的欄位。

用 tjp01 期結構建表（沒有 teaching_class_week_id、active_artifact_set_id、
trashed_at 等後來才加的欄位），確認兩個對話共用同一份評分表時修復照常
完成：第一個對話保留原檔，後來的對話各拿到一份複製。
"""

from __future__ import annotations

import importlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = importlib.import_module(
    "app.alembic.versions.tjsrc01_isolate_teacher_judge_session_rubrics"
)

_NOW = datetime(2026, 8, 26, tzinfo=timezone.utc)


def _make_engine() -> sa.Engine:
    metadata = sa.MetaData()
    sa.Table(
        "teacher_judge_sessions",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("teaching_class_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("selected_file_id", sa.Uuid()),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pinned_at", sa.DateTime(timezone=True)),
    )
    sa.Table(
        "teacher_judge_files",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("teaching_class_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_by", sa.Uuid()),
        sa.Column("original_filename", sa.String(255)),
        sa.Column("file_hash", sa.String(64)),
        sa.Column("template_key", sa.String(50), nullable=False),
        sa.Column("source_type", sa.String(20), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=False),
        sa.Column("environment_keys", sa.JSON(), nullable=False),
        sa.Column("analysis_revision", sa.Integer(), nullable=False),
        sa.Column("analysis_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    engine = sa.create_engine("sqlite://")
    metadata.create_all(engine)
    return engine


def _seed(
    engine,
    *,
    source_type="uploaded",
    original_filename="rubric.xlsx",
    file_hash="abc123",
    display_name="期末檢查表",
):
    """一份來源檔與兩個共用它的對話；回傳 (source_id, [session_ids])。"""
    class_id = uuid.uuid4()
    source_id = uuid.uuid4()
    session_ids = [uuid.uuid4(), uuid.uuid4()]
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO teacher_judge_files "
                "(id, teaching_class_id, uploaded_by, original_filename, file_hash, "
                "template_key, source_type, display_name, environment_keys, "
                "analysis_revision, analysis_json, status, created_at, updated_at) "
                "VALUES (:id, :class_id, NULL, :filename, :file_hash, 'linux', "
                ":source_type, :display_name, :keys, 1, :analysis, 'active', "
                ":now, :now)"
            ),
            {
                "id": source_id.hex,
                "class_id": class_id.hex,
                "filename": original_filename,
                "file_hash": file_hash,
                "source_type": source_type,
                "display_name": display_name,
                "keys": '["linux"]',
                "analysis": '{"items": []}',
                "now": _NOW.isoformat(),
            },
        )
        for index, session_id in enumerate(session_ids):
            # 第一個對話較早建立：修復時它保留原檔，後來的對話拿到複製
            created_at = _NOW if index == 0 else _NOW + timedelta(hours=1)
            connection.execute(
                sa.text(
                    "INSERT INTO teacher_judge_sessions "
                    "(id, teaching_class_id, title, status, selected_file_id, "
                    "summary, created_by, created_at, updated_at, last_activity_at, "
                    "pinned_at) VALUES (:id, :class_id, :title, 'active', :file_id, "
                    "'', :created_by, :created_at, :now, :now, NULL)"
                ),
                {
                    "id": session_id.hex,
                    "class_id": class_id.hex,
                    "title": f"對話 {index + 1}",
                    "file_id": source_id.hex,
                    "created_by": uuid.uuid4().hex,
                    "created_at": created_at.isoformat(),
                    "now": _NOW.isoformat(),
                },
            )
    return class_id, source_id, session_ids


def _selected_file_ids(engine, session_ids):
    with engine.connect() as connection:
        return {
            row[0]: row[1]
            for row in connection.execute(
                sa.text(
                    "SELECT id, selected_file_id FROM teacher_judge_sessions "
                    "WHERE id IN :ids"
                ).bindparams(sa.bindparam("ids", expanding=True)),
                {"ids": [session_id.hex for session_id in session_ids]},
            )
        }


def _file_row(engine, file_id):
    with engine.connect() as connection:
        row = (
            connection.execute(
                sa.text(
                    "SELECT teaching_class_id, uploaded_by, original_filename, "
                    "file_hash, template_key, source_type, display_name, "
                    "environment_keys, analysis_revision, analysis_json, status, "
                    "created_at, updated_at FROM teacher_judge_files WHERE id = :id"
                ),
                {"id": file_id.hex if isinstance(file_id, uuid.UUID) else file_id},
            )
            .mappings()
            .first()
        )
    assert row is not None
    result = dict(row)
    for key in ("created_at", "updated_at"):
        if result[key] is not None:
            result[key] = datetime.fromisoformat(result[key])
    for key in ("environment_keys", "analysis_json"):
        if isinstance(result[key], str):
            result[key] = json.loads(result[key])
    return result


def _file_count(engine) -> int:
    with engine.connect() as connection:
        return connection.execute(
            sa.text("SELECT count(*) FROM teacher_judge_files")
        ).scalar_one()


def test_upgrade_isolates_shared_rubric_on_old_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _make_engine()
    class_id, source_id, session_ids = _seed(engine)
    monkeypatch.setattr(migration, "_DATA_ROOT", tmp_path)
    with engine.connect() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        connection.commit()

    selected = _selected_file_ids(engine, session_ids)
    assert selected[session_ids[0].hex] == source_id.hex
    assert selected[session_ids[1].hex] != source_id.hex
    assert _file_count(engine) == 2


def test_uploaded_clone_copies_bytes_and_renames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _make_engine()
    class_id, source_id, session_ids = _seed(engine)
    (tmp_path / f"{source_id}.xlsx").write_bytes(b"rubric-bytes")
    monkeypatch.setattr(migration, "_DATA_ROOT", tmp_path)
    with engine.connect() as connection:
        migration._repair_duplicate_sources(connection)
        connection.commit()

    selected = _selected_file_ids(engine, session_ids)
    clone_id = selected[session_ids[1].hex]
    clone = _file_row(engine, clone_id)
    assert clone["original_filename"] == "rubric (2).xlsx"
    assert clone["file_hash"] == "abc123"
    assert clone["source_type"] == "uploaded"
    assert clone["display_name"] == "期末檢查表（副本）"
    assert clone["environment_keys"] == ["linux"]
    assert clone["analysis_json"] == {"items": []}
    assert clone["analysis_revision"] == 1
    assert clone["status"] == "active"
    assert clone["teaching_class_id"] == class_id.hex
    # 磁碟路徑用 UUID 物件的字串形式（帶破折號），與 file_service 一致
    assert (tmp_path / f"{uuid.UUID(clone_id)}.xlsx").read_bytes() == b"rubric-bytes"


def test_uploaded_clone_without_bytes_falls_back_to_structured_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _make_engine()
    class_id, source_id, session_ids = _seed(engine)
    monkeypatch.setattr(migration, "_DATA_ROOT", tmp_path)
    with engine.connect() as connection:
        migration._repair_duplicate_sources(connection)
        connection.commit()

    selected = _selected_file_ids(engine, session_ids)
    clone = _file_row(engine, selected[session_ids[1].hex])
    assert clone["original_filename"] is None
    assert clone["file_hash"] is None
    assert clone["source_type"] == "created"
    assert clone["display_name"] == "期末檢查表（副本）"
    # SQLite 儲存的 DateTime 沒有時區，沿用來源的 updated_at 仍應相符
    assert clone["updated_at"].replace(tzinfo=None) == _NOW.replace(tzinfo=None)
    assert list(tmp_path.iterdir()) == []


def test_created_source_clones_without_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _make_engine()
    class_id, source_id, session_ids = _seed(
        engine,
        source_type="created",
        original_filename=None,
        file_hash=None,
        display_name="手寫檢查表",
    )
    monkeypatch.setattr(migration, "_DATA_ROOT", tmp_path)
    with engine.connect() as connection:
        migration._repair_duplicate_sources(connection)
        connection.commit()

    selected = _selected_file_ids(engine, session_ids)
    clone = _file_row(engine, selected[session_ids[1].hex])
    assert clone["source_type"] == "created"
    assert clone["original_filename"] is None
    assert clone["file_hash"] is None
    assert clone["display_name"] == "手寫檢查表（副本）"
    assert list(tmp_path.iterdir()) == []


def test_files_table_status_renders_without_varchar_cast() -> None:
    """status 欄位要是資料庫的 enum 型別，psycopg 編譯的 INSERT 不可帶 ::VARCHAR。"""
    from sqlalchemy.dialects.postgresql.psycopg import dialect as psycopg_dialect

    statement = (
        migration._files_table().insert().values(id=uuid.uuid4(), status="active")
    )
    compiled = str(statement.compile(dialect=psycopg_dialect()))
    assert "%(status)s" in compiled
    assert "status)s::VARCHAR" not in compiled


def test_uploaded_clone_without_bytes_truncates_long_display_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _make_engine()
    class_id, source_id, session_ids = _seed(engine, display_name="長" * 255)
    monkeypatch.setattr(migration, "_DATA_ROOT", tmp_path)
    with engine.connect() as connection:
        migration._repair_duplicate_sources(connection)
        connection.commit()

    selected = _selected_file_ids(engine, session_ids)
    clone = _file_row(engine, selected[session_ids[1].hex])
    assert len(clone["display_name"]) <= 255
    assert clone["display_name"].endswith("（副本）")


def test_no_duplicates_leaves_rows_untouched() -> None:
    engine = _make_engine()
    class_id, source_id, session_ids = _seed(engine)
    with engine.connect() as connection:
        connection.execute(
            sa.text(
                "UPDATE teacher_judge_sessions SET selected_file_id = NULL "
                "WHERE id = :id"
            ),
            {"id": session_ids[1].hex},
        )
        connection.commit()
        migration._repair_duplicate_sources(connection)
        connection.commit()
    assert _file_count(engine) == 1
    assert _selected_file_ids(engine, session_ids) == {
        session_ids[0].hex: source_id.hex,
        session_ids[1].hex: None,
    }
