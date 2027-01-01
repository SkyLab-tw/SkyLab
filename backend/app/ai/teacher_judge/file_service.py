"""Teacher Judge uploaded rubric file lifecycle service."""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from fastapi import HTTPException
from sqlalchemy import exists, update
from sqlalchemy.engine import CursorResult
from sqlmodel import Session, col, desc, select

from app.ai.teacher_judge.check_plan_contract import analysis_write_issues
from app.ai.teacher_judge.machine_context import (
    load_class_machine_nodes,
    peer_node_keys_from_snapshot,
    rubric_item_machine_issues,
    target_node_keys_from_snapshot,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeFilePublic,
    TeacherJudgeFileSourceTypeLiteral,
    TeacherJudgeRubricAnalysis,
)
from app.ai.teacher_judge.template_command_service import SUPPORTED_TEMPLATE_KEYS
from app.core.i18n import t
from app.models.base import get_datetime_utc as _now
from app.models.teacher_judge_file import TeacherJudgeFile, TeacherJudgeFileStatus
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_session import (
    TeacherJudgeSession,
    TeacherJudgeSessionStatus,
)
from app.models.trash import with_trashed

DATA_ROOT = Path(__file__).resolve().parents[4] / "data" / "teacher-judge" / "files"
logger = logging.getLogger(__name__)

# ``original_filename`` 與 ``display_name`` 的欄位上限（VARCHAR(255)）。
_MAX_NAME_LENGTH = 255
_COPY_SUFFIX = "（副本）"


def _append_suffix_within_limit(value: str, suffix: str) -> str:
    if len(value) + len(suffix) <= _MAX_NAME_LENGTH:
        return f"{value}{suffix}"
    return f"{value[: max(0, _MAX_NAME_LENGTH - len(suffix)) ]}{suffix}"


@dataclass(frozen=True)
class FileDeleteStage:
    """Filesystem paths moved aside while a file row is deleted transactionally."""

    path: Path | None
    deleted_path: Path | None


def _suffix(filename: str) -> str:
    return Path(filename).suffix.lower()


def _stored_path(file_id: uuid.UUID, original_filename: str) -> Path:
    return DATA_ROOT / f"{file_id}{_suffix(original_filename)}"


def _temp_path(file_id: uuid.UUID, original_filename: str) -> Path:
    return DATA_ROOT / f"{file_id}{_suffix(original_filename)}.tmp"


def _deleted_path(file_id: uuid.UUID, original_filename: str) -> Path:
    return DATA_ROOT / f"{file_id}{_suffix(original_filename)}.deleted"


