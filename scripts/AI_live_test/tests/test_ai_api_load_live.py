"""load.py 的離線測試：情境錯誤訊息、fairness 送出順序、同時送出收尾、retry-storm 退避。"""

from __future__ import annotations

import asyncio

import pytest
from ai_api_live import load
from ai_api_live import queue_checks as qc
from ai_api_live.checks import FAIL, PASS
from ai_api_live.core import (
    Credential,
    LoadCase,
    LoadConfigurationError,
    RequestCancelled,
    RequestResult,
)


def _cred(index: int) -> Credential:
    return Credential(index, f"ccai_key{index}")


def _result(
    sequence: int,
    *,
    key: int,
    status: int | None = 200,
    ok: bool = True,
    error: str | None = None,
    duration_ms: int | None = 1,
    sent_ms: int | None = 0,
    retry_after: int | None = None,
) -> RequestResult:
    return RequestResult(
        sequence,
        "m",
        False,
        key,
        status,
        ok,
        error,
        None,
        duration_ms,
        None,
        1,
        1,
        2,
        "id",
        scheduled_ms=sent_ms,
        sent_ms=sent_ms,
        retry_after=retry_after,
    )


# ── L-855：fairness 的錯誤訊息不要用 total 算金鑰數 ──────────
def test_fairness_limit_error_does_not_suggest_more_keys():
    credentials = tuple(_cred(i) for i in range(1, 6))
    for total in (100, 0):
        with pytest.raises(LoadConfigurationError) as caught:
            load.scenario_cases(
                "fairness", "m", credentials, total=total, stream=False, per_key=2
            )
        message = str(caught.value)
        assert "use at least" not in message
        assert "50 keys" not in message
        assert "raise the in-progress limit to 3" in message


def test_burst_limit_error_still_suggests_more_keys():
    credentials = tuple(_cred(i) for i in range(1, 6))
    with pytest.raises(LoadConfigurationError) as caught:
        load.scenario_cases(
            "burst", "m", credentials, total=100, stream=False, per_key=2
        )
    assert "use at least 50 keys" in str(caught.value)


# ── L-1612：fairness 先送 key 01 的全部請求 ──────────────────
def test_fairness_cases_send_first_key_first():
    credentials = tuple(_cred(i) for i in range(1, 6))
    cases = load.scenario_cases(
        "fairness", "m", credentials, total=0, stream=False, per_key=3
    )
    assert [case.credential.index for case in cases] == [1, 1, 1, 2, 3, 4, 5]
    assert [case.sequence for case in cases] == list(range(7))


def test_burst_cases_stay_round_robin():
    credentials = tuple(_cred(i) for i in range(1, 4))
    cases = load.scenario_cases(
        "burst", "m", credentials, total=7, stream=False, per_key=3
    )
    assert [case.credential.index for case in cases] == [1, 2, 3, 1, 2, 3, 1]


def _fairness_results(service_order):
    """以 service_order（cases 的 index 順序）模擬單席位佇列：耗時依放行位置。"""
    credentials = tuple(_cred(i) for i in range(1, 6))
    cases = load.scenario_cases(
        "fairness", "m", credentials, total=0, stream=False, per_key=3
    )
    position = {case_index: pos for pos, case_index in enumerate(service_order)}
    return [
        _result(case.sequence, key=case.credential.index, duration_ms=(position[i] + 1) * 2000)
        for i, case in enumerate(cases)
    ]


def test_fairness_fifo_order_fails_the_judge():
    # 純先到先服務：依送出順序放行（key 01 的第 2、3 個最先完成）
    results = _fairness_results([0, 1, 2, 3, 4, 5, 6])
    assert qc.judge_fairness(results, first_key=1, leaked=[]).status == FAIL


def test_fairness_fair_order_passes_the_judge():
    # 公平排隊：每人第一個先放行，key 01 的第 2、3 個排在最後
    results = _fairness_results([0, 3, 4, 5, 6, 1, 2])
    assert qc.judge_fairness(results, first_key=1, leaked=[]).status == PASS


# ── L-1612：run_simultaneous 的 lead 階段 ─────────────────────
async def test_run_simultaneous_lead_waits_before_rest(monkeypatch):
    cases = tuple(LoadCase(i, "m", False, _cred(i + 1)) for i in range(5))
    started_order: list[int] = []

    async def fake_request(_client, _proxy_url, case, **_kwargs):
        started_order.append(case.sequence)
        await asyncio.sleep(0.01)
        return _result(case.sequence, key=case.credential.index)

    monkeypatch.setattr(load, "_request_one", fake_request)
    ready = asyncio.Event()

    async def lead_ready():
        # 等前 2 個真的開始，才放行後段。
        while len(started_order) < 2:
            await asyncio.sleep(0.005)
        ready.set()

    slots: list[RequestResult | None] = [None] * len(cases)
    await load.run_simultaneous(
        None, "https://example.test/ai-proxy", cases,
        max_tokens=1, secrets=(), result_slots=slots,
        lead=2, lead_ready=lead_ready,
    )
    assert ready.is_set()
    assert sorted(started_order) == list(range(5))
    assert sorted(started_order[:2]) == [0, 1]
    assert sorted(started_order[2:]) == [2, 3, 4]
    assert all(slot is not None and slot.ok for slot in slots)
    # 後段是 lead_ready 回來後才建立，sent_ms 不早於前段。
    assert slots[2].sent_ms >= slots[0].sent_ms


