from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import re
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "AI_live_test" / "ai_api_load_live.py"
SPEC = importlib.util.spec_from_file_location("ai_api_load_script", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
ai_api_load = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ai_api_load
SPEC.loader.exec_module(ai_api_load)


def result_row(sequence=0, *, ok=True, duration=100, stream=False, ttft=None):
    return ai_api_load.RequestResult(
        sequence,
        "model-a",
        stream,
        1,
        200 if ok else 503,
        ok,
        None if ok else "http_503",
        None,
        duration,
        ttft,
        4,
        2,
        6,
        "request-id",
    )


@pytest.mark.parametrize("duration", [0.5, 12.0])
def test_fixed_arrivals_and_concurrency_delay_are_explicit(monkeypatch, duration):
    class Clock:
        value = 0.0

        def __call__(self):
            return self.value

    clock = Clock()

    async def sleep(seconds):
        clock.value += seconds

    async def request(client, proxy_url, case, **kwargs):
        clock.value += duration
        return result_row(case.sequence, duration=round(duration * 1000))

    monkeypatch.setattr(ai_api_load.time, "perf_counter", clock)
    monkeypatch.setattr(ai_api_load.asyncio, "sleep", sleep)
    monkeypatch.setattr(ai_api_load, "_request_one", request)
    cases = ai_api_load.build_cases(
        ["model-a"],
        [ai_api_load.Credential(1, "ccai_test")],
        requests_per_scenario=2,
        stream_modes=[False],
    )
    rows = asyncio.run(
        ai_api_load.run_cases(
            None,
            "https://site.invalid/api/v1/ai-proxy",
            cases,
            concurrency=1,
            max_tokens=32,
            secrets=[],
            arrival_rpm=6,
        )
    )
    assert [r.scheduled_ms for r in rows] == [0, 10000]
    assert [r.sent_ms for r in rows] == [0, 10000 if duration < 10 else 12000]
    assert ai_api_load.summarize_results(rows)["send_delay_ms"]["max"] == (
        0 if duration < 10 else 2000
    )


def test_success_failure_missing_ttft_and_empty_samples_are_distinct():
    rows = [
        result_row(0, duration=100, stream=True, ttft=20),
        result_row(1, ok=False, duration=70000, stream=True),
    ]
    summary = ai_api_load.summarize_results(rows)
    assert summary["success_latency_ms"] == {
        "samples": 1,
        "p50": 100,
        "p95": 100,
        "p99": 100,
    }
    assert summary["failed_latency_ms"]["p95"] == 70000
    assert summary["ttft_ms"]["samples"] == 1
    assert summary["missing_ttft"] == 1
    assert summary["error_counts"] == {"http_503": 1}
    assert ai_api_load.summarize_results([])["latency_ms"]["p95"] is None


def test_stream_tool_output_and_partial_timeout_preserve_ttft():
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            yield b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"lookup"}}]}}]}\n\n'
            raise httpx.ReadTimeout("secret input")

    def handler(request):
        return httpx.Response(
            200, stream=BrokenStream(), headers={"x-request-id": "tool-id"}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ai_api_load._request_one(
                client,
                "https://site.invalid",
                ai_api_load.LoadCase(
                    0, "model-a", True, ai_api_load.Credential(1, "ccai_secret")
                ),
                max_tokens=32,
                secrets=["ccai_secret"],
            )

    row = asyncio.run(run())
    assert row.error == "timeout" and row.ttft_ms is not None
    assert row.request_id == "tool-id" and "secret input" not in str(row)


def test_empty_nonstream_output_is_not_success():
    def handler(request):
        return httpx.Response(
            200, json={"choices": [{"message": {"content": ""}}], "usage": {}}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ai_api_load._request_one(
                client,
                "https://site.invalid",
                ai_api_load.LoadCase(
                    0, "model-a", False, ai_api_load.Credential(1, "ccai_test")
                ),
                max_tokens=32,
                secrets=[],
            )

    assert not asyncio.run(run()).ok


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1"])
def test_cli_rejects_nonfinite_or_nonpositive_arrival_rpm(value):
    with pytest.raises(SystemExit):
        ai_api_load.build_parser().parse_args(["--arrival-rpm", value])


def test_general_api_probes_are_read_only_separate_and_keep_failures():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "GET" and "authorization" not in request.headers
        return httpx.Response(503)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ai_api_load.probe_general_api(
                client,
                "https://site.invalid/api/v1/utils/health-check/",
                requests=2,
                arrival_rpm=600000,
            )

    rows = asyncio.run(run())
    assert len(rows) == len(calls) == 2
    assert all(r["status_code"] == 503 and r["duration_ms"] >= 0 for r in rows)


def test_custom_prompt_fingerprint_and_timeout_are_reported_without_text():
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    report = ai_api_load.build_report(
        started_at=now,
        completed_at=now,
        proxy_url="https://site.invalid/api/v1/ai-proxy",
        available_models=[],
        selected_models=[],
        credentials=[],
        requests_per_scenario=0,
        concurrency=1,
        max_tokens=512,
        stream_modes=[False],
        results=[],
        prompt="private workload text",
        arrival_rpm=4,
        timeout_seconds=25,
    )
    assert len(report["config"]["prompt_sha256"]) == 64
    assert report["config"]["timeout_seconds"] == 25
    assert report["config"]["arrival_rpm"] == 4
    assert "private workload text" not in str(report)


@pytest.mark.parametrize("stream", [False, True])
def test_length_finish_is_preserved_without_becoming_transport_failure(stream):
    def handler(request):
        if not stream:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "length", "message": {"content": "partial"}}
                    ],
                    "usage": {"total_tokens": 8},
                },
            )
        return httpx.Response(
            200,
            content=(
                b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":"length"}]}\n\n'
                b'data: {"usage":{"total_tokens":8}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ai_api_load._request_one(
                client,
                "https://site.invalid",
                ai_api_load.LoadCase(
                    0, "model-a", stream, ai_api_load.Credential(1, "ccai_test")
                ),
                max_tokens=32,
                secrets=[],
            )

    row = asyncio.run(run())
    assert row.ok and row.truncated and row.finish_reason == "length"
    summary = ai_api_load.summarize_results([row])
    assert summary["success"] == 1 and summary["complete_success"] == 0
    assert summary["truncated"] == 1 and summary["finish_reason_counts"] == {
        "length": 1
    }


def test_cancelled_stream_preserves_first_output_and_usage():
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"partial"}}],"usage":{"total_tokens":3}}\n\n'
            raise asyncio.CancelledError()

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=Stream())
            )
        ) as client:
            with pytest.raises(ai_api_load.RequestCancelled) as caught:
                await ai_api_load._request_one(
                    client,
                    "https://site.invalid",
                    ai_api_load.LoadCase(
                        0, "model-a", True, ai_api_load.Credential(1, "ccai_test")
                    ),
                    max_tokens=32,
                    secrets=[],
                )
            return caught.value.result

    row = asyncio.run(run())
    assert row.error == "cancelled" and row.status_code == 200
    assert row.ttft_ms is not None and row.total_tokens == 3
    assert ai_api_load.summarize_results([row])["all_reported_tokens"]["total"] == 3


