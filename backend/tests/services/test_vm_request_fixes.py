"""稽核修復的回歸測試（services/vm）。

- LXC 克隆申請在可用性檢查時也要帶範本節點約束
- 可用性月曆不重複扣已建機的申請，且要扣 GPU 槽
- select_reserved_target_node_for_request 不再有無作用的參數
- 申請時段必須有上限，逐小時檢查的成本不能跟時段長度成正比
- 自動核准重排保留失敗時回在地化 400，而不是 500
- 非法時區字串回 400
- 送單時的配額依資源類型取正確的磁碟欄位
- 時段不可行的錯誤訊息走 i18n，不外洩 advisor 的英文摘要
"""

from __future__ import annotations

import inspect
import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import app
from app.core.i18n import t
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import BadRequestError
from app.models.vm_request import VMRequest
from app.schemas.vm_request import (
    VMRequestAvailabilityRequest,
    VMRequestWindowAvailabilityRequest,
)
from app.services.vm import placement_service, placement_support, vm_request_service
from app.services.vm import vm_request_availability_service as svc
from app.utils.timeutil import normalize_datetime

GIB = 1024**3
_ENGLISH_SUMMARY = "LXC request cannot be placed on the current PVE nodes."


def _capacity(node: str = "pve-a", gpu_slots: int = 0) -> NodeCapacity:
    return NodeCapacity(
        node=node,
        status="online",
        candidate=True,
        running_resources=3,
        guest_soft_limit=16,
        guest_pressure_ratio=0.2,
        guest_overloaded=False,
        cpu_ratio=0.2,
        memory_ratio=0.3,
        disk_ratio=0.25,
        total_cpu_cores=16,
        allocatable_cpu_cores=10.0,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=40 * GIB,
        total_disk_bytes=1000 * GIB,
        allocatable_disk_bytes=700 * GIB,
        gpu_count=gpu_slots,
        allocatable_gpu_slots=gpu_slots,
    )


def _reservation(
    start: datetime,
    end: datetime,
    *,
    vmid: int | None = None,
    gpu_mapping_id: str | None = None,
) -> VMRequest:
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
        assigned_node="pve-a",
        vmid=vmid,
        gpu_mapping_id=gpu_mapping_id,
    )


def _slot_starts(count: int) -> list[datetime]:
    base = datetime(2026, 9, 2, 0, tzinfo=UTC)
    return [base + timedelta(hours=i) for i in range(count)]


def _infeasible_selection():
    return SimpleNamespace(
        node=None,
        strategy="balanced",
        plan=SimpleNamespace(feasible=False, summary=_ENGLISH_SUMMARY, warnings=[]),
    )


def test_template_constraints_pin_lxc_clone_to_template() -> None:
    assert svc._template_constraints(
        resource_type="lxc", ostemplate="local:vztmpl/x.tar.zst", template_id=123
    ) == (None, 123)
    assert svc._template_constraints(
        resource_type="lxc", ostemplate="local:vztmpl/x.tar.zst", template_id=None
    ) == ("local:vztmpl/x.tar.zst", None)
    assert svc._template_constraints(
        resource_type="vm", ostemplate=None, template_id=9000
    ) == (None, 9000)
    assert svc._template_constraints(
        resource_type="vm", ostemplate="ignored", template_id=None
    ) == (None, None)


def test_window_validation_uses_template_node_for_lxc_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def fake_select(**kwargs):
        captured["request"] = kwargs["request"]
        return SimpleNamespace(
            node="pve-a",
            strategy="balanced",
            plan=SimpleNamespace(feasible=True, summary="ok", warnings=[]),
        )

    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node_for_request",
        fake_select,
    )
    start = datetime.now(UTC) + timedelta(hours=1)
    svc.validate_request_window(
        session=None,  # type: ignore[arg-type]
        current_user=None,
        request_in=SimpleNamespace(
            resource_type="lxc",
            cores=2,
            memory=2048,
            disk_size=None,
            rootfs_size=16,
            gpu_mapping_id=None,
            ostemplate=None,
            template_id=555,
            start_at=start,
            end_at=start + timedelta(hours=3),
        ),
    )
    assert captured["request"].template_vmid == 555


