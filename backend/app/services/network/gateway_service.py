"""Gateway 主機管理服務：SSH 連線、nginx／WireGuard 的狀態、設定檔與版本。"""

from __future__ import annotations

import ipaddress
import logging
import re
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import BadRequestError, ProxmoxError, UpstreamServiceError
from app.infrastructure.ssh import (
    SSHAuthenticationError,
    create_key_client,
    exec_command,
    forget_host_key,
)
from app.infrastructure.ssh import (
    generate_ed25519_keypair as _generate_ed25519_keypair,
)
from app.schemas.gateway import (
    GatewayConfigPublic,
    GatewayServiceVersionInfo,
    GatewayServiceVersionsResult,
    GatewayWireGuardOverview,
)
from app.services.network.nginx_gateway_service import NGINX_CONF_PATH

logger = logging.getLogger(__name__)

# nginx.conf 是 install.sh 寫好的主設定；SkyLab 自動產生的 http.conf／stream.conf
# 由它 include 進來，不開放在這裡手動編輯（見 nginx_gateway_service）
SERVICE_CONFIG_PATHS: dict[str, str] = {
    "nginx": NGINX_CONF_PATH,
}
SERVICE_SYSTEMD_UNITS: dict[str, str] = {
    "nginx": "nginx",
    "wireguard": f"wg-quick@{settings.WIREGUARD_INTERFACE}",
}

_GENERIC_VERSION_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)+(?:[-+~][^\s]+)?)")
_SERVICE_VERSION_COMMANDS: dict[str, str] = {
    "nginx": "nginx -v 2>&1",
    "wireguard": "wg --version 2>&1 | head -1",
}
# 走 apt 安裝的服務，拿 apt 的 candidate 版本當更新目標
_APT_PACKAGES: dict[str, str] = {
    "nginx": "nginx",
}

# Gateway 上每條 SSH 指令的總時限（逾時由 exec_command 關掉 channel 並丟
# TimeoutError）。一般指令要容得下 WireGuard 兩層 flock 各等 15 秒再跑腳本；
# systemctl 啟停服務時 systemd 預設最多等 90 秒才強制結束，restart 是先停再啟，
# 留到兩倍以上。
GATEWAY_EXEC_TIMEOUT_SECONDS = 120
GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS = 300


def _systemd_unit(service: str) -> str:
    unit = SERVICE_SYSTEMD_UNITS.get(service)
    if unit is None:
        raise BadRequestError(t("gateway.unknownService", service=service))
    return unit


def generate_ed25519_keypair() -> tuple[str, str]:
    return _generate_ed25519_keypair()


def to_public_config(config: Any | None) -> GatewayConfigPublic:
    """Gateway 連線設定的對外樣貌：只帶公鑰，私鑰不出後端。"""
    if config is None:
        return GatewayConfigPublic(
            host="", ssh_port=22, ssh_user="root", public_key="", is_configured=False
        )
    return GatewayConfigPublic(
        host=config.host,
        ssh_port=config.ssh_port,
        ssh_user=config.ssh_user,
        public_key=config.public_key,
        is_configured=bool(config.host and config.encrypted_private_key),
    )


def test_saved_connection(session: object) -> tuple[bool, str]:
    """用已儲存的 Gateway 設定測一次 SSH；還沒設定好時回 (False, 原因)。"""
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        return False, t("gateway.ssh_not_configured")
    return test_connection(
        host=config.host,
        ssh_port=config.ssh_port,
        ssh_user=config.ssh_user,
        private_key_pem=gw_repo.get_decrypted_private_key(config),
    )


def reset_host_key(session: object) -> str:
    """清除 Gateway VM 的 pinned SSH host key，回傳被清除的 host。

    Gateway VM 重灌或更換機器後 host key 會改變，導致 TOFU 釘選拒絕連線；
    管理員確認變更為預期後呼叫此函式，下次連線會重新記錄新的 host key。
    """
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host:
        raise BadRequestError(t("gateway.gatewayIpNotConfigured"))
    forget_host_key(config.host)
    return config.host


def make_client(host: str, ssh_port: int, ssh_user: str, private_key_pem: str):
    return create_key_client(
        host,
        ssh_port,
        ssh_user,
        private_key_pem,
        timeout=10,
    )


