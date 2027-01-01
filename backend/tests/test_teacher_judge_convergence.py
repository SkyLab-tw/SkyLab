from __future__ import annotations

from app.ai.teacher_judge import proposal_tools
from app.ai.teacher_judge.automation_support import (
    get_script_generation_blockers,
)
from app.ai.teacher_judge.check_plan_contract import typed_step_issues
from app.ai.teacher_judge.machine_context import (
    format_machine_context,
    rubric_item_machine_issues,
    target_node_keys_from_snapshot,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
)
from app.ai.teacher_judge.script_run_service import (
    _public_target,
    _public_target_snapshot,
)


def test_check_step_schema_keeps_flat_read_compatibility_and_exposes_typed_contract() -> None:
    flat = TeacherJudgeRubricCheckStep(
        argv=["curl", "--fail", "http://127.0.0.1:8080/health"],
        cwd="/workspace",
        timeout_seconds=20,
    )
    assert flat.model_dump(mode="json") == {
        "argv": ["curl", "--fail", "http://127.0.0.1:8080/health"],
        "cwd": "/workspace",
        "timeout_seconds": 20,
    }
    schema = TeacherJudgeRubricCheckStep.model_json_schema()
    assert set(schema["properties"]) == {"id", "title", "collector", "assertion"}
    assert schema["required"] == ["id", "title", "collector"]

    legacy = TeacherJudgeRubricCheckStep(
        template_key="linux",
        command_key="system.run_command",
        parameters={"argv": ["uname", "-a"], "timeout_seconds": 30},
    )
    assert legacy.model_dump(mode="json")["command_key"] == "system.run_command"


def test_machine_context_is_logical_and_target_collection_unions_snapshot_keys() -> None:
    context = format_machine_context(
        [
            {
                "display_label": "P1",
                "node_key": "web",
                "name": "Web Server",
                "role": "frontend",
                "resource_type": "qemu",
                "os": "Ubuntu 24.04",
                # Provider details a caller may carry on the entry: none of
                # them may leak into the prompt.
                "vmid": 987654,
                "ip_address": "192.0.2.77",
                "ssh_user": "ssh-leak-user",
                "private_key_pem": "LEAKED-KEY-MARKER",
                "proxmox_node": "pve-secret-1",
            }
        ]
    )
    assert "P1" in context
    assert "node_key=web" in context
    assert "987654" not in context
    assert "192.0.2.77" not in context
    assert "ssh-leak-user" not in context
    assert "LEAKED-KEY-MARKER" not in context
    assert "pve-secret-1" not in context
    assert "VMID" not in context
    assert "SSH" not in context
    assert "192.168." not in context

    # The top-level key and the item keys are distinct on purpose: reading
    # only one of the two sources drops the other.
    assert target_node_keys_from_snapshot(
        {
            "target_node_key": "web",
            "items": [{"target_node_key": "db"}],
        }
    ) == {"web", "db"}
    assert target_node_keys_from_snapshot(None) == set()


def test_finalizer_tools_expose_only_typed_check_steps() -> None:
    tools = proposal_tools.build_proposal_tools()

    for tool in tools:
        if tool["function"]["name"] not in {
            "create_checklist_item",
            "edit_checklist_item",
        }:
            continue
        step_schema = tool["function"]["parameters"]["properties"]["check_steps"]["items"]
        assert set(step_schema["properties"]) == {"id", "title", "collector", "assertion"}
        assert "argv" not in step_schema["properties"]
        assert step_schema["required"] == ["id", "title", "collector"]


def test_finalizer_rejects_a_malformed_step_without_dropping_it() -> None:
    issues = typed_step_issues(
        [
            {
                "id": "log.tail",
                "title": "讀取日誌尾端",
                "collector": {
                    "type": "file_text",
                    "path": "/var/log/app.log",
                    "read_mode": "tail",
                },
            },
        ]
    )

    assert issues
    assert issues[0]["step_id"] == "log.tail"
    assert "lines" in issues[0]["message"]


def test_typed_plan_semantic_errors_block_readiness_before_script_creation() -> None:
    analysis = TeacherJudgeRubricAnalysis(
        items=[
            {
                "id": "service",
                "title": "服務狀態",
                "detectable": "auto",
                "detection_method": "檢查服務狀態",
                "check_steps": [
                    {
                        "id": "service.stat",
                        "title": "取得服務狀態",
                        "collector": {"type": "file_stat", "path": "/tmp/service"},
                    }
                ],
            }
        ]
    )

    blockers = get_script_generation_blockers(
        analysis,
        [],
        require_typed_plan=True,
    )

    assert blockers[0]["reason_code"] == "check_plan_contract_invalid"
    assert blockers[0]["status"] == "analysis_error"
    assert "assertion" in blockers[0]["detail"]


def test_peer_contract_requires_distinct_node_and_whole_argv_token() -> None:
    valid = {
        "detectable": "auto",
        "target_node_key": "db",
        "peer_node_key": "web",
        "check_steps": [{"argv": ["ping", "-c", "4", "{{peer.ip}}"]}],
    }
    assert rubric_item_machine_issues(valid) == []
    assert rubric_item_machine_issues(
        {**valid, "target_node_key": "web"}
    ) == ["peer_node_key 不得與 target_node_key 相同"]
    assert rubric_item_machine_issues(
        {**valid, "check_steps": [{"argv": ["ping", "host={{peer.ip}}"]}]}
    ) == ["{{peer.ip}} 只能作為完整 argv element", "指定 peer_node_key 的 auto 項目必須在 argv 使用 {{peer.ip}}"]


def test_public_run_projection_does_not_expose_provider_connection_fields() -> None:
    target = _public_target(
        {
            "student_id": "student-1",
            "node_key": "web",
            "display_label": "P1",
            "vmid": 101,
            "proxmox_node": "pve-1",
            "ip_address": "192.0.2.10",
            "ssh_user": "root",
            "private_key_pem": "secret",
            "os_info": "Ubuntu 24.04",
            "environment_type": "linux",
        }
    )
    assert target == {
        "student_id": "student-1",
        "node_key": "web",
        "display_label": "P1",
    }
    snapshot = _public_target_snapshot(
        {
            "script": {"id": "artifact-1", "template_key": "linux"},
            "targets": [{"vmid": 101, "node_key": "web"}],
        }
    )
    assert snapshot == {
        "script": {"id": "artifact-1"},
        "targets": [{"node_key": "web"}],
    }
