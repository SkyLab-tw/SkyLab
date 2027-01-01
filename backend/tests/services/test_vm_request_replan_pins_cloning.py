"""核准重排時，正在 clone 的申請要釘在開始 clone 的節點（SQLite + mock 選點）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models import VMProvisioningStatus, VMRequest, VMRequestStatus
from app.services.vm import vm_request_placement_service

NOW = datetime.now(UTC)


def _request(hostname: str, **fields: Any) -> VMRequest:
    values: dict[str, Any] = {
        "user_id": uuid.uuid4(),
        "reason": "replan",
        "resource_type": "lxc",
        "hostname": hostname,
        "cores": 2,
        "memory": 2048,
        "password": "encrypted",
        "storage": "local-lvm",
        "environment_type": "Test",
        "rootfs_size": 8,
        "start_at": NOW - timedelta(minutes=5),
        "end_at": NOW + timedelta(hours=2),
        "created_at": NOW - timedelta(hours=1),
    }
    values.update(fields)
    return VMRequest(**values)


def _cloning(**fields: Any) -> VMRequest:
    return _request(
        "cloning",
        status=VMRequestStatus.approved,
        assigned_node="pve-a",
        desired_node="pve-a",
        placement_strategy_used="original-strategy",
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=NOW - timedelta(minutes=1),
        reviewed_at=NOW - timedelta(hours=1),
        **fields,
    )


def _fake_select(seen: list[tuple[str, list[str]]], node: str = "pve-b"):
    def select(*, db_request: VMRequest, reserved_requests: list[VMRequest], **_k: Any):
        seen.append(
            (db_request.hostname, [str(item.assigned_node) for item in reserved_requests])
        )
        return SimpleNamespace(
            node=node,
            strategy="new-strategy",
            plan=SimpleNamespace(feasible=True, summary="", rationale=[], warnings=[]),
        )

    return select


def test_rebuild_keeps_cloning_request_on_its_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloning = _cloning()
    later = _request(
        "later",
        status=VMRequestStatus.approved,
        assigned_node="pve-a",
        start_at=NOW,
    )
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        "app.services.vm.placement_service.select_reserved_target_node",
        _fake_select(seen),
    )

    selections = vm_request_placement_service.rebuild_reserved_assignments(
        session=None, requests=[later, cloning]
    )

    # 只替還沒開始 clone 的申請重新選點；clone 中的仍算進預留
    assert seen == [("later", ["pve-a"])]
    assert cloning.id not in selections
    assert cloning.assigned_node == "pve-a"
    assert cloning.desired_node == "pve-a"
    assert selections[later.id].node == "pve-b"
