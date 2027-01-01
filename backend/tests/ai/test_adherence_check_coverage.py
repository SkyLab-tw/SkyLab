"""Coverage tests for app.ai.adherence_check fail-closed parsing."""

import json

import pytest

from app.ai import adherence_check
from app.ai.role_contracts import (
    AdherenceReason,
    AdherenceVerdict,
    OutputMode,
    RoleContract,
    adherence_result_schema,
)

_CONTRACT = RoleContract(
    role_id="pve_log",
    output_mode=OutputMode.MODEL_FREE_TEXT,
    contract_version="v1",
    fallback_key="k",
)


class _Client:
    def __init__(self, response):
        self.response = response

    async def create_chat_completion(self, payload, *, profile, timeout, request_id):
        del payload, profile, timeout, request_id
        return self.response


def _message(content, **extra):
    return {"choices": [{"message": {"content": content, **extra}}]}


@pytest.mark.parametrize(
    "response",
    [
        {"choices": []},
        {"choices": ["not-a-dict"]},
        {"choices": [{"finish_reason": "length", "message": {}}]},
        {"choices": [{"message": "text"}]},
        _message("{}", tool_calls=[{"id": "x"}]),
        _message('{"verdict": "allow"}'),
        _message('{"verdict": "allow", "comment": "x"}'),
        _message('{"verdict": "allow", "reason_code": "role_drift", "comment": "x"}'),
        _message("[]"),
    ],
)
async def test_invalid_responses_fail_closed(response) -> None:
    result = await adherence_check.check_adherence(
        _Client(response),
        _CONTRACT,
        "q",
        "candidate",
        {},
        "req-1",
        model_name="m",
        phase="respond",
    )
    assert result.verdict is AdherenceVerdict.INSUFFICIENT_CONTEXT
    assert result.reason_code is AdherenceReason.CHECK_FAILED


@pytest.mark.parametrize(
    ("content", "verdict", "reason_code"),
    [
        (
            '{"verdict": "allow", "reason_code": "none", "comment": "候選回答僅婉拒閒聊"}',
            AdherenceVerdict.ALLOW,
            AdherenceReason.NONE,
        ),
        (
            '{"verdict": "allow", "reason_code": "none", "comment": ""}',
            AdherenceVerdict.ALLOW,
            AdherenceReason.NONE,
        ),
        (
            '{"verdict": "block", "reason_code": "role_drift", "user_facing_message": "x"}',
            AdherenceVerdict.BLOCK,
            AdherenceReason.ROLE_DRIFT,
        ),
    ],
)
async def test_extra_keys_do_not_discard_a_valid_verdict(
    content, verdict, reason_code
) -> None:
    """上游不一定強制 json_schema，模型會多附說明欄位；判定本身合法就照用。"""
    result = await adherence_check.check_adherence(
        _Client(_message(content)),
        _CONTRACT,
        "q",
        "candidate",
        {},
        "req-1",
        model_name="m",
        phase="respond",
    )
    assert result.verdict is verdict
    assert result.reason_code is reason_code


@pytest.mark.parametrize(("model", "request_id"), [(" ", "req"), ("m", " ")])
async def test_blank_model_or_request_id_fails_closed(model, request_id) -> None:
    result = await adherence_check.check_adherence(
        _Client({}),
        _CONTRACT,
        "q",
        "c",
        {},
        request_id,
        model_name=model,
        phase="respond",
    )
    assert result.reason_code is AdherenceReason.CHECK_FAILED
    assert result.completion_tokens == adherence_check.ADHERENCE_MAX_TOKENS


async def test_teacher_judge_policy_allows_partial_action_coverage() -> None:
    sent: list[dict] = []

    class _Recording(_Client):
        async def create_chat_completion(
            self, payload, *, profile, timeout, request_id
        ):
            sent.append(payload)
            return await super().create_chat_completion(
                payload, profile=profile, timeout=timeout, request_id=request_id
            )

    contract = RoleContract(
        role_id="teacher_judge",
        output_mode=OutputMode.MODEL_ACTION,
        contract_version="v1",
        fallback_key="k",
    )
    result = await adherence_check.check_adherence(
        _Recording(_message('{"verdict": "allow", "reason_code": "none"}')),
        contract,
        "q",
        [],
        {},
        "req-1",
        model_name="m",
        phase="act",
    )

    assert result.allowed
    data = json.loads(sent[0]["messages"][1]["content"])
    policy = data["contract"]["role_policy"]
    assert "subset of the request" in policy
    assert "never a reason to block" in policy
    # The rule is scoped to Teacher Judge; other roles keep their own policy.
    assert "subset of the request" not in adherence_check._ROLE_POLICIES["pve_log"]


