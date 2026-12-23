"""放置（placement）的不變量：PVE 快照解析、節點容量、評分、儲存區試放、設定讀取。"""

import math
import string
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.domain.placement import advisor, policy, scorer, storage, window
from app.domain.placement.config import settings as placement_settings
from app.domain.placement.models import PlacementTuning, WorkingStoragePool
from app.domain.placement.schemas import (
    NodeCapacity,
    NodeSnapshot,
    PlacementRequest,
    ResourceSnapshot,
)

# ── 產生器 ────────────────────────────────────────────────────────────────

node_names = st.text(alphabet=string.ascii_lowercase + string.digits + "-", min_size=1, max_size=8)
byte_sizes = st.integers(0, 2**42)
load_values = st.none() | st.floats(0, 64, allow_nan=False)


@st.composite
def node_snapshot(draw: st.DrawFn, name: str | None = None) -> NodeSnapshot:
    return NodeSnapshot(
        node=name if name is not None else draw(node_names),
        status=draw(st.sampled_from(["online", "offline", "unknown"])),
        cpu_ratio=draw(st.floats(0, 1.5, allow_nan=False)),
        maxcpu=draw(st.integers(0, 256)),
        mem_bytes=draw(byte_sizes),
        maxmem_bytes=draw(byte_sizes),
        disk_bytes=draw(byte_sizes),
        maxdisk_bytes=draw(byte_sizes),
        gpu_count=draw(st.integers(0, 8)),
        current_loadavg_1=draw(load_values),
        average_loadavg_1=draw(load_values),
    )


@st.composite
def node_snapshots(draw: st.DrawFn) -> list[NodeSnapshot]:
    names = draw(st.lists(node_names, min_size=0, max_size=6, unique=True))
    return [draw(node_snapshot(name)) for name in names]


def resource_snapshots(names: list[str]) -> st.SearchStrategy[list[ResourceSnapshot]]:
    node = st.sampled_from(names + ["ghost-node"]) if names else st.just("ghost-node")
    return st.lists(
        st.builds(
            ResourceSnapshot,
            vmid=st.integers(100, 999_999),
            node=node,
            status=st.sampled_from(["running", "stopped", "paused", "unknown"]),
            maxcpu=st.integers(0, 64),
            maxmem_bytes=byte_sizes,
        ),
        max_size=40,
    )


overcommit_ratios = st.floats(0.0, 10.0, allow_nan=False)
shares = st.floats(0.0, 3.0, allow_nan=False)


@st.composite
def tunings(draw: st.DrawFn) -> PlacementTuning:
    """任意合法（非負）的調校值，包含把權重設成 0。"""
    non_negative = st.floats(0.0, 5.0, allow_nan=False)
    return PlacementTuning(
        reassignment_cost=draw(non_negative),
        peak_cpu_margin=draw(st.floats(1.0, 3.0)),
        peak_memory_margin=draw(st.floats(1.0, 3.0)),
        loadavg_warn_per_core=draw(st.floats(0.0, 3.0)),
        loadavg_max_per_core=draw(st.floats(0.01, 4.0)),
        loadavg_penalty_weight=draw(non_negative),
        disk_contention_warn_share=draw(st.floats(0.0, 2.0)),
        disk_contention_high_share=draw(st.floats(0.01, 2.0)),
        disk_penalty_weight=draw(non_negative),
        cpu_peak_warn_share=draw(st.floats(0.0, 2.0)),
        cpu_peak_high_share=draw(st.floats(0.01, 2.0)),
        memory_peak_warn_share=draw(st.floats(0.0, 2.0)),
        memory_peak_high_share=draw(st.floats(0.01, 2.0)),
        resource_weight_cpu=draw(non_negative),
        resource_weight_memory=draw(non_negative),
        resource_weight_disk=draw(non_negative),
        cpu_contention_weight=draw(non_negative),
        memory_overflow_weight=draw(non_negative),
    )


# ── PVE 快照解析 ──────────────────────────────────────────────────────────


@st.composite
def pve_node_rows(draw: st.DrawFn) -> list[dict]:
    names = draw(st.lists(node_names, max_size=8, unique=True))
    return [
        {
            "node": name,
            "status": draw(st.sampled_from(["online", "offline", "ONLINE", None])),
            "cpu": draw(st.none() | st.floats(0, 1)),
            "maxcpu": draw(st.none() | st.integers(0, 256)),
            "mem": draw(st.none() | byte_sizes),
            "maxmem": draw(st.none() | byte_sizes),
            "disk": draw(st.none() | byte_sizes),
            "maxdisk": draw(st.none() | byte_sizes),
            "uptime": draw(st.none() | st.integers(0, 10**8)),
        }
        for name in names
    ]