def _exec(
    client: Any, command: str, *, timeout: float = GATEWAY_EXEC_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    return exec_command(client, command, timeout=timeout)


def exec_checked(
    client: Any,
    command: str,
    error_message: str,
    *,
    timeout: float = GATEWAY_EXEC_TIMEOUT_SECONDS,
) -> str:
    code, out, err = _exec(client, command, timeout=timeout)
    if code != 0:
        detail = (err or out).strip() or t("gateway.noOutput")
        raise ProxmoxError(t("gateway.commandFailedWithDetail", message=error_message, detail=detail))
    return out


def _get_config(session: object) -> Any:
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        raise BadRequestError(t("gateway.gatewayNotConfigured"))
    return config


def _get_credentials(session: object) -> tuple[Any, str]:
    """回傳 (Gateway 設定, 解密後的 SSH 私鑰)；未設定時 raise BadRequestError。"""
    from app.repositories.gateway_config import get_decrypted_private_key

    config = _get_config(session)
    return config, get_decrypted_private_key(config)


@contextmanager
def _ssh_client(config: Any, private_key_pem: str) -> Iterator[Any]:
    """用已驗證的設定開 SSH 連線，離開時一定關閉（連線失敗的例外原樣拋出）。"""
    client = make_client(config.host, config.ssh_port, config.ssh_user, private_key_pem)
    try:
        yield client
    finally:
        client.close()


@contextmanager
def gateway_client(session: object) -> Iterator[Any]:
    """讀 Gateway 設定、解密金鑰並開 SSH 連線；未設定時 raise BadRequestError。"""
    config, private_key_pem = _get_credentials(session)
    with _ssh_client(config, private_key_pem) as client:
        yield client


@contextmanager
def gateway_client_or_502(session: object) -> Iterator[Any]:
    """同 ``gateway_client``，但連不上 Gateway 時改丟 502（給要回應管理員的 API 用）。"""
    config, private_key_pem = _get_credentials(session)
    try:
        client = make_client(config.host, config.ssh_port, config.ssh_user, private_key_pem)
    except Exception as exc:
        raise UpstreamServiceError(t("gateway.installConnectFailed", error=exc)) from exc
    try:
        yield client
    finally:
        client.close()


def test_connection(
    host: str,
    ssh_port: int,
    ssh_user: str,
    private_key_pem: str,
) -> tuple[bool, str]:
    client = None
    try:
        client = make_client(host, ssh_port, ssh_user, private_key_pem)
        _, out, _ = _exec(client, "echo ok")
        if out.strip() == "ok":
            return True, t("gateway.connectionOk")
        return False, t("gateway.unexpectedEchoResponse", output=out)
    except SSHAuthenticationError:
        return False, t("gateway.sshAuthFailed")
    except Exception as exc:
        return False, t("gateway.connectionFailed", error=exc)
    finally:
        if client is not None:
            client.close()


def read_service_config(session: object, service: str) -> str:
    config, private_key_pem = _get_credentials(session)

    path = SERVICE_CONFIG_PATHS.get(service)
    if path is None:
        raise BadRequestError(t("gateway.unknownService", service=service))

    with _ssh_client(config, private_key_pem) as client:
        try:
            sftp = client.open_sftp()
            try:
                try:
                    with sftp.open(path, "r") as handle:
                        return handle.read().decode()
                except FileNotFoundError:
                    return ""
            finally:
                sftp.close()
        except Exception as exc:
            raise ProxmoxError(
                t("gateway.readServiceConfigFailed", service=service, error=exc)
            )


def write_service_config(session: object, service: str, content: str) -> None:
    config, private_key_pem = _get_credentials(session)

    path = SERVICE_CONFIG_PATHS.get(service)
    if path is None:
        raise BadRequestError(t("gateway.unknownService", service=service))

    from app.services.network import nginx_gateway_service as nginx

    with _ssh_client(config, private_key_pem) as client:
        try:
            # 管理員手動改 nginx.conf 也要先過 nginx -t，壞設定會被還原；
            # 不自動 reload，讓管理員決定何時套用
            nginx.write_validated_config(client, path, content, reload=False)
        except ProxmoxError:
            raise
        except Exception as exc:
            raise ProxmoxError(
                t("gateway.writeServiceConfigFailed", service=service, error=exc)
            )


def control_service(session: object, service: str, action: str) -> tuple[bool, str]:
    config, private_key_pem = _get_credentials(session)

    valid_actions = {"start", "stop", "restart", "reload"}
    if action not in valid_actions:
        raise BadRequestError(t("gateway.invalidAction", action=action))

    unit = _systemd_unit(service)

    # 連不上 Gateway 或指令出錯都回 (False, 訊息)，不往外拋
    try:
        with _ssh_client(config, private_key_pem) as client:
            if action == "restart":
                # Some services hang on restart; do stop+start with a kill fallback
                _exec(
                    client,
                    f"systemctl stop {unit} 2>&1; sleep 1; "
                    f"systemctl kill -s SIGKILL {unit} 2>/dev/null; "
                    f"systemctl start {unit} 2>&1",
                    timeout=GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS,
                )
                code, out, err = _exec(client, f"systemctl is-active {unit} 2>&1")
                if out.strip() == "active":
                    return True, t("gateway.serviceRestartDone", service=service)
                return False, t(
                    "gateway.serviceRestartState", service=service, state=out.strip()
                )
            code, out, err = _exec(
                client,
                f"systemctl {action} {unit} 2>&1",
                timeout=GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS,
            )
            output = (out + err).strip()
            return code == 0, output or t(
                "gateway.serviceActionDone", service=service, action=action
            )
    except Exception as exc:
        return False, str(exc)


def get_service_logs(session: object, service: str, lines: int = 50) -> tuple[bool, str]:
    """Read recent journalctl logs for a service on the Gateway VM."""
    config, private_key_pem = _get_credentials(session)

    unit = _systemd_unit(service)

    with _ssh_client(config, private_key_pem) as client:
        _, out, err = _exec(client, f"journalctl -u {unit} --no-pager -n {lines} 2>&1")
        return True, (out + err).strip()


def get_service_status(session: object, service: str) -> tuple[bool, str]:
    config, private_key_pem = _get_credentials(session)

    unit = _systemd_unit(service)

    # 連不上 Gateway 時回 (False, 訊息)，不往外拋
    try:
        with _ssh_client(config, private_key_pem) as client:
            code, _, _ = _exec(client, f"systemctl is-active {unit}")
            _, status_out, _ = _exec(
                client,
                f"systemctl show {unit} --no-page "
                f"-p ActiveState,SubState,MainPID 2>&1 | head -5",
            )
            return code == 0, status_out.strip()
    except Exception as exc:
        return False, str(exc)


def _parse_wireguard_dump(
    output: str, *, now_timestamp: int | None = None
) -> dict[str, int | bool | None]:
    """Parse `wg show <interface> dump` without returning any key material."""
    lines = [line.split("\t") for line in output.splitlines() if line.strip()]
    if not lines:
        return {
            "listen_port": None,
            "live_peers": 0,
            "recent_handshakes": 0,
            "transfer_rx_bytes": 0,
            "transfer_tx_bytes": 0,
            "inspection_available": False,
        }

    now_value = (
        now_timestamp
        if now_timestamp is not None
        else int(datetime.now(timezone.utc).timestamp())
    )

    def integer(value: str | None) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    interface = lines[0]
    peers = lines[1:]
    handshakes = [integer(peer[4] if len(peer) > 4 else None) for peer in peers]
    return {
        # `wg show <interface> dump` interface row:
        # private-key, public-key, listen-port, fwmark.
        "listen_port": integer(interface[2] if len(interface) > 2 else None) or None,
        "live_peers": len(peers),
        "recent_handshakes": sum(
            1
            for handshake in handshakes
            if handshake > 0 and 0 <= now_value - handshake <= 180
        ),
        "transfer_rx_bytes": sum(
            integer(peer[5] if len(peer) > 5 else None) for peer in peers
        ),
        "transfer_tx_bytes": sum(
            integer(peer[6] if len(peer) > 6 else None) for peer in peers
        ),
        "inspection_available": True,
    }


def wireguard_endpoint_host(config: object | None) -> str:
    """WireGuard 用戶端要連的主機：``WIREGUARD_ENDPOINT_HOST`` 優先，否則用 Gateway 位址。

    兩者都沒有時回空字串，由呼叫端決定要不要報錯。
    """
    return settings.WIREGUARD_ENDPOINT_HOST.strip() or (
        getattr(config, "host", None) or ""
    )


def format_endpoint(host: str, port: int) -> str:
    """``host:port``；IPv6 位址加中括號（WireGuard Endpoint 的寫法）。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return f"{host}:{port}"
    return f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"


def get_wireguard_overview(session: object) -> GatewayWireGuardOverview:
    """Return a secret-free WireGuard control-plane and runtime summary."""
    from app.repositories import wireguard_peer as peer_repo
    from app.services.network import ip_management_service

    now = datetime.now(timezone.utc)
    config, private_key_pem = _get_credentials(session)
    interface = settings.WIREGUARD_INTERFACE
    unit = _systemd_unit("wireguard")
    active_sessions = peer_repo.list_active_unexpired(  # type: ignore[arg-type]
        session=session, now=now
    )
    expired_sessions = peer_repo.list_expired_active(  # type: ignore[arg-type]
        session=session, now=now
    )
    subnet = ip_management_service.get_subnet_config(session)  # type: ignore[arg-type]

    metrics = _parse_wireguard_dump("")
    try:
        with _ssh_client(config, private_key_pem) as client:
            code, out, _err = _exec(
                client, f"wg show {shlex.quote(interface)} dump 2>/dev/null"
            )
            if code == 0:
                metrics = _parse_wireguard_dump(out)
    except Exception as exc:
        logger.warning("Unable to inspect WireGuard runtime on Gateway VM: %s", exc)

    return GatewayWireGuardOverview(
        mode="wireguard",
        interface=interface,
        systemd_unit=unit,
        endpoint=format_endpoint(
            wireguard_endpoint_host(config), settings.WIREGUARD_ENDPOINT_PORT
        ),
        client_subnet=settings.WIREGUARD_CLIENT_SUBNET,
        vm_subnet=subnet.cidr if subnet else settings.WIREGUARD_VM_SUBNET,
        session_ttl_seconds=settings.WIREGUARD_SESSION_TTL_SECONDS,
        reconcile_enabled=settings.WIREGUARD_RECONCILE_ENABLED,
        authorized_sessions=len(active_sessions),
        expired_sessions=len(expired_sessions),
        inspected_at=now,
        **metrics,
    )


def _normalize_version(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if normalized.startswith("v"):
        normalized = normalized[1:]
    return normalized or None


def _extract_current_version(version_output: str) -> str | None:
    # nginx -v 印「nginx version: nginx/1.26.3」、wg 印「wireguard-tools v1.0.20210914 ...」，
    # 都抓第一組點分版本號就夠
    output = version_output.strip()
    if not output:
        return None

    match = _GENERIC_VERSION_PATTERN.search(output)
    return _normalize_version(match.group(1)) if match else None


def _build_service_version_info(
    *,
    service: str,
    version_output: str,
    installed_version: str | None = None,
    candidate_version: str | None = None,
) -> GatewayServiceVersionInfo:
    detected_version = _extract_current_version(version_output)

    update_available = None
    if service in _APT_PACKAGES:
        # 程式自報的版本（nginx -v 印 1.26.3）沒有 Debian 修訂號，跟 apt 的
        # Candidate（1.26.3-3+deb13u1）永遠不相等；要比 apt 的 Installed 與
        # Candidate 完整版本，安全更新（deb13u1 → deb13u2）才判斷得出來。
        installed = _normalize_version(installed_version)
        target_version = _normalize_version(candidate_version)
        current_version = installed or detected_version
        source = "apt candidate"
        if installed and target_version:
            update_available = installed != target_version
    else:
        current_version = detected_version
        target_version = None
        source = "detected only"

    return GatewayServiceVersionInfo(
        service=service,
        current_version=current_version,
        target_version=target_version,
        update_available=update_available,
        source=source,
    )


def _parse_apt_policy(output: str) -> tuple[str | None, str | None]:
    """``apt-cache policy`` 輸出的 (Installed, Candidate)；沒有或 ``(none)`` 時為 None。"""
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.strip().partition(":")
        if sep and key in {"Installed", "Candidate"} and key not in fields:
            fields[key] = value.strip()

    def version(key: str) -> str | None:
        value = fields.get(key, "")
        return None if value in {"", "(none)"} else _normalize_version(value)

    return version("Installed"), version("Candidate")


def _get_apt_policy_versions(
    client: Any, package: str
) -> tuple[str | None, str | None]:
    # 欄位名稱會跟著系統語系翻譯，固定用 C locale 才抓得到
    code, out, _err = _exec(
        client, f"LC_ALL=C apt-cache policy {shlex.quote(package)} 2>/dev/null"
    )
    if code != 0:
        return None, None
    return _parse_apt_policy(out)


def get_service_versions(session: object) -> GatewayServiceVersionsResult:
    with gateway_client(session) as client:
        items: list[GatewayServiceVersionInfo] = []
        for service, command in _SERVICE_VERSION_COMMANDS.items():
            code, out, err = _exec(client, command)
            version_output = (out or err).strip() or (out + err).strip()
            package = _APT_PACKAGES.get(service)
            installed, candidate = (
                _get_apt_policy_versions(client, package) if package else (None, None)
            )
            info = _build_service_version_info(
                service=service,
                version_output=version_output,
                installed_version=installed,
                candidate_version=candidate,
            )
            if code != 0 and info.current_version is None:
                info.detection_error = version_output or t(
                    "gateway.versionUnavailable", service=service
                )
            items.append(info)

        return GatewayServiceVersionsResult(
            items=items,
            checked_at=datetime.now(timezone.utc),
        )
