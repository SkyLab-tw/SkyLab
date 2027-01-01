"""Keep one private rubric source per Teacher Judge session.

Revision ID: tjsrc01_session_rubric_isolate
Revises: tjpg01_postgresql_commands
Create Date: 2026-08-26
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "tjsrc01_session_rubric_isolate"
down_revision = "tjpg01_postgresql_commands"
branch_labels = None
depends_on = None

logger = logging.getLogger(__name__)

# 磁碟上的評分表位置，與 file_service 的 DATA_ROOT 相同（以 repo 根目錄為基準）。
_DATA_ROOT = Path(__file__).resolve().parents[4] / "data" / "teacher-judge" / "files"
# ``original_filename`` 與 ``display_name`` 的欄位上限（VARCHAR(255)）。
_MAX_NAME_LENGTH = 255
_COPY_SUFFIX = "（副本）"


def _index_exists(table_name: str, index_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(index["name"] == index_name for index in inspector.get_indexes(table_name))


def _sessions_table() -> sa.Table:
    """只列 tjpg01 就已經存在的欄位。

    刻意不用現行 ORM 模型：後來才加的欄位（``teaching_class_week_id``、
    ``summary_through_*``、``active_artifact_set_id``、``trashed_at``…）在
    這支 migration 執行的資料庫上還不存在，用整列查詢會直接失敗。
    """
    return sa.table(
        "teacher_judge_sessions",
        sa.column("id", sa.Uuid()),
        sa.column("selected_file_id", sa.Uuid()),
        sa.column("created_by", sa.Uuid()),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )


def _files_table() -> sa.Table:
    return sa.table(
        "teacher_judge_files",
        sa.column("id", sa.Uuid()),
        sa.column("teaching_class_id", sa.Uuid()),
        sa.column("uploaded_by", sa.Uuid()),
        sa.column("original_filename", sa.String()),
        sa.column("file_hash", sa.String()),
        sa.column("template_key", sa.String()),
        sa.column("source_type", sa.String()),
        sa.column("display_name", sa.String()),
        sa.column("environment_keys", sa.JSON()),
        sa.column("analysis_revision", sa.Integer()),
        sa.column("analysis_json", sa.JSON()),
        # 資料庫欄位是 tjfl01 建立的 PostgreSQL enum；用 String 宣告時 psycopg
        # 會把 INSERT 參數寫成 ::VARCHAR，PostgreSQL 會拒絕。
        sa.column(
            "status",
            postgresql.ENUM(
                "active",
                "replaced",
                name="teacherjudgefilestatus",
                create_type=False,
            ),
        ),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _append_suffix_within_limit(value: str, suffix: str) -> str:
    if len(value) + len(suffix) <= _MAX_NAME_LENGTH:
        return f"{value}{suffix}"
    return f"{value[: max(0, _MAX_NAME_LENGTH - len(suffix)) ]}{suffix}"


def _stored_path(file_id: uuid.UUID, original_filename: str) -> Path:
    return _DATA_ROOT / f"{file_id}{Path(original_filename).suffix.lower()}"


def _temp_path(file_id: uuid.UUID, original_filename: str) -> Path:
    return _DATA_ROOT / f"{file_id}{Path(original_filename).suffix.lower()}.tmp"


def _unlink_if_exists(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        logger.warning("Failed to remove Teacher Judge file path: %s", path)


def _copy_filename(bind, teaching_class_id, original_filename: str) -> str:
    path = Path(original_filename)
    stem = path.stem or "rubric"
    suffix = path.suffix
    files = _files_table()
    existing = {
        name
        for name in bind.execute(
            sa.select(files.c.original_filename).where(
                files.c.teaching_class_id == teaching_class_id
            )
        ).scalars()
        if name
    }
    for index in range(2, 1000):
        suffix_part = f" ({index})"
        stem_budget = _MAX_NAME_LENGTH - len(suffix) - len(suffix_part)
        truncated_stem = stem[:stem_budget] if stem_budget > 0 else ""
        candidate = f"{truncated_stem}{suffix_part}{suffix}"
        if candidate not in existing:
            return candidate
    raise RuntimeError(f"Copy filename exhausted for {original_filename!r}")


def _insert_clone(bind, *, source, created_by, original_filename, file_hash,
                  source_type, display_name, updated_at) -> uuid.UUID:
    files = _files_table()
    clone_id = uuid.uuid4()
    bind.execute(
        files.insert().values(
            id=clone_id,
            teaching_class_id=source["teaching_class_id"],
            uploaded_by=created_by,
            original_filename=original_filename,
            file_hash=file_hash,
            template_key=source["template_key"],
            source_type=source_type,
            display_name=display_name,
            environment_keys=list(
                source["environment_keys"] or [source["template_key"]]
            ),
            analysis_revision=1,
            analysis_json=deepcopy(source["analysis_json"]),
            status="active",
            created_at=_now(),
            updated_at=updated_at,
        )
    )
    return clone_id


def _clone_without_original_bytes(bind, source, created_by) -> uuid.UUID:
    """Preserve a duplicated rubric when an old upload's bytes are missing."""
    return _insert_clone(
        bind,
        source=source,
        created_by=created_by,
        original_filename=None,
        file_hash=None,
        source_type="created",
        display_name=_append_suffix_within_limit(
            source["display_name"] or source["original_filename"] or "評分表",
            _COPY_SUFFIX,
        ),
        updated_at=source["updated_at"],
    )


