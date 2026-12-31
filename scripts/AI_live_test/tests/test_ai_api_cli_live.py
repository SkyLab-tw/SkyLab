"""壓測入口（cli）的離線測試：環境變數覆寫、後置檢查失敗仍寫報告、退出碼。"""

from __future__ import annotations

import argparse
import asyncio

import pytest
from ai_api_live import cli
from ai_api_live.core import Credential, RemoteAPIError, RequestResult
from ai_api_live.env import load_local_values
from ai_api_live.settings import CAPACITY_ENV, SEATS_ENV


def _result(
    sequence: int = 0, *, status_code: int | None = 200, ok: bool = True, error=None
) -> RequestResult:
    return RequestResult(
        sequence=sequence,
        model="model-a",
        stream=False,
        key_index=1,
        status_code=status_code,
        ok=ok,
        error=error,
        error_detail=None,
        duration_ms=1,
        ttft_ms=None,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        request_id=None,
    )


# ── 環境變數覆寫 ─────────────────────────────────────────────
def test_load_local_values_env_overrides_capacity_and_seats(tmp_path):
    path = tmp_path / ".env.ai-api-load.local"
    path.write_text(
        "AI_API_PUBLIC_BASE_URL=https://example.test/api/v1\n"
        "AI_API_CAPACITY=model-a=60\n"
        "AI_API_SEATS=model-a=24\n",
        encoding="utf-8",
    )
    values = load_local_values(
        path,
        environ={
            CAPACITY_ENV: "model-a=30",
            SEATS_ENV: "model-a=12",
            "UNRELATED_SETTING": "ignored",
        },
    )
    assert values[CAPACITY_ENV] == "model-a=30"
    assert values[SEATS_ENV] == "model-a=12"
    assert "UNRELATED_SETTING" not in values


def test_load_local_values_reads_capacity_and_seats_from_environ_without_file(
    tmp_path,
):
    values = load_local_values(
        tmp_path / "missing.env",
        environ={CAPACITY_ENV: "model-a=60", SEATS_ENV: "model-a=24"},
    )
    assert values[CAPACITY_ENV] == "model-a=60"
    assert values[SEATS_ENV] == "model-a=24"


def test_load_local_values_empty_env_value_keeps_file_value(tmp_path):
    path = tmp_path / ".env.ai-api-load.local"
    path.write_text("AI_API_CAPACITY=model-a=60\n", encoding="utf-8")
    values = load_local_values(path, environ={CAPACITY_ENV: "  "})
    assert values[CAPACITY_ENV] == "model-a=60"


# ── overflow／retry-storm 退出碼 ──────────────────────────────
@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([_result(0), _result(1, status_code=503, ok=False)], 0),
        ([_result(0), _result(1, status_code=429, ok=False)], 0),
        ([_result(0), _result(1, status_code=502, ok=False)], 1),
        ([_result(0), _result(1, status_code=500, ok=False)], 1),
        ([_result(0), _result(1, status_code=401, ok=False)], 1),
        ([_result(0), _result(1, status_code=200, ok=False, error="invalid_response")], 1),
        ([_result(0, status_code=None, ok=False, error="transport_error")], 1),
        (
            [
                _result(0, status_code=429, ok=False),
                _result(1, status_code=503, ok=False),
            ],
            1,
        ),
        ([], 1),
    ],
)
def test_retry_scenario_exit_code(results, expected):
    assert cli._retry_scenario_exit_code(results) == expected


# ── run_scenario 後置檢查 ─────────────────────────────────────
def _statuses():
    return {
        index: {
            "source": "role_default",
            "limit_per_minute": 20,
            "current_usage": 0,
            "remaining": 10,
            "max_in_progress": 3,
            "in_progress": 0,
            "disabled": False,
            "error": None,
            "model_limits": {"model-a": {"limit": 20, "remaining": 10}},
        }
        for index in (1, 2)
    }


