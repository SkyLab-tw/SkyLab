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
    requirement_focus,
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


def test_structured_requirement_none_status_does_not_need_candidate() -> None:
    # 「目前已符合，不用改」以 none 收尾時，不應被視為缺少候選而催促建提案。
    for turn_kind in ("requirement", "follow_up"):
        content = json.dumps(
            {
                "reply": "目前已符合，不用改。",
                "proposal_status": "none",
                "conversation_focus": {
                    "turn_kind": turn_kind,
                    "requirements": [
                        {
                            "focus_key": "python-version",
                            "status": "none",
                            "known_information": ["包含 3.12"],
                            "missing_information": [],
                            "target_item_id": None,
                        }
                    ],
                },
            },
            ensure_ascii=False,
        )
        assert reply_payload.structured_requirement_needs_candidate(content) is False

    # 混有一條 ready 的需求時，仍需要候選。
    mixed = json.dumps(
        {
            "reply": "x",
            "proposal_status": "none",
            "conversation_focus": {
                "turn_kind": "requirement",
                "requirements": [
                    {"focus_key": "a", "status": "none", "missing_information": []},
                    {"focus_key": "b", "status": "ready", "missing_information": []},
                ],
            },
        }
    )
    assert reply_payload.structured_requirement_needs_candidate(mixed) is True


def test_structured_requirement_tolerates_non_string_choice_fields() -> None:
    # turn_kind 是陣列或物件時不可丟 TypeError，且不算需求回合。
    for turn_kind in (["requirement"], {"kind": "requirement"}):
        content = json.dumps(
            {
                "reply": "請提供路徑",
                "proposal_status": "needs_information",
                "conversation_focus": {
                    "turn_kind": turn_kind,
                    "requirements": [
                        {"focus_key": "a", "status": "ready", "missing_information": []}
                    ],
                },
            }
        )
        assert reply_payload.structured_requirement_needs_candidate(content) is False

    # status 是陣列或物件時也不可丟 TypeError；非字串不是終態，仍視為需要候選。
    for status in (["ready"], {"value": "ready"}):
        content = json.dumps(
            {
                "reply": "x",
                "proposal_status": "ready",
                "conversation_focus": {
                    "turn_kind": "requirement",
                    "requirements": [
                        {"focus_key": "a", "status": status, "missing_information": []}
                    ],
                },
            }
        )
        assert reply_payload.structured_requirement_needs_candidate(content) is True

    # conversation_focus 的 turn_kind 型別錯誤時退回預設值。
    focus = reply_payload.conversation_focus_from_content(
        json.dumps(
            {
                "reply": "x",
                "proposal_status": "none",
                "conversation_focus": {
                    "turn_kind": ["requirement"],
                    "requirements": [{"focus_key": "a", "status": "none"}],
                },
            }
        ),
        proposal=None,
    )
    assert focus is not None
    assert focus["turn_kind"] == "requirement"

    # proposal_status / 工具名稱是陣列或物件時，視為無效值而非例外。
    assert (
        reply_payload._is_reply_payload_object({"proposal_status": ["ready"]})
        is False
    )
    assert (
        reply_payload._is_reply_payload_object({"proposal_status": {"x": 1}})
        is False
    )
    leftover, parsed = reply_payload.reply_payload_object(
        '{"proposal_status": ["ready"]}'
    )
    assert parsed is None
    assert leftover == '{"proposal_status": ["ready"]}'
    reply, status = reply_payload.parse_chat_reply_payload(
        '{"reply": "說明。", "proposal_status": ["ready"]}'
    )
    assert reply == "說明。"
    assert status is None
    assert (
        reply_payload.contains_embedded_tool_call(
            '```json\n{"name": ["list_checklist"]}\n```'
        )
        is False
    )
    assert (
        reply_payload.contains_embedded_tool_call(
            '```json\n{"tool_call": {"name": {"value": "list_checklist"}}}\n```'
        )
        is False
    )


