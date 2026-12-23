from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlmodel import Session

from app.domain.placement import advisor as placement_advisor
from app.domain.placement import policy as placement_policy
from app.domain.placement import scorer as placement_scorer
from app.domain.placement.models import (
    NodeScoreBreakdown,
)
from app.domain.placement.models import (
    PlacementTuning as _PlacementTuning,
)
from app.domain.placement.models import (
    StorageSelection as _StorageSelection,
)
from app.domain.placement.models import (
    WorkingStoragePool as _WorkingStoragePool,
)
from app.domain.placement.schemas import (
    NodeCapacity,
    PlacementPlan,
    PlacementRequest,
    ResourceType,
)
from app.domain.placement.storage import (
    select_best_storage_for_request as _select_best_storage_for_request,
)
from app.models import VMProvisioningStatus, VMRequest
from app.repositories import vm_request as vm_request_repo
from app.services.vm import pending_capacity, placement_support

GIB = 1024**3
DEFAULT_PLACEMENT_STRATEGY = placement_policy.DEFAULT_PLACEMENT_STRATEGY


@dataclass
class CurrentPlacementSelection:
    node: str | None
    strategy: str
    plan: PlacementPlan


class NoFeasibleReservationError(ValueError):
    """重排預留時，有一張申請在它的時段內排不進任何節點。

    繼承 ValueError，核准路徑原本攔 ValueError 的地方照舊有效；``request_id``
    讓審核頁能分辨排不進去的是正在審的這張，還是時段重疊、先前已核准的另一張。
    """

    def __init__(self, request_id: uuid.UUID) -> None:
        super().__init__(f"No feasible reservation exists for request {request_id}")
        self.request_id = request_id


_projected_share = placement_scorer.projected_share
_node_balance_score = placement_scorer.node_balance_score


def _normalize_datetime(value: datetime | None) -> datetime | None:
    return placement_support.normalize_datetime(value)


def _request_window(db_request: VMRequest) -> tuple[datetime | None, datetime | None]:
    return placement_support.request_window(db_request)


def _request_capacity_tuple(db_request: VMRequest) -> tuple[float, int, int]:
    return placement_support.request_capacity_tuple(db_request)


def get_placement_tuning(*, session: Session) -> _PlacementTuning:
    return placement_policy.get_placement_tuning(session=session)


def _build_storage_pool_state(
    *,
    session: Session,
    node_names: list[str],
) -> tuple[dict[str, list[_WorkingStoragePool]], bool]:
    return placement_support.build_storage_pool_state(
        session=session,
        node_names=node_names,
    )


def _provisioned_current_node(request: VMRequest) -> str | None:
    return placement_support.provisioned_current_node(request)


def _build_preview_vm_request(
    *,
    request: PlacementRequest,
    start_at: datetime,
    end_at: datetime,
) -> VMRequest:
    return placement_support.build_preview_vm_request(
        request=request,
        start_at=start_at,
        end_at=end_at,
    )


def _refresh_node_candidate(node: NodeCapacity) -> None:
    placement_support.refresh_node_candidate(node)


def _reserve_request_on_capacities(
    *,
    node_capacities: list[NodeCapacity],
    db_request: VMRequest,
    node_name: str,
) -> None:
    placement_support.reserve_request_on_capacities(
        node_capacities=node_capacities,
        db_request=db_request,
        node_name=node_name,
        request_capacity_tuple_fn=_request_capacity_tuple,
        refresh_node_candidate_fn=_refresh_node_candidate,
    )


def _window_checkpoints(
    start_at: datetime,
    end_at: datetime,
    reserved_requests: list[VMRequest],
) -> list[datetime]:
    return placement_support.window_checkpoints(
        start_at=start_at,
        end_at=end_at,
        reserved_requests=reserved_requests,
        normalize_datetime_fn=_normalize_datetime,
    )


