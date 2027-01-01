"""Backend scheduling, retry and real ASGI disconnect tests; no DB/live model."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import ClientDisconnect, Request

from app.api.routes import ai_proxy
from app.services.llm_gateway import relay_service as relay
from app.services.monitoring import ai_metrics


async def settle(predicate) -> None:
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate()


class Clock:
    value = 0.0

    def __call__(self):
        return self.value


def queue(
    *,
    clock=time.monotonic,
    timeout=1,
    capacity=6_000_000,
    max_in_progress=300,
):
    return relay.AdmissionQueue(
        wait_timeout_seconds=timeout,
        max_in_progress=max_in_progress,
        capacity=lambda _model: capacity,
        clock=clock,
    )


class BatchedRecords:
    """排隊被拒改走批次緩衝；轉成逐筆入帳的欄位名稱，讓測試用同一份 records 檢查。"""

    def __init__(self, records):
        self.records = records

    def add(self, row):
        self.records.append({**row, "record_status": row["status"], "batched": True})
        return True


@pytest.fixture
def runtime(monkeypatch):
    records = []
    admission = queue()

    async def catalogue():
        return {"A", "B"}

    async def record(**kwargs):
        records.append(kwargs)

    monkeypatch.setattr(relay, "public_models", catalogue)
    monkeypatch.setattr(relay, "record_usage_in_threadpool", record)
    monkeypatch.setattr(relay, "get_rejection_buffer", lambda: BatchedRecords(records))
    monkeypatch.setattr(relay, "_get_admission_queue", lambda: admission)
    ai_metrics.remember_models(["A", "B"])
    return admission, records


def request(*, payload=None):
    messages = asyncio.Queue()
    messages.put_nowait(
        {
            "type": "http.request",
            "body": json.dumps(payload or {}).encode(),
            "more_body": False,
        }
    )
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/ai-proxy/chat/completions",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-request-id", b"campus-id"),
        ],
        "server": ("testserver", 80),
        "client": ("testclient", 5000),
        "asgi": {"version": "3.0", "spec_version": "2.4"},
    }
    return Request(scope, messages.get), messages


async def generation(req, *, model="A", stream=False):
    response = await relay.relay_generation(
        endpoint="chat/completions",
        request=req,
        payload={
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": stream,
        },
        model_name=model,
        user=SimpleNamespace(id="user"),
        credential=SimpleNamespace(id="key"),
    )
    if not isinstance(response, relay.RelayStreamingResponse):
        await consume(response, req)
    return response


async def consume(response, req):
    sent = []

    async def send(message):
        sent.append(message)

    await response(req.scope, req.receive, send)
    return b"".join(message.get("body", b"") for message in sent)


def limited(
    req,
    *,
    after="0",
    message="Model rate limit exceeded. RPM limit=10, current usage=11",
):
    return httpx.Response(
        429,
        request=req,
        headers={"retry-after": after},
        json={"error": {"message": message}},
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2", 2),
        ("0", 0),
        ("-1", None),
        ("nan", None),
        ("inf", None),
        ("invalid", None),
        (None, None),
    ],
)
def test_retry_after_seconds(value, expected):
    assert relay.retry_after_seconds(value) == expected


def test_retry_after_http_date(monkeypatch):
    monkeypatch.setattr(relay.time, "time", lambda: 1000)
    date = format_datetime(datetime.fromtimestamp(1012, timezone.utc), usegmt=True)
    assert relay.retry_after_seconds(date) == 12


@pytest.mark.parametrize(
    "message",
    [
        "Rate limit exceeded for key",
        "Team budget exceeded",
        "provider quota exceeded",
        "Model rate limit exceeded. TPM limit=10, current usage=11",
        "untrusted: Model rate limit exceeded. RPM limit=10, current usage=11",
    ],
)
def test_unconfirmed_or_non_rpm_limits_are_not_retried(message):
    assert (
        relay.recoverable_model_limit(
            json.dumps({"error": {"message": message}}).encode()
        )
        is None
    )


@pytest.mark.parametrize(
    "message,reason",
    [
        (
            "litellm.RateLimitError: Model rate limit exceeded. RPM limit=10, current usage=11",
            "model_rpm",
        ),
        (
            "Deployment over user-defined ratelimit. rpm limit=10. current usage=11. id=x, model_group=A",
            "model_rpm",
        ),
        (
            "Deployment has all max_parallel_requests slots in use. Deployment model_group=A",
            "model_parallel",
        ),
    ],
)
def test_known_pre_call_limit_signatures(message, reason):
    assert (
        relay.recoverable_model_limit(
            json.dumps({"error": {"message": message}}).encode()
        )
        == reason
    )


async def test_renamed_model_shares_the_queue_of_its_new_name(monkeypatch, runtime):
    # 改名過渡期：舊名稱排正式名稱的佇列，但送給 LiteLLM 與用量紀錄仍是請求寫的名稱
    admission, records = runtime
    monkeypatch.setattr(relay.model_capacity, "canonical", {"B": "A"})
    sent, queues = [], []

    async def handle(req):
        sent.append(json.loads(req.content)["model"])
        queues.append({name: state.active for name, state in admission._models.items()})
        return httpx.Response(200, request=req, json={"model": "A", "usage": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        for model in ("B", "A"):
            req, _ = request()
            assert (await generation(req, model=model)).status_code == 200

    assert sent == ["B", "A"]
    assert queues == [{"A": 1}, {"A": 1}]
    assert [record["model_name"] for record in records] == ["B", "A"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["A", "other"])
async def test_429_retry_preserves_payload_model_request_id_and_records_once(
    monkeypatch, runtime, stream, model
):
    admission, records = runtime
    attempts = []
    responses = []

    async def catalogue():
        return {"A", "B", "other"}

    monkeypatch.setattr(relay, "public_models", catalogue)

    class SSE(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"usage":{"prompt_tokens":2,"completion_tokens":1}}\n\ndata: [DONE]\n\n'

    async def handle(req):
        attempts.append(req)
        if len(attempts) < 3:
            result = limited(req)
        elif stream:
            result = httpx.Response(
                200,
                request=req,
                headers={"content-type": "text/event-stream"},
                stream=SSE(),
            )
        else:
            result = httpx.Response(
                200,
                request=req,
                json={
                    "model": "A",
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            )
        responses.append(result)
        return result

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await generation(req, stream=stream, model=model)
        assert response.status_code == 200
        if stream:
            assert not records
            assert b"[DONE]" in await consume(response, req)
        assert len(attempts) == 3 and all(r.is_closed for r in responses)
    assert len({r.content for r in attempts}) == 1
    assert all(r.headers["x-request-id"] == "campus-id" for r in attempts)
    assert all(json.loads(r.content)["model"] == model for r in attempts)
    assert len(records) == 1 and records[0]["record_status"] == "success"
    assert records[0]["input_tokens"] == 2
    assert records[0]["stream"] is stream
    assert admission.active == admission.waiting == 0


async def test_account_quota_consumed_once_for_internal_retries(monkeypatch, runtime):
    _, records = runtime
    counts = {"limiter": 0, "upstream": 0}

    async def limiter(**_kwargs):
        counts["limiter"] += 1

    async def no_settings(_runner):
        return None

    monkeypatch.setattr(
        ai_proxy.quota_service.ai_quota_config_cache, "get", no_settings
    )
    monkeypatch.setattr(
        ai_proxy.quota_service.ai_model_limits_cache, "get", no_settings
    )

    async def handle(req):
        counts["upstream"] += 1
        return (
            limited(req)
            if counts["upstream"] == 1
            else httpx.Response(200, request=req, json={"model": "A"})
        )

    monkeypatch.setattr(ai_proxy, "_consume_points", limiter)
    student = SimpleNamespace(
        id="user",
        role="student",
        ai_rpm_override=None,
        ai_max_in_progress_override=None,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request(payload={"model": "A", "messages": []})
        response = await ai_proxy._relay_generation(
            endpoint="chat/completions",
            request=req,
            user_and_credential=(student, SimpleNamespace(id="key")),
        )
        await consume(response, req)
    assert response.status_code == 200 and counts == {"limiter": 1, "upstream": 2}
    assert len(records) == 1


@pytest.mark.parametrize("outcome", ["json", "stream", "upstream_error"])
async def test_in_progress_slot_is_held_until_the_relay_finishes(
    monkeypatch, runtime, outcome
):
    _, records = runtime

    async def no_settings(_runner):
        return None

    async def allow(**_kwargs):
        return None

    monkeypatch.setattr(
        ai_proxy.quota_service.ai_quota_config_cache, "get", no_settings
    )
    monkeypatch.setattr(
        ai_proxy.quota_service.ai_model_limits_cache, "get", no_settings
    )
    monkeypatch.setattr(ai_proxy, "_consume_points", allow)
    monkeypatch.setattr(relay, "in_progress", relay.InProgressCounter())

    class SSE(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: [DONE]\n\n"

    async def handle(req):
        if outcome == "upstream_error":
            return httpx.Response(500, request=req, json={"error": "boom"})
        if outcome == "stream":
            return httpx.Response(
                200,
                request=req,
                headers={"content-type": "text/event-stream"},
                stream=SSE(),
            )
        return httpx.Response(200, request=req, json={"model": "A"})

    student = SimpleNamespace(
        id="user",
        role="student",
        ai_rpm_override=None,
        ai_max_in_progress_override=None,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request(
            payload={"model": "A", "messages": [], "stream": outcome == "stream"}
        )
        response = await ai_proxy._relay_generation(
            endpoint="chat/completions",
            request=req,
            user_and_credential=(student, SimpleNamespace(id="key")),
        )
        if outcome == "stream":
            assert relay.in_progress.count("user") == 1
        await consume(response, req)
    assert relay.in_progress.count("user") == 0
    assert len(records) == 1


@pytest.mark.parametrize(
    "model,message",
    [
        ("A", "Rate limit exceeded for service key"),
        ("unlisted", "Model rate limit exceeded. RPM limit=10, current usage=11"),
    ],
)
async def test_unknown_limit_or_model_keeps_sanitized_upstream_error(
    monkeypatch, runtime, model, message, caplog
):
    admission, records = runtime
    attempts = []

    async def handle(req):
        attempts.append(req)
        return limited(req, message=message + " secret-marker http://internal")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await generation(req, model=model)
    assert response.status_code == 429 and len(attempts) == len(records) == 1
    assert b"secret-marker" not in response.body and "secret-marker" not in caplog.text
    assert "unlisted" not in admission._models


@pytest.mark.parametrize(
    "phase", ["waiting", "nonstream_headers", "stream_headers", "nonstream_body"]
)
async def test_asgi_disconnect_cancels_waiter_or_upstream_and_records_once(
    monkeypatch, runtime, phase
):
    admission, records = runtime
    started = asyncio.Event()
    stopped = asyncio.Event()
    held = []
    if phase == "waiting":
        # 容量 1：放行後約 67 秒才放下一個，讓 generation 停在佇列中
        admission.capacity = lambda _model: 1
        held = [await admission.acquire(admission.ticket("A"))]

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            try:
                await asyncio.Event().wait()
                yield b"unused"
            finally:
                stopped.set()

    async def handle(req):
        if phase == "nonstream_body":
            return httpx.Response(200, request=req, stream=Body())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        raise AssertionError("upstream handler only ends by cancellation")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, messages = request()
        await req.body()
        task = asyncio.create_task(generation(req, stream=phase == "stream_headers"))
        if phase == "waiting":
            await settle(lambda: admission.waiting == 1)
        else:
            await asyncio.wait_for(started.wait(), 1)
        messages.put_nowait({"type": "http.disconnect"})
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    for lease in held:
        lease.release()
    assert admission.active == admission.waiting == 0
    assert len(records) == 1 and records[0]["record_status"] == "cancelled"
    if phase != "waiting":
        assert stopped.is_set()


async def test_stream_headers_send_disconnect_before_generator_starts_cleans_up(
    monkeypatch, runtime
):
    admission, records = runtime

    async def handle(req):
        return httpx.Response(200, request=req, content=b"data: [DONE]\n\n")

    async def broken_send(_message):
        raise OSError("client disconnected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await generation(req, stream=True)
        with pytest.raises(ClientDisconnect):
            await response(req.scope, req.receive, broken_send)
    assert admission.active == 0
    assert len(records) == 1 and records[0]["record_status"] == "cancelled"


@pytest.mark.parametrize("boundary", ["queue", "generation", "request"])
async def test_deadlines_are_distinct_and_never_reset_across_retry(
    monkeypatch, runtime, boundary
):
    admission, records = runtime
    monkeypatch.setattr(
        relay, "AI_PROXY_REQUEST_TIMEOUT_SECONDS", 0.04 if boundary == "request" else 1
    )
    monkeypatch.setattr(
        relay,
        "AI_PROXY_GENERATION_TIMEOUT_SECONDS",
        0.02 if boundary == "generation" else 1,
    )
    admission.wait_timeout_seconds = 0.02 if boundary == "queue" else 1
    attempts = []

    async def handle(req):
        attempts.append(req)
        return limited(req, after="10")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await generation(req)
    assert response.status_code == 503 and len(attempts) == 1
    assert len(records) == 1 and admission.waiting == admission.active == 0
    expected = "server_busy" if boundary == "queue" else "upstream_unavailable"
    assert json.loads(response.body)["error"]["code"] == expected
    # 對外代碼 generation 與 request 相同，入帳的 error_message 才是
    # 分辨重試冷卻由哪一層時限結束的證據。
    expected_error_message = {
        "queue": "queue_timeout",
        "generation": "generation_timeout",
        "request": "request_timeout",
    }[boundary]
    assert records[0]["error_message"] == expected_error_message


async def test_continuous_sse_cannot_evade_generation_deadline(monkeypatch, runtime):
    admission, records = runtime
    monkeypatch.setattr(relay, "AI_PROXY_GENERATION_TIMEOUT_SECONDS", 0.02)
    starts = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.001)
                yield b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'

    async def handle(req):
        starts.append(req)
        return httpx.Response(200, request=req, stream=Body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await generation(req, stream=True)
        content = await consume(response, req)
    assert content and len(starts) == 1 and response.status_code == 200
    # 到期時用戶端要收到錯誤事件，不要只看到截斷的內容就乾淨結束。
    error_events = [
        json.loads(part[len(b"data: ") :])
        for part in content.split(b"\n\n")
        if part.startswith(b"data: ") and b'"error"' in part
    ]
    assert error_events and error_events[-1]["error"]["code"] == "upstream_unavailable"
    assert records[0]["error_message"] == "generation_timeout"
    assert records[0]["record_status"] != "success"
    assert admission.active == 0
