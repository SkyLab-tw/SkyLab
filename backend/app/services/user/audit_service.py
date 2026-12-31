import csv
import io
import uuid
from collections.abc import Iterator
from datetime import datetime

from sqlmodel import Session, col, select

from app.core.permissions import is_admin
from app.core.request_context import get_request_context
from app.models import AuditAction, AuditLog, User
from app.repositories import audit_log as audit_repo
from app.schemas import (
    AuditActionMeta,
    AuditLogPublic,
    AuditLogsPublic,
    AuditLogStats,
    AuditUserOption,
)
from app.utils.csv import csv_safe as _csv_safe

# Categorisation used by the admin UI to group actions in dropdowns and badges.
ACTION_CATEGORY: dict[AuditAction, str] = {
    # 認證
    AuditAction.login_success: "auth",
    AuditAction.login_failed: "auth",
    AuditAction.login_google_success: "auth",
    AuditAction.login_google_failed: "auth",
    AuditAction.login_ldap_success: "auth",
    AuditAction.login_ldap_failed: "auth",
    AuditAction.login_totp_failed: "auth",
    AuditAction.totp_enable: "auth",
    AuditAction.totp_disable: "auth",
    AuditAction.totp_admin_reset: "auth",
    AuditAction.password_change: "auth",
    AuditAction.password_recovery_request: "auth",
    AuditAction.password_reset: "auth",
    # 資源
    AuditAction.vm_create: "resource",
    AuditAction.lxc_create: "resource",
    AuditAction.resource_start: "resource",
    AuditAction.resource_stop: "resource",
    AuditAction.resource_reboot: "resource",
    AuditAction.resource_shutdown: "resource",
    AuditAction.resource_reset: "resource",
    AuditAction.resource_delete: "resource",
    AuditAction.resource_extend_session: "resource",
    AuditAction.resource_share_update: "resource",
    AuditAction.resource_transfer: "resource",
    AuditAction.credential_update: "resource",
    AuditAction.snapshot_create: "resource",
    AuditAction.snapshot_delete: "resource",
    AuditAction.snapshot_rollback: "resource",
    AuditAction.backup_create: "resource",
    AuditAction.backup_restore: "resource",
    AuditAction.backup_delete: "resource",
    AuditAction.spec_change_request: "resource",
    AuditAction.spec_change_apply: "resource",
    AuditAction.gpu_change: "resource",
    AuditAction.resource_node_move: "resource",
    AuditAction.spec_direct_update: "resource",
    AuditAction.expiry_direct_update: "resource",
    AuditAction.config_update: "resource",
    AuditAction.teaching_class_late_join: "resource",
    # 申請
    AuditAction.vm_request_submit: "request",
    AuditAction.vm_request_submit_auto_approved: "request",
    AuditAction.vm_request_review: "request",
    AuditAction.vm_request_expired: "request",
    AuditAction.ai_api_request_submit: "request",
    AuditAction.ai_api_request_review: "request",
    AuditAction.quick_practice_machine_create: "request",
    # 使用者 / 群組
    AuditAction.user_create: "user",
    AuditAction.user_update: "user",
    AuditAction.user_delete: "user",
    AuditAction.user_group_create: "user",
    AuditAction.user_group_update: "user",
    AuditAction.user_group_delete: "user",
    AuditAction.user_group_member_add: "user",
    AuditAction.user_group_member_remove: "user",
    # 防火牆
    AuditAction.firewall_layout_update: "firewall",
    AuditAction.firewall_connection_create: "firewall",
    AuditAction.firewall_connection_delete: "firewall",
    AuditAction.firewall_rule_create: "firewall",
    AuditAction.firewall_rule_update: "firewall",
    AuditAction.firewall_rule_delete: "firewall",
    AuditAction.reverse_proxy_rule_update: "firewall",
    AuditAction.reverse_proxy_rule_delete: "firewall",
    AuditAction.reverse_proxy_rule_sync: "firewall",
    # Gateway
    AuditAction.gateway_config_update: "gateway",
    AuditAction.gateway_keypair_generate: "gateway",
    AuditAction.gateway_config_write: "gateway",
    AuditAction.gateway_service_control: "gateway",
    # Cloudflare
    AuditAction.cloudflare_config_update: "system",
    AuditAction.cloudflare_zone_create: "system",
    AuditAction.cloudflare_dns_record_create: "system",
    AuditAction.cloudflare_dns_record_update: "system",
    AuditAction.cloudflare_dns_record_delete: "system",
    # Proxmox
    AuditAction.proxmox_config_update: "system",
    AuditAction.proxmox_node_update: "system",
    AuditAction.proxmox_storage_update: "system",
    AuditAction.proxmox_sync_nodes: "system",
    AuditAction.proxmox_sync_now: "system",
    # AI API credential
    AuditAction.ai_api_credential_rotate: "ai",
    AuditAction.ai_api_credential_delete: "ai",
    AuditAction.ai_api_credential_update: "ai",
    # AI 助理的 SSH 遠端執行
    AuditAction.ai_ssh_exec: "ai",
    AuditAction.ai_ssh_exec_blocked: "ai",
    AuditAction.ai_guest_diagnostic: "ai",
    # 反挖礦
    AuditAction.mining_detected: "security",
    AuditAction.mining_suspend: "security",
    AuditAction.mining_ban: "security",
    AuditAction.mining_dismiss: "security",
    AuditAction.mining_exempt_change: "security",
    # 資源回收桶
    AuditAction.recycle_bin_trash: "recycle_bin",
    AuditAction.recycle_bin_restore: "recycle_bin",
    AuditAction.recycle_bin_purge: "recycle_bin",
}