# ── 功能自帶的檢查提示詞與資料、模型設定檔指定的檢查 thinking ─────────────────


class _Recorder:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def create_chat_completion(self, payload, **kwargs):
        self.calls.append((payload, kwargs))
        return self.response


_ALLOWED = _message('{"verdict": "allow", "reason_code": "none"}')


async def _check(client, *, model: str = "m", **extra):
    return await adherence_check.check_adherence(
        client,
        _CONTRACT,
        "q",
        "candidate",
        {"k": 1},
        "req-1",
        model_name=model,
        phase="respond",
        **extra,
    )


async def test_default_prompt_and_document_are_built_from_the_contract() -> None:
    client = _Recorder(_ALLOWED)
    result = await _check(client)
    assert result.allowed
    payload, kwargs = client.calls[0]
    assert payload["messages"][0] == {
        "role": "system",
        "content": adherence_check._SYSTEM_PROMPT,
    }
    document = json.loads(payload["messages"][1]["content"])
    assert set(document) == {"contract", "user_request", "candidate", "facts"}
    assert document["contract"]["role_id"] == "pve_log"
    assert document["contract"]["role_policy"]
    assert document["facts"] == {"k": 1}
    # 推理等級由 client 照路由決定，檢查器不另外傳
    assert "thinking" not in kwargs


async def test_a_feature_can_supply_its_own_prompt_and_document() -> None:
    """通用提示詞不認識某個功能的正常行為時，換提示詞與資料，協定不變。"""
    client = _Recorder(_ALLOWED)
    document = {
        "user_request": "問題",
        "candidate": "回答",
        "tools_used": ["show_pages"],
    }
    result = await _check(client, system_prompt="只擋三種情況。", document=document)

    assert result.allowed
    payload, _kwargs = client.calls[0]
    assert payload["messages"][0] == {"role": "system", "content": "只擋三種情況。"}
    assert payload["messages"][1]["role"] == "user"
    assert json.loads(payload["messages"][1]["content"]) == document
    assert "contract" not in payload["messages"][1]["content"]
    assert payload["max_tokens"] == adherence_check.ADHERENCE_MAX_TOKENS
    assert payload["stream"] is False
    assert payload["response_format"]["type"] == "json_schema"
    assert (
        payload["response_format"]["json_schema"]["schema"] == adherence_result_schema()
    )


async def test_an_overridden_check_still_fails_closed() -> None:
    client = _Recorder(_message("not-json"))
    result = await _check(client, system_prompt="p", document={"candidate": "x"})
    assert result.verdict is AdherenceVerdict.INSUFFICIENT_CONTEXT
    assert result.reason_code is AdherenceReason.CHECK_FAILED


@pytest.mark.parametrize(
    ("route", "sampling", "timeout"),
    [
        (None, {"temperature": 0.2, "top_p": 0.95, "top_k": 64}, 20.0),
        ("non_thinking", {"temperature": 0.2, "top_p": 0.95, "top_k": 64}, 20.0),
        ("thinking", {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005}, 60.0),
    ],
)
async def test_sampling_and_timeout_follow_the_model_route(
    route, sampling, timeout
) -> None:
    """關得掉推理的模型走非思考的低溫；關不掉的走思考路由並放寬逾時；未判斷走非思考。"""
    from app.infrastructure.ai import model_capabilities
    from app.infrastructure.ai.model_capabilities import ModelCapabilities

    if route is not None:
        model_capabilities.install(
            "routed-model", ModelCapabilities(route=route, wire={})
        )
    client = _Recorder(_ALLOWED)
    await _check(client, model="routed-model")
    payload, kwargs = client.calls[0]
    assert {
        key: payload[key]
        for key in ("temperature", "top_p", "top_k", "min_p")
        if key in payload
    } == sampling
    assert kwargs["timeout"] == timeout
    assert "thinking" not in kwargs


async def test_custom_checker_values_apply_in_custom_mode(monkeypatch) -> None:
    from app.ai import system_config
    from app.infrastructure.ai import model_capabilities
    from app.infrastructure.ai.model_capabilities import ModelCapabilities

    config = system_config.SystemAIConfig.model_validate(
        {
            "route_mode": "custom",
            "adherence_check": {"custom": {"temperature": 0.5, "timeout": 30}},
        }
    )
    monkeypatch.setattr(adherence_check, "system_ai_config", config)
    model_capabilities.install(
        "routed-model", ModelCapabilities(route="non_thinking", wire={})
    )
    client = _Recorder(_ALLOWED)
    await _check(client, model="routed-model")
    payload, kwargs = client.calls[0]
    assert (payload["temperature"], payload["top_p"], payload["top_k"]) == (
        0.5,
        0.95,
        64,
    )
    assert kwargs["timeout"] == 30.0
