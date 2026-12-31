import uuid
from collections.abc import Iterator
from datetime import datetime, timezone

from sqlalchemy.orm import selectinload
from sqlmodel import Session, and_, func, or_, select

from app.models import AuditAction, AuditLog
from app.repositories.resource import linked_resource_vmid

#: 匯出時一次向資料庫要幾列；整批 5 萬列一次讀進記憶體會撐爆 worker
EXPORT_BATCH_SIZE = 500


def create_audit_log(
    *,
    session: Session,
    user_id: uuid.UUID | None,
    vmid: int | None,
    action: AuditAction | str,
    details: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
    commit: bool = True,
) -> AuditLog:
    # 以 enum 驗證（拼錯的 action 直接報錯），存字串值
    action = AuditAction(action).value
    db_log = AuditLog(
        user_id=user_id,
        vmid=vmid,
        resource_vmid=linked_resource_vmid(session, vmid),
        action=action,
        details=details,
        ip_address=ip_address,
        user_agent=user_agent,
        created_at=datetime.now(timezone.utc),
    )
    session.add(db_log)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_log)
    return db_log


def _build_filters(
    *,
    vmid: int | None = None,
    resource_vmid: int | None = None,
    user_id: uuid.UUID | None = None,
    action: AuditAction | str | None = None,
    actions: list[AuditAction] | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    created_after: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
):
    filters = []
    if vmid is not None:
        filters.append(AuditLog.vmid == vmid)
    if resource_vmid is not None:
        # 只看「現存這台資源」的紀錄：資源刪除時 resource_vmid 會 SET NULL，
        # VMID 被新機器回收後不會把前任擁有者的紀錄帶進來
        filters.append(AuditLog.resource_vmid == resource_vmid)
    if user_id is not None:
        filters.append(AuditLog.user_id == user_id)
    if action is not None:
        filters.append(AuditLog.action == AuditAction(action).value)
    if actions:
        filters.append(AuditLog.action.in_([AuditAction(a).value for a in actions]))
    if start_time is not None:
        filters.append(AuditLog.created_at >= start_time)
    if end_time is not None:
        filters.append(AuditLog.created_at <= end_time)
    if created_after is not None:
        # 嚴格晚於：截點當下的紀錄本身不算（例如轉移擁有者那一刻的紀錄）
        filters.append(AuditLog.created_at > created_after)
    if ip_address:
        # autoescape：底線與百分號要當字面字元，不能當 LIKE 萬用字元
        filters.append(AuditLog.ip_address.icontains(ip_address, autoescape=True))
    if search:
        # 搜尋框的提示寫「搜尋操作內容、IP」，所以兩欄都比對
        filters.append(
            or_(
                AuditLog.details.icontains(search, autoescape=True),
                AuditLog.ip_address.icontains(search, autoescape=True),
            )
        )
    return filters


def get_audit_logs(
    *,
    session: Session,
    skip: int = 0,
    limit: int = 100,
    vmid: int | None = None,
    resource_vmid: int | None = None,
    user_id: uuid.UUID | None = None,
    action: AuditAction | str | None = None,
    actions: list[AuditAction] | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    created_after: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
) -> tuple[list[AuditLog], int]:
    filters = _build_filters(
        vmid=vmid,
        resource_vmid=resource_vmid,
        user_id=user_id,
        action=action,
        actions=actions,
        start_time=start_time,
        end_time=end_time,
        created_after=created_after,
        ip_address=ip_address,
        search=search,
    )

    count_statement = select(func.count()).select_from(AuditLog)
    for f in filters:
        count_statement = count_statement.where(f)
    count = session.exec(count_statement).one()

    statement = (
        select(AuditLog)
        .options(selectinload(AuditLog.user))
        # id 當第二順序：同一時間的紀錄換頁時才不會重複或漏掉
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    )
    for f in filters:
        statement = statement.where(f)
    statement = statement.offset(skip).limit(limit)
    return list(session.exec(statement).all()), count


def stream_audit_logs_for_export(
    *,
    session: Session,
    vmid: int | None = None,
    user_id: uuid.UUID | None = None,
    action: AuditAction | str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
    max_rows: int = 50000,
    batch_size: int = EXPORT_BATCH_SIZE,
) -> Iterator[AuditLog]:
    """Yield matching audit logs newest-first, one batch of rows at a time.

    Keyset pagination on ``(created_at, id)`` rather than OFFSET: audit logs are
    append-only, so rows inserted while the export is running would shift every
    later OFFSET window and duplicate rows in the CSV.
    """
    filters = _build_filters(
        vmid=vmid,
        user_id=user_id,
        action=action,
        start_time=start_time,
        end_time=end_time,
        ip_address=ip_address,
        search=search,
    )
    cursor: tuple[datetime, uuid.UUID] | None = None
    emitted = 0
    while emitted < max_rows:
        statement = (
            select(AuditLog)
            .options(selectinload(AuditLog.user))
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        )
        for f in filters:
            statement = statement.where(f)
        if cursor is not None:
            last_created_at, last_id = cursor
            # 平鋪成 OR 條件而不是 tuple 比較：不是每個後端都支援列值比較
            statement = statement.where(
                or_(
                    AuditLog.created_at < last_created_at,
                    and_(
                        AuditLog.created_at == last_created_at,
                        AuditLog.id < last_id,
                    ),
                )
            )
        statement = statement.limit(min(batch_size, max_rows - emitted))
        rows = list(session.exec(statement).all())
        if not rows:
            return
        yield from rows
        emitted += len(rows)
        last = rows[-1]
        cursor = (last.created_at, last.id)
        # 這一批沒裝滿代表已經到底，不必再問一次資料庫
        if len(rows) < batch_size:
            return


def get_audit_stats(
    *,
    session: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> dict:
    """Aggregate stats for the admin dashboard within a time window."""
    base = select(func.count()).select_from(AuditLog)
    if start_time is not None:
        base = base.where(AuditLog.created_at >= start_time)
    if end_time is not None:
        base = base.where(AuditLog.created_at <= end_time)

    total = session.exec(base).one()

    danger_actions = [
        AuditAction.resource_delete.value,
        AuditAction.resource_reset.value,
        AuditAction.snapshot_delete.value,
        AuditAction.backup_restore.value,
        AuditAction.backup_delete.value,
        AuditAction.user_delete.value,
    ]
    danger_stmt = (
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action.in_(danger_actions))
    )
    login_failed_stmt = (
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action.in_(
                [
                    AuditAction.login_failed.value,
                    AuditAction.login_google_failed.value,
                    AuditAction.login_ldap_failed.value,
                    AuditAction.login_totp_failed.value,
                ]
            )
        )
    )
    active_users_stmt = (
        select(func.count(func.distinct(AuditLog.user_id)))
        .select_from(AuditLog)
        .where(AuditLog.user_id.is_not(None))
    )
    if start_time is not None:
        danger_stmt = danger_stmt.where(AuditLog.created_at >= start_time)
        login_failed_stmt = login_failed_stmt.where(AuditLog.created_at >= start_time)
        active_users_stmt = active_users_stmt.where(AuditLog.created_at >= start_time)
    if end_time is not None:
        danger_stmt = danger_stmt.where(AuditLog.created_at <= end_time)
        login_failed_stmt = login_failed_stmt.where(AuditLog.created_at <= end_time)
        active_users_stmt = active_users_stmt.where(AuditLog.created_at <= end_time)

    return {
        "total": total,
        "danger": session.exec(danger_stmt).one(),
        "login_failed": session.exec(login_failed_stmt).one(),
        "active_users": session.exec(active_users_stmt).one(),
    }