@given(rows=pve_node_rows(), data=st.data())
def test_disabled_nodes_never_reach_placement(rows: list[dict], data: st.DataObject) -> None:
    """管理員停用的節點不出現在快照裡，其他節點依原順序全部保留。

    Regression: 0f1bdb1d 停用的節點原本照樣被當成候選節點，申請可能落在
    管理員已經停用的節點上。
    """
    names = [row["node"] for row in rows]
    disabled = data.draw(st.sets(st.sampled_from(names)) if names else st.just(set()))
    gpu_counts = {name: data.draw(st.integers(0, 4)) for name in names}
    snapshots = advisor.parse_node_snapshots(
        rows, gpu_counts=gpu_counts, disabled_nodes=disabled
    )
    assert [s.node for s in snapshots] == [n for n in names if n not in disabled]
    for snap in snapshots:
        assert snap.gpu_count == gpu_counts[snap.node]
        assert snap.status == snap.status.lower()


@given(
    rows=st.lists(
        st.fixed_dictionaries(
            {
                "vmid": st.integers(100, 10**6),
                "type": st.sampled_from(["qemu", "lxc", "vm", "storage", "node", "sdn"]),
                "template": st.sampled_from([0, 1, None]),
                "node": node_names,
                "status": st.sampled_from(["running", "stopped", None]),
                # LXC 設了 cpulimit 時 PVE 回小數
                "maxcpu": st.none() | st.integers(0, 64) | st.floats(0, 64),
                "maxmem": st.none() | byte_sizes,
            }
        ),
        max_size=30,
    )
)
def test_resource_snapshots_never_undercount_allocated_cpu(rows: list[dict]) -> None:
    """已分配 vCPU 一律無條件進位（不少算），範本與非機器的資源被濾掉。

    Regression: 560dd7e3 容量預檢原本看即時用量，關機的機器完全不算；改看
    已分配規格後，LXC 的小數 maxcpu 必須進位，否則已承諾的 CPU 會被少算。
    """
    machines = [r for r in rows if r["template"] != 1 and r["type"] in {"qemu", "lxc", "vm"}]
    snapshots = advisor.parse_resource_snapshots(rows)
    assert len(snapshots) == len(machines)
    for row, snap in zip(machines, snapshots, strict=True):
        raw = float(row["maxcpu"] or 0)
        # 不用 raw <= maxcpu < raw + 1：raw 極小時 raw + 1 在浮點數裡就是 1.0
        assert snap.maxcpu == math.ceil(raw)
        assert snap.maxmem_bytes == (row["maxmem"] or 0)
        assert snap.vmid == row["vmid"]


json_like = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=12),
    lambda inner: st.lists(inner, max_size=3) | st.tuples(inner, inner),
    max_leaves=6,
)


@given(value=json_like)
def test_loadavg_parser_is_total_and_never_negative(value: object) -> None:
    """loadavg 欄位不管長什麼樣都不拋例外，結果是 None 或非負數。"""
    parsed = advisor._parse_loadavg_1(value)
    assert parsed is None or parsed >= 0


@given(x=st.floats(0, 1e6, allow_nan=False), rest=st.lists(st.floats(0, 100), max_size=2))
def test_loadavg_parser_agrees_across_pve_representations(
    x: float, rest: list[float]
) -> None:
    """數字、字串、清單、逗號／空白／斜線分隔的寫法，取到的 1 分鐘負載都相同。"""
    tail = [str(v) for v in rest]
    forms: list[object] = [
        x,
        str(x),
        f"  {x}  ",
        [x, *rest],
        (x, *rest),
        [str(x), *tail],
        ",".join([str(x), *tail]),
        " ".join([str(x), *tail]),
        "/".join([str(x), *tail]),
    ]
    assert {advisor._parse_loadavg_1(form) for form in forms} == {x}


# ── 節點容量 ──────────────────────────────────────────────────────────────


