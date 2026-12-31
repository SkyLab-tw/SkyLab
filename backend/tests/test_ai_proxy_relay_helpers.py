"""Unit tests for the P5 AI relay helpers without a database or live model."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

from app.api.routes import ai_proxy
from app.features.ai.config import settings as ai_api_settings
from app.services.llm_gateway import relay_service


@pytest.fixture(autouse=True)
def _no_quota_settings_db(monkeypatch) -> None:
    """額度設定快取不查 DB：quota_config 用內建預設、不設模型每人上限。"""
    from app.services.resource import quota_service

    async def none(_runner):
        return None

    monkeypatch.setattr(quota_service.ai_quota_config_cache, "get", none)
    monkeypatch.setattr(quota_service.ai_model_limits_cache, "get", none)


def _student(user_id: str = "user-1", override: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        role="student",
        ai_rpm_override=override,
        ai_max_in_progress_override=None,
    )


@pytest.fixture(autouse=True)
def _mock_model_catalogue(monkeypatch) -> None:
    relay_service.start_relay_runtime()

    async def catalogue():
        return {"m", "model", "gpt-oss-20B"}

    monkeypatch.setattr(relay_service, "public_models", catalogue)


def _request(
    *,
    body: bytes = b"{}",
    headers: list[tuple[bytes, bytes]] | None = None,
    query: bytes = b"",
) -> Request:
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/ai-proxy/chat/completions",
            "query_string": query,
            "headers": headers or [],
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
        },
        receive,
    )


def test_service_headers_replace_the_client_authorization(monkeypatch) -> None:
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")
    request = _request(
        headers=[
            (b"authorization", b"Bearer ccai_user_key"),
            (b"host", b"attacker.example"),
            (b"x-request-id", b"request-123"),
            (b"openai-beta", b"responses=v1"),
        ]
    )

    headers = relay_service.service_headers(request)

    assert headers["Authorization"] == "Bearer restricted-service-key"
    assert headers["x-request-id"] == "request-123"
    assert headers["openai-beta"] == "responses=v1"
    assert "host" not in headers
    # 逐一檢查每個標頭值是否含有使用者金鑰（`in dict.values()` 只比對整個值）。
    assert all("ccai_user_key" not in value for value in headers.values())
    # 不論大小寫，authorization 只能有一把（服務金鑰），不能再夾帶使用者的。
    assert [name for name in headers if name.lower() == "authorization"] == [
        "Authorization"
    ]


def test_json_payload_rejects_non_json_and_large_bodies(monkeypatch) -> None:
    non_json = _request(headers=[(b"content-type", b"text/plain")])
    response = asyncio.run(ai_proxy._json_payload(non_json))
    assert response.status_code == 415

    monkeypatch.setattr(ai_api_settings, "ai_api_max_request_body_bytes", 1)
    too_large = _request(body=b"{}", headers=[(b"content-type", b"application/json")])
    response = asyncio.run(ai_proxy._json_payload(too_large))
    assert response.status_code == 413


def test_model_is_forwarded_without_a_campus_allowlist() -> None:
    assert ai_proxy._request_model({"model": "gpt-oss-20B"}) == "gpt-oss-20B"
    assert ai_proxy._request_model({"model": "not-public"}) == "not-public"
    assert relay_service.usage_details(
        {"usage": {"input_tokens": 11, "output_tokens": 7}}
    )[:2] == (11, 7)


@pytest.mark.parametrize(
    "model",
    [
        "a" * 256,
        "model\x00name",
        "model\x01name",
        "model\x7fname",
        "model\ud800name",
    ],
)
def test_request_model_rejects_values_that_break_usage_writes(model: str) -> None:
    response = ai_proxy._request_model({"model": model})
    assert isinstance(response, Response)
    assert response.status_code == 400
    assert json.loads(response.body)["error"]["code"] == "invalid_model"


def test_request_model_accepts_255_character_name() -> None:
    assert ai_proxy._request_model({"model": "a" * 255}) == "a" * 255


@pytest.mark.parametrize(
    ("payload", "endpoint"),
    [
        ({"model": "m", "n": 17}, "chat/completions"),
        ({"model": "m", "best_of": 17}, "completions"),
        ({"model": "m", "prompt": ["x"] * 17}, "completions"),
        ({"model": "m", "n": 2, "prompt": ["x"] * 9}, "completions"),
        ({"model": "m", "extra_body": {"n": 17}}, "chat/completions"),
    ],
)
def test_sequence_expansion_over_seat_limit_is_rejected(
    monkeypatch, payload: dict, endpoint: str
) -> None:
    async def no_redis():
        return None

    async def fail_relay(**_kwargs):
        raise AssertionError("over-expanded request must not be relayed")

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "relay_generation", fail_relay)
    request = _request(
        body=json.dumps(payload).encode(),
        headers=[(b"content-type", b"application/json")],
    )
    credential = SimpleNamespace(id="credential-1", request_id="request-1")
    response = asyncio.run(
        ai_proxy._relay_generation(
            endpoint=endpoint,
            request=request,
            user_and_credential=(_student(), credential),
        )
    )
    assert response.status_code == 400
    assert json.loads(response.body)["error"]["code"] == "too_many_sequences"


def test_sequence_expansion_within_limit_relays(monkeypatch) -> None:
    async def no_redis():
        return None

    relayed: dict[str, object] = {}

    async def fake_relay(**kwargs):
        relayed.update(kwargs)
        kwargs["release_in_progress"]()
        return Response(status_code=200)

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "relay_generation", fake_relay)
    request = _request(
        body=json.dumps(
            {"model": "m", "prompt": ["x"] * 4, "n": 4}
        ).encode(),
        headers=[(b"content-type", b"application/json")],
    )
    credential = SimpleNamespace(id="credential-1", request_id="request-1")
    response = asyncio.run(
        ai_proxy._relay_generation(
            endpoint="completions",
            request=request,
            user_and_credential=(_student(), credential),
        )
    )
    assert response.status_code == 200
    assert relayed["endpoint"] == "completions"


@pytest.mark.parametrize("value", [0, -1, 1.5, "2", True])
def test_sequence_expansion_rejects_non_positive_or_non_integer_n(value) -> None:
    response = ai_proxy._check_sequence_expansion(
        {"model": "m", "n": value}, endpoint="chat/completions", model_name="m"
    )
    assert response is not None
    assert response.status_code == 400
    assert json.loads(response.body)["error"]["param"] == "n"


def test_sequence_expansion_token_id_prompt_counts_as_one_sequence() -> None:
    # 40 個 token id 是一段 prompt，不是 40 段：超過席位數個 token
    # 的 token id prompt 仍應放行（n 另計）。
    assert (
        ai_proxy._check_sequence_expansion(
            {"model": "m", "prompt": list(range(40))},
            endpoint="completions",
            model_name="m",
        )
        is None
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"model": "m", "prompt": [[1, 2, 3]] * 17},
        {"model": "m", "prompt": [1] + ["x"] * 16},
        {"model": "m", "prompt": list(range(40)), "n": 17},
    ],
)
def test_sequence_expansion_rejects_nested_or_mixed_prompt_over_limit(
    payload: dict,
) -> None:
    response = ai_proxy._check_sequence_expansion(
        payload, endpoint="completions", model_name="m"
    )
    assert response is not None
    assert response.status_code == 400
    assert json.loads(response.body)["error"]["code"] == "too_many_sequences"


@pytest.mark.asyncio
async def test_ai_proxy_account_quota_is_keyed_by_user(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_redis() -> object:
        return object()

    async def fake_check(_redis, **kwargs):
        captured.update(kwargs)
        return True, {}

    monkeypatch.setattr(ai_proxy, "get_redis", fake_redis)
    monkeypatch.setattr(ai_proxy, "check_weighted_rate_limit_by_key", fake_check)

    quota = await ai_proxy._account_quota(_student(override=7))
    assert quota.rpm == 7
    await ai_proxy._consume_points(user_key="user-1", points=quota.rpm, cost=1000)

    assert captured == {
        "key": "ai-quota:pts:user-1",
        "budget": 7000,
        "cost": 1000,
        "window_seconds": 60,
        "scope": "ai-proxy",
    }


@pytest.mark.asyncio
async def test_rate_limit_status_reads_the_account_bucket(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_redis() -> object:
        return object()

    async def fake_peek(_redis, *, key: str, window_seconds: int) -> int:
        captured["key"] = key
        captured["window_seconds"] = window_seconds
        return 3500

    monkeypatch.setattr(ai_proxy, "get_redis", fake_redis)
    monkeypatch.setattr(ai_proxy, "peek_weighted_rate_limit_by_key", fake_peek)

    result = await ai_proxy.get_rate_limit_status(
        (
            _student(override=7),
            SimpleNamespace(id="credential-1", request_id="request-1"),
        )
    )

    assert captured == {"key": "ai-quota:pts:user-1", "window_seconds": 60}
    # 已用 3.5 點：顯示無條件捨去
    assert result.current_usage == 3
    assert result.remaining == 3
    assert result.source == "user_override"
    assert result.max_in_progress == 3


def test_usage_recording_failure_does_not_replace_model_response(monkeypatch) -> None:
    class FakeSession:
        def __init__(self, _engine) -> None:
            pass

        def __enter__(self):
            return object()

        def __exit__(self, *_args) -> None:
            return None

    def fail_record(**_kwargs) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(relay_service, "Session", FakeSession)
    monkeypatch.setattr(relay_service.ai_gateway_service, "record_usage", fail_record)

    relay_service.record_usage_safely(
        user_id="user-1",
        credential_id="credential-1",
        model_name="model",
        request_type="chat_completion",
    )


@pytest.mark.asyncio
async def test_usage_recording_uses_independent_session_off_event_loop(
    monkeypatch,
) -> None:
    main_thread_id = threading.get_ident()
    started = threading.Event()
    release = threading.Event()
    usage_session = object()
    observed: dict[str, object] = {}

    class FakeSession:
        def __init__(self, _engine) -> None:
            observed["session_created_in"] = threading.get_ident()

        def __enter__(self):
            return usage_session

        def __exit__(self, *_args) -> None:
            return None

    def slow_record(**kwargs) -> None:
        observed["recorded_in"] = threading.get_ident()
        observed["session"] = kwargs["session"]
        started.set()
        release.wait(timeout=2)

    monkeypatch.setattr(relay_service, "Session", FakeSession)
    monkeypatch.setattr(relay_service.ai_gateway_service, "record_usage", slow_record)

    task = asyncio.create_task(
        relay_service.record_usage_in_threadpool(
            user_id="user-1",
            credential_id="credential-1",
            model_name="model",
            request_type="chat_completion",
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1)
        # DB worker 尚未放行時，event loop 仍可排程其他 coroutine。
        await asyncio.wait_for(asyncio.sleep(0), timeout=0.2)
        assert not task.done()
    finally:
        release.set()
        await asyncio.gather(task)

    assert observed["session"] is usage_session
    assert observed["session_created_in"] != main_thread_id
    assert observed["recorded_in"] != main_thread_id


@pytest.mark.asyncio
async def test_shared_relay_client_is_reused_and_closed_on_shutdown(
    monkeypatch,
) -> None:
    created: list[object] = []
    init_kwargs: dict[str, object] = {}

    class FakeClient:
        is_closed = False

        def __init__(self, **kwargs) -> None:
            created.append(self)
            init_kwargs.update(kwargs)

        async def aclose(self) -> None:
            self.is_closed = True

    await relay_service.close_relay_runtime()
    monkeypatch.setattr(relay_service.httpx, "AsyncClient", FakeClient)

    first = relay_service._get_relay_http_client()
    second = relay_service._get_relay_http_client()

    assert first is second
    assert len(created) == 1
    limits = init_kwargs["limits"]
    assert isinstance(limits, httpx.Limits)
    # 放行後不能在連線池再排一次隊
    assert limits.max_connections == relay_service.AI_PROXY_UPSTREAM_MAX_CONNECTIONS
    assert (
        limits.max_connections
        == relay_service.AI_PROXY_MAX_PROCESSING + 1
        == limits.max_keepalive_connections
    )
    assert init_kwargs["timeout"].pool == 5.0
    await relay_service.close_relay_runtime()
    assert first.is_closed is True  # type: ignore[attr-defined]


def test_stream_usage_is_injected_without_mutating_the_original_payload() -> None:
    payload = {"model": "gpt-oss-20B", "stream": True, "stream_options": {}}
    updated = relay_service.stream_payload(payload, "chat/completions")

    assert updated["stream_options"] == {"include_usage": True}
    assert payload["stream_options"] == {}

    usage = {"input_tokens": 0, "output_tokens": 0, "usage_reported": False}
    relay_service.update_stream_usage(
        'data: {"usage":{"prompt_tokens":3,"completion_tokens":2}}', usage
    )
    assert usage == {
        "input_tokens": 3,
        "output_tokens": 2,
        "usage_reported": True,
    }


def test_responses_stream_completed_event_records_nested_usage() -> None:
    observation = {
        "input_tokens": 0,
        "output_tokens": 0,
        "usage_reported": False,
        "response_model": None,
        "first_token_ms": None,
    }

    relay_service.update_stream_usage(
        'data:{"type":"response.completed","response":{"model":"gpt-oss-20B",'
        '"usage":{"input_tokens":11,"output_tokens":7}}}',
        observation,
    )

    assert observation["input_tokens"] == 11
    assert observation["output_tokens"] == 7
    assert observation["usage_reported"] is True
    assert observation["response_model"] == "gpt-oss-20B"


@pytest.mark.asyncio
async def test_stream_completion_records_usage_and_first_token(monkeypatch) -> None:
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"model":"resolved","choices":[{"delta":{"content":"ok"}}]}\n\n'
            yield b'data: {"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
            yield b"data: [DONE]\n\n"

    recorded: dict[str, object] = {}
    monkeypatch.setattr(
        relay_service,
        "record_usage_safely",
        lambda **kwargs: recorded.update(kwargs),
    )
    upstream = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        request=httpx.Request("POST", "http://upstream/v1/chat/completions"),
        stream=Stream(),
    )
    started_at = time.monotonic()
    queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    lease = await queue.acquire()

    chunks = [
        chunk
        async for chunk in relay_service.stream_upstream_response(
            upstream=upstream,
            admission_lease=lease,
            user=SimpleNamespace(id="user-1"),
            credential=SimpleNamespace(id="credential-1"),
            model_name="requested",
            request_type="chat_completion",
            request_id="request-1",
            upstream_request_id="upstream-1",
            started_at=started_at,
            started_at_utc=datetime.now(timezone.utc),
        )
    ]

    assert b"".join(chunks).endswith(b"data: [DONE]\n\n")
    assert recorded["input_tokens"] == 3
    assert recorded["output_tokens"] == 2
    assert recorded["usage_reported"] is True
    assert recorded["response_model"] == "resolved"
    assert isinstance(recorded["first_token_ms"], int)
    assert recorded["record_status"] == "success"
    assert lease.released is True
    assert queue.active == 0


@pytest.mark.parametrize(
    ("request_type", "chunks", "expected_status", "expected_error"),
    [
        (
            "chat_completion",
            [b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'],
            "error",
            "incomplete_stream",
        ),
        (
            "response",
            [b'data: {"type":"response.completed","response":{}}\n\n'],
            "success",
            None,
        ),
        (
            "response",
            [b'event: response.failed\ndata: {"type":"response.failed"}\n\n'],
            "error",
            "upstream_stream_error",
        ),
        (
            "response",
            [
                b'event: response.incomplete\ndata: {"type":"response.incomplete",'
                b'"response":{"status":"incomplete","incomplete_details":'
                b'{"reason":"max_output_tokens"}}}\n\n'
            ],
            "success",
            None,
        ),
        (
            "response",
            [
                b'data: {"type":"response.incomplete","response":'
                b'{"status":"incomplete","incomplete_details":'
                b'{"reason":"max_output_tokens"}}}\n\n'
            ],
            "success",
            None,
        ),
        (
            "completion",
            [b'data: {"error":{"message":"synthetic"}}\n\ndata: [DONE]\n\n'],
            "error",
            "upstream_stream_error",
        ),
        (
            "completion",
            [b'data: {"type":[],"choices":[]}\n\ndata: [DONE]\n\n'],
            "success",
            None,
        ),
        (
            "chat_completion",
            [b"data: [DONE]\r\r"],
            "success",
            None,
        ),
        (
            "response",
            [b"event: response.completed"],
            "error",
            "incomplete_stream",
        ),
    ],
)
@pytest.mark.asyncio
async def test_stream_terminal_accounting_preserves_upstream_bytes(
    monkeypatch, request_type, chunks, expected_status, expected_error
) -> None:
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

    recorded: dict[str, object] = {}
    monkeypatch.setattr(
        relay_service,
        "record_usage_safely",
        lambda **kwargs: recorded.update(kwargs),
    )
    upstream = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        request=httpx.Request("POST", "http://upstream/v1/generation"),
        stream=Stream(),
    )
    queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    lease = await queue.acquire()

    relayed = b"".join(
        [
            chunk
            async for chunk in relay_service.stream_upstream_response(
                upstream=upstream,
                admission_lease=lease,
                user=SimpleNamespace(id="user-1"),
                credential=SimpleNamespace(id="credential-1"),
                model_name="requested",
                request_type=request_type,
                request_id="request-1",
                upstream_request_id=None,
                started_at=time.monotonic(),
                started_at_utc=datetime.now(timezone.utc),
            )
        ]
    )

    assert relayed == b"".join(chunks)
    assert recorded["record_status"] == expected_status
    assert recorded["error_message"] == expected_error
    assert lease.released is True


@pytest.mark.asyncio
async def test_cancelled_stream_still_records_partial_observation(monkeypatch) -> None:
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"model":"resolved","choices":[{"delta":{"content":"ok"}}]}\n\n'
            raise asyncio.CancelledError

    recorded: dict[str, object] = {}
    monkeypatch.setattr(
        relay_service,
        "record_usage_safely",
        lambda **kwargs: recorded.update(kwargs),
    )
    upstream = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        request=httpx.Request("POST", "http://upstream/v1/chat/completions"),
        stream=Stream(),
    )
    queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    lease = await queue.acquire()
    stream = relay_service.stream_upstream_response(
        upstream=upstream,
        admission_lease=lease,
        user=SimpleNamespace(id="user-1"),
        credential=SimpleNamespace(id="credential-1"),
        model_name="requested",
        request_type="chat_completion",
        request_id="request-1",
        upstream_request_id=None,
        started_at=time.monotonic(),
        started_at_utc=datetime.now(timezone.utc),
    )

    assert await anext(stream) == (
        b'data: {"model":"resolved","choices":[{"delta":{"content":"ok"}}]}\n\n'
    )
    with pytest.raises(asyncio.CancelledError):
        await anext(stream)

    assert recorded["record_status"] == "cancelled"
    assert recorded["error_message"] == "client_disconnected"
    assert recorded["stream"] is True
    assert recorded["usage_reported"] is False
    assert recorded["response_model"] == "resolved"
    assert isinstance(recorded["first_token_ms"], int)
    assert lease.released is True
    assert queue.active == 0


@pytest.mark.asyncio
async def test_models_singleflight_returns_neutral_caller_owned_responses(
    monkeypatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    upstream_requests: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        upstream_requests.append(request)
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={"data": [{"id": "model"}]},
            headers={"x-request-id": "upstream-fetch-id"},
        )

    def models_request(request_id: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "http",
                "path": "/api/v1/ai-proxy/models",
                "query_string": b"",
                "headers": [(b"x-request-id", request_id.encode())],
                "server": ("test", 80),
            }
        )

    monkeypatch.setattr(relay_service, "_models_cache", relay_service._LoopBound())
    monkeypatch.setattr(relay_service, "_relay_stopping", False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay_service, "_get_relay_http_client", lambda: client)
        first_task = asyncio.create_task(
            relay_service.list_models(
                models_request("caller-one"), user=SimpleNamespace(id="user-1")
            )
        )
        await started.wait()
        second_task = asyncio.create_task(
            relay_service.list_models(
                models_request("caller-two"), user=SimpleNamespace(id="user-2")
            )
        )
        await asyncio.sleep(0)
        release.set()
        first, second = await asyncio.gather(first_task, second_task)
        cached = await relay_service.list_models(
            models_request("caller-three"), user=SimpleNamespace(id="user-3")
        )

    assert len(upstream_requests) == 1
    assert "x-request-id" not in upstream_requests[0].headers
    assert len({id(first), id(second), id(cached)}) == 3
    assert all(
        "x-request-id" not in response.headers for response in (first, second, cached)
    )


@pytest.mark.asyncio
async def test_models_rejects_non_finite_upstream_json(monkeypatch) -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'{"data":[{"id":"model","score":NaN}]}',
            headers={"content-type": "application/json"},
        )

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/api/v1/ai-proxy/models",
            "query_string": b"",
            "headers": [],
            "server": ("test", 80),
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay_service, "_get_relay_http_client", lambda: client)
        response = await relay_service._fetch_models_response(request)

    assert response.status_code == 502
    assert json.loads(response.body)["error"]["code"] == "invalid_upstream_response"


def test_generation_relay_replaces_authorization_and_drops_the_query(
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def build_request(self, method: str, url: str, **kwargs) -> httpx.Request:
            captured["request"] = httpx.Request(method, url, **kwargs)
            return captured["request"]  # type: ignore[return-value]

        async def send(self, request: httpx.Request, *, stream: bool) -> httpx.Response:
            captured["stream"] = stream
            return httpx.Response(
                200,
                json={
                    "object": "response",
                    "model": "resolved-model",
                    "usage": {"input_tokens": 5, "output_tokens": 3},
                },
                headers={
                    "content-type": "application/json",
                    "x-request-id": "upstream-1",
                },
                request=request,
            )

    async def no_redis():
        return None

    recorded: dict[str, object] = {}
    admission_queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "_get_relay_http_client", FakeClient)
    monkeypatch.setattr(
        relay_service,
        "_get_admission_queue",
        lambda: admission_queue,
    )
    monkeypatch.setattr(
        relay_service,
        "record_usage_safely",
        lambda **kwargs: recorded.update(kwargs),
    )
    monkeypatch.setattr(
        ai_api_settings, "ai_api_base_url", "http://litellm.internal:4000"
    )
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")

    request = _request(
        body=json.dumps({"model": "gpt-oss-20B", "input": "hello"}).encode(),
        headers=[
            (b"content-type", b"application/json"),
            (b"authorization", b"Bearer ccai_user_key"),
        ],
        query=b"model=another-model&include=usage",
    )
    user = _student()
    credential = SimpleNamespace(
        id="credential-1",
        request_id="request-1",
    )

    async def invoke():
        response = await ai_proxy._relay_generation(
            endpoint="responses",
            request=request,
            user_and_credential=(user, credential),
        )

        async def send(_message):
            return None

        await response(request.scope, request.receive, send)
        return response

    response = asyncio.run(invoke())

    outbound = captured["request"]
    assert isinstance(outbound, httpx.Request)
    assert str(outbound.url) == "http://litellm.internal:4000/v1/responses"
    assert outbound.headers["authorization"] == "Bearer restricted-service-key"
    assert outbound.headers["x-request-id"]
    # 使用者金鑰不能出現在任何出站標頭值裡（`in headers.values()` 只比對整個值）。
    assert all("ccai_user_key" not in value for value in outbound.headers.values())
    # 實際送出的 authorization 標頭只能有一把服務金鑰。
    assert [
        value
        for name, value in outbound.headers.raw
        if name.lower() == b"authorization"
    ] == [b"Bearer restricted-service-key"]
    assert b"ccai_user_key" not in outbound.content
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "upstream-1"
    assert recorded["request_type"] == "response"
    assert recorded["input_tokens"] == 5
    assert recorded["output_tokens"] == 3
    assert recorded["usage_reported"] is True
    assert recorded["response_model"] == "resolved-model"
    assert recorded["request_id"] == outbound.headers["x-request-id"]
    assert recorded["upstream_request_id"] == "upstream-1"
    assert admission_queue.active == 0


def test_embeddings_relay_forwards_and_records_input_tokens(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def build_request(self, method: str, url: str, **kwargs) -> httpx.Request:
            captured["request"] = httpx.Request(method, url, **kwargs)
            return captured["request"]  # type: ignore[return-value]

        async def send(self, request: httpx.Request, *, stream: bool) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "model": "BIRC-Embedding",
                    "data": [
                        {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}
                    ],
                    "usage": {"prompt_tokens": 4, "total_tokens": 4},
                },
                headers={"content-type": "application/json"},
                request=request,
            )

    async def no_redis():
        return None

    recorded: dict[str, object] = {}
    admission_queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "_get_relay_http_client", FakeClient)
    monkeypatch.setattr(relay_service, "_get_admission_queue", lambda: admission_queue)
    monkeypatch.setattr(
        relay_service, "record_usage_safely", lambda **kwargs: recorded.update(kwargs)
    )
    monkeypatch.setattr(
        ai_api_settings, "ai_api_base_url", "http://litellm.internal:4000"
    )
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")

    request = _request(
        body=json.dumps(
            {"model": "BIRC-Embedding", "input": "hello", "encoding_format": "float"}
        ).encode(),
        headers=[
            (b"content-type", b"application/json"),
            (b"authorization", b"Bearer ccai_user_key"),
        ],
    )
    credential = SimpleNamespace(
        id="credential-1",
        request_id="request-1",
    )

    async def invoke():
        response = await ai_proxy.embeddings(
            request=request,
            user_and_credential=(_student(), credential),
        )

        async def send(_message):
            return None

        await response(request.scope, request.receive, send)
        return response

    response = asyncio.run(invoke())

    outbound = captured["request"]
    assert isinstance(outbound, httpx.Request)
    assert str(outbound.url) == "http://litellm.internal:4000/v1/embeddings"
    assert outbound.headers["authorization"] == "Bearer restricted-service-key"
    assert json.loads(outbound.content)["encoding_format"] == "float"
    assert response.status_code == 200
    assert recorded["request_type"] == "embedding"
    assert recorded["input_tokens"] == 4
    assert recorded["output_tokens"] == 0
    assert recorded["usage_reported"] is True
    assert admission_queue.active == 0


def test_decisions_relay_forwards_and_records_usage(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def build_request(self, method: str, url: str, **kwargs) -> httpx.Request:
            captured["request"] = httpx.Request(method, url, **kwargs)
            return captured["request"]  # type: ignore[return-value]

        async def send(self, request: httpx.Request, *, stream: bool) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "model": "decision-upstream",
                    "answers": [{"index": 0, "answer": "yes"}],
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 1,
                        "total_tokens": 13,
                    },
                },
                headers={"content-type": "application/json"},
                request=request,
            )

    async def no_redis():
        return None

    recorded: dict[str, object] = {}
    admission_queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "_get_relay_http_client", FakeClient)
    monkeypatch.setattr(relay_service, "_get_admission_queue", lambda: admission_queue)
    monkeypatch.setattr(
        relay_service, "record_usage_safely", lambda **kwargs: recorded.update(kwargs)
    )
    monkeypatch.setattr(
        ai_api_settings, "ai_api_base_url", "http://litellm.internal:4000"
    )
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")

    body = {
        "model": "decision-model",
        "input": "The sky is blue.",
        "questions": [{"type": "boolean", "instructions": "Is the sky blue?"}],
    }
    request = _request(
        body=json.dumps(body).encode(),
        headers=[
            (b"content-type", b"application/json"),
            (b"authorization", b"Bearer ccai_user_key"),
        ],
    )
    credential = SimpleNamespace(id="credential-1", request_id="request-1")

    async def invoke():
        response = await ai_proxy.decisions(
            request=request,
            user_and_credential=(_student(), credential),
        )

        async def send(_message):
            return None

        await response(request.scope, request.receive, send)
        return response

    response = asyncio.run(invoke())

    outbound = captured["request"]
    assert isinstance(outbound, httpx.Request)
    assert str(outbound.url) == "http://litellm.internal:4000/v1/decisions"
    assert outbound.headers["authorization"] == "Bearer restricted-service-key"
    assert json.loads(outbound.content) == body
    assert response.status_code == 200
    assert recorded["request_type"] == "decision"
    assert recorded["stream"] is False
    assert recorded["input_tokens"] == 12
    assert recorded["output_tokens"] == 1
    assert recorded["usage_reported"] is True
    assert recorded["response_model"] == "decision-upstream"
    assert admission_queue.active == 0


@pytest.mark.parametrize("handler", ["embeddings", "decisions"])
@pytest.mark.parametrize("stream", [True, "true", 1])
def test_non_streaming_endpoints_reject_stream_before_relaying(
    monkeypatch, handler: str, stream: object
) -> None:
    async def no_redis():
        return None

    async def fail_relay(**_kwargs):
        raise AssertionError("stream request must not be relayed")

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "relay_generation", fail_relay)
    request = _request(
        body=json.dumps({"model": "m", "input": "x", "stream": stream}).encode(),
        headers=[(b"content-type", b"application/json")],
    )
    credential = SimpleNamespace(id="credential-1", request_id="request-1")

    response = asyncio.run(
        getattr(ai_proxy, handler)(
            request=request, user_and_credential=(_student(), credential)
        )
    )

    assert response.status_code == 400
    assert json.loads(response.body)["error"]["code"] == "stream_not_supported"


@pytest.mark.parametrize("handler", ["embeddings", "decisions"])
@pytest.mark.parametrize("extra", [{}, {"stream": False}, {"stream": None}])
def test_non_streaming_endpoints_accept_absent_or_false_stream(
    monkeypatch, handler: str, extra: dict[str, object]
) -> None:
    async def no_redis():
        return None

    relayed: dict[str, object] = {}

    async def fake_relay(**kwargs):
        relayed.update(kwargs)
        kwargs["release_in_progress"]()
        return Response(status_code=200)

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "relay_generation", fake_relay)
    request = _request(
        body=json.dumps({"model": "m", "input": "x", **extra}).encode(),
        headers=[(b"content-type", b"application/json")],
    )
    credential = SimpleNamespace(id="credential-1", request_id="request-1")

    response = asyncio.run(
        getattr(ai_proxy, handler)(
            request=request, user_and_credential=(_student(), credential)
        )
    )

    assert response.status_code == 200
    assert relayed["endpoint"] == handler


@pytest.mark.parametrize("is_stream", [True, False])
def test_only_stream_responses_disable_proxy_buffering(
    monkeypatch, is_stream: bool
) -> None:
    """串流回應要叫主系統 nginx 別緩衝，否則 SSE 會被攢成一大塊才送出。"""

    class FakeClient:
        def build_request(self, method: str, url: str, **kwargs) -> httpx.Request:
            return httpx.Request(method, url, **kwargs)

        async def send(self, request: httpx.Request, *, stream: bool) -> httpx.Response:
            if stream:
                return httpx.Response(
                    200,
                    content=b"data: [DONE]\n\n",
                    headers={"content-type": "text/event-stream"},
                    request=request,
                )
            return httpx.Response(
                200,
                json={"object": "chat.completion", "model": "m"},
                request=request,
            )

    async def no_redis():
        return None

    admission_queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay_service, "_get_relay_http_client", FakeClient)
    monkeypatch.setattr(relay_service, "_get_admission_queue", lambda: admission_queue)
    monkeypatch.setattr(relay_service, "record_usage_safely", lambda **_kwargs: None)

    request = _request(
        body=json.dumps({"model": "m", "messages": [], "stream": is_stream}).encode(),
        headers=[(b"content-type", b"application/json")],
    )
    response = asyncio.run(
        ai_proxy._relay_generation(
            endpoint="chat/completions",
            request=request,
            user_and_credential=(
                _student(),
                SimpleNamespace(
                    id="credential-1",
                    request_id="request-1",
                ),
            ),
        )
    )

    assert response.status_code == 200
    if is_stream:
        assert response.headers["x-accel-buffering"] == "no"
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["content-type"].startswith("text/event-stream")
    else:
        assert "x-accel-buffering" not in response.headers


@pytest.mark.asyncio
async def test_upstream_connection_error_releases_admission_slot(
    monkeypatch,
) -> None:
    class FailingClient:
        def build_request(self, method: str, url: str, **kwargs) -> httpx.Request:
            return httpx.Request(method, url, **kwargs)

        async def send(self, request: httpx.Request, *, stream: bool) -> httpx.Response:
            raise httpx.ConnectError("offline", request=request)

    queue = relay_service.AdmissionQueue(wait_timeout_seconds=1)
    monkeypatch.setattr(relay_service, "_get_relay_http_client", FailingClient)
    monkeypatch.setattr(relay_service, "_get_admission_queue", lambda: queue)
    monkeypatch.setattr(
        relay_service,
        "record_usage_safely",
        lambda **_kwargs: None,
    )

    response = await relay_service.relay_generation(
        endpoint="chat/completions",
        request=_request(),
        payload={"model": "model"},
        model_name="model",
        user=SimpleNamespace(id="user-1"),
        credential=SimpleNamespace(id="credential-1"),
    )

    assert response.status_code == 503
    assert queue.active == 0


@pytest.mark.asyncio
async def test_generation_returns_503_when_admission_queue_is_full(
    monkeypatch,
) -> None:
    # 整體同時進行數（排隊＋處理中）已滿
    queue = relay_service.AdmissionQueue(wait_timeout_seconds=1, max_in_progress=1)
    queue.reserve(queue.ticket())
    monkeypatch.setattr(relay_service, "_get_admission_queue", lambda: queue)
    monkeypatch.setattr(relay_service, "record_usage_safely", lambda **_kwargs: None)

    response = await relay_service.relay_generation(
        endpoint="chat/completions",
        request=_request(),
        payload={"model": "model"},
        model_name="model",
        user=SimpleNamespace(id="user-1"),
        credential=SimpleNamespace(id="credential-1"),
    )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert json.loads(response.body)["error"]["code"] == "server_busy"
