"""Gateway VM 管理 API（僅管理員）"""

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse

from app.api.deps import AdminUser, SessionDep
from app.core.i18n import t
from app.core.request_context import get_request_context
from app.exceptions import AppError, BadRequestError
from app.models import AuditAction, GatewayConfig
from app.repositories import gateway_config as gw_repo
from app.schemas.common import Message
from app.schemas.gateway import (
    GatewayCertificatePublic,
    GatewayCertificateStatus,
    GatewayCertificateUpdate,
    GatewayConfigPublic,
    GatewayConfigUpdate,
    GatewayConnectionTestResult,
    GatewayInstallOptions,
    GatewayInstallStatus,
    GatewayWireGuardOverview,
    PlatformEntryPublic,
    PlatformEntryStatus,
    PlatformEntryUpdate,
    PlatformEntryUpstreamTest,
    PlatformEntryUpstreamTestRequest,
    ServiceActionResult,
    ServiceConfigRead,
    ServiceConfigWrite,
    ServiceStatusResult,
)
from app.services.network import (
    gateway_certificate_service,
    gateway_install_service,
    gateway_service,
    platform_entry_service,
)
from app.services.user import audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/gateway", tags=["gateway"])

_VALID_SERVICES = {"nginx", "wireguard"}
_CONFIGURABLE_SERVICES = {"nginx"}


def _require_valid_service(service: str) -> None:
    if service not in _VALID_SERVICES:
        raise HTTPException(
            status_code=400, detail=t("gateway.unknown_service", service=service)
        )


def _require_configurable_service(service: str) -> None:
    if service not in _CONFIGURABLE_SERVICES:
        raise HTTPException(
            status_code=400, detail=t("gateway.service_config_not_exposed", service=service)
        )


def _to_public(config: GatewayConfig | None) -> GatewayConfigPublic:
    return gateway_service.to_public_config(config)


# ─── 連線設定 ──────────────────────────────────────────────────────────────────


@router.get("/config", response_model=GatewayConfigPublic)
def get_config(session: SessionDep, _: AdminUser):
    """取得 Gateway VM 連線設定（含公鑰）"""
    return _to_public(gw_repo.get_gateway_config(session))


@router.put("/config", response_model=GatewayConfigPublic)
def update_config(
    data: GatewayConfigUpdate,
    session: SessionDep,
    current_user: AdminUser,
):
    """更新 Gateway VM 連線設定（IP / SSH port / user）"""
    config = gw_repo.upsert_connection_settings(
        session=session,
        host=data.host,
        ssh_port=data.ssh_port,
        ssh_user=data.ssh_user,
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.gateway_config_update,
        details=(
            f"Updated gateway config: host={data.host} "
            f"port={data.ssh_port} user={data.ssh_user}"
        ),
    )
    return _to_public(config)


@router.post("/generate-keypair", response_model=GatewayConfigPublic)
def generate_keypair(session: SessionDep, current_user: AdminUser):
    """生成新的 ED25519 SSH Keypair 並儲存（原有私鑰將被覆蓋）"""
    private_key_pem, public_key = gateway_service.generate_ed25519_keypair()
    config = gw_repo.save_keypair(
        session=session,
        private_key_pem=private_key_pem,
        public_key=public_key,
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.gateway_keypair_generate,
        details="Generated new ED25519 SSH keypair for Gateway VM",
    )
    return _to_public(config)


@router.post("/test-connection", response_model=GatewayConnectionTestResult)
def test_connection(session: SessionDep, _: AdminUser):
    """測試 SSH 連線到 Gateway VM"""
    success, message = gateway_service.test_saved_connection(session)
    return GatewayConnectionTestResult(success=success, message=message)


@router.post("/reset-host-key", response_model=Message)
def reset_host_key(session: SessionDep, current_user: AdminUser) -> Message:
    """清除 Gateway VM 的 pinned SSH host key（VM 重灌後 host key 變更時使用）"""
    host = gateway_service.reset_host_key(session=session)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.gateway_config_update,
        details=f"Reset pinned SSH host key for gateway host {host}",
    )
    return Message(message=t("gateway.host_key_reset", host=host))


# ─── 安裝腳本下載 ──────────────────────────────────────────────────────────────


@router.get("/install-script")
def download_install_script(_: AdminUser):
    """下載 Gateway VM 安裝腳本"""
    script_path = gateway_install_service.install_script_path()
    if not script_path.is_file():
        raise HTTPException(
            status_code=404, detail=t("gateway.install_script_missing")
        )
    return FileResponse(
        path=script_path,
        media_type="text/x-sh",
        filename="install-gateway.sh",
    )