def _unlink_if_exists(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        logger.warning("Failed to remove Teacher Judge file path: %s", path)


def _file_to_public(file: TeacherJudgeFile) -> TeacherJudgeFilePublic:
    return TeacherJudgeFilePublic(
        id=str(file.id),
        teaching_class_id=str(file.teaching_class_id),
        uploaded_by=str(file.uploaded_by) if file.uploaded_by else None,
        original_filename=file.original_filename,
        file_hash=file.file_hash,
        template_key=file.template_key,
        source_type=cast(TeacherJudgeFileSourceTypeLiteral, file.source_type),
        display_name=file.display_name or file.original_filename or "檢查表",
        environment_keys=list(file.environment_keys or [file.template_key]),
        analysis_revision=file.analysis_revision,
        analysis_json=file.analysis_json,
        status=file.status.value,
        created_at=file.created_at.isoformat(),
        updated_at=file.updated_at.isoformat(),
    )


def _copy_filename(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    original_filename: str,
) -> str:
    path = Path(original_filename)
    stem = path.stem or "rubric"
    suffix = path.suffix
    existing = set(
        session.exec(
            select(TeacherJudgeFile.original_filename).where(
                TeacherJudgeFile.teaching_class_id == teaching_class_id
            )
        ).all()
    )
    for index in range(2, 1000):
        suffix_part = f" ({index})"
        stem_budget = _MAX_NAME_LENGTH - len(suffix) - len(suffix_part)
        truncated_stem = stem[:stem_budget] if stem_budget > 0 else ""
        candidate = f"{truncated_stem}{suffix_part}{suffix}"
        if candidate not in existing:
            return candidate
    raise HTTPException(status_code=409, detail=t("file.copy_name_exhausted"))


def _file_snapshot(file: TeacherJudgeFile | None) -> dict[str, Any]:
    if file is None:
        return {}
    return {
        "id": str(file.id),
        "original_filename": file.original_filename,
        "file_hash": file.file_hash,
        "template_key": file.template_key,
        "status": file.status.value,
        "created_at": file.created_at.isoformat(),
        "updated_at": file.updated_at.isoformat(),
    }


def held_by_trashed_session(session: Session, file_id: uuid.UUID) -> bool:
    """這份檢查表是不是資源回收桶裡某個對話的評分來源。

    來源檔是對話私有的（唯一索引連回收桶裡的對話也算），對話在回收桶時，
    它的來源檔也當作不存在：不列出、不能下載或修改、別的對話不能拿去用。
    """
    return (
        session.exec(
            with_trashed(
                select(TeacherJudgeSession.id)
                .where(
                    TeacherJudgeSession.selected_file_id == file_id,
                    col(TeacherJudgeSession.trashed_at).is_not(None),
                )
                .limit(1)
            )
        ).first()
        is not None
    )


def held_by_archived_session(session: Session, file_id: uuid.UUID) -> bool:
    """持有這份檢查表的對話是否已封存（封存後唯讀，不可改檢查表）。"""
    return (
        session.exec(
            select(TeacherJudgeSession.id)
            .where(
                TeacherJudgeSession.selected_file_id == file_id,
                TeacherJudgeSession.status == TeacherJudgeSessionStatus.archived,
            )
            .limit(1)
        ).first()
        is not None
    )


def list_files(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
) -> list[TeacherJudgeFilePublic]:
    files = session.exec(
        select(TeacherJudgeFile)
        .where(TeacherJudgeFile.teaching_class_id == teaching_class_id)
        .order_by(desc(TeacherJudgeFile.created_at))
    ).all()
    held_by_trash = set(
        session.exec(
            with_trashed(
                select(TeacherJudgeSession.selected_file_id).where(
                    TeacherJudgeSession.teaching_class_id == teaching_class_id,
                    col(TeacherJudgeSession.selected_file_id).is_not(None),
                    col(TeacherJudgeSession.trashed_at).is_not(None),
                )
            )
        ).all()
    )
    return [_file_to_public(file) for file in files if file.id not in held_by_trash]


def get_file(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    file_id: uuid.UUID,
) -> TeacherJudgeFile:
    file = session.get(TeacherJudgeFile, file_id)
    if (
        file is None
        or file.teaching_class_id != teaching_class_id
        or held_by_trashed_session(session, file.id)
    ):
        raise HTTPException(status_code=404, detail=t("file.not_found"))
    return file


def get_file_download(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    file_id: uuid.UUID,
) -> tuple[Path, str]:
    file = get_file(session=session, teaching_class_id=teaching_class_id, file_id=file_id)
    if file.source_type == "created" or not file.original_filename:
        raise HTTPException(
            status_code=409, detail=t("file.created_no_document")
        )
    path = _stored_path(file.id, file.original_filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=t("file.original_missing"))
    return path, file.original_filename


def update_file_analysis(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    file_id: uuid.UUID,
    analysis: TeacherJudgeRubricAnalysis,
    expected_revision: int | None = None,
) -> TeacherJudgeFilePublic:
    file = get_file(session=session, teaching_class_id=teaching_class_id, file_id=file_id)
    if held_by_archived_session(session, file.id):
        raise HTTPException(status_code=409, detail=t("session.archived_readonly"))
    if file.status != TeacherJudgeFileStatus.active:
        raise HTTPException(
            status_code=409, detail=t("file.replaced_choose_active")
        )
    if expected_revision is not None and file.analysis_revision != expected_revision:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "teacher_judge_analysis_revision_conflict",
                "message": t("file.revision_conflict"),
                "analysis_revision": file.analysis_revision,
            },
        )
    analysis_dump = analysis.model_dump(mode="json")
    class_nodes = load_class_machine_nodes(session, teaching_class_id)
    target_node_keys = target_node_keys_from_snapshot(analysis_dump)
    valid_node_keys = {node.node_key for node in class_nodes}
    peer_node_keys = peer_node_keys_from_snapshot(analysis_dump)
    invalid_node_keys = sorted(
        (target_node_keys | peer_node_keys) - valid_node_keys
    )
    if invalid_node_keys:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "teacher_judge_target_node_not_in_class",
                "message": t("file.target_node_not_in_class"),
                "target_node_keys": invalid_node_keys,
            },
        )
    if class_nodes:
        missing_target_item_ids = [
            item.get("id")
            for item in analysis_dump.get("items", [])
            if isinstance(item, dict)
            and item.get("detectable") == "auto"
            and not str(item.get("target_node_key") or "").strip()
        ]
        if missing_target_item_ids:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "teacher_judge_target_node_required",
                    "message": t("file.target_node_required"),
                    "item_ids": missing_target_item_ids,
                },
            )
    machine_contract_issues = {
        str(item.get("id") or item.get("title") or "未命名項目"): issues
        for item in analysis_dump.get("items", [])
        if isinstance(item, dict)
        and (issues := rubric_item_machine_issues(item))
    }
    if machine_contract_issues:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "teacher_judge_machine_contract_invalid",
                "message": t("file.machine_contract_invalid"),
                "items": machine_contract_issues,
            },
        )
    contract_issues = analysis_write_issues(analysis, file.analysis_json)
    if contract_issues:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "teacher_judge_check_plan_contract_invalid",
                "message": t("file.check_plan_contract_invalid"),
                "issues": contract_issues,
            },
        )
    # The database comparison is essential: two requests can both have loaded
    # the same revision before either request reaches this write.
    current_revision = file.analysis_revision
    result = session.execute(
        update(TeacherJudgeFile)
        .where(
            col(TeacherJudgeFile.id) == file_id,
            col(TeacherJudgeFile.teaching_class_id) == teaching_class_id,
            col(TeacherJudgeFile.status) == TeacherJudgeFileStatus.active,
            col(TeacherJudgeFile.analysis_revision) == current_revision,
            ~exists(
                select(TeacherJudgeSession.id).where(
                    TeacherJudgeSession.selected_file_id == file_id,
                    TeacherJudgeSession.status == TeacherJudgeSessionStatus.archived,
                )
            ),
        )
        .values(
            analysis_json=analysis_dump,
            analysis_revision=current_revision + 1,
            updated_at=_now(),
        )
        .execution_options(synchronize_session=False)
    )
    if cast(CursorResult[Any], result).rowcount != 1:
        session.rollback()
        file = get_file(session=session, teaching_class_id=teaching_class_id, file_id=file_id)
        if file.status != TeacherJudgeFileStatus.active:
            raise HTTPException(status_code=409, detail=t("file.replaced_choose_active"))
        if held_by_archived_session(session, file.id):
            raise HTTPException(status_code=409, detail=t("session.archived_readonly"))
        raise HTTPException(
            status_code=409,
            detail={
                "code": "teacher_judge_analysis_revision_conflict",
                "message": t("file.revision_conflict"),
                "analysis_revision": file.analysis_revision,
            },
        )
    session.commit()
    session.refresh(file)
    return _file_to_public(file)