def test_timeline_keeps_node_disk_and_counts_guests() -> None:
    # 預約的磁碟不能從節點 root fs 扣（客體磁碟只記在受管儲存區），
    # 但生效預約要算進 guest 數量
    starts = _slot_starts(4)
    timeline = svc._build_reserved_capacity_timeline(
        baseline_capacities=[_capacity()],
        reserved_requests=[
            _reservation(starts[1], starts[3], gpu_mapping_id=None),
        ],
        slot_starts=starts,
    )
    assert timeline[starts[0]][0].allocatable_disk_bytes == 700 * GIB
    assert timeline[starts[0]][0].running_resources == 3
    assert timeline[starts[1]][0].allocatable_disk_bytes == 700 * GIB
    assert timeline[starts[1]][0].running_resources == 4
    assert timeline[starts[3]][0].allocatable_disk_bytes == 700 * GIB
    assert timeline[starts[3]][0].running_resources == 3


def test_calendar_placement_request_carries_gpu_profile() -> None:
    request = svc._to_placement_request(
        VMRequestAvailabilityRequest(
            resource_type="lxc", gpu_mapping_id="gpu-a"
        ),
        gpu_mdev_profile="nvidia-1436",
    )
    assert request.gpu_mapping_id == "gpu-a"
    assert request.gpu_mdev_profile == "nvidia-1436"
    # 沒帶規格時維持 None，不誤篩節點
    plain = svc._to_placement_request(
        VMRequestAvailabilityRequest(resource_type="lxc", gpu_mapping_id="gpu-a")
    )
    assert plain.gpu_mdev_profile is None


def test_timeline_subtracts_reserved_gpu_slots() -> None:
    starts = _slot_starts(4)
    timeline = svc._build_reserved_capacity_timeline(
        baseline_capacities=[_capacity(gpu_slots=2)],
        reserved_requests=[
            _reservation(starts[1], starts[3], gpu_mapping_id="h200"),
        ],
        slot_starts=starts,
    )
    assert timeline[starts[0]][0].allocatable_gpu_slots == 2
    assert timeline[starts[1]][0].allocatable_gpu_slots == 1
    assert timeline[starts[2]][0].allocatable_gpu_slots == 1
    assert timeline[starts[3]][0].allocatable_gpu_slots == 2


def test_timeline_deducts_reservation_starting_in_last_slot_hour() -> None:
    """開始時間在最後一格內（但晚於該格起點）的預約仍要扣最後一格；
    開始時間在月曆之後的則整筆略過。"""
    starts = _slot_starts(3)
    timeline = svc._build_reserved_capacity_timeline(
        baseline_capacities=[_capacity()],
        reserved_requests=[
            _reservation(
                starts[2] + timedelta(minutes=30),
                starts[2] + timedelta(hours=2),
            ),
            _reservation(
                starts[2] + timedelta(hours=1),
                starts[2] + timedelta(hours=3),
            ),
        ],
        slot_starts=starts,
    )
    assert timeline[starts[2]][0].allocatable_cpu_cores == 8.0


class _ExecResult:
    def __init__(self, values):
        self._values = values

    def all(self):
        return self._values


class _FakeClassSession:
    """只回應 ``_classes_with_reservations`` 用到的兩種查詢。"""

    def __init__(self, classes):
        self._classes = classes

    def exec(self, _statement):
        return _ExecResult(list(self._classes))

    def get(self, _model, class_id):
        return self._classes.get(class_id)


def test_class_end_slot_indices_mark_segment_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """班級結束的段界落在第一個開始時間不早於結束時間的格子；
    已結束的班級與月曆之後結束的班級不產生段界。"""
    starts = _slot_starts(6)  # 00:00 … 05:00
    now = starts[0] - timedelta(hours=1)
    end_a = starts[2] + timedelta(minutes=30)  # 02:30 → 第 3 格（03:00）
    end_b = starts[4]  # 04:00 → 第 4 格
    classes = {
        "class-a": SimpleNamespace(id="class-a"),
        "class-b": SimpleNamespace(id="class-b"),
        "class-done": SimpleNamespace(id="class-done"),
        "class-late": SimpleNamespace(id="class-late"),
    }
    end_times = {
        "class-a": end_a,
        "class-b": end_b,
        "class-done": now - timedelta(hours=1),
        "class-late": starts[-1] + timedelta(hours=2),
    }
    monkeypatch.setattr(
        svc.pending_capacity,
        "class_end_at",
        lambda _session, teaching_class: end_times[teaching_class.id],
    )

    indices = svc._class_end_slot_indices(
        session=_FakeClassSession(classes), slot_starts=starts
    )
    assert indices == [3, 4]


