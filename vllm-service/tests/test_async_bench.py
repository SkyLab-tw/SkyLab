"""async_bench：共用 client 建立（無重試、loopback 不走代理）與全部失敗的退出碼。"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from benchmark import _common, async_bench
from config.settings import Settings


def _settings(**overrides) -> Settings:
    kwargs: dict = {
        "_env_file": None,
        "api_host": "127.0.0.1",
        "api_port": 4000,
        "api_key": "key",
        "request_timeout": 30,
        "served_model_name": "chat-model",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _install_fake_openai(monkeypatch, recorded: dict) -> None:
    """以替身 openai 模組記錄 _create_openai_client 傳進去的參數。"""

    class FakeDefaultAsyncHttpxClient:
        def __init__(self, **kwargs):
            recorded["http_client_kwargs"] = kwargs
            recorded["http_client"] = self

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            recorded["client_kwargs"] = kwargs

        async def close(self) -> None:
            pass

    monkeypatch.setitem(
        sys.modules,
        "openai",
        SimpleNamespace(
            AsyncOpenAI=FakeAsyncOpenAI,
            DefaultAsyncHttpxClient=FakeDefaultAsyncHttpxClient,
        ),
    )


def _outcome() -> _common.StreamOutcome:
    return _common.StreamOutcome(
        latency=0.1,
        first_token_latency=0.01,
        prompt_tokens=3,
        completion_tokens=2,
        text="hello",
    )


def test_run_benchmark_disables_sdk_retries_and_bypasses_proxy_on_loopback(monkeypatch) -> None:
    recorded: dict = {}
    _install_fake_openai(monkeypatch, recorded)

    async def fake_stream_chat(client, model, messages, max_tokens, temperature=0.7):
        return _outcome()

    monkeypatch.setattr(async_bench, "stream_chat", fake_stream_chat)

    report = asyncio.run(
        async_bench.run_benchmark(
            settings=_settings(),
            total_requests=2,
            concurrency=1,
            max_tokens=16,
            prompt="hi",
            save_report=False,
        )
    )

    assert report.successful_requests == 2
    assert report.failed_requests == 0
    assert recorded["client_kwargs"]["max_retries"] == 0
    assert recorded["client_kwargs"]["base_url"] == "http://127.0.0.1:4000/v1"
    assert recorded["client_kwargs"]["api_key"] == "key"
    assert recorded["client_kwargs"]["timeout"] == 30
    # loopback 用 SDK 的 DefaultAsyncHttpxClient 關代理，不傳 limits 縮小連線池。
    assert type(recorded["client_kwargs"]["http_client"]).__name__ == "FakeDefaultAsyncHttpxClient"
    assert recorded["client_kwargs"]["http_client"] is recorded["http_client"]
    assert recorded["http_client_kwargs"] == {"trust_env": False, "timeout": 30}
    assert "limits" not in recorded["http_client_kwargs"]


def test_run_benchmark_disables_sdk_retries_without_custom_http_client_on_non_loopback(
    monkeypatch,
) -> None:
    recorded: dict = {}
    _install_fake_openai(monkeypatch, recorded)

    async def fake_stream_chat(client, model, messages, max_tokens, temperature=0.7):
        return _outcome()

    monkeypatch.setattr(async_bench, "stream_chat", fake_stream_chat)

    report = asyncio.run(
        async_bench.run_benchmark(
            settings=_settings(api_host="192.168.1.10", api_port=8000),
            total_requests=1,
            concurrency=1,
            max_tokens=16,
            prompt="hi",
            save_report=False,
        )
    )

    assert report.successful_requests == 1
    assert recorded["client_kwargs"]["max_retries"] == 0
    assert recorded["client_kwargs"]["base_url"] == "http://192.168.1.10:8000/v1"
    assert "http_client" not in recorded["client_kwargs"]
    assert "http_client_kwargs" not in recorded


def _stub_main_run(monkeypatch, captured: dict, successful_requests=1, failed_requests=0) -> None:
    async def fake_run(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            successful_requests=successful_requests, failed_requests=failed_requests
        )

    monkeypatch.setattr(async_bench, "run_benchmark", fake_run)


def test_main_returns_normally_when_some_requests_succeed(monkeypatch) -> None:
    captured: dict = {}
    _stub_main_run(monkeypatch, captured, successful_requests=1, failed_requests=1)
    monkeypatch.setattr(sys, "argv", ["async_bench.py", "-n", "2", "-c", "1"])

    async_bench.main()

    assert captured["total_requests"] == 2
    assert captured["concurrency"] == 1
    assert captured["save_report"] is True


def test_main_exits_nonzero_when_all_requests_fail_and_report_is_saved(monkeypatch) -> None:
    recorded: dict = {}
    _install_fake_openai(monkeypatch, recorded)

    async def failing_stream_chat(client, model, messages, max_tokens, temperature=0.7):
        raise RuntimeError("connection refused")

    saved: list = []

    def fake_save_json(self, output_dir="benchmark_results"):
        saved.append(self)
        return "fake.json"

    monkeypatch.setattr(async_bench, "stream_chat", failing_stream_chat)
    monkeypatch.setattr(async_bench, "get_settings", lambda: _settings())
    monkeypatch.setattr(async_bench.BenchmarkReport, "save_json", fake_save_json)
    monkeypatch.setattr(sys, "argv", ["async_bench.py", "-n", "2", "-c", "1"])

    with pytest.raises(SystemExit) as excinfo:
        async_bench.main()

    assert excinfo.value.code == 1
    # 退出前報告仍照常儲存，內容是全部失敗。
    assert len(saved) == 1
    assert saved[0].successful_requests == 0
    assert saved[0].failed_requests == 2
    assert saved[0].total_requests == 2
    assert recorded["client_kwargs"]["max_retries"] == 0
