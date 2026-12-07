from __future__ import annotations

import logging
from bisect import bisect_left
from collections import Counter
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlmodel import Session, select

from app.core.authorizers import require_vm_request_access
from app.core.i18n import t
from app.core.permissions import is_admin
from app.domain.placement import advisor as placement_advisor
from app.domain.placement.schemas import NodeCapacity, PlacementRequest, ResourceType
from app.domain.placement.storage import (
    reserve_storage_pool,
    select_best_storage_for_request,
)
from app.domain.placement.window import occupancy_window, open_ended_window_end
from app.exceptions import BadRequestError, NotFoundError
from app.models import UserRole, VMRequest, VMRequestStatus
from app.repositories import vm_request as vm_request_repo
from app.schemas.vm_request import (
    VMRequestAvailabilityDay,
    VMRequestAvailabilityNodeSnapshot,
    VMRequestAvailabilityRequest,
    VMRequestAvailabilityResponse,
    VMRequestAvailabilitySlot,
    VMRequestAvailabilityStackItem,
    VMRequestAvailabilitySummary,
    VMRequestWindowAvailabilityRequest,
    VMRequestWindowAvailabilityResponse,
)
from app.services.vm import (
    pending_capacity,
    placement_support,
    vm_request_placement_service,
)
from app.utils.timeutil import normalize_datetime

logger = logging.getLogger(__name__)

GIB = 1024**3

# 申請時段長度上限：與 vm_request_service._approve_and_place 對「無結束時間」
# 申請所用的 3650 天鎖定範圍一致，比這更長的時段沒有實際用途。
MAX_REQUEST_WINDOW_DAYS = 3650
# 開始時間最多可早於現在多久（容許表單停留與時鐘誤差）
_MAX_START_IN_PAST = timedelta(days=1)

_ROLE_LABELS: dict[UserRole, str] = {
    UserRole.student: "學生",
    UserRole.teacher: "教師",
    UserRole.admin: "管理者",
}

_STATUS_PRIORITY: dict[str, int] = {
    "available": 0,
    "limited": 1,
    "unavailable": 2,
    "policy_blocked": 3,
}


def assess_request(
    *,
    session: Session,
    current_user,
    request_in: VMRequestAvailabilityRequest,
) -> VMRequestAvailabilityResponse:
    # policy_role 只給管理員預覽其他身分的政策；一般使用者帶了也照自己的身分算，
    # 否則學生能用管理員政策看可用時段
    role = cast(UserRole, current_user.role)
    if request_in.policy_role is not None and is_admin(current_user):
        role = request_in.policy_role
    return _build_availability_response(
        session=session,
        source_request=request_in,
        role=role,
        stack_label=(
            f"Requested {'VM' if request_in.resource_type == 'vm' else 'LXC'}"
        ),
    )


def assess_existing_request(
    *,
    session: Session,
    request_id,
    current_user,
    days: int,
    timezone: str,
) -> VMRequestAvailabilityResponse:
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request_id,
    )
    if not db_request:
        raise NotFoundError(t("availability.request_not_found"))

    require_vm_request_access(current_user, db_request.user_id)

    request_owner = db_request.user
    role = request_owner.role if request_owner else UserRole.student
    request_in = VMRequestAvailabilityRequest(
        resource_type=cast(str, db_request.resource_type),
        cores=int(db_request.cores or 1),
        memory=int(db_request.memory or 512),
        disk_size=int(db_request.disk_size or 0) or None,
        rootfs_size=int(db_request.rootfs_size or 0) or None,
        instance_count=1,
        gpu_required=1 if db_request.gpu_mapping_id else 0,
        gpu_mapping_id=db_request.gpu_mapping_id,
        ostemplate=getattr(db_request, "ostemplate", None),
        template_id=getattr(db_request, "template_id", None),
        days=days,
        timezone=timezone,
        policy_role=role,
    )
    return _build_availability_response(
        session=session,
        source_request=request_in,
        role=role,
        stack_label=db_request.hostname or f"request-{db_request.id}",
    )


def ensure_window_bounds(*, start_at: datetime, end_at: datetime | None) -> None:
    """擋掉不合理的申請時段（在任何容量計算之前呼叫）。

    時段長度與開始時間都由使用者輸入，沒有上下限時，一個跨數千年的時段
    就能讓逐小時的容量檢查把單一 worker 卡死。傳入值須為 aware datetime。
    ``end_at`` 為 None 表示沒有結束時間（無期限），只檢查開始時間。
    """
    if end_at is not None and end_at - start_at > timedelta(
        days=MAX_REQUEST_WINDOW_DAYS
    ):
        raise BadRequestError(
            t("availability.window_too_long", days=MAX_REQUEST_WINDOW_DAYS)
        )
    if start_at < datetime.now(UTC) - _MAX_START_IN_PAST:
        raise BadRequestError(t("availability.start_too_far_in_past"))


