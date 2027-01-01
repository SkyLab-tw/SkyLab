"""Coverage for app.core request_context / config / i18n / sentry / logging / db / authorizers / metrics."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
import warnings
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.core import db as core_db
from app.core import i18n, metrics, request_context, sentry
from app.core.config import Settings, parse_cors, settings
from app.core.logging import ColoredConsoleFormatter, JsonFormatter

_REQUIRED: dict[str, Any] = {
    "PROJECT_NAME": "SkyLab",
    "POSTGRES_SERVER": "db",
    "POSTGRES_USER": "postgres",
    "POSTGRES_PASSWORD": "a-real-db-password",
    "FIRST_SUPERUSER": "admin@example.com",
    "FIRST_SUPERUSER_PASSWORD": "a-real-admin-password",
    "ENABLE_SIGNUP": False,
    "SECRET_KEY": "z" * 43,
}


# ---------------------------------------------------------------- request_context


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("ja;q=0.9", "ja"),
        ("en-US,ja;q=0.8", "en"),
        ("ja-JP", "ja"),
        ("zh-CN", "zh-TW"),
        ("fr-FR, de", "zh-TW"),
    ],
)
def test_resolve_language_base_match_and_default(header: str, expected: str) -> None:
    assert request_context.resolve_language(header) == expected


def test_extract_client_ip_skips_undecodable_header() -> None:
    headers: list[Any] = [("x-real-ip", b"1.2.3.4"), (b"x-forwarded-for", b"9.9.9.9")]
    assert request_context._extract_client_ip(headers, "10.0.0.1") == "9.9.9.9"


def test_extract_header_returns_none_on_decode_failure() -> None:
    headers: list[Any] = [(b"user-agent", "not-bytes")]
    assert request_context._extract_header(headers, b"user-agent") is None


def test_tag_sentry_scope_sets_tag_when_active(monkeypatch: pytest.MonkeyPatch) -> None:
    import sentry_sdk

    tags: dict[str, str] = {}
    scope = SimpleNamespace(set_tag=lambda k, v: tags.__setitem__(k, v))
    monkeypatch.setattr(
        sentry_sdk, "get_client", lambda: SimpleNamespace(is_active=lambda: True)
    )
    monkeypatch.setattr(sentry_sdk, "get_isolation_scope", lambda: scope)

    request_context._tag_sentry_scope("req-123")

    assert tags == {"request_id": "req-123"}


def test_tag_sentry_scope_ignores_sentry_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sentry_sdk

    def _boom() -> None:
        raise RuntimeError("sentry broken")

    monkeypatch.setattr(sentry_sdk, "get_client", _boom)
    request_context._tag_sentry_scope("req-123")


# ---------------------------------------------------------------- config


def test_parse_cors_variants() -> None:
    assert parse_cors("http://a, http://b ,") == ["http://a", "http://b"]
    assert parse_cors('["http://a"]') == '["http://a"]'
    assert parse_cors(["http://a"]) == ["http://a"]
    with pytest.raises(ValueError):
        parse_cors(5)


def test_signup_outside_local_requires_real_smtp() -> None:
    with pytest.raises(ValidationError, match="real SMTP_HOST"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="production",
            TURNSTILE_SITE_KEY="site",
            TURNSTILE_SECRET_KEY="secret",
            SMTP_HOST="mailcatcher",
            EMAILS_FROM_EMAIL="noreply@example.com",
            **{**_REQUIRED, "ENABLE_SIGNUP": True},
        )


def test_mailcatcher_counts_as_no_mail_outside_local(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.core.config"):
        configured = Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="staging",
            SMTP_HOST="mailcatcher",
            EMAILS_FROM_EMAIL="noreply@example.com",
            **_REQUIRED,
        )
    assert configured.emails_enabled is False
    assert any(
        record.levelno == logging.WARNING and "mailcatcher" in record.getMessage()
        for record in caplog.records
    )


def test_mailcatcher_is_enabled_in_local() -> None:
    configured = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENVIRONMENT="local",
        SMTP_HOST="mailcatcher",
        EMAILS_FROM_EMAIL="noreply@example.com",
        **_REQUIRED,
    )
    assert configured.emails_enabled is True


def test_real_smtp_host_is_enabled_outside_local() -> None:
    configured = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENVIRONMENT="staging",
        SMTP_HOST="smtp.example.com",
        EMAILS_FROM_EMAIL="noreply@example.com",
        **_REQUIRED,
    )
    assert configured.emails_enabled is True


def test_default_secret_warns_in_local() -> None:
    with pytest.warns(UserWarning, match="POSTGRES_PASSWORD"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="local",
            **{**_REQUIRED, "POSTGRES_PASSWORD": "changethis"},
        )


def test_default_secret_rejected_outside_local() -> None:
    with pytest.raises(ValidationError, match="FIRST_SUPERUSER_PASSWORD"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENVIRONMENT="staging",
            **{**_REQUIRED, "FIRST_SUPERUSER_PASSWORD": "changethis"},
        )


def test_production_explicit_cors_origins_allowed() -> None:
    configured = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENVIRONMENT="production",
        BACKEND_CORS_ORIGINS="https://a.example, https://b.example",
        **_REQUIRED,
    )
    assert configured.all_cors_origins[:2] == ["https://a.example", "https://b.example"]


def test_production_wildcard_cors_rejected_by_validator() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        configured = Settings(  # type: ignore[call-arg]
            _env_file=None, ENVIRONMENT="production", **_REQUIRED
        )
    # parse_cors 與 list[AnyUrl] 型別讓 "*" 在建構時就過不了驗證；直接呼叫
    # validator 確認萬一有值溜進來仍會被擋。
    object.__setattr__(configured, "BACKEND_CORS_ORIGINS", ["*"])
    with pytest.raises(ValueError, match="Wildcard"):
        configured._validate_cors_origins()
    object.__setattr__(configured, "BACKEND_CORS_ORIGINS", "*")
    with pytest.raises(ValueError, match="Wildcard"):
        configured._validate_cors_origins()


# ---------------------------------------------------------------- i18n


def test_catalog_missing_language_dir_is_empty() -> None:
    assert i18n._catalog("xx-NOPE") == {}


def test_translate_falls_back_to_key_and_survives_bad_params() -> None:
    assert i18n.translate("no.such.key", "en") == "no.such.key"
    assert i18n.translate("{missing}", "en", other=1) == "{missing}"
    assert i18n.translate("{0}", "ja", other=1) == "{0}"


# ---------------------------------------------------------------- sentry


def test_init_sentry_initializes_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(sentry, "_state", {"initialized": False})
    monkeypatch.setattr(settings, "SENTRY_DSN", "https://key@sentry.example/1")
    monkeypatch.setattr(settings, "SENTRY_RELEASE", "")
    monkeypatch.setattr(
        sentry.sentry_sdk, "init", lambda **kwargs: calls.append(("init", kwargs))
    )
    monkeypatch.setattr(
        sentry.sentry_sdk, "set_tag", lambda k, v: calls.append(("tag", (k, v)))
    )

    assert sentry.init_sentry("worker") is True
    assert sentry.init_sentry("worker") is True

    assert len(calls) == 2
    init_kwargs = calls[0][1]
    assert init_kwargs["dsn"] == "https://key@sentry.example/1"
    assert init_kwargs["release"] is None
    assert calls[1] == ("tag", ("component", "worker"))


def test_init_sentry_disables_request_body_and_local_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """請求內文與堆疊區域變數預設會外流明文密碼，初始化時必須關掉。"""
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(sentry, "_state", {"initialized": False})
    monkeypatch.setattr(settings, "SENTRY_DSN", "https://key@sentry.example/1")
    monkeypatch.setattr(settings, "SENTRY_RELEASE", "")
    monkeypatch.setattr(
        sentry.sentry_sdk, "init", lambda **kwargs: calls.append(("init", kwargs))
    )
    monkeypatch.setattr(
        sentry.sentry_sdk, "set_tag", lambda k, v: calls.append(("tag", (k, v)))
    )

    assert sentry.init_sentry("backend") is True

    init_kwargs = calls[0][1]
    assert init_kwargs["max_request_body_size"] == "never"
    collected = init_kwargs["data_collection"]
    assert collected["http_bodies"] == []
    assert collected["stack_frame_variables"] is False
    assert collected["user_info"] is False
    assert collected["cookies"] == {"mode": "off"}


def test_sentry_sends_error_logs_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用真的 SDK 走一遍，只把送出的那一步換掉：ERROR 日誌要變成事件，
    對外請求的網址、標頭與區域變數裡的憑證不能跟著送出去。"""
    import logging

    import httpx
    import sentry_sdk
    from sentry_sdk.transport import Transport

    sent: list[bytes] = []

    class _Capture(Transport):
        def capture_envelope(self, envelope: Any) -> None:
            sent.append(envelope.serialize())

    real_init = sentry_sdk.init
    monkeypatch.setattr(
        sentry.sentry_sdk,
        "init",
        lambda **kwargs: real_init(**kwargs, transport=_Capture),
    )
    monkeypatch.setattr(sentry, "_state", {"initialized": False})
    monkeypatch.setattr(settings, "SENTRY_DSN", "https://key@sentry.example/1")
    monkeypatch.setattr(settings, "SENTRY_TRACES_SAMPLE_RATE", 1.0)
    previous = sentry_sdk.get_global_scope().client
    # 用亂數：事件會附上出錯處前後幾行原始碼，寫死的值會從那裡出現而誤判
    url_password, ticket, token, bearer, login_password = (
        uuid.uuid4().hex for _ in range(5)
    )
    try:
        assert sentry.init_sentry("backend") is True
        transport = httpx.MockTransport(lambda _request: httpx.Response(200))
        with sentry_sdk.start_span(name="outer"), httpx.Client(
            transport=transport
        ) as client:
            client.get(
                f"https://user:{url_password}@upstream.example/ws/vnc/1"
                f"?vnc_ticket={ticket}",
            )
            client.get(
                f"https://upstream.example/api?token={token}&page=2",
                headers={"Authorization": f"Bearer {bearer}"},
            )
            try:
                raise RuntimeError("upstream failed")
            except RuntimeError:
                logging.getLogger("app.test").exception("Request failed")
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_global_scope().set_client(previous)

    body = b"\n".join(sent).decode()
    assert "Request failed" in body
    assert "upstream failed" in body
    assert "page=2" in body
    for secret in (url_password, ticket, token, bearer, login_password):
        assert secret not in body


