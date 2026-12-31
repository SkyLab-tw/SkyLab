import uuid
from datetime import date, time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError
from app.models import BatchProvisionJobStatus, TeachingClassWeek
from app.schemas.course_environment import (
    EnvironmentCreate,
    EnvironmentEdgeIn,
    EnvironmentNodeIn,
)
from app.services.teaching import class_capacity_service, class_network_service
from app.services.vm import batch_provision_service


def test_submit_batch_for_class_students_uses_formal_class(monkeypatch):
    class_id = uuid.uuid4()
    student_ids = [uuid.uuid4(), uuid.uuid4()]
    created_id = uuid.uuid4()
    captured = {}

    monkeypatch.setattr(
        batch_provision_service.ip_management_service,
        "ensure_subnet_configured",
        lambda _session: None,
    )
    monkeypatch.setattr(
        batch_provision_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 10},
    )

    def create_job(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id=created_id)

    monkeypatch.setattr(batch_provision_service.bp_repo, "create_job", create_job)

    job_id = batch_provision_service.submit_batch_job_for_users(
        session=object(),
        member_user_ids=student_ids,
        teaching_class_id=class_id,
        initiated_by_id=uuid.uuid4(),
        resource_type="qemu",
        hostname_prefix="linux-class-web",
        params={"cores": 2, "memory": 4096, "disk_size": 30},
    )

    assert job_id == created_id
    assert captured["teaching_class_id"] == class_id
    assert captured["member_user_ids"] == student_ids


def test_submit_batch_for_class_requires_students():
    with pytest.raises(BadRequestError, match="班級沒有學生"):
        batch_provision_service.submit_batch_job_for_users(
            session=object(),
            member_user_ids=[],
            teaching_class_id=uuid.uuid4(),
            initiated_by_id=uuid.uuid4(),
            resource_type="qemu",
            hostname_prefix="empty-class",
            params={},
        )


def test_class_capacity_is_calculated_for_the_complete_roster():
    nodes = [
        SimpleNamespace(
            cpu=2,
            memory_mb=4096,
            disk_gb=30,
            network="lab-net",
        ),
        SimpleNamespace(
            cpu=2,
            memory_mb=8192,
            disk_gb=80,
            network="lab-net / backend-net",
        ),
    ]
    students = [SimpleNamespace(user_id=uuid.uuid4()) for _ in range(30)]

    result = class_capacity_service.calculate(nodes=nodes, students=students)

    assert result == {
        "student_count": 30,
        "machines_per_student": 2,
        "machine_count": 60,
        "cpu_cores": 120,
        "memory_mb": 368640,
        "disk_gb": 3300,
        "ip_count": 60,
        "network_count": 60,
    }


def test_full_capacity_preview_checks_cluster_and_ip(monkeypatch):
    nodes = [
        SimpleNamespace(
            cpu=2,
            memory_mb=2048,
            disk_gb=20,
            network="lab-net",
        )
    ]
    students = [
        SimpleNamespace(user_id=uuid.uuid4(), status="active") for _ in range(3)
    ]
    monkeypatch.setattr(
        class_capacity_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 20},
    )
    monkeypatch.setattr(
        class_capacity_service,
        "_evaluate_cluster_capacity",
        lambda _session, **_kwargs: (
            {
                "pve1": {
                    "cpu_cores": 6,
                    "memory_bytes": 6 * 1024**3,
                    "disk_bytes": 60 * 1024**3,
                    "machines": 3,
                }
            },
            {},
            [],
        ),
    )

    result = class_capacity_service.preview(
        object(),
        nodes=nodes,
        students=students,
        check_cluster=True,
    )

    assert result["ready"] is True
    assert result["cluster_checked"] is True
    assert result["issues"] == []
    assert result["available_ips"] == 20
    assert result["ip_count"] == 3
    assert result["placement_plan"]["pve1"]["machines"] == 3


def test_full_capacity_preview_reports_insufficient_ips(monkeypatch):
    """可用 IP 少於需求時，預檢要直接擋下，不能等送出建機才在保留 IP 時失敗。"""
    nodes = [
        SimpleNamespace(
            cpu=2,
            memory_mb=2048,
            disk_gb=20,
            network="lab-net",
        )
    ]
    students = [
        SimpleNamespace(user_id=uuid.uuid4(), status="active") for _ in range(3)
    ]
    monkeypatch.setattr(
        class_capacity_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 2},
    )

    result = class_capacity_service.preview(
        object(),
        nodes=nodes,
        students=students,
        check_cluster=False,
    )

    assert result["ready"] is False
    assert result["available_ips"] == 2
    assert result["ip_count"] == 3
    assert result["issues"] == [
        t("class_capacity.ip_insufficient", required=3, available=2)
    ]


