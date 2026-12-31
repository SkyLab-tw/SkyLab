"""VM 建立相關的隊列任務註冊（worker 端執行）。

handler 只做參數解包與委派；註冊清單見 ``app.infrastructure.queue.modules``。
"""

from __future__ import annotations

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from weakref import WeakKeyDictionary

from app.infrastructure.queue import queue_task
from app.services.scheduling import provision_pool
from app.services.vm import batch_provision_service

# worker 的 max_jobs 是 8：每個任務用 asyncio.to_thread 佔一條預設 executor
# 執行緒，批次任務的心跳還要再佔一條。預設 executor 大小是
# min(32, CPU 數 + 4)，4 vCPU 以下的主機只有 8 條，任務滿載時心跳只能排隊，
# 還活著的批次工作會被 reap_stale_batch_jobs 誤判成卡死。批次 handler 啟動時
# 把 loop 的預設 executor 換成這個專用池（8 個任務 ×（工作 + 心跳）再加餘裕），
# 心跳與建機工作就不再和預設池的名額搶。
_WORKER_EXECUTOR_WORKERS = 24
# 每個 loop 各一池：loop 關閉時會 shutdown 自己的預設 executor，行程內的
# singleton 池在第二個 loop 重用時會是已 shutdown 的池。worker 只有一個
# loop，所以生產環境實際上只有一池；loop 沒了這裡的弱引用也會跟著消失。
_loop_executors: WeakKeyDictionary[asyncio.AbstractEventLoop, ThreadPoolExecutor] = (
    WeakKeyDictionary()
)


def _ensure_worker_default_executor() -> None:
    """把目前 loop 的預設 executor 換成專用池（已換過就不再動）。"""
    loop = asyncio.get_running_loop()
    if loop in _loop_executors:
        return
    executor = ThreadPoolExecutor(
        max_workers=_WORKER_EXECUTOR_WORKERS,
        thread_name_prefix="skylab-worker",
    )
    _loop_executors[loop] = executor
    loop.set_default_executor(executor)


@queue_task(
    provision_pool.TASK_PROVISION,
    timeout_seconds=3600,
    # 固定 job id 去重：完成後立刻釋放，失敗重試才入得了列
    keep_result_seconds=0,
    # 名額滿時以 Retry 重排（每次都算一次 try），上限要遠大於可能的等待輪數
    max_tries=provision_pool.PROVISION_MAX_TRIES,
)
async def provision_vm_request(
    task_id: uuid.UUID,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """VM 申請佈建：clone 一台機器並掛到申請單上（worker 內限流）。"""
    return await provision_pool.run_provision_job(
        uuid.UUID(str(payload["request_id"])),
        concurrency=int(
            payload.get("concurrency") or provision_pool.DEFAULT_PROVISION_CONCURRENCY
        ),
    )


@queue_task(batch_provision_service.TASK_RUN_BATCH_JOB, timeout_seconds=6 * 3600)
async def run_batch_provision_job(
    task_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """班級／批次佈建：逐一建立 job 內每位成員的機器。

    建機期間另起心跳，讓單台 clone 等很久也不會被回收器當成 worker 已死；
    心跳跟著這個 coroutine 走，6 小時上限到了被 arq 取消時一起停。
    """
    _ensure_worker_default_executor()
    heartbeat = asyncio.create_task(
        batch_provision_service.heartbeat_loop(uuid.UUID(str(payload["job_id"])))
    )
    try:
        return await asyncio.to_thread(
            batch_provision_service.run_batch_job_task, task_id, payload
        )
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
