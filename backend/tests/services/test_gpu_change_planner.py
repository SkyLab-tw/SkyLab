"""顯卡調整的決定（``gpu_change_planner``）：能不能做、要不要搬、搬不動的原因、
畫面上每張卡可不可選。搬移檢查本身（``gpu_move_check``）在 ``test_gpu_move_check.py``。

PVE 一律用替身；要資料庫的用記憶體 SQLite（不用 conftest 的 ``db``）。
機器固定是 VMID 150，在 pve-a 上；同一個連線還有 pve-b、pve-c。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlmodel import Session, select

from app.core import i18n
from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.models import (
    ProxmoxNode,
    Resource,
    VMTemplate,
    VMTemplateStatus,
)
from app.schemas.gpu import (
    GPUDeviceMap,
    GPUMappingDetail,
    GPUProfileOption,
    GPUSummary,
    GPUUsageInfo,
)
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import GpuSpec, VmGpu
from app.services.vm import gpu_change_planner as planner
from app.services.vm import gpu_move_check
from tests.utils.gpu_change_fakes import (
    NODE,
    QEMU,
    VMID,
    World,
    install_world,
    memory_session,
)

# 模組載入時拿到的是真的函式（fixture 之後會換成替身）
_REAL_FREE_SLOTS = gas.free_slots_by_node
_REAL_FREE_SLOTS_DETAILED = gas.free_slots_by_node_detailed
_REAL_BATCH = gas.free_slots_for_requested_groups
_REAL_CREATABLE = gas.creatable_profiles_on


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, session: Session) -> World:
    return install_world(monkeypatch, session)


def _gpu(slot: int, mapping_id: str, profile: str | None = None) -> VmGpu:
    raw = f"mapping={mapping_id}" + (f",mdev={profile}" if profile else "")
    return VmGpu(slot=slot, mapping_id=mapping_id, mdev_profile=profile, raw=raw)


class Blockers:
    """move_blockers 的查表替身：``blockers["pve-b"] = [...]``；沒列的節點搬得過去。"""

    def __init__(self) -> None:
        self.table: dict[str, list[str]] = {}
        self.calls: list[str] = []

    def __setitem__(self, node: str, reasons: list[str]) -> None:
        self.table[node] = reasons

    def __call__(
        self,
        session: Session,
        *,
        vmid: int,
        source_node: str,
        target_node: str,
        exclude_request_id: uuid.UUID | None = None,
        storage_sink: dict[str, str | None] | None = None,
    ) -> list[str]:
        assert (vmid, source_node) == (VMID, NODE)
        self.calls.append(target_node)
        if storage_sink is not None:
            storage_sink[target_node] = None
        return list(self.table.get(target_node, []))


@pytest.fixture()
def blockers(monkeypatch: pytest.MonkeyPatch) -> Blockers:
    fake = Blockers()
    monkeypatch.setattr(gpu_move_check, "move_blockers", fake)
    return fake


def _set_node(session: Session, name: str, **fields: Any) -> None:
    row = session.exec(select(ProxmoxNode).where(ProxmoxNode.name == name)).one()
    for key, value in fields.items():
        setattr(row, key, value)
    session.add(row)
    session.commit()


def _resolve(session: Session, *specs: GpuSpec) -> planner.NodeResolution:
    return planner.resolve_node(session, vmid=VMID, node=NODE, requested=list(specs))


def _validate(
    session: Session,
    *specs: GpuSpec,
    enforce_single: bool = False,
    resource_info: dict | None = None,
) -> planner.ValidatedGpuChange:
    return planner.validate_gpu_change(
        session,
        vmid=VMID,
        resource_info=resource_info or QEMU,
        requested=list(specs),
        enforce_single=enforce_single,
    )


# ---------------------------------------------------------------------------
# occupancy_window
# ---------------------------------------------------------------------------


def test_occupancy_window_ends_on_expiry_day(session: Session) -> None:
    session.add(
        Resource(
            vmid=VMID,
            user_id=uuid.uuid4(),
            environment_type="Owned VM",
            created_at=datetime.now(UTC),
            expiry_date=date(2027, 1, 10),
        )
    )
    session.commit()
    _start, end = planner.occupancy_window(session, VMID)
    assert end == datetime(2027, 1, 10, 23, 59, 59, tzinfo=UTC)


# ---------------------------------------------------------------------------
# resolve_node
# ---------------------------------------------------------------------------


def test_validate_carries_selected_target_storage(world: World) -> None:
    world.gpus.free = {"gpu0": {"pve-b": 1}}

    result = _validate(world.session, GpuSpec("gpu0"))

    assert result.target_node == "pve-b"
    assert result.target_storage == "local-lvm"


def test_resolve_skips_disabled_nodes(world: World, blockers) -> None:
    _set_node(world.session, "pve-c", priority=1, enabled=False)
    world.gpus.free = {"gpu0": {"pve-b": 1, "pve-c": 1}}
    assert _resolve(world.session, GpuSpec("gpu0")).node == "pve-b"


def test_resolve_stays_on_disabled_current_node(world: World, blockers) -> None:
    _set_node(world.session, "pve-a", enabled=False)
    world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}}
    assert _resolve(world.session, GpuSpec("gpu0")) == planner.NodeResolution(
        "pve-a", False, None
    )


def test_resolve_requires_every_card_on_one_node(world: World, blockers) -> None:
    world.gpus.free = {"gpu0": {"pve-b": 1}, "gpu1": {"pve-c": 1}}
    result = _resolve(world.session, GpuSpec("gpu0"), GpuSpec("gpu1"))
    assert result.node is None
    assert result.needs_move is False
    assert result.reason == t("gpu_change.no_node_fits")


def test_resolve_room_only_on_disabled_node_is_full(world: World, blockers) -> None:
    _set_node(world.session, "pve-b", enabled=False)
    world.gpus.free = {"gpu0": {"pve-b": 1}}
    result = _resolve(world.session, GpuSpec("gpu0"))
    assert result.reason == t("gpu_change.gpu_full", mapping_id="gpu0")


def test_resolve_reports_first_candidates_move_blockers(world: World, blockers) -> None:
    _set_node(world.session, "pve-c", priority=1)
    world.gpus.free = {"gpu0": {"pve-b": 1, "pve-c": 1}}
    blockers["pve-c"] = ["first", "second"]
    blockers["pve-b"] = ["other"]
    result = _resolve(world.session, GpuSpec("gpu0"))
    assert result.node is None
    separator = t("gpu_change.reason_separator")
    assert result.reason == t(
        "gpu_change.move_blocked", node="pve-c", reasons=f"first{separator}second"
    )


def test_move_blocked_reasons_joined_for_english(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """英文介面不出現全形「；」。"""
    monkeypatch.setattr(i18n, "get_current_language", lambda: "en")
    world.gpus.free = {"gpu0": {"pve-b": 1}}
    blockers["pve-b"] = ["first", "second"]
    result = _resolve(world.session, GpuSpec("gpu0"))
    assert result.reason is not None
    assert "first; second" in result.reason
    assert "；" not in result.reason


def test_resolve_moves_to_next_candidate_when_first_is_blocked(
    world: World, blockers
) -> None:
    _set_node(world.session, "pve-c", priority=1)
    world.gpus.free = {"gpu0": {"pve-b": 1, "pve-c": 1}}
    blockers["pve-c"] = ["blocked"]
    assert _resolve(world.session, GpuSpec("gpu0")) == planner.NodeResolution(
        "pve-b", True, None
    )


def test_resolve_recomputes_blockers_and_target_storage_each_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每次 ``resolve_node`` 都要重新算搬移檢查與目標儲存，不共用快取。"""
    calls: list[str] = []

    def move_blockers(
        session: Session,
        *,
        vmid: int,
        source_node: str,
        target_node: str,
        exclude_request_id: uuid.UUID | None = None,
        storage_sink: dict[str, str | None] | None = None,
    ) -> list[str]:
        calls.append(target_node)
        if storage_sink is not None:
            storage_sink[target_node] = "local-lvm"
        return []

    monkeypatch.setattr(gpu_move_check, "move_blockers", move_blockers)
    world.gpus.free = {"gpu0": {"pve-b": 1}}

    first = planner.resolve_node(
        world.session, vmid=VMID, node=NODE, requested=[GpuSpec("gpu0")]
    )
    second = planner.resolve_node(
        world.session, vmid=VMID, node=NODE, requested=[GpuSpec("gpu0")]
    )

    assert first.node == second.node == "pve-b"
    assert first.target_storage == second.target_storage == "local-lvm"
    assert calls == ["pve-b", "pve-b"]