def test_full_capacity_preview_reports_cluster_issue(monkeypatch):
    nodes = [
        SimpleNamespace(
            cpu=2,
            memory_mb=2048,
            disk_gb=20,
            network="lab-net",
        )
    ]
    students = [SimpleNamespace(user_id=uuid.uuid4(), status="active")]
    monkeypatch.setattr(
        class_capacity_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 20},
    )

    monkeypatch.setattr(
        class_capacity_service,
        "_evaluate_cluster_capacity",
        lambda *_args, **_kwargs: ({}, {}, ["pve1 RAM 不足"]),
    )

    result = class_capacity_service.preview(
        object(),
        nodes=nodes,
        students=students,
        check_cluster=True,
    )

    assert result["ready"] is False
    assert result["issues"] == ["pve1 RAM 不足"]


def test_reserved_class_batch_does_not_repeat_per_node_ip_check(monkeypatch):
    created_id = uuid.uuid4()
    monkeypatch.setattr(
        batch_provision_service.ip_management_service,
        "ensure_subnet_configured",
        lambda _session: None,
    )
    monkeypatch.setattr(
        batch_provision_service.ip_management_service,
        "get_ip_stats",
        lambda _session: {"available": 0},
    )
    monkeypatch.setattr(
        batch_provision_service.bp_repo,
        "create_job",
        lambda **_kwargs: SimpleNamespace(id=created_id),
    )

    assert (
        batch_provision_service.submit_batch_job_for_users(
            session=object(),
            member_user_ids=[uuid.uuid4(), uuid.uuid4()],
            teaching_class_id=uuid.uuid4(),
            initiated_by_id=uuid.uuid4(),
            resource_type="qemu",
            hostname_prefix="reserved-class",
            params={},
            capacity_reserved=True,
        )
        == created_id
    )


def test_class_jobs_are_approved_as_one_decision(monkeypatch):
    job_ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    jobs = [SimpleNamespace(id=job_id) for job_id in job_ids]
    started = []

    monkeypatch.setattr(
        batch_provision_service.bp_repo,
        "transition_pending_reviews",
        lambda **_kwargs: jobs,
    )

    def fake_enqueue(**kwargs):
        # 核准後改交給 arq worker；每個 job 各一筆入列
        assert kwargs["task_type"] == batch_provision_service.TASK_RUN_BATCH_JOB
        started.append(uuid.UUID(kwargs["payload"]["job_id"]))
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(batch_provision_service, "enqueue_task_sync", fake_enqueue)


    reviewed = batch_provision_service.review_batch_jobs(
        session=object(),
        job_ids=job_ids,
        reviewer_id=uuid.uuid4(),
        decision=BatchProvisionJobStatus.approved,
    )

    assert reviewed == jobs
    assert started == job_ids


def test_peer_policy_defaults_to_explicit_when_the_version_is_unknown():
    """找不到版本就當隔離，不能因為查不到而把整段網路打通。"""
    session = SimpleNamespace(get=lambda *_args: None)

    assert class_network_service.peer_policy_for_version(session, uuid.uuid4()) == "explicit"
    assert class_network_service.peer_policy_for_version(session, None) == "explicit"


def test_peer_policy_only_honours_an_explicit_segment_choice():
    session = SimpleNamespace(get=lambda *_args: SimpleNamespace(peer_policy="segment"))
    assert class_network_service.peer_policy_for_version(session, uuid.uuid4()) == "segment"

    session = SimpleNamespace(get=lambda *_args: SimpleNamespace(peer_policy="whatever"))
    assert class_network_service.peer_policy_for_version(session, uuid.uuid4()) == "explicit"


def test_network_labels_accept_ui_slash_or_comma_notation():
    assert class_network_service.network_segments("lab-net / backend-net, management") == {
        "lab-net",
        "backend-net",
        "management",
    }


