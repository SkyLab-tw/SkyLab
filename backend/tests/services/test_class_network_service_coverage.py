"""Coverage tests for app.services.teaching.class_network_service."""

import uuid
from datetime import date, time

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import (
    CourseEnvironmentEdge,
    CourseEnvironmentVersion,
    IpAllocation,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    User,
)
from app.models.base import get_datetime_utc
from app.services.teaching import class_network_service as svc
from tests.utils.class_machines import add_student_machine

PREFIX = svc.COMMENT_PREFIX


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def test_sync_scope_rules_reports_delete_and_create_failures(monkeypatch):
    monkeypatch.setattr(
        svc.proxmox_service,
        "find_resource",
        lambda vmid, **_kw: {"node": "pve1", "type": "lxc"},
    )
    monkeypatch.setattr(
        svc.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda _n, _v, _t: [
            {"comment": f"{PREFIX}old", "pos": 3},
            {"comment": f"{PREFIX}nopos"},
            {"comment": "gateway"},
            {"pos": 1},
            {"comment": f"{PREFIX}keep", "pos": 0, "enable": 1},
        ],
    )

    def fail_delete(_n, _v, _t, pos):
        raise RuntimeError("delete failed")

    def fail_create(_n, _v, _t, rule):
        raise RuntimeError("create failed")

    monkeypatch.setattr(svc.firewall_service, "delete_rule_by_pos", fail_delete)
    monkeypatch.setattr(svc.firewall_service, "create_rule", fail_create)
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={101},
        planned=[
            svc.PlannedRule(vmid=101, comment=f"{PREFIX}keep", rule={}),
            svc.PlannedRule(vmid=101, comment=f"{PREFIX}new", rule={"type": "in"}),
        ],
    )
    assert errors == [
        "101: stale firewall rule cleanup failed",
        "101: firewall configuration failed",
    ]


def test_apply_topology_for_unknown_class(session, monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(
        svc, "sync_scope_rules", lambda **kw: seen.append(kw) or ["sync"]
    )
    assert svc.apply_class_topology(session, class_id=uuid.uuid4()) == ["sync"]
    assert seen[0]["scope_vmids"] == set()
    assert seen[0]["planned"] == []


def _ip(session, vmid, address):
    session.add(IpAllocation(ip_address=address, purpose="vm", vmid=vmid))


def test_apply_topology_plans_rules_per_student(session, monkeypatch):
    version = CourseEnvironmentVersion(
        environment_id=uuid.uuid4(),
        version=1,
        peer_policy="explicit",
        created_at=get_datetime_utc(),
    )
    session.add(version)
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Net",
        code="NETWORKING-101",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9, 0),
        end_time=time(12, 0),
        course_version_id=version.id,
    )
    session.add(item)
    nodes = {}
    for order, key in enumerate(["web", "db"]):
        node = TeachingClassMachineNode(
            class_id=item.id,
            node_key=key,
            source_type="custom",
            name=key,
            role="server",
            resource_type="lxc",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
            sort_order=order,
        )
        session.add(node)
        nodes[key] = node
    session.add(
        CourseEnvironmentEdge(
            version_id=version.id,
            source_node_key="web",
            target_node_key="db",
            direction="one_way",
            protocol="tcp",
            port=5432,
        )
    )
    student = User(email="student@example.com", hashed_password="x")
    session.add(student)
    session.flush()

    with_user = TeachingClassStudent(class_id=item.id, user_id=student.id)
    without_user = TeachingClassStudent(class_id=item.id, user_id=uuid.uuid4())
    session.add(with_user)
    session.add(without_user)
    session.flush()
    add_student_machine(session, enrollment=with_user, node=nodes["web"], vmid=101)
    add_student_machine(session, enrollment=with_user, node=nodes["db"], vmid=102)
    add_student_machine(session, enrollment=without_user, node=nodes["web"], vmid=201)
    add_student_machine(session, enrollment=without_user, node=nodes["db"], vmid=202)
    _ip(session, 101, "10.0.0.11")
    _ip(session, 102, "10.0.0.12")
    _ip(session, 201, "10.0.0.21")
    session.commit()

    monkeypatch.setattr(svc.proxmox_service, "find_resource", lambda vmid: {})
    published: list[dict] = []
    monkeypatch.setattr(
        svc.course_publication_service,
        "apply_for_machines",
        lambda _s, **kw: published.append(kw) or ["publication failed"],
    )
    synced: list[dict] = []
    monkeypatch.setattr(svc, "sync_scope_rules", lambda **kw: synced.append(kw) or [])

    errors = svc.apply_class_topology(session, class_id=item.id)

    assert errors == [
        "publication failed",
        "201 → 202: firewall configuration failed",
    ]
    assert len(published) == 1
    assert published[0]["owner"].id == student.id
    assert published[0]["vmid_by_key"] == {"web": 101, "db": 102}
    assert "scope" not in published[0]
    assert synced[0]["scope_vmids"] == {101, 102, 201, 202}
    # 201 → 202 規劃失敗：同步時這兩台既有的規則不可被當孤兒刪掉
    assert synced[0]["delete_protected_vmids"] == {201, 202}
    planned = synced[0]["planned"]
    assert [(rule.vmid, rule.rule["type"]) for rule in planned] == [
        (101, "out"),
        (102, "in"),
    ]
    assert planned[0].rule["dport"] == "5432"


