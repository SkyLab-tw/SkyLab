"""模型容量：從 LiteLLM /model/info 讀 litellm_params.rpm（A14）。

樣本依 LiteLLM 1.112.3 的 ``model_info_v1``：每個 deployment 一筆，
``litellm_params`` 已移除 api_key，``rpm`` 不屬於遮罩欄位而原樣回傳。
"""

from __future__ import annotations

import httpx
import pytest

from app.features.ai.config import settings as ai_api_settings
from app.services.llm_gateway import model_capacity as module
from app.services.llm_gateway.model_capacity import (
    FALLBACK_SEATS,
    ModelCapacityTable,
    parse_model_info,
    parse_model_seats,
)

MODEL_INFO_SAMPLE = {
    "data": [
        {
            "model_name": "fable-a",
            "litellm_params": {
                "model": "hosted_vllm/fable-a-served",
                "api_base": "http://vllm-a:8000/v1",
                "timeout": 300,
                "rpm": 60,
                "max_parallel_requests": 24,
            },
            "model_info": {"id": "dep-a", "mode": "chat", "db_model": False},
        },
        {
            "model_name": "fable-a-legacy",
            "litellm_params": {
                "model": "hosted_vllm/fable-a-served",
                "api_base": "http://vllm-a:8000/v1",
                "rpm": 60,
            },
            "model_info": {"id": "dep-a-legacy", "mode": "chat"},
        },
        {
            "model_name": "gemma",
            "litellm_params": {"model": "hosted_vllm/gemma", "timeout": 300},
            "model_info": {"id": "dep-g", "mode": "chat"},
        },
        {
            "model_name": "embed",
            "litellm_params": {"model": "hosted_vllm/embed", "rpm": 120},
            "model_info": {"id": "dep-e", "mode": "embedding"},
        },
    ]
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def runtime_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_api_settings, "litellm_runtime_api_key", "sk-runtime")
    monkeypatch.setattr(
        ai_api_settings, "litellm_runtime_base_url", "http://litellm.test"
    )
    monkeypatch.setattr(ai_api_settings, "ai_api_fallback_model_rpm", 30)


class Upstream:
    def __init__(self) -> None:
        self.calls = 0
        self.responses: list[httpx.Response | Exception] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        assert request.url.path == "/model/info"
        assert request.headers["authorization"] == "Bearer sk-runtime"
        item = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item


def _table(upstream: Upstream) -> tuple[ModelCapacityTable, FakeClock]:
    clock = FakeClock()
    return (
        ModelCapacityTable(
            clock=clock, transport=httpx.MockTransport(upstream.handler)
        ),
        clock,
    )


def test_parse_sample() -> None:
    assert parse_model_info(MODEL_INFO_SAMPLE) == {
        "fable-a": 60,
        "fable-a-legacy": 60,
        "gemma": None,
        "embed": 120,
    }


def test_parse_sums_deployments_and_rejects_bad_payloads() -> None:
    two = {
        "data": [
            {"model_name": "m", "litellm_params": {"rpm": 40}},
            {"model_name": "m", "litellm_params": {"rpm": 20}},
            {"model_name": "n", "litellm_params": {"rpm": 40}},
            {"model_name": "n", "litellm_params": {}},
            {"model_name": "b", "litellm_params": {"rpm": True}},
        ]
    }
    assert parse_model_info(two) == {"m": 60, "n": None, "b": None}
    with pytest.raises(ValueError):
        parse_model_info({"error": "x"})


def test_parse_seats_sums_deployments_like_rpm() -> None:
    assert parse_model_seats(MODEL_INFO_SAMPLE) == {
        "fable-a": 24,
        "fable-a-legacy": None,
        "gemma": None,
        "embed": None,
    }
    two = {
        "data": [
            {"model_name": "m", "litellm_params": {"max_parallel_requests": 8}},
            {"model_name": "m", "litellm_params": {"max_parallel_requests": 4}},
            {"model_name": "b", "litellm_params": {"max_parallel_requests": 0}},
        ]
    }
    assert parse_model_seats(two) == {"m": 12, "b": None}