def test_reserved_selection_cohort_parameter_is_optional_and_deprecated() -> None:
    # allow_cohort_optimization 已不影響結果，只為相容舊呼叫端保留且必須可省略。
    params = inspect.signature(
        placement_service.select_reserved_target_node_for_request
    ).parameters
    param = params.get("allow_cohort_optimization")
    assert param is not None
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is True


def test_window_availability_rejects_far_future_start_before_placement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(**kwargs):
        raise AssertionError("placement must not run for a far-future start")

    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node_for_request",
        boom,
    )
    with pytest.raises(BadRequestError):
        svc.assess_request_window(
            session=None,  # type: ignore[arg-type]
            current_user=None,
            request_in=VMRequestWindowAvailabilityRequest(
                start_at=datetime(9995, 1, 1, tzinfo=UTC),
                end_at=None,
            ),
        )


def _every_minute_active_sets(start_at, end_at, reserved):
    """逐分鐘掃整段時段（測試資料都落在整分鐘上）。"""
    points = []
    cursor = start_at
    while cursor < end_at:
        points.append(cursor)
        cursor += timedelta(minutes=1)
    return _active_sets(points, reserved)


def _active_sets(checkpoints, reserved):
    return {
        frozenset(
            index
            for index, item in enumerate(reserved)
            if normalize_datetime(item.start_at)
            <= checkpoint
            < normalize_datetime(item.end_at)
        )
        for checkpoint in checkpoints
    }


def _covered(sets, by):
    """sets 裡每個生效集合都被 by 裡某個集合包含（佔用不會高過檢查點）。"""
    return all(any(item <= cover for cover in by) for item in sets)


def _random_reservations(rng, base, *, step_minutes):
    reserved = []
    for _ in range(rng.randint(0, 6)):
        r_start = base + timedelta(minutes=step_minutes * rng.randint(-10, 60))
        r_end = r_start + timedelta(minutes=step_minutes * rng.randint(1, 25))
        reserved.append(SimpleNamespace(start_at=r_start, end_at=r_end))
    return reserved


def test_window_checkpoints_cover_every_reservation_state() -> None:
    """非整點的重疊也要檢查到：任一時刻的佔用都不高於某個檢查點。"""
    rng = random.Random(20260927)
    base = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    for _ in range(200):
        start_at = base + timedelta(minutes=rng.randint(0, 600))
        end_at = start_at + timedelta(minutes=rng.randint(1, 1500))
        reserved = _random_reservations(rng, base, step_minutes=rng.choice([1, 7, 15]))
        points = placement_support.window_checkpoints(
            start_at=start_at,
            end_at=end_at,
            reserved_requests=reserved,  # type: ignore[arg-type]
            normalize_datetime_fn=normalize_datetime,
        )
        assert points[0] == start_at
        assert all(start_at <= point < end_at for point in points)
        assert _covered(
            _every_minute_active_sets(start_at, end_at, reserved),
            _active_sets(points, reserved),
        )


