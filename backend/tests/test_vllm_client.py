from __future__ import annotations

import asyncio
import copy
import json

import httpx
import pytest

from app.infrastructure.ai.vllm_client import (
    VLLMCapability,
    VLLMClient,
    VLLMProfileError,
    VLLMRequestProfile,
    close_all_vllm_clients,
    required_capabilities,
)


class _FakeResponse:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"choices": [{"message": {"content": "ok"}}]}


class _FakeAsyncClient:
    instances: list[_FakeAsyncClient] = []

    def __init__(self, *args, **kwargs) -> None:
        self.is_closed = False
        self.posts: list[dict] = []
        self.__class__.instances.append(self)

    async def post(self, url: str, **kwargs) -> _FakeResponse:
        self.posts.append({"url": url, **kwargs})
        return _FakeResponse()

    async def aclose(self) -> None:
        self.is_closed = True


@pytest.fixture(autouse=True)
def _resolved_models():
    """這裡測的是傳輸與轉譯：直接指定各模型判斷出來的能力，不走 probe。"""
    from app.infrastructure.ai import model_capabilities
    from app.infrastructure.ai.model_capabilities import ModelCapabilities

    for model, route, wire in (
        (
            "gemma4-26b-a4b-it",
            "non_thinking",
            {"chat_template_kwargs": {"enable_thinking": False}},
        ),
        ("gpt-oss-120B", "thinking", {"reasoning_effort": "low"}),
        (
            "Qwen/Qwen3.8-27B",
            "thinking",
            {
                "chat_template_kwargs": {
                    "enable_thinking": True,
                    "reasoning_effort": "low",
                }
            },
        ),
        ("BIRC-LLM", "thinking", {"reasoning_effort": "low"}),
    ):
        model_capabilities.install(model, ModelCapabilities(route=route, wire=wire))


def _assistant_route(profile, capabilities):
    from app.ai.system_config import request_route

    return request_route(None, profile, capabilities)


@pytest.fixture(autouse=True)
async def _close_clients_after_test():
    yield
    await close_all_vllm_clients()
    _FakeAsyncClient.instances.clear()


def _text_payload(*, max_tokens: int = 32) -> dict:
    return {
        "model": "gemma4-26b-a4b-it",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    }


@pytest.mark.asyncio
async def test_vllm_client_reuses_async_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient(
        base_url="http://vllm.example/v1",
        api_key="secret",
        default_timeout=10.0,
    )

    await client.create_chat_completion(
        _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
    )
    await client.create_chat_completion(
        _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
    )

    assert len(_FakeAsyncClient.instances) == 1
    assert len(_FakeAsyncClient.instances[0].posts) == 2


@pytest.mark.asyncio
async def test_vllm_client_forwards_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient(
        base_url="http://vllm.example/v1",
        api_key="secret",
        default_timeout=10.0,
    )

    await client.create_chat_completion(
        _text_payload(),
        profile=VLLMRequestProfile.CONFIGURED_TEXT,
        request_id="campus-request-123",
    )

    request = _FakeAsyncClient.instances[0].posts[0]
    assert request["headers"]["X-Request-ID"] == "campus-request-123"