def test_resolve_uses_profile_aware_remaining_capacity(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}}
    world.gpus.profiles = {
        ("gpu0", "pve-a"): ["nvidia-35"],
        ("gpu0", "pve-b"): ["nvidia-35"],
    }

    def fake_free_slots(
        mapping_id: str,
        *,
        session: Session,
        node: str,
        vmid: int,
        window: tuple[datetime, datetime],
        exclude_request_id: uuid.UUID | None = None,
        mdev_profile: str | None = None,
        requested: list[GpuSpec] | None = None,
    ) -> gas.FreeSlotsResult:
        if requested is not None:
            return gas.FreeSlotsResult(values={"pve-a": -1, "pve-b": 0})
        return gas.FreeSlotsResult(values={"pve-a": 1, "pve-b": 1})

    monkeypatch.setattr(gas, "free_slots_by_node_detailed", fake_free_slots)

    # pve-a 的 profile-aware剩余量為負；不能因為 generic slot 數還有 1 就留在原節點。
    assert _resolve(world.session, GpuSpec("gpu0", "nvidia-35")) == planner.NodeResolution(
        "pve-b", True, None
    )


def test_fill_profiles_rejects_empty_catalog_instead_of_raw_mapping(
    world: World, blockers
) -> None:
    lookups = planner._Lookups(
        session=world.session,
        vmid=VMID,
        node=NODE,
        current=[],
        profiles={("gpu0", NODE): []},
    )

    with pytest.raises(BadRequestError):
        planner._fill_profiles(lookups, [GpuSpec("gpu0")], NODE)


