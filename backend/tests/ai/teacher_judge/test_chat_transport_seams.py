"""Single-owner seams of the Teacher Judge chat modules.

``chat_transport`` owns ``settings``, ``teacher_judge_client``, ``call_vllm_message`` and
``call_vllm``. Every other chat module must reach them as ``chat_transport.<name>`` so one
replacement (tests, live script request counter) is effective for the whole chat flow.
"""

from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace

import pytest

from app.ai.teacher_judge import attachment_itemwise, chat_transport, service
from app.infrastructure.ai import VLLMRequestProfile
from app.infrastructure.ai.vllm_client import (
    VLLMEmptyContentError,
)
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
)

PACKAGE = pathlib.Path(service.__file__).parent
SEAM_NAMES = {"settings", "teacher_judge_client", "call_vllm_message", "call_vllm"}
CHAT_MODULES = [
    name
    for name in (
        "service",
        "reply_payload",
        "proposal_tools",
        "rubric_normalization",
        "proposal_rules",
        "chat_prompt",
        "proposal_replies",
        "proposal_dispatch",
        "proposal_tool_calls",
        "proposal_tool_loop",
        "attachment_itemwise",
    )
    if (PACKAGE / f"{name}.py").exists()
]


@pytest.mark.parametrize("module_name", CHAT_MODULES)
def test_chat_modules_reach_seams_only_through_chat_transport(module_name: str) -> None:
    tree = ast.parse((PACKAGE / f"{module_name}.py").read_text(encoding="utf-8"))
    bound: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            bound += [
                a.name
                for a in node.names
                if a.name in SEAM_NAMES or a.asname in SEAM_NAMES
            ]
        elif isinstance(node, ast.Name) and node.id in SEAM_NAMES:
            bound.append(node.id)
    assert bound == []


async def test_call_vllm_allow_empty_returns_empty_once_without_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        chat_transport,
        "settings",
        SimpleNamespace(VLLM_BASE_URL="http://vllm.test/v1"),
    )
    calls: list[dict] = []

    async def fake_request(payload, *, profile, timeout):
        calls.append(payload)
        raise VLLMEmptyContentError(
            VLLMRequestProfile.CONFIGURED_TEXT,
            {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
        )

    monkeypatch.setattr(chat_transport, "_request_vllm_with_retry", fake_request)
    content, metrics = await chat_transport.call_vllm(
        {"model": "test-model", "messages": [{"role": "user", "content": "摘要"}]},
        allow_empty_content=True,
    )
    assert content == ""
    assert len(calls) == 1
    assert metrics["prompt_tokens"] == 3
    assert metrics["completion_tokens"] == 2
    assert metrics["total_tokens"] == 5


def test_vllm_section_settings_expose_min_p_and_presence_penalty() -> None:
    from app.ai.vllm_settings import VLLMSectionSettings

    class _Dummy(VLLMSectionSettings):
        @property
        def section(self):
            return SimpleNamespace(
                vllm=SimpleNamespace(min_p=0.05, presence_penalty=None)
            )

    assert _Dummy().VLLM_MIN_P == 0.05
    assert _Dummy().VLLM_PRESENCE_PENALTY == 0.0


async def test_summary_and_extraction_payloads_carry_sampling_and_allow_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    monkeypatch.setattr(chat_transport.settings, "VLLM_MIN_P", 0.05, raising=False)
    monkeypatch.setattr(
        chat_transport.settings, "VLLM_PRESENCE_PENALTY", 0.8, raising=False
    )
    seen: list[tuple[dict, dict]] = []

    async def fake_call_vllm(payload, timeout=120.0, **kwargs):
        seen.append((payload, kwargs))
        if "評分表拆解器" in payload["messages"][0]["content"]:
            return '{"items": []}', {}
        return "", {}

    monkeypatch.setattr(chat_transport, "call_vllm", fake_call_vllm)
    from app.ai.teacher_judge.schemas import TeacherJudgeRubricChatMessage

    content, _metrics = await service.summarize_conversation(
        [TeacherJudgeRubricChatMessage(role="user", content="寒暄")]
    )
    assert content == ""
    assert seen[0][0]["min_p"] == 0.05
    assert seen[0][0]["presence_penalty"] == 0.8
    assert seen[0][1].get("allow_empty_content") is True

    sources, error, _metrics = await attachment_itemwise.extract_attachment_requirements(
        "第 1 列：檢查 nginx"
    )
    assert sources == [] and error is None
    assert seen[1][0]["min_p"] == 0.05
    assert seen[1][0]["presence_penalty"] == 0.8
