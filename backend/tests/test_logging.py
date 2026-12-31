"""Tests for app.core.logging — JsonFormatter behaviour.

Pure unit tests; most exercise the formatter directly. The idempotency
test calls configure_logging() through a fixture that saves and restores
the global logging state.
"""

from __future__ import annotations

import json
import logging

import pytest

from app.core import logging as logging_module
from app.core.logging import JsonFormatter, WebSocketNoiseFilter, configure_logging
from app.core.request_context import (
    RequestContext,
    set_request_context,
)


@pytest.fixture
def formatter() -> JsonFormatter:
    return JsonFormatter()


def _make_record(
    *,
    name: str = "app.test",
    level: int = logging.INFO,
    msg: str = "hello",
    args: tuple = (),
    extra: dict | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name=name,
        level=level,
        pathname=__file__,
        lineno=10,
        msg=msg,
        args=args,
        exc_info=None,
    )
    if extra:
        for key, value in extra.items():
            setattr(record, key, value)
    return record


def test_formatter_emits_valid_json(formatter: JsonFormatter) -> None:
    record = _make_record(msg="ping")
    out = formatter.format(record)
    payload = json.loads(out)
    assert payload["message"] == "ping"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "app.test"
    assert "timestamp" in payload


def test_formatter_renders_message_args(formatter: JsonFormatter) -> None:
    record = _make_record(msg="hello %s", args=("world",))
    payload = json.loads(formatter.format(record))
    assert payload["message"] == "hello world"


def test_formatter_includes_extra_fields(formatter: JsonFormatter) -> None:
    record = _make_record(extra={"user_id": "abc-123", "vmid": 100})
    payload = json.loads(formatter.format(record))
    assert payload["user_id"] == "abc-123"
    assert payload["vmid"] == 100


def test_formatter_handles_non_json_serializable_extra(
    formatter: JsonFormatter,
) -> None:
    """Non-JSON-safe extras get repr()'d instead of crashing."""

    class Custom:
        def __repr__(self) -> str:
            return "<Custom!>"

    record = _make_record(extra={"obj": Custom()})
    payload = json.loads(formatter.format(record))
    assert payload["obj"] == "<Custom!>"


def test_formatter_attaches_request_context(formatter: JsonFormatter) -> None:
    set_request_context(
        RequestContext(ip_address="1.2.3.4", user_agent="pytest-ua/1.0"),
    )
    try:
        record = _make_record()
        payload = json.loads(formatter.format(record))
        assert payload["ip_address"] == "1.2.3.4"
        assert payload["user_agent"] == "pytest-ua/1.0"
    finally:
        # Reset for other tests
        set_request_context(RequestContext())


def test_formatter_omits_context_when_empty(formatter: JsonFormatter) -> None:
    set_request_context(RequestContext())
    record = _make_record()
    payload = json.loads(formatter.format(record))
    assert "ip_address" not in payload
    assert "user_agent" not in payload


def test_formatter_includes_exception_info(formatter: JsonFormatter) -> None:
    try:
        raise ValueError("kaboom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            name="app.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="failed",
            args=(),
            exc_info=sys.exc_info(),
        )
    payload = json.loads(formatter.format(record))
    assert payload["level"] == "ERROR"
    assert "ValueError" in payload["exception"]
    assert "kaboom" in payload["exception"]


def test_websocket_noise_filter_hides_successful_uvicorn_ws_logs() -> None:
    filter_ = WebSocketNoiseFilter()

    accepted = _make_record(
        name="uvicorn.error",
        msg='127.0.0.1:57100 - "WebSocket /ws/jobs?token=abc" [accepted]',
    )
    opened = _make_record(name="uvicorn.error", msg="connection open")
    error = _make_record(
        name="uvicorn.error",
        level=logging.ERROR,
        msg="WebSocket /ws/jobs failed",
    )

    assert filter_.filter(accepted) is False
    assert filter_.filter(opened) is False
    assert filter_.filter(error) is True


def test_websocket_noise_filter_strips_query_from_rejected_handshake() -> None:
    filter_ = WebSocketNoiseFilter()

    rejected = _make_record(
        name="uvicorn.error",
        msg='127.0.0.1:57100 - "WebSocket /ws/vnc/100?token=secret-token&vnc_ticket=ticket-1" 403',
    )

    assert filter_.filter(rejected) is True
    rendered = rejected.getMessage()
    assert "secret-token" not in rendered
    assert "ticket-1" not in rendered
    assert "/ws/vnc/100" in rendered
    assert "403" in rendered


def test_websocket_noise_filter_strips_query_from_args() -> None:
    filter_ = WebSocketNoiseFilter()

    record = _make_record(
        name="uvicorn.error",
        msg='"WebSocket %s" 403',
        args=("/ws/terminal/5?token=abc&vnc_ticket=xyz",),
    )

    assert filter_.filter(record) is True
    rendered = record.getMessage()
    assert "abc" not in rendered
    assert "xyz" not in rendered
    assert "/ws/terminal/5" in rendered


def test_websocket_noise_filter_strips_query_at_warning_level() -> None:
    filter_ = WebSocketNoiseFilter()

    record = _make_record(
        name="uvicorn.error",
        level=logging.WARNING,
        msg='WebSocket /ws/jobs?token=abc 403',
    )

    assert filter_.filter(record) is True
    assert "abc" not in record.getMessage()


def test_websocket_noise_filter_leaves_non_ws_message_alone() -> None:
    filter_ = WebSocketNoiseFilter()

    record = _make_record(
        name="uvicorn.error",
        msg='127.0.0.1:57100 - "GET /api/v1/users?token=abc" 200',
    )

    assert filter_.filter(record) is True
    assert record.getMessage() == '127.0.0.1:57100 - "GET /api/v1/users?token=abc" 200'


@pytest.fixture
def preserved_logging_state():
    """讓測試可以呼叫 configure_logging()，結束時把全域 logging 狀態還原。"""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    named = {}
    for name in ("uvicorn.access", "uvicorn.error", "httpx"):
        logger = logging.getLogger(name)
        named[name] = (logger.level, list(logger.filters))
    saved_state = dict(logging_module._configure_state)
    logging_module._configure_state["configured"] = False
    try:
        yield
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
        for name, (level, filters) in named.items():
            logger = logging.getLogger(name)
            logger.setLevel(level)
            logger.filters[:] = filters
        logging_module._configure_state.clear()
        logging_module._configure_state.update(saved_state)


def test_configure_logging_is_idempotent(preserved_logging_state) -> None:
    """第二次呼叫不得換掉 handler、改層級或再疊一個 filter。"""
    configure_logging(level="WARNING", json_output=False, file_enabled=False)
    root = logging.getLogger()
    handlers_after_first = list(root.handlers)
    assert root.level == logging.WARNING
    error_logger = logging.getLogger("uvicorn.error")
    filters_after_first = len(error_logger.filters)
    assert logging_module._configure_state["configured"] is True

    configure_logging(level="DEBUG", json_output=True, file_enabled=False)

    assert root.handlers == handlers_after_first
    assert all(
        installed is original
        for installed, original in zip(
            root.handlers, handlers_after_first, strict=True
        )
    )
    assert root.level == logging.WARNING
    assert len(error_logger.filters) == filters_after_first
