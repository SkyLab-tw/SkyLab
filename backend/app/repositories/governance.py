"""治理設定與警告事件的 DB 存取。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.exceptions import NotFoundError
from app.models import AlertEvent, AlertScope, GovernanceConfig

GOVERNANCE_CONFIG_ID = 1


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_governance_config(*, session: Session) -> GovernanceConfig:
    """取得治理設定 singleton；不存在則以預設值建立。

    兩邊同時第一次建立時，後 commit 的一方會撞主鍵：捕捉 ``IntegrityError``
    後 rollback 並重新讀取先寫入的那一列，而不是把例外往外拋。
    """
    config = session.get(GovernanceConfig, GOVERNANCE_CONFIG_ID)
    if config is None:
        config = GovernanceConfig(id=GOVERNANCE_CONFIG_ID)
        session.add(config)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            config = session.get(GovernanceConfig, GOVERNANCE_CONFIG_ID)
            if config is None:
                raise
            return config
        session.refresh(config)
    return config


def update_governance_config(
    *, session: Session, data: dict[str, Any]
) -> GovernanceConfig:
    config = get_governance_config(session=session)
    for key, value in data.items():
        if value is not None and hasattr(config, key):
            setattr(config, key, value)
    config.updated_at = _utc_now()
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


def get_open_alerts(*, session: Session) -> list[AlertEvent]:
    stmt = select(AlertEvent).where(AlertEvent.resolved_at.is_(None))  # type: ignore[union-attr]
    return list(session.exec(stmt).all())


def get_open_system_alerts(*, session: Session) -> list[AlertEvent]:
    stmt = select(AlertEvent).where(
        AlertEvent.scope == AlertScope.system,
        AlertEvent.resolved_at.is_(None),  # type: ignore[union-attr]
    )
    return list(session.exec(stmt).all())


def get_system_alerts_since(*, session: Session, since: datetime) -> list[AlertEvent]:
    """冷卻期判斷用：``since`` 之後建立的系統告警（含已恢復的）。"""
    stmt = select(AlertEvent).where(
        AlertEvent.scope == AlertScope.system,
        AlertEvent.created_at >= since,
    )
    return list(session.exec(stmt).all())


def list_alerts(
    *, session: Session, active_only: bool = False, limit: int = 200
) -> list[AlertEvent]:
    stmt = select(AlertEvent)
    if active_only:
        stmt = stmt.where(AlertEvent.resolved_at.is_(None))  # type: ignore[union-attr]
    stmt = stmt.order_by(AlertEvent.created_at.desc()).limit(limit)  # type: ignore[attr-defined]
    return list(session.exec(stmt).all())


def acknowledge_alert(
    *, session: Session, alert_id: uuid.UUID, user_id: uuid.UUID
) -> AlertEvent:
    alert = session.get(AlertEvent, alert_id)
    if alert is None:
        raise NotFoundError(f"Alert {alert_id} not found")
    if alert.acknowledged_at is None:
        alert.acknowledged_by = user_id
        alert.acknowledged_at = _utc_now()
        session.add(alert)
        session.commit()
        session.refresh(alert)
    return alert
