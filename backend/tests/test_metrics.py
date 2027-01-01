"""Tests for app.core.metrics — Prometheus middleware + endpoint."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from app.core import metrics as metrics_module
from app.core.metrics import (
    _AVAILABLE,
    UNMATCHED_PATH,
    PrometheusMiddleware,
    metrics_endpoint,
    register_collect_hook,
    track_websocket,
)


@pytest.fixture(autouse=True)
def _isolate_metrics_endpoint_state(monkeypatch):
    """端點測試不應取決於本機 .env 的 METRICS_TOKEN 或 app.main 註冊的 hook。"""
    monkeypatch.setattr(metrics_module.settings, "METRICS_TOKEN", None)
    monkeypatch.setattr(metrics_module, "_collect_hooks", [])
    monkeypatch.setattr(metrics_module, "_collect_state", {"last": 0.0})


# ─── PrometheusMiddleware ────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.skipif(not _AVAILABLE, reason="prometheus_client not installed")
async def test_middleware_records_500_when_app_raises() -> None:
    """If the downstream app raises, status defaults to 500 (no http.response.start sent)."""

    async def downstream(scope, receive, send):
        raise RuntimeError("explode")

    async def receive():
        return {"type": "http.request"}

    async def send(_):
        pass

    counter = metrics_module.REQUEST_COUNT.labels(
        method="POST", path=UNMATCHED_PATH, status="500", workload="other"
    )
    before = counter._value.get()

    mw = PrometheusMiddleware(downstream)
    with pytest.raises(RuntimeError, match="explode"):
        await mw({"type": "http", "method": "POST", "path": "/x"}, receive, send)  # type: ignore[arg-type]

    assert counter._value.get() == before + 1


# ─── metrics_endpoint ────────────────────────────────────────────────────────


def _fake_request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/metrics",
        "headers": headers or [],
    }
    return Request(scope)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.skipif(not _AVAILABLE, reason="prometheus_client not installed")
async def test_metrics_endpoint_requires_token_when_configured(monkeypatch) -> None:
    monkeypatch.setattr(metrics_module.settings, "METRICS_TOKEN", "s3cret-token")

    denied = await metrics_endpoint(_fake_request())
    assert denied.status_code == 401

    wrong = await metrics_endpoint(_fake_request([(b"authorization", b"Bearer nope")]))
    assert wrong.status_code == 401

    ok = await metrics_endpoint(
        _fake_request([(b"authorization", b"Bearer s3cret-token")])
    )
    assert ok.status_code == 200


@pytest.mark.asyncio
@pytest.mark.skipif(not _AVAILABLE, reason="prometheus_client not installed")
async def test_metrics_endpoint_runs_collect_hooks_and_survives_failures(
    monkeypatch,
) -> None:
    monkeypatch.setattr(metrics_module, "_collect_hooks", [])
    monkeypatch.setattr(metrics_module, "_collect_state", {"last": 0.0})
    calls: list[str] = []

    async def broken() -> None:
        calls.append("broken")
        raise RuntimeError("redis down")

    async def healthy() -> None:
        calls.append("healthy")

    register_collect_hook(broken)
    register_collect_hook(healthy)
    response = await metrics_endpoint(_fake_request())

    assert response.status_code == 200
    assert calls == ["broken", "healthy"]


@pytest.mark.skipif(not _AVAILABLE, reason="prometheus_client not installed")
def test_track_websocket_counts_open_connections() -> None:
    gauge = metrics_module.WEBSOCKET_CONNECTIONS.labels(kind="pytest")
    before = gauge._value.get()
    with track_websocket("pytest"):
        assert gauge._value.get() == before + 1
    assert gauge._value.get() == before
