"""Scheduler tick handlers for recurrence-based boot/stop.

These are registered alongside the request lifecycle handlers in
:func:`app.services.scheduling.coordinator.run_scheduler`. Each handler
runs once per tick (default 60s) inside a worker thread.

Three handlers:

- :func:`process_recurrence_windows` — First archives/reclaims teaching
  classes that have ended (and retries failed reclaims), then recomputes
  ``next_window_start/end`` for vm_requests with a recurrence rule and, directly
  on the job row, for completed formal-class batch jobs (cleared when the
  class schedule is disabled or over).
- :func:`process_scheduled_boot` — For VMs whose next window starts within
  ``lead_time``, power them on in batches with a sleep between batches.
  Each booted VM gets ``auto_stop_at = window_end + grace_period``. Formal-class
  batch-job VMs inside their active window are booted too (no extra grace).
- :func:`process_auto_stops` — Shut down VMs whose ``auto_stop_at`` has elapsed
  (covers both ``window_grace`` and ``practice_quota`` reasons), escalating
  to a hard stop when the guest ignores the graceful shutdown.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.core.db import engine
from app.domain import class_schedule
from app.exceptions import (
    ConflictError,
    NotFoundError,
    ProxmoxError,
    PveTaskFailedError,
)
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    Resource,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.repositories import mining as mining_repo
from app.repositories import resource as resource_repo
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service
from app.services.scheduling import policy as scheduling_policy
from app.services.scheduling import support as scheduling_support
from app.services.scheduling.recurrence import (
    DEFAULT_TIMEZONE,
    compute_next_window,
    get_schedule_policy,
)
from app.services.security import mining_guard
from app.services.teaching import class_lifecycle_service, class_schedule_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

CLASS_RECLAIM_RETRY_INTERVAL = timedelta(minutes=15)


def _utc_now() -> datetime:
    return scheduling_policy.utc_now()


@dataclass(frozen=True)
class _BootSpec:
    """Plain snapshot of a VMRequest taken while its session is still open.

    ``_filter_due_for_boot`` may commit (via set_auto_stop), which expires all
    ORM objects in the session; reading them after the session closes raises
    DetachedInstanceError.
    """

    request_id: uuid.UUID
    vmid: int
    node: str | None
    window_end: datetime | None
    resource_type: str
    grace_already_in_window: bool = False
    # 機器已經有比這個時段結束更晚的自動關機時間（例如課前練習的配額或學生
    # 延長過的時段）：開機後要保留那個較晚的時間，不要用時段結束縮短它。
    preserve_auto_stop_at: datetime | None = None


def process_recurrence_windows() -> None:
    """Refresh ``next_window_start/end`` on recurring VMRequests and batch jobs.

    Ended teaching classes are archived/reclaimed first (see
    :func:`_process_expired_class_lifecycle`).

    A row's window is "stale" when ``next_window_end`` has passed; we then
    advance to the following occurrence. If no future occurrence exists
    (RRULE exhausted via UNTIL), the columns are cleared. Completed
    formal-class batch jobs are refreshed on the job row itself, straight from
    the class's weekly slots (a class may meet several times a week at
    different times, so there is no single rule to store on the job); their
    window is cleared while the class schedule is disabled or the class has
    ended.
    """
    now = _utc_now()
    _process_expired_class_lifecycle(now=now)
    with Session(engine) as session:
        updated = 0
        stmt = select(VMRequest).where(
            VMRequest.recurrence_rule.isnot(None),  # type: ignore[union-attr]
        )
        requests = list(session.exec(stmt).all())
        for req in requests:
            if req.next_window_end and req.next_window_end > now:
                continue  # current window still valid
            try:
                window = compute_next_window(
                    rule=req.recurrence_rule or "",
                    duration_minutes=req.recurrence_duration_minutes or 0,
                    timezone=req.schedule_timezone,
                    after=now,
                )
            except Exception:
                # 單筆規則或時區壞掉只跳過它，其他申請照常更新
                logger.warning(
                    "Skipping recurrence window for vm_request %s",
                    req.id,
                    exc_info=True,
                )
                continue
            if window is None:
                req.next_window_start = None
                req.next_window_end = None
            else:
                req.next_window_start, req.next_window_end = window
            session.add(req)
            updated += 1

        jobs = list(
            session.exec(
                select(BatchProvisionJob).where(
                    BatchProvisionJob.status == BatchProvisionJobStatus.completed,
                )
            ).all()
        )
        # 一個班級每個機器節點各有一個建機工作，開機時段每班只算一次；
        # 算不出來的班級（資料壞掉）這一輪也只記一次
        class_windows: dict[uuid.UUID, tuple[datetime, datetime] | None] = {}
        unusable_classes: set[uuid.UUID] = set()
        for job in jobs:
            class_item = session.get(TeachingClass, job.teaching_class_id)
            if not _class_schedule_enabled(class_item, now):
                if job.next_window_start is not None or job.next_window_end is not None:
                    job.next_window_start = None
                    job.next_window_end = None
                    session.add(job)
                    updated += 1
                continue
            if job.next_window_end and job.next_window_end > now:
                continue
            class_id = job.teaching_class_id
            if class_id in unusable_classes:
                continue
            if class_id not in class_windows:
                try:
                    class_windows[class_id] = _class_boot_window(
                        session, class_item, now
                    )
                except Exception:
                    # 單一班級的資料有問題只跳過它，其他班級照常更新
                    unusable_classes.add(class_id)
                    logger.warning(
                        "Skipping boot window for teaching class %s",
                        class_id,
                        exc_info=True,
                    )
                    continue
            window = class_windows[class_id]
            job.next_window_start, job.next_window_end = window or (None, None)
            session.add(job)
            updated += 1
        if updated:
            session.commit()
            logger.debug("Refreshed %d recurrence windows", updated)


def process_scheduled_boot() -> None:
    """Power on resources whose next window is about to start.

    Batches are sized by ``scheduled_boot_batch_size`` and separated by
    ``scheduled_boot_batch_interval_seconds`` to avoid hammering Proxmox.
    """
    now = _utc_now()
    with Session(engine) as session:
        policy = get_schedule_policy(session=session)
        lead = timedelta(minutes=policy.boot_lead_time_minutes)
        grace = timedelta(minutes=policy.window_grace_minutes)

        # Find requests whose window starts in [now, now+lead) and have not
        # already been booted for this window.
        stmt = select(VMRequest).where(
            VMRequest.next_window_start.isnot(None),  # type: ignore[union-attr]
            VMRequest.next_window_start <= now + lead,
            VMRequest.next_window_start > now - timedelta(minutes=1),
            VMRequest.vmid.isnot(None),  # type: ignore[union-attr]
            # 已消耗（使用者刪機／轉範本）的單仍留著舊 vmid 供稽核；PVE 會把
            # 釋出的 VMID 配給別人的新機器，不排除就會照這張單的時段把別人的
            # 機器開起來、再排自動關機。與其他排程任務一樣，failed 不再接管。
            VMRequest.status == VMRequestStatus.approved,
            VMRequest.provisioning_status != VMProvisioningStatus.failed,
        )
        candidates = list(session.exec(stmt).all())
        targets = _filter_due_for_boot(
            session=session,
            requests=candidates,
            grace_minutes=policy.window_grace_minutes,
        )
        # Snapshot plain values while the session is still open — commits made
        # inside _filter_due_for_boot expire these ORM objects, and they become
        # unreadable (DetachedInstanceError) once the session closes.
        boot_specs: list[_BootSpec] = []
        for req in targets:
            if req.vmid is None:
                continue
            preserve_auto_stop_at: datetime | None = None
            resource = resource_repo.get_resource_by_vmid(
                session=session, vmid=req.vmid
            )
            if (
                resource is not None
                and resource.auto_stop_at is not None
                and req.next_window_end is not None
                and resource.auto_stop_at > req.next_window_end + grace
            ):
                preserve_auto_stop_at = resource.auto_stop_at
            boot_specs.append(
                _BootSpec(
                    request_id=req.id,
                    vmid=req.vmid,
                    node=req.actual_node or req.assigned_node,
                    window_end=req.next_window_end,
                    resource_type=scheduling_policy.resource_type_for_request(req),
                    preserve_auto_stop_at=preserve_auto_stop_at,
                )
            )
        boot_specs.extend(
            _batch_boot_specs(session=session, now=now)
        )

    # 上一輪開機逾時、還欠 LXC 金鑰／密碼與 onboot 收尾的機器先補完，
    # 沒有待補時是空操作；放在這裡沒有待開機的機器時也要執行。
    _finalize_pending_boots()

    if not boot_specs:
        return

    logger.info("Scheduled boot: %d VM(s) to power on", len(boot_specs))

    for batch_idx, batch in enumerate(_chunk(boot_specs, policy.boot_batch_size)):
        for spec in batch:
            try:
                _boot_one(spec=spec, grace=grace)
            except Exception:
                logger.exception(
                    "Scheduled boot failed for vmid=%s request=%s",
                    spec.vmid, spec.request_id,
                )
        # Sleep between batches (skip after final batch).
        if batch_idx < (len(boot_specs) - 1) // policy.boot_batch_size:
            time.sleep(policy.boot_batch_interval_seconds)


def process_auto_stops() -> None:
    """Shut down VMs whose ``auto_stop_at`` has elapsed."""
    global _auto_stop_next_vmid
    now = _utc_now()
    with Session(engine) as session:
        due = resource_repo.list_due_auto_stops(session=session, now=now)

    # 排程已清掉或改期的機器不再追蹤「已送出關機」的時間
    due_keys = {_stop_key(resource) for resource in due}
    for key in list(_shutdown_requested_at):
        if key not in due_keys:
            _shutdown_requested_at.pop(key, None)

    if not due:
        return

    # 上一輪因每輪總時間上限留下來的機器先處理，避免前面的機器每輪都先
    # 耗光時間、後面的永遠輪不到。全部處理完就清掉這個記號。
    if _auto_stop_next_vmid is not None:
        for index, resource in enumerate(due):
            if resource.vmid == _auto_stop_next_vmid:
                due = due[index:] + due[:index]
                break
    deadline = time.monotonic() + AUTO_STOP_ROUND_BUDGET_SECONDS
    logger.info("Auto-stop: %d VM(s) due", len(due))
    budget_exceeded = False
    for resource in due:
        if time.monotonic() >= deadline:
            # 留給下一輪，並記下第一台沒處理到的機器，下輪從它開始
            _auto_stop_next_vmid = resource.vmid
            budget_exceeded = True
            logger.info(
                "Auto-stop: round budget of %ss used; deferring vmid=%s and "
                "the remaining due machines to the next round",
                AUTO_STOP_ROUND_BUDGET_SECONDS,
                resource.vmid,
            )
            break
        try:
            _stop_one(resource=resource)
        except Exception:
            logger.exception(
                "Auto-stop failed for vmid=%s reason=%s",
                resource.vmid, resource.auto_stop_reason,
            )
    if not budget_exceeded:
        _auto_stop_next_vmid = None


# ─── helpers ──────────────────────────────────────────────────────────────────


def _safe_zone(name: str | None) -> ZoneInfo:
    """解析時區名稱；舊資料裡的無效時區退回預設值，不讓整輪排程中斷。"""
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (KeyError, ValueError, OSError):
        logger.warning(
            "Invalid timezone %r in schedule data; falling back to %s",
            name, DEFAULT_TIMEZONE,
        )
        return ZoneInfo(DEFAULT_TIMEZONE)


def _class_expired(
    teaching_class: TeachingClass,
    slots: Sequence[TeachingClassScheduleSlot],
    now: datetime,
) -> bool:
    """班級到期了沒：結束日當天最晚的下課時間一到就算。"""
    cutoff = class_schedule.class_end_at(
        teaching_class.end_date,
        class_schedule_service.to_domain(slots),
        _safe_zone(teaching_class.timezone),
    )
    return now >= cutoff


def _class_boot_window(
    session: Session, teaching_class: TeachingClass, now: datetime
) -> tuple[datetime, datetime] | None:
    """班級包含 ``now`` 的開機–關機時段，沒有就回下一個；之後都沒課了回 None。

    直接從班級的每週時段算：上課前 ``boot_lead_minutes`` 分鐘開機、下課後
    ``shutdown_grace_minutes`` 分鐘關機，各時段的時間可以不同。
    """
    return class_schedule.next_boot_window(
        slots=class_schedule_service.to_domain(
            class_schedule_service.list_slots(session, teaching_class.id)
        ),
        start_date=teaching_class.start_date,
        end_date=teaching_class.end_date,
        timezone=_safe_zone(teaching_class.timezone),
        lead_minutes=teaching_class.boot_lead_minutes,
        grace_minutes=teaching_class.shutdown_grace_minutes,
        now=now,
    )


def _class_reclaim_retry_due(
    teaching_class: TeachingClass,
    now: datetime,
) -> bool:
    if (
        teaching_class.status != TeachingClassStatus.archived
        or teaching_class.resources_reclaimed_at is not None
    ):
        return False
    requested_at = teaching_class.reclaim_requested_at
    return (
        requested_at is None
        or requested_at <= now - CLASS_RECLAIM_RETRY_INTERVAL
    )


def _lock_and_recheck_expired(
    *, session: Session, class_id: uuid.UUID, now: datetime
) -> TeachingClass | None:
    """鎖住班級列、重讀最新資料，再用最新結束日判斷是否仍到期。

    到期清單是在第一個 session 一次算好的，逐班處理之間可能有人延長班級；
    只看狀態會把剛延長的班級照樣封存並刪掉機器。鎖住班級列（``FOR NO KEY
    UPDATE``）再重讀：延長先 commit 時重讀到的結束日不會到期，跳過封存。
    延長端（``extend_class``）同樣鎖列後才檢查狀態，兩邊一前一後，封存先
    commit 時延長重讀到 archived 就拒絕。
    """
    item = session.get(TeachingClass, class_id)
    if item is None or item.status == TeachingClassStatus.archived:
        return None
    session.refresh(item, with_for_update={"key_share": True})
    if item.status == TeachingClassStatus.archived:
        return None
    slots = class_schedule_service.slots_by_class(session, [class_id]).get(
        class_id, []
    )
    if not _class_expired(item, slots, now):
        return None
    return item


def _process_expired_class_lifecycle(*, now: datetime) -> None:
    """Immediately archive/reclaim ended classes and retry failed reclaims."""
    with Session(engine) as session:
        candidates = list(
            session.exec(
                select(TeachingClass).where(
                    (TeachingClass.status != TeachingClassStatus.archived)
                    | col(TeachingClass.resources_reclaimed_at).is_(None)
                )
            ).all()
        )
        slots_by_class = class_schedule_service.slots_by_class(
            session,
            [
                item.id
                for item in candidates
                if item.status != TeachingClassStatus.archived
            ],
        )
        expired_ids: list[uuid.UUID] = []
        retry_ids: list[uuid.UUID] = []
        for item in candidates:
            # 單一班級資料有問題只跳過它，不能讓後面所有租戶的視窗更新中斷
            try:
                if (
                    item.status != TeachingClassStatus.archived
                    and _class_expired(item, slots_by_class.get(item.id, []), now)
                ):
                    expired_ids.append(item.id)
                if _class_reclaim_retry_due(item, now):
                    retry_ids.append(item.id)
            except Exception:
                logger.warning(
                    "Skipping lifecycle check for teaching class %s",
                    item.id,
                    exc_info=True,
                )

    for class_id in expired_ids:
        try:
            with Session(engine) as session:
                item = _lock_and_recheck_expired(
                    session=session, class_id=class_id, now=now
                )
                if item is None:
                    continue
                result = class_lifecycle_service.archive_and_reclaim(
                    session=session,
                    item=item,
                    requested_by=item.owner_id,
                    force=True,
                )
                logger.info(
                    "Expired teaching class %s archived; queued=%d failed=%d",
                    class_id,
                    len(result["queued_vmids"]),
                    len(result["failed"]),
                )
        except Exception:
            logger.exception(
                "Automatic archive/reclaim failed for teaching class %s",
                class_id,
            )

    for class_id in retry_ids:
        try:
            with Session(engine) as session:
                item = session.get(TeachingClass, class_id)
                if item is None or not _class_reclaim_retry_due(item, now):
                    continue
                result = class_lifecycle_service.queue_reclaim(
                    session=session,
                    item=item,
                    requested_by=item.owner_id,
                    force=True,
                )
                logger.info(
                    "Retried class reclaim %s; queued=%d in_progress=%d failed=%d",
                    class_id,
                    len(result["queued_vmids"]),
                    len(result["in_progress_vmids"]),
                    len(result["failed"]),
                )
        except Exception:
            logger.exception(
                "Automatic reclaim retry failed for teaching class %s",
                class_id,
            )


def _class_schedule_enabled(
    teaching_class: TeachingClass | None,
    now: datetime,
) -> bool:
    if teaching_class is None or teaching_class.status == TeachingClassStatus.archived:
        return False
    tz = _safe_zone(teaching_class.timezone)
    local_date = now.astimezone(tz).date()
    return local_date <= teaching_class.end_date


def _batch_boot_specs(*, session: Session, now: datetime) -> list[_BootSpec]:
    """Build boot targets for formal-class resources in the active window."""
    jobs = list(
        session.exec(
            select(BatchProvisionJob).where(
                BatchProvisionJob.status == BatchProvisionJobStatus.completed,
                col(BatchProvisionJob.next_window_start).isnot(None),
                col(BatchProvisionJob.next_window_start) <= now,
                col(BatchProvisionJob.next_window_end) > now,
            )
        ).all()
    )
    specs: list[_BootSpec] = []
    for job in jobs:
        teaching_class = session.get(TeachingClass, job.teaching_class_id)
        if not _class_schedule_enabled(teaching_class, now):
            continue
        tasks = list(
            session.exec(
                select(BatchProvisionTask).where(
                    BatchProvisionTask.job_id == job.id,
                    BatchProvisionTask.status == BatchProvisionTaskStatus.completed,
                    BatchProvisionTask.vmid.isnot(None),  # type: ignore[union-attr]
                )
            ).all()
        )
        for task in tasks:
            vmid = task.vmid
            if vmid is None:
                continue
            resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
            if resource is None or resource.teaching_class_id != job.teaching_class_id:
                continue
            # 只有這輪排程自己寫的 window_grace 關機時間能證明「這個時段已開過機」。
            # 課前練習（practice_quota）或學生延長留下的較晚時間不是：機器可能已經
            # 從 guest 內部關掉，仍要照時段開機。
            if (
                getattr(resource, "auto_stop_reason", None) == "window_grace"
                and resource.auto_stop_at
                and job.next_window_end
                and resource.auto_stop_at >= job.next_window_end
            ):
                continue
            try:
                info = _resource_info(vmid=vmid)
            except ProxmoxError as exc:
                # 單一連線故障只跳過這台，不能讓整輪排程開機中斷
                logger.warning(
                    "Scheduled boot: cannot look up vmid=%s: %s", vmid, exc
                )
                continue
            if not info:
                continue
            if info.get("status") == "running":
                # 已在跑的機器只補時段結束的關機時間；已有更晚的時間就保留它。
                if not (
                    resource.auto_stop_at
                    and job.next_window_end
                    and resource.auto_stop_at > job.next_window_end
                ):
                    _write_window_grace_stop(
                        session=session,
                        vmid=vmid,
                        window_end=job.next_window_end,
                        grace_minutes=0,
                    )
                continue
            preserve_auto_stop_at: datetime | None = None
            if (
                resource.auto_stop_at
                and job.next_window_end
                and resource.auto_stop_at > job.next_window_end
            ):
                preserve_auto_stop_at = resource.auto_stop_at
            specs.append(
                _BootSpec(
                    request_id=job.id,
                    vmid=vmid,
                    node=info.get("node"),
                    window_end=job.next_window_end,
                    resource_type=("lxc" if info.get("type") == "lxc" else "qemu"),
                    grace_already_in_window=True,
                    preserve_auto_stop_at=preserve_auto_stop_at,
                )
            )
    return specs


def _filter_due_for_boot(
    *,
    session: Session,
    requests: list[VMRequest],
    grace_minutes: int,
) -> list[VMRequest]:
    """Drop requests whose VM is already running or already has a future
    auto_stop set for this window (idempotency across ticks)."""
    due: list[VMRequest] = []
    for req in requests:
        if req.vmid is None:
            continue
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=req.vmid)
        if resource is None:
            continue
        # If we already scheduled this window's grace stop, scheduler already
        # booted the VM in a prior tick; skip. Only a window_grace stop counts —
        # a later practice_quota / extended stop does not prove this window
        # was booted, and the machine may have been powered off inside the guest.
        if (
            getattr(resource, "auto_stop_reason", None) == "window_grace"
            and resource.auto_stop_at
            and req.next_window_end
            and resource.auto_stop_at >= req.next_window_end
        ):
            continue
        # Skip if running already (e.g. user manually started it ahead of time).
        # 只把查狀態包在 try 裡：寫入自動關機時間失敗是資料庫錯誤，要記
        # ERROR 並 rollback，不能被當成「查不到狀態」吞掉，否則同一輪
        # 後面的查詢會跟著 PendingRollbackError 出錯。
        try:
            status = proxmox_service.get_status(
                req.actual_node or req.assigned_node or "",
                req.vmid,
                scheduling_policy.resource_type_for_request(req),
            )
        except Exception:
            logger.warning(
                "Scheduled boot: cannot look up status for vmid=%s; "
                "treating it as needing a start",
                req.vmid,
                exc_info=True,
            )
            due.append(req)
            continue
        if status.get("status") == "running":
            # Running but no auto_stop yet — set the grace stop and move on
            # without re-issuing start. Keep an existing later stop.
            if not (
                resource.auto_stop_at
                and req.next_window_end
                and resource.auto_stop_at
                > req.next_window_end + timedelta(minutes=grace_minutes)
            ):
                try:
                    _write_window_grace_stop(
                        session=session, vmid=req.vmid,
                        window_end=req.next_window_end,
                        grace_minutes=grace_minutes,
                    )
                except Exception:
                    session.rollback()
                    logger.exception(
                        "Failed to write auto-stop for running vmid=%s; "
                        "skipping this request for this tick",
                        req.vmid,
                    )
                    continue
            continue
        due.append(req)
    return due


def _boot_one(
    *,
    spec: _BootSpec,
    grace: timedelta,
) -> None:
    """Boot only after acquiring the same per-VM lease as other PVE writers."""
    if not spec.node:
        logger.warning("Cannot boot vmid=%s: no node assigned", spec.vmid)
        return
    entered = False
    try:
        with Session(engine) as session:
            with operation_lease_service.lease(
                session,
                spec.vmid,
                "scheduled_boot",
                ttl_seconds=operation_lease_service.DEFAULT_TTL_SECONDS,
            ):
                entered = True
                return _boot_one_unlocked(
                    spec=spec, grace=grace, lease_session=session
                )
    except ConflictError:
        if entered:
            raise
        logger.info("Skip scheduled boot: operation lease held vmid=%s", spec.vmid)
        return


def _boot_one_unlocked(
    *,
    spec: _BootSpec,
    grace: timedelta,
    lease_session: Session,
) -> None:
    if not spec.node:
        logger.warning("Cannot boot vmid=%s: no node assigned", spec.vmid)
        return
    # 顯卡調整套用中（關機、搬移、掛卡）開機會打斷它：這次不開、記一筆就好
    from app.services.resource import resource_service

    with Session(engine) as session:
        applying = gpu_change_guard.is_applying(session, spec.vmid)
        held = mining_guard.is_held(session, spec.vmid)
        # 轉換任務入列之後、worker 撿起之前範本列已是 creating：開機會讓
        # cloud-init 重新初始化，轉換任務卻只會把範本標成 ready。與
        # resource_service.control 相同的判斷，命中就跳過、下一輪再看。
        converting = resource_service._is_converting_to_template(
            session, spec.vmid
        )
    if applying:
        logger.info("Skip scheduled boot: GPU change applying vmid=%s", spec.vmid)
        return
    # 因疑似挖礦被扣住（暫停中或已判定停權）的機器只有管理員能開，排程不可以開它
    if held:
        logger.info("Skip scheduled boot: held by mining incident vmid=%s", spec.vmid)
        return
    if converting:
        logger.info(
            "Skip scheduled boot: converting to template vmid=%s", spec.vmid
        )
        return
    # 申請單上的節點可能已經過時（顯卡調整會把機器搬到別的節點）：以 PVE 上
    # 實際所在的節點為準；查不到時例外往上拋，不用舊節點硬開
    operation_lease_service.ensure_current_owner(lease_session, spec.vmid)
    node = str(proxmox_service.find_resource(spec.vmid)["node"])
    if node != spec.node:
        logger.warning(
            "Scheduled boot: vmid=%s is on node %s, not %s as recorded; "
            "booting it on %s",
            spec.vmid,
            node,
            spec.node,
            node,
        )
    operation_lease_service.ensure_current_owner(lease_session, spec.vmid)
    try:
        _control_bounded(node, spec.vmid, spec.resource_type, "start")
    except TimeoutError:
        # 開機已送出、任務在 PVE 端照跑：等不及任務結束不是開機失敗，
        # 但 LXC 金鑰／密碼與 onboot=1 還沒做。記下來，下一輪看到機器
        # 在執行時在租約內補完，補完才算這次開機完成。
        _pending_boot_finalize[spec.vmid] = (spec, node, grace, _utc_now())
        logger.warning(
            "Scheduled boot for vmid=%s still running after %ss; "
            "start already sent, finishing the boot setup next round",
            spec.vmid,
            SCHEDULED_POWER_WAIT_SECONDS,
        )
        return
    # 這次開機自己做完收尾，之前逾時留下的待補記錄不再需要
    _pending_boot_finalize.pop(spec.vmid, None)
    logger.info("Scheduled boot triggered: vmid=%s node=%s", spec.vmid, node)

    if spec.resource_type == "lxc":
        from app.services.resource import resource_service

        operation_lease_service.ensure_current_owner(lease_session, spec.vmid)
        with Session(engine) as session:
            resource_service.ensure_lxc_platform_key(
                session=session,
                node=node,
                vmid=spec.vmid,
            )
            resource_service.ensure_lxc_login_password(
                session=session,
                node=node,
                vmid=spec.vmid,
            )

    if spec.window_end is None:
        return
    auto_stop_at = (
        spec.window_end
        if spec.grace_already_in_window
        else spec.window_end + grace
    )
    if (
        spec.preserve_auto_stop_at is not None
        and spec.preserve_auto_stop_at > auto_stop_at
    ):
        # 保留機器原有的較晚關機時間（課前練習／學生延長），不要縮短它。
        auto_stop_at = spec.preserve_auto_stop_at
    with Session(engine) as session:
        resource_repo.set_auto_stop(
            session=session,
            vmid=spec.vmid,
            auto_stop_at=auto_stop_at,
            auto_stop_reason="window_grace",
        )


def _pending_boot_auto_stop_at(
    *, spec: _BootSpec, grace: timedelta
) -> datetime | None:
    """這筆待補開機要寫入的自動關機時間；沒有時段結束就回 None。"""
    if spec.window_end is None:
        return None
    auto_stop_at = (
        spec.window_end
        if spec.grace_already_in_window
        else spec.window_end + grace
    )
    if (
        spec.preserve_auto_stop_at is not None
        and spec.preserve_auto_stop_at > auto_stop_at
    ):
        auto_stop_at = spec.preserve_auto_stop_at
    return auto_stop_at


def _finalize_pending_boots() -> None:
    """補完上一輪開機逾時、還欠收尾的機器；沒有待補時是空操作。

    每輪總時間有上限：整班 LXC 逐台經 SSH 補金鑰／密碼會拖住排程，
    超過上限就把剩下的留給下一輪，下一輪從第一台沒處理到的開始。
    """
    global _pending_boot_next_vmid
    if not _pending_boot_finalize:
        return
    pending = list(_pending_boot_finalize.items())
    if _pending_boot_next_vmid is not None:
        for index, (vmid, _entry) in enumerate(pending):
            if vmid == _pending_boot_next_vmid:
                pending = pending[index:] + pending[:index]
                break
    deadline = time.monotonic() + FINALIZE_PENDING_BOOT_BUDGET_SECONDS
    budget_exceeded = False
    for vmid, (spec, node, grace, pending_since) in pending:
        if time.monotonic() >= deadline:
            _pending_boot_next_vmid = vmid
            budget_exceeded = True
            logger.info(
                "Scheduled boot finalize: round budget of %ss used; "
                "deferring vmid=%s and the remaining pending boots to the "
                "next round",
                FINALIZE_PENDING_BOOT_BUDGET_SECONDS,
                vmid,
            )
            break
        if _finalize_one_pending_boot(
            vmid=vmid,
            spec=spec,
            node=node,
            grace=grace,
            pending_since=pending_since,
        ):
            _pending_boot_finalize.pop(vmid, None)
    if not budget_exceeded:
        _pending_boot_next_vmid = None


def _finalize_one_pending_boot(
    *,
    vmid: int,
    spec: _BootSpec,
    node: str,
    grace: timedelta,
    pending_since: datetime,
) -> bool:
    """機器已在執行時補做開機收尾；回傳 True 代表補完、可以移除記錄。

    還沒在執行（開機任務還在跑，或任務失敗）就保留記錄，下一輪再看；
    機器已不在 PVE 上也移除記錄，免得永遠留著。
    """
    intended_stop = _pending_boot_auto_stop_at(spec=spec, grace=grace)
    now = _utc_now()
    if intended_stop is not None and intended_stop <= now:
        # 時段已經過去：寫舊的 auto_stop_at 會讓 process_auto_stops 馬上
        # 把使用者之後自己開起來的機器關掉，直接丟掉記錄、不動機器。
        logger.info(
            "Scheduled boot finalize: dropping expired pending boot "
            "vmid=%s (auto_stop_at=%s already past)",
            vmid,
            intended_stop,
        )
        return True
    if intended_stop is None and now - pending_since >= PENDING_BOOT_FINALIZE_MAX_AGE:
        # 沒有時段結束可以判斷過期：從逾時那刻起超過保留上限就丟掉，
        # 不讓記錄無限期追一台早就開起來的機器。
        logger.info(
            "Scheduled boot finalize: dropping stale pending boot vmid=%s "
            "recorded at %s",
            vmid,
            pending_since,
        )
        return True
    try:
        info = _resource_info(vmid=vmid)
    except Exception:
        logger.warning(
            "Scheduled boot finalize: cannot look up vmid=%s; retrying next round",
            vmid,
            exc_info=True,
        )
        return False
    if info is None:
        return True
    if info.get("status") != "running":
        return False
    actual_node = str(info.get("node") or node)
    try:
        with Session(engine) as session:
            with operation_lease_service.lease(
                session,
                vmid,
                "scheduled_boot_finalize",
                ttl_seconds=operation_lease_service.DEFAULT_TTL_SECONDS,
            ):
                operation_lease_service.ensure_current_owner(session, vmid)
                if mining_guard.is_held(session, vmid):
                    # 被挖礦事件扣住的機器只有管理員能開，排程的收尾不該
                    # 把它寫成 onboot=1；丟掉記錄，之後的管理員操作自己處理。
                    logger.info(
                        "Scheduled boot finalize: vmid=%s held by mining "
                        "incident; dropping pending boot",
                        vmid,
                    )
                    return True
                if gpu_change_guard.is_applying(session, vmid):
                    logger.info(
                        "Scheduled boot finalize: GPU change applying "
                        "vmid=%s; retrying next round",
                        vmid,
                    )
                    return False
                current = resource_repo.get_resource_by_vmid(
                    session=session, vmid=vmid
                )
                if current is None:
                    # 資源列已不在（含進了資源回收桶）：機器要留在關機
                    # 狀態，不寫 onboot=1，記錄直接丟掉。
                    logger.info(
                        "Scheduled boot finalize: resource vmid=%s no "
                        "longer exists; dropping pending boot",
                        vmid,
                    )
                    return True
                if spec.resource_type == "lxc":
                    from app.services.resource import resource_service

                    # 金鑰與密碼是 best-effort：沒有待套用的密碼、或資料庫
                    # 沒有平台公鑰時函式回 False 是第一次開機之後的正常
                    # 狀態（失敗時函式自己已記 WARNING、待套用密碼留到下次
                    # 開機），不看回傳值，照樣補 onboot 與自動關機。
                    with Session(engine) as lxc_session:
                        resource_service.ensure_lxc_platform_key(
                            session=lxc_session,
                            node=actual_node,
                            vmid=vmid,
                        )
                        resource_service.ensure_lxc_login_password(
                            session=lxc_session,
                            node=actual_node,
                            vmid=vmid,
                        )
                if proxmox_service.sync_onboot(
                    actual_node, vmid, spec.resource_type, "start"
                ) is False:
                    logger.error(
                        "Scheduled boot finalize: onboot=1 not written for "
                        "vmid=%s; retrying next round",
                        vmid,
                    )
                    return False
                if intended_stop is not None:
                    current_stop = getattr(current, "auto_stop_at", None)
                    if current_stop is not None and current_stop > intended_stop:
                        # 這一分鐘內使用者可能已延長：現值較晚就保留，
                        # 不要用時段結束縮短它。
                        return True
                    with Session(engine) as stop_session:
                        resource_repo.set_auto_stop(
                            session=stop_session,
                            vmid=vmid,
                            auto_stop_at=intended_stop,
                            auto_stop_reason="window_grace",
                        )
        return True
    except ConflictError:
        logger.info(
            "Scheduled boot finalize: operation lease held vmid=%s; "
            "retrying next round",
            vmid,
        )
        return False
    except Exception:
        logger.exception(
            "Scheduled boot finalize failed for vmid=%s; retrying next round",
            vmid,
        )
        return False


def _write_window_grace_stop(
    *,
    session: Session,
    vmid: int,
    window_end: datetime | None,
    grace_minutes: int,
) -> None:
    if window_end is None:
        return
    resource_repo.set_auto_stop(
        session=session,
        vmid=vmid,
        auto_stop_at=window_end + timedelta(minutes=grace_minutes),
        auto_stop_reason="window_grace",
    )


# 送出優雅關機後，超過這個時間機器還在跑就強制斷電
FORCE_STOP_AFTER_SECONDS = 300

# 排程迴圈逐台送電源動作：只等這麼久就放手，任務在 PVE 端照跑。租約內的
# 等待上限預設可達 300 秒，整班同時到期時一輪排程會被拖住數十分鐘；放手
# 後下一輪用狀態追蹤（關機）或重試（開機），寬限期仍從第一次送出算起。
SCHEDULED_POWER_WAIT_SECONDS = 2.0

# 自動關機每輪的總時間上限：超過就把剩下的機器留給下一輪，下一輪從
# 第一台沒處理到的機器開始（見 ``_auto_stop_next_vmid``），不讓前面的
# 機器每輪都先耗光時間。
AUTO_STOP_ROUND_BUDGET_SECONDS = 30.0

# 上一輪因每輪總時間上限被留下的第一台到期機器的 vmid；全部處理完為 None。
_auto_stop_next_vmid: int | None = None

# (vmid, auto_stop_at) → 第一次送出 shutdown 的 time.monotonic()。
# 只存在排程器行程記憶體：行程重啟頂多讓寬限期重算一次。
_shutdown_requested_at: dict[tuple[int, datetime | None], float] = {}

# 開機逾時、還欠收尾的機器：vmid → (開機規格，實際節點，寬限，逾時那刻)。
# 開機任務已送出但等不及結束，LXC 金鑰／密碼與 onboot=1 還沒做；下一輪
# 看到機器在執行時補完，補完才移除。只存在排程器行程記憶體：行程重啟
# 頂多讓這次開機的收尾延到下一次開機。
_pending_boot_finalize: dict[
    int, tuple[_BootSpec, str, timedelta, datetime]
] = {}

# 沒有時段結束可判斷過期時，待補記錄從逾時那刻起的保留上限；超過就
# 丟掉，不讓記錄無限期追一台早就開起來的機器。
PENDING_BOOT_FINALIZE_MAX_AGE = timedelta(minutes=10)

# 待補開機收尾每輪的總時間上限：超過就把剩下的留給下一輪，下一輪從
# 第一台沒處理到的機器開始（見 ``_pending_boot_next_vmid``），不讓前面的
# 機器每輪都先耗光時間。
FINALIZE_PENDING_BOOT_BUDGET_SECONDS = 30.0

# 上一輪因每輪總時間上限被留下的第一台待補機器的 vmid；全部處理完為 None。
_pending_boot_next_vmid: int | None = None

# cluster/resources 由 pvestatd 約每 10 秒更新一次，回報的 uptime 可能比實際
# 少幾秒；判斷「關機後又被開回來」時預留這段誤差，避免把送出關機前幾秒才
# 開機、正好不理 ACPI 的機器誤判成已重開
_UPTIME_STALENESS_SECONDS = 15


def _stop_key(resource: Resource) -> tuple[int, datetime | None]:
    return resource.vmid, resource.auto_stop_at


def _control_bounded(
    node: str, vmid: int, resource_type: str, action: str
) -> bool:
    """送電源動作並把租約內的等待上限壓在 ``SCHEDULED_POWER_WAIT_SECONDS``。

    逾時拋 ``TimeoutError``，代表動作已送出、任務在 PVE 端照跑，不是送不出去。
    """
    with proxmox_service.task_wait_ceiling(SCHEDULED_POWER_WAIT_SECONDS):
        return proxmox_service.control(node, vmid, resource_type, action)


def _restarted_since_shutdown(info: dict, *, elapsed: float) -> bool:
    """送出關機後，機器是否已停下又被其他流程開回來。

    本次開機秒數（uptime）比送出關機至今還短，代表是關機之後才開的機。
    uptime 缺欄位或不是數字時無法判斷，回 False 照原本流程等待／升級。
    """
    try:
        uptime = int(info["uptime"])
    except (KeyError, TypeError, ValueError):
        return False
    return uptime + _UPTIME_STALENESS_SECONDS < elapsed


def _clear_auto_stop(resource: Resource) -> None:
    _shutdown_requested_at.pop(_stop_key(resource), None)
    with Session(engine) as session:
        # 清除前重讀現值：清單查出到這裡之間使用者可能已延長（改期）或
        # 別人已清掉排程，無條件寫 None 會把新的關機時間清掉。現值和
        # 決定關機時看到的 auto_stop_at 不同就保留現值，下一輪再處理。
        current = resource_repo.get_resource_by_vmid(
            session=session, vmid=resource.vmid
        )
        if current is None or current.auto_stop_at != resource.auto_stop_at:
            logger.info(
                "Auto-stop: vmid=%s schedule changed before clearing "
                "(expected auto_stop_at=%s, current=%s); leaving it",
                resource.vmid,
                resource.auto_stop_at,
                current.auto_stop_at if current is not None else None,
            )
            return
        resource_repo.set_auto_stop(
            session=session, vmid=resource.vmid,
            auto_stop_at=None, auto_stop_reason=None,
        )


def _stop_one(*, resource: Resource) -> None:
    entered = False
    try:
        with Session(engine) as session:
            with operation_lease_service.lease(
                session,
                resource.vmid,
                "scheduled_stop",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                entered = True
                return _stop_one_unlocked(
                    resource=resource, lease_session=session
                )
    except ConflictError:
        if entered:
            raise
        # 上一台的關機任務還在跑、租約還沒放只是暫時狀態：記 INFO
        # 略過這一台，下一輪再處理，不要記成帶堆疊的錯誤。
        logger.info(
            "Skip auto-stop: operation lease held vmid=%s", resource.vmid
        )
        return


def _stop_one_unlocked(*, resource: Resource, lease_session: Session) -> None:
    """先送優雅關機；超過 FORCE_STOP_AFTER_SECONDS 仍在跑就強制斷電。

    送出 shutdown 只等 ``SCHEDULED_POWER_WAIT_SECONDS`` 就放手（逾時代表任務
    在 PVE 端照跑，不代表沒送出），送出 shutdown 也不代表機器會關（guest 可
    忽略 ACPI，例如停在開機選單或設了 HandlePowerKey=ignore）。所以排程要留到
    確認機器已停止才清掉，由之後的 tick 追蹤並升級成 stop。

    同一個 tick 裡 process_due_request_starts 比這裡先跑，申請時段內的機器
    被關掉後會先被開回來；看到它是關機之後才開的機（uptime 比送出關機至今
    還短）就當作這次自動關機已完成、清掉排程，不能再強制斷電。

    關機任務以失敗結束（``PveTaskFailedError``）代表 shutdown 已送出、
    guest 還沒在 PVE 自己的逾時內關完，不是送不出去：和逾時一樣只登記
    送出時間，等滿 ``FORCE_STOP_AFTER_SECONDS`` 由之後的 tick 升級。
    """
    # 到期清單是在另一個 session 一次查好的，逐台處理之間（每台都等
    # PVE 任務）使用者可能已延長或清掉排程、機器也可能已進回收桶
    # （get_resource_by_vmid 預設讀不到回收桶裡的列）。取得租約後重讀
    # 現值：列不存在、已清除或已改期（不論早或晚）都略過這台，下一輪
    # 若仍到期會用新值重新處理；不能用清單裡的舊值送出關機。
    fresh = resource_repo.get_resource_by_vmid(
        session=lease_session, vmid=resource.vmid
    )
    if fresh is None or fresh.auto_stop_at != resource.auto_stop_at:
        _shutdown_requested_at.pop(_stop_key(resource), None)
        logger.info(
            "Auto-stop: vmid=%s schedule changed before stopping "
            "(expected auto_stop_at=%s, current=%s); skipping",
            resource.vmid,
            resource.auto_stop_at,
            fresh.auto_stop_at if fresh is not None else None,
        )
        return
    resource = fresh
    # 未結案的挖礦事件（detected／suspended）：機器可能被暫停，PVE 仍
    # 回報 running；送 shutdown 沒反應、升級成 stop 會毀掉待審的記憶體
    # 狀態。與 TTL／閒置偵測一致，事件結案後排程自然恢復。
    if mining_repo.has_open_incident(session=lease_session, vmid=resource.vmid):
        logger.info(
            "Auto-stop: vmid=%s has an open mining incident; skipping",
            resource.vmid,
        )
        return
    info = _resource_info(vmid=resource.vmid)
    if info is None:
        # Already gone from Proxmox — clear the schedule so we don't loop.
        _clear_auto_stop(resource)
        return
    node = info["node"]
    rtype = info["type"]
    if info.get("status") != "running":
        # Already off — clear the schedule. 關機逾時時 control() 還沒
        # 執行到 sync_onboot 就拋 TimeoutError，onboot 可能還停在 1：
        # 機器已停下來時先把 onboot 寫成 0，再清排程。寫不進去要記
        # ERROR，不可默默略過。
        operation_lease_service.ensure_current_owner(lease_session, resource.vmid)
        if proxmox_service.sync_onboot(node, resource.vmid, rtype, "stop") is False:
            logger.error(
                "Auto-stop: onboot=0 not written for stopped vmid=%s; "
                "the host may power it back on at boot",
                resource.vmid,
            )
        _clear_auto_stop(resource)
        return

    key = _stop_key(resource)
    requested_at = _shutdown_requested_at.get(key)
    now = time.monotonic()
    if requested_at is not None:
        elapsed = now - requested_at
        if _restarted_since_shutdown(info, elapsed=elapsed):
            logger.info(
                "Auto-stop: vmid=%s restarted after shutdown; clearing schedule",
                resource.vmid,
            )
            _clear_auto_stop(resource)
            return
        if elapsed < FORCE_STOP_AFTER_SECONDS:
            return  # 已送出關機，等 guest 自己關
        logger.warning(
            "Auto-stop: vmid=%s ignored shutdown for %ss; forcing stop",
            resource.vmid, FORCE_STOP_AFTER_SECONDS,
        )
        operation_lease_service.ensure_current_owner(lease_session, resource.vmid)
        try:
            _control_bounded(node, resource.vmid, rtype, "stop")
        except TimeoutError:
            # 強制斷電已送出、任務在 PVE 端照跑：留著原本的送出時間，
            # 下一輪仍在跑就再送一次。
            logger.warning(
                "Auto-stop force stop for vmid=%s still running after %ss; "
                "will retry next tick",
                resource.vmid, SCHEDULED_POWER_WAIT_SECONDS,
            )
        return
    try:
        operation_lease_service.ensure_current_owner(lease_session, resource.vmid)
        _control_bounded(node, resource.vmid, rtype, "shutdown")
        logger.info("Auto-stop graceful shutdown: vmid=%s", resource.vmid)
    except TimeoutError:
        # 等不及任務結束不代表沒送出：登記送出時間，之後的 tick 用狀態
        # 追蹤，滿 FORCE_STOP_AFTER_SECONDS 還在跑才升級成強制斷電。
        logger.warning(
            "Auto-stop graceful shutdown for vmid=%s still running after %ss; "
            "tracking it",
            resource.vmid, SCHEDULED_POWER_WAIT_SECONDS,
        )
        _shutdown_requested_at[key] = now
        return
    except PveTaskFailedError:
        # 關機任務已送出、只是 guest 還沒在 PVE 自己的逾時內關完：
        # 登記送出時間，之後的 tick 依 FORCE_STOP_AFTER_SECONDS 寬限期
        # 升級，不能在同一輪立刻強制斷電。
        logger.warning(
            "Auto-stop graceful shutdown task for vmid=%s failed before "
            "the guest finished; tracking it for %ss",
            resource.vmid, FORCE_STOP_AFTER_SECONDS,
        )
        _shutdown_requested_at[key] = now
        return
    except Exception:
        logger.exception(
            "Graceful shutdown failed; forcing stop for vmid=%s", resource.vmid
        )
        try:
            operation_lease_service.ensure_current_owner(lease_session, resource.vmid)
            _control_bounded(node, resource.vmid, rtype, "stop")
        except TimeoutError:
            logger.warning(
                "Auto-stop force stop for vmid=%s still running after %ss; "
                "will retry next tick",
                resource.vmid, SCHEDULED_POWER_WAIT_SECONDS,
            )
            return
        except Exception:
            logger.exception("Hard stop also failed for vmid=%s", resource.vmid)
            return
    _shutdown_requested_at[key] = now


def _resource_info(*, vmid: int) -> dict | None:
    """Locate the resource on Proxmox to discover its node & type.

    只有確定機器不在（NotFoundError）才回 None；PVE 連線暫時有問題時
    讓例外往外丟，保留排程等下一輪，不能把它當成「機器不在」清掉排程。
    """
    try:
        info = scheduling_support.find_resource_strict(vmid)
    except NotFoundError:
        return None
    return info if info else None


def _chunk(items: list, size: int) -> list[list]:
    if size <= 0:
        return [items]
    return [items[i : i + size] for i in range(0, len(items), size)]


__all__ = [
    "process_auto_stops",
    "process_recurrence_windows",
    "process_scheduled_boot",
]
