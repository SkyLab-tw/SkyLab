"""GET /audit-logs/resources/{vmid} 的身分遮罩與轉移截點。

非管理員（例如課堂機的學生、轉移後的現任擁有者）不該看到其他操作者的
來源 IP／User-Agent，也不該看到轉移時間之前的紀錄；管理員與本人不受影響。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes import audit_logs as audit_route
from app.models import AuditAction
from app.schemas import AuditLogPublic, AuditLogsPublic


def _log(
    *,
    user_id: uuid.UUID | None,
    created_at: datetime,
    action: str = "resource_start",
    ip_address: str = "203.0.113.7",
    user_agent: str = "Mozilla/5.0",
) -> AuditLogPublic:
    return AuditLogPublic(
        id=uuid.uuid4(),
        user_id=user_id,
        user_email="actor@example.com",
        user_full_name="Actor",
        vmid=101,
        resource_vmid=101,
        action=action,
        details="did something",
        ip_address=ip_address,
        user_agent=user_agent,
        created_at=created_at,
    )


def test_non_admin_sees_other_actors_without_ip_or_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = uuid.uuid4()
    teacher_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    own = _log(user_id=owner_id, created_at=now, ip_address="198.51.100.2")
    other = _log(
        user_id=teacher_id,
        created_at=now - timedelta(minutes=1),
        ip_address="203.0.113.7",
        user_agent="TeacherBrowser/1.0",
    )

    def get_all(**kwargs: Any) -> AuditLogsPublic:
        if kwargs.get("action") is AuditAction.resource_transfer:
            return AuditLogsPublic(data=[], count=0)
        return AuditLogsPublic(data=[own, other], count=2)

    monkeypatch.setattr(
        audit_route, "audit_service", SimpleNamespace(get_all=get_all)
    )

    result = audit_route.get_resource_audit_logs(
        vmid=101,
        session=object(),
        current_user=SimpleNamespace(id=owner_id, role="student"),
        resource_info={},
        skip=0,
        limit=100,
    )

    assert result.count == 2
    assert result.data[0].ip_address == "198.51.100.2"
    assert result.data[0].user_agent == "Mozilla/5.0"
    assert result.data[1].ip_address is None
    assert result.data[1].user_agent is None
    assert result.data[1].user_email == "actor@example.com"


def test_new_owner_does_not_see_pre_transfer_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_owner_id = uuid.uuid4()
    new_owner_id = uuid.uuid4()
    transfer_at = datetime.now(timezone.utc) - timedelta(hours=1)
    before = _log(user_id=previous_owner_id, created_at=transfer_at - timedelta(hours=1))
    transfer = _log(
        user_id=previous_owner_id,
        created_at=transfer_at,
        action=AuditAction.resource_transfer.value,
    )
    after = _log(user_id=new_owner_id, created_at=transfer_at + timedelta(minutes=5))

    def get_all(**kwargs: Any) -> AuditLogsPublic:
        if kwargs.get("action") is AuditAction.resource_transfer:
            return AuditLogsPublic(data=[transfer], count=1)
        assert kwargs.get("start_time") == transfer_at
        return AuditLogsPublic(data=[before, transfer, after], count=3)

    monkeypatch.setattr(
        audit_route, "audit_service", SimpleNamespace(get_all=get_all)
    )

    result = audit_route.get_resource_audit_logs(
        vmid=101,
        session=object(),
        current_user=SimpleNamespace(id=new_owner_id, role="student"),
        resource_info={},
        skip=0,
        limit=100,
    )

    assert [log.id for log in result.data] == [after.id]
    assert result.count == 1


def test_admin_sees_all_records_unmasked(monkeypatch: pytest.MonkeyPatch) -> None:
    other = _log(user_id=uuid.uuid4(), created_at=datetime.now(timezone.utc))
    calls: list[dict[str, Any]] = []

    def get_all(**kwargs: Any) -> AuditLogsPublic:
        calls.append(kwargs)
        return AuditLogsPublic(data=[other], count=1)

    monkeypatch.setattr(
        audit_route, "audit_service", SimpleNamespace(get_all=get_all)
    )

    result = audit_route.get_resource_audit_logs(
        vmid=101,
        session=object(),
        current_user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
        resource_info={},
        skip=5,
        limit=20,
    )

    assert result.data[0].ip_address == "203.0.113.7"
    assert len(calls) == 1
    assert calls[0]["resource_vmid"] == 101
    assert calls[0]["skip"] == 5
    assert calls[0]["limit"] == 20
    assert "action" not in calls[0]
