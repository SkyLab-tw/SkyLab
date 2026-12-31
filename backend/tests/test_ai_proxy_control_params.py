"""AI API 不能用 LiteLLM 的控制參數繞過模型下線與扣點（不需 DB／Redis／模型）。

上游以 ``FakeLiteLLM`` 取代，照 LiteLLM 公開原始碼的規則決定實際執行哪些模型：query 的
model 優先於 body、含逗號的 model 逐一生成、主模型失敗時改用請求帶的 fallbacks。
斷言看的是「下線的模型有沒有被執行」與「扣了幾點」，不是內部函式有沒有被呼叫。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import Request

from app.api.routes import ai_proxy
from app.features.ai.config import settings as ai_api_settings
from app.models.user import UserRole
from app.services.llm_gateway import relay_service
from app.services.llm_gateway.relay_params import find_control_parameter
from app.services.resource import quota_service

ENDPOINTS = sorted(relay_service.GENERATION_ENDPOINTS)


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """Pure unit tests; no external database is required."""


class FakeLiteLLM:
    """記錄實際執行的模型；``small`` 永遠失敗，讓帶了 fallbacks 的請求走到備援。"""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.executed: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "m"}]})
        body = json.loads(request.content)
        extra = body.get("extra_body") or {}
        model = request.url.params.get("model") or body["model"]
        for name in model.split(","):
            self.executed.append(extra.get("model", name.strip()))
        if model == "small":
            fallbacks = body.get("fallbacks") or extra.get("fallbacks") or []
            if not fallbacks:
                return httpx.Response(400, json={"error": {"message": "context"}})
            self.executed.extend(fallbacks)
        return httpx.Response(200, json={"model": model, "choices": []})


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch):
    """big 已下線、small 與其他模型每分鐘 20 次；relay 走真的，只換掉上游與 Redis。"""
    upstream = FakeLiteLLM()
    points: list[int] = []

    async def no_config(_runner: Any) -> None:
        return None

    async def limits(_runner: Any) -> dict[str, int | None]:
        return {"big": 0}

    async def get_redis() -> object:
        return object()

    async def consume(_redis: object, *, cost: int, **_: Any) -> tuple[bool, dict]:
        points.append(cost)
        return True, {
            "limit": 20,
            "current": 1,
            "remaining": 19,
            "reset_at": datetime.now(timezone.utc),
            "window_seconds": 60,
        }

    async def catalogue() -> set[str]:
        return {"big", "small", "ok"}

    monkeypatch.setattr(quota_service.ai_quota_config_cache, "get", no_config)
    monkeypatch.setattr(quota_service.ai_model_limits_cache, "get", limits)
    monkeypatch.setattr(ai_proxy, "get_redis", get_redis)
    monkeypatch.setattr(ai_proxy, "check_weighted_rate_limit_by_key", consume)
    monkeypatch.setattr(relay_service, "public_models", catalogue)
    monkeypatch.setattr(relay_service, "in_progress", relay_service.InProgressCounter())
    monkeypatch.setattr(relay_service, "_models_cache", relay_service._LoopBound())
    monkeypatch.setattr(relay_service, "_relay_stopping", False)
    monkeypatch.setattr(relay_service, "record_usage_safely", lambda **_: True)
    queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    monkeypatch.setattr(relay_service, "_get_admission_queue", lambda: queue)
    monkeypatch.setattr(ai_api_settings, "ai_api_base_url", "http://litellm.test:4000")
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(upstream.handle)
    ) as client:
        monkeypatch.setattr(relay_service, "_get_relay_http_client", lambda: client)
        yield SimpleNamespace(upstream=upstream, points=points)
        await queue.close()


def _user(role: UserRole = UserRole.student) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        ai_rpm_override=None,
        ai_max_in_progress_override=None,
        is_superuser=False,
    )


def _request(body: bytes, query: bytes = b"", method: str = "POST") -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "http",
            "path": "/api/v1/ai-proxy/chat/completions",
            "headers": [(b"content-type", b"application/json")],
            "query_string": query,
            "server": ("test", 80),
        },
        receive,
    )


async def _post(
    payload: dict[str, Any],
    *,
    endpoint: str = "chat/completions",
    query: bytes = b"",
    user: Any = None,
) -> tuple[int, dict[str, Any]]:
    """走路由＋真的 relay，把回應送完（名額與用量都結束），回傳狀態碼與 error。"""
    user = user or _user()
    request = _request(json.dumps(payload).encode(), query)
    response = await ai_proxy._relay_generation(
        endpoint=endpoint,
        request=request,
        user_and_credential=(user, SimpleNamespace(id="key", request_id="req")),
    )
    sent: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message.get("body", b""))

    await response(request.scope, request.receive, send)
    assert relay_service.in_progress.count(str(user.id)) == 0
    return response.status_code, json.loads(b"".join(sent)).get("error") or {}


def _assert_rejected(env: Any, result: tuple[int, dict[str, Any]], code: str) -> None:
    status, error = result
    assert status == 400
    assert error["type"] == "invalid_request_error"
    assert error["code"] == code
    assert env.upstream.requests == []
    assert env.points == []


# ─── H-007：逗號分隔的 model ─────────────────────────────────────────────────


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "model", ["big,big,big,big", "ok,big", "ok, ok", ",big", "big,", ","]
)
async def test_comma_separated_models_are_rejected_before_any_charge(
    env: Any, endpoint: str, model: str
) -> None:
    result = await _post({"model": model, "messages": []}, endpoint=endpoint)

    _assert_rejected(env, result, "invalid_model")
    assert result[1]["param"] == "model"


async def test_admins_cannot_use_a_model_list_either(env: Any) -> None:
    result = await _post({"model": "ok,ok"}, user=_user(UserRole.admin))

    _assert_rejected(env, result, "invalid_model")


async def test_single_models_still_work_and_offline_ones_stay_blocked(env: Any) -> None:
    assert (await _post({"model": "ok", "messages": []}))[0] == 200
    assert env.upstream.executed == ["ok"]
    assert env.points == [1000]

    status, error = await _post({"model": "big", "messages": []})
    assert (status, error["code"]) == (403, "model_not_allowed")
    assert env.upstream.executed == ["ok"]


# ─── H-014：query string ─────────────────────────────────────────────────────


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "query",
    [
        b"model=big",
        b"MODEL=x&model=big&include=usage",
        b"%6dodel=big",
        b"api-version=2024-01-01",
    ],
)
async def test_generation_never_forwards_the_client_query(
    env: Any, endpoint: str, query: bytes
) -> None:
    status, _error = await _post({"model": "ok"}, endpoint=endpoint, query=query)

    assert status == 200
    assert env.upstream.executed == ["ok"]
    assert [str(request.url) for request in env.upstream.requests] == [
        f"http://litellm.test:4000/v1/{endpoint}"
    ]


async def test_model_list_does_not_forward_the_query_and_shares_one_cache(
    env: Any,
) -> None:
    """client_version 會讓 LiteLLM 改回 Codex 的格式；query 不轉送就共用同一份快取。"""
    for query in (b"", b"team_id=x", b"client_version=0.159.3"):
        response = await relay_service.list_models(
            _request(b"", query, "GET"), user=_user()
        )
        assert response.status_code == 200

    assert [str(request.url) for request in env.upstream.requests] == [
        "http://litellm.test:4000/v1/models"
    ]


# ─── H-015：LiteLLM 專用欄位 ─────────────────────────────────────────────────


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    ("extra", "param"),
    [
        ({"fallbacks": ["big"]}, "fallbacks"),
        ({"extra_body": {"fallbacks": ["big"]}}, "extra_body.fallbacks"),
        ({"extra_body": {"model": "big"}}, "extra_body.model"),
        (
            {"extra_body": {"extra_body": {"model": "big"}}},
            "extra_body.extra_body.model",
        ),
    ],
)
async def test_fallbacks_cannot_reach_an_offline_model(
    env: Any, endpoint: str, extra: dict[str, Any], param: str
) -> None:
    result = await _post({"model": "small", **extra}, endpoint=endpoint)

    _assert_rejected(env, result, "unsupported_parameter")
    assert result[1]["param"] == param
    assert param in result[1]["message"]


async def test_a_failing_model_does_not_switch_models(env: Any) -> None:
    status, _error = await _post({"model": "small", "messages": []})

    assert status == 400
    assert env.upstream.executed == ["small"]


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "name",
    [
        # 模型選擇
        "context_window_fallbacks",
        "content_policy_fallbacks",
        "default_fallbacks",
        "context_window_fallback_dict",
        "fastest_response",
        "deployment_id",
        "specific_deployment",
        "models",
        "silent_model",
        "prompt_id",
        "model_info",
        # 路由與重試
        "num_retries",
        "max_retries",
        "retry_policy",
        "model_group_retry_policy",
        "router_settings_override",
        "user_config",
        "model_list",
        "routing_strategy",
        "enable_tag_filtering",
        "tags",
        "custom_llm_provider",
        "timeout",
        "stream_timeout",
        # 上游位址與憑證
        "api_base",
        "base_url",
        "api_key",
        "api_version",
        "extra_headers",
        "headers",
        "organization",
        "aws_access_key_id",
        "azure_ad_token",
        "vertex_project",
        # LiteLLM 內部與測試用
        "litellm_metadata",
        "litellm_credential_name",
        "_litellm_control",
        "_target_order",
        "mock_response",
        "mock_testing_fallbacks",
        "user_api_key_team_id",
    ],
)
def test_litellm_control_parameters_are_found(name: str, nested: bool) -> None:
    for value in ("x", None, False, [], {}):
        fields = {name: value}
        found = find_control_parameter(
            {"model": "m", **({"extra_body": fields} if nested else fields)}
        )
        assert found is not None
        assert found.param == (f"extra_body.{name}" if nested else name)


@pytest.mark.parametrize("container", ["extra_body", "metadata"])
@pytest.mark.parametrize("value", ['{"fallbacks": ["big"]}', ["fallbacks"], 1, False])
async def test_containers_that_cannot_be_inspected_are_rejected(
    env: Any, container: str, value: Any
) -> None:
    result = await _post({"model": "small", container: value})

    _assert_rejected(env, result, "unsupported_parameter")
    assert result[1]["param"] == container


async def test_metadata_cannot_claim_a_litellm_identity(env: Any) -> None:
    result = await _post({"model": "ok", "metadata": {"user_api_key_team_id": "team"}})

    _assert_rejected(env, result, "unsupported_parameter")
    assert result[1]["param"] == "metadata.user_api_key_team_id"


async def test_odd_parameter_names_still_get_a_readable_400(env: Any) -> None:
    """欄位名稱是呼叫端寫的：落單的 surrogate、很長的名稱都不能讓錯誤回應出錯。"""
    # 落單的 surrogate 在讀取請求時就無法編碼成 UTF-8，先以 invalid_json 拒絕，
    # 不會走到參數檢查；很長的名稱仍由參數檢查攔下並截短 param。
    _assert_rejected(
        env, await _post({"model": "ok", "mock_\ud800": 1}), "invalid_json"
    )
    result = await _post({"model": "ok", "mock_" + "x" * 100_000: 1})
    _assert_rejected(env, result, "unsupported_parameter")
    assert len(result[1]["param"]) <= 200


async def test_openai_and_vllm_parameters_pass_through_unchanged(env: Any) -> None:
    payload = {
        "model": "ok",
        "messages": [{"role": "user", "content": "hi", "name": "fallbacks"}],
        # OpenAI
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "response_format": {"type": "json_schema", "json_schema": {"name": "timeout"}},
        "logit_bias": {"1": 1},
        "seed": 1,
        "stop": ["x"],
        "store": False,
        "user": "someone",
        "service_tier": "auto",
        "prompt_cache_key": "k",
        "safety_identifier": "s",
        "reasoning_effort": "low",
        "max_completion_tokens": 8,
        "metadata": {"model": "demo", "timeout": "5", "tags": "a"},
        "previous_response_id": None,
        # vLLM
        "guided_json": {"type": "object"},
        "guided_decoding_disable_fallback": True,
        "structured_outputs": {"json": {}},
        "chat_template_kwargs": {"enable_thinking": False},
        "top_k": 5,
        "min_p": 0.1,
        "repetition_penalty": 1.1,
        "priority": 0,
        "request_id": "r",
        "vllm_xargs": {"a": 1},
        "extra_body": {
            "guided_choice": ["a"],
            "chat_template_kwargs": {"enable_thinking": False},
            "metadata": None,
            "extra_body": None,
        },
    }

    assert (await _post(payload))[0] == 200
    assert json.loads(env.upstream.requests[0].content) == payload
    assert env.points == [1000]