# ─── 一鍵安裝服務 ──────────────────────────────────────────────────────────────


@router.get("/install", response_model=GatewayInstallStatus)
def get_install_status(session: SessionDep, _: AdminUser):
    """經 SSH 讀取 Gateway 上的安裝狀態、日誌、網卡與已安裝元件"""
    return gateway_install_service.get_install_status(session=session)


@router.post("/install", response_model=GatewayInstallStatus, status_code=202)
def start_install(
    options: GatewayInstallOptions,
    session: SessionDep,
    current_user: AdminUser,
):
    """用已綁定的 SSH 金鑰上傳 install.sh，在 Gateway 背景執行（nginx／WireGuard）"""
    result = gateway_install_service.start_install(session=session, options=options)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.gateway_service_control,
        details=(
            "Started gateway one-click install: "
            f"ingress={options.ingress_interface} vm={options.vm_interface} "
            f"snat={options.snat_address} wg_port={options.listen_port} "
            f"forward={options.forward_port_start}:{options.forward_port_end} "
            f"monitoring={','.join(options.monitoring_allow_from) or '-'}"
        ),
    )
    return result


# ─── HTTPS 憑證（管理員自備，平台入口與 VM 網域共用）────────────────────────


@router.get("/certificate", response_model=GatewayCertificatePublic)
def get_certificate(session: SessionDep, _: AdminUser) -> GatewayCertificatePublic:
    """取得 HTTPS 憑證設定（Gateway 上的憑證／私鑰路徑）"""
    return gateway_certificate_service.get_config(session)


@router.put("/certificate", response_model=GatewayCertificatePublic)
def update_certificate(
    data: GatewayCertificateUpdate,
    session: SessionDep,
    current_user: AdminUser,
) -> GatewayCertificatePublic:
    """儲存憑證路徑：先在 Gateway 上檢查憑證，再重寫 nginx 設定並 reload"""
    result = gateway_certificate_service.save_config(session, data)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.gateway_config_write,
        details=(
            f"Updated gateway HTTPS certificate: cert={result.ssl_certificate_path or '-'} "
            f"key={result.ssl_certificate_key_path or '-'}"
        ),
    )
    return result


@router.get("/certificate/status", response_model=GatewayCertificateStatus)
def get_certificate_status(session: SessionDep, _: AdminUser) -> GatewayCertificateStatus:
    """經 SSH 檢查 Gateway 上的憑證：讀得到、私鑰配對、到期日、涵蓋哪些網域"""
    return gateway_certificate_service.get_status(session)


# ─── 平台入口（主系統經 Gateway nginx 對外）──────────────────────────────────


@router.get("/platform-entry", response_model=PlatformEntryPublic)
def get_platform_entry(session: SessionDep, _: AdminUser) -> PlatformEntryPublic:
    """取得平台入口設定"""
    return platform_entry_service.get_config(session)


@router.put("/platform-entry", response_model=PlatformEntryPublic)
def update_platform_entry(
    data: PlatformEntryUpdate,
    session: SessionDep,
    current_user: AdminUser,
) -> PlatformEntryPublic:
    """儲存平台入口並同步到 Gateway 的 nginx（先從 Gateway 測試上游，連不到不存）"""
    result = platform_entry_service.save_config(session, data)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.gateway_config_write,
        details=(
            f"Updated platform entry: enabled={result.enabled} domain={result.domain or '-'} "
            f"upstream={result.upstream_host or '-'}:{result.upstream_port} "
            f"https={result.enable_https}"
        ),
    )
    return result


@router.post("/platform-entry/test-upstream", response_model=PlatformEntryUpstreamTest)
def test_platform_entry_upstream(
    body: PlatformEntryUpstreamTestRequest, session: SessionDep, _: AdminUser
) -> PlatformEntryUpstreamTest:
    """從 Gateway 連一次主系統入口，回報通不通（不儲存）"""
    return platform_entry_service.test_upstream(
        session, body.upstream_host, body.upstream_port
    )


@router.get("/platform-entry/status", response_model=PlatformEntryStatus)
def get_platform_entry_status(
    request: Request, session: SessionDep, _: AdminUser
) -> PlatformEntryStatus:
    """經 SSH 讀回 Gateway 上實際套用的平台入口、憑證與上游狀態"""
    return platform_entry_service.get_status(
        session,
        observed_client_ip=get_request_context().ip_address,
        observed_scheme=request.headers.get("x-forwarded-proto") or request.url.scheme,
    )