@given(nodes=node_snapshots(), data=st.data(), cpu_ratio=overcommit_ratios, disk_ratio=overcommit_ratios)
def test_node_capacities_stay_within_physical_bounds(
    nodes: list[NodeSnapshot],
    data: st.DataObject,
    cpu_ratio: float,
    disk_ratio: float,
) -> None:
    """每個節點一筆、依名稱排序；可分配量介於 0 與總量之間；GPU 扣掉實際佔用。

    Regression: dd436ce3 GPU 槽位原本一律等於節點的 GPU 數，沒扣掉已被 VM
    佔用的，同一張卡會被重複分配。
    """
    names = [n.node for n in nodes]
    resources = data.draw(resource_snapshots(names))
    gpu_used = {name: data.draw(st.integers(0, 10)) for name in names}
    caps = advisor.build_node_capacities(
        nodes=nodes,
        resources=resources,
        gpu_used=gpu_used,
        cpu_overcommit_ratio=cpu_ratio,
        disk_overcommit_ratio=disk_ratio,
    )
    assert [c.node for c in caps] == sorted(names)
    by_name = {n.node: n for n in nodes}
    for cap in caps:
        snap = by_name[cap.node]
        assert 0 <= cap.allocatable_cpu_cores <= cap.total_cpu_cores + 1e-9
        assert 0 <= cap.allocatable_memory_bytes <= cap.total_memory_bytes
        assert 0 <= cap.allocatable_disk_bytes <= cap.total_disk_bytes
        assert cap.total_cpu_cores >= snap.maxcpu - 1e-9  # 超賣只會放大，不會縮小
        assert cap.total_disk_bytes >= snap.maxdisk_bytes
        assert cap.allocatable_gpu_slots == max(snap.gpu_count - gpu_used[cap.node], 0)
        assert cap.physical_cpu_cores == snap.maxcpu
        if cap.candidate:
            assert cap.status == "online"
            assert not cap.guest_overloaded
            assert min(
                cap.allocatable_cpu_cores,
                cap.allocatable_memory_bytes,
                cap.allocatable_disk_bytes,
            ) > 0


@given(nodes=node_snapshots(), data=st.data())
def test_only_running_guests_on_the_node_count_towards_density(
    nodes: list[NodeSnapshot], data: st.DataObject
) -> None:
    """沒在跑的機器、別的節點上的機器、清單順序，都不影響節點容量。"""
    names = [n.node for n in nodes]
    resources = data.draw(resource_snapshots(names))
    shuffled = data.draw(st.permutations(resources))
    running_here = [r for r in resources if r.status == "running" and r.node in names]
    base = advisor.build_node_capacities(nodes=nodes, resources=resources, gpu_used={})
    assert advisor.build_node_capacities(nodes=nodes, resources=shuffled, gpu_used={}) == base
    assert (
        advisor.build_node_capacities(nodes=nodes, resources=running_here, gpu_used={})
        == base
    )
    for cap in base:
        assert cap.running_resources == sum(1 for r in running_here if r.node == cap.node)


@given(
    node=node_snapshot("pve1"),
    ratios=st.tuples(overcommit_ratios, overcommit_ratios).map(sorted),
)
def test_more_disk_overcommit_never_leaves_less_room(
    node: NodeSnapshot, ratios: list[float]
) -> None:
    """磁碟超賣倍率調高，可分配的磁碟只會變多或不變。"""
    low, high = (
        advisor.build_node_capacities(
            nodes=[node], resources=[], gpu_used={}, disk_overcommit_ratio=ratio
        )[0]
        for ratio in ratios
    )
    assert high.allocatable_disk_bytes >= low.allocatable_disk_bytes


@pytest.mark.xfail(
    strict=True,
    reason="headroom 以 int(超賣後核數) 計算，倍率跨過整數核時可分配 vCPU 反而變少",
)
@example(
    node=NodeSnapshot(node="pve1", status="online", maxcpu=1, cpu_ratio=0.0),
    ratios=[1.99, 2.0],
)
@given(
    node=node_snapshot("pve1"),
    ratios=st.tuples(overcommit_ratios, overcommit_ratios).map(sorted),
)
def test_more_cpu_overcommit_never_leaves_less_room(
    node: NodeSnapshot, ratios: list[float]
) -> None:
    """CPU 超賣倍率調高，可分配的 vCPU 只會變多或不變。

    反例：1 核、使用率 0 的節點，倍率 1.99 時可分配 1.89 vCPU，調到 2.0 反而
    只剩 1.8。``_safe_available_float`` 拿 ``int(effective_total_cpu)`` 算 10%
    保留量，倍率一跨過整數核，保留量就跳一整級（0.1 核），而可用量只多了一點點。
    """
    low, high = (
        advisor.build_node_capacities(
            nodes=[node], resources=[], gpu_used={}, cpu_overcommit_ratio=ratio
        )[0]
        for ratio in ratios
    )
    assert high.allocatable_cpu_cores >= low.allocatable_cpu_cores


