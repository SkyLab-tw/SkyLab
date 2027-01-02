from __future__ import annotations

import logging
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
from app.domain.placement.storage import copy_storage_pools
from app.domain.placement.storage import (
    select_best_storage_for_request as _select_best_storage_for_request,
)
from app.exceptions import ProxmoxError
from app.models import VMProvisioningStatus, VMRequest
from app.repositories import vm_request as vm_request_repo
from app.services.vm import pending_capacity, placement_support

logger = logging.getLogger(__name__)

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
    gpu_free_by_node: dict[str, int] | None = None,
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
        gpu_free_by_node=gpu_free_by_node,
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


def _reserved_request_storage_machines(
    reserved_requests: list[VMRequest] | None,
    *,
    at_time: datetime,
    until: datetime | None = None,
) -> list[pending_capacity.PendingMachine]:
    """在 ``at_time`` 生效、還沒建出來的預留，轉成待建機器供儲存區扣量。

    只收 vmid 為空且已有 assigned_node 的申請：已建機器的磁碟已在 PVE
    即時用量裡，沒有落點的預留還沒有可以扣的節點。CPU／記憶體／GPU 槽已由
    ``apply_reserved_requests_to_capacities`` 扣，磁碟只在這裡扣儲存區。
    給了 ``until`` 時改收與 ``[at_time, until)`` 有重疊的預留：月曆一格
    代表一小時，格子中途才開始的預約也要先扣磁碟。
    """
    machines: list[pending_capacity.PendingMachine] = []
    for reserved in reserved_requests or []:
        if getattr(reserved, "vmid", None) is not None:
            continue
        node = str(getattr(reserved, "assigned_node", "") or "").strip()
        if not node:
            continue
        start_at, end_at = _request_window(reserved)
        if until is None:
            if start_at is None or at_time < start_at:
                continue
            if end_at is not None and at_time >= end_at:
                continue
        else:
            if start_at is None or start_at >= until:
                continue
            if end_at is not None and end_at <= at_time:
                continue
        cpu_cores, memory_bytes, _disk_bytes = _request_capacity_tuple(reserved)
        machines.append(
            pending_capacity.PendingMachine(
                node=node,
                cpu_cores=cpu_cores,
                memory_bytes=memory_bytes,
                disk_gb=placement_support.request_disk_gb(
                    resource_type=reserved.resource_type,
                    disk_size=reserved.disk_size,
                    rootfs_size=reserved.rootfs_size,
                ),
                resource_type=(
                    "lxc" if str(reserved.resource_type) == "lxc" else "vm"
                ),
                template_node=placement_support.template_source_node(
                    _to_placement_request(reserved)
                ),
            )
        )
    return machines


def _node_storage_fits(
    *,
    pools_by_node: dict[str, list[_WorkingStoragePool]],
    node: str,
    request: PlacementRequest,
    disk_overcommit_ratio: float,
    tuning: _PlacementTuning,
    clone_source_node: str | None,
) -> bool:
    """該節點的儲存區在扣掉已 preplace 的量後，放得下本申請。

    範本克隆落在範本節點以外時只看共享儲存，與 ``build_plan`` 同一套規則。
    """
    pools = pools_by_node.get(node, [])
    if clone_source_node and node != clone_source_node:
        pools = [pool for pool in pools if pool.is_shared]
    return (
        _select_best_storage_for_request(
            storage_pools=pools,
            resource_type=str(request.resource_type),
            disk_gb=int(request.disk_gb),
            disk_overcommit_ratio=disk_overcommit_ratio,
            tuning=tuning,
        )
        is not None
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
    current_node: str | None = None,
) -> CurrentPlacementSelection:
    """依節點「現在」的容量選點（不看預約時段）。

    整段決策包在 ``cluster_state_scope`` 裡：外部帳本（
    ``approved_spec_change_machines``）與即時容量各抓一次叢集快照時，
    重用同一份，不跨決策共用。
    """
    with placement_support.cluster_state_scope():
        return _select_current_for_request_inner(
            session=session,
            request=request,
            current_node=current_node,
        )