def test_sub_hour_gpu_reservation_blocks_window() -> None:
    """GPU 槽也在非整點的預約開始時間被扣到。"""
    start_at = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
    reserved = SimpleNamespace(
        vmid=None,
        start_at=start_at + timedelta(minutes=20),
        end_at=start_at + timedelta(minutes=50),
        assigned_node="pve-gpu",
        gpu_mapping_id="h100",
    )
    baseline = [
        NodeCapacity(
            node="pve-gpu",
            status="online",
            gpu_count=1,
            total_cpu_cores=32,
            allocatable_cpu_cores=32,
            total_memory_bytes=128 * GIB,
            allocatable_memory_bytes=128 * GIB,
            total_disk_bytes=1000 * GIB,
            allocatable_disk_bytes=1000 * GIB,
        )
    ]
    points = placement_support.window_checkpoints(
        start_at=start_at,
        end_at=start_at + timedelta(hours=1),
        reserved_requests=[reserved],  # type: ignore[arg-type]
        normalize_datetime_fn=normalize_datetime,
    )
    slots = [
        placement_support.apply_reserved_requests_to_capacities(
            baseline_capacities=baseline,
            reserved_requests=[reserved],  # type: ignore[list-item]
            at_time=point,
            normalize_datetime_fn=normalize_datetime,
            request_capacity_tuple_fn=lambda _r: (2.0, 4 * GIB, 20 * GIB),
        )[0].allocatable_gpu_slots
        for point in points
    ]
    assert min(slots) == 0


def _scheduled_request(**overrides):
    values = dict(
        resource_type="lxc",
        requested_mode="manual",
        hostname="test-host",
        reason="test reason",
        ostemplate="local:vztmpl/x.tar.zst",
        template_id=None,
        cores=2,
        memory=2048,
        rootfs_size=8,
        disk_size=None,
        gpu_mapping_id=None,
        gpu_mdev_profile=None,
        username=None,
        password="strongpass123",
        mode="scheduled",
        start_at=None,
        end_at=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_create_rejects_overlong_window_before_placement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vm_request_service.quota_service, "check_quota", lambda *a, **k: None
    )

    def boom(**kwargs):
        raise AssertionError("window validation must not be reached")

    monkeypatch.setattr(
        vm_request_service.vm_request_availability_service,
        "validate_request_window",
        boom,
    )
    start = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(BadRequestError):
        vm_request_service.create(
            session=None,  # type: ignore[arg-type]
            request_in=_scheduled_request(
                start_at=start,
                end_at=start + timedelta(days=svc.MAX_REQUEST_WINDOW_DAYS + 30),
            ),
            user=SimpleNamespace(id=uuid.uuid4(), email="stu@campus.edu"),
        )


class _FakeSession:
    def __init__(self) -> None:
        self.rolled_back = False
        self.committed = False

    def rollback(self) -> None:
        self.rolled_back = True

    def commit(self) -> None:
        self.committed = True


def test_auto_approved_immediate_request_returns_400_when_rebuild_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: dict[str, object] = {}

    def fake_create_vm_request(**kwargs):
        request = SimpleNamespace(
            id=uuid.uuid4(),
            start_at=kwargs["vm_request_in"].start_at,
            end_at=kwargs["vm_request_in"].end_at,
            request_kind=None,
            vmid=None,
        )
        created["request"] = request
        return request

    def fail_rebuild(**kwargs):
        raise ValueError("No feasible reservation exists for request 1234")

    monkeypatch.setattr(
        vm_request_service.quota_service, "check_quota", lambda *a, **k: None
    )
    monkeypatch.setattr(
        vm_request_service, "require_immediate_vm_request_access", lambda user: None
    )
    monkeypatch.setattr(
        vm_request_service, "can_auto_approve_vm_request", lambda user, mode: True
    )
    monkeypatch.setattr(
        vm_request_service.password_policy, "find_template", lambda *a, **k: None
    )
    monkeypatch.setattr(
        vm_request_service.password_policy,
        "resolve_login_password",
        lambda **kwargs: "pw",
    )
    monkeypatch.setattr(vm_request_service, "_encrypt_login_password", lambda pw: pw)
    monkeypatch.setattr(
        vm_request_service.vm_request_repo, "create_vm_request", fake_create_vm_request
    )
    monkeypatch.setattr(
        vm_request_service.vm_request_repo,
        "lock_overlapping_vm_requests_for_window",
        lambda **kwargs: [],
    )
    monkeypatch.setattr(
        vm_request_service.vm_request_repo,
        "update_vm_request_status",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        vm_request_service.vm_request_placement_service,
        "rebuild_reserved_assignments",
        fail_rebuild,
    )

    session = _FakeSession()
    monkeypatch.setattr(
        vm_request_service.pending_capacity, "lock_allocation", lambda _s: None
    )
    with pytest.raises(BadRequestError) as exc_info:
        vm_request_service.create(
            session=session,  # type: ignore[arg-type]
            request_in=_scheduled_request(mode="immediate"),
            user=SimpleNamespace(id=uuid.uuid4(), email="teacher@campus.edu"),
        )
    assert exc_info.value.message == t("vm_request.no_node_after_reservations")
    assert "1234" not in exc_info.value.message
    assert created["request"] is not None
    assert session.rolled_back is True
    assert session.committed is False