@given(
    node=node_snapshot("pve1").filter(lambda n: n.maxcpu > 0),
    ratios=st.tuples(overcommit_ratios, overcommit_ratios),
    tuning=tunings(),
)
def test_loadavg_per_core_ignores_cpu_overcommit(
    node: NodeSnapshot, ratios: tuple[float, float], tuning: PlacementTuning
) -> None:
    """每核負載用實體核數算，CPU 超賣倍率怎麼調都不影響負載懲罰。

    Regression: 23827eb2 原本拿乘過超賣倍率的核數去除，倍率越高 loadavg 門檻
    就越形同虛設（5 倍超賣時負載要高 5 倍才會被扣分）。
    """
    first, second = (
        advisor.build_node_capacities(
            nodes=[node], resources=[], gpu_used={}, cpu_overcommit_ratio=ratio
        )[0]
        for ratio in ratios
    )
    reference = max(node.current_loadavg_1 or 0.0, node.average_loadavg_1 or 0.0)
    expected = reference / node.maxcpu if reference > 0 else None
    assert scorer.reference_loadavg_per_core(first) == expected
    assert scorer.reference_loadavg_per_core(second) == expected
    assert scorer.loadavg_penalty(
        scorer.reference_loadavg_per_core(first), tuning=tuning
    ) == scorer.loadavg_penalty(scorer.reference_loadavg_per_core(second), tuning=tuning)


@given(gpu_count=st.integers(0, 16), slots=st.none() | st.integers(0, 16))
def test_unset_gpu_slots_default_to_the_whole_node(gpu_count: int, slots: int | None) -> None:
    """沒指定可用 GPU 槽數時等於節點 GPU 數；明確指定（包含 0）就照指定的值。"""
    kwargs = {} if slots is None else {"allocatable_gpu_slots": slots}
    cap = NodeCapacity(node="n", status="online", gpu_count=gpu_count, **kwargs)
    assert cap.allocatable_gpu_slots == (gpu_count if slots is None else slots)


# ── 申請規格 ──────────────────────────────────────────────────────────────

placement_requests = st.builds(
    PlacementRequest,
    resource_type=st.sampled_from(["vm", "lxc"]),
    cpu_cores=st.integers(1, 256),
    memory_mb=st.integers(128, 1048576),
    disk_gb=st.integers(1, 65536),
    instance_count=st.integers(1, 100),
    gpu_required=st.integers(0, 16),
)


@given(request=placement_requests)
def test_gpu_requests_are_always_placed_as_vms(request: PlacementRequest) -> None:
    """要 GPU 的申請一律以 VM 評估；有效規格不小於申請規格，VM 另含額外負擔。"""
    effective, _reason = advisor.decide_resource_type(request)
    if request.gpu_required > 0 or request.resource_type == "vm":
        assert effective == "vm"
    else:
        assert effective == "lxc"
    for kind in ("vm", "lxc"):
        assert advisor.effective_cpu_cores(request, kind) >= request.cpu_cores
        assert advisor.effective_memory_bytes(request, kind) >= request.memory_mb * advisor.MIB
    assert advisor.effective_cpu_cores(request, "vm") > advisor.effective_cpu_cores(request, "lxc")
    assert advisor.effective_memory_bytes(request, "vm") > advisor.effective_memory_bytes(
        request, "lxc"
    )


@given(gb=st.floats(0.125, 1024, allow_nan=False), mb=st.integers(128, 1048576))
def test_memory_gb_alias_converts_and_never_overrides_memory_mb(gb: float, mb: int) -> None:
    """舊欄位 memory_gb／ram_gb 換算成 MB；同時帶了 memory_mb／ram_mb 時以 MB 為準。"""
    assert PlacementRequest.model_validate({"memory_gb": gb}).memory_mb == int(gb * 1024)
    assert PlacementRequest.model_validate({"ram_gb": gb}).memory_mb == int(gb * 1024)
    assert PlacementRequest.model_validate({"memory_gb": gb, "memory_mb": mb}).memory_mb == mb
    assert PlacementRequest.model_validate({"ram_gb": gb, "ram_mb": mb}).memory_mb == mb