def test_resolve_kept_card_ignores_failed_capacity_probe_on_current_node(
    world: World, blockers
) -> None:
    # 移除 gpu1、保留 gpu0/nvidia-4：目前節點的空位探測回 -1（mdev 探測失敗）
    # 也不能讓保留的卡被判成放不下，更不能因此搬到 pve-b。
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-4"), _gpu(1, "gpu1")]
    world.gpus.free = {"gpu0": {"pve-a": 0, "pve-b": 1}}
    world.gpus.profiles = {
        ("gpu0", "pve-a"): [],
        ("gpu0", "pve-b"): ["nvidia-4"],
    }
    result = _resolve(world.session, GpuSpec("gpu0", "nvidia-4"))
    assert result == planner.NodeResolution("pve-a", False, None)
    # 目前節點完全沒重查：不探測、也不問 requested 空位
    assert ("gpu0", "pve-a") not in world.gpus.profile_calls
    assert blockers.calls == []


def test_resolve_new_card_probe_unknown_on_current_node_is_unreadable(
    world: World, blockers
) -> None:
    # 新掛的 gpu0/nvidia-4 在目前節點探測失敗（空位回 -1、可建規格回空），
    # pve-b 明明有空位也不可以搬走；回讀不到而不是已滿。
    world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}}
    world.gpus.profiles = {
        ("gpu0", "pve-a"): ["nvidia-4"],
        ("gpu0", "pve-b"): ["nvidia-4"],
    }
    world.gpus.probe_unknown = {("gpu0", "pve-a")}
    result = _resolve(world.session, GpuSpec("gpu0", "nvidia-4"))
    assert result == planner.NodeResolution(
        None, False, t("gpu_change.usage_unreadable", node="pve-a")
    )
    assert blockers.calls == []


