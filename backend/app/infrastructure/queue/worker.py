"""arq worker 進程設定。

啟動方式（docker compose worker 服務）::

    arq app.infrastructure.queue.worker.WorkerSettings

注意：任務模組清單在 ``modules.TASK_MODULES``，@queue_task 裝飾器靠 import
副作用註冊到 registry。
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from arq.constants import in_progress_key_prefix

from app.core.config import settings
from app.core.logging import configure_logging
from app.core.sentry import init_sentry
from app.infrastructure.queue.arq_client import QUEUE_NAME, get_redis_settings
from app.infrastructure.queue.modules import import_task_modules
from app.infrastructure.queue.registry import registered_functions

logger = logging.getLogger(__name__)


async def _clear_stale_in_progress_keys(pool: Any) -> int:
    """刪掉殘留在 Redis 的 ``arq:in-progress:*`` key，回傳刪掉幾把。

    arq 用已註冊函式裡最大的 timeout（批次任務 6 小時）加 10 秒當所有任務
    in-progress key 的存活時間。正常收尾時 arq 會刪 key，硬殺（OOM／
    SIGKILL）時不會：job 本身還留在佇列裡，但新 worker 看到 key 就當成
    別處正在執行而一直略過，要等 key 過期才會接手。本部署只有一個 worker
    服務（docker-compose 的 ``worker``，沒有副本），啟動時看到的 key 一定
    是上一個行程留下的殘留，清掉後佇列裡的 job 才能立刻被接手。若改成
    多個 worker 共用同一條佇列，這裡不可清——會刪到別個行程正在跑的任務。
    """
    keys = [
        key async for key in pool.scan_iter(match=f"{in_progress_key_prefix}*")
    ]
    if not keys:
        return 0
    await pool.delete(*keys)
    return len(keys)


# worker 是獨立行程，不會經過 main.py 的 lifespan：日誌格式（JSON、檔案輪替）
# 要在這裡設定，與 API 一致；SENTRY_DSN 有設時也要初始化，背景任務（克隆、
# 轉範本…）的例外才收得到
configure_logging(
    level=settings.LOG_LEVEL,
    json_output=settings.LOG_JSON,
    log_dir=settings.LOG_DIR,
    file_enabled=settings.LOG_FILE_ENABLED,
)
init_sentry("worker")
import_task_modules()


class WorkerSettings:
    """arq CLI 讀取的設定類別。"""

    functions = registered_functions()
    redis_settings = get_redis_settings()
    queue_name = QUEUE_NAME
    # 克隆/轉範本非冪等，失敗不自動重試（個別任務可在 @queue_task 覆寫，
    # 例如 vm_request.provision 用 Retry 重排等待名額）
    max_tries = 1
    # 結果一律記在 TaskRecord，arq 端不留：失敗結果若留著，固定 job id 的任務
    # （vm_request:<id>）會被鎖住到過期為止，重試送不進去
    keep_result = 0
    # retry_jobs 維持 arq 預設 True：Retry 重排要靠它。正常關機時進行中的 job
    # 會被重排，重啟後因 max_tries=1 直接以 max retries exceeded 收掉，
    # TaskRecord 由 registry._wrap 在取消當下標 failed；硬殺（OOM/SIGKILL）
    # 則靠排程的 reap_stale_task_records 回收。自訂較高 max_tries 的任務
    # （例如 vm_request.provision）重啟後會真的再跑一次 handler。
    job_timeout = 3600

    # 併發上限：避免同時打爆 PVE / DB 連線池
    max_jobs = 8
    health_check_interval = 60

    # 各 handler 幾乎整段都佔著一條 asyncio.to_thread 執行緒，預設池只有
    # min(32, CPU 數 + 4) 條：2 核只有 6 條，跑滿 8 個 job 時心跳與
    # _mark_running／_mark_finished 排不到執行緒，會被 arq 逾時取消。
    # 啟動時把預設池放大到 max_jobs + 餘裕，餘裕留給狀態寫入與心跳。
    async def on_startup(ctx: dict[str, Any]) -> None:
        executor = ThreadPoolExecutor(
            max_workers=WorkerSettings.max_jobs + 4,
            thread_name_prefix="arq-job",
        )
        asyncio.get_running_loop().set_default_executor(executor)
        ctx["thread_pool_executor"] = executor
        pool = ctx.get("redis")
        if pool is not None:
            try:
                removed = await _clear_stale_in_progress_keys(pool)
            except Exception:
                # 清不掉不擋啟動：佇列照常輪詢，只是殘留的 job 要等 key
                # 過期才接手；記 ERROR 讓人知道有殘留沒清掉。
                logger.error(
                    "Clearing stale arq in-progress keys on startup failed",
                    exc_info=True,
                )
            else:
                if removed:
                    logger.warning(
                        "Cleared %s stale arq in-progress key(s) left by a "
                        "previous worker process",
                        removed,
                    )

    async def on_shutdown(ctx: dict[str, Any]) -> None:
        executor = ctx.pop("thread_pool_executor", None)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
