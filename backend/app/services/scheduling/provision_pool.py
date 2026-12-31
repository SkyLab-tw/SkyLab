"""克隆請求 fan-out：入列到 arq worker，並在 worker 內限制同時 clone 數。

clone 是 PVE 磁碟 I/O 重活。API 行程只負責入列（``submit_provision``），
真正的 clone 由 worker 的 ``vm_request.provision`` 任務執行。同時 clone 數以
``GovernanceConfig.provision_max_concurrency`` 限制：名額滿時 handler 拋
``arq.worker.Retry`` 把 job 重排到幾十秒後，而不是在 worker 內等 semaphore
——等待中的 job 不占 arq 的 max_jobs slot，reset／刪除／範本任務不會被
排隊的 clone 餓死。名額是每個 worker 行程各算一份；多開 worker 上限會乘倍。
上限不寫進 payload：handler 每次執行（含 Retry 重排後）都重讀
``GovernanceConfig``，管理員調低上限後排隊中的單也立即生效，不會用入列時
的舊值搶名額。

job 存在 Redis，worker 重啟後續跑。被取消的執行中 job 會重跑 handler，
但上一輪 clone 可能還沒寫回 vmid，此時 handler 會以 ``Retry`` 延後到
provisioning 變 stale 再跑（見 ``_pending_provision_defer``），不會誤標
succeeded 就把 job 消耗掉。

防重複三層：arq job id ``vm_request:{request_id}`` 去重（排隊中／執行中的
同一單不會再入列；任務完成即釋放 id，失敗重試不受影響）→
DB ``SELECT FOR UPDATE SKIP LOCKED``（coordinator 既有）→
``provisioning_status``/vmid 再檢查（coordinator 既有）。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from arq.worker import Retry
from sqlmodel import Session

from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
from app.infrastructure.queue import enqueue_task_sync
from app.models import TaskRecord, VMProvisioningStatus, VMRequestStatus

TASK_PROVISION = "vm_request.provision"
DEFAULT_PROVISION_CONCURRENCY = 2
# 名額滿時重排的間隔；每次重排算一次 arq try，PROVISION_MAX_TRIES 要撐得過
# 大班級同時開機時最長的等待（10000 × 15s ≈ 41 小時）
PROVISION_RETRY_DEFER_SECONDS = 15
PROVISION_MAX_TRIES = 10_000


class _PoolState:
    """目前 worker 行程內正在 clone 的數量（集中在物件上，避免 global 重新指派）。"""

    in_flight: int = 0


_pool = _PoolState()


def provision_task_id(request_id: uuid.UUID) -> str:
    """單一申請單的 provision job id；所有提交路徑都用這個做去重。"""
    return f"vm_request:{request_id}"


def in_flight_count() -> int:
    """本 worker 行程內正在 clone 的數量。"""
    return _pool.in_flight


def reset_in_flight() -> None:
    """測試用：清除行程內的 clone 計數。"""
    _pool.in_flight = 0


def submit_provision(
    session: Session,
    *,
    request_id: uuid.UUID,
    user_id: uuid.UUID,
    concurrency: int,
) -> TaskRecord | None:
    """把單一 request 的 provision 入列到 arq worker。

    同一 request 已在排隊／執行中時（job id 去重）回傳 None。

    ``concurrency`` 保留供既有呼叫端相容，但不再寫進 payload：上限由
    worker 每次執行時重讀 ``GovernanceConfig``（見 ``_current_provision_concurrency``），
    入列時寫死的值會讓管理員調低上限後排隊中的單仍用舊值搶名額。
    """
    return enqueue_task_sync(
        session=session,
        task_type=TASK_PROVISION,
        user_id=user_id,
        payload={"request_id": str(request_id)},
        job_id=provision_task_id(request_id),
    )


# ─── worker 端 ────────────────────────────────────────────────────────────────


def _current_provision_concurrency() -> int:
    """從資料庫讀目前的併發上限；每次執行都重讀，不用入列時寫死的值。"""
    from app.core.db import engine
    from app.repositories import governance as governance_repo

    with Session(engine) as session:
        return max(
            1,
            governance_repo.get_governance_config(session=session).provision_max_concurrency,
        )


async def _execute_provision(request_id: uuid.UUID) -> bool:
    from app.services.scheduling import (
        coordinator,
    )

    return await asyncio.to_thread(coordinator.process_single_request_start, request_id)


def _provisioning_failure(request_id: uuid.UUID) -> str | None:
    """provision 後申請單若停在 failed，回傳錯誤訊息讓 TaskRecord 也標 failed。"""
    from app.core.db import engine
    from app.repositories import vm_request as vm_request_repo

    with Session(engine) as session:
        request = vm_request_repo.get_vm_request_by_id(
            session=session, request_id=request_id
        )
        # 已有 vmid 的 failed 是「重試開機又失敗」（見 vm_request_service.retry）；
        # 使用者刪機標成已消耗的 failed 不算，那不是這次任務的失敗
        if (
            request is not None
            and request.provisioning_status == VMProvisioningStatus.failed
            and (
                request.vmid is None
                or request.resource_warning not in RESOURCE_DELETED_MARKERS
            )
        ):
            return request.provisioning_error or "provisioning failed"
    return None


def _pending_provision_defer(request_id: uuid.UUID) -> int | None:
    """執行後申請單仍是 running 且沒有 vmid 時，回傳要延後幾秒再跑。

    worker 重啟後 arq 會重跑被取消的 job，此時上一輪 clone 可能還沒寫回
    vmid（或根本沒開始），``process_single_request_start`` 會直接放棄；
    這種情況下不能當成功，要延後到 provisioning 變 stale 再跑一次，
    否則 job 被消耗、TaskRecord 誤標 succeeded，申請單要等 30 分鐘的
    stale 回收才被排程接手。已 stale 或沒有起始時間時短暫重排即可。
    """
    from datetime import UTC, datetime, timedelta

    from app.core.db import engine
    from app.repositories import vm_request as vm_request_repo
    from app.services.scheduling.policy import PROVISIONING_STALE_MINUTES
    from app.utils.timeutil import normalize_datetime

    with Session(engine) as session:
        request = vm_request_repo.get_vm_request_by_id(
            session=session, request_id=request_id
        )
        if (
            request is None
            or request.status != VMRequestStatus.approved
            or request.provisioning_status != VMProvisioningStatus.running
            or request.vmid is not None
        ):
            return None
        started = normalize_datetime(request.provisioning_started_at)
        if started is None:
            return PROVISION_RETRY_DEFER_SECONDS
        remaining = (
            started + timedelta(minutes=PROVISIONING_STALE_MINUTES) - datetime.now(UTC)
        ).total_seconds()
        return max(PROVISION_RETRY_DEFER_SECONDS, int(remaining) + 1)


async def run_provision_job(
    request_id: uuid.UUID, *, concurrency: int | None = None
) -> dict[str, Any]:
    """worker handler 本體：名額滿就 Retry 重排，否則執行 provision。

    ``concurrency`` 保留供 ``vm/tasks.py`` 相容；實際上限每次執行都從
    ``GovernanceConfig`` 重讀（見 ``_current_provision_concurrency``），
    傳入值不再使用。
    """
    limit = await asyncio.to_thread(_current_provision_concurrency)
    if _pool.in_flight >= max(1, limit):
        raise Retry(defer=PROVISION_RETRY_DEFER_SECONDS)
    _pool.in_flight += 1
    try:
        started = await _execute_provision(request_id)
    finally:
        _pool.in_flight -= 1
    failure = await asyncio.to_thread(_provisioning_failure, request_id)
    if failure:
        raise RuntimeError(failure)
    if not started:
        # 沒建起來也沒失敗：多半是上一輪還在跑、這次直接被放棄。
        # 仍是 running 且沒有 vmid 時延後到 stale 點再跑，不能當成功。
        defer = await asyncio.to_thread(_pending_provision_defer, request_id)
        if defer is not None:
            raise Retry(defer=defer)
    return {"request_id": str(request_id), "started": bool(started)}


__all__ = [
    "DEFAULT_PROVISION_CONCURRENCY",
    "PROVISION_MAX_TRIES",
    "PROVISION_RETRY_DEFER_SECONDS",
    "TASK_PROVISION",
    "in_flight_count",
    "provision_task_id",
    "reset_in_flight",
    "run_provision_job",
    "submit_provision",
]