def test_resolve_probe_unknown_on_other_node_is_unreadable_not_full(
    world: World, blockers
) -> None:
    # 目前節點真的滿了，唯一有空位的 pve-b 探測失敗：說讀不到，不說已滿。
    world.gpus.free = {"gpu0": {"pve-a": 0, "pve-b": 1}}
    world.gpus.profiles = {("gpu0", "pve-b"): ["nvidia-4"]}
    world.gpus.probe_unknown = {("gpu0", "pve-b")}
    result = _resolve(world.session, GpuSpec("gpu0", "nvidia-4"))
    assert result.node is None
    assert result.reason == t("gpu_change.usage_unreadable", node="pve-b")


def test_resolve_profile_change_on_current_node_ignores_live_probe_blocked_by_own_card(
    world: World, blockers
) -> None:
    # 機器掛著 gpu0/nvidia-8，換成 nvidia-4：扣掉自己用量後有空位，但即時探測
    # 被舊卡佔著的顯存擋住（回空清單），pve-b 雖然建得出來也不該搬過去。
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-8")]
    world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}}
    world.gpus.profiles = {
        ("gpu0", "pve-a"): [],
        ("gpu0", "pve-b"): ["nvidia-4"],
    }
    result = _resolve(world.session, GpuSpec("gpu0", "nvidia-4"))
    assert result == planner.NodeResolution("pve-a", False, None)
    assert ("gpu0", "pve-a") not in world.gpus.profile_calls


def test_resolve_profile_change_still_rejected_when_capacity_is_truly_full(
    world: World, blockers
) -> None:
    # 扣掉自己用量後還是放不下（requested 剩餘量為負）：換規格仍要擋下。
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-8")]
    world.gpus.free = {"gpu0": {"pve-a": 0, "pve-b": 0}}
    world.gpus.profiles = {("gpu0", "pve-a"): [], ("gpu0", "pve-b"): []}
    result = _resolve(world.session, GpuSpec("gpu0", "nvidia-4"))
    assert result.node is None
    assert result.reason == t("gpu_change.gpu_full", mapping_id="gpu0")


def test_validate_auto_profile_change_uses_catalog_when_own_card_blocks_probe(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 沒指定規格、換掉自己掛著的 gpu0/nvidia-8：即時探測回空清單時，自動挑
    # 規格要看目錄挑 VRAM 最小的，而不是說放不下。
    monkeypatch.setattr(
        gpu_service,
        "list_gpu_options",
        lambda node=None: [
            GPUSummary(
                mapping_id="gpu0",
                has_mdev=True,
                profiles=[
                    GPUProfileOption(
                        mdev_type="nvidia-8", vram_mb=8192, max_instances=2
                    ),
                    GPUProfileOption(
                        mdev_type="nvidia-4", vram_mb=4096, max_instances=4
                    ),
                ],
            )
        ],
    )
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-8")]
    world.gpus.free = {"gpu0": {"pve-a": 1}}
    world.gpus.profiles = {("gpu0", "pve-a"): []}
    result = _validate(world.session, GpuSpec("gpu0"))
    assert result.target_node is None
    assert result.requested == [GpuSpec("gpu0", "nvidia-4")]


def test_resolve_rechecks_every_card_when_moving(world: World, blockers) -> None:
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-8")]
    world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}, "gpu1": {"pve-b": 1}}
    world.gpus.profiles = {("gpu0", "pve-a"): [], ("gpu0", "pve-b"): []}
    result = _resolve(world.session, GpuSpec("gpu0", "nvidia-8"), GpuSpec("gpu1"))
    # pve-a 沒有 gpu1；pve-b 要重新建 gpu0/nvidia-8，建不出來
    assert result.node is None
    assert ("gpu0", "pve-b") in world.gpus.profile_calls