# ─── 服務設定檔管理 ────────────────────────────────────────────────────────────


@router.get("/services/{service}/config", response_model=ServiceConfigRead)
def read_config(service: str, session: SessionDep, _: AdminUser):
    """讀取 Gateway VM 上指定服務的設定檔"""
    _require_configurable_service(service)
    try:
        content = gateway_service.read_service_config(session=session, service=service)
        return ServiceConfigRead(service=service, content=content)
    except AppError:
        raise
    except Exception:
        logger.exception("讀取 %s 服務設定檔失敗", service)
        raise HTTPException(
            status_code=502,
            detail=t("gateway.service_config_read_failed", service=service),
        )


@router.put("/services/{service}/config", response_model=Message)
def write_config(
    service: str,
    body: ServiceConfigWrite,
    session: SessionDep,
    current_user: AdminUser,
):
    """寫入設定檔到 Gateway VM"""
    _require_configurable_service(service)
    try:
        gateway_service.write_service_config(
            session=session, service=service, content=body.content
        )
        audit_service.log_action(
            session=session,
            user_id=current_user.id,
            action=AuditAction.gateway_config_write,
            details=f"Wrote {service} config to Gateway VM ({len(body.content)} bytes)",
        )
        return Message(message=t("gateway.service_config_saved", service=service))
    except AppError:
        raise
    except Exception:
        logger.exception("寫入 %s 服務設定檔失敗", service)
        raise HTTPException(
            status_code=502,
            detail=t("gateway.service_config_write_failed", service=service),
        )


# ─── 服務控制 ──────────────────────────────────────────────────────────────────


@router.get("/services/{service}/status", response_model=ServiceStatusResult)
def service_status(service: str, session: SessionDep, _: AdminUser):
    """取得服務運行狀態"""
    _require_valid_service(service)
    try:
        active, status_text = gateway_service.get_service_status(
            session=session, service=service
        )
        return ServiceStatusResult(
            service=service, active=active, status_text=status_text
        )
    except AppError:
        raise
    except Exception:
        logger.exception("取得 %s 服務狀態失敗", service)
        raise HTTPException(
            status_code=502,
            detail=t("gateway.service_status_failed", service=service),
        )


@router.get("/wireguard/overview", response_model=GatewayWireGuardOverview)
def get_wireguard_overview(session: SessionDep, _: AdminUser):
    """取得不含私鑰與 peer 公鑰的 WireGuard 運行摘要。"""
    try:
        return gateway_service.get_wireguard_overview(session=session)
    except AppError:
        raise
    except Exception:
        logger.exception("讀取 Gateway WireGuard 摘要失敗")
        raise HTTPException(status_code=502, detail=t("gateway.wireguard_overview_failed"))


@router.get("/services/{service}/logs")
def service_logs(service: str, session: SessionDep, _: AdminUser, lines: int = 50):
    """查看服務最近的 journalctl 日誌"""
    _require_valid_service(service)
    try:
        _ok, output = gateway_service.get_service_logs(
            session=session, service=service, lines=lines
        )
    except BadRequestError:
        raise
    except Exception:
        # 例外細節只記在伺服器端，避免將內部資訊洩漏給呼叫端
        logger.exception("讀取 %s 服務日誌失敗", service)
        raise HTTPException(
            status_code=502, detail=t("gateway.log_read_failed", service=service)
        )
    return PlainTextResponse(content=output)


@router.post("/services/{service}/{action}", response_model=ServiceActionResult)
def control_service(
    service: str,
    action: str,
    session: SessionDep,
    current_user: AdminUser,
):
    """控制服務（start / stop / restart / reload）"""
    _require_valid_service(service)
    valid_actions = {"start", "stop", "restart", "reload"}
    if action not in valid_actions:
        raise HTTPException(
            status_code=400, detail=t("gateway.invalid_action", action=action)
        )
    try:
        success, output = gateway_service.control_service(
            session=session, service=service, action=action
        )
        audit_service.log_action(
            session=session,
            user_id=current_user.id,
            action=AuditAction.gateway_service_control,
            details=f"Gateway service {action}: {service} (success={success})",
        )
        return ServiceActionResult(
            service=service, action=action, success=success, output=output
        )
    except AppError:
        raise
    except Exception:
        logger.exception("控制 %s 服務失敗", service)
        raise HTTPException(
            status_code=502,
            detail=t("gateway.service_control_failed", service=service),
        )