@pytest.mark.parametrize(
    "reason", [None, "other", "content_filter", "stop", "tool_calls", "function_call"]
)
def test_complete_success_requires_known_completion_reason(reason):
    from dataclasses import replace

    summary = ai_api_load.summarize_results(
        [replace(result_row(), finish_reason=reason)]
    )
    assert summary["success"] == 1
    assert summary["complete_success"] == (
        1 if reason in {"stop", "tool_calls", "function_call"} else 0
    )
    assert summary["unknown_finish_reason"] == (1 if reason in {None, "other"} else 0)
    assert summary["filtered_output"] == (1 if reason == "content_filter" else 0)


@pytest.mark.parametrize("concurrency", [1, 3])
def test_interrupted_main_writes_completed_cancelled_and_not_sent_rows(
    monkeypatch, tmp_path, concurrency
):
    import json

    sent = []
    original_client = httpx.AsyncClient

    async def run():
        blocked = asyncio.Event()

        async def handler(request):
            if request.url.path.endswith("health-check/"):
                return httpx.Response(200)
            sent.append(request)
            if len(sent) == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"message": {"content": "OK"}, "finish_reason": "stop"}
                        ],
                        "usage": {"total_tokens": 6},
                    },
                )
            if len(sent) == concurrency + 1:
                blocked.set()
            await asyncio.Event().wait()
            raise AssertionError("blocked request must stay pending until cancelled")

        async def preflight(*args):
            return ("model-a",)

        monkeypatch.setattr(
            ai_api_load,
            "load_local_values",
            lambda path: {
                "AI_API_PUBLIC_BASE_URL": "https://site.invalid/api/v1",
                "CCAI_API_KEY_01": "ccai_one",
                "CCAI_API_KEY_02": "ccai_two",
            },
        )
        monkeypatch.setattr(ai_api_load, "preflight_models", preflight)
        monkeypatch.setattr(
            ai_api_load.httpx,
            "AsyncClient",
            lambda **kwargs: original_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
        )
        args = ai_api_load.build_parser().parse_args(
            [
                "--requests",
                str(concurrency + 3),
                "--concurrency",
                str(concurrency),
                "--stream",
                "false",
                "--arrival-rpm",
                "600000",
                "--report-file",
                str(tmp_path / "latest.json"),
            ]
        )
        task = asyncio.create_task(ai_api_load.async_main(args))
        await asyncio.wait_for(blocked.wait(), 2)
        task.cancel()
        exit_code = await task
        assert not [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        return exit_code

    assert asyncio.run(run()) == 130
    report = json.loads((tmp_path / "latest.json").read_text())
    assert report["interrupted"] and len(sent) == concurrency + 1
    assert [row["error"] for row in report["results"]] == [None] + [
        "cancelled"
    ] * concurrency + ["not_sent"] * 2
    assert report["results"][-1]["duration_ms"] is None
    assert report["summary"]["latency_ms"]["samples"] == concurrency + 1
    assert "ccai_one" not in str(report) and "ccai_two" not in str(report)


@pytest.mark.parametrize("count", [20, 100])
def test_percentile_recomputes_raw_samples_with_explicit_population(count):
    assert ai_api_load.percentile(list(range(1, count + 1)), 0.95) == round(
        1 + (count - 1) * 0.95, 2
    )


def test_probe_coverage_does_not_hide_unobserved_ai_tail():
    from dataclasses import replace

    now = ai_api_load.datetime.now(ai_api_load.timezone.utc)
    row = replace(result_row(duration=70000), sent_ms=0, scheduled_ms=0)
    report = ai_api_load.build_report(
        started_at=now,
        completed_at=now,
        proxy_url="https://site.invalid/api/v1/ai-proxy",
        available_models=[],
        selected_models=[],
        credentials=[],
        requests_per_scenario=1,
        concurrency=1,
        max_tokens=32,
        stream_modes=[False],
        results=[row],
        general_api_results=[{"sent_ms": 0, "duration_ms": 10, "status_code": 200}],
    )
    assert report["general_api"]["samples"] == 1
    assert report["general_api"]["covers_ai_completion"] is False
    assert report["general_api"]["tail_unobserved_ms"] == 69990


def test_parse_dotenv_supports_comments_quotes_and_export(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.ai-api-load.local"
    env_file.write_text(
        "# ignored\n"
        "export AI_API_PUBLIC_BASE_URL='https://campus.example/api/v1'\n"
        "CCAI_API_KEY_01=ccai_first\n"
        'CCAI_API_KEY_02="ccai_second" # inline comment\n',
        encoding="utf-8",
    )

    values = ai_api_load.parse_dotenv(env_file)

    assert values == {
        "AI_API_PUBLIC_BASE_URL": "https://campus.example/api/v1",
        "CCAI_API_KEY_01": "ccai_first",
        "CCAI_API_KEY_02": "ccai_second",
    }


def test_load_credentials_sorts_indexes_without_exposing_values() -> None:
    credentials = ai_api_load.load_credentials(
        {
            "CCAI_API_KEY_10": "ccai_tenth",
            "CCAI_API_KEY_02": "ccai_second",
            "CCAI_API_KEY_01": "ccai_first",
        }
    )

    assert [item.index for item in credentials] == [1, 2, 10]
    assert [item.value for item in credentials] == [
        "ccai_first",
        "ccai_second",
        "ccai_tenth",
    ]


def test_load_credentials_rejects_duplicates_and_single_key() -> None:
    with pytest.raises(ai_api_load.LoadConfigurationError, match="duplicate"):
        ai_api_load.load_credentials(
            {
                "CCAI_API_KEY_01": "ccai_same",
                "CCAI_API_KEY_02": "ccai_same",
            }
        )

    with pytest.raises(ai_api_load.LoadConfigurationError, match="at least two"):
        ai_api_load.load_credentials({"CCAI_API_KEY_01": "ccai_only"})


def test_public_proxy_url_rejects_unsafe_shape() -> None:
    assert (
        ai_api_load.public_proxy_url("https://campus.example/api/v1")
        == "https://campus.example/api/v1/ai-proxy"
    )
    assert (
        ai_api_load.public_proxy_url("https://campus.example/api/v1/ai-proxy")
        == "https://campus.example/api/v1/ai-proxy"
    )
    with pytest.raises(ai_api_load.LoadConfigurationError, match="end with /api/v1"):
        ai_api_load.public_proxy_url("https://campus.example")


def test_build_cases_round_robins_credentials() -> None:
    credentials = (
        ai_api_load.Credential(index=1, value="ccai_first"),
        ai_api_load.Credential(index=2, value="ccai_second"),
    )
    cases = ai_api_load.build_cases(
        ["model-a"],
        credentials,
        requests_per_scenario=4,
        stream_modes=(False,),
    )

    assert [case.credential.index for case in cases] == [1, 2, 1, 2]
    assert [case.sequence for case in cases] == [0, 1, 2, 3]


def test_summary_reports_percentiles_without_secrets() -> None:
    credential = ai_api_load.Credential(index=1, value="ccai_secret")
    cases = ai_api_load.build_cases(
        ["model-a"],
        (credential, ai_api_load.Credential(index=2, value="ccai_other")),
        requests_per_scenario=2,
        stream_modes=(False,),
    )
    results = tuple(
        ai_api_load.RequestResult(
            sequence=case.sequence,
            model=case.model,
            stream=case.stream,
            key_index=case.credential.index,
            status_code=200,
            ok=True,
            error=None,
            error_detail=None,
            duration_ms=100 + case.sequence * 100,
            ttft_ms=None,
            prompt_tokens=4,
            completion_tokens=2,
            total_tokens=6,
            request_id=f"request-{case.sequence}",
        )
        for case in cases
    )

    report = ai_api_load.build_report(
        started_at=ai_api_load.datetime.now(ai_api_load.timezone.utc),
        completed_at=ai_api_load.datetime.now(ai_api_load.timezone.utc),
        proxy_url="https://campus.example/api/v1/ai-proxy",
        available_models=("model-a",),
        selected_models=("model-a",),
        credentials=(credential,),
        requests_per_scenario=2,
        concurrency=2,
        max_tokens=32,
        stream_modes=(False,),
        results=results,
    )

    assert report["summary"]["success"] == 2
    assert report["summary"]["latency_ms"]["p95"] == 195.0
    assert "ccai_secret" not in str(report)


def test_non_stream_request_uses_key_and_extracts_usage() -> None:
    credential = ai_api_load.Credential(index=1, value="ccai_secret")
    case = ai_api_load.LoadCase(
        sequence=0,
        model="model-a",
        stream=False,
        credential=credential,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer ccai_secret"
        return httpx.Response(
            200,
            request=request,
            headers={"x-request-id": "request-1"},
            json={
                "choices": [{"message": {"content": "OK"}}],
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 2,
                    "total_tokens": 6,
                },
            },
        )

    async def run() -> ai_api_load.RequestResult:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ai_api_load._request_one(
                client,
                "https://campus.example/api/v1/ai-proxy",
                case,
                max_tokens=32,
                secrets=(credential.value,),
            )

    result = asyncio.run(run())

    assert result.ok is True
    assert result.status_code == 200
    assert result.total_tokens == 6
    assert result.request_id == "request-1"


def test_stream_request_requires_done_and_extracts_ttft_and_usage() -> None:
    credential = ai_api_load.Credential(index=1, value="ccai_stream")
    case = ai_api_load.LoadCase(
        sequence=0,
        model="model-a",
        stream=True,
        credential=credential,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        body = (
            'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode(),
        )

    async def run() -> ai_api_load.RequestResult:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ai_api_load._request_one(
                client,
                "https://campus.example/api/v1/ai-proxy",
                case,
                max_tokens=32,
                secrets=(credential.value,),
            )

    result = asyncio.run(run())

    assert result.ok is True
    assert result.ttft_ms is not None
    assert result.total_tokens == 6


# ─── A31：容量情境 ────────────────────────────────────────────────────────────


def _keys(count: int) -> tuple:
    return tuple(
        ai_api_load.Credential(index=index, value=f"ccai_key{index:02d}")
        for index in range(1, count + 1)
    )


def _per_key(cases) -> dict[int, int]:
    counts: dict[int, int] = {}
    for case in cases:
        counts[case.credential.index] = counts.get(case.credential.index, 0) + 1
    return counts


@pytest.mark.parametrize(
    ("scenario", "total", "keys", "expected"),
    [
        ("burst", 100, 34, 100),
        ("overflow", 118, 40, 118),
        ("fairness", 999, 10, 12),
    ],
)
def test_scenario_cases_spread_requests_with_at_most_three_per_key(
    scenario, total, keys, expected
) -> None:
    cases = ai_api_load.scenario_cases(
        scenario, "model-a", _keys(keys), total=total, stream=False
    )
    counts = _per_key(cases)
    assert len(cases) == expected
    assert [case.sequence for case in cases] == list(range(expected))
    assert max(counts.values()) <= 3
    assert {case.model for case in cases} == {"model-a"}
    if scenario == "fairness":
        assert counts == {1: 3, **dict.fromkeys(range(2, keys + 1), 1)}
    else:
        assert max(counts.values()) - min(counts.values()) <= 1
        assert len(counts) == keys


def test_scenario_refuses_more_than_three_requests_on_one_key() -> None:
    with pytest.raises(ai_api_load.LoadConfigurationError, match="34 keys"):
        ai_api_load.scenario_cases("burst", "m", _keys(33), total=100, stream=False)


def test_simultaneous_scenario_sends_every_request_at_once(monkeypatch) -> None:
    in_flight: dict[int, int] = {}
    peaks = {"total": 0, "per_key": 0}
    release = asyncio.Event()

    async def request(client, proxy_url, case, **kwargs):
        index = case.credential.index
        in_flight[index] = in_flight.get(index, 0) + 1
        peaks["total"] = max(peaks["total"], sum(in_flight.values()))
        peaks["per_key"] = max(peaks["per_key"], in_flight[index])
        if peaks["total"] == 100:
            release.set()
        await release.wait()
        in_flight[index] -= 1
        return result_row(case.sequence)

    monkeypatch.setattr(ai_api_load, "_request_one", request)
    cases = ai_api_load.scenario_cases(
        "burst", "model-a", _keys(34), total=100, stream=False
    )
    slots = [None] * len(cases)
    asyncio.run(
        asyncio.wait_for(
            ai_api_load.run_simultaneous(
                None,
                "https://site.invalid/api/v1/ai-proxy",
                cases,
                max_tokens=32,
                secrets=[],
                result_slots=slots,
            ),
            5,
        )
    )
    assert peaks == {"total": 100, "per_key": 3}
    assert all(slot is not None and slot.scheduled_ms == 0 for slot in slots)


class VirtualClock:
    """假時鐘：sleep 登記喚醒時間，所有 task 都卡住時才前進到最早的一個。"""

    def __init__(self, real_sleep) -> None:
        self.now = 0.0
        self.real_sleep = real_sleep
        self.sleepers: list = []
        self.order = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        self.order += 1
        self.sleepers.append((self.now + max(0.0, seconds), self.order, future))
        await future

    async def run(self, coroutine):
        task = asyncio.ensure_future(coroutine)
        while not task.done():
            for _ in range(20):
                await self.real_sleep(0)
            if task.done() or not self.sleepers:
                continue
            self.sleepers.sort(key=lambda item: item[:2])
            wake, _, future = self.sleepers.pop(0)
            self.now = max(self.now, wake)
            future.set_result(None)
        return task.result()


def test_retry_storm_honours_retry_after_and_stops_at_duration(monkeypatch) -> None:
    clock = VirtualClock(asyncio.sleep)
    sends: dict[asyncio.Task, list[tuple[int, float]]] = {}
    in_flight: dict[int, int] = {}
    peak_per_key = 0

    async def request(client, proxy_url, case, **kwargs):
        nonlocal peak_per_key
        index = case.credential.index
        sends.setdefault(asyncio.current_task(), []).append((index, clock.now))
        in_flight[index] = in_flight.get(index, 0) + 1
        peak_per_key = max(peak_per_key, in_flight[index])
        await clock.sleep(0.5)
        in_flight[index] -= 1
        status, retry_after, scope = {
            1: (429, 2, "account"),
            2: (503, None, None),
            3: (200, None, None),
        }[index]
        return replace(
            result_row(case.sequence, ok=status == 200),
            key_index=index,
            status_code=status,
            retry_after=retry_after,
            rejection_scope=scope,
        )

    monkeypatch.setattr(ai_api_load.time, "perf_counter", clock)
    monkeypatch.setattr(ai_api_load.asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(ai_api_load, "_request_one", request)
    rows: list = []

    async def run() -> None:
        await clock.run(
            ai_api_load.run_retry_storm(
                None,
                "https://site.invalid/api/v1/ai-proxy",
                "model-a",
                _keys(3),
                stream=False,
                duration=10.0,
                max_tokens=32,
                secrets=[],
                rows=rows,
            )
        )

    asyncio.run(run())

    assert len(sends) == 9  # 每把 key 3 個並行
    assert peak_per_key == 3
    gaps = {1: 2.5, 2: 1.5, 3: 0.5}  # 回應 0.5 秒＋Retry-After（沒有則 1 秒）
    for worker_sends in sends.values():
        index = worker_sends[0][0]
        times = [when for _, when in worker_sends]
        assert times[0] == 0.0 and max(times) < 10.0
        assert all(
            later - earlier == pytest.approx(gaps[index])
            for earlier, later in zip(times, times[1:], strict=False)
        )
        assert len(times) == math.ceil(10.0 / gaps[index])
    assert len(rows) == sum(len(worker) for worker in sends.values())
    summary = ai_api_load.summarize_results(rows)
    assert summary["by_key"]["01"]["status_counts"] == {"429": 12}
    assert summary["by_key"]["02"]["status_counts"] == {"503": 21}
    assert summary["by_key"]["03"]["status_counts"] == {"200": 60}
    assert summary["retry_after_503"] == {"missing": 21}
    assert summary["rate_limit_scopes"] == {"account": 12}


@pytest.mark.parametrize("stream", [False, True])
def test_rejections_record_retry_after_and_scope(stream) -> None:
    credential = ai_api_load.Credential(index=7, value="ccai_secret")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["x-case"] == "busy":
            return httpx.Response(
                503,
                headers={"retry-after": "7"},
                json={"error": {"code": "server_busy"}},
            )
        return httpx.Response(
            429,
            headers={"retry-after": "1"},
            json={"detail": {"error": "rate_limit_exceeded", "scope": "in_progress"}},
        )

    async def run(case_name: str) -> ai_api_load.RequestResult:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), headers={"x-case": case_name}
        ) as client:
            return await ai_api_load._request_one(
                client,
                "https://campus.example/api/v1/ai-proxy",
                ai_api_load.LoadCase(0, "model-a", stream, credential),
                max_tokens=32,
                secrets=(credential.value,),
            )

    busy = asyncio.run(run("busy"))
    limited = asyncio.run(run("limited"))
    assert (busy.status_code, busy.retry_after, busy.rejection_scope) == (503, 7, None)
    assert (limited.status_code, limited.retry_after, limited.rejection_scope) == (
        429,
        1,
        "in_progress",
    )
    report = ai_api_load.build_report(
        started_at=ai_api_load.datetime.now(ai_api_load.timezone.utc),
        completed_at=ai_api_load.datetime.now(ai_api_load.timezone.utc),
        proxy_url="https://campus.example/api/v1/ai-proxy",
        available_models=("model-a",),
        selected_models=("model-a",),
        credentials=(credential,),
        requests_per_scenario=2,
        concurrency=3,
        max_tokens=32,
        stream_modes=(stream,),
        results=(busy, limited),
        scenario={"name": "overflow", "keys": 1, "total": 2},
    )
    assert report["summary"]["by_key"] == {
        "07": {
            "total": 2,
            "success": 0,
            "status_counts": {"429": 1, "503": 1},
            "latency_ms": report["summary"]["by_key"]["07"]["latency_ms"],
        }
    }
    assert report["summary"]["retry_after_503"] == {"7": 1}
    assert report["summary"]["rate_limit_scopes"] == {"in_progress": 1}
    assert report["config"]["scenario"]["name"] == "overflow"
    assert "ccai_secret" not in json.dumps(report)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--scenario", "burst"], "exactly one --model"),
        (["--scenario", "burst", "--model", "m", "--stream", "both"], "--stream"),
        (["--scenario", "fairness", "--model", "m", "--keys", "5"], "--keys 5"),
    ],
)
def test_scenario_cli_rejects_unsafe_combinations(tmp_path, argv, message) -> None:
    env_file = tmp_path / ".env.ai-api-load.local"
    env_file.write_text(
        "AI_API_PUBLIC_BASE_URL=https://campus.example/api/v1\n"
        + "".join(f"CCAI_API_KEY_0{index}=ccai_key{index}\n" for index in (1, 2))
    )
    args = ai_api_load.build_parser().parse_args(["--env-file", str(env_file), *argv])
    with pytest.raises(ai_api_load.LoadConfigurationError, match=re.escape(message)):
        asyncio.run(ai_api_load.async_main(args))


