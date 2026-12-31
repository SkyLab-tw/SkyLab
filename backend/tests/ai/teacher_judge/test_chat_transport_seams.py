"""Single-owner seams of the Teacher Judge chat modules.

``chat_transport`` owns ``settings``, ``teacher_judge_client``, ``call_vllm_message`` and
``call_vllm``. Every other chat module must reach them as ``chat_transport.<name>`` so one
replacement (tests, live script request counter) is effective for the whole chat flow.
"""

from __future__ import annotations

import ast
import json
import pathlib
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.ai.teacher_judge import attachment_itemwise, chat_transport, service
from app.infrastructure.ai import VLLMRequestProfile
from app.infrastructure.ai.vllm_client import (
    VLLMEmptyContentError,
    VLLMTruncatedError,
)
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    scripted_vllm,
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


async def test_chat_with_rubric_uses_replaced_transport_and_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, fake = scripted_vllm([reply_message("請提供檔案路徑。", "needs_information")])
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await service.chat_with_rubric(
        messages=[SimpleNamespace(role="user", content="我想看 main.log")],
        rubric_context=json.dumps({"items": []}),
        rubric_available=True,
    )

    assert len(calls) >= 1
    assert calls[0]["model"] == "test-model"
    assert result.reply


async def test_attachment_itemwise_uses_replaced_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, object]] = []

    async def fake_call_vllm(payload, timeout=120.0):
        seen.append(payload)
        return "", {}

    monkeypatch.setattr(chat_transport, "call_vllm", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    try:
        await attachment_itemwise.analyze_attachments_itemwise(
            teacher_message="",
            rubric_context=json.dumps({"items": []}),
            attachment_context="第 1 列：檢查 nginx 啟動",
            rubric_available=True,
        )
    except HTTPException:
        pass

    assert len(seen) >= 1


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


async def test_call_vllm_message_truncation_carries_usage_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        chat_transport,
        "settings",
        SimpleNamespace(VLLM_BASE_URL="http://vllm.test/v1"),
    )

    async def fake_request(payload, *, profile, timeout):
        return {
            "model": "test-model",
            "choices": [
                {
                    "message": {"role": "assistant", "content": "截斷"},
                    "finish_reason": "length",
                }
            ],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }

    monkeypatch.setattr(chat_transport, "_request_vllm_with_retry", fake_request)
    with pytest.raises(VLLMTruncatedError) as exc_info:
        await chat_transport.call_vllm_message(
            {"model": "test-model", "messages": [{"role": "user", "content": "檢查"}]}
        )

    # 截斷要可辨識（不是通用 502），且用量要留在例外上供上層計帳。
    assert exc_info.value.usage == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }
    metrics = getattr(exc_info.value, "metrics", None)
    assert metrics is not None
    assert metrics["prompt_tokens"] == 11
    assert metrics["completion_tokens"] == 7
    assert metrics["total_tokens"] == 18
    assert metrics["usage_reported"] is True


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


def test_sampling_extras_reads_settings_properties(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        chat_transport,
        "settings",
        SimpleNamespace(VLLM_MIN_P=0.05, VLLM_PRESENCE_PENALTY=0.8),
    )
    assert chat_transport.sampling_extras() == {
        "min_p": 0.05,
        "presence_penalty": 0.8,
    }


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


async def test_call_vllm_empty_by_default_still_requests_correction(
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
        if len(calls) == 1:
            raise VLLMEmptyContentError(
                VLLMRequestProfile.CONFIGURED_TEXT,
                {
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    }
                },
            )
        return {
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "摘要"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        }

    monkeypatch.setattr(chat_transport, "_request_vllm_with_retry", fake_request)
    content, metrics = await chat_transport.call_vllm(
        {
            "model": "test-model",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "摘要"}],
        }
    )
    assert content == "摘要"
    assert len(calls) == 2
    assert metrics["prompt_tokens"] == 3
    assert metrics["completion_tokens"] == 4