def validate_request_window(
    *,
    session: Session,
    current_user,
    request_in,
    allow_open_ended: bool = False,
) -> None:
    """``allow_open_ended``：接受沒有結束時間的申請（無期限）。

    這種申請從開始時間起一直佔著容量，要在開始那一刻與之後每筆預約開始時都
    放得下才算可行。
    """
    start_at = normalize_datetime(getattr(request_in, "start_at", None))
    end_at = normalize_datetime(getattr(request_in, "end_at", None))
    if not start_at or (end_at is None and not allow_open_ended):
        raise BadRequestError(t("availability.window_required"))
    if end_at is not None and end_at <= start_at:
        raise BadRequestError(t("availability.end_before_start"))
    ensure_window_bounds(start_at=start_at, end_at=end_at)
    if end_at is None:
        end_at = open_ended_window_end(start_at)

    ostemplate, template_vmid = _template_constraints(
        resource_type=cast(str, request_in.resource_type),
        ostemplate=getattr(request_in, "ostemplate", None),
        template_id=getattr(request_in, "template_id", None),
    )
    placement_request = PlacementRequest(
        resource_type=cast(str, request_in.resource_type),
        cpu_cores=int(getattr(request_in, "cores", 1) or 1),
        memory_mb=int(getattr(request_in, "memory", 512) or 512),
        disk_gb=placement_support.request_disk_gb(
            resource_type=cast(str, request_in.resource_type),
            disk_size=getattr(request_in, "disk_size", None),
            rootfs_size=getattr(request_in, "rootfs_size", None),
        ),
        instance_count=1,
        gpu_required=1 if bool(getattr(request_in, "gpu_mapping_id", None)) else 0,
        gpu_mapping_id=getattr(request_in, "gpu_mapping_id", None),
        ostemplate=ostemplate,
        template_vmid=template_vmid,
    )
    selection = vm_request_placement_service.select_reserved_target_node_for_request(
        session=session,
        request=placement_request,
        start_at=start_at,
        end_at=end_at,
    )
    if not selection.node or not selection.plan.feasible:
        # plan.summary 是 placement advisor 的英文診斷字串，只留在日誌；
        # 給使用者的訊息一律走 i18n
        logger.debug(
            "Request window infeasible: %s", selection.plan.summary
        )
        raise BadRequestError(t("availability.no_node_for_window"))