@example(value="abc")
@example(value="inf")
@given(
    value=st.sampled_from(["abc", "", "inf", "-inf", "1e309", "nan"])
    | st.text(alphabet=string.ascii_letters, min_size=1, max_size=6)
)
def test_unconvertible_memory_gb_is_rejected_by_validation(value: str) -> None:
    """換算不了的 memory_gb 要被欄位驗證擋下（ValidationError），不能默默用預設值。

    程式註解寫「無法換算時保留原始輸入，交由後續欄位驗證處理」，但 memory_gb
    不是欄位、模型也不禁止多餘欄位，結果是 ``"abc"`` 被忽略、記憶體變成預設的
    2048 MB；``"inf"`` 則在 ``int()`` 拋 OverflowError（不在 except 範圍）。
    目前程式裡沒有呼叫端傳 memory_gb，所以只影響直接建模型的人。
    """
    with pytest.raises(ValidationError):
        PlacementRequest.model_validate({"memory_gb": value})


# ── 評分 ──────────────────────────────────────────────────────────────────


@given(a=shares, b=shares, low=shares, high=shares)
def test_linear_penalty_is_bounded_and_monotone(a: float, b: float, low: float, high: float) -> None:
    """線性懲罰介於 0～1，值越大懲罰不會變小（任何 low／high 都一樣）。"""
    pa = scorer.linear_penalty(a, low=low, high=high)
    pb = scorer.linear_penalty(b, low=low, high=high)
    assert 0.0 <= pa <= 1.0
    if a <= b:
        assert pa <= pb


@given(a=st.none() | shares, b=shares, tuning=tunings())
def test_loadavg_penalty_is_bounded_and_monotone(
    a: float | None, b: float, tuning: PlacementTuning
) -> None:
    """負載懲罰介於 0～1、隨負載不減；沒有負載資料不扣分。"""
    pa = scorer.loadavg_penalty(a, tuning=tuning)
    pb = scorer.loadavg_penalty(b, tuning=tuning)
    assert 0.0 <= pb <= 1.0
    if a is None:
        assert pa == 0.0
    elif a <= b:
        assert pa <= pb


@given(
    share=shares,
    more_share=shares,
    placed=st.integers(0, 20),
    more_placed=st.integers(0, 20),
    over=st.integers(0, 20),
    overcommit=st.booleans(),
    tuning=tunings(),
)
def test_storage_contention_penalty_is_bounded_and_monotone(
    share: float,
    more_share: float,
    placed: int,
    more_placed: int,
    over: int,
    overcommit: bool,
    tuning: PlacementTuning,
) -> None:
    """儲存區懲罰介於 0～1.85，用量或已放台數越多不會越小；超賣固定多 0.5。"""

    def penalty(s: float, p: int, oc: bool) -> float:
        return scorer.storage_contention_penalty(
            projected_share=s,
            placed_count=p,
            overcommit_placed_count=over,
            tuning=tuning,
            overcommit=oc,
        )

    base = penalty(share, placed, overcommit)
    assert 0.0 <= base <= 1.85 + 1e-9
    assert penalty(max(share, more_share), max(placed, more_placed), overcommit) >= base
    assert penalty(share, placed, True) == pytest.approx(penalty(share, placed, False) + 0.5)


@st.composite
def node_capacity(draw: st.DrawFn) -> NodeCapacity:
    total_cpu = draw(st.floats(0, 512))
    total_mem = draw(byte_sizes)
    total_disk = draw(byte_sizes)
    return NodeCapacity(
        node="n",
        status="online",
        physical_cpu_cores=draw(st.integers(0, 256)),
        total_cpu_cores=total_cpu,
        allocatable_cpu_cores=draw(st.floats(0, total_cpu)),
        total_memory_bytes=total_mem,
        allocatable_memory_bytes=draw(st.integers(0, total_mem)),
        total_disk_bytes=total_disk,
        allocatable_disk_bytes=draw(st.integers(0, total_disk)),
        current_loadavg_1=draw(load_values),
        average_loadavg_1=draw(load_values),
    )


