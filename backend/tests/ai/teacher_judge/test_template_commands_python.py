"""Split from tests/test_rubric_template_commands.py: python runtime & package checks.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.ai.teacher_judge import chat_transport, rubric_normalization
from app.ai.teacher_judge import service as teacher_judge_service
from app.ai.teacher_judge.template_command_service import (
    DEFAULT_SYSTEM_COMMAND_TIMEOUT_SECONDS,
    GENERAL_COMMAND,
    validate_check_steps,
)
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    python_entrypoint_command,
    python_version_command,
    reply_message,
    scripted_vllm,
    tool_call_message,
)


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        ("5", 5),
        (" 5 ", 5),
        ("5.0", 5),
        (5.0, 5),
        (300, 300),
    ],
)
def test_validate_python_entrypoint_coerces_numeric_timeout(
    raw_timeout: object, expected: int
) -> None:
    items = validate_check_steps(
        "python",
        [
            {
                "check_steps": [
                    {
                        "template_key": "python",
                        "command_key": "python.run_entrypoint",
                        "parameters": {

                            "argv": ["python3", "/home/student/project/main.py"],
                            "timeout_seconds": raw_timeout,
                            "success_criteria": "exit code 為 0",
                        },
                    }
                ]
            }
        ],
        [python_entrypoint_command()],
    )

    parameters = items[0]["check_steps"][0]["parameters"]
    assert parameters["timeout_seconds"] == expected
    assert isinstance(parameters["timeout_seconds"], int)


@pytest.mark.parametrize(
    "raw_timeout",
    ["abc", "5.5", 5.5, 0, 301, True, None],
)
def test_validate_python_entrypoint_fills_platform_timeout_when_uncoercible(
    raw_timeout: object,
) -> None:
    items = validate_check_steps(
        "python",
        [
            {
                "check_steps": [
                    {
                        "template_key": "python",
                        "command_key": "python.run_entrypoint",
                        "parameters": {

                            "argv": ["python3", "/home/student/project/main.py"],
                            "timeout_seconds": raw_timeout,
                            "success_criteria": "exit code 為 0",
                        },
                    }
                ]
            }
        ],
        [python_entrypoint_command()],
    )

    parameters = items[0]["check_steps"][0]["parameters"]
    assert parameters["timeout_seconds"] == DEFAULT_SYSTEM_COMMAND_TIMEOUT_SECONDS
    assert isinstance(parameters["timeout_seconds"], int)


@pytest.mark.asyncio
async def test_python_version_requirement_forms_proposal_when_model_marks_it_manual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake_call_vllm = scripted_vllm(
        [
            # The model first marks the item manual even though it already
            # supplied a complete read-only step; the tool rejects it as a
            # non-auto candidate, then the model resubmits as auto.
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 Python 版本",
                    "detectable": "manual",
                    "judgement_mode": "teacher",
                    "detection_method": "查詢 Python 版本。",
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
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 Python 版本",
                    "detectable": "auto",
                    "judgement_mode": "teacher",
                    "detection_method": "查詢 Python 版本。",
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
            reply_message(
                "我已把「檢查 Python 版本」整理成提案。請先查看提案內容，確認後再套用。",
                "ready",
            ),
        ],
    )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="我想看學生 Python 的版本號")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[python_version_command(), GENERAL_COMMAND],
        rubric_available=True,
    )

    assert len(calls) == 3
    rejection = json.loads(calls[1]["messages"][-1]["content"])
    assert "目前無法形成可套用的提案" in rejection["error"]
    assert rejection["reason_code"] == "proposal_rejected"
    assert rejection["teacher_input_required"] is False
    assert rejection["retryable"] is True
    assert (
        reply
        == "我已把「檢查 Python 版本」整理成提案。請先查看提案內容，確認後再套用。"
    )
    assert "腳本取證" not in reply
    assert "AI 或導師判斷" not in reply
    assert proposal is not None
    assert proposal[0]["detectable"] == "auto"
    assert proposal[0]["judgement_mode"] == "teacher"
    step = proposal[0]["check_steps"][0]
    assert step["collector"]["argv"] == ["python3", "--version"]
    assert "assertion" not in step


def test_normalize_rejects_unknown_python_package_command() -> None:
    items = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "item-torch",
                "title": "檢查 torch 套件安裝情況",
                "detectable": "auto",
                "judgement_mode": "ai",
                "detection_method": "查詢套件安裝狀態。",
                "missing_information": [],
                "check_steps": [
                    {
                        "template_key": "python",
                        "command_key": "python.package_status",
                        "parameters": {"package": "torch"},
                    }
                ],
            }
        ],
        template_key="python",
        template_commands=[GENERAL_COMMAND],
    )

    assert items[0].detectable == "manual"
    assert items[0].check_steps == []


def test_normalize_preserves_objectively_verifiable_main_py_checkpoint() -> None:
    command = python_entrypoint_command()
    items = rubric_normalization.normalize_rubric_items(
        [
            {
                "title": "main.py 執行結果",
                "detectable": "auto",
                "detection_method": (
                    "以 exit code 與 stderr 判斷錯誤，並精確比對 stdout 是否為整數 20。"
                ),
                "fallback": "請人工執行。",
                "check_steps": [
                    {
                        "template_key": "python",
                        "command_key": "python.run_entrypoint",
                        "parameters": {

                            "argv": ["python3", "/home/student/project/main.py"],
                            "timeout_seconds": 30,
                            "success_criteria": "exit code 為 0 且 stdout 等於 20",
                        },
                    }
                ],
            }
        ],
        template_key="python",
        template_commands=[command],
    )

    assert items[0].detectable == "auto"
    assert items[0].check_steps[0].command_key == "python.run_entrypoint"
    assert "stdout" in (items[0].detection_method or "")
    assert items[0].fallback is None
