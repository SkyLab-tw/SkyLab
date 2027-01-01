"""放行後的保活：30 秒內有回應照舊；超過就先回 200 再保活，直到結果出來。

時間常數縮成毫秒級，不真的等 30 秒。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.services.llm_gateway import relay_service as relay
from tests import test_ai_proxy_queue as helpers
from tests.test_ai_proxy_queue import request

runtime = helpers.runtime

AFTER = 0.05
INTERVAL = 0.03
UPSTREAM_JSON = {
    "id": "chatcmpl-1",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
}
SSE_BODY = [
    b'data: {"choices":[{"delta":{"content":"o"}}]}\n\n',
    b'data: {"choices":[{"delta":{"content":"k"}}],'
    b'"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n',
    b"data: [DONE]\n\n",
]


@pytest.fixture(autouse=True)
def fast_keepalive(monkeypatch):
    monkeypatch.setattr(relay, "AI_PROXY_KEEPALIVE_AFTER_SECONDS", AFTER)
    monkeypatch.setattr(relay, "AI_PROXY_KEEPALIVE_INTERVAL_SECONDS", INTERVAL)


async def relay_once(req, *, stream: bool):
    return await relay.relay_generation(
        endpoint="chat/completions",
        request=req,
        payload={
            "model": "A",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": stream,
        },
        model_name="A",
        user=SimpleNamespace(id="user"),
        credential=SimpleNamespace(id="key"),
    )


async def deliver(response, req):
    sent = []

    async def send(message):
        sent.append(message)

    await response(req.scope, req.receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    bodies = [m.get("body", b"") for m in sent if m["type"] == "http.response.body"]
    headers = {k.decode(): v.decode() for k, v in start["headers"]}
    return start["status"], headers, bodies


class SSEStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        for chunk in SSE_BODY:
            yield chunk


def client_for(handle):
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def without_sse_comments(body: bytes) -> bytes:
    return body.replace(relay.SSE_KEEPALIVE, b"")


@pytest.mark.parametrize("status", [200, 400])
async def test_fast_nonstream_is_byte_identical(monkeypatch, runtime, status):
    """30 秒內完成：狀態碼、本文都照舊，沒有前導換行。"""
    # 快速路徑不該依賴毫秒級門檻：行程一停頓就誤判成慢路徑。用足夠大的
    # 門檻，讓這支只驗證回應內容，不驗證計時。
    monkeypatch.setattr(relay, "AI_PROXY_KEEPALIVE_AFTER_SECONDS", 30.0)
    _admission, records = runtime

    async def handle(req):
        return httpx.Response(status, request=req, json=UPSTREAM_JSON)

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=False)
        assert isinstance(response, relay.RelayResponse)
        code, _headers, bodies = await deliver(response, req)
    assert code == status
    body = b"".join(bodies)
    assert not body.startswith(relay.JSON_KEEPALIVE)
    if status == 200:
        assert json.loads(body) == UPSTREAM_JSON
    assert len(records) == 1


async def test_fast_stream_is_byte_identical(monkeypatch, runtime):
    # 同 test_fast_nonstream_is_byte_identical：快速路徑用大門檻，不靠計時。
    monkeypatch.setattr(relay, "AI_PROXY_KEEPALIVE_AFTER_SECONDS", 30.0)

    async def handle(req):
        return httpx.Response(200, request=req, stream=SSEStream())

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=True)
        assert isinstance(response, relay.RelayStreamingResponse)
        code, _headers, bodies = await deliver(response, req)
    assert code == 200 and b"".join(bodies) == b"".join(SSE_BODY)


async def test_slow_nonstream_sends_200_then_newlines_then_json(monkeypatch, runtime):
    admission, records = runtime

    async def handle(req):
        await asyncio.sleep(AFTER + INTERVAL * 3)
        return httpx.Response(200, request=req, json=UPSTREAM_JSON)

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=False)
        assert isinstance(response, relay.RelayKeepAliveResponse)
        code, headers, bodies = await deliver(response, req)
    assert code == 200
    assert headers["content-type"] == "application/json"
    assert headers["x-accel-buffering"] == "no"
    assert "content-length" not in headers
    keepalives = [b for b in bodies if b == relay.JSON_KEEPALIVE]
    assert len(keepalives) >= 2
    assert json.loads(b"".join(bodies)) == UPSTREAM_JSON
    assert records[0]["record_status"] == "success"
    assert records[0]["output_tokens"] == 1
    assert admission.active == admission.waiting == 0


async def test_slow_nonstream_upstream_error_becomes_error_body(monkeypatch, runtime):
    """200 已送出，之後的上游錯誤放在本文。"""
    _admission, records = runtime

    async def handle(req):
        await asyncio.sleep(AFTER + INTERVAL)
        return httpx.Response(500, request=req, json={"error": {"message": "boom"}})

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=False)
        code, _headers, bodies = await deliver(response, req)
    assert code == 200
    assert "error" in json.loads(b"".join(bodies))
    assert records[0]["record_status"] == "error"
    assert records[0]["error_message"] == "upstream_http_500"


@pytest.mark.parametrize("status", [429, 400])
async def test_slow_stream_upstream_error_event_carries_status(
    monkeypatch, runtime, status
):
    """保活已回 200 後上游才回 429／4xx：SSE 錯誤事件要帶原始狀態碼。"""
    _admission, records = runtime

    async def handle(req):
        await asyncio.sleep(AFTER + INTERVAL)
        return httpx.Response(status, request=req, json={"error": {"message": "boom"}})

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=True)
        assert isinstance(response, relay.RelayKeepAliveResponse)
        code, _headers, bodies = await deliver(response, req)
    assert code == 200
    event = without_sse_comments(b"".join(bodies))
    assert event.startswith(b"data: ") and event.endswith(b"\n\n")
    error = json.loads(event[len(b"data: ") :])["error"]
    assert error == {
        "message": "The model service rejected this request.",
        "type": "api_error",
        "param": None,
        "code": "upstream_error",
        "status": status,
    }
    assert records[0]["record_status"] == "error"
    assert records[0]["error_message"] == f"upstream_http_{status}"


async def test_slow_stream_headers_get_sse_keepalive(monkeypatch, runtime):
    """長 prompt：上游很久才回 headers。"""
    _admission, records = runtime

    async def handle(req):
        await asyncio.sleep(AFTER + INTERVAL * 2)
        return httpx.Response(200, request=req, stream=SSEStream())

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=True)
        assert isinstance(response, relay.RelayKeepAliveResponse)
        code, headers, bodies = await deliver(response, req)
    body = b"".join(bodies)
    assert code == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert body.startswith(relay.SSE_KEEPALIVE)
    assert without_sse_comments(body) == b"".join(SSE_BODY)
    assert records[0]["record_status"] == "success"


async def test_slow_tokens_get_sse_keepalive_between_chunks(monkeypatch, runtime):
    """慢速模型：兩個 chunk 之間超過保活間隔。"""
    _admission, records = runtime

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in SSE_BODY:
                yield chunk
                await asyncio.sleep(INTERVAL * 2.5)

    async def handle(req):
        return httpx.Response(200, request=req, stream=Body())

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=True)
        assert isinstance(response, relay.RelayStreamingResponse)
        _code, _headers, bodies = await deliver(response, req)
    body = b"".join(bodies)
    assert body.count(relay.SSE_KEEPALIVE) >= 2 * (len(SSE_BODY) - 1)
    assert without_sse_comments(body) == b"".join(SSE_BODY)
    assert records[0]["record_status"] == "success"


async def test_keepalive_does_not_split_an_event_split_across_chunks(
    monkeypatch, runtime
):
    """事件被切成兩半、中間停頓超過保活間隔時，保活不可黏進半行。"""
    _admission, records = runtime
    first, rest = (
        b'data: {"choices":[{"del',
        b'ta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
    )

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield first
            await asyncio.sleep(INTERVAL * 2.5)
            yield rest

    async def handle(req):
        return httpx.Response(200, request=req, stream=Body())

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=True)
        assert isinstance(response, relay.RelayStreamingResponse)
        _code, _headers, bodies = await deliver(response, req)
    body = b"".join(bodies)
    assert relay.SSE_KEEPALIVE not in body
    assert body == first + rest
    # 用戶端逐事件解析時，JSON 仍然完整。
    events = [part for part in body.split(b"\n\n") if part]
    assert (
        json.loads(events[0][len(b"data: ") :])["choices"][0]["delta"]["content"]
        == "ok"
    )
    assert records[0]["record_status"] == "success"


@pytest.mark.parametrize("stream", [False, True])
async def test_generation_limit_ends_kept_alive_request(monkeypatch, runtime, stream):
    admission, records = runtime
    monkeypatch.setattr(relay, "AI_PROXY_GENERATION_TIMEOUT_SECONDS", AFTER * 4)
    cancelled = asyncio.Event()

    async def handle(_req):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, _ = request()
        response = await relay_once(req, stream=stream)
        assert isinstance(response, relay.RelayKeepAliveResponse)
        code, _headers, bodies = await deliver(response, req)
    body = b"".join(bodies)
    assert code == 200
    if stream:
        event = without_sse_comments(body)
        assert event.startswith(b"data: ") and event.endswith(b"\n\n")
        error = json.loads(event[len(b"data: ") :])
    else:
        error = json.loads(body)
    assert error["error"]["code"] == "upstream_unavailable"
    assert records[0]["error_message"] == "generation_timeout"
    assert cancelled.is_set()
    assert admission.active == admission.waiting == 0


async def test_disconnect_while_kept_alive_stops_upstream(monkeypatch, runtime):
    admission, records = runtime
    cancelled = asyncio.Event()

    async def handle(_req):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with client_for(handle) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        req, messages = request()
        response = await relay_once(req, stream=False)
        assert isinstance(response, relay.RelayKeepAliveResponse)
        task = asyncio.create_task(deliver(response, req))
        await asyncio.sleep(INTERVAL * 2)
        messages.put_nowait({"type": "http.disconnect"})
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    assert cancelled.is_set()
    assert len(records) == 1
    assert records[0]["error_message"] == "client_disconnected"
    assert admission.active == admission.waiting == len(admission._retained) == 0


async def test_queue_wait_does_not_start_keepalive():
    """排隊不算：還沒放行就不保活，排隊被拒仍是原本的狀態碼。"""
    observation = relay.RelayObservation(
        SimpleNamespace(id="user"),
        SimpleNamespace(id="key"),
        "A",
        "chat_completion",
        "req",
        0.0,
        None,  # type: ignore[arg-type]
        False,
    )
    rejected = relay.Response(status_code=503)

    async def queued() -> relay.Response:
        await asyncio.sleep(AFTER * 3)
        return rejected

    attempts = asyncio.create_task(queued())
    assert await relay._response_or_keepalive(attempts, observation) is rejected