def assess_request_window(
    *,
    session: Session,
    current_user,
    request_in: VMRequestWindowAvailabilityRequest,
) -> VMRequestWindowAvailabilityResponse:
    start_at = normalize_datetime(request_in.start_at)
    end_at = normalize_datetime(request_in.end_at)
    # 沒帶結束時間＝無期限：從開始時間起一直佔著容量
    open_ended = request_in.end_at is None
    if not start_at or (end_at is None and not open_ended):
        raise BadRequestError(t("availability.window_required_short"))
    if end_at is not None and end_at <= start_at:
        raise BadRequestError(t("availability.end_before_start"))
    ensure_window_bounds(start_at=start_at, end_at=end_at)
    window_end = end_at or open_ended_window_end(start_at)

    # 無期限沒有長度可言，時數與天數回 0，由 open_ended 交代
    duration_seconds = (
        max((end_at - start_at).total_seconds(), 0) if end_at is not None else 0
    )
    duration_hours = int(duration_seconds // 3600)
    if duration_seconds % 3600:
        duration_hours += 1
    duration_days = round(duration_seconds / 86400, 2)

    ostemplate, template_vmid = _template_constraints(
        resource_type=cast(str, request_in.resource_type),
        ostemplate=request_in.ostemplate,
        template_id=request_in.template_id,
    )
    placement_request = PlacementRequest(
        resource_type=cast(str, request_in.resource_type),
        cpu_cores=int(request_in.cores or 1),
        memory_mb=int(request_in.memory or 512),
        disk_gb=placement_support.request_disk_gb(
            resource_type=cast(str, request_in.resource_type),
            disk_size=request_in.disk_size,
            rootfs_size=request_in.rootfs_size,
        ),
        instance_count=1,
        gpu_required=max(
            int(request_in.gpu_required or 0),
            1 if request_in.gpu_mapping_id else 0,
        ),
        gpu_mapping_id=request_in.gpu_mapping_id,
        ostemplate=ostemplate,
        template_vmid=template_vmid,
    )
    selection = vm_request_placement_service.select_reserved_target_node_for_request(
        session=session,
        request=placement_request,
        start_at=start_at,
        end_at=window_end,
    )
    feasible = bool(selection.node and selection.plan.feasible)
    warnings = list(selection.plan.warnings or [])

    if request_in.mode == "quick_template":
        available_summary = t("availability.window_quick_available")
        unavailable_summary = t("availability.window_quick_unavailable")
    else:
        available_summary = t("availability.window_scheduled_available")
        unavailable_summary = t("availability.window_scheduled_unavailable")

    status: Literal["available", "limited", "unavailable"]
    if feasible:
        status = "limited" if open_ended or duration_days >= 30 else "available"
        if status == "limited":
            warnings.append(t("availability.window_long_warning"))
    else:
        status = "unavailable"

    summary = available_summary if feasible else unavailable_summary
    return VMRequestWindowAvailabilityResponse(
        status=status,
        feasible=feasible,
        start_at=start_at,
        end_at=end_at,
        open_ended=open_ended,
        duration_hours=duration_hours,
        duration_days=duration_days,
        summary=summary,
        # plan.summary 是 placement advisor 的英文診斷字串，不直接給使用者看
        reason=summary,
        selected_node=selection.node,
        placement_strategy=selection.strategy,
        checked_checkpoint_count=max(duration_hours, 1),
        warnings=warnings[:5],
    )


def _build_availability_response(
    *,
    session: Session,
    source_request: VMRequestAvailabilityRequest,
    role: UserRole,
    stack_label: str,
) -> VMRequestAvailabilityResponse:
    tz = _resolve_timezone(source_request.timezone)
    days = max(1, min(int(source_request.days), 90))

    placement_request = _to_placement_request(source_request)
    baseline_nodes, baseline_resources = placement_support.load_cluster_state()
    cpu_overcommit_ratio, disk_overcommit_ratio = (
        vm_request_placement_service.get_overcommit_ratios(session)
    )
    baseline_capacities = placement_support.build_live_node_capacities(
        nodes=baseline_nodes,
        resources=baseline_resources,
        cpu_overcommit_ratio=cpu_overcommit_ratio,
        disk_overcommit_ratio=disk_overcommit_ratio,
        memory_overcommit_ratio=(
            vm_request_placement_service.get_memory_overcommit_ratio(session)
        ),
    )
    # 與核准選點一致：班級已預留未建、已核准未套用的規格調整也要扣，否則
    # 格子顯示有空、送出卻被擋
    pending_capacity.subtract_from_capacities(
        baseline_capacities,
        pending_capacity.request_external_load(session, active_at=datetime.now(UTC)),
    )
    resource_stack_by_node = _build_resource_stack_by_node(baseline_resources)
    hourly_demand = _load_hourly_demand_profile(session=session, timezone=tz)
    pending_pressure = _pending_pressure_ratio(
        session=session,
        baseline_capacities=baseline_capacities,
    )
    effective_resource_type, resource_type_reason = placement_advisor.decide_resource_type(
        placement_request
    )
    placement_strategy = vm_request_placement_service.get_placement_strategy(session)
    node_priorities = vm_request_placement_service.get_node_priorities(session)
    allowed_gpu_nodes = placement_support.allowed_gpu_nodes_for_request(placement_request)
    allowed_affinity_nodes = placement_support.allowed_affinity_nodes_for_request(
        session=session, request=placement_request
    )

    now_local = datetime.now(tz)
    start_anchor = now_local.replace(minute=0, second=0, microsecond=0)
    if now_local.minute or now_local.second or now_local.microsecond:
        start_anchor += timedelta(hours=1)
    day_anchor = datetime.combine(now_local.date(), time.min, tzinfo=tz)

    reserved_requests = vm_request_repo.get_approved_vm_requests_overlapping_window(
        session=session,
        window_start=start_anchor,
        window_end=start_anchor + timedelta(days=days),
    )
    slot_starts = _availability_slot_starts(
        day_anchor=day_anchor,
        days=days,
        start_anchor=start_anchor,
    )
    reserved_capacities_by_slot = _build_reserved_capacity_timeline(
        baseline_capacities=baseline_capacities,
        reserved_requests=reserved_requests,
        slot_starts=slot_starts,
    )
    lite_storage_pools_by_node = None
    lite_has_managed_storage = False
    lite_tuning = None
    if not source_request.detail:
        lite_storage_pools_by_node, lite_has_managed_storage = (
            vm_request_placement_service._build_storage_pool_state(
                session=session,
                node_names=[item.node for item in baseline_capacities],
            )
        )
        lite_tuning = vm_request_placement_service.get_placement_tuning(
            session=session
        )

    # lite 模式的配置結果快取：key = (預約狀態, 該小時需求係數)。
    # reserved_capacities_by_slot 全程持有那些 list，id() 在本函式內不會被重用
    lite_fit_cache: dict[tuple[object, float], list[str]] = {}
    reserved_key_by_id: dict[int, tuple[object, ...]] = {}

    def reserved_state_key(nodes: list[NodeCapacity]) -> tuple[object, ...]:
        key = reserved_key_by_id.get(id(nodes))
        if key is None:
            key = _capacity_state_key(nodes)
            reserved_key_by_id[id(nodes)] = key
        return key

    slots: list[VMRequestAvailabilitySlot] = []
    per_day: dict[date, list[VMRequestAvailabilitySlot]] = {}

    for day_offset in range(days):
        day_start = day_anchor + timedelta(days=day_offset)
        for hour in range(24):
            slot_start = day_start + timedelta(hours=hour)
            slot_end = slot_start + timedelta(hours=1)
            slot_date = slot_start.date()
            demand_ratio = hourly_demand.get(hour, 0.0)

            # 申請時段目前全天開放（不再依角色限制時段），每個小時都在政策內
            if slot_start < start_anchor:
                slot = VMRequestAvailabilitySlot(
                    start_at=slot_start,
                    end_at=slot_end,
                    date=slot_date,
                    hour=hour,
                    within_policy=True,
                    feasible=False,
                    status="unavailable",
                    label="已結束",
                    summary="此時段已過，請選擇目前時間之後的時段。",
                    reasons=["此時段已過，請選擇目前時間之後的時段。"],
                    recommended_nodes=[],
                    placement_strategy=placement_strategy,
                    node_snapshots=(
                        _build_slot_node_snapshots(
                            adjusted_nodes=baseline_capacities,
                            plan=None,
                            node_priorities=node_priorities,
                            resource_stack_by_node=resource_stack_by_node,
                            stack_label=stack_label,
                        )
                        if source_request.detail
                        else []
                    ),
                )
            else:
                reserved_adjusted_nodes = reserved_capacities_by_slot.get(slot_start)
                # lite 模式：容量狀態（預約狀態 × 該小時需求係數）相同的時段直接沿用配置結果，
                # 90 天 × 24 小時通常只剩幾十種組合需要真的跑 fit
                lite_key: tuple[object, float] | None = None
                if reserved_adjusted_nodes is None:
                    reserved_adjusted_nodes = [
                        item.model_copy(deep=True) for item in baseline_capacities
                    ]
                elif not source_request.detail:
                    lite_key = (reserved_state_key(reserved_adjusted_nodes), demand_ratio)
                lite_hit = lite_key is not None and lite_key in lite_fit_cache
                adjusted_nodes = (
                    []
                    if lite_hit
                    else _adjust_node_capacities_for_slot(
                        baseline_capacities=reserved_adjusted_nodes,
                        demand_ratio=demand_ratio,
                        pending_pressure=pending_pressure,
                    )
                )
                if source_request.detail:
                    plan = vm_request_placement_service.build_plan(
                        session=session,
                        request=placement_request,
                        node_capacities=adjusted_nodes,
                        effective_resource_type=effective_resource_type,
                        resource_type_reason=resource_type_reason,
                        placement_strategy=placement_strategy,
                        node_priorities=node_priorities,
                    )
                    slot = _slot_from_plan(
                        plan=plan,
                        slot_start=slot_start,
                        slot_end=slot_end,
                        within_policy=True,
                        demand_ratio=demand_ratio,
                        pending_pressure=pending_pressure,
                        adjusted_nodes=adjusted_nodes,
                        node_priorities=node_priorities,
                        resource_stack_by_node=resource_stack_by_node,
                        stack_label=stack_label,
                        placement_strategy=placement_strategy,
                    )
                else:
                    slot = _lite_slot_from_capacities(
                        request=placement_request,
                        effective_resource_type=effective_resource_type,
                        adjusted_nodes=adjusted_nodes,
                        storage_pools_by_node=lite_storage_pools_by_node or {},
                        has_managed_storage=lite_has_managed_storage,
                        disk_overcommit_ratio=disk_overcommit_ratio,
                        tuning=lite_tuning,
                        allowed_gpu_nodes=allowed_gpu_nodes,
                        allowed_affinity_nodes=allowed_affinity_nodes,
                        slot_start=slot_start,
                        slot_end=slot_end,
                        demand_ratio=demand_ratio,
                        pending_pressure=pending_pressure,
                        placement_strategy=placement_strategy,
                        fit_cache=lite_fit_cache,
                        fit_key=lite_key,
                    )

            slots.append(slot)
            per_day.setdefault(slot_date, []).append(slot)

    days_summary = [_summarize_day(day, day_slots) for day, day_slots in per_day.items()]
    recommended_slots = _pick_recommended_slots(slots)
    feasible_slot_count = sum(1 for slot in slots if slot.status in {"available", "limited"})
    summary = VMRequestAvailabilitySummary(
        timezone=str(tz.key),
        role=str(role.value),
        role_label=_ROLE_LABELS.get(role, str(role.value)),
        policy_window="全天",
        checked_days=days,
        feasible_slot_count=feasible_slot_count,
        recommended_slot_count=len(recommended_slots),
        current_status=(
            "目前規格可安排時段"
            if feasible_slot_count > 0
            else "目前沒有符合容量條件的時段"
        ),
    )

    return VMRequestAvailabilityResponse(
        summary=summary,
        recommended_slots=recommended_slots,
        days=days_summary,
    )


def _availability_slot_starts(
    *,
    day_anchor: datetime,
    days: int,
    start_anchor: datetime,
) -> list[datetime]:
    slot_starts: list[datetime] = []
    for day_offset in range(days):
        day_start = day_anchor + timedelta(days=day_offset)
        for hour in range(24):
            slot_start = day_start + timedelta(hours=hour)
            if slot_start < start_anchor:
                continue
            slot_starts.append(slot_start)
    return slot_starts


def _add_reservation_event(
    events: dict[int, list[tuple[str, float, int, int, int, int]]],
    *,
    index: int,
    node: str,
    cpu_cores: float,
    memory_bytes: int,
    disk_bytes: int,
    gpu_slots: int,
    sign: int,
) -> None:
    events.setdefault(index, []).append(
        (
            node,
            cpu_cores * sign,
            memory_bytes * sign,
            disk_bytes * sign,
            gpu_slots * sign,
            sign,
        )
    )


def _build_reserved_capacity_timeline(
    *,
    baseline_capacities: list[NodeCapacity],
    reserved_requests: list[VMRequest],
    slot_starts: list[datetime],
) -> dict[datetime, list[NodeCapacity]]:
    if not slot_starts:
        return {}

    events: dict[int, list[tuple[str, float, int, int, int, int]]] = {}
    for reserved in reserved_requests:
        # 與 placement_support.apply_reserved_requests_to_capacities 同規則：
        # 已建出機器的申請，佔用已含在 PVE 即時用量（baseline）裡，不再重複扣
        if reserved.vmid is not None:
            continue
        # 沒有結束時間（無期限）的預約從開始時間起一直佔著，迄點遠在月曆之後，
        # 所以只會在開始那格扣、不會在月曆內還回來（同上，送出時的容量檢查也這樣算）
        reserved_start, reserved_end = occupancy_window(
            reserved.start_at, reserved.end_at
        )
        assigned_node = str(reserved.assigned_node or "")
        if not reserved_start or not reserved_end or not assigned_node:
            continue

        start_index = bisect_left(slot_starts, reserved_start)
        end_index = bisect_left(slot_starts, reserved_end)
        if start_index >= len(slot_starts) or start_index >= end_index:
            continue

        cpu_cores, memory_bytes, disk_bytes = placement_support.request_capacity_tuple(
            reserved
        )
        gpu_slots = placement_support.request_gpu_slots(reserved)
        _add_reservation_event(
            events,
            index=start_index,
            node=assigned_node,
            cpu_cores=cpu_cores,
            memory_bytes=memory_bytes,
            disk_bytes=disk_bytes,
            gpu_slots=gpu_slots,
            sign=1,
        )
        if end_index < len(slot_starts):
            _add_reservation_event(
                events,
                index=end_index,
                node=assigned_node,
                cpu_cores=cpu_cores,
                memory_bytes=memory_bytes,
                disk_bytes=disk_bytes,
                gpu_slots=gpu_slots,
                sign=-1,
            )

    active_by_node: dict[str, list[float | int]] = {}
    capacities_by_slot: dict[datetime, list[NodeCapacity]] = {}
    # 預約狀態沒變的連續時段共用同一份容量清單（下游只讀，要改都會先 copy），
    # 否則 90 天 × 24 小時每一格都 deep copy 全部節點，是月曆卡住的主因之一
    current: list[NodeCapacity] | None = None
    for index, slot_start in enumerate(slot_starts):
        slot_events = events.get(index, [])
        for (
            event_node,
            cpu_delta,
            memory_delta,
            disk_delta,
            gpu_delta,
            count_delta,
        ) in slot_events:
            active = active_by_node.setdefault(event_node, [0.0, 0, 0, 0, 0])
            active[0] = float(active[0]) + cpu_delta
            active[1] = int(active[1]) + memory_delta
            active[2] = int(active[2]) + disk_delta
            active[3] = int(active[3]) + gpu_delta
            active[4] = int(active[4]) + count_delta
            if (
                abs(float(active[0])) < 1e-9
                and int(active[1]) == 0
                and int(active[2]) == 0
                and int(active[3]) == 0
                and int(active[4]) == 0
            ):
                active_by_node.pop(event_node, None)

        if current is not None and not slot_events:
            capacities_by_slot[slot_start] = current
            continue

        adjusted = [item.model_copy(deep=True) for item in baseline_capacities]
        by_node = {item.node: item for item in adjusted}
        for node_name, (
            cpu_cores,
            memory_bytes,
            disk_bytes,
            active_gpu_slots,
            _count,
        ) in active_by_node.items():
            node = by_node.get(node_name)
            if not node:
                continue
            node.allocatable_cpu_cores = max(
                round(node.allocatable_cpu_cores - float(cpu_cores), 2),
                0.0,
            )
            node.allocatable_memory_bytes = max(
                node.allocatable_memory_bytes - int(memory_bytes),
                0,
            )
            node.allocatable_disk_bytes = max(
                node.allocatable_disk_bytes - int(disk_bytes),
                0,
            )
            node.allocatable_gpu_slots = max(
                int(node.allocatable_gpu_slots) - int(active_gpu_slots),
                0,
            )
            node.candidate = (
                node.status == "online"
                and node.allocatable_cpu_cores > 0
                and node.allocatable_memory_bytes > 0
                and node.allocatable_disk_bytes > 0
            )
        current = adjusted
        capacities_by_slot[slot_start] = adjusted

    return capacities_by_slot


def _capacity_state_key(nodes: list[NodeCapacity]) -> tuple[tuple[object, ...], ...]:
    """把節點容量清單壓成可雜湊 key，讓容量狀態相同的時段共用配置結果。"""
    return tuple(tuple(node.model_dump().values()) for node in nodes)


def _lite_candidate_key(
    node: NodeCapacity,
    *,
    required_cpu: float,
    required_memory: int,
    required_disk: int,
) -> tuple[float, float, str]:
    remaining_cpu = max(node.allocatable_cpu_cores - required_cpu, 0.0)
    remaining_memory = max(node.allocatable_memory_bytes - required_memory, 0)
    remaining_disk = max(node.allocatable_disk_bytes - required_disk, 0)
    return (
        _dominant_share(
            total_cpu=float(node.total_cpu_cores),
            remaining_cpu=remaining_cpu,
            total_memory=int(node.total_memory_bytes),
            remaining_memory=int(remaining_memory),
            total_disk=int(node.total_disk_bytes),
            remaining_disk=int(remaining_disk),
        ),
        _average_share(
            total_cpu=float(node.total_cpu_cores),
            remaining_cpu=remaining_cpu,
            total_memory=int(node.total_memory_bytes),
            remaining_memory=int(remaining_memory),
            total_disk=int(node.total_disk_bytes),
            remaining_disk=int(remaining_disk),
        ),
        node.node,
    )


def _lightweight_fit_nodes(
    *,
    request: PlacementRequest,
    effective_resource_type: ResourceType,
    adjusted_nodes: list[NodeCapacity],
    storage_pools_by_node,
    has_managed_storage: bool,
    disk_overcommit_ratio: float,
    tuning,
    allowed_gpu_nodes: set[str] | None = None,
    allowed_affinity_nodes: set[str] | None = None,
) -> list[str]:
    required_cpu = placement_advisor.effective_cpu_cores(request, effective_resource_type)
    required_memory = placement_advisor.effective_memory_bytes(
        request,
        effective_resource_type,
    )
    required_disk = int(request.disk_gb * GIB)
    node_disk_bytes = placement_support.node_disk_bytes_for_capacity(
        disk_bytes=required_disk,
        has_managed_storage=has_managed_storage,
    )
    allowed_template_nodes = placement_support.allowed_template_nodes_for_request(
        request
    )
    working_nodes = [item.model_copy(deep=True) for item in adjusted_nodes]
    working_storage = deepcopy(storage_pools_by_node)
    placed_nodes: list[str] = []

    for _ in range(int(request.instance_count or 1)):
        candidates = []
        for node in working_nodes:
            if not placement_support.node_can_host_request(
                node,
                cores=required_cpu,
                memory_bytes=required_memory,
                disk_bytes=required_disk,
                gpu_required=request.gpu_required,
                has_managed_storage=has_managed_storage,
                allowed_gpu_nodes=allowed_gpu_nodes,
                allowed_nodes=allowed_template_nodes,
                allowed_affinity_nodes=allowed_affinity_nodes,
            ):
                continue

            storage_selection = None
            if has_managed_storage:
                if tuning is None:
                    continue
                storage_selection = select_best_storage_for_request(
                    storage_pools=working_storage.get(node.node, []),
                    resource_type=cast(ResourceType, request.resource_type),
                    disk_gb=int(request.disk_gb),
                    disk_overcommit_ratio=disk_overcommit_ratio,
                    tuning=tuning,
                )
                if storage_selection is None:
                    continue
            candidates.append((node, storage_selection))

        if not candidates:
            return placed_nodes

        chosen, chosen_storage = min(
            candidates,
            key=lambda candidate: _lite_candidate_key(
                candidate[0],
                required_cpu=required_cpu,
                required_memory=required_memory,
                required_disk=node_disk_bytes,
            ),
        )
        chosen.allocatable_cpu_cores = max(
            round(chosen.allocatable_cpu_cores - required_cpu, 2),
            0.0,
        )
        chosen.allocatable_memory_bytes = max(
            chosen.allocatable_memory_bytes - required_memory,
            0,
        )
        chosen.allocatable_disk_bytes = max(chosen.allocatable_disk_bytes - node_disk_bytes, 0)
        chosen.running_resources += 1
        chosen.allocatable_gpu_slots = max(
            int(chosen.allocatable_gpu_slots) - request.gpu_required, 0
        )
        chosen.candidate = placement_support.node_can_host_request(
            chosen,
            cores=required_cpu,
            memory_bytes=required_memory,
            disk_bytes=required_disk,
            gpu_required=request.gpu_required,
            has_managed_storage=has_managed_storage,
            allowed_gpu_nodes=allowed_gpu_nodes,
            allowed_nodes=allowed_template_nodes,
            allowed_affinity_nodes=allowed_affinity_nodes,
        )
        if chosen_storage is not None:
            reserve_storage_pool(
                selection=chosen_storage,
                disk_gb=int(request.disk_gb),
                disk_overcommit_ratio=disk_overcommit_ratio,
            )
        placed_nodes.append(chosen.node)

    return placed_nodes


def _lite_slot_from_capacities(
    *,
    request: PlacementRequest,
    effective_resource_type: ResourceType,
    adjusted_nodes: list[NodeCapacity],
    storage_pools_by_node,
    has_managed_storage: bool,
    disk_overcommit_ratio: float,
    tuning,
    allowed_gpu_nodes: set[str] | None = None,
    allowed_affinity_nodes: set[str] | None = None,
    slot_start: datetime,
    slot_end: datetime,
    demand_ratio: float,
    pending_pressure: float,
    placement_strategy: str,
    fit_cache: dict[tuple[object, float], list[str]] | None = None,
    fit_key: tuple[object, float] | None = None,
) -> VMRequestAvailabilitySlot:
    placed_nodes: list[str] | None = None
    if fit_cache is not None and fit_key is not None:
        placed_nodes = fit_cache.get(fit_key)
    if placed_nodes is None:
        placed_nodes = _lightweight_fit_nodes(
            request=request,
            effective_resource_type=effective_resource_type,
            adjusted_nodes=adjusted_nodes,
            storage_pools_by_node=storage_pools_by_node,
            has_managed_storage=has_managed_storage,
            disk_overcommit_ratio=disk_overcommit_ratio,
            tuning=tuning,
            allowed_gpu_nodes=allowed_gpu_nodes,
            allowed_affinity_nodes=allowed_affinity_nodes,
        )
        if fit_cache is not None and fit_key is not None:
            fit_cache[fit_key] = placed_nodes
    feasible = len(placed_nodes) >= int(request.instance_count or 1)
    partial = bool(placed_nodes)

    if feasible:
        status = (
            "limited"
            if demand_ratio >= 0.6 or pending_pressure >= 0.35
            else "available"
        )
        label = "Available" if status == "available" else "Limited"
        summary = "This time slot has enough capacity for the requested resources."
    elif partial:
        status = "limited"
        label = "Limited"
        summary = "Only part of the requested capacity appears available in this time slot."
    else:
        status = "unavailable"
        label = "Unavailable"
        summary = "No node appears to have enough available capacity in this time slot."

    reasons = [summary]
    if status == "limited":
        reasons.append(
            f"Demand pressure {demand_ratio:.2f}; pending pressure {pending_pressure:.2f}."
        )

    unique_nodes = list(dict.fromkeys(placed_nodes))
    return VMRequestAvailabilitySlot(
        start_at=slot_start,
        end_at=slot_end,
        date=slot_start.date(),
        hour=slot_start.hour,
        within_policy=True,
        feasible=feasible,
        status=status,
        label=label,
        summary=summary,
        reasons=reasons[:4],
        recommended_nodes=unique_nodes[:3],
        target_node=unique_nodes[0] if unique_nodes else None,
        placement_strategy=placement_strategy,
        node_snapshots=[],
    )


def _resolve_timezone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value or "Asia/Taipei")
    # ZoneInfo 對絕對路徑／"../" 等非正規 key 與非 TZif 檔丟 ValueError，
    # 某些平台對目錄名稱丟 PermissionError 等 OSError；一律當成無效時區
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise BadRequestError(t("availability.invalid_timezone")) from exc