def _apply_reserved_requests_to_capacities(
    *,
    baseline_capacities,
    reserved_requests: list[VMRequest],
    at_time: datetime,
):
    return placement_support.apply_reserved_requests_to_capacities(
        baseline_capacities=baseline_capacities,
        reserved_requests=reserved_requests,
        at_time=at_time,
        normalize_datetime_fn=_normalize_datetime,
        request_capacity_tuple_fn=_request_capacity_tuple,
    )


def build_plan(
    *,
    session: Session,
    request: PlacementRequest,
    node_capacities: list[NodeCapacity],
    effective_resource_type: ResourceType,
    resource_type_reason: str,
    placement_strategy: str | None = None,
    node_priorities: dict[str, int] | None = None,
    current_node: str | None = None,
    ledger_machines: list[pending_capacity.PendingMachine] | None = None,
) -> PlacementPlan:
    """``ledger_machines``：先把這些待建機器的磁碟放進儲存區再試放（見 ``_external_load``）。

    核准選點會傳入（節點容量也已經扣過同一份）；建機當下確認指定節點時不傳，
    已核准的申請不因之後才有的預留而在 clone 時失敗。
    """
    storage_state_fn = _build_storage_pool_state
    if ledger_machines:

        def storage_state_fn(*, session: Session, node_names: list[str]):
            return _storage_pool_state_with_machines(
                session=session, node_names=node_names, machines=ledger_machines
            )

    return placement_support.build_plan(
        session=session,
        request=request,
        node_capacities=node_capacities,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        placement_strategy=placement_strategy,
        node_priorities=node_priorities,
        current_node=current_node,
        build_storage_pool_state_fn=storage_state_fn,
        get_placement_tuning_fn=get_placement_tuning,
        get_overcommit_ratios_fn=get_overcommit_ratios,
        get_node_priorities_fn=get_node_priorities,
        placement_sort_key_fn=_placement_sort_key,
    )


def _external_load(
    session: Session, *, active_at: datetime
) -> list[pending_capacity.PendingMachine]:
    """申請單帳本以外、PVE 上還看不到的量（見 ``pending_capacity.request_external_load``）。

    - 班級已預留、還沒建、到 ``active_at`` 還沒結束的機器：批次建機不會產生
      申請單，不扣的話會把整班已預留的容量當成空的分出去，等審核通過開始建機
      才撞上放不下。
    - 已核准、還沒套用的規格調整增量：不扣的話套用時才發現節點放不下。
    """
    return pending_capacity.request_external_load(session, active_at=active_at)


def _live_capacities(
    session: Session, *, ledger_machines: list[pending_capacity.PendingMachine]
) -> list[NodeCapacity]:
    """節點此刻的可用量，扣掉已分配給機器的規格與其他帳本的待建量。"""
    nodes, resources = placement_support.load_cluster_state()
    cpu_overcommit_ratio, disk_overcommit_ratio = get_overcommit_ratios(session)
    capacities = placement_support.build_live_node_capacities(
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=cpu_overcommit_ratio,
        disk_overcommit_ratio=disk_overcommit_ratio,
        memory_overcommit_ratio=get_memory_overcommit_ratio(session),
    )
    pending_capacity.subtract_from_capacities(capacities, ledger_machines)
    return capacities


def _storage_pool_state_with_machines(
    *,
    session: Session,
    node_names: list[str],
    machines: list[pending_capacity.PendingMachine],
) -> tuple[dict[str, list[_WorkingStoragePool]], bool]:
    """儲存區狀態，先放進待建機器的磁碟。

    待建機器所在的節點不一定在 ``node_names`` 裡，但共享儲存是同一個池，
    所以一起載入再只回傳要的節點。
    """
    with_disk = [
        machine for machine in machines if pending_capacity.machine_needs_storage(machine)
    ]
    names = sorted(set(node_names) | {machine.node for machine in with_disk})
    pools_by_node, has_managed_storage = _build_storage_pool_state(
        session=session, node_names=names
    )
    if has_managed_storage and with_disk:
        _, disk_overcommit_ratio = get_overcommit_ratios(session)
        pending_capacity.preplace_storage(
            pools_by_node,
            with_disk,
            disk_overcommit_ratio=disk_overcommit_ratio,
            tuning=get_placement_tuning(session=session),
        )
    return (
        {name: pools_by_node.get(name, []) for name in node_names},
        has_managed_storage,
    )