@pytest.mark.asyncio
async def test_vllm_client_sends_bearer_when_key_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient(base_url="http://vllm.example/v1", api_key="secret")

    await client.create_chat_completion(
        _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
    )

    request = _FakeAsyncClient.instances[0].posts[0]
    assert request["headers"]["Authorization"] == "Bearer secret"


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", ["", "   "])
async def test_vllm_client_omits_auth_header_without_key(
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    # 沒設 --api-key 的 vLLM 不需要認證；送出 "Bearer " 會被 h11 判為非法標頭，
    # 請求根本發不出去（Illegal header value b'Bearer '）
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient(base_url="http://vllm.example/v1", api_key=api_key)

    await client.create_chat_completion(
        _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
    )

    request = _FakeAsyncClient.instances[0].posts[0]
    assert "Authorization" not in request["headers"]


@pytest.mark.asyncio
async def test_vllm_client_recreates_after_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient(
        base_url="http://vllm.example/v1",
        api_key="secret",
        default_timeout=10.0,
    )

    await client.create_chat_completion(
        _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
    )
    await client.aclose()
    await client.create_chat_completion(
        _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
    )

    assert len(_FakeAsyncClient.instances) == 2
    assert _FakeAsyncClient.instances[0].is_closed is True


def _context_error(input_tokens: int = 91905) -> dict:
    return {
        "error": {
            "message": (
                "This model's maximum context length is 96000 tokens. "
                "However, you requested 4096 output tokens and your prompt contains "
                f"at least {input_tokens} input tokens, for a total of at least "
                f"{input_tokens + 4096} tokens. Please reduce the length of the input "
                "prompt or the number of requested output tokens."
            ),
            "param": "input_tokens",
        }
    }


async def test_context_overflow_retries_same_prompt_with_output_room() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/tokenize":
            assert "max_tokens" not in json.loads(request.content)
            return httpx.Response(200, json={"count": 92000, "max_model_len": 96000})
        if len(requests) == 1:
            return httpx.Response(400, json=_context_error())
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    payload = {
        "model": "gemma4-26b-a4b-it",
        "messages": [{"role": "system", "content": "safety"}],
        "tools": [{"type": "function", "function": {"name": "get_nodes"}}],
        "tool_choice": "auto",
        "max_tokens": 4096,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    original = copy.deepcopy(payload)
    result = await client.create_chat_completion(
        payload,
        profile=VLLMRequestProfile.COMPLEX_AGENT,
        request_id="context-1",
    )

    assert result["choices"][0]["message"]["content"] == "ok"
    assert len(requests) == 3
    retry = json.loads(requests[2].content)
    assert retry == {**original, "max_tokens": 3968}
    assert 92000 + retry["max_tokens"] < 96000
    assert json.loads(requests[1].content) == {
        "model": original["model"],
        "messages": original["messages"],
        "tools": original["tools"],
        "chat_template_kwargs": original["chat_template_kwargs"],
    }
    assert payload == original
    assert all(request.headers["X-Request-ID"] == "context-1" for request in requests)


@pytest.mark.parametrize(
    ("error", "tokenize_count"),
    [
        (_context_error(96000), 96000),
        # 剩餘空間 96000 - 95841 - 32 = 127，低於 128 的重試下限，不重試。
        (_context_error(95900), 95841),
        ({"error": {"param": "tools", "message": "invalid tools"}}, 96000),
        ({"error": {"param": "input_tokens", "message": "unknown format"}}, 96000),
        ({"error": "invalid error envelope"}, 96000),
    ],
)
async def test_other_errors_or_no_output_room_do_not_retry(
    error: dict, tokenize_count: int
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/tokenize":
            return httpx.Response(
                200, json={"count": tokenize_count, "max_model_len": 96000}
            )
        return httpx.Response(400, json=error)

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with pytest.raises(httpx.HTTPStatusError):
        await client.create_chat_completion(
            _text_payload(max_tokens=4096),
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
    assert len([r for r in requests if r.url.path == "/v1/chat/completions"]) == 1
    assert len(requests) <= 2


async def test_context_overflow_retries_at_minimum_output_room() -> None:
    # 剩餘空間 96000 - 95840 - 32 = 128，剛好達到重試下限，以 128 重送一次。
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 95840, "max_model_len": 96000})
        if len(requests) == 1:
            return httpx.Response(400, json=_context_error(95900))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    result = await client.create_chat_completion(
        _text_payload(max_tokens=4096),
        profile=VLLMRequestProfile.CONFIGURED_TEXT,
    )

    assert result["choices"][0]["message"]["content"] == "ok"
    assert len(requests) == 3
    assert json.loads(requests[2].content)["max_tokens"] == 128


async def test_context_overflow_retry_is_bounded_to_once() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 92000, "max_model_len": 96000})
        return httpx.Response(400, json=_context_error())

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with pytest.raises(httpx.HTTPStatusError):
        await client.create_chat_completion(
            _text_payload(max_tokens=4096),
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
    assert len(requests) == 3


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, {"detail": "tokenize unavailable"}),
        (200, {"count": "92000", "max_model_len": 96000}),
        (200, {"count": 92000}),
        (200, []),
    ],
)
async def test_unavailable_or_invalid_token_count_preserves_original_error(
    status: int,
    body: dict | list,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/tokenize":
            return httpx.Response(status, json=body)
        return httpx.Response(400, json=_context_error())

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await client.create_chat_completion(
            _text_payload(max_tokens=4096),
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
    assert caught.value.response.json() == _context_error()
    assert len(requests) == 2


@pytest.mark.parametrize(
    "mutation",
    [
        {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}},
        {"chat_template_kwargs": []},
        {"stream": True},
        {"max_tokens": 0},
        {"reasoning_effort": {"unexpected": "object"}},
    ],
)
async def test_profile_rejects_invalid_request_before_transport(
    monkeypatch: pytest.MonkeyPatch, mutation: dict
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient("http://vllm.example/v1", "secret")
    payload = {**_text_payload(), **mutation}

    with pytest.raises(VLLMProfileError):
        await client.create_chat_completion(
            payload, profile=VLLMRequestProfile.CONFIGURED_TEXT
        )

    assert not _FakeAsyncClient.instances


async def test_unresolved_model_fails_closed_without_a_completion() -> None:
    """判斷不出能力（測試裡閘道離線）的模型不送推論請求。"""
    client = VLLMClient("http://offline/v1", "")
    client._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: pytest.fail("completion must not be sent")
        )
    )
    with pytest.raises(VLLMProfileError, match="unknown-model: .*offline"):
        await client.create_chat_completion(
            {**_text_payload(), "model": "unknown-model"},
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )


