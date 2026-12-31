"""Unit tests for the arq queue task registry (no Redis / DB required)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.infrastructure.queue import registry
from app.models import TaskRecordStatus


@pytest.fixture
def clean_registry():
    """Snapshot and restore the global task registry around each test."""
    snapshot = dict(registry._registry)
    yield
    registry._registry.clear()
    registry._registry.update(snapshot)


def test_queue_task_registers_handler(clean_registry) -> None:
    @registry.queue_task("test.echo", timeout_seconds=10)
    async def echo(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
        return payload

    assert "test.echo" in registry._registry
    handler, timeout = registry._registry["test.echo"]
    assert timeout == 10

    functions = registry.registered_functions()
    names = [f.name for f in functions]
    assert "test.echo" in names


def test_queue_task_rejects_duplicate_name(clean_registry) -> None:
    @registry.queue_task("test.dup")
    async def first(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        return None

    with pytest.raises(ValueError, match="already registered"):

        @registry.queue_task("test.dup")
        async def second(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
            return None


@pytest.mark.asyncio
async def test_wrapper_marks_running_then_succeeded(
    clean_registry, monkeypatch
) -> None:
    calls: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        registry, "_mark_running", lambda tid: calls.append(("running", tid))
    )

    def fake_finished(tid, status, *, result=None, error=None):
        calls.append(("finished", status, result, error))

    monkeypatch.setattr(registry, "_mark_finished", fake_finished)

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
        return {"vmid": 123}

    runner = registry._wrap("test.ok", handler)
    task_id = uuid.uuid4()
    await runner({}, str(task_id), {"x": 1})

    assert calls[0] == ("running", task_id)
    assert calls[1] == ("finished", TaskRecordStatus.succeeded, {"vmid": 123}, None)


@pytest.mark.asyncio
async def test_wrapper_marks_failed_and_reraises(
    clean_registry, monkeypatch
) -> None:
    calls: list[tuple[str, Any]] = []

    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)

    def fake_finished(tid, status, *, result=None, error=None):
        calls.append((status, error))

    monkeypatch.setattr(registry, "_mark_finished", fake_finished)

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        raise RuntimeError("PVE exploded")

    runner = registry._wrap("test.fail", handler)
    with pytest.raises(RuntimeError, match="PVE exploded"):
        await runner({}, str(uuid.uuid4()), {})

    assert calls == [(TaskRecordStatus.failed, "PVE exploded")]


@pytest.mark.asyncio
async def test_wrapper_requeues_on_retry_without_marking_failed(
    clean_registry, monkeypatch
) -> None:
    """handler 丟 Retry（名額滿）：TaskRecord 退回 queued，不算失敗。"""
    from arq.worker import Retry

    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(registry, "_mark_running", lambda tid: calls.append(("running", tid)))
    monkeypatch.setattr(registry, "_mark_requeued", lambda tid: calls.append(("requeued", tid)))
    monkeypatch.setattr(
        registry, "_mark_finished", lambda *a, **k: calls.append(("finished", a, k))
    )

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        raise Retry(defer=15)

    runner = registry._wrap("test.retry", handler)
    task_id = uuid.uuid4()
    with pytest.raises(Retry):
        await runner({}, str(task_id), {})

    assert calls == [("running", task_id), ("requeued", task_id)]


@pytest.mark.asyncio
async def test_wrapper_marks_failed_on_cancellation(clean_registry, monkeypatch) -> None:
    """worker 關機時 arq 取消進行中的 task：TaskRecord 要標 failed，不能停在 running。"""
    import asyncio

    calls: list[Any] = []
    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(
        registry,
        "_mark_finished",
        lambda tid, status, *, result=None, error=None: calls.append((status, error)),
    )

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        raise asyncio.CancelledError()

    runner = registry._wrap("test.cancel", handler)
    with pytest.raises(asyncio.CancelledError):
        await runner({}, str(uuid.uuid4()), {})

    # 取消訊息要說得清楚，不可只寫類別名稱；未帶語言時用預設語言翻譯
    assert calls == [
        (
            TaskRecordStatus.failed,
            "任務超過時限或背景服務重新啟動而中斷，機器上的操作可能仍在進行，"
            "請先確認狀態再重試",
        )
    ]
    assert calls[0][1] != "CancelledError"


@pytest.mark.asyncio
async def test_wrapper_cancelled_before_timeout_reports_interrupted(
    clean_registry, monkeypatch
) -> None:
    """還沒到 timeout 就被取消：訊息要說是服務重啟或關機，不可誤導成逾時。"""
    import asyncio

    calls: list[Any] = []
    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(
        registry,
        "_mark_finished",
        lambda tid, status, *, result=None, error=None: calls.append((status, error)),
    )

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        raise asyncio.CancelledError()

    runner = registry._wrap("test.cancel_early", handler, timeout_seconds=3600)
    with pytest.raises(asyncio.CancelledError):
        await runner({}, str(uuid.uuid4()), {})

    assert calls == [
        (
            TaskRecordStatus.failed,
            "任務因背景服務重新啟動或關機而中斷，機器上的操作可能仍在進行，"
            "請先確認狀態再重試",
        )
    ]


@pytest.mark.asyncio
async def test_wrapper_cancelled_after_timeout_reports_timeout(
    clean_registry, monkeypatch
) -> None:
    """已執行超過註冊的 timeout 才被取消：訊息要說是超過時限。"""
    import asyncio

    calls: list[Any] = []
    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(
        registry,
        "_mark_finished",
        lambda tid, status, *, result=None, error=None: calls.append((status, error)),
    )

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        raise asyncio.CancelledError()

    runner = registry._wrap("test.cancel_timeout", handler, timeout_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        await runner({}, str(uuid.uuid4()), {})

    assert calls == [
        (
            TaskRecordStatus.failed,
            "任務超過執行時限而中斷，機器上的操作可能仍在進行，請先確認狀態再重試",
        )
    ]


@pytest.mark.asyncio
async def test_wrapper_cancelled_with_english_language_reports_english_message(
    clean_registry, monkeypatch
) -> None:
    """入列語言是英文時，取消訊息也要寫英文，不可只給預設語言的中文。"""
    import asyncio

    calls: list[Any] = []
    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(
        registry,
        "_mark_finished",
        lambda tid, status, *, result=None, error=None: calls.append((status, error)),
    )

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        raise asyncio.CancelledError()

    runner = registry._wrap("test.cancel_en", handler)
    with pytest.raises(asyncio.CancelledError):
        await runner({}, str(uuid.uuid4()), {}, language="en")

    assert calls == [
        (
            TaskRecordStatus.failed,
            "The task was interrupted because it exceeded the time limit or "
            "the background service restarted. The operation on the machine "
            "may still be running; check its status before retrying.",
        )
    ]


def test_cancelled_message_keys_exist_in_all_languages() -> None:
    """三個取消訊息 key 三個語系都要有自然的翻譯，不能缺漏用 key 代替。"""
    import json
    from pathlib import Path

    locales_dir = (
        Path(__file__).resolve().parents[1] / "app" / "locales"
    )
    for lang in ("zh-TW", "en", "ja"):
        catalog = json.loads(
            (locales_dir / lang / "classroom_jobs_monitor.json").read_text(
                encoding="utf-8"
            )
        )
        for key in (
            "jobs.task_cancelled_timeout",
            "jobs.task_cancelled_interrupted",
            "jobs.task_cancelled_unknown",
        ):
            assert catalog.get(key), f"{lang} 缺少 {key}"


@pytest.mark.asyncio
async def test_wrapper_marks_failed_when_mark_running_fails(
    clean_registry, monkeypatch
) -> None:
    """_mark_running 失敗也要收尾標 failed，不能停在 queued 就拋掉。"""
    calls: list[Any] = []
    handler_called: list[bool] = []

    def broken_mark_running(tid: uuid.UUID) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(registry, "_mark_running", broken_mark_running)
    monkeypatch.setattr(
        registry,
        "_mark_finished",
        lambda tid, status, *, result=None, error=None: calls.append((status, error)),
    )

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        handler_called.append(True)

    runner = registry._wrap("test.mark_running_fail", handler)
    with pytest.raises(RuntimeError, match="db down"):
        await runner({}, str(uuid.uuid4()), {})

    assert handler_called == []
    assert calls == [(TaskRecordStatus.failed, "db down")]


def test_queue_task_passes_max_tries_and_keep_result(clean_registry) -> None:
    @registry.queue_task("test.opts", timeout_seconds=5, keep_result_seconds=0, max_tries=99)
    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        return None

    fn = next(f for f in registry.registered_functions() if f.name == "test.opts")
    assert fn.max_tries == 99
    assert fn.keep_result_s == 0


@pytest.mark.asyncio
async def test_local_runner_reruns_after_retry(clean_registry, monkeypatch) -> None:
    """REDIS_ENABLED=false 沒有 arq 重排：本機 runner 自己等 defer 再跑一次。"""
    from arq.worker import Retry

    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_requeued", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_finished", lambda *a, **k: None)
    attempts: list[int] = []

    @registry.queue_task("test.local_retry")
    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
        attempts.append(1)
        if len(attempts) < 3:
            raise Retry(defer=0.001)
        return {"ok": True}

    await registry.run_registered_task_locally(
        "test.local_retry", str(uuid.uuid4()), {}
    )

    assert len(attempts) == 3


@pytest.mark.asyncio
async def test_local_runner_resubmits_after_retry_instead_of_holding_slot(
    clean_registry, monkeypatch
) -> None:
    """Retry 時先回傳釋放背景名額，defer 到期再以同 job id 重新排入。"""
    import asyncio

    from arq.worker import Retry

    from app.infrastructure import worker

    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_requeued", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_finished", lambda *a, **k: None)
    monkeypatch.setattr(worker, "get_runner", lambda: object())
    resubmitted: list[object] = []

    def fake_submit(coro: object, **kwargs: object) -> str:
        resubmitted.append(coro)
        return str(kwargs["task_id"])

    monkeypatch.setattr(worker, "submit", fake_submit)
    attempts: list[int] = []

    @registry.queue_task("test.local_resubmit")
    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
        attempts.append(1)
        if len(attempts) < 2:
            raise Retry(defer=0.01)
        return {"ok": True}

    await registry.run_registered_task_locally(
        "test.local_resubmit", str(uuid.uuid4()), {}, local_task_id="local-1"
    )

    # 第一次嘗試結束就回傳，不在這裡 sleep 等 defer
    assert len(attempts) == 1
    assert resubmitted == []
    # 等待期間的進行中標記保留在 registry，去重仍看得到
    assert registry.is_local_retry_pending("local-1") is True

    await asyncio.sleep(0.05)

    assert len(resubmitted) == 1
    assert registry.is_local_retry_pending("local-1") is False
    await resubmitted[0]  # type: ignore[misc]
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_local_runner_enforces_registered_timeout(
    clean_registry, monkeypatch
) -> None:
    """本機路徑也要套用註冊的 timeout，逾時標 failed 而不是一直跑。"""
    import asyncio

    calls: list[Any] = []
    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(
        registry,
        "_mark_finished",
        lambda tid, status, *, result=None, error=None: calls.append((status, error)),
    )

    @registry.queue_task("test.local_timeout", timeout_seconds=1)
    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        await asyncio.sleep(10)

    with pytest.raises(TimeoutError):
        await registry.run_registered_task_locally(
            "test.local_timeout", str(uuid.uuid4()), {}
        )

    assert calls == [
        (
            TaskRecordStatus.failed,
            "任務超過執行時限而中斷，機器上的操作可能仍在進行，請先確認狀態再重試",
        )
    ]


@pytest.mark.asyncio
async def test_wrapper_translates_with_enqueued_language_and_restores_context(
    clean_registry, monkeypatch
) -> None:
    """handler 內的 t() 要用入列時記下的語言，跑完還原原本的 context。"""
    from app.core.i18n import get_current_language, t
    from app.core.request_context import RequestContext, set_request_context

    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_finished", lambda *a, **k: None)
    seen: list[str] = []

    warnings: list[str] = []

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
        seen.append(get_current_language())
        warning = t("gpu_change.restore_failed", error="boom")
        warnings.append(warning)
        return {"warning": warning}

    from app.core.request_context import get_request_context

    runner = registry._wrap("test.lang", handler)
    previous = get_request_context()
    set_request_context(RequestContext(language="ja"))
    try:
        await runner({}, str(uuid.uuid4()), {}, language="en")
        assert seen == ["en"]
        assert warnings == [
            "The machine was restored, but its GPUs were not reattached: boom"
        ]
        assert get_current_language() == "ja"
    finally:
        # 還原測試前設的 context，避免污染下一個測試
        set_request_context(previous)


@pytest.mark.asyncio
async def test_wrapper_without_language_uses_default_language(
    clean_registry, monkeypatch
) -> None:
    """舊版入列的任務沒有語言參數時維持預設語言。"""
    from app.core.i18n import get_current_language

    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_finished", lambda *a, **k: None)
    seen: list[str] = []

    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        seen.append(get_current_language())

    runner = registry._wrap("test.lang_default", handler)
    await runner({}, str(uuid.uuid4()), {})

    assert seen == ["zh-TW"]


@pytest.mark.asyncio
async def test_local_runner_propagates_language_to_handler(
    clean_registry, monkeypatch
) -> None:
    """REDIS_ENABLED=false 的本機路徑也要把語言傳進 handler。"""
    from app.core.i18n import get_current_language

    monkeypatch.setattr(registry, "_mark_running", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_requeued", lambda tid: None)
    monkeypatch.setattr(registry, "_mark_finished", lambda *a, **k: None)
    seen: list[str] = []

    @registry.queue_task("test.local_lang")
    async def handler(task_id: uuid.UUID, payload: dict[str, Any]) -> None:
        seen.append(get_current_language())

    await registry.run_registered_task_locally(
        "test.local_lang", str(uuid.uuid4()), {}, language="ja"
    )

    assert seen == ["ja"]
