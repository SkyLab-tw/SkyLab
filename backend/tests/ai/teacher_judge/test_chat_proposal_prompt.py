"""Chat proposal prompt, tool schema and tool-loop stop rules (is_refine=False)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.ai.teacher_judge import (
    attachment_itemwise,
    chat_prompt,
    chat_transport,
    proposal_replies,
    proposal_tool_loop,
    proposal_tools,
    service,
)
from app.ai.teacher_judge.prompt import (
    CHAT_CHECK_STEP_CONTRACT_INSTRUCTION,
    CHAT_PROPOSAL_SYSTEM_TEMPLATE,
    CHAT_SYSTEM_TEMPLATE,
    FINALIZER_CHECK_PLAN_CONTRACT_INSTRUCTION,
    SITUATION_REFINE,
)
from app.ai.teacher_judge.schemas import TeacherJudgeRubricChatMessage
from app.ai.teacher_judge.template_command_service import GENERAL_COMMAND
from app.infrastructure.ai.vllm_client import VLLMTruncatedError
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    scripted_vllm,
    tool_call_message,
)

_TOOL_NAMES = {
    "list_checklist",
    "get_checklist_item",
    "create_checklist_item",
    "edit_checklist_item",
}
_MACHINES = [
    {"display_label": "P1", "node_key": "web"},
    {"display_label": "P2", "node_key": "db"},
]


def _complete_create(
    title: str, argv: list[str], step_id: str = "check.1"
) -> dict[str, Any]:
    return {
        "title": title,
        "judgement_mode": "ai",
        "detection_method": "執行唯讀指令。",
        "check_steps": [
            {
                "id": step_id,
                "title": "唯讀取證",
                "collector": {"type": "command", "argv": argv},
                "assertion": {"type": "returncode_equals", "expected": 0},
            }
        ],
    }


def _relative_path_create(title: str = "執行 main.py") -> dict[str, Any]:
    return _complete_create(title, ["python3", "main.py"])


def _tool_calls_message(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_{index}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments, ensure_ascii=False),
                },
            }
            for index, (name, arguments) in enumerate(calls, start=1)
        ],
    }


def _section(prompt: str, heading: str) -> str:
    # A "#" or "##" block ends at the next heading or the closing XML tool block.
    match = re.search(
        rf"^#{{1,2}} {heading}\n(.*?)(?=^#{{1,2}} |^<|\Z)", prompt, re.S | re.M
    )
    assert match is not None, heading
    return match.group(1)


async def _chat(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[object],
    content: str = "檢查服務",
    **kwargs: Any,
):
    calls, fake = scripted_vllm(responses)
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    kwargs.setdefault("rubric_context", json.dumps({"items": []}))
    kwargs.setdefault("template_key", "linux")
    kwargs.setdefault("rubric_available", True)
    result = await service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content=content)], **kwargs
    )
    return calls, result


# ------------------------------------------------------------------ prompt


@pytest.mark.parametrize("rubric_available", [True, False])
async def test_chat_prompt_has_each_section_once_without_fill_vocabulary(
    monkeypatch: pytest.MonkeyPatch, rubric_available: bool
) -> None:
    calls, _result = await _chat(
        monkeypatch,
        [reply_message("好的。", "none")],
        template_commands=[GENERAL_COMMAND],
        machine_context="P1：web\nP2：db",
        machine_entries=_MACHINES,
        rubric_available=rubric_available,
    )

    prompt = calls[0]["messages"][0]["content"]
    tool_tag = "tool_guide" if rubric_available else "no_tools"
    lines = prompt.splitlines()
    assert [line for line in lines if re.fullmatch(r"# \S+", line)] == [
        "# 角色",
        "# 輸入",
        "# 規則",
        "# 衝突優先序",
        "# 輸出",
    ]
    assert lines.count(f"<{tool_tag}>") == 1
    assert lines.count(f"</{tool_tag}>") == 1
    # Only the tool section is XML; rules are Markdown so no tag reads as a tool.
    assert {
        line.strip("</>") for line in lines if re.fullmatch(r"</?[a-z_]+>", line)
    } == {tool_tag}
    for heading in (
        "逐條判斷",
        "缺資訊判準",
        "判定方式",
        "工具結果處理",
        "最終回覆格式",
    ):
        assert lines.count(f"## {heading}") == 1, heading
    for word in ("partial", "manual", "detectable", "fallback"):
        assert word not in prompt
    # missing_information only names reply-focus gaps, never item fill fields.
    outside_answer = prompt.replace(_section(prompt, "最終回覆格式"), "")
    assert "missing_information" not in outside_answer
    # No copyable example sentence or value for the version-check request.
    assert "檢查 Python 版本" not in prompt
    assert "3.12" not in prompt
    rules = prompt
    for heading in ("缺資訊判準", "檢查步驟格式", "輸入"):
        rules = rules.replace(_section(prompt, heading), "")
    assert "絕對路徑" not in rules


def test_chat_prompt_limits_tool_calls_per_round() -> None:
    # 上限只管寫入工具；唯讀的 list/get 可在同一輪一次讀取多個項目，
    # 全表潤飾時每個項目都要先讀再改，讀取不該被算進寫入的 3 個名額。
    assert (
        "每一輪最多呼叫 3 個 create_checklist_item 或 edit_checklist_item"
        in CHAT_PROPOSAL_SYSTEM_TEMPLATE
    )
    assert (
        "list_checklist 與 get_checklist_item 不受此限" in CHAT_PROPOSAL_SYSTEM_TEMPLATE
    )
    assert "可在同一輪一次讀取多個項目" in CHAT_PROPOSAL_SYSTEM_TEMPLATE
    assert "每一輪最多呼叫 3 個工具" not in CHAT_PROPOSAL_SYSTEM_TEMPLATE
    assert "在同一輪一起呼叫工具" not in CHAT_PROPOSAL_SYSTEM_TEMPLATE


def test_chat_system_prompt_write_limit_exempts_read_tools() -> None:
    # 與提案提示詞相同：寫入工具每輪最多 3 個，唯讀工具不受限。
    assert (
        "每一輪最多呼叫 3 個 create_checklist_item 或 edit_checklist_item"
        in CHAT_SYSTEM_TEMPLATE
    )
    assert "list_checklist 與 get_checklist_item 不受此限" in CHAT_SYSTEM_TEMPLATE
    assert "可在同一輪一次讀取多個項目" in CHAT_SYSTEM_TEMPLATE
    assert "每一輪最多呼叫 3 個工具" not in CHAT_SYSTEM_TEMPLATE


def test_chat_check_step_example_uses_returncode_for_is_active() -> None:
    example_line = next(
        line
        for line in CHAT_CHECK_STEP_CONTRACT_INSTRUCTION.splitlines()
        if line.startswith("27.")
    )
    assert '"type":"returncode_equals"' in example_line
    assert '"type":"text_equals"' not in example_line
    assert "systemctl is-active" in CHAT_CHECK_STEP_CONTRACT_INSTRUCTION
    assert "returncode_equals" in CHAT_CHECK_STEP_CONTRACT_INSTRUCTION


async def test_chat_prompt_keeps_machine_follow_up_rule_only_in_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _result = await _chat(
        monkeypatch,
        [reply_message("好的。", "none")],
        machine_context="P1：web\nP2：db",
        machine_entries=_MACHINES,
    )

    prompt = calls[0]["messages"][0]["content"]
    assert "列出可選機器並詢問要檢查哪一台" in _section(prompt, "缺資訊判準")
    assert prompt.count("列出可選機器") == 1


def test_chat_payload_sends_min_p_and_presence_penalty_from_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    monkeypatch.setattr(
        chat_transport,
        "settings",
        SimpleNamespace(
            **{
                **vars(chat_transport.settings),
                "section": SimpleNamespace(
                    vllm=SimpleNamespace(min_p=0.05, presence_penalty=0.8)
                ),
            },
        ),
    )
    payload = chat_prompt.build_chat_payload(
        [TeacherJudgeRubricChatMessage(role="user", content="檢查服務")],
        is_refine=False,
        template_key="linux",
        template_commands=None,
        environment_keys=None,
        machine_context="P1：web",
        attachment_context=None,
        rubric_available=True,
    )
    assert payload["min_p"] == 0.05
    assert payload["presence_penalty"] == 0.8


def test_chat_payload_omits_sampling_extras_without_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    payload = chat_prompt.build_chat_payload(
        [TeacherJudgeRubricChatMessage(role="user", content="檢查服務")],
        is_refine=False,
        template_key="linux",
        template_commands=None,
        environment_keys=None,
        machine_context="P1：web",
        attachment_context=None,
        rubric_available=True,
    )
    assert "min_p" not in payload
    assert "presence_penalty" not in payload


async def test_refine_prompt_still_uses_refine_templates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _result = await _chat(
        monkeypatch,
        [reply_message("已潤飾。", "none")],
        is_refine=True,
        rubric_context=json.dumps({"items": [{"id": "a", "title": "A"}]}),
    )

    prompt = calls[0]["messages"][0]["content"]
    assert SITUATION_REFINE.strip() in prompt
    assert FINALIZER_CHECK_PLAN_CONTRACT_INSTRUCTION.strip() in prompt
    assert "# 逐條判斷" not in prompt
    assert CHAT_PROPOSAL_SYSTEM_TEMPLATE.splitlines()[1] not in prompt


# ------------------------------------------------------------------ schema


def _properties(tools: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for tool in tools:
        if tool["function"]["name"] == name:
            return tool["function"]["parameters"]["properties"]
    raise AssertionError(name)


def test_chat_tool_schema_hides_fill_fields_and_keeps_node_fields() -> None:
    chat_tools = proposal_tools.build_proposal_tools(_MACHINES, chat=True)
    refine_tools = proposal_tools.build_proposal_tools(_MACHINES)

    create = _properties(chat_tools, "create_checklist_item")
    edit = _properties(chat_tools, "edit_checklist_item")
    for field_name in ("detectable", "missing_information", "fallback"):
        assert field_name not in create
    for field_name in ("detectable", "fallback"):
        assert field_name not in edit
    assert "老師已補齊的缺口要移除" in edit["missing_information"]["description"]
    for name in ("create_checklist_item", "edit_checklist_item"):
        chat_properties = _properties(chat_tools, name)
        refine_properties = _properties(refine_tools, name)
        assert (
            chat_properties["target_node_key"] == refine_properties["target_node_key"]
        )
        assert "partial" not in json.dumps(chat_properties, ensure_ascii=False)
        assert "manual" not in chat_properties["judgement_mode"]["description"]
    assert {tool["function"]["name"] for tool in chat_tools} == _TOOL_NAMES


def test_refine_tool_schema_is_unchanged() -> None:
    assert proposal_tools.build_proposal_tools() == proposal_tools._PROPOSAL_TOOLS
    refine_create = _properties(
        proposal_tools.build_proposal_tools(), "create_checklist_item"
    )
    assert "detectable" in refine_create
    assert "missing_information" in refine_create


@pytest.mark.parametrize("chat", [False, True])
def test_machine_aliases_are_appended_once_per_tool(chat: bool) -> None:
    for _ in range(2):
        tools = proposal_tools.build_proposal_tools(_MACHINES, chat=chat)
        for name in ("create_checklist_item", "edit_checklist_item"):
            properties = _properties(tools, name)
            for field_name in ("target_node_key", "peer_node_key"):
                description = properties[field_name]["description"]
                assert description.count("P1=web") == 1
                assert description.count("P2=db") == 1
                assert properties[field_name]["enum"] == ["web", "db", None]
    # 模組層級 schema 不應被附加別名污染。
    assert "P1=web" not in json.dumps(proposal_tools._PROPOSAL_TOOLS)


async def test_chat_create_without_detectable_stages_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ),
            reply_message("已整理成提案。", "ready"),
        ],
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 2
    assert result.proposal is not None
    assert result.proposal[0]["detectable"] == "auto"


# ------------------------------------------------------------------ loop


async def test_unknown_tool_is_not_forced_and_keeps_staged_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            _tool_calls_message(
                (
                    "create_checklist_item",
                    _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
                ),
                ("proposal_status", {"value": "ready"}),
            ),
            reply_message("已整理成提案。", "ready"),
        ],
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 2
    for payload in calls:
        choice = payload.get("tool_choice")
        if isinstance(choice, dict):
            assert choice["function"]["name"] in _TOOL_NAMES
    unknown_result = json.loads(calls[1]["messages"][-1]["content"])
    assert unknown_result["reason_code"] == "unknown_tool"
    assert "最終回覆請直接在 content 輸出 JSON" in unknown_result["error"]
    assert "未命名項目" not in result.reply
    assert all(
        entry.get("tool") != "proposal_status" for entry in result.tool_calls or []
    )
    # 未知工具不應被記成工具呼叫，成功的只有那一筆建立。
    assert [entry.get("tool") for entry in result.tool_calls or []] == [
        "create_checklist_item"
    ]
    assert result.proposal is not None
    assert [item["title"] for item in result.proposal] == ["nginx 服務"]


async def test_repeated_unknown_tools_stop_tool_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            _tool_calls_message(("reply", {"text": "a"}), ("conversation_focus", {})),
            reply_message("請問要檢查哪個服務？", "needs_information"),
        ],
    )

    assert len(calls) == 2
    assert "tool_choice" not in calls[1]
    assert result.proposal is None
    assert "未命名項目" not in result.reply


async def test_duplicate_title_retry_reads_existing_item_instead_of_recreating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = {
        "id": "existing-1",
        "title": "nginx 服務",
        "detectable": "auto",
        "judgement_mode": "ai",
        "target_node_key": "web",
        "detection_method": "執行唯讀指令。",
        "missing_information": [],
        "check_steps": [
            {
                "id": "check.1",
                "title": "唯讀取證",
                "collector": {
                    "type": "command",
                    "argv": ["systemctl", "is-active", "nginx"],
                },
                "assertion": {"type": "returncode_equals", "expected": 0},
            }
        ],
    }
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ),
            reply_message("已有同名項目，要修改它嗎？", "needs_information"),
            tool_call_message("get_checklist_item", {"id": "existing-1"}),
            reply_message("已有同名項目，要修改它嗎？", "needs_information"),
        ],
        rubric_context=json.dumps({"items": [existing]}),
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 4
    # 重試必須讀既有項目，而不是再呼叫一次會重複失敗的 create。
    forced = calls[2].get("tool_choice")
    assert isinstance(forced, dict)
    assert forced["function"]["name"] == "get_checklist_item"
    assert result.proposal is None
    assert result.proposal_status == "needs_information"
    assert result.reply == "已有同名項目，要修改它嗎？"
    assert "未通過驗證" not in result.reply


async def test_not_found_retry_lists_checklist_instead_of_repeating_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message("get_checklist_item", {"id": "missing-1"}),
            reply_message("先確認目前的清單。", "none"),
            tool_call_message("list_checklist", {}),
            reply_message("請提供正確的項目。", "needs_information"),
        ],
    )

    assert len(calls) == 4
    forced = calls[2].get("tool_choice")
    assert isinstance(forced, dict)
    assert forced["function"]["name"] == "list_checklist"
    assert result.proposal_status == "needs_information"
    assert result.reply == "請提供正確的項目。"
    assert "未通過驗證" not in result.reply


async def test_duplicate_create_of_staged_item_is_already_staged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"])
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message("create_checklist_item", create),
            tool_call_message("create_checklist_item", create),
            reply_message("已整理成提案。", "ready"),
        ],
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 3
    blocked = json.loads(calls[2]["messages"][-2]["content"])
    assert blocked["reason_code"] == "already_staged"
    assert "tools" not in calls[2]
    assert result.proposal is not None
    assert [item["title"] for item in result.proposal] == ["nginx 服務"]
    assert "未通過驗證" not in result.reply
    assert (
        len(
            [
                entry
                for entry in result.tool_calls or []
                if entry.get("tool") == "create_checklist_item"
            ]
        )
        == 1
    )


async def test_finalizer_unknown_tool_is_not_forced_and_keeps_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            _tool_calls_message(("proposal_status", {"value": "ready"})),
            reply_message("依目前列表無須調整；未重新檢查執行細節。", "none"),
        ],
        is_refine=True,
        rubric_context=json.dumps({"items": [{"id": "a", "title": "A"}]}),
    )

    assert len(calls) == 2
    for payload in calls:
        choice = payload.get("tool_choice")
        if isinstance(choice, dict):
            assert choice["function"]["name"] in _TOOL_NAMES
    unknown_result = json.loads(calls[1]["messages"][-1]["content"])
    assert unknown_result["reason_code"] == "unknown_tool"
    assert result.proposal == []
    assert result.reply == "依目前列表無須調整；未重新檢查執行細節。"
    assert all(
        entry.get("tool") != "proposal_status" for entry in result.tool_calls or []
    )


async def test_repeated_incomplete_create_stops_within_three_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message("create_checklist_item", _relative_path_create()),
            tool_call_message("create_checklist_item", _relative_path_create()),
            reply_message("請提供 main.py 的絕對路徑。", "needs_information"),
        ],
        content="執行 main.py",
    )

    assert len(calls) <= 3
    assert result.proposal is None
    assert result.proposal_status == "needs_information"
    blocked = json.loads(calls[2]["messages"][-2]["content"])
    assert "本輪不要再呼叫工具" in blocked["error"]
    assert "tool_choice" not in calls[2]


async def test_changed_incomplete_retry_also_stops_within_three_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message("create_checklist_item", _relative_path_create()),
            tool_call_message(
                "create_checklist_item",
                _complete_create("執行 main.py", ["python3", "./main.py"]),
            ),
            reply_message("請提供 main.py 的絕對路徑。", "none"),
        ],
        content="執行 main.py",
    )

    assert len(calls) == 3
    assert "tool_choice" not in calls[2]
    assert result.proposal is None
    assert result.proposal_status == "needs_information"


async def test_mixed_complete_and_missing_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            _tool_calls_message(
                (
                    "create_checklist_item",
                    _complete_create(
                        "nginx", ["systemctl", "is-active", "nginx"], "nginx"
                    ),
                ),
                (
                    "create_checklist_item",
                    _complete_create("磁碟", ["df", "-h"], "disk"),
                ),
                (
                    "create_checklist_item",
                    _complete_create("Port", ["ss", "-lnt"], "port"),
                ),
            ),
            reply_message(
                "共同檢查服務狀態。\n- 執行 main.py：請提供絕對路徑。", "ready"
            ),
        ],
        content="檢查 nginx、磁碟、Port，並執行 main.py",
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 2
    assert result.proposal is not None
    assert len(result.proposal) == 3
    assert result.reply.splitlines()[0].startswith("已建立 3 項提案")
    assert "main.py" in result.reply


async def test_attachment_item_missing_information_is_needs_information(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake = scripted_vllm(
        [
            tool_call_message("create_checklist_item", _relative_path_create()),
            reply_message("這列需要 main.py 的絕對路徑。", "none"),
        ]
    )
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    source = {
        "source_index": 0,
        "source_label": "第 1 列",
        "title": "執行 main.py",
        "description": "程式能正常執行",
    }

    result = await attachment_itemwise.analyze_requirement_item(
        source=source,
        rubric_context=json.dumps({"items": []}),
        rubric_available=True,
    )
    row = attachment_itemwise._itemwise_result_from_chat(source, result)

    assert len(calls) == 2
    assert row["status"] == "needs_information"
    assert row.get("operation") is None


# ------------------------------------------------------------ final reply JSON


@pytest.mark.parametrize(
    ("reply", "claims"),
    [
        ("請補充這兩點，我就整理成提案。", False),
        ("補上絕對路徑後，我再幫你整理成提案。", False),
        ("我已把「Python 版本」整理成提案。", True),
        ("已將「nginx」整理成提案，請確認。", True),
        ("已整理成提案。", True),
        ("已建立提案。", True),
        ("我已經把「Python 版本」整理成提案。", True),
        ("已經將「nginx」整理成提案，請確認。", True),
        ("剛剛已建立提案，請在下方提案清單確認後按套用。", False),
        ("先前已建立提案，請在下方提案清單確認後按套用。", False),
        ("如果已建立提案，請告訴我。", False),
        # A prior-turn marker in an earlier clause does not qualify a claim
        # made in a later clause about this turn.
        ("之前的提案不用動，我這次已建立提案「X」。", True),
        ("先前檢查位置已補上，我已把它整理成提案。", True),
    ],
)
def test_creation_claim_only_counts_completed_wording(reply: str, claims: bool) -> None:
    assert proposal_replies.reply_claims_created(reply) is claims


async def test_prose_final_reply_is_restated_once_in_json_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = "請提供 main.log 的絕對路徑，我就能幫你建立提案。"
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message("list_checklist", {}),
            question,
            reply_message(question, "needs_information"),
        ],
        content="我想看main.log",
    )

    assert len(calls) == 3
    repair = calls[2]
    assert repair["response_format"] == {"type": "json_object"}
    assert "tools" not in repair and "tool_choice" not in repair
    assert repair["messages"][-2] == {"role": "assistant", "content": question}
    assert result.proposal_status == "needs_information"
    assert result.reply == question


async def test_prose_question_is_kept_when_restatement_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = "判定方式要以哪個版本為準？請補充這點，我就整理成提案。"
    calls, result = await _chat(
        monkeypatch,
        [question, "還是純文字"],
        content="檢查 Python 版本是否正確",
    )

    assert len(calls) == 2
    assert result.proposal_status is None
    assert result.reply == question


def _client_completion(
    message: Any, *, finish: str | None = None, tokens: int = 10
) -> dict[str, Any]:
    if isinstance(message, str):
        message = {"role": "assistant", "content": message}
    return {
        "model": "test-model",
        "choices": [
            {
                "message": message,
                "finish_reason": finish
                or (
                    "tool_calls"
                    if isinstance(message, dict) and message.get("tool_calls")
                    else "stop"
                ),
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": tokens,
            "total_tokens": 100 + tokens,
        },
    }


async def test_restatement_transport_failure_keeps_prose_and_staged_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 走真實 chat_transport：改寫回合回傳 finish_reason=length，
    # client 會把它轉成 HTTPException 502，迴圈必須保留原文與提案。
    patch_teacher_judge_vllm_settings(monkeypatch)
    chat_transport.settings.VLLM_BASE_URL = "http://vllm.test/v1"
    responses = [
        _client_completion(
            tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            )
        ),
        _client_completion("已整理好，請確認。"),
        _client_completion("還是純文字", finish="length"),
    ]
    calls: list[dict[str, Any]] = []

    async def fake_client(payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        calls.append(payload)
        return responses.pop(0)

    monkeypatch.setattr(
        chat_transport.teacher_judge_client, "create_chat_completion", fake_client
    )
    (
        content,
        _metrics,
        staged_ops,
        _rejected,
        _tool_calls,
    ) = await proposal_tool_loop.run_proposal_tool_loop(
        {
            "messages": [{"role": "user", "content": "檢查 nginx"}],
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        },
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=None,
        analysis_revision=None,
        rubric_available=True,
    )

    assert len(calls) == 3
    assert content == "已整理好，請確認。"
    assert [entry["item"].title for entry in staged_ops] == ["nginx 服務"]


async def test_low_remaining_budget_does_not_issue_another_tool_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    chat_transport.settings.VLLM_BASE_URL = "http://vllm.test/v1"
    calls: list[dict[str, Any]] = []

    async def fake_client(payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        calls.append(payload)
        # 主預算 800-512=288；第一次呼叫耗 200 後剩 88，低於最低可用額度。
        return _client_completion(
            tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ),
            tokens=200,
        )

    monkeypatch.setattr(
        chat_transport.teacher_judge_client, "create_chat_completion", fake_client
    )
    (
        _content,
        _metrics,
        staged_ops,
        _rejected,
        _tool_calls,
    ) = await proposal_tool_loop.run_proposal_tool_loop(
        {
            "messages": [{"role": "user", "content": "檢查 nginx"}],
            "max_tokens": 4096,
        },
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=None,
        analysis_revision=None,
        rubric_available=True,
        completion_token_budget=800,
    )

    assert len(calls) == 1
    assert calls[0]["max_tokens"] == 288
    assert [entry["item"].title for entry in staged_ops] == ["nginx 服務"]


async def test_tool_round_failure_after_staging_keeps_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        calls.append(payload)
        if len(calls) == 1:
            return tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ), {}
        raise HTTPException(status_code=502, detail="上游失敗")

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    (
        _content,
        _metrics,
        staged_ops,
        _rejected,
        _tool_calls,
    ) = await proposal_tool_loop.run_proposal_tool_loop(
        {
            "messages": [{"role": "user", "content": "檢查 nginx"}],
            "max_tokens": 4096,
        },
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=None,
        analysis_revision=None,
        rubric_available=True,
    )

    assert len(calls) == 2
    assert [entry["item"].title for entry in staged_ops] == ["nginx 服務"]


async def test_force_plain_reply_failure_keeps_staged_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        calls.append(payload)
        if len(calls) == 1:
            return tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ), {}
        if len(calls) == 2:
            # 本輪 staged 之後再列清單：工具階段提前結束，接著強制回覆。
            return tool_call_message("list_checklist", {}), {}
        raise HTTPException(status_code=502, detail="上游失敗")

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    (
        content,
        _metrics,
        staged_ops,
        _rejected,
        _tool_calls,
    ) = await proposal_tool_loop.run_proposal_tool_loop(
        {
            "messages": [{"role": "user", "content": "檢查 nginx"}],
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        },
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=None,
        analysis_revision=None,
        rubric_available=True,
    )

    assert len(calls) == 3
    assert [entry["item"].title for entry in staged_ops] == ["nginx 服務"]
    payload = json.loads(content)
    assert "nginx 服務" in payload["reply"]
    assert payload["proposal_status"] == "ready"


async def test_truncated_final_reply_keeps_staged_proposal_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 走真實 chat_transport：staged 之後工具回合回傳 finish_reason=length，
    # 分批重送一次後仍截斷。迴圈應以伺服器產生的文字收尾並保留提案，
    # 且每一輪截斷的用量都要計入總用量。
    patch_teacher_judge_vllm_settings(monkeypatch)
    chat_transport.settings.VLLM_BASE_URL = "http://vllm.test/v1"
    responses = [
        _client_completion(
            tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ),
            tokens=20,
        ),
        _client_completion("截斷的回覆", finish="length", tokens=30),
        _client_completion("分批重送仍截斷", finish="length", tokens=40),
    ]
    calls: list[dict[str, Any]] = []

    async def fake_client(payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        calls.append(payload)
        return responses.pop(0)

    monkeypatch.setattr(
        chat_transport.teacher_judge_client, "create_chat_completion", fake_client
    )
    (
        content,
        metrics,
        staged_ops,
        _rejected,
        _tool_calls,
    ) = await proposal_tool_loop.run_proposal_tool_loop(
        {
            "messages": [{"role": "user", "content": "檢查 nginx"}],
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        },
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=None,
        analysis_revision=None,
        rubric_available=True,
    )

    assert len(calls) == 3
    assert [entry["item"].title for entry in staged_ops] == ["nginx 服務"]
    payload = json.loads(content)
    assert "nginx 服務" in payload["reply"]
    assert "其餘需求尚未處理" in payload["reply"]
    assert "分批送出" in payload["reply"]
    assert payload["proposal_status"] == "ready"
    assert metrics["prompt_tokens"] == 300
    assert metrics["completion_tokens"] == 90
    assert metrics["total_tokens"] == 390
    assert metrics["usage_reported"] is True


async def test_truncated_round_without_staged_carries_cumulative_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 沒有 staged 提案時截斷仍要拋出，但例外要帶上前面成功輪與截斷輪的累計用量，
    # 讓上層逐項彙總時不會把已消耗的 token 記成零。
    patch_teacher_judge_vllm_settings(monkeypatch)
    chat_transport.settings.VLLM_BASE_URL = "http://vllm.test/v1"
    responses = [
        _client_completion(tool_call_message("list_checklist", {}), tokens=20),
        _client_completion("截斷的回覆", finish="length", tokens=30),
        # 分批重送一次後仍截斷：第三輪的用量也要算進累計。
        _client_completion("分批重送仍截斷", finish="length", tokens=40),
    ]

    async def fake_client(payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        return responses.pop(0)

    monkeypatch.setattr(
        chat_transport.teacher_judge_client, "create_chat_completion", fake_client
    )
    with pytest.raises(VLLMTruncatedError) as exc_info:
        await proposal_tool_loop.run_proposal_tool_loop(
            {
                "messages": [{"role": "user", "content": "檢查 nginx"}],
                "max_tokens": 4096,
            },
            rubric_context=json.dumps({"items": []}),
            template_key="linux",
            template_commands=[GENERAL_COMMAND],
            machine_entries=None,
            analysis_revision=None,
            rubric_available=True,
        )

    metrics = getattr(exc_info.value, "metrics", None)
    assert metrics is not None
    assert metrics["prompt_tokens"] == 300
    assert metrics["completion_tokens"] == 90
    assert metrics["total_tokens"] == 390
    assert metrics["usage_reported"] is True


async def test_truncated_after_staged_keeps_proposal_and_warns_batching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 第一輪已 staged 一項，後續工具回合截斷（分批重送後仍截斷）：
    # 提案要保留，收尾回覆要提醒可能還有其餘需求尚未處理、請分批送出，
    # 而不是讓老師以為全部需求都處理完。
    calls = 0

    async def fake(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return tool_call_message(
                "create_checklist_item",
                _complete_create("nginx 服務", ["systemctl", "is-active", "nginx"]),
            ), _reported_metrics(100, 20)
        exc = VLLMTruncatedError("Model output was truncated before completion")
        exc.metrics = _reported_metrics(100, 30)  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    (
        content,
        metrics,
        staged_ops,
        _rejected,
        _tool_calls,
    ) = await proposal_tool_loop.run_proposal_tool_loop(
        {
            "messages": [{"role": "user", "content": "檢查 nginx 與其他服務"}],
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        },
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        machine_entries=None,
        analysis_revision=None,
        rubric_available=True,
    )

    assert calls == 3
    assert [entry["item"].title for entry in staged_ops] == ["nginx 服務"]
    payload = json.loads(content)
    assert "nginx 服務" in payload["reply"]
    assert "其餘需求尚未處理" in payload["reply"]
    assert "分批送出" in payload["reply"]
    assert payload["proposal_status"] == "ready"
    assert metrics["prompt_tokens"] == 300
    assert metrics["completion_tokens"] == 80


def _reported_metrics(prompt_tokens: int, completion_tokens: int) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "elapsed_seconds": 0.1,
        "tokens_per_second": float(completion_tokens),
        "usage_reported": True,
        "response_model": "m",
    }


async def test_first_round_timeout_exception_marks_usage_unreported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        raise HTTPException(status_code=504, detail="AI 服務逾時")

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    with pytest.raises(HTTPException) as exc_info:
        await proposal_tool_loop.run_proposal_tool_loop(
            {
                "messages": [{"role": "user", "content": "檢查 nginx"}],
                "max_tokens": 4096,
            },
            rubric_context=json.dumps({"items": []}),
            template_key="linux",
            template_commands=[GENERAL_COMMAND],
            machine_entries=None,
            analysis_revision=None,
            rubric_available=True,
        )

    metrics = getattr(exc_info.value, "metrics", None)
    assert metrics is not None
    assert metrics["prompt_tokens"] == 0
    assert metrics["completion_tokens"] == 0
    assert metrics["usage_reported"] is False


async def test_second_round_timeout_keeps_first_round_usage_but_marks_unreported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def fake(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return tool_call_message("list_checklist", {}), _reported_metrics(100, 20)
        raise HTTPException(status_code=504, detail="AI 服務逾時")

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    with pytest.raises(HTTPException) as exc_info:
        await proposal_tool_loop.run_proposal_tool_loop(
            {
                "messages": [{"role": "user", "content": "檢查 nginx"}],
                "max_tokens": 4096,
            },
            rubric_context=json.dumps({"items": []}),
            template_key="linux",
            template_commands=[GENERAL_COMMAND],
            machine_entries=None,
            analysis_revision=None,
            rubric_available=True,
        )

    metrics = getattr(exc_info.value, "metrics", None)
    assert metrics is not None
    assert metrics["prompt_tokens"] == 100
    assert metrics["completion_tokens"] == 20
    assert metrics["usage_reported"] is False


async def test_truncated_round_with_usage_keeps_usage_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rounds = [
        _reported_metrics(100, 20),
        _reported_metrics(100, 30),
    ]

    async def fake(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        metrics = rounds.pop(0)
        exc = VLLMTruncatedError(
            "Model output was truncated before completion",
            usage={
                "prompt_tokens": metrics["prompt_tokens"],
                "completion_tokens": metrics["completion_tokens"],
            },
        )
        exc.metrics = metrics  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    with pytest.raises(VLLMTruncatedError) as exc_info:
        await proposal_tool_loop.run_proposal_tool_loop(
            {
                "messages": [{"role": "user", "content": "檢查 nginx"}],
                "max_tokens": 4096,
            },
            rubric_context=json.dumps({"items": []}),
            template_key="linux",
            template_commands=[GENERAL_COMMAND],
            machine_entries=None,
            analysis_revision=None,
            rubric_available=True,
        )

    metrics = getattr(exc_info.value, "metrics", None)
    assert metrics is not None
    assert metrics["prompt_tokens"] == 200
    assert metrics["completion_tokens"] == 50
    assert metrics["usage_reported"] is True


async def test_json_final_reply_needs_no_restatement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [reply_message("請提供路徑。", "needs_information")],
    )

    assert len(calls) == 1
    assert result.proposal_status == "needs_information"


async def test_refine_prose_reply_is_not_restated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _result = await _chat(
        monkeypatch,
        [tool_call_message("list_checklist", {}), "檢查表不需要修改。"],
        is_refine=True,
        rubric_context=json.dumps({"items": [{"id": "a", "title": "A"}]}),
    )

    assert len(calls) == 2


# ------------------------------------------------------------ staged revisit


async def test_listing_after_staging_ends_tool_phase_in_json_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            _tool_calls_message(
                (
                    "create_checklist_item",
                    _complete_create(
                        "nginx", ["systemctl", "is-active", "nginx"], "nginx"
                    ),
                ),
                (
                    "create_checklist_item",
                    _complete_create("磁碟", ["df", "-h"], "disk"),
                ),
            ),
            tool_call_message("list_checklist", {}),
            reply_message("共同檢查服務狀態。", "ready"),
        ],
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 3
    blocked = json.loads(calls[2]["messages"][-2]["content"])
    assert blocked["reason_code"] == "already_staged"
    assert "tools" not in calls[2]
    assert calls[2]["response_format"] == {"type": "json_object"}
    assert result.proposal is not None
    assert len(result.proposal) == 2
    assert all(entry.get("tool") != "list_checklist" for entry in result.tool_calls[2:])


async def test_editing_own_staged_item_is_blocked_and_keeps_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    teacher_view = {
        "title": "Python 版本",
        "judgement_mode": "teacher",
        "detection_method": "收集版本給老師查看。",
        "check_steps": [
            {
                "id": "python.version",
                "title": "Python 版本",
                "collector": {"type": "command", "argv": ["python3", "--version"]},
            }
        ],
    }
    calls: list[dict[str, Any]] = []

    async def fake(payload, timeout=60.0):
        calls.append(payload)
        if len(calls) == 1:
            return tool_call_message("create_checklist_item", teacher_view), {}
        if len(calls) == 2:
            # Guess an expected value on the item staged in this same turn.
            staged = json.loads(payload["messages"][-1]["content"])
            guessed_edit = {
                "id": staged["item_id"],
                "judgement_mode": "ai",
                "check_steps": [
                    {
                        **teacher_view["check_steps"][0],
                        "assertion": {
                            "type": "text_contains",
                            "expected": "Python 3.10",
                        },
                    }
                ],
            }
            return tool_call_message("edit_checklist_item", guessed_edit), {}
        return reply_message("已整理成提案。", "ready"), {}

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)
    result = await service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="我想看學生的 Python 版本")],
        rubric_context=json.dumps({"items": []}),
        rubric_available=True,
    )

    assert len(calls) == 3
    blocked = json.loads(calls[2]["messages"][-2]["content"])
    assert blocked["reason_code"] == "already_staged"
    assert result.proposal is not None
    assert result.proposal[0]["judgement_mode"] == "teacher"
    assert not any(
        entry.get("tool") == "edit_checklist_item" for entry in result.tool_calls
    )


async def test_sequential_creates_of_new_items_still_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, result = await _chat(
        monkeypatch,
        [
            tool_call_message(
                "create_checklist_item",
                _complete_create("nginx", ["systemctl", "is-active", "nginx"], "nginx"),
            ),
            tool_call_message(
                "create_checklist_item", _complete_create("磁碟", ["df", "-h"], "disk")
            ),
            reply_message("共同檢查服務狀態。", "ready"),
        ],
        template_commands=[GENERAL_COMMAND],
    )

    assert len(calls) == 3
    assert result.proposal is not None
    assert len(result.proposal) == 2
