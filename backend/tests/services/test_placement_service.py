"""Coverage tests for app.services.vm.placement_service (fake PVE state, no DB)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.domain.placement.models import PlacementTuning, WorkingStoragePool
from app.domain.placement.schemas import NodeCapacity, PlacementRequest
from app.exceptions import ProxmoxError
from app.models import VMRequest, VMRequestStatus
from app.services.vm import pending_capacity, placement_service, placement_support
from app.services.vm.pending_capacity import CapacityError, PendingMachine
from tests.utils.gpu_change_fakes import persist_approved_gpu_move
from tests.utils.placement import placement_pool
from tests.utils.sqlite import sqlite_engine

# env fixture 會把 load_cluster_state 換成回空的替身；模組載入時先存
# 原函式，測 cluster_state_scope 共用快照的測試要還原它、改換底層的
# _load_cluster_state_fresh 來計數。
_REAL_LOAD_CLUSTER_STATE = placement_support.load_cluster_state

GIB = 1024**3
START = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)
END = START + timedelta(hours=2)

TUNING = PlacementTuning(
    reassignment_cost=0.15,
    peak_cpu_margin=1.1,
    peak_memory_margin=1.05,
    loadavg_warn_per_core=0.8,
    loadavg_max_per_core=1.5,
    loadavg_penalty_weight=0.9,
    disk_contention_warn_share=0.7,
    disk_contention_high_share=0.9,
    disk_penalty_weight=0.75,
)


def _node(name: str, **overrides) -> NodeCapacity:
    defaults = dict(
        node=name,
        status="online",
        running_resources=0,
        guest_soft_limit=100,
        total_cpu_cores=32.0,
        allocatable_cpu_cores=16.0,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=32 * GIB,
        total_disk_bytes=2048 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )
    defaults.update(overrides)
    return NodeCapacity(**defaults)


def _vm_request(**overrides) -> VMRequest:
    defaults = dict(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        reason="coverage",
        resource_type="lxc",
        hostname="cov-lxc",
        cores=2,
        memory=2048,
        rootfs_size=8,
        password="encrypted",
        storage="local-lvm",
        environment_type="Test",
        ostemplate="local:vztmpl/debian.tar.zst",
        status=VMRequestStatus.approved,
        start_at=START,
        end_at=END,
        created_at=START - timedelta(days=1),
    )
    defaults.update(overrides)
    return VMRequest(**defaults)


class _Env:
    def __init__(self) -> None:
        self.nodes: list[NodeCapacity] = [_node("pve1"), _node("pve2")]
        self.pools: dict[str, list[WorkingStoragePool]] = {}
        self.managed = False
        self.overlapping: list[VMRequest] = []


@pytest.fixture
def env(monkeypatch) -> _Env:
    state = _Env()
    # 這組測試沒有 DB：其他帳本的待建量另有 test_pending_capacity 測
    monkeypatch.setattr(
        placement_service.pending_capacity,
        "request_external_load",
        lambda _session, **_kw: [],
    )
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        placement_support,
        "build_live_node_capacities",
        lambda **kw: [item.model_copy(deep=True) for item in state.nodes],
    )

    def _pool_state(*, session, node_names):
        return (
            {name: list(state.pools.get(name, [])) for name in node_names},
            state.managed,
        )

    monkeypatch.setattr(placement_support, "build_storage_pool_state", _pool_state)
    monkeypatch.setattr(
        placement_service.placement_policy,
        "get_overcommit_ratios",
        lambda session: (1.0, 1.0),
    )
    monkeypatch.setattr(
        placement_service.placement_policy,
        "get_memory_overcommit_ratio",
        lambda session: 1.0,
    )
    monkeypatch.setattr(
        placement_service.placement_policy,
        "get_placement_tuning",
        lambda *, session: TUNING,
    )
    monkeypatch.setattr(
        placement_service.placement_policy,
        "get_node_priorities",
        lambda session: {"pve1": 1, "pve2": 2},
    )
    monkeypatch.setattr(
        placement_service.placement_policy,
        "get_placement_strategy",
        lambda session: "priority_dominant_share",
    )
    monkeypatch.setattr(
        placement_service.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kw: list(state.overlapping),
    )
    return state


# ---------------------------------------------------------------------------
# current / reserved selection
# ---------------------------------------------------------------------------


def test_select_current_target_node_uses_live_capacity(env) -> None:
    selection = placement_service.select_current_target_node(
        session=None, db_request=_vm_request()
    )
    # 兩台即時容量相同，優先順序 pve1=1、pve2=2，結果是確定的
    assert selection.node == "pve1"
    assert selection.strategy == "priority_dominant_share"
    assert selection.plan.feasible is True


def test_select_reserved_target_node_without_window_uses_current(env) -> None:
    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_vm_request(start_at=None, end_at=None)
    )
    assert selection.plan.feasible is True
    assert selection.node is not None


# ---------------------------------------------------------------------------
# 無期限（沒有結束時間）的申請
# ---------------------------------------------------------------------------


def test_gpu_move_without_selected_pool_is_structured_error_even_with_zero_disk(
    env,
) -> None:
    env.managed = True
    machine = PendingMachine(
        "pve1", 0, 0, 0, "vm", target_storage=None, gpu_move=True
    )

    with pytest.raises(CapacityError):
        placement_service._storage_pool_state_with_machines(
            session=None, node_names=["pve1"], machines=[machine]
        )


def test_persisted_gpu_move_with_approximate_disk_does_not_block_placement(
    monkeypatch,
) -> None:
    engine = sqlite_engine()
    with Session(engine) as session:
        persist_approved_gpu_move(session, monkeypatch, target_node="pve1")
        monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
        # The real default ledger reads the persisted row and keeps its
        # approximate maxdisk instead of requiring an exact-footprint override.
        machines = pending_capacity.request_external_load(session, active_at=START)
        assert len(machines) == 1
        assert machines[0].target_storage == "local-lvm"
        assert machines[0].gpu_move_disk_exact is False
        pools = {"pve1": [placement_pool("local-lvm", total_gb=100, avail_gb=100)]}
        monkeypatch.setattr(
            placement_support,
            "build_storage_pool_state",
            lambda *, session, node_names: (pools, True),
        )
        policy = placement_service.placement_policy
        monkeypatch.setattr(policy, "get_overcommit_ratios", lambda _s: (1.0, 1.0))
        monkeypatch.setattr(
            policy, "get_placement_tuning", lambda *, session: TUNING
        )

        placement_service._storage_pool_state_with_machines(
            session=session, node_names=["pve1"], machines=machines
        )

        assert pools["pve1"][0].avail_gb == 90


# ---------------------------------------------------------------------------
# pinned / rebuild
# ---------------------------------------------------------------------------


def test_rebuild_keeps_provisioned_node_and_raises_on_infeasible(
    monkeypatch,
) -> None:
    provisioned = _vm_request(
        vmid=101, actual_node="pve-live", assigned_node="pve-old", hostname="done"
    )
    blocked = _vm_request(hostname="blocked", start_at=START + timedelta(hours=1))

    def _fake_select(*, session, db_request, reserved_requests, **_kwargs):
        return SimpleNamespace(
            node=None, strategy="s", plan=SimpleNamespace(feasible=False)
        )

    monkeypatch.setattr(placement_service, "select_reserved_target_node", _fake_select)

    with pytest.raises(ValueError, match="No feasible reservation exists") as raised:
        placement_service.rebuild_reserved_assignments(
            session=None, requests=[blocked, provisioned]
        )

    # 審核頁靠 request_id 分辨排不進去的是哪一張申請
    assert isinstance(raised.value, placement_service.NoFeasibleReservationError)
    assert raised.value.request_id == blocked.id
    assert provisioned.assigned_node == "pve-live"
    assert provisioned.desired_node == "pve-live"


# ---------------------------------------------------------------------------
# preview scores
# ---------------------------------------------------------------------------


def test_preview_scores_empty_without_window(env) -> None:
    assert (
        placement_service.get_preview_node_scores(
            session=None, db_request=_vm_request(start_at=None)
        )
        == []
    )


def test_preview_scores_select_node_and_skip_storage_infeasible(env) -> None:
    env.managed = True
    env.pools = {
        "pve1": [placement_pool("vm-only", can_lxc=False)],
        "pve2": [placement_pool("good")],
    }

    breakdowns = placement_service.get_preview_node_scores(
        session=None, db_request=_vm_request()
    )

    assert [item.node for item in breakdowns] == ["pve2"]
    [only] = breakdowns
    assert only.is_selected is True
    assert only.reason == "Selected node"
    assert only.storage_penalty >= 0.0
    assert only.reassignment_cost == 0.0


def test_preview_scores_without_managed_storage_mark_alternatives(env) -> None:
    db_request = _vm_request(vmid=200, actual_node="pve1")

    breakdowns = placement_service.get_preview_node_scores(
        session=None,
        db_request=db_request,
        reserved_requests=[],
        selected_node="pve2",
    )

    by_node = {item.node: item for item in breakdowns}
    assert breakdowns[0].node == "pve2"
    assert by_node["pve2"].is_selected is True
    assert by_node["pve2"].reassignment_cost == round(TUNING.reassignment_cost, 4)
    assert by_node["pve1"].is_selected is False
    assert by_node["pve1"].reason == "Feasible alternative"
    assert by_node["pve1"].reassignment_cost == 0.0
    assert by_node["pve1"].storage_penalty == 0.0


def test_preview_breakdown_returns_none_for_unknown_node() -> None:
    assert (
        placement_service._preview_breakdown_for_node(
            candidate_node="ghost",
            projected_baseline=[_node("pve1")],
            preview_request=_vm_request(),
            request=PlacementRequest(resource_type="lxc", disk_gb=8),
            storage_pools_by_node={},
            has_managed_storage=False,
            disk_overcommit_ratio=1.0,
            tuning=TUNING,
            priorities={},
            current_node=None,
            is_selected=False,
        )
        is None
    )


# ---------------------------------------------------------------------------
# select_best_storage_name
# ---------------------------------------------------------------------------


def test_select_best_storage_name_none_when_no_pool_fits(env) -> None:
    env.managed = True
    env.pools = {"pve1": [placement_pool("vm-only", can_lxc=False)]}
    assert (
        placement_service.select_best_storage_name(
            session=None, node_name="pve1", resource_type="lxc", disk_gb=8
        )
        is None
    )


# ---------------------------------------------------------------------------
# 時段內已核准未建機的預留磁碟要扣儲存區
# ---------------------------------------------------------------------------


def test_reserved_request_disk_blocks_node_with_only_enough_storage(env) -> None:
    env.managed = True
    env.pools = {
        "pve1": [placement_pool("local-lvm", total_gb=100, avail_gb=100)],
        "pve2": [placement_pool("local-lvm", total_gb=100, avail_gb=100)],
    }
    reserved = _vm_request(
        hostname="reserved",
        rootfs_size=80,
        assigned_node="pve1",
    )

    selection = placement_service.select_reserved_target_node(
        session=None,
        db_request=_vm_request(rootfs_size=80),
        reserved_requests=[reserved],
    )

    # pve1 剩 20 GB，放不下 80 GB 的本申請；只看清單非空的話會選 pve1
    assert selection.node == "pve2"


def test_reserved_request_starting_mid_window_blocks_storage(env) -> None:
    env.managed = True
    env.pools = {
        "pve1": [placement_pool("local-lvm", total_gb=100, avail_gb=100)],
        "pve2": [placement_pool("local-lvm", total_gb=100, avail_gb=100)],
    }
    reserved = _vm_request(
        hostname="reserved",
        rootfs_size=80,
        assigned_node="pve1",
        start_at=START + timedelta(hours=1),
        end_at=START + timedelta(hours=2),
    )

    selection = placement_service.select_reserved_target_node(
        session=None,
        db_request=_vm_request(rootfs_size=80),
        reserved_requests=[reserved],
    )

    assert selection.node == "pve2"


# ---------------------------------------------------------------------------
# 不可行警告要用真實容量判斷，不誤稱沒有受管儲存／GPU
# ---------------------------------------------------------------------------


def test_infeasible_window_warnings_do_not_blame_missing_storage(env) -> None:
    env.managed = True
    env.pools = {"pve1": [placement_pool("local-lvm", total_gb=100, avail_gb=100)]}
    env.nodes = [_node("pve1", allocatable_cpu_cores=0.5)]

    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_vm_request()
    )

    assert selection.node is None
    assert selection.plan.feasible is False
    assert not any(
        "No managed storage pool" in warning for warning in selection.plan.warnings
    )


def test_infeasible_gpu_window_warning_uses_real_nodes(env, monkeypatch) -> None:
    env.managed = True
    env.pools = {"pve1": [placement_pool("local-lvm", total_gb=100, avail_gb=100)]}
    env.nodes = [_node("pve1", allocatable_cpu_cores=0.5, gpu_count=1)]
    monkeypatch.setattr(
        placement_support,
        "allowed_gpu_nodes_for_request",
        lambda _request: {"pve1"},
    )

    selection = placement_service.select_reserved_target_node(
        session=None, db_request=_vm_request(gpu_mapping_id="gpu-1")
    )

    assert selection.node is None
    assert not any(
        "No node currently exposes" in warning
        for warning in selection.plan.warnings
    )


# ---------------------------------------------------------------------------
# 換節點成本要真的傳進評分
# ---------------------------------------------------------------------------


def test_current_node_penalty_keeps_request_on_original_node(env) -> None:
    # pve2 較輕微地較好（CPU 餘裕較多）：沒有 current_node 時選 pve2，
    # 有換節點成本時留在原節點 pve1。
    env.nodes = [
        _node("pve1", allocatable_cpu_cores=14.0),
        _node("pve2", allocatable_cpu_cores=16.0),
    ]
    request = placement_service._to_placement_request(_vm_request())

    without_current = placement_service.select_reserved_target_node_for_request(
        session=None,
        request=request,
        start_at=START,
        end_at=END,
        reserved_requests=[],
    )
    with_current = placement_service.select_reserved_target_node_for_request(
        session=None,
        request=request,
        start_at=START,
        end_at=END,
        reserved_requests=[],
        current_node="pve1",
    )

    assert without_current.node == "pve2"
    assert with_current.node == "pve1"


# ---------------------------------------------------------------------------
# 重排要看到只與既有申請重疊的預留，舊申請失敗保留原落點
# ---------------------------------------------------------------------------


def test_rebuild_avoids_fixed_reservation_overlapping_only_old_request(
    env, monkeypatch
) -> None:
    env.nodes = [
        _node("pve1", allocatable_cpu_cores=2.0),
        _node("pve2", allocatable_cpu_cores=2.0),
    ]
    new_request = _vm_request(
        hostname="new", start_at=START, end_at=START + timedelta(hours=2)
    )
    old_request = _vm_request(
        hostname="old",
        start_at=START + timedelta(hours=1),
        end_at=START + timedelta(hours=4),
        assigned_node="pve1",
    )
    external = _vm_request(
        hostname="external",
        start_at=START + timedelta(hours=3),
        end_at=START + timedelta(hours=5),
        assigned_node="pve2",
    )
    master = [old_request, external]

    def _overlapping(*, window_start, window_end, **_kwargs):
        return [
            item
            for item in master
            if item.start_at < window_end
            and (item.end_at is None or item.end_at > window_start)
        ]

    monkeypatch.setattr(
        placement_service.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        _overlapping,
    )

    selections = placement_service.rebuild_reserved_assignments(
        session=object(), requests=[old_request, new_request]
    )

    # 新申請與外部預留不重疊，但既有申請與它重疊：新申請不能搶 pve1，
    # 既有申請留在 pve1，外部預留的 pve2 不被踩到。
    assert selections[new_request.id].node == "pve2"
    assert selections[old_request.id].node == "pve1"


def test_rebuild_keeps_old_request_on_original_when_reselection_infeasible(
    monkeypatch,
) -> None:
    def _fake_select(*, db_request, reserved_requests, **_kwargs):
        if db_request.hostname == "old":
            return SimpleNamespace(
                node=None, strategy="s", plan=SimpleNamespace(feasible=False)
            )
        return SimpleNamespace(
            node="pve1", strategy="s", plan=SimpleNamespace(feasible=True)
        )

    monkeypatch.setattr(
        placement_service, "select_reserved_target_node", _fake_select
    )
    old = _vm_request(hostname="old", assigned_node="pve-old")
    new = _vm_request(
        hostname="new", start_at=START + timedelta(hours=1), assigned_node=None
    )

    selections = placement_service.rebuild_reserved_assignments(
        session=None, requests=[new, old]
    )

    assert selections[old.id].node == "pve-old"
    assert old.assigned_node == "pve-old"
    assert old.desired_node == "pve-old"
    assert selections[new.id].node == "pve1"


def test_rebuild_external_reservation_blocks_only_move_for_old_request(
    env, monkeypatch
) -> None:
    """外部預留只與既有申請重疊：新申請先選到 pve3 佔滿 1–2 時段，
    既有申請留在 pve1 放不下、pve2 只剩外部預留的時段、pve3 被新申請佔住，
    沒有外部預留時既有申請會被搬到 pve2。"""
    env.nodes = [
        _node("pve1", allocatable_cpu_cores=0.5),
        _node("pve2", allocatable_cpu_cores=2.0),
        _node("pve3", allocatable_cpu_cores=2.0),
    ]
    monkeypatch.setattr(
        placement_service.placement_policy,
        "get_node_priorities",
        lambda session: {"pve1": 3, "pve2": 2, "pve3": 1},
    )
    old_request = _vm_request(
        hostname="old",
        start_at=START + timedelta(hours=1),
        end_at=START + timedelta(hours=4),
        assigned_node="pve1",
    )
    external = _vm_request(
        hostname="external",
        start_at=START + timedelta(hours=3),
        end_at=START + timedelta(hours=5),
        assigned_node="pve2",
    )
    new_request = _vm_request(
        hostname="new", start_at=START, end_at=START + timedelta(hours=2)
    )
    env.overlapping = [external]

    selections = placement_service.rebuild_reserved_assignments(
        session=object(), requests=[new_request, old_request]
    )

    assert selections[new_request.id].node == "pve3"
    # pve1 放不下、pve2 被外部預留佔住、pve3 被新申請佔住：保留原落點
    assert selections[old_request.id].node == "pve1"
    assert old_request.assigned_node == "pve1"


def test_rebuild_keeps_old_request_when_placement_lookup_raises_proxmox(
    monkeypatch,
) -> None:
    def _fake_select(*, db_request, reserved_requests, **_kwargs):
        if db_request.hostname == "old":
            raise ProxmoxError("gpu mapping connection offline")
        return SimpleNamespace(
            node="pve1", strategy="s", plan=SimpleNamespace(feasible=True)
        )

    monkeypatch.setattr(placement_service, "select_reserved_target_node", _fake_select)
    old = _vm_request(
        hostname="old",
        start_at=START,
        end_at=START + timedelta(hours=2),
        assigned_node="pve-old",
    )
    new = _vm_request(
        hostname="new",
        start_at=START + timedelta(hours=1),
        end_at=START + timedelta(hours=3),
    )

    selections = placement_service.rebuild_reserved_assignments(
        session=None, requests=[new, old]
    )

    assert selections[old.id].node == "pve-old"
    assert old.assigned_node == "pve-old"
    assert old.desired_node == "pve-old"
    assert selections[new.id].node == "pve1"


def test_rebuild_propagates_proxmox_error_for_new_request(monkeypatch) -> None:
    def _fake_select(*, db_request, reserved_requests, **_kwargs):
        raise ProxmoxError("gpu mapping connection offline")

    monkeypatch.setattr(placement_service, "select_reserved_target_node", _fake_select)
    new = _vm_request(hostname="new")

    with pytest.raises(ProxmoxError):
        placement_service.rebuild_reserved_assignments(
            session=None, requests=[new]
        )


def test_rebuild_propagates_capacity_error_for_old_request(monkeypatch) -> None:
    def _fake_select(*, db_request, reserved_requests, **_kwargs):
        raise CapacityError("reserved storage pool is full")

    monkeypatch.setattr(placement_service, "select_reserved_target_node", _fake_select)
    old = _vm_request(hostname="old", assigned_node="pve-old")

    with pytest.raises(CapacityError):
        placement_service.rebuild_reserved_assignments(
            session=None, requests=[old]
        )


# ---------------------------------------------------------------------------
# 預覽要套用跨節點克隆只能放共享儲存的限制
# ---------------------------------------------------------------------------


def test_preview_breakdown_shared_only_for_clone_to_other_node() -> None:
    base = dict(
        candidate_node="pve2",
        projected_baseline=[_node("pve1"), _node("pve2")],
        preview_request=_vm_request(),
        request=PlacementRequest(resource_type="vm", disk_gb=8),
        has_managed_storage=True,
        disk_overcommit_ratio=1.0,
        tuning=TUNING,
        priorities={},
        current_node=None,
        is_selected=False,
        clone_source_node="pve1",
    )

    assert (
        placement_service._preview_breakdown_for_node(
            **base,
            storage_pools_by_node={"pve2": [placement_pool("local", is_shared=False)]},
        )
        is None
    )
    assert (
        placement_service._preview_breakdown_for_node(
            **base,
            storage_pools_by_node={"pve2": [placement_pool("ceph", is_shared=True)]},
        )
        is not None
    )


# ---------------------------------------------------------------------------
# GPU 逐 mapping 名額：逐檢查點、只看當下生效的預留
# ---------------------------------------------------------------------------


def _patch_gpu_free(monkeypatch, capacities: dict[str, int]) -> None:
    """假的 free_slots_by_node：名額 = 容量 − 傳入的未建機預留數。

    呼叫端必須傳入檢查點當下生效的預留清單（unbuilt_requests），沒傳就
    讓測試失敗，證明沒有再用整個時段查資料庫。
    """

    def _free(mapping_id, **kwargs):
        unbuilt = kwargs.get("unbuilt_requests")
        assert unbuilt is not None
        return {
            node: max(
                0,
                total
                - sum(
                    1
                    for item in unbuilt
                    if str(getattr(item, "assigned_node", "") or "") == node
                ),
            )
            for node, total in capacities.items()
        }

    monkeypatch.setattr(
        placement_support.gpu_assignment_service, "free_slots_by_node", _free
    )
    monkeypatch.setattr(
        placement_support.gpu_service,
        "get_gpu_node_counts",
        lambda mapping_id=None, **_kw: dict(capacities)
        if mapping_id == "gpu-a"
        else {},
    )


def test_gpu_window_non_overlapping_reservations_do_not_stack(env, monkeypatch) -> None:
    # pve1 的 gpu-a 有 2 個名額，前後兩筆預約不重疊：任何時刻只佔 1 個，
    # 新申請佔這兩小時仍放得下，不可把兩筆加總成 2 個。
    env.nodes = [_node("pve1", gpu_count=2, allocatable_gpu_slots=2)]
    _patch_gpu_free(monkeypatch, {"pve1": 2})
    first = _vm_request(
        hostname="first",
        gpu_mapping_id="gpu-a",
        assigned_node="pve1",
        start_at=START,
        end_at=START + timedelta(hours=1),
    )
    second = _vm_request(
        hostname="second",
        gpu_mapping_id="gpu-a",
        assigned_node="pve1",
        start_at=START + timedelta(hours=1),
        end_at=START + timedelta(hours=2),
    )

    selection = placement_service.select_reserved_target_node(
        session=object(),
        db_request=_vm_request(gpu_mapping_id="gpu-a"),
        reserved_requests=[first, second],
    )

    assert selection.node == "pve1"
    assert selection.plan.feasible is True


def test_gpu_free_calls_once_per_connection(env, monkeypatch) -> None:
    # free_slots_by_node 一次回傳整條連線的節點，結果裡已有的節點不再重查。
    env.nodes = [
        _node("pve1", gpu_count=1, allocatable_gpu_slots=1),
        _node("pve2", gpu_count=1, allocatable_gpu_slots=1),
    ]
    calls: list[str] = []

    def _free(mapping_id, **kwargs):
        calls.append(kwargs["node"])
        return {"pve1": 1, "pve2": 1}

    monkeypatch.setattr(
        placement_support.gpu_assignment_service, "free_slots_by_node", _free
    )
    monkeypatch.setattr(
        placement_support.gpu_service,
        "get_gpu_node_counts",
        lambda mapping_id=None, **_kw: {"pve1": 1, "pve2": 1},
    )

    selection = placement_service.select_reserved_target_node(
        session=object(),
        db_request=_vm_request(gpu_mapping_id="gpu-a"),
        reserved_requests=[],
    )

    assert selection.node is not None
    assert calls == ["pve1"]


def test_gpu_window_rejects_second_request_for_same_mapping(env, monkeypatch) -> None:
    # pve1 有 gpu-a、gpu-b 各 1 個名額（總量 2），但 gpu-a 已被預留：
    # 只看總量會通過，逐 mapping 檢查要拒絕第二張指定 gpu-a 的申請。
    env.nodes = [_node("pve1", gpu_count=2, allocatable_gpu_slots=2)]
    _patch_gpu_free(monkeypatch, {"pve1": 1})
    reserved = _vm_request(
        hostname="reserved", gpu_mapping_id="gpu-a", assigned_node="pve1"
    )

    selection = placement_service.select_reserved_target_node(
        session=object(),
        db_request=_vm_request(gpu_mapping_id="gpu-a"),
        reserved_requests=[reserved],
    )

    assert selection.node is None
    assert selection.plan.feasible is False


# ---------------------------------------------------------------------------
# rebuild 共用同一份叢集快照
# ---------------------------------------------------------------------------


def test_rebuild_reads_cluster_state_once_for_three_requests(
    env, monkeypatch
) -> None:
    fetch_count = 0

    def _fresh():
        nonlocal fetch_count
        fetch_count += 1
        return [], []

    monkeypatch.setattr(
        placement_support, "load_cluster_state", _REAL_LOAD_CLUSTER_STATE
    )
    monkeypatch.setattr(placement_support, "_load_cluster_state_fresh", _fresh)

    requests = [
        _vm_request(
            hostname=f"rebuild-{index}",
            start_at=START + timedelta(hours=index),
            end_at=START + timedelta(hours=index + 1),
        )
        for index in range(3)
    ]

    selections = placement_service.rebuild_reserved_assignments(
        session=None, requests=requests
    )

    assert len(selections) == 3
    assert all(selection.node is not None for selection in selections.values())
    # 三張申請的選點都重用範圍內第一次讀到的快照，不各讀一次 PVE
    assert fetch_count == 1


# ---------------------------------------------------------------------------
# 單一選點共用同一份叢集快照
# ---------------------------------------------------------------------------


def _patch_cluster_fetch_counting(monkeypatch) -> dict[str, int]:
    """還原真的 ``load_cluster_state``，改換底層抓取來計數。

    ``request_external_load`` 的替身模擬 ``approved_spec_change_machines``：
    要找已核准未套用規格調整的機器所在節點，必須先抓一次叢集快照。
    於是單一選點在 ``_external_load`` 與 ``_live_capacities`` 各抓一次，
    除非整段決策包在 ``cluster_state_scope`` 裡。
    """
    fetch_count = {"count": 0}

    def _fresh():
        fetch_count["count"] += 1
        return [], []

    monkeypatch.setattr(
        placement_support, "load_cluster_state", _REAL_LOAD_CLUSTER_STATE
    )
    monkeypatch.setattr(placement_support, "_load_cluster_state_fresh", _fresh)

    def _external_load(_session, *, active_at):
        placement_support.load_cluster_state()
        return []

    monkeypatch.setattr(
        placement_service.pending_capacity, "request_external_load", _external_load
    )
    return fetch_count


def test_single_selection_loads_cluster_state_once(env, monkeypatch) -> None:
    fetch_count = _patch_cluster_fetch_counting(monkeypatch)

    selection = placement_service.select_current_target_node(
        session=None, db_request=_vm_request()
    )

    assert selection.node == "pve1"
    assert fetch_count["count"] == 1
    # 下一次決策不共用上一次的快照，仍要重新抓
    placement_service.select_current_target_node(
        session=None, db_request=_vm_request()
    )
    assert fetch_count["count"] == 2


def test_feasible_nodes_over_window_loads_cluster_state_once(env, monkeypatch) -> None:
    fetch_count = _patch_cluster_fetch_counting(monkeypatch)

    window = placement_service._feasible_nodes_over_window(
        session=None,
        request=placement_service._to_placement_request(_vm_request()),
        start_at=START,
        end_at=END,
        reserved_requests=[],
    )

    assert window.feasible_nodes == {"pve1", "pve2"}
    assert fetch_count["count"] == 1