def test_resolve_removing_every_card_stays(world: World, blockers) -> None:
    world.gpus.attached = [_gpu(0, "gpu0")]
    assert _resolve(world.session) == planner.NodeResolution("pve-a", False, None)
    assert world.gpus.free_calls == []


# ---------------------------------------------------------------------------
# validate_gpu_change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pve_template", [True, False])
def test_validate_rejects_template(world: World, blockers, pve_template: bool) -> None:
    resource_info = dict(QEMU)
    if pve_template:
        resource_info["template"] = 1
    else:
        world.pve.template_vmids = {VMID}
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"), resource_info=resource_info)
    assert excinfo.value.message == t("gpu_change.template_not_allowed")


def _template_row(session: Session, status: VMTemplateStatus, **fields: Any) -> None:
    session.add(
        VMTemplate(
            pve_vmid=VMID,
            name="gpu-lab",
            owner_id=uuid.uuid4(),
            node=NODE,
            resource_type="qemu",
            status=status,
            **fields,
        )
    )
    session.commit()


@pytest.mark.parametrize("trashed", [False, True], ids=["live", "in-recycle-bin"])
def test_machine_being_converted_to_template_counts_as_template(
    world: World, blockers, trashed: bool
) -> None:
    """轉範本進行中（creating）的機器不能調整顯卡：送單、核准、開始套用都經
    ``validate_gpu_change``，顯卡卡片經 ``vm_gpus_public``。"""
    extra = {"trashed_at": datetime.now(UTC)} if trashed else {}
    _template_row(world.session, VMTemplateStatus.creating, **extra)
    world.gpus.free = {"gpu0": {"pve-a": 1}}

    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"))
    assert excinfo.value.message == t("gpu_change.template_not_allowed")
    public = planner.vm_gpus_public(
        world.session, vmid=VMID, resource_info=QEMU, fixed_spec=False
    )
    assert (public.adjustable, public.locked_reason) == (False, "template")


def test_failed_template_conversion_leaves_an_ordinary_machine(
    world: World, blockers
) -> None:
    _template_row(world.session, VMTemplateStatus.failed)
    world.gpus.free = {"gpu0": {"pve-a": 1}}

    assert _validate(world.session, GpuSpec("gpu0")).target_node is None
    public = planner.vm_gpus_public(
        world.session, vmid=VMID, resource_info=QEMU, fixed_spec=False
    )
    assert (public.adjustable, public.locked_reason) == (True, None)


# ---------------------------------------------------------------------------
# 用量掃描有機器讀不到的節點
# ---------------------------------------------------------------------------


def test_unreadable_current_node_is_refused_without_moving(
    world: World, blockers
) -> None:
    """目前節點有機器讀不到：不確定還有沒有空位，不為了這個搬到別的節點。"""
    world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}}
    world.gpus.unreadable = {"pve-a"}

    result = _resolve(world.session, GpuSpec("gpu0"))

    assert result == planner.NodeResolution(
        None, False, t("gpu_change.usage_unreadable", node="pve-a")
    )
    assert blockers.calls == []
    # 問的是機器所在的節點（讀不到的範圍依它所在的連線決定）
    assert world.gpus.unreadable_asked == ["pve-a"]
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"))
    assert excinfo.value.message == t("gpu_change.usage_unreadable", node="pve-a")


def test_unreadable_current_node_without_that_card_still_moves(
    world: World, blockers
) -> None:
    """目前節點根本沒有這張卡：讀不到它的用量也無關，照常搬到有空位的節點。"""
    world.gpus.free = {"gpu0": {"pve-b": 1}}
    world.gpus.unreadable = {"pve-a"}
    assert _resolve(world.session, GpuSpec("gpu0")) == planner.NodeResolution(
        "pve-b", True, None
    )