def log_action(
    *,
    session: Session,
    user_id: uuid.UUID | None,
    vmid: int | None = None,
    action: AuditAction | str,
    details: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
    commit: bool = True,
) -> AuditLog:
    """Record an audit log entry.

    If ``ip_address`` / ``user_agent`` are not explicitly provided, they are
    pulled from the per-request ContextVar populated by RequestContextMiddleware.
    Background jobs (no request) simply get None values.
    """
    if ip_address is None or user_agent is None:
        ctx = get_request_context()
        if ip_address is None:
            ip_address = ctx.ip_address
        if user_agent is None:
            user_agent = ctx.user_agent

    return audit_repo.create_audit_log(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action=action,
        details=details,
        ip_address=ip_address,
        user_agent=user_agent,
        commit=commit,
    )


def get_all(
    *,
    session: Session,
    skip: int = 0,
    limit: int = 100,
    vmid: int | None = None,
    resource_vmid: int | None = None,
    user_id: uuid.UUID | None = None,
    action: AuditAction | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
) -> AuditLogsPublic:
    logs, count = audit_repo.get_audit_logs(
        session=session,
        skip=skip,
        limit=limit,
        vmid=vmid,
        resource_vmid=resource_vmid,
        user_id=user_id,
        action=action,
        start_time=start_time,
        end_time=end_time,
        ip_address=ip_address,
        search=search,
    )
    return AuditLogsPublic(data=[_to_public(log) for log in logs], count=count)


def _mask_other_actors(log: AuditLogPublic, *, viewer_id: uuid.UUID) -> AuditLogPublic:
    """非管理員看別人的紀錄時遮掉來源 IP 與 User-Agent（本人的保留）。"""
    if log.user_id == viewer_id:
        return log
    return log.model_copy(update={"ip_address": None, "user_agent": None})


