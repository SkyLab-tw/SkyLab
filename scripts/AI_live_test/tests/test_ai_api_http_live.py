"""壓測請求組裝與回應判定的離線測試：nonce 與推理模型輸出。"""

from __future__ import annotations

import json

import httpx
from ai_api_live.core import Credential, LoadCase
from ai_api_live.http import _request_one, _request_payload

CREDENTIAL = Credential(1, "ccai_test")
PROXY_URL = "https://campus.example/api/v1/ai-proxy"


def _case(*, stream: bool) -> LoadCase:
    return LoadCase(sequence=0, model="model-a", stream=stream, credential=CREDENTIAL)


def test_request_payload_uses_a_unique_nonce_prefix():
    first = _request_payload("model-a", stream=False, max_tokens=32, prompt="Reply with OK.")
    second = _request_payload("model-a", stream=False, max_tokens=32, prompt="Reply with OK.")
    first_content = first["messages"][0]["content"]
    second_content = second["messages"][0]["content"]
    assert first_content != second_content
    assert first_content.startswith("[run ") and first_content.endswith("] Reply with OK.")
    assert second_content.startswith("[run ") and second_content.endswith("] Reply with OK.")
    assert first["model"] == "model-a"
    assert first["max_tokens"] == 32
    assert first["temperature"] == 0.0
    assert first["stream"] is False


async def test_nonstream_reasoning_only_is_ok():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "thinking",
                        },
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    result = await _request_one(
        client, PROXY_URL, _case(stream=False), max_tokens=32, secrets=("ccai_test",)
    )
    assert result.ok is True
    assert result.error is None
    assert result.finish_reason == "length"
    assert result.truncated is True
    assert result.completion_tokens == 2


async def test_nonstream_reasoning_field_is_ok():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": None, "reasoning": "thinking"},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    result = await _request_one(
        client, PROXY_URL, _case(stream=False), max_tokens=32, secrets=("ccai_test",)
    )
    assert result.ok is True
    assert result.error is None


async def test_nonstream_without_any_output_is_still_invalid():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": None},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    result = await _request_one(
        client, PROXY_URL, _case(stream=False), max_tokens=32, secrets=("ccai_test",)
    )
    assert result.ok is False
    assert result.error == "invalid_response"
    assert result.error_detail == "choices_or_usage_missing"


async def test_stream_reasoning_only_records_ttft_and_is_ok():
    body = "\n\n".join(
        [
            "data: " + json.dumps({"choices": [{"delta": {"reasoning_content": "thinking"}, "finish_reason": None}]}),
            "data: " + json.dumps(
                {
                    "choices": [{"delta": {}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
                }
            ),
            "data: [DONE]",
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body + "\n", headers={"content-type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    result = await _request_one(
        client, PROXY_URL, _case(stream=True), max_tokens=32, secrets=("ccai_test",)
    )
    assert result.ok is True
    assert result.error is None
    assert result.ttft_ms is not None
    assert result.finish_reason == "length"


async def test_stream_reasoning_field_records_ttft_and_is_ok():
    body = "\n\n".join(
        [
            "data: " + json.dumps({"choices": [{"delta": {"reasoning": "thinking"}, "finish_reason": None}]}),
            "data: " + json.dumps(
                {
                    "choices": [{"delta": {}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }
            ),
            "data: [DONE]",
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body + "\n", headers={"content-type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    result = await _request_one(
        client, PROXY_URL, _case(stream=True), max_tokens=32, secrets=("ccai_test",)
    )
    assert result.ok is True
    assert result.error is None
    assert result.ttft_ms is not None