def test_sync_scope_rules_removes_stale_rules_from_a_previous_vmid(monkeypatch):
    """重試會換掉 vmid 與 IP；舊機器上指向舊 IP 的白名單必須跟著消失。

    留著的話，那個 IP 回到池子後被分配給別的學生，就是一條意外的跨學生連通。
    """
    prefix = class_network_service.COMMENT_PREFIX
    existing = {
        101: [
            {
                "pos": 0,
                "comment": f"{prefix}abc12345:101>102:any",
                "type": "out",
                "action": "ACCEPT",
                "enable": 1,
            },
            {"pos": 1, "comment": f"{prefix}abc12345:101>999:any"},  # 舊 vmid 的殘留
            {"pos": 2, "comment": "SkyLab:block-extra:10.0.0.0/8"},  # 別人的規則
        ],
    }
    created: list[dict] = []
    deleted: list[tuple[int, int]] = []

    def _found(vmid, *, strict):
        # strict 是為了不把列不出清單的連線上的機器當成已刪除
        assert strict is True
        return {"node": "pve1", "type": "qemu", "vmid": vmid}

    monkeypatch.setattr(
        class_network_service.proxmox_service,
        "find_resource",
        _found,
    )
    monkeypatch.setattr(
        class_network_service.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda _node, vmid, _type: existing.get(vmid, []),
    )
    monkeypatch.setattr(
        class_network_service.firewall_service,
        "create_rule",
        lambda _node, vmid, _type, rule: created.append({"vmid": vmid, **rule}),
    )
    monkeypatch.setattr(
        class_network_service.firewall_service,
        "delete_rule_by_pos",
        lambda _node, vmid, _type, pos: deleted.append((vmid, pos)),
    )

    errors = class_network_service.sync_scope_rules(
        comment_prefix=prefix,
        scope_vmids={101},
        planned=[
            class_network_service.PlannedRule(
                vmid=101,
                comment=f"{prefix}abc12345:101>102:any",
                rule={"type": "out", "action": "ACCEPT"},
            )
        ],
    )

    assert errors == []
    assert created == []  # 已經存在的不重複建立
    assert deleted == [(101, 1)]  # 只刪自家前綴的孤兒，block-extra 不動


def test_sync_scope_rules_cleans_machines_that_lost_every_edge(monkeypatch):
    prefix = class_network_service.COMMENT_PREFIX
    deleted: list[tuple[int, int]] = []

    def _found(vmid, *, strict):
        assert strict is True
        return {"node": "pve1", "type": "qemu", "vmid": vmid}

    monkeypatch.setattr(
        class_network_service.proxmox_service,
        "find_resource",
        _found,
    )
    monkeypatch.setattr(
        class_network_service.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda _node, _vmid, _type: [{"pos": 3, "comment": f"{prefix}abc12345:101>102:any"}],
    )
    monkeypatch.setattr(
        class_network_service.firewall_service,
        "delete_rule_by_pos",
        lambda _node, vmid, _type, pos: deleted.append((vmid, pos)),
    )

    class_network_service.sync_scope_rules(
        comment_prefix=prefix, scope_vmids={101}, planned=[]
    )

    assert deleted == [(101, 3)]


def test_sync_scope_rules_skips_machines_that_no_longer_exist(monkeypatch):
    seen_strict: list[bool] = []

    def gone(_vmid, *, strict=False):
        # 只有 strict 查詢才能分辨「機器真的不在」與「連線列不出清單」；
        # 拿掉 strict 時，斷線連線上的機器會被當成已刪除而略過。
        seen_strict.append(strict)
        raise NotFoundError("not found")

    monkeypatch.setattr(class_network_service.proxmox_service, "find_resource", gone)

    assert class_network_service.sync_scope_rules(
        comment_prefix=class_network_service.COMMENT_PREFIX,
        scope_vmids={404},
        planned=[],
    ) == []
    assert seen_strict == [True]


def _plan(monkeypatch, protocol, port):
    monkeypatch.setattr(
        class_network_service, "_ip_by_vmid", lambda _session, vmid: f"10.0.0.{vmid}"
    )
    monkeypatch.setattr(
        class_network_service.proxmox_service,
        "find_resource",
        lambda vmid, **_kwargs: {"node": "pve1", "type": "qemu", "vmid": vmid},
    )
    return class_network_service.plan_one_way(
        SimpleNamespace(),
        scope_id=uuid.UUID(int=0),
        comment_prefix="p:",
        source_vmid=201,
        target_vmid=202,
        protocol=protocol,
        port=port,
    )


@pytest.mark.parametrize("protocol", ["any", "icmp", "icmpv6"])
def test_plan_one_way_drops_port_for_portless_protocols(monkeypatch, protocol):
    """舊版本存下的 any／icmp 連線可能還帶 port；PVE 對沒有 proto 或 icmp 的 dport 會回 400。"""
    rules = _plan(monkeypatch, protocol, 22)

    for item in rules:
        assert "dport" not in item.rule
        assert item.comment.endswith(f":{protocol}")
    assert ("proto" in rules[0].rule) == (protocol != "any")


def test_plan_one_way_keeps_port_for_tcp(monkeypatch):
    out_rule, in_rule = _plan(monkeypatch, "tcp", 22)

    assert out_rule.rule["proto"] == in_rule.rule["proto"] == "tcp"
    assert out_rule.rule["dport"] == in_rule.rule["dport"] == "22"
    assert out_rule.comment.endswith(":tcp/22")


