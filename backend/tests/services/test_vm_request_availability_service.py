"""Coverage tests for app.services.vm.vm_request_availability_service (no DB/PVE)."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.domain.placement.models import PlacementTuning
from app.domain.placement.schemas import NodeCapacity, PlacementRequest
from app.exceptions import BadRequestError, NotFoundError
from app.models.vm_request import VMRequest, VMRequestStatus
from app.schemas.vm_request import (
    VMRequestAvailabilityRequest,
    VMRequestAvailabilitySlot,
    VMRequestWindowAvailabilityRequest,
)
from app.services.vm import vm_request_availability_service as svc
from tests.utils.placement import placement_pool

GIB = 1024**3

# 固定月曆的現在時刻（台北時間上午 9 點）：days=1 時仍有剩下的時段，
# 測試結果不依賴執行時刻。若用即時現在時間，台北時間 23 點之後
# days=1 的時段會全部落在今天之前，月曆變成零格。
_FROZEN_NOW_UTC = datetime(2026, 9, 2, 1, 0, tzinfo=UTC)


def _frozen_datetime_class(frozen: datetime):
    """回傳 now() 永遠是 ``frozen`` 的 datetime 子類別。"""

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen.replace(tzinfo=None)
            return frozen.astimezone(tz)

    return _FrozenDatetime


def _freeze_now(monkeypatch) -> None:
    monkeypatch.setattr(svc, "datetime", _frozen_datetime_class(_FROZEN_NOW_UTC))


@pytest.fixture(autouse=True)
def _freeze_availability_now(monkeypatch) -> None:
    _freeze_now(monkeypatch)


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


def _capacity(node: str = "pve-a", cpu: float = 10.0, **overrides) -> NodeCapacity:
    defaults = dict(
        node=node,
        status="online",
        candidate=True,
        running_resources=0,
        guest_soft_limit=16,
        total_cpu_cores=16,
        allocatable_cpu_cores=cpu,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=40 * GIB,
        total_disk_bytes=1000 * GIB,
        allocatable_disk_bytes=700 * GIB,
    )
    defaults.update(overrides)
    return NodeCapacity(**defaults)


def _patch_empty_ledger(monkeypatch) -> None:
    """月曆現在以班級結束時間分段，帳本來源是三支查詢加班級清單。"""
    monkeypatch.setattr(
        svc.pending_capacity, "class_reservation_machines", lambda _s, **_k: []
    )
    monkeypatch.setattr(
        svc.pending_capacity, "approved_spec_change_machines", lambda _s, **_k: []
    )
    monkeypatch.setattr(
        svc.pending_capacity, "approved_gpu_change_machines", lambda _s, **_k: []
    )
    monkeypatch.setattr(svc, "_classes_with_reservations", lambda _s: [])


def _lxc_request(**overrides) -> PlacementRequest:
    defaults = dict(resource_type="lxc", cpu_cores=2, memory_mb=2048, disk_gb=8)
    defaults.update(overrides)
    return PlacementRequest(**defaults)


def _fit(**overrides):
    kwargs = dict(
        request=_lxc_request(),
        effective_resource_type="lxc",
        adjusted_nodes=[_capacity()],
        storage_pools_by_node={},
        has_managed_storage=False,
        disk_overcommit_ratio=1.0,
        tuning=TUNING,
    )
    kwargs.update(overrides)
    return svc._lightweight_fit_nodes(**kwargs)


# ---------------------------------------------------------------------------
# assess_existing_request / window validation
# ---------------------------------------------------------------------------


def test_assess_existing_request_missing_raises_not_found(monkeypatch) -> None:
    monkeypatch.setattr(svc.vm_request_repo, "get_vm_request_by_id", lambda **kw: None)
    with pytest.raises(NotFoundError):
        svc.assess_existing_request(
            session=None,
            request_id=uuid.uuid4(),
            current_user=SimpleNamespace(),
            days=7,
            timezone="Asia/Taipei",
        )


def test_validate_request_window_requires_both_ends() -> None:
    with pytest.raises(BadRequestError):
        svc.validate_request_window(
            session=None,
            current_user=None,
            request_in=SimpleNamespace(start_at=None, end_at=_FROZEN_NOW_UTC),
        )


def test_validate_request_window_rejects_end_before_start() -> None:
    now = _FROZEN_NOW_UTC
    with pytest.raises(BadRequestError):
        svc.validate_request_window(
            session=None,
            current_user=None,
            request_in=SimpleNamespace(start_at=now, end_at=now),
        )


def _window_request(start: datetime, end: datetime, **overrides):
    defaults = dict(resource_type="lxc", rootfs_size=8, start_at=start, end_at=end)
    defaults.update(overrides)
    return VMRequestWindowAvailabilityRequest(**defaults)


def test_assess_request_window_rejects_end_before_start() -> None:
    now = _FROZEN_NOW_UTC + timedelta(hours=1)
    with pytest.raises(BadRequestError):
        svc.assess_request_window(
            session=None, current_user=None, request_in=_window_request(now, now)
        )


def test_assess_request_window_requires_both_ends(monkeypatch) -> None:
    now = _FROZEN_NOW_UTC + timedelta(hours=1)
    monkeypatch.setattr(svc, "normalize_datetime", lambda value: None)
    with pytest.raises(BadRequestError):
        svc.assess_request_window(
            session=None,
            current_user=None,
            request_in=_window_request(now, now + timedelta(hours=1)),
        )


def test_assess_request_window_quick_template_long_window(monkeypatch) -> None:
    start = _FROZEN_NOW_UTC.replace(microsecond=0) + timedelta(hours=1)
    end = start + timedelta(days=31, minutes=30)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node_for_request",
        lambda **kw: SimpleNamespace(
            node="pve-a",
            strategy="priority_dominant_share",
            plan=SimpleNamespace(feasible=True, warnings=["w1"], summary="ok"),
        ),
    )

    response = svc.assess_request_window(
        session=None,
        current_user=None,
        request_in=_window_request(start, end, mode="quick_template"),
    )

    assert response.status == "limited"
    assert response.feasible is True
    # 31 天又 30 分鐘：不足一小時的部分進位
    assert response.duration_hours == 31 * 24 + 1
    assert response.warnings[0] == "w1"
    assert len(response.warnings) == 2
    assert response.selected_node == "pve-a"


# ---------------------------------------------------------------------------
# 無期限（沒有結束時間）的時段
# ---------------------------------------------------------------------------


def _capture_selection(monkeypatch) -> dict:
    captured: dict = {}

    def fake_select(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            node="pve-a",
            strategy="priority_dominant_share",
            plan=SimpleNamespace(feasible=True, warnings=[], summary="ok"),
        )

    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node_for_request",
        fake_select,
    )
    return captured


def test_validate_request_window_open_ended_needs_opt_in(monkeypatch) -> None:
    start = _FROZEN_NOW_UTC + timedelta(hours=1)
    request_in = SimpleNamespace(
        resource_type="lxc",
        cores=2,
        memory=2048,
        disk_size=None,
        rootfs_size=8,
        gpu_mapping_id=None,
        ostemplate=None,
        template_id=555,
        start_at=start,
        end_at=None,
    )
    captured = _capture_selection(monkeypatch)

    with pytest.raises(BadRequestError):
        svc.validate_request_window(
            session=None, current_user=None, request_in=request_in
        )
    assert captured == {}

    svc.validate_request_window(
        session=None, current_user=None, request_in=request_in, allow_open_ended=True
    )
    # 從開始時間起一直佔著：迄點是開始時間往後十年
    assert captured["start_at"] == start
    assert captured["end_at"] == start + timedelta(days=3650)


def test_validate_request_window_carries_gpu_profile_and_window(monkeypatch) -> None:
    start = _FROZEN_NOW_UTC + timedelta(hours=1)
    request_in = SimpleNamespace(
        resource_type="lxc",
        cores=2,
        memory=2048,
        disk_size=None,
        rootfs_size=8,
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
        ostemplate=None,
        template_id=None,
        start_at=start,
        end_at=start + timedelta(hours=3),
    )
    captured = _capture_selection(monkeypatch)
    svc.validate_request_window(session=None, current_user=None, request_in=request_in)
    assert captured["request"].gpu_mapping_id == "gpu-a"
    assert captured["request"].gpu_mdev_profile == "nvidia-1436"
    assert captured["request"].window_start == start
    assert captured["request"].window_end == start + timedelta(hours=3)


def test_assess_request_window_carries_window(monkeypatch) -> None:
    start = _FROZEN_NOW_UTC.replace(microsecond=0) + timedelta(hours=1)
    end = start + timedelta(hours=3)
    captured = _capture_selection(monkeypatch)
    svc.assess_request_window(
        session=None,
        current_user=None,
        request_in=_window_request(start, end, gpu_mapping_id="gpu-a"),
    )
    assert captured["request"].gpu_mapping_id == "gpu-a"
    assert captured["request"].window_start == start
    assert captured["request"].window_end == end


def test_availability_request_carries_gpu_profile_from_schema() -> None:
    """月曆請求帶的 vGPU 規格要直接進選點請求，不必經顯式參數補送。"""
    request_in = VMRequestAvailabilityRequest(
        resource_type="vm",
        gpu_mapping_id="gpu-a",
        gpu_mdev_profile="nvidia-1436",
    )
    placement_request = svc._to_placement_request(request_in)
    assert placement_request.gpu_mapping_id == "gpu-a"
    assert placement_request.gpu_mdev_profile == "nvidia-1436"

    plain = svc._to_placement_request(
        VMRequestAvailabilityRequest(resource_type="vm", gpu_mapping_id="gpu-a")
    )
    assert plain.gpu_mdev_profile is None


def test_availability_schemas_reject_overlong_gpu_profile() -> None:
    """規格長度上限與建立申請單的同名欄位相同（64 字元）。"""
    with pytest.raises(ValidationError):
        VMRequestAvailabilityRequest(gpu_mdev_profile="n" * 65)
    with pytest.raises(ValidationError):
        VMRequestWindowAvailabilityRequest(
            start_at=_FROZEN_NOW_UTC, gpu_mdev_profile="n" * 65
        )


def test_assess_request_window_carries_gpu_profile(monkeypatch) -> None:
    start = _FROZEN_NOW_UTC.replace(microsecond=0) + timedelta(hours=1)
    end = start + timedelta(hours=3)
    captured = _capture_selection(monkeypatch)
    svc.assess_request_window(
        session=None,
        current_user=None,
        request_in=_window_request(
            start,
            end,
            gpu_mapping_id="gpu-a",
            gpu_mdev_profile="nvidia-1436",
        ),
    )
    assert captured["request"].gpu_mapping_id == "gpu-a"
    assert captured["request"].gpu_mdev_profile == "nvidia-1436"


def test_assess_request_window_open_ended(monkeypatch) -> None:
    start = _FROZEN_NOW_UTC.replace(microsecond=0) + timedelta(hours=1)
    captured = _capture_selection(monkeypatch)

    response = svc.assess_request_window(
        session=None,
        current_user=None,
        request_in=VMRequestWindowAvailabilityRequest(
            resource_type="lxc", rootfs_size=8, start_at=start, mode="scheduled"
        ),
    )

    assert captured["end_at"] == start + timedelta(days=3650)
    assert response.feasible is True
    assert response.open_ended is True
    assert response.end_at is None
    assert (response.duration_hours, response.duration_days) == (0, 0)
    # 長期佔用：提醒審核時確認
    assert response.status == "limited"
    assert len(response.warnings) == 1


# ---------------------------------------------------------------------------
# calendar: slot without reserved timeline entry
# ---------------------------------------------------------------------------


def test_assess_existing_request_passes_its_own_id_as_exclusion(
    monkeypatch,
) -> None:
    """查詢既有申請時要排除自己，否則已核准未建機的申請會扣掉自己的容量
    再判斷放不放得下。"""
    request_id = uuid.uuid4()
    db_request = SimpleNamespace(
        id=request_id,
        user_id=uuid.uuid4(),
        user=SimpleNamespace(role=svc.UserRole("student")),
        resource_type="lxc",
        cores=2,
        memory=2048,
        disk_size=None,
        rootfs_size=8,
        gpu_mapping_id=None,
        ostemplate=None,
        template_id=None,
        hostname="box",
    )
    monkeypatch.setattr(
        svc.vm_request_repo, "get_vm_request_by_id", lambda **kw: db_request
    )
    monkeypatch.setattr(svc, "require_vm_request_access", lambda *a, **k: None)
    captured = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "response"

    monkeypatch.setattr(svc, "_build_availability_response", fake_build)
    result = svc.assess_existing_request(
        session=None,
        request_id=request_id,
        current_user=SimpleNamespace(),
        days=7,
        timezone="Asia/Taipei",
    )
    assert result == "response"
    assert captured["exclude_request_id"] == request_id


def test_assess_existing_request_carries_stored_spec(monkeypatch) -> None:
    """既有申請的核數、記憶體與磁碟要原樣帶進可用性計算，不能寫死預設值；
    主機名稱也要當作節點快照的 stack_label。"""
    request_id = uuid.uuid4()
    db_request = SimpleNamespace(
        id=request_id,
        user_id=uuid.uuid4(),
        user=SimpleNamespace(role=svc.UserRole("student")),
        resource_type="lxc",
        cores=2,
        memory=2048,
        disk_size=None,
        rootfs_size=16,
        gpu_mapping_id=None,
        gpu_mdev_profile=None,
        ostemplate="local:vztmpl/debian-12-standard.tar.zst",
        template_id=None,
        hostname="class-project-box",
    )
    monkeypatch.setattr(
        svc.vm_request_repo, "get_vm_request_by_id", lambda **kw: db_request
    )
    monkeypatch.setattr(svc, "require_vm_request_access", lambda *a, **k: None)
    captured: dict = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "response"

    monkeypatch.setattr(svc, "_build_availability_response", fake_build)
    result = svc.assess_existing_request(
        session=None,
        request_id=request_id,
        current_user=SimpleNamespace(role=svc.UserRole("student")),
        days=7,
        timezone="Asia/Taipei",
    )
    assert result == "response"
    source_request = captured["source_request"]
    assert source_request.resource_type == "lxc"
    assert source_request.cores == 2
    assert source_request.memory == 2048
    assert source_request.rootfs_size == 16
    assert source_request.disk_size is None
    assert source_request.ostemplate == "local:vztmpl/debian-12-standard.tar.zst"
    assert captured["stack_label"] == "class-project-box"
    assert captured["role"] == svc.UserRole("student")
    # 再往下轉成選點請求時，LXC 的磁碟仍應是 rootfs_size 的 16 GB。
    placement_request = svc._to_placement_request(source_request)
    assert placement_request.cpu_cores == 2
    assert placement_request.memory_mb == 2048
    assert placement_request.disk_gb == 16
    assert placement_request.resource_type == "lxc"
    assert placement_request.ostemplate == "local:vztmpl/debian-12-standard.tar.zst"


def test_build_availability_response_excludes_request_from_reservations(
    monkeypatch,
) -> None:
    """帶 exclude_request_id 時，重疊名單裡的自己不進 timeline。"""
    own_id = uuid.uuid4()
    other_id = uuid.uuid4()
    own = SimpleNamespace(id=own_id)
    other = SimpleNamespace(id=other_id)
    _patch_empty_ledger(monkeypatch)
    monkeypatch.setattr(svc.placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        svc.placement_support,
        "build_live_node_capacities",
        lambda **kwargs: [_capacity()],
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_overcommit_ratios",
        lambda session: (1.0, 1.0),
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_memory_overcommit_ratio",
        lambda session: 1.0,
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_placement_strategy",
        lambda session: "balanced",
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_node_priorities", lambda session: {}
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "_build_storage_pool_state",
        lambda **kwargs: ({}, False),
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_placement_tuning", lambda **kwargs: None
    )
    monkeypatch.setattr(
        svc.placement_support, "allowed_gpu_nodes_for_request", lambda request: None
    )
    monkeypatch.setattr(
        svc.placement_support,
        "allowed_affinity_nodes_for_request",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        svc,
        "_load_hourly_demand_profile",
        lambda **kwargs: dict.fromkeys(range(24), 0.0),
    )
    monkeypatch.setattr(svc, "_pending_pressure_ratio", lambda **kwargs: 0.0)
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [own, other],
    )
    captured = {}

    def fake_timeline(**kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(svc, "_build_reserved_capacity_timeline", fake_timeline)
    svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="lxc", rootfs_size=8, days=2, detail=False
        ),
        role=svc.UserRole("student"),
        stack_label="Requested LXC",
        exclude_request_id=own_id,
    )
    assert captured["reserved_requests"] == [other]


# ---------------------------------------------------------------------------
# reserved capacity timeline
# ---------------------------------------------------------------------------


def _reservation(start, end, node="pve-a") -> VMRequest:
    return VMRequest(
        user_id=uuid.uuid4(),
        reason="test",
        resource_type="lxc",
        hostname="box",
        password="x",
        cores=2,
        memory=1024,
        rootfs_size=8,
        start_at=start,
        end_at=end,
        assigned_node=node,
    )


def test_reserved_timeline_skips_incomplete_out_of_range_and_unknown_nodes() -> None:
    base = datetime(2026, 9, 2, 0, tzinfo=UTC)
    starts = [base + timedelta(hours=i) for i in range(4)]
    reserved = [
        _reservation(starts[0], starts[2], node=""),  # 沒有指派節點
        _reservation(base + timedelta(days=5), base + timedelta(days=6)),  # 超出範圍
        _reservation(starts[2], starts[2]),  # 零長度
        _reservation(starts[1], starts[3], node="ghost"),  # 不在 baseline 的節點
    ]

    timeline = svc._build_reserved_capacity_timeline(
        baseline_capacities=[_capacity()],
        reserved_requests=reserved,
        slot_starts=starts,
    )

    assert all(timeline[s][0].allocatable_cpu_cores == 10.0 for s in starts)


# ---------------------------------------------------------------------------
# lite fit
# ---------------------------------------------------------------------------


def test_lightweight_fit_managed_storage_without_tuning_skips_nodes() -> None:
    assert (
        _fit(
            storage_pools_by_node={"pve-a": [placement_pool("good")]},
            has_managed_storage=True,
            tuning=None,
        )
        == []
    )


def test_lightweight_fit_reserves_storage_pool() -> None:
    # 每台要 12 GB、池子只有 20 GB：第一台放下後第二台就該被扣量擋下，
    # 拿掉 reserve_storage_pool 時第二台仍會被誤判放得下
    pools = {"pve-a": [placement_pool("good", avail_gb=20.0, total_gb=20.0)]}
    placed = _fit(
        request=_lxc_request(disk_gb=12, instance_count=2),
        storage_pools_by_node=pools,
        has_managed_storage=True,
    )
    assert placed == ["pve-a"]
    # 原始池子是深拷貝出去用的，不能被改動
    assert pools["pve-a"][0].avail_gb == 20.0


def _lite_slot(**overrides):
    start = datetime(2026, 9, 2, 10, tzinfo=UTC)
    kwargs = dict(
        request=_lxc_request(instance_count=2),
        effective_resource_type="lxc",
        adjusted_nodes=[_capacity()],
        storage_pools_by_node={},
        has_managed_storage=False,
        disk_overcommit_ratio=1.0,
        tuning=TUNING,
        slot_start=start,
        slot_end=start + timedelta(hours=1),
        demand_ratio=0.1,
        pending_pressure=0.0,
        placement_strategy="balanced",
    )
    kwargs.update(overrides)
    return svc._lite_slot_from_capacities(**kwargs)


def test_lite_slot_partial_is_limited_with_pressure_reason() -> None:
    slot = _lite_slot(adjusted_nodes=[_capacity(cpu=3.0)])
    assert slot.status == "limited"
    assert slot.label == "Limited"
    assert slot.feasible is False
    assert len(slot.reasons) == 2
    assert slot.target_node == "pve-a"


def test_lite_slot_unavailable_without_any_node() -> None:
    slot = _lite_slot(adjusted_nodes=[_capacity(cpu=1.0)])
    assert slot.status == "unavailable"
    assert slot.label == "Unavailable"
    assert slot.target_node is None


# ---------------------------------------------------------------------------
# 節點可行性、推薦時段、詳細資訊存取與月曆預留扣帳
# ---------------------------------------------------------------------------


def test_lightweight_fit_only_shared_pools_on_non_source_nodes(monkeypatch) -> None:
    """範本在 pve-a、pve-a 放不下時，pve-b 只有本機儲存不算可行（跨節點
    克隆只能放共享儲存）；pve-b 有共享池或 pve-a 本身放得下時才算。"""
    monkeypatch.setattr(
        svc.placement_support, "template_source_node", lambda request: "pve-a"
    )
    monkeypatch.setattr(
        svc.placement_support,
        "allowed_template_nodes_for_request",
        lambda request: None,
    )
    vm_request = PlacementRequest(
        resource_type="vm", cpu_cores=2, memory_mb=2048, disk_gb=8, template_vmid=101
    )
    nodes = [_capacity(node="pve-a", cpu=1.0), _capacity(node="pve-b", cpu=10.0)]

    assert (
        _fit(
            request=vm_request,
            adjusted_nodes=nodes,
            storage_pools_by_node={
                "pve-a": [placement_pool("local-a")],
                "pve-b": [placement_pool("local-b")],
            },
            has_managed_storage=True,
        )
        == []
    )
    assert _fit(
        request=vm_request,
        adjusted_nodes=nodes,
        storage_pools_by_node={
            "pve-a": [placement_pool("local-a")],
            "pve-b": [placement_pool("shared", is_shared=True)],
        },
        has_managed_storage=True,
    ) == ["pve-b"]
    # 範本節點本身可以放本機儲存
    assert _fit(
        request=vm_request,
        adjusted_nodes=[_capacity(node="pve-a", cpu=10.0)],
        storage_pools_by_node={"pve-a": [placement_pool("local-a")]},
        has_managed_storage=True,
    ) == ["pve-a"]


def _availability_slot(
    hour: int, status: str, feasible: bool
) -> VMRequestAvailabilitySlot:
    start = datetime(2026, 9, 2, hour, tzinfo=UTC)
    return VMRequestAvailabilitySlot(
        start_at=start,
        end_at=start + timedelta(hours=1),
        date=start.date(),
        hour=hour,
        within_policy=True,
        feasible=feasible,
        status=status,  # type: ignore[arg-type]
        label=status,
        summary=status,
    )


def test_pick_recommended_slots_excludes_infeasible_partial_slots() -> None:
    """只放得下部分機器的時段是 limited 但 feasible=False，不可推薦。"""
    slots = [
        _availability_slot(9, "limited", False),
        _availability_slot(10, "available", True),
        _availability_slot(11, "limited", True),
    ]
    picked = svc._pick_recommended_slots(slots)
    assert [item.hour for item in picked] == [10, 11]


def test_assess_request_forces_detail_off_for_non_admin(monkeypatch) -> None:
    captured: dict = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "response"

    monkeypatch.setattr(svc, "_build_availability_response", fake_build)
    svc.assess_request(
        session=None,  # type: ignore[arg-type]
        current_user=SimpleNamespace(role=svc.UserRole("student")),
        request_in=VMRequestAvailabilityRequest(detail=True),
    )
    assert captured["source_request"].detail is False


def test_assess_request_keeps_detail_for_admin(monkeypatch) -> None:
    captured: dict = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "response"

    monkeypatch.setattr(svc, "_build_availability_response", fake_build)
    svc.assess_request(
        session=None,  # type: ignore[arg-type]
        current_user=SimpleNamespace(role=svc.UserRole("admin")),
        request_in=VMRequestAvailabilityRequest(detail=True),
    )
    assert captured["source_request"].detail is True


def test_assess_existing_request_uses_lite_for_non_admin(monkeypatch) -> None:
    db_request = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        user=SimpleNamespace(role=svc.UserRole("student")),
        resource_type="lxc",
        cores=2,
        memory=2048,
        disk_size=None,
        rootfs_size=8,
        gpu_mapping_id=None,
        ostemplate=None,
        template_id=None,
        hostname="box",
    )
    monkeypatch.setattr(
        svc.vm_request_repo, "get_vm_request_by_id", lambda **kw: db_request
    )
    monkeypatch.setattr(svc, "require_vm_request_access", lambda *a, **k: None)
    captured: dict = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "response"

    monkeypatch.setattr(svc, "_build_availability_response", fake_build)
    svc.assess_existing_request(
        session=None,
        request_id=db_request.id,
        current_user=SimpleNamespace(role=svc.UserRole("student")),
        days=7,
        timezone="Asia/Taipei",
    )
    assert captured["source_request"].detail is False


def _mock_calendar(monkeypatch, *, capacity, detail: bool) -> dict:
    """月曆共用替身；回傳捕捉 dict，呼叫端再依模式補 build_plan／儲存池替身。

    現在時間固定在 ``_FROZEN_NOW_UTC``（台北時間上午 9 點），
    days=1 時仍有剩下的時段，結果不依賴執行時刻。
    """
    _freeze_now(monkeypatch)
    _patch_empty_ledger(monkeypatch)
    monkeypatch.setattr(svc.placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        svc.placement_support,
        "load_cluster_state_with_pool_keys",
        lambda: ([], [], set()),
    )
    monkeypatch.setattr(
        svc.placement_support,
        "build_live_node_capacities",
        lambda **kwargs: [capacity],
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_overcommit_ratios",
        lambda session: (1.0, 1.0),
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_memory_overcommit_ratio",
        lambda session: 1.0,
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_placement_strategy",
        lambda session: "balanced",
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_node_priorities", lambda session: {}
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service, "get_placement_tuning", lambda **kwargs: None
    )
    monkeypatch.setattr(
        svc.placement_support, "allowed_gpu_nodes_for_request", lambda request: None
    )
    monkeypatch.setattr(
        svc.placement_support,
        "allowed_affinity_nodes_for_request",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        svc,
        "_load_hourly_demand_profile",
        lambda **kwargs: dict.fromkeys(range(24), 0.0),
    )
    monkeypatch.setattr(svc, "_pending_pressure_ratio", lambda **kwargs: 0.0)
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [],
    )
    return {"detail": detail}


def _reserved_with_disk(monkeypatch, *, rootfs_size: int = 80) -> VMRequest:
    now = _FROZEN_NOW_UTC
    reserved = VMRequest(
        user_id=uuid.uuid4(),
        reason="reserved",
        resource_type="lxc",
        hostname="reserved",
        password="x",
        cores=2,
        memory=1024,
        rootfs_size=rootfs_size,
        start_at=now - timedelta(hours=1),
        end_at=now + timedelta(days=2),
        assigned_node="pve-a",
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [reserved],
    )
    return reserved


def test_detail_calendar_includes_reserved_disk_in_ledger_machines(
    monkeypatch,
) -> None:
    _mock_calendar(monkeypatch, capacity=_capacity(), detail=True)
    _reserved_with_disk(monkeypatch)
    captured: list[dict] = []

    def fake_plan(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            rationale=[],
            warnings=[],
            placements=[],
            feasible=True,
            assigned_instances=1,
            summary="ok",
            recommended_node="pve-a",
        )

    monkeypatch.setattr(svc.vm_request_placement_service, "build_plan", fake_plan)
    svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="lxc", rootfs_size=8, days=1, detail=True
        ),
        role=svc.UserRole("admin"),
        stack_label="Requested LXC",
    )
    assert captured
    assert any(
        any(
            getattr(machine, "disk_gb", None) == 80
            and getattr(machine, "node", None) == "pve-a"
            for machine in item["ledger_machines"]
        )
        for item in captured
    )


def test_partial_instance_count_is_not_counted_as_feasible(monkeypatch) -> None:
    """instance_count=2 只放得下一台時，每一格都是 limited 但不可行，
    feasible_slot_count 與推薦時段都應為空。"""
    _mock_calendar(monkeypatch, capacity=_capacity(cpu=3.0), detail=False)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "_storage_pool_state_with_machines",
        lambda **kwargs: ({}, False),
    )
    response = svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="lxc",
            cores=2,
            memory=2048,
            rootfs_size=8,
            instance_count=2,
            days=1,
            detail=False,
        ),
        role=svc.UserRole("student"),
        stack_label="Requested LXC",
    )
    assert response.summary.feasible_slot_count == 0
    assert response.recommended_slots == []
    assert response.summary.current_status == "目前沒有符合容量條件的時段"
    assert any(
        slot.status == "limited" and not slot.feasible
        for day in response.days
        for slot in day.slots
    )


# ---------------------------------------------------------------------------
# demand profile / plan slot / resource stack / usage share
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, rows) -> None:
        self.rows = rows

    def exec(self, _statement):
        return SimpleNamespace(all=lambda: list(self.rows))


class _RecordingSession:
    """只回傳欄位值／聚合列的假 session，並記下執行的 statement。

    舊版要 ``row.created_at``／``item.cores`` 這類 ORM 物件屬性時，
    用純值回傳的假 session 會直接失敗；改成欄位查詢／SQL 聚合後才通過。
    """

    def __init__(self, *, rows, one_value=None) -> None:
        self._rows = list(rows)
        self._one_value = one_value
        self.statements = []

    def exec(self, statement):
        self.statements.append(statement)
        rows = self._rows
        one_value = (
            self._one_value
            if self._one_value is not None
            else (rows[0] if rows else None)
        )
        return SimpleNamespace(
            all=lambda: list(rows),
            one=lambda: one_value,
            first=lambda: one_value,
        )


def _add_availability_request(session, **kwargs) -> VMRequest:
    fields = {
        "user_id": uuid.uuid4(),
        "reason": "availability test",
        "resource_type": "lxc",
        "hostname": f"h-{uuid.uuid4().hex[:8]}",
        "status": VMRequestStatus.pending,
    }
    fields.update(kwargs)
    row = VMRequest(**fields)
    session.add(row)
    session.commit()
    return row


def test_hourly_demand_profile_skips_rows_without_created_at() -> None:
    created = datetime(2026, 9, 2, 2, tzinfo=UTC)  # 台北 10 點
    profile = svc._load_hourly_demand_profile(
        session=_FakeSession([None, created]),
        timezone=svc.ZoneInfo("Asia/Taipei"),
    )
    assert profile[10] == 1.0
    assert sum(profile.values()) == 1.0


def test_hourly_demand_profile_uses_sql_aggregation() -> None:
    # 只給 created_at 欄位值（不給 ORM 物件）：新版只查單欄才算得出來
    session = _RecordingSession(
        rows=[
            datetime(2026, 9, 2, 2, tzinfo=UTC),  # 台北 10 點
            datetime(2026, 9, 2, 2, tzinfo=UTC),
            datetime(2026, 9, 2, 3, tzinfo=UTC),  # 台北 11 點
        ]
    )
    profile = svc._load_hourly_demand_profile(
        session=session,
        timezone=svc.ZoneInfo("Asia/Taipei"),
    )
    assert profile[10] == 1.0
    assert profile[11] == 0.5
    assert len(profile) == 24
    assert len(session.statements) == 1
    sql = str(session.statements[0]).lower()
    assert "vm_requests.created_at" in sql
    # 只選 created_at，不把整批 VMRequest 的其他欄位載進來
    assert "vm_requests.hostname" not in sql
    assert "vm_requests.cores" not in sql
    assert "vm_requests.reason" not in sql


def test_hourly_demand_profile_counts_recent_created_at_by_local_hour(
    session,
) -> None:
    # 凍結的現在是 2026-09-02 01:00 UTC，30 天視窗起點是 08-03 01:00 UTC
    _add_availability_request(session, created_at=datetime(2026, 9, 2, 2, tzinfo=UTC))
    _add_availability_request(session, created_at=datetime(2026, 9, 2, 2, tzinfo=UTC))
    # 狀態不影響統計：核准的申請也算進同一小時
    _add_availability_request(
        session,
        created_at=datetime(2026, 9, 2, 3, tzinfo=UTC),
        status=VMRequestStatus.approved,
    )
    _add_availability_request(session, created_at=datetime(2026, 9, 2, 3, tzinfo=UTC))
    # 視窗以外的舊申請不算，否則峰值會被它拉高
    for _ in range(5):
        _add_availability_request(
            session, created_at=datetime(2026, 8, 2, 2, tzinfo=UTC)
        )

    profile = svc._load_hourly_demand_profile(
        session=session,
        timezone=svc.ZoneInfo("Asia/Taipei"),
    )
    assert profile[10] == 1.0
    assert profile[11] == 1.0
    assert all(value == 0.0 for hour, value in profile.items() if hour not in {10, 11})


def test_pending_pressure_ratio_uses_sql_aggregation() -> None:
    # 只給聚合列 (cores, memory, disk) 的加總，不給 ORM 物件
    session = _RecordingSession(rows=[(3, 2048, 35)], one_value=(3, 2048, 35))
    ratio = svc._pending_pressure_ratio(
        session=session,
        baseline_capacities=[_capacity()],
    )
    # _capacity(): CPU 10 核、記憶體 40 GiB、磁碟 700 GiB；
    # 最大比值是 CPU 的 3 / 10
    assert ratio == 0.3
    assert len(session.statements) == 1
    sql = str(session.statements[0]).lower()
    assert "sum(" in sql
    assert "vm_requests.cores" in sql
    assert "vm_requests.memory" in sql
    assert "vm_requests.disk_size" in sql
    assert "vm_requests.rootfs_size" in sql
    assert "vm_requests.hostname" not in sql


def test_pending_pressure_ratio_sums_pending_requests_in_sql(session) -> None:
    now = datetime(2026, 9, 2, 1, tzinfo=UTC)
    _add_availability_request(
        session, created_at=now, cores=2, memory=1024, disk_size=10
    )
    # disk_size 沒給時用 rootfs_size
    _add_availability_request(
        session, created_at=now, cores=1, memory=1024, rootfs_size=20
    )
    # disk_size=0 時用 rootfs_size（正值，區分「沒還原」與「還原後夾限」）
    _add_availability_request(
        session, created_at=now, cores=0, memory=0, disk_size=0, rootfs_size=7
    )
    # disk_size=0 時 rootfs 為負值仍夾成 0
    _add_availability_request(
        session, created_at=now, cores=0, memory=0, disk_size=0, rootfs_size=-5
    )
    # disk_size 有值時不用 rootfs_size
    _add_availability_request(
        session, created_at=now, cores=0, memory=0, disk_size=5, rootfs_size=99
    )
    # cores／memory／disk_size 為負值時一律夾成 0；disk_size 為負值
    # 仍視為「有值」，不改用 rootfs_size
    _add_availability_request(
        session,
        created_at=now,
        cores=-2,
        memory=-512,
        disk_size=-5,
        rootfs_size=99,
    )
    # 非 pending 不算
    _add_availability_request(
        session,
        created_at=now,
        status=VMRequestStatus.approved,
        cores=99,
        memory=9999,
        disk_size=999,
    )

    # 正確加總：CPU 3 核、記憶體 2048 MiB（2 GiB）、磁碟 42 GiB
    # （10 + 20 + 7 + 0 + 5 + 0）。只斷言預設 baseline 會被 CPU
    # 的 0.3 掩蓋記憶體與磁碟的錯誤，故三種 baseline 各讓一維成為
    # 最大比值，分別驗證 CPU、記憶體與磁碟的加總。
    assert (
        svc._pending_pressure_ratio(
            session=session,
            baseline_capacities=[_capacity()],
        )
        == 0.3
    )
    # 記憶體基準縮到 4 GiB：2 / 4 = 0.5，成為最大比值
    assert (
        svc._pending_pressure_ratio(
            session=session,
            baseline_capacities=[_capacity(allocatable_memory_bytes=4 * GIB)],
        )
        == 0.5
    )
    # 磁碟基準縮到 70 GiB：42 / 70 = 0.6，成為最大比值
    assert (
        svc._pending_pressure_ratio(
            session=session,
            baseline_capacities=[_capacity(allocatable_disk_bytes=70 * GIB)],
        )
        == 0.6
    )


def test_pending_pressure_ratio_without_pending_or_baseline_is_zero(
    session,
) -> None:
    assert (
        svc._pending_pressure_ratio(
            session=session,
            baseline_capacities=[_capacity()],
        )
        == 0.0
    )
    _add_availability_request(
        session,
        created_at=datetime(2026, 9, 2, 1, tzinfo=UTC),
        cores=99,
        memory=9999,
        disk_size=999,
    )
    assert svc._pending_pressure_ratio(session=session, baseline_capacities=[]) == 0.0


def _plan(**overrides):
    defaults = dict(
        rationale=[],
        warnings=[],
        placements=[],
        feasible=False,
        assigned_instances=0,
        summary="",
        recommended_node=None,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _plan_slot(plan):
    start = datetime(2026, 9, 2, 10, tzinfo=UTC)
    return svc._slot_from_plan(
        plan=plan,
        slot_start=start,
        slot_end=start + timedelta(hours=1),
        within_policy=True,
        demand_ratio=0.0,
        pending_pressure=0.0,
        adjusted_nodes=[_capacity()],
        node_priorities={},
        resource_stack_by_node={},
        stack_label="Requested LXC",
        placement_strategy="balanced",
    )


def test_slot_from_plan_partial_assignment_is_limited() -> None:
    slot = _plan_slot(_plan(assigned_instances=1, summary="partly"))
    assert slot.status == "limited"
    assert slot.label == "部分可行"
    assert slot.reasons[0] == "partly"
    assert len(slot.reasons) == 2


def test_slot_from_plan_unavailable_uses_default_summary() -> None:
    slot = _plan_slot(_plan())
    assert slot.status == "unavailable"
    assert slot.label == "容量不足"
    assert slot.summary == "此時段沒有足夠容量。"
    assert slot.reasons == ["此時段沒有足夠容量。"]


def test_build_resource_stack_by_node_defaults_names() -> None:
    stacks = svc._build_resource_stack_by_node(
        [
            SimpleNamespace(node=None, name=None, resource_type="lxc", vmid=101),
            SimpleNamespace(node="pve-a", name="web", resource_type="qemu", vmid=102),
            SimpleNamespace(node="pve-a", name="web", resource_type="qemu", vmid=103),
        ]
    )
    assert stacks == {
        "unknown": Counter({"lxc-101": 1}),
        "pve-a": Counter({"web": 2}),
    }


def test_build_resource_stack_hides_names_outside_platform_pool() -> None:
    # detail 模式只列平台 pool 內的機器名稱；pool 外的機器合併成
    # 不具名的 other 桶，數量照算但名稱不洩。
    stacks = svc._build_resource_stack_by_node(
        [
            SimpleNamespace(node="pve-a", name="web", resource_type="qemu", vmid=102),
            SimpleNamespace(
                node="pve-a", name="school-secret", resource_type="qemu", vmid=103
            ),
            SimpleNamespace(
                node="pve-b", name="other-secret", resource_type="lxc", vmid=104
            ),
        ],
        platform_keys={(102, "pve-a")},
    )
    assert stacks == {
        "pve-a": Counter({"web": 1, "other": 1}),
        "pve-b": Counter({"other": 1}),
    }


def test_usage_share_zero_total() -> None:
    assert svc._usage_share(total=0.0, remaining=5.0) == 0.0


# ---------------------------------------------------------------------------
# 班級結束分段：班級結束後的格子要用段起點重新扣帳本
# ---------------------------------------------------------------------------


def _class_machine(
    *, cpu: float, memory_gib: int, disk_gb: int = 0
) -> svc.pending_capacity.PendingMachine:
    return svc.pending_capacity.PendingMachine(
        node="pve-a",
        cpu_cores=cpu,
        memory_bytes=memory_gib * GIB,
        disk_gb=disk_gb,
        resource_type="lxc",
    )


def _patch_class_ending_calendar(
    monkeypatch, *, capacity, class_end, class_machines, detail: bool = False
):
    """月曆替身：班級在 ``class_end`` 結束，結束前 ``class_reservation_machines``
    回傳班級機器、結束後回空，經 ``subtract_from_capacities`` 重新扣。"""
    _mock_calendar(monkeypatch, capacity=capacity, detail=detail)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "_storage_pool_state_with_machines",
        lambda **kwargs: ({}, False),
    )
    monkeypatch.setattr(svc, "_classes_with_reservations", lambda _s: [object()])
    monkeypatch.setattr(
        svc.pending_capacity, "class_end_at", lambda _s, _cls: class_end
    )

    def fake_class_machines(_session, *, active_at):
        return list(class_machines) if active_at < class_end else []

    monkeypatch.setattr(
        svc.pending_capacity, "class_reservation_machines", fake_class_machines
    )


def _all_slots(response):
    return [slot for day in response.days for slot in day.slots]


def _assert_before_unavailable_after_feasible(response, *, class_end) -> None:
    slots = _all_slots(response)
    boundary = min(slot.start_at for slot in slots if slot.start_at >= class_end)
    before = [slot for slot in slots if slot.start_at < boundary]
    after = [slot for slot in slots if slot.start_at >= boundary]
    assert before and after
    assert all(not slot.feasible for slot in before)
    assert all(slot.feasible for slot in after)


def test_calendar_class_guest_limit_releases_after_class_end(monkeypatch) -> None:
    """16 核節點、guest 上限 32、現有 5 台、班級 30 台：班級結束前
    guest 數達 35 判不可行，結束後回到 5 就可行。"""
    class_end = _FROZEN_NOW_UTC + timedelta(hours=3)
    _patch_class_ending_calendar(
        monkeypatch,
        capacity=_capacity(
            running_resources=5,
            guest_soft_limit=32,
            total_cpu_cores=16,
            allocatable_cpu_cores=16.0,
        ),
        class_end=class_end,
        class_machines=[_class_machine(cpu=1.0, memory_gib=2) for _ in range(30)],
    )
    response = svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="lxc",
            cores=1,
            memory=2048,
            rootfs_size=8,
            days=2,
            detail=False,
        ),
        role=svc.UserRole("student"),
        stack_label="Requested LXC",
    )
    _assert_before_unavailable_after_feasible(response, class_end=class_end)


def test_detail_calendar_uses_segment_ledger_after_class_end(monkeypatch) -> None:
    """detail 模式的 build_plan 要拿到該段的帳本：班級結束前的格子
    含班級機器，結束後的格子不含。"""
    class_end = _FROZEN_NOW_UTC + timedelta(hours=3)
    class_machine = _class_machine(cpu=1.0, memory_gib=2, disk_gb=16)
    _patch_class_ending_calendar(
        monkeypatch,
        capacity=_capacity(),
        class_end=class_end,
        class_machines=[class_machine],
        detail=True,
    )
    captured: list[dict] = []

    def fake_plan(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            rationale=[],
            warnings=[],
            placements=[],
            feasible=True,
            assigned_instances=1,
            summary="ok",
            recommended_node="pve-a",
        )

    monkeypatch.setattr(svc.vm_request_placement_service, "build_plan", fake_plan)
    svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="lxc",
            cores=1,
            memory=2048,
            rootfs_size=8,
            days=2,
            detail=True,
        ),
        role=svc.UserRole("admin"),
        stack_label="Requested LXC",
    )
    assert captured
    # build_plan 的呼叫順序與格子順序一致：前幾格含班級機器，
    # 班級結束後的格子帳本不再含它（同一個機器物件出現在前段的每個格子）。
    assert any(class_machine in item["ledger_machines"] for item in captured)
    assert any(class_machine not in item["ledger_machines"] for item in captured)


def test_lite_calendar_deducts_reserved_starting_mid_calendar(monkeypatch) -> None:
    """預留從月曆中途開始：開始前的格子可行，生效中的格子要扣磁碟。"""
    _mock_calendar(monkeypatch, capacity=_capacity(), detail=False)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_placement_tuning",
        lambda **kwargs: TUNING,
    )
    reserved = VMRequest(
        user_id=uuid.uuid4(),
        reason="reserved",
        resource_type="lxc",
        hostname="reserved",
        password="x",
        cores=2,
        memory=1024,
        rootfs_size=20,
        start_at=_FROZEN_NOW_UTC + timedelta(hours=3),
        end_at=_FROZEN_NOW_UTC + timedelta(hours=5),
        assigned_node="pve-a",
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [reserved],
    )

    def fake_storage(**kwargs):
        return (
            {
                name: [placement_pool("local-lvm", total_gb=30, avail_gb=30)]
                for name in kwargs["node_names"]
            },
            True,
        )

    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "_storage_pool_state_with_machines",
        fake_storage,
    )
    response = svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="lxc",
            cores=2,
            memory=2048,
            rootfs_size=20,
            days=1,
            detail=False,
        ),
        role=svc.UserRole("student"),
        stack_label="Requested LXC",
    )
    slots = [
        slot
        for slot in _all_slots(response)
        if slot.start_at.astimezone(svc.ZoneInfo("Asia/Taipei")).hour >= 10
    ]
    assert slots
    blocked = {
        slot.start_at.astimezone(svc.ZoneInfo("Asia/Taipei")).hour
        for slot in slots
        if not slot.feasible
    }
    # 12:00 與 13:00（台北）生效中，扣掉 20 GB 後剩 10 GB 放不下 20 GB
    assert blocked == {12, 13}


def test_storage_state_key_distinguishes_overcommit_usage() -> None:
    """avail_gb 相同但超賣用量不同時，剩餘可放量不同，快取 key 不可相同。"""
    base = {"pve-a": [placement_pool("local-lvm", total_gb=30.0, avail_gb=0.0)]}
    overcommitted = {
        "pve-a": [
            placement_pool(
                "local-lvm",
                total_gb=30.0,
                avail_gb=0.0,
                overcommit_used_gb=15.0,
                overcommit_placed_count=1,
            )
        ]
    }
    assert svc._storage_state_key(base) != svc._storage_state_key(overcommitted)
    # 同一份狀態重複計算要得到相同 key，否則快取永遠用不到
    assert svc._storage_state_key(base) == svc._storage_state_key(
        {"pve-a": [placement_pool("local-lvm", total_gb=30.0, avail_gb=0.0)]}
    )


def test_lite_calendar_deducts_reserved_vm_disk(monkeypatch) -> None:
    """VM 預留看 disk_size：池剩 30 GB、已核准未建的 VM 佔 20 GB 時，
    20 GB 的新 VM 不可在 lite 月曆顯示可行。"""
    _mock_calendar(monkeypatch, capacity=_capacity(), detail=False)
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "get_placement_tuning",
        lambda **kwargs: TUNING,
    )
    reserved = VMRequest(
        user_id=uuid.uuid4(),
        reason="reserved",
        resource_type="vm",
        hostname="reserved",
        password="x",
        cores=2,
        memory=1024,
        disk_size=20,
        start_at=_FROZEN_NOW_UTC - timedelta(hours=1),
        end_at=_FROZEN_NOW_UTC + timedelta(days=2),
        assigned_node="pve-a",
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [reserved],
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "_storage_pool_state_with_machines",
        lambda **kwargs: (
            {
                name: [placement_pool("local-lvm", total_gb=30, avail_gb=30)]
                for name in kwargs["node_names"]
            },
            True,
        ),
    )
    response = svc._build_availability_response(
        session=None,  # type: ignore[arg-type]
        source_request=VMRequestAvailabilityRequest(
            resource_type="vm",
            cores=2,
            memory=2048,
            disk_size=20,
            days=1,
            detail=False,
        ),
        role=svc.UserRole("student"),
        stack_label="Requested VM",
    )
    slots = [
        slot
        for slot in _all_slots(response)
        if slot.start_at.astimezone(svc.ZoneInfo("Asia/Taipei")).hour >= 10
    ]
    assert slots
    assert all(not slot.feasible for slot in slots)


def _fake_free_slots_by_node(mapping_id, *, session, node, vmid, window, **kwargs):
    """逐 mapping 剩餘名額的替身：該節點該 mapping 的總名額，扣掉呼叫端
    傳入的未建機同 mapping 預留（已指派到此節點的）。"""
    inventory = {"gpu-a": 1, "gpu-b": 1}
    used = sum(
        1
        for item in kwargs.get("unbuilt_requests") or []
        if str(getattr(item, "assigned_node", "") or "") == node
        and str(getattr(item, "gpu_mapping_id", "") or "") == mapping_id
    )
    return {node: max(inventory.get(mapping_id, 0) - used, 0)}


def _gpu_reserved_request() -> VMRequest:
    """已核准未建的 gpu-a 預留（台北 11:00–13:00），佔用 pve1 上 gpu-a 的唯一名額。"""
    return VMRequest(
        user_id=uuid.uuid4(),
        reason="reserved",
        resource_type="vm",
        hostname="reserved",
        password="x",
        cores=2,
        memory=1024,
        disk_size=8,
        gpu_mapping_id="gpu-a",
        start_at=_FROZEN_NOW_UTC + timedelta(hours=2),
        end_at=_FROZEN_NOW_UTC + timedelta(hours=4),
        assigned_node="pve1",
    )


def _gpu_calendar_request(*, detail: bool) -> VMRequestAvailabilityRequest:
    return VMRequestAvailabilityRequest(
        resource_type="vm",
        cores=2,
        memory=2048,
        disk_size=8,
        gpu_mapping_id="gpu-a",
        days=1,
        detail=detail,
    )


def test_lite_calendar_per_mapping_gpu_quota_blocks_reserved_slot(
    monkeypatch,
) -> None:
    """pve1 有 gpu-a、gpu-b 各 1 個名額：gpu-a 被已核准未建的申請佔用時，
    選 gpu-a 的 lite 月曆要在預約時段內判不可行（只看節點總槽數 2 會誤判可行），
    預約結束後可行。"""
    _mock_calendar(
        monkeypatch,
        capacity=_capacity(node="pve1", allocatable_gpu_slots=2, gpu_count=2),
        detail=False,
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [_gpu_reserved_request()],
    )
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "_storage_pool_state_with_machines",
        lambda **kwargs: ({}, False),
    )
    monkeypatch.setattr(
        svc.placement_support.gpu_assignment_service,
        "free_slots_by_node",
        _fake_free_slots_by_node,
    )
    response = svc._build_availability_response(
        session=object(),  # type: ignore[arg-type]
        source_request=_gpu_calendar_request(detail=False),
        role=svc.UserRole("student"),
        stack_label="Requested VM",
    )
    by_hour = {
        slot.start_at.astimezone(svc.ZoneInfo("Asia/Taipei")).hour: slot.feasible
        for slot in _all_slots(response)
    }
    assert by_hour[10] is True
    assert by_hour[11] is False
    assert by_hour[12] is False
    assert by_hour[13] is True


def test_detail_calendar_per_mapping_gpu_quota_blocks_reserved_slot(
    monkeypatch,
) -> None:
    """detail 模式走真實 build_plan：gpu-a 被已核准未建的申請佔用時，
    預約時段內的格子要判不可行，結束後可行。"""
    from app.services.vm import placement_service as placement_mod

    _mock_calendar(
        monkeypatch,
        capacity=_capacity(node="pve1", allocatable_gpu_slots=2, gpu_count=2),
        detail=True,
    )
    monkeypatch.setattr(
        svc.vm_request_repo,
        "get_approved_vm_requests_overlapping_window",
        lambda **kwargs: [_gpu_reserved_request()],
    )
    monkeypatch.setattr(
        svc.placement_support.gpu_assignment_service,
        "free_slots_by_node",
        _fake_free_slots_by_node,
    )
    monkeypatch.setattr(placement_mod, "get_placement_tuning", lambda **kwargs: TUNING)
    monkeypatch.setattr(
        placement_mod, "get_overcommit_ratios", lambda session: (1.0, 1.0)
    )
    monkeypatch.setattr(placement_mod, "get_node_priorities", lambda session: {})
    monkeypatch.setattr(
        placement_mod,
        "_storage_pool_state_with_machines",
        lambda **kwargs: ({}, False),
    )
    monkeypatch.setattr(
        placement_mod, "_build_storage_pool_state", lambda **kwargs: ({}, False)
    )
    response = svc._build_availability_response(
        session=object(),  # type: ignore[arg-type]
        source_request=_gpu_calendar_request(detail=True),
        role=svc.UserRole("admin"),
        stack_label="Requested VM",
    )
    by_hour = {
        slot.start_at.astimezone(svc.ZoneInfo("Asia/Taipei")).hour: slot.feasible
        for slot in _all_slots(response)
    }
    assert by_hour[10] is True
    assert by_hour[11] is False
    assert by_hour[12] is False
    assert by_hour[13] is True
