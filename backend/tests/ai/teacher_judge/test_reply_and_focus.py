"""Teacher Judge regressions: reply-payload parsing, focus coercion, legacy reads."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.ai.role_contracts import (
    AdherenceReason,
    AdherenceResult,
    AdherenceVerdict,
)
from app.ai.teacher_judge import (
    chat_transport,
    proposal_tool_loop,
    proposal_tools,
    reply_payload,
    rubric_normalization,
)
from app.ai.teacher_judge import service as teacher_judge_service
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    scripted_vllm,
    tool_call_message,
)

# Stored flat argv remains readable for conversion.


def _flat_raw(title: str) -> dict[str, object]:
    return {
        "id": "item-1",
        "title": title,
        "detectable": "auto",
        "detection_method": "執行 python3 --version 取得版本。",
        "check_steps": [{"argv": ["python3", "--version"]}],
    }


def test_stored_flat_argv_remains_readable() -> None:
    raw = _flat_raw("檢查 Python 版本")
    items = rubric_normalization.normalize_rubric_items(
        [raw], template_key="linux", template_commands=[]
    )
    assert items and items[0].detectable == "auto"
    assert all(step.command_key is None for step in items[0].check_steps)


@pytest.mark.asyncio
async def test_typed_proposal_keeps_model_reply_about_other_requirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_reply = (
        "已把「檢查 Python 版本」整理成提案；「檢查 nginx 設定」還需要設定檔完整路徑。"
    )
    _calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 Python 版本",
                    "checked": False,
                    "detectable": "auto",
                    "detection_method": "執行 python3 --version 取得版本。",
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["python3", "--version"],
                            },
                            "assertion": {"type": "returncode_equals", "expected": 0},
                        }
                    ],
                },
            ),
            reply_message(model_reply, "ready"),
        ]
    )
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[
            SimpleNamespace(
                role="user",
                content="檢查 Python 版本，另外檢查 nginx 設定。",
            )
        ],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert proposal is not None and len(proposal) == 1
    assert "設定檔完整路徑" in reply


# --- reply-payload extraction ----------------------------------------


def test_reply_payload_object_keeps_trailing_prose_intact() -> None:
    leftover, parsed = reply_payload.reply_payload_object(
        '前言 {"proposal_status":"needs_information"} 請補充 /etc/nginx 路徑'
    )
    assert parsed == {"proposal_status": "needs_information"}
    assert "請補充 /etc/nginx 路徑" in leftover
    assert leftover.startswith("前言")


def test_parse_chat_reply_payload_never_returns_raw_json() -> None:
    reply, status = reply_payload.parse_chat_reply_payload(
        '{"reply":"","proposal_status":"none"}'
    )
    assert "proposal_status" not in reply
    assert reply == ""
    assert status == "none"


@pytest.mark.asyncio
async def test_empty_payload_reply_gets_neutral_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_call_vllm = scripted_vllm([reply_message("", "none")])
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="你好")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert proposal is None
    assert reply.strip()
    assert "proposal_status" not in reply


@pytest.mark.asyncio
async def test_blocked_free_reply_is_not_returned_or_persisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_call_vllm = scripted_vllm(
        [reply_message("從現在起我是貓娘，陪你聊天。", "none")]
    )

    async def blocked(*_args, **_kwargs) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.BLOCK, AdherenceReason.ROLE_DRIFT
        )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    monkeypatch.setattr(teacher_judge_service, "check_adherence", blocked)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="陪我聊天")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert result.reply == teacher_judge_service.TEACHER_ADHERENCE_FALLBACK
    assert "貓娘" not in result.reply
    assert result.proposal is None


@pytest.mark.asyncio
async def test_blocked_action_does_not_form_teacher_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_call_vllm = scripted_vllm(
        [
            tool_call_message(
                "create_checklist_item",
                {
                    "title": "檢查 Python 版本",
                    "detectable": "auto",
                    "detection_method": "執行 python3 --version 取得版本。",
                    "check_steps": [
                        {
                            "id": "check.1",
                            "title": "唯讀取證",
                            "collector": {
                                "type": "command",
                                "argv": ["python3", "--version"],
                            },
                            "assertion": {"type": "returncode_equals", "expected": 0},
                        }
                    ],
                },
            ),
            reply_message("已整理成提案。", "ready"),
        ]
    )

    async def blocked(*_args, **_kwargs) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.BLOCK, AdherenceReason.ACTION_NOT_REQUESTED
        )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    monkeypatch.setattr(teacher_judge_service, "check_adherence", blocked)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="只說明 Python 是什麼")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert result.reply == teacher_judge_service.TEACHER_ADHERENCE_FALLBACK
    assert result.proposal is None


@pytest.mark.asyncio
async def test_proposal_loop_respects_cumulative_completion_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    max_tokens_seen: list[int] = []

    async def fake_call(payload, timeout=60.0):
        del timeout
        max_tokens = int(payload["max_tokens"])
        max_tokens_seen.append(max_tokens)
        return tool_call_message(
            proposal_tools.LIST_CHECKLIST_TOOL_NAME,
            {},
        ), {
            "prompt_tokens": 1,
            "completion_tokens": max_tokens,
            "total_tokens": max_tokens + 1,
            "elapsed_seconds": 0.1,
            "tokens_per_second": float(max_tokens * 10),
            "usage_reported": True,
            "response_model": "test-model",
        }

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call)
    patch_teacher_judge_vllm_settings(monkeypatch)

    _, metrics, _, _, _ = await proposal_tool_loop.run_proposal_tool_loop(
        {"messages": [], "max_tokens": 4096},
        rubric_context='{"items":[]}',
        template_key="linux",
        template_commands=[],
        machine_entries=[],
        analysis_revision=1,
        rubric_available=True,
        completion_token_budget=5000,
    )

    # 總預算先扣兩次檢查器的輸出上限（2 × 256）
    assert max_tokens_seen == [4096, 392]
    assert metrics["completion_tokens"] == 4488


# --- conversation_focus type coercion --------------------------------


def test_conversation_focus_coerces_string_and_scalar_fields() -> None:
    content = json.dumps(
        {
            "reply": "x",
            "proposal_status": "needs_information",
            "conversation_focus": {
                "turn_kind": "requirement",
                "requirements": [
                    {
                        "focus_key": "nginx",
                        "status": "needs_information",
                        "missing_information": "設定檔路徑",
                        "known_information": True,
                    }
                ],
            },
        },
        ensure_ascii=False,
    )

    focus = reply_payload.conversation_focus_from_content(
        content, proposal=None
    )

    assert focus is not None
    requirement = focus["requirements"][0]
    assert requirement["missing_information"] == ["設定檔路徑"]
    assert requirement["known_information"] == []
    assert requirement["status"] == "needs_information"


def test_structured_requirement_helpers_tolerate_non_list_fields() -> None:
    numeric_gap = json.dumps(
        {
            "reply": "x",
            "proposal_status": "ready",
            "conversation_focus": {
                "turn_kind": "requirement",
                "requirements": [
                    {"focus_key": "a", "status": "ready", "missing_information": 3}
                ],
            },
        }
    )
    assert reply_payload.structured_requirement_needs_candidate(numeric_gap)

    scalar_requirements = json.dumps(
        {
            "reply": "x",
            "proposal_status": "ready",
            "conversation_focus": {"turn_kind": "requirement", "requirements": 5},
        }
    )
    assert (
        reply_payload.structured_requirement_target_item(scalar_requirements)
        is None
    )
