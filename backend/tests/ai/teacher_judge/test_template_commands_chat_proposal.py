"""Split from tests/test_rubric_template_commands.py: chat proposal core (tools, partial success, new/existing items)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.ai.teacher_judge import chat_transport
from app.ai.teacher_judge import service as teacher_judge_service
from app.ai.teacher_judge.template_command_service import (
    GENERAL_COMMAND,
)
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    scripted_vllm,
    tool_call_message,
)


@pytest.mark.asyncio
async def test_proposal_canonicalizes_executor_and_peer_p_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "P2 可連通 P1",
                    "target_node_key": "P2",
                    "peer_node_key": "P1",
                    "detectable": "auto",
                    "judgement_mode": "ai",
                    "detection_method": "由 P2 執行 ping 觀察 P1。",
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["ping", "-c", "4", "{{peer.ip}}"],
                                "timeout_seconds": 30,
                            },
                            "assertion": {"type": "returncode_equals", "expected": 0},
                        }
                    ],
                },
            ),
            reply_message("已整理成提案。請確認後套用。", "ready"),
        ]
    )
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="在 P2 ping P1")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=[
            {"display_label": "P1", "node_key": "web"},
            {"display_label": "P2", "node_key": "db"},
        ],
        rubric_available=True,
    )

    assert len(calls) == 2
    assert proposal is not None
    assert proposal[0]["target_node_key"] == "db"
    assert proposal[0]["peer_node_key"] == "web"
    assert proposal[0]["check_steps"][0]["collector"]["argv"][-1] == "{{peer.ip}}"


@pytest.mark.asyncio
async def test_explicit_env_assignment_forms_proposal_when_model_claims_missing_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_call_vllm = scripted_vllm(
        [
            # The teacher already gave the absolute path and the expected
            # line, but the model first claims the path is missing. The
            # complete step contradicts that claim, so the tool rejects it
            # as repairable; the model then resubmits without the claim.
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 .env 檔案內容",
                    "detectable": "auto",
                    "judgement_mode": "ai",
                    "detection_method": "讀取指定檔案並比對設定行。",
                    "missing_information": ["檔案的絕對路徑"],
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["cat", "--", "/home/student/.env"],
                                "timeout_seconds": 30,
                            },
                            "assertion": {
                                "type": "text_contains",
                                "expected": "web_url=True",
                            },
                        }
                    ],
                },
            ),
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 .env 檔案內容",
                    "detectable": "auto",
                    "judgement_mode": "ai",
                    "detection_method": "讀取指定檔案並比對設定行。",
                    "missing_information": [],
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["cat", "--", "/home/student/.env"],
                                "timeout_seconds": 30,
                            },
                            "assertion": {
                                "type": "text_contains",
                                "expected": "web_url=True",
                            },
                        }
                    ],
                },
            ),
            reply_message(
                "「檢查 .env 檔案內容」已整理成提案。"
                "系統會確認指定設定行是否存在；請先查看提案，確認後再套用。",
                "ready",
            ),
        ],
    )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[
            SimpleNamespace(
                role="user",
                content="我想和/home/student/.env 內容有 web_url=True 這行就給過",
            )
        ],
        rubric_context=json.dumps({"items": []}),
        template_key="n8n",
        template_commands=[GENERAL_COMMAND],
        rubric_available=True,
    )

    assert len(calls) == 3
    rejection = json.loads(calls[1]["messages"][-1]["content"])
    assert rejection["reason_code"] == "check_plan_contract_invalid"
    assert rejection["teacher_input_required"] is False
    assert rejection["retryable"] is True
    assert "路徑缺口" in rejection["error"]
    assert "missing_information" in rejection["repair_hint"]
    assert "整理成提案" in reply
    assert "重新產生" not in reply
    assert "管理員" not in reply
    assert proposal is not None
    assert proposal[0]["operation"] == "add"
    assert proposal[0]["detectable"] == "auto"
    assert proposal[0]["missing_information"] == []
    assert proposal[0]["check_steps"][0]["collector"]["argv"] == [
        "cat",
        "--",
        "/home/student/.env",
    ]


@pytest.mark.asyncio
async def test_chat_with_rubric_validates_returned_check_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = TeacherJudgeTemplateCommand(
        template_key="n8n",
        command_key="n8n.http_check",
        command_label="n8n HTTP 檢查",
        category="service",
        command_template="curl -I --max-time 5 http://127.0.0.1:5678",
        description="檢查本機 n8n Web 服務是否有 HTTP 回應。",
    )
    captured_payload = {}
    calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "get_checklist_item",
                {"id": "item-1"},
            ),
            tool_call_message(
                "edit_checklist_item",
                {
                    "id": "item-1",
                    "title": "n8n Web UI",
                    "detectable": "auto",
                    "check_steps": [
                        {
                            "id": "n8n.health",
                            "title": "取得 n8n HTTP 回應",
                            "collector": {
                                "type": "localhost_http",
                                "url": "http://127.0.0.1:5678",
                                "timeout_seconds": 5,
                            },
                            "assertion": {
                                "type": "text_contains",
                                "expected": "n8n",
                            },
                        },
                    ],
                },
            ),
            reply_message("已更新", "ready"),
        ],
    )

    async def capture_call_vllm(payload, timeout=60.0):
        captured_payload.update(payload)
        return await fake_call_vllm(payload, timeout=timeout)

    monkeypatch.setattr(chat_transport, "call_vllm_message", capture_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _reply, updated_items, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="照這樣改")],
        rubric_context=json.dumps({"items": [{"id": "item-1"}]}),
        is_refine=True,
        template_key="n8n",
        template_commands=[command],
        rubric_available=True,
    )

    assert updated_items is not None
    assert "tools" in calls[0]
    system_prompt = captured_payload["messages"][0]["content"]
    assert "目前主要 template：n8n" in system_prompt
    assert "n8n.http_check" in system_prompt
    assert "curl -I" not in system_prompt
    assert updated_items[0]["check_steps"] == [
        {
            "id": "n8n.health",
            "title": "取得 n8n HTTP 回應",
            "collector": {
                "type": "localhost_http",
                "method": "GET",
                "url": "http://127.0.0.1:5678",
                "timeout_seconds": 5,
                "max_chars": 12000,
            },
            "assertion": {
                "type": "text_contains",
                "expected": "n8n",
                "normalize": "none",
            },
        }
    ]


@pytest.mark.asyncio
async def test_new_item_proposal_does_not_load_current_rubric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 result.txt",
                    "detectable": "auto",
                    "judgement_mode": "ai",
                    "detection_method": "讀取檔案並確認內容。",
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["cat", "/tmp/result.txt"],
                                "timeout_seconds": 30,
                            },
                            "assertion": {"type": "text_contains", "expected": "OK"},
                        }
                    ],
                },
            ),
            reply_message("已把新的檔案檢查整理成提案。", "ready"),
        ],
    )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="新增檢查 result.txt 包含 OK")],
        rubric_context=json.dumps(
            {"items": [{"id": "item-existing", "title": "既有機密項目"}]},
            ensure_ascii=False,
        ),
        template_commands=[GENERAL_COMMAND],
        analysis_revision=7,
        rubric_available=True,
    )

    assert len(calls) == 2
    assert calls[0]["tool_choice"] == "auto"
    assert "既有機密項目" not in json.dumps(calls[0]["messages"], ensure_ascii=False)
    assert proposal is not None
    assert proposal[0]["id"].startswith("item-")
    assert proposal[0]["operation"] == "add"


@pytest.mark.asyncio
async def test_existing_item_update_loads_current_rubric_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "get_checklist_item",
                {"id": "item-port"},
            ),
            tool_call_message(
                "edit_checklist_item",
                {
                    "id": "item-port",
                    "detection_method": "檢查指定 Port 8080。",
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["ss", "-ltn"],
                                "timeout_seconds": 30,
                            },
                            "assertion": {"type": "text_contains", "expected": ":8080"},
                        }
                    ],
                },
            ),
            reply_message("已把 Port 調整整理成提案。", "ready"),
        ],
    )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)
    current = {
        "items": [
            {
                "id": "item-port",
                "title": "既有 Port 檢查",
                "detectable": "auto",
                "judgement_mode": "ai",
                "detection_method": "檢查指定 Port。",
                "missing_information": [],
                "check_steps": [
                    {
                        "template_key": "linux",
                        "command_key": "system.run_command",
                        "parameters": {
                            "argv": ["ss", "-ltn"],
                            "timeout_seconds": 30,
                            "success_criteria": "存在 3000 監聽 Port",
                        },
                    }
                ],
            }
        ]
    }

    _reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="把第一項改成 Port 8080")],
        rubric_context=json.dumps(current, ensure_ascii=False),
        template_commands=[GENERAL_COMMAND],
        analysis_revision=7,
        rubric_available=True,
    )

    assert len(calls) == 3
    read_result = json.loads(calls[1]["messages"][-1]["content"])
    assert read_result["analysis_revision"] == 7
    assert read_result["item"]["title"] == "既有 Port 檢查"
    assert calls[1]["tool_choice"] == "auto"
    assert proposal is not None
    assert proposal[0]["id"] == "item-port"
    assert proposal[0]["operation"] == "update"


@pytest.mark.asyncio
async def test_boolean_detectable_and_typed_command_form_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_call_vllm = scripted_vllm(
        [
            # The outer detectable flag keeps legacy normalization, while
            # executable steps use the single typed write contract.
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 Python 版本",
                    "checked": False,
                    "detectable": True,
                    "judgement_mode": "teacher",
                    "detection_method": "command_output",
                    "missing_information": [],
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["python3", "--version"],
                            },
                        }
                    ],
                },
            ),
            reply_message("我已把 Python 版本檢查整理成提案。", "ready"),
        ],
    )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="再發提案")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        rubric_available=True,
    )

    assert len(calls) == 2
    assert proposal is not None
    assert proposal[0]["detectable"] == "auto"
    assert proposal[0]["check_steps"][0]["collector"]["type"] == "command"
    assert proposal[0]["check_steps"][0]["collector"]["argv"] == [
        "python3",
        "--version",
    ]