def _template_constraints(
    *,
    resource_type: str,
    ostemplate: str | None,
    template_id: int | None,
) -> tuple[str | None, int | None]:
    """對齊 placement_support.to_placement_request 的模板約束規則。

    帶 template_id 時（VM 或 LXC 克隆路徑）以 template_vmid 表示節點由範本釘死，
    不帶 ostemplate 約束；只有 LXC 不帶 template_id 時才以 ostemplate 約束。
    """
    if template_id:
        return None, int(template_id)
    if resource_type == "lxc" and ostemplate:
        return str(ostemplate), None
    return None, None


def _to_placement_request(request_in: VMRequestAvailabilityRequest) -> PlacementRequest:
    ostemplate, template_vmid = _template_constraints(
        resource_type=cast(str, request_in.resource_type),
        ostemplate=request_in.ostemplate,
        template_id=request_in.template_id,
    )
    return PlacementRequest(
        resource_type=cast(str, request_in.resource_type),
        cpu_cores=int(request_in.cores),
        memory_mb=int(request_in.memory),
        disk_gb=placement_support.request_disk_gb(
            resource_type=cast(str, request_in.resource_type),
            disk_size=request_in.disk_size,
            rootfs_size=request_in.rootfs_size,
        ),
        instance_count=int(request_in.instance_count),
        gpu_required=max(
            int(request_in.gpu_required),
            1 if request_in.gpu_mapping_id else 0,
        ),
        gpu_mapping_id=request_in.gpu_mapping_id,
        ostemplate=ostemplate,
        template_vmid=template_vmid,
    )


