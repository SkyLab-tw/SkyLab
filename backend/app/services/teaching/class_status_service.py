"""Recompute a teaching class status from its machine-node batch jobs.

The class status used to advance only when a teacher had the class workspace
open (``GET /provision-status`` polls every 3s). Nothing else wrote it back, so
a fully provisioned class could sit at ``provisioning`` in the class list
forever and the "需處理" filter never lit up. This module is the single place
that derives the status, and it is called both from that endpoint and from the
provisioning worker as each node job finishes.

It also derives the per-machine runtime usage shown on the class page
(``class_resource_usage_items``) from the PVE cluster resource list.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Sequence
from datetime import timedelta

import sqlalchemy as sa
from sqlmodel import Session, col, select

from app.models import (
    BatchProvisionJob,
    BatchProvisionTask,
    ClassCapacityReservation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
)
from app.models.base import get_datetime_utc
from app.schemas.teaching_class import ClassResourceUsageItem
from app.services.teaching import class_network_service
from app.services.teaching.student_machine_mapping import late_join_user_ids

logger = logging.getLogger(__name__)

FAILED_JOB_VALUES = {"failed", "rejected", "cancelled"}

# 已經成功套用過拓樸的班級，記著當時那組工作的樣子。
# apply_class_topology 會對每台機器查一次防火牆規則，一個班就是上百次
# PVE 呼叫；班級已經是「可上課」而且工作沒有任何變動時不必重跑。
# 這份快取只是省呼叫，程序重啟後清空，最多就是多套一次（結果相同）。
_APPLIED_TOPOLOGY: dict[uuid.UUID, tuple[tuple[str, int, int, int], ...]] = {}


def _job_value(job: BatchProvisionJob) -> str:
    return job.status.value if hasattr(job.status, "value") else str(job.status)


def _job_signature(
    jobs: list[BatchProvisionJob],
) -> tuple[tuple[str, int, int, int], ...]:
    """工作的完成度快照：重試、換節點、補學生都會讓它改變。"""
    return tuple(
        sorted(
            (str(job.id), int(job.done), int(job.total), int(job.failed_count))
            for job in jobs
        )
    )


def jobs_all_ready(
    nodes: Sequence[TeachingClassMachineNode], jobs: Sequence[BatchProvisionJob]
) -> bool:
    """每個機器節點都有建機工作，而且全部完成、沒有任何失敗。

    ``jobs`` 只放查得到的工作；有節點沒有工作（或工作已不存在）時長度對不上，
    視為還沒就緒。
    """
    return (
        bool(nodes)
        and len(jobs) == len(nodes)
        and all(
            _job_value(job) == "completed"
            and job.failed_count == 0
            and job.done == job.total
            for job in jobs
        )
    )


def job_in_progress(session: Session, job: BatchProvisionJob) -> bool:
    """這份建機工作是不是還會往下做：已核准等 worker 接手，或 worker 還在建。

    執行中的工作以 worker 的心跳判斷，和排程回收共用同一個判定
    （``batch_provision_service._is_stale``）：worker 還活著時，正在建的那個
    task 每 ``BATCH_HEARTBEAT_SECONDS`` 秒刷新一次 ``started_at``，單台 clone 等
    再久都算有進展；連續 ``STALE_TASK_MINUTES`` 分鐘完全沒有動靜才視為 worker
    已經停掉。重讀 task 的最新值，不沿用 session 裡先前讀到的舊心跳。
    """
    value = _job_value(job)
    if value != "running":
        return value in {"approved", "pending"}
    # 函式內 import：batch_provision_service 收尾時會呼叫本模組的 recompute
    from app.services.vm import batch_provision_service

    tasks = list(
        session.exec(
            select(BatchProvisionTask)
            .where(BatchProvisionTask.job_id == job.id)
            .execution_options(populate_existing=True)
        ).all()
    )
    stale_before = get_datetime_utc() - timedelta(
        minutes=batch_provision_service.STALE_TASK_MINUTES
    )
    return not batch_provision_service._is_stale(
        job, tasks, cutoff=stale_before, late_join_cutoff=stale_before
    )


def _is_postgresql(session: Session) -> bool:
    """這個 session 背後是不是 PostgreSQL（單元測試的假 session 沒有 bind）。"""
    get_bind = getattr(session, "get_bind", None)
    if get_bind is None:
        return False
    bind = get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _refresh_class_status(
    session: Session, item: TeachingClass, *, lock: bool = False
) -> None:
    """重讀班級列的最新已提交狀態；假 session（沒有 bind）略過。

    套用拓樸要打很多次 PVE，期間另一個請求可能已經把班級封存並 commit：
    session 裡的列還是舊值，寫入前必須重讀才看得到。下游發布服務會對主
    session commit／rollback，列也可能過期，重讀一併處理。

    ``lock=True`` 時帶 ``FOR NO KEY UPDATE`` 鎖列重讀，鎖持有到呼叫端
    commit，寫入和重讀之間不會被另一個請求的封存蓋掉。套用拓樸之前
    的重讀不要帶鎖，否則整段 PVE 呼叫期間班級列一直被鎖住。
    """
    if not hasattr(session, "get_bind"):
        return
    if lock:
        session.refresh(item, with_for_update={"key_share": True})
    else:
        session.refresh(item)


def _acquire_topology_lock(session: Session, class_id: uuid.UUID) -> Session | None:
    """在專用 session 上取 ``class-topology:{class_id}`` 交易層級 advisory lock。

    和 ``class_late_join_service`` 的補加拓樸同一把鎖：worker 的
    ``_refresh_teaching_class_status`` 和班級頁的 ``/reconcile`` 可能同時
    套全班拓樸，``_APPLIED_TOPOLOGY`` 是各行程自己的記憶體擋不住。鎖放在
    專用 session，``apply_class_topology`` 下游對主 session 的 commit
    不會提早放掉。非 PostgreSQL 回傳 None（SQLite 沒有 advisory lock）。
    """
    if not _is_postgresql(session):
        return None
    lock_session = Session(session.get_bind())
    try:
        lock_session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"class-topology:{class_id}"},
        )
    except Exception:
        # 取鎖失敗時專用 session 不會再被使用，連線要立刻歸還，不要等垃圾回收
        lock_session.close()
        raise
    return lock_session


def _release_topology_lock(lock_session: Session | None) -> None:
    """釋放 ``_acquire_topology_lock`` 的專用 session（rollback 即放掉 xact 鎖）。"""
    if lock_session is None:
        return
    try:
        lock_session.rollback()
    finally:
        lock_session.close()


def activate_class(
    session: Session, item: TeachingClass, jobs: list[BatchProvisionJob]
) -> list[str]:
    """建機全部完成後套用拓樸；成功才把班級轉成可上課。

    回傳拓樸錯誤（空清單＝成功），失敗時要怎麼處理由呼叫端決定：
    recompute 轉 partial_failed、手動重試直接回 400。成功時順便記下這組工作
    的快照，之後的 recompute 在工作沒變動時就不必再打一輪 PVE。呼叫端負責 commit。

    班級已經有補加的學生時只替其餘名單列套拓樸：補加學生的拓樸由
    ``class_late_join_service`` 處理、錯誤記在他自己的名單列，不能因為他讓
    班級離開可上課（程序重啟後快取是空的，可上課的班級每次重算都會走到這裡）。

    套用前先取拓樸鎖並重讀狀態：已封存就放棄，不套也不改狀態；已經可上課
    且工作沒變動也不重套（重算的守衛在別的行程看不到）。套用後再重讀一次，
    期間被封存的班級不轉成可上課。
    """
    lock_session = _acquire_topology_lock(session, item.id)
    try:
        _refresh_class_status(session, item)
        if item.status == TeachingClassStatus.archived:
            _APPLIED_TOPOLOGY.pop(item.id, None)
            return []
        if (
            item.status == TeachingClassStatus.active
            and _APPLIED_TOPOLOGY.get(item.id) == _job_signature(jobs)
        ):
            return []
        session.flush()
        return _apply_topology(session, item, jobs)
    finally:
        _release_topology_lock(lock_session)


def _apply_topology(
    session: Session, item: TeachingClass, jobs: list[BatchProvisionJob]
) -> list[str]:
    """持著拓樸鎖套用全班拓樸；套完重讀狀態後才轉可上課。"""
    late = late_join_user_ids(session, item.id)
    if late:
        topology_errors = class_network_service.apply_class_topology(
            session,
            class_id=item.id,
            enrollment_ids=set(
                session.exec(
                    select(TeachingClassStudent.id).where(
                        TeachingClassStudent.class_id == item.id,
                        col(TeachingClassStudent.user_id).not_in(late),
                    )
                ).all()
            ),
        )
    else:
        topology_errors = class_network_service.apply_class_topology(
            session, class_id=item.id
        )
    if topology_errors:
        _APPLIED_TOPOLOGY.pop(item.id, None)
        return topology_errors
    # 套用期間可能已被封存並 commit：鎖列重讀後若已封存就不要轉成可上課，
    # 也不記快取（下一次重算若狀態仍是封存會直接略過）。
    _refresh_class_status(session, item, lock=True)
    if item.status == TeachingClassStatus.archived:
        _APPLIED_TOPOLOGY.pop(item.id, None)
        return []
    _APPLIED_TOPOLOGY[item.id] = _job_signature(jobs)
    mark_class_active(session, item)
    return []


def mark_class_active(session: Session, item: TeachingClass) -> None:
    """班級轉成可上課；第一次上線時記下時間，學生端從此看得到這門課。

    recompute 會在程序重啟、補學生、重試之後再次走到這裡，``first_active_at``
    只在還沒有值時寫入，之後不再變動。容量預留在班級第一次上線時轉成
    consumed。呼叫端負責 commit。
    """
    item.status = TeachingClassStatus.active
    if item.first_active_at is None:
        item.first_active_at = get_datetime_utc()
    reservation = session.exec(
        select(ClassCapacityReservation).where(
            ClassCapacityReservation.class_id == item.id
        )
    ).first()
    if reservation is not None:
        reservation.status = "consumed"
        session.add(reservation)


def recompute(*, session: Session, class_id: uuid.UUID) -> TeachingClass | None:
    """Derive and persist the class status from its node jobs.

    Returns the class (unchanged when it is archived or has no jobs yet). The
    caller owns the commit.
    """
    item = session.get(TeachingClass, class_id)
    if item is None:
        return None
    _refresh_class_status(session, item)
    if item.status == TeachingClassStatus.archived:
        _APPLIED_TOPOLOGY.pop(class_id, None)
        return item

    nodes = list(
        session.exec(
            select(TeachingClassMachineNode).where(
                TeachingClassMachineNode.class_id == class_id
            )
        ).all()
    )
    jobs = [
        job
        for node in nodes
        if node.batch_job_id
        and (job := session.get(BatchProvisionJob, node.batch_job_id)) is not None
    ]
    values = [_job_value(job) for job in jobs]
    if not values:
        return item

    any_failed = any(job.failed_count > 0 for job in jobs) or any(
        value in FAILED_JOB_VALUES for value in values
    )
    if jobs_all_ready(nodes, jobs):
        if (
            item.status == TeachingClassStatus.active
            and _APPLIED_TOPOLOGY.get(class_id) == _job_signature(jobs)
        ):
            # 已經可上課、工作也沒變 → 規則早就套好了，不必再打一輪 PVE
            return item
        topology_errors = activate_class(session, item, jobs)
        if topology_errors:
            logger.warning(
                "Class %s topology failed after provisioning: %s",
                class_id,
                "; ".join(topology_errors),
            )
            # 套用期間可能已被封存並 commit：鎖列重讀後已封存就不要寫
            # partial_failed 蓋掉 archived，呼叫端也不該再更新 updated_at。
            _refresh_class_status(session, item, lock=True)
            if item.status == TeachingClassStatus.archived:
                return item
            item.status = TeachingClassStatus.partial_failed
        elif item.status == TeachingClassStatus.archived:
            # activate_class 內已重讀（取鎖後與套完後）：回傳空清單但班級
            # 其實已封存時，不要再往下更新 updated_at。
            return item
    elif any_failed and not any(job_in_progress(session, job) for job in jobs):
        # 寫入前鎖列重讀：期間被封存的班級不要被這裡的狀態蓋掉
        _refresh_class_status(session, item, lock=True)
        if item.status == TeachingClassStatus.archived:
            return item
        item.status = TeachingClassStatus.partial_failed
    elif not any_failed and "pending_review" in values:
        _refresh_class_status(session, item, lock=True)
        if item.status == TeachingClassStatus.archived:
            return item
        # 重試只重送失敗的節點：其他節點的工作早已完成，但班級仍在等審核
        item.status = TeachingClassStatus.pending_review
    else:
        _refresh_class_status(session, item, lock=True)
        if item.status == TeachingClassStatus.archived:
            return item
        # 有工作還在建時，即使已經有學生失敗也維持建立中：partial_failed 會讓
        # 老師看到重試鈕，要等這一輪全部結束才轉過去
        item.status = TeachingClassStatus.provisioning

    item.updated_at = get_datetime_utc()
    session.add(item)
    return item


def _finite_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _usage_percent(used: object, total: object) -> float | None:
    used_number = _finite_float(used)
    total_number = _finite_float(total)
    if used_number is None or total_number is None or total_number <= 0:
        return None
    return round(max(0.0, min(100.0, used_number / total_number * 100)), 2)


def class_resource_usage_items(
    vmids: list[int], cluster_resources: list[dict]
) -> list[ClassResourceUsageItem]:
    """把班級機器的 vmid 對到 PVE 叢集資源，算出 CPU／記憶體使用率。

    查不到的 vmid 仍回一列（status=unknown），重複的 vmid 只算一次；
    PVE 回傳的數值可能是字串、None 或 NaN，無法轉成有限數字的一律視為未知。
    """
    resources_by_vmid = {
        int(resource["vmid"]): resource
        for resource in cluster_resources
        if resource.get("vmid") is not None
    }
    items: list[ClassResourceUsageItem] = []
    for vmid in sorted(set(vmids)):
        resource = resources_by_vmid.get(vmid)
        if resource is None:
            items.append(ClassResourceUsageItem(vmid=vmid, status="unknown"))
            continue

        cpu_ratio = _finite_float(resource.get("cpu"))
        cpu_usage_pct = (
            round(max(0.0, min(100.0, cpu_ratio * 100)), 2)
            if cpu_ratio is not None
            else None
        )
        mem_used = _finite_float(resource.get("mem"))
        mem_total = _finite_float(resource.get("maxmem"))
        items.append(
            ClassResourceUsageItem(
                vmid=vmid,
                status=str(resource.get("status") or "unknown").lower(),
                cpu_usage_pct=cpu_usage_pct,
                ram_usage_pct=_usage_percent(mem_used, mem_total),
                mem_used_bytes=int(mem_used) if mem_used is not None else None,
                mem_total_bytes=int(mem_total) if mem_total is not None else None,
            )
        )
    return items


__all__ = [
    "activate_class",
    "class_resource_usage_items",
    "job_in_progress",
    "jobs_all_ready",
    "mark_class_active",
    "recompute",
]