def _immediate_create_env(monkeypatch: pytest.MonkeyPatch, events: list[str]):
    """自動核准 immediate 申請的假環境：記錄 lock／create／place 順序。"""

    def fake_create_vm_request(**kwargs):
        events.append("create")
        return SimpleNamespace(
            id=uuid.uuid4(),
            start_at=kwargs["vm_request_in"].start_at,
            end_at=kwargs["vm_request_in"].end_at,
            request_kind=None,
            vmid=None,
        )

    monkeypatch.setattr(
        vm_request_service.quota_service, "check_quota", lambda *a, **k: None
    )
    monkeypatch.setattr(
        vm_request_service, "require_immediate_vm_request_access", lambda user: None
    )
    monkeypatch.setattr(
        vm_request_service, "can_auto_approve_vm_request", lambda user, mode: True
    )
    monkeypatch.setattr(
        vm_request_service.password_policy, "find_template", lambda *a, **k: None
    )
    monkeypatch.setattr(
        vm_request_service.password_policy,
        "resolve_login_password",
        lambda **kwargs: "pw",
    )
    monkeypatch.setattr(vm_request_service, "_encrypt_login_password", lambda pw: pw)
    monkeypatch.setattr(
        vm_request_service.vm_request_repo, "create_vm_request", fake_create_vm_request
    )
    monkeypatch.setattr(
        vm_request_service.pending_capacity,
        "lock_allocation",
        lambda _s: events.append("lock"),
    )
    monkeypatch.setattr(
        vm_request_service,
        "_approve_and_place",
        lambda **_k: events.append("place"),
    )
    monkeypatch.setattr(vm_request_service.audit_service, "log_action", lambda **_k: None)
    monkeypatch.setattr(vm_request_service, "_to_public", lambda req, **_k: req)


def test_create_takes_allocation_lock_before_inserting_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """容量鎖必須先於 INSERT：flush 會對 user 列取得 FOR KEY SHARE，
    先 INSERT 再拿鎖會和 quick_practice launch 形成死結。"""
    events: list[str] = []
    _immediate_create_env(monkeypatch, events)
    monkeypatch.setattr(
        vm_request_service, "_submit_provision", lambda _s, _req: None
    )

    vm_request_service.create(
        session=_FakeSession(),  # type: ignore[arg-type]
        request_in=_scheduled_request(mode="immediate"),
        user=SimpleNamespace(id=uuid.uuid4(), email="teacher@campus.edu"),
    )

    assert events.index("lock") < events.index("create") < events.index("place")


class _QuotaCaptured(Exception):
    pass


def _capture_quota_disk(monkeypatch: pytest.MonkeyPatch, request_in) -> int:
    captured: dict[str, int] = {}

    def capture(session, user_id, **kwargs):
        captured.update(kwargs)
        raise _QuotaCaptured

    monkeypatch.setattr(vm_request_service.quota_service, "check_quota", capture)
    with pytest.raises(_QuotaCaptured):
        vm_request_service.create(
            session=None,  # type: ignore[arg-type]
            request_in=request_in,
            user=SimpleNamespace(id=uuid.uuid4(), email="stu@campus.edu"),
        )
    return captured["delta_disk_gb"]


def _unregistered_base_image(monkeypatch: pytest.MonkeyPatch, floor: int) -> None:
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(
        vm_request_service.vm_template_repo,
        "get_template_by_pve_vmid",
        lambda **_k: None,
    )
    monkeypatch.setattr(
        vm_request_service.vm_template_repo,
        "is_pve_vmid_in_trash",
        lambda **_k: False,
    )
    monkeypatch.setattr(
        provisioning_service, "template_disk_floor_gb", lambda _tid: floor
    )