def _load_hourly_demand_profile(*, session: Session, timezone: ZoneInfo) -> dict[int, float]:
    recent_window_start = datetime.now(UTC) - timedelta(days=30)
    rows = list(
        session.exec(
            select(VMRequest).where(VMRequest.created_at >= recent_window_start)  # type: ignore[operator]
        ).all()
    )
    counts = Counter()
    for row in rows:
        created_at = normalize_datetime(row.created_at)
        if created_at is None:
            continue
        counts[created_at.astimezone(timezone).hour] += 1

    peak = max(counts.values(), default=0)
    if peak <= 0:
        return dict.fromkeys(range(24), 0.0)
    return {
        hour: round(counts.get(hour, 0) / peak, 4)
        for hour in range(24)
    }


def _pending_pressure_ratio(
    *,
    session: Session,
    baseline_capacities,
) -> float:
    pending_requests = list(
        session.exec(
            select(VMRequest).where(VMRequest.status == VMRequestStatus.pending)
        ).all()
    )
    if not pending_requests or not baseline_capacities:
        return 0.0

    total_alloc_cpu = sum(max(item.allocatable_cpu_cores, 0.0) for item in baseline_capacities)
    total_alloc_mem = sum(max(item.allocatable_memory_bytes, 0) for item in baseline_capacities)
    total_alloc_disk = sum(max(item.allocatable_disk_bytes, 0) for item in baseline_capacities)

    requested_cpu = sum(max(float(item.cores or 0), 0.0) for item in pending_requests)
    requested_mem = sum(max(int(item.memory or 0), 0) * 1024 * 1024 for item in pending_requests)
    requested_disk = sum(
        max(int(item.disk_size or item.rootfs_size or 0), 0) * 1024**3
        for item in pending_requests
    )

    ratios = [
        (requested_cpu / total_alloc_cpu) if total_alloc_cpu > 0 else 0.0,
        (requested_mem / total_alloc_mem) if total_alloc_mem > 0 else 0.0,
        (requested_disk / total_alloc_disk) if total_alloc_disk > 0 else 0.0,
    ]
    return round(min(max(ratios, default=0.0), 1.0), 4)


