"""模型參數統一前後的快照比對（計劃：模型參數統一與思考模式配置）。

``BASELINE`` 是改動前（``68452cff``）實際送出的內容：各功能的有效 vLLM 參數、
轉譯層送上線的 payload、回答檢查器送出的 payload 與逾時。比對一律用正式的
client 物件與 ``httpx.MockTransport``，看到的就是真正會送出的 JSON。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.ai.adherence_check import check_adherence
from app.ai.role_contracts import OutputMode, RoleContract
from app.ai.system_config import system_ai_config
from app.infrastructure.ai import VLLMRequestProfile, model_adapter

BIRC = "BIRC-LLM"
QWEN4 = "qwen4-35b-a3b"
FEATURES = ("template_recommendation", "pve_log", "teacher_judge")
_SETTING_KEYS = (
    "timeout",
    "temperature",
    "chat_temperature",
    "top_p",
    "top_k",
    "min_p",
    "max_tokens",
    "chat_max_tokens",
    "presence_penalty",
    "repetition_penalty",
)

_FEATURE_SETTINGS = {
    "template_recommendation": {
        "timeout": 120,
        "temperature": 0.2,
        "chat_temperature": 0.4,
        "top_p": 1.0,
        "top_k": 40,
        "min_p": 0.0,
        "max_tokens": 768,
        "chat_max_tokens": 2048,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
    "pve_log": {
        "timeout": 120,
        "temperature": 0.1,
        "chat_temperature": 0.1,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "max_tokens": 4096,
        "chat_max_tokens": 4096,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
    "teacher_judge": {
        "timeout": 120,
        "temperature": 0.2,
        "chat_temperature": 0.2,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "max_tokens": 8192,
        "chat_max_tokens": 4096,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
}


def _feature_wire(feature: str, reasoning: dict[str, Any], reserve: int) -> dict:
    values = _FEATURE_SETTINGS[feature]
    return {
        "model": None,  # 由 _with_model 填入
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": values["temperature"],
        "top_p": values["top_p"],
        "top_k": values["top_k"],
        "min_p": values["min_p"],
        "presence_penalty": values["presence_penalty"],
        "repetition_penalty": values["repetition_penalty"],
        "max_tokens": values["max_tokens"] + reserve,
        "stream": False,
        **reasoning,
    }


_BIRC_LOW = {"reasoning_effort": "low"}
_QWEN4_OFF = {"chat_template_kwargs": {"enable_thinking": False}}
_QWEN4_ON = {"chat_template_kwargs": {"enable_thinking": True}}

_CHECKER_THINKING = {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005}

# 改動前的快照。BIRC-LLM 與 qwen4 讀到的功能參數相同（還沒有路由）；qwen4 不在
# 舊的 llm-model-profiles.yaml 裡，基準用混合模型「非思考」的契約（enable_thinking）。
BASELINE: dict[str, Any] = {
    "features": dict.fromkeys((BIRC, QWEN4), _FEATURE_SETTINGS),
    "wire": {
        BIRC: {
            **{
                feature: {
                    "body": _feature_wire(feature, _BIRC_LOW, 2048),
                    "timeout": 120,
                }
                for feature in FEATURES
            },
            "assistant": {"reasoning": _BIRC_LOW, "max_tokens": 4096 + 2048},
            "checker": {
                "sampling": _CHECKER_THINKING,
                "reasoning": _BIRC_LOW,
                "max_tokens": 128 + 2048,
                "timeout": 40.0,
            },
        },
        QWEN4: {
            **{
                feature: {"body": _feature_wire(feature, _QWEN4_OFF, 0), "timeout": 120}
                for feature in FEATURES
            },
            "assistant": {"reasoning": _QWEN4_ON, "max_tokens": 4096},
            "checker": {
                "sampling": _CHECKER_THINKING,
                "reasoning": _QWEN4_OFF,
                "max_tokens": 128,
                "timeout": 40.0,
            },
        },
    },
}

EXPECTED = BASELINE


# ------------------------------------------------------------------ setup


@pytest.fixture
def model_setup(monkeypatch):
    """讓轉譯層認得 BIRC-LLM 與 qwen4（改動前：qwen4 另外補一筆非思考契約）。"""
    adapter = model_adapter
    adapter.load_model_profiles.cache_clear()
    config = adapter.load_model_profiles().model_dump()
    config["models"][QWEN4] = {
        "thinking": "none",
        "thinking_parameter": "enable_thinking",
        "response_formats": ["json_object", "json_schema"],
        "native_tool_calls": True,
        "tool_choice_modes": ["auto", "none", "required", "named"],
    }
    profiles = adapter.ModelProfiles.model_validate(config)
    monkeypatch.setattr(adapter, "load_model_profiles", lambda: profiles)

    def select(model: str) -> None:
        del model

    return select


def _feature_settings(feature: str):
    if feature == "template_recommendation":
        from app.ai.template_recommendation.config import settings
    elif feature == "pve_log":
        from app.ai.pve_log.config import settings
    else:
        from app.ai.teacher_judge.config import settings
    return settings


def _feature_client(feature: str):
    if feature == "template_recommendation":
        from app.infrastructure.ai.template_recommendation import client
    elif feature == "pve_log":
        from app.infrastructure.ai.pve_log import client
    else:
        from app.infrastructure.ai.teacher_judge import client
    return client


def _capture(client, content: str) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}]
            },
        )

    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return seen


def _effective_settings(feature: str) -> dict[str, Any]:
    vllm = _feature_settings(feature).section.vllm
    return {key: getattr(vllm, key) for key in _SETTING_KEYS}


def _with_model(body: dict, model: str) -> dict:
    return {**body, "model": model}


async def _feature_wire_now(feature: str, model: str) -> dict[str, Any]:
    from app.ai.utils import apply_thinking_control

    settings = _feature_settings(feature)
    vllm = settings.section.vllm
    payload = apply_thinking_control(
        {
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": settings.VLLM_TEMPERATURE,
            "top_p": settings.VLLM_TOP_P,
            "top_k": settings.VLLM_TOP_K,
            "min_p": vllm.min_p,
            "presence_penalty": vllm.presence_penalty,
            "repetition_penalty": settings.VLLM_REPETITION_PENALTY,
            "max_tokens": settings.VLLM_MAX_TOKENS,
            "stream": False,
        },
        settings.VLLM_ENABLE_THINKING,
    )
    client = _feature_client(feature)
    seen = _capture(client, "ok")
    try:
        await client.create_chat_completion(
            payload,
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
            timeout=float(settings.VLLM_TIMEOUT),
        )
    finally:
        await client.aclose()
    assert len(seen) == 1
    return {
        "body": json.loads(seen[0].content),
        "timeout": seen[0].extensions["timeout"]["read"],
    }


async def _assistant_wire_now(model: str) -> dict[str, Any]:
    from app.infrastructure.ai.assistant import client

    config = system_ai_config.assistant
    seen = _capture(client, "ok")
    try:
        await client.create_chat_completion(
            {
                "model": model,
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": config.temperature,
                "top_p": config.top_p,
                "max_tokens": config.max_tokens,
                "stream": False,
            },
            profile=VLLMRequestProfile.CONFIGURED_TEXT,
            thinking=config.thinking,
        )
    finally:
        await client.aclose()
    body = json.loads(seen[0].content)
    reasoning = {
        key: body[key]
        for key in ("reasoning_effort", "chat_template_kwargs")
        if key in body
    }
    return {"reasoning": reasoning, "max_tokens": body["max_tokens"]}


async def _checker_wire_now(model: str) -> dict[str, Any]:
    client = _feature_client("teacher_judge")
    seen = _capture(client, '{"verdict":"allow","reason_code":"none"}')
    try:
        result = await check_adherence(
            client,
            RoleContract("teacher_judge", OutputMode.MODEL_FREE_TEXT, "v1", "x"),
            "hello",
            "hello",
            {},
            "snapshot-checker",
            model_name=model,
            phase="respond",
        )
    finally:
        await client.aclose()
    assert result.allowed
    body = json.loads(seen[0].content)
    return {
        "sampling": {
            key: body[key]
            for key in ("temperature", "top_p", "top_k", "min_p")
            if key in body
        },
        "reasoning": {
            key: body[key]
            for key in ("reasoning_effort", "chat_template_kwargs")
            if key in body
        },
        "max_tokens": body["max_tokens"],
        "timeout": seen[0].extensions["timeout"]["read"],
    }


# ------------------------------------------------------------------ tests


@pytest.mark.parametrize("model", [BIRC, QWEN4])
def test_effective_feature_settings_match_the_snapshot(model_setup, model) -> None:
    model_setup(model)
    for feature in FEATURES:
        assert _effective_settings(feature) == EXPECTED["features"][model][feature], (
            feature
        )


@pytest.mark.parametrize("model", [BIRC, QWEN4])
@pytest.mark.parametrize("feature", FEATURES)
async def test_feature_wire_payload_matches_the_snapshot(
    model_setup, model, feature
) -> None:
    model_setup(model)
    expected = EXPECTED["wire"][model][feature]
    assert await _feature_wire_now(feature, model) == {
        **expected,
        "body": _with_model(expected["body"], model),
    }


@pytest.mark.parametrize("model", [BIRC, QWEN4])
async def test_assistant_wire_payload_matches_the_snapshot(model_setup, model) -> None:
    model_setup(model)
    assert await _assistant_wire_now(model) == EXPECTED["wire"][model]["assistant"]


@pytest.mark.parametrize("model", [BIRC, QWEN4])
async def test_checker_payload_matches_the_snapshot(model_setup, model) -> None:
    model_setup(model)
    assert await _checker_wire_now(model) == EXPECTED["wire"][model]["checker"]
