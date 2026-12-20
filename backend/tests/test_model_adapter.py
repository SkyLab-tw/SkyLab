from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.infrastructure.ai import model_adapter as adapter

GPT = "gpt-oss-120B"
GEMMA = "gemma4-26b-a4b-it"
QWEN = "Qwen/Qwen3.8-27B"


@pytest.fixture(autouse=True)
def _clear_config_cache():
    adapter.load_model_profiles.cache_clear()
    yield
    adapter.load_model_profiles.cache_clear()


def _payload(model: str = GPT) -> dict[str, Any]:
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


def _config_file(monkeypatch, tmp_path: Path, config: dict) -> Path:
    path = tmp_path / "llm-model-profiles.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(adapter, "CONFIG_FILE", path)
    adapter.load_model_profiles.cache_clear()
    return path


def _config() -> dict:
    return adapter.load_model_profiles().model_dump()


@pytest.mark.parametrize("model", [GPT, GEMMA, QWEN])
@pytest.mark.parametrize("legacy_effort", ["none", "off", "low", "medium", "high"])
@pytest.mark.parametrize("legacy_bool", [False, True])
def test_model_contract_owns_thinking_and_preserves_other_fields(
    model: str, legacy_effort: str, legacy_bool: bool
) -> None:
    payload = _payload(model)
    payload["reasoning_effort"] = legacy_effort
    payload["chat_template_kwargs"].update(
        enable_thinking=legacy_bool, reasoning_effort=legacy_effort
    )
    original = copy.deepcopy(payload)
    wire = adapter.adapt_chat_request(payload)
    if model == GPT:
        assert wire["reasoning_effort"] == "low"
        assert wire["chat_template_kwargs"] == {"custom": "keep"}
    elif model == QWEN:
        assert "reasoning_effort" not in wire
        assert wire["chat_template_kwargs"] == {
            "custom": "keep",
            "enable_thinking": True,
            "reasoning_effort": "low",
        }
    else:
        assert "reasoning_effort" not in wire
        assert wire["chat_template_kwargs"] == {
            "custom": "keep",
            "enable_thinking": False,
        }
    for key in payload.keys() - {"reasoning_effort", "chat_template_kwargs"}:
        assert wire[key] == payload[key]
    assert payload == original
    assert adapter.adapt_chat_request(wire) == wire


def test_yaml_supplies_thinking_without_any_legacy_field() -> None:
    for model in (GPT, GEMMA, QWEN):
        payload = _payload(model)
        payload.pop("chat_template_kwargs")
        wire = adapter.adapt_chat_request(payload)
        if model == GPT:
            assert wire["reasoning_effort"] == "low"
            assert "chat_template_kwargs" not in wire
        elif model == QWEN:
            assert wire["chat_template_kwargs"] == {
                "enable_thinking": True,
                "reasoning_effort": "low",
            }
        else:
            assert wire["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.parametrize("legacy_bool", [False, True])
def test_qwen_overrides_xhigh_and_preserves_other_template_settings(legacy_bool):
    payload = _payload(QWEN)
    payload["reasoning_effort"] = "xhigh"
    payload["chat_template_kwargs"].update(
        enable_thinking=legacy_bool, reasoning_effort="xhigh", preserve_thinking=False
    )
    original = copy.deepcopy(payload)
    wire = adapter.adapt_chat_request(payload)
    assert "reasoning_effort" not in wire
    assert wire["chat_template_kwargs"] == {
        "enable_thinking": True,
        "reasoning_effort": "low",
        "preserve_thinking": False,
        "custom": "keep",
    }
    assert payload == original
    assert adapter.adapt_chat_request(wire) == wire


def test_birc_llm_reasons_at_low_with_a_reasoning_reserve() -> None:
    profile = adapter.load_model_profiles().models["BIRC-LLM"]
    assert (profile.thinking, profile.thinking_parameter) == ("low", "reasoning_effort")
    assert profile.reasoning_reserve_tokens == 2048
    payload = _payload("BIRC-LLM")
    original = copy.deepcopy(payload)
    wire = adapter.adapt_chat_request(payload)
    assert payload == original
    assert wire["reasoning_effort"] == "low"
    # 推理也算在 max_tokens 裡：功能給的輸出預算之外再加上預留
    assert wire["max_tokens"] == 128 + 2048
    assert wire["chat_template_kwargs"] == {"custom": "keep"}
    tools = _payload("BIRC-LLM")
    tools.update(tools=[{"type": "function"}], tool_choice="auto")
    assert adapter.adapt_chat_request(tools)["tool_choice"] == "auto"


def test_qwen_template_effort_requires_low(monkeypatch, tmp_path):
    config = _config()
    config["models"][QWEN]["thinking"] = "none"
    _config_file(monkeypatch, tmp_path, config)
    with pytest.raises(adapter.ModelAdapterError, match="requires thinking='low'"):
        adapter.load_model_profiles()


@pytest.mark.parametrize(
    "mutation",
    [
        {"model": "unknown-model"},
        {"model": " gpt-oss-120B"},
        {"model": None},
        {"chat_template_kwargs": []},
        {"chat_template_kwargs": {"enable_thinking": "false"}},
        {"reasoning_effort": {}},
        {"reasoning_effort": "xhigh"},
        {"chat_template_kwargs": {"reasoning_effort": None}},
    ],
)
def test_bad_requests_fail_locally(mutation: dict) -> None:
    with pytest.raises(adapter.ModelAdapterError):
        adapter.adapt_chat_request({**_payload(), **mutation})


def test_config_is_cached_and_independent_of_cwd(monkeypatch, tmp_path) -> None:
    original = adapter.load_model_profiles()
    monkeypatch.chdir(tmp_path)
    assert adapter.load_model_profiles() is original
    adapter.load_model_profiles.cache_clear()
    assert adapter.load_model_profiles() == original
    path = _config_file(monkeypatch, tmp_path, original.model_dump())
    cached = adapter.load_model_profiles()
    path.write_text("invalid: true", encoding="utf-8")
    assert adapter.load_model_profiles() is cached
    adapter.load_model_profiles.cache_clear()
    with pytest.raises(adapter.ModelAdapterError):
        adapter.load_model_profiles()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("thinking", None),
        ("thinking", False),
        ("thinking", "high"),
        ("thinking_parameter", "arbitrary.field"),
        ("native_tool_calls", "true"),
        ("native_tool_calls", False),
        ("response_formats", ["text"]),
        ("tool_choice_modes", ["guess"]),
        ("tool_choice_modes", ["auto", "auto"]),
        ("max_tokens", 1024),
    ],
)
def test_invalid_profile_configuration_is_rejected(monkeypatch, tmp_path, field, value):
    config = _config()
    config["models"][GPT][field] = value
    _config_file(monkeypatch, tmp_path, config)
    with pytest.raises(adapter.ModelAdapterError):
        adapter.load_model_profiles()


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"schema_version": True, "models": {}},
        {"schema_version": 2, "models": {}},
        {"schema_version": 1, "models": {}},
        {"schema_version": 1, "models": {" ": {}}},
    ],
)
def test_invalid_config_root_is_rejected(monkeypatch, tmp_path, config):
    _config_file(monkeypatch, tmp_path, config)
    with pytest.raises(adapter.ModelAdapterError):
        adapter.load_model_profiles()