def _adjust_node_capacities_for_slot(
    *,
    baseline_capacities,
    demand_ratio: float,
    pending_pressure: float,
):
    reserve_ratio = min(0.55, (demand_ratio * 0.28) + (pending_pressure * 0.22))
    adjusted = []
    for item in baseline_capacities:
        clone = item.model_copy(deep=True)
        cpu_scale = max(1.0 - reserve_ratio, 0.45)
        mem_scale = max(1.0 - reserve_ratio, 0.45)
        disk_scale = max(1.0 - (reserve_ratio * 0.7), 0.55)
        clone.allocatable_cpu_cores = round(clone.allocatable_cpu_cores * cpu_scale, 2)
        clone.allocatable_memory_bytes = int(clone.allocatable_memory_bytes * mem_scale)
        clone.allocatable_disk_bytes = int(clone.allocatable_disk_bytes * disk_scale)
        clone.candidate = (
            clone.candidate
            and clone.allocatable_cpu_cores > 0
            and clone.allocatable_memory_bytes > 0
            and clone.allocatable_disk_bytes > 0
        )
        adjusted.append(clone)
    return adjusted


def _slot_from_plan(
    *,
    plan,
    slot_start: datetime,
    slot_end: datetime,
    within_policy: bool,
    demand_ratio: float,
    pending_pressure: float,
    adjusted_nodes,
    node_priorities: dict[str, int],
    resource_stack_by_node: dict[str, Counter[str]],
    stack_label: str,
    placement_strategy: str,
) -> VMRequestAvailabilitySlot:
    reasons = list(plan.rationale or plan.warnings or [])
    recommended_nodes = [item.node for item in plan.placements]
    if plan.feasible:
        status = "limited" if demand_ratio >= 0.6 or pending_pressure >= 0.35 else "available"
        label = "可申請" if status == "available" else "可申請但熱門"
        summary = plan.summary
    elif plan.assigned_instances > 0:
        status = "limited"
        label = "部分可行"
        summary = plan.summary
    else:
        status = "unavailable"
        label = "容量不足"
        summary = plan.summary or "此時段沒有足夠容量。"

    if not reasons:
        reasons = [summary]

    if status == "limited":
        reasons = reasons + [
            f"熱門時段壓力係數 {demand_ratio:.2f}，待審核壓力 {pending_pressure:.2f}。",
        ]

    return VMRequestAvailabilitySlot(
        start_at=slot_start,
        end_at=slot_end,
        date=slot_start.date(),
        hour=slot_start.hour,
        within_policy=within_policy,
        feasible=plan.feasible,
        status=status,
        label=label,
        summary=summary,
        reasons=reasons[:4],
        recommended_nodes=recommended_nodes[:3],
        target_node=plan.recommended_node,
        placement_strategy=placement_strategy,
        node_snapshots=_build_slot_node_snapshots(
            adjusted_nodes=adjusted_nodes,
            plan=plan,
            node_priorities=node_priorities,
            resource_stack_by_node=resource_stack_by_node,
            stack_label=stack_label,
        ),
    )


