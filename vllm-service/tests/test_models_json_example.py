"""`models.json.example` 的模型專屬工具解析器回歸測試（M-386）。

Qwen3-14B 的內建 chat template 以 Hermes 格式（``<tool_call>`` 內是
JSON）輸出工具呼叫，對應解析器是 ``hermes``；``qwen3_coder`` 解析的是
Qwen3-Coder 的 ``<function=`` XML 格式，套在 Qwen3-14B 上工具呼叫
不會被解析。
"""

from __future__ import annotations

import json
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / "models.json.example"


def _models() -> list[dict]:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def test_qwen3_14b_example_uses_hermes_tool_call_parser() -> None:
    qwen3_14b = next(
        model for model in _models() if model["alias"] == "qwen3-14b"
    )

    assert qwen3_14b["model_name"] == "./AImodels/Qwen3-14B-FP8"
    assert qwen3_14b["capabilities"]["tool_use"] is True
    assert qwen3_14b["tool_call_parser"] == "hermes"


def test_no_non_coder_example_uses_qwen3_coder_parser() -> None:
    offenders = [
        model["alias"]
        for model in _models()
        if model.get("tool_call_parser") == "qwen3_coder"
        and "Qwen3-Coder" not in model.get("model_name", "")
        and "qwen3-coder" not in model.get("alias", "").lower()
    ]

    assert offenders == []