@pytest.mark.parametrize(
    "contents",
    [
        "schema_version: 1\nschema_version: 1\nmodels: {}",
        "schema_version: 1\nmodels:\n  off: {}",
        "models: [",
        "!!python/object:os.system {}",
        "? [a, b]\n: value",
    ],
)
def test_bad_yaml_is_rejected(monkeypatch, tmp_path, contents):
    path = _config_file(monkeypatch, tmp_path, {})
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(adapter.ModelAdapterError):
        adapter.load_model_profiles()


def test_missing_file_fails_with_the_config_path(monkeypatch, tmp_path):
    monkeypatch.setattr(adapter, "CONFIG_FILE", tmp_path / "missing.yaml")
    with pytest.raises(adapter.ModelAdapterError, match="missing.yaml"):
        adapter.load_model_profiles()


def test_template_low_is_owned_by_yaml(monkeypatch, tmp_path):
    config = _config()
    config["models"][GEMMA]["thinking"] = "low"
    _config_file(monkeypatch, tmp_path, config)
    assert (
        adapter.adapt_chat_request(_payload(GEMMA))["chat_template_kwargs"][
            "enable_thinking"
        ]
        is True
    )
    assert adapter.adapt_chat_request(_payload(GPT))["reasoning_effort"] == "low"


@pytest.mark.parametrize("mode", ["auto", "none", "required", "named"])
@pytest.mark.parametrize("model", [GPT, GEMMA, QWEN])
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


def test_declared_capabilities_reject_without_downgrading(monkeypatch, tmp_path):
    config = _config()
    config["models"][GPT].update(
        response_formats=[], native_tool_calls=False, tool_choice_modes=[]
    )
    _config_file(monkeypatch, tmp_path, config)
    payload = _payload()
    with pytest.raises(adapter.ModelAdapterError, match="response_format"):
        adapter.adapt_chat_request(payload)
    payload.pop("response_format")
    assert "tools" not in adapter.adapt_chat_request(payload)
    payload["tools"] = [{"type": "function", "function": {"name": "get_nodes"}}]
    payload["tool_choice"] = "auto"
    with pytest.raises(adapter.ModelAdapterError, match="native tool calls"):
        adapter.adapt_chat_request(payload)


def test_disallowed_tool_mode_is_rejected(monkeypatch, tmp_path):
    config = _config()
    config["models"][GPT]["tool_choice_modes"] = ["auto"]
    _config_file(monkeypatch, tmp_path, config)
    payload = _payload()
    payload.pop("response_format")
    payload.update(
        tools=[{"type": "function", "function": {"name": "get_nodes"}}],
        tool_choice="required",
    )
    with pytest.raises(adapter.ModelAdapterError, match="tool_choice"):
        adapter.adapt_chat_request(payload)


# ── 單次請求指定的 thinking 等級 ─────────────────────────────────────────