@given(node=node_capacity(), data=st.data(), tuning=tunings())
def test_more_free_capacity_never_scores_worse(
    node: NodeCapacity, data: st.DataObject, tuning: PlacementTuning
) -> None:
    """節點的可分配量變多（其他不變），平衡分數（越小越好）不會變大。"""
    freer = node.model_copy(
        update={
            "allocatable_cpu_cores": data.draw(
                st.floats(node.allocatable_cpu_cores, max(node.total_cpu_cores, node.allocatable_cpu_cores))
            ),
            "allocatable_memory_bytes": data.draw(
                st.integers(node.allocatable_memory_bytes, node.total_memory_bytes)
            ),
            "allocatable_disk_bytes": data.draw(
                st.integers(node.allocatable_disk_bytes, node.total_disk_bytes)
            ),
        }
    )
    score = scorer.node_balance_score(node, tuning=tuning)
    assert math.isfinite(score)
    assert score >= 0
    assert scorer.node_balance_score(freer, tuning=tuning) <= score + 1e-9


@given(node=node_capacity(), other_disk=st.integers(0, 2**42), tuning=tunings())
def test_zero_disk_weight_makes_disk_usage_irrelevant(
    node: NodeCapacity, other_disk: int, tuning: PlacementTuning
) -> None:
    """磁碟權重設 0，節點磁碟用多少都不影響平衡分數。

    Regression: c8abfb2b 設定值原本用 ``float(x or 預設)`` 讀，管理員把權重
    設成 0 會被換回預設的 1.0，等於關不掉。這裡確認 0 權重真的讓該項不計分。
    """
    tuning = replace(tuning, resource_weight_disk=0.0)
    changed = node.model_copy(
        update={
            "total_disk_bytes": max(other_disk, node.allocatable_disk_bytes),
        }
    )
    assert scorer.node_balance_score(changed, tuning=tuning) == pytest.approx(
        scorer.node_balance_score(node, tuning=tuning)
    )


# ── 設定讀取 ──────────────────────────────────────────────────────────────

# PlacementTuning 欄位 → proxmox_config 欄位
_CONFIG_FIELDS = {
    "reassignment_cost": "placement_reassignment_cost",
    "peak_cpu_margin": "placement_peak_cpu_margin",
    "peak_memory_margin": "placement_peak_memory_margin",
    "loadavg_warn_per_core": "placement_loadavg_warn_per_core",
    "loadavg_max_per_core": "placement_loadavg_max_per_core",
    "loadavg_penalty_weight": "placement_loadavg_penalty_weight",
    "disk_contention_warn_share": "placement_disk_contention_warn_share",
    "disk_contention_high_share": "placement_disk_contention_high_share",
    "disk_penalty_weight": "placement_disk_penalty_weight",
    "cpu_peak_warn_share": "placement_cpu_peak_warn_share",
    "cpu_peak_high_share": "placement_cpu_peak_high_share",
    "memory_peak_warn_share": "placement_memory_peak_warn_share",
    "memory_peak_high_share": "placement_memory_peak_high_share",
    "resource_weight_cpu": "placement_resource_weight_cpu",
    "resource_weight_memory": "placement_resource_weight_memory",
    "resource_weight_disk": "placement_resource_weight_disk",
}
# 設定頁允許 0 的欄位（權重、警戒線）：0 代表關掉，必須原樣保留
_ZERO_ALLOWED = {
    "reassignment_cost",
    "loadavg_warn_per_core",
    "loadavg_penalty_weight",
    "disk_contention_warn_share",
    "disk_penalty_weight",
    "cpu_peak_warn_share",
    "memory_peak_warn_share",
    "resource_weight_cpu",
    "resource_weight_memory",
    "resource_weight_disk",
}


def _tuning_from(config: object | None) -> PlacementTuning:
    with mock.patch.object(
        policy.proxmox_config_repo, "get_proxmox_config", return_value=config
    ):
        return policy.get_placement_tuning(session=None)  # type: ignore[arg-type]


config_values = st.fixed_dictionaries(
    {
        attr: st.none() | st.floats(-5, 10, allow_nan=False)
        for attr in _CONFIG_FIELDS.values()
    }
)