def create_blank_file(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    created_by: uuid.UUID | None,
    display_name: str,
    environment_keys: list[str],
) -> TeacherJudgeFile:
    """Create an editable, class-scoped rubric without an uploaded document.

    The caller owns the transaction.  The returned row has been flushed but is
    not committed, allowing session creation and rubric creation to succeed or
    roll back together.
    """
    name = display_name.strip()
    normalized = list(
        dict.fromkeys(key.strip().lower() for key in environment_keys if key.strip())
    ) or ["linux"]
    if not name:
        raise HTTPException(status_code=422, detail=t("file.blank_name"))
    if any(key not in SUPPORTED_TEMPLATE_KEYS for key in normalized):
        raise HTTPException(
            status_code=422, detail=t("file.no_environment_selected")
        )
    analysis = TeacherJudgeRubricAnalysis()
    item = TeacherJudgeFile(
        teaching_class_id=teaching_class_id,
        uploaded_by=created_by,
        original_filename=None,
        file_hash=None,
        template_key=normalized[0],
        source_type="created",
        display_name=name,
        environment_keys=normalized,
        analysis_json=analysis.model_dump(mode="json"),
        analysis_revision=1,
        status=TeacherJudgeFileStatus.active,
        updated_at=_now(),
    )
    session.add(item)
    session.flush()
    return item