def test_scenario_cases_follow_the_account_in_progress_limit() -> None:
    cases = ai_api_load.scenario_cases(
        "overflow", "model-a", _keys(10), total=118, stream=False, per_key=12
    )
    assert len(cases) == 118 and max(_per_key(cases).values()) == 12
    with pytest.raises(
        ai_api_load.LoadConfigurationError, match="raise the in-progress limit to 12"
    ):
        ai_api_load.scenario_cases(
            "overflow", "model-a", _keys(10), total=118, stream=False, per_key=11
        )


OK_STATUS = {
    "limit_per_minute": 20,
    "current_usage": 0,
    "remaining": 20,
    "reset_at": "2026-12-09T00:01:00Z",
    "source": "role_default",
    "model_limits": [],
    "max_in_progress": 3,
    "in_progress": 0,
    "disabled": False,
    "error": None,
}


def _run_closed_loop(monkeypatch, tmp_path, status_for, argv):
    """mock 遠端：/models、/rate-limit/status 依 key 編號回應，生成端點計數。"""
    generated: list[int] = []
    original_client = httpx.AsyncClient

    def key_index(request: httpx.Request) -> int:
        return int(request.headers["authorization"].removeprefix("Bearer ccai_key"))

    def handler(request: httpx.Request) -> httpx.Response:
        index = key_index(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "model-a"}]})
        if request.url.path.endswith("/rate-limit/status"):
            code, body = status_for(index, len(generated))
            return httpx.Response(code, json=body)
        generated.append(index)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 6},
            },
        )

    env_file = tmp_path / ".env.ai-api-load.local"
    env_file.write_text(
        "AI_API_PUBLIC_BASE_URL=https://campus.example/api/v1\n"
        + "".join(f"CCAI_API_KEY_0{index}=ccai_key{index}\n" for index in (1, 2, 3))
    )
    monkeypatch.setattr(ai_api_load, "POSTFLIGHT_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(
        ai_api_load.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    report_file = tmp_path / "latest.json"
    args = ai_api_load.build_parser().parse_args(
        [
            "--env-file",
            str(env_file),
            "--model",
            "model-a",
            "--report-file",
            str(report_file),
            *argv,
        ]
    )
    return args, generated, report_file


def test_closed_loop_checks_every_key_before_and_after(monkeypatch, tmp_path) -> None:
    args, generated, report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        lambda index, sent: (200, OK_STATUS),
        ["--scenario", "burst", "--total", "9"],
    )
    assert asyncio.run(ai_api_load.async_main(args)) == 0
    assert sorted(generated) == [1, 1, 1, 2, 2, 2, 3, 3, 3]
    report = json.loads(report_file.read_text())
    scenario = report["config"]["scenario"]
    assert scenario["per_key"] == 3
    keys = {"01", "02", "03"}
    assert set(scenario["preflight"]) == set(scenario["postflight"]) == keys
    assert scenario["postflight"]["02"]["in_progress"] == 0
    assert scenario["postflight_leaked_keys"] == []
    assert "ccai_key" not in report_file.read_text()


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ((401, {"detail": "invalid"}), "HTTP 401"),
        ((200, {**OK_STATUS, "source": "admin", "max_in_progress": None}), "admin"),
        ((200, {**OK_STATUS, "in_progress": 1}), "already has 1"),
        ((200, {**OK_STATUS, "remaining": 2}), "2 request(s) of model-a left"),
        ((200, {**OK_STATUS, "disabled": True}), "unavailable"),
        (
            (
                200,
                {
                    **OK_STATUS,
                    "model_limits": [
                        {"model": "model-a", "limit": 0, "current": 0, "remaining": 0}
                    ],
                },
            ),
            "offline",
        ),
        (
            (
                200,
                {
                    **OK_STATUS,
                    "model_limits": [
                        {"model": "model-a", "limit": 10, "current": 8, "remaining": 2}
                    ],
                },
            ),
            "2 request(s) of model-a left",
        ),
        ((200, {**OK_STATUS, "max_in_progress": 2}), "raise the in-progress limit"),
    ],
)
def test_preflight_failure_sends_no_generation_request(
    monkeypatch, tmp_path, status, message
) -> None:
    args, generated, report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        lambda index, sent: status if index == 2 else (200, OK_STATUS),
        ["--scenario", "burst", "--total", "9"],
    )
    with pytest.raises(
        (ai_api_load.RemoteAPIError, ai_api_load.LoadConfigurationError)
    ) as caught:
        asyncio.run(ai_api_load.async_main(args))
    assert message in str(caught.value)
    if "in-progress limit" not in message:
        assert "key 02" in str(caught.value)
    assert "ccai_key" not in str(caught.value)
    assert generated == []
    assert not report_file.exists()


