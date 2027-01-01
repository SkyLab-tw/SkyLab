"""Gateway VM 管理相關 schemas"""

import ipaddress
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.i18n import t

GatewayInstallState = Literal["idle", "running", "succeeded", "failed", "interrupted"]

# Linux 網卡名稱最長 15 字元；這些值會當成環境變數交給 install.sh，
# 只收字母數字與 _ . - 避免帶進 shell 特殊字元
_INTERFACE_NAME_PATTERN = r"^[A-Za-z0-9_.-]{1,15}$"


class GatewayConfigPublic(BaseModel):
    host: str
    ssh_port: int
    ssh_user: str
    public_key: str
    is_configured: bool  # host 非空且有 keypair


class GatewayConfigUpdate(BaseModel):
    host: str = Field(max_length=255)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str = Field(default="root", max_length=64)


class GatewayConnectionTestResult(BaseModel):
    success: bool
    message: str


class ServiceConfigRead(BaseModel):
    service: str
    content: str


class ServiceConfigWrite(BaseModel):
    content: str = Field(description="設定檔內容")


class ServiceStatusResult(BaseModel):
    service: str
    active: bool
    status_text: str  # systemctl status 的輸出摘要


class ServiceActionResult(BaseModel):
    service: str
    action: str
    success: bool
    output: str


class GatewayWireGuardOverview(BaseModel):
    mode: str
    interface: str
    systemd_unit: str
    endpoint: str
    client_subnet: str
    vm_subnet: str
    session_ttl_seconds: int
    reconcile_enabled: bool
    authorized_sessions: int
    expired_sessions: int
    live_peers: int
    recent_handshakes: int
    transfer_rx_bytes: int
    transfer_tx_bytes: int
    listen_port: int | None = None
    inspection_available: bool
    inspected_at: datetime


def _default_wireguard_listen_port() -> int:
    # 監聽 port 和介面、子網一樣要和後端的 WIREGUARD_ENDPOINT_PORT 一致，
    # 否則用戶端拿到的 endpoint 與實際監聽的 port 會對不上
    from app.core.config import settings

    return settings.WIREGUARD_ENDPOINT_PORT


class GatewayInstallOptions(BaseModel):
    """一鍵安裝時交給 install.sh 的參數（對應腳本裡同名的環境變數）。

    WireGuard 的介面名稱、監聽 port 與兩個子網要和後端的 WIREGUARD_* 設定
    一致，所以不開放在這裡改，直接取自 settings。
    """

    ingress_interface: str = Field(default="eth0", pattern=_INTERFACE_NAME_PATTERN)
    vm_interface: str = Field(default="eth1", pattern=_INTERFACE_NAME_PATTERN)
    snat_address: str = Field(default="10.10.0.2", max_length=45)
    listen_port: int = Field(
        default_factory=_default_wireguard_listen_port, ge=1, le=65535
    )
    forward_port_start: int = Field(default=30000, ge=1, le=65535)
    forward_port_end: int = Field(default=39999, ge=1, le=65535)
    monitoring_allow_from: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("snat_address")
    @classmethod
    def _validate_snat_address(cls, value: str) -> str:
        try:
            return str(ipaddress.IPv4Address(value.strip()))
        except (ipaddress.AddressValueError, ValueError) as exc:
            raise ValueError(
                t("gateway.install_snat_invalid", error=str(exc))
            ) from exc

    @field_validator("monitoring_allow_from")
    @classmethod
    def _validate_monitoring_sources(cls, value: list[str]) -> list[str]:
        sources: list[str] = []
        for raw in value:
            item = raw.strip()
            if not item:
                continue
            # 單一 IP 或 CIDR 都收；strict=False 讓 192.168.1.5/24 這種寫法也過
            try:
                sources.append(str(ipaddress.ip_network(item, strict=False)))
            except (ipaddress.AddressValueError, ValueError) as exc:
                raise ValueError(
                    t("gateway.install_monitoring_source_invalid", error=str(exc))
                ) from exc
        return list(dict.fromkeys(sources))

    @model_validator(mode="after")
    def _validate_port_range(self) -> "GatewayInstallOptions":
        from app.core.config import settings

        if self.listen_port != settings.WIREGUARD_ENDPOINT_PORT:
            raise ValueError(
                t(
                    "gateway.install_listen_port_mismatch",
                    port=settings.WIREGUARD_ENDPOINT_PORT,
                )
            )
        if self.forward_port_start > self.forward_port_end:
            raise ValueError(t("gateway.install_forward_range"))
        if self.forward_port_start <= self.listen_port <= self.forward_port_end:
            raise ValueError(t("gateway.install_listen_port_in_forward_range"))
        return self


class GatewayInstallInterface(BaseModel):
    name: str
    addresses: list[str]


class GatewayInstallStatus(BaseModel):
    state: GatewayInstallState
    # 連線帳號是 root，或能免密碼 sudo；兩者都不是就無法安裝
    root_access: bool
    exit_code: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    os_name: str | None = None
    interfaces: list[GatewayInstallInterface] = Field(default_factory=list)
    # nginx / wireguard / ufw 是否已安裝
    components: dict[str, bool] = Field(default_factory=dict)
    log: str = ""
    defaults: GatewayInstallOptions
    wireguard_interface: str
    wireguard_client_subnet: str
    wireguard_vm_subnet: str