def _clone_file(bind, source, created_by) -> uuid.UUID:
    """Clone a rubric asset, including upload bytes when available.

    Mirrors ``file_service.clone_file_asset`` without importing the app:
    uploaded bytes are copied to the clone's storage path, and a missing
    original falls back to the structured copy.  Database changes are left
    to the caller's transaction; any staged file is removed if writing fails.
    """
    now = _now()
    if source["source_type"] == "uploaded":
        if not source["original_filename"] or not source["file_hash"]:
            raise RuntimeError(
                "Uploaded rubric is missing clone info: "
                f"{source['id']}"
            )
        source_path = _stored_path(source["id"], source["original_filename"])
        if not source_path.is_file():
            return _clone_without_original_bytes(bind, source, created_by)
        copied_filename = _copy_filename(
            bind,
            source["teaching_class_id"],
            source["original_filename"],
        )
    else:
        copied_filename = None
    display_name = (
        source["display_name"] or source["original_filename"] or "檢查表"
    )
    clone_id = _insert_clone(
        bind,
        source=source,
        created_by=created_by,
        original_filename=copied_filename,
        file_hash=source["file_hash"],
        source_type=source["source_type"],
        display_name=_append_suffix_within_limit(display_name, _COPY_SUFFIX),
        updated_at=now,
    )
    if source["source_type"] != "uploaded":
        return clone_id

    assert copied_filename is not None
    final_path = _stored_path(clone_id, copied_filename)
    temp_path = _temp_path(clone_id, copied_filename)
    try:
        _DATA_ROOT.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, temp_path)
        os.replace(temp_path, final_path)
    except Exception:
        _unlink_if_exists(temp_path)
        _unlink_if_exists(final_path)
        raise
    return clone_id


def _repair_duplicate_sources(bind) -> None:
    """Copy legacy shared rows before adding the one-to-one unique index."""
    sessions = _sessions_table()
    files = _files_table()
    duplicate_file_ids = bind.execute(
        sa.select(sessions.c.selected_file_id)
        .where(sessions.c.selected_file_id.is_not(None))
        .group_by(sessions.c.selected_file_id)
        .having(sa.func.count() > 1)
    ).scalars().all()
    for file_id in duplicate_file_ids:
        session_rows = bind.execute(
            sa.select(sessions.c.id, sessions.c.created_by)
            .where(sessions.c.selected_file_id == file_id)
            .order_by(sessions.c.created_at, sessions.c.id)
        ).mappings().all()
        source = bind.execute(
            sa.select(files).where(files.c.id == file_id)
        ).mappings().first()
        if source is None or len(session_rows) < 2:
            continue
        for duplicate in session_rows[1:]:
            clone_id = _clone_file(bind, source, duplicate["created_by"])
            bind.execute(
                sa.update(sessions)
                .where(sessions.c.id == duplicate["id"])
                .values(selected_file_id=clone_id)
            )


def upgrade() -> None:
    bind = op.get_bind()
    _repair_duplicate_sources(bind)
    if not _index_exists(
        "teacher_judge_sessions", "uq_teacher_judge_sessions_selected_file"
    ):
        op.create_index(
            "uq_teacher_judge_sessions_selected_file",
            "teacher_judge_sessions",
            ["selected_file_id"],
            unique=True,
            postgresql_where=sa.text("selected_file_id IS NOT NULL"),
            sqlite_where=sa.text("selected_file_id IS NOT NULL"),
        )


def downgrade() -> None:
    if _index_exists(
        "teacher_judge_sessions", "uq_teacher_judge_sessions_selected_file"
    ):
        op.drop_index(
            "uq_teacher_judge_sessions_selected_file",
            table_name="teacher_judge_sessions",
        )
