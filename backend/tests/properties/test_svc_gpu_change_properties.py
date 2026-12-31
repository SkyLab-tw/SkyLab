"""顯卡調整挑節點（gpu_change_planner）與整台搬移預檢（gpu_move_check）的純邏輯不變量。

``_Lookups`` 是一次挑節點共用的查詢快取；測試把每一項（規格、節點優先序、
讀不到的節點、名額、搬移阻礙、目前掛的卡）都先填好，空位則換掉
``gpu_assignment_service.free_slots_by_node_detailed`` 的替身，所以
``_resolve`` 走的是正式環境的查詢路徑（不帶 ``requested`` 時讀不到的節點
回 0、帶 ``requested`` 時回扣掉需求後的剩餘量、讀不到回 -1），不會碰到
PVE 或資料庫，等於一支純函式。
"""

from __future__ import annotations

import random
import re
import uuid
from collections import Counter
from datetime import UTC, datetime
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from app.core.i18n import t
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import BadRequestError
from app.schemas.gpu import GPUProfileOption
from app.services.proxmox import gpu_assignment_service
from app.services.proxmox.gpu_assignment_service import (
    FreeSlotsResult,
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
# 固定值：每次挑節點的空位查詢都要帶這次申請的 exclude_request_id
EXCLUDED_REQUEST = uuid.UUID(int=1)
_MDEV_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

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
    # 帶 requested 的空位查詢要扣掉 VRAM 與每種規格的 max_instances，
    # 所以 scenario 另外給每個 (mapping, 節點) 一個 VRAM 預算。
    free = {
        mapping: {node: draw(st.integers(min_value=0, max_value=3)) for node in NODES}
        for mapping in MAPPINGS
    }
    vram = {
        (m, n): draw(st.sampled_from([0, 512, 1024, 2048, 4096, 8192]))
        for m in MAPPINGS
        for n in NODES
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
    catalog = {
        (m, n): draw(
            st.lists(
                st.builds(
                    GPUProfileOption,
                    mdev_type=st.sampled_from([*PROFILES, "bad,profile"]),
                    vram_mb=st.sampled_from([0, 512, 1024, 2048, 4096]),
                    max_instances=st.sampled_from([0, 1, 2, 4]),
                ),
                unique_by=lambda profile: profile.mdev_type,
                max_size=3,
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
        "current": current, "unreadable": unreadable, "free": free, "vram": vram,
        "rows": rows, "profiles": profiles, "catalog": catalog, "capacity": capacity,
        "blockers": blockers, "attached": attached, "requested": requested,
    }


def _catalog_entry(s: dict, mapping_id: str, node: str, spec: GpuSpec) -> GPUProfileOption | None:
    """scenario 裡這張卡在 ``node`` 上會用到的規格：指定規格就找那一個，
    沒指定就挑 VRAM 最小（同 VRAM 依名稱）的可建規格；沒有可用的回 None。"""
    entries = s["catalog"][(mapping_id, node)]
    if spec.mdev_profile:
        for entry in entries:
            if entry.mdev_type == spec.mdev_profile:
                return entry if entry.vram_mb > 0 and entry.max_instances > 0 else None
        return None
    usable = [entry for entry in entries if entry.vram_mb > 0 and entry.max_instances > 0]
    return min(usable, key=lambda entry: (entry.vram_mb, entry.mdev_type)) if usable else None


class _FreeSlotsFake:
    """``gpu_assignment_service.free_slots_by_node_detailed`` 的替身。

    不帶 ``requested`` 時回 scenario 的空位，讀不到的節點回 0；帶
    ``requested`` 時回扣掉這組需求後的剩餘量：張數、每種規格的
    max_instances、VRAM 預算任一不足就回負數，讀不到的節點回 -1
    （代表放不下，不是剛好放得下）。容量由 scenario 給的 ``free``、
    ``vram`` 與 ``catalog`` 決定。
    """

    def __init__(self, s: dict) -> None:
        self.s = s
        self.calls: list[dict] = []

    def __call__(
        self,
        mapping_id: str,
        *,
        session: object,
        node: str,
        vmid: int,
        window: tuple[datetime, datetime],
        exclude_request_id: object = None,
        exclude_vm_request_id: object = None,
        mdev_profile: str | None = None,
        requested: list[GpuSpec] | None = None,
        fresh_usage: bool = False,
    ) -> FreeSlotsResult:
        self.calls.append(
            {
                "mapping_id": mapping_id,
                "node": node,
                "vmid": vmid,
                "window": window,
                "exclude_request_id": exclude_request_id,
                "mdev_profile": mdev_profile,
                "requested": requested,
            }
        )
        if requested is None:
            return FreeSlotsResult(
                values={
                    name: 0 if name in self.s["unreadable"] else self.s["free"][mapping_id][name]
                    for name in NODES
                }
            )
        return FreeSlotsResult(
            values={
                name: self._requested_value(mapping_id, name, requested)
                for name in NODES
            }
        )

    def _requested_value(self, mapping_id: str, name: str, requested: list[GpuSpec]) -> int:
        if name in self.s["unreadable"]:
            return -1
        group = [spec for spec in requested if spec.mapping_id == mapping_id]
        if not group:
            return self.s["free"][mapping_id][name]
        remaining = self.s["free"][mapping_id][name] - len(group)
        if remaining < 0:
            return remaining
        counts: Counter[str] = Counter()
        vram_used = 0
        for spec in group:
            entry = _catalog_entry(self.s, mapping_id, name, spec)
            if entry is None:
                return -1
            counts[entry.mdev_type] += 1
            vram_used += entry.vram_mb
        for profile_name, count in counts.items():
            entry = next(
                entry
                for entry in self.s["catalog"][(mapping_id, name)]
                if entry.mdev_type == profile_name
            )
            if count > entry.max_instances:
                return -1
        if vram_used > self.s["vram"][(mapping_id, name)]:
            return -1
        return remaining


def _patch_free_slots(s: dict) -> mock._patch:
    return mock.patch.object(
        gpu_assignment_service, "free_slots_by_node_detailed", _FreeSlotsFake(s)
    )


def _lookups(s: dict) -> gp._Lookups:
    # 空位不預填，留給 _FreeSlotsFake 經 free_slots_by_node_detailed 回傳。
    return gp._Lookups(
        session=None,  # type: ignore[arg-type]
        vmid=100,
        node=s["current"],
        exclude_request_id=EXCLUDED_REQUEST,
        blockers={k: list(v) for k, v in s["blockers"].items()},
        current=list(s["attached"]),
        window=(NOW, NOW),
        nodes=dict(s["rows"]),
        profiles=dict(s["profiles"]),
        catalog={k: list(v) for k, v in s["catalog"].items()},
        unreadable=s["unreadable"],
        capacity=dict(s["capacity"]),
    )


def _resolve(s: dict) -> gp.NodeResolution:
    fake = _FreeSlotsFake(s)
    with mock.patch.object(
        gpu_assignment_service, "free_slots_by_node_detailed", fake
    ):
        result = gp._resolve(_lookups(s), s["requested"])
    if s["requested"]:
        # 挑節點時必須真的經過空位查詢，否則性質就沒驗到正式路徑。
        assert fake.calls
        assert all(
            call["vmid"] == 100
            and call["window"] == (NOW, NOW)
            and call["exclude_request_id"] == EXCLUDED_REQUEST
            for call in fake.calls
        )
    return result


def _enabled(s: dict, node: str) -> bool:
    return s["rows"].get(node, (5, True))[1]


def _priority(s: dict, node: str) -> tuple[int, str]:
    return s["rows"].get(node, (5, True))[0], node


def _new_flags(s: dict, node: str) -> list[bool]:
    """獨立計算 ``requested`` 每一張在 ``node`` 上要不要新掛：留在目前節點時
    依 (mapping, 規格) 多重集合保留已掛的卡，搬到別的節點時每一張都要新掛。"""
    if node != s["current"]:
        return [True] * len(s["requested"])
    kept = Counter((g.mapping_id, g.mdev_profile or None) for g in s["attached"])
    flags: list[bool] = []
    for spec in s["requested"]:
        key = (spec.mapping_id, spec.mdev_profile or None)
        flags.append(kept[key] <= 0)
        kept[key] -= 1
    return flags


def _detaches_own(s: dict, node: str, mapping_id: str) -> bool:
    """獨立計算留在目前節點時，這次會不會把機器自己掛著的同 mapping 卡拔掉：
    已掛的同 mapping 張數多於保留下來的同 mapping 張數。"""
    if node != s["current"]:
        return False
    attached_count = sum(
        1 for gpu in s["attached"] if gpu.mapping_id == mapping_id
    )
    if attached_count == 0:
        return False
    flags = _new_flags(s, node)
    kept = sum(
        1
        for spec, is_new in zip(s["requested"], flags, strict=True)
        if not is_new and spec.mapping_id == mapping_id
    )
    return attached_count > kept


def _plain_free(s: dict, mapping_id: str, node: str) -> int:
    """不帶 ``requested`` 的空位查詢：讀不到的節點一律是 0。"""
    return 0 if node in s["unreadable"] else s["free"][mapping_id][node]


def _requested_fits(s: dict, node: str, mapping_id: str, group: list[GpuSpec]) -> bool:
    """帶 ``requested`` 的空位查詢在 ``node`` 上回非負剩餘量：讀不到回 -1，
    張數、每種規格的 max_instances 與 VRAM 預算都放得下才算放得下。"""
    if node in s["unreadable"]:
        return False
    if s["free"][mapping_id][node] < len(group):
        return False
    counts: Counter[str] = Counter()
    vram_used = 0
    for spec in group:
        entry = _catalog_entry(s, mapping_id, node, spec)
        if entry is None:
            return False
        counts[entry.mdev_type] += 1
        vram_used += entry.vram_mb
    for profile_name, count in counts.items():
        entry = next(
            entry
            for entry in s["catalog"][(mapping_id, node)]
            if entry.mdev_type == profile_name
        )
        if count > entry.max_instances:
            return False
    return vram_used <= s["vram"][(mapping_id, node)]


def _fits_everything(s: dict, node: str) -> bool:
    """在 ``node`` 上每種卡都有足夠空位、要新掛的卡規格都建得出來。

    留在目前節點的兩種例外：某個 mapping 的卡全部是保留不動的，不必看空位
    也不必探測；這次會拔掉自己掛著的同 mapping 卡時，只看空位，不用即時探測
    否決。空位依 planner 實際選的查詢模式判斷：有指定規格（或有新掛的沒指定
    規格要探測）時走帶 ``requested`` 的有號剩餘量，否則只比張數；搬到別的
    節點時每一張都要重新掛，全部檢查。
    """
    needed = Counter(spec.mapping_id for spec in s["requested"])
    flags = _new_flags(s, node)
    for mapping_id, count in needed.items():
        group = [spec for spec in s["requested"] if spec.mapping_id == mapping_id]
        group_flags = [
            is_new
            for spec, is_new in zip(s["requested"], flags, strict=True)
            if spec.mapping_id == mapping_id
        ]
        if node == s["current"] and not any(group_flags):
            continue
        if node == s["current"] and _detaches_own(s, node, mapping_id):
            if any(spec.mdev_profile for spec in group):
                if not _requested_fits(s, node, mapping_id, group):
                    return False
            elif _plain_free(s, mapping_id, node) < count:
                return False
            continue
        needs_probe = any(
            is_new and not spec.mdev_profile
            for spec, is_new in zip(s["requested"], flags, strict=True)
            if spec.mapping_id == mapping_id
        )
        profile_requested = any(spec.mdev_profile for spec in group) or (
            s["profiles"][(mapping_id, node)] is not None and needs_probe
        )
        if profile_requested:
            if not _requested_fits(s, node, mapping_id, group):
                return False
        elif _plain_free(s, mapping_id, node) < count:
            return False
        if not all(
            gp._profile_ok(s["profiles"][(mapping_id, node)], spec)
            for spec, is_new in zip(s["requested"], flags, strict=True)
            if is_new and spec.mapping_id == mapping_id
        ):
            return False
    return True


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
def test_free_slots_delegates_to_the_service_contract(s: dict) -> None:
    """空位一律經過 ``free_slots_by_node_detailed``：不帶 ``requested`` 時讀不到
    的節點回 0、其他回 scenario 的空位；帶 ``requested`` 時回扣掉需求後的
    剩餘量，讀不到的節點回 -1，VRAM 或 max_instances 不足時也是負數。"""
    fake = _FreeSlotsFake(s)
    with mock.patch.object(
        gpu_assignment_service, "free_slots_by_node_detailed", fake
    ):
        lookups = _lookups(s)
        for mapping_id in MAPPINGS:
            plain = lookups.free_slots(mapping_id)
            assert plain == {
                name: 0 if name in s["unreadable"] else s["free"][mapping_id][name]
                for name in NODES
            }
            group = [GpuSpec(mapping_id, None)]
            signed = lookups.free_slots(mapping_id, requested=group)
            for name in NODES:
                if name in s["unreadable"]:
                    assert signed[name] == -1
                else:
                    assert (signed[name] >= 0) == _requested_fits(
                        s, name, mapping_id, group
                    )
    assert any(call["requested"] is None for call in fake.calls)
    assert any(call["requested"] is not None for call in fake.calls)
    # plain 與 requested 兩條查詢都要帶 exclude_request_id
    assert all(call["exclude_request_id"] == EXCLUDED_REQUEST for call in fake.calls)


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


@example(
    s={
        "current": "n1",
        "unreadable": frozenset({"n1"}),
        "free": {m: dict.fromkeys(NODES, 0) for m in MAPPINGS},
        "vram": {(m, n): 8192 for m in MAPPINGS for n in NODES},
        "rows": {},
        "profiles": {(m, n): None for m in MAPPINGS for n in NODES},
        "catalog": {(m, n): [] for m in MAPPINGS for n in NODES},
        "capacity": {"gpuA": frozenset({"n1"}), "gpuB": frozenset()},
        "blockers": {n: [] for n in NODES},
        "attached": [VmGpu(slot=0, mapping_id="gpuA", mdev_profile=None, raw="")],
        "requested": [GpuSpec("gpuA", None)],
    }
)
@given(s=scenarios())
def test_unreadable_current_node_with_capacity_never_moves(s: dict) -> None:
    """目前節點有這些卡、但讀不到用量時不搬，回「讀不到、請稍後再試」（不為了一次讀取失敗把機器搬走）。

    例外是全部申請卡都是保留不動的：那種情況不需要任何空位，讀不到用量
    也不能讓它被判成放不下，機器直接留在目前節點。
    """
    current = s["current"]
    if not s["requested"] or current not in s["unreadable"]:
        return
    if not any(_new_flags(s, current)):
        assert _resolve(s) == gp.NodeResolution(current, False, None)
        return
    needed = Counter(spec.mapping_id for spec in s["requested"])
    could_host = all(current in s["capacity"][m] for m in needed)
    if not could_host:
        return
    if _fits_everything(s, current):
        return
    result = _resolve(s)
    assert result == gp.NodeResolution(
        None, False, t("gpu_change.usage_unreadable", node=current)
    )


@given(s=scenarios())
def test_retained_only_cards_stay_even_when_current_node_is_unreadable(s: dict) -> None:
    """全部申請卡都是保留不動時，空位是 0 或目前節點讀不到用量都不影響：
    保留不動的卡不必再建一次，機器留在目前節點。"""
    if not s["requested"] or s["current"] not in s["unreadable"]:
        return
    if any(_new_flags(s, s["current"])):
        return
    assert _resolve(s) == gp.NodeResolution(s["current"], False, None)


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
    """在挑出來的節點上補規格：只補「要新掛、沒指定規格、而且是 vGPU」的卡，
    補成那個節點即時探測清單的第一個；探測回空清單、而且這次會拔掉自己掛著的
    同 mapping 卡時，改從規格目錄挑 VRAM 最小（同 VRAM 依名稱）的；其餘原樣。
    探測是空清單又不是拔卡換卡、或目錄裡沒有可用的規格時，補規格要失敗。
    張數與 mapping 不變。"""
    lookups = _lookups(s)
    with _patch_free_slots(s):
        result = gp._resolve(lookups, s["requested"])
    if result.node is None:
        return
    node = result.node
    flags = _new_flags(s, node)
    expected: list[GpuSpec] = []
    should_raise = False
    for before, new in zip(s["requested"], flags, strict=True):
        if not (new and not before.mdev_profile):
            expected.append(before)
            continue
        creatable = s["profiles"][(before.mapping_id, node)]
        if creatable is None:
            expected.append(before)
            continue
        if creatable:
            expected.append(GpuSpec(before.mapping_id, creatable[0]))
            continue
        if not _detaches_own(s, node, before.mapping_id):
            should_raise = True
            break
        candidates = [
            profile
            for profile in s["catalog"][(before.mapping_id, node)]
            if profile.vram_mb > 0
            and profile.max_instances > 0
            and _MDEV_RE.fullmatch(profile.mdev_type)
        ]
        if not candidates:
            should_raise = True
            break
        chosen = min(candidates, key=lambda profile: (profile.vram_mb, profile.mdev_type))
        expected.append(GpuSpec(before.mapping_id, chosen.mdev_type))
    if should_raise:
        with pytest.raises(BadRequestError):
            gp._fill_profiles(lookups, s["requested"], node)
        return
    filled = gp._fill_profiles(lookups, s["requested"], node)
    assert [spec.mapping_id for spec in filled] == [spec.mapping_id for spec in s["requested"]]
    assert filled == expected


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