async def test_json_schema_profile_rejects_wrong_request_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient("http://vllm.example/v1", "secret")

    with pytest.raises(VLLMProfileError, match="named JSON Schema"):
        await client.create_chat_completion(
            _text_payload(), profile=VLLMRequestProfile.NAVIGATION_DECISION
        )

    assert not _FakeAsyncClient.instances


@pytest.mark.parametrize(
    ("profile", "limit"),
    [
        (VLLMRequestProfile.NAVIGATION_DECISION, 384),
        (VLLMRequestProfile.BOUNDED_EXPLANATION, 384),
        (VLLMRequestProfile.ADHERENCE_CHECK, 256),
    ],
)
async def test_fixed_profile_rejects_excess_output_budget_before_transport(
    monkeypatch: pytest.MonkeyPatch, profile: VLLMRequestProfile, limit: int
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    client = VLLMClient("http://vllm.example/v1", "secret")
    payload = _text_payload(max_tokens=limit + 1)
    if VLLMCapability.JSON_SCHEMA in required_capabilities(profile):
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "navigation-v1", "schema": {"type": "object"}},
        }

    with pytest.raises(VLLMProfileError, match=f"at most {limit}"):
        await client.create_chat_completion(payload, profile=profile)

    assert not _FakeAsyncClient.instances


async def test_structured_profile_rejects_non_json_response() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "not-json"}}]},
        )

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    payload = {
        **_text_payload(),
        "response_format": {"type": "json_object"},
    }

    with pytest.raises(VLLMProfileError, match="invalid JSON content"):
        await client.create_chat_completion(
            payload, profile=VLLMRequestProfile.STRUCTURED_OBJECT
        )


@pytest.mark.parametrize(
    "body",
    [
        {"choices": []},
        {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]},
        {"choices": [{"message": {"content": ""}}]},
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {"name": "get_nodes", "arguments": "[1]"},
                            }
                        ],
                    }
                }
            ]
        },
    ],
)
async def test_profile_rejects_invalid_or_truncated_response(body: dict) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with pytest.raises(VLLMProfileError):
        await client.create_chat_completion(
            _text_payload(), profile=VLLMRequestProfile.CONFIGURED_TEXT
        )


async def test_complex_agent_accepts_native_tool_call() -> None:
    body = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "get_nodes", "arguments": "{}"},
                        }
                    ],
                },
            }
        ]
    }

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    payload = {
        **_text_payload(),
        "tools": [{"type": "function", "function": {"name": "get_nodes"}}],
        "tool_choice": "auto",
    }

    result = await client.create_chat_completion(
        payload, profile=VLLMRequestProfile.COMPLEX_AGENT
    )

    assert result == body
    assert required_capabilities(VLLMRequestProfile.COMPLEX_AGENT) == frozenset(
        {VLLMCapability.THINKING_CONTROL, VLLMCapability.NATIVE_TOOL_CALLS}
    )


@pytest.mark.parametrize("profile", list(VLLMRequestProfile))
@pytest.mark.parametrize(
    ("model", "thinking"),
    [
        ("gpt-oss-120B", "low"),
        ("gemma4-26b-a4b-it", "none"),
        ("gemma4-26b-a4b-it", "low"),
        ("Qwen/Qwen3.8-27B", "low"),
    ],
)
async def test_all_request_profiles_use_model_contract_on_the_wire(
    profile, model, thinking
):
    from app.ai.role_contracts import adherence_result_schema
    from app.infrastructure.ai.vllm_client import validate_request_profile

    seen = []
    body = {
        "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]
    }

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json=body)

    payload = {
        **_text_payload(max_tokens=128),
        "model": model,
        "reasoning_effort": "none",
    }
    caps = required_capabilities(profile)
    if VLLMCapability.JSON_SCHEMA in caps:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "production-schema",
                "schema": adherence_result_schema(),
            },
        }
    elif VLLMCapability.JSON_OBJECT in caps:
        payload["response_format"] = {"type": "json_object"}
    elif VLLMCapability.NATIVE_TOOL_CALLS in caps:
        payload.update(
            tools=[{"type": "function", "function": {"name": "get_nodes"}}],
            tool_choice="auto",
        )
    original = copy.deepcopy(payload)
    validate_request_profile(payload, profile)
    assert seen == []
    client = VLLMClient("http://offline/v1", "", default_timeout=20.0)
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    assert (
        await client.create_chat_completion(payload, profile=profile, thinking=thinking)
        == body
    )
    wire = json.loads(seen[0].content)
    if model == "gpt-oss-120B":
        assert wire["reasoning_effort"] == "low"
        assert "chat_template_kwargs" not in wire
    elif model == "Qwen/Qwen3.8-27B":
        assert "reasoning_effort" not in wire
        assert wire["chat_template_kwargs"] == {
            "enable_thinking": True,
            "reasoning_effort": "low",
        }
    else:
        assert "reasoning_effort" not in wire
        assert wire["chat_template_kwargs"] == {"enable_thinking": thinking == "low"}
    for key in original.keys() - {"reasoning_effort", "chat_template_kwargs"}:
        assert wire[key] == original[key]
    assert payload == original
    assert seen[0].extensions["timeout"]["read"] == 20.0