def get_resource_logs(
    *,
    session: Session,
    viewer: User,
    vmid: int,
    skip: int = 0,
    limit: int = 100,
) -> AuditLogsPublic:
    """單台機器的操作紀錄。

    用 resource_vmid 而不是 vmid：VMID 會被新機器回收，只比對 vmid 會把前一任
    擁有者（別的租戶）的信箱、IP、操作細節一起回給現任擁有者。

    管理員看全部；非管理員只看最近一次轉移擁有者之後的紀錄（轉移本身的細節
    含前任擁有者信箱），且別人紀錄的來源 IP／User-Agent 遮掉（本人的保留）。
    截點與分頁交給資料庫查，不把整台機器的紀錄讀進記憶體再切頁。
    """
    if is_admin(viewer):
        logs, count = audit_repo.get_audit_logs(
            session=session, resource_vmid=vmid, skip=skip, limit=limit
        )
        return AuditLogsPublic(data=[_to_public(log) for log in logs], count=count)

    transfers, _ = audit_repo.get_audit_logs(
        session=session,
        resource_vmid=vmid,
        action=AuditAction.resource_transfer,
        skip=0,
        limit=1,
    )
    cutoff = transfers[0].created_at if transfers else None
    logs, count = audit_repo.get_audit_logs(
        session=session,
        resource_vmid=vmid,
        skip=skip,
        limit=limit,
        created_after=cutoff,
    )
    return AuditLogsPublic(
        data=[
            _mask_other_actors(_to_public(log), viewer_id=viewer.id) for log in logs
        ],
        count=count,
    )


def get_stats(
    *,
    session: Session,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> AuditLogStats:
    raw = audit_repo.get_audit_stats(
        session=session, start_time=start_time, end_time=end_time
    )
    return AuditLogStats(**raw)


def list_action_metas() -> list[AuditActionMeta]:
    """Return all known audit actions with their UI category."""
    return [
        AuditActionMeta(value=a.value, category=ACTION_CATEGORY.get(a, "other"))
        for a in AuditAction
    ]


def list_audit_users(*, session: Session) -> list[AuditUserOption]:
    """List users that ever appeared as audit log actors (for filter dropdown)."""
    stmt = (
        select(User)
        .where(
            col(User.id).in_(
                select(AuditLog.user_id).where(col(AuditLog.user_id).is_not(None))
            )
        )
        .order_by(User.email)
    )
    return [
        AuditUserOption(id=u.id, email=u.email, full_name=u.full_name)
        for u in session.exec(stmt).all()
    ]


EXPORT_CSV_HEADER = [
    "id",
    "created_at",
    "action",
    "user_email",
    "user_full_name",
    "vmid",
    "ip_address",
    "user_agent",
    "details",
]

#: 匯出上限的硬天花板；路由的 ``limit`` 參數不得超過這個值
EXPORT_MAX_ROWS = 50000


def export_csv_chunks(
    *,
    session: Session,
    vmid: int | None = None,
    user_id: uuid.UUID | None = None,
    action: AuditAction | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    ip_address: str | None = None,
    search: str | None = None,
    limit: int = EXPORT_MAX_ROWS,
    with_bom: bool = False,
) -> Iterator[str]:
    """Yield the export CSV a row at a time, so nothing is fully buffered.

    ``with_bom`` prepends a UTF-8 BOM so Excel opens Chinese text correctly.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)

    def flush() -> str:
        text = buf.getvalue()
        buf.seek(0)
        buf.truncate(0)
        return text

    writer.writerow(EXPORT_CSV_HEADER)
    yield ("﻿" if with_bom else "") + flush()

    logs = audit_repo.stream_audit_logs_for_export(
        session=session,
        vmid=vmid,
        user_id=user_id,
        action=action,
        start_time=start_time,
        end_time=end_time,
        ip_address=ip_address,
        search=search,
        max_rows=max(1, min(limit, EXPORT_MAX_ROWS)),
    )
    for log in logs:
        writer.writerow([
            str(log.id),
            log.created_at.isoformat(),
            log.action.value if hasattr(log.action, "value") else str(log.action),
            _csv_safe(log.user.email if log.user else None),
            _csv_safe(log.user.full_name if log.user else None),
            log.vmid or "",
            _csv_safe(log.ip_address),
            _csv_safe(log.user_agent),
            _csv_safe(log.details),
        ])
        yield flush()


def _to_public(log: AuditLog) -> AuditLogPublic:
    return AuditLogPublic(
        id=log.id,
        user_id=log.user_id,
        user_email=log.user.email if log.user else None,
        user_full_name=log.user.full_name if log.user else None,
        vmid=log.vmid,
        resource_vmid=log.resource_vmid,
        action=log.action,
        details=log.details,
        ip_address=log.ip_address,
        user_agent=log.user_agent,
        created_at=log.created_at,
    )
