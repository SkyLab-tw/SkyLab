"""監控／治理整理後的共用 helper：視窗 CPU 取樣、管理員 email 清單、快照前綴、arq key。"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlmodel import Session, SQLModel, create_engine

from app.infrastructure.proxmox.rrd import window_cpu_percentages
from app.models import User, UserRole
from app.services.governance import snapshot_cleanup_policy
from app.services.monitoring import alert_service, system_health_service

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)


def test_window_cpu_percentages_filters_window_and_missing_points() -> None:
    start = NOW.timestamp()
    rrd: list[dict[str, Any]] = [
        {"time": start - 7200, "cpu": 0.9},  # 視窗外
        {"time": start - 1800, "cpu": 0.25},
        {"time": start - 600},  # 缺 cpu
        {"cpu": 0.5},  # 缺 time
        {"time": start, "cpu": 0.5},
    ]
    assert window_cpu_percentages(rrd, window_hours=1, now=NOW) == [25.0, 50.0]


def test_list_active_admin_emails_filters_admins_in_query() -> None:
    # 查詢在 SQL 層只取啟用中的管理員角色（is_superuser 現由 role 推導），
    # 不載入全數帳號再逐筆判斷：停用管理員與老師／學生都不回傳
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine, tables=[User.__table__])  # type: ignore[attr-defined]
    try:
        with Session(engine) as session:
            for email, role, active in [
                ("admin1@x.edu", UserRole.admin, True),
                ("admin2@x.edu", UserRole.admin, True),
                ("off@x.edu", UserRole.admin, False),
                ("t@x.edu", UserRole.teacher, True),
                ("s@x.edu", UserRole.student, True),
            ]:
                session.add(
                    User(
                        email=email,
                        hashed_password="x",
                        role=role,
                        is_active=active,
                    )
                )
            session.commit()
            emails = alert_service.list_active_admin_emails(session)
        assert set(emails) == {"admin1@x.edu", "admin2@x.edu"}
        assert len(emails) == 2
    finally:
        engine.dispose()


def test_mining_snapshot_prefix_is_protected() -> None:
    assert snapshot_cleanup_policy.MINING_SNAPSHOT_PREFIX == "mining-"
    assert (
        snapshot_cleanup_policy.MINING_SNAPSHOT_PREFIX
        in snapshot_cleanup_policy.PROTECTED_PREFIXES
    )


def test_arq_health_key_follows_queue_name() -> None:
    from app.infrastructure.queue.arq_client import QUEUE_NAME

    assert system_health_service._ARQ_HEALTH_KEY == f"{QUEUE_NAME}:health-check"

def test_open_mining_incident_vmids_shared_by_lifecycle_and_alerts(
    monkeypatch: Any,
) -> None:
    from app.models import MiningIncidentStatus
    from app.services.governance import lifecycle_service
    from app.services.security import mining_service

    assert mining_service.OPEN_INCIDENT_STATUSES == (
        MiningIncidentStatus.detected,
        MiningIncidentStatus.suspended,
    )

    import uuid as _uuid
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime
    from datetime import timedelta as _timedelta

    _now = _datetime(2026, 7, 4, 12, 0, tzinfo=_UTC)
    _owner = _uuid.UUID("11111111-1111-1111-1111-111111111111")

    def _incident(vmid: Any) -> SimpleNamespace:
        return SimpleNamespace(vmid=vmid, user_id=_owner, detected_at=_now)

    def _resource(vmid: int) -> SimpleNamespace:
        return SimpleNamespace(
            vmid=vmid, user_id=_owner, created_at=_now - _timedelta(days=1)
        )

    class _Session:
        def exec(self, stmt: Any) -> Any:
            if "mining_incident" in str(stmt).lower():
                return SimpleNamespace(
                    all=lambda: [_incident(101), _incident(None), _incident(205)]
                )
            return SimpleNamespace(all=lambda: [_resource(101), _resource(205)])

    session: Any = _Session()
    assert mining_service.open_incident_vmids(session) == {101, 205}
    assert lifecycle_service._vmids_with_open_mining_incident(session) == {101, 205}
    assert alert_service._open_mining_targets(session) == {"101", "205"}