async def test_reads_seats_and_missing_uses_fallback(runtime_key) -> None:
    upstream = Upstream()
    upstream.responses = [httpx.Response(200, json=MODEL_INFO_SAMPLE)]
    table, _clock = _table(upstream)
    assert table.seats_for("fable-a") == FALLBACK_SEATS
    await table.refresh_if_due()
    assert table.seats_for("fable-a") == 24
    assert table.seats_for("gemma") == FALLBACK_SEATS
    assert table.seats_for(None) == FALLBACK_SEATS


async def test_reads_capacity_and_missing_rpm_uses_fallback(runtime_key) -> None:
    upstream = Upstream()
    upstream.responses = [httpx.Response(200, json=MODEL_INFO_SAMPLE)]
    table, _clock = _table(upstream)
    await table.refresh_if_due()
    assert table.capacity_for("fable-a") == 60
    assert table.capacity_for("embed") == 120
    assert table.capacity_for("gemma") == 30
    assert table.capacity_for("unknown") == 30
    assert table.models()["gemma"] is None


async def test_failure_keeps_last_value(runtime_key) -> None:
    upstream = Upstream()
    upstream.responses = [
        httpx.Response(200, json=MODEL_INFO_SAMPLE),
        httpx.Response(500, json={"error": "boom"}),
        httpx.ReadTimeout("slow"),
    ]
    table, clock = _table(upstream)
    await table.refresh_if_due()
    clock.now += 61
    await table.refresh_if_due()
    assert table.capacity_for("fable-a") == 60
    clock.now += 61
    await table.refresh_if_due()
    assert upstream.calls == 3
    assert table.capacity_for("fable-a") == 60


async def test_never_loaded_uses_fallback_for_every_model(runtime_key) -> None:
    upstream = Upstream()
    upstream.responses = [httpx.Response(500)]
    table, _clock = _table(upstream)
    await table.refresh_if_due()
    assert not table.loaded
    assert table.capacity_for("fable-a") == 30
    assert table.models() == {}


async def test_fallback_is_configurable(
    runtime_key, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ai_api_settings, "ai_api_fallback_model_rpm", 45)
    upstream = Upstream()
    upstream.responses = [httpx.Response(200, json=MODEL_INFO_SAMPLE)]
    table, _clock = _table(upstream)
    assert table.capacity_for("fable-a") == 45
    await table.refresh_if_due()
    assert table.capacity_for("gemma") == 45


def test_fallback_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_API_FALLBACK_MODEL_RPM", "45")
    assert type(ai_api_settings)().ai_api_fallback_model_rpm == 45


async def test_refreshes_only_after_60_seconds(runtime_key) -> None:
    upstream = Upstream()
    upstream.responses = [httpx.Response(200, json=MODEL_INFO_SAMPLE)]
    table, clock = _table(upstream)
    await table.refresh_if_due()
    clock.now += 59.9
    await table.refresh_if_due()
    assert upstream.calls == 1
    clock.now += 0.2
    await table.refresh_if_due()
    assert upstream.calls == 2


async def test_no_runtime_key_skips_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_api_settings, "litellm_runtime_api_key", None)
    upstream = Upstream()
    table, _clock = _table(upstream)
    await table.refresh_if_due()
    assert upstream.calls == 0
    assert table.capacity_for("fable-a") == ai_api_settings.ai_api_fallback_model_rpm


async def test_background_task_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_api_settings, "litellm_runtime_api_key", None)
    table = ModelCapacityTable()
    table.ensure_started()
    task = table._task
    assert task is not None and not task.done()
    table.ensure_started()
    assert table._task is task
    await table.close()
    assert task.cancelled()
    assert module.REFRESH_SECONDS == 60.0