@pytest.mark.parametrize(
    ("content", "finish", "status", "expected_reason"),
    [
        ('{"verdict":"allow","reason_code":"none"}', "stop", 200, "none"),
        ('{"verdict":"block","reason_code":"role_drift"}', "stop", 200, "role_drift"),
        ('{"verdict":"allow","reason_code":"role_drift"}', "stop", 200, "check_failed"),
        ('{"verdict":"allow","reason_code":"none"}', "length", 200, "check_failed"),
        (None, "stop", 200, "check_failed"),
        ("not-json", "stop", 200, "check_failed"),
        ("bad request", "stop", 400, "check_failed"),
    ],
)
@pytest.mark.parametrize("model", ["gpt-oss-120B", "Qwen/Qwen3.8-27B"])
async def test_real_checker_uses_model_low_with_unchanged_schema_and_budget(
    content, finish, status, expected_reason, model
):
    from app.ai.adherence_check import check_adherence
    from app.ai.role_contracts import OutputMode, RoleContract, adherence_result_schema

    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(
            status,
            json={
                "choices": [
                    {
                        "finish_reason": finish,
                        "message": {"content": content, "reasoning": "reasoning only"},
                    }
                ]
            },
        )

    client = VLLMClient("http://offline/v1", "", default_timeout=99.0)
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    result = await check_adherence(
        client,
        RoleContract("pve_log", OutputMode.MODEL_FREE_TEXT, "v1", "fallback"),
        "hello",
        "hello",
        {},
        "real-checker-adapter",
        model_name=model,
        phase="respond",
    )
    assert result.reason_code.value == expected_reason
    assert result.allowed is (expected_reason == "none")
    assert len(seen) == 1
    wire = json.loads(seen[0].content)
    assert wire["max_tokens"] == 256
    assert wire["model"] == model
    if model == "gpt-oss-120B":
        assert wire["reasoning_effort"] == "low"
        assert "chat_template_kwargs" not in wire
    else:
        assert "reasoning_effort" not in wire
        assert wire["chat_template_kwargs"] == {
            "enable_thinking": True,
            "reasoning_effort": "low",
        }
    assert wire["response_format"]["json_schema"]["schema"] == adherence_result_schema()
    assert seen[0].extensions["timeout"]["read"] == 60.0
    if expected_reason == "check_failed":
        assert result.completion_tokens == 256


@pytest.mark.parametrize("model", ["gpt-oss-120B", "Qwen/Qwen3.8-27B"])
async def test_context_retry_tokenizes_with_the_same_effective_thinking(model):
    seen = []

    def respond(request):
        seen.append(request)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 92000, "max_model_len": 96000})
        if len(seen) == 1:
            return httpx.Response(400, json=_context_error())
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = VLLMClient("http://offline/v1", "")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    payload = {**_text_payload(max_tokens=4096), "model": model}
    payload["chat_template_kwargs"]["reasoning_effort"] = "high"
    original = copy.deepcopy(payload)
    await client.create_chat_completion(
        payload, profile=VLLMRequestProfile.CONFIGURED_TEXT
    )
    first, counted, retry = [json.loads(request.content) for request in seen]
    if model == "gpt-oss-120B":
        assert first["reasoning_effort"] == "low"
        assert "chat_template_kwargs" not in first
        template_kwargs = {"reasoning_effort": "low"}
    else:
        assert "reasoning_effort" not in first
        assert first["chat_template_kwargs"] == {
            "enable_thinking": True,
            "reasoning_effort": "low",
        }
        template_kwargs = first["chat_template_kwargs"]
    assert counted == {
        "model": first["model"],
        "messages": first["messages"],
        "chat_template_kwargs": template_kwargs,
    }
    assert retry == {**first, "max_tokens": 3968}
    assert payload == original