def select_current_target_node(
    *,
    session: Session,
    db_request: VMRequest,
) -> CurrentPlacementSelection:
    return _select_current_for_request(
        session=session, request=_to_placement_request(db_request)
    )


def _select_current_for_request(
    *,
    session: Session,
    request: PlacementRequest,
) -> CurrentPlacementSelection:
    """依節點「現在」的容量選點（不看預約時段）。"""
    ledger_machines = _external_load(
        session, active_at=datetime.now(UTC)
    )
    node_capacities = _live_capacities(session, ledger_machines=ledger_machines)
    effective_resource_type, resource_type_reason = placement_advisor.decide_resource_type(
        request
    )
    plan = build_plan(
        session=session,
        request=request,
        node_capacities=node_capacities,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        ledger_machines=ledger_machines,
    )
    return CurrentPlacementSelection(
        node=plan.recommended_node,
        strategy=get_placement_strategy(session),
        plan=plan,
    )


@dataclass
class _WindowFeasibility:
    """整個時段內每個檢查點都放得下本申請的節點，以及選點需要的中間結果。"""

    feasible_nodes: set[str]
    # 開始時間點（第一個檢查點）扣掉已核准預約後的投影容量
    start_capacities: list[NodeCapacity]
    storage_pools_by_node: dict[str, list[_WorkingStoragePool]]
    has_managed_storage: bool
    disk_overcommit_ratio: float
    reserved_requests: list[VMRequest]
    effective_resource_type: ResourceType
    resource_type_reason: str
    # 已經扣進節點容量與儲存區的其他帳本待建量；build_plan 要用同一份
    ledger_machines: list[pending_capacity.PendingMachine]


def _feasible_nodes_over_window(
    *,
    session: Session,
    request: PlacementRequest,
    start_at: datetime,
    end_at: datetime,
    reserved_requests: list[VMRequest] | None,
) -> _WindowFeasibility:
    """逐一檢查時段內的容量檢查點，取出每個時間點都放得下本申請的節點交集。

    核准選點（select_reserved_target_node_for_request）與審核預覽
    （get_preview_node_scores）共用同一套判斷，兩邊的可行節點才會一致。
    reserved_requests 為 None 時查詢與時段重疊的已核准申請。
    """
    ledger_machines = _external_load(session, active_at=start_at)
    baseline_capacities = _live_capacities(session, ledger_machines=ledger_machines)
    _cpu_overcommit_ratio, disk_overcommit_ratio = get_overcommit_ratios(session)
    effective_resource_type, resource_type_reason = placement_advisor.decide_resource_type(
        request
    )
    storage_pools_by_node, has_managed_storage = _storage_pool_state_with_machines(
        session=session,
        node_names=[item.node for item in baseline_capacities],
        machines=ledger_machines,
    )
    allowed_gpu_nodes = placement_support.allowed_gpu_nodes_for_request(request)
    allowed_template_nodes = placement_support.allowed_template_nodes_for_request(
        request
    )
    allowed_affinity_nodes = placement_support.allowed_affinity_nodes_for_request(
        session=session, request=request
    )
    if reserved_requests is None:
        reserved_requests = vm_request_repo.get_approved_vm_requests_overlapping_window(
            session=session,
            window_start=start_at,
            window_end=end_at,
        )
    checkpoints = _window_checkpoints(start_at, end_at, reserved_requests)

    cores = placement_advisor.effective_cpu_cores(request, effective_resource_type)
    memory_bytes = placement_advisor.effective_memory_bytes(
        request, effective_resource_type
    )
    feasible_nodes = {item.node for item in baseline_capacities}
    start_capacities = baseline_capacities

    for index, checkpoint in enumerate(checkpoints):
        adjusted_capacities = _apply_reserved_requests_to_capacities(
            baseline_capacities=baseline_capacities,
            reserved_requests=reserved_requests,
            at_time=checkpoint,
        )
        if index == 0:
            start_capacities = adjusted_capacities

        hour_feasible_nodes = {
            item.node
            for item in adjusted_capacities
            if placement_support.node_can_host_request(
                item,
                cores=cores,
                memory_bytes=memory_bytes,
                disk_bytes=request.disk_gb * GIB,
                gpu_required=request.gpu_required,
                has_managed_storage=has_managed_storage,
                allowed_gpu_nodes=allowed_gpu_nodes,
                allowed_nodes=allowed_template_nodes,
                allowed_affinity_nodes=allowed_affinity_nodes,
            )
            and (
                not has_managed_storage
                or storage_pools_by_node.get(item.node)
            )
        }
        feasible_nodes &= hour_feasible_nodes
        if not feasible_nodes:
            break

    return _WindowFeasibility(
        feasible_nodes=feasible_nodes,
        start_capacities=start_capacities,
        storage_pools_by_node=storage_pools_by_node,
        has_managed_storage=has_managed_storage,
        disk_overcommit_ratio=disk_overcommit_ratio,
        reserved_requests=reserved_requests,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        ledger_machines=ledger_machines,
    )


