"""多條 PVE 連線時，顯卡的讀取只看相關的那一條；建立與刪除 mapping 才要問遍全部。

替身只換掉「連到哪個 PVE」與平台的連線、節點紀錄（``tests/utils/pve_gpu``），
``get_gpu_mapping``、``list_gpu_mappings``、``free_slots_by_node`` 都是真的，PVE 的
回應照上游的形狀。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.domain.placement.schemas import NodeCapacity, NodeSnapshot
from app.exceptions import ConflictError, NotFoundError, ProxmoxError
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import GpuSpec, VmGpu
from app.services.vm import pending_capacity, placement_support
from app.services.vm.pending_capacity import PendingMachine
from tests.utils.pve_gpu import (
    FakeConnection,
    FakePciMappings,
    install_connections,
    pve_500,
)

GIB = 1024**3
NOW = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
WINDOW = (NOW, NOW + timedelta(hours=4))


def _mapping(mapping_id: str, *devices: tuple[str, str]) -> dict:
    return {
        "id": mapping_id,
        "description": "RTX 4090 24GB",
        "map": [
            f"id=10de:2684,iommugroup={index},node={node},path={path}"
            for index, (node, path) in enumerate(devices)
        ],
    }


def _cluster_a(**fields) -> FakeConnection:
    """a1 有兩張直通卡（VM 100 用掉一張），a2 有一張空的。"""
    return FakeConnection(
        id=1,
        is_default=True,
        nodes=("a1", "a2"),
        mappings=FakePciMappings(
            [
                _mapping(
                    "gpu-a",
                    ("a1", "0000:01:00.0"),
                    ("a1", "0000:02:00.0"),
                    ("a2", "0000:01:00.0"),
                )
            ]
        ),
        vms={100: ("a1", {"hostpci0": "mapping=gpu-a,pcie=1"})},
        **fields,
    )


def _cluster_b(trouble: str | None = None) -> FakeConnection:
    connection = FakeConnection(
        id=2,
        nodes=("b1",),
        mappings=FakePciMappings([_mapping("gpu-b", ("b1", "0000:01:00.0"))]),
    )
    if trouble in ("down", "disabled-and-down"):
        connection.down = True
    if trouble == "disabled-and-down":
        connection.enabled = False
    if trouble == "mapping-list-fails":
        connection.mappings.error = pve_500("cluster not ready - no quorum?")
    return connection


TROUBLES = ["down", "disabled-and-down", "mapping-list-fails"]


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def _capacities(*nodes: str) -> dict[str, NodeCapacity]:
    """選節點用的節點容量，``gpu_count`` 和 ``load_cluster_state`` 同一個來源。"""
    counts = gpu_service.get_gpu_node_counts()
    capacities = placement_support.build_live_node_capacities(
        nodes=[
            NodeSnapshot(
                node=node,
                status="online",
                maxcpu=16,
                maxmem_bytes=64 * GIB,
                maxdisk_bytes=512 * GIB,
                gpu_count=counts.get(node, 0),
            )
            for node in nodes
        ],
        resources=[],
    )
    return {item.node: item for item in capacities}


# ---------------------------------------------------------------- 讀取路徑


@pytest.mark.parametrize("trouble", TROUBLES)
def test_reads_on_one_connection_ignore_trouble_on_another(
    monkeypatch: pytest.MonkeyPatch, session: Session, trouble: str
) -> None:
    install_connections(monkeypatch, _cluster_a(), _cluster_b(trouble))

    detail = gpu_service.get_gpu_mapping("gpu-a", node="a1")
    assert (detail.capacity_count, detail.used_count, detail.available_count) == (
        2,
        1,
        1,
    )

    assert [option.mapping_id for option in gpu_service.list_gpu_options("a1")] == [
        "gpu-a"
    ]
    gpu = VmGpu(slot=0, mapping_id="gpu-a", mdev_profile=None, raw="mapping=gpu-a")
    assert [item.model for item in gas.describe_gpus("a1", [gpu])] == ["RTX 4090 24GB"]
    assert gas.creatable_profiles_on("a1", "gpu-a") is None

    # 顯卡調整算空位：送單、挑節點、套用前的檢查都走這裡
    def free(**fields) -> dict[str, int]:
        return gas.free_slots_by_node(
            "gpu-a", session=session, node="a1", vmid=150, window=WINDOW, **fields
        )

    assert free() == {"a1": 1, "a2": 1}
    assert free(requested=[GpuSpec("gpu-a")]) == {"a1": 0, "a2": 0}
    assert free(requested=[GpuSpec("gpu-a"), GpuSpec("gpu-a")]) == {"a1": -1, "a2": -1}


@pytest.mark.parametrize("trouble", TROUBLES)
def test_reads_ask_only_the_nodes_own_connection(
    monkeypatch: pytest.MonkeyPatch, session: Session, trouble: str
) -> None:
    """不是「問了、失敗、再略過」：連不上的連線每問一次都要等逾時。"""
    install_connections(monkeypatch, _cluster_a(), _cluster_b(trouble))
    asked: list[int | None] = []
    client_of = gpu_service.get_proxmox_api

    def recording(connection_id: int | None):
        asked.append(connection_id)
        return client_of(connection_id)

    monkeypatch.setattr(gpu_service, "get_proxmox_api", recording)

    gpu_service.get_gpu_mapping("gpu-a", node="a1")
    gpu_service.get_gpu_mapping("gpu-a", connection_id=1)
    gpu_service.list_gpu_options("a2")
    gas.free_slots_by_node(
        "gpu-a",
        session=session,
        node="a1",
        vmid=150,
        window=WINDOW,
        requested=[GpuSpec("gpu-a")],
    )

    assert set(asked) == {1}


@pytest.mark.parametrize("trouble", TROUBLES)
def test_reads_fail_closed_when_the_nodes_own_connection_has_trouble(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    caplog: pytest.LogCaptureFixture,
    trouble: str,
) -> None:
    """自己那條連線讀不到就是讀不到：不可當成沒有這張卡，也不可當成有空位。"""
    install_connections(monkeypatch, _cluster_a(), _cluster_b(trouble))

    with pytest.raises(ProxmoxError):
        gpu_service.get_gpu_mapping("gpu-b", node="b1")
    with pytest.raises(ProxmoxError):
        gpu_service.list_gpu_options("b1")
    with caplog.at_level(logging.ERROR):
        free = gas.free_slots_by_node(
            "gpu-b",
            session=session,
            node="b1",
            vmid=150,
            window=WINDOW,
            requested=[GpuSpec("gpu-b")],
        )
    assert free == {"b1": -1}


def test_mapping_read_failure_is_an_error_not_a_missing_mapping(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    install_connections(monkeypatch, _cluster_a(), _cluster_b("mapping-list-fails"))

    with caplog.at_level(logging.ERROR), pytest.raises(ProxmoxError) as failed:
        gpu_service.get_gpu_mapping("gpu-b", node="b1")
    assert "no quorum" in failed.value.message
    assert any("gpu-b" in line and "no quorum" in line for line in _errors(caplog))

    # 讀得到清單、裡面沒有這張卡，才是找不到
    with pytest.raises(NotFoundError):
        gpu_service.get_gpu_mapping("gpu-b", node="a1")


@pytest.mark.parametrize(
    ("trouble", "logged"),
    [("down", True), ("mapping-list-fails", True), ("disabled-and-down", False)],
)
def test_full_list_skips_and_reports_the_unreadable_connection(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: str,
    logged: bool,
) -> None:
    """GPU 管理頁與沒指定節點的選項：其他連線的卡照列。停用的連線本來就不列，
    不算失敗。"""
    install_connections(monkeypatch, _cluster_a(), _cluster_b(trouble))

    with caplog.at_level(logging.ERROR, logger=gpu_service.__name__):
        assert [item.id for item in gpu_service.list_gpu_mappings()] == ["gpu-a"]
    assert [item.mapping_id for item in gpu_service.list_gpu_options()] == ["gpu-a"]
    assert any("connection 2" in line for line in _errors(caplog)) is logged


def test_disabled_connection_is_not_offered_as_unused_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用量只掃啟用中的連線；停用但連得上的連線要是照列，它的卡會全部顯示成可用。"""
    cluster_b = _cluster_b()
    cluster_b.enabled = False
    cluster_b.vms = {200: ("b1", {"hostpci0": "mapping=gpu-b"})}
    install_connections(monkeypatch, _cluster_a(), cluster_b)

    assert [item.id for item in gpu_service.list_gpu_mappings()] == ["gpu-a"]


