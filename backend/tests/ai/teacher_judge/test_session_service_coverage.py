"""Branch coverage for app.ai.teacher_judge.session_service."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.ai.teacher_judge import session_service
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricChatMessage,
    TeacherJudgeRubricItem,
)
from app.models.teacher_judge_attachment import TeacherJudgeSessionAttachment
from app.models.teacher_judge_file import TeacherJudgeFile, TeacherJudgeFileStatus
from app.models.teacher_judge_run_batch import TeacherJudgeRunBatch
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
)
from tests.ai.teacher_judge.helpers import make_session, make_teacher_judge_file

_T0 = datetime(2026, 8, 1, tzinfo=timezone.utc)


def _add_session(db: Session, **kwargs: Any) -> TeacherJudgeSession:
    kwargs.setdefault("teaching_class_id", uuid.uuid4())
    kwargs.setdefault("title", "Coverage")
    item = TeacherJudgeSession(**kwargs)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _add_messages(
    db: Session,
    session_id: uuid.UUID,
    count: int,
    *,
    role: TeacherJudgeMessageRole = TeacherJudgeMessageRole.assistant,
    content: str = "answer",
    offset: int = 0,
) -> list[TeacherJudgeSessionMessage]:
    rows = [
        TeacherJudgeSessionMessage(
            session_id=session_id,
            role=role,
            content=f"{content}-{index}",
            created_at=_T0 + timedelta(seconds=offset + index),
        )
        for index in range(count)
    ]
    db.add_all(rows)
    db.commit()
    for row in rows:
        db.refresh(row)
    return rows


def _add_attachment(
    db: Session, session_id: uuid.UUID
) -> TeacherJudgeSessionAttachment:
    attachment = TeacherJudgeSessionAttachment(
        session_id=session_id,
        original_filename="notes.txt",
        file_hash="c" * 64,
        storage_key=f"{uuid.uuid4()}.txt",
        extracted_text="hello",
    )
    db.add(attachment)
    db.commit()
    db.refresh(attachment)
    return attachment


# --- pure projections -----------------------------------------------------


def test_normalize_workflow_item_results_projects_safe_fields() -> None:
    rows = session_service.normalize_workflow_item_results(
        [
            "not-a-dict",
            {
                "operation": {"item": {"id": "op-item"}},
                "status": "bogus",
                "title": {"nested": True},
                "description": "desc text",
                "step_id": "s1",
                "step_index": 2,
                "issues": [
                    {"step_id": "s", "step_index": 1, "detail": "```code```"},
                    "skip",
                ],
                "source_index": 3,
                "source_label": "Label",
                "detail": "Traceback (most recent call last)",
            },
        ]
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["item_id"] == "op-item"
    assert row["title"] == "未命名項目"
    assert row["status"] == "analysis_error"
    assert row["known_information"] == ["desc text"]
    assert row["step_id"] == "s1"
    assert row["step_index"] == 2
    assert row["source_index"] == 3
    assert row["source_label"] == "Label"
    assert row["detail"] == "審查回報含詳細內容，已省略原文。"
    assert row["issues"] == [
        {"step_id": "s", "step_index": 1, "detail": "審查回報含詳細內容，已省略原文。"}
    ]
    assert row["operation"] == {"id": "op-item"}


def test_conversation_focus_is_capped() -> None:
    rows = [
        {"item_id": f"i{index}", "status": "partial", "title": f"T{index}"}
        for index in range(12)
    ]
    focus = session_service.conversation_focus_from_item_results(
        rows, turn_kind="bogus"
    )
    assert focus["turn_kind"] == "follow_up"
    assert len(focus["requirements"]) == session_service.WORKFLOW_FOCUS_LIMIT


def test_script_blocker_lines_for_each_status() -> None:
    message = session_service.script_blocker_workflow_message(
        [
            {"item_id": "u", "title": "U", "status": "unsupported"},
            {"item_id": "e", "title": "E", "status": "error"},
            {"item_id": "r", "title": "R", "status": "ready"},
            "ignored",
        ],
        source_file_id=None,
        analysis_revision=None,
    )
    content = message["content"]
    assert "「U」目前沒有可安全執行的取證方式" in content
    assert "「E」這次核對未完成，請稍後重試。" in content
    assert "「R」目前不需要額外處理。" in content
    assert message["metadata"]["status"] == "analysis_error"


def test_workflow_error_message_output_truncated_asks_for_batches() -> None:
    message = session_service.workflow_error_message(
        stage="reanalysis",
        status_code=502,
        source_file_id=uuid.uuid4(),
        analysis_revision=3,
        reason_code="teacher_judge_output_truncated",
    )
    assert message["metadata"]["reason_code"] == "teacher_judge_output_truncated"
    assert "分批送出" in message["content"]
    assert "這不是缺少你的資料" not in message["content"]


def test_workflow_error_message_has_no_conversation_focus() -> None:
    message = session_service.workflow_error_message(
        stage="reanalysis",
        status_code=504,
        source_file_id=uuid.uuid4(),
        analysis_revision=3,
    )
    assert message["metadata"]["status"] == "analysis_error"
    assert message["metadata"]["stage"] == "reanalysis"
    assert message["metadata"]["reason_code"] == "reanalysis_timeout"
    assert "conversation_focus" not in message["metadata"]


def test_workflow_metadata_artifact_and_issue_summary() -> None:
    artifact_id = uuid.uuid4()
    metadata = session_service._workflow_metadata(
        status="ok",
        stage="review",
        source_file_id=None,
        analysis_revision=None,
        artifact_id=artifact_id,
        issue_summary=["first", "", "second"],
    )
    assert metadata["artifact_id"] == str(artifact_id)
    assert metadata["issue_summary"] == ["first", "second"]


def test_reanalysis_message_merges_duplicate_blockers_and_proposals() -> None:
    message = session_service.reanalysis_workflow_message(
        [
            {"item_id": "a", "title": "A", "status": "partial", "detail": "x"},
            {
                "item_id": "a",
                "title": "A",
                "status": "failed",
                "detail": "y",
                "issues": [{"step_id": "s2", "step_index": 2, "detail": "z"}],
            },
        ],
        source_file_id=None,
        analysis_revision=3,
        proposal=[
            "bad",
            {"title": "no id"},
            {
                "item": {"id": "a", "title": "A"},
                "operation": "update",
                "status": "ready",
            },
        ],
    )
    metadata = message["metadata"]
    assert metadata["status"] == "analysis_error"
    assert len(metadata["item_results"]) == 1
    merged = metadata["item_results"][0]
    assert merged["item_id"] == "a"
    assert merged["operation"] == {"id": "a"}
    assert merged["status"] == "analysis_error"
    details = {issue["detail"] for issue in merged["issues"]}
    assert {"x", "y", "z"} <= details


def test_apply_proposal_operations_handles_deletes_and_invalid_rows() -> None:
    analysis = TeacherJudgeRubricAnalysis(
        items=[
            TeacherJudgeRubricItem(id="a", title="A"),
            TeacherJudgeRubricItem(id="b", title="B"),
        ]
    )
    result = session_service.apply_proposal_operations_to_analysis(
        analysis,
        [
            "bad",
            {"operation": "delete", "id": "a"},
            {"operation": "remove"},
            {"title": "no id"},
            {"id": "b", "detectable": "invalid"},
            {"id": "c", "title": "C", "detectable": "auto", "action": "add"},
        ],
    )
    assert [item.id for item in result.items] == ["b", "c"]
    assert result.total_items == 2
    assert result.auto_count == 1
    assert result.manual_count == 1


# --- DB helpers ------------------------------------------------------------


def test_require_selected_file_and_get_session_errors() -> None:
    db = make_session()
    item = _add_session(db)
    with pytest.raises(HTTPException) as no_file:
        session_service.require_selected_file(db, item)
    assert no_file.value.status_code == 409

    other_file = make_teacher_judge_file(db, uuid.uuid4())
    item.selected_file_id = other_file.id
    with pytest.raises(HTTPException) as unavailable:
        session_service.require_selected_file(db, item)
    assert unavailable.value.status_code == 409

    with pytest.raises(HTTPException) as missing:
        session_service.get_session(db, uuid.uuid4(), item.id)
    assert missing.value.status_code == 404

    session_service.validate_selected_file(db, item.teaching_class_id, None)
    assert session_service.session_public_many(db, []) == []
    assert session_service.message_attachments_by_message_ids(db, []) == {}


def test_purge_session_data_rolls_back_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    source_file = make_teacher_judge_file(db, class_id)
    item = _add_session(db, teaching_class_id=class_id, selected_file_id=source_file.id)
    _add_messages(db, item.id, 1)
    original_commit = db.commit
    original_rollback = db.rollback
    stage = SimpleNamespace(marker="staged-source-file")
    staged_file_ids: list[uuid.UUID] = []
    restored: list[object] = []

    def fake_stage(*, session: object, file: TeacherJudgeFile) -> object:
        staged_file_ids.append(file.id)
        return stage

    rollback_calls: list[bool] = []

    def tracking_rollback(*args: object, **kwargs: object) -> None:
        rollback_calls.append(True)
        original_rollback(*args, **kwargs)

    monkeypatch.setattr(session_service, "stage_file_delete", fake_stage)
    monkeypatch.setattr(session_service, "restore_file_delete", restored.append)
    monkeypatch.setattr(db, "rollback", tracking_rollback)

    def boom() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", boom)
    with pytest.raises(RuntimeError, match="commit failed"):
        session_service.purge_session_data(db, item)
    assert staged_file_ids == [source_file.id]
    assert restored == [stage]
    assert rollback_calls == [True]

    monkeypatch.setattr(db, "commit", original_commit)
    assert db.get(TeacherJudgeSession, item.id) is not None
    assert db.get(TeacherJudgeFile, source_file.id) is not None
    assert db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.session_id == item.id
        )
    ).all()


def test_finalize_cleared_attachments_ignores_os_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Broken:
        def unlink(self, missing_ok: bool = False) -> None:
            raise OSError("busy")

    monkeypatch.setattr(session_service, "storage_path", lambda row: _Broken())
    session_service.finalize_cleared_attachments([SimpleNamespace(storage_key="k")])


def test_finalize_cleared_attachments_logs_error_on_os_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _BrokenPath:
        def __str__(self) -> str:
            return "data/teacher-judge/attachments/k.txt"

        def unlink(self, missing_ok: bool = False) -> None:
            raise OSError("permission denied")

    monkeypatch.setattr(session_service, "storage_path", lambda row: _BrokenPath())
    with caplog.at_level("ERROR", logger=session_service.logger.name):
        session_service.finalize_cleared_attachments([SimpleNamespace(storage_key="k")])
    assert "data/teacher-judge/attachments/k.txt" in caplog.text
    assert "Failed to remove cleared Teacher Judge attachment file" in caplog.text


def test_clear_session_messages_deletes_attachments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        session_service, "storage_path", lambda row: tmp_path / row.storage_key
    )
    db = make_session()
    item = _add_session(db, summary="old")
    attachment = _add_attachment(db, item.id)
    attachment_file = tmp_path / attachment.storage_key
    attachment_file.write_text("hello", encoding="utf-8")
    _add_messages(db, item.id, 2)

    cleared = session_service.clear_session_messages(db, item)

    assert len(cleared) == 1
    assert db.exec(select(TeacherJudgeSessionAttachment)).all() == []
    assert db.exec(select(TeacherJudgeSessionMessage)).all() == []
    assert item.summary == ""
    assert not attachment_file.exists()


def test_clear_session_messages_without_commit_keeps_attachment_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        session_service, "storage_path", lambda row: tmp_path / row.storage_key
    )
    db = make_session()
    item = _add_session(db, summary="old")
    attachment = _add_attachment(db, item.id)
    attachment_file = tmp_path / attachment.storage_key
    attachment_file.write_text("hello", encoding="utf-8")
    _add_messages(db, item.id, 2)

    cleared = session_service.clear_session_messages(db, item, commit=False)

    assert len(cleared) == 1
    assert attachment_file.exists()
    assert attachment_file.read_text(encoding="utf-8") == "hello"


class _TitleDB:
    def __init__(self, titles: set[str]) -> None:
        self.titles = titles

    def exec(self, statement: object) -> list[SimpleNamespace]:
        return [SimpleNamespace(title=title) for title in self.titles]


def test_fork_title_picks_next_free_suffix_and_exhausts() -> None:
    class_id = uuid.uuid4()
    db = _TitleDB({"T（副本）", "T（副本 2）"})
    assert session_service._fork_title(db, class_id, "T") == "T（副本 3）"  # type: ignore[arg-type]

    exhausted = _TitleDB(
        {"T（副本）", *(f"T（副本 {index}）" for index in range(2, 1000))}
    )
    with pytest.raises(HTTPException) as exc:
        session_service._fork_title(exhausted, class_id, "T")  # type: ignore[arg-type]
    assert exc.value.status_code == 409


def test_fork_title_truncates_long_title_to_limit() -> None:
    class_id = uuid.uuid4()
    long_title = "標題" * 200  # 400 字，超過 255 上限
    result = session_service._fork_title(_TitleDB(set()), class_id, long_title)  # type: ignore[arg-type]
    assert len(result) == 255
    assert result.endswith("（副本）")

    # 已有截短後的「（副本）」版本時，編號版本也要截到上限
    numbered = session_service._fork_title(  # type: ignore[arg-type]
        _TitleDB({result}), class_id, long_title
    )
    assert len(numbered) == 255
    assert numbered.endswith("（副本 2）")


def test_purge_session_data_removes_run_batches() -> None:
    db = make_session()
    class_id = uuid.uuid4()
    item = _add_session(db, teaching_class_id=class_id)
    other = _add_session(db, teaching_class_id=class_id, title="Other")
    own_batch = TeacherJudgeRunBatch(
        teaching_class_id=class_id, session_id=item.id, status="completed"
    )
    other_batch = TeacherJudgeRunBatch(
        teaching_class_id=class_id, session_id=other.id, status="completed"
    )
    db.add_all([own_batch, other_batch])
    db.commit()

    session_service.purge_session_data(db, item)

    assert db.get(TeacherJudgeSession, item.id) is None
    assert db.get(TeacherJudgeRunBatch, own_batch.id) is None
    assert db.get(TeacherJudgeRunBatch, other_batch.id) is not None


def test_fork_session_data_week_conflict_returns_409() -> None:
    db = make_session()
    week_id = uuid.uuid4()
    item = _add_session(
        db, teaching_class_id=uuid.uuid4(), teaching_class_week_id=week_id
    )
    with pytest.raises(HTTPException) as exc:
        session_service.fork_session_data(
            db, item, title=None, created_by=None, week_id=week_id
        )
    assert exc.value.status_code == 409


def _integrity(message: str) -> IntegrityError:
    return IntegrityError("INSERT", {}, Exception(message))


@pytest.mark.parametrize(
    ("message", "is_conflict", "is_fk_violation"),
    [
        (
            "duplicate key value violates unique constraint "
            '"uq_teacher_judge_sessions_week"',
            True,
            False,
        ),
        ("teacher_judge_sessions.teaching_class_week_id unique violation", True, False),
        (
            "UNIQUE constraint failed: teacher_judge_sessions.teaching_class_week_id",
            True,
            False,
        ),
        (
            'insert or update on table "teacher_judge_sessions" violates foreign '
            'key constraint "fk_teacher_judge_sessions_week_id" '
            "Key (teaching_class_week_id)=(x) is not present",
            False,
            True,
        ),
        (
            'insert or update on table "teacher_judge_sessions" violates foreign '
            'key constraint "fk_teacher_judge_sessions_week_same_class"',
            False,
            True,
        ),
        ("other constraint", False, False),
    ],
)
def test_week_integrity_error_classification(
    message: str, is_conflict: bool, is_fk_violation: bool
) -> None:
    # 週次衝突只認唯一鍵：外鍵錯誤訊息裡也有 teaching_class_week_id，
    # 不能誤報成週次已被佔用。
    exc = _integrity(message)
    assert session_service._is_week_conflict(exc) is is_conflict
    assert session_service._is_week_fk_violation(exc) is is_fk_violation


def test_fork_session_data_week_fk_violation_returns_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    item = _add_session(db, teaching_class_id=uuid.uuid4())

    def boom() -> None:
        raise _integrity(
            'insert or update on table "teacher_judge_sessions" violates foreign '
            'key constraint "fk_teacher_judge_sessions_week_id"'
        )

    monkeypatch.setattr(db, "commit", boom)
    with pytest.raises(HTTPException) as exc:
        session_service.fork_session_data(
            db, item, title=None, created_by=None, week_id=uuid.uuid4()
        )
    assert exc.value.status_code == 404


def test_fork_session_rejects_unavailable_file() -> None:
    db = make_session()
    item = _add_session(db, selected_file_id=uuid.uuid4())
    with pytest.raises(HTTPException) as exc:
        session_service.fork_session_data(db, item, title=None, created_by=None)
    assert exc.value.status_code == 409


def test_fork_session_discards_cloned_file_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    source_file = make_teacher_judge_file(db, class_id)
    item = _add_session(db, teaching_class_id=class_id, selected_file_id=source_file.id)
    cloned = SimpleNamespace(id=uuid.uuid4())
    discarded: list[object] = []
    monkeypatch.setattr(session_service, "clone_file_asset", lambda **kwargs: cloned)
    monkeypatch.setattr(session_service, "discard_file_asset", discarded.append)

    def boom() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", boom)
    with pytest.raises(RuntimeError):
        session_service.fork_session_data(db, item, title=" Copy ", created_by=None)
    assert discarded == [cloned]


def test_fork_session_keeps_cloned_file_when_refresh_fails_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """commit 已成功時 refresh 失敗，不可刪掉已提交資料列所指的檔案。"""
    db = make_session()
    class_id = uuid.uuid4()
    source_file = make_teacher_judge_file(db, class_id)
    item = _add_session(db, teaching_class_id=class_id, selected_file_id=source_file.id)
    cloned = SimpleNamespace(id=uuid.uuid4())
    discarded: list[object] = []
    monkeypatch.setattr(session_service, "clone_file_asset", lambda **kwargs: cloned)
    monkeypatch.setattr(session_service, "discard_file_asset", discarded.append)

    def boom_refresh(*args: object, **kwargs: object) -> None:
        raise RuntimeError("refresh failed")

    monkeypatch.setattr(db, "refresh", boom_refresh)
    with pytest.raises(RuntimeError):
        session_service.fork_session_data(db, item, title=" Copy ", created_by=None)
    assert discarded == []
    assert len(db.exec(select(TeacherJudgeSession)).all()) == 2


# --- history and summary ---------------------------------------------------


def test_bounded_history_invalid_boundary_and_size_limit() -> None:
    db = make_session()
    item = _add_session(db)
    assert (
        session_service.bounded_history(db, item.id, through_message_id=uuid.uuid4())
        == []
    )
    big = "x" * 10000
    db.add_all(
        [
            TeacherJudgeSessionMessage(
                session_id=item.id,
                role=TeacherJudgeMessageRole.assistant,
                content=f"{index}{big}",
                created_at=_T0 + timedelta(seconds=index),
            )
            for index in range(3)
        ]
    )
    db.commit()
    history = session_service.bounded_history(db, item.id)
    assert len(history) == 2
    assert history[-1].content.startswith("2")


def test_summary_history_prefix_branch_does_not_cover_truncated_assistant() -> None:
    # 超過 120 則、每則配額低於 200 字時走前綴分支：每則 301 字，
    # 前 79 則完整納入（79*301=23779），第 80 則只剩 221 字被截斷。
    # 第 80 則是助理回覆，但只納入了部分內容，界線不能推過它，
    # 要停在前面最後一則完整納入的助理回覆（第 78 則，index 77）。
    db = make_session()
    item = _add_session(db)
    rows = [
        TeacherJudgeSessionMessage(
            session_id=item.id,
            role=(
                TeacherJudgeMessageRole.user
                if index % 2 == 0
                else TeacherJudgeMessageRole.assistant
            ),
            content=f"{index:03d}" + "x" * 298,
            created_at=_T0 + timedelta(seconds=index),
        )
        for index in range(130)
    ]
    db.add_all(rows)
    db.commit()
    for row in rows:
        db.refresh(row)

    collected = session_service._summary_history(
        db,
        item.id,
        boundary_message_id=rows[-1].id,
        previous_through_message_id=None,
    )

    assert collected is not None
    messages, boundary_id, assistant_count = collected
    assert boundary_id == rows[77].id
    assert assistant_count == 39
    assert len(messages) == 80
    assert len(messages[-1].content) == 221


def test_summary_history_prefix_branch_uses_truncated_first_assistant_as_boundary() -> (
    None
):
    # 前 79 則都是老師訊息（每則 301 字，79*301=23779），第 80 則
    # （index 79）是第一則助理回覆，只剩 221 字被截斷。前面沒有任何
    # 完整納入的助理回覆時，不可回 None 卡住摘要：退回用被截斷的
    # 那一則當界線，讓下一次重算從它之後開始。
    db = make_session()
    item = _add_session(db)
    rows = [
        TeacherJudgeSessionMessage(
            session_id=item.id,
            role=(
                TeacherJudgeMessageRole.assistant
                if index in {79, 129}
                else TeacherJudgeMessageRole.user
            ),
            content=f"{index:03d}" + "x" * 298,
            created_at=_T0 + timedelta(seconds=index),
        )
        for index in range(130)
    ]
    db.add_all(rows)
    db.commit()
    for row in rows:
        db.refresh(row)

    collected = session_service._summary_history(
        db,
        item.id,
        boundary_message_id=rows[-1].id,
        previous_through_message_id=None,
    )

    assert collected is not None
    messages, boundary_id, assistant_count = collected
    assert boundary_id == rows[79].id
    assert assistant_count == 1
    assert len(messages) == 80
    assert len(messages[-1].content) == 221


def test_summary_history_prefix_branch_advances_past_first_assistant_when_early_teacher_message_exceeds_limit() -> None:
    # 第一則老師訊息就超過 HISTORY_CHARACTER_LIMIT，超過 120 則的未摘要
    # 訊息讓每則配額低於 200 字，前綴只截到第一則老師訊息就停了，
    # 前綴裡沒有任何助理回覆。不可回 None 卡住摘要：改取從頭到第一
    # 則助理回覆（含），每則平均截到 HISTORY_CHARACTER_LIMIT 除以則數。
    db = make_session()
    item = _add_session(db)
    rows = [
        TeacherJudgeSessionMessage(
            session_id=item.id,
            role=(
                TeacherJudgeMessageRole.assistant
                if index in {5, 129}
                else TeacherJudgeMessageRole.user
            ),
            content=(
                "x" * (session_service.HISTORY_CHARACTER_LIMIT + 1000)
                if index == 0
                else f"{index:03d}" + "x" * 298
            ),
            created_at=_T0 + timedelta(seconds=index),
        )
        for index in range(130)
    ]
    db.add_all(rows)
    db.commit()
    for row in rows:
        db.refresh(row)

    collected = session_service._summary_history(
        db,
        item.id,
        boundary_message_id=rows[-1].id,
        previous_through_message_id=None,
    )

    assert collected is not None
    messages, boundary_id, assistant_count = collected
    assert boundary_id == rows[5].id
    assert assistant_count == 1
    assert len(messages) == 6
    # 每則最多截到 HISTORY_CHARACTER_LIMIT // 6；短訊息不需補齊，
    # 第一則原本超過上限的老師訊息被截到配額。
    assert [len(message.content) for message in messages] == [4000, 301, 301, 301, 301, 301]
    assert sum(len(message.content) for message in messages) <= (
        session_service.HISTORY_CHARACTER_LIMIT
    )


def test_prepare_summary_job_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    file = make_teacher_judge_file(db, class_id)
    item = _add_session(db, teaching_class_id=class_id, selected_file_id=file.id)
    assistants = _add_messages(db, item.id, 10)
    users = _add_messages(db, item.id, 1, role=TeacherJudgeMessageRole.user, offset=100)

    def prepare(**overrides: Any) -> object:
        params: dict[str, Any] = {
            "session_id": item.id,
            "boundary_message_id": assistants[-1].id,
            "assistant_count": 10,
            "selected_file_id": file.id,
            "analysis_revision": file.analysis_revision,
        }
        params.update(overrides)
        return session_service._prepare_summary_job(db, **params)

    assert prepare(session_id=uuid.uuid4()) is None
    # 摘要期間檢查表版本變動不應作廢摘要。
    assert prepare(analysis_revision=999) is not None
    assert prepare(assistant_count=11) is None
    assert prepare(boundary_message_id=users[0].id) is None
    # 基準：預設參數應該能組出摘要工作，後面的守衛案例才有對照。
    assert prepare() is not None

    with monkeypatch.context() as patch:
        patch.setattr(session_service, "_summary_history", lambda *a, **k: None)
        assert prepare() is None

    # _summary_history 已還原，這裡回 None 只能來自已摘要輪次的守衛。
    item.summary_through_assistant_count = 10
    db.add(item)
    db.commit()
    assert prepare() is None


def test_persist_summary_keeps_previous_summary_for_file_source() -> None:
    db = make_session()
    class_id = uuid.uuid4()
    file = make_teacher_judge_file(db, class_id)
    item = _add_session(
        db, teaching_class_id=class_id, selected_file_id=file.id, summary="舊摘要"
    )
    boundary = _add_messages(db, item.id, 1)[0]
    snapshot = session_service._SummaryJobSnapshot(
        session_id=item.id,
        teaching_class_id=class_id,
        boundary_message_id=boundary.id,
        assistant_count=1,
        selected_file_id=file.id,
        analysis_revision=file.analysis_revision,
        messages=(TeacherJudgeRubricChatMessage(role="assistant", content="x"),),
        previous_summary="舊摘要 token=abc",
    )
    assert session_service._persist_summary_if_current(db, snapshot, "  ") is True
    db.refresh(item)
    assert item.summary == "舊摘要 token=[REDACTED]"
    assert item.summary_through_assistant_count == 1


def test_persist_summary_survives_analysis_revision_change() -> None:
    """摘要期間檢查表存檔（revision +1）不應讓摘要被無聲丟棄。"""
    db = make_session()
    class_id = uuid.uuid4()
    file = make_teacher_judge_file(db, class_id)
    item = _add_session(db, teaching_class_id=class_id, selected_file_id=file.id)
    boundary = _add_messages(db, item.id, 1)[0]
    snapshot = session_service._SummaryJobSnapshot(
        session_id=item.id,
        teaching_class_id=class_id,
        boundary_message_id=boundary.id,
        assistant_count=1,
        selected_file_id=file.id,
        analysis_revision=file.analysis_revision,
        messages=(TeacherJudgeRubricChatMessage(role="assistant", content="x"),),
        previous_summary="",
    )
    file.analysis_revision += 1
    db.add(file)
    db.commit()
    assert session_service._persist_summary_if_current(db, snapshot, "新摘要") is True
    db.refresh(item)
    assert item.summary == "新摘要"
    assert item.summary_through_message_id == boundary.id


def test_persist_summary_logs_when_update_misses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = make_session()
    item = _add_session(db, summary_through_assistant_count=10)
    boundary = _add_messages(db, item.id, 1)[0]
    snapshot = session_service._SummaryJobSnapshot(
        session_id=item.id,
        teaching_class_id=item.teaching_class_id,
        boundary_message_id=boundary.id,
        assistant_count=1,
        selected_file_id=None,
        analysis_revision=None,
        messages=(TeacherJudgeRubricChatMessage(role="assistant", content="x"),),
        previous_summary="",
    )
    with caplog.at_level("WARNING", logger=session_service.logger.name):
        assert (
            session_service._persist_summary_if_current(db, snapshot, "摘要") is False
        )
    assert "summary not persisted" in caplog.text


def _worker_engine(monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(session_service, "engine", engine)
    return engine


async def test_run_summary_job_returns_when_nothing_to_summarize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _worker_engine(monkeypatch)
    called: list[object] = []

    async def fake_summary(*args: object) -> tuple[str, dict[str, object]]:
        called.append(args)
        return "never", {}

    monkeypatch.setattr(session_service, "summarize_conversation", fake_summary)
    await session_service.run_summary_job(uuid.uuid4(), uuid.uuid4(), 10, None, None)
    assert called == []


async def test_run_summary_job_logs_persistence_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _worker_engine(monkeypatch)
    snapshot = session_service._SummaryJobSnapshot(
        session_id=uuid.uuid4(),
        teaching_class_id=uuid.uuid4(),
        boundary_message_id=uuid.uuid4(),
        assistant_count=10,
        selected_file_id=None,
        analysis_revision=None,
        messages=(TeacherJudgeRubricChatMessage(role="user", content="hi"),),
        previous_summary="",
    )
    monkeypatch.setattr(
        session_service, "_prepare_summary_job", lambda db, **kwargs: snapshot
    )

    async def fake_summary(*args: object) -> tuple[str, dict[str, object]]:
        return "summary", {}

    def broken_persist(*args: object) -> bool:
        raise RuntimeError("db down")

    monkeypatch.setattr(session_service, "summarize_conversation", fake_summary)
    monkeypatch.setattr(session_service, "_persist_summary_if_current", broken_persist)
    with caplog.at_level("ERROR", logger=session_service.logger.name):
        await session_service.run_summary_job(
            snapshot.session_id, snapshot.boundary_message_id, 10, None, None
        )
    assert "summary persistence failed" in caplog.text


def _fake_submit(result: str | Exception):
    def submit(coro, **kwargs: object) -> str:
        coro.close()
        if isinstance(result, Exception):
            raise result
        return result

    return submit


def test_schedule_summary_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_session()
    monkeypatch.setattr(session_service, "submit", _fake_submit("task"))
    ghost = TeacherJudgeSession(teaching_class_id=uuid.uuid4(), title="ghost")
    assert session_service.schedule_summary(db, ghost) == ""

    item = _add_session(db, summary_through_assistant_count=10)
    _add_messages(db, item.id, 10)
    assert session_service.schedule_summary(db, item) == ""

    fresh = _add_session(db)
    _add_messages(db, fresh.id, 10)
    user = _add_messages(db, fresh.id, 1, role=TeacherJudgeMessageRole.user, offset=50)[
        0
    ]
    assert (
        session_service.schedule_summary(db, fresh, boundary_message_id=user.id) == ""
    )


def test_schedule_summary_skips_inactive_file_and_logs_submit_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    file = make_teacher_judge_file(db, class_id)
    file.status = TeacherJudgeFileStatus.replaced
    db.add(file)
    db.commit()
    item = _add_session(db, teaching_class_id=class_id, selected_file_id=file.id)
    _add_messages(db, item.id, 10)
    monkeypatch.setattr(session_service, "submit", _fake_submit("task"))
    assert session_service.schedule_summary(db, item) == ""

    file.status = TeacherJudgeFileStatus.active
    db.add(file)
    db.commit()
    monkeypatch.setattr(
        session_service, "submit", _fake_submit(RuntimeError("queue down"))
    )
    with caplog.at_level("ERROR", logger=session_service.logger.name):
        assert session_service.schedule_summary(db, item) == ""
    assert "Unable to schedule Teacher Judge summary" in caplog.text


def test_schedule_summary_retries_next_turn_after_missed_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 10 則摘要失敗後，第 11 則回覆就應重排，而不是等第 20 則。"""
    db = make_session()
    item = _add_session(db)  # summary_through_assistant_count 預設 0
    _add_messages(db, item.id, 11)
    monkeypatch.setattr(session_service, "submit", _fake_submit("task"))
    assert session_service.schedule_summary(db, item) == "task"