def _build_resource_stack_by_node(resources) -> dict[str, Counter[str]]:
    stacks: dict[str, Counter[str]] = {}
    for resource in resources:
        node = getattr(resource, "node", None) or "unknown"
        name = getattr(resource, "name", None) or f"{resource.resource_type}-{resource.vmid}"
        counter = stacks.setdefault(node, Counter())
        counter[str(name)] += 1
    return stacks


def _build_slot_node_snapshots(
    *,
    adjusted_nodes,
    plan,
    node_priorities: dict[str, int],
    resource_stack_by_node: dict[str, Counter[str]],
    stack_label: str,
) -> list[VMRequestAvailabilityNodeSnapshot]:
    decisions_by_node = {
        item.node: item for item in (plan.placements if plan else [])
    }
    snapshots: list[VMRequestAvailabilityNodeSnapshot] = []

    for node in adjusted_nodes:
        decision = decisions_by_node.get(node.node)
        remaining_cpu = (
            float(decision.remaining_cpu_cores)
            if decision
            else float(node.allocatable_cpu_cores)
        )
        remaining_memory = (
            int(decision.remaining_memory_bytes)
            if decision
            else int(node.allocatable_memory_bytes)
        )
        remaining_disk = (
            int(decision.remaining_disk_bytes)
            if decision
            else int(node.allocatable_disk_bytes)
        )
        projected_running = int(node.running_resources) + int(
            decision.instance_count if decision else 0
        )
        base_stack = resource_stack_by_node.get(node.node, Counter()).copy()
        if decision and decision.instance_count > 0:
            base_stack[stack_label] += int(decision.instance_count)

        snapshots.append(
            VMRequestAvailabilityNodeSnapshot(
                node=node.node,
                status=node.status,
                candidate=bool(node.candidate),
                priority=int(node_priorities.get(node.node, 5)),
                is_target=bool(decision and decision.instance_count > 0),
                placement_count=int(decision.instance_count if decision else 0),
                running_resources=int(node.running_resources),
                projected_running_resources=projected_running,
                dominant_share=round(
                    _dominant_share(
                        total_cpu=float(node.total_cpu_cores),
                        remaining_cpu=remaining_cpu,
                        total_memory=int(node.total_memory_bytes),
                        remaining_memory=remaining_memory,
                        total_disk=int(node.total_disk_bytes),
                        remaining_disk=remaining_disk,
                    ),
                    4,
                ),
                average_share=round(
                    _average_share(
                        total_cpu=float(node.total_cpu_cores),
                        remaining_cpu=remaining_cpu,
                        total_memory=int(node.total_memory_bytes),
                        remaining_memory=remaining_memory,
                        total_disk=int(node.total_disk_bytes),
                        remaining_disk=remaining_disk,
                    ),
                    4,
                ),
                cpu_share=round(
                    _usage_share(
                        total=float(node.total_cpu_cores),
                        remaining=remaining_cpu,
                    ),
                    4,
                ),
                memory_share=round(
                    _usage_share(
                        total=float(node.total_memory_bytes),
                        remaining=float(remaining_memory),
                    ),
                    4,
                ),
                disk_share=round(
                    _usage_share(
                        total=float(node.total_disk_bytes),
                        remaining=float(remaining_disk),
                    ),
                    4,
                ),
                remaining_cpu_cores=round(remaining_cpu, 2),
                remaining_memory_gb=round(remaining_memory / GIB, 2),
                remaining_disk_gb=round(remaining_disk / GIB, 2),
                vm_stack=[
                    VMRequestAvailabilityStackItem(
                        name=name,
                        count=count,
                        pending=name == stack_label and bool(decision and decision.instance_count > 0),
                    )
                    for name, count in sorted(
                        base_stack.items(),
                        key=lambda item: (-item[1], item[0]),
                    )
                ],
            )
        )

    snapshots.sort(
        key=lambda item: (
            not item.is_target,
            item.priority,
            item.dominant_share,
            item.node,
        )
    )
    return snapshots