@given(values=config_values)
def test_configured_zero_is_kept_and_none_means_default(values: dict) -> None:
    """設定值是 None 才用預設；允許 0 的欄位設 0（或任何非負值）就照設定值。

    Regression: c8abfb2b ``float(x or 預設)`` 會把合法的 0 換回預設值，管理員
    關不掉任何一項權重。
    """
    tuning = _tuning_from(SimpleNamespace(**values))
    defaults = _tuning_from(None)
    for field, attr in _CONFIG_FIELDS.items():
        configured = values[attr]
        got = getattr(tuning, field)
        if configured is None:
            # 欄位沒設定，和整列設定都不存在時的值一樣
            assert got == getattr(defaults, field)
        elif field in _ZERO_ALLOWED and configured >= 0:
            assert got == configured
        elif configured >= 1.0:
            # 大於所有下限的值一律照用
            assert got == configured
        assert got >= 0
    assert tuning.peak_cpu_margin >= 1.0
    assert tuning.peak_memory_margin >= 1.0
    assert tuning.loadavg_max_per_core > 0


@given(
    cpu=st.none() | st.floats(-5, 10, allow_nan=False),
    disk=st.none() | st.floats(-5, 10, allow_nan=False),
    memory=st.none() | st.floats(-5, 10, allow_nan=False),
    has_config=st.booleans(),
)
def test_overcommit_ratios_never_go_below_one(
    cpu: float | None, disk: float | None, memory: float | None, has_config: bool
) -> None:
    """CPU／磁碟／記憶體的超賣倍率至少是 1（不會比實體還少）。"""
    config = (
        SimpleNamespace(
            cpu_overcommit_ratio=cpu,
            disk_overcommit_ratio=disk,
            memory_overcommit_ratio=memory,
        )
        if has_config
        else None
    )
    with mock.patch.object(
        policy.proxmox_config_repo, "get_proxmox_config", return_value=config
    ):
        cpu_ratio, disk_ratio = policy.get_overcommit_ratios(None)  # type: ignore[arg-type]
        memory_ratio = policy.get_memory_overcommit_ratio(None)  # type: ignore[arg-type]
    assert min(cpu_ratio, disk_ratio, memory_ratio) >= 1.0
    if has_config and cpu is not None and cpu >= 1.0:
        assert cpu_ratio == cpu


# ── 儲存區試放 ────────────────────────────────────────────────────────────

speed_tiers = st.sampled_from([*storage.STORAGE_SPEED_RANK, "weird"])
tenths = st.integers(0, 50_000).map(lambda v: v / 10)


@st.composite
def storage_pool(draw: st.DrawFn, name: str) -> WorkingStoragePool:
    total = draw(tenths)
    return WorkingStoragePool(
        storage=name,
        total_gb=total,
        avail_gb=draw(st.integers(0, int(total * 10)).map(lambda v: v / 10)),
        active=draw(st.booleans()),
        enabled=draw(st.booleans()),
        can_vm=draw(st.booleans()),
        can_lxc=draw(st.booleans()),
        is_shared=draw(st.booleans()),
        speed_tier=draw(speed_tiers),
        user_priority=draw(st.integers(0, 10)),
        placed_count=draw(st.integers(0, 10)),
        overcommit_placed_count=draw(st.integers(0, 5)),
        overcommit_used_gb=draw(st.integers(0, 5000).map(lambda v: v / 10)),
    )


@st.composite
def storage_pools(draw: st.DrawFn) -> list[WorkingStoragePool]:
    names = draw(st.lists(node_names, min_size=1, max_size=5, unique=True))
    return [draw(storage_pool(name)) for name in names]


