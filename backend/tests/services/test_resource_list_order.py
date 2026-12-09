"""我的資源清單的順序：建立時間新到舊，不跟著 PVE 回傳的順序跑。

PVE ``/cluster/resources`` 不保證順序；照它排，背景刷新時列會換位置。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services.resource import deletion_service, resource_service


def _fake_session() -> SimpleNamespace:
    """step 2 的 pending_requests 查詢回空集合即可。"""
    return SimpleNamespace(
        exec=lambda stmt: SimpleNamespace(all=lambda: [], first=lambda: None),
        get=lambda model, key: None,
        rollback=lambda: None,
    )


def _db_resource(vmid: int, created_at: datetime | None) -> SimpleNamespace:
    return SimpleNamespace(
        vmid=vmid,
        request_id=None,
        user_id=uuid.uuid4(),
        environment_type=None,
        os_info=None,
        guest_os=None,
        expiry_date=None,
        template_id=None,
        batch_job_id=None,
        ssh_public_key=None,
        login_password_encrypted=None,
        idle_since=None,
        auto_stop_at=None,
        auto_stop_reason=None,
        scheduled_deletion_at=None,
        mining_exempt=False,
        teaching_class_id=None,
        allocation_scope="personal",
        control_policy="owner",
        created_at=created_at,
    )


def _list_with(
    monkeypatch: pytest.MonkeyPatch,
    db_rows: list[SimpleNamespace],
    pve_order: list[int],
) -> list[int | None]:
    monkeypatch.setattr(resource_service, "end_read_transaction", lambda _session: None)
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_user",
        lambda *, session, user_id: db_rows,
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_cached_ip_address",
        lambda *, session, vmid: None,
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "list_all_resources",
        lambda: [
            {
                "vmid": vmid,
                "type": "lxc",
                "node": "pve1",
                "name": f"ct-{vmid}",
                "status": "running",
            }
            for vmid in pve_order
        ],
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_ip_address",
        lambda node, vmid, vm_type: None,
    )
    monkeypatch.setattr(
        deletion_service, "list_active_for_vmids", lambda *, session, vmids: {}
    )
    result = resource_service.list_by_user(
        session=_fake_session(), user_id=uuid.uuid4()
    )
    return [item.vmid for item in result]


def test_newest_created_first_regardless_of_pve_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _db_resource(101, datetime(2026, 9, 1, tzinfo=UTC)),
        _db_resource(102, datetime(2026, 11, 20, tzinfo=UTC)),
        _db_resource(103, datetime(2026, 10, 5, tzinfo=UTC)),
    ]

    assert _list_with(monkeypatch, rows, pve_order=[101, 103, 102]) == [102, 103, 101]
    assert _list_with(monkeypatch, rows, pve_order=[102, 101, 103]) == [102, 103, 101]


def test_same_time_falls_back_to_vmid_and_missing_time_goes_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    same = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
    rows = [
        _db_resource(201, None),
        _db_resource(202, same),
        _db_resource(205, same),
    ]

    assert _list_with(monkeypatch, rows, pve_order=[201, 202, 205]) == [205, 202, 201]


def test_naive_created_at_is_treated_as_utc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """舊資料可能沒帶時區：跟有時區的混在一起排序不能丟 TypeError。"""
    rows = [
        _db_resource(301, datetime(2026, 11, 1, 8, 0)),
        _db_resource(302, datetime(2026, 11, 2, 8, 0, tzinfo=UTC)),
    ]

    assert _list_with(monkeypatch, rows, pve_order=[301, 302]) == [302, 301]
