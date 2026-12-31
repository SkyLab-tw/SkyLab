"""首次安裝初始化精靈的業務邏輯。

精靈在 `system_setup.completed` 為 False 時對外開放（免登入），
每個寫入動作都先經過 `ensure_setup_open`；完成後所有精靈端點一律 403，
後續調整改走各系統管理頁面。
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError, PermissionDeniedError
from app.infrastructure.proxmox import (
    fetch_cluster_nodes,
    invalidate_proxmox_client,
    list_node_storages,
    open_client,
    resolve_verify,
)
from app.models import (
    AuditAction,
    ProxmoxNode,
    SubnetConfig,
    SystemSetup,
    User,
    UserRole,
)
from app.repositories import gateway_config as gw_repo
from app.repositories import proxmox_connection as proxmox_connection_repo
from app.repositories import system_setup as system_setup_repo
from app.repositories import user as user_repo
from app.schemas import UserCreate, UserUpdate
from app.schemas.gateway import (
    GatewayCertificateUpdate,
    GatewayConfigPublic,
    GatewayConfigUpdate,
    GatewayConnectionTestResult,
    GatewayInstallOptions,
    GatewayInstallStatus,
    PlatformEntryPublic,
    PlatformEntryUpstreamTest,
    PlatformEntryUpstreamTestRequest,
)
from app.schemas.ip_management import SubnetConfigCreate
from app.schemas.proxmox_config import ProxmoxNodePublic
from app.schemas.setup import (
    SetupAdminCreate,
    SetupAdminResult,
    SetupPlatformEntryUpdate,
    SetupProxmoxCreate,
    SetupProxmoxResult,
    SetupProxmoxTestRequest,
    SetupProxmoxTestResult,
    SetupStatusPublic,
    SetupStepsPublic,
    SetupStoragePublic,
    SetupSubnetResult,
)
from app.services.network import (
    gateway_certificate_service,
    gateway_install_service,
    gateway_service,
    ip_management_service,
    platform_entry_service,
)
from app.services.proxmox import connection_sync_service
from app.services.proxmox.tls_helpers import validate_ca_cert_pem
from app.services.user import audit_service
from app.services.user.password_policy import ensure_password_complexity

logger = logging.getLogger(__name__)


# ── 狀態 ────────────────────────────────────────────────────────────────────


def _steps(session: Session, state: SystemSetup) -> SetupStepsPublic:
    return SetupStepsPublic(
        admin=state.admin_user_id is not None,
        proxmox=bool(proxmox_connection_repo.get_all_connections(session)),
        subnet=ip_management_service.get_subnet_config(session) is not None,
        gateway=gateway_service.to_public_config(
            gw_repo.get_gateway_config(session)
        ).is_configured,
        platform_entry=platform_entry_service.load_entry(session) is not None,
    )


def get_status(*, session: Session) -> SetupStatusPublic:
    state = system_setup_repo.get_system_setup(session=session)
    return SetupStatusPublic(
        completed=state.completed,
        completed_at=state.completed_at,
        steps=_steps(session, state),
    )


def ensure_setup_open(*, session: Session) -> SystemSetup:
    """精靈只在尚未完成時可用；完成後一律 403。"""
    state = system_setup_repo.get_system_setup(session=session)
    if state.completed:
        raise PermissionDeniedError(t("setup.alreadyCompleted"))
    return state


def ensure_setup_actor(
    *, session: Session, actor: User | None = None
) -> SystemSetup:
    """管理員建立後，後續步驟只接受該管理員本人的登入 token。

    第一步完成前還沒有帳號可驗證，維持免登入；一旦 `admin_user_id`
    已設定，匿名請求與其他帳號一律擋下，避免精靈完成前有人匿名改寫
    PVE、網段、Gateway 與平台入口設定。`actor` 由路由從 Authorization
    驗證；沒有 token 時傳 None。
    """
    state = ensure_setup_open(session=session)
    if state.admin_user_id is not None and (
        actor is None
        or actor.id != state.admin_user_id
        or not actor.is_superuser
        or not actor.is_active
    ):
        raise PermissionDeniedError(t("setup.adminLoginRequired"))
    return state


# ── 步驟一：管理員 ────────────────────────────────────────────────────────────


def configure_admin(*, session: Session, data: SetupAdminCreate) -> SetupAdminResult:
    """建立系統管理員；信箱已是超級使用者（例如 .env 預設帳號）時改為接管。

    信箱屬於一般帳號時拒絕：精靈免登入，不能拿來把既有學生／老師帳號升成管理員。
    """
    state = ensure_setup_open(session=session)
    if state.admin_user_id is not None:
        # 第一步已建好管理員：之後的呼叫一律拒絕，免登入的精靈不能再建
        # 第二個管理員、也不能用「接管」改掉既有管理員的密碼。
        raise PermissionDeniedError(t("setup.adminAlreadyConfigured"))
    ensure_password_complexity(data.password)

    existing = user_repo.get_user_by_email(session=session, email=data.email)
    if existing is not None and not existing.is_superuser:
        raise ConflictError(t("setup.emailInUse"))

    if existing is None:
        user = user_repo.create_user(
            session=session,
            user_create=UserCreate(
                email=data.email,
                password=data.password,
                full_name=data.full_name,
                role=UserRole.admin,
                is_active=True,
            ),
        )
        created = True
    else:
        # 接管既有超級使用者：沒填姓名就保留原本的，不要清空
        user_in = UserUpdate(
            password=data.password,
            role=UserRole.admin,
            is_active=True,
        )
        if data.full_name is not None:
            user_in.full_name = data.full_name
        user = user_repo.update_user(
            session=session, db_user=existing, user_in=user_in
        )
        created = False
    session.add(user)
    session.commit()
    session.refresh(user)

    default_admin_disabled = False
    if data.disable_default_admin and user.email != settings.FIRST_SUPERUSER:
        default_admin_disabled = _disable_default_admin(session)

    system_setup_repo.set_admin_user(session=session, user_id=user.id)
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=AuditAction.user_create if created else AuditAction.config_update,
        details=(
            f"Setup wizard: {'created' if created else 'took over'} "
            f"superuser {user.email}"
            + (" and disabled the default admin" if default_admin_disabled else "")
        ),
    )
    return SetupAdminResult(
        email=user.email,
        full_name=user.full_name,
        created=created,
        default_admin_disabled=default_admin_disabled,
    )


def _disable_default_admin(session: Session) -> bool:
    """停用 .env 的 FIRST_SUPERUSER（密碼寫在 .env，安裝後不該再能登入）。"""
    default = user_repo.get_user_by_email(
        session=session, email=settings.FIRST_SUPERUSER
    )
    if default is None or not default.is_active:
        return False
    user_repo.update_user(
        session=session, db_user=default, user_in=UserUpdate(is_active=False)
    )
    session.commit()
    return True


# ── 步驟二：PVE 連線 ──────────────────────────────────────────────────────────


def _collect_storages(
    client: Any, node_names: list[str]
) -> tuple[list[SetupStoragePublic], list[str]]:
    """逐節點抓 storage，同名共享 storage 合併成一筆（列出所有節點）。

    單一節點讀不到 storage 時跳過它、保留其他節點的結果，同時把讀不到的
    節點名稱回傳，讓呼叫端知道哪些節點沒讀到（全部讀不到時不該報成功）。
    """
    merged: OrderedDict[str, SetupStoragePublic] = OrderedDict()
    failed_nodes: list[str] = []
    for node_name in node_names:
        try:
            raw_storages = list_node_storages(client, node_name)
        except Exception as e:
            logger.warning(f"Setup: failed to fetch storage for node {node_name}: {e}")
            failed_nodes.append(node_name)
            continue
        for st in raw_storages:
            if not connection_sync_service.is_usable_storage(st):
                continue
            row = connection_sync_service.storage_row_from_pve(node_name, st)
            key = row["storage"] if row["is_shared"] else f"{node_name}/{row['storage']}"
            if key in merged:
                merged[key].nodes.append(node_name)
                continue
            merged[key] = SetupStoragePublic(
                storage=row["storage"],
                storage_type=row["storage_type"],
                nodes=[node_name],
                can_iso=row["can_iso"],
                can_vm=row["can_vm"],
                can_lxc=row["can_lxc"],
                is_shared=row["is_shared"],
                avail_gb=row["avail_gb"],
            )
    return list(merged.values()), failed_nodes


def test_proxmox(
    *,
    data: SetupProxmoxTestRequest,
    session: Session | None = None,
    actor: User | None = None,
) -> SetupProxmoxTestResult:
    """用表單內容臨時連線：回節點與 storage 清單，讓下一步能用選的而不是用打的。"""
    if session is not None:
        ensure_setup_actor(session=session, actor=actor)
    validate_ca_cert_pem(data.ca_cert)
    try:
        verify_ssl = resolve_verify(
            data.host, data.verify_ssl, data.ca_cert, port=data.port
        )
        raw_nodes = fetch_cluster_nodes(
            host=data.host,
            port=data.port,
            user=data.user,
            password=data.password,
            verify_ssl=verify_ssl,
            timeout=data.api_timeout,
        )
        nodes = connection_sync_service.to_preview_nodes(
            raw_nodes, default_port=data.port
        )
        client = open_client(
            data.host,
            port=data.port,
            user=data.user,
            password=data.password,
            verify_ssl=verify_ssl,
            timeout=data.api_timeout,
        )
        node_names = [n.name for n in nodes]
        storages, failed_nodes = _collect_storages(client, node_names)
        if node_names and len(failed_nodes) == len(node_names):
            # 全部節點的 storage 都讀不到：連線本身通，但 storage 清單是空的，
            # 不能報成功讓管理員以為 PVE 沒有可用的 storage。
            return SetupProxmoxTestResult(
                success=False,
                error=t("setup.storageReadFailed"),
                storage_failed_nodes=failed_nodes,
            )
    except Exception as e:
        logger.warning(f"Setup: Proxmox connection test failed for {data.host}: {e}")
        return SetupProxmoxTestResult(
            success=False, error=t("setup.proxmoxTestFailed")
        )
    return SetupProxmoxTestResult(
        success=True,
        is_cluster=len(nodes) > 1,
        nodes=nodes,
        storages=storages,
        storage_failed_nodes=failed_nodes,
    )


def configure_proxmox(
    *, session: Session, data: SetupProxmoxCreate, actor: User | None = None
) -> SetupProxmoxResult:
    """建立第一組 PVE 連線並立刻同步節點／Storage。

    同步失敗不擋精靈：連線已存好，錯誤帶回給前端顯示，管理員登入後可再同步。
    """
    state = ensure_setup_actor(session=session, actor=actor)
    validate_ca_cert_pem(data.ca_cert)

    existing = proxmox_connection_repo.get_all_connections(session)
    if any(conn.name == data.name for conn in existing):
        # 前一次儲存可能已 commit 但前端逾時重送：同名直接回 409，不要落到
        # 唯一約束的未處理 500。
        raise ConflictError(t("proxmoxConfig.connectionNameExists"))
    is_default = data.is_default or not existing
    try:
        conn = proxmox_connection_repo.create_connection(
            session,
            name=data.name,
            host=data.host,
            port=data.port,
            user=data.user,
            password=data.password,
            verify_ssl=data.verify_ssl,
            ca_cert=data.ca_cert,
            api_timeout=data.api_timeout,
            pool_name=data.pool_name,
            iso_storage=data.iso_storage,
            backup_storage=data.backup_storage,
            task_check_interval=data.task_check_interval,
            gateway_ip=data.gateway_ip,
            default_node=data.default_node,
            enabled=data.enabled,
            is_default=is_default,
        )
    except IntegrityError:
        # 寫入前查重擋不住競態（兩筆同名同時建立）；唯一約束仍是最後防線。
        session.rollback()
        raise ConflictError(t("proxmoxConfig.connectionNameExists")) from None
    invalidate_proxmox_client()

    nodes: list[ProxmoxNode] = []
    storage_count = 0
    sync_error: str | None = None
    try:
        sync_result = connection_sync_service.sync_connection_inventory(
            session, conn
        )
        nodes, storage_count = sync_result
        failed_nodes = getattr(sync_result, "failed_nodes", None) or {}
        if failed_nodes:
            # 主同步成功但個別節點讀不到 Storage：仍要讓精靈顯示出來，
            # 否則管理員以為所有節點的 Storage 都已同步好
            sync_error = "；".join(
                t("proxmoxConfig.syncNodeStorageFailed", node=name, error=reason)
                for name, reason in sorted(failed_nodes.items())
            )
    except ValueError as e:
        sync_error = str(e)
    except Exception as e:
        logger.warning(f"Setup: connection sync failed for {conn.name}: {e}")
        sync_error = t("proxmoxConfig.syncFailed")
    if nodes:
        invalidate_proxmox_client()

    audit_service.log_action(
        session=session,
        user_id=state.admin_user_id,
        action=AuditAction.proxmox_config_update,
        details=(
            f"Setup wizard: created Proxmox connection {conn.name} ({conn.host}), "
            f"synced {len(nodes)} nodes / {storage_count} storages"
            + (f"; sync error: {sync_error}" if sync_error else "")
        ),
    )
    assert conn.id is not None
    return SetupProxmoxResult(
        connection_id=conn.id,
        name=conn.name,
        host=conn.host,
        nodes=[
            ProxmoxNodePublic(
                id=n.id,
                name=n.name,
                host=n.host,
                port=n.port,
                is_primary=n.is_primary,
                is_online=n.is_online,
                last_checked=n.last_checked,
                priority=n.priority,
                enabled=getattr(n, "enabled", True),
            )
            for n in nodes
        ],
        storage_count=storage_count,
        sync_error=sync_error,
    )


# ── 步驟三：IP 網段 ───────────────────────────────────────────────────────────


def configure_subnet(
    *, session: Session, data: SubnetConfigCreate, actor: User | None = None
) -> SetupSubnetResult:
    """寫入實驗室子網設定（與 PUT /ip-management/subnet 同一套驗證）。

    全新安裝底下還沒有任何機器，封鎖網段規則沒有套用對象，這裡不呼叫
    firewall 同步；管理員之後在 IP 管理頁再存一次就會套到各機器。
    """
    state = ensure_setup_actor(session=session, actor=actor)
    config: SubnetConfig = ip_management_service.upsert_subnet_config(
        session,
        cidr=data.cidr,
        gateway=data.gateway,
        bridge_name=data.bridge_name,
        vlan_tag=data.vlan_tag,
        gateway_vm_ip=data.gateway_vm_ip,
        platform_ip=data.platform_ip,
        dns_servers=data.dns_servers,
        extra_blocked_subnets=data.extra_blocked_subnets,
        forward_port_start=data.forward_port_start,
        forward_port_end=data.forward_port_end,
        forward_public_host=data.forward_public_host,
    )
    stats = ip_management_service.get_ip_stats(session)
    audit_service.log_action(
        session=session,
        user_id=state.admin_user_id,
        action=AuditAction.config_update,
        details=f"Setup wizard: configured subnet {config.cidr} on {config.bridge_name}",
    )
    return SetupSubnetResult(
        cidr=config.cidr,
        gateway=config.gateway,
        bridge_name=config.bridge_name,
        vlan_tag=config.vlan_tag,
        gateway_vm_ip=config.gateway_vm_ip,
        platform_ip=config.platform_ip,
        dns_servers=ip_management_service.get_dns_servers(config),
        total_ips=stats["total"],
        available_ips=stats["available"],
    )


# ── 步驟四：Gateway ───────────────────────────────────────────────────────────


def get_gateway(*, session: Session, actor: User | None = None) -> GatewayConfigPublic:
    ensure_setup_actor(session=session, actor=actor)
    return gateway_service.to_public_config(gw_repo.get_gateway_config(session))


def configure_gateway(
    *, session: Session, data: GatewayConfigUpdate, actor: User | None = None
) -> GatewayConfigPublic:
    """存 Gateway 的 SSH 連線設定；還沒有金鑰就順便產生一組。

    回傳的公鑰要由管理員自己貼到 Gateway 的 authorized_keys，之後才測得通。
    已經有金鑰時不重產：否則重填一次表單就會讓貼好的公鑰失效。
    """
    state = ensure_setup_actor(session=session, actor=actor)
    config = gw_repo.upsert_connection_settings(
        session=session,
        host=data.host.strip(),
        ssh_port=data.ssh_port,
        ssh_user=data.ssh_user.strip() or "root",
    )
    generated = False
    if not config.encrypted_private_key:
        private_key_pem, public_key = gateway_service.generate_ed25519_keypair()
        config = gw_repo.save_keypair(
            session=session, private_key_pem=private_key_pem, public_key=public_key
        )
        generated = True
    audit_service.log_action(
        session=session,
        user_id=state.admin_user_id,
        action=AuditAction.gateway_config_update,
        details=(
            f"Setup wizard: gateway config host={config.host} port={config.ssh_port} "
            f"user={config.ssh_user}" + (" (generated SSH keypair)" if generated else "")
        ),
    )
    return gateway_service.to_public_config(config)


def test_gateway(
    *, session: Session, actor: User | None = None
) -> GatewayConnectionTestResult:
    ensure_setup_actor(session=session, actor=actor)
    success, message = gateway_service.test_saved_connection(session)
    return GatewayConnectionTestResult(success=success, message=message)


def get_gateway_install(
    *, session: Session, actor: User | None = None
) -> GatewayInstallStatus:
    ensure_setup_actor(session=session, actor=actor)
    return gateway_install_service.get_install_status(session=session)


def start_gateway_install(
    *, session: Session, options: GatewayInstallOptions, actor: User | None = None
) -> GatewayInstallStatus:
    state = ensure_setup_actor(session=session, actor=actor)
    result = gateway_install_service.start_install(session=session, options=options)
    audit_service.log_action(
        session=session,
        user_id=state.admin_user_id,
        action=AuditAction.gateway_service_control,
        details=(
            "Setup wizard: started gateway one-click install: "
            f"ingress={options.ingress_interface} vm={options.vm_interface} "
            f"snat={options.snat_address} wg_port={options.listen_port} "
            f"forward={options.forward_port_start}:{options.forward_port_end}"
        ),
    )
    return result


# ── 步驟五：平台入口 ──────────────────────────────────────────────────────────


def get_platform_entry(
    *, session: Session, actor: User | None = None
) -> PlatformEntryPublic:
    ensure_setup_actor(session=session, actor=actor)
    return platform_entry_service.get_config(session)


def test_platform_entry_upstream(
    *, session: Session, data: PlatformEntryUpstreamTestRequest, actor: User | None = None
) -> PlatformEntryUpstreamTest:
    ensure_setup_actor(session=session, actor=actor)
    return platform_entry_service.test_upstream(
        session, data.upstream_host, data.upstream_port
    )


def configure_platform_entry(
    *, session: Session, data: SetupPlatformEntryUpdate, actor: User | None = None
) -> PlatformEntryPublic:
    """存平台入口並同步到 Gateway；有填憑證路徑就先存（HTTPS 用管理員自備的憑證）。"""
    state = ensure_setup_actor(session=session, actor=actor)
    cert_path = (data.ssl_certificate_path or "").strip()
    key_path = (data.ssl_certificate_key_path or "").strip()
    if cert_path or key_path:
        gateway_certificate_service.save_config(
            session,
            GatewayCertificateUpdate(
                ssl_certificate_path=cert_path, ssl_certificate_key_path=key_path
            ),
        )
    result = platform_entry_service.save_config(session, data)
    audit_service.log_action(
        session=session,
        user_id=state.admin_user_id,
        action=AuditAction.gateway_config_write,
        details=(
            f"Setup wizard: platform entry enabled={result.enabled} "
            f"domain={result.domain or '-'} "
            f"upstream={result.upstream_host or '-'}:{result.upstream_port} "
            f"https={result.enable_https}"
            + (f" (saved certificate paths {cert_path}, {key_path})" if cert_path else "")
        ),
    )
    return result


# ── 完成 ────────────────────────────────────────────────────────────────────


def complete(*, session: Session, actor: User | None = None) -> SystemSetup:
    """標記初始化完成；至少要先建立管理員，PVE 與子網可以之後再補。"""
    state = ensure_setup_actor(session=session, actor=actor)
    if state.admin_user_id is None:
        raise BadRequestError(t("setup.adminRequired"))
    admin: User | None = session.get(User, state.admin_user_id)
    if admin is None or not admin.is_active or not admin.is_superuser:
        raise BadRequestError(t("setup.adminRequired"))

    state = system_setup_repo.mark_completed(session=session)
    audit_service.log_action(
        session=session,
        user_id=state.admin_user_id,
        action=AuditAction.config_update,
        details="Setup wizard completed",
    )
    return state
