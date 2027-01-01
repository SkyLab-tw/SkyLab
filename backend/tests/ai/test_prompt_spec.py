"""System AI 提示詞規格的自動檢查：字數上限、用語、工具白名單、schema 嚴格與取樣值來源。"""

from __future__ import annotations

import ast
from pathlib import Path

from app.ai import adherence_check

_AI_DIR = Path(adherence_check.__file__).parent
_OWNED_SOURCES = sorted(
    [
        path
        for package in ("teacher_judge", "pve_log", "template_recommendation")
        for path in (_AI_DIR / package).rglob("*.py")
    ]
    + [_AI_DIR / "adherence_check.py"]
)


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