# ---------------------------------------------------------------- 選節點


@pytest.mark.parametrize("trouble", TROUBLES)
def test_placement_capacity_survives_an_unreadable_connection(
    monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    install_connections(monkeypatch, _cluster_a(), _cluster_b(trouble))

    free = gas.get_gpu_free_slots_by_node()
    assert (free["a1"], free["a2"], free.get("b1", 0)) == (1, 1, 0)

    capacities = _capacities("a1", "a2", "b1")
    assert {name: item.allocatable_gpu_slots for name, item in capacities.items()} == {
        "a1": 1,
        "a2": 1,
        "b1": 0,
    }
    # 顯卡讀不到不影響 CPU 與記憶體的容量
    assert all(item.candidate for item in capacities.values())
    assert {item.allocatable_memory_bytes for item in capacities.values()} == {
        capacities["a1"].allocatable_memory_bytes
    }


def test_known_cards_of_an_unreadable_connection_count_as_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """張數有快取、清單這時讀不到：那些卡要算成全部用掉，不是全部空著。"""
    cluster_b = _cluster_b()
    install_connections(monkeypatch, _cluster_a(), cluster_b)
    assert gpu_service.get_gpu_node_counts() == {"a1": 2, "a2": 1, "b1": 1}

    cluster_b.mappings.error = pve_500("cluster not ready - no quorum?")
    assert _capacities("a1", "b1")["b1"].allocatable_gpu_slots == 0


def test_machines_without_gpu_can_be_placed_when_no_gpu_list_is_readable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """只有一條連線、它的 mapping 端點讀不到（權限不足、叢集沒有 quorum）。"""
    cluster_a = _cluster_a()
    cluster_a.mappings.error = pve_500("cluster not ready - no quorum?")
    install_connections(monkeypatch, cluster_a)

    with pytest.raises(ProxmoxError):
        gpu_service.list_gpu_mappings()

    with caplog.at_level(logging.ERROR):
        capacities = _capacities("a1", "a2")
    assert _errors(caplog)

    def fits(gpu_required: int) -> bool:
        return placement_support.node_can_host_request(
            capacities["a1"],
            cores=2,
            memory_bytes=4 * GIB,
            disk_bytes=20 * GIB,
            gpu_required=gpu_required,
            has_managed_storage=False,
        )

    assert fits(0) is True
    assert fits(1) is False


def test_gpu_reservations_stay_closed_when_the_gpu_list_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cluster_a = _cluster_a()
    cluster_a.mappings.error = pve_500("cluster not ready - no quorum?")
    install_connections(monkeypatch, cluster_a)
    capacity = NodeCapacity(
        node="a1",
        status="online",
        gpu_count=2,
        allocatable_gpu_slots=2,
        total_cpu_cores=16.0,
        allocatable_cpu_cores=16.0,
        total_memory_bytes=32 * GIB,
        allocatable_memory_bytes=32 * GIB,
    )

    pending_capacity.subtract_from_capacities(
        [capacity],
        [
            PendingMachine(
                node="a1",
                cpu_cores=4,
                memory_bytes=8 * GIB,
                disk_gb=0,
                resource_type="vm",
                gpu_slots=1,
                gpu_reservations={(1, "a1", "gpu-a", None): 1},
            )
        ],
    )

    assert capacity.allocatable_gpu_slots == 0
    assert capacity.allocatable_cpu_cores == 12
    assert capacity.candidate is True


def test_failed_usage_scan_closes_gpu_slots_without_stopping_placement(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """整次用量掃描失敗：顯卡調整照舊拋錯，選節點則當成沒有空位。"""
    install_connections(monkeypatch, _cluster_a())

    def broken(_node: str):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(gpu_service, "usage_scan", broken)
    with caplog.at_level(logging.ERROR, logger=gas.__name__):
        assert gas.get_gpu_free_slots_by_node() == {"a1": 0, "a2": 0}
    assert len(_errors(caplog)) == 2


# ---------------------------------------------------------------- 同名 mapping


def _clusters_with_the_same_mapping_id() -> tuple[FakeConnection, FakeConnection]:
    """兩個叢集各有一張 gpu0；a1 的空著，b1 的被 VM 200 用掉。"""
    return (
        FakeConnection(
            id=1,
            is_default=True,
            nodes=("a1",),
            mappings=FakePciMappings([_mapping("gpu0", ("a1", "0000:01:00.0"))]),
        ),
        FakeConnection(
            id=2,
            nodes=("b1",),
            mappings=FakePciMappings([_mapping("gpu0", ("b1", "0000:01:00.0"))]),
            vms={200: ("b1", {"hostpci0": "mapping=gpu0"})},
        ),
    )


def test_same_named_mappings_are_listed_per_connection_with_their_own_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_connections(monkeypatch, *_clusters_with_the_same_mapping_id())

    assert [
        (item.id, item.maps[0].node, item.used_count, item.available_count)
        for item in gpu_service.list_gpu_mappings()
    ] == [("gpu0", "a1", 0, 1), ("gpu0", "b1", 1, 0)]

    for scope in ({"node": "a1"}, {"connection_id": 1}):
        detail = gpu_service.get_gpu_mapping("gpu0", **scope)
        assert (detail.used_count, detail.available_count) == (0, 1)
    for scope in ({"node": "b1"}, {"connection_id": 2}):
        detail = gpu_service.get_gpu_mapping("gpu0", **scope)
        assert (detail.used_count, detail.available_count) == (1, 0)

    (option,) = gpu_service.list_gpu_options("a1")
    assert (option.node, option.available_count) == ("a1", 1)
    assert gas.get_gpu_free_slots_by_node() == {"a1": 1, "b1": 0}


def test_usage_on_a_node_nobody_registered_counts_for_every_same_named_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不知道屬於哪條連線的節點，寧可多算，不可漏算。"""
    cluster_a, cluster_b = _clusters_with_the_same_mapping_id()
    cluster_b.vms[201] = ("b-new", {"hostpci0": "mapping=gpu0"})
    install_connections(monkeypatch, cluster_a, cluster_b)

    assert gpu_service.get_gpu_mapping("gpu0", connection_id=1).used_count == 1
    assert [item.used_count for item in gpu_service.list_gpu_mappings()] == [1, 2]


# ---------------------------------------------------------------- 建立與刪除


NEW_ENTRY = ["node=a1,path=0000:03:00.0,id=10de:2684"]


def test_create_and_delete_work_with_upstream_shaped_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游單筆查詢沒有 ``id``、找不到時回 500：歸屬要從清單端點看。"""
    cluster_a, cluster_b = _cluster_a(), _cluster_b()
    install_connections(monkeypatch, cluster_a, cluster_b)

    gpu_service.create_gpu_mapping(
        mapping_id="gpu-new", node="a1", map_entries=NEW_ENTRY
    )
    assert (cluster_a.mappings.created, cluster_b.mappings.created) == (["gpu-new"], [])

    gpu_service.delete_gpu_mapping("gpu-b", node="b1")
    assert (cluster_a.mappings.deleted, cluster_b.mappings.deleted) == ([], ["gpu-b"])
    with pytest.raises(NotFoundError):
        gpu_service.delete_gpu_mapping("gpu-b", node="b1")
    assert cluster_b.mappings.deleted == ["gpu-b"]


def test_create_and_delete_refuse_a_name_owned_by_another_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cluster_a, cluster_b = _cluster_a(), _cluster_b()
    # 停用的連線仍然擁有它的 mapping
    cluster_b.enabled = False
    install_connections(monkeypatch, cluster_a, cluster_b)

    with pytest.raises(ConflictError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu-b", node="a1", map_entries=NEW_ENTRY
        )
    with pytest.raises(NotFoundError):
        gpu_service.delete_gpu_mapping("gpu-b", node="a1")
    assert cluster_a.mappings.created == []

    install_connections(monkeypatch, *(same := _clusters_with_the_same_mapping_id()))
    with pytest.raises(ConflictError):
        gpu_service.delete_gpu_mapping("gpu0", node="a1")
    assert [item.mappings.deleted for item in same] == [[], []]


@pytest.mark.parametrize("trouble", TROUBLES)
def test_create_and_delete_still_need_every_connection(
    monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    """問不到全部的連線就不知道有沒有同名的：不寫。停用的連線也要問。"""
    cluster_a = _cluster_a()
    install_connections(monkeypatch, cluster_a, _cluster_b(trouble))

    with pytest.raises(ProxmoxError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu-new", node="a1", map_entries=NEW_ENTRY
        )
    with pytest.raises(ProxmoxError):
        gpu_service.delete_gpu_mapping("gpu-a", node="a1")
    assert (cluster_a.mappings.created, cluster_a.mappings.deleted) == ([], [])


@pytest.mark.parametrize("response", [None, "oops", [{"map": []}], ["gpu-a"]])
def test_a_malformed_list_is_not_proof_of_absence(
    monkeypatch: pytest.MonkeyPatch, response: object
) -> None:
    cluster_a = _cluster_a()
    install_connections(monkeypatch, cluster_a)
    monkeypatch.setattr(gpu_service, "list_pci_mappings", lambda _client: response)

    with pytest.raises(ProxmoxError):
        gpu_service.create_gpu_mapping(
            mapping_id="gpu-new", node="a1", map_entries=NEW_ENTRY
        )
    with pytest.raises(ProxmoxError):
        gpu_service.get_gpu_mapping("gpu-a", node="a1")
    assert cluster_a.mappings.created == []