@pytest.mark.asyncio
async def test_none_requirement_reply_finishes_without_extra_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # edit 回傳 unchanged 後以 proposal_status / 需求 status 皆為 none 收尾，
    # 不應再被催促或強制呼叫提案工具：只呼叫一次模型就結束。
    focus = requirement_focus(
        "none", key="python-version", title="包含 3.12"
    )
    calls, fake_call_vllm = scripted_vllm(
        [reply_message("目前已符合，不用改。", "none", focus=focus)]
    )
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    reply, proposal, _metrics = await teacher_judge_service.chat_with_rubric(
        messages=[
            SimpleNamespace(
                role="user",
                content="把 Python 版本檢查改成包含 3.12",
            )
        ],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert len(calls) == 1
    assert proposal is None
    assert "目前已符合" in reply


# --- adherence background context / CHECK_FAILED handling -------------


def _chat_message(role: str, content: str) -> SimpleNamespace:
    return SimpleNamespace(role=role, content=content)


def test_prior_conversation_facts_excludes_latest_user_message() -> None:
    messages = [
        _chat_message("user", "確認 main.py 能執行"),
        _chat_message("assistant", "請提供 main.py 的絕對路徑"),
        _chat_message("user", "/srv/student/main.py"),
    ]
    facts = teacher_judge_service._prior_conversation_facts(messages)
    assert facts is not None
    assert [entry["content"] for entry in facts["messages"]] == [
        "確認 main.py 能執行",
        "請提供 main.py 的絕對路徑",
    ]
    assert teacher_judge_service._prior_conversation_facts(
        [_chat_message("user", "/srv/student/main.py")]
    ) is None


@pytest.mark.asyncio
async def test_check_teacher_candidate_sends_prior_conversation_as_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_check(*args: object, **_kwargs: object) -> AdherenceResult:
        captured["user_request"] = args[2]
        captured["facts"] = args[4]
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    monkeypatch.setattr(teacher_judge_service, "check_adherence", fake_check)
    patch_teacher_judge_vllm_settings(monkeypatch)
    from app.ai.role_contracts import TurnContext

    await teacher_judge_service._check_teacher_candidate(
        contract=teacher_judge_service.TEACHER_ACTION_CONTRACT,
        messages=[
            _chat_message("user", "確認 main.py 能執行"),
            _chat_message("assistant", "請提供 main.py 的絕對路徑"),
            _chat_message("user", "/srv/student/main.py"),
        ],
        candidate=[{"operation": "add", "item": {"id": "item-1"}}],
        facts={"tool_outcomes": []},
        turn_context=TurnContext(
            role_id="teacher_judge", phase="discuss", scope_ref="rubric:linux"
        ),
        phase="act",
    )

    assert captured["user_request"] == "/srv/student/main.py"
    prior = captured["facts"]["evidence"]["prior_conversation"]
    assert prior["messages"][0]["content"] == "確認 main.py 能執行"


@pytest.mark.asyncio
async def test_check_failed_action_is_retryable_not_requirement_mismatch(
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
                            "assertion": {
                                "type": "returncode_equals",
                                "expected": 0,
                            },
                        }
                    ],
                },
            ),
            reply_message("已整理成提案。", "ready"),
        ]
    )

    async def check_failed(*_args: object, **_kwargs: object) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT, AdherenceReason.CHECK_FAILED
        )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    monkeypatch.setattr(teacher_judge_service, "check_adherence", check_failed)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await teacher_judge_service.chat_with_rubric(
        messages=[
            SimpleNamespace(role="user", content="新增檢查 Python 版本")
        ],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert result.reply == (
        teacher_judge_service.TEACHER_ADHERENCE_CHECK_FAILED_FALLBACK
    )
    assert result.reply != teacher_judge_service.TEACHER_ADHERENCE_FALLBACK
    assert result.proposal is None
    marked = [
        call
        for call in result.tool_calls or []
        if call.get("reason_code") == "teacher_judge_action_check_failed"
    ]
    assert len(marked) == 1
    assert marked[0]["status"] == "error"
    assert marked[0]["retryable"] is True


@pytest.mark.asyncio
async def test_check_failed_free_reply_is_retryable_not_requirement_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _calls, fake_call_vllm = scripted_vllm(
        [reply_message("你好。", "none")]
    )

    async def check_failed(*_args: object, **_kwargs: object) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT, AdherenceReason.CHECK_FAILED
        )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    monkeypatch.setattr(teacher_judge_service, "check_adherence", check_failed)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await teacher_judge_service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="你好")],
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[],
        rubric_available=True,
    )

    assert result.reply == (
        teacher_judge_service.TEACHER_ADHERENCE_CHECK_FAILED_FALLBACK
    )