STORAGE_TUNING = PlacementTuning(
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
disk_ratios = st.sampled_from([0.5, 1.0, 1.25, 1.5, 2.0, 3.0])
resource_types = st.sampled_from(["vm", "lxc"])


def _capable(pool: WorkingStoragePool, kind: str) -> bool:
    return pool.active and pool.enabled and (pool.can_vm if kind == "vm" else pool.can_lxc)


def _select(pools: list[WorkingStoragePool], kind: str, disk: int, ratio: float):
    return storage.select_best_storage_for_request(
        storage_pools=pools,
        resource_type=kind,
        disk_gb=disk,
        disk_overcommit_ratio=ratio,
        tuning=STORAGE_TUNING,
    )


@given(pools=storage_pools(), kind=resource_types, disk=st.integers(-5, 3000), ratio=disk_ratios)
def test_storage_selection_agrees_with_remaining_capacity(
    pools: list[WorkingStoragePool], kind: str, disk: int, ratio: float
) -> None:
    """選得到儲存區 ⇔ 有能放這種機器的儲存區剩餘量（含超賣）夠；選中的一定能放這種機器。

    ``remaining_gb`` 的說明是「與試放（select／reserve）同一套算法」。
    """
    selection = _select(pools, kind, disk, ratio)
    fits = [
        p for p in pools if _capable(p, kind) and storage.remaining_gb(p, ratio) + 1e-9 >= disk
    ]
    if disk <= 0:
        assert selection is None
        return
    assert (selection is not None) == bool(fits)
    if selection is not None:
        assert _capable(selection.pool, kind)
        assert selection.pool in fits
        physical = [p for p in fits if p.avail_gb + 1e-9 >= disk]
        if physical:
            # 有實體空間放得下的就不動用超賣額度
            assert selection.pool.avail_gb + 1e-9 >= disk


@given(data=st.data(), pools=storage_pools(), kind=resource_types, disk=st.integers(1, 3000), ratio=disk_ratios)
def test_storage_selection_does_not_depend_on_pool_order(
    data: st.DataObject,
    pools: list[WorkingStoragePool],
    kind: str,
    disk: int,
    ratio: float,
) -> None:
    """儲存區清單換個順序，選中的還是同一個。"""
    shuffled = data.draw(st.permutations(pools))
    first = _select(pools, kind, disk, ratio)
    second = _select(shuffled, kind, disk, ratio)
    assert (first and first.pool.storage) == (second and second.pool.storage)


@settings(max_examples=150)
@given(
    pools=storage_pools(),
    kind=resource_types,
    disks=st.lists(st.integers(1, 800), min_size=1, max_size=25),
    ratio=disk_ratios,
)
def test_reservations_consume_exactly_the_requested_space(
    pools: list[WorkingStoragePool], kind: str, disks: list[int], ratio: float
) -> None:
    """連續試放時，每放一台，那個儲存區的剩餘量（含超賣）剛好少掉那台的大小，永不為負。

    Regression: 3c4c25ac 實體空間用完後 avail_gb 停在 0，原本沒有另外記錄已用掉
    的超賣量，每次預留都把超賣額度重算成滿的，同一個池子可以無限放置。
    """
    initial = {p.storage: storage.remaining_gb(p, ratio) for p in pools}
    placed = dict.fromkeys(initial, 0.0)
    for disk in disks:
        selection = _select(pools, kind, disk, ratio)
        if selection is None:
            continue
        pool = selection.pool
        before = storage.remaining_gb(pool, ratio)
        storage.reserve_storage_pool(selection=selection, disk_gb=disk, disk_overcommit_ratio=ratio)
        after = storage.remaining_gb(pool, ratio)
        assert after == pytest.approx(before - disk, abs=1e-6)
        assert after >= 0
        placed[pool.storage] += disk
    for name, total in placed.items():
        assert total <= initial[name] + 1e-6


# ── 佔用時段 ──────────────────────────────────────────────────────────────

datetimes = st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2040, 1, 1))
aware_or_naive = datetimes | datetimes.map(lambda d: d.replace(tzinfo=timezone(timedelta(hours=8))))


@given(start=st.none() | aware_or_naive, end=st.none() | aware_or_naive)
def test_occupancy_window_is_aware_open_ended_and_idempotent(
    start: datetime | None, end: datetime | None
) -> None:
    """naive 視為 UTC；有開始沒結束的迄點是開始後 3650 天；再套一次結果不變。"""
    got_start, got_end = window.occupancy_window(start, end)
    for original, got in ((start, got_start), (end, got_end)):
        if got is not None and original is not None:
            assert got.tzinfo is not None
            if original.tzinfo is None:
                assert got == original.replace(tzinfo=UTC)
            else:
                assert got is original
    if start is None:
        assert got_start is None
        assert (got_end is None) == (end is None)
    elif end is None:
        assert got_end - got_start == timedelta(days=window.OPEN_ENDED_WINDOW_DAYS)
    assert window.occupancy_window(got_start, got_end) == (got_start, got_end)


def test_tuning_fields_are_all_covered() -> None:
    """設定讀取的性質涵蓋了所有從 proxmox_config 來的調校欄位。"""
    configured = {f.name for f in fields(PlacementTuning)} - {
        "cpu_contention_weight",
        "memory_overflow_weight",
    }
    assert configured == set(_CONFIG_FIELDS)
    assert placement_settings.placement_headroom_ratio >= 0
