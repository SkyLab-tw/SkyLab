"""Coverage tests for app/api/routes/teacher_judge_sessions.py route branches."""

from __future__ import annotations

import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.ai.teacher_judge import session_chat_service as chat_flow
from app.ai.teacher_judge.schemas import (
    TeacherJudgeScriptRunCreateRequest,
    TeacherJudgeScriptSetRunRequest,
    TeacherJudgeSessionCreateRequest,
    TeacherJudgeSessionForkRequest,
    TeacherJudgeSessionMessageCreateRequest,
    TeacherJudgeSessionScriptCreateRequest,
    TeacherJudgeSessionUpdateRequest,
)
from app.ai.teacher_judge.service import TeacherJudgeChatResult
from app.api.routes import teacher_judge_sessions as routes
from app.models.teacher_judge_attachment import TeacherJudgeSessionAttachment
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
    TeacherJudgeSessionStatus,
)
from tests.ai.teacher_judge.helpers import make_session, make_teacher_judge_file

USER = SimpleNamespace(id=uuid.uuid4())
WEEK_ID = uuid.uuid4()


@pytest.fixture
def free_week(monkeypatch: pytest.MonkeyPatch):
    """建立／複製的分支測試不在意週次規則（另有專門測試），一律當成空的週次。"""
    monkeypatch.setattr(routes, "_require_free_week", lambda *args, **kwargs: None)
    return WEEK_ID


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch):
    with make_session() as db:
        class_id = uuid.uuid4()
        item = TeacherJudgeSession(teaching_class_id=class_id, title="Coverage")
        db.add(item)
        db.commit()
        db.refresh(item)
        monkeypatch.setattr(routes, "_access", lambda *args: None)
        # 週次發布的檢查另外測（test_session_week_binding）
        monkeypatch.setattr(routes, "ensure_week_published", lambda *args: None)
        yield db, class_id, item


def _integrity(message: str) -> IntegrityError:
    return IntegrityError("INSERT", {}, Exception(message))


def _integrity_with_sqlstate(message: str, sqlstate: str) -> IntegrityError:
    class _Orig(Exception):
        pgcode = sqlstate

    return IntegrityError("INSERT", {}, _Orig(message))


def _raise(exc: BaseException):
    def raiser(*args, **kwargs):
        raise exc

    return raiser


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def test_save_workflow_message_commit_failure_returns_none(ctx, monkeypatch) -> None:
    db, _, item = ctx
    rolled_back: list[bool] = []
    original_rollback = db.rollback

    def rollback():
        rolled_back.append(True)
        original_rollback()

    monkeypatch.setattr(db, "commit", _raise(RuntimeError("db down")))
    monkeypatch.setattr(db, "rollback", rollback)

    result = chat_flow.save_workflow_message(db, item, content="x", metadata={})

    assert result is None
    assert rolled_back == [True]


def test_save_workflow_message_survives_summary_failure(ctx, monkeypatch) -> None:
    db, _, item = ctx
    monkeypatch.setattr(chat_flow, "schedule_summary", _raise(RuntimeError("boom")))

    result = chat_flow.save_workflow_message(
        db, item, content="done", metadata={"status": "ok"}, created_by=USER.id
    )

    assert result is not None
    assert result.content == "done"
    assert db.get(TeacherJudgeSessionMessage, result.id) is not None


def test_access_missing_class_is_404(monkeypatch) -> None:
    fake_db = SimpleNamespace(get=lambda model, ident: None)
    with pytest.raises(HTTPException) as exc:
        routes._access(fake_db, uuid.uuid4(), USER)
    assert exc.value.status_code == 404


def test_access_checks_teaching_owner(monkeypatch) -> None:
    owner_id = uuid.uuid4()
    seen: list[tuple] = []
    fake_db = SimpleNamespace(
        get=lambda model, ident: SimpleNamespace(owner_id=owner_id)
    )
    monkeypatch.setattr(
        routes,
        "require_teaching_access",
        lambda user, owner: seen.append((user, owner)),
    )

    routes._access(fake_db, uuid.uuid4(), USER)

    assert seen == [(USER, owner_id)]


def test_validate_week_rejects_foreign_or_missing_week() -> None:
    class_id = uuid.uuid4()
    routes._validate_week(SimpleNamespace(), class_id, None)

    missing = SimpleNamespace(get=lambda model, ident: None)
    with pytest.raises(HTTPException) as exc:
        routes._validate_week(missing, class_id, uuid.uuid4())
    assert exc.value.status_code == 400

    foreign = SimpleNamespace(
        get=lambda model, ident: SimpleNamespace(class_id=uuid.uuid4())
    )
    with pytest.raises(HTTPException):
        routes._validate_week(foreign, class_id, uuid.uuid4())

    own = SimpleNamespace(get=lambda model, ident: SimpleNamespace(class_id=class_id))
    routes._validate_week(own, class_id, uuid.uuid4())