def test_postflight_fails_when_in_progress_does_not_return_to_zero(
    monkeypatch, tmp_path
) -> None:
    def status_for(index, sent):
        # fairness 先送第一把 key 的 FAIRNESS_FIRST_KEY 個、等
        # in_progress 達到該數才送其餘的：送出前回 0，前導送出
        # 後、全部送完前回 FAIRNESS_FIRST_KEY，全部送完後回 1
        # （這就是要驗的「沒有回到 0」）。
        if index != 1 or sent == 0:
            in_progress = 0
        elif sent < 5:
            in_progress = ai_api_load.FAIRNESS_FIRST_KEY
        else:
            in_progress = 1
        return 200, {**OK_STATUS, "in_progress": in_progress}

    args, generated, report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        status_for,
        ["--scenario", "fairness"],
    )
    assert asyncio.run(ai_api_load.async_main(args)) == 1
    assert len(generated) == 5
    report = json.loads(report_file.read_text())
    assert report["config"]["scenario"]["postflight_leaked_keys"] == ["01"]


def test_retry_storm_runs_the_account_in_progress_limit_per_key(
    monkeypatch, tmp_path
) -> None:
    seen: list[int] = []

    async def storm(*args, per_key, **kwargs):
        seen.append(per_key)
        # 照真正的 run_retry_storm 的介面把結果留在 rows 裡：
        # 全程沒有成功請求不算通過（cli._retry_scenario_exit_code）。
        kwargs["rows"].append(result_row(0))

    monkeypatch.setattr(ai_api_load, "run_retry_storm", storm)
    args, generated, report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        lambda index, sent: (200, {**OK_STATUS, "max_in_progress": 12}),
        ["--scenario", "retry-storm", "--duration", "1"],
    )
    assert asyncio.run(ai_api_load.async_main(args)) == 0
    assert seen == [12]
    report = json.loads(report_file.read_text())
    assert report["config"]["scenario"]["per_key"] == 12
    assert report["config"]["concurrency"] == 36


