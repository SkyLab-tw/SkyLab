"""AI 模組監控：LiteLLM 健康判定與探測、平台健康元件、skylab_ai_* 指標。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.ai import monitoring as ai_feature_monitoring
from app.core import metrics as metrics_module
from app.services.llm_gateway import relay_service
from app.services.monitoring import ai_metrics, health_policy, system_health_service


def _sample(name: str, **labels: str) -> float:
    value = metrics_module.REGISTRY.get_sample_value(name, labels)
    return float(value or 0.0)


@pytest.fixture(autouse=True)
def _reset_state() -> Any:
    ai_metrics.reset_known_models()
    system_health_service.reset_ai_cache()
    yield
    ai_metrics.reset_known_models()
    system_health_service.reset_ai_cache()


def _by_name(components: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {component["name"]: component for component in components}


# ─── health_policy.ai_components ──────────────────────────────────────────


def test_unreachable_gateway_is_single_down_component_with_alert() -> None:
    components = health_policy.ai_components({"reachable": False, "error": "timeout"})
    assert len(components) == 1
    gateway = components[0]
    assert (gateway["name"], gateway["status"], gateway["detail"]) == ("ai_gateway", "down", "timeout")
    assert "AI API 與內建 AI 功能都無法使用" in gateway["alert_message"]


def test_disconnected_database_marks_gateway_down() -> None:
    gateway = _by_name(
        health_policy.ai_components({"reachable": True, "db": "Not connected", "models": []})
    )["ai_gateway"]
    assert gateway["status"] == "down"
    assert "Not connected" in gateway["detail"]
    assert "API 金鑰驗證與用量紀錄會失敗" in gateway["alert_message"]


def test_model_statuses_follow_background_health_checks() -> None:
    components = health_policy.ai_components(
        {
            "reachable": True,
            "db": "connected",
            "models": ["chat-a", "chat-b", "chat-c", "chat-d"],
            "deployments": {
                "chat-a": {"healthy": 1, "unhealthy": 0},
                "chat-b": {"healthy": 1, "unhealthy": 1},
                "chat-c": {"healthy": 0, "unhealthy": 2},
            },
        }
    )
    assert [c["name"] for c in components] == [
        "ai_gateway", "ai_model:chat-a", "ai_model:chat-b", "ai_model:chat-c", "ai_model:chat-d",
    ]
    by_name = _by_name(components)
    assert by_name["ai_gateway"]["status"] == "ok"
    assert by_name["ai_model:chat-a"]["status"] == "ok"
    assert by_name["ai_model:chat-b"]["status"] == "attention"
    assert by_name["ai_model:chat-b"]["detail"] == "1/2 個部署異常"
    assert by_name["ai_model:chat-c"]["status"] == "down"
    assert "chat-c" in by_name["ai_model:chat-c"]["alert_message"]
    assert by_name["ai_model:chat-d"]["status"] == "pending"
    assert by_name["ai_model:chat-a"]["label"] == "LLM · chat-a"


def test_models_are_pending_when_health_endpoint_is_unavailable() -> None:
    components = health_policy.ai_components(
        {"reachable": True, "db": "connected", "models": ["chat-a"], "deployments": None}
    )
    assert _by_name(components)["ai_model:chat-a"]["status"] == "pending"


def test_unqueried_models_mark_gateway_attention_with_the_query_error() -> None:
    # /model/info 失敗時 models 為 None、deployments 可能還是空字典：
    # 這是查詢失敗，不是真的沒有模型，gateway 不能顯示 ok。
    components = health_policy.ai_components(
        {
            "reachable": True,
            "db": "connected",
            "models": None,
            "deployments": {},
            "models_error": "HTTPStatusError: 401 Unauthorized",
        }
    )
    gateway = _by_name(components)["ai_gateway"]
    assert gateway["status"] == "attention"
    assert "/model/info" in gateway["detail"]
    assert "401 Unauthorized" in gateway["detail"]
    assert "查詢失敗" in gateway["alert_message"]
    assert health_policy.overall_status(components, [], []) == "degraded"
    findings = health_policy.build_findings(components, [], [])
    assert [f.target for f in findings if not f.undetermined] == [
        "component:ai_gateway:attention"
    ]


def test_unqueried_health_marks_gateway_attention_instead_of_ok() -> None:
    # /health 失敗時 deployments 為 None：模型雖然停在 pending，
    # gateway 仍要標 attention 並寫明原因，不能只靠 pending 撐著。
    components = health_policy.ai_components(
        {
            "reachable": True,
            "db": "connected",
            "models": ["chat-a"],
            "deployments": None,
            "health_error": "HTTPStatusError: 401 Unauthorized",
        }
    )
    by_name = _by_name(components)
    assert by_name["ai_gateway"]["status"] == "attention"
    assert "/health" in by_name["ai_gateway"]["detail"]
    assert "401 Unauthorized" in by_name["ai_gateway"]["detail"]
    assert by_name["ai_model:chat-a"]["status"] == "pending"
    assert health_policy.overall_status(components, [], []) == "degraded"


def test_both_queries_failed_reports_both_errors() -> None:
    components = health_policy.ai_components(
        {
            "reachable": True,
            "db": "connected",
            "models": None,
            "deployments": None,
            "models_error": "HTTPStatusError: 401 Unauthorized",
            "health_error": "HTTPStatusError: 401 Unauthorized",
        }
    )
    gateway = _by_name(components)["ai_gateway"]
    assert gateway["status"] == "attention"
    assert "/model/info" in gateway["detail"] and "/health" in gateway["detail"]
    assert len(components) == 1


def test_empty_model_and_deployment_lists_are_not_query_failures() -> None:
    # 查詢成功但真的沒有模型／部署時，清單是空的而不是 None，gateway 仍為 ok。
    components = health_policy.ai_components(
        {"reachable": True, "db": "connected", "models": [], "deployments": {}}
    )
    assert _by_name(components)["ai_gateway"]["status"] == "ok"


def test_pending_model_neither_degrades_overall_nor_alerts() -> None:
    components = [
        {"name": "database", "status": "ok"},
        {"name": "ai_gateway", "status": "ok"},
        {"name": "ai_model:chat-a", "status": "pending", "label": "LLM · chat-a"},
    ]
    assert health_policy.overall_status(components, [], []) == "ok"
    findings = health_policy.build_findings(components, [], [])
    # pending 只產生 undetermined 標記，不開告警
    assert [f for f in findings if not f.undetermined] == []
    assert [f.target for f in findings] == ["component:ai_model:chat-a:undetermined"]


def test_down_model_degrades_overall_and_raises_its_own_finding() -> None:
    components = health_policy.ai_components(
        {
            "reachable": True,
            "db": "connected",
            "models": ["chat-a"],
            "deployments": {"chat-a": {"healthy": 0, "unhealthy": 1}},
        }
    )
    assert health_policy.overall_status(components, [], []) == "degraded"
    findings = health_policy.build_findings(components, [], [])
    assert [f.target for f in findings] == ["component:ai_model:chat-a"]
    assert findings[0].message.startswith("AI 模型 chat-a 無法使用")


# ─── system_health_service._probe_ai / check_ai ───────────────────────────


def _litellm_transport(*, live: bool = True, info_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health/liveliness":
            return httpx.Response(200 if live else 503, json="I'm alive!")
        if path == "/health/readiness":
            return httpx.Response(200, json={"status": "healthy", "db": "connected"})
        assert request.headers["authorization"] == "Bearer sk-runtime"
        if path == "/model/info":
            return httpx.Response(
                info_status,
                json={
                    "data": [
                        {"model_name": "chat-a", "model_info": {"id": "id-a"}, "litellm_params": {"api_base": "http://10.0.0.5:8103/v1"}},
                        {"model_name": "chat-b", "model_info": {"id": "id-b"}},
                    ]
                },
            )
        if path == "/health":
            return httpx.Response(
                200,
                json={
                    "healthy_endpoints": [{"model": "hosted_vllm/a", "model_id": "id-a"}],
                    "unhealthy_endpoints": [
                        {"model": "hosted_vllm/b", "model_id": "id-b"},
                        {"model": "hosted_vllm/secret-upstream", "model_id": "id-unmapped"},
                    ],
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_probe_maps_deployment_ids_back_to_public_aliases() -> None:
    probe = system_health_service._probe_ai(
        "http://litellm:4000", "sk-runtime", transport=_litellm_transport()
    )
    assert probe["reachable"] is True
    assert probe["db"] == "connected"
    assert probe["models"] == ["chat-a", "chat-b"]
    # 對不回 alias 的部署直接略過，不讓上游名稱出現在健康頁
    assert probe["deployments"] == {
        "chat-a": {"healthy": 1, "unhealthy": 0},
        "chat-b": {"healthy": 0, "unhealthy": 1},
    }
    assert "10.0.0.5" not in repr(probe)


def test_probe_reports_unreachable_gateway() -> None:
    probe = system_health_service._probe_ai(
        "http://litellm:4000", "sk-runtime", transport=_litellm_transport(live=False)
    )
    assert probe["reachable"] is False
    assert probe["error"]


def test_probe_model_info_failure_marks_gateway_attention() -> None:
    # /model/info 回 401 時模型清單查不到，/health 的部署也對不回任何 alias：
    # 送進 ai_components 後只有一個 attention 的 ai_gateway，沒有 pending 的模型元件。
    probe = system_health_service._probe_ai(
        "http://litellm:4000", "sk-runtime", transport=_litellm_transport(info_status=401)
    )
    assert probe["models"] is None
    assert "401" in probe["models_error"]
    assert probe["deployments"] == {}
    components = health_policy.ai_components(probe)
    assert len(components) == 1
    gateway = components[0]
    assert gateway["name"] == "ai_gateway"
    assert gateway["status"] == "attention"
    assert "/model/info" in gateway["detail"]
    assert "401" in gateway["detail"]


def test_check_ai_disabled_without_runtime_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.features.ai.config import settings as ai_settings

    monkeypatch.setattr(ai_settings, "litellm_runtime_api_key", None)
    monkeypatch.setattr(system_health_service, "_probe_ai", lambda *a, **k: pytest.fail("must not probe"))
    [component] = system_health_service.check_ai(use_cache=False)
    assert (component["name"], component["status"]) == ("ai_gateway", "disabled")


def test_check_ai_uses_policy_caches_and_teaches_model_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.features.ai.config import settings as ai_settings

    monkeypatch.setattr(ai_settings, "litellm_runtime_api_key", "sk-runtime")
    monkeypatch.setattr(ai_settings, "litellm_runtime_base_url", "http://litellm:4000/")
    calls: list[tuple[str, str]] = []

    def probe(base_url: str, api_key: str, **_: Any) -> dict[str, Any]:
        calls.append((base_url, api_key))
        return {
            "reachable": True,
            "db": "connected",
            "models": ["chat-a"],
            "deployments": {"chat-a": {"healthy": 0, "unhealthy": 1}},
        }

    monkeypatch.setattr(system_health_service, "_probe_ai", probe)
    components = system_health_service.check_ai()
    assert calls == [("http://litellm:4000", "sk-runtime")]
    by_name = _by_name(components)
    assert by_name["ai_gateway"]["latency_ms"] is not None
    assert by_name["ai_model:chat-a"]["status"] == "down"
    assert "alert_message" in by_name["ai_model:chat-a"]
    assert system_health_service.check_ai() == components  # cached
    assert len(calls) == 1
    assert system_health_service.cached_ai_components() == components
    # 探測查到的模型：之後即使呼叫失敗也用真名當 label
    assert ai_metrics.model_label("chat-a", served=False) == "chat-a"


def test_check_ai_probe_crash_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.features.ai.config import settings as ai_settings

    monkeypatch.setattr(ai_settings, "litellm_runtime_api_key", "sk-runtime")

    def boom(*_: Any, **__: Any) -> dict[str, Any]:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(system_health_service, "_probe_ai", boom)
    [component] = system_health_service.check_ai(use_cache=False)
    assert component["status"] == "down"
    assert "ConnectError" in component["detail"]


def test_collect_metrics_exports_ai_components_but_skips_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = {"latency_ms": None, "detail": None, "label": "x"}
    monkeypatch.setattr(system_health_service, "check_database", lambda: {**ok, "name": "database", "status": "down"})
    monkeypatch.setattr(system_health_service, "check_redis", lambda: {**ok, "name": "redis", "status": "disabled"})
    monkeypatch.setattr(system_health_service, "check_worker", lambda **_: {**ok, "name": "worker", "status": "disabled"})
    monkeypatch.setattr(system_health_service, "cached_pve_components", lambda: [])
    monkeypatch.setattr(system_health_service, "cached_gateway_components", lambda: [])
    monkeypatch.setattr(
        system_health_service,
        "cached_ai_components",
        lambda: [
            {**ok, "name": "ai_gateway", "status": "ok", "latency_ms": 12.0},
            {**ok, "name": "ai_model:up", "status": "ok"},
            {**ok, "name": "ai_model:down", "status": "down"},
            {**ok, "name": "ai_model:waiting", "status": "pending"},
        ],
    )
    metrics_module.DEPENDENCY_UP.clear()
    system_health_service.collect_metrics()
    assert _sample("skylab_dependency_up", component="ai_gateway") == 1.0
    assert _sample("skylab_dependency_latency_seconds", component="ai_gateway") == pytest.approx(0.012)
    assert _sample("skylab_dependency_up", component="ai_model:up") == 1.0
    # 直接讀樣本：_sample 會把「沒有這個序列」補成 0.0，down 的元件
    # 沒被輸出時也會通過，必須確認真的有 0.0 這個值
    assert (
        metrics_module.REGISTRY.get_sample_value(
            "skylab_dependency_up", {"component": "ai_model:down"}
        )
        == 0.0
    )
    assert metrics_module.REGISTRY.get_sample_value(
        "skylab_dependency_up", {"component": "ai_model:waiting"}
    ) is None


# ─── ai_metrics ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        ("success", None, "success"),
        ("cancelled", "client_disconnected", "cancelled"),
        ("error", "upstream_unavailable", "unavailable"),
        ("error", "upstream_stream_error", "stream_error"),
        ("error", "upstream_http_429", "rate_limited"),
        ("error", "upstream_http_403", "client_error"),
        ("error", "upstream_http_502", "upstream_error"),
        ("error", "vLLM said something odd", "error"),
        ("failed", None, "error"),
        # 內建功能以 str(exc) 記錯誤：httpx.HTTPStatusError 的字串
        ("error", "Client error '429 Too Many Requests' for url 'http://litellm:4000/v1/chat/completions'\nFor more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/429", "rate_limited"),
        ("error", "Client error '404 Not Found' for url 'http://litellm:4000/v1/chat/completions'", "client_error"),
        ("error", "Client error '401 Unauthorized' for url 'http://litellm:4000/v1/chat/completions'", "client_error"),
        ("error", "Server error '502 Bad Gateway' for url 'http://litellm:4000/v1/chat/completions'", "upstream_error"),
        ("error", "Server error '503 Service Unavailable' for url 'http://litellm:4000/v1/chat/completions'", "upstream_error"),
        ("error", "Redirect response '307 Temporary Redirect' for url 'http://litellm:4000/v1/chat/completions'", "error"),
        # 連線類例外（httpx / httpcore 的字串）
        ("error", "[Errno 111] Connection refused", "unavailable"),
        ("error", "All connection attempts failed", "unavailable"),
        ("error", "Name or service not known", "unavailable"),
        ("error", "Server disconnected without sending a response.", "unavailable"),
        ("error", "connect failed: http://litellm:4000/v1", "unavailable"),
        # VLLMClient 串流組裝失敗
        ("error", "vLLM stream ended before the response was complete", "stream_error"),
        ("error", "vLLM stream reported an error: upstream said no", "stream_error"),
        ("error", "vLLM stream sent a chunk that is not JSON", "stream_error"),
        # 辨認不到的失敗仍歸 error
        ("error", "model_timeout", "error"),
        ("error", "invalid_response", "error"),
    ],
)
def test_outcome_classification(status: str, error: str | None, expected: str) -> None:
    assert ai_metrics.outcome(status, error) == expected


def test_model_label_is_bounded_to_models_litellm_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ai_metrics.model_label("typo-model", served=False) == "other"
    assert ai_metrics.model_label("chat-a", served=True) == "chat-a"
    assert ai_metrics.model_label("chat-a", served=False) == "chat-a"
    assert ai_metrics.model_label("  ", served=True) == "unknown"
    monkeypatch.setattr(ai_metrics, "MAX_MODEL_LABELS", 1)
    assert ai_metrics.model_label("chat-b", served=True) == "other"


def test_observe_call_updates_all_ai_metrics() -> None:
    labels = {"source": "api_key", "model": "chat-a"}
    before = _sample("skylab_ai_requests_total", **labels, request_type="chat_completion", outcome="success")
    tokens_in = _sample("skylab_ai_tokens_total", **labels, direction="input")
    ttft_count = _sample("skylab_ai_time_to_first_token_seconds_count", **labels)
    ai_metrics.observe_call(
        source="api_key",
        model="chat-a",
        request_type="chat_completion",
        record_status="success",
        duration_ms=1500,
        first_token_ms=200,
        input_tokens=12,
        output_tokens=30,
        stream=True,
    )
    assert _sample("skylab_ai_requests_total", **labels, request_type="chat_completion", outcome="success") == before + 1
    assert _sample("skylab_ai_tokens_total", **labels, direction="input") == tokens_in + 12
    assert _sample("skylab_ai_tokens_total", **labels, direction="output") >= 30
    assert _sample("skylab_ai_time_to_first_token_seconds_count", **labels) == ttft_count + 1
    assert _sample("skylab_ai_request_duration_seconds_count", **labels, stream="true", request_type="chat_completion", outcome="success") >= 1


def test_observe_call_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_: Any) -> Any:
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(metrics_module.AI_REQUESTS, "labels", broken)
    ai_metrics.observe_call(source="api_key", model="m", request_type="t", record_status="success")


def test_proxy_admission_metrics_track_queue_state_wait_and_rejection() -> None:
    rejected_before = _sample(
        "skylab_ai_proxy_admission_rejections_total", reason="queue_full"
    )
    wait_count_before = _sample("skylab_ai_proxy_queue_wait_seconds_count", model="unknown")

    ai_metrics.update_proxy_admission(active=3, waiting=4)
    ai_metrics.observe_proxy_queue_wait(0.25)
    ai_metrics.record_proxy_admission_rejection("queue_full")

    assert _sample("skylab_ai_proxy_inflight_requests") == 3
    assert _sample("skylab_ai_proxy_waiting_requests") == 4
    assert _sample("skylab_ai_proxy_queue_wait_seconds_count", model="unknown") == wait_count_before + 1
    assert (
        _sample("skylab_ai_proxy_admission_rejections_total", reason="queue_full")
        == rejected_before + 1
    )


def test_proxy_usage_recording_updates_metrics_even_if_accounting_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(**_: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(relay_service.ai_gateway_service, "record_usage", fail)
    before = _sample(
        "skylab_ai_requests_total", source="api_key", model="other", request_type="chat_completion", outcome="unavailable"
    )
    relay_service.record_usage_safely(
        user_id="u",
        credential_id="c",
        model_name="never-served",
        request_type="chat_completion",
        record_status="error",
        error_message="upstream_unavailable",
        duration_ms=30,
    )
    assert _sample(
        "skylab_ai_requests_total", source="api_key", model="other", request_type="chat_completion", outcome="unavailable"
    ) == before + 1


def test_platform_ai_calls_are_counted_without_a_session() -> None:
    before = _sample(
        "skylab_ai_requests_total", source="platform", model="chat-a", request_type="ai_nav", outcome="success"
    )
    ai_feature_monitoring.record_ai_template_call(
        session=None,
        user_id=None,
        call_type="ai_nav",
        model_name="chat-a",
        metrics={"prompt_tokens": 5, "completion_tokens": 7, "elapsed_seconds": 0.8},
    )
    assert _sample(
        "skylab_ai_requests_total", source="platform", model="chat-a", request_type="ai_nav", outcome="success"
    ) == before + 1