# ---------------------------------------------------------------------------
# session CRUD
# ---------------------------------------------------------------------------


def test_list_sessions_returns_active_rows(ctx) -> None:
    db, class_id, item = ctx
    archived = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Old",
        status=TeacherJudgeSessionStatus.archived,
    )
    db.add(archived)
    db.commit()

    result = routes.list_sessions(
        class_id, db, USER, TeacherJudgeSessionStatus.active, 0, 50
    )

    assert [row.id for row in result] == [str(item.id)]


def test_create_session_blank_mode_creates_rubric(ctx, monkeypatch, free_week) -> None:
    db, class_id, _ = ctx
    file = make_teacher_judge_file(db, class_id)
    calls: list[dict] = []

    def fake_blank(**kwargs):
        calls.append(kwargs)
        return file

    monkeypatch.setattr(routes, "create_blank_file", fake_blank)

    result = routes.create_session(
        class_id,
        TeacherJudgeSessionCreateRequest(
            teaching_class_week_id=WEEK_ID, title="  Blank  ", creation_mode="blank", rubric_name="My rubric"
        ),
        db,
        USER,
    )

    assert result.selected_file_id == str(file.id)
    assert calls[0]["display_name"] == "My rubric"
    assert calls[0]["environment_keys"] == []


def test_create_session_selected_file_conflict_is_409(ctx, monkeypatch, free_week) -> None:
    db, class_id, _ = ctx
    monkeypatch.setattr(routes, "validate_selected_file", lambda *args: None)
    monkeypatch.setattr(
        db,
        "commit",
        _raise(_integrity("uq_teacher_judge_sessions_selected_file")),
    )

    with pytest.raises(HTTPException) as exc:
        routes.create_session(
            class_id, TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK_ID, title="Dup"), db, USER
        )

    assert exc.value.status_code == 409


_SELECTED_FILE_FK_MESSAGE = (
    'insert or update on table "teacher_judge_sessions" violates foreign '
    'key constraint "fk_teacher_judge_sessions_file_same_class" '
    "Key (selected_file_id, teaching_class_id)=(x, y) is not present in table "
    '"teacher_judge_files"'
)


def test_selected_file_integrity_error_classification() -> None:
    # 檔案被刪掉時的外鍵錯誤訊息裡也有 selected_file_id，不能誤報成檔案已被使用。
    assert (
        routes._is_selected_file_conflict(
            _integrity("uq_teacher_judge_sessions_selected_file")
        )
        is True
    )
    assert (
        routes._is_selected_file_conflict(
            _integrity_with_sqlstate(
                "duplicate key value violates unique constraint "
                '"uq_teacher_judge_sessions_selected_file"',
                "23505",
            )
        )
        is True
    )
    assert (
        routes._is_selected_file_conflict(
            _integrity("UNIQUE constraint failed: teacher_judge_sessions.selected_file_id")
        )
        is True
    )
    assert routes._is_selected_file_conflict(_integrity(_SELECTED_FILE_FK_MESSAGE)) is False
    assert (
        routes._is_selected_file_conflict(
            _integrity_with_sqlstate(_SELECTED_FILE_FK_MESSAGE, "23503")
        )
        is False
    )
    assert routes._is_selected_file_fk_violation(_integrity(_SELECTED_FILE_FK_MESSAGE)) is True
    assert (
        routes._is_selected_file_fk_violation(
            _integrity_with_sqlstate(_SELECTED_FILE_FK_MESSAGE, "23503")
        )
        is True
    )
    assert (
        routes._is_selected_file_fk_violation(
            _integrity("uq_teacher_judge_sessions_selected_file")
        )
        is False
    )
    # 有 sqlstate 時不可只看代碼：其他唯一鍵或外鍵的錯誤不是選定檔案的問題。
    assert (
        routes._is_selected_file_conflict(
            _integrity_with_sqlstate(
                'duplicate key value violates unique constraint '
                '"uq_teacher_judge_sessions_week"',
                "23505",
            )
        )
        is False
    )
    assert (
        routes._is_selected_file_fk_violation(
            _integrity_with_sqlstate(
                'insert or update on table "teacher_judge_sessions" violates '
                'foreign key constraint "fk_teacher_judge_sessions_week_same_class" '
                "Key (teaching_class_week_id, teaching_class_id)=(x, y) is not "
                'present in table "teaching_class_weeks"',
                "23503",
            )
        )
        is False
    )
    # 訊息只有實際約束名稱、沒有欄位名時，仍認得選定檔案的外鍵錯誤。
    assert (
        routes._is_selected_file_fk_violation(
            _integrity_with_sqlstate(
                'insert or update on table "teacher_judge_sessions" violates '
                'foreign key constraint "fk_teacher_judge_sessions_file_same_class"',
                "23503",
            )
        )
        is True
    )
    # 只有 sqlstate、訊息沒有指向選定檔案時，不算選定檔案的衝突。
    assert (
        routes._is_selected_file_conflict(
            _integrity_with_sqlstate(
                "duplicate key value violates unique constraint",
                "23505",
            )
        )
        is False
    )
    assert (
        routes._is_selected_file_conflict(
            _integrity_with_sqlstate(
                'duplicate key value violates unique constraint '
                '"uq_teacher_judge_sessions_selected_file" '
                "Detail: Key (selected_file_id)=(x) already exists.",
                "23505",
            )
        )
        is True
    )