# --- missing-location / unresolved-error superseding ------------------


def _missing_location_item(title: str) -> object:
    from app.ai.teacher_judge.schemas import TeacherJudgeRubricItem

    return TeacherJudgeRubricItem.model_validate(
        {
            "id": "program",
            "title": title,
            "detectable": "partial",
            "missing_information": ["缺少檔案或程式的絕對路徑"],
            "check_steps": [
                {
                    "id": "check.1",
                    "title": "唯讀取證",
                    "collector": {"type": "command", "argv": ["python3", "main.py"]},
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
        }
    )


def test_missing_location_focus_drops_rejection_staged_under_new_title() -> None:
    from app.ai.teacher_judge.schemas import TeacherJudgeRubricItem

    rejected = _missing_location_item("舊標題")
    staged_item = TeacherJudgeRubricItem(id="program", title="執行結果")
    rejected_ops = [(rejected, rejected.model_dump(mode="json"), "missing")]
    assert teacher_judge_service._missing_location_focus(
        rejected_ops, [], [{"id": "program", "title": "舊標題"}]
    ) is not None
    assert teacher_judge_service._missing_location_focus(
        rejected_ops,
        [{"item": staged_item, "operation": "update"}],
        [{"id": "program", "title": "舊標題"}],
    ) is None
    assert teacher_judge_service._missing_location_focus(
        rejected_ops,
        [],
        [{"id": "program", "title": "舊標題"}],
        [{"status": "no_change", "item_id": "program", "title": "執行結果"}],
    ) is None


def test_missing_location_focus_keeps_same_title_rejection_of_another_item() -> None:
    from app.ai.teacher_judge.schemas import TeacherJudgeRubricItem

    # The staged update (id=web) shares the title with the rejected item
    # (id=db) but is a different checklist item. Only adds may be matched by
    # title, so the db item's missing-location question must survive.
    rejected = TeacherJudgeRubricItem.model_validate(
        {
            "id": "db",
            "title": "服務狀態",
            "detectable": "partial",
            "missing_information": ["缺少檔案或程式的絕對路徑"],
            "check_steps": [
                {
                    "id": "check.1",
                    "title": "唯讀取證",
                    "collector": {"type": "command", "argv": ["python3", "main.py"]},
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
        }
    )
    staged_item = TeacherJudgeRubricItem(id="web", title="服務狀態")
    rejected_ops = [(rejected, rejected.model_dump(mode="json"), "missing")]
    assert teacher_judge_service._missing_location_focus(
        rejected_ops,
        [{"item": staged_item, "operation": "update"}],
        [
            {"id": "db", "title": "服務狀態"},
            {"id": "web", "title": "服務狀態"},
        ],
    ) is not None


def test_unresolved_tool_errors_use_latest_outcome_per_attempt() -> None:
    outcomes = [
        {
            "tool": "create_checklist_item",
            "status": "error",
            "attempt_key": "create_checklist_item:執行 main.py",
            "title": "執行 main.py",
            "reason": "格式錯誤",
            "reason_code": "check_plan_contract_invalid",
        },
        {
            "tool": "create_checklist_item",
            "status": "rejected",
            "attempt_key": "create_checklist_item:執行 main.py",
            "title": "執行 main.py",
            "reason": "缺少絕對路徑",
            "reason_code": "information_missing",
            "teacher_input_required": True,
        },
    ]
    assert teacher_judge_service._unresolved_tool_errors(outcomes) == {}
    assert len(teacher_judge_service._unresolved_tool_errors(outcomes[:1])) == 1
    assert teacher_judge_service._resolved_item_ids_from_outcomes(
        [
            {"status": "staged", "item_id": "a"},
            {"status": "rejected", "item_id": "a"},
        ]
    ) == set()
    assert teacher_judge_service._resolved_item_ids_from_outcomes(
        [
            {"status": "rejected", "item_id": "a"},
            {"status": "no_change", "item_id": "a"},
        ]
    ) == {"a"}
