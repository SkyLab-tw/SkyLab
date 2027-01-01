"""Tests for app.core.request_context — context var + ASGI middleware.

Covers IP / user-agent extraction precedence:
- X-Real-IP > X-Forwarded-For (last/trusted hop) > socket peer
  (never the first XFF hop — that value is client-supplied and spoofable)
- User-Agent header truncated to 512 chars
"""

from __future__ import annotations

import pytest

from app.core.request_context import (
    RequestContextMiddleware,
    _extract_client_ip,
    _extract_user_agent,
    get_request_context,
    resolve_request_id,
)

# ─── Pure helpers ────────────────────────────────────────────────────────────


def test_extract_client_ip_uses_xff_last_hop_when_no_real_ip() -> None:
    # Without X-Real-IP, only the LAST XFF hop is trustworthy (appended by our
    # own nginx); the spoofable leading hops must never be returned.
    headers = [
        (b"x-forwarded-for", b"203.0.113.42, 10.0.0.1, 10.0.0.2"),
    ]
    assert _extract_client_ip(headers, "127.0.0.1") == "10.0.0.2"


def test_extract_client_ip_falls_back_to_socket_peer() -> None:
    assert _extract_client_ip([], "127.0.0.1") == "127.0.0.1"


def test_extract_user_agent_truncates_to_512_chars() -> None:
    long_ua = "X" * 1000
    headers = [(b"user-agent", long_ua.encode())]
    result = _extract_user_agent(headers)
    assert result is not None
    assert len(result) == 512


# ─── Request ID ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "incoming",
    [None, "", "short", "has space in it", "line\nbreak-0123456789", "x" * 65],
)
def test_resolve_request_id_replaces_invalid_values(incoming: str | None) -> None:
    generated = resolve_request_id(incoming)
    assert generated != incoming
    assert len(generated) == 32


async def _run_http(
    headers: list[tuple[bytes, bytes]],
) -> tuple[str | None, list[tuple[bytes, bytes]]]:
    seen: dict[str, str | None] = {}
    sent: list[dict] = []

    async def downstream(scope, receive, send):
        seen["request_id"] = get_request_context().request_id
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-request-id", b"downstream-should-be-replaced")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    mw = RequestContextMiddleware(downstream)
    scope = {"type": "http", "headers": headers, "client": ("127.0.0.1", 1)}
    await mw(scope, receive, send)  # type: ignore[arg-type]
    start = next(m for m in sent if m["type"] == "http.response.start")
    return seen["request_id"], start["headers"]


async def test_middleware_propagates_request_id_to_context_and_response() -> None:
    request_id, headers = await _run_http([(b"x-request-id", b"abcdef0123456789")])

    assert request_id == "abcdef0123456789"
    assert [v for k, v in headers if k == b"x-request-id"] == [b"abcdef0123456789"]


@pytest.mark.asyncio
async def test_middleware_logs_unhandled_exception_before_reset_and_reraises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def downstream(scope, receive, send):
        raise KeyError("boom")

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        pass

    mw = RequestContextMiddleware(downstream)
    scope = {
        "type": "http",
        "headers": [(b"x-request-id", b"abcdef0123456789")],
        "client": ("127.0.0.1", 1),
    }
    with caplog.at_level("ERROR", logger="app.core.request_context"):
        with pytest.raises(KeyError, match="boom"):
            await mw(scope, receive, send)  # type: ignore[arg-type]

    # 例外仍要往外傳給 ServerErrorMiddleware；但 reset 之前已記一筆，
    # JsonFormatter 會從當時的 ContextVar 帶上 request_id。
    assert any(
        record.levelname == "ERROR" and "abcdef0123456789" in record.getMessage()
        for record in caplog.records
    )
    assert scope["state"]["request_id"] == "abcdef0123456789"
    assert get_request_context().ip_address is None


async def test_middleware_sets_context_for_websocket_without_touching_send() -> None:
    seen: dict[str, str | None] = {}

    async def downstream(scope, receive, send):
        ctx = get_request_context()
        seen["ip"] = ctx.ip_address
        seen["request_id"] = ctx.request_id
        seen["send_is_original"] = send is original_send

    async def original_send(message):
        pass

    mw = RequestContextMiddleware(downstream)
    scope = {
        "type": "websocket",
        "headers": [(b"x-real-ip", b"198.51.100.7")],
        "client": ("127.0.0.1", 1),
    }
    await mw(scope, None, original_send)  # type: ignore[arg-type]

    assert seen["ip"] == "198.51.100.7"
    assert seen["request_id"]
    assert seen["send_is_original"] is True
