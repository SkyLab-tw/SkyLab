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
from hypothesis import given, settings
from hypothesis import strategies as st

from app.domain.placement.schemas import NodeCapacity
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


@settings(max_examples=150)
@given(
    baseline=baselines(),
    reserved=reservations(),
    days=st.integers(min_value=1, max_value=5),
    skip_minutes=st.integers(min_value=0, max_value=36 * 60),
)
def test_calendar_timeline_matches_point_by_point_subtraction(
    baseline, reserved, days: int, skip_minutes: int
) -> None:
    """月曆每一格的容量，等於在那一刻逐筆扣掉生效預約的結果（含無期限、已建機與 naive 時間的預約）。

    Regression: 257a211c3 月曆把沒有結束時間的預約整筆略過，格子顯示有空，
    送出時的容量檢查（無期限一直佔著）卻擋下。已建機的預約兩邊都不扣（dd436ce3 的規則）。
    """
    slots = av._availability_slot_starts(
        day_anchor=ANCHOR, days=days, start_anchor=ANCHOR + timedelta(minutes=skip_minutes)
    )
    timeline = av._build_reserved_capacity_timeline(
        baseline_capacities=baseline, reserved_requests=reserved, slot_starts=slots
    )
    assert list(timeline) == slots
    for slot in slots:
        expected = ps.apply_reserved_requests_to_capacities(
            baseline_capacities=baseline,
            reserved_requests=reserved,
            at_time=slot,
            normalize_datetime_fn=normalize_datetime,
            request_capacity_tuple_fn=ps.request_capacity_tuple,
        )
        actual = timeline[slot]
        assert [item.node for item in actual] == [item.node for item in expected]
        for got, want in zip(actual, expected, strict=True):
            assert got.allocatable_cpu_cores == pytest.approx(want.allocatable_cpu_cores, abs=0.006)
            assert got.allocatable_memory_bytes == want.allocatable_memory_bytes
            assert got.allocatable_disk_bytes == want.allocatable_disk_bytes
            assert got.allocatable_gpu_slots == want.allocatable_gpu_slots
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


# ── 熱門時段的保守調整 ────────────────────────────────────────────────────

ratios = st.floats(min_value=0, max_value=5, allow_nan=False)


@given(baseline=baselines(), demand=ratios, pressure=ratios, more=ratios)
def test_slot_adjustment_only_shrinks_and_is_monotone_in_demand(
    baseline, demand: float, pressure: float, more: float
) -> None:
    """熱門時段只會調低可用量（CPU／記憶體至少留 45%、磁碟至少 55%），需求壓力越高留得越少；候選只會被取消。"""
    snapshot = [item.model_dump() for item in baseline]
    low = av._adjust_node_capacities_for_slot(
        baseline_capacities=baseline, demand_ratio=demand, pending_pressure=pressure
    )
    high = av._adjust_node_capacities_for_slot(
        baseline_capacities=baseline, demand_ratio=demand + more, pending_pressure=pressure
    )
    assert [item.model_dump() for item in baseline] == snapshot
    for before, a, b in zip(baseline, low, high, strict=True):
        assert round(before.allocatable_cpu_cores * 0.45, 2) <= a.allocatable_cpu_cores
        assert a.allocatable_cpu_cores <= before.allocatable_cpu_cores
        assert int(before.allocatable_memory_bytes * 0.45) <= a.allocatable_memory_bytes
        assert a.allocatable_memory_bytes <= before.allocatable_memory_bytes
        assert int(before.allocatable_disk_bytes * 0.55) <= a.allocatable_disk_bytes
        assert a.allocatable_disk_bytes <= before.allocatable_disk_bytes
        assert b.allocatable_cpu_cores <= a.allocatable_cpu_cores
        assert b.allocatable_memory_bytes <= a.allocatable_memory_bytes
        assert b.allocatable_disk_bytes <= a.allocatable_disk_bytes
        if a.candidate:
            assert before.candidate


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
        slots.append(
            av.VMRequestAvailabilitySlot(
                start_at=start, end_at=start + timedelta(hours=1), date=day, hour=hour,
                within_policy=status != "policy_blocked", feasible=status == "available",
                status=status, label=status, summary=status,
            )
        )
    return day, slots


@given(data=day_slots())
def test_recommended_slots_are_the_best_available_first(data) -> None:
    """推薦時段最多 6 個、只從可申請／熱門裡挑、可申請的全排在熱門之前、同狀態依時刻排序。"""
    _day, slots = data
    picked = av._pick_recommended_slots(slots)
    usable = [slot for slot in slots if slot.status in {"available", "limited"}]
    assert len(picked) == min(6, len(usable))
    assert all(slot in usable for slot in picked)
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
    start_offset=st.integers(min_value=-60 * 24 * 365, max_value=60 * 24 * 365),
    length=st.one_of(st.none(), st.integers(min_value=0, max_value=60 * 24 * 365 * 12)),
)
def test_window_bounds_reject_too_long_or_too_far_in_the_past(
    start_offset: int, length: int | None
) -> None:
    """時段超過 3650 天、或開始時間早於現在一天以上就擋下（400）；無期限只檢查開始時間。

    距離門檻一分鐘以內的值不判斷，避免測試執行當下的時間差影響結果。
    """
    now = datetime.now(UTC)
    start = now + timedelta(minutes=start_offset)
    end = None if length is None else start + timedelta(minutes=length)
    limit = av.MAX_REQUEST_WINDOW_DAYS * 24 * 60
    past_limit = -24 * 60
    if abs(start_offset - past_limit) <= 1:
        return
    too_long = length is not None and length > limit
    too_early = start_offset < past_limit
    if too_long or too_early:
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