async def test_run_summary_job_records_usage_on_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _worker_engine(monkeypatch)
    user_id = uuid.uuid4()
    snapshot = session_service._SummaryJobSnapshot(
        session_id=uuid.uuid4(),
        teaching_class_id=uuid.uuid4(),
        boundary_message_id=uuid.uuid4(),
        assistant_count=10,
        selected_file_id=None,
        analysis_revision=None,
        messages=(TeacherJudgeRubricChatMessage(role="user", content="hi"),),
        previous_summary="",
        user_id=user_id,
    )
    monkeypatch.setattr(
        session_service, "_prepare_summary_job", lambda db, **kwargs: snapshot
    )
    monkeypatch.setattr(
        session_service, "_persist_summary_if_current", lambda *a, **k: True
    )
    recorded: list[dict[str, Any]] = []

    def fake_record(**kwargs: Any) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr(session_service, "record_ai_template_call", fake_record)

    async def ok_summary(*args: object) -> tuple[str, dict[str, object]]:
        return "summary", {"prompt_tokens": 11, "completion_tokens": 7}

    monkeypatch.setattr(session_service, "summarize_conversation", ok_summary)
    await session_service.run_summary_job(
        snapshot.session_id, snapshot.boundary_message_id, 10, None, None
    )
    assert len(recorded) == 1
    assert recorded[0]["call_type"] == "teacher_judge_summary"
    assert recorded[0]["user_id"] == user_id
    assert recorded[0]["status"] == "success"
    assert recorded[0]["metrics"] == {"prompt_tokens": 11, "completion_tokens": 7}

    async def fail_summary(*args: object) -> tuple[str, dict[str, object]]:
        raise RuntimeError("model down")

    monkeypatch.setattr(session_service, "summarize_conversation", fail_summary)
    await session_service.run_summary_job(
        snapshot.session_id, snapshot.boundary_message_id, 10, None, None
    )
    assert len(recorded) == 2
    assert recorded[1]["call_type"] == "teacher_judge_summary"
    assert recorded[1]["status"] == "error"
    assert "model down" in recorded[1]["error_message"]