# ── 單次請求指定的 thinking 等級（助手）與檢查用的 thinking ───────────────────


def _agent_payload(model: str) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 4096,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "show_pages",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        "tool_choice": "auto",
        "stream": False,
    }


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-oss-120B", {"reasoning_effort": "medium"}),
        (
            "Qwen/Qwen3.8-27B",
            {
                "chat_template_kwargs": {
                    "enable_thinking": True,
                    "reasoning_effort": "medium",
                }
            },
        ),
        # 思考路由的模型，功能要求 medium 時照驗證過的頂層 reasoning_effort 寫法送
        ("BIRC-LLM", {"reasoning_effort": "medium"}),
        # 只有開關的模型沒有強度，medium 就是「開」
        ("gemma4-26b-a4b-it", {"chat_template_kwargs": {"enable_thinking": True}}),
    ],
)
async def test_explicit_thinking_level_reaches_the_wire(model: str, expected: dict):
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = VLLMClient("http://offline/v1", "")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    payload = _agent_payload(model)
    original = copy.deepcopy(payload)

    await client.create_chat_completion(
        payload, profile=VLLMRequestProfile.COMPLEX_AGENT, thinking="medium"
    )

    wire = json.loads(seen[0].content)
    for key in ("reasoning_effort", "chat_template_kwargs"):
        assert wire.get(key) == expected.get(key)
    assert wire["tools"] == original["tools"]
    assert wire["tool_choice"] == "auto"
    assert payload == original


async def test_without_an_explicit_level_the_route_level_still_applies():
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = VLLMClient("http://offline/v1", "", route=_assistant_route)
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    await client.create_chat_completion(
        _agent_payload("BIRC-LLM"), profile=VLLMRequestProfile.COMPLEX_AGENT
    )
    wire = json.loads(seen[0].content)
    # 思考路由的等級是 low，推理預留跟著路由加在功能的輸出預算上
    assert wire["reasoning_effort"] == "low"
    assert wire["max_tokens"] == 4096 + 8192
    assert "chat_template_kwargs" not in wire


async def test_invalid_thinking_level_is_rejected_before_transport():
    client = VLLMClient("http://offline/v1", "")
    client._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: pytest.fail("request must not be sent")
        )
    )
    with pytest.raises(VLLMProfileError, match="Invalid thinking level"):
        await client.create_chat_completion(
            _agent_payload("BIRC-LLM"),
            profile=VLLMRequestProfile.COMPLEX_AGENT,
            thinking="xhigh",  # type: ignore[arg-type]
        )
    with pytest.raises(VLLMProfileError, match="cannot disable reasoning"):
        await client.create_chat_completion(
            _agent_payload("gpt-oss-120B"),
            profile=VLLMRequestProfile.COMPLEX_AGENT,
            thinking="none",
        )


async def test_real_checker_keeps_its_output_budget_and_adds_the_reasoning_reserve():
    """BIRC-LLM 關不掉推理，檢查在 256 token 輸出之外另有推理預留。"""
    from app.ai.adherence_check import check_adherence
    from app.ai.role_contracts import OutputMode, RoleContract, adherence_result_schema

    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"verdict":"allow","reason_code":"none"}'
                        },
                    }
                ]
            },
        )

    client = VLLMClient(
        "http://offline/v1", "", default_timeout=99.0, route=_assistant_route
    )
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    result = await check_adherence(
        client,
        RoleContract("assistant", OutputMode.MODEL_FREE_TEXT, "v1", "fallback"),
        "hello",
        "hello",
        {},
        "gateway-checker",
        model_name="BIRC-LLM",
        phase="respond",
        system_prompt="只擋三種情況。",
        document={"user_request": "hello", "candidate": "hello", "tools_used": []},
    )

    assert result.allowed
    assert len(seen) == 1
    wire = json.loads(seen[0].content)
    assert wire["model"] == "BIRC-LLM"
    assert wire["max_tokens"] == 256 + 8192
    assert wire["reasoning_effort"] == "low"
    assert "chat_template_kwargs" not in wire
    assert wire["messages"][0] == {"role": "system", "content": "只擋三種情況。"}
    assert json.loads(wire["messages"][1]["content"]) == {
        "user_request": "hello",
        "candidate": "hello",
        "tools_used": [],
    }
    assert wire["response_format"]["json_schema"]["schema"] == adherence_result_schema()


# ------------------------------------------------------------ 串流