def test_create_session_selected_file_fk_violation_is_404(ctx, monkeypatch, free_week) -> None:
    db, class_id, _ = ctx
    monkeypatch.setattr(routes, "validate_selected_file", lambda *args: None)
    monkeypatch.setattr(
        db, "commit", _raise(_integrity(_SELECTED_FILE_FK_MESSAGE))
    )

    with pytest.raises(HTTPException) as exc:
        routes.create_session(
            class_id, TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK_ID, title="Dup"), db, USER
        )

    assert exc.value.status_code == 404


def test_update_session_selected_file_fk_violation_is_404(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(
        db, "commit", _raise(_integrity(_SELECTED_FILE_FK_MESSAGE))
    )

    with pytest.raises(HTTPException) as exc:
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(title="x"),
            db,
            USER,
        )

    assert exc.value.status_code == 404


def test_create_session_other_integrity_error_is_reraised(ctx, monkeypatch, free_week) -> None:
    db, class_id, _ = ctx
    monkeypatch.setattr(routes, "validate_selected_file", lambda *args: None)
    monkeypatch.setattr(db, "commit", _raise(_integrity("other")))

    with pytest.raises(IntegrityError):
        routes.create_session(
            class_id, TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK_ID, title="Dup"), db, USER
        )


def test_fork_and_detail_return_public_session(ctx, monkeypatch, free_week) -> None:
    db, class_id, item = ctx
    clone = TeacherJudgeSession(teaching_class_id=class_id, title="Clone")
    db.add(clone)
    db.commit()
    db.refresh(clone)
    calls: list[dict] = []

    def fake_fork(session, source, **kwargs):
        calls.append({"source": source.id, **kwargs})
        return clone

    monkeypatch.setattr(routes, "fork_session_data", fake_fork)

    forked = routes.fork_session(
        class_id, item.id, TeacherJudgeSessionForkRequest(title="Clone", teaching_class_week_id=WEEK_ID), db, USER
    )
    detail = routes.get_session_detail(class_id, item.id, db, USER)

    assert forked.id == str(clone.id)
    assert calls == [
        {"source": item.id, "title": "Clone", "created_by": USER.id, "week_id": WEEK_ID}
    ]
    assert detail.id == str(item.id)


def test_update_archived_session_is_read_only(ctx) -> None:
    db, class_id, item = ctx
    item.status = TeacherJudgeSessionStatus.archived
    db.add(item)
    db.commit()

    with pytest.raises(HTTPException) as exc:
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(title="Renamed"),
            db,
            USER,
        )

    assert exc.value.status_code == 409


def test_update_session_changes_all_fields(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    week_id = uuid.uuid4()
    new_file_id = uuid.uuid4()
    item.pinned_at = datetime.now(timezone.utc)
    db.add(item)
    db.commit()
    seen: list[object] = []
    cleared = [SimpleNamespace(id="attachment")]
    monkeypatch.setattr(
        routes, "_validate_week", lambda *args: seen.append(("week", args[2]))
    )
    monkeypatch.setattr(
        routes, "validate_selected_file", lambda *args: seen.append("validate")
    )
    monkeypatch.setattr(
        routes,
        "ensure_selected_file_available",
        lambda *args, **kwargs: seen.append(("available", kwargs)),
    )
    monkeypatch.setattr(
        routes, "clear_session_messages", lambda *args, **kwargs: cleared
    )
    monkeypatch.setattr(
        routes, "finalize_cleared_attachments", lambda rows: seen.append(rows)
    )

    result = routes.update_session(
        class_id,
        item.id,
        TeacherJudgeSessionUpdateRequest(
            title="  Renamed ",
            teaching_class_week_id=week_id,
            selected_file_id=new_file_id,
            status="archived",
            is_pinned=False,
        ),
        db,
        USER,
    )

    assert result.title == "Renamed"
    assert result.status == "archived"
    db.refresh(item)
    assert item.teaching_class_week_id == week_id
    assert item.selected_file_id == new_file_id
    assert item.pinned_at is None
    assert ("week", week_id) in seen
    assert cleared in seen


def test_update_session_cannot_pin_while_archiving(ctx) -> None:
    db, class_id, item = ctx

    with pytest.raises(HTTPException) as exc:
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(status="archived", is_pinned=True),
            db,
            USER,
        )

    assert exc.value.status_code == 409


