"""GET /audit-logs/resources/{vmid} 只把分頁交給 service 的 get_resource_logs。

截點（最近一次轉移擁有者之後）與別人的 IP／User-Agent 遮罩是 service 的
規則，用 SQLite 真實資料測，見 tests/services/test_audit_service_coverage.py
的 get_resource_logs 測試；這裡只驗 route 把 session、viewer、vmid、分頁
原封不動交給 service，管理員與非管理員走同一條路。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes import audit_logs as audit_route
from app.schemas import AuditLogsPublic


@pytest.mark.parametrize("role", ["student", "teacher", "admin"])
def test_resource_audit_logs_delegate_to_get_resource_logs(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    calls: list[dict[str, Any]] = []
    expected = AuditLogsPublic(data=[], count=0)

    def get_resource_logs(**kwargs: Any) -> AuditLogsPublic:
        calls.append(kwargs)
        return expected

    # 只有新函式：route 若還呼叫 get_all 會直接 AttributeError
    monkeypatch.setattr(
        audit_route,
        "audit_service",
        SimpleNamespace(get_resource_logs=get_resource_logs),
    )
    viewer = SimpleNamespace(id=uuid.uuid4(), role=role)
    session = object()

    result = audit_route.get_resource_audit_logs(
        vmid=101,
        session=session,
        current_user=viewer,
        resource_info={},
        skip=5,
        limit=20,
    )

    assert result is expected
    assert calls == [
        {"session": session, "viewer": viewer, "vmid": 101, "skip": 5, "limit": 20}
    ]
