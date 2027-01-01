"""MiningIncident repository。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlmodel import Session, col, select

from app.exceptions import NotFoundError
from app.models import MiningIncident, MiningIncidentStatus, Resource, User
from app.models.trash import with_trashed

# 未結案（待管理員審核）的事件狀態；TTL、閒置偵測、資源告警與重複偵測共用這一份。
OPEN_STATUSES = (MiningIncidentStatus.detected, MiningIncidentStatus.suspended)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def is_stale_incident(
    *, detected_at: datetime | None, resource: Any
) -> bool:
    """事件是不是屬於這台 VMID 之前的一台機器。

    VMID 會被新機器沿用：資源列已刪除，或機器建立時間晚於事件偵測時間，
    都代表事件對應的已不是現在這台，不再算這台的未結案事件（事件列保留，
    供管理員事後審核停權）。擁有者轉移不影響判斷：機器還是同一台，事件
    仍屬於它。
    """
    if resource is None:
        return True
    created_at = getattr(resource, "created_at", None)
    if (
        created_at is not None
        and detected_at is not None
        and _as_utc(created_at) > _as_utc(detected_at)
    ):
        return True
    return False


def _resource_for_vmid(session: Session, vmid: int) -> Resource | None:
    """依 VMID 取資源列，在資源回收桶裡的也拿得到（同一個人同一台機器）。"""
    return session.exec(
        with_trashed(select(Resource).where(Resource.vmid == vmid))
    ).first()


def create_incident(
    *,
    session: Session,
    vmid: int,
    user_id: uuid.UUID,
    node: str,
    resource_type: str,
    avg_cpu: float,
    window_hours: int,
    now: datetime,
) -> MiningIncident:
    incident = MiningIncident(
        vmid=vmid,
        user_id=user_id,
        node=node,
        resource_type=resource_type,
        avg_cpu=avg_cpu,
        window_hours=window_hours,
        status=MiningIncidentStatus.detected,
        detected_at=now,
    )
    session.add(incident)
    session.flush()
    return incident


def get_incident(
    *, session: Session, incident_id: uuid.UUID
) -> MiningIncident:
    incident = session.get(MiningIncident, incident_id)
    if incident is None:
        raise NotFoundError("Mining incident not found")
    return incident


def has_current_open_incident(
    *,
    session: Session,
    vmid: int,
    resource: Any = None,
    since: datetime | None = None,
) -> bool:
    """這台機器本身有未結案挖礦事件（detected／suspended）。

    ``since``：只看在這之後偵測到的事件。

    屬於 VMID 之前一台機器的舊事件（資源列已刪除或機器建於事件之後）
    不算；``resource`` 沒傳時依 VMID 重讀（回收桶裡的也算同一台）。
    """
    rows = session.exec(
        select(MiningIncident).where(
            MiningIncident.vmid == vmid,
            col(MiningIncident.status).in_(OPEN_STATUSES),
        )
    ).all()
    if since is not None:
        rows = [row for row in rows if _as_utc(row.detected_at) > _as_utc(since)]
    if not rows:
        return False
    if resource is None:
        resource = _resource_for_vmid(session, vmid)
    return any(
        not is_stale_incident(
            detected_at=row.detected_at,
            resource=resource,
        )
        for row in rows
    )


def has_open_incident(*, session: Session, vmid: int) -> bool:
    return has_current_open_incident(session=session, vmid=vmid)


def list_open_incident_vmids(*, session: Session) -> set[int]:
    """目前機器有未結案挖礦事件（detected／suspended）的 vmid。

    只回現在這台機器的事件：VMID 已被新機器沿用、或資源列已刪除的舊事件
    不算，否則新機器會被前一台的事件擋住 TTL、閒置偵測與搬移。
    """
    incidents = session.exec(
        select(MiningIncident).where(col(MiningIncident.status).in_(OPEN_STATUSES))
    ).all()
    if not incidents:
        return set()
    vmids = {int(incident.vmid) for incident in incidents if incident.vmid is not None}
    resources = {
        int(row.vmid): row
        for row in session.exec(
            with_trashed(
                select(Resource).where(col(Resource.vmid).in_(vmids))  # type: ignore[union-attr]
            )
        ).all()
        if row.vmid is not None
    }
    return {
        int(incident.vmid)
        for incident in incidents
        if incident.vmid is not None
        and not is_stale_incident(
            detected_at=incident.detected_at,
            resource=resources.get(int(incident.vmid)),
        )
    }


def list_incidents_with_owners(
    *,
    session: Session,
    status: MiningIncidentStatus | None = None,
    limit: int = 200,
) -> list[tuple[MiningIncident, User | None]]:
    """事件連同擁有者（單次 join，管理員審核時要知道機器是誰的）。

    user_id 是 NOT NULL＋CASCADE，正常一定有擁有者；用 outer join 是為了
    資料異常時事件仍列得出來，擁有者欄位留空而不是整筆消失。
    """
    stmt = select(MiningIncident, User).outerjoin(
        User, col(User.id) == col(MiningIncident.user_id)
    )
    if status is not None:
        stmt = stmt.where(MiningIncident.status == status)
    stmt = stmt.order_by(
        MiningIncident.detected_at.desc()  # type: ignore[attr-defined]
    ).limit(limit)
    return [(incident, owner) for incident, owner in session.exec(stmt).all()]