def _usage_share(*, total: float, remaining: float) -> float:
    if total <= 0:
        return 0.0
    used = max(total - max(remaining, 0.0), 0.0)
    return min(used / total, 1.0)


def _dominant_share(
    *,
    total_cpu: float,
    remaining_cpu: float,
    total_memory: int,
    remaining_memory: int,
    total_disk: int,
    remaining_disk: int,
) -> float:
    return max(
        _usage_share(total=total_cpu, remaining=remaining_cpu),
        _usage_share(total=float(total_memory), remaining=float(remaining_memory)),
        _usage_share(total=float(total_disk), remaining=float(remaining_disk)),
    )


def _average_share(
    *,
    total_cpu: float,
    remaining_cpu: float,
    total_memory: int,
    remaining_memory: int,
    total_disk: int,
    remaining_disk: int,
) -> float:
    values = [
        _usage_share(total=total_cpu, remaining=remaining_cpu),
        _usage_share(total=float(total_memory), remaining=float(remaining_memory)),
        _usage_share(total=float(total_disk), remaining=float(remaining_disk)),
    ]
    return sum(values) / len(values)


def _summarize_day(day: date, slots: list[VMRequestAvailabilitySlot]) -> VMRequestAvailabilityDay:
    available_hours = [item.hour for item in slots if item.status == "available"]
    limited_hours = [item.hour for item in slots if item.status == "limited"]
    blocked_hours = [item.hour for item in slots if item.status == "policy_blocked"]
    unavailable_hours = [item.hour for item in slots if item.status == "unavailable"]
    best_slots = _pick_recommended_slots(slots)[:3]
    return VMRequestAvailabilityDay(
        date=day,
        available_hours=available_hours,
        limited_hours=limited_hours,
        blocked_hours=blocked_hours,
        unavailable_hours=unavailable_hours,
        slots=slots,
        best_hours=[item.hour for item in best_slots],
    )


def _pick_recommended_slots(slots: list[VMRequestAvailabilitySlot]) -> list[VMRequestAvailabilitySlot]:
    candidates = [item for item in slots if item.status in {"available", "limited"}]
    return sorted(
        candidates,
        key=lambda item: (
            _STATUS_PRIORITY.get(item.status, 99),
            item.hour,
            item.start_at,
        ),
    )[:6]
