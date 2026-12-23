"""顯卡調整挑節點（gpu_change_planner）與整台搬移預檢（gpu_move_check）的純邏輯不變量。

``_Lookups`` 是一次挑節點共用的查詢快取；測試把每一項（空位、規格、節點優先序、
讀不到的節點、名額、搬移阻礙、目前掛的卡）都先填好，``_resolve`` 就不會碰到
PVE 或資料庫，等於一支純函式。依模組 docstring：讀不到用量的節點空位一律是 0。
"""

from __future__ import annotations

import random
from collections import Counter
from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.i18n import t
from app.domain.placement.schemas import NodeCapacity
from app.services.proxmox.gpu_assignment_service import (
    GpuSpec,
    MachineFootprint,
    VmGpu,
    same_gpus,
)
from app.services.vm import gpu_change_planner as gp
from app.services.vm import gpu_move_check as gm

NODES = ("n1", "n2", "n3", "n4")
MAPPINGS = ("gpuA", "gpuB")
PROFILES = ("nvidia-1", "nvidia-2", "nvidia-3")
NOW = datetime(2027, 1, 1, tzinfo=UTC)

profile_lists = st.one_of(
    st.none(), st.lists(st.sampled_from(PROFILES), unique=True, max_size=3)
)
specs = st.builds(
    GpuSpec,
    mapping_id=st.sampled_from(MAPPINGS),
    mdev_profile=st.sampled_from([None, "", *PROFILES]),
)


@st.composite
def scenarios(draw: st.DrawFn, *, allow_empty: bool = False):
    current = draw(st.sampled_from(NODES))
    unreadable = frozenset(draw(st.sets(st.sampled_from(NODES), max_size=1)))
    free = {
        mapping: {
            node: 0 if node in unreadable else draw(st.integers(min_value=0, max_value=3))
            for node in draw(st.sets(st.sampled_from(NODES), min_size=2))
        }
        for mapping in MAPPINGS
    }
    rows = {
        node: (
            draw(st.integers(min_value=1, max_value=5)),
            draw(st.sampled_from([True, True, False])),
        )
        for node in draw(st.sets(st.sampled_from(NODES)))
    }
    profiles = {
        (m, n): draw(
            st.one_of(
                st.none(),
                st.lists(st.sampled_from(PROFILES), unique=True, min_size=1, max_size=3),
                st.just([]),
            )
        )
        for m in MAPPINGS
        for n in NODES
    }
    capacity = {m: frozenset(draw(st.sets(st.sampled_from(NODES)))) for m in MAPPINGS}
    blockers = {
        n: draw(st.sampled_from([[], [], ["busy"], ["backup", "busy"]])) for n in NODES
    }
    attached = [
        VmGpu(slot=i, mapping_id=spec.mapping_id, mdev_profile=spec.mdev_profile or None, raw="")
        for i, spec in enumerate(draw(st.lists(specs, max_size=2)))
    ]
    requested = draw(st.lists(specs, min_size=0 if allow_empty else 1, max_size=3))
    return {
        "current": current, "unreadable": unreadable, "free": free, "rows": rows,
        "profiles": profiles, "capacity": capacity, "blockers": blockers,
        "attached": attached, "requested": requested,
    }


def _lookups(s: dict) -> gp._Lookups:
    return gp._Lookups(
        session=None,  # type: ignore[arg-type]
        vmid=100,
        node=s["current"],
        blockers={k: list(v) for k, v in s["blockers"].items()},
        current=list(s["attached"]),
        window=(NOW, NOW),
        nodes=dict(s["rows"]),
        free={k: dict(v) for k, v in s["free"].items()},
        profiles=dict(s["profiles"]),
        unreadable=s["unreadable"],
        capacity=dict(s["capacity"]),
    )


def _resolve(s: dict) -> gp.NodeResolution:
    return gp._resolve(_lookups(s), s["requested"])


def _enabled(s: dict, node: str) -> bool:
    return s["rows"].get(node, (5, True))[1]


def _priority(s: dict, node: str) -> tuple[int, str]:
    return s["rows"].get(node, (5, True))[0], node


def _fits_everything(s: dict, node: str) -> bool:
    """在 ``node`` 上每種卡都有足夠空位、要新掛的卡規格都建得出來。"""
    needed = Counter(spec.mapping_id for spec in s["requested"])
    if any(s["free"][m].get(node, 0) < count for m, count in needed.items()):
        return False
    if node == s["current"]:
        kept = Counter((g.mapping_id, g.mdev_profile or None) for g in s["attached"])
        new = []
        for spec in s["requested"]:
            key = (spec.mapping_id, spec.mdev_profile or None)
            new.append(kept[key] <= 0)
            kept[key] -= 1
    else:
        new = [True] * len(s["requested"])
    return all(
        gp._profile_ok(s["profiles"][(spec.mapping_id, node)], spec)
        for spec, is_new in zip(s["requested"], new, strict=True)
        if is_new
    )