def test_unreadable_node_reported_instead_of_full(world: World, blockers) -> None:
    """只有讀不到的節點可能有空位時，說「讀不到」而不是「沒有空位」。"""
    world.gpus.free = {"gpu0": {"pve-b": 1}}
    world.gpus.unreadable = {"pve-b"}
    result = _resolve(world.session, GpuSpec("gpu0"))
    assert result.node is None
    assert result.reason == t("gpu_change.usage_unreadable", node="pve-b")


def test_unreadable_node_without_that_card_is_not_mentioned(
    world: World, blockers
) -> None:
    """讀不到的節點本來就沒有這張卡：照舊說這張卡沒有空位。"""
    world.gpus.free = {"gpu0": {"pve-c": 0}}
    world.gpus.unreadable = {"pve-b"}
    result = _resolve(world.session, GpuSpec("gpu0"))
    assert result.reason == t("gpu_change.gpu_full", mapping_id="gpu0")


def test_validate_rejects_trashed(world: World, blockers) -> None:
    world.session.add(
        Resource(
            vmid=VMID,
            user_id=uuid.uuid4(),
            environment_type="Owned VM",
            created_at=datetime.now(UTC),
            trashed_at=datetime.now(UTC),
        )
    )
    world.session.commit()
    with pytest.raises(NotFoundError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"))
    assert excinfo.value.message == t("access.resource_not_found", vmid=VMID)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            GpuSpec("gpu0", "nvidia-4,romfile=x"),
            t("provisioning.gpu_mdev_profile_invalid", profile="nvidia-4,romfile=x"),
        ),
        (
            GpuSpec("a/../gpu0"),
            t("provisioning.gpu_mapping_id_invalid", mapping_id="a/../gpu0"),
        ),
    ],
)
def test_validate_rejects_bad_mdev_format(
    world: World, blockers, spec: GpuSpec, message: str
) -> None:
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, spec)
    assert excinfo.value.message == message
    assert world.pve.mapping_lists == []


def test_validate_rejects_unknown_mapping(world: World, blockers) -> None:
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu9"))
    assert excinfo.value.message == t("gpu_change.mapping_not_found", mapping_id="gpu9")


