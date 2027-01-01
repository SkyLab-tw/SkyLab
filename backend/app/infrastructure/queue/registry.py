"""任務註冊表：把業務 handler 包上 TaskRecord 狀態機後交給 arq。

Handler 簽名：``async def handler(task_id: uuid.UUID, payload: dict) -> dict | None``
回傳 dict 會存入 TaskRecord.result；含 ``vmid`` 鍵時同步寫入 resource_vmid。

失敗語意：handler 拋出例外 → TaskRecord 標記 failed 並重新拋出讓 arq 記錄。
worker 設定 max_tries=1 —— 克隆/轉範本非冪等，重試交由使用者重新發起。
handler 拋 ``arq.worker.Retry`` 代表「現在不能跑、稍後重排」（例如 provision
名額已滿）：TaskRecord 退回 queued，不算失敗；這類任務要自己設較高的
``max_tries``。worker 正常關機時 arq 會取消進行中的 task（CancelledError），
這裡一樣把 TaskRecord 標 failed，避免永遠停在 running。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, cast

from arq.typing import WorkerCoroutine
from arq.worker import Function, Retry
from arq.worker import func as arq_func
from sqlmodel import Session

from app.core.db import engine
from app.core.i18n import translate
from app.core.request_context import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    RequestContext,
    get_request_context,
    set_request_context,
)
from app.models import TaskRecordStatus
from app.repositories import task_record as task_record_repo

logger = logging.getLogger(__name__)

TaskHandler = Callable[[uuid.UUID, dict[str, Any]], Awaitable[dict[str, Any] | None]]

_registry: dict[str, tuple[TaskHandler, int]] = {}
# arq 端保留結果的秒數；None 用 worker 預設。設 0 代表完成後立刻釋放 job id，
# 讓「固定 job id 去重」的任務（例如 vm_request.provision）跑完就能再入列。
_keep_result_seconds: dict[str, int | None] = {}
# 每個任務的 arq max_tries；None 用 worker 預設（1）。會用 Retry 重排的任務要設高。
_max_tries: dict[str, int | None] = {}
# REDIS_ENABLED=false 時等待 Retry 重排的 local task id：任務已釋放背景名額、
# 還沒重新排入，dispatch 的去重要靠這份標記才不會在等待期間失效。
_local_retry_pending: set[str] = set()

# 取消訊息只存翻譯 key：寫進 TaskRecord.error 顯示給使用者時依入列語言翻譯，
# 不可寫死中文（finally 已還原 request context，t() 會拿到預設語言）
_CANCELLED_TIMEOUT_KEY = "jobs.task_cancelled_timeout"
_CANCELLED_INTERRUPTED_KEY = "jobs.task_cancelled_interrupted"
_CANCELLED_UNKNOWN_KEY = "jobs.task_cancelled_unknown"


def queue_task(
    name: str,
    *,
    timeout_seconds: int = 1800,
    keep_result_seconds: int | None = None,
    max_tries: int | None = None,
) -> Callable[[TaskHandler], TaskHandler]:
    """註冊一個隊列任務 handler（以 name 作為 arq function 名）。"""

    def decorator(handler: TaskHandler) -> TaskHandler:
        if name in _registry:
            raise ValueError(f"queue task '{name}' already registered")
        _registry[name] = (handler, timeout_seconds)
        _keep_result_seconds[name] = keep_result_seconds
        _max_tries[name] = max_tries
        return handler

    return decorator


def _mark_running(task_id: uuid.UUID) -> None:
    with Session(engine) as session:
        task_record_repo.mark_task_running(session=session, task_id=task_id)


def _mark_finished(
    task_id: uuid.UUID,
    status: TaskRecordStatus,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    resource_vmid: int | None = None
    if result is not None:
        raw_vmid = result.get("vmid")
        if isinstance(raw_vmid, int):
            resource_vmid = raw_vmid
    with Session(engine) as session:
        task_record_repo.mark_task_finished(
            session=session,
            task_id=task_id,
            status=status,
            result=result,
            error=error,
            resource_vmid=resource_vmid,
        )


def _mark_requeued(task_id: uuid.UUID) -> None:
    with Session(engine) as session:
        task_record_repo.mark_task_requeued(session=session, task_id=task_id)


def report_progress(task_id: uuid.UUID, progress: int) -> None:
    """供 handler 在執行中回報進度（0-100）。同步版，可在 to_thread 內呼叫。"""
    with Session(engine) as session:
        task_record_repo.set_task_progress(
            session=session, task_id=task_id, progress=progress
        )


def _wrap(
    name: str,
    handler: TaskHandler,
    *,
    timeout_seconds: int | None = None,
) -> WorkerCoroutine:
    async def runner(
        ctx: dict[str, Any],  # noqa: ARG001 - arq 固定簽名
        record_id: str,
        payload: dict[str, Any],
        language: str | None = None,
    ) -> None:
        task_id = uuid.UUID(record_id)
        started_at = time.monotonic()
        try:
            # _mark_running 也在 try 內：等不到執行緒而被 arq 逾時取消時，
            # 仍要走到下面的收尾把 TaskRecord 標成 failed，不能停在 queued。
            await asyncio.to_thread(_mark_running, task_id)
            # 入列時記下的語言設成 request context，handler 裡的 t() 才不會
            # 永遠用預設語言；跑完（或例外）還原原本的 context，避免污染下一個
            # 任務。不合法或沒帶語言時用預設語言（舊版入列的任務沒有這個參數）。
            previous_context = get_request_context()
            set_request_context(
                RequestContext(
                    language=(
                        language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE
                    )
                )
            )
            try:
                result = await handler(task_id, payload)
            finally:
                set_request_context(previous_context)
        except Retry:
            # 稍後重排：不是失敗，TaskRecord 退回 queued 等下一次
            logger.info("queue task '%s' (%s) deferred", name, record_id)
            await asyncio.to_thread(_mark_requeued, task_id)
            raise
        except asyncio.CancelledError:
            # arq 逾時與 worker 關機取消都會讓 handler 收到 CancelledError，
            # 而 CancelledError 的 str() 是空字串，直接寫類別名稱會讓使用者
            # 無法分辨逾時還是重啟，也不知道 PVE 端的操作可能還在進行。
            # 依已執行時間和註冊的 timeout 分開說明；不知道 timeout 時用
            # 涵蓋兩種情況的通用訊息。
            # finally 已把 request context 還原，t() 會拿到預設語言：改用
            # translate 依入列時記下的語言翻譯，不合法時用預設語言
            resolved_language = (
                language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE
            )
            if timeout_seconds is None:
                error = translate(_CANCELLED_UNKNOWN_KEY, resolved_language)
            elif time.monotonic() - started_at >= timeout_seconds:
                error = translate(_CANCELLED_TIMEOUT_KEY, resolved_language)
            else:
                error = translate(_CANCELLED_INTERRUPTED_KEY, resolved_language)
            logger.warning(
                "queue task '%s' (%s) cancelled; marking failed", name, record_id
            )
            await asyncio.to_thread(
                _mark_finished,
                task_id,
                TaskRecordStatus.failed,
                error=error,
            )
            raise
        except BaseException as exc:
            # worker 關機時 arq 取消進行中的 task，若不在這裡收尾，
            # TaskRecord 會永遠停在 running
            logger.exception("queue task '%s' (%s) failed", name, record_id)
            await asyncio.to_thread(
                _mark_finished,
                task_id,
                TaskRecordStatus.failed,
                error=str(exc) or exc.__class__.__name__,
            )
            raise
        await asyncio.to_thread(
            _mark_finished,
            task_id,
            TaskRecordStatus.succeeded,
            result=result,
        )

    runner.__qualname__ = f"queue_task[{name}]"
    return cast(WorkerCoroutine, runner)


def registered_functions() -> list[Function]:
    """把所有已註冊 handler 轉為 arq Function 清單（worker 啟動時呼叫）。"""
    return [
        arq_func(
            _wrap(name, handler, timeout_seconds=timeout),
            name=name,
            timeout=timeout,
            keep_result=_keep_result_seconds.get(name),
            max_tries=_max_tries.get(name),
        )

        for name, (handler, timeout) in _registry.items()
    ]



def is_local_retry_pending(local_task_id: str) -> bool:
    """等待 Retry 重排的本機任務是否還在等待期間（供 dispatch 去重使用）。"""
    return local_task_id in _local_retry_pending


async def _defer_and_resubmit_local_retry(
    name: str,
    record_id: str,
    payload: dict[str, Any],
    *,
    local_task_id: str,
    delay_seconds: float,
    language: str | None = None,
) -> None:
    """等 Retry 的 defer 時間後，重新把任務交給背景 runner。

    等待期間不在背景 runner 的 semaphore 內執行，名額會釋放給其他任務；
    進行中標記改由 ``_local_retry_pending`` 保留，直到重新排入為止。
    """
    try:
        await asyncio.sleep(delay_seconds)
    except asyncio.CancelledError:
        _local_retry_pending.discard(local_task_id)
        raise
    from app.infrastructure import worker

    try:
        submitted_id = worker.submit(
            run_registered_task_locally(
                name,
                record_id,
                payload,
                local_task_id=local_task_id,
                language=language,
            ),
            name=name,
            task_id=local_task_id,
        )
    finally:
        _local_retry_pending.discard(local_task_id)
    if not submitted_id:
        logger.error(
            "local retry for '%s' (%s) could not be resubmitted; "
            "TaskRecord remains queued",
            name,
            record_id,
        )


async def run_registered_task_locally(
    name: str,
    record_id: str,
    payload: dict[str, Any],
    *,
    local_task_id: str | None = None,
    language: str | None = None,
) -> None:
    """Run a registered queue task through the same TaskRecord state machine.

    Development and small single-process installations may intentionally run
    with Redis disabled.  They still need template conversion and clone tasks
    to execute instead of leaving templates permanently in ``creating``.
    """
    registered = _registry.get(name)
    if registered is None:
        raise RuntimeError(f"queue task '{name}' is not registered")
    handler, timeout_seconds = registered
    runner = _wrap(name, handler, timeout_seconds=timeout_seconds)
    pending_key = local_task_id or record_id
    while True:
        try:
            if timeout_seconds is not None:
                # 本機路徑也要套用註冊的 timeout，和 arq 路徑一致；逾時會
                # 取消 runner，_wrap 會把 TaskRecord 標成 failed 並重新拋出，
                # asyncio.timeout 隨後轉成 TimeoutError，不會誤當成 Retry。
                async with asyncio.timeout(timeout_seconds):
                    await runner({}, record_id, payload, language=language)
            else:
                await runner({}, record_id, payload, language=language)
            return
        except Retry as retry:
            delay_seconds = (retry.defer_score or 0) / 1000
            from app.infrastructure import worker

            if worker.get_runner() is not None:
                # 有背景 runner 時：先回傳釋放 semaphore，另起一個不佔名額的
                # 等待工作，時間到再重新排入（同 job id 的進行中標記保留在
                # _local_retry_pending，dispatch 的去重仍看得到）。
                _local_retry_pending.add(pending_key)
                asyncio.create_task(
                    _defer_and_resubmit_local_retry(
                        name,
                        record_id,
                        payload,
                        local_task_id=pending_key,
                        delay_seconds=delay_seconds,
                        language=language,
                    )
                )
                return
            # 沒有背景 runner（直接呼叫的測試）：留在同一個 coroutine
            # 等 defer 後再跑一次。
            await asyncio.sleep(delay_seconds)

