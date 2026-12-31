"""Coverage for app.infrastructure.ai vllm_client validators and litellm_runtime."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.infrastructure.ai import litellm_runtime
from app.infrastructure.ai.vllm_client import (
    VLLMProfileError,
    VLLMRequestProfile,
    _validate_request,
    _validate_response,
)

_TEXT = VLLMRequestProfile.CONFIGURED_TEXT
_AGENT = VLLMRequestProfile.COMPLEX_AGENT
_OBJECT = VLLMRequestProfile.STRUCTURED_OBJECT

_TOOL = {"type": "function", "function": {"name": "lookup", "parameters": {}}}


def _payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
    }
    data.update(overrides)
    return data


def _agent_payload(**overrides: Any) -> dict[str, Any]:
    return _payload(tools=[_TOOL], tool_choice="auto", **overrides)


# ---------------------------------------------------------------- request


@pytest.mark.parametrize(
    ("payload", "profile", "match"),
    [
        (_payload(), "configured_text", "valid VLLMRequestProfile"),
        (_payload(model="  "), _TEXT, "requires a model"),
        (_payload(messages=[]), _TEXT, "requires messages"),
        (_payload(tools=[_TOOL]), _TEXT, "does not allow tools"),
        (_payload(tool_choice="auto"), _TEXT, "does not allow tools"),
        (_payload(tools=[]), _AGENT, "non-empty tools list"),
        (_payload(tools="x"), _AGENT, "non-empty tools list"),
        (_payload(tools=["bad"]), _AGENT, "invalid tool definition"),
        (
            _payload(tools=[{"type": "function", "function": {"name": " "}}]),
            _AGENT,
            "invalid tool definition",
        ),
        (_payload(tools=[_TOOL]), _AGENT, "requires tool_choice"),
        (
            _payload(tools=[_TOOL], tool_choice="sometimes"),
            _AGENT,
            "invalid tool_choice",
        ),
        (
            _payload(tools=[_TOOL], tool_choice={"type": "other"}),
            _AGENT,
            "invalid tool_choice",
        ),
        (
            _payload(
                tools=[_TOOL],
                tool_choice={"type": "function", "function": {"name": ""}},
            ),
            _AGENT,
            "invalid tool_choice",
        ),
        (
            _agent_payload(response_format={"type": "json_object"}),
            _AGENT,
            "cannot combine tools",
        ),
        (_payload(), _OBJECT, "requires response_format=json_object"),
        (
            _payload(response_format={"type": "json_schema"}),
            _OBJECT,
            "requires response_format=json_object",
        ),
        (
            _payload(response_format={"type": "json_object"}),
            _TEXT,
            "does not allow response_format",
        ),
    ],
)
def test_validate_request_rejects(
    payload: dict[str, Any], profile: Any, match: str
) -> None:
    with pytest.raises(VLLMProfileError, match=match):
        _validate_request(payload, profile)


# ---------------------------------------------------------------- response


def _response(message: Any, **choice: Any) -> dict[str, Any]:
    return {"choices": [{"message": message, **choice}]}


@pytest.mark.parametrize(
    ("response", "profile", "match"),
    [
        ("not-a-dict", _TEXT, "non-object response"),
        ({"choices": []}, _TEXT, "exactly one response choice"),
        ({"choices": ["x"]}, _TEXT, "invalid response choice"),
        (_response("x"), _TEXT, "invalid assistant message"),
        (_response({"tool_calls": "abc"}), _AGENT, "invalid tool_calls envelope"),
        (_response({"tool_calls": ["x"]}), _AGENT, "invalid native tool call"),
        (
            _response({"tool_calls": [{"function": {"name": " "}}]}),
            _AGENT,
            "invalid native tool call",
        ),
        (
            _response(
                {"tool_calls": [{"function": {"name": "f", "arguments": "{bad"}}]}
            ),
            _AGENT,
            "invalid tool arguments",
        ),
        (
            _response(
                {"tool_calls": [{"function": {"name": "f", "arguments": "[1]"}}]}
            ),
            _AGENT,
            "object tool arguments",
        ),
        (
            _response({"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}),
            _TEXT,
            "forbidden tool calls",
        ),
        (_response({"content": "  "}), _TEXT, "non-empty assistant content"),
        (_response({"content": "not json"}), _OBJECT, "invalid JSON content"),
        (_response({"content": "[1, 2]"}), _OBJECT, "JSON object response"),
    ],
)
def test_validate_response_rejects(response: Any, profile: Any, match: str) -> None:
    with pytest.raises(VLLMProfileError, match=match):
        _validate_response(response, profile)


# ---------------------------------------------------------------- litellm_runtime


def test_short_error_timeout() -> None:
    assert litellm_runtime._short_error(TimeoutError("x")) == "timeout"
    # httpx 的逾時不是內建 TimeoutError 的子類別，正式流程只會遇到這些
    for exc in (
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.PoolTimeout("timed out"),
    ):
        assert litellm_runtime._short_error(exc) == "timeout"
    assert litellm_runtime._short_error(ValueError("boom")) == "ValueError: boom"


# ---------------------------------------------------------------- usage 保留


_USAGE = {"prompt_tokens": 6000, "completion_tokens": 4096, "total_tokens": 10096}


def _response_with_usage(message: Any, **choice: Any) -> dict[str, Any]:
    return {**_response(message, **choice), "usage": dict(_USAGE)}


@pytest.mark.parametrize(
    ("response", "profile", "match"),
    [
        (
            _response_with_usage({"content": "x"}, finish_reason="length"),
            _TEXT,
            "truncated",
        ),
        (_response_with_usage({"content": "not json"}), _OBJECT, "invalid JSON"),
        (
            _response_with_usage({"content": "[1, 2]"}),
            _OBJECT,
            "JSON object response",
        ),
        (
            _response_with_usage(
                {"tool_calls": [{"function": {"name": "f", "arguments": "{bad"}}]}
            ),
            _AGENT,
            "invalid tool arguments",
        ),
        (
            _response_with_usage(
                {"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}
            ),
            _TEXT,
            "forbidden tool calls",
        ),
        (_response_with_usage({"content": "  "}), _TEXT, "non-empty assistant content"),
    ],
)
def test_validate_response_failures_keep_the_response_usage(
    response: Any, profile: Any, match: str
) -> None:
    with pytest.raises(VLLMProfileError, match=match) as excinfo:
        _validate_response(response, profile)
    assert excinfo.value.usage == _USAGE


def test_validate_response_empty_content_keeps_usage_and_copies_it() -> None:
    from app.infrastructure.ai.vllm_client import VLLMEmptyContentError

    response = _response_with_usage({"content": None})
    with pytest.raises(VLLMEmptyContentError) as excinfo:
        _validate_response(response, _TEXT)
    assert excinfo.value.usage == _USAGE
    response["usage"]["prompt_tokens"] = 0
    assert excinfo.value.usage["prompt_tokens"] == 6000


def test_profile_error_without_a_response_has_empty_usage() -> None:
    assert VLLMProfileError("boom").usage == {}
    assert VLLMProfileError("boom", usage="not-a-dict").usage == {}


def test_validate_response_length_raises_distinguishable_truncated_error() -> None:
    from app.infrastructure.ai.vllm_client import VLLMTruncatedError

    response = _response_with_usage({"content": "partial"}, finish_reason="length")
    with pytest.raises(VLLMTruncatedError) as excinfo:
        _validate_response(response, _TEXT)
    assert isinstance(excinfo.value, VLLMProfileError)
    assert excinfo.value.usage == _USAGE