def test_before_send_scrubs_passwords_frame_vars_and_query_tokens() -> None:
    event: dict[str, Any] = {
        "request": {
            "data": {
                "current_password": "old-secret",
                "new_password": "new-secret",
                "username": "alice",
                "nested": {
                    "login_password": "machine-secret",
                    "plain_text": "machine-secret",
                    "keep": 1,
                },
            },
            "query_string": "token=eyJfake&vnc_ticket=abc&events=1",
        },
        "exception": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [
                            {
                                "lineno": 1,
                                "vars": {
                                    "body": "UpdatePassword(current_password='old-secret')",
                                    "login_password": "machine-secret",
                                },
                            }
                        ]
                    }
                }
            ]
        },
        "extra": {"api_key": "key-secret", "note": "ok"},
    }

    assert sentry._before_send(event) is event

    data = event["request"]["data"]
    assert data["current_password"] == "[Filtered]"
    assert data["new_password"] == "[Filtered]"
    assert data["nested"]["login_password"] == "[Filtered]"
    assert data["nested"]["plain_text"] == "[Filtered]"
    assert data["nested"]["keep"] == 1
    assert data["username"] == "alice"
    assert event["request"]["query_string"] == "events=1"
    frame = event["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert "vars" not in frame
    assert event["extra"]["api_key"] == "[Filtered]"
    assert event["extra"]["note"] == "ok"


def test_before_send_drops_token_only_query_string() -> None:
    event: dict[str, Any] = {
        "request": {"query_string": "token=eyJfake&vnc_ticket=abc"},
    }

    assert sentry._before_send(event) is event
    assert "query_string" not in event["request"]


def test_before_send_drops_whole_query_string_for_ws_requests() -> None:
    """WebSocket 握手的 query string 帶 access token 與 VNC ticket，
    無論參數名稱是否敏感，/ws/ 請求的整段查詢字串都不可送出。"""
    event: dict[str, Any] = {
        "request": {
            "url": "ws://localhost/ws/vnc/100",
            "query_string": "token=eyJfake&vnc_ticket=abc&events=1&innocuous=1",
        },
    }

    assert sentry._before_send(event) is event
    assert "query_string" not in event["request"]
    assert event["request"]["url"] == "ws://localhost/ws/vnc/100"


def test_before_send_strips_query_from_ws_url() -> None:
    event: dict[str, Any] = {
        "request": {
            "url": "ws://localhost/ws/terminal/7?token=eyJfake&events=1",
            "query_string": "token=eyJfake&events=1",
        },
    }

    assert sentry._before_send(event) is event
    assert "query_string" not in event["request"]
    assert event["request"]["url"] == "ws://localhost/ws/terminal/7"


def test_before_send_redacts_urls_in_breadcrumbs() -> None:
    event: dict[str, Any] = {
        "breadcrumbs": {
            "values": [
                {
                    "data": {
                        "url": "https://a:b@host/x?page=2&token=eyJfake#frag",
                        "http.query": "page=2&token=eyJfake",
                    }
                }
            ]
        }
    }

    assert sentry._before_send(event) is event
    data = event["breadcrumbs"]["values"][0]["data"]
    assert data == {"url": "https://host/x?page=2", "http.query": "page=2"}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://[Filtered]:[Filtered]@host/x?page=2", "https://host/x?page=2"),
        ("https://[not-an-address/x?token=eyJfake", "[Filtered]"),
        ("/api/v1/users?token=eyJfake", "/api/v1/users"),
    ],
)
def test_redact_url_never_raises(url: str, expected: str) -> None:
    """before_send 拋例外時 SDK 會丟掉整個事件，拆不開的網址也要有結果。"""
    assert sentry._redact_url(url) == expected


