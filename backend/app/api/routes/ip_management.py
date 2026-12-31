"""IP 管理 API — 子網配置與 IP 分配查詢（僅管理員）"""

import logging

from fastapi import APIRouter

from app.api.deps import AdminUser, CurrentUser, SessionDep
from app.models import AuditAction
from app.schemas.common import Message
from app.schemas.ip_management import (
    BlockSyncError,
    BlockSyncSummary,
    IpAllocationListResponse,
    IpAllocationPublic,
    SubnetConfigCreate,
    SubnetConfigPublic,
    SubnetStatusResponse,
)
from app.services.network import ip_management_service
from app.services.user import audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ip-management", tags=["ip-management"])


# ─── 子網配置 ──────────────────────────────────────────────────────────────────


def _block_sync_summary(stats: dict) -> BlockSyncSummary:
    """把 firewall_service 的逐台統計整理成 API 摘要。"""
    extra = stats.get("extra_blocks", {}) or {}
    errors = [
        BlockSyncError(vmid=item.get("vmid"), error=str(item.get("error", "")))
        for item in extra.get("errors", [])
    ]
    return BlockSyncSummary(
        targets=list(extra.get("targets", [])),
        created=len(extra.get("created", [])),
        updated=len(extra.get("updated", [])),
        skipped=len(extra.get("skipped", [])),
        deleted=len(extra.get("deleted", [])),
        errors=errors,
    )


def _subnet_summary(config) -> str:
    """把子網設定濃縮成稽核用的摘要（存檔前先取，存檔後 ORM 物件會被改寫）。"""
    if config is None:
        return "none"
    blocked = ip_management_service.get_extra_blocked_subnets(config)
    return (
        f"cidr={config.cidr} gateway={config.gateway} "
        f"gateway_vm_ip={config.gateway_vm_ip} "
        f"platform_ip={config.platform_ip or '-'} "
        f"blocked={','.join(blocked) or '-'}"
    )


def _subnet_public(
    session: SessionDep,
    config,
    block_sync: BlockSyncSummary | None = None,
    forward_ufw_sync: str | None = None,
) -> SubnetConfigPublic:
    stats = ip_management_service.get_ip_stats(session)
    return SubnetConfigPublic(
        cidr=config.cidr,
        gateway=config.gateway,
        bridge_name=config.bridge_name,
        vlan_tag=config.vlan_tag,
        gateway_vm_ip=config.gateway_vm_ip,
        platform_ip=config.platform_ip,
        dns_servers=ip_management_service.get_dns_servers(config),
        extra_blocked_subnets=ip_management_service.get_extra_blocked_subnets(config),
        forward_port_start=config.forward_port_start,
        forward_port_end=config.forward_port_end,
        forward_public_host=config.forward_public_host,
        updated_at=config.updated_at,
        total_ips=stats["total"],
        used_ips=stats["used"],
        available_ips=stats["available"],
        block_sync=block_sync,
        forward_ufw_sync=forward_ufw_sync,
    )


@router.get("/subnet", response_model=SubnetConfigPublic | None)
def get_subnet_config(session: SessionDep, _: AdminUser):
    """取得子網配置"""
    config = ip_management_service.get_subnet_config(session)
    if config is None:
        return None
    return _subnet_public(session, config)