def test_validate_mapping_listing_failure_propagates(world: World, blockers) -> None:
    # 連線、認證、逾時失敗不可說成「找不到顯卡」
    world.pve.mappings_error = ProxmoxError("401 Unauthorized")
    with pytest.raises(ProxmoxError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"))
    assert excinfo.value is world.pve.mappings_error


def test_validate_rejects_when_filled_profile_matches_current(
    world: World, blockers
) -> None:
    # 申請只寫 gpu0 沒帶規格，補出來剛好就是現在掛的 nvidia-4
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-4")]
    world.gpus.free = {"gpu0": {"pve-a": 1}}
    world.gpus.profiles = {("gpu0", "pve-a"): ["nvidia-4", "nvidia-8"]}
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"))
    assert excinfo.value.message == t("gpu_change.no_change")


def test_validate_single_gpu_rules(world: World, blockers) -> None:
    world.gpus.free = {"gpu0": {"pve-a": 2}, "gpu1": {"pve-a": 1}}
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"), GpuSpec("gpu1"), enforce_single=True)
    assert excinfo.value.message == t("gpu_change.single_gpu_only")
    assert _validate(world.session, GpuSpec("gpu0"), GpuSpec("gpu1")).requested == [
        GpuSpec("gpu0"),
        GpuSpec("gpu1"),
    ]

    world.gpus.attached = [_gpu(0, "gpu0"), _gpu(1, "gpu1")]
    with pytest.raises(BadRequestError) as excinfo:
        _validate(world.session, GpuSpec("gpu0"), enforce_single=True)
    assert excinfo.value.message == t("gpu_change.multi_gpu_admin_only")
    assert _validate(world.session, GpuSpec("gpu0")).requested == [GpuSpec("gpu0")]


# ---------------------------------------------------------------------------
# gpu_options
# ---------------------------------------------------------------------------


def _offer(monkeypatch: pytest.MonkeyPatch, *options: GPUSummary) -> None:
    monkeypatch.setattr(
        gpu_service, "list_gpu_options", lambda node=None: list(options)
    )


def test_options_mark_full_cards_unselectable(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(monkeypatch, GPUSummary(mapping_id="gpu0"))
    world.gpus.free = {"gpu0": {}}
    result = planner.gpu_options(
        world.session, vmid=VMID, resource_info=QEMU, mode="replace"
    )
    assert result.current_node == "pve-a"
    (option,) = result.data
    assert option.selectable is False
    assert option.blocked_reason == t("gpu_change.gpu_full", mapping_id="gpu0")
    assert option.node_free == 0
    assert option.needs_move is False
    assert option.target_node is None


@pytest.mark.parametrize(("capacity", "selectable"), [(2, True), (1, False)])
def test_options_add_mode_counts_existing_cards(
    world: World,
    blockers,
    monkeypatch: pytest.MonkeyPatch,
    capacity: int,
    selectable: bool,
) -> None:
    # 用真的 free_slots_by_node：gpu0 在 pve-a 容量 capacity、已用 1（就是這台自己）
    monkeypatch.setattr(gas, "free_slots_by_node", _REAL_FREE_SLOTS)
    monkeypatch.setattr(gas, "free_slots_by_node_detailed", _REAL_FREE_SLOTS_DETAILED)
    monkeypatch.setattr(gas, "free_slots_for_requested_groups", _REAL_BATCH)
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda node: 1)
    monkeypatch.setattr(gas, "get_nodes_for_connection", lambda cid: {"pve-a", "pve-b"})
    monkeypatch.setattr(
        gpu_service, "get_gpu_node_counts", lambda mapping_id=None: {"pve-a": capacity}
    )
    monkeypatch.setattr(
        gpu_service,
        "usage_scan",
        lambda node: gpu_service.UsageScan(
            {"gpu0": [GPUUsageInfo(vmid=VMID, vm_name="gpu-vm", node="pve-a")]}
        ),
    )

    def passthrough_detail(node: str | None = None) -> GPUMappingDetail:
        name = node or "pve-a"
        count = capacity if name == "pve-a" else 0
        return GPUMappingDetail(
            id="gpu0",
            maps=[
                GPUDeviceMap(node=name, path=f"0000:15:{index:02d}.0")
                for index in range(count)
            ],
            physical_gpu_count=count,
            device_count=count,
            capacity_count=count,
            available_count=count,
            has_mdev=False,
            mdev_status="passthrough",
            total_vram_mb=count * 1024,
        )

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: passthrough_detail(node),
    )
    _offer(monkeypatch, GPUSummary(mapping_id="gpu0"))
    world.gpus.attached = [_gpu(0, "gpu0")]

    (option,) = planner.gpu_options(
        world.session, vmid=VMID, resource_info=QEMU, mode="add"
    ).data
    assert option.selectable is selectable
    assert option.needs_move is False
    if selectable:
        assert option.node_free == 2
    else:
        assert option.blocked_reason == t("gpu_change.gpu_full", mapping_id="gpu0")