def select_reserved_target_node(
    *,
    session: Session,
    db_request: VMRequest,
    reserved_requests: list[VMRequest] | None = None,
    preferred_node: str | None = None,
) -> CurrentPlacementSelection:
    start_at, end_at = _request_window(db_request)
    return select_reserved_target_node_for_request(
        session=session,
        request=_to_placement_request(db_request),
        start_at=start_at,
        end_at=end_at,
        reserved_requests=reserved_requests,
        preferred_node=preferred_node,
    )


def _preferred_candidate_sets(
    feasible_nodes: set[str], preferred_node: str | None
) -> list[set[str]]:
    """依序嘗試的候選節點集合。

    沒有指定偏好時就是全部可行節點。有偏好（快速練習預檢替整組算好的落點）
    時先只試那一台；它恰好放不下（兩次查詢之間有人建機、或預檢沒看的 guest
    數量上限）時退回同叢集的其他可行節點，但不離開預檢選定的叢集 —— 讓
    placement 自己挑叢集，正是整組被拆到建不起來的叢集的原因。
    """
    if not preferred_node:
        return [feasible_nodes] if feasible_nodes else []
    same_cluster = feasible_nodes & (
        placement_support.connection_nodes_of(preferred_node) or {preferred_node}
    )
    return [
        candidates
        for candidates in (feasible_nodes & {preferred_node}, same_cluster)
        if candidates
    ]


def select_reserved_target_node_for_request(
    *,
    session: Session,
    request: PlacementRequest,
    start_at: datetime | None,
    end_at: datetime | None,
    reserved_requests: list[VMRequest] | None = None,
    allow_cohort_optimization: bool = True,
    preferred_node: str | None = None,
) -> CurrentPlacementSelection:
    """依租用時段內的投影容量選點。

    ``preferred_node``：呼叫端已經替整組機器算好的落點（見
    ``_preferred_candidate_sets``）。只在有時段的路徑生效；沒有時段的申請
    沒有整組預檢。
    """
    # allow_cohort_optimization 已無作用（不再重解整個 cohort），僅為相容既有
    # 呼叫端保留；新程式碼不要再傳。
    del allow_cohort_optimization
    if not start_at or not end_at:
        return _select_current_for_request(session=session, request=request)

    window = _feasible_nodes_over_window(
        session=session,
        request=request,
        start_at=start_at,
        end_at=end_at,
        reserved_requests=reserved_requests,
    )
    start_capacities = window.start_capacities
    effective_resource_type = window.effective_resource_type
    resource_type_reason = window.resource_type_reason

    strategy = get_placement_strategy(session)
    candidate_sets = _preferred_candidate_sets(window.feasible_nodes, preferred_node)
    if not candidate_sets:
        return CurrentPlacementSelection(
            node=None,
            strategy=strategy,
            plan=build_plan(
                session=session,
                request=request,
                node_capacities=[],
                effective_resource_type=effective_resource_type,
                resource_type_reason=resource_type_reason,
                placement_strategy=strategy,
                node_priorities=get_node_priorities(session),
            ),
        )

    for candidates in candidate_sets:
        plan = build_plan(
            session=session,
            request=request,
            node_capacities=[
                item for item in start_capacities if item.node in candidates
            ],
            effective_resource_type=effective_resource_type,
            resource_type_reason=resource_type_reason,
            placement_strategy=strategy,
            node_priorities=get_node_priorities(session),
            ledger_machines=window.ledger_machines,
        )
        if plan.recommended_node:
            break
    return CurrentPlacementSelection(
        node=plan.recommended_node,
        strategy=strategy,
        plan=plan.model_copy(
            update={
                "summary": (
                    "Selected the best feasible node from projected capacity "
                    "for the requested rental window."
                ),
            }
        ),
    )


