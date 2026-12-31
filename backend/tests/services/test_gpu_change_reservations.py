"""已核准、還沒套用的顯卡調整佔的名額，扣進既有的容量帳本與顯卡可用數。

- 新機選點與可用時段月曆：``request_external_load``＋``subtract_from_capacities``
  扣掉節點的 ``allocatable_gpu_slots``。
- 申請表單（``/gpu/options``）與 AI 範本推薦的顯卡可用數。
- 建機與範本克隆掛顯卡前的最後檢查（``provisioning_service._build_gpu_hostpci``）。
- 班級容量預檢與規格調整的節點檢查也把顯卡調整算進帳本。

PVE 一律用替身；要資料庫的用記憶體 SQLite（不用 conftest 的 ``db``）。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.ai.template_recommendation import options_service
from app.ai.template_recommendation.schemas import ChatMessage, ChatRequest
from app.api.routes import gpu as gpu_route
from app.core.i18n import t
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import ProxmoxError
from app.models import (
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
)
from app.schemas.gpu import GPUSummary
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service, provisioning_service
from app.services.teaching import class_capacity_service
from app.services.vm import (
    pending_capacity,
    placement_service,
    placement_support,
    spec_change_service,
)
from app.services.vm.pending_capacity import PendingMachine

GIB = 1024**3
START = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
END = START + timedelta(hours=4)
REASON = "Need a GPU for the deep learning course"

# 模組載入時（conftest 的 autouse fixture 還沒跑）拿到的是真的函式
_REAL_RESERVED_TOTAL = gas.reserved_total


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> None:
    """假的 PVE：VMID 150 在 pve-a 上，還沒掛任何顯卡。"""
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                150: {
                    "vmid": 150,
                    "node": "pve-a",
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 32 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})


def _approved_gpu_change(session: Session) -> SpecChangeRequest:
    """150 要在原節點多掛一張 gpu0，已核准、還沒套用。"""
    request = SpecChangeRequest(
        vmid=150,
        resource_vmid=150,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.gpu,
        reason=REASON,
        status=SpecChangeRequestStatus.approved,
        created_at=START - timedelta(days=1),
    )
    request.gpus = [
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.requested.value,
            position=0,
            mapping_id="gpu0",
            mdev_profile=None,
        )
    ]
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def _gpu0_options(node: str | None = None) -> list[GPUSummary]:
    return [
        GPUSummary(
            mapping_id="gpu0",
            device_count=2,
            capacity_count=2,
            used_count=0,
            available_count=2,
        )
    ]


# ---------------------------------------------------------------- placement


def test_placement_capacities_lose_gpu_slot_for_pending_change(
    monkeypatch: pytest.MonkeyPatch, session: Session, pve: None
) -> None:
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        placement_support,
        "build_live_node_capacities",
        lambda **_kw: [
            NodeCapacity(
                node="pve-a",
                status="online",
                gpu_count=2,
                total_cpu_cores=16.0,
                allocatable_cpu_cores=16.0,
                total_memory_bytes=32 * GIB,
                allocatable_memory_bytes=32 * GIB,
            )
        ],
    )
    policy = placement_service.placement_policy
    monkeypatch.setattr(policy, "get_overcommit_ratios", lambda _s: (1.0, 1.0))
    monkeypatch.setattr(policy, "get_memory_overcommit_ratio", lambda _s: 1.0)
    now = datetime.now(UTC)
    seen_reservations: list[list[tuple[tuple, int]]] = []

    def free_slots_by_node(reservations=None):
        seen_reservations.append(list(reservations or []))
        # pve-a 上 gpu0 有 2 個空位，扣掉傳進來的預留張數
        reserved = sum(
            count
            for (_connection_id, node, mapping_id, _profile), count in reservations or []
            if node == "pve-a" and mapping_id == "gpu0"
        )
        return {"pve-a": 2 - reserved}

    monkeypatch.setattr(gas, "get_gpu_free_slots_by_node", free_slots_by_node)

    def gpu_slots() -> int:
        capacities = placement_service._live_capacities(
            session,
            ledger_machines=placement_service._external_load(session, active_at=now),
        )
        return {item.node: item for item in capacities}["pve-a"].allocatable_gpu_slots

    assert gpu_slots() == 2
    _approved_gpu_change(session)
    assert gpu_slots() == 1
    # 預留必須從申請單算出：節點 pve-a、mapping gpu0、未指定 profile、1 張
    assert seen_reservations == [[((None, "pve-a", "gpu0", None), 1)]]


# ------------------------------------------------------- provisioning check


@pytest.mark.real_gpu_reservations
def test_build_gpu_hostpci_rejects_when_reservation_takes_last_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 標了 real_gpu_reservations：conftest 沒有換掉 reserved_total
    assert gas.reserved_total is _REAL_RESERVED_TOTAL
    detail = SimpleNamespace(
        available_count=1,
        used_count=1,
        capacity_count=2,
        profiles=[],
        has_mdev=False,
    )
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu0"
        mapping_calls.append(node)
        if node is None:
            raise AssertionError("node-blind mapping lookup")
        return detail

    monkeypatch.setattr(
        provisioning_service,
        "gpu_service",
        SimpleNamespace(
            is_valid_mapping_id=lambda _m: True,
            get_gpu_mapping=get_gpu_mapping,
            invalidate_caches=lambda: None,
        ),
    )
    monkeypatch.setattr(
        provisioning_service, "get_connection_id_for_node", lambda _node: 1
    )
    asked: list[tuple[str, str | None, int | None]] = []
    reserved_value = 1

    def reserved_total(
        mapping_id: str, *, node: str | None = None, connection_id: int | None = None
    ) -> int:
        asked.append((mapping_id, node, connection_id))
        return reserved_value

    monkeypatch.setattr(gas, "reserved_total", reserved_total)

    with pytest.raises(ProxmoxError) as exc:
        provisioning_service._build_gpu_hostpci("gpu0", None, node="a1")

    # 訊息的已用數含預留（PVE 已用 1＋預留 1），才看得出是被預留擋下
    assert exc.value.message == t(
        "provisioning.gpu_no_available_quota", mapping_id="gpu0", used=2, capacity=2
    )
    assert asked == [("gpu0", "a1", 1)]
    assert mapping_calls == ["a1"]

    # 已用＋預留超過容量時，訊息的已用數以容量為上限
    reserved_value = 5
    with pytest.raises(ProxmoxError) as exc:
        provisioning_service._build_gpu_hostpci("gpu0", None, node="a1")
    assert exc.value.message == t(
        "provisioning.gpu_no_available_quota", mapping_id="gpu0", used=2, capacity=2
    )
    assert asked == [("gpu0", "a1", 1)] * 2

    # 沒有預留時同一張卡照常可以掛
    reserved_value = 0
    assert provisioning_service._build_gpu_hostpci("gpu0", None, node="a1") == "mapping=gpu0"
    assert asked == [("gpu0", "a1", 1)] * 3
    assert mapping_calls == ["a1"] * 3


@pytest.mark.real_gpu_reservations
def test_node_scoped_provisioning_does_not_use_cross_cluster_mapping(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    resources = {
        150: {"vmid": 150, "node": "a1", "type": "qemu"},
        151: {"vmid": 151, "node": "b1", "type": "qemu"},
    }
    for vmid in resources:
        request = SpecChangeRequest(
            vmid=vmid,
            resource_vmid=vmid,
            user_id=uuid.uuid4(),
            change_type=SpecChangeType.gpu,
            reason=REASON,
            status=SpecChangeRequestStatus.approved,
            created_at=START - timedelta(days=1),
        )
        request.gpus = [
            SpecChangeRequestGpu(
                request_id=request.id,
                side=SpecChangeGpuSide.requested.value,
                position=0,
                mapping_id="gpu0",
                mdev_profile=None,
            )
        ]
        session.add(request)
    session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(list_all_resources_by_vmid=lambda: resources),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(gas, "engine", session.get_bind())
    monkeypatch.setattr(
        gas, "get_connection_id_for_node", lambda node: {"a1": 1, "b1": 2}[node]
    )
    detail = SimpleNamespace(
        available_count=2,
        used_count=0,
        capacity_count=2,
        profiles=[],
        has_mdev=False,
    )
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu0"
        mapping_calls.append(node)
        if node is None:
            raise AssertionError("node-blind mapping lookup")
        return detail

    monkeypatch.setattr(
        provisioning_service,
        "gpu_service",
        SimpleNamespace(
            is_valid_mapping_id=lambda _mapping_id: True,
            get_gpu_mapping=get_gpu_mapping,
            invalidate_caches=lambda: None,
        ),
    )
    monkeypatch.setattr(
        provisioning_service, "get_connection_id_for_node", lambda _node: 1
    )

    assert gas.reserved_total("gpu0", node="a1", connection_id=1) == 1
    assert gas.reserved_total("gpu0", node="b1", connection_id=2) == 1
    assert (
        provisioning_service._build_gpu_hostpci("gpu0", None, node="a1")
        == "mapping=gpu0"
    )
    assert mapping_calls == ["a1"]


def test_template_gpu_fallback_uses_template_node_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu0"
        mapping_calls.append(node)
        return SimpleNamespace(
            maps=[SimpleNamespace(node=node or "pve-a")]
        )

    monkeypatch.setattr(
        provisioning_service,
        "gpu_service",
        SimpleNamespace(get_gpu_mapping=get_gpu_mapping),
    )

    assert (
        provisioning_service._template_node_accepts_gpu(
            {"gpu_mapping_id": "gpu0"}, "pve-b"
        )
        is True
    )
    assert mapping_calls == ["pve-b"]


def test_gpu_reservation_lookup_is_stubbed_without_marker() -> None:
    """沒標 real_gpu_reservations 的測試不會因為建機檢查而連應用程式資料庫。"""
    assert gas.reserved_total is not _REAL_RESERVED_TOTAL
    assert gas.reserved_total("gpu0") == 0


def test_two_cluster_reservations_are_not_deducted_from_each_other(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    resources = {
        150: {"vmid": 150, "node": "a1", "type": "qemu"},
        151: {"vmid": 151, "node": "b1", "type": "qemu"},
    }
    for vmid in resources:
        request = SpecChangeRequest(
            vmid=vmid,
            resource_vmid=vmid,
            user_id=uuid.uuid4(),
            change_type=SpecChangeType.gpu,
            reason=REASON,
            status=SpecChangeRequestStatus.approved,
            created_at=START - timedelta(days=1),
        )
        request.gpus = [
            SpecChangeRequestGpu(
                request_id=request.id,
                side=SpecChangeGpuSide.requested.value,
                position=0,
                mapping_id="gpu0",
                mdev_profile=None,
            )
        ]
        session.add(request)
    session.commit()
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(list_all_resources_by_vmid=lambda: resources),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gas, "get_connection_id_for_node", lambda node: {"a1": 1, "b1": 2}[node]
    )

    reserved = gas.reserved_slots(session)
    assert reserved[(1, "a1", "gpu0", None)] == 1
    assert reserved[(2, "b1", "gpu0", None)] == 1

    options = [
        GPUSummary(
            mapping_id="gpu0",
            node=node,
            device_count=2,
            capacity_count=2,
            used_count=0,
            available_count=2,
        )
        for node in ("a1", "b1")
    ]
    adjusted = gas.apply_change_reservations(session, options)

    # Each cluster loses only its own approved reservation.  In particular,
    # B's gpu0 reservation must not take A's last available slot.
    assert [(item.node, item.available_count, item.used_count) for item in adjusted] == [
        ("a1", 1, 1),
        ("b1", 1, 1),
    ]


# ------------------------------------------------------- GPU options lists


def test_gpu_options_route_subtracts_pending_changes(
    monkeypatch: pytest.MonkeyPatch, session: Session, pve: None
) -> None:
    monkeypatch.setattr(gpu_service, "list_gpu_options", _gpu0_options)

    def counts() -> list[tuple[int, int]]:
        options = gpu_route.list_gpu_options(
            current_user=SimpleNamespace(id=uuid.uuid4()),
            session=session,
            start_at=START,
            end_at=END,
            node=None,
        )
        return [(option.used_count, option.available_count) for option in options]

    assert counts() == [(0, 2)]
    _approved_gpu_change(session)
    # 已用與可用一起調整
    assert counts() == [(1, 1)]


@pytest.mark.parametrize(
    ("start_at", "end_at"),
    [(None, None), (START, None)],
    ids=["no-window", "start-only-not-open-ended"],
)
def test_gpu_options_route_without_window_subtracts_pending_changes(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    pve: None,
    start_at: datetime | None,
    end_at: datetime | None,
) -> None:
    """顯卡調整核准就佔住名額、沒有時段：還沒選時段時看到的可用數也要扣。"""
    monkeypatch.setattr(gpu_service, "list_gpu_options", _gpu0_options)

    def counts() -> list[tuple[int, int]]:
        options = gpu_route.list_gpu_options(
            current_user=SimpleNamespace(id=uuid.uuid4()),
            session=session,
            start_at=start_at,
            end_at=end_at,
            node=None,
        )
        return [(option.used_count, option.available_count) for option in options]

    assert counts() == [(0, 2)]
    _approved_gpu_change(session)
    # 已用與可用一起調整
    assert counts() == [(1, 1)]


@pytest.mark.parametrize(
    "form_context",
    [None, {"start_at": START.isoformat()}],
    ids=["no-form-context", "start-only"],
)
def test_ai_gpu_options_without_window_subtract_pending_changes(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    pve: None,
    form_context: dict | None,
) -> None:
    monkeypatch.setattr(
        options_service,
        "get_base_gpu_options_cached",
        lambda: [option.model_dump(mode="json") for option in _gpu0_options()],
    )
    request = ChatRequest(
        messages=[ChatMessage(role="user", content="需要 GPU")],
        form_context=form_context,
    )
    _approved_gpu_change(session)

    [option] = options_service._window_adjusted_gpu_options(request, session)

    assert option["mapping_id"] == "gpu0"
    assert option["available_count"] == 1
    assert option["used_count"] == 1


def test_ai_recommendation_gpu_options_subtract_pending_changes(
    monkeypatch: pytest.MonkeyPatch, session: Session, pve: None
) -> None:
    monkeypatch.setattr(
        options_service,
        "get_base_gpu_options_cached",
        lambda: [option.model_dump(mode="json") for option in _gpu0_options()],
    )
    request = ChatRequest(
        messages=[ChatMessage(role="user", content="需要 GPU")],
        form_context={"start_at": START.isoformat(), "end_at": END.isoformat()},
    )
    _approved_gpu_change(session)

    [option] = options_service.resolve_recommend_gpu_options(
        request, session, requires_gpu=True
    )

    assert option["mapping_id"] == "gpu0"
    assert option["available_count"] == 1
    assert option["used_count"] == 1


# ------------------------------------------------ other capacity ledgers


def test_class_precheck_and_spec_change_count_gpu_changes(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    moving = PendingMachine("node-a", 4.0, 0, 0, "vm", gpu_slots=1)
    excluded: list[uuid.UUID | None] = []

    def approved_gpu_change_machines(_session, *, exclude_request_id=None):
        excluded.append(exclude_request_id)
        return [moving]

    monkeypatch.setattr(
        pending_capacity, "approved_gpu_change_machines", approved_gpu_change_machines
    )

    # 班級容量預檢
    assert moving in class_capacity_service._pending_load(session, until=None)
    assert excluded == [None]

    # 規格調整的節點檢查：搬過來的整台機器佔掉 node-a 的 4 核，再要 1 核就不夠
    monkeypatch.setattr(placement_support, "load_cluster_state", lambda: ([], []))
    monkeypatch.setattr(
        placement_support,
        "build_live_node_capacities",
        lambda **_kw: [
            NodeCapacity(
                node="node-a",
                status="online",
                total_cpu_cores=4.0,
                allocatable_cpu_cores=4.0,
                total_memory_bytes=8 * GIB,
                allocatable_memory_bytes=8 * GIB,
            )
        ],
    )
    policy = placement_service.placement_policy
    monkeypatch.setattr(policy, "get_overcommit_ratios", lambda _s: (1.0, 1.0))
    monkeypatch.setattr(policy, "get_memory_overcommit_ratio", lambda _s: 1.0)
    own = SimpleNamespace(id=uuid.uuid4(), vmid=150)

    issues = spec_change_service._node_capacity_issues(
        session,
        own,
        node="node-a",
        resource_type="qemu",
        cores=1,
        memory_mb=0,
        disk_gb=0,
    )

    assert len(issues) == 1 and "CPU" in issues[0]
    # 檢查自己那張申請時不把自己算進去
    assert excluded == [None, own.id]
