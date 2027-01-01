"""Exercise Finalizer transitions through the real client and model adapter."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.ai.teacher_judge import chat_transport, service
from app.infrastructure.ai import model_capabilities
from app.infrastructure.ai.model_capabilities import ModelCapabilities
from app.infrastructure.ai.vllm_client import VLLMClient
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    tool_call_message,
)


def item():
    return {
        "id": "python", "title": "Python version", "detectable": "auto",
        "judgement_mode": "ai", "target_node_key": "web",
        "detection_method": "Read the Python version", "missing_information": [],
        "check_steps": [{
            "id": "version", "title": "Read version",
            "collector": {"type": "command", "argv": ["python3", "--version"]},
            "assertion": {"type": "returncode_equals", "expected": 0},
        }],
    }


def completion(message, *, finish=None, tokens=10, usage=True):
    if isinstance(message, str):
        message = {"role": "assistant", "content": message}
    return {
        "model": "gpt-oss-120B",
        "choices": [{
            "message": message,
            "finish_reason": finish or ("tool_calls" if message.get("tool_calls") else "stop"),
        }],
        **({"usage": {"prompt_tokens": 100, "completion_tokens": tokens,
                      "total_tokens": 100 + tokens}} if usage else {}),
    }


@pytest.fixture
async def transport(monkeypatch):
    patch_teacher_judge_vllm_settings(monkeypatch)
    chat_transport.settings.VLLM_MODEL_NAME = "gpt-oss-120B"
    chat_transport.settings.VLLM_BASE_URL = "http://vllm.test/v1"
    responses = []
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["model"] == "gpt-oss-120B"
        assert payload["reasoning_effort"] == "low"
        assert responses, "Unexpected extra generation"
        return httpx.Response(200, json=responses.pop(0))

    model_capabilities.install(
        "gpt-oss-120B",
        ModelCapabilities(route="thinking", wire={"reasoning_effort": "low"}),
    )
    client = VLLMClient(base_url=chat_transport.settings.VLLM_BASE_URL, api_key="")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(chat_transport, "teacher_judge_client", client)
    yield responses, requests
    await client.aclose()


async def refine():
    return await service.chat_with_rubric(
        [SimpleNamespace(role="user", content="核對目前檢查表。")],
        json.dumps({"items": [item()]}),
        is_refine=True, rubric_available=True, template_commands=[],
        machine_entries=[{"node_key": "web"}],
    )


async def test_empty_response_is_repaired_without_replaying_tools(transport):
    responses, requests = transport
    responses.extend([
        completion(tool_call_message("list_checklist", {})),
        completion({"content": None, "reasoning": "private reasoning"}, tokens=15),
        completion(reply_message("依目前列表無須修改。", "none")),
    ])
    result = await refine()
    assert len(requests) == 3
    assert requests[2]["tool_choice"] == "auto"
    assert requests[2]["max_tokens"] == requests[1]["max_tokens"] - 15
    assert requests[2]["messages"][:-1] == requests[1]["messages"]
    assert "private reasoning" not in json.dumps(requests[2])
    assert result.reply == "依目前列表無須修改。"
    assert result.metrics["completion_tokens"] == 35
    assert result.metrics["prompt_tokens"] == 300
    assert len(result.tool_calls) == 1


async def test_round_exhaustion_requests_explicit_reply_and_repairs_once(transport):
    responses, requests = transport
    responses.extend([
        *[completion(tool_call_message("list_checklist", {})) for _ in range(6)],
        completion({"content": " "}),
        completion(reply_message("本次未完成細查，尚未建立修改提案。", "none")),
    ])
    result = await refine()
    assert len(requests) == 8
    assert all(request["tool_choice"] == "auto" for request in requests[1:6])
    assert "tools" not in requests[6] and "tools" not in requests[7]
    assert requests[6]["messages"][-1]["role"] == "system"
    assert "工具階段已結束" in requests[6]["messages"][-1]["content"]
    assert result.reply == "本次未完成細查，尚未建立修改提案。"
    assert result.proposal == []


@pytest.mark.parametrize("empty_call_seconds", [2, 61])
async def test_empty_repair_shares_original_deadline(transport, monkeypatch, empty_call_seconds):
    responses, requests = transport
    responses.extend([
        completion(tool_call_message("list_checklist", {})),
        completion({"content": None}),
        completion(reply_message("依目前列表無須修改。", "none")),
    ])
    now = [0.0]
    timeouts = []
    original = chat_transport.teacher_judge_client.create_chat_completion

    async def timed_call(payload, **kwargs):
        timeouts.append(kwargs["timeout"])
        try:
            return await original(payload, **kwargs)
        finally:
            if len(timeouts) == 2:
                now[0] += empty_call_seconds

    monkeypatch.setattr(chat_transport, "perf_counter", lambda: now[0])
    monkeypatch.setattr(chat_transport.teacher_judge_client, "create_chat_completion", timed_call)
    if empty_call_seconds > 60:
        with pytest.raises(HTTPException) as exc:
            await refine()
        assert exc.value.status_code == 504
        assert len(requests) == 2
    else:
        await refine()
        assert timeouts == [60, 60, 58]


@pytest.mark.parametrize("body", [
    completion({"content": [{"type": "text", "text": "ok"}]}),
    completion({"content": None}, usage=False),
    completion({"content": None}, tokens=4096),
])
async def test_invalid_or_unbudgeted_response_is_not_retried(transport, body):
    responses, requests = transport
    responses.extend([completion(tool_call_message("list_checklist", {})), body])
    with pytest.raises(HTTPException) as exc:
        await refine()
    assert exc.value.status_code == 502
    assert len(requests) == 2


async def test_truncated_tool_round_retries_once_with_batch_instruction(transport):
    # 截斷不是重送同一份請求：迴圈只補一次「分批」指示；第二次
    # 仍截斷且沒有 staged 提案時，拋出可辨識的截斷例外而非 502。
    from app.infrastructure.ai.vllm_client import VLLMTruncatedError

    responses, requests = transport
    responses.extend([
        completion(tool_call_message("list_checklist", {})),
        completion({"content": None}, finish="length"),
        completion({"content": None}, finish="length"),
    ])
    with pytest.raises(VLLMTruncatedError) as exc:
        await refine()
    assert len(requests) == 3
    retry_content = requests[2]["messages"][-1]["content"]
    # 截斷後的分批指示只限制寫入工具，唯讀工具不受限；
    # 截斷多半是寫入呼叫帶完整 check_steps 造成的，讀取參數很短。
    assert (
        "每一輪最多呼叫 3 個 create_checklist_item 或 edit_checklist_item"
        in retry_content
    )
    assert "list_checklist 與 get_checklist_item 不受此限" in retry_content
    assert "可在同一輪一次讀取多個項目" in retry_content
    assert "每輪最多呼叫 3 個工具" not in retry_content
    assert getattr(exc.value, "metrics", None) is not None