def provisioning_pinned_node(request: VMRequest) -> str | None:
    """正在 clone（provisioning running、還沒有 vmid）的申請所在節點。

    clone 一開始就以當時的 ``desired_node``／``assigned_node`` 為目標節點
    （provisioning_service._select_request_placement），機器一定落在那裡；
    重排若改掉它，DB 的預留就和機器實際位置對不上，其他申請的容量也跟著算錯。
    """
    if request.vmid is not None:
        return None
    if getattr(request, "provisioning_status", None) != VMProvisioningStatus.running:
        return None
    node = str(request.desired_node or request.assigned_node or "").strip()
    return node or None


def rebuild_reserved_assignments(
    *,
    session: Session,
    requests: list[VMRequest],
) -> dict[uuid.UUID, CurrentPlacementSelection]:
    """Rebuild node reservations for all approved requests in chronological order.

    Requests whose clone is already running stay pinned to that node and get
    no new selection; they still count as reservations for later requests.
    """
    ordered_requests = sorted(
        requests,
        key=lambda item: (
            _normalize_datetime(item.start_at) or datetime.min.replace(tzinfo=UTC),
            _normalize_datetime(item.reviewed_at) or datetime.min.replace(tzinfo=UTC),
            _normalize_datetime(item.created_at) or datetime.min.replace(tzinfo=UTC),
            str(item.id),
        ),
    )
    reserved_so_far: list[VMRequest] = []
    selections: dict[uuid.UUID, CurrentPlacementSelection] = {}

    for request in ordered_requests:
        # 已建立的 VM/LXC 不再重新指派節點，也不進 reserved_so_far：機器已
        # 存在，節點即時用量裡本來就含它，再當成預留扣一次會雙重計算。
        current_node = _provisioned_current_node(request)
        if request.vmid is not None and current_node:
            request.assigned_node = current_node
            request.desired_node = current_node
            continue
        pinned_node = provisioning_pinned_node(request)
        if pinned_node:
            # clone 正在跑：釘在原節點，但仍要佔住預留，後面的申請才不會
            # 把同一份容量再分出去
            request.assigned_node = pinned_node
            request.desired_node = pinned_node
            reserved_so_far.append(request)
            continue
        selection = select_reserved_target_node(
            session=session,
            db_request=request,
            reserved_requests=reserved_so_far,
        )
        if not selection.node or not selection.plan.feasible:
            raise NoFeasibleReservationError(request.id)
        request.assigned_node = selection.node
        request.placement_strategy_used = selection.strategy
        selections[request.id] = selection
        reserved_so_far.append(request)

    return selections



