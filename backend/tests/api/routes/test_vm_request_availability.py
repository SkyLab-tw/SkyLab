from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from pytest import MonkeyPatch
from sqlmodel import Session, select

from app.core.config import settings
from app.domain.placement.schemas import NodeCapacity, PlacementDecision, PlacementPlan
from app.models import VMRequest
from app.services.vm import vm_request_availability_service


def _fake_capacities() -> list[NodeCapacity]:
    return [
        NodeCapacity(
            node="pve-a",
            status="online",
            candidate=True,
            running_resources=3,
            guest_soft_limit=16,
            guest_pressure_ratio=0.2,
            guest_overloaded=False,
            cpu_ratio=0.2,
            memory_ratio=0.3,
            disk_ratio=0.25,
            total_cpu_cores=16,
            allocatable_cpu_cores=10,
            total_memory_bytes=64 * 1024**3,
            allocatable_memory_bytes=40 * 1024**3,
            total_disk_bytes=1000 * 1024**3,
            allocatable_disk_bytes=700 * 1024**3,
        )
    ]


def _patch_availability(monkeypatch: MonkeyPatch) -> list:
    """固定叢集容量與資料庫衍生的壓力係數，回傳 build_plan 收到過的請求清單。

    待審壓力與逐小時需求都從資料庫的全部申請統計（不看時段），不固定下來時，
    上一支測試留下的待審申請就會把每個時段標成 limited，結果取決於資料庫
    裡累積了多少舊申請。
    """
    monkeypatch.setattr(
        vm_request_availability_service.placement_support,
        "load_cluster_state",
        lambda: ([], []),
    )
    monkeypatch.setattr(
        vm_request_availability_service.placement_support,
        "load_cluster_state_with_pool_keys",
        lambda: ([], [], set()),
    )
    monkeypatch.setattr(
        vm_request_availability_service.placement_support,
        "build_live_node_capacities",
        lambda **kwargs: _fake_capacities(),
    )
    monkeypatch.setattr(
        vm_request_availability_service.placement_advisor,
        "decide_resource_type",
        lambda request: ("lxc", "Prefer LXC for this request."),
    )
    monkeypatch.setattr(
        vm_request_availability_service,
        "_pending_pressure_ratio",
        lambda **kwargs: 0.0,
    )
    monkeypatch.setattr(
        vm_request_availability_service,
        "_load_hourly_demand_profile",
        lambda **kwargs: dict.fromkeys(range(24), 0.0),
    )

    captured_requests: list = []

    def fake_plan(
        *,
        request,
        node_capacities,
        effective_resource_type,
        resource_type_reason,
        **kwargs,
    ):
        captured_requests.append(request)
        del node_capacities, effective_resource_type, resource_type_reason, kwargs
        return PlacementPlan(
            feasible=True,
            requested_resource_type="lxc",
            effective_resource_type="lxc",
            resource_type_reason="Prefer LXC for this request.",
            assigned_instances=1,
            unassigned_instances=0,
            recommended_node="pve-a",
            summary="This slot can fit the request.",
            rationale=["pve-a still has enough headroom."],
            warnings=[],
            placements=[
                PlacementDecision(
                    node="pve-a",
                    instance_count=1,
                    cpu_cores_reserved=2.0,
                    memory_bytes_reserved=2 * 1024**3,
                    disk_bytes_reserved=20 * 1024**3,
                    remaining_cpu_cores=8.0,
                    remaining_memory_bytes=38 * 1024**3,
                    remaining_disk_bytes=680 * 1024**3,
                )
            ],
            candidate_nodes=_fake_capacities(),
        )

    monkeypatch.setattr(
        vm_request_availability_service.vm_request_placement_service,
        "build_plan",
        fake_plan,
    )
    return captured_requests


