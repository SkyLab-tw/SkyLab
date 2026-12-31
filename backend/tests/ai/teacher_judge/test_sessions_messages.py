"""Split from tests/test_teacher_judge_sessions.py: session messages, attachments & script workflow.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlmodel import select

from app.ai.teacher_judge import attachment_service, session_service
from app.ai.teacher_judge import service as teacher_judge_service
from app.ai.teacher_judge import session_chat_service as chat_flow
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeSessionMessageCreateRequest,
    TeacherJudgeSessionScriptCreateRequest,
)
from app.ai.teacher_judge.service import TeacherJudgeChatResult
from app.api.routes import teacher_judge_sessions
from app.models.teacher_judge_attachment import TeacherJudgeMessageAttachment
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeMessageType,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
)
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand
from tests.ai.teacher_judge.helpers import (
    make_session,
    make_teacher_judge_file,
)


def test_reanalysis_workflow_message_uses_validated_blocker_details() -> None:
    workflow = session_service.reanalysis_workflow_message(
        [
            {
                "item_id": "architecture",
                "title": "程式架構品質",
                "status": "manual",
                "missing_information": [],
                "reason_code": "automatic_detection_unsupported",
                "detail": "目前沒有可安全讀取的檔案來源",
            }
        ],
        source_file_id=uuid.uuid4(),
        analysis_revision=4,
    )

    assert "目前沒有可安全讀取的檔案來源" in workflow["content"]
    assert workflow["metadata"]["item_results"][0]["detail"] == (
        "目前沒有可安全讀取的檔案來源"
    )
    assert workflow["metadata"]["conversation_focus"]["requirements"][0][
        "detail"
    ] == "目前沒有可安全讀取的檔案來源"


@pytest.mark.asyncio
async def test_refine_auto_teacher_typed_plan_is_script_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    rubric_file.analysis_json = {
        "items": [
            {
                "id": "teacher-evidence",
                "title": "檢查 main.py 內容",
                "checked": False,
                "detectable": "auto",
                "judgement_mode": "teacher",
                "detection_method": "讀取 main.py 內容供導師查看",
                "missing_information": [],
                "check_steps": [
                    {
                        "id": "teacher-evidence.read",
                        "title": "讀取 main.py",
                        "collector": {
                            "type": "file_text",
                            "path": "/srv/student/main.py",
                            "encoding": "utf-8",
                            "read_mode": "head",
                            "lines": 200,
                        },
                    }
                ],
            }
        ]
    }
    db.add(rubric_file)
    db.commit()
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Typed teacher evidence",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    async def fake_chat(*args, **kwargs):
        assert kwargs["is_refine"] is True
        return TeacherJudgeChatResult("這項目會收集結果，交由導師查看。", None, {})

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="請重新核對整張檢查表",
            is_refine=True,
        ),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.assistant_message.metadata_json["status"] == "resolved"
    assert result.assistant_message.metadata_json["script_ready"] is True
    assert "可開始製作檢查腳本" in result.assistant_message.content


@pytest.mark.asyncio
async def test_message_without_rubric_is_saved_and_uses_general_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Chat first",
        summary="先前已確認要保留 Python 檢查。",
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    async def fake_chat(messages, rubric_context, **kwargs):
        assert "保留 Python 檢查" in messages[0].content
        assert messages[-1].content == "先討論檢查需求"
        assert rubric_context == "{}"
        assert kwargs["is_refine"] is False
        assert kwargs["template_key"] == "linux"
        return TeacherJudgeChatResult("可以，先描述目標環境。", None, {})

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(content="先討論檢查需求"),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.user_message.content == "先討論檢查需求"
    assert result.assistant_message.content == "可以，先描述目標環境。"
    assert result.rubric_proposal is None
    assert len(db.exec(select(TeacherJudgeSessionMessage)).all()) == 2


@pytest.mark.asyncio
async def test_message_without_rubric_does_not_claim_proposal_was_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    item = TeacherJudgeSession(teaching_class_id=class_id, title="Chat first")
    db.add(item)
    db.commit()
    db.refresh(item)

    async def fake_chat(*args, **kwargs):
        return TeacherJudgeChatResult("檔案格式檢查：Ready，已放入提案。", [
                {
                    "id": "item-file-format",
                    "title": "檔案格式檢查",
                    "operation": "add",
                }
            ], {})

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(content="檢查檔案格式"),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.rubric_proposal is None
    assert "尚未選擇檢查表來源" in result.assistant_message.content
    assert "已放入提案" not in result.assistant_message.content


@pytest.mark.asyncio
async def test_message_does_not_enable_script_creation_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    rubric_file.analysis_json = {
        "items": [
            {
                "id": "item-1",
                "title": "程式可執行",
                "checked": False,
                "detectable": "auto",
                "detection_method": "exit code",
                "check_steps": [],
                "fallback": None,
            }
        ]
    }
    db.add(rubric_file)
    db.commit()
    db.refresh(rubric_file)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Create script from chat",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    captured_chat_kwargs: dict[str, object] = {}

    async def fake_chat(messages, rubric_context, **kwargs):
        captured_chat_kwargs.update(kwargs)
        return TeacherJudgeChatResult("請使用檢查表右下角的儲存並製作按鈕。", None, {})

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(content="可以幫我製作檢查腳本嗎"),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.assistant_message.content == "請使用檢查表右下角的儲存並製作按鈕。"
    # 聊天只走一般對話路徑：傳給模型的參數必須是現行固定清單，
    # 多傳任何一個參數（例如啟用腳本製作流程的開關）都會讓這裡失敗。
    assert set(captured_chat_kwargs) == {
        "is_refine",
        "template_key",
        "template_commands",
        "environment_keys",
        "machine_context",
        "machine_entries",
        "attachment_context",
        "analysis_revision",
        "rubric_available",
    }
    # 一般對話的回覆不可帶任何觸發腳本製作的動作欄位。
    assert set(result.assistant_message.metadata_json) == {"metrics"}
    assert db.exec(select(TeacherJudgeScriptArtifact)).all() == []


@pytest.mark.asyncio
async def test_session_script_set_revision_conflict_is_saved_to_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Script set stale revision",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    with pytest.raises(HTTPException) as exc_info:
        await teacher_judge_sessions.create_session_script_set(
            class_id,
            item.id,
            db,
            SimpleNamespace(id=uuid.uuid4()),
            TeacherJudgeSessionScriptCreateRequest(analysis_revision=99),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "teacher_judge_analysis_revision_conflict"
    outcome = db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant
        )
    ).one()
    assert outcome.metadata_json["stage"] == "persistence"
    assert outcome.metadata_json["reason_code"] == "analysis_revision_conflict"
    assert "沒有覆蓋" in outcome.content


@pytest.mark.asyncio
async def test_session_script_set_preflight_blocker_is_saved_to_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    rubric_file.analysis_json = {
        "items": [
            {
                "id": "item-port",
                "title": "確認服務 Port",
                "checked": False,
                "detectable": "partial",
                "detection_method": "檢查服務",
                "missing_information": ["服務 Port"],
                "check_steps": [],
                "fallback": None,
            }
        ]
    }
    db.add(rubric_file)
    db.commit()
    db.refresh(rubric_file)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Script set preflight",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    with pytest.raises(HTTPException) as exc_info:
        await teacher_judge_sessions.create_session_script_set(
            class_id,
            item.id,
            db,
            SimpleNamespace(id=uuid.uuid4()),
            TeacherJudgeSessionScriptCreateRequest(
                analysis_revision=rubric_file.analysis_revision
            ),
        )

    assert exc_info.value.status_code == 422
    outcome = db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant
        )
    ).one()
    assert outcome.metadata_json["stage"] == "script_preflight"
    assert outcome.metadata_json["status"] == "needs_information"
    assert outcome.metadata_json["reason_code"] == "teacher_judge_script_not_ready"
    assert "服務 Port" in outcome.content


@pytest.mark.asyncio
async def test_session_script_set_compile_failure_is_saved_to_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Script set compile failure",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    user = SimpleNamespace(id=uuid.uuid4())

    def failed_artifact_set(**kwargs):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "teacher_judge_check_plan_invalid",
                "message": "完整 Check Plan 未通過契約驗證。",
                "issues": [{"message": "assertion 不完整"}],
            },
        )

    monkeypatch.setattr(
        teacher_judge_sessions,
        "_session_rubric_for_script_set",
        lambda **kwargs: (
            item,
            rubric_file,
            TeacherJudgeRubricAnalysis(items=[]),
        ),
    )
    monkeypatch.setattr(
        teacher_judge_sessions, "create_artifact_set", failed_artifact_set
    )

    with pytest.raises(HTTPException) as exc_info:
        await teacher_judge_sessions.create_session_script_set(
            class_id,
            item.id,
            db,
            user,
            TeacherJudgeSessionScriptCreateRequest(
                analysis_revision=rubric_file.analysis_revision
            ),
        )

    assert exc_info.value.status_code == 422
    outcome = db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant
        )
    ).one()
    assert outcome.metadata_json["stage"] == "script_generation"
    assert outcome.metadata_json["status"] == "analysis_error"
    assert outcome.metadata_json["reason_code"] == "teacher_judge_check_plan_invalid"


@pytest.mark.asyncio
async def test_message_can_send_parsed_attachment_without_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    item = TeacherJudgeSession(teaching_class_id=class_id, title="Attachment chat")
    db.add(item)
    db.commit()
    db.refresh(item)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(attachment_service, "ATTACHMENT_ROOT", tmp_path)
    attachment = attachment_service.create_attachment(
        db,
        session_id=item.id,
        uploaded_by=None,
        filename="requirements.md",
        media_type="text/markdown",
        file_bytes=b"# Requirements\nExpose port 8080.",
    )

    async def fake_itemwise(**kwargs):
        assert "requirements.md" in kwargs["attachment_context"]
        assert "port 8080" in kwargs["attachment_context"]
        return teacher_judge_service.TeacherJudgeItemwiseResult(
            reply="這份附件中沒有辨識出可核查的評分列。",
            proposal=None,
            metrics={"total_tokens": 1},
            item_results=[],
        )

    monkeypatch.setattr(
        teacher_judge_sessions, "analyze_attachments_itemwise", fake_itemwise
    )
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(attachment_ids=[attachment.id]),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.user_message.content == ""
    assert [row.original_filename for row in result.user_message.attachments] == [
        "requirements.md"
    ]
    link = db.get(TeacherJudgeMessageAttachment, attachment.id)
    assert link is not None
    assert link.message_id == uuid.UUID(result.user_message.id)


@pytest.mark.asyncio
async def test_attachment_proposal_is_recoverable_but_not_applied_automatically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Attachment proposal",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    original_analysis = dict(rubric_file.analysis_json)
    original_revision = rubric_file.analysis_revision
    proposal = [
        {
            "op": "add",
            "item": {
                "id": "item-1",
                "title": "檢查 Port 8080",
                "checked": False,
                "detectable": "auto",
                "detection_method": "檢查 listening socket",
                "missing_information": [],
                "check_steps": [],
                "fallback": None,
            },
        }
    ]
    captured_chat_kwargs = {}

    async def fake_chat(*_args, **kwargs):
        captured_chat_kwargs.update(kwargs)
        return TeacherJudgeChatResult("已建立一項可確認的提案。", proposal, {"total_tokens": 1})

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="請從附件加入 Port 8080 檢查",
            analysis_revision=original_revision,
        ),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.rubric_proposal == proposal
    assert result.base_revision == original_revision
    assert captured_chat_kwargs["analysis_revision"] == original_revision
    assert captured_chat_kwargs["rubric_available"] is True
    assert result.assistant_message.metadata_json["rubric_proposal"] == proposal
    assert result.assistant_message.metadata_json["analysis_revision"] == original_revision
    assert "base_revision" not in result.assistant_message.metadata_json
    assert result.assistant_message.message_type == "chat"
    db.refresh(rubric_file)
    assert rubric_file.analysis_revision == original_revision
    assert rubric_file.analysis_json == original_analysis


@pytest.mark.asyncio
async def test_attachment_message_runs_itemwise_analysis_and_records_results(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Itemwise attachment",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(attachment_service, "ATTACHMENT_ROOT", tmp_path)
    attachment = attachment_service.create_attachment(
        db,
        session_id=item.id,
        uploaded_by=None,
        filename="rubric.md",
        media_type="text/markdown",
        file_bytes="| 審查重點 |\n| 確認 Python 版本 |".encode(),
    )
    captured_kwargs = {}
    original_revision = rubric_file.analysis_revision
    ready_operation = {
        "id": "item-attachment-1",
        "operation": "add",
        "title": "確認 Python 版本",
        "checked": False,
        "detectable": "auto",
        "judgement_mode": "ai",
        "detection_method": "執行 python --version。",
        "missing_information": [],
        "check_steps": [],
        "fallback": None,
    }

    async def fake_itemwise(**kwargs):
        captured_kwargs.update(kwargs)
        return teacher_judge_service.TeacherJudgeItemwiseResult(
            reply="已逐項核查附件中的 2 個項目。",
            proposal=[ready_operation],
            metrics={"total_tokens": 1},
            item_results=[
                {
                    "source_index": 1,
                    "source_label": "第 1 列",
                    "title": "確認 Python 版本",
                    "description": "",
                    "status": "ready",
                    "operation": ready_operation,
                    "missing_information": [],
                    "detail": "",
                },
                {
                    "source_index": 2,
                    "source_label": "第 2 列",
                    "title": "Port 8080",
                    "description": "",
                    "status": "needs_information",
                    "operation": None,
                    "missing_information": ["連接埠"],
                    "detail": "請補充 Port",
                },
            ],
        )

    monkeypatch.setattr(
        teacher_judge_sessions, "analyze_attachments_itemwise", fake_itemwise
    )
    monkeypatch.setattr(
        chat_flow, "get_enabled_template_commands", lambda *a, **k: []
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="幫我增加這些項目",
            attachment_ids=[attachment.id],
        ),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert captured_kwargs["rubric_available"] is True
    assert captured_kwargs["teacher_message"] == "幫我增加這些項目"
    assert captured_kwargs["analysis_revision"] == rubric_file.analysis_revision
    assert result.rubric_proposal == [ready_operation]
    item_results = result.assistant_message.metadata_json["item_results"]
    assert [row["status"] for row in item_results] == ["ready", "needs_information"]
    assert item_results[1]["item_id"] == "attachment-item-2"
    focus = result.assistant_message.metadata_json["conversation_focus"]
    assert focus["source_file_id"] == str(rubric_file.id)
    assert focus["analysis_revision"] == original_revision
    assert focus["requirements"][0]["target_item_id"] == "attachment-item-2"
    assert focus["requirements"][0]["missing_information"] == ["連接埠"]
    assert result.assistant_message.metadata_json["rubric_proposal"] == [ready_operation]
    assert result.assistant_message.message_type == "chat"
    db.refresh(rubric_file)
    assert rubric_file.analysis_revision == original_revision


@pytest.mark.asyncio
async def test_refine_message_uses_the_rubric_polish_prompt_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Polish rubric",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    async def fake_chat(messages, rubric_context, **kwargs):
        assert messages[-1].content == "請審核並潤飾目前的檢查表"
        assert '"items": []' in rubric_context
        assert kwargs["is_refine"] is True
        return TeacherJudgeChatResult("檢查完畢，檢查表目前狀態良好。", None, {})

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="請審核並潤飾目前的檢查表",
            is_refine=True,
        ),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.assistant_message.content.startswith("重新核對後")
    assert result.rubric_proposal == []
    assert result.user_message.metadata_json["ui_hidden"] is True
    assert result.assistant_message.message_type == "chat"
    assert "ui_hidden" not in result.assistant_message.metadata_json
    assert result.assistant_message.metadata_json["status"] == "needs_information"
    assert result.assistant_message.metadata_json["script_ready"] is False
    assert result.assistant_message.metadata_json["conversation_focus"][
        "source_file_id"
    ] == str(rubric_file.id)
    assert (
        result.assistant_message.metadata_json["conversation_focus"]["requirements"][0][
            "status"
        ]
        == "needs_information"
    )


@pytest.mark.asyncio
async def test_refine_message_uses_server_readiness_and_saves_resolved_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    rubric_file.analysis_json = {
        "items": [
            {
                "id": "item-port",
                "title": "確認服務 Port",
                "checked": False,
                "detectable": "auto",
                "detection_method": "檢查 listening socket",
                "missing_information": [],
                "check_steps": [
                    {
                        "id": "port.listen",
                        "title": "列出 listening socket",
                        "collector": {
                            "type": "command",
                            "argv": ["ss", "-lnt"],
                            "timeout_seconds": 10,
                        },
                        "assertion": {
                            "type": "text_contains",
                            "expected": "LISTEN",
                        },
                    }
                ],
                "fallback": None,
            }
        ]
    }
    db.add(rubric_file)
    db.commit()
    db.refresh(rubric_file)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Resolved refine",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    async def fake_chat(messages, rubric_context, **kwargs):
        assert kwargs["is_refine"] is True
        return TeacherJudgeChatResult("模型回覆不作為安全閘門。", [], {})

    command = TeacherJudgeTemplateCommand(
        template_key="linux",
        command_key="system.run_command",
        command_label="執行唯讀命令",
        category="diagnostic",
        command_template="argv + timeout",
        description="受控唯讀命令",
        risk_level="read_only",
        requires_confirmation=False,
    )
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [command],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="請審核並潤飾目前的檢查表",
            is_refine=True,
        ),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.rubric_proposal == []
    assert "可開始製作" in result.assistant_message.content
    assert result.assistant_message.metadata_json["status"] == "resolved"
    assert result.assistant_message.metadata_json["script_ready"] is True
    assert result.assistant_message.metadata_json["conversation_focus"][
        "requirements"
    ] == [
        {
            "focus_key": "workflow",
            "status": "none",
            "known_information": [],
            "missing_information": [],
            "reason_code": "",
        }
    ]


@pytest.mark.asyncio
async def test_refine_message_preserves_ready_proposal_rows_alongside_blockers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    rubric_file.analysis_json = {
        "items": [
            {
                "id": "existing",
                "title": "既有服務",
                "checked": False,
                "detectable": "partial",
                "detection_method": "檢查服務",
                "missing_information": ["服務 Port"],
                "check_steps": [
                    {
                        "template_key": "linux",
                        "command_key": "system.run_command",
                        "parameters": {
                            "argv": ["systemctl", "is-active", "api"],
                            "timeout_seconds": 10,
                            "success_criteria": "exit code 為 0",
                        },
                    }
                ],
                "fallback": None,
            }
        ]
    }
    db.add(rubric_file)
    db.commit()
    db.refresh(rubric_file)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Mixed refine",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    proposal = [
        {
            "id": "ready-new",
            "title": "確認 Python 版本",
            "operation": "add",
            "checked": False,
            "detectable": "auto",
            "detection_method": "執行 python --version",
            "missing_information": [],
            "check_steps": [
                {
                    "id": "python.version",
                    "title": "Python 版本",
                    "collector": {"type": "command", "argv": ["python", "--version"]},
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
            "fallback": None,
        }
    ]

    async def fake_chat(*args, **kwargs):
        return TeacherJudgeChatResult("模型回覆不作為安全閘門。", proposal, {})

    command = TeacherJudgeTemplateCommand(
        template_key="linux",
        command_key="system.run_command",
        command_label="執行唯讀命令",
        category="diagnostic",
        command_template="argv + timeout",
        description="受控唯讀命令",
        risk_level="read_only",
        requires_confirmation=False,
    )
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fake_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [command],
    )

    result = await teacher_judge_sessions.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="請審核並潤飾目前的檢查表",
            is_refine=True,
        ),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    assert result.rubric_proposal == proposal
    rows = result.assistant_message.metadata_json["item_results"]
    assert any(
        row["item_id"] == "ready-new" and row["status"] == "ready" for row in rows
    )
    assert any(row["status"] == "needs_information" for row in rows)
    assert result.assistant_message.metadata_json["script_ready"] is False


@pytest.mark.asyncio
async def test_message_failure_is_saved_as_visible_processing_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Failure outcome",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    async def fail_chat(*args, **kwargs):
        raise HTTPException(status_code=503, detail="upstream secret detail")

    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)
    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", fail_chat)
    monkeypatch.setattr(
        chat_flow,
        "get_enabled_template_commands",
        lambda *args, **kwargs: [],
    )

    with pytest.raises(HTTPException) as exc_info:
        await teacher_judge_sessions.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(content="請重新核對"),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert exc_info.value.status_code == 503
    assert "upstream secret detail" not in str(exc_info.value.detail)
    rows = db.exec(
        select(TeacherJudgeSessionMessage).order_by(
            TeacherJudgeSessionMessage.created_at,
            TeacherJudgeSessionMessage.id,
        )
    ).all()
    assert rows[-1].role == TeacherJudgeMessageRole.assistant
    assert rows[-1].message_type == TeacherJudgeMessageType.chat
    assert rows[-1].metadata_json["status"] == "analysis_error"
    assert rows[-1].metadata_json["stage"] == "reanalysis"
    assert "upstream secret detail" not in rows[-1].content
    assert "這不是缺少你的資料" in rows[-1].content


@pytest.mark.asyncio
async def test_message_rejects_stale_rubric_revision_before_ai_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    rubric_file = make_teacher_judge_file(db, class_id)
    item = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="Revision guard",
        selected_file_id=rubric_file.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    async def should_not_call_ai(*args, **kwargs):
        raise AssertionError("stale requests must fail before AI call")

    monkeypatch.setattr(teacher_judge_sessions, "chat_with_rubric", should_not_call_ai)

    with pytest.raises(HTTPException) as exc_info:
        await teacher_judge_sessions.create_message(
            class_id,
            item.id,
            TeacherJudgeSessionMessageCreateRequest(
                content="請更新檢查表",
                analysis_revision=99,
            ),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "teacher_judge_analysis_revision_conflict"
    assert db.exec(select(TeacherJudgeSessionMessage)).all() == []


def test_message_content_redacts_common_secrets() -> None:
    content = session_service.redact_message_content(
        "token=abc123 password: hunter2\n"
        "-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----"
    )

    assert "abc123" not in content
    assert "hunter2" not in content
    assert "\nsecret\n" not in content
    assert content.count("[REDACTED]") == 2


def test_message_content_redacts_env_json_and_bearer_secrets() -> None:
    content = session_service.redact_message_content(
        "POSTGRES_PASSWORD=hunter2\n"
        "OPENAI_API_KEY=sk-12345\n"
        "access_token=abc123\n"
        "DB_SECRET='s3cr3t'\n"
        '"password": "json-secret"\n'
        "Authorization: Bearer eyJabc123\n"
        "Authorization: Basic dXNlcjpwYXNzdw==\n"
    )

    for secret in (
        "hunter2",
        "sk-12345",
        "abc123",
        "s3cr3t",
        "json-secret",
        "eyJabc123",
        "dXNlcjpwYXNzdw==",
    ):
        assert secret not in content
    assert "POSTGRES_PASSWORD=[REDACTED]" in content
    assert "OPENAI_API_KEY=[REDACTED]" in content
    assert 'DB_SECRET=\'[REDACTED]\'' in content
    assert '"password": "[REDACTED]"' in content
    assert content.count("Authorization: [REDACTED]") == 2


def test_message_content_redacts_quoted_values_with_embedded_quotes() -> None:
    # 引號包住的值可能含有另一種引號，或跳脫過的引號，整段都要遮掉。
    cases = (
        ("password=\"p'ssw0rd\"", "p'ssw0rd", "ssw0rd"),
        ("password: 'a\"bcd'", "a\"bcd", "bcd"),
        (r'password="a\"bc"', 'a\\"bc', 'bc"'),
    )
    for content, value, fragment in cases:
        redacted = session_service.redact_message_content(content)
        assert value not in redacted
        assert fragment not in redacted
        assert "[REDACTED]" in redacted


def test_message_content_redacts_escaped_json_and_secret_key_env() -> None:
    content = session_service.redact_message_content(
        r'{\"password\": \"hunter2\"}'
        "\nSECRET_KEY=sk-live-12345\n"
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIKrXsKtnT\n"
    )

    assert "hunter2" not in content
    assert "sk-live-12345" not in content
    assert "wJalrXUtnFEMIKrXsKtnT" not in content
    assert "[REDACTED]" in content


def test_message_content_redacts_authorization_with_quote_prefixes() -> None:
    # scheme 前面可能有跳脫引號、f 字串引號、反引號或沒閉合的引號，
    # 這些前綴連同 scheme 與 token 都要整段遮掉，不能只遮掉 Bearer。
    cases = (
        r'{\"Authorization\": \"Bearer eyJabc\"}',
        "headers={'Authorization': f'Bearer eyJabc'}",
        "Authorization: `Bearer eyJabc`",
        'Authorization: "Bearer eyJabc',
    )
    for content in cases:
        redacted = session_service.redact_message_content(content)
        assert "eyJabc" not in redacted
        assert "Bearer" not in redacted
        assert "[REDACTED]" in redacted


def test_message_content_redacts_escaped_json_secret_with_space() -> None:
    # 跳脫引號包住且值含空白時，整段值都要遮掉，不能只遮掉第一個字串片段。
    redacted = session_service.redact_message_content(r'{\"password\": \"a b\"}')

    assert "a b" not in redacted
    assert ' b\\"}' not in redacted
    assert "[REDACTED]" in redacted


def test_message_content_authorization_does_not_eat_next_line() -> None:
    # 沒有 scheme 時，值只能吃到行尾，不能把下一行的第一個字當成 scheme 吃掉。
    redacted = session_service.redact_message_content(
        "Authorization: eyJabc\nNext line"
    )

    assert redacted == "Authorization: [REDACTED]\nNext line"


def test_message_content_redaction_handles_long_whitespace_quickly() -> None:
    # 關鍵字後面接長串空白時，分隔符不該二次方回溯。
    for content in ("password" + " " * 19000, "authorization" + " " * 19000):
        started = time.perf_counter()
        redacted = session_service.redact_message_content(content)
        assert time.perf_counter() - started < 0.5
        assert redacted == content


def test_message_public_normalizes_only_whitespace_entities() -> None:
    item = TeacherJudgeSessionMessage(
        session_id=uuid.uuid4(),
        role=TeacherJudgeMessageRole.assistant,
        content="CPU&#x20;資訊&#32;&nbsp;<b>純文字</b>",
    )

    public = session_service.message_public(item)

    assert public.content == "CPU 資訊  <b>純文字</b>"