@router.put("/subnet", response_model=SubnetConfigPublic)
def upsert_subnet_config(
    session: SessionDep,
    current_user: AdminUser,
    body: SubnetConfigCreate,
):
    """設定或更新子網配置"""
    # upsert 會改寫既有的 ORM 物件，存檔前的摘要要先取
    previous_config = ip_management_service.get_subnet_config(session)
    previous_summary = _subnet_summary(previous_config)
    config = ip_management_service.upsert_subnet_config(
        session,
        cidr=body.cidr,
        gateway=body.gateway,
        bridge_name=body.bridge_name,
        vlan_tag=body.vlan_tag,
        gateway_vm_ip=body.gateway_vm_ip,
        platform_ip=body.platform_ip,
        dns_servers=body.dns_servers,
        extra_blocked_subnets=body.extra_blocked_subnets,
        forward_port_start=body.forward_port_start,
        forward_port_end=body.forward_port_end,
        forward_public_host=body.forward_public_host,
    )
    # 同步所有 VM/LXC 的封鎖規則 dest 為新子網與額外封鎖網段。
    # 設定存進 DB 不代表機器上真的套用成功，結果一律跟著回應回去，
    # 讓管理員看得到哪幾台沒套到，而不是只留在後端 log 裡。
    try:
        from app.services.network import firewall_service
        block_sync = _block_sync_summary(
            firewall_service.sync_extra_block_rules()
        )
    except Exception as e:
        logger.exception("同步額外封鎖網段規則失敗")
        block_sync = BlockSyncSummary(
            targets=body.extra_blocked_subnets,
            errors=[BlockSyncError(vmid=None, error=str(e))],
        )
    if block_sync.errors:
        logger.warning(
            "額外封鎖網段同步有 %d 筆失敗，已隨回應回報管理員",
            len(block_sync.errors),
        )
    # 每次存檔都把 Gateway 的 UFW 放行範圍同步成目前的配號池，否則
    # nginx 監聽新範圍、外部連入仍被舊規則擋住。同步是冪等的（先刪掉
    # 備註為 SkyLab port forwarding 的舊規則再放行新範圍），所以配號池
    # 沒變也要重試：上次同步失敗時設定已存進 DB，若只在範圍改變時才
    # 同步，再存一次會因「沒變」被跳過，失敗永遠不會被重試。設定已存
    # 進 DB，同步失敗不擋存檔：記 ERROR、寫進稽核，並隨回應回報給畫面。
    try:
        from app.services.network import gateway_service

        synced = gateway_service.sync_forward_port_range(
            session, body.forward_port_start, body.forward_port_end
        )
        forward_sync = "synced" if synced else "not_configured"
    except Exception:
        logger.exception("同步 Gateway UFW 對外 port 放行範圍失敗")
        forward_sync = "failed"
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.config_update,
        details=(
            f"Updated subnet config: {previous_summary} -> "
            f"cidr={body.cidr} gateway={body.gateway} "
            f"gateway_vm_ip={body.gateway_vm_ip} "
            f"platform_ip={body.platform_ip or '-'} "
            f"blocked={','.join(body.extra_blocked_subnets) or '-'} "
            f"block_sync_errors={len(block_sync.errors)} "
            f"forward_ufw_sync={forward_sync}"
        ),
    )
    return _subnet_public(session, config, block_sync, forward_sync)


@router.delete("/subnet", response_model=Message)
def delete_subnet_config(session: SessionDep, current_user: AdminUser):
    """刪除子網配置（需先移除所有 VM/LXC IP 分配）"""
    previous_summary = _subnet_summary(ip_management_service.get_subnet_config(session))
    ip_management_service.delete_subnet_config(session)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.config_update,
        details=f"Deleted subnet config: {previous_summary}",
    )
    return Message(message="子網配置已刪除")


# ─── IP 分配查詢 ───────────────────────────────────────────────────────────────


@router.get("/allocations", response_model=IpAllocationListResponse)
def list_allocations(session: SessionDep, _: AdminUser):
    """列出所有 IP 分配記錄"""
    allocs = ip_management_service.get_all_allocations(session)
    items = [
        IpAllocationPublic(
            ip_address=a.ip_address,
            purpose=a.purpose,
            vmid=a.vmid,
            description=a.description,
            allocated_at=a.allocated_at,
        )
        for a in allocs
    ]
    return IpAllocationListResponse(allocations=items, total=len(items))


# ─── 狀態 ─────────────────────────────────────────────────────────────────────


@router.get("/status", response_model=SubnetStatusResponse)
def get_subnet_status(session: SessionDep, _: CurrentUser):
    """取得子網配置狀態（所有登入使用者可查詢）"""
    config = ip_management_service.get_subnet_config(session)
    if config is None:
        return SubnetStatusResponse(configured=False)
    stats = ip_management_service.get_ip_stats(session)
    return SubnetStatusResponse(
        configured=True,
        cidr=config.cidr,
        bridge_name=config.bridge_name,
        vlan_tag=config.vlan_tag,
        total_ips=stats["total"],
        used_ips=stats["used"],
        available_ips=stats["available"],
    )