class PlatformEntryUpdate(BaseModel):
    """平台入口設定；網域與上游格式由 service 檢查（錯誤訊息才能翻譯）。"""

    enabled: bool = False
    domain: str = Field(default="", max_length=255)
    upstream_host: str = Field(default="", max_length=255)
    upstream_port: int = Field(default=8082, ge=1, le=65535)
    enable_https: bool = True
    # 經 Cloudflare 代理（橘色雲）：SkyLab 建的 DNS 紀錄設成 proxied，Gateway 改從
    # CF-Connecting-IP 取得使用者 IP；DNS 不歸 SkyLab 管時只影響後者
    dns_proxied: bool = False


class PlatformEntryPublic(BaseModel):
    enabled: bool
    domain: str
    upstream_host: str
    upstream_port: int
    enable_https: bool
    updated_at: datetime | None = None
    # Gateway 的 SSH 連線設定好了才能套用
    gateway_ready: bool
    # HTTPS 用 Gateway 的憑證設定（管理員自備）；還沒填就不能開 HTTPS
    certificate_configured: bool
    # 主系統 nginx 要信任的代理位址（.env 的 SKYLAB_TRUSTED_PROXY 建議值）
    gateway_host: str
    # 平台網域的 DNS 紀錄由 SkyLab 在 Cloudflare 建立與維護；False＝管理員自己設定
    dns_managed: bool = False
    dns_proxied: bool = False
    # 儲存時舊的受管 DNS 紀錄刪除失敗時才有：新設定已套用，但舊紀錄仍指著 Gateway，
    # 需要管理員到 Cloudflare 手動移除。GET 取得設定時一律為 None。
    dns_cleanup_warning: str | None = None


class GatewayCertificateUpdate(BaseModel):
    """管理員自備的 HTTPS 憑證在 Gateway 上的絕對路徑；兩個都留空代表不使用。"""

    ssl_certificate_path: str = Field(default="", max_length=512)
    ssl_certificate_key_path: str = Field(default="", max_length=512)


class GatewayCertificatePublic(BaseModel):
    ssl_certificate_path: str
    ssl_certificate_key_path: str
    configured: bool
    gateway_ready: bool


class GatewayCertificateStatus(BaseModel):
    """經 SSH 在 Gateway 上檢查憑證（每次查詢都重新檢查）。"""

    configured: bool
    cert_readable: bool | None = None
    key_readable: bool | None = None
    cert_valid: bool | None = None
    key_valid: bool | None = None
    key_matches: bool | None = None
    expires_at: datetime | None = None
    # 憑證的 subjectAltName（DNS 名稱，萬用字元原樣保留）
    dns_names: list[str] = Field(default_factory=list)
    # 啟用 HTTPS 的網域（平台入口＋VM 網域）裡，憑證涵蓋／沒涵蓋到的
    covered_domains: list[str] = Field(default_factory=list)
    uncovered_domains: list[str] = Field(default_factory=list)
    checked_at: datetime


class PlatformEntryUpstreamTestRequest(BaseModel):
    upstream_host: str = Field(max_length=255)
    upstream_port: int = Field(default=8082, ge=1, le=65535)


class PlatformEntryUpstreamTest(BaseModel):
    reachable: bool
    detail: str


class PlatformEntryStatus(BaseModel):
    """Gateway 上實際套用的狀態（每次查詢都經 SSH 讀回）。"""

    # Gateway 的 http.conf 與目前儲存的設定一致
    applied: bool
    applied_domain: str | None = None
    applied_upstream: str | None = None
    applied_https: bool | None = None
    # http.conf 裡實際引用的憑證路徑；ready＝Gateway 上讀得到且是合法憑證
    certificate: str | None = None
    certificate_ready: bool | None = None
    certificate_expires_at: datetime | None = None
    # 憑證是否涵蓋平台網域（openssl -checkhost）
    certificate_matches_domain: bool | None = None
    upstream_reachable: bool | None = None
    upstream_detail: str | None = None
    # 後端從這次請求看到的來源 IP 與通訊協定：經 Gateway 進來卻看到 Gateway 的
    # 位址或 http，代表主系統 nginx 還沒信任 Gateway（SKYLAB_TRUSTED_PROXY）
    observed_client_ip: str | None = None
    observed_scheme: str | None = None
    # SkyLab 管理的 DNS 紀錄現況（"A 203.0.113.5"）；ok＝仍指向預設 DNS 目標，
    # 而且代理狀態（橘色雲／DNS only）和設定一致
    dns_record: str | None = None
    dns_record_ok: bool | None = None
    dns_detail: str | None = None
    checked_at: datetime


__all__ = [
    "GatewayCertificatePublic",
    "GatewayCertificateStatus",
    "GatewayCertificateUpdate",
    "PlatformEntryUpdate",
    "PlatformEntryPublic",
    "PlatformEntryUpstreamTestRequest",
    "PlatformEntryUpstreamTest",
    "PlatformEntryStatus",
    "GatewayInstallState",
    "GatewayInstallOptions",
    "GatewayInstallInterface",
    "GatewayInstallStatus",
    "GatewayConfigPublic",
    "GatewayConfigUpdate",
    "GatewayConnectionTestResult",
    "ServiceConfigRead",
    "ServiceConfigWrite",
    "ServiceStatusResult",
    "ServiceActionResult",
    "GatewayWireGuardOverview",
]
