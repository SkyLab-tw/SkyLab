"""模型容量：從 LiteLLM /model/info 讀 litellm_params.rpm（A14、A2）。

樣本依 LiteLLM 1.112.3 的 ``model_info_v1``：每個 deployment 一筆，
``litellm_params`` 已移除 api_key，``rpm`` 不屬於遮罩欄位而原樣回傳。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.features.ai.config import settings as ai_api_settings
from app.services.llm_gateway import model_capacity as module
from app.services.llm_gateway.model_capacity import (
    FALLBACK_RPM,
    FALLBACK_SEATS,
    ModelCapacityTable,
    parse_canonical_aliases,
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
        {
            "model_name": "free",
            "litellm_params": {"model": "hosted_vllm/free"},
            "model_info": {
                "id": "dep-f",
                "mode": "embedding",
                "campus_unlimited": True,
            },
        },
    ]
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _real_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """conftest 為了讓一般測試不等放行而拉高後備值；這裡要測真正的值。"""
    monkeypatch.setattr(module, "FALLBACK_RPM", FALLBACK_RPM)


@pytest.fixture
def runtime_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_api_settings, "litellm_runtime_api_key", "sk-runtime")
    monkeypatch.setattr(
        ai_api_settings, "litellm_runtime_base_url", "http://litellm.test"
    )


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
    assert parse_model_info(two) == {"m": 60}
    with pytest.raises(ValueError):
        parse_model_info({"error": "x"})


def test_parse_seats_sums_deployments_like_rpm() -> None:
    assert parse_model_seats(MODEL_INFO_SAMPLE) == {"fable-a": 24, "free": None}
    two = {
        "data": [
            {"model_name": "m", "litellm_params": {"max_parallel_requests": 8}},
            {"model_name": "m", "litellm_params": {"max_parallel_requests": 4}},
            {"model_name": "b", "litellm_params": {"max_parallel_requests": 0}},
        ]
    }
    assert parse_model_seats(two) == {"m": 12}


def _renamed(old_info: dict | None = None, *, with_new: bool = True) -> dict:
    """改名過渡期：新舊名稱各一個 deployment，各自帶完整容量。"""
    params = {"rpm": 60, "max_parallel_requests": 24}
    new = {"model_name": "new", "litellm_params": params, "model_info": {}}
    old = {
        "model_name": "old",
        "litellm_params": params,
        "model_info": (
            {"campus_canonical_alias": "new"} if old_info is None else old_info
        ),
    }
    return {"data": [new, old] if with_new else [old]}


def test_canonical_alias_ignores_chains_and_conflicts() -> None:
    def entry(name: str, target: str | None) -> dict:
        info = {} if target is None else {"campus_canonical_alias": target}
        return {"model_name": name, "litellm_params": {}, "model_info": info}

    chained = {"data": [entry("a", None), entry("b", "a"), entry("c", "b")]}
    assert parse_canonical_aliases(chained) == {"b": "a"}
    conflicting = {
        "data": [entry("a", None), entry("b", None), entry("c", "a"), entry("c", "b")]
    }
    assert parse_canonical_aliases(conflicting) == {}


async def test_renamed_model_uses_the_capacity_of_its_new_name(runtime_key) -> None:
    payload = _renamed()
    payload["data"][1]["litellm_params"] = {"rpm": 5, "max_parallel_requests": 2}
    upstream = Upstream()
    upstream.responses = [httpx.Response(200, json=payload)]
    table, _clock = _table(upstream)
    await table.refresh()
    assert table.canonical_alias("old") == "new"
    assert table.canonical_alias("unknown") == "unknown"
    assert table.capacity_for("old") == table.capacity_for("new") == 60
    assert table.seats_for("old") == table.seats_for("new") == 24
    assert table.models() == {"new": 60, "old": 60}


async def test_never_loaded_uses_fallback_for_every_model(runtime_key) -> None:
    upstream = Upstream()
    upstream.responses = [httpx.Response(500)]
    table, _clock = _table(upstream)
    await table.refresh_if_due()
    assert not table.loaded
    assert table.capacity_for("fable-a") == 20
    assert table.seats_for("fable-a") == FALLBACK_SEATS
    assert table.models() == {}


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
    assert table.capacity_for("fable-a") == FALLBACK_RPM


async def test_background_task_keeps_refreshing_after_failure(
    runtime_key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """背景迴圈第一輪拋出非 httpx 例外後，第二輪仍要呼叫上游並更新容量。"""
    upstream = Upstream()
    upstream.responses = [
        RuntimeError("upstream exploded"),
        httpx.Response(200, json=MODEL_INFO_SAMPLE),
    ]
    table, clock = _table(upstream)
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        if delay >= 1.0:
            clock.now += delay
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    table.ensure_started()
    task = table._task
    assert task is not None and not task.done()
    table.ensure_started()
    assert table._task is task
    # 等迴圈跑到第二輪（第一輪的 RuntimeError 不在 refresh() 捕捉的範圍，
    # 必須由 _run() 的 except 擋下，任務才不會結束）
    for _ in range(200):
        if upstream.calls >= 2:
            break
        await asyncio.sleep(0)
    assert upstream.calls == 2
    assert table.loaded
    assert table.capacity_for("fable-a") == 60
    await table.close()
    assert task.cancelled()
    assert module.REFRESH_SECONDS == 60.0