def _preview_breakdown_for_node(
    *,
    candidate_node: str,
    projected_baseline: list[NodeCapacity],
    preview_request: VMRequest,
    request: PlacementRequest,
    storage_pools_by_node: dict[str, list[_WorkingStoragePool]],
    has_managed_storage: bool,
    disk_overcommit_ratio: float,
    tuning: _PlacementTuning,
    priorities: dict[str, int],
    current_node: str | None,
    is_selected: bool,
) -> NodeScoreBreakdown | None:
    """把本次申請放上 candidate_node 之後，該節點的投影狀態。

    回傳 None 代表該節點在儲存層面放不下（節點層的可行性已由呼叫端過濾）。
    """
    working = [item.model_copy(deep=True) for item in projected_baseline]
    node = next((item for item in working if item.node == candidate_node), None)
    if node is None:
        return None

    storage_selection: _StorageSelection | None = None
    if has_managed_storage:
        storage_selection = _select_best_storage_for_request(
            storage_pools=storage_pools_by_node.get(candidate_node, []),
            resource_type=str(request.resource_type),
            disk_gb=int(request.disk_gb),
            disk_overcommit_ratio=disk_overcommit_ratio,
            tuning=tuning,
        )
        if storage_selection is None:
            return None

    _reserve_request_on_capacities(
        node_capacities=working,
        db_request=preview_request,
        node_name=candidate_node,
    )

    cpu_share = _projected_share(
        used=max(node.total_cpu_cores - node.allocatable_cpu_cores, 0.0),
        total=max(node.total_cpu_cores, 1.0),
    )
    memory_share = _projected_share(
        used=max(node.total_memory_bytes - node.allocatable_memory_bytes, 0),
        total=max(node.total_memory_bytes, 1),
    )
    disk_share = _projected_share(
        used=max(node.total_disk_bytes - node.allocatable_disk_bytes, 0),
        total=max(node.total_disk_bytes, 1),
    )
    storage_penalty = (
        storage_selection.contention_penalty if storage_selection is not None else 0.0
    )
    return NodeScoreBreakdown(
        node=candidate_node,
        balance_score=round(_node_balance_score(node, tuning=tuning), 4),
        cpu_share=round(cpu_share, 4),
        memory_share=round(memory_share, 4),
        disk_share=round(disk_share, 4),
        peak_penalty=round(
            placement_scorer.peak_penalty(
                projected_cpu_share=cpu_share,
                projected_memory_share=memory_share,
                tuning=tuning,
            ),
            4,
        ),
        loadavg_penalty=round(
            placement_scorer.loadavg_penalty(
                placement_scorer.reference_loadavg_per_core(node),
                tuning=tuning,
            ),
            4,
        ),
        storage_penalty=round(storage_penalty * tuning.disk_penalty_weight, 4),
        reassignment_cost=round(
            tuning.reassignment_cost
            if current_node and current_node != candidate_node
            else 0.0,
            4,
        ),
        priority=priorities.get(candidate_node, 5),
        is_selected=is_selected,
        reason="Selected node" if is_selected else "Feasible alternative",
    )