# ── 挑節點 ────────────────────────────────────────────────────────────────


@given(s=scenarios(allow_empty=True))
def test_resolution_shape_is_consistent(s: dict) -> None:
    """挑不到節點時一定附原因、挑到時沒有原因；要搬時目標不是目前節點，不搬時就是目前節點。"""
    result = _resolve(s)
    assert (result.node is None) == (result.reason is not None)
    if result.needs_move:
        assert result.node is not None and result.node != s["current"]
    elif result.node is not None:
        assert result.node == s["current"]
    if not s["requested"]:
        assert result == gp.NodeResolution(s["current"], False, None)


@given(s=scenarios())
def test_qualifying_current_node_is_never_left(s: dict) -> None:
    """目前節點放得下這組卡就不搬（停用的目前節點也一樣：停用只是不接新機器）。"""
    if s["requested"] and _fits_everything(s, s["current"]):
        assert _resolve(s) == gp.NodeResolution(s["current"], False, None)


@settings(max_examples=300)
@given(s=scenarios())
def test_move_target_is_enabled_readable_unblocked_and_fits(s: dict) -> None:
    """要搬時目標節點：啟用、讀得到用量、沒有搬移阻礙、每張卡都有空位且規格建得出來。"""
    result = _resolve(s)
    if not result.needs_move:
        return
    target = result.node
    assert _enabled(s, target)
    assert target not in s["unreadable"]
    assert not s["blockers"][target]
    assert _fits_everything(s, target)
    assert not _fits_everything(s, s["current"])


@settings(max_examples=300)
@given(s=scenarios())
def test_move_target_is_the_first_by_priority_then_name(s: dict) -> None:
    """搬移目標依 (priority, 名稱) 挑第一個搬得過去的：沒有更前面的合格節點被跳過。"""
    result = _resolve(s)
    if not result.needs_move:
        return
    for node in NODES:
        if node in (s["current"], result.node):
            continue
        movable = (
            _enabled(s, node)
            and node not in s["unreadable"]
            and not s["blockers"][node]
            and _fits_everything(s, node)
        )
        if movable:
            assert _priority(s, node) > _priority(s, result.node)


@given(s=scenarios())
def test_unreadable_current_node_with_capacity_never_moves(s: dict) -> None:
    """目前節點有這些卡、但讀不到用量時不搬，回「讀不到、請稍後再試」（不為了一次讀取失敗把機器搬走）。"""
    current = s["current"]
    needed = Counter(spec.mapping_id for spec in s["requested"])
    could_host = all(current in s["capacity"][m] for m in needed)
    if not s["requested"] or current not in s["unreadable"] or not could_host:
        return
    if _fits_everything(s, current):
        return  # 只有不需要任何空位的情況（例如全部 0 張）才會落在這裡
    result = _resolve(s)
    assert result == gp.NodeResolution(
        None, False, t("gpu_change.usage_unreadable", node=current)
    )


@settings(max_examples=300)
@given(s=scenarios(), extra=st.dictionaries(
    st.tuples(st.sampled_from(MAPPINGS), st.sampled_from(NODES)), st.integers(1, 2), max_size=4
))
def test_more_free_slots_never_break_a_feasible_change(s: dict, extra: dict) -> None:
    """多一些空位（讀得到的節點上）不會讓原本挑得到節點的調整變成挑不到。"""
    before = _resolve(s)
    richer = {**s, "free": {m: dict(v) for m, v in s["free"].items()}}
    for (mapping, node), more in extra.items():
        if node not in s["unreadable"]:
            richer["free"][mapping][node] = richer["free"][mapping].get(node, 0) + more
    after = _resolve(richer)
    if before.node is not None:
        assert after.node is not None
        if not before.needs_move:
            assert not after.needs_move


@given(s=scenarios(), seed=st.integers(0, 2**16))
def test_resolution_ignores_the_order_of_requested_cards(s: dict, seed: int) -> None:
    """申請清單的順序不影響挑到哪個節點、要不要搬（卡是多重集合）。"""
    shuffled = list(s["requested"])
    random.Random(seed).shuffle(shuffled)
    a = _resolve(s)
    b = _resolve({**s, "requested": shuffled})
    assert (a.node, a.needs_move) == (b.node, b.needs_move)


