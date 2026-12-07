"""補加學生的容量：在班級原本的叢集加算、併進班級的預留，未建的機器記進帳本。

班級可以上課後，預留已經是 ``consumed``（機器都建好了，帳本不再列它）。補加的
學生要在同一個叢集另外加算容量、保留 IP，並把落點併進同一份預留；他的機器建好
之前，帳本要把它當成已定好落點、還沒建的機器扣掉，別的分配才不會拿走同一份空間。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import i18n
from app.core.i18n import t
from app.domain.placement.schemas import NodeCapacity
from app.exceptions import BadRequestError, ConflictError
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    ClassCapacityReservation,
    IpAllocation,
    SubnetConfig,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
)
from app.services.teaching import class_capacity_service
from app.services.teaching.student_machine_mapping import (
    upsert_student_machine_mapping,
)
from app.services.vm import pending_capacity

MIB = 1024**2
GIB = 1024**3
OWNER = uuid.uuid4()
U1, U2, U3, U4 = (uuid.uuid4() for _ in range(4))


@pytest.fixture()
def db() -> Session:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _class(db: Session) -> TeachingClass:
    item = TeachingClass(
        owner_id=OWNER,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=TeachingClassStatus.active,
    )
    db.add(item)
    db.flush()
    return item


def _node(db: Session, item: TeachingClass) -> TeachingClassMachineNode:
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian-12.tar.zst",
        name="web",
        role="web",
        resource_type="lxc",
        cpu=2,
        memory_mb=2048,
        disk_gb=20,
    )
    db.add(node)
    db.flush()
    return node


def _enroll(
    db: Session, item: TeachingClass, user_id: uuid.UUID
) -> TeachingClassStudent:
    row = TeachingClassStudent(class_id=item.id, user_id=user_id)
    db.add(row)
    db.flush()
    return row


def _reservation(
    db: Session,
    item: TeachingClass,
    *,
    placements: dict[str, Any],
    status: str = "consumed",
) -> ClassCapacityReservation:
    """兩位原本的學生（U1、U2），每人一台 2 核、2 GB、20 GB 的機器。"""
    reservation = ClassCapacityReservation(
        class_id=item.id,
        course_version_id=uuid.uuid4(),
        student_count=2,
        machine_count=2,
        cpu_cores=4,
        memory_mb=4096,
        disk_gb=40,
        ip_count=2,
        network_count=2,
        placement_plan={
            "pve1": {
                "cpu_cores": 4,
                "memory_bytes": 4096 * MIB,
                "disk_bytes": 40 * GIB,
                "machines": 2,
            }
        },
        student_placements=placements,
        status=status,
    )
    db.add(reservation)
    db.flush()
    return reservation


def _subnet(db: Session, cidr: str = "10.20.0.0/24") -> None:
    db.add(
        SubnetConfig(
            id=1,
            cidr=cidr,
            gateway="10.20.0.1",
            bridge_name="vmbr1",
            gateway_vm_ip="10.20.0.2",
        )
    )
    db.flush()


def ip_keys(db: Session) -> set[str]:
    return {
        str(key)
        for key in db.exec(select(IpAllocation.reservation_key)).all()
        if key is not None
    }


@pytest.fixture()
def world(db: Session) -> SimpleNamespace:
    """一個可以上課的班級：U1、U2 原本就在預留裡，U3 是要補加的學生。"""
    item = _class(db)
    node = _node(db, item)
    _enroll(db, item, U1)
    _enroll(db, item, U2)
    row_u3 = _enroll(db, item, U3)
    reservation = _reservation(
        db, item, placements={str(node.id): {str(U1): "pve1", str(U2): "pve1"}}
    )
    _subnet(db)
    db.commit()
    return SimpleNamespace(item=item, node=node, row_u3=row_u3, reservation=reservation)


def _stub_evaluation(
    monkeypatch: pytest.MonkeyPatch,
    result: tuple[dict, dict, list[str]],
) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(_session: Session, **kwargs: Any) -> tuple[dict, dict, list[str]]:
        seen.update(kwargs)
        return result

    monkeypatch.setattr(class_capacity_service, "_evaluate_cluster_capacity", fake)
    monkeypatch.setattr(
        class_capacity_service, "get_connection_id_for_node", lambda _name: 7
    )
    return seen


# ---------------------------------------------------------------------------
# extend_for_late_join
# ---------------------------------------------------------------------------


def test_extend_merges_new_students_into_the_reservation(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    seen = _stub_evaluation(
        monkeypatch,
        (
            {
                "pve1": {
                    "cpu_cores": 2,
                    "memory_bytes": 2048 * MIB,
                    "disk_bytes": 20 * GIB,
                    "machines": 1,
                    # 預覽才用的可用量，不存進預留
                    "available_cpu_cores": 30.0,
                }
            },
            {node.id: {U3: "pve1"}},
            [],
        ),
    )

    class_capacity_service.extend_for_late_join(
        db, item=item, nodes=[node], students=[world.row_u3]
    )
    db.flush()
    db.refresh(reservation)

    assert (
        reservation.student_count,
        reservation.machine_count,
        reservation.cpu_cores,
    ) == (3, 3, 6)
    assert (reservation.memory_mb, reservation.disk_gb, reservation.ip_count) == (
        4096 + 2048,
        40 + 20,
        3,
    )
    assert reservation.network_count == 3
    assert reservation.placement_plan == {
        "pve1": {
            "cpu_cores": 6,
            "memory_bytes": 6144 * MIB,
            "disk_bytes": 60 * GIB,
            "machines": 3,
        }
    }
    assert reservation.student_placements[str(node.id)][str(U3)] == "pve1"
    assert reservation.student_placements[str(node.id)][str(U1)] == "pve1"
    # 建機 worker 照這份落點建補加學生的機器
    assert (
        class_capacity_service.reserved_node_for_student(
            db, class_id=item.id, machine_node_id=node.id, user_id=U3
        )
        == "pve1"
    )
    assert seen["only_connections"] == {7}
    assert seen["student_ids"] == [U3]
    assert seen["nodes"] == [node]
    assert ip_keys(db) == {f"{item.id}:{node.node_key}:{U3}"}


def test_extend_merges_into_a_reservation_that_is_still_reserved(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在 ``consumed`` 出現之前就可以上課的班級，預留可能還是 ``reserved``：
    補加照樣加算計數、併入落點、保留 IP。"""
    item, node, reservation = world.item, world.node, world.reservation
    reservation.status = "reserved"
    db.add(reservation)
    db.commit()
    _stub_evaluation(
        monkeypatch,
        (
            {
                "pve1": {
                    "cpu_cores": 2,
                    "memory_bytes": 2048 * MIB,
                    "disk_bytes": 20 * GIB,
                    "machines": 1,
                }
            },
            {node.id: {U3: "pve1"}},
            [],
        ),
    )

    class_capacity_service.extend_for_late_join(
        db, item=item, nodes=[node], students=[world.row_u3]
    )
    db.flush()
    db.refresh(reservation)

    assert reservation.status == "reserved"
    assert (
        reservation.student_count,
        reservation.machine_count,
        reservation.cpu_cores,
        reservation.memory_mb,
        reservation.disk_gb,
        reservation.ip_count,
        reservation.network_count,
    ) == (3, 3, 6, 4096 + 2048, 40 + 20, 3, 3)
    assert reservation.placement_plan["pve1"]["machines"] == 3
    assert reservation.student_placements == {
        str(node.id): {str(U1): "pve1", str(U2): "pve1", str(U3): "pve1"}
    }
    assert ip_keys(db) == {f"{item.id}:{node.node_key}:{U3}"}


