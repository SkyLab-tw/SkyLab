"""A27：排隊被拒的用量紀錄歸在失敗類、走批次緩衝；送到上游的照舊逐筆寫入。"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.core import metrics
from app.services.llm_gateway import relay_service as relay
from app.services.llm_gateway import usage_batch
from tests.test_ai_fair_queue import VirtualTime, drain, make_queue
from tests.test_ai_proxy_queue import consume, request


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """Pure unit tests; no external database is required."""


def dropped() -> float:
    return float(
        metrics.AI_USAGE_WRITES.labels(source="api_key", result="dropped")._value.get()
    )


async def settled(buffer: usage_batch.RejectionBuffer) -> None:
    if buffer.writes:
        await asyncio.wait(set(buffer.writes), timeout=5)


class Inserts:
    """取代 DB 寫入：記下每次交易的列，可選擇卡住寫入執行緒。"""

    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.gate = threading.Event()
        self.gate.set()

    def __call__(self, rows: list[dict[str, Any]]) -> bool:
        self.gate.wait(10)
        self.batches.append(rows)
        return True

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [row for batch in self.batches for row in batch]


@pytest.fixture
def inserts(monkeypatch: pytest.MonkeyPatch) -> Inserts:
    fake = Inserts()
    monkeypatch.setattr(usage_batch, "insert_rows", fake)
    monkeypatch.setattr(usage_batch, "_buffer", None)
    return fake


@pytest.fixture
async def relay_env(
    monkeypatch: pytest.MonkeyPatch, inserts: Inserts
) -> AsyncIterator[SimpleNamespace]:
    rows: list[dict[str, Any]] = []
    vt = VirtualTime()
    # 每 66.7 秒放行一個；排隊預算 30 秒，下一次放行前就逾時
    queue = make_queue(vt, 1, timeout=30)

    async def record(**kwargs: Any) -> None:
        rows.append(kwargs)

    async def catalogue() -> set[str]:
        return {"A"}

    def handle(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=req, json={"error": "boom"})

    monkeypatch.setattr(relay, "record_usage_in_threadpool", record)
    monkeypatch.setattr(relay, "public_models", catalogue)
    monkeypatch.setattr(relay, "_get_admission_queue", lambda: queue)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        yield SimpleNamespace(vt=vt, queue=queue, per_row=rows, inserts=inserts)


async def send(user: str) -> tuple[Any, dict[str, Any]]:
    req, _messages = request(  # type: ignore[no-untyped-call]
        payload={"model": "A", "messages": [{"role": "user", "content": "hi"}]}
    )
    response = await relay.relay_generation(
        endpoint="chat/completions",
        request=req,
        payload={"model": "A", "messages": []},
        model_name="A",
        user=SimpleNamespace(id=user),
        credential=SimpleNamespace(id=f"key-{user}"),
    )
    body = await consume(response, req)  # type: ignore[no-untyped-call]
    return response, json.loads(body or b"{}")


async def test_each_queue_rejection_is_one_batched_row(
    relay_env: SimpleNamespace,
) -> None:
    vt, queue = relay_env.vt, relay_env.queue
    queue.queue_limit = lambda _model: 2

    # 上游 500：已送到上游，照舊逐筆寫入
    response, _ = await send("upstream")
    assert response.status_code == 500

    # 佇列（上限 2）：heavy 排 2 個 → light 進來時踢掉 heavy 最新的一個
    heavy1 = asyncio.create_task(send("heavy"))
    heavy2 = asyncio.create_task(send("heavy"))
    await drain()
    assert queue.waiting == 2
    light = asyncio.create_task(send("light"))
    await drain()
    displaced, body = await heavy2
    assert displaced.status_code == 503 and body["error"]["code"] == "server_busy"

    # 佇列滿：heavy 再送一個，自己就是排最多的人 → 拒絕
    full, _ = await send("heavy")
    assert full.status_code == 503

    # 排隊中斷線：light 的請求取消
    light.cancel()
    with pytest.raises(asyncio.CancelledError):
        await light

    # 排隊逾時：heavy1 等待超過 30 秒（下一次放行在 66.7 秒）
    await vt.advance(31)
    timeout, _ = await heavy1
    assert timeout.status_code == 503

    # 整體同時進行上限
    queue.max_in_progress = 0
    overloaded, _ = await send("other")
    assert overloaded.status_code == 503

    buffer = usage_batch.get_rejection_buffer()
    await buffer.close()
    got = sorted(
        (row["error_message"], row["status"]) for row in relay_env.inserts.rows
    )
    assert got == [
        ("queue_cancelled", "cancelled"),
        ("queue_displaced", "error"),
        ("queue_full", "error"),
        ("queue_overloaded", "error"),
        ("queue_timeout", "error"),
    ]
    assert {row["call_type"] for row in relay_env.inserts.rows} == {"chat_completion"}
    assert [r["error_message"] for r in relay_env.per_row] == ["upstream_http_500"]


async def test_non_queue_failure_never_uses_rejection_buffer(
    relay_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """送到上游的失敗照舊逐筆入帳，不可誤走排隊被拒的批次緩衝。

    緩衝要等 1 秒或滿 100 筆才落 DB，單純比列數抓不到這種退化；
    直接攔住 RejectionBuffer.add 才驗得到。
    """
    buffered: list[dict[str, Any]] = []

    def _record_add(self: usage_batch.RejectionBuffer, row: dict[str, Any]) -> bool:
        buffered.append(row)
        return True

    monkeypatch.setattr(usage_batch.RejectionBuffer, "add", _record_add)

    response, _ = await send("upstream")
    assert response.status_code == 500
    assert [r["error_message"] for r in relay_env.per_row] == ["upstream_http_500"]
    assert buffered == []


async def test_disconnect_after_reaching_upstream_stays_client_disconnected(
    relay_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()

    async def handle(req: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        task = asyncio.create_task(send("u"))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [r["error_message"] for r in relay_env.per_row] == ["client_disconnected"]
    assert relay_env.inserts.rows == []


async def test_five_hundred_rejections_use_at_most_six_transactions(
    inserts: Inserts,
) -> None:
    buffer = usage_batch.get_rejection_buffer()
    for index in range(500):
        assert buffer.add({"request_id": str(index)})
    await asyncio.sleep(usage_batch.FLUSH_SECONDS + 0.2)
    await settled(buffer)
    assert len(inserts.rows) == 500
    assert len(inserts.batches) <= 6
    assert buffer.pending == 0


async def test_slow_trickle_is_flushed_once_per_second(inserts: Inserts) -> None:
    buffer = usage_batch.get_rejection_buffer()
    for index in range(5):
        buffer.add({"request_id": str(index)})
        await asyncio.sleep(0.05)
    assert inserts.batches == []
    await asyncio.sleep(usage_batch.FLUSH_SECONDS)
    await settled(buffer)
    assert len(inserts.batches) == 1 and len(inserts.rows) == 5


async def test_full_buffer_drops_the_next_record_and_counts_it(
    inserts: Inserts,
) -> None:
    inserts.gate.clear()  # 寫入執行緒卡住：送出的批次都還在寫入中
    buffer = usage_batch.get_rejection_buffer()
    try:
        for index in range(usage_batch.MAX_BUFFERED):
            assert buffer.add({"request_id": str(index)})
        before = dropped()
        assert not buffer.add({"request_id": "overflow"})
        assert dropped() == before + 1
    finally:
        inserts.gate.set()
    await settled(buffer)
    assert len(inserts.rows) == usage_batch.MAX_BUFFERED
    assert buffer.pending == 0
    assert buffer.add({"request_id": "after"})


async def test_full_buffer_does_not_change_the_response(
    relay_env: SimpleNamespace,
) -> None:
    buffer = usage_batch.get_rejection_buffer()
    buffer.pending = usage_batch.MAX_BUFFERED
    relay_env.queue.max_in_progress = 0
    before = dropped()
    response, body = await send("u")
    assert response.status_code == 503
    assert body["error"]["code"] == "server_busy"
    assert int(response.headers["retry-after"]) >= 1
    assert dropped() == before + 1
    buffer.pending = 0


async def test_shutdown_writes_buffered_records(inserts: Inserts) -> None:
    buffer = usage_batch.get_rejection_buffer()
    for index in range(5):
        buffer.add({"request_id": str(index)})
    await usage_batch.close_rejection_buffer()
    assert len(inserts.rows) == 5
    assert not buffer.add({"request_id": "late"})


async def test_write_passes_batch_count_to_writer(
    inserts: Inserts, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[str, int]] = []

    async def fake_write_usage(
        operation: Any, *, source: str, count: int = 1
    ) -> bool:
        captured.append((source, count))
        return True

    monkeypatch.setattr(usage_batch, "write_usage", fake_write_usage)
    buffer = usage_batch.get_rejection_buffer()
    for index in range(3):
        buffer.add({"request_id": str(index)})
    buffer.flush()
    await settled(buffer)
    assert captured == [("api_key", 3)]


async def test_write_rejected_batch_counts_dropped_once(
    inserts: Inserts, monkeypatch: pytest.MonkeyPatch
) -> None:
    # writer 拒收時已依筆數計 dropped；_write 不可再補計同批其餘筆數
    async def fake_write_usage(
        operation: Any, *, source: str, count: int = 1
    ) -> bool:
        return False

    monkeypatch.setattr(usage_batch, "write_usage", fake_write_usage)
    buffer = usage_batch.get_rejection_buffer()
    for index in range(3):
        buffer.add({"request_id": str(index)})
    before = dropped()
    buffer.flush()
    await settled(buffer)
    assert dropped() == before


# ---- insert_rows：整批失敗時逐筆重試，只丟掉壞的那一筆 ----


class _FakeSession:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def __enter__(self) -> SimpleNamespace:
        return SimpleNamespace()

    def __exit__(self, *exc: Any) -> bool:
        return False


def _install_record_fake(
    monkeypatch: pytest.MonkeyPatch, fail: Any
) -> tuple[list[list[str]], list[str]]:
    """取代 Session 與 record_usage_batch；fail(rows) 回 True 時拋例外。"""
    attempts: list[list[str]] = []
    succeeded: list[str] = []

    def fake_record(*, session: Any, rows: list[dict[str, Any]]) -> None:
        attempts.append([str(row["request_id"]) for row in rows])
        if fail(rows):
            raise RuntimeError("simulated write failure")
        succeeded.extend(str(row["request_id"]) for row in rows)

    monkeypatch.setattr(usage_batch, "Session", _FakeSession)
    monkeypatch.setattr(
        usage_batch.ai_gateway_service, "record_usage_batch", fake_record
    )
    return attempts, succeeded


def test_insert_rows_batch_success_writes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts, succeeded = _install_record_fake(monkeypatch, lambda rows: False)
    rows = [{"request_id": str(index)} for index in range(3)]

    assert usage_batch.insert_rows(rows) is True
    assert attempts == [["0", "1", "2"]]
    assert succeeded == ["0", "1", "2"]


def test_insert_rows_retries_per_row_and_drops_only_the_bad_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 壞列（model_name 超過 255 字）讓整批交易失敗，逐筆重試時只有它失敗
    attempts, succeeded = _install_record_fake(
        monkeypatch,
        lambda rows: any(len(str(row.get("model_name", ""))) > 255 for row in rows),
    )
    rows = [
        {"request_id": "good-1", "model_name": "ok"},
        {"request_id": "bad", "model_name": "x" * 300},
        {"request_id": "good-2", "model_name": "ok"},
    ]

    assert usage_batch.insert_rows(rows) is False
    assert attempts == [
        ["good-1", "bad", "good-2"],
        ["good-1"],
        ["bad"],
        ["good-2"],
    ]
    assert succeeded == ["good-1", "good-2"]


def test_insert_rows_returns_true_when_every_row_succeeds_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 整批失敗但逐筆都寫得進去時（例如整批交易被中斷），全部保留且回 True
    attempts, succeeded = _install_record_fake(
        monkeypatch, lambda rows: len(rows) > 1
    )
    rows = [{"request_id": str(index)} for index in range(3)]

    assert usage_batch.insert_rows(rows) is True
    assert attempts == [["0", "1", "2"], ["0"], ["1"], ["2"]]
    assert succeeded == ["0", "1", "2"]


def test_insert_rows_single_row_failure_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts, succeeded = _install_record_fake(monkeypatch, lambda rows: True)

    assert usage_batch.insert_rows([{"request_id": "only"}]) is False
    assert attempts == [["only"]]
    assert succeeded == []
