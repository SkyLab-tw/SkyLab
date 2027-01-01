"""Absolute paths and location verdicts agree at every proposal boundary."""

import uuid
from types import SimpleNamespace

import pytest

from app.ai.teacher_judge import (
    chat_assistant,
    proposal_dispatch,
)
from app.ai.teacher_judge import session_chat_service as chat_flow
from app.ai.teacher_judge.proposal_dispatch import ToolTurnState
from app.ai.teacher_judge.schemas import (
    TeacherJudgeSessionMessageCreateRequest,
)
from app.ai.teacher_judge.service import TeacherJudgeChatResult
from app.api.routes import teacher_judge_sessions as routes
from app.models.teacher_judge_session import (
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
)
from tests.ai.teacher_judge.helpers import (
    make_session,
    make_teacher_judge_file,
)
from tests.ai.teacher_judge.test_finalizer_path_conflicts import (
    file_item,
    tool_state,
)


@pytest.mark.parametrize("finalizer", [False, True])
def test_index_never_authorizes_edit(finalizer):
    item = file_item()
    state = tool_state(item)
    state["finalizer"] = finalizer
    proposal_dispatch.execute_checklist_tool("list_checklist", {}, ToolTurnState(**state))
    result = proposal_dispatch.execute_checklist_tool("edit_checklist_item", {"id": item["id"], "title": "updated"}, ToolTurnState(**state))
    assert result["reason_code"] == "checklist_item_not_read"
    assert result["teacher_input_required"] is False


async def test_finalizer_explanation_uses_actual_blocker_not_false_model_path_claim(monkeypatch):
    item = file_item()
    item["check_steps"][0].pop("assertion")
    false_reply = "目前缺少檔案的完整路徑資訊，請提供 /root/test/test.txt 在 P1 與 P2 上的絕對路徑。"

    async def fake_chat(*args, **kwargs):
        assert kwargs["is_refine"] is True
        return TeacherJudgeChatResult(false_reply, [], {})

    monkeypatch.setattr(routes, "_access", lambda *args: None)
    monkeypatch.setattr(chat_flow, "get_enabled_template_commands", lambda *args, **kwargs: [])
    monkeypatch.setattr(routes, "chat_with_rubric", fake_chat)
    with make_session() as db:
        class_id = uuid.uuid4()
        file = make_teacher_judge_file(db, class_id)
        file.analysis_json = {"items": [item]}
        chat_session = TeacherJudgeSession(
            teaching_class_id=class_id, title="檔案檢查", selected_file_id=file.id,
        )
        db.add_all([file, chat_session])
        db.commit()
        result = await routes.create_message(
            class_id, chat_session.id,
            TeacherJudgeSessionMessageCreateRequest(content="儲存並製作", is_refine=True),
            db, SimpleNamespace(id=uuid.uuid4()),
        )
        assistant = db.get(TeacherJudgeSessionMessage, uuid.UUID(result.assistant_message.id))
        assert assistant.content == result.assistant_message.content
        assert assistant.metadata_json["status"] == "analysis_error"
        assert assistant.metadata_json["script_ready"] is False
        assert "缺少檔案的完整路徑" not in assistant.content
        assert "請提供" not in assistant.content
        assert assistant.metadata_json["item_results"][0]["missing_information"] == []
        db.refresh(file)
        assert file.analysis_json == {"items": [item]}


@pytest.mark.parametrize("status", ["error", "rejected", "duplicate"])
def test_unresolved_tool_failure_blocks_finalizer_consistently(monkeypatch, status):
    item = file_item()
    monkeypatch.setattr(chat_assistant, "load_class_machine_nodes", lambda *args: [])
    workflow = chat_assistant.refine_readiness_workflow(
        None, teaching_class_id=uuid.uuid4(), session_id=uuid.uuid4(),
        file=SimpleNamespace(id=uuid.uuid4(), analysis_json={"items": [item]}),
        proposal=[], template_commands=[], analysis_revision=1,
        tool_calls=[{"status": status, "item_id": item["id"], "title": item["title"], "reason_code": "check_plan_contract_invalid"}],
    )
    assert workflow["metadata"]["script_ready"] is False
    assert workflow["metadata"]["status"] == "analysis_error"