@pytest.mark.parametrize("protocol", ["any", "icmp", "icmpv6"])
def test_edge_input_clears_port_for_portless_protocols(protocol):
    edge = EnvironmentEdgeIn(
        source_node_key="a", target_node_key="b", protocol=protocol, port=22
    )
    assert edge.port is None


def test_ensure_firewall_enabled_restores_a_weakened_inbound_policy(monkeypatch):
    """防火牆開著但 policy_in 被改成 ACCEPT，隔離就整個失效。"""
    from app.services.network import firewall_service

    applied: list[dict] = []
    monkeypatch.setattr(
        firewall_service,
        "_read_firewall_options",
        lambda _node, _vmid, _type: {"enable": 1, "policy_in": "ACCEPT"},
    )
    monkeypatch.setattr(
        firewall_service,
        "_set_firewall_options",
        lambda _node, _vmid, _type, **kwargs: applied.append(kwargs),
    )

    firewall_service.ensure_firewall_enabled("pve1", 101, "qemu")

    assert applied == [{"policy_in": "DROP"}]


def test_ensure_firewall_enabled_leaves_a_healthy_machine_alone(monkeypatch):
    """policy_in 沒有值代表沿用 PVE 預設的 DROP，不必動它。"""
    from app.services.network import firewall_service

    applied: list[dict] = []
    monkeypatch.setattr(
        firewall_service,
        "_read_firewall_options",
        lambda _node, _vmid, _type: {"enable": 1},
    )
    monkeypatch.setattr(
        firewall_service,
        "_set_firewall_options",
        lambda _node, _vmid, _type, **kwargs: applied.append(kwargs),
    )

    firewall_service.ensure_firewall_enabled("pve1", 101, "qemu")

    assert applied == []


def test_course_environment_accepts_template_and_custom_nodes_with_three_node_limit():
    template_id = uuid.uuid4()
    body = EnvironmentCreate(
        name="Network Lab",
        nodes=[
            EnvironmentNodeIn(
                node_key="gateway",
                source_type="custom",
                custom_image_ref="local:vztmpl/debian.tar.zst",
                name="Gateway",
                role="firewall",
                resource_type="lxc",
                cpu=2,
                memory_mb=2048,
                disk_gb=8,
            ),
            EnvironmentNodeIn(
                node_key="web",
                source_type="template",
                source_template_id=template_id,
                name="Web",
                role="server",
                resource_type="qemu",
                cpu=2,
                memory_mb=4096,
                disk_gb=30,
            ),
        ],
        edges=[
            EnvironmentEdgeIn(
                source_node_key="gateway",
                target_node_key="web",
                direction="one_way",
                protocol="tcp",
                port=443,
            )
        ],
    )

    assert body.nodes[0].source_template_id is None
    assert body.nodes[1].source_template_id == template_id
    assert body.edges[0].port == 443

    def _template_node(node_key: str, name: str) -> EnvironmentNodeIn:
        return EnvironmentNodeIn(
            node_key=node_key,
            source_type="template",
            source_template_id=uuid.uuid4(),
            name=name,
            role="server",
            resource_type="qemu",
            cpu=2,
            memory_mb=4096,
            disk_gb=30,
        )

    three = EnvironmentCreate(
        name="Three Nodes",
        nodes=[
            _template_node("a", "A"),
            _template_node("b", "B"),
            _template_node("c", "C"),
        ],
    )
    assert len(three.nodes) == 3

    with pytest.raises(ValidationError):
        EnvironmentCreate(
            name="Four Nodes",
            nodes=[
                _template_node("a", "A"),
                _template_node("b", "B"),
                _template_node("c", "C"),
                _template_node("d", "D"),
            ],
        )


def test_custom_vm_requires_numeric_base_template_vmid():
    with pytest.raises(ValueError, match="VMID"):
        EnvironmentNodeIn(
            node_key="vm",
            source_type="custom",
            custom_image_ref="ubuntu-cloud-image",
            name="VM",
            role="student",
            resource_type="qemu",
            cpu=2,
            memory_mb=2048,
            disk_gb=20,
        )


def test_course_edge_defaults_match_firewall_connection_dialog():
    edge = EnvironmentEdgeIn(
        source_node_key="client",
        target_node_key="server",
    )

    assert edge.direction == "one_way"
    assert edge.protocol == "tcp"
    assert edge.port == 22


def test_course_edge_rejects_portless_firewall_service():
    with pytest.raises(ValueError, match="Port"):
        EnvironmentEdgeIn(
            source_node_key="client",
            target_node_key="server",
            protocol="tcp",
            port=None,
        )