def test_create_unregistered_base_image_quota_uses_template_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未註冊基礎映像的磁碟下限要先套用再算配額：填 1 GB 不可讓配額
    以 1 GB 通過，實際開出來的是範本大小。"""
    _unregistered_base_image(monkeypatch, floor=40)
    request_in = _scheduled_request(
        resource_type="vm", template_id=9000, disk_size=1, rootfs_size=None
    )
    assert _capture_quota_disk(monkeypatch, request_in) == 40


def test_create_unregistered_base_image_floor_does_not_lower_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unregistered_base_image(monkeypatch, floor=40)
    request_in = _scheduled_request(
        resource_type="vm", template_id=9000, disk_size=100, rootfs_size=None
    )
    assert _capture_quota_disk(monkeypatch, request_in) == 100


def test_create_unregistered_base_image_floor_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """查不到範本磁碟大小時明確報錯，不可當成沒有下限放行。"""
    from app.exceptions import ProxmoxError
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(
        vm_request_service.vm_template_repo,
        "get_template_by_pve_vmid",
        lambda **_k: None,
    )
    monkeypatch.setattr(
        vm_request_service.vm_template_repo,
        "is_pve_vmid_in_trash",
        lambda **_k: False,
    )

    def unavailable(_tid: int) -> int:
        raise ProxmoxError("template disk size unavailable")

    monkeypatch.setattr(
        provisioning_service, "template_disk_floor_gb", unavailable
    )
    request_in = _scheduled_request(
        resource_type="vm", template_id=9000, disk_size=1, rootfs_size=None
    )
    with pytest.raises(ProxmoxError):
        vm_request_service.create(
            session=None,  # type: ignore[arg-type]
            request_in=request_in,
            user=SimpleNamespace(id=uuid.uuid4(), email="stu@campus.edu"),
        )


def test_window_validation_error_is_localised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node_for_request",
        lambda **kwargs: _infeasible_selection(),
    )
    start = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(BadRequestError) as exc_info:
        svc.validate_request_window(
            session=None,  # type: ignore[arg-type]
            current_user=None,
            request_in=_scheduled_request(start_at=start, end_at=start + timedelta(hours=2)),
        )
    assert exc_info.value.message == t("availability.no_node_for_window")


def test_window_assessment_does_not_forward_advisor_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        svc.vm_request_placement_service,
        "select_reserved_target_node_for_request",
        lambda **kwargs: _infeasible_selection(),
    )
    start = datetime.now(UTC) + timedelta(hours=1)
    response = svc.assess_request_window(
        session=None,  # type: ignore[arg-type]
        current_user=None,
        request_in=VMRequestWindowAvailabilityRequest(
            start_at=start, end_at=start + timedelta(hours=2)
        ),
    )
    assert response.feasible is False
    assert response.reason == t("availability.window_scheduled_unavailable")
    assert response.summary == response.reason
    assert _ENGLISH_SUMMARY not in response.reason


_VM_AVAILABILITY_MESSAGE_KEYS = (
    "availability.window_too_long",
    "availability.start_too_far_in_past",
    "availability.start_too_far_in_future",
    "availability.window_quick_available",
    "availability.window_quick_unavailable",
    "availability.window_scheduled_available",
    "availability.window_scheduled_unavailable",
    "availability.window_long_warning",
)


@pytest.mark.parametrize("lang", ["zh-TW", "en", "ja"])
@pytest.mark.parametrize("key", _VM_AVAILABILITY_MESSAGE_KEYS)
def test_availability_keys_are_translated_in_every_language(
    key: str, lang: str
) -> None:
    # 直接讀該語言的 vm.json：translate() 缺 key 時會退回 zh-TW，無法抓到漏譯。
    vm_json = Path(app.__file__).resolve().parent / "locales" / lang / "vm.json"
    catalog = json.loads(vm_json.read_text(encoding="utf-8"))
    assert catalog.get(key), f"{key} missing from {lang}/vm.json"
    assert catalog[key] != key
    if key in ("availability.window_too_long", "availability.start_too_far_in_future"):
        assert "{days}" in catalog[key]