def test_update_session_selected_file_conflict_is_409(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(
        db,
        "commit",
        _raise(_integrity("teacher_judge_sessions.selected_file_id unique")),
    )

    with pytest.raises(HTTPException) as exc:
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(title="x"),
            db,
            USER,
        )

    assert exc.value.status_code == 409


def test_update_session_other_integrity_error_is_reraised(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(db, "commit", _raise(_integrity("not null failed")))

    with pytest.raises(IntegrityError):
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(title="x"),
            db,
            USER,
        )


def test_archive_and_delete_session(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    trashed: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr(
        routes,
        "trash_session",
        lambda session, row, *, actor_id: trashed.append((row.id, actor_id)),
    )

    archived = routes.archive_session(class_id, item.id, db, USER)
    routes.delete_session(class_id, item.id, db, USER)

    assert archived.status == "archived"
    assert trashed == [(item.id, USER.id)]


# ---------------------------------------------------------------------------
# attachments and messages
# ---------------------------------------------------------------------------


def _upload(content: bytes = b"hello") -> SimpleNamespace:
    return SimpleNamespace(
        file=io.BytesIO(content), filename="notes.txt", content_type="text/plain"
    )


def test_upload_attachment_rejects_when_limit_reached(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    # 用真正的上限值 1：先建立一個未送出的附件，使 pending 數恰好達上限，
    # 才驗得到「未送出附件」的計數查詢。
    monkeypatch.setattr(routes, "MAX_ATTACHMENT_COUNT", 1)
    _attachment(db, item, "pending.txt")

    with pytest.raises(HTTPException) as exc:
        routes.upload_session_attachment(class_id, item.id, db, USER, _upload())

    assert exc.value.status_code == 400


def test_upload_attachment_sent_attachments_do_not_count_toward_limit(
    ctx, monkeypatch
) -> None:
    from app.models.teacher_judge_attachment import TeacherJudgeMessageAttachment

    db, class_id, item = ctx
    monkeypatch.setattr(routes, "MAX_ATTACHMENT_COUNT", 1)
    sent = _attachment(db, item, "sent.txt")
    message = TeacherJudgeSessionMessage(
        session_id=item.id,
        role=TeacherJudgeMessageRole.user,
        content="m0",
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    db.add(
        TeacherJudgeMessageAttachment(attachment_id=sent.id, message_id=message.id)
    )
    db.commit()
    # 另一個對話的未送出附件也不應計入本對話的上限。
    other = TeacherJudgeSession(teaching_class_id=class_id, title="Other")
    db.add(other)
    db.commit()
    db.refresh(other)
    _attachment(db, other, "other.txt")

    created: list[dict] = []

    def fake_create(session, **kwargs):
        created.append(kwargs)
        return TeacherJudgeSessionAttachment(
            session_id=item.id,
            original_filename="notes.txt",
            media_type="text/plain",
            size_bytes=5,
            file_hash="0" * 64,
            storage_key=f"{uuid.uuid4().hex}.txt",
            extracted_text="hello",
        )

    monkeypatch.setattr(routes, "create_attachment", fake_create)

    result = routes.upload_session_attachment(class_id, item.id, db, USER, _upload())

    assert result.attachment.original_filename == "notes.txt"
    assert len(created) == 1


def test_upload_attachment_invalid_file_is_415(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(
        routes, "create_attachment", _raise(ValueError("unsupported type"))
    )

    with pytest.raises(HTTPException) as exc:
        routes.upload_session_attachment(class_id, item.id, db, USER, _upload())

    assert exc.value.status_code == 415
    assert exc.value.detail == "unsupported type"


def test_delete_attachment_success(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    attachment = TeacherJudgeSessionAttachment(
        session_id=item.id,
        original_filename="notes.txt",
        media_type="text/plain",
        size_bytes=5,
        file_hash="0" * 64,
        storage_key=f"{uuid.uuid4().hex}.txt",
        extracted_text="hello",
    )
    db.add(attachment)
    db.commit()
    deleted: list[uuid.UUID] = []
    monkeypatch.setattr(
        routes, "delete_attachment", lambda session, row: deleted.append(row.id)
    )

    routes.delete_session_attachment(class_id, item.id, attachment.id, db, USER)

    assert deleted == [attachment.id]


def _messages(db, item) -> list[TeacherJudgeSessionMessage]:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        TeacherJudgeSessionMessage(
            session_id=item.id,
            role=TeacherJudgeMessageRole.user,
            content=f"m{index}",
            created_at=base + timedelta(minutes=index),
        )
        for index in range(3)
    ]
    db.add_all(rows)
    db.commit()
    for row in rows:
        db.refresh(row)
    return rows


def test_list_messages_pages_with_cursor(ctx) -> None:
    db, class_id, item = ctx
    rows = _messages(db, item)

    latest = routes.list_messages(class_id, item.id, db, USER, None, 2)
    older = routes.list_messages(class_id, item.id, db, USER, rows[2].id, 50)

    assert [row.content for row in latest] == ["m1", "m2"]
    assert [row.content for row in older] == ["m0", "m1"]


def test_list_messages_rejects_foreign_cursor(ctx) -> None:
    db, class_id, item = ctx
    other = TeacherJudgeSession(teaching_class_id=class_id, title="Other")
    db.add(other)
    db.commit()
    foreign = _messages(db, other)[0]

    with pytest.raises(HTTPException) as exc:
        routes.list_messages(class_id, item.id, db, USER, foreign.id, 50)
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException):
        routes.list_messages(class_id, item.id, db, USER, uuid.uuid4(), 50)


# ---------------------------------------------------------------------------
# create_message failure recovery
# ---------------------------------------------------------------------------


@pytest.fixture
def chat_ctx(ctx, monkeypatch):
    db, class_id, item = ctx
    file = make_teacher_judge_file(db, class_id)
    item.selected_file_id = file.id
    db.add(item)
    db.commit()
    db.refresh(item)
    monkeypatch.setattr(chat_flow, "schedule_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_flow, "record_ai_template_call", lambda **kwargs: None)
    monkeypatch.setattr(
        chat_flow, "get_enabled_template_commands", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        chat_flow,
        "teacher_judge_settings",
        SimpleNamespace(REQUEST_TIMEOUT_SECONDS=5, VLLM_MODEL_NAME="test"),
    )
    return db, class_id, item, file


async def test_recovery_skips_when_session_vanished(chat_ctx, monkeypatch) -> None:
    db, class_id, item, _ = chat_ctx

    def delete_then_fail(*args, **kwargs):
        db.delete(db.get(TeacherJudgeSession, item.id))
        db.commit()
        raise RuntimeError("context failed")

    monkeypatch.setattr(chat_flow, "uses_legacy_command_context", delete_then_fail)

    with pytest.raises(RuntimeError):
        await routes.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="hello"),
            db,
            USER,
        )

    assistants = db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant
        )
    ).all()
    assert assistants == []


