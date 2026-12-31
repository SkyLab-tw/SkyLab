"""infrastructure/ai/litellm_runtime.probe：LiteLLM 健康探測（MockTransport，無外部依賴）。"""

from __future__ import annotations

import logging

import httpx
import pytest

from app.infrastructure.ai import litellm_runtime
from app.services.monitoring import health_policy


def _transport(
    *, live: bool = True, info_status: int = 200, health_status: int = 200
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health/liveliness":
            return httpx.Response(200 if live else 503, json="I'm alive!")
        if path == "/health/readiness":
            return httpx.Response(200, content=b"not json")
        assert request.headers["authorization"] == "Bearer sk-runtime"
        if path == "/model/info":
            return httpx.Response(
                info_status,
                json={"data": [{"model_name": "chat-a", "model_info": {"id": "id-a"}}, {"model_name": ""}]},
            )
        if path == "/health":
            return httpx.Response(
                health_status,
                json={
                    "healthy_endpoints": [{"model_id": "id-a"}, {"model_id": "id-a"}],
                    "unhealthy_endpoints": "unexpected",
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_probe_counts_healthy_deployments_and_tolerates_bad_payloads() -> None:
    result = litellm_runtime.probe("http://litellm:4000", "sk-runtime", transport=_transport())
    assert result["reachable"] is True
    assert result["db"] is None  # readiness 不是 JSON 時不當成已連線
    assert result["models"] == ["chat-a"]
    assert result["deployments"] == {"chat-a": {"healthy": 2, "unhealthy": 0}}


def test_probe_empty_model_list_is_a_successful_query() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health/liveliness":
            return httpx.Response(200, json="I'm alive!")
        if request.url.path == "/health/readiness":
            return httpx.Response(200, json={"db": "connected"})
        assert request.headers["authorization"] == "Bearer sk-runtime"
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/health":
            return httpx.Response(
                200, json={"healthy_endpoints": [], "unhealthy_endpoints": []}
            )
        return httpx.Response(404)

    result = litellm_runtime.probe(
        "http://litellm:4000", "sk-runtime", transport=httpx.MockTransport(handler)
    )
    assert result["models"] == []
    assert "models_error" not in result
    assert result["deployments"] == {}
    components = health_policy.ai_components(result)
    assert {c["name"]: c["status"] for c in components} == {"ai_gateway": "ok"}


def test_probe_leaves_deployments_pending_when_health_fails() -> None:
    result = litellm_runtime.probe(
        "http://litellm:4000", "sk-runtime", transport=_transport(health_status=500)
    )
    assert result["reachable"] is True
    assert result["deployments"] is None
    assert result["health_error"].startswith("HTTPStatusError")


def test_probe_records_model_info_failure_instead_of_swallowing_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger=litellm_runtime.logger.name):
        result = litellm_runtime.probe(
            "http://litellm:4000", "sk-runtime", transport=_transport(info_status=401)
        )
    assert result["models"] is None
    assert result["models_error"].startswith("HTTPStatusError")
    assert result["deployments"] == {}  # /health 成功，但對不回任何 alias
    assert "health_error" not in result
    assert any(
        record.levelno == logging.ERROR and "/model/info" in record.getMessage()
        for record in caplog.records
    )


def test_probe_records_both_failures_when_runtime_key_is_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger=litellm_runtime.logger.name):
        result = litellm_runtime.probe(
            "http://litellm:4000",
            "sk-runtime",
            transport=_transport(info_status=401, health_status=401),
        )
    assert result["models"] is None
    assert result["deployments"] is None
    assert result["models_error"].startswith("HTTPStatusError")
    assert result["health_error"].startswith("HTTPStatusError")
    assert sum(
        record.levelno == logging.ERROR for record in caplog.records
    ) == 2


def test_probe_reports_timeout_when_liveliness_times_out() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    result = litellm_runtime.probe(
        "http://litellm:4000", "sk-runtime", transport=httpx.MockTransport(handler)
    )
    assert result["reachable"] is False
    assert result["error"] == "timeout"


def test_probe_reports_error_when_gateway_is_down() -> None:
    result = litellm_runtime.probe(
        "http://litellm:4000", "sk-runtime", transport=_transport(live=False)
    )
    assert result == {
        "reachable": False,
        "db": None,
        "models": None,
        "deployments": None,
        "error": result["error"],
    }
    assert result["error"].startswith("HTTPStatusError")