def _sse(*chunks: dict | str) -> bytes:
    """把幾個 chunk 排成 OpenAI 相容的 SSE 內容；字串原樣當成一行。

    用 ensure_ascii=False：上游未跳脫的非 ASCII 字元（例如 U+2028）才測得到。
    """
    lines = [
        chunk
        if isinstance(chunk, str)
        else f"data: {json.dumps(chunk, ensure_ascii=False)}"
        for chunk in chunks
    ]
    return ("\n\n".join(lines) + "\n\n").encode()


def _delta(delta: dict, *, finish: str | None = None, **extra: object) -> dict:
    return {
        "model": "served-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **extra,
    }


def _stream_client(respond) -> VLLMClient:
    client = VLLMClient("http://vllm/v1", "secret")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return client


async def _collect(client: VLLMClient, payload: dict, **kwargs) -> tuple[dict, list]:
    pieces: list[str] = []

    async def on_content(piece: str) -> None:
        pieces.append(piece)

    result = await client.stream_chat_completion(
        payload,
        profile=kwargs.pop("profile", VLLMRequestProfile.CONFIGURED_TEXT),
        on_content=on_content,
        **kwargs,
    )
    return result, pieces


async def test_stream_hands_over_text_piece_by_piece_and_returns_the_whole_reply() -> (
    None
):
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(
                ": keep-alive",
                _delta({"role": "assistant", "content": ""}),
                _delta({"reasoning_content": "想一下"}),
                _delta({"content": "你"}),
                _delta({"content": "好"}),
                _delta({}, finish="stop"),
                {
                    "model": "served-model",
                    "choices": [],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 2},
                },
                "data: [DONE]",
            ),
        )

    payload = _text_payload()
    original = copy.deepcopy(payload)
    result, pieces = await _collect(
        _stream_client(respond), payload, request_id="stream-1"
    )

    assert pieces == ["你", "好"], "推理內容不交出去"
    assert result == {
        "model": "served-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "你好"},
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2},
    }
    (request,) = requests
    assert request.url.path == "/v1/chat/completions"
    assert request.headers["X-Request-ID"] == "stream-1"
    assert request.headers["Authorization"] == "Bearer secret"
    assert json.loads(request.content) == {
        **original,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    assert payload == original


async def test_stream_puts_tool_calls_back_together() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse(
                _delta({"content": "到防火牆設定。"}),
                _delta(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-a",
                                "type": "function",
                                "function": {"name": "show_pages", "arguments": ""},
                            }
                        ]
                    }
                ),
                _delta(
                    {"tool_calls": [{"index": 0, "function": {"arguments": '{"page'}}]}
                ),
                _delta(
                    {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": '_ids": ["fw"]}'}},
                            {
                                "index": 1,
                                "id": "call-b",
                                "function": {"name": "point_at", "arguments": "{}"},
                            },
                        ]
                    }
                ),
                _delta({}, finish="tool_calls"),
                "data: [DONE]",
            ),
        )

    payload = {
        **_text_payload(max_tokens=4096),
        "tools": [{"type": "function", "function": {"name": "show_pages"}}],
        "tool_choice": "auto",
    }
    result, pieces = await _collect(
        _stream_client(respond), payload, profile=VLLMRequestProfile.COMPLEX_AGENT
    )

    assert pieces == ["到防火牆設定。"]
    message = result["choices"][0]["message"]
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert message["content"] == "到防火牆設定。"
    assert message["tool_calls"] == [
        {
            "id": "call-a",
            "type": "function",
            "function": {"name": "show_pages", "arguments": '{"page_ids": ["fw"]}'},
        },
        {
            "id": "call-b",
            "type": "function",
            "function": {"name": "point_at", "arguments": "{}"},
        },
    ]


async def test_stream_keeps_unicode_line_separators_inside_json() -> None:
    """U+2028／U+2029／U+0085 在 JSON 字串裡不是換行，整段 data 不能被切開。"""
    text = "甲\u2028乙\u2029丙\u0085丁"

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse(
                _delta({"content": text}, finish="stop"), "data: [DONE]"
            ),
        )

    result, pieces = await _collect(_stream_client(respond), _text_payload())

    assert pieces == [text]
    assert result["choices"][0]["message"]["content"] == text


async def test_stream_replaces_invalid_utf8_bytes_with_replacement_char() -> None:
    """不合法的 UTF-8 位元組用替代字元處理，不可讓整個串流以解碼錯誤失敗。"""
    body = (
        'data: {"model": "served-model", "choices": [{"index": 0, '
        '"delta": {"content": "甲'
    ).encode()
    body += b"\xff" + '乙"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n'.encode()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    result, pieces = await _collect(_stream_client(respond), _text_payload())

    assert pieces == ["甲�乙"]
    assert result["choices"][0]["message"]["content"] == "甲�乙"