# ── 新掛哪幾張、補規格 ────────────────────────────────────────────────────


@given(s=scenarios(), elsewhere=st.booleans())
def test_new_cards_keep_exactly_the_already_attached_multiset(s: dict, elsewhere: bool) -> None:
    """留在目前節點時，保留不動的卡剛好是「申請」與「已掛」的多重集合交集；搬走時每一張都要重新掛。"""
    lookups = _lookups(s)
    node = next(n for n in NODES if n != s["current"]) if elsewhere else s["current"]
    flags = gp._new_cards(lookups, s["requested"], node)
    assert len(flags) == len(s["requested"])
    if elsewhere:
        assert all(flags)
        return
    requested_keys = Counter(gp._key(spec) for spec in s["requested"])
    attached_keys = Counter(gp._key(gpu) for gpu in s["attached"])
    assert flags.count(False) == sum((requested_keys & attached_keys).values())


@given(creatable=profile_lists, spec=specs)
def test_profile_check_table(creatable: list[str] | None, spec: GpuSpec) -> None:
    """規格檢查：裸直通卡（沒有規格清單）只能不指定規格；有指定就要在清單裡；沒指定時清單不能是空的。"""
    ok = gp._profile_ok(creatable, spec)
    if creatable is None:
        assert ok is (not spec.mdev_profile)
    elif spec.mdev_profile:
        assert ok is (spec.mdev_profile in creatable)
    else:
        assert ok is bool(creatable)


@given(s=scenarios())
def test_fill_profiles_on_the_resolved_node_only_fills_new_unspecified_vgpu_cards(s: dict) -> None:
    """在挑出來的節點上補規格：只補「要新掛、沒指定規格、而且是 vGPU」的卡，補成那個節點規格清單的第一個；
    張數與 mapping 不變，其餘原樣。挑節點時已確認這些卡至少建得出一種規格，所以補的時候清單不會是空的。"""
    lookups = _lookups(s)
    result = gp._resolve(lookups, s["requested"])
    if result.node is None:
        return
    node = result.node
    flags = gp._new_cards(lookups, s["requested"], node)
    filled = gp._fill_profiles(lookups, s["requested"], node)
    assert [spec.mapping_id for spec in filled] == [spec.mapping_id for spec in s["requested"]]
    for before, after, new in zip(s["requested"], filled, flags, strict=True):
        creatable = s["profiles"][(before.mapping_id, node)]
        if new and not before.mdev_profile and creatable is not None:
            assert creatable
            assert after == GpuSpec(before.mapping_id, creatable[0])
        else:
            assert after == before


@given(a=st.lists(specs, max_size=4), seed=st.integers(0, 2**16))
def test_same_gpus_is_an_order_free_multiset_comparison(a: list[GpuSpec], seed: int) -> None:
    """「同一組卡」只比 (mapping, 規格) 的多重集合：順序、空字串與 None 規格都不影響；少一張就不同。"""
    shuffled = list(a)
    random.Random(seed).shuffle(shuffled)
    normalized = [GpuSpec(spec.mapping_id, spec.mdev_profile or None) for spec in shuffled]
    assert same_gpus(a, normalized)
    if a:
        assert not same_gpus(a, a[1:])


# ── 搬移預檢 ──────────────────────────────────────────────────────────────

resource_names = st.sampled_from(["hostpci0", "hostpci1", "gpuA", "gpuB", "usb0", "serial0"])
storage_names = st.sampled_from(["local-lvm", "local-zfs", "ceph"])


