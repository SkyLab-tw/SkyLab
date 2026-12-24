"""System AI 提示詞規格的自動檢查：字數上限、用語、工具白名單、schema 嚴格與取樣值來源。"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from app.ai import adherence_check
from app.ai.pve_log import chat as pve_chat
from app.ai.teacher_judge import chat_prompt
from app.ai.teacher_judge.prompt import (
    ATTACHMENT_EXTRACTION_SYSTEM_TEMPLATE,
    CHAT_ALLOWED_TOOLS_SECTION,
    FINALIZER_CHECK_PLAN_CONTRACT_INSTRUCTION,
    SUMMARY_SYSTEM_PROMPT,
)
from app.ai.teacher_judge.proposal_tools import build_proposal_tools
from app.ai.teacher_judge.template_command_service import GENERAL_COMMAND
from app.ai.template_recommendation import prompt as template_prompt

MAX_CJK_CHARS = 5_000
_AI_DIR = Path(adherence_check.__file__).parent
_OWNED_SOURCES = sorted(
    [
        path
        for package in ("teacher_judge", "pve_log", "template_recommendation")
        for path in (_AI_DIR / package).rglob("*.py")
    ]
    + [_AI_DIR / "adherence_check.py"]
)

# 本輪收斂不掉的項目：(提示詞, 檢查)。必須等於實際不符項，修好就刪，不得新增。
_PENDING: set[tuple[str, str]] = set()


def _chat(rubric_available: bool, commands: Any = None) -> str:
    return chat_prompt._proposal_system_prompt(
        rubric_available=rubric_available,
        template_key="",
        environment_keys=None,
        template_commands=commands,
        machine_context="",
        attachment_context="",
    )


def _refine(commands: Any = None) -> str:
    return chat_prompt._refine_system_prompt(
        template_key="",
        template_commands=commands,
        environment_keys=None,
        machine_context="",
        attachment_context="",
    )


def _recommendation_chat(is_first_turn: bool) -> str:
    system = template_prompt.build_chat_system_prompt(
        is_first_turn=is_first_turn,
        runtime_context=template_prompt.build_chat_runtime_context(),
    )
    return f"{system}\n\n{template_prompt.build_intake_focus_block('')}"


_PROMPTS: dict[str, str] = {
    "teacher_judge.chat": _chat(True),
    "teacher_judge.chat_commands": _chat(True, [GENERAL_COMMAND]),
    "teacher_judge.chat_no_tools": _chat(False),
    "teacher_judge.refine": _refine(),
    "teacher_judge.refine_commands": _refine([GENERAL_COMMAND]),
    "teacher_judge.attachment": ATTACHMENT_EXTRACTION_SYSTEM_TEMPLATE,
    "teacher_judge.summary": SUMMARY_SYSTEM_PROMPT,
    "pve_log": f"{pve_chat._SYSTEM_PROMPT}\n{pve_chat._SCOPE_PROMPT}",
    "template_recommendation.chat_first": _recommendation_chat(True),
    "template_recommendation.chat": _recommendation_chat(False),
    "template_recommendation.plan": template_prompt.build_fast_ai_plan_prompt(
        user_context={}, resource_options={}, plan_schema={}, conversation_history=[]
    ),
    **{
        f"adherence_check.{role}": f"{adherence_check._SYSTEM_PROMPT}\n{policy}"
        for role, policy in adherence_check._ROLE_POLICIES.items()
    },
}
_TOOL_SETS: dict[str, list[dict[str, Any]]] = {
    "teacher_judge.chat": build_proposal_tools(chat=True),
    "teacher_judge.refine": build_proposal_tools(),
    "pve_log": pve_chat._TOOLS,
}
_TOOL_GUIDES = {
    "teacher_judge.chat": CHAT_ALLOWED_TOOLS_SECTION,
    "pve_log": pve_chat._SYSTEM_PROMPT,
}


def _cjk_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def _wording_violations(prompt: str) -> set[str]:
    # Finalizer 契約依使用者決定不動，不列入用語檢查（字數仍計入）。
    text = prompt.replace(FINALIZER_CHECK_PLAN_CONTRACT_INSTRUCTION, "")
    outside_quotes = re.sub(r"「[^」]*」", "", text)
    checks = {
        "thinking_switch": re.search(r"/(?:no_)?think\b", text),
        "second_person": re.search(r"[你您]|\bYou are\b", outside_quotes),
        "strength_word": re.search(
            r"務必|絕對(?=不|要|禁|得)|極為重要|\*\*重要\*\*|\bMUST\b", text
        ),
    }
    return {name for name, match in checks.items() if match}


@pytest.mark.parametrize("name", _PROMPTS)
def test_system_prompt_stays_within_the_cjk_limit(name: str) -> None:
    assert _cjk_count(_PROMPTS[name]) <= MAX_CJK_CHARS


def test_wording_violations_match_the_pending_table() -> None:
    actual = {
        (name, check)
        for name, prompt in _PROMPTS.items()
        for check in _wording_violations(prompt)
    }
    assert actual == _PENDING


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/no_think", "thinking_switch"),
        ("你是助手", "second_person"),
        ("務必照做", "strength_word"),
        ("絕對不要", "strength_word"),
    ],
)
def test_wording_check_catches_each_violation(text: str, expected: str) -> None:
    assert _wording_violations(text) == {expected}


def test_wording_check_allows_quoted_replies_and_absolute_paths() -> None:
    assert _wording_violations("稱老師為「你」；填絕對路徑或絕對 path") == set()


@pytest.mark.parametrize("name", _TOOL_GUIDES)
def test_tool_guide_matches_the_tool_schema(name: str) -> None:
    guide = _TOOL_GUIDES[name].split("<tool_guide>")[1].split("</tool_guide>")[0]
    schemas = {tool["function"]["name"]: tool["function"] for tool in _TOOL_SETS[name]}
    sections = dict(re.findall(r'<tool name="(\w+)">(.*?)</tool>', guide, re.DOTALL))
    allowlist = re.search(r"只能呼叫下列 (\d+) 個工具", guide)

    assert sections.keys() == schemas.keys()
    assert allowlist is not None
    assert int(allowlist[1]) == len(schemas)
    for tool_name, section in sections.items():
        params = set(re.findall(r'<param name="(\w+)">', section))
        assert params <= schemas[tool_name]["parameters"]["properties"].keys()


@pytest.mark.parametrize("name", _TOOL_SETS)
def test_tool_schemas_reject_unknown_arguments(name: str) -> None:
    for tool in _TOOL_SETS[name]:
        assert tool["function"]["parameters"]["additionalProperties"] is False


def test_sampling_values_come_from_the_config() -> None:
    hardcoded = [
        f"{path.relative_to(_AI_DIR)}:{key.lineno}"
        for path in _OWNED_SOURCES
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig")))
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant)
        and key.value == "temperature"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, int | float)
    ]
    assert hardcoded == []
