"""選點（placement_support）的純計算不變量：已分配規格、檢查點、預約扣抵、節點能不能放。

只測不查 PVE、不開 session 的函式；VMRequest 用 ``SimpleNamespace`` 代替，
節點容量用 domain 的 pydantic 模型。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from app.domain.placement.config import settings as placement_settings
from app.domain.placement.schemas import NodeCapacity, NodeSnapshot, ResourceSnapshot
from app.services.vm import placement_support as ps
from app.utils.timeutil import normalize_datetime

GIB = 1024**3
MIB = 1024**2
NODE_NAMES = ("pve1", "pve2", "pve3")

base_times = st.datetimes(
    min_value=datetime(2025, 1, 1), max_value=datetime(2030, 1, 1), timezones=st.just(UTC)
)


def _node_capacity(name: str, draw: st.DrawFn) -> NodeCapacity:
    total_cpu = draw(st.integers(min_value=1, max_value=128))
    total_mem = draw(st.integers(min_value=1, max_value=512)) * GIB
    return NodeCapacity(
        node=name,
        status=draw(st.sampled_from(["online", "online", "offline"])),
        gpu_count=draw(st.integers(min_value=0, max_value=4)),
        allocatable_gpu_slots=draw(st.integers(min_value=0, max_value=4)),
        running_resources=draw(st.integers(min_value=0, max_value=40)),
        guest_soft_limit=draw(st.integers(min_value=0, max_value=60)),
        candidate=draw(st.booleans()),
        total_cpu_cores=float(total_cpu),
        allocatable_cpu_cores=draw(
            st.floats(min_value=0, max_value=float(total_cpu), allow_nan=False)
        ),
        total_memory_bytes=total_mem,
        allocatable_memory_bytes=draw(st.integers(min_value=0, max_value=total_mem)),
        total_disk_bytes=draw(st.integers(min_value=1, max_value=4096)) * GIB,
        allocatable_disk_bytes=draw(st.integers(min_value=0, max_value=4096)) * GIB,
    )


@st.composite
def capacity_lists(draw: st.DrawFn) -> list[NodeCapacity]:
    names = draw(st.lists(st.sampled_from(NODE_NAMES), min_size=1, max_size=3, unique=True))
    return [_node_capacity(name, draw) for name in names]


def _dump(capacities: list[NodeCapacity]) -> list[dict]:
    return [item.model_dump() for item in capacities]


# ── 已分配規格（關機的機器也算） ─────────────────────────────────────────


@st.composite
def committed_scenarios(draw: st.DrawFn):
    names = draw(st.lists(st.sampled_from(NODE_NAMES), min_size=1, max_size=3, unique=True))
    nodes = [
        NodeSnapshot(
            node=name,
            status="online",
            maxcpu=draw(st.integers(min_value=1, max_value=64)),
            maxmem_bytes=draw(st.integers(min_value=1, max_value=256)) * GIB,
        )
        for name in names
    ]
    capacities = [_node_capacity(name, draw) for name in names]
    resources = [
        ResourceSnapshot(
            vmid=vmid,
            node=draw(st.sampled_from(NODE_NAMES)),
            status=draw(st.sampled_from(["running", "stopped"])),
            maxcpu=draw(st.integers(min_value=0, max_value=16)),
            maxmem_bytes=draw(st.integers(min_value=0, max_value=64)) * GIB,
        )
        for vmid in draw(
            st.lists(st.integers(min_value=100, max_value=999), max_size=12, unique=True)
        )
    ]
    excluded = set(
        draw(st.lists(st.sampled_from([r.vmid for r in resources] or [0]), max_size=3))
    )
    cpu_ratio = draw(st.floats(min_value=0.5, max_value=4.0, allow_nan=False))
    mem_ratio = draw(st.floats(min_value=0.5, max_value=2.0, allow_nan=False))
    return nodes, capacities, resources, excluded, cpu_ratio, mem_ratio


def _apply(nodes, capacities, resources, excluded, cpu_ratio, mem_ratio) -> list[NodeCapacity]:
    copies = [item.model_copy(deep=True) for item in capacities]
    ps.apply_committed_allocations(
        {item.node: item for item in copies},
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=cpu_ratio,
        memory_overcommit_ratio=mem_ratio,
        excluded_vmids=excluded,
    )
    return copies


@given(scenario=committed_scenarios())
def test_committed_allocations_only_tighten_and_are_idempotent(scenario) -> None:
    """套用已分配規格只會收緊容量、不會變負數，候選只會被取消；重複套用結果不變。

    Regression: 1565d398 原本只看此刻的使用率，下課關機的機器像不存在，
    新申請照樣通過，等全部開機才擠不下。
    """
    nodes, capacities, resources, excluded, cpu_ratio, mem_ratio = scenario
    once = _apply(nodes, capacities, resources, excluded, cpu_ratio, mem_ratio)
    for before, after in zip(capacities, once, strict=True):
        assert 0 <= after.allocatable_cpu_cores <= before.allocatable_cpu_cores
        assert 0 <= after.allocatable_memory_bytes <= before.allocatable_memory_bytes
        assert after.allocatable_disk_bytes == before.allocatable_disk_bytes
        if after.candidate:
            assert before.candidate
            assert after.allocatable_cpu_cores > 0
            assert after.allocatable_memory_bytes > 0
    twice = _apply(nodes, once, resources, excluded, cpu_ratio, mem_ratio)
    assert _dump(twice) == _dump(once)


@given(scenario=committed_scenarios())
def test_powered_off_machines_count_the_same_as_running_ones(scenario) -> None:
    """機器開機或關機，扣掉的已分配量都一樣（看分配規格，不看此刻狀態）。

    Regression: 1565d398 關機的機器原本完全不算。
    """
    nodes, capacities, resources, excluded, cpu_ratio, mem_ratio = scenario
    flipped = [
        guest.model_copy(
            update={"status": "stopped" if guest.status == "running" else "running"}
        )
        for guest in resources
    ]
    assert _dump(_apply(nodes, capacities, resources, excluded, cpu_ratio, mem_ratio)) == _dump(
        _apply(nodes, capacities, flipped, excluded, cpu_ratio, mem_ratio)
    )


@given(scenario=committed_scenarios(), extra_cpu=st.integers(1, 16), extra_mem=st.integers(1, 64))
def test_more_guests_never_free_capacity(scenario, extra_cpu: int, extra_mem: int) -> None:
    """多一台機器只會讓可用量變少或不變；排除名單裡的範本母機完全不算。"""
    nodes, capacities, resources, excluded, cpu_ratio, mem_ratio = scenario
    base = _apply(nodes, capacities, resources, excluded, cpu_ratio, mem_ratio)
    newcomer = ResourceSnapshot(
        vmid=5000, node=nodes[0].node, maxcpu=extra_cpu, maxmem_bytes=extra_mem * GIB
    )
    more = _apply(nodes, capacities, [*resources, newcomer], excluded, cpu_ratio, mem_ratio)
    for a, b in zip(base, more, strict=True):
        assert b.allocatable_cpu_cores <= a.allocatable_cpu_cores
        assert b.allocatable_memory_bytes <= a.allocatable_memory_bytes
    ignored = _apply(
        nodes, capacities, [*resources, newcomer], excluded | {5000}, cpu_ratio, mem_ratio
    )
    assert _dump(ignored) == _dump(base)


@given(scenario=committed_scenarios())
def test_node_fully_committed_has_no_cpu_left(scenario) -> None:
    """已分配 vCPU 達到「實體核心 × 超賣倍率」的節點，可用 CPU 是 0、不是候選。"""
    nodes, capacities, resources, excluded, cpu_ratio, mem_ratio = scenario
    target = nodes[0]
    hog = ResourceSnapshot(
        vmid=6000,
        node=target.node,
        maxcpu=int(target.maxcpu * max(cpu_ratio, 1.0)) + 1,
        maxmem_bytes=0,
    )
    result = _apply(nodes, capacities, [*resources, hog], excluded - {6000}, cpu_ratio, mem_ratio)
    assert result[0].allocatable_cpu_cores == 0
    assert result[0].candidate is False


# ── 容量檢查點 ────────────────────────────────────────────────────────────


@st.composite
def reservation_windows(draw: st.DrawFn):
    start = draw(base_times)
    length = draw(st.integers(min_value=1, max_value=7 * 24 * 60))
    end = start + timedelta(minutes=length)
    reservations = []
    for _ in range(draw(st.integers(min_value=0, max_value=8))):
        r_start = start + timedelta(minutes=draw(st.integers(-3 * 24 * 60, length + 600)))
        open_ended = draw(st.integers(min_value=0, max_value=3)) == 0
        r_end = None if open_ended else r_start + timedelta(minutes=draw(st.integers(1, 3000)))
        # 檢查點只看開始時間；有的申請以 naive 時間存，視為 UTC
        naive = draw(st.booleans())
        reservations.append(
            SimpleNamespace(
                start_at=r_start.replace(tzinfo=None) if naive else r_start,
                end_at=(r_end.replace(tzinfo=None) if naive and r_end else r_end),
                demand=draw(st.integers(min_value=1, max_value=8)),
            )
        )
    return start, end, reservations


def _occupancy(reservations, at: datetime) -> int:
    total = 0
    for item in reservations:
        r_start = normalize_datetime(item.start_at)
        r_end = normalize_datetime(item.end_at)
        if r_start <= at and (r_end is None or at < r_end):
            total += item.demand
    return total


@settings(max_examples=200)
@given(window=reservation_windows(), probes=st.lists(st.floats(0, 1, exclude_max=True), max_size=10))
def test_checkpoints_cover_the_peak_occupancy_of_the_window(window, probes) -> None:
    """時段內任何時刻的佔用都不超過檢查點上的最高佔用（含不在整點的重疊）。

    Regression: 23827eb2 檢查點原本只取整點，10:30–10:50 這類不跨整點的
    重疊（含 GPU）完全沒被檢查。
    """
    start, end, reservations = window
    points = ps.window_checkpoints(
        start_at=start,
        end_at=end,
        reserved_requests=reservations,
        normalize_datetime_fn=normalize_datetime,
    )
    assert points[0] == start
    assert points == sorted(set(points))
    assert all(start <= point < end for point in points)
    peak = max(_occupancy(reservations, point) for point in points)
    # timedelta 乘浮點數會四捨五入到微秒，接近 1 的比例可能剛好算到 end（不在時段內）
    moments = [
        moment
        for moment in (start + (end - start) * fraction for fraction in probes)
        if moment < end
    ]
    for item in reservations:
        for boundary in (normalize_datetime(item.start_at), normalize_datetime(item.end_at)):
            if boundary is not None and start <= boundary < end:
                moments.append(boundary)
    for moment in moments:
        assert _occupancy(reservations, moment) <= peak


@given(start=base_times, back=st.integers(min_value=0, max_value=600))
def test_empty_or_reversed_window_checks_only_its_start(start: datetime, back: int) -> None:
    """結束不晚於開始的時段只檢查開始那一刻。"""
    reservations = [SimpleNamespace(start_at=start - timedelta(minutes=5), end_at=None)]
    assert ps.window_checkpoints(
        start_at=start,
        end_at=start - timedelta(minutes=back),
        reserved_requests=reservations,
        normalize_datetime_fn=normalize_datetime,
    ) == [start]


# ── 預約扣抵 ──────────────────────────────────────────────────────────────


@st.composite
def reserved_requests(draw: st.DrawFn, *, provisioned: bool | None = None):
    items = []
    for _ in range(draw(st.integers(min_value=0, max_value=6))):
        start = draw(base_times)
        end = draw(st.one_of(st.none(), st.just(start + timedelta(hours=draw(st.integers(1, 500))))))
        is_built = draw(st.booleans()) if provisioned is None else provisioned
        items.append(
            SimpleNamespace(
                vmid=draw(st.integers(100, 999)) if is_built else None,
                start_at=start,
                end_at=end,
                assigned_node=draw(st.sampled_from([*NODE_NAMES, "", "ghost"])),
                resource_type=draw(st.sampled_from(["vm", "lxc"])),
                cores=draw(st.one_of(st.none(), st.integers(1, 16))),
                memory=draw(st.one_of(st.none(), st.integers(128, 65536))),
                disk_size=draw(st.one_of(st.none(), st.integers(0, 500))),
                rootfs_size=draw(st.one_of(st.none(), st.integers(0, 500))),
                gpu_mapping_id=draw(st.sampled_from([None, "", "  ", "gpu-a"])),
            )
        )
    return items


def _apply_reserved(baseline, reservations, at_time):
    return ps.apply_reserved_requests_to_capacities(
        baseline_capacities=baseline,
        reserved_requests=reservations,
        at_time=at_time,
        normalize_datetime_fn=normalize_datetime,
        request_capacity_tuple_fn=ps.request_capacity_tuple,
    )


@given(
    baseline=capacity_lists(),
    pending=reserved_requests(provisioned=False),
    built=reserved_requests(provisioned=True),
    at_time=base_times,
)
def test_built_reservations_are_never_subtracted_twice(baseline, pending, built, at_time) -> None:
    """已建出機器的申請（有 vmid）不再扣：它的用量已在 PVE 即時用量裡。

    Regression: dd436ce3 同一台機器被算兩份，節點提早被判成放不下。
    """
    assert _dump(_apply_reserved(baseline, [*pending, *built], at_time)) == _dump(
        _apply_reserved(baseline, pending, at_time)
    )
    assert _dump(_apply_reserved(baseline, built, at_time)) == _dump(baseline)


@given(baseline=capacity_lists(), reservations=reserved_requests(), at_time=base_times)
def test_reservations_only_reduce_capacity_and_leave_baseline_untouched(
    baseline, reservations, at_time
) -> None:
    """扣掉預約後各項可用量只會變少、不會變負數；傳進來的基準容量不被改動。"""
    snapshot = _dump(baseline)
    adjusted = _apply_reserved(baseline, reservations, at_time)
    assert _dump(baseline) == snapshot
    for before, after in zip(baseline, adjusted, strict=True):
        assert after.node == before.node
        assert 0 <= after.allocatable_cpu_cores <= before.allocatable_cpu_cores
        assert 0 <= after.allocatable_memory_bytes <= before.allocatable_memory_bytes
        assert 0 <= after.allocatable_disk_bytes <= before.allocatable_disk_bytes
        assert 0 <= after.allocatable_gpu_slots <= before.allocatable_gpu_slots


@given(baseline=capacity_lists(), reservations=reserved_requests(provisioned=False))
def test_open_ended_reservation_occupies_from_its_start_onwards(baseline, reservations) -> None:
    """沒有結束時間的預約從開始時間起一直佔著；開始之前完全不扣。"""
    target = baseline[0]
    start = datetime(2027, 6, 1, 10, 30, tzinfo=UTC)
    forever = SimpleNamespace(
        vmid=None, start_at=start, end_at=None, assigned_node=target.node,
        resource_type="lxc", cores=1, memory=512, disk_size=None, rootfs_size=None,
        gpu_mapping_id=None,
    )
    before = _apply_reserved(baseline, [forever], start - timedelta(seconds=1))
    assert _dump(before) == _dump(baseline)
    for years in (0, 1, 9):
        later = start + timedelta(days=365 * years)
        result = _apply_reserved(baseline, [forever], later)[0]
        assert result.allocatable_cpu_cores == max(target.allocatable_cpu_cores - 1, 0.0)
        assert result.allocatable_memory_bytes == max(target.allocatable_memory_bytes - 512 * MIB, 0)


@given(baseline=capacity_lists(), request=reserved_requests(provisioned=False))
def test_reserving_on_a_node_bounds_and_counts(baseline, request) -> None:
    """把一張申請記在節點上：可用量不變負數、執行中台數 +1、GPU 槽扣掉它佔的張數；節點不存在拋 ValueError。"""
    assume(request)
    item = request[0]
    nodes = [cap.model_copy(deep=True) for cap in baseline]
    target = nodes[0]
    before = target.model_copy(deep=True)
    ps.reserve_request_on_capacities(
        node_capacities=nodes,
        db_request=item,
        node_name=target.node,
        request_capacity_tuple_fn=ps.request_capacity_tuple,
        refresh_node_candidate_fn=ps.refresh_node_candidate,
    )
    assert target.running_resources == before.running_resources + 1
    assert target.allocatable_cpu_cores >= 0
    assert target.allocatable_memory_bytes >= 0
    assert target.allocatable_disk_bytes >= 0
    assert target.allocatable_gpu_slots == max(
        before.allocatable_gpu_slots - ps.request_gpu_slots(item), 0
    )
    with pytest.raises(ValueError):
        ps.reserve_request_on_capacities(
            node_capacities=nodes,
            db_request=item,
            node_name="not-a-node",
            request_capacity_tuple_fn=ps.request_capacity_tuple,
            refresh_node_candidate_fn=ps.refresh_node_candidate,
        )


# ── 節點能不能放 ──────────────────────────────────────────────────────────

host_kwargs = st.fixed_dictionaries(
    {
        "cores": st.floats(min_value=0.5, max_value=64, allow_nan=False),
        "memory_bytes": st.integers(min_value=128 * MIB, max_value=128 * GIB),
        "gpu_required": st.integers(min_value=0, max_value=2),
        "allowed_gpu_nodes": st.one_of(st.none(), st.sets(st.sampled_from(NODE_NAMES))),
        "allowed_nodes": st.one_of(st.none(), st.sets(st.sampled_from(NODE_NAMES))),
        "allowed_affinity_nodes": st.one_of(st.none(), st.sets(st.sampled_from(NODE_NAMES))),
    }
)


@given(
    capacities=capacity_lists(),
    kwargs=host_kwargs,
    disk_a=st.integers(0, 10**13),
    disk_b=st.integers(0, 10**13),
    managed=st.booleans(),
)
def test_host_check_ignores_node_disk(capacities, kwargs, disk_a: int, disk_b: int, managed: bool) -> None:
    """節點層的磁碟不影響能不能放：磁碟交給受管儲存池判斷，沒有受管儲存池時節點 maxdisk 是 PVE 的 root fs。

    Regression: dd436ce3 沒有受管儲存池時拿 root fs 當客體磁碟容量，每個節點都被判成放不下。
    """
    node = capacities[0]
    other = node.model_copy(update={"allocatable_disk_bytes": disk_b})
    first = ps.node_can_host_request(node, disk_bytes=disk_a, has_managed_storage=managed, **kwargs)
    second = ps.node_can_host_request(other, disk_bytes=disk_b, has_managed_storage=not managed, **kwargs)
    assert first is second
    assert ps.node_disk_bytes_for_capacity(disk_bytes=disk_a, has_managed_storage=managed) == 0


@given(
    capacities=capacity_lists(),
    kwargs=host_kwargs,
    more_cpu=st.floats(min_value=0, max_value=64, allow_nan=False),
    more_mem=st.integers(min_value=0, max_value=64 * GIB),
    more_gpu=st.integers(min_value=0, max_value=4),
)
def test_more_free_capacity_never_turns_a_fit_into_a_miss(
    capacities, kwargs, more_cpu: float, more_mem: int, more_gpu: int
) -> None:
    """節點多一些可用 CPU／記憶體／GPU 槽，原本放得下的仍放得下；白名單擋掉的節點一定放不下。"""
    node = capacities[0]
    roomier = node.model_copy(
        update={
            "allocatable_cpu_cores": node.allocatable_cpu_cores + more_cpu,
            "allocatable_memory_bytes": node.allocatable_memory_bytes + more_mem,
            "allocatable_gpu_slots": node.allocatable_gpu_slots + more_gpu,
            "gpu_count": node.gpu_count + more_gpu,
        }
    )
    fits = ps.node_can_host_request(node, disk_bytes=0, has_managed_storage=True, **kwargs)
    if fits:
        assert ps.node_can_host_request(roomier, disk_bytes=0, has_managed_storage=True, **kwargs)
        assert node.status == "online"
        assert node.allocatable_cpu_cores >= kwargs["cores"]
        assert node.allocatable_memory_bytes >= kwargs["memory_bytes"]
        assert node.running_resources < node.guest_soft_limit
        # GPU 白名單只回答「有沒有這張卡」，槽數另外算，不可超賣
        if kwargs["gpu_required"]:
            assert node.allocatable_gpu_slots >= kwargs["gpu_required"]
    for key in ("allowed_nodes", "allowed_affinity_nodes"):
        if kwargs[key] is not None and node.node not in kwargs[key]:
            assert not fits


@given(capacities=capacity_lists())
def test_refreshed_candidate_implies_usable_node(capacities) -> None:
    """重新判斷後的候選節點一定 online、各項可用量為正、沒有超過 guest 密度門檻。"""
    for node in capacities:
        ps.refresh_node_candidate(node)
        if node.candidate:
            assert node.status == "online"
            assert node.allocatable_cpu_cores > 0
            assert node.allocatable_memory_bytes > 0
            assert node.allocatable_disk_bytes > 0
            assert not node.guest_overloaded
        assert node.guest_overloaded is (
            node.guest_pressure_ratio >= placement_settings.guest_pressure_threshold
        )


# ── 申請單換算 ────────────────────────────────────────────────────────────


@given(
    resource_type=st.sampled_from(["vm", "lxc", None, "other"]),
    disk_size=st.one_of(st.none(), st.integers(-10, 70000)),
    rootfs_size=st.one_of(st.none(), st.integers(-10, 70000)),
)
def test_request_disk_is_always_positive_with_type_defaults(
    resource_type: str | None, disk_size: int | None, rootfs_size: int | None
) -> None:
    """申請磁碟一律是正數：VM 看 disk_size、其他看 rootfs_size；沒填或非正數時 VM 20、LXC 8。"""
    gb = ps.request_disk_gb(
        resource_type=resource_type, disk_size=disk_size, rootfs_size=rootfs_size
    )
    own = disk_size if resource_type == "vm" else rootfs_size
    if own is not None and own > 0:
        assert gb == own
    else:
        assert gb == (20 if resource_type == "vm" else 8)


@given(requests=reserved_requests())
def test_request_capacity_tuple_units(requests) -> None:
    """申請換算成 (CPU, 記憶體位元組, 磁碟位元組)：CPU 至少 1、記憶體以 MiB、磁碟以 GiB 計；GPU 只有填了 mapping 才佔一槽。"""
    for item in requests:
        cpu, mem, disk = ps.request_capacity_tuple(item)
        assert cpu == float(item.cores or 1) >= 1
        assert mem == (item.memory or 512) * MIB
        expected_gb = ps.request_disk_gb(
            resource_type=item.resource_type,
            disk_size=item.disk_size,
            rootfs_size=item.rootfs_size,
        )
        assert disk == expected_gb * GIB > 0
        assert ps.request_gpu_slots(item) == (1 if (item.gpu_mapping_id or "").strip() else 0)


@given(
    resource_type=st.sampled_from(["vm", "lxc"]),
    template_id=st.one_of(st.none(), st.integers(min_value=100, max_value=99999)),
    ostemplate=st.one_of(st.none(), st.just("local:vztmpl/debian-12.tar.zst")),
    gpu=st.sampled_from([None, "gpu-a"]),
)
def test_lxc_clone_carries_its_template_node_constraint(
    resource_type: str, template_id: int | None, ostemplate: str | None, gpu: str | None
) -> None:
    """帶範本的申請（VM 或 LXC 克隆）以 template_vmid 釘住節點、不帶 ostemplate；只有不帶範本的 LXC 才用 ostemplate。

    Regression: 174fd534 LXC 範本克隆原本兩個約束都是 None，placement 不受限地選節點，
    建機端再覆寫成範本節點，群組 affinity 與容量都記在錯的節點上。
    """
    db_request = SimpleNamespace(
        resource_type=resource_type, cores=2, memory=2048, disk_size=None, rootfs_size=None,
        ostemplate=ostemplate, template_id=template_id, gpu_mapping_id=gpu,
        placement_group_id=None,
    )
    request = ps.to_placement_request(db_request)
    assert request.template_vmid == template_id
    if template_id:
        assert request.ostemplate is None
    elif resource_type == "lxc":
        assert request.ostemplate == ostemplate
    else:
        assert request.ostemplate is None
    assert request.gpu_required == (1 if gpu else 0)
    assert request.instance_count == 1


# ── 排序鍵 ────────────────────────────────────────────────────────────────


@given(
    capacities=capacity_lists(),
    cores=st.floats(min_value=0.5, max_value=8, allow_nan=False),
    memory=st.integers(min_value=128 * MIB, max_value=16 * GIB),
    priority=st.integers(min_value=1, max_value=10),
)
def test_sort_key_prefers_current_node_then_priority_then_spread(
    capacities, cores: float, memory: int, priority: int
) -> None:
    """兩台一模一樣的節點：目前所在的節點排前面；沒有目前節點時優先序小的排前面，
    再來是這次已經放比較少台的排前面；不同名稱的節點排序鍵一定不同（全序）。"""
    base = capacities[0].model_copy(update={"status": "online"})
    a = base.model_copy(update={"node": "zzz"})
    b = base.model_copy(update={"node": "aaa"})

    def key(node, **kwargs):
        defaults = {"placements": {}, "priorities": {}, "strategy": "balanced",
                    "cores": cores, "memory_bytes": memory, "disk_bytes": 0}
        defaults.update(kwargs)
        return ps.placement_sort_key(node, **defaults)

    assert key(a, current_node="zzz") < key(b, current_node="zzz")
    assert key(a, priorities={"zzz": priority, "aaa": priority + 1}) < key(
        b, priorities={"zzz": priority, "aaa": priority + 1}
    )
    assert key(a, placements={"zzz": 0, "aaa": 1}) < key(b, placements={"zzz": 0, "aaa": 1})
    assert key(a) != key(b)
    assert key(a) == key(a)


# ── 範本名稱的 GPU 標記 ───────────────────────────────────────────────────

name_chars = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd"), whitelist_characters="-_."),
    max_size=20,
)


@given(prefix=name_chars, suffix=st.one_of(st.just(""), st.from_regex(r"\A[_.][a-z0-9._-]{0,10}\Z")),
       case=st.sampled_from(["-gpu", "-GPU", "-Gpu"]))
def test_gpu_marker_detected_before_extension_or_version(prefix: str, suffix: str, case: str) -> None:
    """名稱裡 ``-gpu``（不分大小寫）後面接結尾、``_`` 或 ``.`` 就是需要 GPU 的範本。"""
    assert ps._template_needs_gpu(prefix + case + suffix)
    assert ps._template_needs_gpu("  " + prefix + case + suffix + "  ")


@given(name=name_chars)
def test_names_without_the_marker_do_not_need_gpu(name: str) -> None:
    """名稱沒有 ``-gpu`` 標記（或後面還接著英數字，例如 ``-gpux``）時不需要 GPU。"""
    if "-gpu" not in name.lower():
        assert not ps._template_needs_gpu(name)
    assert not ps._template_needs_gpu(name.replace("-", "") + "-gpux")
