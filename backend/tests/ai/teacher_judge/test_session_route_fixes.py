"""回歸測試：Teacher Judge session 路由。

- 等待 LLM 期間不能握著 DB 交易（PgBouncer transaction pooling 下會佔住連線）。
- 錯誤訊息走 i18n，不再寫死中文。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlmodel import select

from app.ai.teacher_judge import session_chat_service as chat_flow
from app.ai.teacher_judge.schemas import TeacherJudgeSessionMessageCreateRequest
from app.ai.teacher_judge.service import (
    TeacherJudgeChatResult,
)
from app.api.routes import teacher_judge_sessions
from app.core.i18n import translate
from app.core.request_context import RequestContext, set_request_context
from app.infrastructure.ai.vllm_client import VLLMTruncatedError
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
)
from tests.ai.teacher_judge.helpers import make_session


@pytest.fixture
def english():
    set_request_context(RequestContext(language="en"))
    yield
    set_request_context(RequestContext())


def _chat_session(db) -> tuple[uuid.UUID, TeacherJudgeSession]:
    class_id = uuid.uuid4()
    item = TeacherJudgeSession(teaching_class_id=class_id, title="Chat first")
    db.add(item)
    db.commit()
    db.refresh(item)
    return class_id, item


def _patch_common(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )


def test_admit_duplicate_request_uses_i18n_message(english) -> None:
    db = make_session()
    class_id, item = _chat_session(db)
    db.add(
        TeacherJudgeSessionMessage(
            session_id=item.id,
            role=TeacherJudgeMessageRole.user,
            content="進行中",
            created_by=uuid.uuid4(),
            metadata_json={"processing": True, "processing_deadline": 9999999999},
        )
    )
    db.commit()

    with pytest.raises(HTTPException) as exc:
        chat_flow.admit_chat_message(
            db,
            teaching_class_id=class_id,
            session_id=item.id,
            payload=TeacherJudgeSessionMessageCreateRequest(content="再送"),
            user_id=uuid.uuid4(),
            on_staged=lambda _admission: None,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "teacher_judge_request_in_progress"
    assert exc.value.detail["message"] == translate(
        "teacherJudgeSessions.requestInProgress", "en"
    )


def test_dismiss_missing_proposal_uses_i18n_message(
    english, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = make_session()
    class_id, item = _chat_session(db)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "get_session", lambda *args: item)

    with pytest.raises(HTTPException) as exc:
        teacher_judge_sessions.dismiss_message_proposal(
            class_id,
            item.id,
            uuid.uuid4(),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == translate(
        "teacherJudgeSessions.proposalMessageNotFound", "en"
    )


@pytest.mark.asyncio
async def test_structured_validation_failure_keeps_code_and_item_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id, item = _chat_session(db)
    _patch_common(monkeypatch)

    async def fake_chat(messages, rubric_context, **kwargs):
        return TeacherJudgeChatResult("提案", [], {})

    def failing_build(*_args, **_kwargs):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "teacher_judge_target_node_required",
                "message": "可執行的提案項目必須指定 target_node_key。",
                "item_ids": ["item-1", "item-2"],
            },
        )

    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(teacher_judge_sessions, "build_chat_assistant", failing_build)
    monkeypatch.setattr(
        teacher_judge_sessions,
        "recover_chat_failure",
        lambda *args, **kwargs: {
            "content": "這次系統處理在處理階段沒有成功。",
            "metadata": {},
        },
    )

    with pytest.raises(HTTPException) as caught:
        await teacher_judge_sessions.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="檢查服務"),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert caught.value.status_code == 422
    assert caught.value.detail["code"] == "teacher_judge_target_node_required"
    assert caught.value.detail["item_ids"] == ["item-1", "item-2"]


@pytest.mark.asyncio
async def test_chat_llm_call_runs_without_an_open_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id, item = _chat_session(db)
    seen: list[bool] = []

    async def fake_chat(messages, rubric_context, **kwargs):
        seen.append(db.in_transaction())
        assert messages[-1].content == "先討論檢查需求"
        return TeacherJudgeChatResult("可以，先描述目標環境。", None, {})

    _patch_common(monkeypatch)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(content="先討論檢查需求"),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert seen == [False]
    assert result.assistant_message.content == "可以，先描述目標環境。"


@pytest.mark.asyncio
async def test_empty_message_error_is_translated(
    monkeypatch: pytest.MonkeyPatch, english: None
) -> None:
    db = make_session()
    class_id, item = _chat_session(db)
    _patch_common(monkeypatch)

    with pytest.raises(HTTPException) as caught:
        await teacher_judge_sessions.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="   "),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert caught.value.status_code == 422
    assert caught.value.detail == "Enter a message or add at least one attachment."


def test_missing_attachment_error_is_translated(
    monkeypatch: pytest.MonkeyPatch, english: None
) -> None:
    db = make_session()
    class_id, item = _chat_session(db)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    with pytest.raises(HTTPException) as caught:
        teacher_judge_sessions.delete_session_attachment(
            class_id, item.id, uuid.uuid4(), db, SimpleNamespace(id=uuid.uuid4())
        )

    assert caught.value.status_code == 404
    assert caught.value.detail == "Attachment not found."


@pytest.mark.asyncio
async def test_truncated_chat_returns_502_with_batching_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 模型輸出被截斷時要回 502 並說明分批送出，不可漏成 500；
    # 存進對話的失敗訊息也要是截斷專屬的說明，並保留截斷輪的用量。
    db = make_session()
    class_id, item = _chat_session(db)
    _patch_common(monkeypatch)
    recorded: list[dict] = []
    monkeypatch.setattr(
        chat_flow,
        "record_ai_template_call",
        lambda **kwargs: recorded.append(kwargs),
    )

    async def truncated_chat(messages, rubric_context, **kwargs):
        exc = VLLMTruncatedError("Model output was truncated before completion")
        exc.metrics = {  # type: ignore[attr-defined]
            "prompt_tokens": 100,
            "completion_tokens": 4096,
            "total_tokens": 4196,
            "elapsed_seconds": 1.0,
            "tokens_per_second": 4096.0,
            "usage_reported": True,
            "response_model": "test-model",
        }
        raise exc

    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", truncated_chat)

    with pytest.raises(HTTPException) as caught:
        await teacher_judge_sessions.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="檢查很多服務"),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert caught.value.status_code == 502
    assert "分批送出" in caught.value.detail
    assistants = db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.session_id == item.id,
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant,
        )
    ).all()
    assert len(assistants) == 1
    assert assistants[0].metadata_json["reason_code"] == (
        "teacher_judge_output_truncated"
    )
    assert "分批送出" in assistants[0].content
    assert recorded and recorded[0]["status"] == "error"
    assert recorded[0]["error_message"] == "model_output_truncated"
    assert recorded[0]["metrics"]["completion_tokens"] == 4096