def test_extend_adds_nodes_the_reservation_did_not_use_yet(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    row_u4 = _enroll(db, item, U4)
    db.commit()
    _stub_evaluation(
        monkeypatch,
        (
            {
                "pve1": {
                    "cpu_cores": 2,
                    "memory_bytes": 2048 * MIB,
                    "disk_bytes": 20 * GIB,
                    "machines": 1,
                },
                "pve2": {
                    "cpu_cores": 2,
                    "memory_bytes": 2048 * MIB,
                    "disk_bytes": 20 * GIB,
                    "machines": 1,
                },
            },
            {node.id: {U3: "pve1", U4: "pve2"}},
            [],
        ),
    )

    class_capacity_service.extend_for_late_join(
        db, item=item, nodes=[node], students=[world.row_u3, row_u4]
    )
    db.flush()
    db.refresh(reservation)

    assert (reservation.student_count, reservation.machine_count) == (4, 4)
    assert reservation.placement_plan["pve1"]["machines"] == 3
    assert reservation.placement_plan["pve2"] == {
        "cpu_cores": 2,
        "memory_bytes": 2048 * MIB,
        "disk_bytes": 20 * GIB,
        "machines": 1,
    }
    assert reservation.student_placements == {
        str(node.id): {
            str(U1): "pve1",
            str(U2): "pve1",
            str(U3): "pve1",
            str(U4): "pve2",
        }
    }
    assert ip_keys(db) == {
        f"{item.id}:{node.node_key}:{U3}",
        f"{item.id}:{node.node_key}:{U4}",
    }


def test_extend_rejects_and_leaves_nothing_when_capacity_is_short(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    _stub_evaluation(monkeypatch, ({}, {}, ["pve1 CPU 不足"]))

    with pytest.raises(BadRequestError, match="CPU 不足"):
        class_capacity_service.extend_for_late_join(
            db, item=item, nodes=[node], students=[world.row_u3]
        )
    db.rollback()
    db.refresh(reservation)

    assert reservation.student_count == 2
    assert str(U3) not in reservation.student_placements[str(node.id)]
    assert ip_keys(db) == set()


def test_extend_raises_conflict_and_leaves_the_counts_when_ips_run_out(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    # /30 只有兩個可用位址，兩個都已經配出去
    db.get(SubnetConfig, 1).cidr = "10.30.0.0/30"
    db.add(IpAllocation(ip_address="10.30.0.1", purpose="subnet_gateway"))
    db.add(IpAllocation(ip_address="10.30.0.2", purpose="gateway_vm"))
    db.commit()
    _stub_evaluation(
        monkeypatch,
        (
            {
                "pve1": {
                    "cpu_cores": 2,
                    "memory_bytes": 1,
                    "disk_bytes": 1,
                    "machines": 1,
                }
            },
            {node.id: {U3: "pve1"}},
            [],
        ),
    )

    with pytest.raises(ConflictError):
        class_capacity_service.extend_for_late_join(
            db, item=item, nodes=[node], students=[world.row_u3]
        )

    assert reservation.student_count == 2
    assert str(U3) not in reservation.student_placements[str(node.id)]


def test_extend_rejects_a_reservation_without_per_student_placements(
    db: Session, world: SimpleNamespace
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    reservation.student_placements = {}
    db.add(reservation)
    db.commit()

    with pytest.raises(BadRequestError) as caught:
        class_capacity_service.extend_for_late_join(
            db, item=item, nodes=[node], students=[world.row_u3]
        )

    assert caught.value.message == t("class_capacity.late_join_cluster_unknown")
    assert ip_keys(db) == set()


@pytest.mark.parametrize("status", [None, "released"])  # None＝沒有預留列
def test_extend_rejects_when_the_class_has_no_live_reservation(
    db: Session, world: SimpleNamespace, status: str | None
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    if status is None:
        db.delete(reservation)
    else:
        reservation.status = status
        db.add(reservation)
    db.commit()

    with pytest.raises(BadRequestError) as caught:
        class_capacity_service.extend_for_late_join(
            db, item=item, nodes=[node], students=[world.row_u3]
        )

    assert caught.value.message == t("class_capacity.late_join_no_reservation")
    assert ip_keys(db) == set()


@pytest.mark.parametrize("missing", ["nodes", "students"])
def test_extend_rejects_empty_nodes_or_students(
    db: Session,
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    item, node, reservation = world.item, world.node, world.reservation
    seen = _stub_evaluation(monkeypatch, ({}, {}, []))
    nodes = [] if missing == "nodes" else [node]
    students = [] if missing == "students" else [world.row_u3]

    with pytest.raises(BadRequestError) as caught:
        class_capacity_service.extend_for_late_join(
            db, item=item, nodes=nodes, students=students
        )
    db.rollback()
    db.refresh(reservation)

    assert caught.value.message == t("class_capacity.missing_students_or_nodes")
    assert seen == {}
    assert (reservation.student_count, reservation.machine_count) == (2, 2)
    assert reservation.student_placements == {
        str(node.id): {str(U1): "pve1", str(U2): "pve1"}
    }
    assert ip_keys(db) == set()


def test_extend_reads_the_reservation_fresh_after_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """呼叫端先載入過預留時，鎖之後仍要讀資料庫裡最新的那一份。

    兩個補加同時進來：另一個交易先 commit 了它的學生（U4），這邊若沿用
    session 裡舊的那份，會把對方的計數與落點蓋掉，worker 就找不到 U4 的落點。
    兩個 session 要看到同一個記憶體資料庫，所以這個測試自己建 StaticPool 的
    engine。
    """
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        item = _class(db)
        node = _node(db, item)
        _enroll(db, item, U1)
        _enroll(db, item, U2)
        row_u3 = _enroll(db, item, U3)
        reservation = _reservation(
            db, item, placements={str(node.id): {str(U1): "pve1", str(U2): "pve1"}}
        )
        _subnet(db)
        db.commit()
        # 呼叫端已經載入過這份預留：identity map 裡是 U4 加入前的樣子
        assert reservation.student_count == 2

        with Session(engine) as other:
            theirs = other.get(ClassCapacityReservation, reservation.id)
            for key, value in {
                "student_count": 3,
                "machine_count": 3,
                "cpu_cores": 6,
                "memory_mb": 6144,
                "disk_gb": 60,
                "ip_count": 3,
                "network_count": 3,
            }.items():
                setattr(theirs, key, value)
            theirs.placement_plan = {
                "pve1": {
                    "cpu_cores": 4,
                    "memory_bytes": 4096 * MIB,
                    "disk_bytes": 40 * GIB,
                    "machines": 2,
                },
                "pve2": {
                    "cpu_cores": 2,
                    "memory_bytes": 2048 * MIB,
                    "disk_bytes": 20 * GIB,
                    "machines": 1,
                },
            }
            theirs.student_placements = {
                str(node.id): {str(U1): "pve1", str(U2): "pve1", str(U4): "pve2"}
            }
            other.add(theirs)
            other.commit()

        _stub_evaluation(
            monkeypatch,
            (
                {
                    "pve1": {
                        "cpu_cores": 2,
                        "memory_bytes": 2048 * MIB,
                        "disk_bytes": 20 * GIB,
                        "machines": 1,
                    }
                },
                {node.id: {U3: "pve1"}},
                [],
            ),
        )

        class_capacity_service.extend_for_late_join(
            db, item=item, nodes=[node], students=[row_u3]
        )
        db.flush()
        db.refresh(reservation)

        assert (reservation.student_count, reservation.cpu_cores) == (4, 8)
        assert reservation.student_placements == {
            str(node.id): {
                str(U1): "pve1",
                str(U2): "pve1",
                str(U4): "pve2",
                str(U3): "pve1",
            }
        }
        assert reservation.placement_plan["pve1"]["machines"] == 3
        assert reservation.placement_plan["pve2"]["machines"] == 1


@pytest.mark.parametrize("lang", ["zh-TW", "en", "ja"])
def test_late_join_messages_exist_in_every_language(lang: str) -> None:
    catalog = i18n._catalog(lang)
    for key in (
        "class_capacity.late_join_no_reservation",
        "class_capacity.late_join_cluster_unknown",
    ):
        assert catalog.get(key), f"{lang} is missing {key}"


# ---------------------------------------------------------------------------
# _evaluate_cluster_capacity(only_connections=...)
# ---------------------------------------------------------------------------


def test_only_connections_limits_the_candidate_clusters(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = world.node
    monkeypatch.setattr(
        class_capacity_service,
        "class_eligibility",
        lambda _s, *, nodes: ({node.id: {"pve1"}}, {1, 2}, []),
    )

    plan, placements, issues = class_capacity_service._evaluate_cluster_capacity(
        db, nodes=[node], student_ids=[U3], only_connections={3}
    )

    assert (plan, placements) == ({}, {})
    assert issues == [t("class_capacity.no_node_in_cluster", name=node.name)]


def _capacity(name: str, *, cores: float) -> NodeCapacity:
    return NodeCapacity(
        node=name,
        status="online",
        total_cpu_cores=cores,
        allocatable_cpu_cores=cores,
        total_memory_bytes=64 * GIB,
        allocatable_memory_bytes=64 * GIB,
        total_disk_bytes=1024 * GIB,
        allocatable_disk_bytes=1024 * GIB,
    )


def test_only_connections_keeps_late_joiners_in_the_class_cluster(
    db: Session, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """另一個叢集比較空，補加的學生仍只能落在班級原本的叢集。"""
    node = world.node
    cluster_of = {"a1": 1, "b1": 2}
    monkeypatch.setattr(
        class_capacity_service,
        "class_eligibility",
        lambda _s, *, nodes: ({node.id: {"a1", "b1"}}, {1, 2}, []),
    )
    monkeypatch.setattr(
        class_capacity_service, "get_connection_id_for_node", cluster_of.get
    )
    monkeypatch.setattr(
        class_capacity_service.placement_support, "load_cluster_state", lambda: ([], [])
    )
    monkeypatch.setattr(
        class_capacity_service.placement_support,
        "build_live_node_capacities",
        lambda **_kw: [_capacity("a1", cores=64), _capacity("b1", cores=8)],
    )
    monkeypatch.setattr(
        class_capacity_service.placement_service,
        "get_overcommit_ratios",
        lambda _s: (1.0, 1.0),
    )

    unrestricted = class_capacity_service._evaluate_cluster_capacity(
        db, nodes=[node], student_ids=[U3]
    )
    restricted = class_capacity_service._evaluate_cluster_capacity(
        db, nodes=[node], student_ids=[U3], only_connections={2}
    )

    assert unrestricted[1] == {node.id: {U3: "a1"}}
    assert restricted[1] == {node.id: {U3: "b1"}}
    assert restricted[2] == []


# ---------------------------------------------------------------------------
# pending_capacity.class_reservation_machines
# ---------------------------------------------------------------------------


def _job(
    db: Session,
    item: TeachingClass,
    *,
    users: list[uuid.UUID],
    late_join_node_id: uuid.UUID | None = None,
) -> BatchProvisionJob:
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        initiated_by=OWNER,
        resource_type="lxc",
        hostname_prefix="cls-1",
        template_params={"cores": 2, "memory": 2048},
        status=BatchProvisionJobStatus.completed,
        total=len(users),
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
        late_join_node_id=late_join_node_id,
    )
    db.add(job)
    db.flush()
    for index, user_id in enumerate(users, start=1):
        db.add(BatchProvisionTask(job_id=job.id, user_id=user_id, member_index=index))
    db.flush()
    return job


def _record_machine(
    db: Session,
    item: TeachingClass,
    node: TeachingClassMachineNode,
    job: BatchProvisionJob,
    user_id: uuid.UUID,
    *,
    vmid: int | None,
) -> None:
    """worker 收尾時的寫法：task 記下 vmid，學生對應列指向這個 task。"""
    task = db.exec(
        select(BatchProvisionTask).where(
            BatchProvisionTask.job_id == job.id, BatchProvisionTask.user_id == user_id
        )
    ).one()
    task.vmid = vmid
    db.add(task)
    enrollment = db.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == item.id,
            TeachingClassStudent.user_id == user_id,
        )
    ).one()
    upsert_student_machine_mapping(
        db, enrollment_id=enrollment.id, node_id=node.id, task_id=task.id
    )
    db.flush()


@pytest.fixture()
def ledger(db: Session) -> SimpleNamespace:
    """U1、U2 是原本的學生（U1 的機器被刪過、U2 的還在），U3 是補加、還沒建好。"""
    item = _class(db)
    node = _node(db, item)
    for user_id in (U1, U2, U3):
        _enroll(db, item, user_id)
    main_job = _job(db, item, users=[U1, U2])
    node.batch_job_id = main_job.id
    db.add(node)
    late_job = _job(db, item, users=[U3], late_join_node_id=node.id)
    _record_machine(db, item, node, main_job, U1, vmid=None)
    _record_machine(db, item, node, main_job, U2, vmid=102)
    reservation = _reservation(
        db,
        item,
        placements={str(node.id): {str(U1): "pve1", str(U2): "pve1", str(U3): "pve1"}},
    )
    db.commit()
    return SimpleNamespace(
        item=item, node=node, late_job=late_job, reservation=reservation
    )


def test_pending_ledger_counts_unbuilt_late_joiner_machines_of_consumed_reservations(
    db: Session, ledger: SimpleNamespace
) -> None:
    machines = pending_capacity.class_reservation_machines(db)

    assert [(m.node, m.cpu_cores, m.disk_gb) for m in machines] == [("pve1", 2.0, 20)]
    assert machines[0].memory_bytes == 2048 * MIB


def test_pending_ledger_drops_a_late_joiner_machine_once_built(
    db: Session, ledger: SimpleNamespace
) -> None:
    _record_machine(db, ledger.item, ledger.node, ledger.late_job, U3, vmid=301)
    db.commit()

    assert pending_capacity.class_reservation_machines(db) == []


def test_pending_ledger_ignores_consumed_reservations_without_late_joiners(
    db: Session, ledger: SimpleNamespace
) -> None:
    db.delete(ledger.late_job)
    db.commit()

    assert pending_capacity.class_reservation_machines(db) == []


def test_pending_ledger_filters_apply_to_late_joiners_too(
    db: Session, ledger: SimpleNamespace
) -> None:
    # 班級沒有時段：結束日（12/31）過完就到期
    after_the_class = datetime(2027, 1, 2, tzinfo=UTC)

    assert (
        pending_capacity.class_reservation_machines(db, exclude_class_id=ledger.item.id)
        == []
    )
    assert (
        pending_capacity.class_reservation_machines(db, active_at=after_the_class) == []
    )
    assert (
        len(
            pending_capacity.class_reservation_machines(
                db, active_at=datetime(2026, 10, 1, tzinfo=UTC)
            )
        )
        == 1
    )


def test_pending_ledger_still_counts_everyone_for_reserved_reservations(
    db: Session, ledger: SimpleNamespace
) -> None:
    ledger.reservation.status = "reserved"
    db.add(ledger.reservation)
    db.commit()

    # U1（機器被刪過）與 U3（還沒建）都還沒有機器；U2 的已經建好
    assert len(pending_capacity.class_reservation_machines(db)) == 2