def _install_firewall(monkeypatch, existing_by_vmid):
    created: list[dict] = []
    deleted: list[tuple[int, int]] = []
    monkeypatch.setattr(
        svc.proxmox_service,
        "find_resource",
        lambda vmid, **_kw: {"node": "pve1", "type": "qemu", "vmid": vmid},
    )
    monkeypatch.setattr(
        svc.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda _node, vmid, _type: existing_by_vmid.get(vmid, []),
    )
    monkeypatch.setattr(
        svc.firewall_service,
        "create_rule",
        lambda _node, vmid, _type, rule: created.append({"vmid": vmid, **rule}),
    )
    monkeypatch.setattr(
        svc.firewall_service,
        "delete_rule_by_pos",
        lambda _node, vmid, _type, pos: deleted.append((vmid, pos)),
    )
    return created, deleted


def test_sync_scope_rules_replaces_rules_with_stale_ips(monkeypatch):
    """comment 相同但 IP 已換：舊白名單要刪掉再建，不可當成已存在。

    201 保留舊號、目標 IP 從 .50 換成 .51；102 的入站規則來源 IP 也換了。
    只比 comment 會放行舊 IP（別台機器），同時新機器被入站 DROP 擋住。
    """
    comment = f"{PREFIX}abc12345:201>202:any"
    created, deleted = _install_firewall(
        monkeypatch,
        {
            201: [
                {
                    "pos": 0,
                    "comment": comment,
                    "type": "out",
                    "action": "ACCEPT",
                    "dest": "10.0.0.50",
                    "enable": 1,
                }
            ],
            202: [
                {
                    "pos": 1,
                    "comment": comment,
                    "type": "in",
                    "action": "ACCEPT",
                    "source": "10.0.0.49",
                    "enable": 1,
                }
            ],
        },
    )
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={201, 202},
        planned=[
            svc.PlannedRule(
                vmid=201,
                comment=comment,
                rule={
                    "type": "out",
                    "action": "ACCEPT",
                    "pos": 0,
                    "dest": "10.0.0.51",
                },
            ),
            svc.PlannedRule(
                vmid=202,
                comment=comment,
                rule={"type": "in", "action": "ACCEPT", "source": "10.0.0.20"},
            ),
        ],
    )
    assert errors == []
    assert deleted == [(201, 0), (202, 1)]
    assert [(c["vmid"], c.get("dest"), c.get("source")) for c in created] == [
        (201, "10.0.0.51", None),
        (202, None, "10.0.0.20"),
    ]


def test_sync_scope_rules_keeps_rule_with_matching_content(monkeypatch):
    """內容完全一致的規則不刪不建（重同步要穩定）。"""
    comment = f"{PREFIX}abc12345:101>102:tcp/5432"
    created, deleted = _install_firewall(
        monkeypatch,
        {
            101: [
                {
                    "pos": 2,
                    "comment": comment,
                    "type": "out",
                    "action": "ACCEPT",
                    "dest": "10.0.0.12",
                    "proto": "tcp",
                    "dport": "5432",
                    "enable": 1,
                }
            ]
        },
    )
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={101},
        planned=[
            svc.PlannedRule(
                vmid=101,
                comment=comment,
                rule={
                    "type": "out",
                    "action": "ACCEPT",
                    "pos": 0,
                    "dest": "10.0.0.12",
                    "proto": "tcp",
                    "dport": "5432",
                },
            )
        ],
    )
    assert errors == []
    assert created == []
    assert deleted == []


