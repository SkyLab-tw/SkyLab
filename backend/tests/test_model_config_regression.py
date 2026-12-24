"""模型參數統一前後的快照比對（計劃：模型參數統一與思考模式配置）。

``BASELINE`` 是改動前（``68452cff``）實際送出的內容：各功能的有效 vLLM 參數、
轉譯層送上線的 payload、回答檢查器送出的 payload 與逾時。比對一律用正式的
client 物件與 ``httpx.MockTransport``，看到的就是真正會送出的 JSON。
"""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest

from app.ai.adherence_check import check_adherence
from app.ai.role_contracts import OutputMode, RoleContract
from app.ai.system_config import system_ai_config, system_ai_env
from app.infrastructure.ai import VLLMRequestProfile, model_capabilities
from app.infrastructure.ai.model_capabilities import OFF_WIRE, ModelCapabilities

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

# 改動前（68452cff）的快照，在該 commit 上實際跑過。BIRC-LLM 與 qwen4 讀到的功能
# 參數相同（還沒有路由）；qwen4 不在舊的 llm-model-profiles.yaml 裡，基準用混合模型
# 「非思考」的契約（enable_thinking）。
BASELINE: dict[str, Any] = {
    "features": {model: copy.deepcopy(_FEATURE_SETTINGS) for model in (BIRC, QWEN4)},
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


def _apply_allowed_differences(baseline: dict[str, Any]) -> dict[str, Any]:
    """改動後只允許的差異，逐項寫明；其他都要跟 BASELINE 逐字相同。"""
    expected = copy.deepcopy(baseline)
    # 1. BIRC-LLM（關不掉推理）的功能參數改用思考路由：low／1.0／1.0／不限 top_k；
    #    對話用的 chat_temperature 也一起改成 1.0
    for feature in FEATURES:
        expected["features"][BIRC][feature].update(
            temperature=1.0, chat_temperature=1.0, top_p=1.0, top_k=-1
        )
        expected["wire"][BIRC][feature]["body"].update(
            temperature=1.0, top_p=1.0, top_k=-1
        )
    # 2. 預留從模型設定改成路由設定；數值依使用者 2026-12-21 決定從 2048 放大到 8192，
    #    思考路由檢查器的逾時從 40 秒放到 60 秒（實測 2048、4096 仍會截斷）
    for feature in FEATURES:
        expected["wire"][BIRC][feature]["body"]["max_tokens"] += 8192 - 2048
    expected["wire"][BIRC]["assistant"]["max_tokens"] += 8192 - 2048
    expected["wire"][BIRC]["checker"]["max_tokens"] += 8192 - 2048
    expected["wire"][BIRC]["checker"]["timeout"] = 60.0
    # 5. 檢查器輸出上限依使用者 2026-12-21 決定從 128 放大到 256，兩個模型都適用
    for model in (BIRC, QWEN4):
        expected["wire"][model]["checker"]["max_tokens"] += 256 - 128
    # 3. qwen4 的推理寫法改用 probe 定下的雙慣例（§3.3：reasoning_effort 加
    #    chat_template_kwargs.enable_thinking），開關的意思不變
    for feature in FEATURES:
        expected["wire"][QWEN4][feature]["body"].update(_QWEN4_OFF_PROBED)
    expected["wire"][QWEN4]["assistant"]["reasoning"] = _QWEN4_ON_PROBED
    expected["wire"][QWEN4]["checker"]["reasoning"] = _QWEN4_OFF_PROBED
    # 4. 檢查器照路由取樣：關得掉推理的 qwen4 回到非思考的 0.2／0.95／top_k 64、
    #    逾時 20 秒；BIRC-LLM 走思考路由，跟改動前相同
    expected["wire"][QWEN4]["checker"].update(
        sampling={"temperature": 0.2, "top_p": 0.95, "top_k": 64}, timeout=20.0
    )
    # 6. teacher judge 思考路由的 temperature／chat_temperature 依使用者 2026-12-21
    #    決定從 1.0 改成 0.82
    expected["features"][BIRC]["teacher_judge"].update(
        temperature=0.82, chat_temperature=0.82
    )
    expected["wire"][BIRC]["teacher_judge"]["body"]["temperature"] = 0.82
    return expected


_QWEN4_OFF_PROBED = {
    "reasoning_effort": "none",
    "chat_template_kwargs": {"enable_thinking": False},
}
_QWEN4_ON_PROBED = {
    "reasoning_effort": "low",
    "chat_template_kwargs": {"enable_thinking": True},
}
EXPECTED = _apply_allowed_differences(BASELINE)


# ------------------------------------------------------------------ setup

_RESOLVED = {
    BIRC: ModelCapabilities(route="thinking", wire={"reasoning_effort": "low"}),
    QWEN4: ModelCapabilities(route="non_thinking", wire=dict(OFF_WIRE)),
}


@pytest.fixture
def model_setup(monkeypatch):
    """選定的模型就是 VLLM_MODEL_NAME，能力用 probe 對兩者會得出的結果。"""

    def select(model: str) -> None:
        monkeypatch.setattr(system_ai_env, "vllm_model_name", model)
        model_capabilities.install(model, _RESOLVED[model])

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