def test_allow_admin_runs_queue_scenarios_with_admin_keys(monkeypatch, tmp_path) -> None:
    admin = {
        **OK_STATUS,
        "source": "admin",
        "limit_per_minute": None,
        "remaining": None,
        "max_in_progress": None,
    }
    args, generated, report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        lambda index, sent: (200, admin),
        ["--scenario", "overflow", "--total", "9", "--allow-admin"],
    )
    assert asyncio.run(ai_api_load.async_main(args)) == 0
    assert len(generated) == 9
    scenario = json.loads(report_file.read_text())["config"]["scenario"]
    assert scenario["per_key"] == ai_api_load.ADMIN_PER_KEY
    assert scenario["allow_admin"] is True
    assert scenario["postflight_leaked_keys"] == []


def test_unlimited_account_passes_preflight_with_default_concurrency(
    monkeypatch, tmp_path
) -> None:
    unlimited = {
        **OK_STATUS,
        "limit_per_minute": None,
        "remaining": None,
        "max_in_progress": None,
        "source": "user_override",
    }
    args, generated, report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        lambda index, sent: (200, unlimited),
        ["--scenario", "overflow", "--total", "9"],
    )
    assert asyncio.run(ai_api_load.async_main(args)) == 0
    assert len(generated) == 9
    scenario = json.loads(report_file.read_text())["config"]["scenario"]
    assert scenario["per_key"] == ai_api_load.ADMIN_PER_KEY


def test_model_remaining_counts_calls_not_account_points(monkeypatch, tmp_path) -> None:
    """帳號只剩 2 點，但 N=100 的模型還能用 10 次：以模型的 remaining 為準。"""
    status = {
        **OK_STATUS,
        "remaining": 2,
        "model_limits": [
            {"model": "model-a", "limit": 100, "current": 90, "remaining": 10}
        ],
    }
    args, generated, _report_file = _run_closed_loop(
        monkeypatch,
        tmp_path,
        lambda index, sent: (200, status),
        ["--scenario", "burst", "--total", "9"],
    )
    assert asyncio.run(ai_api_load.async_main(args)) == 0
    assert len(generated) == 9


def test_per_key_is_capped_by_the_connection_pool() -> None:
    statuses = {1: {**OK_STATUS, "max_in_progress": 200}}
    assert ai_api_load._per_key(statuses) == ai_api_load.MAX_IN_PROGRESS_CAP
