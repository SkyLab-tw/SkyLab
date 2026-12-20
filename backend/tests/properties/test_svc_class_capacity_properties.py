"""班級容量（class_capacity_service）的純計算不變量：資源總量、叢集挑選、學生分散、預留落點。

節點屬於哪個 PVE 連線原本要查連線設定；這裡用一張固定的對照表替換
``get_connection_id_for_node``，其餘輸入一律是 ``SimpleNamespace``。
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from types import SimpleNamespace
from unittest import mock

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from app.models import INSTRUCTOR_ENROLLMENT_STATUS
from app.services.teaching import class_capacity_service as cc

GIB = 1024**3
MIB = 1024**2
# 節點 → 所屬連線（叢集）；None 是沒有登記連線的節點
CONNECTIONS: dict[str, int | None] = {
    "a1": 1, "a2": 1, "a3": 1, "b1": 2, "b2": 2, "c1": None,
}  # fmt: skip
ALL_NODES = tuple(CONNECTIONS)


def _connection_of(name: str) -> int | None:
    return CONNECTIONS.get(name)


def _patched():
    return mock.patch.object(cc, "get_connection_id_for_node", side_effect=_connection_of)


uuids = st.uuids()


@st.composite
def machine_nodes(draw: st.DrawFn, *, min_size: int = 1, max_size: int = 3):
    ids = draw(st.lists(uuids, min_size=min_size, max_size=max_size, unique=True))
    return [
        SimpleNamespace(
            id=machine_id,
            name=f"m{index}",
            cpu=draw(st.integers(min_value=1, max_value=8)),
            memory_mb=draw(st.sampled_from([512, 1024, 2048, 4096])),
            disk_gb=draw(st.integers(min_value=1, max_value=60)),
            network=draw(st.sampled_from([None, "", "lab-net", "a / b", "a, b, c", " , "])),
        )
        for index, machine_id in enumerate(ids)
    ]


@st.composite
def capacities(draw: st.DrawFn):
    return {
        name: SimpleNamespace(
            status=draw(st.sampled_from(["online", "online", "online", "offline"])),
            allocatable_cpu_cores=float(draw(st.integers(min_value=0, max_value=128))),
            allocatable_memory_bytes=draw(st.integers(min_value=0, max_value=512)) * GIB,
            allocatable_disk_bytes=draw(st.integers(min_value=0, max_value=4096)) * GIB,
        )
        for name in draw(st.sets(st.sampled_from(ALL_NODES), min_size=1))
    }


def _eligibility(draw: st.DrawFn, nodes) -> dict[uuid.UUID, set[str]]:
    return {node.id: draw(st.sets(st.sampled_from(ALL_NODES))) for node in nodes}


def _students(draw: st.DrawFn, *, min_size: int = 0, max_size: int = 12) -> list[uuid.UUID]:
    return draw(st.lists(uuids, min_size=min_size, max_size=max_size, unique=True))


# ── 數字格式與舊資料 ──────────────────────────────────────────────────────


@given(
    a=st.integers(min_value=0, max_value=2**45),
    b=st.integers(min_value=0, max_value=2**45),
)
def test_gib_display_keeps_one_decimal_and_order(a: int, b: int) -> None:
    """GB 顯示到小數一位、與真值差不到 0.05 GB；差距 0.11 GB 以上的兩個值一定顯示不同、大小順序不變。

    Regression: 560dd7e3 原本整數除法，需要 7.5、可用 7.9 都顯示成「7」。
    """
    text = cc._gib(a)
    integer, _, decimals = text.partition(".")
    assert integer.isdigit() and len(decimals) == 1
    assert abs(float(text) - a / GIB) <= 0.05 + 1e-9
    if a <= b:
        assert float(cc._gib(a)) <= float(cc._gib(b))
    if abs(a - b) >= 0.11 * GIB:
        assert cc._gib(a) != cc._gib(b)


json_values = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=5), inner, max_size=3)
    ),
    max_leaves=10,
)


@given(value=st.one_of(json_values, st.text(max_size=30), st.binary(max_size=10), st.integers()))
def test_json_dict_is_total_and_round_trips(value: object) -> None:
    """預留的 JSON 欄位一律讀成 dict：dict 原樣回、JSON 字串的物件讀回同一份、其他一律是空 dict，不拋例外。"""
    result = cc._json_dict(value)
    assert isinstance(result, dict)
    if isinstance(value, dict):
        assert result is value
        assert cc._json_dict(json.dumps(value)) == value
    elif isinstance(value, str):
        try:
            parsed = json.loads(value or "{}")
        except ValueError:
            parsed = None
        assert result == (parsed if isinstance(parsed, dict) else {})


@given(class_id=uuids, node_key=st.text(min_size=1, max_size=20), user_id=uuids)
def test_ip_reservation_key_extends_the_worker_prefix_and_is_unambiguous(
    class_id: uuid.UUID, node_key: str, user_id: uuid.UUID
) -> None:
    """IP 預留鍵是建機 worker 的前綴「班級:節點」接上「:學生」，而且拆得回原本的三段（不同組合不會撞鍵）。"""
    key = cc.class_ip_reservation_key(class_id, node_key, user_id)
    prefix = f"{class_id}:{node_key}"
    assert key == f"{prefix}:{user_id}"
    assert uuid.UUID(key[:36]) == class_id
    assert uuid.UUID(key[-36:]) == user_id
    assert key[37:-37] == node_key


# ── 名單與總量 ────────────────────────────────────────────────────────────

roster_statuses = st.sampled_from([INSTRUCTOR_ENROLLMENT_STATUS, "enrolled", "invited", "dropped"])


@given(
    statuses=st.lists(roster_statuses, max_size=10),
    instructor_rows=st.integers(min_value=0, max_value=3),
)
def test_instructor_rows_alone_do_not_make_a_roster(statuses: list[str], instructor_rows: int) -> None:
    """只有老師那一列（status=instructor）的名單不算有學生；有任何一列不是老師就算，跟順序無關。

    Regression: 7531472d 建立班級時預設就有老師那一列，「成員列不是空的」被當成名單完成。
    """
    rows = [SimpleNamespace(status=s) for s in statuses]
    rows += [SimpleNamespace(status=INSTRUCTOR_ENROLLMENT_STATUS)] * instructor_rows
    expected = any(s != INSTRUCTOR_ENROLLMENT_STATUS for s in statuses)
    assert cc.has_enrolled_student(rows) is expected
    assert cc.has_enrolled_student(list(reversed(rows))) is expected


@given(nodes=machine_nodes(min_size=0), count=st.integers(min_value=0, max_value=30), k=st.integers(1, 5))
def test_class_totals_scale_with_every_roster_row(nodes, count: int, k: int) -> None:
    """班級總量照全部成員列（含老師那一套）線性放大：每一列一套機器、一台一個 IP，至少一個網段。"""
    rows = [SimpleNamespace(status="enrolled") for _ in range(count)]
    totals = cc.calculate(nodes=nodes, students=rows)
    assert totals["student_count"] == count
    assert totals["machines_per_student"] == len(nodes)
    assert totals["machine_count"] == totals["ip_count"] == count * len(nodes)
    assert totals["cpu_cores"] == count * sum(node.cpu for node in nodes)
    assert totals["network_count"] >= count
    bigger = cc.calculate(nodes=nodes, students=rows * k)
    for key in cc._RESERVATION_COUNT_KEYS:
        assert bigger[key] == k * totals[key]
    # 老師那一列一樣要建一套
    with_instructor = cc.calculate(
        nodes=nodes, students=[*rows, SimpleNamespace(status=INSTRUCTOR_ENROLLMENT_STATUS)]
    )
    assert with_instructor["student_count"] == count + 1


# ── 叢集挑選 ──────────────────────────────────────────────────────────────


@given(data=st.data())
def test_cluster_headroom_ignores_disk_offline_and_other_clusters(data: st.DataObject) -> None:
    """叢集的可用量只加這堂課用得到、在這個叢集、online 的節點的 CPU 與 RAM；節點層的磁碟不算。

    Regression: 560dd7e3 原本拿節點系統碟（/nodes 的 disk）比磁碟，跟 local-lvm／Ceph 無關。
    """
    nodes = data.draw(machine_nodes())
    eligibility = _eligibility(data.draw, nodes)
    caps = data.draw(capacities())
    connection_id = data.draw(st.sampled_from([1, 2, None]))
    with _patched():
        room = cc._cluster_headroom(
            connection_id=connection_id, eligibility=eligibility, capacities=caps
        )
        no_disk = {
            name: SimpleNamespace(**{**vars(cap), "allocatable_disk_bytes": 0})
            for name, cap in caps.items()
        }
        assert cc._cluster_headroom(
            connection_id=connection_id, eligibility=eligibility, capacities=no_disk
        ) == room
    assert set(room) == {"cpu", "mem"}
    used = {
        name for names in eligibility.values() for name in names
        if CONNECTIONS[name] == connection_id and name in caps and caps[name].status == "online"
    }
    assert room["cpu"] == sum(caps[name].allocatable_cpu_cores for name in used)
    assert room["mem"] == sum(caps[name].allocatable_memory_bytes for name in used)


def _capacity_in_students(nodes, eligibility, caps, cid) -> float:
    cpu, mem, _disk = cc._student_footprint(nodes)
    with _patched():
        room = cc._cluster_headroom(connection_id=cid, eligibility=eligibility, capacities=caps)
    return min(room["cpu"] / cpu, room["mem"] / mem)


@given(data=st.data())
def test_chosen_cluster_hosts_every_machine_and_is_the_roomiest(data: st.DataObject) -> None:
    """整堂課挑的叢集：每種機器在那裡都有可建節點；沒有這種叢集時回 None；挑中的是可用叢集裡容量（以學生數計）最大的。"""
    nodes = data.draw(machine_nodes())
    eligibility = _eligibility(data.draw, nodes)
    caps = data.draw(capacities())
    clusters = data.draw(st.sets(st.sampled_from([1, 2, None]), min_size=1))
    student_count = data.draw(st.integers(min_value=1, max_value=60))
    with _patched():
        chosen = cc.choose_class_cluster(
            nodes=nodes, student_count=student_count, clusters=clusters,
            eligibility=eligibility, capacities=caps,
        )
        usable = [
            cid for cid in clusters
            if cc.targets_in_cluster(nodes=nodes, eligibility=eligibility, connection_id=cid)
        ]
    if not usable:
        assert chosen is None
        return
    assert chosen in usable
    for machine in nodes:
        assert any(CONNECTIONS[name] == chosen for name in eligibility[machine.id])
    best = max(_capacity_in_students(nodes, eligibility, caps, cid) for cid in usable)
    assert _capacity_in_students(nodes, eligibility, caps, chosen) == best


@given(data=st.data())
def test_targets_stay_in_the_cluster_and_prefer_the_default_node(data: st.DataObject) -> None:
    """叢集內的建機節點：每台都在可建節點裡、都屬於這個叢集；偏好節點可用時就用它；有一台落不了就整份回空。"""
    nodes = data.draw(machine_nodes())
    eligibility = _eligibility(data.draw, nodes)
    connection_id = data.draw(st.sampled_from([1, 2, None]))
    preferred = data.draw(st.one_of(st.none(), st.sampled_from(ALL_NODES)))
    with _patched():
        targets = cc.targets_in_cluster(
            nodes=nodes, eligibility=eligibility, connection_id=connection_id, preferred=preferred
        )
    in_cluster = {
        node.id: {name for name in eligibility[node.id] if CONNECTIONS[name] == connection_id}
        for node in nodes
    }
    if any(not names for names in in_cluster.values()):
        assert targets == {}
        return
    assert set(targets) == {node.id for node in nodes}
    for node in nodes:
        assert targets[node.id] in in_cluster[node.id]
        if preferred in in_cluster[node.id]:
            assert targets[node.id] == preferred
        else:
            assert targets[node.id] == min(in_cluster[node.id])


# ── 學生分散到節點 ────────────────────────────────────────────────────────


@given(data=st.data())
def test_every_student_gets_an_online_eligible_node_in_the_cluster(data: st.DataObject) -> None:
    """每位學生的每種機器都分到一個節點：在可建節點裡、在選定的叢集、online；有一種機器沒有候選就整份回空。"""
    nodes = data.draw(machine_nodes())
    eligibility = _eligibility(data.draw, nodes)
    caps = data.draw(capacities())
    students = _students(data.draw)
    connection_id = data.draw(st.sampled_from([1, 2, None]))
    with _patched():
        placements = cc.allocate_class_placements(
            nodes=nodes, student_ids=students, connection_id=connection_id,
            eligibility=eligibility, capacities=caps,
        )
    candidates = {
        node.id: {
            name for name in eligibility[node.id]
            if CONNECTIONS[name] == connection_id and name in caps and caps[name].status == "online"
        }
        for node in nodes
    }
    if any(not names for names in candidates.values()):
        assert placements == {}
        return
    assert set(placements) == {node.id for node in nodes}
    for node in nodes:
        assert set(placements[node.id]) == set(students)
        assert set(placements[node.id].values()) <= candidates[node.id]


@given(
    node_count=st.integers(min_value=1, max_value=3),
    student_count=st.integers(min_value=0, max_value=40),
    cpu=st.integers(min_value=1, max_value=8),
)
def test_identical_servers_receive_an_even_share(node_count: int, student_count: int, cpu: int) -> None:
    """同一叢集裡規格相同的節點，同型機器平均攤開：各節點台數最多差 1。"""
    names = ["a1", "a2", "a3"][:node_count]
    machine = SimpleNamespace(id=uuid.uuid4(), cpu=cpu, memory_mb=1024, disk_gb=10)
    caps = {
        name: SimpleNamespace(status="online", allocatable_cpu_cores=64.0,
                              allocatable_memory_bytes=128 * GIB)
        for name in names
    }
    students = [uuid.uuid4() for _ in range(student_count)]
    with _patched():
        placements = cc.allocate_class_placements(
            nodes=[machine], student_ids=students, connection_id=1,
            eligibility={machine.id: set(names)}, capacities=caps,
        )
    counts = Counter(placements[machine.id].values())
    spread = [counts.get(name, 0) for name in names]
    assert max(spread) - min(spread) <= 1


# 大部分隨機組合排不出任何配置（assume 會丟掉），不算測試寫壞
@settings(suppress_health_check=[HealthCheck.filter_too_much])
@given(data=st.data())
def test_storage_fit_wins_over_idleness(data: st.DataObject) -> None:
    """有給儲存區試放時：候選裡只要有放得下的節點，就一定選放得下的；全都放不下才照 CPU／RAM 選最閒的。

    Regression: 2d031fcd 原本只看 CPU／RAM，最閒的節點一定被選中；那台的儲存區
    放不下（例如共享儲存滿了）就直接擋下整組，明明範本節點的本機儲存放得下。
    """
    nodes = data.draw(machine_nodes())
    eligibility = _eligibility(data.draw, nodes)
    caps = data.draw(capacities())
    students = _students(data.draw, min_size=1)
    good = data.draw(st.sets(st.sampled_from(ALL_NODES)))
    with _patched():
        placements = cc.allocate_class_placements(
            nodes=nodes, student_ids=students, connection_id=1,
            eligibility=eligibility, capacities=caps,
            fits_storage=lambda name, _machine: name in good,
        )
        plain = cc.allocate_class_placements(
            nodes=nodes, student_ids=students, connection_id=1,
            eligibility=eligibility, capacities=caps,
        )
    assume(placements)
    for node in nodes:
        candidates = {
            name for name in eligibility[node.id]
            if CONNECTIONS[name] == 1 and name in caps and caps[name].status == "online"
        }
        if candidates & good:
            assert set(placements[node.id].values()) <= good
    if not good:
        # 全部放不下：和沒給試放器的結果一樣（照 CPU／RAM 選）
        assert placements == plain


@given(
    slots=st.dictionaries(st.sampled_from(["a1", "a2", "a3"]), st.integers(0, 5), min_size=1),
    student_count=st.integers(min_value=1, max_value=20),
)
def test_storage_slots_are_never_wasted(slots: dict[str, int], student_count: int) -> None:
    """儲存區試放會扣空間：只要還有節點放得下就一定用上，放得下的台數 = min(學生數, 全部空位)。"""
    names = sorted(slots)
    machine = SimpleNamespace(id=uuid.uuid4(), cpu=1, memory_mb=512, disk_gb=10)
    caps = {
        name: SimpleNamespace(status="online", allocatable_cpu_cores=64.0,
                              allocatable_memory_bytes=128 * GIB)
        for name in names
    }
    left = dict(slots)
    accepted: list[str] = []

    def place(name: str, _machine) -> bool:
        if left[name] > 0:
            left[name] -= 1
            accepted.append(name)
            return True
        return False

    with _patched():
        cc.allocate_class_placements(
            nodes=[machine], student_ids=[uuid.uuid4() for _ in range(student_count)],
            connection_id=1, eligibility={machine.id: set(names)}, capacities=caps,
            fits_storage=place,
        )
    assert len(accepted) == min(student_count, sum(slots.values()))


# ── 預留裡的落點 ──────────────────────────────────────────────────────────


@given(
    placements=st.dictionaries(
        st.uuids().map(str), st.sampled_from(["a1", "a2", "b1", "", None]), max_size=8
    ),
    user_id=st.one_of(st.none(), st.uuids()),
    data=st.data(),
)
def test_late_joiner_follows_the_classmates_majority_node(placements, user_id, data) -> None:
    """有自己的落點就用自己的；沒有時跟著同一台機器最多同學的節點（同票取名稱小的）；全都沒有回 None。

    ``reserved_node_for_student`` 則不退回同學的節點，查不到就是 None。

    Regression: 1f18142e 預留之後才加入的學生會退回 ``resolve_class_targets``，
    它不知道預留選了哪個叢集，可能把學生建到別的叢集，和同學、拓樸都不通。
    """
    if user_id is not None and data.draw(st.booleans()):
        placements = {**placements, str(user_id): data.draw(st.sampled_from(["a3", "b2"]))}
    class_id, machine_id = uuid.uuid4(), uuid.uuid4()
    with mock.patch.object(cc, "_student_placements_for_machine", return_value=placements):
        chosen = cc._reserved_placement(
            None, class_id=class_id, machine_node_id=machine_id, user_id=user_id  # type: ignore[arg-type]
        )
        own_only = (
            cc.reserved_node_for_student(
                None, class_id=class_id, machine_node_id=machine_id, user_id=user_id  # type: ignore[arg-type]
            )
            if user_id is not None
            else None
        )
    if user_id is None:
        assert chosen is None
        return
    own = placements.get(str(user_id))
    if own:
        assert chosen == own == own_only
        return
    assert own_only is None
    votes = Counter(name for name in placements.values() if name)
    if not votes:
        assert chosen is None
    else:
        top = max(votes.values())
        assert chosen == min(name for name, count in votes.items() if count == top)