def _select_current_for_request_inner(
    *,
    session: Session,
    request: PlacementRequest,
    current_node: str | None = None,
) -> CurrentPlacementSelection:
    ledger_machines = _external_load(
        session, active_at=datetime.now(UTC)
    )
    node_capacities = _live_capacities(session, ledger_machines=ledger_machines)
    effective_resource_type, resource_type_reason = placement_advisor.decide_resource_type(
        request
    )
    gpu_free_by_node = None
    if session is not None and request.gpu_required > 0:
        window = (
            (request.window_start, request.window_end)
            if request.window_start and request.window_end
            else None
        )
        if window is not None:
            reserved_requests = vm_request_repo.get_approved_vm_requests_overlapping_window(
                session=session,
                window_start=window[0],
                window_end=window[1],
            )
            gpu_free_by_node = placement_support.gpu_free_by_node_over_window(
                session=session,
                request=request,
                node_names=[item.node for item in node_capacities],
                reserved_requests=reserved_requests,
                start_at=window[0],
                end_at=window[1],
            )
    plan = build_plan(
        session=session,
        request=request,
        node_capacities=node_capacities,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        ledger_machines=ledger_machines,
        current_node=current_node,
        gpu_free_by_node=gpu_free_by_node,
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
    # build_plan 要 preplace 的儲存量：其他帳本加上開始時間點生效的預留
    plan_ledger_machines: list[pending_capacity.PendingMachine]
    # 逐檢查點指定 mapping 剩餘名額的逐節點最小值（None = 只看總量）
    gpu_free_by_node: dict[str, int] | None = None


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

    整段決策包在 ``cluster_state_scope`` 裡：外部帳本與即時容量各抓一次
    叢集快照時重用同一份，不跨決策共用。
    """
    with placement_support.cluster_state_scope():
        return _feasible_nodes_over_window_inner(
            session=session,
            request=request,
            start_at=start_at,
            end_at=end_at,
            reserved_requests=reserved_requests,
        )


def _feasible_nodes_over_window_inner(
    *,
    session: Session,
    request: PlacementRequest,
    start_at: datetime,
    end_at: datetime,
    reserved_requests: list[VMRequest] | None,
) -> _WindowFeasibility:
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
    tuning = get_placement_tuning(session=session)
    clone_source_node = placement_support.template_source_node(request)

    cores = placement_advisor.effective_cpu_cores(request, effective_resource_type)
    memory_bytes = placement_advisor.effective_memory_bytes(
        request, effective_resource_type
    )
    feasible_nodes = {item.node for item in baseline_capacities}
    start_capacities = baseline_capacities
    start_storage_pools_by_node = storage_pools_by_node
    gpu_free_min: dict[str, int] | None = None
    gpu_free_cache: dict[tuple[str, ...], dict[str, int] | None] = {}

    for index, checkpoint in enumerate(checkpoints):
        # 逐 mapping 名額要逐檢查點算：只看當下生效的預留，不把整段時段
        # 所有重疊預約加總；用呼叫端傳入的 reserved_requests（脫離 session
        # 的副本也是這份），不重新查資料庫。
        checkpoint_gpu_free: dict[str, int] | None = None
        if request.gpu_required > 0 and session is not None:
            effective_key = tuple(
                sorted(
                    str(getattr(item, "id", ""))
                    for item in placement_support._gpu_reservations_at(
                        checkpoint,
                        mapping_id=str(request.gpu_mapping_id or "").strip(),
                        reserved_requests=reserved_requests,
                        exclude_request_id=getattr(request, "vm_request_id", None),
                    )
                )
            )
            if effective_key not in gpu_free_cache:
                gpu_free_cache[effective_key] = placement_support.gpu_free_at_checkpoint(
                    session=session,
                    request=request,
                    node_names=[item.node for item in baseline_capacities],
                    checkpoint=checkpoint,
                    reserved_requests=reserved_requests,
                )
            checkpoint_gpu_free = gpu_free_cache[effective_key]
            if checkpoint_gpu_free is not None:
                if gpu_free_min is None:
                    gpu_free_min = {
                        item.node: int(checkpoint_gpu_free.get(item.node, 0))
                        for item in baseline_capacities
                    }
                else:
                    for item in baseline_capacities:
                        gpu_free_min[item.node] = min(
                            gpu_free_min[item.node],
                            int(checkpoint_gpu_free.get(item.node, 0)),
                        )
        adjusted_capacities = _apply_reserved_requests_to_capacities(
            baseline_capacities=baseline_capacities,
            reserved_requests=reserved_requests,
            at_time=checkpoint,
        )
        if index == 0:
            start_capacities = adjusted_capacities
            # 開始時間點的儲存狀態（含生效預留的磁碟）給預覽用；後面每個
            # 檢查點各自複製一份，不污染這份。
            start_storage_pools_by_node = copy_storage_pools(storage_pools_by_node)
            start_reserved_machines = _reserved_request_storage_machines(
                reserved_requests, at_time=checkpoint
            )
            if start_reserved_machines:
                pending_capacity.preplace_storage(
                    start_storage_pools_by_node,
                    start_reserved_machines,
                    disk_overcommit_ratio=disk_overcommit_ratio,
                    tuning=tuning,
                )
        if has_managed_storage:
            # 預留的磁碟要逐檢查點扣儲存區：只看清單非空會把已核准未建機
            # 的預留當成沒佔空間，兩邊的判斷因此不一致。
            checkpoint_pools_by_node = (
                start_storage_pools_by_node
                if index == 0
                else copy_storage_pools(storage_pools_by_node)
            )
            if index != 0:
                reserved_machines = _reserved_request_storage_machines(
                    reserved_requests, at_time=checkpoint
                )
                if reserved_machines:
                    pending_capacity.preplace_storage(
                        checkpoint_pools_by_node,
                        reserved_machines,
                        disk_overcommit_ratio=disk_overcommit_ratio,
                        tuning=tuning,
                    )
        else:
            checkpoint_pools_by_node = storage_pools_by_node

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
                checkpoint_gpu_free is None
                or checkpoint_gpu_free.get(item.node, 0) >= request.gpu_required
            )
            and (
                not has_managed_storage
                or _node_storage_fits(
                    pools_by_node=checkpoint_pools_by_node,
                    node=item.node,
                    request=request,
                    disk_overcommit_ratio=disk_overcommit_ratio,
                    tuning=tuning,
                    clone_source_node=clone_source_node,
                )
            )
        }
        feasible_nodes &= hour_feasible_nodes
        if not feasible_nodes:
            break

    # build_plan 用開始時間點的同一份帳本 preplace 儲存區：節點容量已扣
    # 開始時間點的預留，儲存區也要扣同一批，兩邊才對得上。
    plan_ledger_machines = list(ledger_machines)
    if has_managed_storage:
        plan_ledger_machines.extend(
            _reserved_request_storage_machines(reserved_requests, at_time=start_at)
        )

    return _WindowFeasibility(
        feasible_nodes=feasible_nodes,
        start_capacities=start_capacities,
        storage_pools_by_node=start_storage_pools_by_node,
        has_managed_storage=has_managed_storage,
        disk_overcommit_ratio=disk_overcommit_ratio,
        reserved_requests=reserved_requests,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        ledger_machines=ledger_machines,
        plan_ledger_machines=plan_ledger_machines,
        gpu_free_by_node=gpu_free_min,
    )


def select_reserved_target_node(
    *,
    session: Session,
    db_request: VMRequest,
    reserved_requests: list[VMRequest] | None = None,
    preferred_node: str | None = None,
    current_node: str | None = None,
) -> CurrentPlacementSelection:
    start_at, end_at = _request_window(db_request)
    if current_node is None:
        # 未傳入時以申請目前的落點為準：重排已核准申請時，換節點成本才有
        # 作用；新申請的 assigned_node 已由核准路徑清掉，仍是 None。
        current_node = str(db_request.assigned_node or "").strip() or None
    return select_reserved_target_node_for_request(
        session=session,
        request=_to_placement_request(db_request),
        start_at=start_at,
        end_at=end_at,
        reserved_requests=reserved_requests,
        preferred_node=preferred_node,
        current_node=current_node,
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


def _window_infeasible_plan(
    *,
    window: _WindowFeasibility,
    request: PlacementRequest,
    effective_resource_type: ResourceType,
    resource_type_reason: str,
) -> PlacementPlan:
    """時段內沒有可行節點時的計畫：警告用真實的開始時間點容量判斷。

    用空清單呼叫 ``build_plan`` 會把「沒有節點」誤讀成「沒有登記受管儲存
    池」與「沒有節點有 GPU」，警告內容與實際原因（該時段容量不足）無關。
    """
    remaining = request.instance_count
    warnings = placement_advisor.build_warnings(
        node_capacities=window.start_capacities,
        request=request,
        effective_resource_type=effective_resource_type,
        remaining=remaining,
    )
    if not window.has_managed_storage:
        warnings.append(
            "No managed storage pool is registered, so disk capacity was not "
            "evaluated for this placement."
        )
    return PlacementPlan(
        feasible=False,
        requested_resource_type=request.resource_type,
        effective_resource_type=effective_resource_type,
        resource_type_reason=resource_type_reason,
        assigned_instances=0,
        unassigned_instances=remaining,
        recommended_node=None,
        summary=placement_advisor.build_summary_text(
            request=request,
            placement_decisions=[],
            effective_resource_type=effective_resource_type,
            assigned=0,
            remaining=remaining,
        ),
        rationale=placement_advisor.build_rationale(
            request=request,
            placement_decisions=[],
            effective_resource_type=effective_resource_type,
            node_capacities=window.start_capacities,
        ),
        warnings=warnings,
        placements=[],
        candidate_nodes=[],
    )


def select_reserved_target_node_for_request(
    *,
    session: Session,
    request: PlacementRequest,
    start_at: datetime | None,
    end_at: datetime | None,
    reserved_requests: list[VMRequest] | None = None,
    allow_cohort_optimization: bool = True,
    preferred_node: str | None = None,
    current_node: str | None = None,
) -> CurrentPlacementSelection:
    """依租用時段內的投影容量選點。

    ``preferred_node``：呼叫端已經替整組機器算好的落點（見
    ``_preferred_candidate_sets``）。只在有時段的路徑生效；沒有時段的申請
    沒有整組預檢。``current_node`` 是申請原本的落點，評分時換節點要扣成本。
    """
    # allow_cohort_optimization 已無作用（不再重解整個 cohort），僅為相容既有
    # 呼叫端保留；新程式碼不要再傳。
    del allow_cohort_optimization
    if not start_at or not end_at:
        return _select_current_for_request(
            session=session, request=request, current_node=current_node
        )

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
            plan=_window_infeasible_plan(
                window=window,
                request=request,
                effective_resource_type=effective_resource_type,
                resource_type_reason=resource_type_reason,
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
            ledger_machines=window.plan_ledger_machines,
            current_node=current_node,
            gpu_free_by_node=window.gpu_free_by_node,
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


def _external_fixed_reservations(
    session: Session | None,
    *,
    request: VMRequest,
    exclude_ids: set[uuid.UUID],
) -> list[VMRequest]:
    """與這張申請時段重疊、但不在本次重排清單裡的已核准未建機申請。

    這些申請的落點已固定，選點時要當成預留扣掉；只看本次清單會漏算只與
    某張既有申請重疊、卻與新申請不重疊的預留。沒有 session（測試替身）
    時查不到，回空清單。
    """
    if session is None:
        return []
    start_at, end_at = _request_window(request)
    if not start_at or not end_at:
        return []
    rows = vm_request_repo.get_approved_vm_requests_overlapping_window(
        session=session,
        window_start=start_at,
        window_end=end_at,
    )
    return [
        row
        for row in rows
        if row.id not in exclude_ids
        and getattr(row, "vmid", None) is None
        and str(row.assigned_node or "").strip()
    ]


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
    # 選點前先記下每張申請原本的落點：後面選點要把它當成固定預留（早到的
    # 申請不能搶走晚到的既有申請唯一的節點），選不進去的既有申請也要能
    # 保留原落點。選點過程中會改寫 assigned_node，所以不能事後再讀。
    original_nodes: dict[uuid.UUID, str | None] = {
        item.id: (str(item.assigned_node or "").strip() or None)
        for item in ordered_requests
    }
    cohort_ids = {item.id for item in ordered_requests}
    reserved_so_far: list[VMRequest] = []
    selections: dict[uuid.UUID, CurrentPlacementSelection] = {}

    # 整批重排共用同一份叢集快照：選點迴圈包在 cluster_state_scope 裡，
    # 範圍內第一次選點才讀 PVE，之後的申請重用同一份，避免每張申請各
    # 讀一次卻看到不同快照；全部已建好時迴圈不會呼叫 load_cluster_state，
    # 就不會讀取 PVE。
    with placement_support.cluster_state_scope():
        return _rebuild_reserved_assignments_loop(
            session=session,
            ordered_requests=ordered_requests,
            original_nodes=original_nodes,
            cohort_ids=cohort_ids,
            reserved_so_far=reserved_so_far,
            selections=selections,
        )


def _rebuild_reserved_assignments_loop(
    *,
    session: Session,
    ordered_requests: list[VMRequest],
    original_nodes: dict[uuid.UUID, str | None],
    cohort_ids: set[uuid.UUID],
    reserved_so_far: list[VMRequest],
    selections: dict[uuid.UUID, CurrentPlacementSelection],
) -> dict[uuid.UUID, CurrentPlacementSelection]:
    for index, request in enumerate(ordered_requests):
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
        # 預留清單：已重排的（新落點）＋還沒輪到的既有申請（原落點，當成
        # 固定預留）＋與本申請時段重疊、但不在本次清單的已核准申請。
        reserved_requests: list[VMRequest] = list(reserved_so_far)
        seen_ids = {item.id for item in reserved_requests}
        for later in ordered_requests[index + 1 :]:
            if later.vmid is not None or not original_nodes.get(later.id):
                continue
            if later.id not in seen_ids:
                reserved_requests.append(later)
                seen_ids.add(later.id)
        for external in _external_fixed_reservations(
            session,
            request=request,
            exclude_ids=cohort_ids | {request.id},
        ):
            if external.id not in seen_ids:
                reserved_requests.append(external)
                seen_ids.add(external.id)
        try:
            selection = select_reserved_target_node(
                session=session,
                db_request=request,
                reserved_requests=reserved_requests,
                current_node=original_nodes.get(request.id),
            )
        except ProxmoxError:
            # 選點要查 PVE（例如 GPU mapping 所在的連線）時失敗，既有申請
            # 保留原落點、繼續重排其他申請，不可擋下整批核准；沒有原落點
            # 的新申請照樣往上拋。pending_capacity.CapacityError 不是
            # ProxmoxError，不在此攔。
            original_node = original_nodes.get(request.id)
            if not original_node or request.vmid is not None:
                raise
            logger.error(
                "Keeping original node %s for VM request %s after placement "
                "lookup failed",
                original_node,
                request.id,
                exc_info=True,
            )
            request.assigned_node = original_node
            request.desired_node = original_node
            selections[request.id] = CurrentPlacementSelection(
                node=original_node,
                strategy=request.placement_strategy_used or "",
                plan=PlacementPlan(
                    feasible=False,
                    requested_resource_type=str(request.resource_type),  # type: ignore[arg-type]
                    effective_resource_type=str(request.resource_type),  # type: ignore[arg-type]
                    resource_type_reason="",
                    summary="",
                    recommended_node=original_node,
                ),
            )
            reserved_so_far.append(request)
            continue
        if not selection.node or not selection.plan.feasible:
            original_node = original_nodes.get(request.id)
            if original_node and request.vmid is None:
                # 既有申請原本就有落點：重選失敗（例如它的節點暫時離線、
                # 或範本暫時查不到）不該擋下整批核准，保留原落點繼續。
                # 新申請沒有原落點，仍要明確失敗。
                request.assigned_node = original_node
                request.desired_node = original_node
                selections[request.id] = CurrentPlacementSelection(
                    node=original_node,
                    strategy=selection.strategy,
                    plan=selection.plan,
                )
                reserved_so_far.append(request)
                continue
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
    clone_source_node: str | None = None,
) -> NodeScoreBreakdown | None:
    """把本次申請放上 candidate_node 之後，該節點的投影狀態。

    回傳 None 代表該節點在儲存層面放不下（節點層的可行性已由呼叫端過濾）。
    """
    working = [item.model_copy() for item in projected_baseline]
    node = next((item for item in working if item.node == candidate_node), None)
    if node is None:
        return None

    storage_selection: _StorageSelection | None = None
    if has_managed_storage:
        pools = storage_pools_by_node.get(candidate_node, [])
        if clone_source_node and candidate_node != clone_source_node:
            # 範本克隆到範本節點以外的節點只能放共享儲存，與 build_plan
            # 同一套限制；不套的話預覽會標出核准時永遠不會選的節點。
            pools = [pool for pool in pools if pool.is_shared]
        storage_selection = _select_best_storage_for_request(
            storage_pools=pools,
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

    整段預覽包在 ``cluster_state_scope`` 裡：先算可行節點、再就地選點的
    兩次檢查重用同一份叢集快照，不跨預覽共用。
    """
    with placement_support.cluster_state_scope():
        return _get_preview_node_scores_inner(
            session=session,
            db_request=db_request,
            reserved_requests=reserved_requests,
            selected_node=selected_node,
        )


def _get_preview_node_scores_inner(
    *,
    session: Session,
    db_request: VMRequest,
    reserved_requests: list[VMRequest] | None = None,
    selected_node: str | None = None,
) -> list[NodeScoreBreakdown]:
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

    # 原落點：已建機看實際節點，未建機的已核准申請看目前的 assigned_node；
    # 預覽的換節點成本與選點的 current_node 要用同一份。
    current_node = _provisioned_current_node(db_request) or (
        str(db_request.assigned_node or "").strip() or None
    )
    if selected_node is None:
        selected_node = select_reserved_target_node_for_request(
            session=session,
            request=request,
            start_at=start_at,
            end_at=end_at,
            reserved_requests=reserved_requests,
            current_node=current_node,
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
    clone_source_node = placement_support.template_source_node(request)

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
            clone_source_node=clone_source_node,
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