@given(
    target=st.sampled_from(NODES),
    resources=st.lists(resource_names, max_size=4),
    storages=st.lists(storage_names, max_size=3),
    handled=st.sets(resource_names),
    local=st.sets(storage_names),
    others=st.dictionaries(
        st.sampled_from(["blocking-ha-resources", "guest-identity-unsupported"]),
        st.one_of(st.just([]), st.just(0), st.just(""), st.just(["vm:100"]), st.just(1)),
        max_size=2,
    ),
    other_nodes=st.dictionaries(st.sampled_from(NODES), st.just({"blocking-ha-resources": ["x"]})),
)
def test_not_allowed_detail_only_reports_what_the_move_cannot_handle(
    target, resources, storages, handled, local, others, other_nodes
) -> None:
    """PVE 的 not_allowed_nodes：只看目標節點那一項；平台管的顯卡與機器的本機儲存扣掉；
    扣完沒有內容就不擋（可搬的節點值是 ``{}``），有內容的每個 key 都寫進說明；別的節點的內容不影響。"""
    entry: dict = {**others}
    if resources:
        entry["unavailable-resources"] = resources
    if storages:
        entry["unavailable_storages"] = storages
    result = {"not_allowed_nodes": {**other_nodes, target: entry}}
    detail = gm._not_allowed_detail(result, target, handled_resources=handled, local_storages=local)
    leftover_resources = [r for r in resources if r not in handled]
    leftover_storages = [s for s in storages if s not in local]
    blocking = {k for k, v in others.items() if v}
    if leftover_resources:
        blocking.add("unavailable-resources")
    if leftover_storages:
        blocking.add("unavailable_storages")
    if not blocking:
        assert detail is None
    else:
        assert detail is not None
        for key in blocking:
            assert key in detail
        for name in leftover_resources + leftover_storages:
            assert name in detail
    # 目標節點沒有列在 not_allowed_nodes、或值不是 dict：PVE 這邊不擋
    assert gm._not_allowed_detail(
        {"not_allowed_nodes": other_nodes if target not in other_nodes else {}},
        target, handled_resources=handled, local_storages=local,
    ) is None
    assert gm._not_allowed_detail({}, target, handled_resources=handled, local_storages=local) is None


@given(
    local=st.lists(
        st.sampled_from(["usb0", "usb12", "hostpci0", "hostpci3", "serial1", "parallel0",
                         "virtiofs0", "hostusb", "ivshmem", "amd-sev", "usbx", "hostpci",
                         "cpu", "net0"]),
        max_size=6,
    ),
    mapped=st.one_of(st.none(), st.lists(st.sampled_from(["usb0", "hostpci0", "serial1"]), max_size=3)),
    gpu_keys=st.sets(st.sampled_from(["hostpci0", "hostpci3"])),
)
def test_local_devices_detail_blocks_only_unhandled_local_devices(local, mapped, gpu_keys) -> None:
    """本機裝置只有「離線搬移會失敗的那幾種」而且不是 mapped 資源、不是平台管的顯卡時才擋；``amd-sev`` 這類不看。"""
    result: dict = {"local_resources": local}
    if mapped is not None:
        result["mapped-resources"] = mapped
    detail = gm._local_devices_detail(result, gpu_keys=gpu_keys)
    handled = set(gpu_keys) | set(mapped or [])
    blocking = [
        item for item in local
        if (gm._LOCAL_DEVICE_RE.fullmatch(item) or item in gm._LOCAL_DEVICE_NAMES)
        and item not in handled
    ]
    if blocking:
        assert detail is not None
        assert all(item in detail for item in blocking)
        assert "amd-sev" not in detail and "net0" not in detail
    else:
        assert detail is None
    assert gm._local_devices_detail({"local_resources": "usb0"}, gpu_keys=gpu_keys) is None


@given(
    cores=st.integers(min_value=1, max_value=64),
    memory_mb=st.integers(min_value=128, max_value=262144),
    cpu=st.floats(min_value=0, max_value=128, allow_nan=False),
    mem=st.integers(min_value=0, max_value=2**40),
    more_cpu=st.floats(min_value=0, max_value=64, allow_nan=False),
    more_mem=st.integers(min_value=0, max_value=2**38),
)
def test_fits_is_monotone_in_free_capacity(cores, memory_mb, cpu, mem, more_cpu, more_mem) -> None:
    """整台機器放不放得下只看 CPU 與記憶體；可用量變多，原本放得下的仍放得下。"""
    footprint = MachineFootprint(
        cores=cores, memory_mb=memory_mb, local_disk_gb=0, local_storages=frozenset()
    )
    capacity = NodeCapacity(
        node="n1", status="online", allocatable_cpu_cores=cpu, allocatable_memory_bytes=mem
    )
    roomier = capacity.model_copy(
        update={"allocatable_cpu_cores": cpu + more_cpu, "allocatable_memory_bytes": mem + more_mem}
    )
    fits = gm._fits(capacity, footprint)
    assert fits is (cpu >= cores and mem >= memory_mb * 1024**2)
    if fits:
        assert gm._fits(roomier, footprint)


@given(value=st.recursive(
    st.one_of(st.text(max_size=6), st.integers(), st.none()),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=4), inner, max_size=3)
    ),
    max_leaves=8,
))
def test_describe_is_total_and_mentions_every_key(value) -> None:
    """PVE 回應排成文字：任何形狀都排得出來，dict 的每個 key 都出現在文字裡。"""
    text = gm._describe(value)
    assert isinstance(text, str)
    if isinstance(value, dict):
        assert all(str(key) in text for key in value)