async def test_persist_deadline_records_timeout_failure(chat_ctx, monkeypatch) -> None:
    db, class_id, item, _ = chat_ctx
    calls = {"count": 0}

    def fake_perf_counter() -> float:
        calls["count"] += 1
        # prepare / wait_for / build_assistant see the start time; persist and the
        # failure recorder see a clock far past the deadline.
        return 0.0 if calls["count"] <= 3 else 1e9

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("答覆", None, {})

    monkeypatch.setattr(chat_flow, "perf_counter", fake_perf_counter)
    monkeypatch.setattr(routes, "chat_with_rubric", chat)

    with pytest.raises(HTTPException) as exc:
        await routes.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="hello"),
            db,
            USER,
        )

    assert exc.value.status_code == 504
    rows = db.exec(select(TeacherJudgeSessionMessage)).all()
    failure = next(row for row in rows if row.role == TeacherJudgeMessageRole.assistant)
    assert failure.metadata_json["reason_code"] == "teacher_judge_workflow_timeout"
    user_row = next(row for row in rows if row.role == TeacherJudgeMessageRole.user)
    assert user_row.metadata_json["processing"] is False


async def test_persist_deadline_preserves_known_usage(chat_ctx, monkeypatch) -> None:
    db, class_id, item, _ = chat_ctx
    calls = {"count": 0, "recorded": []}
    metrics = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "elapsed_seconds": 1.25,
        "tokens_per_second": 12.0,
        "usage_reported": True,
        "response_model": "test-model",
    }

    def fake_perf_counter() -> float:
        calls["count"] += 1
        return 0.0 if calls["count"] <= 3 else 1e9

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("答覆", None, metrics)

    monkeypatch.setattr(chat_flow, "perf_counter", fake_perf_counter)
    monkeypatch.setattr(
        chat_flow,
        "record_ai_template_call",
        lambda **kwargs: calls["recorded"].append(kwargs),
    )
    monkeypatch.setattr(routes, "chat_with_rubric", chat)

    with pytest.raises(HTTPException) as exc:
        await routes.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="hello"),
            db,
            USER,
        )

    assert exc.value.status_code == 504
    assert len(calls["recorded"]) == 1
    recorded = calls["recorded"][0]
    assert recorded["status"] == "error"
    assert recorded["error_message"] == "workflow_timeout"
    assert recorded["metrics"]["prompt_tokens"] == 10
    assert recorded["metrics"]["completion_tokens"] == 5
    assert recorded["metrics"]["usage_reported"] is True
    assert recorded["metrics"]["request_id"]


# ---------------------------------------------------------------------------
# script sets
# ---------------------------------------------------------------------------


class _FakeRubric:
    @staticmethod
    def model_validate(data):
        return SimpleNamespace(items=list(data.get("items", [])))