def test_before_send_span_redacts_urls_and_sensitive_attributes() -> None:
    span: dict[str, Any] = {
        "name": "GET /ws/vnc/100",
        "attributes": {
            "url.full": "wss://host/ws/vnc/100?token=eyJfake&events=1",
            "url.query": "token=eyJfake&events=1",
            "http.request.header.authorization": ["Bearer eyJfake"],
            "http.response.status_code": 101,
        },
    }

    assert sentry._before_send_span(span) is span
    assert span["attributes"] == {
        "url.full": "wss://host/ws/vnc/100",
        "http.request.header.authorization": "[Filtered]",
        "http.response.status_code": 101,
    }
    assert sentry._before_send_span({"name": "x"}) == {"name": "x"}


def test_before_send_keeps_non_sensitive_query_for_http_requests() -> None:
    event: dict[str, Any] = {
        "request": {
            "url": "https://example.test/api/v1/users/me",
            "query_string": "page=2&token=eyJfake",
        },
    }

    assert sentry._before_send(event) is event
    assert event["request"]["query_string"] == "page=2"


# ---------------------------------------------------------------- logging


def _record(**extra: Any) -> logging.LogRecord:
    record = logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hi",
        args=(),
        exc_info=None,
    )
    record.stack_info = "Stack (most recent call last):\n  frame"
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_skips_payload_keys_and_includes_stack() -> None:
    record = _record(message="shadow", level="shadow", custom={"a": 1})
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "hi"
    assert payload["level"] == "INFO"
    assert payload["custom"] == {"a": 1}
    assert payload["stack"].startswith("Stack")


def test_colored_formatter_includes_stack_info() -> None:
    line = ColoredConsoleFormatter().format(_record())
    assert line.endswith("Stack (most recent call last):\n  frame")


# ---------------------------------------------------------------- db


async def test_run_db_in_threadpool_reraises_when_operation_task_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _cancelled(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(core_db, "run_in_threadpool", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        await core_db.run_db_in_threadpool(lambda: None)


async def test_run_db_in_threadpool_prefers_cancellation_over_late_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_fail(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await release.wait()
        raise RuntimeError("late failure")

    monkeypatch.setattr(core_db, "run_in_threadpool", _slow_fail)
    outer = asyncio.create_task(core_db.run_db_in_threadpool(lambda: None))
    await started.wait()
    outer.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not outer.done()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(outer)


# ---------------------------------------------------------------- authorizers


# ---------------------------------------------------------------- metrics


async def test_metrics_endpoint_without_prometheus_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metrics, "_AVAILABLE", False)
    request = Request(
        {"type": "http", "method": "GET", "path": "/metrics", "headers": []}
    )

    response = await metrics.metrics_endpoint(request)

    assert response.status_code == 503
    assert response.body == b"prometheus_client not installed"
