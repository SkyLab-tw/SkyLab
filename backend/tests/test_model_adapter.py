"""轉譯層：推理參數照模型能力判斷結果送，預算與業務欄位不動。"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.infrastructure.ai import model_adapter as adapter
from app.infrastructure.ai import model_capabilities
from app.infrastructure.ai.model_capabilities import OFF_WIRE, ModelCapabilities

# 四種判斷結果：思考路由（頂層 effort／template effort）、非思考路由（雙慣例／單一開關）
THINKING = "nemochonk"
TEMPLATE = "template-effort"
HYBRID = "qwen4"
SWITCH = "gemma4"
PLAIN = "no-reasoning"
_CAPABILITIES = {
    THINKING: ModelCapabilities(route="thinking", wire={"reasoning_effort": "low"}),
    TEMPLATE: ModelCapabilities(
        route="thinking",
        wire={
            "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "low"}
        },
    ),
    HYBRID: ModelCapabilities(route="non_thinking", wire=OFF_WIRE),
    SWITCH: ModelCapabilities(
        route="non_thinking", wire={"chat_template_kwargs": {"enable_thinking": False}}
    ),
    PLAIN: ModelCapabilities(route="non_thinking", wire={}),
}


@pytest.fixture(autouse=True)
def _resolved():
    for model, capabilities in _CAPABILITIES.items():
        model_capabilities.install(model, capabilities)


def _payload(model: str = THINKING) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 128,
        "temperature": 0.2,
        "top_p": 0.95,
        "top_k": 64,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False, "custom": "keep"},
    }


def _reasoning(wire: dict[str, Any]) -> dict[str, Any]:
    return {
        key: wire[key]
        for key in ("reasoning_effort", "chat_template_kwargs")
        if key in wire
    }


_ROUTE_WIRE = {
    THINKING: {"reasoning_effort": "low", "chat_template_kwargs": {"custom": "keep"}},
    TEMPLATE: {
        "chat_template_kwargs": {
            "custom": "keep",
            "enable_thinking": True,
            "reasoning_effort": "low",
        }
    },
    HYBRID: {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"custom": "keep", "enable_thinking": False},
    },
    SWITCH: {"chat_template_kwargs": {"custom": "keep", "enable_thinking": False}},
    PLAIN: {"chat_template_kwargs": {"custom": "keep"}},
}


@pytest.mark.parametrize("model", list(_CAPABILITIES))
@pytest.mark.parametrize(
    "legacy_effort", ["none", "off", "low", "medium", "high", "xhigh"]
)
@pytest.mark.parametrize("legacy_bool", [False, True])
def test_route_owns_thinking_and_preserves_other_fields(
    model: str, legacy_effort: str, legacy_bool: bool
) -> None:
    payload = _payload(model)
    payload["reasoning_effort"] = legacy_effort
    payload["chat_template_kwargs"].update(
        enable_thinking=legacy_bool, reasoning_effort=legacy_effort
    )
    original = copy.deepcopy(payload)
    wire = adapter.adapt_chat_request(payload)
    assert _reasoning(wire) == _ROUTE_WIRE[model]
    for key in payload.keys() - {"reasoning_effort", "chat_template_kwargs"}:
        assert wire[key] == payload[key]
    assert payload == original
    assert adapter.adapt_chat_request(wire) == wire


def test_route_reasoning_without_any_legacy_field() -> None:
    for model in _CAPABILITIES:
        payload = _payload(model)
        payload.pop("chat_template_kwargs")
        expected = copy.deepcopy(_ROUTE_WIRE[model])
        template = expected.get("chat_template_kwargs", {})
        template.pop("custom", None)
        if not template:
            expected.pop("chat_template_kwargs", None)
        assert _reasoning(adapter.adapt_chat_request(payload)) == expected


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_explicit_level_follows_the_verified_form(level: str) -> None:
    assert _reasoning(
        adapter.adapt_chat_request(_payload(THINKING), thinking=level)
    ) == {
        "reasoning_effort": level,
        "chat_template_kwargs": {"custom": "keep"},
    }
    assert _reasoning(
        adapter.adapt_chat_request(_payload(TEMPLATE), thinking=level)
    ) == {
        "chat_template_kwargs": {
            "custom": "keep",
            "enable_thinking": True,
            "reasoning_effort": level,
        }
    }
    # 非思考路由的混合模型：同一組寫法改成「開」
    assert _reasoning(adapter.adapt_chat_request(_payload(HYBRID), thinking=level)) == {
        "reasoning_effort": level,
        "chat_template_kwargs": {"custom": "keep", "enable_thinking": True},
    }
    # 只有開關的模型沒有強度，任何強度都等於「開」
    assert _reasoning(adapter.adapt_chat_request(_payload(SWITCH), thinking=level)) == {
        "chat_template_kwargs": {"custom": "keep", "enable_thinking": True}
    }
    # 沒有推理的模型什麼都不送
    assert _reasoning(adapter.adapt_chat_request(_payload(PLAIN), thinking=level)) == {
        "chat_template_kwargs": {"custom": "keep"}
    }


@pytest.mark.parametrize("model", [THINKING, TEMPLATE])
def test_thinking_route_refuses_to_disable_reasoning(model: str) -> None:
    """關不掉推理的模型，要求關閉卻默默改成最低強度就是 silent fallback；直接拒絕。"""
    with pytest.raises(adapter.ModelAdapterError, match="cannot disable reasoning"):
        adapter.adapt_chat_request(_payload(model), thinking="none")


def test_explicit_level_still_ignores_legacy_payload_fields() -> None:
    payload = _payload(THINKING)
    payload["reasoning_effort"] = "high"
    wire = adapter.adapt_chat_request(payload, thinking="medium")
    assert wire["reasoning_effort"] == "medium"


def test_unknown_thinking_level_is_rejected() -> None:
    with pytest.raises(adapter.ModelAdapterError, match="Invalid thinking level"):
        adapter.adapt_chat_request(_payload(), thinking="xhigh")  # type: ignore[arg-type]


def test_unresolved_model_is_rejected_without_guessing() -> None:
    with pytest.raises(adapter.ModelAdapterError, match="not resolved"):
        adapter.adapt_chat_request(_payload("never-resolved"))


# ── 推理預留與 drop_params ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("model", "thinking", "reserved"),
    [
        (THINKING, None, True),
        (THINKING, "high", True),
        (HYBRID, None, False),
        (HYBRID, "low", True),
        (SWITCH, "none", False),
        (PLAIN, "low", False),
    ],
)
def test_reasoning_reserve_is_added_only_while_the_model_reasons(
    model, thinking, reserved
) -> None:
    wire = adapter.adapt_chat_request(
        _payload(model), thinking=thinking, reasoning_reserve_tokens=2048
    )
    assert wire["max_tokens"] == 128 + (2048 if reserved else 0)


def test_no_reserve_by_default() -> None:
    assert adapter.adapt_chat_request(_payload(THINKING))["max_tokens"] == 128


def test_drop_params_are_removed_and_the_input_is_untouched() -> None:
    model_capabilities.install(
        "claude",
        ModelCapabilities(
            route="thinking",
            wire={"reasoning_effort": "low"},
            drop_params=("temperature", "top_k"),
        ),
    )
    payload = _payload("claude")
    original = copy.deepcopy(payload)
    wire = adapter.adapt_chat_request(payload)
    assert "temperature" not in wire and "top_k" not in wire
    assert wire["top_p"] == 0.95
    assert payload == original


# ── tools／json 支援 ─────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["auto", "none", "required", "named"])
@pytest.mark.parametrize("model", [THINKING, HYBRID, SWITCH])
def test_tool_modes_preserve_native_objects(mode: str, model: str) -> None:
    payload = _payload(model)
    payload.pop("response_format")
    payload["tools"] = [{"type": "function", "function": {"name": "get_nodes"}}]
    payload["tool_choice"] = (
        {"type": "function", "function": {"name": "get_nodes"}}
        if mode == "named"
        else mode
    )
    wire = adapter.adapt_chat_request(payload)
    assert wire["tools"] == payload["tools"]
    assert wire["tool_choice"] == payload["tool_choice"]


def test_unsupported_capabilities_reject_without_downgrading() -> None:
    model_capabilities.install(
        "bare",
        ModelCapabilities(
            route="non_thinking",
            wire={},
            supports_tools=False,
            supports_json_schema=False,
        ),
    )
    payload = _payload("bare")
    with pytest.raises(adapter.ModelAdapterError, match="response_format"):
        adapter.adapt_chat_request(payload)
    payload.pop("response_format")
    assert "tools" not in adapter.adapt_chat_request(payload)
    payload["tools"] = [{"type": "function", "function": {"name": "get_nodes"}}]
    payload["tool_choice"] = "auto"
    with pytest.raises(adapter.ModelAdapterError, match="native tool calls"):
        adapter.adapt_chat_request(payload)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"model": ""}, "non-empty model"),
        ({"chat_template_kwargs": []}, "must be an object"),
        ({"chat_template_kwargs": {"enable_thinking": "yes"}}, "boolean"),
        ({"reasoning_effort": "max"}, "legacy reasoning_effort"),
        ({"chat_template_kwargs": {"reasoning_effort": 3}}, "legacy reasoning_effort"),
        ({"response_format": {"type": "text"}}, "response_format"),
        ({"response_format": "json"}, "response_format"),
        (
            {
                "response_format": None,
                "tools": [{"type": "function", "function": {"name": "x"}}],
                "tool_choice": "sometimes",
            },
            "tool_choice",
        ),
    ],
)
def test_bad_requests_fail_locally(change, message) -> None:
    payload = {**_payload(), **change}
    with pytest.raises(adapter.ModelAdapterError, match=message):
        adapter.adapt_chat_request(payload)


def test_load_model_profiles_lists_the_resolved_models() -> None:
    assert set(adapter.load_model_profiles().models) == set(_CAPABILITIES)


def test_request_cap_limits_output_budget_plus_reasoning_reserve() -> None:
    payload = {**_payload(THINKING), "max_tokens": 16000}
    capped = adapter.adapt_chat_request(
        payload, reasoning_reserve_tokens=8192, max_request_tokens=20000
    )
    assert capped["max_tokens"] == 20000
    under = adapter.adapt_chat_request(
        _payload(THINKING), reasoning_reserve_tokens=8192, max_request_tokens=20000
    )
    assert under["max_tokens"] == 128 + 8192
