from __future__ import annotations

import logging
from bisect import bisect_left, bisect_right
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case
from sqlmodel import Session, col, func, select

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
from app.models import (
    ClassCapacityReservation,
    TeachingClass,
    UserRole,
    VMRequest,
    VMRequestStatus,
)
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
    # detail 會回傳各節點全部機器的名稱與剩餘容量，只給管理員看；
    # 非管理員一律降為 lite 模式，不論前端送什麼值
    if not is_admin(current_user):
        request_in = request_in.model_copy(update={"detail": False})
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
        gpu_mdev_profile=getattr(db_request, "gpu_mdev_profile", None),
        ostemplate=getattr(db_request, "ostemplate", None),
        template_id=getattr(db_request, "template_id", None),
        days=days,
        timezone=timezone,
        policy_role=role,
        # detail 只給管理員：既有申請的可用時段預設也是 lite 模式，
        # 否則任何有權看這張申請的人都能拿到全平台的節點快照
        detail=is_admin(current_user),
    )
    return _build_availability_response(
        session=session,
        source_request=request_in,
        role=role,
        stack_label=db_request.hostname or f"request-{db_request.id}",
        exclude_request_id=db_request.id,
        # 既有申請單的規格也顯式帶進選點（與上面請求物件的同名欄位同值）
        gpu_mdev_profile=getattr(db_request, "gpu_mdev_profile", None),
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
    now = datetime.now(UTC)
    if start_at < now - _MAX_START_IN_PAST:
        raise BadRequestError(t("availability.start_too_far_in_past"))
    if start_at > now + timedelta(days=MAX_REQUEST_WINDOW_DAYS):
        # 開始時間太晚時，無期限申請的迄點（start_at + 3650 天）會溢位成
        # OverflowError；上限和長度上限同一數字，比這更晚的開始沒有實際用途
        raise BadRequestError(
            t("availability.start_too_far_in_future", days=MAX_REQUEST_WINDOW_DAYS)
        )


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
        # 帶上 vGPU 規格與時段：選點要依規格篩節點、逐 mapping 算剩餘名額，
        # 只帶 mapping 會把已滿的卡與不支援規格的節點算成可行
        gpu_mdev_profile=getattr(request_in, "gpu_mdev_profile", None),
        window_start=start_at,
        window_end=end_at,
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
        # 帶上 vGPU 規格與時段：選點要依規格篩節點、逐 mapping 算剩餘名額
        gpu_mdev_profile=getattr(request_in, "gpu_mdev_profile", None),
        window_start=start_at,
        window_end=window_end,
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
    exclude_request_id=None,
    gpu_mdev_profile: str | None = None,
) -> VMRequestAvailabilityResponse:
    tz = _resolve_timezone(source_request.timezone)
    days = max(1, min(int(source_request.days), 90))

    placement_request = _to_placement_request(
        source_request, gpu_mdev_profile=gpu_mdev_profile
    )
    if source_request.detail:
        # detail 會回節點快照的機器名稱，只列平台 pool 內的機器；
        # pool 外的機器只佔容量，名稱不洩出去（見 _build_resource_stack_by_node）。
        baseline_nodes, baseline_resources, platform_keys = (
            placement_support.load_cluster_state_with_pool_keys()
        )
    else:
        baseline_nodes, baseline_resources = placement_support.load_cluster_state()
        platform_keys = None
    cpu_overcommit_ratio, disk_overcommit_ratio = (
        vm_request_placement_service.get_overcommit_ratios(session)
    )
    live_capacities = placement_support.build_live_node_capacities(
        nodes=baseline_nodes,
        resources=baseline_resources,
        cpu_overcommit_ratio=cpu_overcommit_ratio,
        disk_overcommit_ratio=disk_overcommit_ratio,
        memory_overcommit_ratio=(
            vm_request_placement_service.get_memory_overcommit_ratio(session)
        ),
    )
    now_utc = datetime.now(UTC)
    resource_stack_by_node = _build_resource_stack_by_node(
        baseline_resources, platform_keys=platform_keys
    )
    hourly_demand = _load_hourly_demand_profile(session=session, timezone=tz)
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
    if exclude_request_id is not None:
        # 查詢既有申請時，申請自己也在重疊名單裡：先濾掉，否則會先扣掉它
        # 自己的容量再判斷放不放得下，等於要求兩份（有 vmid 的申請 timeline
        # 本來就不扣，因為佔用已含在即時用量裡）
        reserved_requests = [
            item for item in reserved_requests if item.id != exclude_request_id
        ]
    slot_starts = _availability_slot_starts(
        day_anchor=day_anchor,
        days=days,
        start_anchor=start_anchor,
    )
    # 與核准選點一致：班級已預留未建、已核准未套用的規格調整也要扣，否則
    # 格子顯示有空、送出卻被擋。班級預留只佔到班級結束為止，所以以各班
    # 結束時間把月曆切成幾段，每段用段起點的 active_at 重新算帳本，再從
    # 未扣帳本的即時容量扣一次；不能扣完再加回，加回會越過被夾在 0 的
    # 扣減上限，也不會還回 guest 數量與儲存池的扣量。
    non_class_ledger = [
        *pending_capacity.approved_spec_change_machines(session),
        *pending_capacity.approved_gpu_change_machines(session),
    ]
    segments = _build_availability_segments(
        session=session,
        live_capacities=live_capacities,
        slot_starts=slot_starts,
        now_utc=now_utc,
        non_class_ledger=non_class_ledger,
    )
    # 已結束時段的快照用第一段的基準（該段 active_at 是第一個未來格子）
    baseline_capacities = segments[0].baseline_capacities
    pending_pressure = _pending_pressure_ratio(
        session=session,
        baseline_capacities=baseline_capacities,
    )
    reserved_capacities_by_slot: dict[datetime, list[NodeCapacity]] = {}
    for segment_index, segment in enumerate(segments):
        segment_end = (
            segments[segment_index + 1].start_index
            if segment_index + 1 < len(segments)
            else len(slot_starts)
        )
        segment_slot_starts = slot_starts[segment.start_index : segment_end]
        if segment_slot_starts:
            reserved_capacities_by_slot.update(
                _build_reserved_capacity_timeline(
                    baseline_capacities=segment.baseline_capacities,
                    reserved_requests=reserved_requests,
                    slot_starts=segment_slot_starts,
                )
            )
    segment_index_by_slot_start: dict[datetime, int] = {}
    for segment_index, segment in enumerate(segments):
        segment_end = (
            segments[segment_index + 1].start_index
            if segment_index + 1 < len(segments)
            else len(slot_starts)
        )
        for segment_slot_start in slot_starts[segment.start_index : segment_end]:
            segment_index_by_slot_start[segment_slot_start] = segment_index
    lite_tuning = None
    if not source_request.detail:
        # 與 detail 模式的 build_plan 一樣先把帳本待建機器的磁碟放進儲存池，
        # 否則月曆顯示有空、送出時儲存池已被班級預留／規格調整佔走。
        # 每段各載入一次：班級結束後該段的帳本已不含班級磁碟。
        for segment in segments:
            (
                segment.storage_pools_by_node,
                segment.has_managed_storage,
            ) = vm_request_placement_service._storage_pool_state_with_machines(
                session=session,
                node_names=[item.node for item in live_capacities],
                machines=segment.ledger_machines,
            )
        lite_tuning = vm_request_placement_service.get_placement_tuning(
            session=session
        )

    # lite 模式的配置結果快取：key = (段編號, 預約狀態, 該小時需求係數,
    # 儲存池狀態, 逐 mapping 剩餘名額)。儲存池要含該時段預留的磁碟扣量，
    # 否則 CPU 相同的時段會共用錯誤的結果；不同段的儲存池即使剩餘量相同，
    # 也不可共用。逐 mapping 名額不同時配置結果也不同（例如同一張卡在
    # 預約時段內滿了），不可共用。
    # reserved_capacities_by_slot 全程持有那些 list，id() 在本函式內不會被重用
    lite_fit_cache: dict[
        tuple[int, object, float, tuple[object, ...], object], list[str]
    ] = {}
    reserved_key_by_id: dict[int, tuple[object, ...]] = {}

    def reserved_state_key(nodes: list[NodeCapacity]) -> tuple[object, ...]:
        key = reserved_key_by_id.get(id(nodes))
        if key is None:
            key = _capacity_state_key(nodes)
            reserved_key_by_id[id(nodes)] = key
        return key

    # 逐 mapping 名額：有 mapping 的請求要和送單／核准選點一樣逐 mapping
    # 算剩餘名額，只看節點所有顯卡的總槽數時，同一張卡被已核准未建的
    # 申請佔滿仍會顯示可行。每格以「各檢查點生效的同 mapping 預留 id
    # 集合」當快取鍵：名額只取決於檢查點生效的預留集合，90 天 × 24 格
    # 不必各查一次 PVE。沒有 mapping 或不需要顯卡時回 None（只看總量）。
    gpu_free_cache: dict[tuple[tuple[str, ...], frozenset], dict[str, int] | None] = {}

    def gpu_free_by_node_for_slot(
        *, slot_start: datetime, slot_end: datetime, node_names: list[str]
    ) -> dict[str, int] | None:
        mapping_id = str(placement_request.gpu_mapping_id or "").strip()
        if not mapping_id or placement_request.gpu_required <= 0:
            return None
        checkpoints = placement_support.window_checkpoints(
            start_at=slot_start,
            end_at=slot_end,
            reserved_requests=reserved_requests,
            normalize_datetime_fn=normalize_datetime,
        )
        key = (
            tuple(node_names),
            frozenset(
                frozenset(
                    str(getattr(item, "id", ""))
                    for item in placement_support._gpu_reservations_at(
                        checkpoint,
                        mapping_id=mapping_id,
                        reserved_requests=reserved_requests,
                    )
                )
                for checkpoint in checkpoints
            ),
        )
        if key not in gpu_free_cache:
            gpu_free_cache[key] = placement_support.gpu_free_by_node_over_window(
                session=session,
                request=placement_request,
                node_names=node_names,
                reserved_requests=reserved_requests,
                start_at=slot_start,
                end_at=slot_end,
            )
        return gpu_free_cache[key]

    # 已核准未建預留的待建機器每筆只轉一次：月曆逐格要判斷重疊，若每格都
    # 把全部預約重轉一遍，格數乘預約數的轉換與儲存池深拷貝會讓 90 天月曆
    # 隨預約數線性變慢。先以整個月曆範圍轉出各筆的機器並記下起訖時間，
    # 之後每格只用起訖時間過濾，不再重轉。
    reserved_storage_entries: list[
        tuple[datetime | None, datetime | None, pending_capacity.PendingMachine]
    ] = []
    if slot_starts and reserved_requests:
        calendar_start = slot_starts[0]
        calendar_end = slot_starts[-1] + timedelta(hours=1)
        for reserved in reserved_requests:
            machines = (
                vm_request_placement_service._reserved_request_storage_machines(
                    [reserved],
                    at_time=calendar_start,
                    until=calendar_end,
                )
            )
            if not machines:
                continue
            start_at, end_at = placement_support.request_window(reserved)
            reserved_storage_entries.extend(
                (start_at, end_at, machine) for machine in machines
            )

    def overlapping_reserved_storage(
        slot_start: datetime, slot_end: datetime
    ) -> tuple[tuple[int, ...], tuple[pending_capacity.PendingMachine, ...]]:
        """與 [slot_start, slot_end) 重疊的預留機器，與逐格重轉時的條件相同。"""
        indices: list[int] = []
        machines: list[pending_capacity.PendingMachine] = []
        for index, (start_at, end_at, machine) in enumerate(
            reserved_storage_entries
        ):
            if start_at is None or start_at >= slot_end:
                continue
            if end_at is not None and end_at <= slot_start:
                continue
            indices.append(index)
            machines.append(machine)
        return tuple(indices), tuple(machines)

    # 預放後的儲存池與其快取鍵依（段編號, 重疊預約索引組）重用：同一組合
    # 的格子扣量相同，不必每格深拷貝基礎池再 preplace 一次。快取裡的池子
    # 之後只會被 _lightweight_fit_nodes 深拷貝使用，不會被就地修改。
    preplaced_storage_cache: dict[
        tuple[int, tuple[int, ...]], tuple[dict, tuple[object, ...]]
    ] = {}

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
                segment_index = segment_index_by_slot_start.get(slot_start, 0)
                segment = segments[segment_index]
                reserved_adjusted_nodes = reserved_capacities_by_slot.get(slot_start)
                gpu_free_by_node = gpu_free_by_node_for_slot(
                    slot_start=slot_start,
                    slot_end=slot_end,
                    node_names=[item.node for item in segment.baseline_capacities],
                )
                # lite 模式的儲存池：該段基礎池（帳本待建量）之外，該時段生效
                # 的已核准未建預留也要先扣磁碟，否則月曆顯示有空、送出時
                # 儲存池已被預留佔走。_lightweight_fit_nodes 會再複製一份，
                # 這裡先複製是為了不污染基礎池。
                segment_storage_pools = segment.storage_pools_by_node or {}
                slot_storage_pools_by_node = segment_storage_pools
                slot_storage_key: tuple[object, ...] | None = None
                if (
                    not source_request.detail
                    and segment.has_managed_storage
                    and lite_tuning is not None
                ):
                    overlap_indices, overlap_machines = (
                        overlapping_reserved_storage(slot_start, slot_end)
                    )
                    cache_key = (segment_index, overlap_indices)
                    cached = preplaced_storage_cache.get(cache_key)
                    if cached is None:
                        if overlap_machines:
                            slot_storage_pools_by_node = deepcopy(
                                segment_storage_pools
                            )
                            pending_capacity.preplace_storage(
                                slot_storage_pools_by_node,
                                overlap_machines,
                                disk_overcommit_ratio=disk_overcommit_ratio,
                                tuning=lite_tuning,
                            )
                        slot_storage_key = _storage_state_key(
                            slot_storage_pools_by_node
                        )
                        preplaced_storage_cache[cache_key] = (
                            slot_storage_pools_by_node,
                            slot_storage_key,
                        )
                    else:
                        slot_storage_pools_by_node, slot_storage_key = cached
                # lite 模式：容量狀態（段編號 × 預約狀態 × 該小時需求係數 ×
                # 儲存池狀態）相同的時段直接沿用配置結果，90 天 × 24 小時
                # 通常只剩幾十種組合需要真的跑 fit
                lite_key: (
                    tuple[int, object, float, tuple[object, ...], object] | None
                ) = None
                if reserved_adjusted_nodes is None:
                    reserved_adjusted_nodes = [
                        item.model_copy(deep=True)
                        for item in segment.baseline_capacities
                    ]
                elif not source_request.detail:
                    lite_key = (
                        segment_index,
                        reserved_state_key(reserved_adjusted_nodes),
                        demand_ratio,
                        slot_storage_key
                        if slot_storage_key is not None
                        else _storage_state_key(slot_storage_pools_by_node),
                        tuple(sorted(gpu_free_by_node.items()))
                        if gpu_free_by_node is not None
                        else None,
                    )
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
                    # 與 lite 模式一致：該時段生效的已核准未建預留磁碟也要
                    # 併進 ledger_machines，build_plan 才會先扣儲存區。
                    slot_ledger_machines = list(segment.ledger_machines)
                    if reserved_storage_entries:
                        _, overlap_machines = overlapping_reserved_storage(
                            slot_start, slot_end
                        )
                        slot_ledger_machines.extend(overlap_machines)
                    plan = vm_request_placement_service.build_plan(
                        session=session,
                        request=placement_request,
                        node_capacities=adjusted_nodes,
                        effective_resource_type=effective_resource_type,
                        resource_type_reason=resource_type_reason,
                        placement_strategy=placement_strategy,
                        node_priorities=node_priorities,
                        ledger_machines=slot_ledger_machines,
                        gpu_free_by_node=gpu_free_by_node,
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
                        storage_pools_by_node=slot_storage_pools_by_node,
                        has_managed_storage=segment.has_managed_storage,
                        disk_overcommit_ratio=disk_overcommit_ratio,
                        tuning=lite_tuning,
                        allowed_gpu_nodes=allowed_gpu_nodes,
                        allowed_affinity_nodes=allowed_affinity_nodes,
                        gpu_free_by_node=gpu_free_by_node,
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
    # 只放得下部分機器的時段 status 是 limited 但 feasible=False，不算可行
    feasible_slot_count = sum(
        1
        for slot in slots
        if slot.feasible and slot.status in {"available", "limited"}
    )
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


def _classes_with_reservations(session: Session) -> list[TeachingClass]:
    """有容量預留的班級。查不到班級列的預留仍算進去（與
    ``class_reservation_machines`` 同規則），只是沒有班級列就沒有結束時間可還。"""
    class_ids = session.exec(
        select(ClassCapacityReservation.class_id).distinct()
    ).all()
    classes = []
    for class_id in class_ids:
        teaching_class = session.get(TeachingClass, class_id)
        if teaching_class is not None:
            classes.append(teaching_class)
    return classes


@dataclass
class _AvailabilitySegment:
    """月曆的一段：從 ``start_index`` 那一格起，直到下一段開始前。

    班級結束時間是段界，段內用段起點的 ``active_at`` 算出的帳本扣過的
    ``baseline_capacities`` 與 ``ledger_machines`` 一致；儲存池也依同一份
    帳本載入。
    """

    start_index: int
    active_at: datetime
    ledger_machines: list
    baseline_capacities: list[NodeCapacity]
    storage_pools_by_node: dict | None = None
    has_managed_storage: bool = False


def _class_end_slot_indices(
    *, session: Session, slot_starts: list[datetime]
) -> list[int]:
    """月曆內結束的班級對應的段界格子 index（第一個開始時間不早於
    班級結束時間的格子）。結束在第一格以前或月曆以後的班級不產生段界，
    前者第一段的 ``active_at`` 已排除、後者整個月曆都還佔著容量。"""
    if not slot_starts:
        return []
    window_end = slot_starts[-1] + timedelta(hours=1)
    indices: set[int] = set()
    for teaching_class in _classes_with_reservations(session):
        end_at = pending_capacity.class_end_at(session, teaching_class)
        if slot_starts[0] < end_at < window_end:
            index = bisect_left(slot_starts, end_at)
            if 0 < index < len(slot_starts):
                indices.add(index)
    return sorted(indices)


def _build_availability_segments(
    *,
    session: Session,
    live_capacities: list[NodeCapacity],
    slot_starts: list[datetime],
    now_utc: datetime,
    non_class_ledger: list,
) -> list[_AvailabilitySegment]:
    """以班級結束時間切段，每段從未扣帳本的即時容量複本扣一次帳本。

    規格調整與顯卡調整不隨時間結束，呼叫端只查一次傳進來；班級預留依
    段起點重新查。扣減夾在 0 的地方只能靠重新扣一次算對，不可扣完再
    加回。
    """
    start_indices = [0]
    if slot_starts:
        start_indices.extend(
            _class_end_slot_indices(session=session, slot_starts=slot_starts)
        )
    segments: list[_AvailabilitySegment] = []
    for start_index in start_indices:
        active_at = slot_starts[start_index] if slot_starts else now_utc
        ledger_machines = [
            *pending_capacity.class_reservation_machines(
                session, active_at=active_at
            ),
            *non_class_ledger,
        ]
        baseline_capacities = [
            item.model_copy(deep=True) for item in live_capacities
        ]
        pending_capacity.subtract_from_capacities(
            baseline_capacities, ledger_machines
        )
        segments.append(
            _AvailabilitySegment(
                start_index=start_index,
                active_at=active_at,
                ledger_machines=ledger_machines,
                baseline_capacities=baseline_capacities,
            )
        )
    return segments


def _build_reserved_capacity_timeline(
    *,
    baseline_capacities: list[NodeCapacity],
    reserved_requests: list[VMRequest],
    slot_starts: list[datetime],
) -> dict[datetime, list[NodeCapacity]]:
    if not slot_starts:
        return {}

    # 每格的容量取該格內所有檢查點（格子起點與格內每筆預約的開始時間）
    # 逐點扣掉當下生效預約後的逐項最小值，與
    # placement_support.apply_reserved_requests_to_capacities 同規則：
    # 已建出機器的申請，佔用已含在 PVE 即時用量（baseline）裡，不再重複扣；
    # 沒有結束時間（無期限）的預約從開始時間起一直佔著（occupancy_window
    # 給的迄點遠在月曆之後）。
    # 以格子為單位把所有重疊該格的預約加總會把不重疊的預約算成同時生效
    # （一筆 00:00–00:01、一筆 00:01 起的無期限預約，00:00 那格永遠只有
    # 一筆生效），所以改用時間掃描：在每個檢查點記錄當下生效的扣減，
    # 每格只取各欄位在檢查點裡的最大扣減。
    window_start = slot_starts[0]
    window_end = slot_starts[-1] + timedelta(hours=1)
    start_events: list[tuple[datetime, str, float, int, int, int]] = []
    end_events: list[tuple[datetime, str, float, int, int, int]] = []
    critical_times: set[datetime] = set(slot_starts)
    for reserved in reserved_requests:
        if reserved.vmid is not None:
            continue
        reserved_start, reserved_end = occupancy_window(
            reserved.start_at, reserved.end_at
        )
        assigned_node = str(reserved.assigned_node or "")
        if not reserved_start or not reserved_end or not assigned_node:
            continue
        if reserved_end <= reserved_start:
            # 空的時段（結束不晚於開始）沒有任何時刻生效，不扣
            continue
        if reserved_start >= window_end or reserved_end <= window_start:
            # 不和任何一格重疊（或開始在月曆之後）：整筆略過
            continue
        cpu_cores, memory_bytes, disk_bytes = (
            placement_support.request_capacity_tuple(reserved)
        )
        gpu_slots = placement_support.request_gpu_slots(reserved)
        start_events.append(
            (reserved_start, assigned_node, cpu_cores, memory_bytes, disk_bytes, gpu_slots)
        )
        end_events.append(
            (reserved_end, assigned_node, cpu_cores, memory_bytes, disk_bytes, gpu_slots)
        )
        if window_start < reserved_start < window_end:
            containing = bisect_right(slot_starts, reserved_start) - 1
            if 0 <= containing < len(slot_starts) and slot_starts[containing] < reserved_start:
                # 格內開始時間也是檢查點：10:30 開始的預約要扣在 10:00 那一格
                critical_times.add(reserved_start)
    start_events.sort(key=lambda event: event[0])
    end_events.sort(key=lambda event: event[0])
    slot_index_by_start = {slot_start: index for index, slot_start in enumerate(slot_starts)}

    active_by_node: dict[str, list[float | int]] = {}
    capacities_by_slot: dict[datetime, list[NodeCapacity]] = {}
    # 預約狀態沒變的連續時段共用同一份容量清單（下游只讀，要改都會先 copy），
    # 否則 90 天 × 24 小時每一格都 deep copy 全部節點，是月曆卡住的主因之一
    current: list[NodeCapacity] | None = None
    current_signature: tuple[tuple[str, tuple[float | int, ...]], ...] | None = None

    def _apply_delta(
        node_name: str, cpu_cores: float, memory_bytes: int, disk_bytes: int, gpu_slots: int, count: int, sign: int
    ) -> None:
        active = active_by_node.setdefault(node_name, [0.0, 0, 0, 0, 0])
        active[0] = float(active[0]) + sign * float(cpu_cores)
        active[1] = int(active[1]) + sign * int(memory_bytes)
        active[2] = int(active[2]) + sign * int(disk_bytes)
        active[3] = int(active[3]) + sign * int(gpu_slots)
        active[4] = int(active[4]) + sign * int(count)
        if (
            abs(float(active[0])) < 1e-9
            and int(active[1]) == 0
            and int(active[2]) == 0
            and int(active[3]) == 0
            and int(active[4]) == 0
        ):
            active_by_node.pop(node_name, None)

    def _finalize_slot(slot_start: datetime, worst_by_node: dict[str, list[float | int]]) -> None:
        nonlocal current, current_signature
        signature = tuple(
            sorted((node, tuple(values)) for node, values in worst_by_node.items())
        )
        if current is not None and signature == current_signature:
            capacities_by_slot[slot_start] = current
            return
        adjusted = [item.model_copy(deep=True) for item in baseline_capacities]
        by_node = {item.node: item for item in adjusted}
        for node_name, (
            cpu_cores,
            memory_bytes,
            _disk_bytes,
            active_gpu_slots,
            count,
        ) in worst_by_node.items():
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
            # 節點層不扣磁碟：節點的 allocatable_disk_bytes 是 PVE 主機的
            # root fs，客體磁碟只記在受管儲存區（與
            # placement_support.apply_reserved_requests_to_capacities 同規則）
            node.allocatable_gpu_slots = max(
                int(node.allocatable_gpu_slots) - int(active_gpu_slots),
                0,
            )
            # 生效預約的筆數就是將來會佔住的機器數，要算進 guest 數量上限
            node.running_resources = max(
                0, int(node.running_resources) + int(count)
            )
            placement_support.refresh_node_candidate(node)
        current = adjusted
        current_signature = signature
        capacities_by_slot[slot_start] = adjusted

    start_cursor = 0
    end_cursor = 0
    current_slot_start: datetime | None = None
    worst_by_node: dict[str, list[float | int]] = {}
    for critical in sorted(critical_times):
        # 結束在檢查點當下的預約已不再生效，開始在當下的預約已生效：
        # 先處理結束、再處理開始，與 apply_reserved_requests_to_capacities
        # 的 at_time < reserved_start / at_time >= reserved_end 判斷一致
        while end_cursor < len(end_events) and end_events[end_cursor][0] <= critical:
            _when, node_name, cpu, memory, disk, gpu = end_events[end_cursor]
            _apply_delta(node_name, cpu, memory, disk, gpu, 1, -1)
            end_cursor += 1
        while start_cursor < len(start_events) and start_events[start_cursor][0] <= critical:
            _when, node_name, cpu, memory, disk, gpu = start_events[start_cursor]
            _apply_delta(node_name, cpu, memory, disk, gpu, 1, 1)
            start_cursor += 1
        if critical in slot_index_by_start:
            if current_slot_start is not None and current_slot_start != critical:
                _finalize_slot(current_slot_start, worst_by_node)
                worst_by_node = {}
            current_slot_start = critical
        for node_name, active in active_by_node.items():
            worst = worst_by_node.get(node_name)
            if worst is None:
                worst_by_node[node_name] = list(active)
            else:
                for index, value in enumerate(active):
                    if value > worst[index]:
                        worst[index] = value
    if current_slot_start is not None:
        _finalize_slot(current_slot_start, worst_by_node)

    return capacities_by_slot


def _capacity_state_key(nodes: list[NodeCapacity]) -> tuple[tuple[object, ...], ...]:
    """把節點容量清單壓成可雜湊 key，讓容量狀態相同的時段共用配置結果。"""
    return tuple(tuple(node.model_dump().values()) for node in nodes)


def _storage_state_key(pools_by_node) -> tuple[object, ...]:
    """把儲存池的完整狀態壓成可雜湊 key：已扣預留磁碟的時段不可共用別時的配置結果。

    只看 ``avail_gb`` 不夠：實體空間用完後 ``avail_gb`` 停在 0，兩格的
    ``avail_gb`` 都為 0 時，超賣用量不同仍代表剩餘可放量不同；選池還會看
    啟用狀態、VM／LXC 支援、共享與速度等級、已放數量與優先順序，
    這些欄位都要一起比。
    """
    return tuple(
        sorted(
            (
                node,
                pool.storage,
                round(float(pool.total_gb), 6),
                round(float(pool.avail_gb), 6),
                bool(pool.active),
                bool(pool.enabled),
                bool(pool.can_vm),
                bool(pool.can_lxc),
                bool(pool.is_shared),
                str(pool.speed_tier),
                int(pool.user_priority or 5),
                int(pool.placed_count),
                int(pool.overcommit_placed_count),
                round(float(pool.overcommit_used_gb), 6),
            )
            for node, pools in pools_by_node.items()
            for pool in pools
        )
    )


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


def _storage_pools_for_node(pools, *, node: str, clone_source_node: str | None):
    """節點可用的儲存池：跨節點克隆只能放共享儲存（與 build_plan 同規則）。

    範本所在節點以外的節點只留 ``is_shared`` 的池；不是範本克隆
    （``clone_source_node`` 為 None）或就是範本節點時原樣回傳。
    """
    if clone_source_node and node != clone_source_node:
        return [pool for pool in pools if pool.is_shared]
    return pools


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
    gpu_free_by_node: dict[str, int] | None = None,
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
    clone_source_node = placement_support.template_source_node(request)
    working_nodes = [item.model_copy(deep=True) for item in adjusted_nodes]
    working_storage = deepcopy(storage_pools_by_node)
    placed_nodes: list[str] = []
    # 逐 mapping 剩餘名額：呼叫端依該格時段算好（None = 只看節點總槽數）。
    # 放一台扣一次，和 build_plan 的 gpu_free_remaining 同規則，否則多台
    # 機器會共用同一個 mapping 的同一個名額。
    gpu_free_remaining = (
        dict(gpu_free_by_node) if gpu_free_by_node is not None else None
    )

    for _ in range(int(request.instance_count or 1)):
        candidates = []
        for node in working_nodes:
            if (
                gpu_free_remaining is not None
                and gpu_free_remaining.get(node.node, 0) < request.gpu_required
            ):
                continue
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
                    storage_pools=_storage_pools_for_node(
                        working_storage.get(node.node, []),
                        node=node.node,
                        clone_source_node=clone_source_node,
                    ),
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
        if gpu_free_remaining is not None:
            gpu_free_remaining[chosen.node] = max(
                gpu_free_remaining.get(chosen.node, 0) - request.gpu_required, 0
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
    gpu_free_by_node: dict[str, int] | None = None,
    slot_start: datetime,
    slot_end: datetime,
    demand_ratio: float,
    pending_pressure: float,
    placement_strategy: str,
    fit_cache: (
        dict[tuple[int, object, float, tuple[object, ...], object], list[str]] | None
    ) = None,
    fit_key: tuple[int, object, float, tuple[object, ...], object] | None = None,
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
            gpu_free_by_node=gpu_free_by_node,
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


def _to_placement_request(
    request_in: VMRequestAvailabilityRequest,
    *,
    gpu_mdev_profile: str | None = None,
) -> PlacementRequest:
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
        # 顯式傳入優先（既有申請單查月曆時以申請單的規格為準）；
        # 否則取請求本身帶的規格
        gpu_mdev_profile=(
            gpu_mdev_profile
            if gpu_mdev_profile is not None
            else request_in.gpu_mdev_profile
        ),
        ostemplate=ostemplate,
        template_vmid=template_vmid,
    )


def _load_hourly_demand_profile(*, session: Session, timezone: ZoneInfo) -> dict[int, float]:
    recent_window_start = datetime.now(UTC) - timedelta(days=30)
    # 只查 created_at 欄位，不載入整批 VMRequest 物件；小時仍依目標時區
    # 在 Python 分桶（SQL 對 timestamptz 取小時會受資料庫 session 時區影響）
    created_ats = session.exec(
        select(VMRequest.created_at).where(VMRequest.created_at >= recent_window_start)
    ).all()
    counts: Counter[int] = Counter()
    for created_at in created_ats:
        normalized = normalize_datetime(created_at)
        if normalized is None:
            continue
        counts[normalized.astimezone(timezone).hour] += 1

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
    if not baseline_capacities:
        return 0.0

    total_alloc_cpu = sum(max(item.allocatable_cpu_cores, 0.0) for item in baseline_capacities)
    total_alloc_mem = sum(max(item.allocatable_memory_bytes, 0) for item in baseline_capacities)
    total_alloc_disk = sum(max(item.allocatable_disk_bytes, 0) for item in baseline_capacities)

    # 在資料庫端加總待審核申請的三種資源，只回傳一列聚合結果，不載入
    # 整批 VMRequest 物件。三欄都只加正值，與舊版逐筆 max(..., 0) 相同；
    # 磁碟的 ``disk_size or rootfs_size or 0`` 用 nullif(..., 0) 還原：
    # disk_size 為 None 或 0 時改用 rootfs_size，負值仍夾成 0。
    effective_disk = func.coalesce(
        func.nullif(VMRequest.disk_size, 0),
        VMRequest.rootfs_size,
        0,
    )
    cpu_sum, memory_sum, disk_sum = session.exec(
        select(
            func.coalesce(
                func.sum(case((col(VMRequest.cores) > 0, VMRequest.cores), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((col(VMRequest.memory) > 0, VMRequest.memory), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((effective_disk > 0, effective_disk), else_=0)),
                0,
            ),
        ).where(VMRequest.status == VMRequestStatus.pending)
    ).one()
    requested_cpu = float(cpu_sum or 0)
    requested_mem = int(memory_sum or 0) * 1024 * 1024
    requested_disk = int(disk_sum or 0) * 1024**3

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
    # 需求係數與待審壓力只用來標示「熱門」（limited），不縮減判斷可行與否的
    # 容量：送出與核准選點都不套這兩個折扣，月曆縮了就會把放得下的規格
    # 標成額滿。只回傳複本，下游不會改到基準容量。
    return [item.model_copy(deep=True) for item in baseline_capacities]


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


# pool 外的機器合併成這個不具名的桶：只給數量，不給名稱
_OTHER_GUEST_STACK_LABEL = "other"


def _build_resource_stack_by_node(
    resources, *, platform_keys: set[tuple[int, str]] | None = None
) -> dict[str, Counter[str]]:
    """各節點的機器名稱堆疊。

    給了 ``platform_keys``（平台 pool 內的 ``(vmid, 節點)``）時，只有
    這些機器才列名稱；其他機器合併成不具名的 ``other`` 桶。沒給時
    （呼叫端不需要分 pool）維持全部列名的舊行為。
    """
    stacks: dict[str, Counter[str]] = {}
    for resource in resources:
        node = getattr(resource, "node", None) or "unknown"
        counter = stacks.setdefault(node, Counter())
        if platform_keys is not None:
            try:
                key = (int(resource.vmid), str(node))
            except (AttributeError, TypeError, ValueError):
                key = None
            if key not in platform_keys:
                counter[_OTHER_GUEST_STACK_LABEL] += 1
                continue
        name = getattr(resource, "name", None) or f"{resource.resource_type}-{resource.vmid}"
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
    # 只放得下部分機器的時段 status 是 limited 但 feasible=False，不可推薦
    candidates = [
        item
        for item in slots
        if item.feasible and item.status in {"available", "limited"}
    ]
    return sorted(
        candidates,
        key=lambda item: (
            _STATUS_PRIORITY.get(item.status, 99),
            item.hour,
            item.start_at,
        ),
    )[:6]
