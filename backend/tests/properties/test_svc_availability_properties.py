"""可用時段月曆（vm_request_availability_service）的純計算不變量。

月曆用事件累加的方式算每一格的容量（``_build_reserved_capacity_timeline``），
送出時的容量檢查逐點扣（``placement_support.apply_reserved_requests_to_capacities``）；
兩條路要得到同樣的答案，否則格子顯示有空、送出卻被擋。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from app.domain.placement.schemas import NodeCapacity, PlacementRequest
from app.exceptions import BadRequestError
from app.models import UserRole
from app.services.vm import placement_support as ps
from app.services.vm import vm_request_availability_service as av
from app.utils.timeutil import normalize_datetime

GIB = 1024**3
MIB = 1024**2
NODE_NAMES = ("pve1", "pve2", "pve3")
ANCHOR = datetime(2027, 3, 1, 0, 0, tzinfo=UTC)


@st.composite
def baselines(draw: st.DrawFn) -> list[NodeCapacity]:
    names = draw(st.lists(st.sampled_from(NODE_NAMES), min_size=1, max_size=3, unique=True))
    result = []
    for name in names:
        total_mem = draw(st.integers(min_value=1, max_value=256)) * GIB
        result.append(
            NodeCapacity(
                node=name,
                status=draw(st.sampled_from(["online", "online", "offline"])),
                gpu_count=2,
                allocatable_gpu_slots=draw(st.integers(min_value=0, max_value=3)),
                candidate=draw(st.booleans()),
                total_cpu_cores=64.0,
                # 以百分之一核為單位，避免把兩條路徑的四捨五入差異當成不一致
                allocatable_cpu_cores=draw(st.integers(min_value=0, max_value=6400)) / 100,
                total_memory_bytes=total_mem,
                allocatable_memory_bytes=draw(st.integers(min_value=0, max_value=total_mem)),
                total_disk_bytes=4096 * GIB,
                allocatable_disk_bytes=draw(st.integers(min_value=0, max_value=4096)) * GIB,
            )
        )
    return result


@st.composite
def reservations(draw: st.DrawFn) -> list[SimpleNamespace]:
    items = []
    for _ in range(draw(st.integers(min_value=0, max_value=8))):
        start = ANCHOR + timedelta(minutes=draw(st.integers(-3 * 1440, 6 * 1440)))
        end = draw(
            st.one_of(
                st.none(),
                st.integers(-120, 4 * 1440).map(lambda m, s=start: s + timedelta(minutes=m)),
            )
        )
        naive = draw(st.booleans())
        items.append(
            SimpleNamespace(
                vmid=draw(st.one_of(st.none(), st.none(), st.integers(100, 999))),
                start_at=start.replace(tzinfo=None) if naive else start,
                end_at=end.replace(tzinfo=None) if naive and end is not None else end,
                assigned_node=draw(st.sampled_from([*NODE_NAMES, "", "ghost"])),
                resource_type=draw(st.sampled_from(["vm", "lxc"])),
                cores=draw(st.one_of(st.none(), st.integers(1, 8))),
                memory=draw(st.one_of(st.none(), st.integers(128, 32768))),
                disk_size=draw(st.one_of(st.none(), st.integers(0, 200))),
                rootfs_size=draw(st.one_of(st.none(), st.integers(0, 200))),
                gpu_mapping_id=draw(st.sampled_from([None, "", "gpu-a"])),
            )
        )
    return items


# ── 月曆與送出檢查一致 ────────────────────────────────────────────────────


def _expected_slot_capacities(baseline, reserved, slot_start):
    """一格的容量，等於該格內所有檢查點（格子起點與格內每筆預約的開始時間）
    逐筆扣掉生效預約後的逐項最小值——送出檢查（window_checkpoints）看的就是
    這些點，所以格子要放得下整格，不能只看整點那一刻。"""
    # 檢查點直接用送出檢查的 window_checkpoints（格子起點加格內每筆預約的
    # 開始時間），不要在這裡另寫一份集合規則，否則兩邊的定義會慢慢分岔
    checkpoints = ps.window_checkpoints(
        start_at=slot_start,
        end_at=slot_start + timedelta(hours=1),
        reserved_requests=reserved,
        normalize_datetime_fn=normalize_datetime,
    )
    results = [
        ps.apply_reserved_requests_to_capacities(
            baseline_capacities=baseline,
            reserved_requests=reserved,
            at_time=checkpoint,
            normalize_datetime_fn=normalize_datetime,
            request_capacity_tuple_fn=ps.request_capacity_tuple,
        )
        for checkpoint in checkpoints
    ]
    expected = []
    for index, base in enumerate(baseline):
        merged = results[0][index].model_copy(deep=True)
        for result in results[1:]:
            other = result[index]
            merged.allocatable_cpu_cores = min(
                merged.allocatable_cpu_cores, other.allocatable_cpu_cores
            )
            merged.allocatable_memory_bytes = min(
                merged.allocatable_memory_bytes, other.allocatable_memory_bytes
            )
            # 節點層磁碟是 root fs，兩邊都不扣：預約的磁碟只記在受管儲存區
            merged.allocatable_disk_bytes = base.allocatable_disk_bytes
            merged.allocatable_gpu_slots = min(
                merged.allocatable_gpu_slots, other.allocatable_gpu_slots
            )
            # 生效預約的筆數取檢查點最大值（與月曆取逐項最差值同規則）
            merged.running_resources = max(
                merged.running_resources, other.running_resources
            )
        deducted = (
            merged.allocatable_cpu_cores != base.allocatable_cpu_cores
            or merged.allocatable_memory_bytes != base.allocatable_memory_bytes
            or merged.allocatable_gpu_slots != base.allocatable_gpu_slots
            or merged.running_resources != base.running_resources
            # 可用量已是 0 時扣減不會改變數值，但 candidate 仍被重算
            or any(result[index].candidate != base.candidate for result in results)
        )
        if deducted:
            # 有預約扣過才重算 candidate（同 apply_reserved_requests_to_capacities）
            ps.refresh_node_candidate(merged)
        expected.append(merged)
    return expected


@settings(max_examples=150)
@example(
    baseline=[
        NodeCapacity(
            node="pve1",
            status="online",
            gpu_count=2,
            allocatable_gpu_slots=0,
            running_resources=0,
            guest_soft_limit=0,
            guest_pressure_ratio=0.0,
            guest_overloaded=False,
            candidate=False,
            cpu_ratio=0.0,
            memory_ratio=0.0,
            disk_ratio=0.0,
            physical_cpu_cores=0,
            total_cpu_cores=64.0,
            allocatable_cpu_cores=1.01,
            total_memory_bytes=1073741824,
            allocatable_memory_bytes=0,
            total_disk_bytes=4398046511104,
            allocatable_disk_bytes=0,
        ),
        NodeCapacity(
            node="pve2",
            status="online",
            gpu_count=2,
            allocatable_gpu_slots=0,
            running_resources=0,
            guest_soft_limit=0,
            guest_pressure_ratio=0.0,
            guest_overloaded=False,
            candidate=False,
            cpu_ratio=0.0,
            memory_ratio=0.0,
            disk_ratio=0.0,
            physical_cpu_cores=0,
            total_cpu_cores=64.0,
            allocatable_cpu_cores=0.0,
            total_memory_bytes=1073741824,
            allocatable_memory_bytes=0,
            total_disk_bytes=4398046511104,
            allocatable_disk_bytes=0,
        ),
    ],
    reserved=[
        SimpleNamespace(
            vmid=None,
            start_at=datetime(2027, 3, 1, 0, 1, tzinfo=UTC),
            end_at=None,
            assigned_node="pve1",
            resource_type="vm",
            cores=None,
            memory=None,
            disk_size=None,
            rootfs_size=None,
            gpu_mapping_id=None,
        ),
        SimpleNamespace(
            vmid=None,
            start_at=datetime(2027, 3, 1, 0, 0, tzinfo=UTC),
            end_at=datetime(2027, 3, 1, 0, 1, tzinfo=UTC),
            assigned_node="pve1",
            resource_type="vm",
            cores=None,
            memory=None,
            disk_size=None,
            rootfs_size=None,
            gpu_mapping_id=None,
        ),
    ],
    days=1,
    skip_minutes=0,
)
@given(
    baseline=baselines(),
    reserved=reservations(),
    days=st.integers(min_value=1, max_value=5),
    skip_minutes=st.integers(min_value=0, max_value=36 * 60),
)
def test_calendar_timeline_matches_point_by_point_subtraction(
    baseline, reserved, days: int, skip_minutes: int
) -> None:
    """月曆每一格的容量，等於該格內所有檢查點逐筆扣掉生效預約後的逐項最小值
    （含無期限、已建機與 naive 時間的預約；非整點開始的預約也扣在它所在的格子）。

    Regression: 257a211c3 月曆把沒有結束時間的預約整筆略過，格子顯示有空，
    送出時的容量檢查（無期限一直佔著）卻擋下。已建機的預約兩邊都不扣（dd436ce3 的規則）。
    @example 固定的一筆 00:00–00:01 與一筆 00:01 起的無期限預約：兩筆永遠不
    同時生效，00:00 那格只能扣一筆；整格加總會扣兩筆、CPU 從 1.01 算成 0。
    """
    slots = av._availability_slot_starts(
        day_anchor=ANCHOR, days=days, start_anchor=ANCHOR + timedelta(minutes=skip_minutes)
    )
    timeline = av._build_reserved_capacity_timeline(
        baseline_capacities=baseline, reserved_requests=reserved, slot_starts=slots
    )
    assert list(timeline) == slots
    for slot in slots:
        expected = _expected_slot_capacities(baseline, reserved, slot)
        actual = timeline[slot]
        assert [item.node for item in actual] == [item.node for item in expected]
        for got, want in zip(actual, expected, strict=True):
            assert got.allocatable_cpu_cores == pytest.approx(want.allocatable_cpu_cores, abs=0.006)
            assert got.allocatable_memory_bytes == want.allocatable_memory_bytes
            assert got.allocatable_disk_bytes == want.allocatable_disk_bytes
            assert got.allocatable_gpu_slots == want.allocatable_gpu_slots
            assert got.running_resources == want.running_resources
            assert got.candidate == want.candidate


@given(baseline=baselines(), reserved=reservations())
def test_timeline_does_not_mutate_the_baseline(baseline, reserved) -> None:
    """月曆計算不改動傳進來的基準容量（各格共用的清單下游只讀）；沒有格子時回空的對照表。"""
    snapshot = [item.model_dump() for item in baseline]
    slots = av._availability_slot_starts(day_anchor=ANCHOR, days=2, start_anchor=ANCHOR)
    av._build_reserved_capacity_timeline(
        baseline_capacities=baseline, reserved_requests=reserved, slot_starts=slots
    )
    assert [item.model_dump() for item in baseline] == snapshot
    assert av._build_reserved_capacity_timeline(
        baseline_capacities=baseline, reserved_requests=reserved, slot_starts=[]
    ) == {}


@given(days=st.integers(min_value=1, max_value=90), skip=st.integers(min_value=-600, max_value=200 * 24 * 60))
def test_slot_starts_are_the_hours_from_the_anchor_onwards(days: int, skip: int) -> None:
    """月曆的格子是錨點起每小時一格、共 days 天，只留不早於 start_anchor 的，嚴格遞增。"""
    start_anchor = ANCHOR + timedelta(minutes=skip)
    slots = av._availability_slot_starts(day_anchor=ANCHOR, days=days, start_anchor=start_anchor)
    every_hour = [ANCHOR + timedelta(hours=h) for h in range(days * 24)]
    assert slots == [slot for slot in every_hour if slot >= start_anchor]
    assert all(b - a == timedelta(hours=1) for a, b in zip(slots, slots[1:], strict=False))


# ── 範本約束兩邊一致 ──────────────────────────────────────────────────────


@given(
    resource_type=st.sampled_from(["vm", "lxc"]),
    ostemplate=st.one_of(st.none(), st.just(""), st.just("local:vztmpl/alpine.tar.xz")),
    template_id=st.one_of(st.none(), st.integers(min_value=100, max_value=99999)),
)
def test_template_constraints_match_placement_request_conversion(
    resource_type: str, ostemplate: str | None, template_id: int | None
) -> None:
    """月曆與送出用的範本約束和 ``placement_support.to_placement_request`` 一致（docstring：「對齊」）。"""
    constraint = av._template_constraints(
        resource_type=resource_type, ostemplate=ostemplate, template_id=template_id
    )
    request = ps.to_placement_request(
        SimpleNamespace(
            resource_type=resource_type, cores=1, memory=512, disk_size=None,
            rootfs_size=None, ostemplate=ostemplate, template_id=template_id,
            gpu_mapping_id=None, placement_group_id=None,
        )
    )
    assert constraint == (request.ostemplate or None, request.template_vmid)


@given(value=st.text(max_size=80))
def test_resolve_timezone_is_total(value: str) -> None:
    """任何時區字串不是解析成 ZoneInfo，就是 400（BadRequestError），不會漏出其他例外變成 500。"""
    try:
        zone = av._resolve_timezone(value)
    except BadRequestError:
        return
    assert isinstance(zone, ZoneInfo)


# ── 占用比例 ──────────────────────────────────────────────────────────────

amounts = st.floats(min_value=-1e12, max_value=1e12, allow_nan=False)


@given(total=amounts, remaining=amounts, more=st.floats(min_value=0, max_value=1e12, allow_nan=False))
def test_usage_share_is_a_bounded_monotone_fraction(total: float, remaining: float, more: float) -> None:
    """占用比例在 [0, 1]；剩下越多占用越低；總量不是正數時是 0。"""
    share = av._usage_share(total=total, remaining=remaining)
    assert 0.0 <= share <= 1.0
    assert av._usage_share(total=total, remaining=remaining + more) <= share
    if total <= 0:
        assert share == 0.0


@given(values=st.lists(st.tuples(amounts, amounts), min_size=3, max_size=3))
def test_dominant_share_is_at_least_the_average(values) -> None:
    """三項資源的最高占用不小於平均占用，兩者都在 [0, 1]。"""
    (tc, rc), (tm, rm), (td, rd) = values
    kwargs = {
        "total_cpu": tc, "remaining_cpu": rc, "total_memory": int(tm),
        "remaining_memory": int(rm), "total_disk": int(td), "remaining_disk": int(rd),
    }
    dominant = av._dominant_share(**kwargs)
    average = av._average_share(**kwargs)
    assert 0.0 <= average <= dominant + 1e-12 <= 1.0 + 1e-12


# ── 熱門時段只標示、不縮減容量 ────────────────────────────────────────────

ratios = st.floats(min_value=0, max_value=5, allow_nan=False)


@given(
    baseline=baselines(),
    roomy=st.booleans(),
    demand=ratios,
    pressure=ratios,
    instances=st.integers(1, 3),
)
def test_pressure_marks_slots_as_limited_without_changing_feasibility(
    baseline, roomy: bool, demand: float, pressure: float, instances: int
) -> None:
    """需求與待審壓力只標示熱門，不影響放不放得下；計算也不改到傳入的容量。"""
    update: dict[str, object] = {"guest_soft_limit": 10}
    if roomy:
        # 隨機容量多半放不下，另外保證一半的例子有空位
        update |= {
            "status": "online",
            "allocatable_cpu_cores": 4.0,
            "allocatable_memory_bytes": 4 * GIB,
        }
    baseline = [item.model_copy(update=update) for item in baseline]
    snapshot = [item.model_dump() for item in baseline]
    request = PlacementRequest(
        resource_type="lxc", cores=2, memory_mb=2048, disk_gb=8, instance_count=instances
    )

    def slot(demand_ratio: float, pending_pressure: float):
        return av._lite_slot_from_capacities(
            request=request,
            effective_resource_type="lxc",
            adjusted_nodes=baseline,
            storage_pools_by_node={},
            has_managed_storage=False,
            disk_overcommit_ratio=1.0,
            tuning=None,
            slot_start=ANCHOR,
            slot_end=ANCHOR + timedelta(hours=1),
            demand_ratio=demand_ratio,
            pending_pressure=pending_pressure,
            placement_strategy="balanced",
        )

    quiet, busy = slot(0.0, 0.0), slot(demand, pressure)
    assert busy.feasible == quiet.feasible
    assert busy.recommended_nodes == quiet.recommended_nodes
    assert (busy.status == "unavailable") == (quiet.status == "unavailable")
    assert [item.model_dump() for item in baseline] == snapshot


# ── 推薦時段與每日摘要 ────────────────────────────────────────────────────

STATUSES = ("available", "limited", "unavailable", "policy_blocked")


@st.composite
def day_slots(draw: st.DrawFn):
    day = date(2027, 3, 1)
    hours = draw(st.lists(st.integers(min_value=0, max_value=23), unique=True, max_size=24))
    slots = []
    for hour in hours:
        start = datetime(2027, 3, 1, hour, tzinfo=UTC)
        status = draw(st.sampled_from(STATUSES))
        # limited 有兩種：放得下但熱門（feasible=True）與只放得下一部分
        # （feasible=False）。兩種都要產生，否則測試永遠看不到不可行的
        # limited 會不會被推薦；available 一定可行，其餘狀態一定不可行
        if status == "limited":
            feasible = draw(st.booleans())
        else:
            feasible = status == "available"
        slots.append(
            av.VMRequestAvailabilitySlot(
                start_at=start, end_at=start + timedelta(hours=1), date=day, hour=hour,
                within_policy=status != "policy_blocked",
                feasible=feasible,
                status=status, label=status, summary=status,
            )
        )
    return day, slots


@given(data=day_slots())
def test_recommended_slots_are_the_best_available_first(data) -> None:
    """推薦時段最多 6 個、只從可行且可申請／熱門的格子裡挑、可申請的全排在熱門之前、同狀態依時刻排序。"""
    _day, slots = data
    picked = av._pick_recommended_slots(slots)
    usable = [
        slot
        for slot in slots
        if slot.feasible and slot.status in {"available", "limited"}
    ]
    assert len(picked) == min(6, len(usable))
    assert all(slot in usable for slot in picked)
    # 只放得下一部分的 limited（feasible=False）不可被推薦
    assert all(slot.feasible for slot in picked)
    order = [(av._STATUS_PRIORITY[slot.status], slot.hour) for slot in picked]
    assert order == sorted(order)
    # 被跳過的可申請時段不會比任何被選中的熱門時段更好
    if any(slot.status == "limited" for slot in picked):
        assert all(slot in picked for slot in usable if slot.status == "available")


@given(data=day_slots())
def test_day_summary_partitions_the_hours(data) -> None:
    """每日摘要把每一格分到剛好一種狀態；最佳時刻最多 3 個，而且都是可申請或熱門。"""
    day, slots = data
    summary = av._summarize_day(day, slots)
    buckets = [
        summary.available_hours, summary.limited_hours,
        summary.blocked_hours, summary.unavailable_hours,
    ]
    assert sorted(hour for bucket in buckets for hour in bucket) == sorted(s.hour for s in slots)
    assert len(summary.best_hours) <= 3
    assert set(summary.best_hours) <= set(summary.available_hours) | set(summary.limited_hours)
    # best_hours 來自推薦時段，只放得下一部分的 limited 不可出現在裡面
    feasible_hours = {
        slot.hour
        for slot in slots
        if slot.feasible and slot.status in {"available", "limited"}
    }
    assert set(summary.best_hours) <= feasible_hours


def test_partial_limited_slot_is_not_recommended() -> None:
    """只放得下一部分的時段（status=limited、feasible=False）不進推薦與
    每日摘要的 best_hours；放得下但熱門的 limited（feasible=True）可以。"""
    day = date(2027, 3, 1)

    def slot(hour: int, status: str, feasible: bool):
        start = datetime(2027, 3, 1, hour, tzinfo=UTC)
        return av.VMRequestAvailabilitySlot(
            start_at=start, end_at=start + timedelta(hours=1), date=day, hour=hour,
            within_policy=True, feasible=feasible, status=status,
            label=status, summary=status,
        )

    slots = [
        slot(8, "limited", False),
        slot(9, "available", True),
        slot(10, "limited", True),
    ]
    picked = av._pick_recommended_slots(slots)
    assert [item.hour for item in picked] == [9, 10]
    summary = av._summarize_day(day, slots)
    assert summary.best_hours == [9, 10]
    # limited 的分類仍按狀態計入，不因不可行就消失
    assert summary.limited_hours == [8, 10]


@given(
    resources=st.lists(
        st.builds(
            SimpleNamespace,
            node=st.sampled_from([*NODE_NAMES, None, ""]),
            name=st.sampled_from([None, "", "web", "db"]),
            resource_type=st.sampled_from(["qemu", "lxc"]),
            vmid=st.integers(100, 999),
        ),
        max_size=20,
    )
)
def test_resource_stack_counts_every_machine_once(resources) -> None:
    """節點上的機器堆疊：每台機器剛好算一次，沒有節點的歸到 unknown。"""
    stacks = av._build_resource_stack_by_node(resources)
    assert sum(sum(counter.values()) for counter in stacks.values()) == len(resources)
    assert None not in stacks and "" not in stacks


# ── 時段上下限 ────────────────────────────────────────────────────────────


@given(
    start_offset=st.integers(min_value=-60 * 24 * 365, max_value=60 * 24 * 365 * 12),
    length=st.one_of(st.none(), st.integers(min_value=0, max_value=60 * 24 * 365 * 12)),
)
def test_window_bounds_reject_too_long_or_out_of_range_start(
    start_offset: int, length: int | None
) -> None:
    """時段超過 3650 天、或開始時間早於現在一天以上、晚於現在 3650 天以上就
    擋下（400）；無期限只檢查開始時間。

    距離門檻一分鐘以內的值不判斷，避免測試執行當下的時間差影響結果。
    """
    now = datetime.now(UTC)
    start = now + timedelta(minutes=start_offset)
    end = None if length is None else start + timedelta(minutes=length)
    limit = av.MAX_REQUEST_WINDOW_DAYS * 24 * 60
    past_limit = -24 * 60
    future_limit = limit
    if abs(start_offset - past_limit) <= 1 or abs(start_offset - future_limit) <= 1:
        return
    too_long = length is not None and length > limit
    too_early = start_offset < past_limit
    too_late = start_offset > future_limit
    if too_long or too_early or too_late:
        with pytest.raises(BadRequestError):
            av.ensure_window_bounds(start_at=start, end_at=end)
    else:
        av.ensure_window_bounds(start_at=start, end_at=end)


# ── 預覽別的身分 ──────────────────────────────────────────────────────────


@given(
    user_role=st.sampled_from(list(UserRole)),
    superuser=st.booleans(),
    policy_role=st.one_of(st.none(), st.sampled_from(list(UserRole))),
)
def test_only_admins_can_preview_another_roles_policy(
    user_role: UserRole, superuser: bool, policy_role: UserRole | None
) -> None:
    """只有管理員能用 policy_role 預覽其他身分的可用時段；其他人帶了也照自己的身分算。

    Regression: 23827eb28 原本 ``policy_role or 自己的身分``，學生能用管理員政策看可用時段。
    """
    user = SimpleNamespace(role=user_role, is_superuser=superuser)
    request_in = av.VMRequestAvailabilityRequest(policy_role=policy_role)
    with mock.patch.object(av, "_build_availability_response") as build:
        av.assess_request(session=None, current_user=user, request_in=request_in)  # type: ignore[arg-type]
    used = build.call_args.kwargs["role"]
    # 管理員＝有 ADMIN_ACCESS：角色是 admin，或帳號是 superuser
    is_admin = user_role == UserRole.admin or superuser
    if policy_role is not None and is_admin:
        assert used == policy_role
    else:
        assert used == user_role
