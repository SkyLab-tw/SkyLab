"""群組 affinity 與 GPU 額度：多節點下的排程約束。

對應目標：

- G1 同一組機器絕不跨叢集（connection）
- G2 同一組機器落在同一個叢集內；該叢集放不下時整組失敗，不半組落到別的叢集
  （約束是同叢集而非同節點：叢集內跨節點靠同一個 bridge 加 PVE firewall 是
  通的，而且 LXC linked clone 不能離開自己的範本節點，釘成同節點會讓一組
  「範本分屬同叢集不同節點」的環境變成無解）
- G3 GPU 額度在核准階段就擋下，不留到建機才失敗
- G4 審核預覽標示的選定節點與核准結果同源

這裡刻意不使用 conftest 的 `db` fixture（它要求連上真正的測試資料庫），
改以記憶體 SQLite 建表，讓群組查詢走真正的 SQL。
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session

from app.domain.placement.schemas import NodeCapacity, PlacementRequest
from app.models import VMRequest
from app.services.vm import placement_support
from tests.utils.placement import placement_tuning

GIB = 1024**3


# ---------------------------------------------------------------------------
# 測試骨架
# ---------------------------------------------------------------------------

# 叢集拓樸：pve1/pve2 屬連線 1，pve3 屬連線 2
_NODE_CONNECTIONS = {"pve1": 1, "pve2": 1, "pve3": 2}


@pytest.fixture(autouse=True)
def _stub_topology(monkeypatch):
    monkeypatch.setattr(
        placement_support,
        "get_connection_id_for_node",
        lambda name: _NODE_CONNECTIONS.get(name),
    )
    monkeypatch.setattr(
        placement_support,
        "get_nodes_for_connection",
        lambda cid: {n for n, c in _NODE_CONNECTIONS.items() if c == cid},
    )


def _node(name: str, *, cores: float = 32.0, memory_gb: int = 64, **overrides):
    defaults = dict(
        node=name,
        status="online",
        running_resources=0,
        guest_soft_limit=100,
        total_cpu_cores=cores,
        allocatable_cpu_cores=cores,
        total_memory_bytes=memory_gb * GIB,
        allocatable_memory_bytes=memory_gb * GIB,
        total_disk_bytes=2000 * GIB,
        allocatable_disk_bytes=2000 * GIB,
    )
    defaults.update(overrides)
    return NodeCapacity(**defaults)


def _persist_request(
    session: Session,
    *,
    group_id: uuid.UUID | None,
    assigned_node: str | None = None,
    actual_node: str | None = None,
    created_at: datetime | None = None,
    gpu_mapping_id: str | None = None,
) -> VMRequest:
    request = VMRequest(
        user_id=uuid.uuid4(),
        reason="group affinity test",
        resource_type="lxc",
        hostname=f"host-{uuid.uuid4().hex[:6]}",
        cores=2,
        memory=2048,
        password="enc",
        storage="local-lvm",
        environment_type="Test",
        rootfs_size=8,
        placement_group_id=group_id,
        assigned_node=assigned_node,
        actual_node=actual_node,
        gpu_mapping_id=gpu_mapping_id,
        created_at=created_at or datetime.now(UTC),
    )
    session.add(request)
    session.flush()
    return request


def _placement_request(group_id: uuid.UUID | None = None, **overrides):
    payload = dict(
        resource_type="lxc",
        cpu_cores=2,
        memory_mb=2048,
        disk_gb=8,
        instance_count=1,
        placement_group_id=group_id,
    )
    payload.update(overrides)
    return PlacementRequest(**payload)


def _fake_get_tuning(*, session):
    return placement_tuning()


def _build_plan(session, request, nodes, **overrides):
    """以注入的假依賴呼叫 build_plan，不碰資料庫設定與 Proxmox。"""
    kwargs = dict(
        session=session,
        request=request,
        node_capacities=nodes,
        effective_resource_type="lxc",
        resource_type_reason="test",
        build_storage_pool_state_fn=lambda *, session, node_names: (
            {name: [] for name in node_names},
            False,
        ),
        get_placement_tuning_fn=_fake_get_tuning,
        get_overcommit_ratios_fn=lambda session: (1.0, 1.0),
        get_node_priorities_fn=lambda session: {},
        placement_sort_key_fn=placement_support.placement_sort_key,
    )
    kwargs.update(overrides)
    return placement_support.build_plan(**kwargs)


# ---------------------------------------------------------------------------
# G2 前提：群組錨點解析
# ---------------------------------------------------------------------------

class TestGroupAnchor:


    def test_other_groups_do_not_leak(self, session):
        _persist_request(session, group_id=uuid.uuid4(), assigned_node="pve2")
        assert (
            placement_support.allowed_affinity_nodes_for_request(
                session=session, request=_placement_request(uuid.uuid4())
            )
            is None
        )


    def test_actual_node_wins_over_assigned(self, session):
        """建機時退回別的節點後，錨點要跟著實際落點走。"""
        group = uuid.uuid4()
        _persist_request(
            session, group_id=group, assigned_node="pve1", actual_node="pve3"
        )
        # pve3 屬另一個叢集 → 白名單換成該叢集
        assert placement_support.allowed_affinity_nodes_for_request(
            session=session, request=_placement_request(group)
        ) == {"pve3"}

    def test_peer_without_any_node_is_not_an_anchor(self, session):
        group = uuid.uuid4()
        _persist_request(session, group_id=group)
        assert (
            placement_support.allowed_affinity_nodes_for_request(
                session=session, request=_placement_request(group)
            )
            is None
        )

    def test_self_can_be_excluded(self, session):
        group = uuid.uuid4()
        mine = _persist_request(session, group_id=group, assigned_node="pve1")
        assert (
            placement_support.allowed_affinity_nodes_for_request(
                session=session,
                request=_placement_request(group),
                exclude_request_id=mine.id,
            )
            is None
        )


class TestPlacedGroupStaysInItsCluster:
    """研究申請核准時會重新求解整個時窗，含尚未建機的群組成員。

    每個成員此時都已有 assigned_node，會以自己（或同組最早那台）為錨點，
    因此整組始終留在同一個叢集裡，不會在重解過程中被拆到別的叢集。
    """

    def test_every_member_resolves_to_the_same_cluster(self, session):
        group = uuid.uuid4()
        base = datetime.now(UTC)
        members = [
            _persist_request(
                session,
                group_id=group,
                assigned_node=node,
                created_at=base + timedelta(seconds=offset),
            )
            for offset, node in enumerate(["pve1", "pve2", "pve1"])
        ]
        # 每個成員排除自己重解時，白名單仍是同一個叢集：
        # 排除錨點也一樣（同組最早的剩餘成員仍在叢集 1）
        for member in members:
            assert placement_support.allowed_affinity_nodes_for_request(
                session=session,
                request=_placement_request(group),
                exclude_request_id=member.id,
            ) == {"pve1", "pve2"}


# ---------------------------------------------------------------------------
# G2：整組同叢集；該叢集放不下就整組失敗
# ---------------------------------------------------------------------------

class TestGroupLandsInOneCluster:
    def test_group_may_use_another_node_of_the_same_cluster(self, session):
        """同叢集內換節點是允許的 —— 它們仍然連得到。"""
        group = uuid.uuid4()
        _persist_request(session, group_id=group, assigned_node="pve1")
        plan = _build_plan(
            session,
            _placement_request(group),
            [_node("pve1", cores=8, memory_gb=16), _node("pve2", cores=64, memory_gb=256)],
        )
        assert plan.feasible
        assert plan.recommended_node == "pve2"


    def test_group_fails_when_its_cluster_cannot_fit(self, session):
        """所屬叢集放不下時整組失敗，不會溢出到別的叢集半組落地。"""
        group = uuid.uuid4()
        _persist_request(session, group_id=group, assigned_node="pve1")
        plan = _build_plan(
            session,
            _placement_request(group, cpu_cores=32, memory_mb=64 * 1024),
            [
                _node("pve1", cores=4, memory_gb=8),
                _node("pve2", cores=4, memory_gb=8),
                _node("pve3", cores=64, memory_gb=256),
            ],
        )
        assert not plan.feasible
        assert plan.recommended_node is None


# ---------------------------------------------------------------------------
# G3：GPU 額度在核准階段就擋下
# ---------------------------------------------------------------------------

class TestGpuSlotAccounting:

    def test_explicit_slots_are_respected(self):
        assert _node("pve1", gpu_count=2, allocatable_gpu_slots=0).allocatable_gpu_slots == 0


    def test_reserve_consumes_one_slot(self, session):
        nodes = [_node("pve1", gpu_count=2)]
        request = _persist_request(
            session, group_id=None, assigned_node="pve1", gpu_mapping_id="gpu-a"
        )
        placement_support.reserve_request_on_capacities(
            node_capacities=nodes,
            db_request=request,
            node_name="pve1",
            request_capacity_tuple_fn=placement_support.request_capacity_tuple,
            refresh_node_candidate_fn=placement_support.refresh_node_candidate,
        )
        assert nodes[0].allocatable_gpu_slots == 1

    def test_request_without_gpu_does_not_consume_slots(self, session):
        nodes = [_node("pve1", gpu_count=1)]
        request = _persist_request(session, group_id=None, assigned_node="pve1")
        placement_support.reserve_request_on_capacities(
            node_capacities=nodes,
            db_request=request,
            node_name="pve1",
            request_capacity_tuple_fn=placement_support.request_capacity_tuple,
            refresh_node_candidate_fn=placement_support.refresh_node_candidate,
        )
        assert nodes[0].allocatable_gpu_slots == 1


    def test_second_gpu_request_is_refused_by_the_plan(self, session, monkeypatch):
        """N=1 的節點被占用後，第 N+1 張申請在 build_plan 就不可行。"""
        # 白名單必須真的包含 pve1（有這張卡），才測得到 allocatable_gpu_slots
        # 檢查；沒有這支替身時白名單是空集合，plan 不可行跟名額無關
        monkeypatch.setattr(
            placement_support.gpu_service,
            "get_gpu_node_counts",
            lambda mapping_id=None, *, mdev_profile=None: {"pve1": 1},
        )
        plan = _build_plan(
            session,
            _placement_request(None, gpu_required=1, gpu_mapping_id="gpu-a"),
            [_node("pve1", gpu_count=1, allocatable_gpu_slots=0)],
        )
        assert not plan.feasible
        assert plan.recommended_node is None

        # 對照：名額還剩 1 時同一條 build_plan 路徑要放行並選到 pve1
        plan = _build_plan(
            session,
            _placement_request(None, gpu_required=1, gpu_mapping_id="gpu-a"),
            [_node("pve1", gpu_count=1, allocatable_gpu_slots=1)],
        )
        assert plan.feasible
        assert plan.recommended_node == "pve1"