GATEWAY = "BIRC-LLM"


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_explicit_thinking_level_overrides_the_model_default(level: str) -> None:
    # 頂層 reasoning_effort 的模型：照要求的強度送
    for model in (GPT, GATEWAY):
        wire = adapter.adapt_chat_request(_payload(model), thinking=level)
        assert wire["reasoning_effort"] == level
        assert wire["chat_template_kwargs"] == {"custom": "keep"}

    qwen = adapter.adapt_chat_request(_payload(QWEN), thinking=level)
    assert "reasoning_effort" not in qwen
    assert qwen["chat_template_kwargs"] == {
        "custom": "keep",
        "enable_thinking": True,
        "reasoning_effort": level,
    }

    # 只有開／關的模型沒有強度可調，任何強度都等於「開」。
    gemma = adapter.adapt_chat_request(_payload(GEMMA), thinking=level)
    assert "reasoning_effort" not in gemma
    assert gemma["chat_template_kwargs"] == {"custom": "keep", "enable_thinking": True}


def test_explicit_none_turns_thinking_off_where_the_model_has_a_switch() -> None:
    gemma = adapter.adapt_chat_request(_payload(GEMMA), thinking="none")
    assert gemma["chat_template_kwargs"] == {"custom": "keep", "enable_thinking": False}

    qwen = adapter.adapt_chat_request(_payload(QWEN), thinking="none")
    assert qwen["chat_template_kwargs"] == {"custom": "keep", "enable_thinking": False}


def test_effort_only_models_refuse_to_disable_reasoning() -> None:
    """要求關閉卻默默改成最低強度就是 silent fallback；直接拒絕。"""
    with pytest.raises(adapter.ModelAdapterError, match="cannot disable reasoning"):
        adapter.adapt_chat_request(_payload(GPT), thinking="none")


def test_birc_llm_refuses_to_disable_reasoning() -> None:
    """NemoChonk 只有 low／high／max，沒有關閉；要求關閉直接拒絕。"""
    with pytest.raises(adapter.ModelAdapterError, match="cannot disable reasoning"):
        adapter.adapt_chat_request(_payload(GATEWAY), thinking="none")


def test_explicit_level_still_ignores_legacy_payload_fields() -> None:
    payload = _payload(GPT)
    payload["reasoning_effort"] = "high"
    wire = adapter.adapt_chat_request(payload, thinking="medium")
    assert wire["reasoning_effort"] == "medium"


def test_unknown_thinking_level_is_rejected() -> None:
    with pytest.raises(adapter.ModelAdapterError, match="Invalid thinking level"):
        adapter.adapt_chat_request(_payload(GPT), thinking="xhigh")  # type: ignore[arg-type]


def test_check_thinking_is_declared_per_model() -> None:
    # 只有設定檔明講的模型才覆寫遵循檢查的 thinking；目前登錄的模型都沿用全模型預設
    for model in (GPT, GEMMA, QWEN, GATEWAY, "not-registered"):
        assert adapter.check_thinking_override(model) is None


def test_declaring_check_thinking_none_lets_a_top_level_effort_model_switch_off(
    monkeypatch, tmp_path
):
    """能不能送 "none" 由設定檔宣告：沒宣告的拒絕，宣告了就照送。"""
    config = _config()
    _config_file(monkeypatch, tmp_path, config)
    with pytest.raises(adapter.ModelAdapterError, match="cannot disable reasoning"):
        adapter.adapt_chat_request(_payload(GPT), thinking="none")

    config["models"][GPT]["check_thinking"] = "none"
    _config_file(monkeypatch, tmp_path, config)
    assert adapter.check_thinking_override(GPT) == "none"
    wire = adapter.adapt_chat_request(_payload(GPT), thinking="none")
    assert wire["reasoning_effort"] == "none"


def test_reasoning_reserve_is_added_only_while_reasoning(monkeypatch, tmp_path) -> None:
    """預留只在推理開著時加；關掉推理、沒設預留或 max_tokens 不是整數都照原樣送。"""
    config = _config()
    config["models"][GATEWAY]["check_thinking"] = "none"
    _config_file(monkeypatch, tmp_path, config)
    assert adapter.adapt_chat_request(_payload(GATEWAY), thinking="none")["max_tokens"] == 128
    assert adapter.adapt_chat_request(_payload(GATEWAY), thinking="high")["max_tokens"] == 2176
    assert adapter.adapt_chat_request(_payload(GPT))["max_tokens"] == 128
    no_budget = _payload(GATEWAY)
    del no_budget["max_tokens"]
    assert "max_tokens" not in adapter.adapt_chat_request(no_budget)


@pytest.mark.parametrize("reserve", [-1, 8193, "2048"])
def test_reasoning_reserve_must_be_a_bounded_int(monkeypatch, tmp_path, reserve) -> None:
    config = _config()
    config["models"][GATEWAY]["reasoning_reserve_tokens"] = reserve
    _config_file(monkeypatch, tmp_path, config)
    with pytest.raises(adapter.ModelAdapterError):
        adapter.load_model_profiles()
