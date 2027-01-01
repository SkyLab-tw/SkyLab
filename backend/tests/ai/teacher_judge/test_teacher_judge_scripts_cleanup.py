"""Behaviour pins for the Teacher Judge scripts cleanup (shared helpers, removed dead code)."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.ai.teacher_judge import deterministic_compiler, machine_context
from app.ai.teacher_judge import script_executor_service as executor
from app.ai.teacher_judge import script_run_service as run_service
from app.ai.teacher_judge.script_artifact_service import latest_set_children
from app.ai.teacher_judge.script_policy import (
    PEER_IP_TOKEN,
)
from app.ai.teacher_judge.script_quality_validator import (
    _except_name,
)
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptStatus


def test_peer_ip_token_has_one_definition() -> None:
    assert PEER_IP_TOKEN == "{{peer.ip}}"
    assert deterministic_compiler.PEER_IP_TOKEN is PEER_IP_TOKEN
    assert machine_context.PEER_IP_TOKEN == PEER_IP_TOKEN


def _handler(source: str) -> ast.ExceptHandler:
    tree = ast.parse(f"try:\n    pass\n{source}\n    pass\n")
    handler = tree.body[0].handlers[0]  # type: ignore[attr-defined]
    assert isinstance(handler, ast.ExceptHandler)
    return handler


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("except:", None),
        ("except Exception:", "Exception"),
        ("except sp.TimeoutExpired:", "subprocess.TimeoutExpired"),
        ("except (OSError, ValueError):", None),
        ("except make_exc():", None),
    ],
)
def test_except_name_only_resolves_plain_and_dotted_names(
    source: str, expected: str | None
) -> None:
    assert _except_name(_handler(source), {"sp": "subprocess"}) == expected


def test_preflight_progress_defaults_status_to_failed() -> None:
    rows = executor.preflight_progress(
        [{"vmid": 7, "name": "7", "reason_code": "missing_vmid"}]
    )
    assert rows == [
        {
            "vmid": 7,
            "name": "7",
            "student_id": None,
            "node_key": None,
            "node_name": None,
            "display_label": None,
            "proxmox_node": None,
            "resource_type": None,
            "user": None,
            "status": "failed",
            "reason_code": "missing_vmid",
        }
    ]


def test_live_resources_delegate_to_proxmox_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resources = {101: {"vmid": 101, "status": "running", "type": "qemu"}}
    monkeypatch.setattr(
        executor.proxmox_ops, "list_all_resources_by_vmid", lambda: resources
    )
    assert executor._live_running_by_vmid() == resources
    assert run_service._running_resources_by_vmid() == resources


def test_running_resources_lookup_failure_is_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> dict[int, dict[str, Any]]:
        raise RuntimeError("pve down")

    monkeypatch.setattr(
        run_service.proxmox_ops, "list_all_resources_by_vmid", unavailable
    )
    with pytest.raises(HTTPException) as exc_info:
        run_service._running_resources_by_vmid()
    assert exc_info.value.status_code == 503


def test_ensure_targets_on_node_reports_mismatched_nodes() -> None:
    targets = [{"node_key": "web"}, {"node_key": "db"}, {"node_key": None}]
    run_service._ensure_targets_on_node(targets, None, "msg")
    run_service._ensure_targets_on_node([{"node_key": "web"}], "web", "msg")
    with pytest.raises(HTTPException) as exc_info:
        run_service._ensure_targets_on_node(targets, "web", "手動執行目標不符")
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == {
        "code": "teacher_judge_target_node_mismatch",
        "message": "手動執行目標不符",
        "artifact_target_node_key": "web",
        "mismatched_node_keys": ["", "db"],
    }


def test_latest_set_children_skips_archived_and_orders_by_node() -> None:
    base = datetime(2026, 9, 1, tzinfo=timezone.utc)

    def row(node_key: str, version: int, status: TeacherJudgeScriptStatus, minutes: int = 0) -> Any:
        return SimpleNamespace(
            target_node_key=node_key,
            version=version,
            status=status,
            created_at=base + timedelta(minutes=minutes),
        )

    approved = TeacherJudgeScriptStatus.approved
    web_old = row("web", 1, approved)
    web_new = row("web", 2, approved)
    web_archived = row("web", 3, TeacherJudgeScriptStatus.archived)
    db_first = row("db", 1, approved, minutes=0)
    db_later = row("db", 1, approved, minutes=5)
    children = latest_set_children(
        [web_old, web_new, web_archived, db_first, db_later],
        node_order={"web": 0, "db": 1},
    )
    assert children == [web_new, db_later]