def get_preview_node_scores(
    *,
    session: Session,
    db_request: VMRequest,
    reserved_requests: list[VMRequest] | None = None,
    selected_node: str | None = None,
) -> list[NodeScoreBreakdown]:
    """審核畫面的候選節點評分。

    `selected_node` 由呼叫端傳入核准路徑（rebuild_reserved_assignments）算出的
    投影落點 —— 預覽標示的「選定節點」因此與按下核准後的實際落點同源，不會
    出現兩套答案。未傳入時就地問一次核准會用的同一個函式。
    """
    start_at, end_at = _request_window(db_request)
    if not start_at or not end_at:
        return []

    request = _to_placement_request(db_request)
    window = _feasible_nodes_over_window(
        session=session,
        request=request,
        start_at=start_at,
        end_at=end_at,
        reserved_requests=reserved_requests,
    )
    feasible_nodes = window.feasible_nodes
    reserved_requests = window.reserved_requests

    if not feasible_nodes:
        return []

    if selected_node is None:
        selected_node = select_reserved_target_node_for_request(
            session=session,
            request=request,
            start_at=start_at,
            end_at=end_at,
            reserved_requests=reserved_requests,
        ).node

    preview_request = _build_preview_vm_request(
        request=request, start_at=start_at, end_at=end_at,
    )
    # 其他 approved 申請的落點已經固定，baseline 扣掉它們的占用後（即開始時間點
    # 的投影容量），預覽只需回答「把這一台放到各候選節點，該節點會變成什麼樣子」
    # —— 不必也不該重解整個 cohort（重解會得出與核准不同的答案，且成本是
    # O(節點²×申請²)）。
    projected_baseline = window.start_capacities
    priorities = get_node_priorities(session)
    tuning = get_placement_tuning(session=session)
    current_node = _provisioned_current_node(db_request)

    breakdowns: list[NodeScoreBreakdown] = []
    for candidate_node in sorted(feasible_nodes):
        breakdown = _preview_breakdown_for_node(
            candidate_node=candidate_node,
            projected_baseline=projected_baseline,
            preview_request=preview_request,
            request=request,
            storage_pools_by_node=window.storage_pools_by_node,
            has_managed_storage=window.has_managed_storage,
            disk_overcommit_ratio=window.disk_overcommit_ratio,
            tuning=tuning,
            priorities=priorities,
            current_node=current_node,
            is_selected=candidate_node == selected_node,
        )
        if breakdown is not None:
            breakdowns.append(breakdown)

    breakdowns.sort(key=lambda b: (not b.is_selected, b.balance_score, b.priority))
    return breakdowns


def get_placement_strategy(session: Session) -> str:
    return placement_policy.get_placement_strategy(session)


def get_overcommit_ratios(session: Session) -> tuple[float, float]:
    return placement_policy.get_overcommit_ratios(session)


def get_memory_overcommit_ratio(session: Session) -> float:
    return placement_policy.get_memory_overcommit_ratio(session)


def get_node_priorities(session: Session) -> dict[str, int]:
    return placement_policy.get_node_priorities(session)


def select_best_storage_name(
    *,
    session: Session,
    node_name: str,
    resource_type: str,
    disk_gb: int,
    fallback_storage: str | None = None,
    shared_only: bool = False,
) -> str | None:
    """挑這台節點上最適合的儲存區名稱；沒有放得下的回 None。

    ``shared_only``：範本 clone 到範本節點以外的節點時，PVE 只接受共享儲存
    當目標（``can't clone to non-shared storage``）。沒有受管儲存紀錄時無從
    判斷是否共享，此時回 None 而不是退回 ``fallback_storage``。
    """
    storage_pools_by_node, has_managed_storage = _build_storage_pool_state(
        session=session,
        node_names=[node_name],
    )
    if not has_managed_storage:
        return None if shared_only else fallback_storage

    pools = storage_pools_by_node.get(node_name, [])
    if shared_only:
        pools = [pool for pool in pools if pool.is_shared]
    _, disk_overcommit_ratio = get_overcommit_ratios(session)
    selection = _select_best_storage_for_request(
        storage_pools=pools,
        resource_type=resource_type,
        disk_gb=disk_gb,
        disk_overcommit_ratio=disk_overcommit_ratio,
        tuning=get_placement_tuning(session=session),
    )
    if selection is None:
        return None
    return selection.pool.storage


def _placement_sort_key(
    node: NodeCapacity,
    *,
    placements: dict[str, int],
    priorities: dict[str, int],
    strategy: str,
    cores: float,
    memory_bytes: int,
    disk_bytes: int,
    storage_selection: _StorageSelection | None = None,
    tuning: _PlacementTuning | None = None,
    current_node: str | None = None,
) -> tuple:
    return placement_support.placement_sort_key(
        node,
        placements=placements,
        priorities=priorities,
        strategy=strategy,
        cores=cores,
        memory_bytes=memory_bytes,
        disk_bytes=disk_bytes,
        storage_selection=storage_selection,
        tuning=tuning,
        current_node=current_node,
    )


def _to_placement_request(db_request: VMRequest) -> PlacementRequest:
    return placement_support.to_placement_request(db_request)
