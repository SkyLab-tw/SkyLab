import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from app.api.deps import AdminUser, CurrentUser, ResourceInfoDep, SessionDep
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import BadRequestError
from app.models import AuditAction
from app.schemas import (
    AuditActionMeta,
    AuditLogPublic,
    AuditLogsPublic,
    AuditLogStats,
    AuditUserOption,
)
from app.services.user import audit_service

router = APIRouter(prefix="/audit-logs", tags=["audit-logs"])

# 分頁參數上下限：負值會讓 PostgreSQL OFFSET/LIMIT 報錯（500），無上限則可一次撈整表
SkipParam = Annotated[int, Query(ge=0)]
LimitParam = Annotated[int, Query(ge=1, le=500)]


def _parse_user_id(user_id: str | None) -> uuid.UUID | None:
    if not user_id:
        return None
    try:
        return uuid.UUID(user_id)
    except ValueError:
        raise BadRequestError(t("auditLogs.invalidUserIdFormat"))


@router.get("/", response_model=AuditLogsPublic)
def get_all_audit_logs(
    session: SessionDep,
    current_user: AdminUser,
    skip: SkipParam = 0,
    limit: LimitParam = 100,
    vmid: int | None = None,
    user_id: str | None = None,
    action: AuditAction | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
):
    return audit_service.get_all(
        session=session,
        skip=skip,
        limit=limit,
        vmid=vmid,
        user_id=_parse_user_id(user_id),
        action=action,
        start_time=start_time,
        end_time=end_time,
        ip_address=ip_address,
        search=search,
    )


@router.get("/stats", response_model=AuditLogStats)
def get_audit_log_stats(
    session: SessionDep,
    current_user: AdminUser,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
):
    """Aggregated counters for the admin dashboard cards."""
    return audit_service.get_stats(
        session=session, start_time=start_time, end_time=end_time
    )


@router.get("/actions", response_model=list[AuditActionMeta])
def list_audit_actions(current_user: AdminUser):
    """Returns every supported AuditAction value with its UI category."""
    return audit_service.list_action_metas()


@router.get("/users", response_model=list[AuditUserOption])
def list_audit_users(session: SessionDep, current_user: AdminUser):
    """List of users who have appeared as audit log actors (for filter dropdown)."""
    return audit_service.list_audit_users(session=session)


@router.get("/export")
def export_audit_logs(
    session: SessionDep,
    current_user: AdminUser,
    vmid: int | None = None,
    user_id: str | None = None,
    action: AuditAction | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
    limit: int = Query(
        10000,
        ge=1,
        le=audit_service.EXPORT_MAX_ROWS,
        description="Maximum number of rows to export (newest first).",
    ),
):
    """Stream a CSV file of (filtered) audit logs.

    The rows are written batch by batch as they come out of the database, so a
    large export never has to sit in memory (or in one giant response body)
    before the download starts.
    """
    filename = f"audit-logs-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.csv"
    chunks = audit_service.export_csv_chunks(
        session=session,
        vmid=vmid,
        user_id=_parse_user_id(user_id),
        action=action,
        start_time=start_time,
        end_time=end_time,
        ip_address=ip_address,
        search=search,
        limit=limit,
        with_bom=True,
    )
    return StreamingResponse(
        chunks,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/my", response_model=AuditLogsPublic)
def get_my_audit_logs(
    session: SessionDep,
    current_user: CurrentUser,
    skip: SkipParam = 0,
    limit: LimitParam = 100,
    action: AuditAction | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
):
    return audit_service.get_all(
        session=session,
        skip=skip,
        limit=limit,
        user_id=current_user.id,
        action=action,
        start_time=start_time,
        end_time=end_time,
    )


_RESOURCE_LOG_PAGE_SIZE = 500


def _latest_transfer_time(session: SessionDep, vmid: int) -> datetime | None:
    """這台機器最近一次轉移擁有者的時間；沒有轉移紀錄時為 None。"""
    transfers = audit_service.get_all(
        session=session,
        resource_vmid=vmid,
        action=AuditAction.resource_transfer,
        skip=0,
        limit=1,
    )
    return transfers.data[0].created_at if transfers.data else None


def _mask_other_actors(log: AuditLogPublic, *, viewer_id: object) -> AuditLogPublic:
    """非管理員看別人的紀錄時遮掉來源 IP 與 User-Agent（本人的保留）。"""
    if log.user_id == viewer_id:
        return log
    return log.model_copy(update={"ip_address": None, "user_agent": None})


@router.get("/resources/{vmid}", response_model=AuditLogsPublic)
def get_resource_audit_logs(
    vmid: int,
    session: SessionDep,
    current_user: CurrentUser,
    resource_info: ResourceInfoDep,
    skip: SkipParam = 0,
    limit: LimitParam = 100,
):
    # 用 resource_vmid 而不是 vmid：VMID 會被新機器回收，只比對 vmid 會把前一任
    # 擁有者（別的租戶）的信箱、IP、操作細節一起回給現任擁有者
    if is_admin(current_user):
        return audit_service.get_all(
            session=session, resource_vmid=vmid, skip=skip, limit=limit
        )
    # 非管理員：轉移擁有者後只回轉移時間之後的紀錄（轉移本身的細節含前任
    # 擁有者信箱），且別人的 IP／User-Agent 一律遮掉。先全量撈再截點與遮罩，
    # 否則分頁會把截掉的筆數算進 count、頁面對不起來。
    cutoff = _latest_transfer_time(session, vmid)
    visible: list[AuditLogPublic] = []
    page_skip = 0
    while True:
        page = audit_service.get_all(
            session=session,
            resource_vmid=vmid,
            skip=page_skip,
            limit=_RESOURCE_LOG_PAGE_SIZE,
            start_time=cutoff,
        )
        if cutoff is not None:
            page_data = [log for log in page.data if log.created_at > cutoff]
        else:
            page_data = page.data
        visible.extend(
            _mask_other_actors(log, viewer_id=current_user.id) for log in page_data
        )
        if len(page.data) < _RESOURCE_LOG_PAGE_SIZE:
            break
        page_skip += _RESOURCE_LOG_PAGE_SIZE
    return AuditLogsPublic(
        data=visible[skip : skip + limit], count=len(visible)
    )