def _args(tmp_path, **overrides):
    values = {
        "scenario": "burst",
        "timeout": 5.0,
        "duration": 60.0,
        "total": 2,
        "max_tokens": 1,
        "prompt": "Reply with OK.",
        "report_file": tmp_path / "latest.json",
        "allow_admin": False,
        "model": ["model-a"],
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _patch_scenario(monkeypatch, *, results, postflight):
    captured: list = []

    async def fake_preflight_models(_client, _proxy_url, _credentials):
        return ("model-a",)

    async def fake_preflight_status(_client, _proxy_url, _credentials, **_kwargs):
        return _statuses()

    async def fake_run_simultaneous(_client, _proxy_url, cases, *, result_slots, **_kwargs):
        for index, _case in enumerate(cases):
            result_slots[index] = results[index]

    async def fake_postflight(_client, _proxy_url, _credentials):
        return await postflight()

    monkeypatch.setattr(cli, "preflight_models", fake_preflight_models)
    monkeypatch.setattr(cli, "preflight_status", fake_preflight_status)
    monkeypatch.setattr(cli, "run_simultaneous", fake_run_simultaneous)
    monkeypatch.setattr(cli, "postflight_status", fake_postflight)
    monkeypatch.setattr(
        cli, "_atomic_write_json", lambda path, report: captured.append((path, report))
    )
    return captured


_CREDENTIALS = (Credential(1, "ccai_key1"), Credential(2, "ccai_key2"))
_PROXY_URL = "https://example.test/api/v1/ai-proxy"


async def test_run_scenario_fairness_passes_lead_to_run_simultaneous(
    monkeypatch, tmp_path
):
    # fairness 必須分段送：lead=FAIRNESS_FIRST_KEY（3）並帶 lead_ready，
    # 其餘情境不帶。假的 run_simultaneous 不呼叫 lead_ready，只驗證傳參。
    seen: dict = {}

    async def fake_preflight_models(_client, _proxy_url, _credentials):
        return ("model-a",)

    async def fake_preflight_status(_client, _proxy_url, _credentials, **_kwargs):
        return _statuses()

    async def fake_run_simultaneous(_client, _proxy_url, cases, *, result_slots, **kwargs):
        seen.update(kwargs)
        for index, _case in enumerate(cases):
            result_slots[index] = _result(index)

    async def fake_postflight(_client, _proxy_url, _credentials):
        return _statuses(), []

    monkeypatch.setattr(cli, "preflight_models", fake_preflight_models)
    monkeypatch.setattr(cli, "preflight_status", fake_preflight_status)
    monkeypatch.setattr(cli, "run_simultaneous", fake_run_simultaneous)
    monkeypatch.setattr(cli, "postflight_status", fake_postflight)
    monkeypatch.setattr(cli, "_atomic_write_json", lambda path, report: None)
    # 2 把 key 的 fairness 要 3+1=4 個請求，_result 只用於填槽。
    code = await cli.run_scenario(
        _args(tmp_path, scenario="fairness", total=4),
        _PROXY_URL,
        _CREDENTIALS,
        False,
    )
    assert code == 0
    assert seen.get("lead") == 3
    assert callable(seen.get("lead_ready"))


async def test_run_scenario_writes_report_when_postflight_status_fails(
    monkeypatch, tmp_path, capsys
):
    async def failing_postflight():
        raise RemoteAPIError("key 01 rate-limit status returned HTTP 502")

    captured = _patch_scenario(
        monkeypatch,
        results=[_result(0), _result(1)],
        postflight=failing_postflight,
    )
    code = await cli.run_scenario(_args(tmp_path), _PROXY_URL, _CREDENTIALS, False)
    assert code == 1
    assert len(captured) == 1
    report = captured[0][1]
    assert report["summary"]["success"] == 2
    scenario = report["config"]["scenario"]
    assert "HTTP 502" in scenario["postflight_error"]
    assert "postflight" not in scenario
    assert "HTTP 502" in capsys.readouterr().err


async def test_run_scenario_writes_report_when_postflight_is_cancelled(
    monkeypatch, tmp_path
):
    async def cancelled_postflight():
        raise asyncio.CancelledError

    captured = _patch_scenario(
        monkeypatch,
        results=[_result(0), _result(1)],
        postflight=cancelled_postflight,
    )
    code = await cli.run_scenario(_args(tmp_path), _PROXY_URL, _CREDENTIALS, False)
    assert code == 130
    assert len(captured) == 1
    report = captured[0][1]
    assert report["interrupted"] is True
    assert report["config"]["scenario"]["postflight_error"] == (
        "interrupted during postflight"
    )


async def test_run_scenario_overflow_all_502_returns_1(monkeypatch, tmp_path):
    async def ok_postflight():
        return _statuses(), []

    captured = _patch_scenario(
        monkeypatch,
        results=[
            _result(0, status_code=502, ok=False, error="http_502"),
            _result(1, status_code=502, ok=False, error="http_502"),
        ],
        postflight=ok_postflight,
    )
    code = await cli.run_scenario(
        _args(tmp_path, scenario="overflow"), _PROXY_URL, _CREDENTIALS, False
    )
    assert code == 1
    assert len(captured) == 1


async def test_run_scenario_overflow_with_503_returns_0(monkeypatch, tmp_path):
    async def ok_postflight():
        return _statuses(), []

    captured = _patch_scenario(
        monkeypatch,
        results=[_result(0), _result(1, status_code=503, ok=False)],
        postflight=ok_postflight,
    )
    code = await cli.run_scenario(
        _args(tmp_path, scenario="overflow"), _PROXY_URL, _CREDENTIALS, False
    )
    assert code == 0
    assert len(captured) == 1