async def test_stream_ending_mid_multibyte_character_is_incomplete() -> None:
    """串流在多位元組字元中間斷線：尾巴的半個字元不能拋解碼錯誤，
    沒有走到 ``finish_reason`` 就照串流中斷處理。"""
    body = _sse(_delta({"content": "甲"})) + "乙".encode()[:1]

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    with pytest.raises(VLLMProfileError, match="ended before the response was complete"):
        await _collect(_stream_client(respond), _text_payload())


async def test_stream_splits_lines_only_on_cr_lf_and_lf() -> None:
    def line(chunk: dict) -> str:
        return f"data: {json.dumps(chunk, ensure_ascii=False)}"

    body = (
        line(_delta({"content": "甲"}))
        + "\r\n\r\n"
        + line(_delta({"content": "乙"}, finish="stop"))
        + "\r"
        + "data: [DONE]\r"
    ).encode()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    result, pieces = await _collect(_stream_client(respond), _text_payload())

    assert pieces == ["甲", "乙"]
    assert result["choices"][0]["message"]["content"] == "甲乙"


async def test_stream_truncated_error_carries_the_usage() -> None:
    usage = {"prompt_tokens": 6000, "completion_tokens": 4096}

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse(
                _delta({"content": "寫滿"}, finish="length"),
                {"model": "served-model", "choices": [], "usage": usage},
                "data: [DONE]",
            ),
        )

    with pytest.raises(VLLMProfileError, match="truncated") as excinfo:
        await _collect(_stream_client(respond), _text_payload())
    assert excinfo.value.usage == usage


@pytest.mark.parametrize(
    ("chunks", "message"),
    [
        # 連線斷在一半：沒有 finish_reason 就不算寫完
        ([_delta({"content": "寫到一"})], "ended before the response was complete"),
        ([_delta({"content": "太長"}, finish="length")], "truncated"),
        ([{"error": {"message": "upstream exploded"}}], "reported an error"),
        (["data: {not json"], "not JSON"),
        ([_delta({"content": "   "}, finish="stop")], "non-empty assistant content"),
        (
            [
                {
                    "choices": [
                        {"index": 1, "delta": {"content": "x"}, "finish_reason": None}
                    ]
                }
            ],
            "exactly one response choice",
        ),
    ],
)
async def test_an_incomplete_or_broken_stream_is_an_error(
    chunks: list, message: str
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(*chunks))

    with pytest.raises(VLLMProfileError, match=message):
        await _collect(_stream_client(respond), _text_payload())


async def test_stream_http_errors_are_raised_before_any_text() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "busy"}})

    with pytest.raises(httpx.HTTPStatusError):
        await _collect(_stream_client(respond), _text_payload())