def test_preview_availability_returns_hourly_suggestions(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    monkeypatch: MonkeyPatch,
) -> None:
    _patch_availability(monkeypatch)

    response = client.post(
        f"{settings.API_V1_STR}/vm-requests/availability",
        headers=normal_user_token_headers,
        json={
            "resource_type": "lxc",
            "cores": 2,
            "memory": 2048,
            "rootfs_size": 12,
            "days": 2,
            "timezone": "Asia/Taipei",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["summary"]["checked_days"] == 2
    assert data["summary"]["feasible_slot_count"] > 0
    assert len(data["recommended_slots"]) > 0
    assert any(day["available_hours"] for day in data["days"])


def test_existing_request_availability_uses_request_id(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    superuser_token_headers: dict[str, str],
    db: Session,
    monkeypatch: MonkeyPatch,
) -> None:
    captured_requests = _patch_availability(monkeypatch)

    start_at = datetime.now(tz=timezone.utc) + timedelta(hours=1)
    end_at = start_at + timedelta(hours=2)
    request_id = None
    try:
        create_response = client.post(
            f"{settings.API_V1_STR}/vm-requests/",
            headers=normal_user_token_headers,
            json={
                "reason": "Need a container for class project testing.",
                "resource_type": "lxc",
                "hostname": "class-project-box",
                "cores": 2,
                "memory": 2048,
                "password": "strongpass123",
                "storage": "local-lvm",
                "ostemplate": "local:vztmpl/debian-12-standard.tar.zst",
                "rootfs_size": 16,
                "mode": "scheduled",
                "start_at": start_at.isoformat(),
                "end_at": end_at.isoformat(),
            },
        )
        assert create_response.status_code == 200
        request_id = create_response.json()["id"]

        # 管理員查詢才走 detail 模式（會呼叫 build_plan 並回傳節點快照）；
        # 身分仍取申請擁有者，所以 summary.role 應是學生而非管理員。
        response = client.get(
            f"{settings.API_V1_STR}/vm-requests/{request_id}/availability",
            headers=superuser_token_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["summary"]["role"] == "student"
        assert len(data["days"]) == 7
        # 申請的規格必須原樣帶進選點請求，否則月曆會用錯誤規格計算。
        assert captured_requests
        for placement_request in captured_requests:
            assert placement_request.resource_type == "lxc"
            assert placement_request.cpu_cores == 2
            assert placement_request.memory_mb == 2048
            assert placement_request.disk_gb == 16
            assert placement_request.instance_count == 1
            assert (
                placement_request.ostemplate
                == "local:vztmpl/debian-12-standard.tar.zst"
            )
        # 節點快照的 vm_stack 要出現這張申請的主機名稱。
        assert any(
            item["name"] == "class-project-box" and item["pending"]
            for slot in data["recommended_slots"]
            for snapshot in slot["node_snapshots"]
            for item in snapshot["vm_stack"]
        )
    finally:
        # 刪掉自己建立的待審申請，否則它會留在資料庫累積待審壓力，
        # 同一個資料庫重跑時把其他可用性測試的結果推成 limited。
        if request_id is not None:
            leftover = db.exec(
                select(VMRequest).where(VMRequest.id == uuid.UUID(request_id))
            ).first()
            if leftover is not None:
                db.delete(leftover)
                db.commit()


def _preview(client: TestClient, headers: dict[str, str], **extra) -> dict:
    response = client.post(
        f"{settings.API_V1_STR}/vm-requests/availability",
        headers=headers,
        json={
            "resource_type": "lxc",
            "cores": 2,
            "memory": 2048,
            "rootfs_size": 12,
            "days": 1,
            "timezone": "Asia/Taipei",
            "detail": False,
            **extra,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_non_admin_cannot_preview_with_another_policy_role(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    monkeypatch: MonkeyPatch,
) -> None:
    """學生帶 policy_role=admin 仍以自己的身分（學生政策）計算。"""
    _patch_availability(monkeypatch)
    data = _preview(client, normal_user_token_headers, policy_role="admin")
    assert data["summary"]["role"] == "student"


def test_admin_can_preview_with_another_policy_role(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    monkeypatch: MonkeyPatch,
) -> None:
    _patch_availability(monkeypatch)
    assert _preview(client, superuser_token_headers)["summary"]["role"] == "admin"
    data = _preview(client, superuser_token_headers, policy_role="student")
    assert data["summary"]["role"] == "student"