async def test_run_simultaneous_lead_ready_failure_cancels_lead_only(monkeypatch):
    cases = tuple(LoadCase(i, "m", False, _cred(i + 1)) for i in range(4))
    sent: list[int] = []

    async def fake_request(_client, _proxy_url, case, **_kwargs):
        sent.append(case.sequence)
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise RequestCancelled(
                _result(case.sequence, key=case.credential.index, status=None, ok=False, error="cancelled")
            ) from None
        return _result(case.sequence, key=case.credential.index)

    monkeypatch.setattr(load, "_request_one", fake_request)

    async def failing_lead_ready():
        await asyncio.sleep(0.01)
        raise RuntimeError("lead not ready")

    slots: list[RequestResult | None] = [None] * len(cases)
    with pytest.raises(RuntimeError, match="lead not ready"):
        await load.run_simultaneous(
            None, "https://example.test/ai-proxy", cases,
            max_tokens=1, secrets=(), result_slots=slots,
            lead=2, lead_ready=failing_lead_ready,
        )
    # 只送前 2 個，後段一個都沒送；前 2 個被取消並收尾。
    assert sorted(sent) == [0, 1]
    assert slots[0] is not None and slots[0].error == "cancelled"
    assert slots[1] is not None and slots[1].error == "cancelled"
    assert slots[2] is None and slots[3] is None


# ── wait_first_key_in_progress ──────────────────────────────
async def test_wait_first_key_in_progress_waits_for_expected(monkeypatch):
    seen = iter([{"in_progress": 0}, {"in_progress": 1}, {"in_progress": 3}])

    async def fake_fetch_status(_client, _proxy_url, _credential):
        return next(seen)

    monkeypatch.setattr(load, "fetch_status", fake_fetch_status)
    await load.wait_first_key_in_progress(
        None, "https://example.test/ai-proxy", _cred(1),
        expected=3, timeout_seconds=1.0, poll_seconds=0.001, buffer_seconds=0.001,
    )


async def test_wait_first_key_in_progress_times_out(monkeypatch):
    async def fake_fetch_status(_client, _proxy_url, _credential):
        return {"in_progress": 1}

    monkeypatch.setattr(load, "fetch_status", fake_fetch_status)
    with pytest.raises(LoadConfigurationError, match="did not reach"):
        await load.wait_first_key_in_progress(
            None, "https://example.test/ai-proxy", _cred(1),
            expected=3, timeout_seconds=0.02, poll_seconds=0.005, buffer_seconds=0,
        )


async def test_wait_first_key_in_progress_detects_early_completion(monkeypatch):
    seen = iter([{"in_progress": 2}, {"in_progress": 1}])

    async def fake_fetch_status(_client, _proxy_url, _credential):
        return next(seen)

    monkeypatch.setattr(load, "fetch_status", fake_fetch_status)
    with pytest.raises(LoadConfigurationError, match="finished a request"):
        await load.wait_first_key_in_progress(
            None, "https://example.test/ai-proxy", _cred(1),
            expected=3, timeout_seconds=1.0, poll_seconds=0.001, buffer_seconds=0,
        )


# ── L-856：run_simultaneous 被取消時要等所有子工作收尾 ────────
async def test_run_simultaneous_waits_for_slow_child_after_first_cancels(monkeypatch):
    cases = (
        LoadCase(0, "m", False, _cred(1)),
        LoadCase(1, "m", False, _cred(2)),
    )

    async def fake_request(_client, _proxy_url, case, **_kwargs):
        if case.sequence == 0:
            raise RequestCancelled(_result(0, key=1, status=None, ok=False, error="cancelled"))
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise RequestCancelled(
                _result(1, key=2, status=None, ok=False, error="cancelled")
            ) from None
        return _result(1, key=2)

    monkeypatch.setattr(load, "_request_one", fake_request)
    slots: list[RequestResult | None] = [None, None]
    with pytest.raises(RequestCancelled):
        await load.run_simultaneous(
            None, "https://example.test/ai-proxy", cases,
            max_tokens=1, secrets=(), result_slots=slots,
        )
    assert slots[0] is not None and slots[0].error == "cancelled"
    assert slots[1] is not None and slots[1].error == "cancelled"


async def test_run_simultaneous_fills_all_slots_on_success(monkeypatch):
    cases = tuple(LoadCase(i, "m", False, _cred(i + 1)) for i in range(3))

    async def fake_request(_client, _proxy_url, case, **_kwargs):
        return _result(case.sequence, key=case.credential.index)

    monkeypatch.setattr(load, "_request_one", fake_request)
    slots: list[RequestResult | None] = [None] * len(cases)
    await load.run_simultaneous(
        None, "https://example.test/ai-proxy", cases,
        max_tokens=1, secrets=(), result_slots=slots,
    )
    assert all(slot is not None and slot.ok for slot in slots)


# ── L-1613：retry-storm 遇到 429／503 以外的失敗也要退避 ─────
async def test_retry_storm_backs_off_on_502(monkeypatch):
    async def fake_request(_client, _proxy_url, case, **_kwargs):
        return _result(case.sequence, key=1, status=502, ok=False, error="http_502")

    monkeypatch.setattr(load, "_request_one", fake_request)
    rows: list[RequestResult] = []
    await load.run_retry_storm(
        None, "https://example.test/ai-proxy", "m", (_cred(1),),
        stream=False, duration=1.2, max_tokens=1, secrets=(), rows=rows, per_key=1,
    )
    assert len(rows) == 2
    assert all(row.status_code == 502 for row in rows)


async def test_retry_storm_backs_off_on_transport_error(monkeypatch):
    async def fake_request(_client, _proxy_url, case, **_kwargs):
        return _result(
            case.sequence, key=1, status=None, ok=False, error="transport_error"
        )

    monkeypatch.setattr(load, "_request_one", fake_request)
    rows: list[RequestResult] = []
    await load.run_retry_storm(
        None, "https://example.test/ai-proxy", "m", (_cred(1),),
        stream=False, duration=1.2, max_tokens=1, secrets=(), rows=rows, per_key=1,
    )
    assert len(rows) == 2