@pytest.mark.parametrize("missing", ["dest", "proto", "dport", "enable"])
def test_sync_scope_rules_replaces_rule_missing_a_desired_field(monkeypatch, missing):
    """期望有的欄位既有規則缺席就不可當成已存在。

    PVE 上缺 dest 代表放行到任何目的地、缺 proto 或 dport 代表全部協定
    與埠，比預期的還寬；留著它等於開了不該開的連通。
    """
    comment = f"{PREFIX}abc12345:101>102:tcp/5432"
    complete = {
        "pos": 2,
        "comment": comment,
        "type": "out",
        "action": "ACCEPT",
        "dest": "10.0.0.12",
        "proto": "tcp",
        "dport": "5432",
        "enable": 1,
    }
    existing = {key: value for key, value in complete.items() if key != missing}
    created, deleted = _install_firewall(monkeypatch, {101: [existing]})
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={101},
        planned=[
            svc.PlannedRule(
                vmid=101,
                comment=comment,
                rule={
                    "type": "out",
                    "action": "ACCEPT",
                    "pos": 0,
                    "dest": "10.0.0.12",
                    "proto": "tcp",
                    "dport": "5432",
                },
            )
        ],
    )
    assert errors == []
    assert deleted == [(101, 2)]
    assert [
        (c["vmid"], c.get("dest"), c.get("proto"), c.get("dport"), c.get("enable"))
        for c in created
    ] == [(101, "10.0.0.12", "tcp", "5432", 1)]


def test_sync_scope_rules_replaces_in_rule_missing_source(monkeypatch):
    """入站規則缺 source 在 PVE 上代表任何來源都放行，不可當成已存在。"""
    comment = f"{PREFIX}abc12345:102>101:any"
    created, deleted = _install_firewall(
        monkeypatch,
        {
            102: [
                {
                    "pos": 1,
                    "comment": comment,
                    "type": "in",
                    "action": "ACCEPT",
                    "enable": 1,
                }
            ]
        },
    )
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={102},
        planned=[
            svc.PlannedRule(
                vmid=102,
                comment=comment,
                rule={"type": "in", "action": "ACCEPT", "source": "10.0.0.20"},
            )
        ],
    )
    assert errors == []
    assert deleted == [(102, 1)]
    assert [(c["vmid"], c.get("source")) for c in created] == [(102, "10.0.0.20")]


def test_sync_scope_rules_protects_vmids_whose_planning_failed(monkeypatch):
    """規劃失敗的機器：既有規則不論在不在 planned 都不可刪。

    101 的方向沒算出來，planned 沒有它的規則；若把帶前綴的舊規則當孤兒
    刪掉，連線剛恢復時原本可用的白名單就被拆掉。102 規劃成功，孤兒仍要刪。
    """
    created, deleted = _install_firewall(
        monkeypatch,
        {
            101: [{"pos": 3, "comment": f"{PREFIX}abc12345:101>102:any"}],
            102: [{"pos": 4, "comment": f"{PREFIX}abc12345:102>101:any"}],
        },
    )
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={101, 102},
        planned=[],
        delete_protected_vmids={101},
    )
    assert errors == []
    assert deleted == [(102, 4)]
    assert created == []


def test_sync_scope_rules_protected_vmid_keeps_stale_ip_rule_for_now(monkeypatch):
    """受保護的機器內容不同的既有規則也不刪、不重複建，等下次成功再修。"""
    comment = f"{PREFIX}abc12345:101>102:any"
    created, deleted = _install_firewall(
        monkeypatch,
        {
            101: [
                {
                    "pos": 0,
                    "comment": comment,
                    "type": "out",
                    "action": "ACCEPT",
                    "dest": "10.0.0.50",
                    "enable": 1,
                }
            ]
        },
    )
    errors = svc.sync_scope_rules(
        comment_prefix=PREFIX,
        scope_vmids={101},
        planned=[
            svc.PlannedRule(
                vmid=101,
                comment=comment,
                rule={"type": "out", "action": "ACCEPT", "dest": "10.0.0.51"},
            )
        ],
        delete_protected_vmids={101},
    )
    assert errors == []
    assert deleted == []
    assert created == []