async def test_stream_context_overflow_retries_with_output_room() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 92000, "max_model_len": 96000})
        if len(requests) == 1:
            return httpx.Response(400, json=_context_error())
        return httpx.Response(
            200, content=_sse(_delta({"content": "ok"}, finish="stop"), "data: [DONE]")
        )

    payload = _text_payload(max_tokens=4096)
    result, pieces = await _collect(
        _stream_client(respond), payload, profile=VLLMRequestProfile.COMPLEX_AGENT
    )

    assert pieces == ["ok"]
    assert result["choices"][0]["message"]["content"] == "ok"
    assert [request.url.path for request in requests] == [
        "/v1/chat/completions",
        "/tokenize",
        "/v1/chat/completions",
    ]
    assert json.loads(requests[2].content) == {
        **payload,
        "max_tokens": 3968,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


async def test_stream_timeout_covers_the_whole_response() -> None:
    """httpx 的讀取逾時只管兩段資料之間；慢慢滴的串流也要有總時間上限。"""

    class Dripping(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse(_delta({"content": "慢"}))
            await asyncio.sleep(5)
            yield _sse(_delta({}, finish="stop"))

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Dripping())

    with pytest.raises(TimeoutError):
        await _collect(_stream_client(respond), _text_payload(), timeout=0.05)


async def test_stream_rejects_a_payload_that_asks_for_streaming_itself() -> None:
    """串流參數由 client 自己加；呼叫端照非串流的寫法給，兩條路才是同一份請求。"""
    with pytest.raises(VLLMProfileError, match="non-stream"):
        await _collect(
            _stream_client(lambda _request: httpx.Response(500)),
            {**_text_payload(), "stream": True},
        )


# ── 請求進來時模型能力還沒判斷：先等判斷，判斷結果跟組好的請求不符就不送 ──────


def _gateway(model: str, model_info: dict, seen: list) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/info"):
            return httpx.Response(
                200, json={"data": [{"model_name": model, "model_info": model_info}]}
            )
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    return httpx.MockTransport(respond)


@pytest.mark.parametrize(
    ("model_info", "sent"),
    [
        # 判斷為非思考路由：判斷前用非思考路由組好的請求照樣正確，等完就送
        ({"supports_none_reasoning_effort": True}, True),
        # 判斷為思考路由：請求是用猜的參數組的，這次不送，下一次照判斷結果送
        (
            {
                "supports_none_reasoning_effort": False,
                "supports_low_reasoning_effort": True,
            },
            False,
        ),
    ],
)
async def test_request_waits_for_resolution_and_never_sends_guessed_params(
    monkeypatch, model_info, sent
):
    from app.infrastructure.ai import model_capabilities

    seen: list = []
    transport = _gateway("fresh-model", model_info, seen)
    monkeypatch.setattr(model_capabilities, "_default_transport", transport)
    client = VLLMClient("http://gateway/v1", "")
    client._http_client = httpx.AsyncClient(transport=transport)
    payload = {**_text_payload(), "model": "fresh-model"}
    if sent:
        await client.create_chat_completion(
            payload, profile=VLLMRequestProfile.CONFIGURED_TEXT
        )
        assert seen[0]["reasoning_effort"] == "none"
    else:
        with pytest.raises(VLLMProfileError, match="resolved after this request"):
            await client.create_chat_completion(
                payload, profile=VLLMRequestProfile.CONFIGURED_TEXT
            )
        assert seen == []
        await client.create_chat_completion(
            payload, profile=VLLMRequestProfile.CONFIGURED_TEXT
        )
        assert seen[0]["reasoning_effort"] == "low"
    assert model_capabilities.get("fresh-model") is not None


async def test_custom_mode_never_sends_a_request_built_before_resolution(monkeypatch):
    from app.ai import system_config
    from app.infrastructure.ai import model_capabilities

    seen: list = []
    transport = _gateway("fresh-model", {"supports_none_reasoning_effort": True}, seen)
    monkeypatch.setattr(model_capabilities, "_default_transport", transport)
    monkeypatch.setattr(system_config.system_ai_config, "route_mode", "custom")
    client = VLLMClient("http://gateway/v1", "")
    client._http_client = httpx.AsyncClient(transport=transport)
    with pytest.raises(VLLMProfileError, match="resolved after this request"):
        await client.create_chat_completion(
            {**_text_payload(), "model": "fresh-model"},
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
    assert seen == []


async def test_feature_clients_follow_their_section_route(monkeypatch):
    """正式的功能 client：思考路由帶 low 與功能的推理預留，檢查器照 adherence_check。"""
    from app.infrastructure.ai.pve_log import client

    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"verdict":"allow","reason_code":"none"}'
                        },
                    }
                ]
            },
        )

    monkeypatch.setattr(
        client,
        "_http_client",
        httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        await client.create_chat_completion(
            {**_text_payload(max_tokens=100), "model": "BIRC-LLM"},
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
        await client.create_chat_completion(
            {**_text_payload(max_tokens=100), "model": "gemma4-26b-a4b-it"},
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
    finally:
        await client.aclose()
    assert seen[0]["reasoning_effort"] == "low"
    assert seen[0]["max_tokens"] == 100 + 8192
    assert seen[1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen[1]["max_tokens"] == 100


async def test_custom_reasoning_reaches_the_wire_in_the_verified_form(monkeypatch):
    """custom 的 thinking／推理預留會送出去；寫法與 drop_params 仍照能力判斷結果。"""
    from app.ai import system_config
    from app.ai.pve_log import config as pve_config
    from app.infrastructure.ai import model_capabilities
    from app.infrastructure.ai.model_capabilities import ModelCapabilities
    from app.infrastructure.ai.pve_log import client

    custom = system_config.SystemAIConfig.model_validate(
        {
            "route_mode": "custom",
            "pve_log": {
                "vllm_custom": {"thinking": "medium", "reasoning_reserve_tokens": 512}
            },
        }
    )
    monkeypatch.setattr(pve_config, "system_ai_config", custom)
    model_capabilities.install(
        "template-model",
        ModelCapabilities(
            route="non_thinking",
            wire={
                "reasoning_effort": "none",
                "chat_template_kwargs": {"enable_thinking": False},
            },
            drop_params=("top_k",),
        ),
    )
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]},
        )

    monkeypatch.setattr(
        client,
        "_http_client",
        httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        await client.create_chat_completion(
            {**_text_payload(max_tokens=100), "model": "template-model", "top_k": 40},
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
        )
    finally:
        await client.aclose()
    (wire,) = seen
    assert wire["reasoning_effort"] == "medium"
    assert wire["chat_template_kwargs"] == {"enable_thinking": True}
    assert wire["max_tokens"] == 100 + 512
    assert "top_k" not in wire
