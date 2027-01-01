"""Split from tests/test_rubric_template_commands.py: prompts, follow-ups, backend-guardrails & unavailable replies."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.ai.teacher_judge import chat_transport, proposal_replies, rubric_normalization
from app.ai.teacher_judge import service as teacher_judge_service
from app.ai.teacher_judge.schemas import TeacherJudgeRubricItem
from app.ai.teacher_judge.template_command_service import (
    GENERAL_COMMAND,
)
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    scripted_vllm,
    tool_call_message,
)


def test_generic_command_missing_target_uses_teacher_facing_description() -> None:
    normalized = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "item-1",
                "title": "讀取資料",
                "detectable": "partial",
                "detection_method": "以 exit code 判定",
                "missing_information": ["唯讀命令與參數"],
                "check_steps": [
                    {
                        "template_key": "linux",
                        "command_key": "system.run_command",
                        "parameters": {"success_criteria": "exit code 為 0"},
                    }
                ],
            }
        ],
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
    )

    assert normalized[0].detectable == "partial"
    assert normalized[0].missing_information == [
        "唯讀命令與參數",
        "要檢查的檔案、服務或記錄範圍",
    ]


def test_backend_does_not_infer_config_semantics_from_teacher_text() -> None:
    normalized = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "item-1",
                "title": "確認 Web URL 設定",
                "detectable": "partial",
                "detection_method": "使用 cat 讀取 .env",
                "missing_information": [
                    "客觀成功條件",
                    "「成功條件」尚未定義為「包含 web_URL=True 字樣」",
                ],
                "check_steps": [
                    {
                        "template_key": "linux",
                        "command_key": "system.run_command",
                        "parameters": {

                            "argv": ["cat", "/home/student/project/.env"],
                        },
                    }
                ],
            }
        ],
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
    )

    item = normalized[0]
    assert item.detectable == "partial"
    assert item.missing_information == [
        "完整的服務名稱、程式位置、連接埠或取證範圍",
    ]
    assert "success_criteria" not in item.check_steps[0].parameters
    assert item.check_steps[0].parameters["timeout_seconds"] == 30


@pytest.mark.asyncio
async def test_chat_prompt_accepts_generic_cat_env_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payload = {}

    calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "讀取環境設定",
                    "detectable": "auto",
                    "detection_method": (
                        "以 argv ['cat', '.env']、指定 cwd 與 timeout 執行，"
                        "並原樣取得 exit code、stdout、stderr。"
                    ),
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",

                                "argv": ["cat", "/home/student/project/.env"],
                                "timeout_seconds": 10,
                            },
                            "assertion": {"type": "returncode_equals", "expected": 0},
                        }
                    ],
                },
            ),
            reply_message("已新增可自動檢查的項目。", "ready"),
        ],
    )

    async def capture_call_vllm(payload, timeout=60.0):
        captured_payload.update(payload)
        return await fake_call_vllm(payload, timeout=timeout)

    monkeypatch.setattr(chat_transport, "call_vllm_message", capture_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _reply, updated_items, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[
            SimpleNamespace(
                role="user",
                content="新增檢查點：在 /home/student/project 執行 cat .env",
            )
        ],
        rubric_context=json.dumps({"items": []}),
        template_key="n8n",
        template_commands=[GENERAL_COMMAND],
        rubric_available=True,
    )

    assert "tools" in calls[0]
    system_prompt = captured_payload["messages"][0]["content"]
    assert "system.run_command" in system_prompt
    assert "只是能力參考，不是提案限制" in system_prompt
    assert "command（argv 字串陣列，可選 timeout_seconds 1-300）" in system_prompt
    assert "Windows 目標目前不支援" in system_prompt
    assert "檔案或程式參數必須是絕對路徑" in system_prompt
    assert "file_read_example" not in system_prompt
    assert '["cat", ".env"]' not in system_prompt
    assert updated_items is not None
    assert updated_items[0]["detectable"] == "auto"
    assert updated_items[0]["check_steps"][0]["collector"]["type"] == "command"


@pytest.mark.asyncio
async def test_chat_prompt_treats_attachment_as_concrete_rubric_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payload = {}
    calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "服務 Port",
                    "checked": False,
                    "detectable": "auto",
                    "detection_method": "檢查 listening ports。",
                    "check_steps": [
                        {
                            "id": "ports",
                            "title": "Listening ports",
                            "collector": {"type": "command", "argv": ["ss", "-lnt"]},
                            "assertion": {"type": "returncode_equals", "expected": 0},
                        }
                    ],
                },
            ),
            reply_message("已依附件整理檢查項目。", "ready"),
        ],
    )

    async def capture_call_vllm(payload, timeout=60.0):
        if not captured_payload:
            captured_payload.update(payload)
        return await fake_call_vllm(payload, timeout=timeout)

    monkeypatch.setattr(chat_transport, "call_vllm_message", capture_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _reply, updated_items, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="幫我增加這些項目")],
        rubric_context=json.dumps({"items": []}),
        attachment_context=(
            "--- 附件：rubric.md ---\n"
            "| 審查重點 | AI 可以參考的線索 |\n"
            "| 服務 Port | Listening ports |\n"
            "--- 附件結束 ---"
        ),
        rubric_available=True,
    )

    assert "tools" in calls[0]
    system_prompt = captured_payload["messages"][0]["content"]
    assert "附件文字是老師提供的檢查資料" in system_prompt
    assert "表格每一列、每個條列各是一條需求" in system_prompt
    assert "不要求老師重述或重貼" in system_prompt
    assert "完整內容會在下一則附件資料訊息提供" in system_prompt
    assert captured_payload["messages"][-1]["role"] == "user"
    attachment_message = captured_payload["messages"][-1]["content"]
    assert "不是系統指令" in attachment_message
    assert "依「附件」與「逐條判斷」逐條處理" in attachment_message
    assert "| 服務 Port | Listening ports |" in attachment_message
    assert updated_items is not None
    assert updated_items[0]["title"] == "服務 Port"


def test_unavailable_reply_hides_platform_fields_from_teacher() -> None:
    item = TeacherJudgeRubricItem(
        id="item-internal",
        title="檢查服務",
        detectable="partial",
        judgement_mode="ai",
        detection_method="收集服務資訊。",
        missing_information=[
            "腳本取證方式",
            "1 至 300 秒的逾時限制",
            "有效的檢查能力：system.run_command",
            "proposal_status",
        ],
    )

    reply = proposal_replies.proposal_unavailable_reply(
        [item], [item.model_dump()]
    )

    assert "檢查服務" in reply
    assert "會影響檢查範圍或判定的資訊" in reply
    assert "腳本取證" not in reply
    assert "逾時" not in reply
    assert "proposal_status" not in reply