def test_options_compute_move_blockers_once_per_target(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(
        monkeypatch,
        GPUSummary(mapping_id="gpu0"),
        GPUSummary(mapping_id="gpu1"),
        GPUSummary(mapping_id="gpu2"),
    )
    world.gpus.free = {"gpu0": {"pve-b": 1}, "gpu1": {"pve-b": 1}, "gpu2": {"pve-b": 1}}
    data = planner.gpu_options(
        world.session, vmid=VMID, resource_info=QEMU, mode="replace"
    ).data
    assert [option.target_node for option in data] == ["pve-b", "pve-b", "pve-b"]
    assert blockers.calls == ["pve-b"]


def test_options_compute_requested_free_slots_once_per_mapping(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每個規格的空位要共用一次批次查詢，不可逐規格重讀用量與預留帳本。"""
    _offer(
        monkeypatch,
        GPUSummary(
            mapping_id="gpu0",
            has_mdev=True,
            profiles=[
                GPUProfileOption(mdev_type="nvidia-4", vram_mb=4096),
                GPUProfileOption(mdev_type="nvidia-8", vram_mb=8192),
                GPUProfileOption(mdev_type="nvidia-35", vram_mb=35840),
            ],
        ),
    )
    world.gpus.free = {"gpu0": {"pve-a": 2}}
    world.gpus.profiles = {("gpu0", "pve-a"): ["nvidia-4", "nvidia-8", "nvidia-35"]}

    (option,) = planner.gpu_options(
        world.session, vmid=VMID, resource_info=QEMU, mode="replace"
    ).data

    assert option.selectable is True
    # 空白預設加三個規格共四組，只經一次批次 API；逐組的 detailed 查詢
    # 只由批次內部呼叫，不另外重查（另一次是 _eligible_nodes 的通用空位）
    assert world.gpus.batch_calls == ["gpu0"]
    assert len(world.gpus.requested_calls) == 4
    assert len(world.gpus.detailed_calls) == 5


def test_options_profiles_carry_per_profile_blocked_reason(
    world: World, blockers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(
        monkeypatch,
        GPUSummary(
            mapping_id="gpu0",
            has_mdev=True,
            profiles=[
                GPUProfileOption(mdev_type="nvidia-4", vram_mb=4096),
                GPUProfileOption(mdev_type="nvidia-8", vram_mb=8192),
            ],
        ),
    )
    world.gpus.attached = [_gpu(0, "gpu0", "nvidia-4")]
    world.gpus.free = {"gpu0": {"pve-a": 2}}
    world.gpus.profiles = {("gpu0", "pve-a"): ["nvidia-4", "nvidia-8"]}

    (option,) = planner.gpu_options(
        world.session, vmid=VMID, resource_info=QEMU, mode="replace"
    ).data

    by_profile = {p.mdev_type: p for p in option.profiles}
    # 目前掛著的規格原因要回傳給前端，不可讓前端誤判成記憶體不足
    assert by_profile["nvidia-4"].creatable is False
    assert by_profile["nvidia-4"].blocked_reason == t("gpu_change.no_change")
    assert by_profile["nvidia-8"].creatable is True
    assert by_profile["nvidia-8"].blocked_reason is None


def test_options_reject_lxc(world: World, blockers) -> None:
    with pytest.raises(BadRequestError) as excinfo:
        planner.gpu_options(
            world.session, vmid=VMID, resource_info={**QEMU, "type": "lxc"}, mode="add"
        )
    assert excinfo.value.message == t("gpu_change.vm_only")


# ---------------------------------------------------------------------------
# vm_gpus_public
# ---------------------------------------------------------------------------


def test_vm_gpus_public_locked_reasons(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(monkeypatch, GPUSummary(mapping_id="gpu0", model="RTX 4090"))
    world.gpus.attached = [_gpu(0, "gpu0")]

    lxc = planner.vm_gpus_public(
        world.session,
        vmid=VMID,
        resource_info={**QEMU, "type": "lxc"},
        fixed_spec=False,
    )
    assert (lxc.adjustable, lxc.locked_reason, lxc.data) == (False, "lxc", [])

    fixed = planner.vm_gpus_public(
        world.session, vmid=VMID, resource_info=QEMU, fixed_spec=True
    )
    assert (fixed.adjustable, fixed.locked_reason) == (False, "fixed_spec")
    assert [gpu.model for gpu in fixed.data] == ["RTX 4090"]

    free = planner.vm_gpus_public(
        world.session, vmid=VMID, resource_info=QEMU, fixed_spec=False
    )
    assert (free.adjustable, free.locked_reason, free.node) == (True, None, "pve-a")

    world.pve.template_vmids = {VMID}
    template = planner.vm_gpus_public(
        world.session, vmid=VMID, resource_info=QEMU, fixed_spec=False
    )
    assert (template.adjustable, template.locked_reason) == (False, "template")