@pytest.fixture
def script_ctx(ctx, monkeypatch):
    db, class_id, item = ctx
    file = SimpleNamespace(
        id=uuid.uuid4(),
        analysis_revision=3,
        analysis_json={"items": [{"id": "a"}]},
        template_key="linux",
    )
    failures: list[dict] = []
    monkeypatch.setattr(routes, "require_selected_file", lambda *args: file)
    monkeypatch.setattr(routes, "TeacherJudgeRubricAnalysis", _FakeRubric)
    monkeypatch.setattr(
        routes, "get_enabled_template_commands", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(routes, "load_class_machine_nodes", lambda *args: ["web"])
    monkeypatch.setattr(
        routes, "ensure_script_generation_supported", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        routes,
        "_save_script_set_failure",
        lambda session, row, **kwargs: failures.append(kwargs),
    )
    return db, class_id, item, file, failures


async def test_script_set_without_items_is_not_ready(script_ctx, monkeypatch) -> None:
    db, class_id, item, file, failures = script_ctx
    file.analysis_json = {"items": []}
    monkeypatch.setattr(
        routes,
        "get_script_generation_blockers",
        lambda analysis, commands, **kwargs: [{"item_id": "a", **kwargs}],
    )

    with pytest.raises(HTTPException) as exc:
        await routes.create_session_script_set(class_id, item.id, db, USER)

    assert exc.value.status_code == 422
    assert exc.value.detail["items"] == [{"item_id": "a", "require_target_node": True}]
    assert failures[0]["stage"] == "script_preflight"


async def test_create_script_set_unexpected_error_is_recorded(
    script_ctx, monkeypatch
) -> None:
    db, class_id, item, _, failures = script_ctx
    monkeypatch.setattr(routes, "create_artifact_set", _raise(RuntimeError("bad")))

    with pytest.raises(RuntimeError):
        await routes.create_session_script_set(class_id, item.id, db, USER)

    assert failures[-1]["stage"] == "script_generation"
    assert failures[-1]["detail"] is None


def test_list_and_get_script_sets(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    set_id = uuid.uuid4()
    monkeypatch.setattr(routes, "list_artifact_sets", lambda **kwargs: [kwargs])
    monkeypatch.setattr(routes, "get_artifact_set", lambda **kwargs: kwargs)

    listed = routes.list_session_script_sets(class_id, item.id, db, USER)
    detail = routes.get_session_script_set(class_id, item.id, set_id, db, USER)

    assert listed[0]["session_id"] == item.id
    assert detail["artifact_set_id"] == set_id


async def test_regenerate_script_set_source_mismatch(script_ctx, monkeypatch) -> None:
    db, class_id, item, _, failures = script_ctx
    monkeypatch.setattr(
        routes,
        "get_artifact_set",
        lambda **kwargs: SimpleNamespace(source_file_id=str(uuid.uuid4())),
    )

    with pytest.raises(HTTPException) as exc:
        await routes.regenerate_session_script_set(
            class_id, item.id, uuid.uuid4(), db, USER
        )

    assert exc.value.status_code == 409
    assert failures[0]["stage"] == "persistence"


async def test_regenerate_script_set_success(script_ctx, monkeypatch) -> None:
    db, class_id, item, file, _ = script_ctx
    set_id = uuid.uuid4()
    calls: list[dict] = []
    monkeypatch.setattr(
        routes,
        "get_artifact_set",
        lambda **kwargs: SimpleNamespace(source_file_id=str(file.id)),
    )

    def fake_create(**kwargs):
        calls.append(kwargs)
        return "regenerated"

    monkeypatch.setattr(routes, "create_artifact_set", fake_create)

    result = await routes.regenerate_session_script_set(
        class_id,
        item.id,
        set_id,
        db,
        USER,
        TeacherJudgeSessionScriptCreateRequest(analysis_revision=3),
    )

    assert result == "regenerated"
    assert calls[0]["artifact_set_id"] == set_id


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------


def test_script_set_run_rejects_unsupported_scope(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(routes, "get_artifact_set", lambda **kwargs: None)

    with pytest.raises(HTTPException) as exc:
        routes.create_session_script_set_run(
            class_id,
            item.id,
            uuid.uuid4(),
            TeacherJudgeScriptSetRunRequest.model_construct(target_scope="manual"),
            db,
            USER,
        )

    assert exc.value.status_code == 422


def test_run_batch_and_run_listing_routes(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    batch_id = uuid.uuid4()
    monkeypatch.setattr(routes, "get_script_run_batch_public", lambda **kwargs: kwargs)
    monkeypatch.setattr(
        routes, "list_session_run_summaries", lambda *args: list(args[1:])
    )

    batch = routes.get_session_script_run_batch(class_id, item.id, batch_id, db, USER)
    runs = routes.list_session_runs(class_id, item.id, db, USER, 5, 10)

    assert batch["run_batch_id"] == batch_id
    assert runs == [class_id, item.id, 5, 10, None]


def _artifact_getter(db, monkeypatch, artifact):
    original_get = db.get

    def fake_get(model, ident, **kwargs):
        if model is TeacherJudgeScriptArtifact:
            return artifact
        return original_get(model, ident, **kwargs)

    monkeypatch.setattr(db, "get", fake_get)


def test_create_session_run_requires_session_artifact(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    _artifact_getter(
        db,
        monkeypatch,
        SimpleNamespace(teaching_class_id=class_id, session_id=uuid.uuid4()),
    )

    with pytest.raises(HTTPException) as exc:
        routes.create_session_run(
            class_id,
            item.id,
            uuid.uuid4(),
            TeacherJudgeScriptRunCreateRequest(target_vmids=[101]),
            db,
            USER,
        )

    assert exc.value.status_code == 404


def test_create_session_run_submits_run(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    artifact_id = uuid.uuid4()
    run_id = uuid.uuid4()
    submitted: list[str] = []
    created: list[dict] = []
    _artifact_getter(
        db,
        monkeypatch,
        SimpleNamespace(teaching_class_id=class_id, session_id=item.id),
    )

    def fake_create_run(**kwargs):
        created.append(kwargs)
        return SimpleNamespace(id=str(run_id))

    monkeypatch.setattr(routes, "create_script_run", fake_create_run)
    monkeypatch.setattr(routes, "execute_script_run", lambda rid: ("run", rid))
    monkeypatch.setattr(
        routes, "submit", lambda job, **kwargs: submitted.append(kwargs["task_id"])
    )
    monkeypatch.setattr(routes, "get_script_run_public", lambda **kwargs: kwargs)

    result = routes.create_session_run(
        class_id,
        item.id,
        artifact_id,
        TeacherJudgeScriptRunCreateRequest(target_vmids=[101, 101]),
        db,
        USER,
    )

    assert result["run_id"] == run_id
    assert result["artifact_id"] == artifact_id
    assert created[0]["target_vmids"] == [101]
    assert submitted == [f"teacher_judge_script_run:{run_id}"]


def test_mark_dispatch_failed_marks_every_run_and_expires_session(monkeypatch) -> None:
    marked: list[tuple[uuid.UUID, str, str]] = []
    monkeypatch.setattr(
        routes,
        "mark_run_executor_failed",
        lambda run_id, message, *, reason_code: marked.append(
            (run_id, message, reason_code)
        ),
    )
    expired: list[bool] = []
    fake_session = SimpleNamespace(expire_all=lambda: expired.append(True))
    first, second = uuid.uuid4(), uuid.uuid4()

    routes._mark_dispatch_failed(fake_session, [str(first), str(second)])  # type: ignore[arg-type]

    reason = "背景執行器未接受任務。"
    assert marked == [
        (first, reason, "executor_unavailable"),
        (second, reason, "executor_unavailable"),
    ]
    assert expired == [True]


# ---------------------------------------------------------------------------
# 回歸
# ---------------------------------------------------------------------------


def test_list_sessions_default_returns_more_than_50(ctx) -> None:
    import inspect

    db, class_id, _item = ctx
    # 預設不分頁：前端不帶參數時要拿到班級的全部對話
    assert (
        inspect.signature(routes.list_sessions).parameters["limit"].default.default
        is None
    )
    for index in range(54):
        db.add(
            TeacherJudgeSession(
                teaching_class_id=class_id,
                title=f"Week {index}",
                status=TeacherJudgeSessionStatus.active,
            )
        )
    db.commit()

    result = routes.list_sessions(
        class_id, db, USER, TeacherJudgeSessionStatus.active, 0, None
    )

    # ctx 已有一筆，54 筆新對話全部都要回來，不能截在 50
    assert len(result) == 55


def test_create_session_week_conflict_is_409(ctx, monkeypatch, free_week) -> None:
    db, class_id, _ = ctx
    monkeypatch.setattr(routes, "validate_selected_file", lambda *args: None)
    monkeypatch.setattr(
        db,
        "commit",
        _raise(_integrity("uq_teacher_judge_sessions_week")),
    )

    with pytest.raises(HTTPException) as exc:
        routes.create_session(
            class_id,
            TeacherJudgeSessionCreateRequest(
                teaching_class_week_id=WEEK_ID, title="Dup"
            ),
            db,
            USER,
        )

    assert exc.value.status_code == 409


def test_update_session_week_conflict_is_409(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(
        db,
        "commit",
        _raise(
            _integrity(
                "teacher_judge_sessions.teaching_class_week_id unique violation"
            )
        ),
    )

    with pytest.raises(HTTPException) as exc:
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(title="x"),
            db,
            USER,
        )

    assert exc.value.status_code == 409


def test_fork_session_week_conflict_is_409(ctx, monkeypatch, free_week) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(
        routes,
        "fork_session_data",
        _raise(_integrity("uq_teacher_judge_sessions_week")),
    )

    with pytest.raises(HTTPException) as exc:
        routes.fork_session(
            class_id,
            item.id,
            TeacherJudgeSessionForkRequest(
                title="Clone", teaching_class_week_id=WEEK_ID
            ),
            db,
            USER,
        )

    assert exc.value.status_code == 409


_WEEK_FK_MESSAGE = (
    'insert or update on table "teacher_judge_sessions" violates foreign '
    'key constraint "fk_teacher_judge_sessions_week_id" '
    "Key (teaching_class_week_id)=(x) is not present in table "
    '"teaching_class_weeks"'
)


def test_create_session_week_fk_violation_is_404(ctx, monkeypatch, free_week) -> None:
    # 週次在先前檢查後被刪掉時是外鍵錯誤，不是週次已被佔用。
    db, class_id, _ = ctx
    monkeypatch.setattr(routes, "validate_selected_file", lambda *args: None)
    monkeypatch.setattr(db, "commit", _raise(_integrity(_WEEK_FK_MESSAGE)))

    with pytest.raises(HTTPException) as exc:
        routes.create_session(
            class_id,
            TeacherJudgeSessionCreateRequest(
                teaching_class_week_id=WEEK_ID, title="Dup"
            ),
            db,
            USER,
        )

    assert exc.value.status_code == 404


def test_update_session_week_fk_violation_is_404(ctx, monkeypatch) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(db, "commit", _raise(_integrity(_WEEK_FK_MESSAGE)))

    with pytest.raises(HTTPException) as exc:
        routes.update_session(
            class_id,
            item.id,
            TeacherJudgeSessionUpdateRequest(title="x"),
            db,
            USER,
        )

    assert exc.value.status_code == 404


def test_fork_session_week_fk_violation_is_404(ctx, monkeypatch, free_week) -> None:
    db, class_id, item = ctx
    monkeypatch.setattr(
        routes,
        "fork_session_data",
        _raise(_integrity(_WEEK_FK_MESSAGE)),
    )

    with pytest.raises(HTTPException) as exc:
        routes.fork_session(
            class_id,
            item.id,
            TeacherJudgeSessionForkRequest(
                title="Clone", teaching_class_week_id=WEEK_ID
            ),
            db,
            USER,
        )

    assert exc.value.status_code == 404


def test_ensure_week_session_week_fk_violation_is_404(ctx, monkeypatch) -> None:
    db, class_id, _ = ctx
    monkeypatch.setattr(routes, "_validate_week", lambda *args: None)
    monkeypatch.setattr(routes, "_week_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        db, "get", lambda model, ident: SimpleNamespace(title="Week")
    )
    monkeypatch.setattr(
        routes, "create_blank_file", _raise(_integrity(_WEEK_FK_MESSAGE))
    )

    with pytest.raises(HTTPException) as exc:
        routes.ensure_week_session(class_id, WEEK_ID, db, USER)

    assert exc.value.status_code == 404


def _attachment(db, item, name: str) -> TeacherJudgeSessionAttachment:
    row = TeacherJudgeSessionAttachment(
        session_id=item.id,
        original_filename=name,
        media_type="text/plain",
        size_bytes=5,
        file_hash="0" * 64,
        storage_key=f"{uuid.uuid4().hex}.txt",
        extracted_text="hello",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_list_pending_session_attachments_excludes_sent(ctx) -> None:
    from app.models.teacher_judge_attachment import TeacherJudgeMessageAttachment

    db, class_id, item = ctx
    pending = _attachment(db, item, "pending.txt")
    sent = _attachment(db, item, "sent.txt")
    message = TeacherJudgeSessionMessage(
        session_id=item.id,
        role=TeacherJudgeMessageRole.user,
        content="m0",
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    db.add(
        TeacherJudgeMessageAttachment(
            attachment_id=sent.id, message_id=message.id
        )
    )
    db.commit()

    result = routes.list_pending_session_attachments(class_id, item.id, db, USER)

    assert [row.id for row in result] == [str(pending.id)]


def test_update_target_review_rejects_archived_session(ctx, monkeypatch) -> None:
    from app.ai.teacher_judge.schemas import TeacherJudgeTargetReviewUpdate

    db, class_id, item = ctx
    item.status = TeacherJudgeSessionStatus.archived
    db.add(item)
    db.commit()
    saved: list[object] = []
    monkeypatch.setattr(
        routes, "get_session_run_record", lambda *args: SimpleNamespace(id="run")
    )
    monkeypatch.setattr(
        routes, "save_target_review", lambda *args, **kwargs: saved.append(args)
    )

    with pytest.raises(HTTPException) as exc:
        routes._update_target_review(
            class_id,
            item.id,
            uuid.uuid4(),
            TeacherJudgeTargetReviewUpdate(feedback="new", decisions={}),
            db,
            USER,
            vmid=101,
        )

    assert exc.value.status_code == 409
    assert saved == []