def clone_file_asset(
    *,
    session: Session,
    source: TeacherJudgeFile,
    teaching_class_id: uuid.UUID,
    created_by: uuid.UUID | None,
) -> TeacherJudgeFile:
    """Clone a rubric asset, including upload bytes when available.

    Database changes are flushed but left to the caller's transaction.  Any
    staged file is removed if writing fails, so a fork cannot leave a half-file.
    """
    if source.teaching_class_id != teaching_class_id:
        raise HTTPException(status_code=404, detail=t("file.not_found"))
    copied_filename: str | None = None
    source_path: Path | None = None
    if source.source_type == "uploaded":
        if not source.original_filename or not source.file_hash:
            raise HTTPException(
                status_code=409, detail=t("file.clone_info_incomplete")
            )
        source_path = _stored_path(source.id, source.original_filename)
        if not source_path.is_file():
            raise HTTPException(
                status_code=404, detail=t("file.clone_original_missing")
            )
        copied_filename = _copy_filename(
            session=session,
            teaching_class_id=teaching_class_id,
            original_filename=source.original_filename,
        )
    display_name = source.display_name or source.original_filename or "檢查表"
    clone = TeacherJudgeFile(
        teaching_class_id=teaching_class_id,
        uploaded_by=created_by,
        original_filename=copied_filename,
        file_hash=source.file_hash,
        template_key=source.template_key,
        source_type=source.source_type,
        display_name=_append_suffix_within_limit(display_name, _COPY_SUFFIX),
        environment_keys=list(source.environment_keys or [source.template_key]),
        analysis_json=deepcopy(source.analysis_json),
        analysis_revision=1,
        status=TeacherJudgeFileStatus.active,
        updated_at=_now(),
    )
    session.add(clone)
    session.flush()
    if source.source_type != "uploaded":
        return clone

    assert copied_filename is not None
    assert source.original_filename is not None
    assert source_path is not None
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    final_path = _stored_path(clone.id, copied_filename)
    temp_path = _temp_path(clone.id, copied_filename)
    try:
        shutil.copyfile(source_path, temp_path)
        os.replace(temp_path, final_path)
    except Exception:
        _unlink_if_exists(temp_path)
        _unlink_if_exists(final_path)
        raise
    return clone


def stage_file_delete(
    *,
    session: Session,
    file: TeacherJudgeFile,
) -> FileDeleteStage:
    """Stage a rubric row and its stored bytes for deletion.

    The database row is marked for deletion but not committed.  Callers that
    own a larger transaction can commit the row together with its parent
    session, then call :func:`finalize_file_delete`; on rollback call
    :func:`restore_file_delete` to put the bytes back.
    """
    path = (
        _stored_path(file.id, file.original_filename)
        if file.original_filename
        else None
    )
    deleted_path = (
        _deleted_path(file.id, file.original_filename)
        if file.original_filename
        else None
    )
    staged = False
    if path is not None and path.exists():
        assert deleted_path is not None
        _unlink_if_exists(deleted_path)
        os.replace(path, deleted_path)
        staged = True

    try:
        # 資源回收桶裡的腳本與對話也指著這份檔案，一樣要清掉參照
        linked_artifacts = session.exec(
            with_trashed(
                select(TeacherJudgeScriptArtifact).where(
                    TeacherJudgeScriptArtifact.source_file_id == file.id
                )
            )
        ).all()
        for artifact in linked_artifacts:
            artifact.source_file_id = None
            session.add(artifact)

        # Keep the DB consistent even when a backend is configured without
        # foreign-key enforcement (for example, SQLite test databases).
        linked_sessions = session.exec(
            with_trashed(
                select(TeacherJudgeSession).where(
                    TeacherJudgeSession.selected_file_id == file.id
                )
            )
        ).all()
        for linked_session in linked_sessions:
            linked_session.selected_file_id = None
            linked_session.updated_at = _now()
            linked_session.last_activity_at = linked_session.updated_at
            session.add(linked_session)

        session.delete(file)
    except Exception:
        # 改名之後若資料庫步驟失敗，呼叫端拿不到 stage（仍是 None），
        # 必須在這裡把檔案搬回原位，否則檔案會停在 .deleted。
        if staged:
            try:
                restore_file_delete(
                    FileDeleteStage(path=path, deleted_path=deleted_path)
                )
            except Exception:
                logger.exception(
                    "Failed to restore staged Teacher Judge file: %s", path
                )
        raise
    return FileDeleteStage(path=path, deleted_path=deleted_path)


def finalize_file_delete(stage: FileDeleteStage | None) -> None:
    """Remove bytes that were staged after the owning DB transaction commits."""
    if stage is not None and stage.deleted_path is not None:
        _unlink_if_exists(stage.deleted_path)


def discard_file_asset(file: TeacherJudgeFile) -> None:
    """Remove the stored asset of a file row whose DB insert was rolled back."""
    if file.original_filename:
        _unlink_if_exists(_stored_path(file.id, file.original_filename))


def restore_file_delete(stage: FileDeleteStage | None) -> None:
    """Restore bytes staged by :func:`stage_file_delete` after rollback."""
    if (
        stage is None
        or stage.path is None
        or stage.deleted_path is None
        or not stage.deleted_path.exists()
    ):
        return
    stage.path.parent.mkdir(parents=True, exist_ok=True)
    _unlink_if_exists(stage.path)
    os.replace(stage.deleted_path, stage.path)


def source_file_snapshot(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    file_id: uuid.UUID | None,
) -> tuple[TeacherJudgeFile | None, dict[str, Any]]:
    if file_id is None:
        return None, {}
    file = get_file(session=session, teaching_class_id=teaching_class_id, file_id=file_id)
    return file, _file_snapshot(file)
