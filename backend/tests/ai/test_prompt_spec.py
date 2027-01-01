"""System AI 提示詞規格的自動檢查：字數上限、用語、工具白名單、schema 嚴格與取樣值來源。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from app.ai import adherence_check
from app.ai.pve_log import chat as pve_chat
from app.ai.teacher_judge.proposal_tools import build_proposal_tools

_AI_DIR = Path(adherence_check.__file__).parent
_OWNED_SOURCES = sorted(
    [
        path
        for package in ("teacher_judge", "pve_log", "template_recommendation")
        for path in (_AI_DIR / package).rglob("*.py")
    ]
    + [_AI_DIR / "adherence_check.py"]
)


_TOOL_SETS: dict[str, list[dict[str, Any]]] = {
    "teacher_judge.chat": build_proposal_tools(chat=True),
    "teacher_judge.refine": build_proposal_tools(),
    "pve_log": pve_chat._TOOLS,
}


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
